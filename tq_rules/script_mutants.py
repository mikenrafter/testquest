"""Plan edits for functions a unittest looks up in a runpy script."""
import ast
from pathlib import Path
import re

from .source_edit import edit_row


OPERATOR_SET = "python-runpy-v1"


def scripts(tree, path):
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign) or not isinstance(stmt.value, ast.Call):
            continue
        call = stmt.value
        if ast.unparse(call.func) != "runpy.run_path" or not call.args:
            continue
        arg = call.args[0]
        if isinstance(arg, ast.Call) and ast.unparse(arg.func) == "str" and len(arg.args) == 1:
            arg = arg.args[0]
        if not (isinstance(arg, ast.Call) and ast.unparse(arg.func) == "Path(__file__).with_name"
                and len(arg.args) == 1 and isinstance(arg.args[0], ast.Constant)):
            continue
        name = arg.args[0].value
        if not isinstance(name, str) or not name or Path(name).name != name or Path(name).suffix:
            continue
        source = path.with_name(name)
        if source.is_symlink() or not source.is_file():
            continue
        with source.open("rb") as stream:
            header = stream.readline(256).strip()
        if re.fullmatch(rb"#!\s*(?:/usr/bin/env\s+|/(?:usr/(?:local/)?)?bin/)python(?:3(?:\.\d+)?)?", header):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    yield target.id, source


def selected_keys(tree, selector):
    owners = selector.split(".")
    if len(owners) < 2:
        return
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != owners[-2]:
            continue
        methods = {fn.name: fn for fn in cls.body if isinstance(fn, ast.FunctionDef)}
        if owners[-1] not in methods:
            continue
        selected = methods[owners[-1]]
        helpers = {n.func.attr for n in ast.walk(selected) if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute) and ast.unparse(n.func.value) == "self"}
        for fn in [selected, *(methods[key] for key in sorted(helpers & methods.keys()))]:
            for node in ast.walk(fn):
                if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                        and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)):
                    yield node.value.id, node.slice.value


def faults(fn):
    swaps = {ast.GtE: ast.Gt, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.Lt: ast.LtE,
             ast.Eq: ast.NotEq, ast.NotEq: ast.Eq}
    nodes = list(ast.walk(fn))
    for node in nodes:
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in swaps:
            op = swaps[type(node.ops[0])]()
            edited = ast.Compare(left=node.left, ops=[op], comparators=node.comparators)
            yield node, f"({ast.unparse(edited)})", "comparison-boundary"
    conditions = [n.test for n in nodes if isinstance(n, ast.If)]
    # Exercise a separate classifier (such as a matching map entry) before
    # spending a second slot on a comparison we already changed.
    for condition in sorted(conditions, key=lambda n: (not isinstance(n, ast.NamedExpr),
                                                        isinstance(n, ast.Compare))):
        yield condition, "False", "skip-branch"


def plan(base, path, selector, budget):
    tree = ast.parse((base / path).read_bytes())
    keys = set(selected_keys(tree, selector))
    rows = []
    for alias, script in scripts(tree, base / path):
        if not any(binding == alias for binding, _ in keys):
            continue
        blob = script.read_bytes()
        lines = blob.splitlines(keepends=True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        try:
            module = ast.parse(blob, filename=str(script.relative_to(base)))
        except (ValueError, SyntaxError) as error:
            return dict(operator_set=OPERATOR_SET, candidate_count=0, mutants=[], targets=[],
                        gaps=[f"Cannot parse {script.relative_to(base)}: {error}"])
        for fn in module.body:
            if not isinstance(fn, ast.FunctionDef) or (alias, fn.name) not in keys:
                continue
            for node, after, operator in faults(fn):
                start = offsets[node.lineno - 1] + node.col_offset
                end = offsets[node.end_lineno - 1] + node.end_col_offset
                if blob[start:end] != after.encode():
                    rows.append(edit_row(OPERATOR_SET, str(script.relative_to(base)), blob, start, end,
                                         after, operator, fn.name, 0, "python"))
    if rows:
        return dict(operator_set=OPERATOR_SET, candidate_count=len(rows), mutants=rows[:budget],
                    targets=sorted({row["target"] for row in rows}), gaps=[])

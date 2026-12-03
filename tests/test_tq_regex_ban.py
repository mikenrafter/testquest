"""Owner standing rule (Q-32/Q-33, 2026-12-02): the modules that read Rust and TypeScript source for
source-reading, removed-absence and Rust parsing do so structurally (ast-grep or Python's ast), never with
regular expressions. Each root module and everything it pulls in from tq_rules is parsed with `ast`,
not imported, and must not import `re` or `regex`.

The rest of tq_rules is under a ratchet (owner Q-36, 2026-12-02): `tests/regex-baseline.json` lists every
module that uses a regex module today, and the list may only shrink."""
import json
import ast
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "tq_rules"
BANNED = {"re", "regex"}
BASELINE = Path(__file__).resolve().parent / "regex-baseline.json"

# Slice 03 stops here. Owner Q-36 (2026-12-02): the ban covers the modules that parse Rust "and stops at
# lint.py", "but as a ratchet... we'll reexamine this over time". The others are shared by every language
# (dispatch, the multi-language ast-grep engine and its shared helpers), not Rust-specific. They stay under
# the ratchet below, so a regex moved into one of them from a Rust module still fails there.
RUST_BAN_STOPS = frozenset({
    "lint",               # owner Q-36, named
    "source",             # language dispatch for every language
    "source_types",       # shared data types
    "python",             # the Python reader
    "ast_grep",           # the ast-grep Syntax wrapper for every language
    "ast_grep_lint",      # the multi-language ast-grep rule engine
    "ast_grep_origins",   # value-origin tracking shared by every ast-grep language
    "ast_grep_languages", # language table
})


def module_file(package_dir, name):
    """The file for `tq_rules.<name>`, a module or a package's __init__, or None."""
    relative = Path(*name.split("."))
    for candidate in (package_dir / relative.with_suffix(".py"), package_dir / relative / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def imported_modules(tree, current, package_dir):
    """Names (relative to the package) of every tq_rules module this module imports."""
    package_parts = current.split(".")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(PACKAGE + "."):
                    yield alias.name[len(PACKAGE) + 1:]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package_parts[:len(package_parts) - (node.level - 1)] if node.level > 1 else package_parts
                base = ".".join(base + ([node.module] if node.module else []))
            elif node.module == PACKAGE or (node.module or "").startswith(PACKAGE + "."):
                base = node.module[len(PACKAGE) + 1:]
            else:
                continue
            if base:
                yield base
            for alias in node.names:  # `from . import repo` and `from .pkg import sub` name submodules
                name = f"{base}.{alias.name}" if base else alias.name
                if module_file(package_dir, name) is not None:
                    yield name


def dynamic_import(node):
    """`importlib.import_module("re")` or `__import__("re")`: a regex import the statement forms would miss."""
    if not isinstance(node, ast.Call) or not node.args or not isinstance(node.args[0], ast.Constant):
        return None
    function = node.func
    name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", None)
    module = node.args[0].value
    if name in {"import_module", "__import__"} and isinstance(module, str) and module.split(".")[0] in BANNED:
        return module
    return None


def banned_imports(tree):
    for node in ast.walk(tree):
        if (module := dynamic_import(node)) is not None:
            yield node.lineno, f"dynamic import of {module}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in BANNED:
                    yield node.lineno, f"import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] in BANNED:
            yield node.lineno, f"from {node.module} import ..."


def violations(package_dir, root, stops=frozenset()):
    """(module, line, statement) for every banned import in root's tq_rules import closure.

    The walk neither checks nor follows a module in `stops`. A root that no longer exists has nothing left to
    ban, so it passes (owner, scope update Q-32).
    """
    found, seen, queue = [], set(), [root]
    while queue:
        name = queue.pop()
        if name in seen or name in stops:
            continue
        seen.add(name)
        path = module_file(package_dir, name)
        if path is None:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found.extend((f"{PACKAGE}.{name}", line, statement) for line, statement in banned_imports(tree))
        queue.extend(imported_modules(tree, name, package_dir))
    return sorted(found), seen


def regex_uses(tree):
    """References to the names a module binds by importing a regex module, or None when it imports none."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names
                         if alias.name.split(".")[0] in BANNED)
        elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] in BANNED:
            names.update(alias.asname or alias.name for alias in node.names)
    dynamic = sum(dynamic_import(node) is not None for node in ast.walk(tree))
    if not names and not dynamic:
        return None
    return dynamic + sum(isinstance(node, ast.Name) and node.id in names for node in ast.walk(tree))


def regex_census(package_dir):
    """{module: regex_uses} for every module in the package that imports a regex module."""
    census = {}
    for path in sorted(package_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        name = ".".join(path.relative_to(package_dir).with_suffix("").parts)
        uses = regex_uses(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if uses is not None:
            census[name] = uses
    return census


def ratchet_breaks(census, baseline):
    """Why `census` breaks `baseline`: a new module, a module past its count, or an entry left stale."""
    problems = []
    for name in sorted(census.keys() | baseline.keys()):
        now, allowed = census.get(name), baseline.get(name)
        if allowed is None:
            problems.append(f"{name}: imports a regex module and is not in the baseline ({now} uses); "
                            "read the source structurally instead")
        elif now is None:
            problems.append(f"{name}: no longer uses a regex module; delete its baseline entry")
        elif now > allowed:
            problems.append(f"{name}: {now} regex uses, baseline allows {allowed}")
        elif now < allowed:
            problems.append(f"{name}: down to {now} regex uses; lower its baseline from {allowed} to {now}")
    return problems


class RegexBanTests(unittest.TestCase):
    longMessage = False

    def assert_regex_free(self, root, stops=frozenset()):
        found, closure = violations(ROOT / PACKAGE, root, stops)
        self.assertFalse(found, f"{PACKAGE}.{root} must read source structurally; its import closure "
                                f"({len(closure)} modules) imports a regex module:\n"
                         + "\n".join(f"  {module}:{line}: {statement}" for module, line, statement in found))

    # WHY (slice 01): owner, 2026-12-02: "fix it to use ast-grep... Outlaw regexes in the part of the codebase
    # responsible for this." 7 of 12 last-stage findings were Rust regex false positives or crashes.
    # catches: source_reading keeping `import re`, or reaching a regex module through removed_absence or a helper.
    def test_source_reading_closure_imports_no_regex(self):
        self.assert_regex_free("source_reading")

    # WHY (slice 02): owner Q-32 extends the ban to removed-absence's Rust and TS masking.
    # catches: removed_absence keeping mask/RUST_MACRO/JS_STATEMENT regexes, or importing them from elsewhere.
    def test_removed_absence_closure_imports_no_regex(self):
        self.assert_regex_free("removed_absence")

    # WHY (slice 03): owner Q-32, "all rust parsing": the 3,045-line regex Rust reader. Scope per Q-36: stop at
    #      lint.py and the modules every language shares (RUST_BAN_STOPS).
    # catches: rust.py kept with its regexes, or a Rust-only helper it imports (rust_guard, a new rust_* module)
    #          using one. Deleting rust.py passes.
    def test_rust_reader_closure_imports_no_regex(self):
        self.assert_regex_free("rust", RUST_BAN_STOPS)

    # WHY (slice 03): owner Q-32, "all rust parsing"; scope per Q-36.
    # catches: rust_guard keeping its regex Cargo/Rust scanning.
    def test_rust_guard_closure_imports_no_regex(self):
        self.assert_regex_free("rust_guard", RUST_BAN_STOPS)

    # WHY (slice 03): owner Q-32, "all rust parsing"; scope per Q-36.
    # catches: ast_grep_rust_oracles matching node text with regexes instead of the tree.
    def test_ast_grep_rust_oracles_closure_imports_no_regex(self):
        self.assert_regex_free("ast_grep_rust_oracles", RUST_BAN_STOPS)

    # WHY: the stop set is where the slice 03 ban ends; a Rust module added to it would leave the ban silently.
    # catches: rust_guard, ast_grep_rust_oracles or a new rust_* helper listed as a stop to get past the ban.
    def test_rust_ban_stops_name_no_rust_module(self):
        self.assertEqual(sorted(name for name in RUST_BAN_STOPS if "rust" in name), [])

    # WHY: positive control for the walker, so the five cases above cannot pass because the walk stopped early.
    # catches: relative imports at level 1 and 2, `from . import sub`, absolute `tq_rules.x`, and `from re import`
    #          going unfollowed or unseen; a deleted root raising instead of passing.
    def test_walker_follows_every_import_form_to_a_regex(self):
        with tempfile.TemporaryDirectory() as scratch:
            package = Path(scratch) / PACKAGE
            files = {
                "__init__.py": "",
                "top.py": "from . import middle\nfrom .pkg import deep\n",
                "middle.py": "import tq_rules.leaf\n",
                "leaf.py": "import os\nimport re as pattern\n",
                "pkg/__init__.py": "",
                "pkg/deep.py": "from ..other import thing\n",
                "other.py": "x = 1\nfrom re import compile\nimport regex\n",
                "clean.py": "import ast\nfrom .middle import nothing_here\n",
                "sneaky.py": "import importlib\npattern = importlib.import_module('re')\nother = __import__('regex')\n",
            }
            for name, text in files.items():
                (package / name).parent.mkdir(parents=True, exist_ok=True)
                (package / name).write_text(textwrap.dedent(text), encoding="utf-8")
            found, closure = violations(package, "top")
            self.assertEqual(found, [
                ("tq_rules.leaf", 2, "import re"),
                ("tq_rules.other", 2, "from re import ..."),
                ("tq_rules.other", 3, "import regex"),
            ])
            self.assertEqual(closure, {"top", "middle", "leaf", "pkg", "pkg.deep", "other"})
            # clean reaches leaf (and its `import re`) only through middle
            self.assertEqual(violations(package, "clean")[0], [("tq_rules.leaf", 2, "import re")])
            self.assertEqual(violations(package, "deleted"), ([], {"deleted"}))
            # a stop is neither checked nor followed: stopping at middle hides leaf, the only way to it
            self.assertEqual(violations(package, "clean", frozenset({"middle"}))[0], [])
            self.assertEqual(violations(package, "top", frozenset({"middle"}))[0], [
                ("tq_rules.other", 2, "from re import ..."),
                ("tq_rules.other", 3, "import regex"),
            ])
            self.assertEqual(violations(package, "sneaky")[0], [
                ("tq_rules.sneaky", 2, "dynamic import of re"),
                ("tq_rules.sneaky", 3, "dynamic import of regex"),
            ])


class RegexRatchetTests(unittest.TestCase):
    """Owner Q-36 (2026-12-02): the regex ban stops at lint.py for now, "but as a ratchet... we'll reexamine
    this over time". Every tq_rules module is counted, none excluded (history.py and repo.py included)."""

    longMessage = False

    # WHY: without a ratchet, regexes outside the banned closures could grow back unnoticed (owner Q-36).
    # catches: a new module importing re/regex, more regex uses in a listed module, or a baseline entry left
    #          behind after its module dropped regexes (so the list can only shrink).
    def test_tq_rules_regex_use_only_shrinks(self):
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        problems = ratchet_breaks(regex_census(ROOT / PACKAGE), baseline)
        self.assertFalse(problems, f"{BASELINE.name} is a ratchet (owner Q-36):\n  " + "\n  ".join(problems))

    # WHY: positive control, so the ratchet cannot pass because the census or comparison sees nothing.
    # catches: aliases, `from re import`, dynamic imports and subpackages going uncounted; any one direction
    #          of the comparison (new, grown, shrunk, gone) going unreported.
    def test_census_counts_every_form_and_ratchet_reports_every_direction(self):
        with tempfile.TemporaryDirectory() as scratch:
            package = Path(scratch) / PACKAGE
            files = {
                "__init__.py": "",
                "aliased.py": "import re as pattern\nA = pattern.compile('a')\nB = pattern.escape('b')\n",
                "named.py": "from re import compile, escape as quote\nA = compile(quote('a'))\n",
                "imported_only.py": "import regex\n",
                "dynamic.py": "import importlib\nimportlib.import_module('re').compile('a')\n",
                "clean.py": "import ast\nrecord = 're.compile'\n",
                "pkg/__init__.py": "",
                "pkg/deep.py": "import re\nre.sub('a', 'b', 'c')\n",
            }
            for name, text in files.items():
                (package / name).parent.mkdir(parents=True, exist_ok=True)
                (package / name).write_text(text, encoding="utf-8")
            census = regex_census(package)
        # aliased: 2 uses of `pattern`; named: compile + quote; dynamic: 1 call; pkg.deep: 1 use of `re`
        self.assertEqual(census, {"aliased": 2, "named": 2, "imported_only": 0, "dynamic": 1, "pkg.deep": 1})
        self.assertEqual(ratchet_breaks(census, dict(census)), [])
        problems = ratchet_breaks(census, {"aliased": 1, "named": 3, "imported_only": 0, "dynamic": 1,
                                           "gone": 4})
        self.assertEqual([problem.split(":")[0] for problem in problems], ["aliased", "gone", "named", "pkg.deep"])
        self.assertIn("baseline allows 1", problems[0])
        self.assertIn("delete its baseline entry", problems[1])
        self.assertIn("lower its baseline from 3 to 2", problems[2])
        self.assertIn("not in the baseline", problems[3])


if __name__ == "__main__":
    unittest.main()

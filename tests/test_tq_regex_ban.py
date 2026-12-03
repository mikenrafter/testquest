"""Owner standing rule (Q-32/Q-33, 2026-12-02): the modules that read Rust and TypeScript source for
source-reading, removed-absence and Rust parsing do so structurally (ast-grep or Python's ast), never with
regular expressions. Each root module and everything it pulls in from tq_rules is parsed with `ast`,
not imported, and must not import `re` or `regex`."""
import ast
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "tq_rules"
BANNED = {"re", "regex"}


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


def banned_imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in BANNED:
                    yield node.lineno, f"import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] in BANNED:
            yield node.lineno, f"from {node.module} import ..."


def violations(package_dir, root):
    """(module, line, statement) for every banned import in root's tq_rules import closure.

    A root that no longer exists has nothing left to ban, so it passes (owner, scope update Q-32).
    """
    found, seen, queue = [], set(), [root]
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        path = module_file(package_dir, name)
        if path is None:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found.extend((f"{PACKAGE}.{name}", line, statement) for line, statement in banned_imports(tree))
        queue.extend(imported_modules(tree, name, package_dir))
    return sorted(found), seen


class RegexBanTests(unittest.TestCase):
    longMessage = False

    def assert_regex_free(self, root):
        found, closure = violations(ROOT / PACKAGE, root)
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


if __name__ == "__main__":
    unittest.main()

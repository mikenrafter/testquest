"""Test paths and Python syntax shared by source-reading and removed-absence."""

import ast
from functools import lru_cache
import os
from pathlib import Path
import subprocess

from . import repo


FIXTURE_DIRECTORIES = {"fixtures", "testdata", "__fixtures__"}
TEST_DIRECTORIES = FIXTURE_DIRECTORIES | {"__tests__"}
JS_TEST_EXTENSIONS = {prefix + kind + ending for prefix in ("", "c", "m")
                      for kind in ("j", "t") for ending in ("s", "sx")}


def is_test_path(path):
    """Recognize test files by name or by their fixture, Jest or Cargo directory."""
    name = path.name
    stem, dot, extension = name.rpartition(".")
    return (not TEST_DIRECTORIES.isdisjoint(path.parts[:-1])
            or path.suffix == ".rs" and "tests" in path.parts[:-1]
            or name in {"conftest.py", "tests.py"}
            or extension == "py" and stem.startswith("test_")
            or bool(dot and extension) and stem.endswith(("_test", "_tests"))
            or extension in JS_TEST_EXTENSIONS and stem.endswith((".test", ".spec")))


def call_name(call):
    func = call.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


def own_nodes(function):
    pending = list(function.body)
    while pending:
        node = pending.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                pending.append(child)


def python_test(source_tree, test):
    exact = [node for node in ast.walk(source_tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno == test.line]
    return exact[0] if exact else None


class FileReader:
    def __init__(self, path):
        self.path = path
        self.text = Path(path).read_text(encoding="utf-8")

    def lines(self, test):
        span = self.text.splitlines()[test.start - 1:test.end]
        if test.span_columns is not None and span:
            first, last = test.span_columns
            span[-1] = span[-1][:last]
            span[0] = span[0][first:]
        return "\n".join(span)


@lru_cache(maxsize=None)
def repository_root(directory):
    try:
        return repo.root(directory)
    except (subprocess.CalledProcessError, OSError):
        return None


def in_test_path(path):
    """Whether a file is a test file by its path from the repository root, wherever tq runs from."""
    resolved = Path(path).resolve()
    root = repository_root(resolved.parent)
    return is_test_path(resolved.relative_to(root) if root else Path(os.path.relpath(resolved)))

"""Rationale and fault annotations owned by tests and their enclosing groups."""

import ast
from collections import defaultdict
import textwrap

from .ast_grep_languages import ECMASCRIPT_LANGUAGES, JVM_LANGUAGES
from .source import note_owners


def words(text):
    return ''.join(letter if letter.isalnum() or letter == '_' else ' '
                   for letter in text.casefold()).split()


def rationale(note):
    for offset in range(len(note) - 3):
        if note[offset:offset + 4].lower() != 'why:':
            continue
        if offset == 0 or not (note[offset - 1].isalnum() or note[offset - 1] == '_'):
            return note[offset + 4:].lstrip().split('\n', 1)[0].strip()
    return None


def notes_by_test(path, lines, tests, comments):
    """Attach declaration notes before assigning remaining comments to callbacks."""
    suffix = path.suffix
    preceding = {comment.line: comment for comment in comments if comment.standalone}
    owned = defaultdict(list)
    claimed = set()
    for test in tests:
        declaration = test.line if suffix in ECMASCRIPT_LANGUAGES or suffix in JVM_LANGUAGES else test.start
        for site in dict.fromkeys((declaration, *test.ancestor_group_lines)):
            previous = site - 1
            while previous in preceding:
                comment = preceding[previous]
                owned[id(test)].append((comment.line, comment.text))
                claimed.add(comment)
                previous -= 1

    if suffix in ECMASCRIPT_LANGUAGES:
        # A test can register another test. Only the innermost callback owns a body note.
        for comment in comments:
            if comment not in claimed:
                for test in note_owners(path, tests, comment):
                    owned[id(test)].append((comment.line, comment.text))
        for test in tests:
            yield test, owned[id(test)]
    else:
        for test in tests:
            yield test, owned_notes(lines, test, comments, suffix, owned[id(test)])


def owned_notes(lines, test, comments, suffix, preceding):
    owned = [(comment.line, comment.text) for comment in comments
             if test.owns_inventory_comment(comment)
             or suffix in JVM_LANGUAGES and test.line <= comment.line < test.start]
    owned.extend(preceding)
    if suffix == '.py':
        try:
            tree = ast.parse(textwrap.dedent('\n'.join(lines[test.start - 1:test.end])))
            function = next(node for node in ast.walk(tree)
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
            if ast.get_docstring(function) is not None:
                node = function.body[0].value
                owned.extend((test.start + node.lineno - 1 + offset, line.strip())
                             for offset, line in enumerate(node.value.splitlines()))
        except (SyntaxError, StopIteration):
            pass
    return owned


def fault_note(note):
    note = note.strip()
    if not note.startswith('catches:'):
        return None
    description = note[len('catches:'):].strip()
    if not description:
        return None
    patch = None
    before, marker, after = description.rpartition('[patch:')
    if marker and before and before[-1].isspace() and after.endswith(']'):
        candidate = after[:-1].lstrip(' \t')
        if candidate and ']' not in candidate:
            description, patch = before.rstrip(), candidate
    return " ".join(description.split()), patch


def catches_notes(owned):
    return [(line, *fault) for line, note in owned
            if (fault := fault_note(note)) is not None]


def annotations(owned):
    why = tuple(reason for _, note in owned if (reason := rationale(note)) is not None)
    catches = tuple(description + (f" [patch: {patch}]" if patch else "")
                    for _, description, patch in catches_notes(owned))
    return why, catches

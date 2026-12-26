"""Rationale and fault annotations owned by Python, Dart and Rust test declarations."""

import ast
import textwrap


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


def owned_notes(lines, test, comments, suffix):
    owned = [(comment.line, comment.text) for comment in comments
             if test.owns_inventory_comment(comment)
             or suffix in {'.kt', '.kts', '.java'} and test.line <= comment.line < test.start]
    preceding = {comment.line: comment for comment in comments if comment.standalone}
    previous = (test.line if suffix in {'.kt', '.kts', '.java'} else test.start) - 1
    while previous in preceding:
        comment = preceding[previous]
        owned.append((comment.line, comment.text))
        previous -= 1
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
    elif suffix == '.dart':
        for group_line in test.ancestor_group_lines:
            previous = group_line - 2
            while previous + 1 in preceding:
                comment = preceding[previous + 1]
                owned.append((comment.line, comment.text))
                previous -= 1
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


def catches_notes(lines, test, comments, suffix):
    return [(line, *fault) for line, note in owned_notes(lines, test, comments, suffix)
            if (fault := fault_note(note)) is not None]


def annotations(lines, test, comments, suffix):
    owned = owned_notes(lines, test, comments, suffix)
    why = tuple(reason for _, note in owned if (reason := rationale(note)) is not None)
    catches = tuple(description + (f" [patch: {patch}]" if patch else "")
                    for _, description, patch in catches_notes(lines, test, comments, suffix))
    return why, catches

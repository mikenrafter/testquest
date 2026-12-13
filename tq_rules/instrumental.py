"""Validate temporary presentation-test metadata without exempting other lint rules."""

from datetime import date
from pathlib import Path

from .test_source import repository_root


RULE = "mis-categorized-test"
CANDIDATE = "instrumental-candidate"


def designated(path):
    return any(pair == ("test", "instrumental") or pair == ("tests", "instrumental")
               for pair in zip(path.parts, path.parts[1:]))


def markers(test, tests, comments):
    for comment in comments:
        if not comment.text.startswith("tq: instrumental"):
            continue
        if (comment.standalone and comment.line == 1
                or test.owns_inventory_comment(comment)
                or comment.standalone and comment.line == test.line - 1):
            yield comment.text


def marker_error(text, path, today):
    parts = text.split("·")
    if parts[0].strip() != "tq: instrumental":
        return "Use tq: instrumental with from:, to:, and golden: or golden-by: fields."
    fields = {}
    for part in parts[1:]:
        key, separator, value = part.strip().partition(":")
        if not separator or key in fields:
            return "Instrumental fields must have unique names and nonempty values."
        fields[key] = value.strip()
    if not all(fields.get(key) for key in ("from", "to")):
        return "Describe both from: and to: states."
    if fields["from"] == fields["to"]:
        return "The from: and to: states must describe different presentations."
    if golden := fields.get("golden"):
        root = repository_root(path.parent) or next(
            (parent.parent for parent in path.parents if parent.name in {"test", "tests"}), path.parent)
        target = (root / golden).resolve()
        if Path(golden).is_absolute() or not target.is_relative_to(root.resolve()):
            return "Use a repository-relative golden: path."
        if not target.is_file():
            return f"Golden does not exist: {golden}."
        return ""
    try:
        deadline = date.fromisoformat(fields.get("golden-by", ""))
    except ValueError:
        return "Link an existing golden: file or set golden-by: YYYY-MM-DD."
    if not 1 <= (deadline - today).days <= 14:
        return "golden-by: must be tomorrow through fourteen days out; otherwise link an existing golden:."
    return ""


def classify(path, tests, comments, *, today=None):
    """A file header covers its tests; an owned or adjacent marker covers one test.

    Golden existence is checked. Semantic coverage of the to-state still needs review.
    """
    today = today or date.today()
    for test in tests:
        notes = list(markers(test, tests, comments))
        in_directory = designated(path)
        if not notes and not in_directory:
            continue
        error = ""
        if not in_directory:
            error = "Move instrumental tests into test/instrumental/<pilot>/, splitting mixed assertions."
        elif len(notes) != 1:
            error = "Each test needs one instrumental marker with from:, to:, and golden: or golden-by:."
        else:
            error = marker_error(notes[0], path, today)
        if in_directory:
            test.issues[:] = [issue for issue in test.issues if issue[1] != CANDIDATE]
        if error:
            test.issues.append((test.line, RULE))
            if test.issue_messages is None:
                test.issue_messages = {}
            test.issue_messages[test.line, RULE] = "mis-categorized test: " + error

"""Presentation observations are candidates, not proof of temporary test intent."""

from .ast_grep import line
from .ast_grep_dart_syntax import calls, kind, unwrap
from .instrumental import CANDIDATE


FINDERS = {"text", "textContaining", "byTooltip", "byIcon", "bySemanticsLabel"}
GEOMETRY = {"getRect", "getSize", "getCenter", "getTopLeft", "getTopRight", "getBottomLeft", "getBottomRight"}
GOLDENS = {"matchesGoldenFile", "matchesReferenceImage"}


def presentation(file, nodes, seen=frozenset()):
    nodes = unwrap(nodes)
    if not nodes:
        return False
    # Resolve local aliases, including a Rect whose coordinates are compared later.
    if (binding := file.binding(nodes)) is not None:
        site = binding.node.range().start.index
        if site not in seen and presentation(file, binding.initializer, seen | {site}):
            return True
    for call in calls(nodes):
        if call.method in GEOMETRY:
            return True
        if call.method in FINDERS and call.name[-2:-1] == ("find",):
            prefix = call.name[:-1]
            if (file.binding(call.receiver) is None
                    and file.library_name(prefix, "package:flutter_test/") == "find"):
                return True
        if any(presentation(file, argument, seen) for argument in call.args):
            return True
    return False


def candidates(file, test, checks):
    for check in checks:
        source = check.file or file
        # Helper assertions in other files cannot safely inherit this test's classification.
        if source is not file:
            continue
        if check.matcher in GOLDENS or presentation(source, check.actual):
            # Callback nullability is interaction behavior, even when the widget was found by its label.
            actual = "".join(node.text() for node in check.actual)
            if actual.endswith((".onPressed", ".onTap", ".onChanged")):
                continue
            test.issues.append((line(check.node), CANDIDATE))

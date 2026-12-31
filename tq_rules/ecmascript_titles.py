"""Evaluate ECMAScript test titles, and decide which run-time names a title can select.

A title is a tuple of pieces: evaluated text, or None where only a run knows the text. A full title is a tuple
of `(pieces, each)`, outermost group first. `each` marks a title whose placeholders a table fills in.
"""

import re


ESCAPE = re.compile(r"\\(?:(\r\n|[\n\r\u2028\u2029])|x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|u\{([0-9A-Fa-f]+)\}"
                    r"|(0(?![0-9])|[^xu0-9]))")
CONTROLS = {"b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", "0": "\0"}
# The placeholders vitest documents, and every text that some vitest version may replace.
PLACEHOLDER = re.compile(r"(%[%sdifjoO#$]|\$\w+(?:\.\w+)*)")
REPLACEABLE = re.compile(r"%.?|\$[\w$.]+", re.DOTALL)

TEXT, INTEGER, SEPARATOR = object(), object(), object()
PATTERNS = {TEXT: ".*?", INTEGER: r"-?\d+", SEPARATOR: "(?: > | )"}
# The same tokens as (characters, repeated) steps. None is any character. Each accepts at least what PATTERNS does.
STEPS = {
    TEXT: ((None, True),),
    INTEGER: ((frozenset("-0123456789"), False), (frozenset("-0123456789"), True)),
    SEPARATOR: ((frozenset(" "), False), (frozenset(" >"), True)),
}


def evaluate(source):
    """Return the value of the text between a literal's quotes, or None for an escape modules do not allow."""
    def value(match):
        continuation, two, four, braced, character = match.groups()
        if continuation:
            return ""
        if digits := two or four or braced:
            return chr(int(digits, 16))
        return CONTROLS.get(character, character)

    if "\\" in ESCAPE.sub("", source):
        return None
    try:
        text = ESCAPE.sub(value, source)
    except (ValueError, OverflowError):
        return None
    # Python keeps two escaped halves of a surrogate pair apart.
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def literal_pieces(node):
    """Split a string or template literal at its substitutions."""
    source, start = node.text(), node.range().start.index
    pieces, position = [], 1
    for child in node.children():
        if child.kind() == "template_substitution":
            span = child.range()
            pieces += [evaluate(source[position:span.start.index - start]), None]
            position = span.end.index - start
    return (*pieces, evaluate(source[position:-1]))


def full_title(parts):
    """Return the title a runner receives, or None if only a run knows it or no command line can carry it."""
    if any(piece is None for pieces, _ in parts for piece in pieces):
        return None
    title = " ".join("".join(pieces) for pieces, _ in parts)
    return None if re.search("[\0\ud800-\udfff]", title) else title


def selecting_tokens(parts):
    """Read a known title as the names its own declaration gets."""
    tokens = []
    for pieces, each in parts:
        tokens.append(SEPARATOR)
        for index, text in enumerate(PLACEHOLDER.split("".join(pieces)) if each else pieces):
            if not each or index % 2 == 0:
                tokens.append(text)
            elif text == "%%":
                tokens.append("%")
            else:
                tokens.append(INTEGER if text in {"%i", "%#", "%$"} else TEXT)
    return tokens[1:]


def possible_tokens(parts):
    """Read any title as every name it may get. A None part stands for any groups, or no group."""
    tokens, previous = [], None
    for part in parts:
        if part is None:
            tokens.append(TEXT)
            continue
        if previous is not None:
            tokens.append(SEPARATOR)
        pieces, each = previous = part
        for piece in pieces:
            if piece is None:
                tokens.append(TEXT)
            elif each:
                for text in REPLACEABLE.split(piece):
                    tokens += [text, TEXT]
                # Vitest 3 appends the row's value when a percent sign is no placeholder.
                if "%" not in piece:
                    tokens.pop()
            else:
                tokens.append(piece)
    return tokens


def vitest_pattern(parts):
    """Match the entire title in both Vitest 3 (space) and 5 ( > )."""
    return "^" + "".join(PATTERNS.get(token) or re.escape(token) for token in selecting_tokens(parts)) + "$"


def steps(tokens):
    return [step for token in tokens
            for step in (STEPS.get(token) or [(frozenset(character), False) for character in token])]


def may_select(parts, other):
    """Whether the pattern for `parts` can match a name that the declaration titled `other` may get."""
    left, right = steps(selecting_tokens(parts)), steps(possible_tokens(other))
    pending, seen = [(0, 0)], set()
    while pending:
        site = i, j = pending.pop()
        if site in seen:
            continue
        seen.add(site)
        if site == (len(left), len(right)):
            return True
        if i < len(left) and left[i][1]:
            pending.append((i + 1, j))
        if j < len(right) and right[j][1]:
            pending.append((i, j + 1))
        if i < len(left) and j < len(right):
            (ours, repeat), (theirs, repeated) = left[i], right[j]
            if ours is None or theirs is None or ours & theirs:
                pending.append((i if repeat else i + 1, j if repeated else j + 1))
    return False

"""Evaluate ECMAScript test titles, and decide which run-time names a title can select.

A title is a tuple of pieces: evaluated text, or None where only a run knows the text. A full title is a tuple
of `(pieces, each)`, outermost group first. `each` marks a title whose placeholders a table fills in.
"""

from string import hexdigits


CONTROLS = {"b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", "0": "\0"}
REGEX_META = frozenset(r"\^$.*+?()[]{}|")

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
    result = []
    index = 0
    while index < len(source):
        character = source[index]
        index += 1
        if character != "\\":
            result.append(character)
            continue
        if index == len(source):
            return None
        escape = source[index]
        index += 1
        if escape in "\r\n\u2028\u2029":
            if escape == "\r" and source.startswith("\n", index):
                index += 1
        elif escape in "xu":
            braced = escape == "u" and source.startswith("{", index)
            if braced:
                index += 1
                end = source.find("}", index)
            else:
                end = index + (2 if escape == "x" else 4)
            if not index < end <= len(source):
                return None
            digits = source[index:end]
            if any(digit not in hexdigits for digit in digits):
                return None
            value = int(digits, 16)
            if value > 0x10FFFF:
                return None
            result.append(chr(value))
            index = end + int(braced)
        elif escape in "0123456789" and (escape != "0" or index < len(source) and source[index] in "0123456789"):
            return None
        else:
            result.append(CONTROLS.get(escape, escape))
    text = "".join(result)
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
    return None if any(c == "\0" or "\ud800" <= c <= "\udfff" for c in title) else title


def table_tokens(text, *, possible):
    """For our own title, expand documented placeholders. For a sibling, allow any plausible expansion."""
    start = index = 0
    while index < len(text):
        char = text[index]
        end = index + 1
        token = TEXT
        if char == "%":
            if end < len(text) and (possible or text[end] in "%sdifjoO#$"):
                if not possible:
                    if text[end] == "%":
                        token = "%"
                    elif text[end] in "i#$":
                        token = INTEGER
                end += 1
            elif not possible:
                index += 1
                continue
        elif char == "$":
            while end < len(text):
                if text[end].isalnum() or text[end] == "_" or possible and text[end] in ".$":
                    end += 1
                elif (end > index + 1 and text[end] == "." and end + 1 < len(text)
                      and (text[end + 1].isalnum() or text[end + 1] == "_")):
                    end += 1
                else:
                    break
            if end == index + 1:
                index += 1
                continue
        else:
            index += 1
            continue
        yield text[start:index]
        yield token
        start = index = end
    yield text[start:]
    # Vitest 3 may append the row's value when a percent sign is no placeholder.
    if possible and "%" in text:
        yield TEXT


def title_tokens(parts, *, possible):
    """A None part stands for any groups, or no group. A None piece stands for any text."""
    tokens = []
    previous = False
    for part in parts:
        if part is None:
            tokens.append(TEXT)
            continue
        if previous:
            tokens.append(SEPARATOR)
        previous = True
        pieces, each = part
        # A placeholder can straddle a concatenation, as in 'total %' + 's'.
        start = 0
        for end, piece in enumerate((*pieces, None)):
            if piece is not None:
                continue
            literal = "".join(pieces[start:end])
            tokens.extend(table_tokens(literal, possible=possible) if each else [literal])
            if end < len(pieces):
                tokens.append(TEXT)
            start = end + 1
    return tokens


def vitest_pattern(parts):
    """Match the entire title in both Vitest 3 (space) and 5 ( > )."""
    def pattern(token):
        if token in PATTERNS:
            return PATTERNS[token]
        return "".join("\\" + char if char in REGEX_META else char for char in token)

    return "^" + "".join(map(pattern, title_tokens(parts, possible=False))) + "$"


def steps(tokens):
    return [step for token in tokens
            for step in (STEPS.get(token) or [(frozenset(character), False) for character in token])]


def may_select(parts, other):
    """Whether the pattern for `parts` can match a name that the declaration titled `other` may get."""
    left, right = steps(title_tokens(parts, possible=False)), steps(title_tokens(other, possible=True))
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

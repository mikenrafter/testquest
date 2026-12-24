"""A small lexer for reading call shapes when no parser is available.

Strings stay atomic and comments disappear, so text inside either never looks
like code. An unterminated single-line string ends at its newline, which keeps
one misread quote from hiding the rest of the file.
"""

from typing import NamedTuple

from .ast_grep_languages import ECMASCRIPT_LANGUAGES


PAIRS = {"(": ")", "[": "]", "{": "}"}
OPERATORS = ("===", "!==", "==", "!=", ">=", "<=", "=>", "&&", "||", "::", "..")
NESTED_COMMENTS = {".rs", ".kt", ".kts", ".dart"}
INTERPOLATED = {".dart", ".kt", ".kts"}
# A slash after one of these words starts a regular expression, not a division.
REGEX_LEADERS = {"return", "typeof", "case", "in", "of", "void", "delete", "throw", "yield", "await"}


class Token(NamedTuple):
    text: str
    line: int
    column: int
    kind: str


class Call(NamedTuple):
    """A balanced call: `first` starts the dotted callee and `end` is the closing parenthesis."""

    name: str
    args: list
    first: int
    position: int
    end: int

    @property
    def method(self):
        return self.name.replace("::", ".").rsplit(".", 1)[-1]


def comment_end(text, pos, suffix):
    if suffix == ".py":
        if text[pos] != "#":
            return pos
        end = text.find("\n", pos)
        return len(text) if end < 0 else end
    if text.startswith("//", pos):
        end = text.find("\n", pos)
        return len(text) if end < 0 else end
    if not text.startswith("/*", pos):
        return pos
    depth, pos = 1, pos + 2
    while pos < len(text) and depth:
        if text.startswith("*/", pos):
            depth, pos = depth - 1, pos + 2
        elif suffix in NESTED_COMMENTS and text.startswith("/*", pos):
            depth, pos = depth + 1, pos + 2
        else:
            pos += 1
    return pos


def interpolation_end(text, pos, suffix):
    """The position after the brace that closes the interpolation whose body starts at `pos`."""
    depth = 1
    while pos < len(text) and depth:
        if text[pos] in "\"'`":
            pos = string_end(text, pos, suffix)
            continue
        depth += (text[pos] == "{") - (text[pos] == "}")
        pos += 1
    return pos


def string_end(text, pos, suffix, *, raw=False):
    quote = text[pos]
    triple = quote != "`" and suffix not in ECMASCRIPT_LANGUAGES and suffix != ".rs" and text.startswith(quote * 3, pos)
    delimiter = quote * 3 if triple else quote
    multiline = triple or quote == "`" or suffix in {".rs", ".py"}
    escapes = not raw and not (triple and suffix in {".kt", ".kts"})
    interpolated = not raw and (suffix in INTERPOLATED or quote == "`")
    pos += len(delimiter)
    while pos < len(text):
        if text[pos] == "\\" and escapes:
            pos += 2
        elif text.startswith(delimiter, pos):
            return pos + len(delimiter)
        elif text[pos] == "\n" and not multiline:
            return pos
        elif interpolated and text.startswith("${", pos):
            pos = interpolation_end(text, pos + 2, suffix)
        else:
            pos += 1
    return len(text)


def rust_quote_end(text, pos):
    """End a raw string or character literal; None leaves a lifetime or identifier to the caller."""
    if text[pos] == "'":
        if text.startswith("\\", pos + 1):
            end = text.find("'", pos + 3)
            return len(text) if end < 0 else end + 1
        return pos + 3 if text[pos + 2:pos + 3] == "'" else None
    start = pos + text.startswith("b", pos)
    if not text.startswith("r", start):
        return None
    quote = start + 1
    while text.startswith("#", quote):
        quote += 1
    if not text.startswith('"', quote):
        return None
    closing_quote = '"' + "#" * (quote - start - 1)
    end = text.find(closing_quote, quote + 1)
    return len(text) if end < 0 else end + len(closing_quote)


def regex_end(text, pos, previous):
    """End a JavaScript regular expression on its own line, or None when the slash divides."""
    if previous is not None and not (previous.text in REGEX_LEADERS or
                                     previous.kind == "op" and previous.text not in {")", "]", "}", "<"}):
        return None
    in_class, cursor = False, pos + 1
    while cursor < len(text) and text[cursor] != "\n":
        if text[cursor] == "\\":
            cursor += 1
        elif text[cursor] == "/" and not in_class:
            return cursor + 1
        else:
            in_class = text[cursor] == "[" or in_class and text[cursor] != "]"
        cursor += 1
    return None


def number_end(text, pos):
    while pos < len(text):
        fraction = text[pos] == "." and text[pos + 1:pos + 2].isdigit()
        if not (text[pos].isalnum() or text[pos] == "_" or fraction):
            break
        pos += 1
    return pos


def tokens(text, suffix):
    found = []
    pos, line, line_start = 0, 1, 0
    while pos < len(text):
        start, char = pos, text[pos]
        kind = "string"
        previous = found[-1] if found else None
        if char.isspace():
            pos, kind = pos + 1, None
        elif (end := comment_end(text, pos, suffix)) > pos:
            pos, kind = end, None
        elif suffix == ".rs" and char in "'br" and (end := rust_quote_end(text, pos)) is not None:
            pos = end
        elif suffix == ".rs" and char == "'":
            pos, kind = pos + 1, "op"
        elif char in "\"'`":
            raw = suffix == ".dart" and pos > 0 and text[pos - 1] == "r" and previous.text == "r"
            pos = string_end(text, pos, suffix, raw=raw)
        elif suffix in ECMASCRIPT_LANGUAGES and char == "/" and (
                end := regex_end(text, pos, previous)) is not None:
            pos = end
            kind = "regex"
        elif char.isalpha() or char in "_$":
            while pos < len(text) and (text[pos].isalnum() or text[pos] in "_$"):
                pos += 1
            kind = "word"
        elif char.isdigit():
            pos, kind = number_end(text, pos), "number"
        else:
            pos += next((len(operator) for operator in OPERATORS if text.startswith(operator, pos)), 1)
            kind = "op"
        lexeme = text[start:pos]
        if kind is not None:
            found.append(Token(lexeme, line, start - line_start, kind))
        if "\n" in lexeme:
            line += lexeme.count("\n")
            line_start = start + lexeme.rindex("\n") + 1
    return found


def code(token):
    """The token's text, or a blank for a literal that must not be read as syntax."""
    return token.text if token.kind in {"op", "word", "number"} else ""


def joined(items):
    return "".join(token.text for token in items)


def number(items):
    """The value of one numeric literal, ignoring separators and a type suffix."""
    if len(items) != 1 or items[0].kind != "number":
        return None
    digits = items[0].text.replace("_", "")
    while digits:
        try:
            return float(digits)
        except ValueError:
            digits = digits[:-1]
    return None


def blank(token):
    """Whether a string literal has no visible text."""
    return token.kind == "string" and not token.text.strip("'\"`").strip()


def closing(items, opening):
    """The index closing the bracket at `opening`, or None when brackets do not balance."""
    stack = []
    for index in range(opening, len(items)):
        text = code(items[index])
        if text in PAIRS:
            stack.append(PAIRS[text])
        elif text in {")", "]", "}"}:
            if not stack or stack.pop() != text:
                return None
            if not stack:
                return index
    return None


def split(items, separators):
    """Split at the given operators, leaving bracketed groups whole."""
    parts, start, index = [], 0, 0
    while index < len(items):
        text = code(items[index])
        if text in PAIRS:
            index = closing(items, index) or index
        elif text in separators:
            parts.append(items[start:index])
            start = index + 1
        index += 1
    parts.append(items[start:])
    return parts


def callee(items, position):
    pieces, first, cursor = [items[position].text], position, position - 1
    while cursor > 0 and code(items[cursor]) in {".", "::"}:
        separator, cursor = items[cursor].text, cursor - 1
        if code(items[cursor]) == ">":
            depth = 1
            while cursor > 0 and depth:
                cursor -= 1
                depth += (code(items[cursor]) == ">") - (code(items[cursor]) == "<")
            cursor -= 1
        if cursor < 0 or items[cursor].kind != "word":
            break
        pieces[:0] = [items[cursor].text, separator]
        first, cursor = cursor, cursor - 1
    return "".join(pieces), first


def generic_end(items, opening):
    """The index after a type argument list; a comparison returns `opening` unchanged."""
    depth = 0
    for index in range(opening, len(items)):
        text = code(items[index])
        depth += (text == "<") - (text == ">")
        if not depth:
            return index + 1
        if items[index].kind != "word" and text not in {"<", ">", ",", ".", "?", "[", "]", "::", "&", "'"}:
            break
    return opening


def calls(items):
    """Yield every balanced call in source order, macros and typed calls included."""
    for position, token in enumerate(items):
        if token.kind != "word":
            continue
        opening = position + 1
        if opening < len(items) and code(items[opening]) == "!":
            opening += 1
        if opening < len(items) and code(items[opening]) == "<":
            opening = generic_end(items, opening)
        if opening >= len(items) or code(items[opening]) != "(":
            continue
        end = closing(items, opening)
        if end is None:
            continue
        name, first = callee(items, position)
        args = [part for part in split(items[opening + 1:end], {","}) if part]
        yield Call(name, args, first, position, end)


def enclosing(items, position):
    """Indices of the brackets open at `position`, innermost first."""
    opened = []
    for index in range(position):
        text = code(items[index])
        if text in PAIRS:
            opened.append(index)
        elif text in {")", "]", "}"} and opened:
            opened.pop()
    return opened[::-1]

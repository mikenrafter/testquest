"""Predicate and recorder observations for C expression-style assertions."""

import operator
import re

from .ast_grep import shape, unwrap


COMPARISONS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, ">": operator.gt,
               "<=": operator.le, ">=": operator.ge}
REVERSED = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}
INTEGER = re.compile(r"(-?)(0[xX][a-fA-F0-9]+|0[0-7]*|[1-9][0-9]*)")


def spelling(node):
    return node.text() if node is not None else ""


def integer(node):
    node = unwrap(node)
    if node is None:
        return None
    if node.kind() in {"true", "false"}:
        return int(node.kind() == "true")
    if node.kind() != "number_literal" or not (match := INTEGER.fullmatch(node.text())):
        return None
    sign, digits = match.groups()
    base = 16 if digits.lower().startswith("0x") else 8 if digits.startswith("0") else 10
    # Small unsuffixed integers have portable signed semantics, unlike mixed-rank
    # comparisons and arithmetic on target-dependent values.
    if len(digits) > 8:
        return None
    value = int(digits, base)
    return (-value if sign else value) if value <= 32767 else None


def truth(node):
    node = unwrap(node)
    if node is None:
        return None
    if (value := integer(node)) is not None:
        return bool(value)
    op = spelling(node.field("operator"))
    if node.kind() == "unary_expression" and op == "!":
        value = truth(node.field("argument"))
        return None if value is None else not value
    if node.kind() != "binary_expression":
        return None
    left, right = (unwrap(node.field(side)) for side in ("left", "right"))
    if op in {"&&", "||"}:
        first, second = truth(left), truth(right)
        decisive = op == "||"
        if first is decisive or second is decisive:
            return decisive
        return not decisive if first is not None and second is not None else None
    if op in COMPARISONS:
        first, second = integer(left), integer(right)
        if first is not None and second is not None:
            return COMPARISONS[op](first, second)
        if (op in {"==", "!="} and left is not None and right is not None
                and left.kind() == right.kind() == "identifier" and left.text() == right.text()):
            return op == "=="
    return None


def zero(node):
    return integer(node) == 0 or spelling(unwrap(node)) in {"NULL", "nullptr"}


def subject(node):
    node = unwrap(node)
    if (node is not None and node.kind() in {"identifier", "call_expression", "field_expression",
                                             "subscript_expression", "pointer_expression"}
            and not zero(node)):
        return shape(node)
    return None


def observations(node):
    """Yield (detector, present) facts implied by a passing assertion."""
    node = unwrap(node)
    if node is None or truth(node) is not None:
        return
    op = spelling(node.field("operator"))
    if node.kind() == "unary_expression" and op == "!":
        argument = node.field("argument")
        if key := subject(argument):
            yield key, False
        return
    if node.kind() == "binary_expression":
        left, right = node.field("left"), node.field("right")
        if op == "&&":
            yield from observations(left)
            yield from observations(right)
            return
        if zero(left) or integer(left) is not None:
            left, right = right, left
            op = REVERSED.get(op, op)
        if key := subject(left):
            if zero(right) and op in {"==", "!=", ">"}:
                yield key, op != "=="
            elif (value := integer(right)) is not None and value > 0 and op in {"==", ">", ">="}:
                yield key, True
        return
    if key := subject(node):
        yield key, True

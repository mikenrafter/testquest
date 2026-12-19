"""Compare supported assertion oracles without treating additions as regressions."""

import ast
from collections import Counter
from dataclasses import dataclass
import re
import textwrap


@dataclass(frozen=True)
class Assertion:
    subject: str
    kind: str
    expected: str = ''
    tolerance: float = 0


def number(node, default=0):
    try:
        value = ast.literal_eval(node)
        return float(value) if type(value) in {int, float} else default
    except (ValueError, TypeError):
        return default


def python_oracle(subject, expected):
    if isinstance(expected, ast.Call) and ast.unparse(expected.func).endswith('approx'):
        center = expected.args[0] if expected.args else ast.Constant(None)
        options = {keyword.arg: keyword.value for keyword in expected.keywords}
        relative = number(options.get('rel'), 1e-6)
        absolute = number(options.get('abs'), 1e-12)
        if len(expected.args) > 1:
            relative = number(expected.args[1], 1e-6)
        if 'abs' in options and 'rel' not in options and len(expected.args) == 1:
            relative = 0
        return Assertion(subject, 'approx', ast.unparse(center),
                         max(absolute, abs(number(center)) * relative))
    if isinstance(expected, ast.Name) and expected.id in {'ANY', 'anything'}:
        return Assertion(subject, 'wildcard')
    return Assertion(subject, 'equal', ast.unparse(expected))


def python_subject(node):
    return ast.dump(node, include_attributes=False)


def python_checks(text):
    tree = ast.parse(textwrap.dedent(text))
    checks, lines, unknown, disabled = [], [], Counter(), False
    for node in sorted(ast.walk(tree), key=lambda node: (getattr(node, "lineno", 0),
                                                        getattr(node, "col_offset", 0))):
        oracle = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            disabled |= any(re.search(r'(?:pytest\.mark\.(?:skip|skipif|xfail)|unittest\.skip\w*)\b',
                                      ast.unparse(marker)) for marker in node.decorator_list)
        if isinstance(node, ast.Assert):
            predicate = node.test
            if isinstance(predicate, ast.Compare) and len(predicate.ops) == 1 and isinstance(predicate.ops[0], ast.Eq):
                oracle = python_oracle(python_subject(predicate.left), predicate.comparators[0])
            elif isinstance(predicate, ast.Compare):
                subject_node = (predicate.comparators[0]
                                if len(predicate.ops) == 1 and isinstance(predicate.ops[0], (ast.In, ast.NotIn))
                                else next((part for part in ast.walk(predicate)
                                           if isinstance(part, ast.Call)), predicate.left))
                subject = python_subject(subject_node)
                oracle = Assertion(subject, 'weak', ast.unparse(predicate))
            else:
                oracle = Assertion(python_subject(predicate), 'weak', ast.unparse(predicate))
        elif isinstance(node, ast.Call):
            method = getattr(node.func, 'attr', '')
            if method == 'skipTest':
                disabled = True
            elif method.startswith('assert'):
                args = node.args
                if method == 'assertEqual' and len(args) >= 2:
                    oracle = python_oracle(python_subject(args[0]), args[1])
                elif method == 'assertAlmostEqual' and len(args) >= 2:
                    options = {keyword.arg: keyword.value for keyword in node.keywords}
                    tolerance = (number(options['delta']) if 'delta' in options else
                                 10 ** -number(options.get('places', args[2] if len(args) > 2 else None), 7))
                    oracle = Assertion(python_subject(args[0]), 'approx', ast.unparse(args[1]), tolerance)
                elif method in {'assertIn', 'assertIsNotNone'} and args:
                    subject = args[1] if method == 'assertIn' and len(args) > 1 else args[0]
                    oracle = Assertion(python_subject(subject), 'weak', ast.unparse(node))
                else:
                    unknown[ast.dump(node, include_attributes=False)] += 1
        if oracle is not None:
            checks.append(oracle)
            lines.extend(textwrap.dedent(text).splitlines()[node.lineno - 1:node.end_lineno])
    return checks, lines, disabled, unknown


def arguments(text):
    """Split arguments at commas outside nested expressions and quoted strings."""
    depth, quote, escaped, start = 0, None, False, 0
    parts = []
    for index, char in enumerate(text):
        if quote:
            if char == quote and not escaped:
                quote = None
            escaped = char == '\\' and not escaped
            continue
        if char in "\"'":
            quote = char
        elif char in '([{<':
            depth += 1
        elif char in ')]}>':
            depth -= 1
        elif char == ',' and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return parts


def dart_checks(text):
    checks, lines, unknown = [], [], Counter()
    for match in re.finditer(r'\bexpect(?:Later)?\s*\(', text):
        start, depth, quote, escaped = match.end(), 1, None, False
        end = start
        while end < len(text) and depth:
            char = text[end]
            if quote:
                if char == quote and not escaped:
                    quote = None
                escaped = char == '\\' and not escaped
            elif char in "\"'":
                quote = char
            elif char == '(':
                depth += 1
            elif char == ')':
                depth -= 1
            end += 1
        args = arguments(text[start:end - 1])
        if len(args) < 2:
            unknown[re.sub(r'\s+', ' ', text[match.start():end]).strip()] += 1
            continue
        subject, target = args[:2]
        if target.startswith('equals('):
            oracle = Assertion(subject, 'equal', target[7:-1].strip())
        elif target.startswith('closeTo('):
            values = arguments(target[8:-1])
            try:
                oracle = Assertion(subject, 'approx', values[0], float(values[1]))
            except (ValueError, IndexError):
                unknown[re.sub(r'\s+', ' ', text[match.start():end]).strip()] += 1
                continue
        elif target == 'anything' or target.startswith('isA<'):
            oracle = Assertion(subject, 'wildcard')
        elif target in {'isNotNull', 'isNull', 'isTrue', 'isFalse'} or target.startswith(('contains(', 'inInclusiveRange(')):
            oracle = Assertion(subject, 'weak', target)
        elif re.fullmatch(r"(?:-?\d+(?:\.\d+)?|true|false|null|'[^']*'|\"[^\"]*\")", target):
            oracle = Assertion(subject, 'equal', target)
        else:
            unknown[re.sub(r'\s+', ' ', text[match.start():end]).strip()] += 1
            continue
        checks.append(oracle)
        first = text.rfind('\n', 0, match.start()) + 1
        last = text.find('\n', end)
        lines.extend(text[first:last if last >= 0 else len(text)].splitlines())
    disabled = bool(re.search(r"\bskip\s*:\s*(?:true\b|'[^']+'|\"[^\"]+\")", text))
    return checks, lines, disabled, unknown


def at_least_as_strong(old, new):
    if old == new:
        return True
    if old.subject != new.subject:
        return False
    if old.kind in {'weak', 'wildcard'} and new.kind == 'equal':
        return True
    if old.kind == 'approx' and new.kind in {'equal', 'approx'} and old.expected == new.expected:
        return new.tolerance <= old.tolerance
    return False


def regression(before, after, suffix, *, old_disabled=False, new_disabled=False):
    parser = python_checks if suffix == '.py' else dart_checks
    try:
        old, old_lines, old_skip, old_unknown = parser(before)
        new, new_lines, new_skip, new_unknown = parser(after)
    except SyntaxError:
        return False, True, [], []
    available = Counter(new)
    missing = []
    for check in old:
        if available[check]:
            available[check] -= 1
        else:
            missing.append(check)
    inconclusive = bool(old_unknown - new_unknown)
    weakened = (new_skip or new_disabled) and not (old_skip or old_disabled)
    for check in missing:
        replacement = next((candidate for candidate in available
                            if available[candidate] and at_least_as_strong(check, candidate)), None)
        if replacement:
            available[replacement] -= 1
        else:
            candidates = [candidate for candidate in available if available[candidate]]
            same_subject = [candidate for candidate in candidates if candidate.subject == check.subject]
            weaker = next((candidate for candidate in same_subject
                           if check.kind == 'equal' and candidate.kind in {'weak', 'wildcard', 'approx'}
                           or check.kind == 'approx' and candidate.kind == 'approx'
                           and check.expected == candidate.expected and candidate.tolerance > check.tolerance), None)
            if weaker is not None:
                available[weaker] -= 1
                weakened = True
            elif not (new_unknown - old_unknown):
                weakened = True
            else:
                inconclusive = True
    return weakened, inconclusive, old_lines, new_lines

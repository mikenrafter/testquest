"""Test evidence derived from ast-grep nodes for both supported languages."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
from math import comb, prod
import operator
import tokenize
import tomllib

from . import ast_grep_micro as micro, lint
from .ast_grep import (
    Expansion,
    CALLS, COMMENTS, FUNCTIONS, MEMBERS, NAMES, RUST_ASSERTIONS, SCOPES, Call, Syntax,
    attribute_name, attributes, children, line, location, macro_name, macro_tree, namespace,
    offset, opposite, parts, query, rust_imports, shape, split_operands, syntax_errors, unwrap,
)
from .source import Test, project_root


UNKNOWN = lint.UNKNOWN
FAILURES = {"panic", "unreachable", "todo", "unimplemented"}
RECORDING = {"append", "push", "extend", "insert", "add", "set"}
SHRINKING = {"clear", "drain", "pop", "pop_front", "pop_back", "retain", "remove",
             "truncate", "discard", "difference_update", "intersection_update", "take", "shutdown",
             "detach_all", "join_all"}
RUST_NUMERIC_SUFFIXES = ("f32", "f64", "usize", "isize", *(
    prefix + size for prefix in ("u", "i") for size in ("128", "64", "32", "16", "8")
))
COMPARISONS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
               ">": operator.gt, ">=": operator.ge}
REVERSE_COMPARISON = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}
PYTHON_PREDICATES = {
    "assertEqual": "==", "assertEquals": "==", "assertNotEqual": "!=", "assertNotEquals": "!=",
    "assertGreater": ">", "assertGreaterEqual": ">=", "assertLess": "<", "assertLessEqual": "<=",
    "assertIs": "is", "assertIsNot": "is not", "assertListEqual": "==", "assertTupleEqual": "==",
}


def literal(syntax, node):
    node = unwrap(node)
    if node is None:
        return UNKNOWN
    kind = node.kind()
    if kind in {"boolean_literal", "true", "false"}:
        return node.text().lower() == "true"
    if kind in {"none", "unit_expression"}:
        return None if kind == "none" else ()
    if kind in {"integer_literal", "integer", "float_literal", "float"}:
        number = node.text().replace("_", "")
        suffix = ""
        if syntax.language == "rust":
            suffix = next((suffix for suffix in RUST_NUMERIC_SUFFIXES if number.endswith(suffix)
                           and not (suffix.startswith("f") and number.startswith("0x"))), "")
            number = number.removesuffix(suffix)
        try:
            value = (float(number) if kind in {"float", "float_literal"} or suffix.startswith("f")
                     else int(number, 0) if number.startswith(("0x", "0o", "0b")) else int(number))
        except ValueError:
            return UNKNOWN
        return lint.SuffixedNumber(value, suffix) if suffix else value
    if kind in {"unary_expression", "unary_operator"} and node.children()[0].text() in {"-", "+"}:
        value = literal(syntax, children(node)[0])
        sign = -1 if node.children()[0].text() == "-" else 1
        if type(value) in {float, int}:
            return value * sign
        if isinstance(value, lint.SuffixedNumber):
            return lint.SuffixedNumber(value.value * sign, value.suffix)
    if kind in {"string", "string_literal", "raw_string_literal", "char_literal"}:
        text = node.text()
        if kind == "raw_string_literal":
            return text[text.index('"') + 1:text.rindex('"')]
        quote = next((index for index, char in enumerate(text) if char in {"'", '"'}), None)
        if quote is not None and not any(char in text[:quote].lower() for char in "ft"):
            delimiter = text[quote] * (3 if text[quote:quote + 3] == text[quote] * 3 else 1)
            content = text[quote + len(delimiter):-len(delimiter)]
            if "\\" not in content or "r" in text[:quote].lower():
                return content.encode() if text[:quote].lower() == "b" else content
    if kind in {"tuple", "list", "array_expression", "tuple_expression", "dictionary", "set"}:
        if any(child.kind() == ";" for child in node.children()):
            return UNKNOWN
        values = [literal(syntax, child) for child in children(node)]
        if UNKNOWN not in values:
            if kind == "dictionary":
                return {} if not values else UNKNOWN
            return tuple(values) if kind in {"tuple", "tuple_expression"} else values
    if kind == "macro_invocation" and macro_name(node) == ("vec",):
        args = syntax.macro_arguments(node)
        if args or node.text().endswith(("[]", "()", "{}")):
            values = [literal(syntax, child) for child in args]
            if UNKNOWN not in values:
                return values
    return UNKNOWN


def rust_numeric_value(value):
    return value.value if isinstance(value, lint.SuffixedNumber) else value


def tri_truth(syntax, node, known=None):
    node = unwrap(node)
    value = literal(syntax, node)
    if value is UNKNOWN and known is not None:
        value = known(node)
    if type(value) is bool or syntax.language == "python" and value is not UNKNOWN:
        return bool(value)
    negated = opposite(node)
    if negated is not None:
        result = tri_truth(syntax, negated, known)
        return UNKNOWN if result is UNKNOWN else not result
    operator, left, right = split_operands(node)
    if operator in {"&&", "||", "and", "or"}:
        first, second = (tri_truth(syntax, child, known) for child in (left, right))
        decisive = operator in {"||", "or"}
        if decisive in (first, second):
            return decisive
        if UNKNOWN not in (first, second):
            return not decisive
    if operator in {"==", "!=", "is", "is not"}:
        first, second = (literal(syntax, child) for child in (left, right))
        if known is not None:
            first = known(left) if first is UNKNOWN else first
            second = known(right) if second is UNKNOWN else second
        if UNKNOWN not in (first, second):
            if operator in {"==", "!="}:
                if syntax.language == "rust":
                    first, second = rust_numeric_value(first), rust_numeric_value(second)
                return (first == second) == (operator == "==")
            if first is None or second is None or type(first) is bool or type(second) is bool:
                return (first is second) == (operator == "is")
    return UNKNOWN


@dataclass
class Check:
    source: object
    syntax: Syntax
    kind: str
    predicate: object = None
    operator: str = ""
    left: object = None
    right: object = None
    guarded: bool = False
    outcome: bool = True
    reachability: bool = True

    @property
    def location(self):
        return self.syntax.absolute(self.source)

    def truth(self, known=None):
        if self.predicate is not None:
            value = tri_truth(self.syntax, self.predicate, known)
            return not value if self.kind == "assertFalse" and value is not UNKNOWN else value
        if self.operator in {"==", "!="}:
            first, second = (literal(self.syntax, child) for child in (self.left, self.right))
            if known is not None:
                first = known(self.left) if first is UNKNOWN else first
                second = known(self.right) if second is UNKNOWN else second
            if UNKNOWN not in (first, second):
                if self.syntax.language == "rust":
                    first, second = rust_numeric_value(first), rust_numeric_value(second)
                return (first == second) == (self.operator == "==")
        return UNKNOWN


def check_call(syntax, node, call):
    method = call.method
    args = call.arguments
    if method in RUST_ASSERTIONS and call.macro:
        if method.endswith(("_eq", "_ne")) and len(args) >= 2:
            operator = "==" if method.endswith("_eq") else "!="
            return Check(node, syntax, method, operator=operator, left=args[0], right=args[1])
        predicate = args[0] if args and not method.endswith(("_eq", "_ne", "_matches")) else None
    elif method in PYTHON_PREDICATES and not call.macro:
        operator = PYTHON_PREDICATES[method]
        slots = {}
        position = 0
        for arg in args:
            if arg.kind() == "keyword_argument":
                slots[child_text(arg.field("name"))] = arg.field("value")
            else:
                slots[position] = arg
                position += 1
        return Check(node, syntax, method, operator=operator,
                     left=slots.get(0, slots.get("first")), right=slots.get(1, slots.get("second")))
    else:
        predicate = args[0] if args and method in {"assertTrue", "assertFalse", "assert_"} else None
    return Check(node, syntax, method, predicate, *split_operands(predicate))


def child_text(node):
    return node.text() if node is not None else ""


def function_name(node):
    return child_text(node.field("name")).removeprefix("r#")


def body_of(node):
    return node.field("body")


def direct_statements(body):
    for node in children(body):
        if node.kind() == "expression_statement":
            yield from children(node)
        else:
            yield node


def binding(node):
    if node.kind() in {"assignment", "augmented_assignment", "assignment_expression",
                       "compound_assignment_expr", "let_declaration", "const_item", "static_item"}:
        target = node.field("left") or node.field("pattern") or node.field("name")
        value = node.field("right") or node.field("value")
        return parts(target), value
    return (), None


def integer(syntax, node):
    value = literal(syntax, node)
    if isinstance(value, lint.SuffixedNumber):
        value = value.value
    return value if type(value) is int else None


def range_size(start, stop, step=1):
    if step == 0:
        return None
    distance = (stop - start) * (1 if step > 0 else -1)
    return max(0, (distance + abs(step) - 1) // abs(step))


@dataclass
class RecorderUse:
    kind: str
    closures: tuple
    site: int
    node: object
    operation_site: int
    producer: tuple | None = None


@dataclass
class RecorderWrite:
    targets: set[int]
    operation: object
    producer: tuple | None = None
    reads: bool = False


@dataclass(frozen=True)
class RecorderBinding:
    declaration: int
    mutable_alias: bool = False


@dataclass
class RustRecorder:
    kind: str
    closure_depth: int
    uses: list[RecorderUse] = field(default_factory=list)

    def unobserved_callback(self):
        """A callback write is unobserved when no check reads it and every read lies inside the writing operation."""
        if any(use.kind == "check" for use in self.uses):
            return None
        reads = [use for use in self.uses if use.kind == "read"]
        for use in self.uses:
            if use.kind != "write" or not use.closures:
                continue
            start = use.operation_site
            stop = start + use.node.range().end.index - offset(use.node)
            if not any(not start <= read.site < stop for read in reads):
                return use.site
        return None


def local_pattern_names(pattern):
    if pattern is None:
        return
    kind = pattern.kind()
    if kind in {"identifier", "shorthand_field_identifier"}:
        yield pattern.text().removeprefix("r#")
    elif kind == "field_pattern":
        yield from local_pattern_names(pattern.field("pattern") or pattern.field("name"))
    elif kind == "parameter":
        yield from local_pattern_names(pattern.field("pattern"))
    elif kind in {"tuple_pattern", "slice_pattern", "mut_pattern", "ref_pattern",
                  "reference_pattern", "captured_pattern", "or_pattern", "struct_pattern",
                  "tuple_struct_pattern", "match_pattern"}:
        for child in children(pattern):
            if child != pattern.field("type") and child != pattern.field("condition"):
                yield from local_pattern_names(child)


def recorder_identifier(node):
    node = unwrap(node)
    if node is not None and node.kind() == "reference_expression":
        node = unwrap(node.field("value"))
    return node if node is not None and node.kind() == "identifier" else None


def recorder_initializers(pattern, value):
    if pattern is None or value is None:
        return
    if pattern.kind() == "identifier":
        yield pattern, value
    elif pattern.kind() == "mut_pattern":
        for child in children(pattern):
            yield from recorder_initializers(child, value)
    elif pattern.kind() == "tuple_pattern" and value.kind() == "tuple_expression":
        targets, values = children(pattern), children(value)
        if len(targets) == len(values):
            for target, initializer in zip(targets, values):
                yield from recorder_initializers(target, initializer)


def assignment_targets(node):
    node = unwrap(node)
    if node is None:
        return
    if node.kind() == "identifier":
        yield node
    elif node.kind() in {"array_expression", "tuple_expression"}:
        for child in children(node):
            yield from assignment_targets(child)
    elif node.kind() in {"field_expression", "index_expression"}:
        yield from assignment_targets(children(node)[0])
    elif node.kind() == "unary_expression" and node.children()[0].kind() == "*":
        yield from assignment_targets(children(node)[0])


def mutable_reference(node):
    node = unwrap(node)
    return node is not None and node.kind() == "reference_expression" and any(
        child.kind() == "mutable_specifier" for child in children(node)
    )


def format_captures(call):
    if call.name[:-1] not in {(), ("std",), ("core",)}:
        return ()
    if call.method in {"format", "format_args", "print", "println", "eprint", "eprintln"}:
        slot = 0
    elif call.method in {"write", "writeln"}:
        slot = 1
    else:
        return ()
    if len(call.arguments) <= slot:
        return ()
    template = call.arguments[slot]
    if template.kind() not in {"string_literal", "raw_string_literal"}:
        return ()
    supplied = {parts(arg.field("left")) for arg in call.arguments[slot + 1:]
                if arg.kind() == "assignment_expression"}
    captures = []
    text = template.text()
    cursor = 0
    while (opening := text.find("{", cursor)) >= 0:
        cursor = opening + 1
        if text.startswith("{{", opening):
            cursor += 1
            continue
        closing = text.find("}", cursor)
        if closing < 0:
            break
        name = text[cursor:closing].partition(":")[0]
        if name.isidentifier() and (name,) not in supplied:
            captures.append((name, template))
        cursor = closing + 1
    return captures


def consumes_call_result(node):
    parent = node.parent()
    while parent is not None and parent.kind() in {"parenthesized_expression", "block"}:
        parent = parent.parent()
    return parent is not None and parent.kind() not in {"expression_statement", "closure_expression"}


class RustRecorderUses:
    """Resolve local recorder uses by source position across macro argument trees."""

    def __init__(self, flow):
        self.flow = flow
        self.recorders = {}
        self.identities = {}
        self.checks = set()
        for check in flow.checks:
            syntax = self.operand_syntax(check)
            expressions = (check.predicate, check.left, check.right)
            if check.outcome and check.source.kind() == "call_expression":
                expressions = (*expressions, *syntax.call(check.source).arguments)
            for expression in expressions:
                if expression is not None:
                    start = syntax.absolute(expression)
                    self.checks.add((start, start + expression.range().end.index - offset(expression)))
        self.visit(flow.syntax, flow.body, {})

    @staticmethod
    def operand_syntax(check):
        if check.source.kind() == "macro_invocation":
            args = check.syntax.macro_arguments(check.source)
            if isinstance(args, Expansion):
                return args.syntax
        return check.syntax

    def identity(self, syntax, node):
        identifier = recorder_identifier(node)
        return self.identities.get(syntax.absolute(identifier)) if identifier is not None else None

    def visit(self, syntax, node, scope, closures=(), call_site=None, macro_site=None,
              check=None, write=None):
        if node is None:
            return
        kind = node.kind()
        position = syntax.absolute(node)
        if (position, position + node.range().end.index - offset(node)) in self.checks:
            check = closures

        def visit(child, bindings=scope, *, closures=closures, call_site=call_site, check=check, write=write):
            self.visit(syntax, child, bindings, closures, call_site, macro_site, check, write)

        if kind == "identifier":
            local = scope.get(node.text().removeprefix("r#"))
            if local is None:
                return
            self.identities[position] = local.declaration
            recorder = self.recorders[local.declaration]
            chain = tuple(closure for closure, _ in closures[recorder.closure_depth:])
            if write is not None and position in write.targets:
                site = closures[-1][1] if chain and closures[-1][1] is not None else position
                recorder.uses.append(RecorderUse("write", chain, site, write.operation,
                                                 syntax.absolute(write.operation), write.producer))
                if write.producer is None or not (write.reads or check == closures):
                    return
            recorder.uses.append(RecorderUse("check" if check == closures else "read", chain,
                                             position, node, position))
        elif kind == "block":
            bindings = scope.copy()
            for child in children(node):
                visit(child, bindings)
        elif kind in {"let_declaration", "let_condition"}:
            value = node.field("value")
            pattern = node.field("pattern")
            visit(value)
            visit(node.field("alternative"))
            scope.update(dict.fromkeys(local_pattern_names(pattern)))
            if kind == "let_declaration":
                for identifier, initializer in recorder_initializers(pattern, value):
                    name = identifier.text().removeprefix("r#")
                    if recorder_kind := self.flow.recorder_kind(syntax, initializer):
                        declaration = syntax.absolute(identifier)
                        scope[name] = RecorderBinding(declaration)
                        self.recorders[declaration] = RustRecorder(recorder_kind, len(closures))
                    elif mutable_reference(initializer) and (identity := self.identity(syntax, initializer)) is not None:
                        scope[name] = RecorderBinding(identity, mutable_alias=True)
        elif kind == "closure_expression":
            bindings = scope.copy()
            parameters = node.field("parameters")
            for parameter in children(parameters) if parameters is not None else ():
                bindings.update(dict.fromkeys(local_pattern_names(parameter)))
            callback_site = macro_site if macro_site is not None else call_site
            visit(node.field("body"), bindings, closures=(*closures, (position, callback_site)),
                  call_site=None)
        elif kind in {"for_expression", "match_arm"}:
            pattern = node.field("pattern")
            bindings = scope | dict.fromkeys(local_pattern_names(pattern))
            if kind == "for_expression":
                visit(node.field("value"))
                visit(node.field("body"), bindings)
            else:
                visit(pattern.field("condition") if pattern is not None else None, bindings)
                visit(node.field("value"), bindings)
        elif kind in {"if_expression", "while_expression"}:
            bindings = scope.copy()
            visit(node.field("condition"), bindings)
            visit(node.field("consequence") or node.field("body"), bindings)
            visit(node.field("alternative"))
        elif kind in {"assignment_expression", "compound_assignment_expr"}:
            left = node.field("left")
            targets = {syntax.absolute(target) for target in assignment_targets(left)}
            visit(left, write=RecorderWrite(targets, node))
            visit(node.field("right"))
        elif kind == "call_expression":
            call = syntax.call(node)
            target = recorder_identifier(call.receiver) if call.method in RECORDING else None
            visit(node.field("function"), call_site=position,
                  write=RecorderWrite({syntax.absolute(target)}, node) if target is not None else None)
            for slot, arg in enumerate(call.arguments):
                target = recorder_identifier(arg)
                argument_write = None
                if target is not None:
                    local = scope.get(target.text().removeprefix("r#"))
                    if local is not None and (mutable_reference(arg) or local.mutable_alias):
                        owner = self.flow.receiver_owner(call.receiver, position)
                        callee = (*owner, call.method) if owner else call.name
                        producer = self.flow.file.resolve_function(callee, self.flow.scope) or callee
                        helper_call = Call(callee, call.arguments, call.receiver)
                        _, checks = self.flow.file.check_call(helper_call, self.flow.scope)
                        argument_write = RecorderWrite({syntax.absolute(target)}, node, (producer, slot, "mut"),
                                                       reads=checks or consumes_call_result(node))
                visit(arg, call_site=position, write=argument_write)
        elif kind == "macro_invocation":
            call = syntax.call(node)
            if isinstance(call.arguments, Expansion):
                for name, template in format_captures(call):
                    if (local := scope.get(name)) is not None:
                        recorder = self.recorders[local.declaration]
                        chain = tuple(closure for closure, _ in closures[recorder.closure_depth:])
                        kind = "check" if check == closures else "read"
                        recorder.uses.append(RecorderUse(kind, chain, position, template, position))
                operand_count = 2 if call.method.endswith(("_eq", "_ne")) else 1
                for index, arg in enumerate(call.arguments):
                    argument_check = closures if call.method in RUST_ASSERTIONS and index < operand_count else check
                    self.visit(call.arguments.syntax, arg, scope.copy(), closures, call_site,
                               macro_site if macro_site is not None else position, argument_check)
            else:
                visit(macro_tree(node), check=closures if call.method in RUST_ASSERTIONS else check)
        elif kind not in {"function_item", "const_item", "static_item", "scoped_identifier",
                          "scoped_type_identifier", "macro_definition", "use_declaration"}:
            for child in children(node):
                visit(child)


class Flow:
    """Record checks and prove when execution cannot skip all of them."""

    def __init__(self, file, syntax, body, scope, initial=(), row_bindings=None):
        self.file = file
        self.syntax = syntax
        self.body = body
        self.scope = scope
        self.call_kinds = ("call",) if syntax.language == "python" else ("call_expression", "macro_invocation")
        self.bindings = defaultdict(list)
        self.writes = defaultdict(list)
        self.calls = []
        self.checks = []
        self.loops = []
        self.alias_changes = defaultdict(list)
        self.recorder_changes = defaultdict(list)
        self.recorder_escapes = None
        self.collection_growth = defaultdict(list)
        strategy_entries = []
        param_values = {}
        param_rows = ()
        param_sizes = {}
        for key, val in initial:
            if key == "__params__":
                param_values = val
            elif key == "__param_rows__":
                param_rows = val
            elif key == "__sizes__":
                param_sizes = val
            else:
                strategy_entries.append((key, val))
        self.strategies = dict(strategy_entries)
        self.param_values = param_values
        self.param_rows = param_rows
        self.row_bindings = row_bindings or {}
        self.checked_early_exits = set()
        self.with_spans = []
        self.param_sizes = param_sizes
        self.loop_values = {}
        self.loop_ranges = {}
        self.loop_bounds = {}
        self.false_unless_checked = set()
        self.some_unless_checked = set()
        self.checked_collections = {}
        self.vector_collections = set()
        self.active_closures = set()
        self.reaching_facts = None

    def record(self, check):
        check.loop_values = dict(self.loop_values)
        self.checks.append(check)
        if check.reachability and not check.guarded:
            predicate = unwrap(check.predicate)
            if predicate is not None and predicate.kind() in CALLS:
                call = self.syntax.call(predicate)
                if call.method == "contains" and call.receiver is not None:
                    for source in self.positive_sources(call.receiver, check.location):
                        name = parts(source)
                        if any(site < check.location for site, _ in self.bindings.get(name, ())):
                            self.checked_collections[name] = check.location
            return True
        return False

    def conditional(self, node):
        start = len(self.checks)
        self.isolated(node)
        for check in self.checks[start:]:
            check.guarded = True
        return False

    def isolated(self, node):
        growth = {name: list(sites) for name, sites in self.collection_growth.items()}
        checked = self.checked_collections.copy()
        loop_values = self.loop_values
        reaches_check = self.visit(node)
        self.collection_growth = defaultdict(list, growth)
        self.checked_collections = checked
        self.loop_values = loop_values
        return reaches_check

    def known_value(self, node, seen=frozenset(), *, minimum=False):
        node = unwrap(node)
        number = integer(self.syntax, node)
        if number is not None:
            return number
        if node is not None and node.kind() in CALLS:
            call = self.syntax.call(node)
            if call.method == "len":
                receiver = call.receiver or (call.arguments[0] if len(call.arguments) == 1 else None)
                if self.syntax.language == "rust":
                    source = self.resolve(parts(receiver), self.syntax.absolute(node)) or receiver
                    if isinstance(text := literal(self.syntax, source), str):
                        return len(text.encode())
                return self.size(receiver, exact=not minimum, seen=seen)
        name = parts(node)
        if self.syntax.language == "python" and name:
            if len(name) == 1 and name[0] in self.row_bindings:
                return self.known_value(self.row_bindings[name[0]], seen, minimum=minimum)
            if self.file.python_import(name, self.scope) in {
                    ("pickle", "HIGHEST_PROTOCOL"), ("pickle", "DEFAULT_PROTOCOL")}:
                return 5 if name[-1] == "HIGHEST_PROTOCOL" else 3
        if minimum and name in self.loop_ranges:
            return self.loop_ranges[name].start
        if name and name not in seen and (value := self.resolve(name, self.syntax.absolute(node))) is not None:
            return self.known_value(value, seen | {name}, minimum=minimum)
        operator, left, right = split_operands(node)
        if operator in {"+", "-", "*", "/", "//"}:
            first = self.known_value(left, seen, minimum=minimum and operator == "+")
            second = self.known_value(right, seen)
            if first is not None and second is not None:
                if operator in {"/", "//"}:
                    if second and (operator == "//" or self.syntax.language == "rust"):
                        quotient = abs(first) // abs(second)
                        return -quotient if (first < 0) != (second < 0) else quotient
                    return None
                return {"+": first + second, "-": first - second, "*": first * second}[operator]
        return None

    def _is_nonneg_rust(self, node):
        node = unwrap(node)
        if node is None or self.syntax.language != "rust":
            return False
        if (val := integer(self.syntax, node)) is not None:
            return val >= 0
        if node.kind() in CALLS and self.syntax.call(node).method == "len":
            return True
        name = parts(node)
        if name in self.loop_bounds and self.loop_bounds[name][0] >= 0:
            return True
        return False

    def _inclusive_range_nonempty(self, low_node, high_node, lower):
        if self.syntax.language != "rust":
            return False
        if lower is not None and lower >= 0 and self._is_nonneg_rust(high_node):
            return True
        lname = parts(low_node)
        if lname in self.loop_bounds:
            _, upper_shape = self.loop_bounds[lname]
            if upper_shape is not None and upper_shape == shape(high_node):
                return True
        return False

    def _infinite_iterator(self, node, *, before=None, seen=frozenset()):
        node = unwrap(node)
        if node is None or self.syntax.language != "rust":
            return False
        if node.kind() == "range_expression":
            bounds = children(node)
            return len(bounds) == 1 and any(c.kind() == ".." for c in node.children())
        if node.kind() in CALLS:
            call = self.syntax.call(node)
            if call.method in {"sample_iter", "repeat", "repeat_with"}:
                return True
            if call.method == "cycle":
                return bool(self.size(call.receiver, before=before, seen=seen))
        return False

    def _helper_param_sizes(self, function, args, *, before=None, seen=frozenset(), exact=False):
        parameters = function.field("parameters")
        if parameters is None or not args:
            return {}
        names = []
        for param in children(parameters):
            pattern = param.field("pattern") or param
            pname = parts(pattern)
            names.append(pname[0] if len(pname) == 1 else None)
        sizes = {}
        for pname, arg in zip(names, args):
            if pname is not None:
                val = self.size(arg, before=before, exact=exact, seen=seen)
                if val is not None:
                    sizes[pname] = val
        return sizes

    def resolve(self, name, before):
        if len(name) == 1 and name[0] in self.row_bindings:
            return self.row_bindings[name[0]]
        entries = self.bindings.get(name, ())
        if entries:
            value = next((value for site, value in reversed(entries) if site < before), None)
            return value
        return self.file.constant(name, self.scope)

    def size(self, node, *, before=None, seen=frozenset(), exact=False):
        node = unwrap(node)
        if node is None:
            return None
        if before is None:
            before = self.syntax.absolute(node)
        kind = node.kind()
        elements = children(node)
        if kind in {"reference_expression", "dereference_expression"} and elements:
            return self.size(elements[-1], before=before, seen=seen, exact=exact)
        if kind in {"list", "tuple", "set", "dictionary", "array_expression", "tuple_expression"}:
            if any(child.kind() in {"list_splat", "dictionary_splat"} for child in elements):
                return None if exact else sum(
                    child.kind() not in {"list_splat", "dictionary_splat"} for child in elements)
            if kind in {"set", "dictionary"}:
                keys = [literal(self.syntax, child.field("key") if kind == "dictionary" else child)
                        for child in elements]
                if all(type(key) in {int, bool, str, bytes} for key in keys):
                    return len(set(keys))
                return None if exact else int(bool(elements))
            if any(child.kind() == ";" for child in node.children()):
                return self.known_value(elements[-1])
            return len(elements)
        value = literal(self.syntax, node)
        if isinstance(value, (str, bytes)):
            return len(value)
        if self.syntax.language == "rust" and kind == "string_literal" and node.text().startswith('b"'):
            payload = node.text()[2:-1]
            while payload.startswith(("\\\n", "\\\r\n")):
                payload = payload[payload.index("\n") + 1:].lstrip()
            return 0 if not payload else None if exact else 1
        if kind == "list_comprehension":
            clauses = children(node)[1:]
            if all(clause.kind() == "for_in_clause" for clause in clauses):
                sizes = [self.size(clause.field("right"), before=before, exact=exact, seen=seen)
                         for clause in clauses]
                return prod(sizes) if None not in sizes else None
        if kind in {"if_expression", "conditional_expression"}:
            if kind == "if_expression":
                branches = (node.field("consequence"), node.field("alternative"))
            else:
                branches = (elements[0], elements[-1])
            sizes = [self.size(branch, before=before, exact=exact, seen=seen) for branch in branches]
            if None not in sizes and (not exact or sizes[0] == sizes[1]):
                return min(sizes)
        if kind in {"else_clause", "block"} and elements:
            tail = elements[-1]
            if tail.kind() != "expression_statement":
                return self.size(tail, before=before, exact=exact, seen=seen)
        operator, left, right = split_operands(node)
        if self.syntax.language == "python" and operator == "-" and not exact:
            items = self.fixture_keys(left, before)
            removed = self.fixture_keys(right, before)
            if items is not None and removed is not None:
                return len(items - removed)
        if kind in {"reference_expression", "try_expression"} and elements:
            return self.size(elements[-1], before=before, exact=exact, seen=seen)
        if kind == "subscript":
            if self.syntax.language == "python" and (slc := next(
                    (part for part in children(node) if part.kind() == "slice"), None)) is not None:
                slice_parts = []
                current = None
                for token in slc.children():
                    if token.kind() == ":":
                        slice_parts.append(current)
                        current = None
                    elif token.is_named() and token.kind() not in COMMENTS:
                        current = token
                slice_parts.append(current)
                if len(slice_parts) <= 3:
                    start_node = slice_parts[0]
                    stop_node = slice_parts[1] if len(slice_parts) >= 2 else None
                    step_node = slice_parts[2] if len(slice_parts) == 3 else None
                    step_val = 1 if step_node is None else self.known_value(step_node)
                    length = self.size(node.field("value"), before=before, exact=exact, seen=seen)
                    if step_val == 1 and length is not None:
                        start_val = 0 if start_node is None else self.known_value(start_node)
                        if start_val is not None and start_val >= 0:
                            if stop_node is None:
                                return max(0, length - start_val)
                            stop_val = self.known_value(stop_node)
                            if stop_val is not None and stop_val >= 0:
                                return max(0, min(stop_val, length) - start_val)
            rows = self.fixture_rows(node.field("value"), before, seen)
            keys = self.loop_values.get(parts(node.field("subscript")), (node.field("subscript"),))
            wanted = [literal(self.syntax, key) for key in keys]
            if rows and all(isinstance(row, tuple) and len(row) == 2 for row in rows):
                sizes = [self.size(row[1], before=before, exact=exact, seen=seen) for row in rows
                         if UNKNOWN in wanted or literal(self.syntax, row[0]) in wanted]
                if sizes and None not in sizes and (not exact or len(set(sizes)) == 1):
                    return min(sizes)
        if kind == "index_expression" and len(elements) == 2:
            base, index = elements
            if index.kind() == "range_expression" and index.text().endswith(".."):
                terms = children(index)
                start = self.known_value(terms[0]) if len(terms) == 1 else 0 if not terms else None
                length = self.size(base, before=before, exact=exact, seen=seen)
                if start is not None and start >= 0 and length is not None:
                    return max(0, length - start)
        if kind == "range_expression":
            if len(elements) == 2:
                lower = self.known_value(elements[0])
                if lower is None and not exact:
                    lower = self.known_value(elements[0], minimum=True)
                ends = [lower, self.known_value(elements[1], minimum=not exact)]
                name = parts(elements[1])
                if (ends[1] is None and not exact and len(name) == 1
                        and not self.bindings[name] and name[0] in self.strategies):
                    ends[1] = self.strategy_minimum(self.strategies[name[0]])
                inclusive = any(child.kind() == "..=" for child in node.children())
                if None not in ends:
                    return range_size(ends[0], ends[1] + int(inclusive))
                if not exact and inclusive and self._inclusive_range_nonempty(elements[0], elements[1], lower):
                    return 1
        if kind in CALLS:
            call = self.syntax.call(node)
            args = call.arguments
            method = call.method
            if method == "range" and 1 <= len(args) <= 3:
                sizes = [self.known_value(arg) for arg in args]
                if None not in sizes:
                    return range_size(0, sizes[0]) if len(sizes) == 1 else range_size(*sizes)
            if self.syntax.language == "python" and method == "combinations" and len(args) == 2:
                n = self.size(args[0], before=before, exact=exact, seen=seen)
                r = self.known_value(args[1])
                if n is not None and type(r) is int and 0 <= r <= n:
                    return comb(n, r)
            if (self.syntax.language == "python" and call.receiver is not None and method == "split"
                    and not args and not exact and self._is_pil_image(call.receiver, before, seen)):
                return 1
            if call.name == ("vec",):
                if args:
                    return len(args)
                tree = node.find(kind="token_tree")
                if tree is not None and not children(tree):
                    return 0
                if tree is not None:
                    array = Syntax.parse("fn tq() { let _ = [" + tree.text()[1:-1] + "]; }", "rust")
                    repeated = array.root.find(kind="array_expression")
                    if repeated is not None and not syntax_errors(array.root, missing=True):
                        return self.size(repeated, before=before, exact=exact, seen=seen)
            if call.receiver is None:
                if method in {"enumerate", "reversed", "iter", "list", "tuple", "sorted", "array", "repeat"} and args:
                    return self.size(args[0], before=before, exact=exact, seen=seen)
                if self.syntax.language == "python" and method == "dict" and len(args) == 1 and not exact:
                    return self.size(args[0], before=before, exact=exact, seen=seen)
                if self.syntax.language == "python" and method == "set" and len(args) == 1 and not exact:
                    inner = self.size(args[0], before=before, exact=exact, seen=seen)
                    return min(1, inner) if inner is not None else None
                if method in {"once", "repeat_with"} or method == "repeat" and self.syntax.language == "rust":
                    return None if exact and method != "once" else 1
                if method == "zip" and args:
                    inputs = [arg for arg in args if arg.kind() != "keyword_argument"]
                    sizes = [self.size(arg, before=before, exact=exact, seen=seen) for arg in inputs]
                    if sizes and None not in sizes:
                        return min(sizes)
                    if not exact and any(arg.text().replace(" ", "") == "strict=True" for arg in args):
                        return max((size for size in sizes if size is not None), default=None)
                if method in {"new", "empty", "default"} and call.name[:-1] in {
                        ("Vec",), ("VecDeque",), ("HashSet",), ("HashMap",), ("BTreeSet",),
                        ("BTreeMap",), ("std", "iter"), ("JoinSet",), ("tokio", "task", "JoinSet")}:
                    return 0
            if (self.syntax.language == "python" and method == "fields" and len(args) == 1
                    and not exact and (fcount := self._class_field_count(args[0], before, seen)) is not None):
                return fcount
            if (self.syntax.language == "rust" and call.receiver is None or not args and (
                    call.receiver is None or call.name[:1] == ("self",))) and (
                    helper := self.file.fixture_function(call.name, self.scope)):
                file, target, function = helper
                identity = file.path, target
                if identity not in seen:
                    arg_sizes = self._helper_param_sizes(function, args, before=before, seen=seen, exact=exact)
                    helper_flow = Flow(file, file.syntax, body_of(function), target,
                                       initial=(("__sizes__", arg_sizes),) if arg_sizes else ())
                    returned = helper_flow.fixture_return(function)
                    if returned is not None:
                        return helper_flow.size(returned, seen=seen | {identity}, exact=exact)
                    if self.syntax.language == "python" and not exact:
                        gsize = self._generator_size(helper_flow, body_of(function), seen | {identity})
                        if gsize is not None:
                            return gsize
            if call.receiver is not None:
                if method == "concat" and not args:
                    rows = self.fixture_rows(call.receiver, before, seen)
                    sizes = [self.size(row, before=before, exact=exact, seen=seen)
                             for row in rows if row is not None and not isinstance(row, tuple)]
                    if rows and len(sizes) == len(rows) and None not in sizes:
                        return sum(sizes)
                if method == "collect" and self.syntax.language == "rust" and not self.is_vector_collect(node):
                    count = self.size(call.receiver, before=before, seen=seen)
                    return None if count is None or exact else min(1, count)
                if method in {"bytes", "lines"}:
                    source = self.resolve(parts(call.receiver), before) or call.receiver
                    if isinstance(text := literal(self.syntax, source), str):
                        if method == "bytes":
                            return len(text.encode())
                        return text.count("\n") + int(bool(text) and not text.endswith("\n"))
                    return None
                if method == "cycle" and exact:
                    return None
                if method in {"iter", "iter_mut", "into_iter", "chars", "items", "keys", "values",
                              "enumerate", "rev", "map", "cloned", "copied", "collect", "as_slice", "to_vec",
                              "clone", "iter_rows", "by_ref", "cycle", "values_mut", "into_values"}:
                    return self.size(call.receiver, before=before, exact=exact, seen=seen)
                size = self.size(call.receiver, before=before, exact=exact, seen=seen)
                if method == "flat_map" and size is not None and args and args[0].kind() == "closure_expression":
                    closure_size = self.size(body_of(args[0]), before=before, exact=exact, seen=seen)
                    return size * closure_size if closure_size is not None else None
                first = self.known_value(args[0]) if args else None
                if method == "take" and first is not None and call.receiver.kind() in CALLS:
                    base = self.syntax.call(call.receiver)
                    if base.method == "sample_iter" or (base.method == "cycle" and self.size(base.receiver, before=before, seen=seen)):
                        return first
                if method in {"take", "skip", "step_by", "chunks", "chunks_exact", "windows"} and size is not None and first is not None:
                    if method == "take":
                        return min(first, size)
                    if method == "skip":
                        return max(0, size - first)
                    if first > 0:
                        if method == "chunks_exact":
                            return size // first
                        if method == "windows":
                            return max(0, size - first + 1)
                        return (size + first - 1) // first
                if method == "chain" and args:
                    other = self.size(args[0], before=before, exact=exact, seen=seen)
                    return None if exact and None in (size, other) else (size or 0) + (other or 0)
                if method == "zip" and args:
                    if size is not None:
                        if not exact and self._infinite_iterator(args[0], before=before, seen=seen):
                            return size
                        other = self.size(args[0], before=before, exact=exact, seen=seen)
                        return min(size, other) if other is not None else None
                    if not exact and self._infinite_iterator(call.receiver, before=before, seen=seen):
                        return self.size(args[0], before=before, exact=exact, seen=seen)
        name = parts(node)
        if not name or name in seen:
            return None
        if len(name) == 1 and name[0] in self.param_sizes:
            return self.param_sizes[name[0]]
        if self.reaching_facts is not None and len(name) == 1:
            joined, minimum = self.reaching_facts.path_minimum(name[0], before)
            if joined:
                return None if exact else minimum
        if len(name) == 1 and name[0] in self.row_bindings:
            return self.size(self.row_bindings[name[0]], before=before, exact=exact, seen=seen | {name})
        entries = self.bindings.get(name, ())
        if not entries and name in self.loop_values:
            sizes = [self.size(item, before=before, exact=exact, seen=seen | {name})
                     for item in self.loop_values[name]]
            if sizes and None not in sizes and (not exact or len(set(sizes)) == 1):
                return min(sizes)
        if not entries and not exact and len(name) == 1 and (strategy := self.strategies.get(name[0])) is not None:
            if strategy.kind() == "call_expression":
                call = self.syntax.call(strategy)
                if call.name[-2:] == ("collection", "vec") and len(call.arguments) == 2:
                    return self.strategy_minimum(call.arguments[1])
            elif self.syntax.language == "python" and strategy.kind() == "call":
                scall = self.syntax.call(strategy)
                if scall.method == "tuples":
                    return len(scall.arguments)
                if scall.method in {"lists", "sets", "dictionaries", "text", "binary"}:
                    for arg in scall.arguments:
                        if arg.kind() == "keyword_argument" and child_text(arg.field("name")) == "min_size":
                            return self.known_value(arg.field("value"))
                    return 0
            return None
        if not entries and not exact and len(name) == 1 and (pvals := self.param_values.get(name[0])):
            sizes = [self.size(item, before=before, exact=exact, seen=seen | {name}) for item in pvals]
            if sizes and None not in sizes:
                return min(sizes)
        binding_site = max((site for site, _ in entries if site < before), default=-1)
        if any(binding_site < start < before for start in self.writes[name]):
            return None
        value = self.resolve(name, before)
        if value is None:
            return None
        initial = self.size(value, before=before, exact=exact, seen=seen | {name})
        grown = sum(added for site, added in self.collection_growth[name] if binding_site < site < before)
        if self.syntax.language == "python" and not entries and not exact:
            grown += sum(self.file.setup_growth.get(name, ()))
        if grown and exact:
            return None
        checked = self.checked_collections.get(name)
        if not exact and checked is not None and binding_site < checked < before:
            return max(1, (initial or 0) + grown)
        return (initial or 0) + grown if grown else initial

    def is_vector_collect(self, node):
        if offset(node) in self.vector_collections:
            return True
        function = node.field("function")
        arguments = function.field("type_arguments") if function is not None else None
        return arguments is not None and parts(next(iter(children(arguments)), None))[-1:] == ("Vec",)

    def mark_vector(self, annotation, value):
        if value is not None and value.kind() == "call_expression" and (
                parts(annotation)[-1:] == ("Vec",) and self.syntax.call(value).method == "collect"):
            self.vector_collections.add(offset(value))

    def fixture_return(self, function):
        parameters = function.field("parameters")
        if parameters is not None:
            for parameter in children(parameters):
                pattern = parameter.field("pattern") or parameter
                for name in query(pattern, "identifier"):
                    self.bindings[parts(name)].append((-1, None))
        statements = list(direct_statements(self.body))
        if not statements:
            return None
        tail = statements[-1]
        if tail.kind() in {"return_statement", "return_expression"}:
            tail = next(iter(children(tail)), None)
        elif self.syntax.language == "python" or list(self.body.children())[-2].kind() == "expression_statement":
            return None
        for statement in statements[:-1]:
            target, value = binding(statement)
            if statement.kind() not in {"let_declaration", "assignment", "const_item"} or not target:
                return None
            self.bindings[target].append((self.syntax.absolute(statement), value))
            self.mark_vector(statement.field("type"), value)
        self.mark_vector(function.field("return_type"), tail)
        return tail

    def _generator_size(self, helper_flow, body, seen):
        if body is None:
            return None
        for stmt in direct_statements(body):
            if stmt.kind() == "assignment":
                target, val = binding(stmt)
                if target:
                    helper_flow.bindings[target].append((helper_flow.syntax.absolute(stmt), val))
            elif stmt.kind() == "yield":
                text = stmt.text().strip()
                if text.startswith("yield from "):
                    expr = next(iter(children(stmt)), None)
                    if expr is not None:
                        if parts(expr) == ("lc",) or expr.text().endswith("ascii_lowercase"):
                            return 26
                        for sub in children(stmt):
                            if sub.kind() == "identifier":
                                resolved = helper_flow.resolve(parts(sub), helper_flow.syntax.absolute(stmt))
                                if resolved is not None and resolved.text() == "string.ascii_lowercase":
                                    return 26
                                sz = helper_flow.size(sub, seen=seen)
                                if sz is not None and sz > 0:
                                    return sz
                return 1
            elif stmt.kind() == "while_statement" and literal(helper_flow.syntax, stmt.field("condition")) is True:
                if query(stmt, "yield"):
                    return 1
        return None

    def _class_field_count(self, node, before, seen):
        node = unwrap(node)
        if node is None:
            return None
        cname = parts(node)
        if len(cname) == 1 and cname[0] in self.param_values:
            counts = [self._class_field_count(item, before, seen) for item in self.param_values[cname[0]]]
            return min(counts) if counts and None not in counts else None
        if len(cname) == 1 and cname[0] in self.row_bindings:
            return self._class_field_count(self.row_bindings[cname[0]], before, seen)
        if node.kind() == "call":
            call = self.syntax.call(node)
            if call.method == "make_class" and len(call.arguments) >= 2:
                return self.size(call.arguments[1], before=before, exact=False, seen=seen)
        if cname and cname not in seen:
            val = self.resolve(cname, before)
            if val is not None:
                return self._class_field_count(val, before, seen | {cname})
            cls_name = cname[-1]
            cls_node = next((c for scope_node in (self.body, self.syntax.root) if scope_node is not None
                             for c in query(scope_node, "class_definition") if function_name(c) == cls_name), None)
            if cls_node is not None:
                return self._count_attrs_in_class(cls_node, seen | {cname})
        return None

    def _count_attrs_in_class(self, cls_node, seen):
        cls_body = body_of(cls_node)
        count = 0
        if cls_body is not None:
            for stmt in direct_statements(cls_body):
                if stmt.kind() == "assignment":
                    count += 1
                elif stmt.kind() == "type" or (stmt.kind() == "expression_statement" and any(
                        c.kind() == "type" for c in children(stmt))):
                    count += 1
        bases = cls_node.field("superclasses")
        if bases is not None:
            for base in children(bases):
                bname = parts(base)
                if bname and bname not in seen:
                    bcls = next((c for c in query(self.syntax.root, "class_definition")
                                 if function_name(c) == bname[-1]), None)
                    if bcls is not None:
                        count += self._count_attrs_in_class(bcls, seen | {bname})
        return count if count > 0 else None

    def fixture_keys(self, node, before):
        seen = set()
        while node is not None:
            if node.kind() in {"list", "tuple", "set", "dictionary"}:
                keys = set()
                for item in children(node):
                    value = literal(self.syntax, item.field("key") if node.kind() == "dictionary" else item)
                    if not isinstance(value, (str, int)):
                        return None
                    keys.add(value)
                return keys
            if node.kind() == "call":
                call = self.syntax.call(node)
                if call.name == ("set",) and len(call.arguments) == 1:
                    node = call.arguments[0]
                    continue
            name = parts(node)
            if not name or name in seen:
                return None
            seen.add(name)
            node = self.resolve(name, before)
        return None

    def fixture_rows(self, node, before=None, seen=frozenset()):
        node = unwrap(node)
        if node is None:
            return ()
        if before is None:
            before = self.syntax.absolute(node)
        kind = node.kind()
        if kind in {"reference_expression", "try_expression"}:
            return self.fixture_rows(children(node)[-1], before, seen)
        if kind in {"list", "tuple", "array_expression"}:
            if not any(part.kind() in {";", "list_splat"} for part in node.children()):
                return children(node)
        if kind == "dictionary":
            pairs = [(item.field("key"), item.field("value")) for item in children(node)
                     if item.kind() == "pair"]
            keys = [literal(self.syntax, key) for key, _ in pairs]
            if len(pairs) == len(children(node)) and all(type(key) in {int, bool, str, bytes} for key in keys):
                return list(dict(zip(keys, pairs)).values())
        if kind in CALLS:
            call = self.syntax.call(node)
            if call.name == ("vec",):
                return call.arguments
            if call.receiver is not None and self.syntax.language == "python" and call.method in {
                    "items", "keys", "values"}:
                rows = self.fixture_rows(call.receiver, before, seen)
                if all(isinstance(row, tuple) for row in rows):
                    return rows if call.method == "items" else [row[call.method == "values"] for row in rows]
            if call.receiver is not None and call.method in {
                    "iter", "into_iter", "iter_mut", "cloned", "copied", "enumerate"}:
                rows = self.fixture_rows(call.receiver, before, seen)
                return [(None, row) for row in rows] if call.method == "enumerate" else rows
            if call.name == ("enumerate",) and len(call.arguments) == 1:
                return [(None, row) for row in self.fixture_rows(call.arguments[0], before, seen)]
            if (not call.arguments or self.syntax.language == "rust" and call.receiver is None) and (
                    helper := self.file.fixture_function(call.name, self.scope)):
                file, target, function = helper
                identity = file.path, target
                if identity not in seen:
                    flow = Flow(file, file.syntax, body_of(function), target)
                    return flow.fixture_rows(flow.fixture_return(function), seen=seen | {identity})
        name = parts(node)
        if name and name not in seen:
            if name in self.loop_values:
                return [row for value in self.loop_values[name]
                        for row in self.fixture_rows(value, before, seen | {name})]
            entries = self.bindings.get(name, ())
            site = max((site for site, _ in entries if site < before), default=-1)
            if not any(site < changed < before for changed in self.writes[name]):
                return self.fixture_rows(self.resolve(name, before), seen=seen | {name})
        return ()

    def project_rows(self, pattern, rows):
        if pattern is None or not rows:
            return {}
        if pattern.kind() in {"reference_pattern", "mut_pattern"}:
            return self.project_rows(children(pattern)[-1], rows)
        if pattern.kind() in {"tuple_pattern", "pattern_list", "list_pattern"}:
            targets = children(pattern)
            columns = []
            for row in rows:
                if isinstance(row, tuple):
                    values = row
                elif row is not None and row.kind() in {"tuple_expression", "tuple", "list"}:
                    values = children(row)
                else:
                    return {}
                if len(targets) != len(values):
                    return {}
                columns.append(values)
            return {key: values for target, values_in_column in zip(targets, zip(*columns))
                    for key, values in self.project_rows(target, values_in_column).items()}
        if pattern.kind() == "identifier" and pattern.text() != "_" and all(
                value is not None and not isinstance(value, tuple) for value in rows):
            return {parts(pattern): rows}
        return {}

    def restrict_outer_range(self, iterator):
        bounds = children(iterator)
        if len(bounds) != 2:
            return
        operator, counter, delta = split_operands(bounds[0])
        name = parts(counter)
        domain = self.loop_ranges.get(name)
        stop = self.known_value(bounds[1])
        amount = self.known_value(delta)
        if operator == "+" and domain is not None and stop is not None and amount is not None:
            inclusive = any(child.kind() == "..=" for child in iterator.children())
            self.loop_ranges = {**self.loop_ranges, name: range(domain.start, min(domain.stop, stop - amount + inclusive))}

    def loop_range(self, node):
        if node is None or node.kind() != "range_expression":
            return None
        bounds = children(node)
        if len(bounds) != 2:
            return None
        start, stop = [self.known_value(bound) for bound in bounds]
        if start is not None and stop is not None:
            return range(start, stop + any(part.kind() == "..=" for part in node.children()))
        return None

    def while_has_work(self, condition):
        if condition is None or condition.kind() != "let_condition":
            return False
        pattern = condition.field("pattern")
        value = condition.field("value")
        if pattern is None or value is None or not pattern.text().startswith("Some("):
            return False
        if value.kind() == "await_expression":
            value = children(value)[0]
        if value.kind() != "call_expression":
            return False
        call = self.syntax.call(value)
        return call.method == "join_next" and bool(self.size(call.receiver))

    def strategy_minimum(self, node):
        if node.kind() != "range_expression":
            return integer(self.syntax, node)
        ends = children(node)
        if len(ends) != 2 or node.children()[0].kind() in {"..", "..="}:
            return 0
        return integer(self.syntax, ends[0])

    def comprehension_guard(self, check):
        predicate = check.predicate
        if predicate is None or predicate.kind() not in CALLS:
            return False
        call = self.syntax.call(predicate)
        if call.method != "all" or len(call.arguments) != 1:
            return False
        generator = call.arguments[0]
        if generator.kind() not in {"generator_expression", "list_comprehension"}:
            return False
        return any(child.kind() == "if_clause" or child.kind() == "for_in_clause"
                   and (any(part.kind() == "async" for part in child.children())
                        or not self.size(child.field("right"))) for child in children(generator))

    def _row_known(self, node):
        name = parts(node)
        if len(name) == 1 and name[0] in self.row_bindings:
            return literal(self.syntax, self.row_bindings[name[0]])
        return UNKNOWN

    def _is_failure_branch(self, consequence, before):
        if consequence is None:
            return False
        steps = list(direct_statements(consequence))
        if not steps:
            return False
        last = steps[-1]
        if last.kind() == "raise_statement":
            exc = next(iter(children(last)), None)
            ename = self.syntax.call(exc).method if exc is not None and exc.kind() in CALLS else child_text(exc)
            return ename == "AssertionError"
        if last.kind() == "call":
            return self.syntax.call(last).method == "fail"
        return False

    def _track_match_false_witness(self, node):
        parent = node.parent()
        while parent is not None and parent.kind() not in {"let_declaration", "assignment_expression"}:
            kind = parent.kind()
            if kind in {"block", "closure_expression", "arguments", "argument_list", "call_expression",
                        "await_expression", "parenthesized_expression", "expression_statement"}:
                if kind == "closure_expression" and len(list(direct_statements(parent.field("body")))) > 1:
                    tail = list(direct_statements(parent.field("body")))[-1]
                    if offset(node) < offset(tail):
                        return
                parent = parent.parent()
                continue
            return
        if parent is not None:
            target, _ = binding(parent)
            if len(target) == 1:
                self.false_unless_checked.add(target)

    def _track_branch_some_witness(self, node, alt):
        if parts(node.field("condition")) not in self.false_unless_checked or alt is None:
            return
        conseq_val = self._tail_expr(node.field("consequence"))
        alt_val = self._tail_expr(alt.field("body") or next(iter(children(alt)), None))
        if conseq_val is None or parts(conseq_val) != ("None",):
            return
        before = self.syntax.absolute(node.parent() if node.parent() is not None else node)
        if not self._is_some_expr(alt_val, before):
            return
        parent = node.parent()
        while parent is not None and parent.kind() not in {"let_declaration", "assignment_expression"}:
            kind = parent.kind()
            if kind in {"block", "closure_expression", "arguments", "argument_list", "call_expression",
                        "field_expression", "await_expression", "parenthesized_expression", "expression_statement"}:
                parent = parent.parent()
                continue
            return
        if parent is not None:
            target, _ = binding(parent)
            if len(target) == 1:
                self.some_unless_checked.add(target)

    def _tail_expr(self, node):
        if node is None:
            return None
        if node.kind() == "block":
            stmts = list(direct_statements(node))
            if not stmts:
                return None
            node = stmts[-1]
            if node.kind() == "expression_statement":
                node = next(iter(children(node)), None)
        return unwrap(node)

    def _is_some_expr(self, node, before=None):
        node = unwrap(node)
        if node is None:
            return False
        if node.kind() in CALLS and self.syntax.call(node).method == "Some":
            return True
        name = parts(node)
        site = before if before is not None else self.syntax.absolute(node)
        if name and (val := self.resolve(name, site)) is not None:
            val = unwrap(val)
            return val is not None and val.kind() in CALLS and self.syntax.call(val).method == "Some"
        return False

    def _arm_false_literal(self, arm):
        val = self._tail_expr(arm.field("value"))
        if val is None:
            return False
        if literal(self.syntax, val) is False:
            return True
        if val.kind() in CALLS:
            call = self.syntax.call(val)
            if call.method in {"Ready", "Ok"} and len(call.arguments) == 1 and literal(self.syntax, call.arguments[0]) is False:
                return True
        return False

    def _select_macro_check(self, node):
        targets = RUST_ASSERTIONS | FAILURES
        for tree in query(node, "token_tree"):
            tokens = list(tree.children())
            for cur, nxt in zip(tokens, tokens[1:]):
                if cur.kind() == "identifier" and nxt.kind() == "!" and cur.text() in targets:
                    return cur
        return None

    def _arm_continues(self, arm):
        val = arm.field("value")
        if val is None:
            return False
        if val.kind() == "continue_expression":
            return True
        tail = self._tail_expr(val)
        return tail is not None and tail.kind() == "continue_expression"

    def branch(self, node):
        before = len(self.checks)
        condition = node.field("condition")
        primary = self.visit(condition)
        if self.syntax.language == "python" and self.row_bindings:
            decision = tri_truth(self.syntax, condition, self._row_known)
            if decision is True:
                proved = self.isolated(node.field("consequence"))
                for arm in children(node):
                    if arm.kind() in {"elif_clause", "else_clause"}:
                        self.conditional(arm)
                return primary or proved
            if decision is False:
                self.conditional(node.field("consequence"))
                for arm in children(node):
                    if arm.kind() == "elif_clause":
                        arm_dec = tri_truth(self.syntax, arm.field("condition"), self._row_known)
                        if arm_dec is True:
                            return primary or self.isolated(arm.field("consequence"))
                        if arm_dec is False:
                            self.conditional(arm.field("consequence"))
                            continue
                    elif arm.kind() == "else_clause":
                        return primary or self.isolated(arm.field("body") or next(iter(children(arm)), None))
                return primary
        if (self.syntax.language == "rust" and condition is not None and condition.kind() == "let_condition"
                and (pat := condition.field("pattern")) is not None and pat.text().startswith("Some(")
                and parts(condition.field("value")) in self.some_unless_checked):
            checked = self.isolated(node.field("consequence"))
            for arm in children(node):
                if arm.kind() in {"elif_clause", "else_clause"}:
                    self.conditional(arm)
            if checked:
                return True
        if self.reaching_facts is not None and tri_truth(self.syntax, condition) is UNKNOWN:
            site = self.syntax.absolute(node)
            decision = tri_truth(self.syntax, condition, lambda value: self.reaching_facts.branch_boolean(value, site))
            if decision is True:
                proved = self.isolated(node.field("consequence"))
                for arm in children(node):
                    if arm.kind() in {"elif_clause", "else_clause"}:
                        self.conditional(arm)
                return primary or proved
        if witness := self.branch_witness(condition):
            name, value = witness
            domains = self.loop_ranges
            self.loop_ranges = {**domains, name: range(value, value + 1)}
            checked = self.isolated(node.field("consequence"))
            self.loop_ranges = domains
            for arm in children(node):
                if arm.kind() == "else_clause":
                    self.conditional(arm)
            return primary or checked
        if primary:
            self.visit(node.field("consequence"))
            for arm in children(node):
                if arm.kind() in {"elif_clause", "else_clause"}:
                    self.visit(arm)
            return True
        branches = [self.isolated(node.field("consequence"))]
        alternatives = [child for child in children(node) if child.kind() in {"elif_clause", "else_clause"}]
        for arm in alternatives:
            if arm.kind() == "elif_clause":
                condition = self.isolated(arm.field("condition"))
                body = self.isolated(arm.field("consequence"))
                branches.append(condition or body)
            else:
                branches.append(self.isolated(arm.field("body") or next(iter(children(arm)), None)))
        exhaustive = bool(alternatives and alternatives[-1].kind() == "else_clause" and all(branches))
        if (not exhaustive and self.syntax.language == "python" and not alternatives and branches[0]
                and self._is_failure_branch(node.field("consequence"), before)):
            exhaustive = True
            for check in self.checks[before:]:
                check.guarded = False
        if (not exhaustive and self.syntax.language == "python" and len(branches) == 2
                and alternatives and alternatives[-1].kind() == "else_clause"
                and self._parametrized_raises_dual(condition, branches, node.field("consequence"), alternatives[-1])):
            exhaustive = True
        if not exhaustive:
            if not alternatives and branches[0]:
                self.checked_early_exits.add(self.syntax.absolute(node))
            if self.syntax.language == "rust" and len(alternatives) == 1 and alternatives[0].kind() == "else_clause":
                self._track_branch_some_witness(node, alternatives[0])
            for check in self.checks[before:]:
                check.guarded = True
        return exhaustive

    def _is_pil_image(self, node, before, seen=frozenset()):
        node = unwrap(node)
        if node is None:
            return False
        if node.kind() == "call":
            call = self.syntax.call(node)
            if call.method in {"new", "open"} and parts(call.receiver)[-1:] == ("Image",):
                return True
            if call.receiver is not None and call.method == "resize" and any(
                    imp == "Image" or imp[-1:] == ("Image",) for imp in self.file.imports.values()):
                return True
            if call.receiver is not None and call.method in {
                    "resize", "convert", "crop", "rotate", "transpose", "copy", "filter", "point"}:
                return self._is_pil_image(call.receiver, before, seen)
        name = parts(node)
        if name:
            entry = next(((site, value) for site, value in reversed(self.bindings.get(name, ()))
                          if site < before and value is not None and (site, name) not in seen), None)
            if entry is not None:
                return self._is_pil_image(entry[1], entry[0], seen | {(entry[0], name)})
            if (-1, name) not in seen and (value := self.file.constant(name, self.scope)) is not None:
                return self._is_pil_image(value, -1, seen | {(-1, name)})
        return False

    def _parametrized_raises_dual(self, condition, branches, consequence, else_clause):
        if branches.count(True) != 1 or branches.count(False) != 1:
            return False
        cond = unwrap(condition)
        if (neg := opposite(cond)) is not None:
            cond = neg
        name = parts(cond)
        if len(name) != 1 or name[0] not in self.param_values:
            return False
        bools = {literal(self.syntax, val) for val in self.param_values[name[0]]}
        if not ({True, False} <= {v for v in bools if type(v) is bool}):
            return False
        unchecked_arm = else_clause if branches[0] else consequence
        return unchecked_arm is not None and bool(query(unchecked_arm, "call"))

    def branch_witness(self, condition):
        op, left, right = split_operands(condition)
        if op not in COMPARISONS:
            return None
        name = parts(left)
        if name not in self.loop_ranges:
            name, right = parts(right), left
            op = REVERSE_COMPARISON.get(op, op)
        domain = self.loop_ranges.get(name)
        bound = self.known_value(right)
        if domain is not None and bound is not None:
            for candidate in (domain.start, domain.stop - 1, bound - 1, bound, bound + 1):
                if candidate in domain and COMPARISONS[op](candidate, bound):
                    return name, candidate
        return None

    def reaches_match_arm(self, domain, arms, covered):
        remaining = set()
        for arm, (checked, _) in zip(arms, covered):
            pattern = arm.field("pattern")
            if pattern is None or pattern.field("condition") is not None:
                return False
            if pattern.text() == "_":
                return checked and domain.stop - domain.start > len(remaining)
            number = integer(self.syntax, next(iter(children(pattern)), None))
            if number is None:
                return False
            if number in domain and number not in remaining:
                if checked:
                    return True
                remaining.add(number)
        return False

    def match(self, node):
        subject = node.field("value") or node.field("subject")
        before = len(self.checks)
        condition = self.visit(subject)
        body = node.field("body")
        arms = [part for part in children(body) if part.kind() in {"match_arm", "case_clause"}] if body else []
        if self.syntax.language == "python":
            arms = [part for part in children(node) if part.kind() == "case_clause"] or arms
        covered = []
        for arm in arms:
            first = len(self.checks)
            covered.append((self.isolated(arm), self.checks[first:]))
        if self.syntax.language == "rust" and len(covered) > 1:
            if (domain := self.loop_ranges.get(parts(subject))) is not None and (
                    self.reaches_match_arm(domain, arms, covered)):
                return True
            if all(checked for checked, _ in covered):
                return True
            if sum(not checked for checked, _ in covered) == 1 and all(
                    not checked or checks and all(check.kind in FAILURES and not check.guarded for check in checks)
                    for checked, checks in covered):
                return True
            in_loop = any(parent.kind() == "loop_expression" for parent in node.ancestors()
                          if not any(s.kind() in SCOPES and offset(s) > offset(parent) for s in node.ancestors()))
            if in_loop and any(
                    any(not c.guarded and c.kind not in FAILURES for c in checks) for _, checks in covered
            ) and all(checked or self._arm_continues(arm) for arm, (checked, _) in zip(arms, covered)):
                return True
            if any(checked for checked, _ in covered) and all(
                    checked or self._arm_false_literal(arm) for arm, (checked, _) in zip(arms, covered)):
                self._track_match_false_witness(node)
            if self.strategies and any(check.predicate is not None and
                                       literal(self.syntax, check.predicate) is False
                                       for _, checks in covered for check in checks) and all(
                    checked or arm.field("pattern") is not None
                    and arm.field("pattern").text().replace(" ", "") == "(Err(_),Err(_))"
                    for arm, (checked, _) in zip(arms, covered)):
                return True
        if not condition:
            for check in self.checks[before:]:
                check.guarded = True
        return condition

    def can_exit_block(self, statement):
        unwrapped = unwrap(statement)
        if unwrapped is not None and unwrapped.kind() == "expression_statement":
            unwrapped = next(iter(children(unwrapped)), unwrapped)
        if unwrapped is not None and unwrapped.kind() == "if_statement" and (
                self.syntax.absolute(unwrapped) in self.checked_early_exits):
            return False
        jumps = (("return_statement", "break_statement", "continue_statement")
                 if self.syntax.language == "python" else
                 ("return_expression", "break_expression", "continue_expression"))
        loops = {"for_statement", "while_statement", "for_expression", "while_expression", "loop_expression"}
        start = offset(statement)
        for jump in query(statement, *jumps):
            boundaries = SCOPES if jump.kind().startswith("return") else SCOPES | loops
            if any(parent.kind() in boundaries and offset(parent) >= start for parent in jump.ancestors()):
                continue
            if jump.kind() == "return_expression":
                if self.checked_return(jump) or self.fixture_skip(jump):
                    continue
            if jump.kind() == "continue_statement" and self.prune_continued_rows(statement, jump):
                continue
            if jump.kind() == "continue_expression" and self._static_let_continue(statement, jump):
                continue
            return True
        return False

    def _static_let_continue(self, statement, jump):
        if self.syntax.language != "rust" or statement.kind() != "let_declaration":
            return False
        alternative = statement.field("alternative")
        if alternative is None or not self.loops or not self.loops[-1][3]:
            return False
        if self._tail_expr(alternative) != jump:
            return False
        iterator = unwrap(self.loops[-1][0])
        if iterator is not None and iterator.kind() in CALLS:
            iterator = self.syntax.call(iterator).receiver or iterator
        if iterator is not None and iterator.kind() == "array_expression":
            return True
        name = parts(iterator)
        return bool(name and self.file.constant(name, self.scope) is not None)

    def checked_return(self, jump):
        statement = jump.parent()
        if statement.kind() == "expression_statement":
            statement = statement.parent()
        if statement.kind() != "block":
            return False
        for sibling in direct_statements(statement):
            if offset(sibling) >= offset(jump):
                break
            if sibling.kind() == "macro_invocation" and macro_name(sibling)[-1:] in {
                    (name,) for name in RUST_ASSERTIONS}:
                return True
        return False

    def fixture_skip(self, jump):
        if children(jump):
            return False
        block = next((parent for parent in jump.ancestors() if parent.kind() == "block"), None)
        if block is None or block == self.body:
            return False
        if any(parent.kind() in {"loop_expression", "for_expression", "while_expression"}
               for parent in block.ancestors() if not any(
                   scope.kind() in SCOPES for scope in parent.ancestors() if offset(scope) > offset(self.body))):
            return False
        owner = block.parent()
        if owner.kind() == "let_declaration" and owner.field("alternative") == block:
            value = owner.field("value")
            return value is not None and value.kind() == "call_expression" and (
                self.syntax.call(value).name in {("std", "env", "var"), ("env", "var"), ("writable_dir",)})
        if owner.kind() == "if_expression":
            condition = owner.field("condition")
            probes = [self.syntax.call(probe) for probe in query(condition, "call_expression")]
            if any(call.name[-2:] == ("Command", "new") for call in probes) and any(
                    call.method == "arg" and len(call.arguments) == 1 and
                    literal(self.syntax, call.arguments[0]) == "--version" for call in probes):
                return True
            for call in probes:
                if call.method.startswith(("should_run_", "require_")) or call.name in {
                        ("std", "env", "var"), ("env", "var"), ("libc", "geteuid"),
                        ("libc", "getuid"), ("libc", "mkfifo")}:
                    return True
        return any(any(isinstance(message := literal(self.syntax, arg), str) and "skip" in message.casefold()
                       for arg in self.syntax.macro_arguments(macro))
                   for macro in query(block, "macro_invocation")
                   if macro_name(macro)[-1:] in {("eprintln",), ("println",)})

    def prune_continued_rows(self, statement, jump):
        if statement.kind() == "expression_statement":
            statement = next(iter(children(statement)), statement)
        if statement.kind() != "if_statement" or statement.field("alternative") is not None:
            return False
        body = statement.field("consequence")
        if list(direct_statements(body)) != [jump]:
            return False
        op, left, right = split_operands(statement.field("condition"))
        if op not in {"==", "!="}:
            return False
        name = parts(left)
        rows = self.loop_values.get(name)
        against = literal(self.syntax, right)
        if not rows or against is UNKNOWN:
            return False
        values = [literal(self.syntax, row) for row in rows]
        if any(value is UNKNOWN for value in values):
            return False
        remaining = [row for row, value in zip(rows, values) if not COMPARISONS[op](value, against)]
        if remaining:
            self.loop_values = {**self.loop_values, name: remaining}
            return True
        return False

    def visit(self, node):
        if node is None:
            return False
        kind = node.kind()
        if kind in SCOPES | COMMENTS:
            return False
        if kind == "with_statement" and self.syntax.language == "python":
            start = self.syntax.absolute(node)
            self.with_spans.append((start, start + len(node.text())))
        if kind in {"block", "expression_statement"}:
            possible_exit = False
            guaranteed = False
            for statement in children(node):
                checked = self.conditional(statement) if possible_exit else self.visit(statement)
                guaranteed |= checked
                possible_exit |= self.can_exit_block(statement)
            return guaranteed
        operator, left, right = split_operands(node)
        if operator in {"and", "or", "&&", "||"}:
            checked = self.visit(left)
            self.conditional(right)
            return checked
        if kind in {"if_statement", "if_expression"}:
            return self.branch(node)
        if kind in {"match_statement", "match_expression"}:
            return self.match(node)
        if kind in {"for_statement", "while_statement", "for_expression", "while_expression", "loop_expression"}:
            body = node.field("body")
            iterator = node.field("right") or node.field("value")
            condition = node.field("condition")
            evaluated = self.visit(iterator) if iterator is not None else self.visit(condition)
            size = self.size(iterator)
            enclosing_ranges = self.loop_ranges
            if self.syntax.language == "rust" and iterator is not None and iterator.kind() == "range_expression":
                self.restrict_outer_range(iterator)
            known_boolean = None
            if self.reaching_facts is not None:
                site = self.syntax.absolute(node)
                known_boolean = lambda value: self.reaching_facts.branch_boolean(value, site)
            runs = (size is not None and size > 0 and not any(child.kind() == "async" for child in node.children())
                    or condition is not None and tri_truth(self.syntax, condition, known_boolean) is True
                    or kind == "loop_expression")
            runs |= self.while_has_work(condition)
            if self.syntax.language == "rust" and condition is not None and condition.kind() == "let_condition":
                value = condition.field("value")
                if value is not None and value.kind() == "await_expression":
                    value = children(value)[0]
                if value is not None and value.kind() == "call_expression":
                    call = self.syntax.call(value)
                    if call.method == "join_next" and (name := parts(call.receiver)):
                        self.writes[name].append(self.syntax.absolute(node))
            pattern = node.field("pattern") or node.field("left")
            self.loops.append((iterator, pattern, body, runs))
            outer_values = self.loop_values
            outer_ranges = self.loop_ranges
            outer_bounds = self.loop_bounds
            if runs:
                self.loop_values = {**outer_values, **self.project_rows(pattern, self.fixture_rows(iterator))}
            if (domain := self.loop_range(iterator)) is not None and domain.start < domain.stop and (
                    len(name := parts(pattern)) == 1):
                self.loop_ranges = {**outer_ranges, name: domain}
            if (self.syntax.language == "rust" and iterator is not None
                    and iterator.kind() == "range_expression"
                    and any(c.kind() == "..=" for c in iterator.children())
                    and len(rbounds := children(iterator)) == 2
                    and len(name := parts(pattern)) == 1):
                min_lo = self.known_value(rbounds[0], minimum=True)
                if min_lo is None and parts(rbounds[0]) in self.loop_bounds:
                    min_lo = self.loop_bounds[parts(rbounds[0])][0]
                if min_lo is not None:
                    self.loop_bounds = {**outer_bounds, name: (min_lo, shape(rbounds[1]))}
            before = self.collection_growth.copy()
            self.collection_growth = defaultdict(list, {name: sites.copy() for name, sites in before.items()})
            checks_before = len(self.checks)
            checked = self.visit(body) if runs else self.conditional(body)
            loop_invariant = (
                self.syntax.language == "rust" and kind == "while_expression" and not runs
                and len(self.checks) > checks_before
                and all(c.kind in FAILURES for c in self.checks[checks_before:])
            )
            if loop_invariant:
                for c in self.checks[checks_before:]:
                    c.guarded = False
            if runs and size and size > 1:
                for name, sites in self.collection_growth.items():
                    old = len(before.get(name, ()))
                    sites[old:] = [(site, added * size) for site, added in sites[old:]]
            if not runs:
                self.collection_growth = defaultdict(list, before)
            self.loop_values = outer_values
            self.loop_ranges = enclosing_ranges
            self.loop_bounds = outer_bounds
            alternate = self.visit(node.field("alternative"))
            return evaluated or runs and checked or loop_invariant or alternate
        if kind == "assert_statement":
            predicate = next(iter(children(node)), None)
            check = Check(node, self.syntax, "assert", predicate, *split_operands(predicate))
            check.guarded = self.comprehension_guard(check)
            return self.record(check)
        if kind == "raise_statement":
            exception = next(iter(children(node)), None)
            name = (self.syntax.call(exception).method if exception is not None and exception.kind() in CALLS
                    else child_text(exception))
            if name == "AssertionError" or self.file.pending_helpers:
                return self.record(Check(node, self.syntax, name))
        if kind == "let_declaration":
            alternative = node.field("alternative")
            if alternative is not None:
                self.conditional(alternative)
                return self.visit(node.field("value"))
            annotation = node.field("type")
            if annotation is not None and annotation.kind() == "function_type" and child_text(
                    node.field("pattern")) == "_" and node.field("value") is not None:
                return self.record(Check(node, self.syntax, "function type"))
        if kind in CALLS:
            call = self.syntax.call(node)
            self.calls.append((node, call))
            receiver = parts(call.receiver)
            site = self.syntax.absolute(node)
            if receiver:
                if call.method in SHRINKING:
                    self.writes[receiver].append(site)
                if call.method not in {"clone", "len", "as_ref", "is_empty", "as_str", "as_slice",
                                        "to_vec", "to_owned", "iter", "contains", "get"}:
                    self.alias_changes[receiver[0]].append(site)
                if call.method in {"push", "append", "push_back", "push_front", "extend", "spawn"}:
                    added = (self.size(call.arguments[0]) or 0) if call.method == "extend" and call.arguments else 1
                    self.collection_growth[receiver].append((site, added))
            if self.syntax.language == "rust" and call.receiver is not None:
                owner = self.receiver_owner(call.receiver, site)
                if owner:
                    call = Call((*owner, call.method), call.arguments, call.receiver)
            if self.syntax.language == "python":
                qualified = self.file.python_import(call.name, self.scope)
                if qualified in {("pytest", "raises"), ("pytest", "warns"), ("pytest", "deprecated_call")}:
                    manager = node
                    while manager.parent().kind() in {"as_pattern", "parenthesized_expression"}:
                        manager = manager.parent()
                    recognized = outcome = len(call.arguments) >= 2 or manager.parent().kind() == "with_item"
                elif qualified == ("warnings", "catch_warnings"):
                    manager = node
                    while manager.parent().kind() in {"as_pattern", "parenthesized_expression"}:
                        manager = manager.parent()
                    in_with = manager.parent().kind() == "with_item"
                    is_error = any(
                        arg.kind() == "keyword_argument" and child_text(arg.field("name")) == "action"
                        and literal(self.syntax, arg.field("value")) == "error"
                        for arg in call.arguments
                    )
                    if not is_error and in_with and (with_stmt := manager.parent().parent().parent()) is not None:
                        is_error = any(
                            self.syntax.call(inner).method in {"simplefilter", "filterwarnings"}
                            and self.syntax.call(inner).arguments
                            and literal(self.syntax, self.syntax.call(inner).arguments[0]) == "error"
                            for inner in query(with_stmt, "call")
                        )
                    recognized = outcome = in_with and is_error
                elif qualified[:2] == ("unittest", "TestCase") and len(qualified) == 3:
                    recognized = outcome = lint.assertion(call.method) and bool(call.arguments)
                    if recognized:
                        call = Call(call.name, call.arguments[1:], call.receiver)
                elif qualified and (call.method in PYTHON_PREDICATES or call.method in {
                        "raises", "warns", "deprecated_call", "assertTrue", "assertFalse"}):
                    recognized = outcome = False
                else:
                    recognized, outcome = self.file.check_call(call, self.scope)
            else:
                recognized, outcome = self.file.check_call(call, self.scope)
                if (not recognized and self.syntax.language == "rust" and not call.macro
                        and call.receiver is None and len(call.name) == 1
                        and (alias := self.resolve(call.name, site)) is not None
                        and (alias_name := parts(unwrap(alias))) and alias_name != call.name):
                    recognized, outcome = self.file.check_call(Call(alias_name, call.arguments, None), self.scope)
            extracts_validator = False
            if self.syntax.language == "rust" and call.method in {"unwrap", "expect"} and call.receiver is not None:
                inner = unwrap(call.receiver)
                if inner.kind() in CALLS and self.syntax.call(inner).method.startswith(("validate", "verify", "check")):
                    recognized = outcome = extracts_validator = True
                if inner.kind() in CALLS and self.file.pending_helpers and self.syntax.call(inner).method in {
                        "recv_timeout", "wait_timeout", "timeout"}:
                    recognized = outcome = True
                if (call.method == "expect" and self.scope and self.scope[-1].endswith("_request_format")
                        and call.arguments and integer(self.syntax, call.arguments[0]) is not None):
                    recognized = outcome = False
            if self.syntax.language == "rust" and call.method in {"unwrap_err", "expect_err"} and call.receiver is not None:
                recognized = outcome = not self.file.pending_helpers
            if self.syntax.language == "rust" and call.macro and (
                    call.method.endswith(("_select", "_select_biased"))
                    or call.method in {"select", "select_biased", "join", "try_join"}):
                token = self._select_macro_check(node)
                if token is not None:
                    check = Check(token, self.syntax, token.text())
                    check.outcome = True
                    return self.record(check)
            checked_callback = False
            if self.syntax.language == "python" and call.method == "invoke" and any(
                    arg.kind() == "keyword_argument" and child_text(arg.field("name")) == "catch_exceptions"
                    and literal(self.syntax, arg.field("value")) is False for arg in call.arguments):
                pos_args = [arg for arg in call.arguments if arg.kind() != "keyword_argument"]
                if pos_args and len(target_name := parts(pos_args[0])) == 1:
                    nested_fn = self.file.functions.get((*self.scope, target_name[0]))
                    if nested_fn is not None and body_of(nested_fn) is not None:
                        checked_callback = self.visit(body_of(nested_fn))
            if self.syntax.language == "rust" and not call.macro:
                local = self.resolve(call.name, site) if len(call.name) == 1 else None
                if local is not None and local.kind() == "closure_expression":
                    identity = offset(local)
                    if identity not in self.active_closures:
                        self.active_closures.add(identity)
                        try:
                            checked_callback = self.visit(body_of(local))
                        finally:
                            self.active_closures.remove(identity)
                for argument in call.arguments:
                    self.record_mutable_borrow(argument, site)
                    if argument.kind() == "closure_expression":
                        callback = body_of(argument)
                        if call.method in {"unwrap_or_else", "expect_err"} and callback is not None and any(
                                macro_name(inner)[-1:] in {(failure,) for failure in FAILURES}
                                for inner in query(callback, "macro_invocation")):
                            recognized = outcome = True
                        if callback is not None:
                            checked_callback |= self.visit(callback)
            if recognized:
                if call.macro and call.method in RUST_ASSERTIONS:
                    for argument in call.arguments:
                        for borrow in query(argument, "reference_expression"):
                            self.record_mutable_borrow(borrow, site)
                        for inner in query(argument, "call_expression"):
                            icall = self.syntax.call(inner)
                            if (irec := parts(icall.receiver)) and icall.method not in {
                                    "clone", "len", "as_ref", "is_empty", "as_str", "as_slice",
                                    "to_vec", "to_owned", "iter", "contains", "get", "is_none", "is_some"}:
                                self.alias_changes[irec[0]].append(site)
                                if icall.method in SHRINKING:
                                    self.writes[irec].append(site)
                check = check_call(self.syntax, node, call)
                check.outcome = outcome
                check.guarded = self.comprehension_guard(check)
                if self.syntax.language == "rust" and not call.macro:
                    check.reachability = (
                        extracts_validator or lint.helper(call.method) or call.method.startswith("debug_assert")
                        or call.receiver is None and self.file.is_rust_test_helper(call.name, self.scope)
                    )
                checked = self.record(check)
                if not call.macro:
                    for argument in children(node):
                        if argument.kind() not in {"arguments", "argument_list"}:
                            self.visit(argument)
                return checked or checked_callback
            if checked_callback:
                return True
            if call.macro:
                return False
        target, value = binding(node)
        if kind in {"assignment", "augmented_assignment", "assignment_expression", "compound_assignment_expr"}:
            left = node.field("left")
            if left is not None and left.kind() in {"subscript", "index_expression"}:
                indexed = parts(left.field("value") or next(iter(children(left)), None))
                if indexed:
                    site = self.syntax.absolute(node)
                    self.writes[indexed].append(site)
                    self.alias_changes[indexed[0]].append(site)
        if target:
            self.mark_vector(node.field("type"), value)
            location = self.syntax.absolute(node)
            if len(target) > 1 or kind in {"augmented_assignment", "compound_assignment_expr"}:
                self.writes[target[:1]].append(location)
            if self.bindings.get(target) or len(target) > 1:
                self.alias_changes[target[0]].append(location)
                self.recorder_changes[target].append(location)
            self.bindings[target].append((location, value))
        elif kind in {"assignment", "let_declaration"}:
            pattern = node.field("left") or node.field("pattern")
            value = node.field("right") or node.field("value")
            if pattern is not None and value is not None and pattern.kind() in {
                    "pattern_list", "tuple_pattern", "list_pattern"} and value.kind() in {
                    "expression_list", "tuple", "list", "tuple_expression"}:
                targets, values = children(pattern), children(value)
                if len(targets) == len(values):
                    location = self.syntax.absolute(node)
                    shapes = [shape(v) for v in values] if self.syntax.language == "python" and len(values) > 1 else []
                    for entry, initial in zip(targets, values):
                        if target := parts(entry):
                            repeated_eval = (bool(shapes) and shapes.count(shape(initial)) > 1
                                             and (len(parts(initial)) >= 2 or bool(query(initial, *self.call_kinds))))
                            self.bindings[target].append((location, None if repeated_eval else initial))
                            self.recorder_changes[target].append(location)
        return any([self.visit(child) for child in children(node)])

    def record_mutable_borrow(self, node, site):
        if node.kind() != "reference_expression":
            return
        elements = children(node)
        if any(child.kind() == "mutable_specifier" for child in elements):
            if borrowed := parts(elements[-1]):
                self.alias_changes[borrowed[0]].append(site)
                self.writes[borrowed].append(site)

    def receiver_owner(self, node, before, seen=frozenset()):
        node = unwrap(node)
        if node is None:
            return ()
        if node.kind() in {"await_expression", "try_expression", "reference_expression"}:
            return self.receiver_owner(children(node)[-1], before, seen)
        if node.kind() == "struct_expression":
            return parts(node.field("name"))
        if node.kind() in CALLS:
            call = self.syntax.call(node)
            if call.receiver is not None:
                return self.receiver_owner(call.receiver, before, seen) if call.method in {
                    "unwrap", "expect", "clone", "as_ref"} else ()
            if len(call.name) > 1 and call.name[-2][:1].isupper():
                return call.name[:-1]
            target = self.file.resolve_function(call.name, self.scope)
            if target is not None:
                return parts(self.file.functions[target].field("return_type"))
        path = parts(node)
        if path == ("self",) and self.scope in self.file.functions:
            if any(parent.kind() == "impl_item" for parent in self.file.functions[self.scope].ancestors()):
                return self.scope[:-1]
        if len(path) == 1 and path not in seen:
            for declaration in query(self.body, "let_declaration"):
                if (self.syntax.absolute(declaration) < before and parts(declaration.field("pattern")) == path
                        and (annotation := parts(declaration.field("type")))):
                    return annotation
        if len(path) == 1 and path not in seen and (value := self.resolve(path, before)) is not None:
            return self.receiver_owner(value, self.syntax.absolute(value), seen | {path})
        return ()

    def resolve_alias(self, node, before, seen=frozenset(), *, follow_copies=True):
        node = unwrap(node)
        if node is None:
            return ()
        if node.kind() == "reference_expression":
            node = children(node)[-1]
        if follow_copies and node.kind() in CALLS and self.syntax.language == "rust":
            call = self.syntax.call(node)
            if call.method in {"clone", "to_owned", "to_vec"} and not call.arguments:
                node = call.receiver
        name = parts(node)
        if not name or name in seen:
            return ()
        root = name[:1]
        entries = [(site, value) for site, value in self.bindings.get(root, ()) if site < before]
        if len(entries) != 1:
            return name
        site, value = entries[0]
        if value is None or value.kind() == "reference_expression" and any(
                child.kind() == "mutable_specifier" for child in children(value)):
            return name
        alias = self.resolve_alias(value, site, seen | {name}, follow_copies=follow_copies)
        if alias and not any(site < changed < before for key in {root[0], alias[0]}
                             for changed in self.alias_changes[key]):
            if self.syntax.language == "python" and len(alias) >= 2:
                if any(w_start < site < w_end <= before for w_start, w_end in self.with_spans):
                    return name
                pure_checks = {c.location for c in self.checks
                               if c.kind == "assert" or c.kind.startswith(("assert", "raises", "warns", "deprecated"))}
                for call_node, call in self.calls:
                    call_site = self.syntax.absolute(call_node)
                    if site < call_site < before and call_site not in pure_checks and call.method not in {
                            "len", "bool", "str", "repr", "isinstance", "issubclass", "type", "id", "hash"}:
                        return name
            return (*alias, *name[1:])
        return name

    def recorder_path(self, node, before):
        node = unwrap(node)
        if node is not None and node.kind() == "reference_expression":
            node = children(node)[-1]
        path = parts(node)
        if not path:
            return ()
        root = path[:1]
        versions = [(site, value) for site, value in self.bindings.get(root, ()) if site < before]
        if len(versions) != 1 or versions[0][1] is None:
            return path
        start, value = versions[0]
        original = self.recorder_path(value, start)
        if not original:
            return path
        relevant = (root, original[:1], original)
        if any(start < site < before for key in relevant for site in self.recorder_changes[key]):
            return path
        if self.recorder_escapes is None:
            self.recorder_escapes = defaultdict(list)
            checked_sites = {check.location for check in self.checks}
            for call_node, call in self.calls:
                site = self.syntax.absolute(call_node)
                if call.macro or site in checked_sites or call.method in {"len", "bool", "str", "repr", "tuple", "list"}:
                    continue
                for argument in call.arguments:
                    value = argument.field("value") if argument.kind() == "keyword_argument" else argument
                    if value is not None and value.kind() == "reference_expression":
                        value = children(value)[-1]
                    if supplied := parts(value):
                        self.recorder_escapes[supplied].append(site)
        if any(start < site < before for key in relevant for site in self.recorder_escapes[key]):
            return path
        return (*original, *path[1:])

    def clone_source(self, node, before):
        node = unwrap(node)
        while node is not None:
            if node.kind() == "reference_expression":
                node = unwrap(children(node)[-1])
                continue
            if node.kind() == "call_expression":
                call = self.syntax.call(node)
                receiver = None
                if call.method in {"clone", "to_owned", "to_vec"} and not call.arguments:
                    receiver = call.receiver
                elif len(call.arguments) == 1 and call.name in {
                    ("Clone", "clone"), ("std", "clone", "Clone", "clone"), ("core", "clone", "Clone", "clone"),
                }:
                    receiver = call.arguments[0]
                return self.resolve_alias(receiver, before, follow_copies=False), before
            name = parts(node)
            entries = [(site, value) for site, value in self.bindings.get(name, ()) if site < before]
            if len(name) != 1 or len(entries) != 1:
                break
            site, value = entries[0]
            if any(site < change < before for change in self.alias_changes[name[0]]):
                break
            node, before = unwrap(value), site
        return (), before

    def checks_clone_equality(self, check):
        if check.operator == "==":
            for copied, original in ((check.left, check.right), (check.right, check.left)):
                source, copied_at = self.clone_source(copied, check.location)
                if source and source == self.resolve_alias(original, check.location, follow_copies=False):
                    if not any(copied_at < change < check.location for change in self.alias_changes[source[0]]):
                        return True
        return False

    def compares_itself(self, check, name, comments):
        operator, left, right = check.operator, check.left, check.right
        if operator not in {"==", "!=", "is", "is not"} or left is None or right is None:
            return False
        lhs = shape(left)
        rhs = shape(right)
        if lhs != rhs:
            alias = self.resolve_alias(left, check.location)
            if not (bool(alias) and alias == self.resolve_alias(right, check.location)):
                return False
            if self.syntax.language == "rust":
                return True
            tokens = {part for part in name.lower().replace("-", "_").split("_") if part}
            return not (("clone" in tokens or "cloned" in tokens) and bool(tokens & {"equal", "equality", "considered"}))
        if self.syntax.language == "python":
            if operator in {"!=", "is not"}:
                return not query(left, *self.call_kinds)
            lhs_node = unwrap(left)
            if operator in {"==", "is"} and lhs_node is not None and lhs_node.kind() == "call":
                lcall = self.syntax.call(lhs_node)
                if lcall.method[:1].isupper():
                    return False
        if operator not in {"==", "is"} or not query(left, *self.call_kinds):
            return True
        at = self.file.line_at(check.location)
        comment = " ".join(comments.get(position, "") for position in (at - 1, at))
        if any(lint.describes_distinct_inputs(text) for text in (name, comment)):
            return True
        if any(lint.suggests_repeatability(text) for text in (name, comment)):
            return False
        for companion in self.checks:
            if companion is check:
                continue
            for operand, other in ((companion.left, companion.right), (companion.right, companion.left)):
                if shape(operand) == lhs and (
                        companion.operator == "!=" and shape(other) != lhs
                        or companion.operator == "==" and (
                            literal(self.syntax, other) is not UNKNOWN or self.size(other, before=companion.location)
                            is not None)):
                    return False
        return True

    def measures_reachability(self):
        increments = {
            parts(node.field("left")) for node in query(self.body, "compound_assignment_expr")
            if any(child.kind() == "+=" for child in node.children())
            and (amount := integer(self.syntax, node.field("right"))) is not None and amount > 0
        }
        reverse = {">": "<", ">=": "<=", "<": ">", "<=": ">="}
        for check in self.checks:
            if check.guarded:
                continue
            for operand, other, operator in ((check.left, check.right, check.operator),
                                             (check.right, check.left, reverse.get(check.operator, check.operator))):
                value = integer(self.syntax, other)
                if parts(operand) in increments and value is not None and (
                        operator == ">" and value == 0 or operator in {"==", ">="} and value > 0):
                    return True
        return False

    def success_only(self, check):
        if check.kind == "check_returncode":
            return True
        predicate = check.predicate
        if predicate is not None and predicate.kind() in CALLS:
            call = self.syntax.call(predicate)
            return call.method in {"is_ok", "success"} and not call.arguments
        if check.operator == "==":
            for operand, other in ((check.left, check.right), (check.right, check.left)):
                if self.syntax.language == "rust" and operand is not None and other is not None:
                    status = self.syntax.call(operand) if operand.kind() in CALLS else None
                    expected = self.syntax.call(other) if other.kind() in CALLS else None
                    if (status is not None and status.method == "code" and not status.arguments
                            and expected is not None and expected.name == ("Some",)
                            and len(expected.arguments) == 1 and integer(self.syntax, expected.arguments[0]) == 0):
                        return True
                name = parts(operand)
                if name and name[-1] in {"returncode", "exit_code"} and integer(self.syntax, other) == 0:
                    return True
        return False

    def verifies_outcome(self, name):
        checks = [check for check in self.checks if check.outcome]
        if not checks:
            return False
        if lint.claims_effect(name):
            if self.syntax.language == "rust" and all(
                    self.success_only(check) or self.status_only_helper(check, frozenset()) for check in checks):
                return False
            observations = [check for check in checks if check.kind in RUST_ASSERTIONS | {"assert"}]
            if observations and all(self.success_only(check) for check in observations) and all(
                    self.success_only(check) or check.kind not in RUST_ASSERTIONS | {"assert"}
                    and check.kind in {"init", "expect", "check_returncode"} for check in checks):
                return False
            if all(self.success_only(check) for check in checks):
                return False
        if lint.claims_outcome(name) and all(
                check.predicate is not None and check.predicate.kind() in CALLS
                and self.syntax.call(check.predicate).method == "is_ok" for check in checks):
            return False
        if not all(check.kind in RUST_ASSERTIONS | {"assert"} for check in checks):
            return True
        return not self.setup_only(checks)

    def status_only_helper(self, check, seen):
        if check.source.kind() != "call_expression":
            return False
        call = self.syntax.call(check.source)
        target = self.file.resolve_function(call.name, self.scope)
        if target is None or target in seen:
            return False
        helper = Flow(self.file, self.file.syntax, body_of(self.file.functions[target]), target)
        helper.visit(helper.body)
        checks = [candidate for candidate in helper.checks if candidate.outcome]
        return bool(checks) and all(helper.success_only(candidate)
                                    or helper.status_only_helper(candidate, seen | {target}) for candidate in checks)

    def setup_only(self, checks):
        direct = {self.syntax.absolute(node): node for node in direct_statements(self.body)}
        if any(check.location not in direct for check in checks):
            return False
        seen = set()
        for check in checks:
            operands = (check.predicate,) if check.predicate is not None else (check.left, check.right)
            for operand in (part for part in operands if part is not None):
                accessors = {"len", "bool"}
                if self.syntax.language == "rust":
                    accessors.update({"is_empty", "exists", "is_dir", "is_file"})
                if any(self.syntax.call(call).method not in accessors
                       for call in query(operand, *self.call_kinds)):
                    return False
                seen.update(identifier.text() for identifier in query(operand, "identifier"))
        for node, call in self.calls:
            site = self.syntax.absolute(node)
            if site <= checks[-1].location:
                continue
            if site not in direct:
                if self.syntax.language != "rust":
                    continue
                declaration = node.parent()
                if (declaration is None or declaration.kind() != "let_declaration"
                        or child_text(declaration.field("pattern")) != "_"
                        or self.syntax.absolute(declaration) not in direct):
                    continue
            if call.method in {"drop", "close", "remove_dir_all", "unlink"}:
                continue
            if call.macro and call.method not in {"println", "eprintln", "dbg"}:
                continue
            if call.method in {"print", "println", "eprintln", "debug", "info", "warning"}:
                if any(query(arg, *self.call_kinds) for arg in call.arguments):
                    return True
            elif any(identifier.text() in seen for arg in call.arguments for identifier in query(arg, "identifier")):
                return True
        return False

    def observations(self, check):
        saved_loop_values = self.loop_values
        if hasattr(check, "loop_values"):
            self.loop_values = check.loop_values
        try:
            yield from self._check_observations(check)
        finally:
            self.loop_values = saved_loop_values

    def _check_observations(self, check):
        predicate = unwrap(check.predicate)
        negated = opposite(predicate)
        subject = negated or predicate
        positive = (negated is None) != (check.kind == "assertFalse")
        subject_path = parts(subject)
        if subject_path or subject is not None and subject.kind() in CALLS and self.syntax.language == "python":
            yield subject, positive
        if check.kind in {"expect", "unwrap"} and check.source.kind() == "call_expression":
            receiver = self.syntax.call(check.source).receiver
            if receiver is not None and receiver.kind() == "call_expression":
                search = self.syntax.call(receiver)
                if search.method in {"find", "first", "last", "get"}:
                    yield search.receiver, True
        if subject is not None and subject.kind() in CALLS:
            call = self.syntax.call(subject)
            if call.method == "is_empty" and not call.arguments:
                yield call.receiver, not positive
            elif positive and call.method in {"any", "contains", "contains_key", "is_some"}:
                receiver = call.receiver
                if call.method == "is_some":
                    if receiver is None or receiver.kind() not in CALLS:
                        return
                    search = self.syntax.call(receiver)
                    if search.method not in {"find", "first", "last", "get"}:
                        return
                    receiver = search.receiver
                if receiver is not None and receiver.kind() in CALLS:
                    previous = self.syntax.call(receiver)
                    if previous.method in {"iter", "iter_mut"}:
                        receiver = previous.receiver
                yield receiver, True
        reverse = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}
        for operand, other, operator in ((check.left, check.right, check.operator),
                                         (check.right, check.left, reverse.get(check.operator, check.operator))):
            if operand is None or other is None:
                continue
            if operand.kind() in CALLS:
                call = self.syntax.call(operand)
                if call.method == "len":
                    operand = call.receiver or (call.arguments[0] if call.arguments else None)
            known = literal(self.syntax, other)
            if isinstance(known, lint.SuffixedNumber):
                known = known.value
            if known is UNKNOWN:
                exact_size = self.size(other, before=check.location, exact=True)
                if exact_size is not None and (
                        other.kind() in {"list", "tuple", "set", "dictionary", "array_expression", "tuple_expression"}
                        or other.kind() == "macro_invocation" and macro_name(other) == ("vec",)):
                    known = exact_size
                elif exact_size is not None and exact_size > 0:
                    known = exact_size
                else:
                    min_size = self.size(other, before=check.location, exact=False)
                    if min_size is not None and min_size > 0:
                        known = min_size
            if operand is None or known is UNKNOWN or known is None:
                continue
            value = known
            if operator == "==":
                yield operand, bool(value)
            elif operator in {"!=", ">"} and not value or operator == ">=" and type(value) is int and value > 0:
                yield operand, True

    def recorder_kind(self, syntax, value):
        raw = rust_numeric_value(literal(syntax, value))
        if raw in ([], (), {}, False, 0):
            return "empty" if type(raw) in {list, tuple, dict} else "counter"
        if value.kind() in CALLS:
            call = syntax.call(value)
            if call.name in {("Vec", "new"), ("Vec", "default"), ("Vec", "with_capacity"),
                             ("VecDeque", "new"), ("list",)}:
                return "empty"
            if call.name[-2:] == ("Cell", "new") and call.arguments and rust_numeric_value(
                    literal(syntax, call.arguments[0])) in (False, 0):
                return "counter"
        return None

    def recorder_evidence(self):
        rust = self.syntax.language == "rust"
        uses = RustRecorderUses(self) if rust else None
        recorders = {}
        inputs = defaultdict(list)
        writes = defaultdict(list)
        calls = self.calls.copy()
        if rust:
            for identity, recorder in uses.recorders.items():
                recorders[identity] = recorder.kind
                for use in recorder.uses:
                    if use.producer is not None:
                        inputs[identity].append((use.producer, use.operation_site))
                    elif use.kind == "write" and use.node.kind() == "call_expression":
                        writes[identity].append((use.operation_site, use.node))
        else:
            for name, entries in self.bindings.items():
                if len(name) == 1 and len(entries) == 1:
                    (_, value), = entries
                    if value is not None and (kind := self.recorder_kind(self.syntax, value)):
                        recorders[name] = kind
            for node in query(self.body, "function_definition", "lambda"):
                if node.kind() == "function_definition" and not any(
                        parts(arg) == (function_name(node),) for _, call in self.calls for arg in call.arguments):
                    continue
                calls.extend((call, self.syntax.call(call)) for call in query(node, "call"))
            for node, call in calls:
                site = self.syntax.absolute(node)
                receiver = self.recorder_path(call.receiver, site)
                if receiver in recorders and call.method in RECORDING:
                    writes[receiver].append((site, node))
                for index, arg in enumerate(call.arguments):
                    slot = child_text(arg.field("name")) if arg.kind() == "keyword_argument" else index
                    arg = arg.field("value") if arg.kind() == "keyword_argument" else arg
                    path = self.recorder_path(arg, site)
                    if path[:-1] in recorders and path[-1] in RECORDING:
                        producer = self.file.resolve_function(call.name, self.scope) or call.name
                        inputs[path[:-1]].append(((producer, slot, path[-1]), site))

        positive = defaultdict(list)
        negative = defaultdict(list)
        observations = []
        for check in self.checks:
            for operand, present in self.observations(check):
                if operand is not None:
                    observations.append((operand, present, check))
                name = (uses.identity(uses.operand_syntax(check), operand) if rust else
                        self.recorder_path(operand, check.location))
                if name is not None and (rust or name):
                    (positive if present else negative)[name].append(check)
        controlled = {producer for name, checks in positive.items() for producer, site in inputs[name]
                      if not writes[name] and len({key for key, _ in inputs[name]}) == 1
                      and any(site < check.location for check in checks)}
        if rust:
            self.file.recorder_witnesses.update((producer, slot) for producer, slot, _ in controlled
                                               if producer in self.file.functions)
        checked_counters = self.checked_rust_counter_writes(uses, positive) if rust else ()
        for name in recorders.keys() - positive.keys():
            if name in negative and recorders[name] == "empty":
                if self.is_failure_collector(writes[name], checked_counters) and not inputs[name]:
                    continue
                if not rust and self._deleted_or_shrunk(name, negative[name], calls):
                    continue
                for check in negative[name]:
                    producers = {producer for producer, site in inputs[name] if site < check.location}
                    if producers & controlled:
                        continue
                    if rust and len(producers) == 1:
                        producer, slot, _ = next(iter(producers))
                        if producer in self.file.functions and not writes[name]:
                            self.file.recorder_absences.append(((producer, slot), self.file.line_at(check.location)))
                            continue
                    yield self.file.line_at(check.location)
            elif not rust and name in writes and name not in negative:
                methods = {parts(call.receiver) for _, call in calls if call.method not in RECORDING}
                if name not in methods and not self.is_read_in_checks(name):
                    for site, node in writes[name]:
                        if any(parent.kind() in {"lambda", "function_definition"}
                               for parent in node.ancestors() if offset(parent) > offset(self.body)):
                            yield self.file.line_at(site)
                            break
        if rust:
            for recorder in uses.recorders.values():
                if (site := recorder.unobserved_callback()) is not None:
                    yield self.file.line_at(site)
        else:
            yield from self.unobserved_python_assignments(recorders)
        self.detector_absences(observations)

    def _deleted_or_shrunk(self, name, checks, calls):
        limit = min(check.location for check in checks)
        deleted = False
        for node in query(self.body, "delete_statement"):
            site = self.syntax.absolute(node)
            if site < limit and any(parts(ident) == name for ident in query(node, "identifier")):
                deleted = True
                break
        if not deleted:
            deleted = any(
                site < limit and parts(call.receiver) == name and call.method in SHRINKING
                for node, call in calls if (site := self.syntax.absolute(node))
            )
        if not deleted:
            return False
        return any(
            self.syntax.absolute(node) < limit and any(
                parts(arg) == name for arg in call.arguments)
            for node, call in calls if call.method not in SHRINKING
        )

    def is_read_in_checks(self, name):
        return any(parts(node) == name for check in self.checks
                   for expression in (check.predicate, check.left, check.right) if expression is not None
                   for node in query(expression, "identifier"))

    def unobserved_python_assignments(self, recorders):
        reported = set()
        for closure in query(self.body, "lambda", "function_definition"):
            is_function = closure.kind() == "function_definition"
            nonlocal_names = {child.text() for statement in (
                query(closure, "nonlocal_statement") if is_function else []) for child in children(statement)}
            for statement in query(closure, "assignment", "augmented_assignment"):
                name, _ = binding(statement)
                if (recorders.get(name) == "counter" and
                        (not is_function or name[0] in nonlocal_names) and not self.is_read_in_checks(name)):
                    reported.add(self.file.line_at(self.syntax.absolute(statement)))
        yield from sorted(reported)

    def checked_rust_counter_writes(self, uses, positive):
        checked = []
        for identity, checks in positive.items():
            recorder = uses.recorders[identity]
            if recorder.kind != "counter":
                continue
            writes = [use for use in recorder.uses if use.kind == "write"]
            if not writes or any(use.closures or use.node.kind() != "compound_assignment_expr" or
                                 child_text(use.node.field("operator")) != "+=" or
                                 integer(self.syntax, use.node.field("right")) != 1 for use in writes):
                continue
            site = max((check.location for check in checks if not check.guarded), default=-1)
            checked.append((site, min(use.operation_site for use in writes), max(use.operation_site for use in writes)))
        return checked

    def is_failure_collector(self, sites, checked_counters=()):
        if not sites:
            return False

        def mismatch(condition):
            operator, left, right = split_operands(condition)
            if self.syntax.language == "rust" and operator in {"||", "&&"}:
                return mismatch(left) and mismatch(right)
            return operator in {"!=", "not in", ">", "<", ">=", "<="} or opposite(condition) is not None

        blocks = [(self.syntax.absolute(body), self.syntax.absolute(body) + body.range().end.index - offset(body), runs)
                  for _, _, body, runs in self.loops if body is not None]
        for site, node in sites:
            loops = [(first, end, runs) for first, end, runs in blocks if first <= site < end]
            if not loops or any(not runs and not any(first <= low <= high < end <= check
                                                     for check, low, high in checked_counters)
                                for first, end, runs in loops):
                return False
            branch = next((parent for parent in node.ancestors() if parent.kind() in
                           {"if_statement", "if_expression"}), None)
            if branch is None or not mismatch(branch.field("condition")):
                return False
        return True

    def rust_collection_source(self, call):
        if call.receiver is not None or len(call.arguments) != 1:
            return None
        target = self.file.resolve_function(call.name, self.scope)
        if target is None:
            return None
        function = self.file.functions[target]
        parameters = children(function.field("parameters"))
        statements = list(direct_statements(body_of(function)))
        if len(parameters) != 1 or len(statements) != 1:
            return None
        result = unwrap(statements[0])
        if result.kind() != "call_expression":
            return None
        collect = self.syntax.call(result)
        parameter = parts(parameters[0].field("pattern"))
        if collect.method != "collect" or not parameter:
            return None
        source = collect.receiver
        while source is not None and source.kind() == "call_expression":
            step = self.syntax.call(source)
            if step.method == "iter" and parts(step.receiver) == parameter:
                return call.arguments[0]
            if step.method not in {"map", "filter", "filter_map", "enumerate", "copied", "cloned"}:
                break
            source = step.receiver
        return None

    def positive_sources(self, node, site):
        while node is not None:
            node = unwrap(node)
            if node.kind() == "reference_expression":
                node = children(node)[-1]
                continue
            yield node
            name = parts(node)
            if name:
                binding_site = max((start for start, _ in self.bindings.get(name, ()) if start < site), default=-1)
                if any(binding_site < changed < site for changed in self.writes[name]):
                    return
                value = self.resolve(name, site)
                if value is None or shape(value) == shape(node):
                    return
                node, site = value, binding_site
                continue
            if node.kind() in CALLS:
                call = self.syntax.call(node)
                if call.method in {"iter", "into_iter", "filter", "filter_map", "map", "collect",
                                   "enumerate", "copied", "cloned", "as_ref", "as_slice"}:
                    node = call.receiver
                    continue
                if self.syntax.language == "rust" and (source := self.rust_collection_source(call)) is not None:
                    node = source
                    continue
            return

    def checked_detectors(self):
        for check in self.checks:
            if check.guarded:
                continue
            for operand, present in self.observations(check):
                if present and operand is not None:
                    for source in self.positive_sources(operand, check.location):
                        if producer := self.detector(source):
                            yield producer

    def detector_absences(self, observations):
        present_values = set()
        candidates = []
        for operand, present, check in observations:
            if check.guarded:
                continue
            name = parts(operand)
            if name and (self.writes.get(name) or self.collection_growth.get(name)):
                continue
            value = self.resolve(name, check.location) if name else operand
            if value is None:
                continue
            if present:
                for source in self.positive_sources(value, check.location):
                    present_values.add(shape(source))
                    if producer := self.detector(source):
                        self.file.detectors.append((producer, True, self.file.line_at(check.location)))
            else:
                candidates.append((value, check.location))
        reported = set()
        for value, site in candidates:
            if any(self.runtime_inventory(source) and shape(source) not in present_values
                   for source in self.sweep_sources(value)):
                self.file.detectors.append((("sweep", shape(value)), False, self.file.line_at(site)))
                continue
            producer = self.detector(value)
            if producer is not None and producer not in reported:
                self.file.detectors.append((producer, False, self.file.line_at(site)))
                reported.add(producer)

    def sweep_sources(self, node):
        if self.syntax.language == "python":
            node = self.unwrap_materializer(node)
            if node.kind() in {"list_comprehension", "set_comprehension", "dictionary_comprehension",
                               "generator_expression"}:
                for clause in children(node):
                    if clause.kind() == "for_in_clause":
                        source = clause.field("right")
                        yield self.resolve(parts(source), self.syntax.absolute(source)) or source
            return
        if node.kind() != "call_expression":
            return
        call = self.syntax.call(node)
        if call.method != "collect":
            return
        source = call.receiver
        filtered = False
        while source is not None and source.kind() == "call_expression":
            step = self.syntax.call(source)
            if step.method not in {"filter", "filter_map", "map", "flatten", "iter", "into_iter",
                                   "unwrap", "expect", "copied", "cloned", "enumerate"}:
                break
            filtered |= step.method in {"filter", "filter_map"}
            source = step.receiver
        if filtered and source is not None:
            yield self.resolve(parts(source), self.syntax.absolute(source)) or source

    def unwrap_materializer(self, node):
        while node is not None and node.kind() == "call":
            call = self.syntax.call(node)
            if call.receiver is not None or call.method not in {"list", "tuple", "set", "sorted"} or (
                    len(call.arguments) != 1):
                break
            node = call.arguments[0]
        return node

    def runtime_inventory(self, node):
        if self.syntax.language == "python":
            node = self.unwrap_materializer(node)
        while node is not None and node.kind() in CALLS:
            call = self.syntax.call(node)
            if self.syntax.language == "python":
                return call.method in {"listdir", "scandir", "glob", "iglob", "rglob", "iterdir"}
            if call.method in {"read_dir", "glob", "glob_with"} or call.name[-2:] == ("WalkDir", "new"):
                return True
            if call.method not in {"unwrap", "expect", "unwrap_or_default", "flatten", "map", "filter",
                                   "filter_map", "collect", "into_iter", "iter"}:
                return False
            node = call.receiver
        return False

    def detector(self, node):
        if node.kind() not in CALLS:
            return None
        call = self.syntax.call(node)
        target = self.file.resolve_function(call.name, self.scope)
        if target is None or call.receiver is not None:
            return None
        function = self.file.functions[target]
        body = body_of(function)
        returns = function.field("return_type")
        while returns is not None and returns.kind() == "type" and children(returns):
            returns = children(returns)[0]
        annotation = parts(returns)
        if annotation[-1:] in {("Vec",), ("VecDeque",), ("HashSet",), ("BTreeSet",), ("list",), ("set",)}:
            return target[-1], shape(body)
        if any(self.syntax.call(part).method in {"append", "push", "extend", "collect"}
               for part in query(body, *self.call_kinds) if part.kind() != "macro_invocation"):
            return target[-1], shape(body)
        return None


class File:
    def __init__(self, source, language, path, scan_root=None, *, syntax=None):
        self.syntax = syntax or Syntax.parse(source, language)
        self.lines = [0]
        for index, char in enumerate(source):
            if char == "\n":
                self.lines.append(index + 1)
        self.path = path
        self.scan_root = scan_root
        self.module_files = {path.resolve(): self}
        self.module_context = None
        self.functions = {}
        self.function_items = []
        self.bases = {}
        self.macros = {}
        self.constants = {}
        self.imports = {}
        self.glob_imports = defaultdict(list)
        self.detectors = []
        self.recorder_witnesses = set()
        self.recorder_absences = []
        self.helper_checks = {}
        self.pending_helpers = set()
        self.incomplete = []
        self.setup_growth = defaultdict(list)
        self.index()

    def line_at(self, position):
        return bisect_right(self.lines, position)

    def functions_in(self, syntax):
        kind = "function_definition" if syntax.language == "python" else "function_item"
        return query(syntax.root, kind)

    def index(self):
        rust = self.syntax.language == "rust"
        for node in self.functions_in(self.syntax):
            if body_of(node) is not None and function_name(node):
                name = (*namespace(node), function_name(node))
                self.function_items.append((name, node))
                self.functions.setdefault(name, node)
        if not rust:
            for names, node in self.function_items:
                if names[-1] in {"setup_module", "setup_class", "setup_method", "setUp", "setUpClass"}:
                    setup_body = body_of(node)
                    for stmt in children(setup_body) if setup_body is not None else ():
                        if stmt.kind() != "expression_statement":
                            continue
                        expr = next(iter(children(stmt)), None)
                        if expr is not None and expr.kind() == "call":
                            scall = self.syntax.call(expr)
                            if scall.receiver is not None and scall.method in {"append", "add"}:
                                if target := parts(scall.receiver):
                                    self.setup_growth[target].append(1)
            for node in query(self.syntax.root, "class_definition"):
                bases = node.field("superclasses")
                if bases is not None:
                    self.bases[(*namespace(node), function_name(node))] = [
                        name for base in children(bases) if (name := parts(base))
                    ]
        declarations = ("const_item", "static_item", "use_declaration", "macro_definition") if rust else (
            "assignment", "import_statement", "import_from_statement")
        table = defaultdict(list)
        for node in query(self.syntax.root, *declarations):
            owner = namespace(node)
            kind = node.kind()
            if kind == "assignment" and any(parent.kind() in FUNCTIONS for parent in node.ancestors()):
                continue
            if kind == "macro_definition":
                self.macros[(*owner, function_name(node))] = node
            elif kind == "use_declaration":
                self.index_rust_import(node.field("argument"), owner)
            elif kind.startswith("import"):
                for child in node.field_children("name"):
                    name = child.field("name") or child
                    alias = child.field("alias")
                    if name is not None:
                        module = child_text(node.field("module_name"))
                        relative = len(module) - len(module.lstrip("."))
                        prefix = tuple(module.lstrip(".").split(".")) if module.lstrip(".") else ()
                        path = tuple(name.text().split("."))
                        key = (*owner, child_text(alias) or path[0])
                        if not module and alias is None:
                            path = path[:1]
                        self.imports[key] = (*("." for _ in range(relative)), *prefix, *path)
            else:
                name, value = binding(node)
                if name and value is not None:
                    table[(*owner, *name)].append(value)
        self.constants = {name: entries[0] for name, entries in table.items() if len(entries) == 1}

    def index_rust_import(self, node, scope):
        for path, alias in rust_imports(node):
            if alias is None:
                self.glob_imports[scope].append(path)
            else:
                self.imports[(*scope, alias)] = path

    def constant(self, name, scope):
        definition = self.fixture_definition(name, scope, "constants")
        return definition[2] if definition else None

    def fixture_function(self, name, scope):
        if self.syntax.language == "python":
            target = self.resolve_function(name, scope)
            if target is not None:
                function = self.functions[target]
                decorator = function.parent()
                if decorator.kind() != "decorated_definition" or all(
                        child_text(next(iter(children(part)), None)) in {"staticmethod", "classmethod"}
                        for part in children(decorator) if part.kind() == "decorator"):
                    return self, target, function
        return self.fixture_definition(name, scope, "functions")

    def fixture_definition(self, name, scope, table, seen=frozenset()):
        if not name:
            return None
        identity = self.path, name, scope
        if identity in seen:
            return None
        seen = seen | {identity}
        definitions = getattr(self, table)
        rust = self.syntax.language == "rust"
        if rust and name[0] in {"self", "super", "crate"}:
            while scope in self.functions:
                scope = scope[:-1]
            return self.rust_definition(name, scope, table, seen)
        for end in range(len(scope), -1, -1):
            owner = scope[:end]
            candidate = (*owner, *name)
            if candidate in definitions:
                return self, candidate, definitions[candidate]
            if not rust and name[:1] in {("self",), ("cls",)} and (*owner, *name[1:]) in definitions:
                candidate = (*owner, *name[1:])
                return self, candidate, definitions[candidate]
            if imported := self.imports.get((*owner, name[0])):
                path = (*imported, *name[1:])
                if rust:
                    return self.rust_definition(path, owner, table, seen)
                return self.python_definition(path, table, seen)
            if rust and owner in self.glob_imports:
                matches = [result for glob in self.glob_imports[owner]
                           if (result := self.rust_definition((*glob, *name), owner, table, seen))]
                if len(matches) == 1:
                    return matches[0]
        if not rust and len(name) == 2 and table == "constants":
            if (script := self.python_script(name[0])) is not None:
                return script.fixture_definition(name[1:], (), table, seen)
        return None

    def rust_definition(self, name, scope, table, seen):
        if name[0] == "crate":
            absolute = name[1:]
        elif name[0] in {"self", "super"}:
            module = self.rust_context()[1]
            parent = (*module, *scope)
            for part in name:
                if part == "super":
                    parent = parent[:-1]
                elif part != "self":
                    break
            while name and name[0] in {"self", "super"}:
                name = name[1:]
            absolute = (*parent, *name)
        elif name[0] == self.rust_context()[2]:
            absolute = name[1:]
        else:
            for end in range(len(scope), -1, -1):
                if (candidate := (*scope[:end], *name)) in getattr(self, table):
                    return self, candidate, getattr(self, table)[candidate]
            return None
        if not absolute:
            return None
        source_root, module, _ = self.rust_context()
        definitions = getattr(self, table)
        if absolute[:len(module)] == module and (local := absolute[len(module):]) in definitions:
            return self, local, definitions[local]
        root = project_root(self.path.resolve(), self.scan_root, {"Cargo.toml", ".git"})
        if self.scan_root is None and not ((root / "Cargo.toml").is_file() or (root / ".git").exists()):
            return None
        for depth in range(len(absolute) - 1, -1, -1):
            stem = source_root.joinpath(*absolute[:depth])
            paths = ((stem.with_suffix(".rs"), stem / "mod.rs") if depth else
                     (stem / "lib.rs", stem / "main.rs"))
            available = [path for path in paths if path.is_file()]
            if len(available) == 1:
                file = self.load_module(available[0])
                if file is not None:
                    return file.fixture_definition(absolute[depth:], (), table, seen)
        return None

    def rust_context(self):
        if self.module_context is None:
            path = self.path.resolve()
            root = project_root(path, self.scan_root, {"Cargo.toml", ".git"})
            source = next((directory for directory in path.parents if directory.is_relative_to(root)
                           and ((directory / "lib.rs").is_file() or (directory / "main.rs").is_file())),
                          root / "src")
            module = path.relative_to(source).with_suffix("").parts if path.is_relative_to(source) else ()
            if module and module[-1] in {"mod", "lib", "main"}:
                module = module[:-1]
            package = ""
            try:
                config = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
                package = config.get("lib", {}).get("name") or config.get("package", {}).get("name", "")
            except (OSError, ValueError):
                pass
            self.module_context = source, module, package.replace("-", "_") if isinstance(package, str) else ""
        return self.module_context

    def python_definition(self, name, table, seen):
        if self.scan_root is None or len(name) < 2:
            return None
        relative = sum(part == "." for part in name)
        path = self.path.resolve()
        root = project_root(path, self.scan_root, {".git", "pyproject.toml", "setup.py"})
        if relative >= len(path.parents):
            return None
        bases = (path.parents[relative - 1],) if relative else tuple(
            base for parent in path.parents if parent.is_relative_to(root) for base in (parent, parent / "src"))
        module, target = name[relative:-1], name[-1:]
        for base in bases:
            stem = base.joinpath(*module)
            for candidate in (stem.with_suffix(".py"), stem / "__init__.py"):
                if candidate.is_file() and (file := self.load_module(candidate)) is not None:
                    return file.fixture_definition(target, (), table, seen)
        return None

    def python_script(self, alias):
        if self.scan_root is None:
            return None

        def args(node, callee):
            if node is not None and node.kind() == "call":
                call = self.syntax.call(node)
                if call.name == tuple(callee.split(".")):
                    return call.arguments
            return []

        module = args(self.constants.get((alias,)), "importlib.util.module_from_spec")
        spec = args(self.constants.get(parts(module[0])), "importlib.util.spec_from_loader") if len(module) == 1 else []
        if len(spec) != 2:
            return None
        loader = parts(spec[1])
        source = args(self.constants.get(loader), "importlib.machinery.SourceFileLoader")
        if len(source) != 2:
            return None
        path = args(source[1], "str")
        if len(path) != 1:
            return None
        expression = self.constants.get(parts(path[0]))
        op, parent, filename = split_operands(expression)
        if op != "/" or parent.kind() != "subscript":
            return None
        resolve = parent.field("value")
        if resolve is None or not resolve.matches(pattern="Path(__file__).resolve().parents"):
            return None
        level = integer(self.syntax, parent.field("subscript"))
        name = literal(self.syntax, filename)
        if level is not None and 0 <= level < len(self.path.resolve().parents) and isinstance(name, str):
            if any(self.syntax.call(node).name == (*loader, "exec_module") and
                   [parts(arg) for arg in self.syntax.call(node).arguments] == [(alias,)]
                   for node in direct_statements(self.syntax.root) if node.kind() == "call"):
                return self.load_module(self.path.resolve().parents[level] / name)
        return None

    def load_module(self, candidate):
        candidate = candidate.resolve()
        if candidate == self.path.resolve():
            return self
        if candidate not in self.module_files:
            root = project_root(self.path, self.scan_root, {".git", "Cargo.toml", "pyproject.toml", "setup.py"})
            file = None
            if candidate.is_relative_to(root):
                try:
                    if self.syntax.language == "python":
                        with tokenize.open(candidate) as stream:
                            source = stream.read()
                    else:
                        source = candidate.read_text(encoding="utf-8")
                    syntax = Syntax.parse(source, self.syntax.language)
                    if self.syntax.language != "rust" or not rust_tree_too_deep(syntax.root):
                        file = File(source, self.syntax.language, candidate, self.scan_root, syntax=syntax)
                        file.module_files = self.module_files
                except (OSError, UnicodeError, ValueError, SyntaxError, RecursionError):
                    pass
            self.module_files[candidate] = file
        return self.module_files[candidate]

    def python_import(self, name, scope):
        if name:
            for depth in range(len(scope), -1, -1):
                if qualified := self.imports.get((*scope[:depth], name[0])):
                    return (*qualified, *name[1:])
        return ()

    def python_method(self, owner, name, seen=frozenset()):
        if not owner or owner in seen:
            return None
        target = (*owner, *name)
        if target in self.functions:
            return target
        for base in self.bases.get(owner, ()):
            for depth in range(len(owner) - 1, -1, -1):
                parent = (*owner[:depth], *base)
                if parent in self.bases or (*parent, *name) in self.functions:
                    target = self.python_method(parent, name, seen | {owner})
                    if target is not None:
                        return target
        return None

    def resolve_function(self, name, scope, *, macro=False):
        if not name:
            return None
        definitions = self.macros if macro else self.functions
        if name[0] == "self" and self.syntax.language == "python":
            return self.python_method(scope[:-1], name[1:])
        if self.syntax.language == "rust" and not macro:
            definition = self.fixture_definition(name, scope, "functions")
            return definition[1] if definition is not None and definition[0] is self else None
        if name[0] == "crate":
            name = name[1:]
        for count in range(len(scope), -1, -1):
            owner = scope[:count]
            if name[0] == "super" and count:
                candidate = (*owner[:-1], *name[1:])
            elif name[0] == "self":
                candidate = (*owner, *name[1:])
            else:
                candidate = (*owner, *name)
            if candidate in definitions:
                return candidate
            imported = self.imports.get((*owner, name[0]))
            if imported:
                candidate = (*imported, *name[1:])
                if candidate in definitions:
                    return candidate
        return None

    def checks_in_helper(self, target, macro):
        key = macro, target
        if key in self.helper_checks:
            return self.helper_checks[key]
        if key in self.pending_helpers:
            return False
        self.pending_helpers.add(key)
        try:
            if macro:
                definition = self.macros[target]
                checks = False
                for rule in query(definition, "macro_rule"):
                    expansion = rule.field("right")
                    if expansion is None:
                        continue
                    source = expansion.text()
                    edits = [(offset(part) - offset(expansion), part.range().end.index - offset(expansion))
                             for part in query(expansion, "metavariable")]
                    for start, end in reversed(edits):
                        source = source[:start] + "tq_metavariable" + source[end:]
                    prefix = "fn tq() {"
                    syntax = Syntax.parse(prefix + source[1:-1] + "}", "rust")
                    body = syntax.root.find(kind="block")
                    flow = Flow(self, syntax, body, target[:-1])
                    flow.visit(body)
                    checks |= any(check.outcome for check in flow.checks)
            else:
                function = self.functions[target]
                flow = Flow(self, self.syntax, body_of(function), target)
                flow.visit(flow.body)
                checks = any(check.outcome and (check.kind not in FAILURES
                             and (check.kind not in {"expect", "unwrap_or_else"}
                                  or self.timeout_check(check))
                             and not check.kind.startswith("debug_assert")
                             or target[-1].startswith(("assert", "check", "verify"))
                             or check.kind == "panic" and any(
                                 parent.kind() == "impl_item" for parent in function.ancestors()))
                             for check in flow.checks)
                if not checks and self.syntax.language == "python":
                    returned = [node for node in query(body_of(function), "return_statement")
                                if not any(p.kind() == "function_definition" and offset(p) > offset(function)
                                           for p in node.ancestors())]
                    if returned and (ret_val := next(iter(children(returned[-1])), None)) is not None:
                        inner = self.functions.get((*target, child_text(ret_val)))
                        if inner is not None and body_of(inner) is not None:
                            inner_flow = Flow(self, self.syntax, body_of(inner), (*target, child_text(ret_val)))
                            inner_flow.visit(inner_flow.body)
                            checks = any(check.outcome for check in inner_flow.checks)
            self.helper_checks[key] = checks
            return checks
        finally:
            self.pending_helpers.remove(key)

    def timeout_check(self, check):
        call = self.syntax.call(check.source)
        return (call.receiver is not None and unwrap(call.receiver).kind() in CALLS
                and self.syntax.call(unwrap(call.receiver)).method in {"recv_timeout", "wait_timeout", "timeout"})

    _RUST_SETUP_PREFIXES = (
        "build_", "make_", "create_", "setup_", "layout_", "menu_", "generic_",
        "load_", "read_", "open_", "run_", "new_", "init_",
    )

    def is_rust_test_helper(self, name, scope):
        if not name:
            return False
        method = name[-1]
        if len(name) == 1 and (*scope[:-1], method) in self.functions:
            return True
        if (target := self.resolve_function(name, scope, macro=False)) is not None:
            return (
                lint.helper(target[-1])
                or target[-1].startswith(("assert", "check", "verify"))
                or (
                    any(owner.kind() == "impl_item" for owner in self.functions[target].ancestors())
                    and not method.startswith(self._RUST_SETUP_PREFIXES)
                    and ("tests" in self.path.parts or "src" not in self.path.parts)
                )
            )
        if (helper := self.fixture_function(name, scope)) is not None:
            owner_file, _, _ = helper
            return (
                ("tests" in owner_file.path.parts or lint.helper(method)
                 or method.startswith(("assert", "check", "verify")))
                and not method.startswith(self._RUST_SETUP_PREFIXES)
            )
        return False

    def _rust_helper_verifies(self, target, method, caller_scope, macro):
        definition = self.functions[target]
        associated = any(owner.kind() == "impl_item" for owner in definition.ancestors())
        constructor = method in {"new", "default", "from", "try_from", "into", "parse", "build", "clone"}
        same_file = caller_scope is not None
        if method.startswith(self._RUST_SETUP_PREFIXES) and not lint.helper(method):
            return False, False
        if not same_file and not associated and "tests" not in self.path.parts and not (
                lint.helper(method) or method.startswith(("assert", "check", "verify"))):
            return False, False
        if associated and constructor:
            return False, False
        if same_file and not associated and not lint.helper(method):
            owner = caller_scope
            while owner in self.functions:
                owner = owner[:-1]
            if target[:-1] != owner and target[:-1] != caller_scope:
                return False, False
        parameters = definition.field("type_parameters")
        has_bounds = (
            parameters is not None and bool(query(parameters, "trait_bounds"))
            or any(child.kind() == "where_clause" and bool(query(child, "trait_bounds"))
                   for child in definition.children())
        )
        if method.startswith(("assert", "check")) and has_bounds:
            return True, True
        verifies = self.checks_in_helper(target, macro)
        return verifies, verifies

    def check_call(self, call, scope):
        method = call.method
        if call.macro and method in RUST_ASSERTIONS | FAILURES:
            return True, True
        if (target := self.resolve_function(call.name, scope, macro=call.macro)) is not None:
            if self.syntax.language == "rust" and not call.macro:
                if (call.receiver is None and not method.startswith(("assert", "check", "verify"))
                        and any(parent.kind() == "impl_item" for parent in self.functions[target].ancestors())):
                    return False, False
                return self._rust_helper_verifies(target, method, scope, False)
            verifies = self.checks_in_helper(target, call.macro)
            return verifies or lint.helper(method) and not call.macro, verifies
        if self.syntax.language == "rust" and not call.macro:
            if (helper := self.fixture_function(call.name, scope)) is not None:
                owner_file, target, _ = helper
                return owner_file._rust_helper_verifies(target, method, None, False)
        if method in {"check_returncode", "assert_that"} or lint.helper(method) or (
                self.syntax.language == "python" and call.receiver is not None
                and method in {"fnmatch_lines", "fnmatch_lines_random", "re_match_lines", "re_match_lines_random",
                               "no_fnmatch_line", "no_re_match_line"}) or (
                self.syntax.language == "rust" and method.startswith("debug_assert")):
            return True, True
        return False, False

    def python_test_initial(self, fn):
        parent = fn.parent()
        if parent is None or parent.kind() != "decorated_definition":
            return ()
        strategies = []
        param_values = defaultdict(list)
        param_nodes = children(fn.field("parameters")) if fn.field("parameters") is not None else ()
        fn_params = []
        for entry in param_nodes:
            pname = child_text(entry.field("name")) if entry.kind().startswith("default") else child_text(entry)
            if pname and pname not in {"self", "cls"}:
                fn_params.append(pname.lstrip("*"))
        param_rows = [{}]
        for dec in children(parent):
            if dec.kind() != "decorator":
                continue
            call_node = next((c for c in children(dec) if c.kind() == "call"), None)
            if call_node is None:
                continue
            dcall = self.syntax.call(call_node)
            if dcall.method == "given":
                pos = []
                for arg in dcall.arguments:
                    if arg.kind() == "keyword_argument":
                        kname = child_text(arg.field("name"))
                        if kname and arg.field("value") is not None:
                            strategies.append((kname, arg.field("value")))
                    else:
                        pos.append(arg)
                if pos and len(fn_params) >= len(pos):
                    for pname, strat in zip(fn_params[-len(pos):], pos):
                        strategies.append((pname, strat))
            elif dcall.method == "parametrize":
                argnames = None
                argvalues = None
                positional = [a for a in dcall.arguments if a.kind() != "keyword_argument"]
                for a in dcall.arguments:
                    if a.kind() == "keyword_argument":
                        k = child_text(a.field("name"))
                        if k == "argnames":
                            argnames = a.field("value")
                        elif k == "argvalues":
                            argvalues = a.field("value")
                if argnames is None and positional:
                    argnames = positional[0]
                if argvalues is None and len(positional) >= 2:
                    argvalues = positional[1]
                names_list = []
                if argnames is not None:
                    raw = literal(self.syntax, argnames)
                    if isinstance(raw, str):
                        names_list = [part.strip() for part in raw.split(",") if part.strip()]
                    elif isinstance(raw, (list, tuple)):
                        names_list = [str(part).strip() for part in raw if str(part).strip()]
                if names_list and argvalues is not None and argvalues.kind() in {"list", "tuple"}:
                    dec_rows = []
                    for row in children(argvalues):
                        if row.kind() == "call" and self.syntax.call(row).method == "param":
                            p_args = [a for a in self.syntax.call(row).arguments if a.kind() != "keyword_argument"]
                        elif len(names_list) == 1:
                            p_args = [row]
                        elif row.kind() in {"list", "tuple"}:
                            p_args = children(row)
                        else:
                            p_args = []
                        if len(p_args) == len(names_list):
                            row_map = {}
                            for kname, pval in zip(names_list, p_args):
                                param_values[kname].append(pval)
                                row_map[kname] = pval
                            dec_rows.append(row_map)
                    if dec_rows and len(param_rows) * len(dec_rows) <= 64:
                        param_rows = [{**prev, **cur} for prev in param_rows for cur in dec_rows]
                    else:
                        param_rows = []
        if param_values:
            strategies.append(("__params__", dict(param_values)))
        if len(param_rows) > 1 or (len(param_rows) == 1 and param_rows[0]):
            strategies.append(("__param_rows__", tuple(param_rows)))
        return tuple(strategies)

    def inventory(self):
        if self.syntax.language == "python":
            if any(part in {"example_scripts", "plugins_integration"} for part in self.path.parts):
                return
            for names, fn in self.function_items:
                if not names[-1].startswith("test") or any(
                        parent.kind() in FUNCTIONS for parent in fn.ancestors()):
                    continue
                parent = fn.parent()
                start = offset(parent) if parent.kind() == "decorated_definition" else offset(fn)
                initial = self.python_test_initial(fn)
                yield self.syntax, fn, Test(names[-1], ".".join((
                    *self.path.with_suffix("").parts, *names)), line(fn), self.line_at(start),
                    fn.range().end.line + 1, fn.range().start.column, qualified="::".join(names)), (), initial
            return
        for names, fn in self.function_items:
            if item := self.rust_test(self.syntax, fn, names):
                yield item
        for macro in query(self.syntax.root, "macro_invocation"):
            path = macro_name(macro)
            if path and path[-1] == "proptest":
                for syntax, fn, strategies in self.syntax.property_items(macro):
                    names = (*namespace(macro), function_name(fn))
                    item = self.rust_test(syntax, fn, names, strategies.items())
                    if item:
                        yield item
                    self.incomplete.extend(syntax.macro_errors)

    def rust_test(self, syntax, fn, names, initial=()):
        attrs = attributes(fn)
        marked = {attribute_name(attr) for attr in attrs}
        if (not attrs or not any(path and path[-1] in {"test", "rstest", "test_case"}
                                 for path in marked) or any(path and path[-1] == "template" for path in marked)):
            return None
        start = self.line_at(syntax.absolute(attrs[0]))
        marker = next((child for child in fn.children() if child.kind() == "fn"), fn)
        site = self.line_at(syntax.absolute(marker))
        stop = syntax.absolute(fn) + len(fn.text())
        end = self.line_at(stop - 1)
        column = syntax.absolute(marker) - self.lines[site - 1]
        test = Test(names[-1], "::".join(names), site, start, end, column,
                    qualified="::".join(names),
                    span_columns=(syntax.absolute(attrs[0]) - self.lines[start - 1], stop - self.lines[end - 1]))
        return syntax, fn, test, marked, initial


def python_string(node):
    node = unwrap(node)
    if node is None:
        return False
    if node.kind() == "concatenated_string":
        return all(python_string(part) for part in children(node))
    return node.kind() == "string" and not node.children()[0].text().lower().startswith(
        ("b", "f", "rf", "t", "rt", "rb")
    )


def rust_string(node):
    node = unwrap(node)
    return node is not None and node.kind() in {"string_literal", "raw_string_literal"} and node.text().startswith(
        ('"', 'r"', "r#")
    )


def python_membership(call):
    args = {}
    for index, arg in enumerate(call.arguments):
        if arg.kind() == "keyword_argument":
            args[child_text(arg.field("name"))] = arg.field("value")
        else:
            args[index] = arg
    return args.get(0, args.get("member")), unwrap(args.get(1, args.get("container")))


def python_golden(call):
    args = call.arguments
    if call.name[-2:] == ("golden", "check") and len(args) >= 3:
        return args[2]
    if call.method in {"assert_golden", "assert_snapshot", "assert_match_snapshot", "check_snapshot"} or (
        call.method == "assert_match" and call.name[-2:-1] == ("snapshot",)
    ):
        return next(iter(args), None)
    return None


RUST_SNAPSHOTS = {"assert_snapshot", "assert_debug_snapshot", "assert_display_snapshot",
                  "assert_json_snapshot", "assert_yaml_snapshot", "assert_toml_snapshot",
                  "assert_ron_snapshot", "assert_csv_snapshot", "assert_binary_snapshot"}


def rust_snapshot(call, node):
    if call.arguments:
        return call.arguments[-1]
    tree = macro_tree(node)
    if tree is not None:
        tokens = tree.children()
        for index, token in enumerate(tokens):
            if token.kind() == "@" and index >= 2 and tokens[index - 1].kind() == ",":
                operand = tree.text()[1:offset(tokens[index - 1]) - offset(tree)]
                parsed = Syntax.parse("fn tq() { tq(" + operand + "); }", "rust")
                args = parsed.root.find(kind="arguments")
                if args is not None and not syntax_errors(parsed.root, missing=True):
                    return next(iter(reversed(children(args))), None)
    return None


def rust_subject(node):
    node = unwrap(node)
    while node is not None and node.kind() == "reference_expression":
        node = unwrap(node.field("value"))
    return node


def micro_snapshot(file, flow, test):
    membership = {"assertIn", "assertNotIn"}
    assertions = [check.source for check in flow.checks]
    assertions.extend(node for node, call in flow.calls if call.method in membership
                      or (python_golden(call) is not None if flow.syntax.language == "python"
                          else call.macro and call.method in RUST_SNAPSHOTS))
    reads = micro.Reads(assertions)
    fragments = []
    whole = []
    syntax = flow.syntax

    def binding_at(node, before):
        name = flow.recorder_path(node, before)
        positions = [site for length in range(1, len(name) + 1) for site, _ in flow.bindings.get(name[:length], ())
                     if site < before]
        positions.extend(site for site in flow.writes.get(name[:1], ()) if site < before)
        return max(positions, default=-1)

    def key(source, subject):
        before = syntax.absolute(source)
        identity = flow.recorder_path(subject, before) or shape(subject)
        return reads.key(source, identity, binding_at(subject, before), reread=micro.has_call(subject))

    def line_count(source, joined):
        call = syntax.call(joined) if joined is not None and joined.kind() == "call" else None
        if not call or call.method != "join" or len(call.arguments) != 1 or child_text(call.receiver) not in {
            r'"\n"', r"'\n'",
        }:
            return False
        lines = call.arguments[0]
        site = syntax.absolute(source)
        version = binding_at(lines, site)
        if not parts(lines) or binding_at(lines, syntax.absolute(joined)) != version:
            return False
        for check in flow.checks:
            if check.operator != "==" or micro.branch_path(source) != micro.branch_path(check.source):
                continue
            for operand, expected in ((check.left, check.right), (check.right, check.left)):
                if type(literal(syntax, expected)) is not int or operand is None:
                    continue
                counted = query(operand, "identifier")
                if any(parts(node) == parts(lines) for node in counted) and any(
                    syntax.call(node).method in {"len", "sum"} for node in query(operand, "call")
                ) and binding_at(lines, check.location) == version:
                    return True
        return False

    def fixture_echo(initializer, needle, before):
        if syntax.language != "rust" or initializer is None or not isinstance(needle, str) or len(needle) < 2:
            return False
        inputs = [syntax.call(node).arguments[0] for node in query(initializer, "call_expression")
                  if syntax.call(node).method == "read_to_string" and syntax.call(node).arguments]
        return any(call.method == "write" and call.name[-2:] == ("fs", "write")
                   and len(call.arguments) == 2 and syntax.absolute(node) < before
                   and any(shape(rust_subject(path)) == shape(rust_subject(call.arguments[0])) for path in inputs)
                   and rust_string(call.arguments[1])
                   and (needle in value if isinstance(value := literal(syntax, call.arguments[1]), str) else
                        any(needle in part.text() for part in children(call.arguments[1])
                            if part.kind() == "string_content"))
                   for node, call in flow.calls)

    def add(source, subject, needle, negative):
        if subject is None:
            return
        before = syntax.absolute(source)
        name = parts(subject)
        initial = flow.resolve(name, before) if name else subject
        diagnostic = child_text(initial)
        if initial is not None:
            receiver = next((part for part in query(initial, "attribute" if syntax.language == "python" else "field_expression")
                             if parts(part)[-1:] == ("stdout",)), None)
            if receiver is not None and (origin := flow.resolve(parts(receiver)[:-1], before)) is not None:
                diagnostic += child_text(origin)
        if micro.excluded(child_text(subject), diagnostic, test.name) or (
                initial is not None and initial.kind() in {"list", "tuple", "set", "dictionary", "array_expression",
                                                            "list_comprehension", "set_comprehension",
                                                            "dictionary_comprehension", "tuple_expression"}):
            return
        producer = syntax.call(initial).method if initial is not None and initial.kind() in CALLS else ""
        compact = bool(micro.words(producer) & {"diff", "hook"})
        value = literal(syntax, needle)
        fragments.append(micro.Fragment(
            (file.line_at(before), source.range().start.column), child_text(subject), key(source, subject),
            value if isinstance(value, str) else child_text(needle), negative, compact,
            syntax.language == "python" and line_count(source, initial), not negative and fixture_echo(initial, value, before),
        ))

    if syntax.language == "python":
        for check in flow.checks:
            if check.operator in {"in", "not in"} and python_string(check.left):
                add(check.source, unwrap(check.right), check.left, check.operator == "not in")
            elif check.operator == "==":
                whole.extend((check.source, subject) for subject in (check.left, check.right) if subject is not None)
        for node, call in flow.calls:
            if call.method in membership:
                needle, subject = python_membership(call)
                if python_string(needle):
                    add(node, subject, needle, call.method == "assertNotIn")
            elif (subject := python_golden(call)) is not None:
                whole.append((node, subject))
    else:
        for check in flow.checks:
            if check.kind in RUST_ASSERTIONS and check.operator == "==":
                whole.extend((check.source, rust_subject(subject)) for subject in (check.left, check.right)
                             if subject is not None)
            elif check.kind in RUST_ASSERTIONS and check.predicate is not None:
                negated = opposite(unwrap(check.predicate))
                predicate = unwrap(negated or check.predicate)
                if predicate.kind() == "call_expression":
                    call = syntax.call(predicate)
                    if (call.method == "contains" and call.receiver is not None and
                            len(call.arguments) == 1 and rust_string(call.arguments[0])):
                        add(check.source, rust_subject(call.receiver), call.arguments[0], negated is not None)
        for node, call in flow.calls:
            if call.macro and call.method in RUST_SNAPSHOTS and (subject := rust_snapshot(call, node)) is not None:
                whole.append((node, rust_subject(subject)))
    micro.report(test, fragments, whole, key)


def no_crash_test(flow, test, comments, missing):
    syntax, body = flow.syntax, flow.body
    python = syntax.language == "python"
    helpers = lint.PYTHON_NO_RAISE if python else lint.RUST_NO_PANIC
    if flow.checks and all(check.kind in helpers and not check.guarded for check in flow.checks):
        return True
    if not missing:
        return False
    statements = list(direct_statements(body))
    description = ""
    if python and statements and python_string(statements[0]):
        description = statements[0].text()
    if not lint.claims_completion(test, comments, description=description):
        return False
    if python and any(statement.kind() not in {"assignment", "call", "await"}
                      and not python_string(statement) for statement in statements):
        return False
    if not python and any(call.method in {"catch_unwind", "unwrap_or", "unwrap_or_else", "unwrap_or_default"}
                          for _, call in flow.calls):
        return False
    for statement in statements:
        candidate = unwrap(binding(statement)[1] if not python and statement.kind() == "let_declaration"
                           else statement)
        if candidate is not None and candidate.kind() in {"await", "await_expression"}:
            candidate = unwrap(next(iter(children(candidate)), None))
        if candidate is not None and candidate.kind() in CALLS:
            return True
    return False


def rust_syntax_errors(root):
    errors = {line(node) for node in query(root, "ERROR")
              if not any(parent.kind() in {"string_literal", "raw_string_literal"} for parent in node.ancestors())}
    pending = [root]
    while pending:
        for node in pending.pop().children():
            if not node.is_leaf():
                pending.append(node)
            elif not node.text() and node.kind() != "string_content":
                # Recovery inserts zero-width MISSING tokens. Only the scanner's raw string
                # content is zero-width in valid Rust (`r""`).
                errors.add(line(node))
    return sorted(errors)


def rust_tree_too_deep(root):
    pending = [(root, 0)]
    while pending:
        node, depth = pending.pop()
        if depth >= 512:
            return True
        pending.extend((child, depth + 1) for child in children(node))
    return False


def parse(source, path, *, scan_root=None, collection_controls=None, inventory=False, observe=None):
    from .ast_grep_catches import swallowed_assertions
    from .ast_grep_origins import (
        ReachingFacts, different_python_products, oracle_pins, pinned_oracle, same_product, stage_helpers,
    )
    from . import ast_grep_literals as literals
    from .ast_grep_languages import C_LANGUAGES, ECMASCRIPT_LANGUAGES, JVM_LANGUAGES

    if path.suffix in C_LANGUAGES:
        from .ast_grep_c import parse as parse_c

        return parse_c(source, path, C_LANGUAGES[path.suffix], inventory=inventory, observe=observe)
    if path.suffix in ECMASCRIPT_LANGUAGES:
        from .ast_grep_ts import parse as parse_ecmascript

        return parse_ecmascript(source, path, ECMASCRIPT_LANGUAGES[path.suffix],
                                scan_root=scan_root, inventory=inventory, observe=observe)
    if path.suffix == ".dart":
        from .ast_grep_dart import parse as parse_dart

        return parse_dart(source, path, inventory=inventory, observe=observe)
    if path.suffix in JVM_LANGUAGES:
        from .ast_grep_jvm import parse as parse_jvm

        return parse_jvm(source, path, JVM_LANGUAGES[path.suffix], scan_root=scan_root,
                         collection_controls=collection_controls, inventory=inventory, observe=observe)
    file = File(source, "rust" if path.suffix == ".rs" else "python", path, scan_root)
    if file.syntax.language == "rust" and rust_tree_too_deep(file.syntax.root):
        raise RecursionError("Rust syntax tree exceeds the analysis depth")
    if file.syntax.language == "python":
        errors = syntax_errors(file.syntax.root, missing=True)
    else:
        errors = rust_syntax_errors(file.syntax.root)
    if errors:
        if observe is not None:
            observe(path, [], syntax_errors(file.syntax.root, missing=True), [])
        raise SyntaxError("invalid syntax", (str(path), errors[0], 0, ""))
    comments = list(file.syntax.comments())
    tests = []
    line_comments = {comment.line: comment.text for comment in comments}
    spans = {(comment.line, comment.column) for comment in comments if comment.standalone}
    observations = []
    pending_recorders = []
    pending_oracles = []
    control_helpers = set()
    for syntax, fn, test, attrs, initial in file.inventory():
        if body_of(fn) is None:
            continue
        while (test.start - 1, test.column) in spans:
            test.start -= 1
        if file.syntax.language == "python":
            trailing = {comment.line for comment in comments if comment.standalone and comment.column > test.column}
            while test.end + 1 in trailing:
                test.end += 1
        flow = Flow(file, syntax, body_of(fn), tuple(test.qualified.split("::")), initial)
        kinds = ("call", "assert_statement") if syntax.language == "python" else flow.call_kinds
        sites = query(flow.body, *kinds)
        flow.reaching_facts = ReachingFacts(
            syntax, flow.body, literal, helper=stage_helpers(file, flow.scope),
            captures=(syntax.absolute(site) for site in sites),
        )
        guaranteed = flow.visit(flow.body)
        if (not guaranteed and syntax.language == "python" and flow.param_rows
                and any(check.reachability for check in flow.checks)):
            all_rows_checked = True
            for row in flow.param_rows:
                row_flow = Flow(file, syntax, body_of(fn), tuple(test.qualified.split("::")), initial, row_bindings=row)
                row_flow.reaching_facts = flow.reaching_facts
                if not row_flow.visit(row_flow.body):
                    all_rows_checked = False
                    break
            if all_rows_checked:
                guaranteed = True
        test.issues.extend((site, "swallowed-assertion") for site in
                           swallowed_assertions(flow.body, syntax.language, (check.source for check in flow.checks)))
        should_panic = ("should_panic",) in attrs
        ignored = ("ignore",) in attrs
        ignored_diagnostic = ignored and any(
            attribute_name(attribute) == ("ignore",) and "diagnostic" in attribute.text().casefold()
            for attribute in attributes(fn)
        )
        ignored_tool = ignored and all(
            check.kind == "expect" or ignored_diagnostic and check.kind in FAILURES | {"unwrap"}
            for check in flow.checks
        )
        if syntax.language == "rust":
            test.conditional = any(call.macro and call.method == "prop_assume" for _, call in flow.calls)
            test.measured = flow.measures_reachability()
        test.guarded = any(check.reachability for check in flow.checks) and not (
            guaranteed or should_panic or ignored_tool)
        if not (should_panic or ignored):
            missing = not flow.verifies_outcome(test.name)
            lint.record_completion(test, missing, no_crash_test(flow, test, comments, missing))
        pins = oracle_pins(flow.reaching_facts, flow.checks) if syntax.language in {"python", "rust"} else set()
        for check in flow.checks:
            check_line = file.line_at(check.location)
            if check.truth(lambda node: flow.reaching_facts.branch_boolean(node, check.location)) is True:
                test.issues.append((check_line, "const-truth"))
            if syntax.language == "rust" and flow.checks_clone_equality(check):
                continue
            compares_itself = flow.compares_itself(check, test.name, line_comments)
            if check.operator == "==" and not compares_itself and (
                not pins or not pinned_oracle(flow.reaching_facts, check, pins)
            ) and (
                same_product(flow.reaching_facts, check)
                or syntax.language == "python" and different_python_products(file, flow, check)
            ):
                test.issues.append((check_line, "self-derived-expected"))
            if compares_itself:
                test.issues.append((check_line, "self-compare"))
        if file.syntax.language == "rust":
            from .ast_grep_rust_oracles import Oracles

            pending_oracles.append((Oracles(file, flow), test, pins))
        if not ignored:
            control_helpers.update(target for _, call in flow.calls if not call.macro
                                   and (target := file.resolve_function(call.name, flow.scope)) is not None)
        test.issues.extend((site, "absence-no-control") for site in flow.recorder_evidence())
        test.issues.extend((site, "nondistinguishing-literal")
                           for site in literals.issues(file, syntax, flow, flow.body, test.name))
        if not ignored:
            micro_snapshot(file, flow, test)
        observations.extend((key, present, site, test) for key, present, site in file.detectors)

        file.detectors.clear()
        pending_recorders.extend((key, site, test) for key, site in file.recorder_absences)
        file.recorder_absences.clear()
        if inventory:
            test.checks = len(flow.checks)
            test.body_hash = hashlib.sha256(repr(shape(flow.body)).encode()).hexdigest()
        tests.append(test)
        file.incomplete.extend(syntax.macro_errors)
        syntax.macro_errors.clear()
    if pending_oracles:
        from .ast_grep_rust_oracles import rust_oracle_issues

        rust_oracle_issues(pending_oracles)
    for key, site, test in pending_recorders:
        if key not in file.recorder_witnesses:
            test.issues.append((site, "absence-no-control"))
    witnessed = {key for key, present, _, _ in observations if present}
    missing = {key for key, present, _, _ in observations if not present and key not in witnessed}
    if file.syntax.language == "rust" and missing:
        names = {key[0] for key in missing if key[0] != "sweep"}
        for target in control_helpers:
            function = file.functions[target]
            body = body_of(function)
            if names and any(identifier.text() in names for identifier in query(body, "identifier")):
                helper = Flow(file, file.syntax, body, target)
                helper.visit(body)
                witnessed.update(helper.checked_detectors())
    if collection_controls is not None:
        for key in witnessed:
            collection_controls.record(path, scan_root, key)
    for key, present, site, test in observations:
        if present or key in witnessed:
            continue
        if collection_controls is None:
            test.issues.append((site, "absence-no-control"))
        else:
            collection_controls.record(path, scan_root, key, test, site)
    unread = sorted(file.line_at(site) for site in set(file.incomplete))
    if observe is not None:
        observe(path, tests, syntax_errors(file.syntax.root, missing=True), unread)
    if unread:
        # An assertion whose operands tq cannot read must not pass lint or a slice gate.
        raise SyntaxError("cannot read the assertion's arguments", (str(path), unread[0], 0, ""))
    return tests, comments

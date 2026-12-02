"""Rust equality checks with coupled calls or equivalent empty inputs."""

from dataclasses import dataclass, replace

from . import lint
from .ast_grep import (
    CALLS, attributes, children, namespace, parts, query, shape, split_operands, unwrap,
)
from .ast_grep_lint import direct_statements, literal
from .ast_grep_origins import name_of, pinned_oracle


def import_free(template):
    keyword, separator, body = template.strip().partition("function")
    if keyword or not separator or not body or not body[0].isspace():
        return False
    body = body.lstrip()
    if not body.startswith("{}()") or not body.endswith("}}"):
        return False
    statements = body[4:-2].lstrip()
    return statements.startswith("{{") and statements[2:].strip() in {"", "{}();"}


def identifier_class(characters, allowed):
    if not characters:
        return False
    while characters:
        for item in allowed:
            if characters.startswith(item):
                characters = characters[len(item):]
                break
        else:
            return False
    return True


def identifier_strategy(strategy):
    if not strategy.startswith("[") or not strategy.endswith("}"):
        return False
    first, separator, rest = strategy[1:-1].partition("][")
    tail, closing, bounds = rest.partition("]{")
    letters = ("a-z", "A-Z", "_")
    if not separator or not closing or not identifier_class(first, letters):
        return False
    limits = bounds.split(",")
    return identifier_class(tail, (*letters, "0-9")) and len(limits) <= 2 and all(
        limit.isdecimal() for limit in limits)


IMPORT_FIELDS = {"frameworks_detected"}
OBSERVERS = {"len", "to_string", "as_str", "as_slice", "clone", "as_ref", "unwrap", "expect"}
ITERATORS = {"iter", "into_iter", "collect"}
STRING_TRANSFORMS = {"trim": str.strip, "trim_start": str.lstrip, "trim_end": str.rstrip}


@dataclass(frozen=True)
class Result:
    callee: tuple
    args: tuple
    projections: tuple = ()

    def project(self, name):
        return replace(self, projections=(*self.projections, name))


@dataclass(frozen=True)
class Input:
    kind: str
    key: object


class Oracles:
    def __init__(self, file, flow):
        self.file = file
        self.flow = flow
        self.facts = flow.reaching_facts
        self.scope = flow.scope
        self.alias_cache = {}

    def owner(self, name, scope):
        key = name, scope
        if key not in self.alias_cache:
            target = self.file.resolve_function(name, scope)
            if target is None and name:
                for count in range(len(scope), -1, -1):
                    if imported := self.file.imports.get((*scope[:count], name[0])):
                        name = (*imported, *name[1:])
                        break
            self.alias_cache[key] = target or name
        return self.alias_cache[key]

    def source(self, node, site, env, scope, seen):
        node = unwrap(node)
        if node is None:
            return None
        kind = node.kind()
        if kind in {"reference_expression", "try_expression", "type_cast_expression"}:
            return self.source(node.field("value") or children(node)[0], site, env, scope, seen)
        if name := name_of(node):
            if name in env:
                return env[name]
            if (site, name) in seen:
                return None
            origin = self.facts.eventual_origin(node, site)
            if not env and (versions := self.flow.bindings.get((name,))):
                prior = [(start, value) for start, value in versions if start < site]
                if len(prior) == 1 and (source := prior[0][1]) is not None:
                    start = prior[0][0]
                    if not any(start < write < site for write in self.flow.alias_changes[name]):
                        at = self.flow.syntax.absolute(source)
                        return self.source(source, at if at in self.facts.incoming else site,
                                           env, scope, seen | {(site, name)})
            if origin is None:
                return None
            if origin.kind == "fixture" and (local := self.facts.incoming.get(site)) is not None:
                if name not in local.facts and (constant := self.constant(node, scope)) is not None:
                    return Input("constant", constant)
            if origin.kind == "literal":
                empty = origin.value in {(list, ()), (tuple, ()), (str, "")}
                if empty and (incoming := self.facts.incoming.get(site)) is not None:
                    if (fact := incoming.facts.get(name)) is not None and fact.minimum:
                        return None
                return Input("empty" if empty else "literal", origin.value)
            if origin.kind in {"product", "tuple-member"}:
                source = origin.source
                if source is None:
                    return None
                at = self.flow.syntax.absolute(source)
                value = self.source(source, at if at in self.facts.incoming else site, env, scope,
                                    seen | {(site, name)})
                if origin.kind == "tuple-member":
                    if not isinstance(value, tuple) or origin.value >= len(value):
                        return None
                    return value[origin.value]
                return value
            return Input("parameter", name)
        value = literal(self.file.syntax, node)
        if value is not lint.UNKNOWN:
            return Input("empty" if value in ([], (), "") else "literal", lint.literal_key(value))
        if kind == "field_expression":
            base = self.source(node.field("value"), site, env, scope, seen)
            field = node.field("field")
            return base.project(field.text()) if isinstance(base, Result) and field is not None else None
        if kind == "tuple_expression":
            return tuple(self.source(child, site, env, scope, seen) for child in children(node))
        if kind == "array_expression":
            values = tuple(self.source(child, site, env, scope, seen) for child in children(node))
            if len(values) == 1 and isinstance(values[0], Input) and values[0].kind == "import-free":
                return values[0]
            return Input("array", values) if None not in values else None
        if kind == "index_expression":
            base, index = children(node)
            value = self.source(base, site, env, scope, seen)
            return value if isinstance(value, Input) and value.kind == "constant" else None
        if kind == "binary_expression":
            operation, left, right = split_operands(node)
            if operation == "+":
                values = tuple(self.source(child, site, env, scope, seen) for child in (left, right))
                if None not in values:
                    return values
            return None
        if kind not in CALLS:
            if (constant := self.constant(node, scope)) is not None:
                return Input("constant", constant)
            name = parts(node)
            return Input("path", name) if name else None
        call = self.flow.syntax.call(node)
        if not call.name:
            return None
        if call.macro:
            if call.name == ("format",):
                return self.source_format(call.arguments)
            if call.name == ("vec",) and len(call.arguments) == 1:
                element = self.source(call.arguments[0], site, env, scope, seen)
                if isinstance(element, Input) and element.kind == "import-free":
                    return element
            return None
        method = call.method
        if call.receiver is not None:
            value = self.source(call.receiver, site, env, scope, seen)
            if method in {"unwrap", "expect", "clone", "as_ref", "as_slice"}:
                return value
            if method == "map" and isinstance(value, Input):
                if value.kind in {"empty", "import-free"} or self.mapped_conversion(call.arguments):
                    return value
            if method in ITERATORS:
                return value
            if method in STRING_TRANSFORMS and not call.arguments:
                return self.transform(value, method)
            if method in OBSERVERS and isinstance(value, Result):
                return value.project(method)
        args = tuple(self.source(arg, site, env, scope, seen) for arg in call.arguments)
        if method == "parse_file" and len(args) == 2 and isinstance(args[1], Input) and args[1].kind == "import-free":
            return args[1]
        callee = self.owner(call.name, scope)
        if callee in self.file.functions and callee not in seen and len(seen) < 16:
            adapted = self.returned(callee, args, site, seen)
            if isinstance(adapted, tuple) or isinstance(adapted, Result) and adapted.callee in self.file.functions:
                return adapted
        return Result(callee, args)

    def constant(self, node, scope):
        if definition := self.file.fixture_definition(parts(node), scope, "constants"):
            owner, name, _ = definition
            return owner.path, name
        return None

    def mapped_conversion(self, arguments):
        if len(arguments) != 1:
            return False
        argument = arguments[0]
        if (name := parts(argument)) and name[-1].startswith(("from_", "to_")):
            return True
        if argument.kind() == "closure_expression":
            body = argument.field("body")
            if body is not None and body.kind() == "call_expression":
                call = self.flow.syntax.call(body)
                parameters = children(argument.field("parameters"))
                return (call.method.startswith(("from_", "to_")) and not call.arguments and len(parameters) == 1
                        and parts(parameters[0]) == parts(call.receiver) != ())
        return False

    def trim_method(self, callee):
        if callee not in self.file.functions:
            return None
        tail = list(direct_statements(self.file.functions[callee].field("body")))
        if len(tail) == 1 and tail[0].kind() == "call_expression":
            call = self.file.syntax.call(tail[0])
            return call.method if not call.arguments and call.method in STRING_TRANSFORMS else None
        return None

    def transform(self, value, method):
        if isinstance(value, Input) and value.kind in {"literal", "empty"} and value.key[0] is str:
            text = value.key[1]
            converted = STRING_TRANSFORMS[method](text)
            if text.isascii():
                return Input("literal" if converted else "empty", lint.literal_key(converted))
        return None

    def returned(self, callee, args, site, seen):
        fn = self.file.functions[callee]
        parameters = children(fn.field("parameters"))
        names = [name_of(parameter.field("pattern")) for parameter in parameters]
        if len(names) != len(args) or None in names:
            return None
        values = dict(zip(names, args))
        scope = (*namespace(fn), callee[-1])
        seen = seen | {callee}
        statements = list(direct_statements(fn.field("body")))
        if not statements or len(statements) > 8:
            return None
        tail = statements[-1]
        if tail.kind() == "return_expression":
            tail = next(iter(children(tail)), None)
        if tail is None or tail.kind() not in {"tuple_expression", "call_expression"}:
            return None
        for statement in statements[:-1]:
            if statement.kind() == "let_declaration" and (name := name_of(statement.field("pattern"))):
                values[name] = self.source(statement.field("value"), site, values, scope, seen)
            else:
                for write in query(statement, "assignment_expression", "compound_assignment_expr"):
                    if name := name_of(write.field("left")):
                        values[name] = None
        if tail.kind() == "call_expression":
            call = self.file.syntax.call(tail)
            if call.name == ("Ok",) and len(call.arguments) == 1:
                name = name_of(call.arguments[0])
                if name in names:
                    return values[name]
        return self.source(tail, site, values, scope, seen)

    def source_format(self, args):
        if len(args) not in {2, 3}:
            return None
        template = literal(self.file.syntax, args[0])
        if template is lint.UNKNOWN and args[0].kind() == "string_literal":
            template = args[0].text()[1:-1].replace(r"\n", "\n").replace(r"\r", "\r").replace(r"\t", "\t")
        if not isinstance(template, str) or not import_free(template):
            return None
        for argument in args[1:]:
            strategy = self.flow.strategies.get(name_of(argument))
            regex = self.strategy_regex(strategy)
            if not isinstance(regex, str) or not identifier_strategy(regex):
                return None
        return Input("import-free", template)

    def strategy_regex(self, strategy):
        if strategy is None or strategy.kind() != "call_expression":
            return literal(self.flow.syntax, strategy)
        call = self.flow.syntax.call(strategy)
        name = self.owner(call.name, self.scope)
        if name not in self.file.functions or call.arguments:
            return None
        body = list(direct_statements(self.file.functions[name].field("body")))
        if len(body) != 1 or body[0].kind() != "call_expression":
            return None
        modify = self.file.syntax.call(body[0])
        if modify.method == "prop_map" and len(modify.arguments) == 1:
            identity = modify.arguments[0]
            params = identity.field("parameters")
            if params is not None and len(children(params)) == 1 and (
                name_of(children(params)[0]) == name_of(identity.field("body"))
            ):
                return literal(self.file.syntax, modify.receiver)
        return None

    def observations(self, check):
        return tuple(self.source(node, check.location, {}, self.scope, frozenset())
                     for node in (check.left, check.right))

    def duplicate_call(self, check):
        if check.left is None or check.right is None:
            return False
        if check.left.kind() != "call_expression" or check.right.kind() != "call_expression":
            return False
        call = self.flow.syntax.call(check.left)
        return (self.owner(call.name, self.scope) in self.file.functions
                and bool(call.arguments) and shape(check.left) == shape(check.right))

    def test_helper(self, callee):
        function = self.file.functions.get(callee)
        if function is None:
            return False
        path = self.file.path
        if "tests" in path.parts or path.stem.startswith("test_") or path.stem.endswith(("_test", "_tests")):
            return True
        return any("".join(attr.text().split()) == "#[cfg(test)]"
                   for owner in (function, *function.ancestors()) for attr in attributes(owner))

    def literal_identity(self, first, second):
        if not isinstance(first, Result) or not isinstance(second, Result) or first.callee != second.callee:
            return False
        if first.projections != second.projections or len(first.args) != 1 or len(second.args) != 1:
            return False
        value, transformed = first.args[0], second.args[0]
        if not isinstance(value, Input) or value.kind not in {"literal", "empty"}:
            return False
        if isinstance(transformed, Result):
            if transformed != first or (method := self.trim_method(first.callee)) is None:
                return False
            return self.transform(value, method) == value
        return False

    def direct_trim_identity(self, check, first, second):
        if not isinstance(first, Result) or first != second or len(first.args) != 1:
            return False
        for operand in (check.left, check.right):
            if operand is not None and operand.kind() == "call_expression":
                outer = self.flow.syntax.call(operand)
                if len(outer.arguments) == 1 and outer.arguments[0].kind() == "call_expression":
                    inner = self.flow.syntax.call(outer.arguments[0])
                    if inner.method in STRING_TRANSFORMS and not inner.arguments:
                        original = self.source(inner.receiver, check.location, {}, self.scope, frozenset())
                        if original == first.args[0]:
                            return True
        return False

    def path_pinned(self, result):
        if "path" not in result.callee[-1] or result.callee not in self.file.functions:
            return False
        body = self.file.functions[result.callee].field("body")
        segments = [value for node in query(body, "call_expression")
                    if (call := self.file.syntax.call(node)).method == "join" and len(call.arguments) == 1
                    and isinstance(value := literal(self.file.syntax, call.arguments[0]), str)]
        segments.reverse()
        directories = lint.path_directories(segments)
        strings = (value for node in query(self.flow.body, "string_literal")
                   if isinstance(value := literal(self.flow.syntax, node), str))
        return bool(directories) and lint.pins_path(directories, strings)

    def invoked(self, operand, site):
        node = unwrap(operand)
        while node is not None:
            if node.kind() == "field_expression":
                node = node.field("value")
                continue
            if (name := name_of(node)) and self.flow.bindings.get((name,)):
                initial = self.flow.resolve((name,), site)
                if initial is None or self.flow.syntax.absolute(initial) >= site:
                    return ()
                site = self.flow.syntax.absolute(initial)
                node = unwrap(initial)
                continue
            if node.kind() == "call_expression":
                call = self.flow.syntax.call(node)
                if call.receiver is not None and call.method in OBSERVERS | ITERATORS:
                    node = unwrap(call.receiver)
                    continue
                return self.owner(call.name, self.scope)
            break
        return ()

    def coupled(self, check, first, second, pinned):
        if not isinstance(first, Result) or not isinstance(second, Result):
            return False
        if first in pinned or second in pinned or first.projections != second.projections:
            return False
        if first == second and first.args and None not in first.args:
            if self.direct_trim_identity(check, first, second):
                return True
            if self.path_pinned(first):
                return False
            # A delegated call or returned argument can supply the same expected value.
            origins = [self.facts.eventual_origin(node, check.location) for node in (check.left, check.right)]
            if all(origin is not None and origin.source is not None for origin in origins):
                if all(origin.kind == "tuple-member" for origin in origins):
                    return origins[0].site == origins[1].site and origins[0].value != origins[1].value
            names = [self.invoked(node, check.location) for node in (check.left, check.right)]
            return all(names) and names[0] != names[1]
        if first.callee == second.callee or not first.args or not second.args:
            return False
        if first.args[1:] != second.args[1:] or None in first.args[1:]:
            return False
        if first.callee[:-1] == second.callee[:-1] and first.args == second.args:
            return (None not in first.args and not lint.inverse_codecs(first.callee, second.callee)
                    and not (self.test_helper(first.callee) or self.test_helper(second.callee)))
        supplied = first.args[0]
        return isinstance(supplied, Input) and supplied == second.args[0] and (
            supplied.kind == "empty" or supplied.kind == "import-free" and IMPORT_FIELDS.intersection(first.projections)
        )

    def constant_dependencies(self, result):
        function = self.file.functions.get(result.callee)
        if function is None:
            return set()
        body = function.field("body")
        locals_here = {name_of(parameter.field("pattern")) for parameter in children(function.field("parameters"))}
        locals_here.update(name_of(node.field("pattern")) for node in query(body, "let_declaration"))
        return {constant for node in query(body, "identifier", "scoped_identifier")
                if name_of(node) not in locals_here and (constant := self.constant(node, result.callee)) is not None}

    def depends_on(self, source, constant, site, seen=frozenset()):
        if source is None:
            return False
        for node in query(source, "identifier", "scoped_identifier"):
            name = name_of(node)
            if name and name not in seen and self.flow.bindings.get((name,)):
                bound = self.flow.resolve((name,), site)
                if bound is not None and self.depends_on(bound, constant, self.flow.syntax.absolute(bound), seen | {name}):
                    return True
                if bound is not None:
                    continue
            if self.constant(node, self.scope) == constant:
                return True
        return False

    def shared_constant(self, result, expected, operand, site, constant_pins):
        return (isinstance(result, Result) and isinstance(expected, Input) and expected.kind == "constant"
                and expected.key not in constant_pins and expected.key in self.constant_dependencies(result)
                and not self.depends_on(operand, expected.key, site))

    def composition(self, first, second, pinned_products):
        if not isinstance(first, Result) or not isinstance(second, tuple):
            return False
        contributors = [entry for entry in second if isinstance(entry, Result)]
        if not contributors or any(not isinstance(entry, (Result, Input)) for entry in second):
            return False
        return (lint.different_callees({first.callee}, {entry.callee for entry in contributors})
                and all(entry.args == first.args and not self.test_helper(entry.callee) for entry in contributors)
                and any(entry.callee not in pinned_products for entry in contributors))

    def codec_parity(self, outer, expected, pinned):
        if not isinstance(outer, Result) or outer.projections or len(outer.args) != 1 or expected is None:
            return False
        inner = outer.args[0]
        return (isinstance(inner, Result) and not inner.projections and inner.args == (expected,)
                and inner not in pinned and lint.inverse_codecs(outer.callee, inner.callee)
                and all(callee in self.file.functions and not self.test_helper(callee)
                        for callee in (outer.callee, inner.callee)))

    def comparisons(self):
        return [(check, *self.observations(check)) for check in self.flow.checks if check.operator == "=="]

    def issues(self, projection_pins, comparisons, constant_pins, pinned_products):
        pins = {result for check, first, second in comparisons if not check.guarded
                for result, pin in ((first, second), (second, first))
                if isinstance(result, Result) and isinstance(pin, Input) and pin.kind in {"literal", "empty"}}
        for check, first, second in comparisons:
            if self.codec_parity(first, second, pins) or self.codec_parity(second, first, pins):
                yield check.location
                continue
            if projection_pins and pinned_oracle(self.facts, check, projection_pins):
                continue
            if self.duplicate_call(check) or self.coupled(check, first, second, pins):
                yield check.location
                continue
            for result, expected, operand in ((first, second, check.left), (second, first, check.right)):
                if (self.shared_constant(result, expected, operand, check.location, constant_pins)
                        or self.composition(result, expected, pinned_products)
                        or self.literal_identity(result, expected)):
                    yield check.location
                    break


def rust_oracle_issues(pending):
    constant_pins, pinned_products = set(), set()
    comparisons = []
    for oracles, test, projection_pins in pending:
        pairs = oracles.comparisons()
        comparisons.append((oracles, test, projection_pins, pairs))
        for check, first, second in pairs:
            if check.guarded:
                continue
            for actual, expected in ((first, second), (second, first)):
                if isinstance(expected, Input) and expected.kind in {"literal", "empty"}:
                    if isinstance(actual, Input) and actual.kind == "constant":
                        constant_pins.add(actual.key)
                    if isinstance(actual, Result) and not actual.projections:
                        pinned_products.add(actual.callee)
    for oracles, test, projection_pins, pairs in comparisons:
        test.issues.extend((oracles.file.line_at(site), "self-derived-expected")
                           for site in oracles.issues(projection_pins, pairs, constant_pins, pinned_products))

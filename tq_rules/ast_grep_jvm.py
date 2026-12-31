"""Discovery and source locations for Kotlin and Java tests."""

from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
from pathlib import Path
import re

from . import lint
from .ast_grep import Syntax, children, line, location, offset, query, shape, syntax_errors, text, unwrap
from .ast_grep_languages import JVM_LANGUAGES
from .source import Comment, Test, project_root, project_ancestors, has_project_marker, nearest_project_marker, JVM_SCAN_CONTEXT


FUNCTIONS = {"method_declaration", "function_declaration"}
CLASSES = {"class_declaration", "object_declaration", "record_declaration", "enum_declaration"}
LAMBDAS = {"lambda_literal", "lambda_expression", "anonymous_function"}
CALLS = {"call_expression", "method_invocation"}
IDENTIFIERS = {"identifier", "simple_identifier", "type_identifier"}
JQWIK_TESTS = {"net.jqwik.api.Property", "net.jqwik.api.Example"}
TEST_ANNOTATIONS = {"Test", "ParameterizedTest", "RepeatedTest", "TestTemplate", "TestFactory", "Theory"} | JQWIK_TESTS
DISABLED_ANNOTATIONS = {"Ignore", "Disabled"}
TEST_NAMESPACES = ("org.junit.", "kotlin.test.", "androidx.test.", "android.test.", "net.jqwik.api.")
MODULE_MARKERS = {"build.gradle", "build.gradle.kts", "pom.xml", ".git"}

STYLES = {
    "BehaviorSpec": ({"given", "when", "and"}, {"then"}),
    "DescribeSpec": ({"describe", "context"}, {"it"}),
    "ExpectSpec": ({"context"}, {"expect"}),
    "FeatureSpec": ({"feature"}, {"scenario"}),
    "FreeSpec": (set(), set()),
    "FunSpec": ({"context"}, {"test"}),
    "ShouldSpec": ({"context"}, {"should"}),
    "StringSpec": (set(), set()),
    "WordSpec": ({"should", "when"}, set()),
}


def child(node, *kinds):
    return next((entry for entry in children(node) if entry.kind() in kinds), None) if node is not None else None


def name(node):
    return node.text().strip("`") if node is not None and node.kind() in IDENTIFIERS else ""


def node_key(node):
    span = node.range()
    return node.kind(), span.start.index, span.end.index


def declaration_name(node):
    if node is not None and node.kind() == "spread_parameter":
        declarator = child(node, "variable_declarator")
        return declaration_name(declarator) if declarator is not None else ""
    return name(node.field("name") or child(node, *IDENTIFIERS))


def body_of(node):
    return node.field("body") or child(node, "function_body", "statements", "block")


def owner_of(node):
    return next((parent for parent in node.ancestors() if parent.kind() in CLASSES), None)


def member(node):
    node = unwrap(node)
    if node is not None and node.kind() == "navigation_expression":
        receiver, *suffixes = children(node)
        suffix = suffixes[-1]
        return receiver, name(child(suffix, *IDENTIFIERS))
    if node is not None and node.kind() == "field_access":
        return node.field("object"), name(node.field("field"))
    return None, name(node)


def has_safe_navigation(node):
    node = unwrap(node)
    if node is None or node.kind() != "navigation_expression":
        return False
    receiver, *suffixes = children(node)
    return has_safe_navigation(receiver) or any(
        any(token.kind() == "?." for token in suffix.children()) for suffix in suffixes)


@dataclass
class Call:
    method: str
    args: list
    receiver: object = None
    named: dict = field(default_factory=dict)
    callee: object = None

    def callbacks(self):
        result = []
        for arg in self.args:
            node = unwrap(arg)
            while node is not None and node.kind() == "cast_expression":
                node = unwrap(node.field("value") or next(reversed(children(node)), None))
            if node is not None and node.kind() in LAMBDAS:
                result.append(node)
        return result


def call_of(node):
    node = unwrap(node)
    if node is None:
        return None
    if node.kind() == "method_invocation":
        arguments = node.field("arguments")
        return Call(name(node.field("name")), children(arguments) if arguments is not None else [],
                    node.field("object"))
    if node.kind() != "call_expression":
        return None
    elements = children(node)
    if len(elements) < 2:
        return None
    callee, suffix = elements[:2]
    if suffix.kind() != "call_suffix":
        return None
    args, named = [], {}
    arguments = child(suffix, "value_arguments")
    for entry in children(arguments) if arguments is not None else ():
        values = children(entry)
        if not values:
            continue
        args.append(values[-1])
        if len(values) > 1 and any(token.kind() == "=" for token in entry.children()):
            named[name(values[0])] = values[-1]
    trailing = child(child(suffix, "annotated_lambda"), *LAMBDAS)
    if trailing is not None:
        args.append(trailing)
    receiver, method = member(callee)
    return Call(method, args, receiver, named, callee)


def bind_arguments(declaration, call):
    parameters = declaration.field("parameters") or child(declaration, "function_value_parameters")
    defaults = {}
    entries = []
    spread_name = None
    for entry in children(parameters) if parameters is not None else ():
        if entry.kind() in {"parameter", "formal_parameter", "spread_parameter"}:
            entries.append(entry)
            if entry.kind() == "spread_parameter" or (
                    entry.prev() is not None and entry.prev().kind() == "parameter_modifiers"
                    and "vararg" in entry.prev().text()):
                spread_name = declaration_name(entry)
        elif entries and entry.prev() is not None and entry.prev().kind() == "=":
            defaults[declaration_name(entries[-1])] = entry
    named = {declaration_name(entry): entry for entry in entries}
    if not call.named.keys() <= named.keys():
        return None
    supplied = {identifier: (value, True) for identifier, value in call.named.items()}
    positional = iter(identifier for identifier in named if identifier not in supplied)
    varargs = []
    in_spread = False
    for argument in call.args:
        if any(argument is value for value in call.named.values()):
            continue
        if argument.kind() in LAMBDAS and argument.parent().kind() == "annotated_lambda":
            identifier = next(reversed(named), None)
            param_node = named.get(identifier)
            if param_node is not None and param_node.kind() == "parameter" and not query(param_node, "function_type"):
                ut = child(param_node, "user_type")
                if ut is not None and (uname := ut.text().split("<", 1)[0]) not in {
                        "Runnable", "Callable", "Consumer", "Supplier", "Function", "Predicate",
                        "Executable", "Action", "Callback", "Handler", "Listener",
                        "ThrowingRunnable", "ThrowingConsumer", "ThrowingExecutable"} and len(uname) > 1:
                    return None
        elif in_spread:
            varargs.append(argument)
            continue
        else:
            identifier = next(positional, None)
        if identifier is None or identifier in supplied:
            return None
        if identifier == spread_name:
            in_spread = True
            varargs.append(argument)
            supplied[identifier] = None, True
            continue
        supplied[identifier] = argument, True
    if spread_name is not None and spread_name not in supplied:
        if not (set(named) - {spread_name}) <= supplied.keys() | defaults.keys():
            return None
        supplied[spread_name] = (), True
    elif spread_name is not None and supplied[spread_name][0] is None:
        supplied[spread_name] = tuple(varargs), True
    if not named.keys() <= supplied.keys() | defaults.keys():
        return None
    return [(parameter, *supplied.get(identifier, (defaults.get(identifier), False)))
            for identifier, parameter in named.items()]


def has_modifier(node, word):
    modifiers = child(node, "modifiers")
    return modifiers is not None and any(token.text() == word for token in modifiers.children())


def read_file(path, module):
    try:
        stat = path.stat()
        return cached_file(path, module, stat.st_mtime_ns, stat.st_size)
    except (OSError, UnicodeDecodeError):
        return None


def in_project_scope(root):
    return root is not None and any(
        has_project_marker(ancestor, MODULE_MARKERS) for ancestor in project_ancestors(root)
    )

def source_roots(root):
    if root is None:
        return []
    roots = [root]
    # Markerless parser probes have only their own conventional source tree;
    # their parent directory and its neighbors are not project modules.
    if in_project_scope(root):
        try:
            for entry in root.iterdir():
                try:
                    if not entry.name.startswith(".") and not entry.is_symlink() and entry.is_dir():
                        roots.append(entry)
                except OSError:
                    continue
        except OSError:
            pass
    return roots


@lru_cache(maxsize=256)
def _repo_package_directories(repo_root, module_parent, pkg_parts):
    roots = source_roots(repo_root)
    if module_parent != repo_root and in_project_scope(module_parent):
        roots.extend(source_roots(module_parent))
    dirs = []
    for root in dict.fromkeys(roots):
        try:
            src = root / "src"
            if src.is_dir():
                for source_set in src.glob("*"):
                    if source_set.name == "testFixtures":
                        continue
                    for language in ("java", "kotlin"):
                        candidate = source_set.joinpath(language, *pkg_parts)
                        if candidate.is_dir():
                            dirs.append(candidate)
            elif in_project_scope(root):
                for platform_dir in root.iterdir():
                    if platform_dir.is_symlink() or not platform_dir.is_dir() or platform_dir.name.startswith("."):
                        continue
                    for kind_dir in ("src", "test"):
                        base = platform_dir / kind_dir
                        if base.is_dir():
                            dirs.append(base)
                            nested = base.joinpath(*pkg_parts)
                            if nested.is_dir():
                                dirs.append(nested)
        except OSError:
            continue
    return tuple(dirs)


@lru_cache(maxsize=2048)
def cached_file(path, module, modified, size):
    return File(parse_syntax(path.read_text(encoding="utf-8"), JVM_LANGUAGES[path.suffix]), path, module)


@lru_cache(maxsize=4096)
def parse_syntax(source, language):
    syntax = Syntax.parse(source, language)
    if language != "kotlin" or not query(syntax.root, "ERROR"):
        return syntax
    repairs = []
    for delegation in query(syntax.root, "explicit_delegation"):
        if not any(any(name(entry) in {"try", "finally"} for entry in children(infix))
                   for infix in query(delegation, "infix_expression")):
            continue
        keyword = next((entry for entry in delegation.children() if entry.kind() == "by"), None)
        if keyword is None:
            continue
        start = offset(keyword)
        header = source[start:].split("\n", 1)[0]
        prefix, brace, _ = header.partition("{")
        delegate = prefix.removeprefix("by").strip()
        if brace and delegate.isascii() and all(part.isidentifier() for part in delegate.split(".")):
            repairs.append((start, start + len(prefix)))
    for err in query(syntax.root, "ERROR"):
        err_start = offset(err)
        for match in re.finditer(r"\bby\s+(?:this|super|[A-Za-z_][A-Za-z0-9_.]*)\s*(?=\{)", err.text()):
            repairs.append((err_start + match.start(), err_start + match.end()))
    if not repairs:
        return syntax
    # CLAIM(jvm-delegation-span): masking a misparsed delegate preserves source locations
    # and recovers the following statements [test_object_delegation_does_not_swallow_a_test].
    repaired = source
    for start, end in sorted(repairs, reverse=True):
        repaired = repaired[:start] + " " * (end - start) + repaired[end:]
    candidate = Syntax.parse(repaired, language)
    if len(query(candidate.root, "ERROR")) < len(query(syntax.root, "ERROR")):
        candidate.source = source
        return candidate
    return syntax


def string_title(node):
    if node is None or node.kind() != "string_literal":
        return None
    if any(entry.kind() not in {"string_content", "string_fragment"} for entry in children(node)):
        return None
    return node.text().removeprefix('"""').removesuffix('"""') if node.text().startswith('"""') else node.text()[1:-1]


@dataclass
class Registration:
    title: str
    body: object
    is_test: bool
    ignored: bool = False


@dataclass(frozen=True)
class Recorder:
    identity: tuple
    shared: tuple | None = None


def _is_kotlin_extension(fn):
    if fn.kind() != "function_declaration":
        return False
    for entry in children(fn):
        if entry.kind() in {"simple_identifier", "function_value_parameters"}:
            return False
        if entry.kind() in {"user_type", "receiver_type", "nullable_type", "parenthesized_type"}:
            return True
    return False


def _candidate_score(fn, call):
    bound = bind_arguments(fn, call)
    if bound is None:
        return None
    mismatches = 0
    defaults_used = 0
    for param, arg, supplied in bound:
        if not supplied:
            defaults_used += 1
            continue
        if isinstance(arg, tuple):
            continue
        ut = child(param, "user_type") or param.field("type")
        ptype = ut.text().split("<", 1)[0].rsplit(".", 1)[-1] if ut is not None else ""
        if not ptype:
            continue
        if arg.kind() in LAMBDAS:
            if param.kind() == "parameter" and not query(param, "function_type"):
                mismatches += 1
            continue
        atype = ""
        if arg.kind() == "string_literal":
            atype = "String"
        elif (c := call_of(arg)) is not None and c.method[:1].isupper():
            atype = c.method
        elif arg.kind() == "object_creation_expression" and arg.field("type") is not None:
            atype = name(arg.field("type"))
        if atype and ptype not in {atype, "Any", "Object", "CharSequence"} and len(ptype) > 1:
            mismatches += 1
    return mismatches, defaults_used


def _pick_helper(candidates, call):
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        scored = [(_candidate_score(fn, call), (f, fn)) for f, fn in candidates]
        scored = [(s, pair) for s, pair in scored if s is not None]
        if scored:
            best = min(s for s, _ in scored)
            winners = [pair for s, pair in scored if s == best]
            if len(winners) == 1:
                return winners[0]
    return None


@lru_cache(maxsize=16)
def kotest_files(snapshot):
    """Resolve repo class ancestry independently of the general JVM type resolver."""
    declarations = []
    qualified = defaultdict(list)
    seeds = set()
    contexts = {}
    if not any(b"spec" in line.partition(b"kotest")[2].partition(b"core")[2]
               for path, source in snapshot for line in source.split(b"\n")):
        return frozenset()
    interfaces, private = set(), set()
    value_names = set()
    scope_parents = defaultdict(list)
    for path, source in snapshot:
        try:
            syntax = parse_syntax(source.decode("utf-8", errors="replace"), JVM_LANGUAGES[path.suffix])
            package_node = child(syntax.root, "package_header", "package_declaration")
            package = next(iter(children(package_node))).text() if package_node is not None and children(package_node) else ""
            package = package.replace("`", "")
        except (OSError, UnicodeError, SyntaxError):
            continue
        imports, wildcards = {}, []
        for imported in query(syntax.root, "import_header", "import_declaration"):
            target = child(imported, "identifier", "scoped_identifier")
            if target is None:
                continue
            value = target.text().replace("`", "")
            if value == "io.kotest.core.spec" or value.startswith("io.kotest.core.spec."):
                seeds.add(path)
            if any(token.kind() in {"*", "asterisk", "wildcard_import"} for token in imported.children()):
                wildcards.append(value)
            else:
                alias = child(child(imported, "import_alias"), *IDENTIFIERS)
                imports[name(alias) or value.rsplit(".", 1)[-1]] = value
        contexts[path] = package, imports, wildcards
        for value_node in query(syntax.root, "function_declaration", "property_declaration"):
            if not any(parent.kind() in CLASSES | FUNCTIONS for parent in value_node.ancestors()):
                value_name = declaration_name(value_node) or declaration_name(child(value_node, "variable_declaration"))
                if value_name:
                    value_names.add(".".join(part for part in (package, value_name) if part))
        for node in query(syntax.root, "class_declaration", "object_declaration", "object_literal", "companion_object", "interface_declaration", "object_creation_expression", "type_alias"):
            anonymous = node.kind() == "object_creation_expression"
            if anonymous and child(node, "class_body") is None:
                continue
            scopes = CLASSES | FUNCTIONS | LAMBDAS | {"interface_declaration", "companion_object",
                                                     "object_literal", "object_creation_expression"}
            parents = [(f"$scope{offset(parent)}" if parent.kind() in FUNCTIONS | LAMBDAS |
                        {"object_literal", "object_creation_expression"} else declaration_name(parent) or "Companion")
                       for parent in reversed(list(node.ancestors())) if parent.kind() in scopes]
            local = ".".join([*parents, (f"$anonymous{offset(node)}" if anonymous else declaration_name(node) or "Companion")]).replace("`", "")
            full = ".".join(part for part in (package, local) if part)
            alias = node.kind() == "type_alias"
            targets = []
            if alias:
                target = child(node, "user_type")
                if target is not None:
                    targets.append(target.text().split("<", 1)[0].replace("`", "").strip())
            else:
                if anonymous:
                    target = node.field("type") or child(node, "type_identifier", "scoped_type_identifier", "generic_type")
                    if target is not None:
                        targets.append(target.text().split("<", 1)[0].replace("`", "").strip())
                own_secondary = any(entry.kind() == "secondary_constructor" for body in children(node)
                                    for entry in ([body] if body.kind() == "secondary_constructor" else children(body) if body.kind() == "class_body" else []))
                primary = child(node, "primary_constructor") is not None
                for specifier in children(node):
                    if specifier.kind() == "superclass":
                        target = child(specifier, "type_identifier", "scoped_type_identifier", "generic_type")
                    elif specifier.kind() == "delegation_specifier":
                        invocation = child(specifier, "constructor_invocation")
                        target = child(invocation, "user_type")
                        if target is None and (own_secondary and not primary or has_modifier(node, "expect")):
                            target = child(specifier, "user_type")
                    else:
                        continue
                    if target is not None:
                        targets.append(target.text().split("<", 1)[0].replace("`", "").strip())
            index = len(declarations)
            if node.kind() == "interface_declaration" or any(token.kind() == "interface" for token in node.children()):
                interfaces.add(index)
            if (has_modifier(node, "private")
                    or any(has_modifier(parent, "private") for parent in node.ancestors() if parent.kind() in CLASSES)
                    or any(parent.kind() in FUNCTIONS | LAMBDAS | {"object_literal", "object_creation_expression"}
                           for parent in node.ancestors())):
                private.add(index)
            declarations.append((path, local, alias, tuple(targets)))
            qualified[full].append(index)
            scope_parents[(path, local)].extend(targets)
            implemented = child(node, "super_interfaces")
            if implemented is not None:
                for type_list in query(implemented, "type_list"):
                    scope_parents[(path, local)].extend(entry.text().split("<", 1)[0].strip() for entry in children(type_list))

    def resolve(path, local, target, active=frozenset()):
        package, imports, wildcards = contexts[path]
        def lookup(names, explicit=False):
            return [index for candidate in names for index in qualified.get(candidate, ())
                    if (index not in private or declarations[index][0] == path)
                    and (not package or contexts[declarations[index][0]][0] or explicit and path.suffix != ".java")]
        if (path, local, target) in active:
            return []
        active = active | {(path, local, target)}
        scope = local
        while scope:
            found = lookup([".".join(part for part in (package, scope, target) if part)])
            if found:
                return found
            found = lookup([".".join(part for part in (package, scope, "Companion", target) if part)])
            if found:
                return found
            def member(index, seen=frozenset()):
                if index in seen:
                    return []
                parent_path, parent_local, _, _ = declarations[index]
                parent_package = contexts[parent_path][0]
                found = lookup([".".join(part for part in (parent_package, parent_local, suffix) if part)
                                for suffix in (target, "Companion." + target)])
                if found:
                    return found
                return [match for reference in scope_parents.get((parent_path, parent_local), ())
                        for ancestor in resolve(parent_path, parent_local, reference, active)
                        for match in member(ancestor, seen | {index})]
            found = [match for parent_type in scope_parents.get((path, scope), ())
                     for index in resolve(path, scope, parent_type, active)
                     for match in member(index)]
            if found:
                return found
            scope = scope.rpartition(".")[0]
        first, dot, rest = target.partition(".")
        if first in imports:
            imported = imports[first] + (dot + rest if dot else "")
            found = lookup([imported], explicit=True)
            if found or imports[first] not in value_names:
                return found
        found = lookup([".".join(part for part in (package, target) if part)])
        if found:
            return found
        if dot:
            found = lookup([target])
            if found:
                return found
        found = lookup([prefix + "." + target for prefix in wildcards])
        if found:
            return found
        defaults = ("java.lang",) if path.suffix == ".java" else (
            "kotlin", "kotlin.annotation", "kotlin.collections", "kotlin.comparisons", "kotlin.io",
            "kotlin.ranges", "kotlin.sequences", "kotlin.text", "kotlin.jvm", "java.lang")
        return lookup([prefix + "." + target for prefix in defaults])

    def bases(path, local, target, active=frozenset()):
        result = set()
        for index in resolve(path, local, target):
            if index in active or index in interfaces:
                continue
            origin, title, alias, targets = declarations[index]
            if alias:
                for reference in targets:
                    result.update(bases(origin, title, reference, active | {index}))
            else:
                result.add(origin)
        return result

    marked = set(seeds)
    while True:
        added = {path for path, local, alias, targets in declarations if not alias and path not in marked
                 and any(bases(path, local, target) & marked for target in targets)}
        if not added:
            return frozenset(marked)
        marked.update(added)


class File:
    def __init__(self, syntax, path, module):
        self.syntax = syntax
        self.path = path
        self.module = module
        package = child(syntax.root, "package_header", "package_declaration")
        self.package = next(iter(children(package))).text() if package is not None and children(package) else ""
        self.imports = {}
        self.wildcard_imports = set()
        self.functions = defaultdict(list)
        self.bindings = defaultdict(list)
        self.styles = {}
        self.registrations = {}
        self.dynamic_titles = defaultdict(int)
        self.test_declarations = set()
        self.packages = {}
        self.resolved_types = {}
        self.resolved_annotations = {}
        self.type_aliases = {}
        self.callback_origins = None
        self._active_helpers = set()
        kotlin = syntax.language == "kotlin"
        type_kinds = ("class_declaration", "object_declaration") if kotlin else (
            "class_declaration", "interface_declaration", "record_declaration", "enum_declaration")
        self.types = {declaration_name(node): node for node in query(syntax.root, *type_kinds)}
        for entry in query(syntax.root, "import_header" if kotlin else "import_declaration"):
            qualified = child(entry, "identifier", "scoped_identifier")
            if qualified is not None:
                if any(token.kind() in {"*", "asterisk", "wildcard_import"} for token in entry.children()):
                    self.wildcard_imports.add(qualified.text())
                    continue
                alias = child(child(entry, "import_alias"), *IDENTIFIERS)
                self.imports[name(alias) or qualified.text().rsplit(".", 1)[-1]] = qualified.text()
        if kotlin:
            aliases = {declaration_name(entry): child(entry, "user_type")
                       for entry in query(syntax.root, "type_alias")}
            self.type_aliases = {alias: target for alias, target in aliases.items() if target is not None}
            for _ in aliases:
                for alias, target in aliases.items():
                    if target is not None:
                        self.imports[alias] = self.imports.get(target.text(), target.text())
        for entry in query(syntax.root, "function_declaration" if kotlin else "method_declaration"):
            if body_of(entry) is not None:
                scope = next((parent for parent in entry.ancestors() if parent.kind() in
                              CLASSES | FUNCTIONS | {"statements", "block"}), syntax.root)
                self.functions[declaration_name(entry)].append((scope, entry))
        for entry in query(syntax.root, *(
                ("variable_declaration", "parameter", "class_parameter")
                if kotlin else ("variable_declarator", "formal_parameter", "spread_parameter",
                                "enhanced_for_statement", "catch_formal_parameter", "resource"))):
            self.index_binding(entry)

    def resolve_name(self, identifier):
        return self.imports.get(identifier, identifier).rsplit(".", 1)[-1]

    def annotation_targets(self, identifier, active=frozenset()):
        if not active and identifier in self.resolved_annotations:
            return self.resolved_annotations[identifier]
        qualified = self.imports.get(identifier, identifier)
        short = qualified.rsplit(".", 1)[-1]
        if (qualified.startswith(TEST_NAMESPACES + ("org.testng.",))
                or "." not in qualified and short in TEST_ANNOTATIONS | DISABLED_ANNOTATIONS):
            return {qualified}
        package, _, title = qualified.rpartition(".")
        package = package or self.package
        title = title or qualified
        resolved = set()
        packages = [package] if "." in qualified else [self.package, *sorted(self.wildcard_imports)]
        origins = ([self] if title in self.type_aliases and package == self.package
                   else [origin for candidate in packages for origin in self.package_files(candidate)])
        for origin in origins:
            target = origin.type_aliases.get(title)
            key = origin.path, "alias", title
            if (target is not None and key not in active
                    and (origin is self or not has_modifier(target.parent(), "private"))):
                resolved.update(origin.annotation_targets(target.text(), active | {key}))
        if not resolved and (target := self.type_named(identifier)) is not None:
            origin, declaration = target
            key = origin.path, "annotation", node_key(declaration)
            annotated = (declaration.kind() == "annotation_type_declaration"
                         or "annotation" in declaration.text().split("{", 1)[0].split())
            if key not in active and annotated:
                modifiers = child(declaration, "modifiers")
                for entry in children(modifiers) if modifiers is not None else ():
                    if entry.kind() not in {"annotation", "marker_annotation"}:
                        continue
                    constructor = child(entry, "constructor_invocation")
                    name_node = child(constructor or entry, "user_type", "scoped_identifier", "identifier")
                    if name_node is not None:
                        resolved.update(origin.annotation_targets(name_node.text(), active | {key}))
        elif not resolved and "net.jqwik.api" in self.wildcard_imports:
            candidate = f"net.jqwik.api.{qualified}"
            if candidate in JQWIK_TESTS:
                resolved.add(candidate)
        result = resolved or {qualified}
        if not active:
            self.resolved_annotations[identifier] = result
        return result

    @staticmethod
    def annotation_key(qualified):
        # Only a resolved jqwik name identifies a property or example.
        return qualified if qualified in JQWIK_TESTS else qualified.rsplit(".", 1)[-1]

    def annotations(self, node):
        modifiers = child(node, "modifiers")
        for annotation in children(modifiers) if modifiers is not None else ():
            if annotation.kind() not in {"annotation", "marker_annotation"}:
                continue
            constructor = child(annotation, "constructor_invocation")
            target = child(constructor or annotation, "user_type", "scoped_identifier", "identifier")
            if target is None:
                continue
            for qualified in self.annotation_targets(target.text()):
                if "." not in qualified or qualified.startswith(TEST_NAMESPACES):
                    yield self.annotation_key(qualified), annotation

    def ignored(self, node):
        return any(annotation in DISABLED_ANNOTATIONS for annotation, _ in self.annotations(node))

    def helper(self, node, call):
        helper_key = (self.path, node_key(node))
        if helper_key in self._active_helpers or len(self._active_helpers) >= 8:
            return None
        self._active_helpers.add(helper_key)
        try:
            return self._lookup_helper(node, call)
        finally:
            self._active_helpers.discard(helper_key)

    def implicit_receiver(self, node):
        for parent in node.ancestors():
            if parent.kind() in FUNCTIONS:
                break
            if parent.kind() not in LAMBDAS:
                continue
            outer = next((call_of(entry) for entry in parent.ancestors()
                          if entry.kind() == "call_expression"), None)
            if outer is None:
                continue
            if outer.method in {"run", "apply"} and outer.receiver is not None:
                return outer.receiver
            if outer.method == "with" and outer.receiver is None and outer.args:
                return outer.args[0]
        return None

    def _lookup_helper(self, node, call):
        if call.receiver is None or call.receiver.text() == "this":
            ancestors = {node_key(parent) for parent in node.ancestors()}
            visible = [(scope, function) for scope, function in self.functions.get(call.method, ())
                       if node_key(scope) in ancestors and bind_arguments(function, call) is not None]
            if visible:
                closest = max(offset(scope) for scope, _ in visible)
                candidates = [(self, fn) for scope, fn in visible if offset(scope) == closest and not _is_kotlin_extension(fn)]
                if (picked := _pick_helper(candidates, call)) is not None:
                    return picked
                if not candidates:
                    ext_candidates = [(self, fn) for scope, fn in visible if offset(scope) == closest]
                    if (picked := _pick_helper(ext_candidates, call)) is not None:
                        return picked
            if (call.receiver is None and self.syntax.language == "kotlin"
                    and (receiver := self.implicit_receiver(node)) is not None):
                forwarded = Call(call.method, call.args, receiver, call.named, call.callee)
                if (resolved := self._lookup_helper(node, forwarded)) is not None:
                    return resolved
            if self.syntax.language == "java" and (owner := owner_of(node)) is not None:
                cur_file, cur_cls = self, owner
                seen_cls = {(cur_file.path, node_key(cur_cls))}
                for _ in range(6):
                    super_node = child(cur_cls, "superclass")
                    if super_node is None:
                        break
                    base_type = child(super_node, "type_identifier", "scoped_type_identifier", "generic_type")
                    if base_type is None:
                        break
                    base_name = base_type.text().split("<", 1)[0].rsplit(".", 1)[-1]
                    target = cur_file.type_named(base_name)
                    if target is None:
                        break
                    base_file, base_cls = target
                    key = (base_file.path, node_key(base_cls))
                    if key in seen_cls:
                        break
                    seen_cls.add(key)
                    candidates = [fn for scope, fn in base_file.functions.get(call.method, ())
                                  if node_key(scope) == node_key(base_cls)
                                  and not has_modifier(fn, "private") and bind_arguments(fn, call) is not None]
                    if candidates:
                        return (base_file, candidates[0]) if len(candidates) == 1 else None
                    cur_file, cur_cls = base_file, base_cls
        if call.receiver is None:
            qualified = self.imports.get(call.method)
            package, _, method = qualified.rpartition(".") if qualified else (self.package, "", call.method)
            candidates = []
            if qualified:
                from .ast_grep_jvm_signatures import family
                pkg_owner, _, _ = qualified.rpartition(".")
                if family(qualified) != "foreign" or family(pkg_owner) != "foreign":
                    return None
            if call.callbacks() or call.method.startswith(("assert", "check", "verify", "test", "expect")):
                candidates = [(file, fn) for file in self.package_files(package)
                              if file.path != self.path
                              for scope, fn in file.functions.get(method, ())
                              if node_key(scope) == node_key(file.syntax.root)
                              and not has_modifier(fn, "private") and bind_arguments(fn, call) is not None]
            if not candidates and self.syntax.language == "kotlin" and not qualified and (
                    call.callbacks() or call.method.startswith(("assert", "check", "verify", "test", "expect"))):
                from .ast_grep_jvm_signatures import family

                for pkg in sorted(self.wildcard_imports):
                    if family(pkg) != "foreign":
                        continue
                    if not any(d.is_dir() for d in self.package_directories(pkg)):
                        continue
                    candidates = [(file, fn) for file in self.package_files(pkg)
                                  if file.path != self.path
                                  for scope, fn in file.functions.get(method, ())
                                  if node_key(scope) == node_key(file.syntax.root)
                                  and not has_modifier(fn, "private") and bind_arguments(fn, call) is not None]
                    if candidates:
                        break
            if not candidates and qualified and (target := self.type_named(package)) is not None:
                file, owner = target
                candidates = [(file, fn) for scope, fn in file.functions.get(method, ())
                              if node_key(scope) == node_key(owner) and bind_arguments(fn, call) is not None
                              and (file is self or not has_modifier(fn, "private"))
                              and (owner.kind() == "object_declaration"
                                   or any(parent.kind() == "companion_object" for parent in fn.ancestors())
                                   or file.syntax.language == "java" and has_modifier(fn, "static"))]
        elif (receiver := name(unwrap(call.receiver)))[:1].isupper() and (
                call.callbacks() or call.method.startswith(("assert", "check", "verify", "test", "expect"))):
            from .ast_grep_jvm_signatures import family, signature

            sig_owner, _ = signature(self, call, resolve_receiver=False)
            if sig_owner not in {"", "foreign"}:
                return None
            if not call.callbacks() and receiver in self.imports and family(self.imports[receiver]) != "foreign":
                return None
            target = self.type_named(receiver)
            if target is None:
                return None
            file, owner = target
            candidates = [(file, fn) for scope, fn in file.functions.get(call.method, ())
                          if node_key(scope) == node_key(owner) and bind_arguments(fn, call) is not None
                          and (file is self or not has_modifier(fn, "private"))
                          and (owner.kind() == "object_declaration"
                               or any(parent.kind() == "companion_object" for parent in fn.ancestors())
                               or file.syntax.language == "java" and has_modifier(fn, "static"))]
        elif call.receiver is not None and call.receiver.text() == "super":
            owner = owner_of(node)
            if owner is None:
                return None
            for spec in children(owner):
                if spec.kind() != "delegation_specifier":
                    continue
                target_type = child(child(spec, "constructor_invocation"), "user_type") or child(spec, "user_type")
                if target_type is None:
                    continue
                target = self.type_named(target_type.text().rsplit(".", 1)[-1])
                if target is None:
                    continue
                file, base = target
                candidates = [(file, fn) for scope, fn in file.functions.get(call.method, ())
                              if node_key(scope) == node_key(base) and bind_arguments(fn, call) is not None]
                if (picked := _pick_helper(candidates, call)) is not None:
                    return picked
            return None
        elif call.receiver is not None:
            from .ast_grep_jvm_signatures import family, signature

            sig_owner, _ = signature(self, call, resolve_receiver=False)
            if sig_owner not in {"", "foreign"}:
                return None
            ancestors = {node_key(parent) for parent in node.ancestors()}
            candidates = [(self, fn) for scope, fn in self.functions.get(call.method, ())
                          if node_key(scope) in ancestors and _is_kotlin_extension(fn)
                          and bind_arguments(fn, call) is not None]
            if not candidates and (call.method in self.imports or call.callbacks()
                                   or call.method.startswith(("assert", "check", "verify", "test", "expect"))):
                qualified = self.imports.get(call.method)
                pkgs = [qualified.rpartition(".")[0]] if qualified else [self.package]
                if not qualified and (call.callbacks() or call.method.startswith(("assert", "check", "verify", "test", "expect"))):
                    pkgs.extend(pkg for pkg in sorted(self.wildcard_imports) if family(pkg) == "foreign")
                for pkg in pkgs:
                    if not any(d.is_dir() for d in self.package_directories(pkg)):
                        continue
                    candidates = [(file, fn) for file in self.package_files(pkg)
                                  if file.path != self.path
                                  for scope, fn in file.functions.get(call.method, ())
                                  if node_key(scope) == node_key(file.syntax.root)
                                  and _is_kotlin_extension(fn) and not has_modifier(fn, "private")
                                  and bind_arguments(fn, call) is not None]
                    if candidates:
                        break
            if not candidates and (constructed := self.constructed_type(call.receiver)) is not None:
                origin, type_name = constructed
                if (target := origin.type_named(type_name)) is not None:
                    tfile, tcls = target
                    in_test_or_fake = (
                        tfile is self
                        or bool({"test", "androidTest", "testFixtures", "commonTest", "jvmTest"}.intersection(tfile.path.parts))
                        or "fake" in str(tfile.path).lower()
                    )
                    if in_test_or_fake:
                        candidates = [(tfile, fn) for scope, fn in tfile.functions.get(call.method, ())
                                      if node_key(scope) == node_key(tcls)
                                      and (tfile is self or not has_modifier(fn, "private"))
                                      and bind_arguments(fn, call) is not None]
        else:
            return None
        return _pick_helper(candidates, call)

    def package_directories(self, package):
        directories = {self.path.parent} if package == self.package else set()
        package_path = package.split(".") if package else ()
        for parent in self.path.parents:
            if parent.name in {"src", "test"}:
                directories.add(parent)
                directories.add(parent.joinpath(*package_path))
                if package_path:
                    directories.add(parent.joinpath(package_path[-1]))
                for sibling_kind in ("src", "test"):
                    sibling = parent.parent / sibling_kind
                    if sibling.is_dir():
                        directories.add(sibling)
                        directories.add(sibling.joinpath(*package_path))
                        if package_path:
                            directories.add(sibling.joinpath(package_path[-1]))
            if self.module is not None and parent == self.module:
                break
        if self.module is not None:
            directories.add(self.module.joinpath(*package_path))
            src = self.module / "src"
            if src.is_dir():
                for source_set in src.glob("*"):
                    for language in ("java", "kotlin"):
                        directories.add(source_set.joinpath(language, *package_path))
            else:
                try:
                    for platform_dir in self.module.iterdir():
                        if not platform_dir.is_dir() or platform_dir.name.startswith("."):
                            continue
                        for kind_dir in ("src", "test"):
                            base = platform_dir / kind_dir
                            if base.is_dir():
                                directories.add(base)
                                directories.add(base.joinpath(*package_path))
                except OSError:
                    pass
        repo_root = project_root(self.path, None, {".git"})
        module_parent = self.module.parent if self.module is not None else None
        for root in (self.module, repo_root):
            directories.update(_repo_package_directories(root, module_parent, tuple(package_path)))
        return sorted(directories)

    def package_files(self, package):
        if package in self.packages:
            return self.packages[package]
        files = []
        for directory in self.package_directories(package):
            for path in sorted(directory.iterdir()) if directory.is_dir() else ():
                if path.suffix in JVM_LANGUAGES and path.suffix != ".kts" and not path.is_symlink():
                    file = self if path == self.path else read_file(path, self.module)
                    if file is not None and file.package == package:
                        files.append(file)
        self.packages[package] = tuple(files)
        return self.packages[package]

    def type_named(self, identifier):
        if identifier in self.resolved_types:
            return self.resolved_types[identifier]
        qualified = self.imports.get(identifier, identifier)
        package, _, short = qualified.rpartition(".")
        local = self.types.get(short)
        if local is not None and (not package or package == self.package):
            return self, local
        packages = [package] if package else [self.package, *sorted(self.wildcard_imports)]
        direct = []
        for pkg in packages:
            for directory in self.package_directories(pkg):
                for suffix in (".java", ".kt"):
                    candidate = directory / f"{short}{suffix}"
                    if candidate.is_file() and not candidate.is_symlink():
                        file = self if candidate == self.path else read_file(candidate, self.module)
                        if file is not None and file.package == pkg and short in file.types and (
                                file is self or not has_modifier(file.types[short], "private")):
                            direct.append((file, file.types[short]))
        if direct:
            target = direct[0] if len(direct) == 1 else None
            self.resolved_types[identifier] = target
            return target
        repo_root = project_root(self.path, None, {".git"})
        module_parent = self.module.parent if self.module is not None else None
        seen_direct = set()
        for pkg in packages:
            if not pkg:
                continue
            pkg_parts = tuple(pkg.split("."))
            for base in (self.module, repo_root):
                for directory in _repo_package_directories(base, module_parent, pkg_parts):
                    for suffix in (".java", ".kt"):
                        candidate = directory / f"{short}{suffix}"
                        if candidate.is_file() and not candidate.is_symlink():
                            candidate_mod = project_root(candidate, None, MODULE_MARKERS) or self.module
                            file = self if candidate == self.path else read_file(candidate, candidate_mod)
                            if file is not None and file.package == pkg and short in file.types and (
                                    file is self or not has_modifier(file.types[short], "private")):
                                key = (file.path, node_key(file.types[short]))
                                if key not in seen_direct:
                                    seen_direct.add(key)
                                    direct.append((file, file.types[short]))
            if direct:
                target = direct[0] if len(direct) == 1 else None
                self.resolved_types[identifier] = target
                return target
        candidates = [(file, file.types[short]) for pkg in packages
                      for file in self.package_files(pkg) if short in file.types
                      and (file is self or not has_modifier(file.types[short], "private"))]
        target = candidates[0] if len(candidates) == 1 else None
        self.resolved_types[identifier] = target
        return target

    def object_property(self, receiver, identifier):
        if not (type_name := name(receiver))[:1].isupper() or (target := self.type_named(type_name)) is None:
            return None
        file, owner = target
        if owner.kind() != "object_declaration":
            return None
        for scope, field in file.bindings.get(identifier, ()):
            if node_key(scope) == node_key(owner) and not has_modifier(field.parent(), "private"):
                value = file.initializer(field, immutable=True)
                if value is not None:
                    return file, value
        return None

    def index_binding(self, node):
        if node.kind() == "variable_declarator" and node.parent() is not None and node.parent().kind() == "spread_parameter":
            return
        identifier = declaration_name(node)
        if not identifier:
            return
        scopes = CLASSES | FUNCTIONS | LAMBDAS | {"block", "statements", "for_statement",
                                                "enhanced_for_statement", "catch_clause", "catch_block"}
        scope = node if node.kind() == "enhanced_for_statement" else next(
            (parent for parent in node.ancestors() if parent.kind() in scopes), self.syntax.root)
        self.bindings[identifier].append((scope, node))

    def recorder(self, node):
        node = unwrap(node)
        while (view := call_of(node)) is not None and not view.args and view.receiver is not None and view.method in {
                "asMap", "asList", "asSet", "entrySet", "keySet", "values"}:
            node = unwrap(view.receiver)
        if node is None:
            return None
        receiver, identifier = member(node)
        if not identifier:
            return None
        if receiver is not None:
            if receiver.text() == "this":
                owner = owner_of(node)
                fields = self.bindings.get(identifier, ())
                binding = next((binding for scope, binding in fields
                                if owner is not None and node_key(scope) == node_key(owner)), None)
                return self.binding_recorder(node, identifier, owner, binding)
            base = self.recorder(receiver)
            if base is None:
                return None
            shared = self.rig_member(receiver, identifier)
            if shared is None and base.shared is not None:
                shared = (*base.shared, identifier)
            return Recorder((*base.identity, identifier), shared)
        scope, binding = self.visible_binding(node, identifier)
        return self.binding_recorder(node, identifier, scope, binding)

    def binding_recorder(self, node, identifier, scope, binding):
        if binding is None:
            owner = owner_of(node)
            return Recorder((self.path, node_key(owner) if owner is not None else None, identifier))
        if (alias := self.recorder_alias(node, scope, binding)) is not None:
            return self.recorder(alias)
        identity = (self.path, node_key(binding))
        if scope.kind() in CLASSES or scope.kind() in {"source_file", "program"}:
            return Recorder(identity, identity)
        initializer = self.initializer(binding, immutable=True)
        call = call_of(initializer)
        if (call is not None and not call.args and call.receiver is None
                and not call.method[:1].isupper() and (helper := self.helper(initializer, call)) is not None):
            file, declaration = helper
            body = body_of(declaration)
            kind = "call_expression" if file.syntax.language == "kotlin" else "method_invocation"
            if any(inner.method in {"mockk", "mock", "spy", "spyk"}
                   for entry in query(body, kind) if (inner := call_of(entry)) is not None):
                return Recorder(identity, (file.path, node_key(declaration)))
        return Recorder(identity)

    def recorder_alias(self, use, scope, binding):
        source = self.initializer(binding)
        if (view := call_of(source)) is not None and not view.args and view.receiver is not None and view.method in {
                "asMap", "asList", "asSet", "entrySet", "keySet", "values"}:
            source = unwrap(view.receiver)
        if not member(source)[1] or scope.kind() in CLASSES | {"source_file", "program"}:
            return None
        if offset(source) >= offset(use):
            return None
        start, end = offset(binding), offset(use)
        target = declaration_name(binding)
        paths = {target, source.text()}
        if source.text().startswith("this."):
            paths.add(source.text().removeprefix("this."))
        assignment_kind = "assignment" if self.syntax.language == "kotlin" else "assignment_expression"
        for assignment in query(scope, assignment_kind):
            if start < offset(assignment) < end:
                left = assignment.field("left") or next(iter(children(assignment)), None)
                if left is not None and left.text() in paths:
                    return None
        call_kind = "call_expression" if self.syntax.language == "kotlin" else "method_invocation"
        for entry in query(scope, call_kind):
            if not start < offset(entry) < end:
                continue
            call = call_of(entry)
            if call is not None and any(arg.text() in paths for arg in call.args):
                from .ast_grep_jvm_signatures import accepts, signature

                owner, method = signature(self, call)
                if not accepts(owner, method):
                    return None
        return source

    def rig_member(self, node, identifier):
        node = unwrap(node)
        if not (receiver := name(node)):
            return None
        scope, binding = self.visible_binding(node, receiver)
        initializer = self.stable_initializer(node, scope, binding)
        if initializer is None and scope is not None and scope.kind() in LAMBDAS:
            parameter_list = child(scope, "lambda_parameters")
            if parameter_list is not None and len(children(parameter_list)) != 1:
                return None
            invoked = next((parent for parent in scope.ancestors() if parent.kind() in CALLS), None)
            call = call_of(invoked)
            if call is not None and call.method in {"use", "let", "also"}:
                initializer = call.receiver
        if (constructed := self.constructed_type(initializer)) is not None:
            file, type_name = constructed
            return file.support_field(type_name, identifier)
        return None

    def constructed_type(self, node, active=frozenset()):
        node = unwrap(node)
        if node is None or (self.path, node_key(node)) in active:
            return None
        active = active | {(self.path, node_key(node))}
        if (identifier := name(node)):
            _, binding = self.visible_binding(node, identifier)
            if binding is not None:
                declared = self.declared_type(binding)
                return ((self, declared) if declared else
                        self.constructed_type(self.initializer(binding), active))
            if identifier == "it":
                for parent in node.ancestors():
                    if parent.kind() in LAMBDAS:
                        outer = next((call_of(entry) for entry in parent.ancestors()
                                      if entry.kind() == "call_expression"), None)
                        if outer is not None and outer.method in {"let", "also"}:
                            return self.constructed_type(outer.receiver, active)
                        break
        if node.kind() == "object_creation_expression":
            target = node.field("type")
            return (self, target.text()) if target is not None else None
        call = call_of(node)
        if call is None:
            return None
        if call.method[:1].isupper():
            return self, call.callee.text() if call.callee is not None else call.method
        if call.method in {"also", "apply"}:
            return self.constructed_type(call.receiver, active)
        if (local := self.helper(node, call)) is not None:
            file, declaration = local
            key = file.path, node_key(declaration)
            if key in active:
                return None
            declared_type = declaration.field("type") or next((entry for entry in reversed(children(declaration))
                                  if entry.kind() == "user_type"), None)
            if declared_type is not None:
                return file, declared_type.text()
            expression = children(body_of(declaration))
            if len(expression) == 1:
                result = expression[0]
                if result.kind() in {"return_statement", "jump_expression"}:
                    result = next(iter(children(result)), None)
                return file.constructed_type(result, active | {key})
        return None

    def support_field(self, type_name, identifier):
        if (target := self.type_named(type_name)) is None:
            return None
        file, owner = target
        base = file.module if (file.module is not None and file.path.is_relative_to(file.module)) else self.module
        if file.path != self.path and (base is None or not file.path.is_relative_to(base) or not {
                "test", "androidTest", "testFixtures"}.intersection(file.path.relative_to(base).parts[:-1])):
            return None
        return next(((file.path, node_key(field)) for scope, field in file.bindings.get(identifier, ())
                     if node_key(scope) == node_key(owner)), None)

    def collection_recorder(self, node):
        recorder = self.recorder(node)
        if recorder is None:
            return None
        base = unwrap(node)
        while (view := call_of(base)) is not None and not view.args and view.receiver is not None and view.method in {
                "asMap", "asList", "asSet", "entrySet", "keySet", "values"}:
            base = unwrap(view.receiver)
        unwrapped_base = base
        while (receiver := member(base)[0]) is not None:
            base = receiver
        scope, binding = self.visible_binding(base, name(base))
        if binding is not None and base is not None and unwrapped_base is not None and node_key(base) == node_key(unwrapped_base):
            alias = self.recorder_alias(base, scope, binding)
            if alias is not None:
                return self.collection_recorder(alias)
        initialized = self.initializer(binding)
        if initialized is not None and self.syntax.language == "java":
            while initialized is not None and unwrap(initialized).kind() == "cast_expression":
                inner = unwrap(initialized)
                initialized = inner.field("value") or next(reversed(children(inner)), None)
            initialized = unwrap(initialized)
            if initialized is not None and name(initialized):
                return self.collection_recorder(initialized)
        if initialized is not None and initialized.kind() in {
                "array_creation_expression", "array_initializer", "field_access"}:
            return None
        if recorder.shared is not None:
            return recorder
        if binding is not None and binding.kind() == "formal_parameter":
            owner_fn = next((parent for parent in binding.ancestors() if parent.kind() in FUNCTIONS), None)
            if owner_fn is not None and any(
                    ann in {"EmptySource", "NullAndEmptySource"} for ann, _ in self.annotations(owner_fn)):
                return None
        if self.syntax.language == "java" and scope is not None and scope.kind() not in CLASSES and binding is not None:
            ident = declaration_name(binding)
            limit = offset(node)
            latest_rhs, latest_pos = None, offset(binding)
            for assign in query(scope, "assignment_expression"):
                pos = offset(assign)
                if latest_pos < pos < limit and name(unwrap(assign.field("left"))) == ident:
                    latest_pos = pos
                    latest_rhs = unwrap(assign.field("right"))
            while latest_rhs is not None and latest_rhs.kind() == "cast_expression":
                latest_rhs = unwrap(latest_rhs.field("value") or next(reversed(children(latest_rhs)), None))
            if latest_rhs is not None and latest_rhs.kind() in {
                    "array_creation_expression", "array_initializer", "field_access"}:
                return None
        if initialized is None or scope.kind() in CLASSES:
            return recorder
        if initialized.kind() == "object_creation_expression":
            type_node = initialized.field("type")
            created = type_node.text().split("<", 1)[0].rsplit(".", 1)[-1] if type_node is not None else ""
            created_args = child(initialized, "argument_list")
            has_args = created_args is not None and bool(children(created_args))
            if not created.endswith((
                    "List", "Set", "Map", "Queue", "Deque", "Collection", "Stack", "Bag", "Multiset", "Multimap")):
                if has_args:
                    return None
                if self.syntax.language == "java" and scope.kind() not in CLASSES:
                    ident = declaration_name(binding)
                    start, end = offset(binding), offset(node)
                    escaped = False
                    for entry in query(scope, "method_invocation", "object_creation_expression", "method_reference"):
                        if not start < offset(entry) < end:
                            continue
                        if entry.kind() == "method_reference":
                            if any(name(c) == ident for c in children(entry)):
                                escaped = True
                                break
                            continue
                        called = call_of(entry)
                        if called is not None:
                            if any(name(unwrap(arg)) == ident for arg in called.args):
                                escaped = True
                                break
                        else:
                            arg_list = child(entry, "argument_list")
                            if arg_list is not None and any(name(unwrap(arg)) == ident for arg in children(arg_list)):
                                escaped = True
                                break
                    if not escaped:
                        return None
        origin = call_of(initialized)
        if origin is not None and origin.method in {"toList", "toSet"} and not origin.args and origin.receiver is not None:
            if (source_rec := self.collection_recorder(origin.receiver)) is not None:
                return source_rec
        if origin is not None and not (origin.receiver is None and origin.method in {
                "mutableListOf", "mutableSetOf", "mutableMapOf", "arrayListOf", "hashSetOf", "hashMapOf",
                "ArrayList", "HashSet", "HashMap", "ArrayDeque", "LinkedList", "ConcurrentLinkedQueue",
                "LinkedBlockingQueue", "CopyOnWriteArrayList", "mutableStateListOf"}):
            return None
        return recorder

    def visible_binding(self, node, identifier):
        candidates = self.bindings.get(identifier)
        if not candidates:
            return None, None
        position = offset(node)
        ancestors = {node_key(parent) for parent in node.ancestors()}
        visible = [(scope, binding) for scope, binding in candidates
                   if node_key(scope) in ancestors and (offset(binding) < position or scope.kind() in CLASSES)]
        return max(visible, key=lambda entry: (offset(entry[0]), offset(entry[1])), default=(None, None))

    def immutable_value(self, node):
        if not (identifier := name(node)):
            return None
        _, binding = self.visible_binding(node, identifier)
        return self.initializer(binding, immutable=True)

    def setup_initializer(self, node, identifier):
        if not identifier:
            return None
        scope, binding = self.visible_binding(node, identifier)
        if binding is None or scope is None or scope.kind() not in CLASSES:
            return None
        if self.initializer(binding) is not None:
            return None
        owner = owner_of(node)
        if owner is None or node_key(scope) != node_key(owner):
            return None
        kotlin = self.syntax.language == "kotlin"
        assign_kind = "assignment" if kotlin else "assignment_expression"
        fn_kind = "function_declaration" if kotlin else "method_declaration"
        found = None
        for entry in query(owner, fn_kind):
            if not any(ann in {"Before", "BeforeEach", "BeforeTest"} for ann, _ in self.annotations(entry)):
                continue
            body = body_of(entry)
            if body is None:
                continue
            for assign in query(body, assign_kind):
                left = assign.field("left") or next(iter(children(assign)), None)
                right = assign.field("right") or next(reversed(children(assign)), None)
                lhs = name(child(left, *IDENTIFIERS) or unwrap(left)) or (
                    name(member(left)[1]) if member(left)[0] and member(left)[0].text() == "this" else "")
                if lhs != identifier or right is None:
                    continue
                if any(anc.kind() in {"if_statement", "if_expression", "for_statement", "enhanced_for_statement",
                                      "while_statement", "try_statement", "try_expression"} | LAMBDAS
                       for anc in assign.ancestors()):
                    return None
                if found is not None:
                    return None
                found = right
        return found

    def local_array(self, node):
        if self.syntax.language != "java" or not (identifier := name(node)):
            return None
        value = self.stable_initializer(node, *self.visible_binding(node, identifier))
        return value if value is not None and value.kind() in {"array_initializer", "array_creation_expression"} else None

    def stable_initializer(self, node, scope, binding):
        immutable = self.initializer(binding, immutable=True)
        if immutable is not None or self.syntax.language != "java" or scope is None or scope.kind() != "block":
            return immutable
        identifier = name(node)
        for assignment in query(scope, "assignment_expression"):
            left = assignment.field("left")
            if (left is not None and name(left) == identifier and offset(binding) < offset(left) < offset(node)):
                return None
        return self.initializer(binding)

    def initializer(self, binding, *, immutable=False):
        if binding is None:
            return None
        if self.syntax.language == "kotlin" and binding.kind() == "variable_declaration":
            declaration = binding.parent()
            pattern = declaration if declaration.kind() == "multi_variable_declaration" else None
            if pattern is not None:
                declaration = pattern.parent()
            if declaration.kind() == "property_declaration":
                binding_kind = child(declaration, "binding_pattern_kind")
                if binding_kind is not None and (not immutable or binding_kind.text() == "val"):
                    tokens = declaration.children()
                    for index, token in enumerate(tokens[:-1]):
                        if token.kind() == "=":
                            value = tokens[index + 1]
                            if pattern is None:
                                return value
                            entries = children(pattern)
                            call = call_of(value)
                            if call is not None and call.receiver is None and call.method in {"Pair", "Triple"}:
                                slot = next(pos for pos, entry in enumerate(entries) if node_key(entry) == node_key(binding))
                                if slot < len(call.args):
                                    return call.args[slot]
        if self.syntax.language == "java" and binding.kind() in {"variable_declarator", "resource"}:
            declaration = binding.parent()
            modifiers = child(declaration, "modifiers")
            if not immutable or modifiers is not None and any(token.kind() == "final" for token in modifiers.children()):
                return binding.field("value")
        return None

    def kotest_specification(self):
        """Use a repository-wide declaration index only for Kotest file classification."""
        root = getattr(self, "kotest_root", None) or self.module or self.path.parent
        if not self.path.is_relative_to(root):
            root = self.module if self.module and self.path.is_relative_to(self.module) else self.path.parent
        context = JVM_SCAN_CONTEXT.get()
        if context is None:
            context = {}
        if root not in context:
            import os
            import subprocess
            try:
                spec = ["--", "*.kt", "*.kts", "*.java"]
                found = subprocess.run(["git", "-C", str(root), "grep", "-q", "-I", "--untracked", "-E",
                                        "-e", "kotest.*core.*spec", *spec], capture_output=True)
                if found.returncode == 1:
                    context[root] = frozenset()
                    return None
                found.check_returncode()
                result = subprocess.run(["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z", *spec],
                                        capture_output=True, check=True)
                paths = {root / os.fsdecode(name) for name in result.stdout.split(b"\0") if name}
                nested = {root: False}
                def inside(directory):
                    if directory not in nested:
                        nested[directory] = (directory / ".git").exists() or inside(directory.parent)
                    return nested[directory]
                paths = {path for path in paths if not inside(path.parent)}
            except (OSError, subprocess.CalledProcessError):
                paths = set()
                for directory, directories, names in os.walk(root):
                    directories[:] = [name for name in directories if not name.startswith(".")
                                      and name not in {"build", "node_modules", "target", "__pycache__"}
                                      and not (Path(directory) / name).is_symlink()
                                      and not (Path(directory) / name / ".git").exists()]
                    paths.update(Path(directory) / name for name in names)
            files = []
            for path in paths:
                if path.suffix in JVM_LANGUAGES and not path.is_symlink():
                    try:
                        files.append((path.relative_to(root), path.read_bytes()))
                    except OSError:
                        continue
            context[root] = kotest_files(tuple(sorted(files)))
        return self.syntax.root if self.path.relative_to(root) in context[root] else None


    def style(self, owner, *, inherited=True):
        key = node_key(owner), inherited
        if key not in self.styles:
            self.styles[key] = ""
            if owner.kind() in FUNCTIONS and _is_kotlin_extension(owner):
                targets = [next((entry for entry in children(owner)
                                 if entry.kind() in {"user_type", "receiver_type"}), None)]
            else:
                targets = [child(child(specifier, "constructor_invocation"), "user_type")
                           for specifier in children(owner) if specifier.kind() == "delegation_specifier"]
            for target in targets:
                if target is None:
                    continue
                style = self.resolve_name(target.text().rsplit(".", 1)[-1])
                if inherited and style not in STYLES and (base := self.type_named(target.text())) is not None:
                    style = base[0].style(base[1])
                if style in STYLES:
                    self.styles[key] = style
                    break
        return self.styles[key]


    def registration(self, node, style):
        if node.kind() == "additive_expression" and style == "FreeSpec":
            entries = children(node)
            if (len(entries) == 2 and any(token.kind() == "-" for token in node.children())
                    and (title := string_title(entries[0])) is not None and entries[1].kind() in LAMBDAS):
                return Registration(title, entries[1], False)
            return None
        call = call_of(node)
        if call is None or not (callbacks := call.callbacks()):
            return None
        from .ast_grep_jvm_checks import truth

        disabled = truth(self.syntax, call.named.get("enabled")) is False
        if style in {"StringSpec", "FreeSpec", "WordSpec"}:
            title = string_title(call.receiver if call.method == "config" else call.callee)
            if title is not None:
                return Registration(title, callbacks[-1], True, disabled)
            if call.method in {"should", "When", "when"} and (title := string_title(call.receiver)) is not None:
                return Registration(title, callbacks[-1], False, disabled)
        registration = call_of(call.receiver) if call.method == "config" else call
        if registration is None or registration.receiver is not None:
            return None
        suites, tests = STYLES[style]
        method = registration.method.lower()
        if method.startswith("x") and method[1:] in suites | tests:
            method, disabled = method[1:], True
        if method not in suites | tests:
            return None
        title = next((title for arg in registration.args if (title := string_title(arg)) is not None), None)
        if title is None:
            callback_keys = {node_key(callback) for callback in callbacks}
            expression = ", ".join(arg.text() for arg in registration.args
                                   if node_key(unwrap(arg)) not in callback_keys)
            self.dynamic_titles[expression] += 1
            title = f"<dynamic:{expression}#{self.dynamic_titles[expression]}>"
        return Registration(title, callbacks[-1], method in tests, disabled)


    def declared_type(self, binding):
        declared = binding.field("type") or (
            binding.parent().field("type") if binding.parent() is not None else None)
        if declared is None and self.syntax.language == "kotlin":
            declared = child(binding, "user_type") or child(binding.parent(), "user_type")
        return declared.text().split("<", 1)[0] if declared is not None else ""

    def specification_receiver(self, receiver):
        if receiver is None:
            return True
        if receiver.text() == "this":
            owner = owner_of(receiver)
            return owner is not None and any(self.framework_specifier(part)
                for part in children(owner) if part.kind() == "delegation_specifier")
        origin, declared = self, ""
        value = receiver
        if (identifier := name(receiver)):
            _, binding = self.visible_binding(receiver, identifier)
            if binding is not None:
                declared = self.declared_type(binding)
                value = self.initializer(binding)
        if not declared and (constructed := self.constructed_type(value)) is not None:
            origin, declared = constructed
        qualified = origin.imports.get(declared, declared)
        if qualified.startswith("io.kotest.core.spec.") or qualified.rsplit(".", 1)[-1] in STYLES:
            return True
        resolved = origin.type_named(declared) if declared else None
        if resolved is None:
            return False
        file, declaration = resolved
        return any(file.framework_specifier(part) for part in children(declaration)
                   if part.kind() == "delegation_specifier")


    def framework_specifier(self, specifier, seen=frozenset()):
        key = self.path, node_key(specifier)
        if key in seen:
            return False
        target = child(child(specifier, "constructor_invocation"), "user_type")
        if target is None:
            return False
        identifier = target.text().split("<", 1)[0]
        qualified = self.imports.get(identifier, identifier)
        short = qualified.rsplit(".", 1)[-1]
        if short in STYLES or short.endswith("Spec") or qualified.startswith("io.kotest.core.spec."):
            return True
        resolved = self.type_named(identifier)
        if resolved is None:
            return False
        file, declaration = resolved
        return any(file.framework_specifier(parent, seen | {key})
                   for parent in children(declaration) if parent.kind() == "delegation_specifier")


    def string_expression(self, node, active=frozenset()):
        node = unwrap(node)
        if node is None:
            return False
        if node.kind() == "string_literal":
            return True
        key = node_key(node)
        if key in active:
            return False
        if name(node):
            return self.string_expression(self.immutable_value(node), active | {key})
        if node.kind() == "additive_expression" and any(token.kind() == "+" for token in node.children()):
            return any(self.string_expression(part, active | {key}) for part in children(node))
        return False


    def inventory_gaps(self, test_bodies):
        """Account for test-shaped syntax that the supported inventory did not consume."""
        from .ast_grep_jvm_signatures import signature
        from .ast_grep_jvm_checks import SYNCHRONOUS, ITERATING

        framework = any(
            target.startswith(TEST_NAMESPACES + ("io.kotest.core.spec.", "org.testng."))
            or target in {prefix.rstrip(".") for prefix in TEST_NAMESPACES}
            for target in (*self.imports.values(), *self.wildcard_imports))
        kotlin = self.syntax.language == "kotlin"
        specifiers = query(self.syntax.root, "delegation_specifier") if kotlin else []
        specification = (any(target.startswith("io.kotest.core.spec.") for target in
                             (*self.imports.values(), *self.wildcard_imports))
                         or any(self.framework_specifier(specifier) for specifier in specifiers))
        framework = framework or specification
        methods = set().union(*(suites | cases for suites, cases in STYLES.values()))
        methods |= {f"x{method}" for method in tuple(methods)}
        methods |= {"withdata", "include"}
        methods |= {style.lower() for style in STYLES}

        annotations = []
        annotation_kinds = ("annotation",) if kotlin else ("annotation", "marker_annotation")
        for annotation in query(self.syntax.root, *annotation_kinds):
            constructor = child(annotation, "constructor_invocation")
            target = child(constructor or annotation, "user_type", "scoped_identifier", "identifier")
            if target is None:
                continue
            qualified_targets = self.annotation_targets(target.text())
            declaration = annotation.parent()
            if declaration is not None and declaration.kind() == "modifiers":
                declaration = declaration.parent()
            if declaration is not None:
                annotations.extend((qualified, declaration) for qualified in qualified_targets)
        test_annotations = set(TEST_ANNOTATIONS)
        changed = True
        while changed:
            changed = False
            for qualified, declaration in annotations:
                if (self.annotation_key(qualified) in test_annotations
                        and declaration.kind() in {"class_declaration", "annotation_type_declaration"}
                        and ("annotation" in declaration.text().split("{", 1)[0]
                             or declaration.kind() == "annotation_type_declaration")):
                    title = declaration_name(declaration)
                    if title and title not in test_annotations:
                        test_annotations.add(title)
                        changed = True
        for qualified, declaration in annotations:
            if (self.annotation_key(qualified) in test_annotations
                    and node_key(declaration) not in self.test_declarations
                    and ("." not in qualified or qualified.startswith(
                        TEST_NAMESPACES + ("org.testng.",)) or self.annotation_key(qualified) not in TEST_ANNOTATIONS)):
                yield declaration, declaration_name(declaration) or qualified

        call_kinds = ("call_expression", "additive_expression") if kotlin else ("method_invocation",)
        for node in query(self.syntax.root, *call_kinds):
            if (node_key(node) in self.registrations
                    or any(node_key(parent) in test_bodies for parent in node.ancestors())):
                continue
            # Unknown constructor specifications still require an explicit verdict,
            # while an ordinary inherited production initializer is not a specification.
            context = framework or any(parent.kind() == "delegation_specifier" for parent in node.ancestors())
            if not context:
                continue
            call = call_of(node)
            if call is None:
                if node.kind() == "additive_expression" and any(
                        entry.kind() in LAMBDAS for entry in children(node)):
                    yield node, node.text().splitlines()[0]
                continue
            registration = call_of(call.receiver) if call.method == "config" else call
            registration = registration or call
            method = self.resolve_name(registration.method).lower()
            callback = (bool(call.callbacks()) or bool(query(node, "callable_reference") if kotlin else query(node, "method_reference"))
                        or bool(set(call.named) & {"body", "test", "testCase"})
                        or method in methods and any(arg.kind() in IDENTIFIERS for arg in call.args[1:]))
            spec_context = specification or any(parent.kind() == "delegation_specifier"
                                                for parent in node.ancestors())
            spec_receiver = self.specification_receiver(registration.receiver)
            spec_name = bool(spec_context and (
                method in methods and spec_receiver
                or self.string_expression(registration.callee)
                or call.method == "config" and self.string_expression(call.receiver)
                or spec_receiver and registration.args and self.string_expression(registration.args[0])))
            owner = owner_of(node)
            style = self.style(owner) if owner is not None else ""
            if not style:
                style = next((style for parent in node.ancestors() if parent.kind() in FUNCTIONS
                              and (style := self.style(parent))), "")
            string_spec = style in {"StringSpec", "FreeSpec", "WordSpec"}
            title = call.receiver if call.method == "config" else call.callee
            title_root = title
            while title_root is not None and title_root.kind() in {"navigation_expression", "field_access"}:
                title_root = member(title_root)[0]
            title_call = call_of(title_root)
            identifier = name(title_root)
            bound_title = bool(identifier and (
                self.visible_binding(title_root, identifier)[1] is not None
                or identifier in self.types or identifier in self.imports
                or identifier == "it" and any(parent.kind() in LAMBDAS for parent in node.ancestors())))
            dynamic_title = (string_spec and (method not in methods or not spec_receiver)
                             and registration.method not in SYNCHRONOUS | ITERATING
                             and (bound_title or title_call is not None
                                  or registration.receiver is None))
            explicit_invoke = (string_spec and method == "invoke"
                               and self.string_expression(registration.receiver))
            if (spec_context and method == "include" and spec_receiver
                    or (spec_name or dynamic_title or explicit_invoke) and callback):
                if signature(self, registration)[0] not in {"mockito", "mockk"}:
                    yield node, call.method or call.callee.text()


    def inventory(self):
        kotlin = self.syntax.language == "kotlin"
        kinds = ("function_declaration", "call_expression", "additive_expression") if kotlin else ("method_declaration",)
        for node in query(self.syntax.root, *kinds):
            owners = [parent for parent in node.ancestors() if parent.kind() in CLASSES]
            namespace = [declaration_name(owner) for owner in reversed(owners)]
            if node.kind() in FUNCTIONS:
                body = body_of(node)
                if body is None:
                    continue
                annotations = list(self.annotations(node))
                test_annotation = next((entry for annotation, entry in annotations if annotation in TEST_ANNOTATIONS), None)
                if test_annotation is None:
                    continue
                title = declaration_name(node)
                ignored = self.ignored(node) or any(self.ignored(owner) for owner in owners)
                expected_exception = any(
                    name(child(entry, *IDENTIFIERS)) == "expected"
                    and (target := children(entry)[-1]).kind() in {"class_literal", "callable_reference"}
                    and target.text().split(".", 1)[0] != "None"
                    and not target.text().endswith(("None.class", "None::class"))
                    for entry in query(test_annotation, "value_argument" if kotlin else "element_value_pair"))
                test = make_test(title, namespace, line(node), body)
                class_name = "$".join(namespace)
                test.identifier = ".".join(part for part in (self.package, class_name, title) if part)
                self.test_declarations.add(node_key(node))
                yield test, body, ignored, expected_exception
            # Inherited style proves framework context, but not how a base executes its body.
            elif owners and (style := self.style(owners[0], inherited=False)):
                parents = []
                for parent in node.ancestors():
                    if parent.kind() in FUNCTIONS:
                        break
                    if parent.kind() in {"call_expression", "additive_expression"}:
                        registration = self.registrations.get(node_key(parent))
                        if registration is None:
                            container = call_of(parent)
                            if container is not None:
                                continue
                            break
                        if registration.is_test:
                            break
                        parents.append(registration)
                    if node_key(parent) == node_key(owners[0]):
                        registration = self.registration(node, style)
                        if registration is not None:
                            self.registrations[node_key(node)] = registration
                            if registration.is_test:
                                groups = [group.title for group in reversed(parents)]
                                ignored = (registration.ignored or any(group.ignored for group in parents)
                                           or any(self.ignored(owner) for owner in owners))
                                yield make_test(registration.title, namespace + groups, line(node), registration.body), registration.body, ignored, False
                        break


def make_test(title, namespace, registration, body):
    span = body.range()
    return Test(title, title, registration, span.start.line + 1, span.end.line + 1,
                span.start.column, qualified="::".join((*namespace, title)),
                span_columns=(span.start.column, span.end.column))


def comments(syntax):
    block = "multiline_comment" if syntax.language == "kotlin" else "block_comment"
    for node in query(syntax.root, "line_comment", block):
        raw = node.text()
        site = node.range().start
        start = syntax.source.rfind("\n", 0, site.index) + 1
        standalone = not syntax.source[start:site.index].strip()
        content = raw[2:-2] if raw.startswith("/*") else raw[2:]
        for index, entry in enumerate(content.splitlines()):
            text = entry.strip().removeprefix("*").strip().removeprefix("#").strip()
            if text or raw.startswith("/*"):
                yield Comment(site.line + index + 1, site.column if index == 0 else len(entry) - len(entry.lstrip()),
                              text, standalone or index > 0)


def completion_control(file, test, body, notes):
    if file.syntax.language != "kotlin" or not any(
            comment.standalone and comment.line == test.start - 1
            and comment.text.lower().removeprefix("why:").lstrip().startswith("positive control.")
            for comment in notes):
        return False

    from .ast_grep_jvm_flow import expects_failure

    block = child(body, "statements")
    steps = children(block) if block is not None else []
    cleanup = call_of(steps[-1]) if steps else None
    if cleanup is None or cleanup.method != "close" or cleanup.args or has_safe_navigation(cleanup.callee):
        return False
    attempt = call_of(cleanup.receiver)
    helper = file.helper(cleanup.receiver, attempt) if attempt is not None else None
    if helper is None:
        return False
    _, declaration = helper
    for sibling, sibling_body, ignored, _ in file.inventory():
        if ignored or sibling.qualified.rpartition("::")[0] != test.qualified.rpartition("::")[0] or sibling.line <= test.line:
            continue
        for entry in query(sibling_body, "call_expression"):
            call = call_of(entry)
            if call is None or not call.callbacks():
                continue
            callback = call.callbacks()[-1]
            block = body_of(callback)
            entries = children(block) if block is not None else []
            if len(entries) != 1 or shape(entries[0]) != shape(cleanup.receiver):
                continue
            target = file.helper(entries[0], call_of(entries[0]))
            if target is None or target[0] is not helper[0] or node_key(target[1]) != node_key(declaration):
                continue
            method = file.resolve_name(call.method)
            if method in {"assertThrows", "assertFailsWith", "shouldThrow", "shouldThrowExactly"}:
                return True
            wrapper = file.helper(entry, call)
            if wrapper is not None and expects_failure(wrapper[1]):
                return True
    return False


def _fixture_result_verified(file, body, check_node, shared_identity, checks):
    """True when an earlier check in the test verifies a fixture call that writes to shared_identity."""
    if file.syntax.language != "kotlin" or shared_identity is None:
        return False
    check_pos = offset(check_node)
    earlier = [c for c in checks if offset(c.node) < check_pos
               and all(present for _, present in c.observations)]
    if not earlier:
        return False
    verified_vars = {name(arg) for c in earlier if (co := call_of(c.node)) is not None
                     for arg in co.args if name(arg)}
    if not verified_vars:
        return False
    has_initialized_call = any(
        (init := file.initializer(decl)) is not None and call_of(init) is not None
        for decl in query(body, "variable_declaration")
        if declaration_name(decl) in verified_vars and offset(decl) < check_pos)
    if not has_initialized_call:
        return False
    # Confirm a @Disabled fixture class in this file appends to the shared recorder.
    for cls in query(file.syntax.root, "class_declaration"):
        if not any(ann in DISABLED_ANNOTATIONS for ann, _ in file.annotations(cls)):
            continue
        for entry in query(cls, "assignment", "call_expression"):
            target = (next(iter(children(entry)), None) if entry.kind() == "assignment"
                      else (c.receiver if (c := call_of(entry)) is not None and c.method in {"add", "addAll"} else None))
            if target is not None and target.kind() == "directly_assignable_expression":
                target = next(iter(children(target)), target)
            if target is not None and (rec := file.recorder(target)) is not None and rec.identity == shared_identity:
                return True
    return False


def _seeded_then_drained(file, body, check_node, local_recs):
    limit = offset(check_node)
    call_kind = "call_expression" if file.syntax.language == "kotlin" else "method_invocation"
    seeded, drained = set(), set()
    for entry in query(body, call_kind):
        if offset(entry) >= limit:
            continue
        call = call_of(entry)
        if call is None or call.receiver is None:
            continue
        rec = file.recorder(call.receiver)
        if rec is None or rec.identity not in local_recs:
            continue
        if call.method in {"add", "addAll", "addProperty", "addFirst", "addLast", "put", "putAll",
                           "offer", "offerFirst", "offerLast", "push", "append", "set"}:
            seeded.add(rec.identity)
        elif call.method in {"clear", "remove", "removeAll", "poll", "pop"}:
            drained.add(rec.identity)
    return bool(seeded & drained)


def no_crash_test(file, test, body, checks, notes, missing, checked):
    if checks:
        return checked and all(check.no_throw for check in checks)
    if not missing or query(body, "catch_block" if file.syntax.language == "kotlin" else "catch_clause"):
        return False
    if completion_control(file, test, body, notes):
        return True
    if not lint.claims_completion(test, notes):
        return False
    statement_body = body_of(body) if body.kind() in LAMBDAS else body
    statements = children(statement_body) if statement_body is not None else []
    while len(statements) == 1 and statements[0].kind() in {"block", "statements", "function_body"}:
        statements = children(statements[0])
    for statement in statements:
        if statement.kind() == "expression_statement":
            statement = next(iter(children(statement)), statement)
        if (call := call_of(statement)) is not None and not has_safe_navigation(call.callee):
            return True
    return False


def class_validation_check(file, body, test_name):
    """Detect @Rule failure-validation fields or @ExtendWith callback-asserting extensions."""
    owner = owner_of(body)
    if owner is None:
        return False
    kotlin = file.syntax.language == "kotlin"
    prop_kind = "property_declaration" if kotlin else "field_declaration"
    for entry in query(owner, prop_kind):
        if any(ann == "Rule" for ann, _ in file.annotations(entry)):
            txt = entry.text()
            if f'"{test_name}"' in txt or any(tok in txt for tok in ("Validation", "Verifier", "ExpectedException")):
                return True
    owners = [owner]
    if kotlin and has_modifier(owner, "abstract"):
        subs = [cls for cls in query(file.syntax.root, "class_declaration")
                if cls is not owner and any(
                    spec.kind() == "delegation_specifier"
                    and declaration_name(owner) in spec.text().split("<", 1)[0].split("(", 1)[0]
                    for spec in children(cls))]
        if subs:
            owners.extend(subs)
    id_kinds = ("simple_identifier", "type_identifier") if kotlin else ("identifier", "type_identifier")
    for target in owners:
        for ann, node in file.annotations(target):
            if ann == "ExtendWith":
                for ref in query(node, *id_kinds):
                    resolved = file.type_named(name(ref))
                    if resolved is not None and any(
                            c.method.startswith(("assert", "verify")) or c.method == "fail"
                            for call_node in query(resolved[1], "call_expression" if kotlin else "method_invocation")
                            if (c := call_of(call_node)) is not None):
                        return True
    return False


def parse(source, path, language, *, scan_root=None, collection_controls=None, inventory=False, observe=None):
    from .ast_grep_catches import swallowed_assertions
    from .ast_grep_jvm_checks import compares_itself
    from .ast_grep_jvm_signatures import defines_assertion_api
    from .ast_grep_jvm_controls import (
        analyze, answer_controls, capture_controls, shared_keys, sibling_controls, split_collection_controls,
    )
    from .ast_grep_jvm_micro import micro_snapshot
    from .ast_grep_jvm_origins import misordered_expected
    from .ast_grep_jvm_profiles import disabled_output, observed_mock_controls

    syntax = parse_syntax(source, language)
    errors = syntax_errors(syntax.root, missing=True)
    if errors:
        test_imports = any(entry.lstrip().startswith(("import org.junit.", "import kotlin.test.",
                                                     "import io.kotest.", "import org.testng.", "import net.jqwik.api."))
                           for entry in source.splitlines())
        boundary = next((parent for parent in project_ancestors(path.resolve().parent)
                         if has_project_marker(parent, {".git"})), (scan_root or Path.cwd()).resolve())
        try:
            parts = path.resolve().relative_to(boundary).parts
        except ValueError:
            parts = ()
        source_name = next((parts[index + 1] for index in range(len(parts) - 2, -1, -1)
                            if parts[index] == "src"), "")
        source_set = source_name.lower().endswith(("test", "tests"))
        scope = "test code" if test_imports or source_set else "production code (no recognised test imports)"
        error = SyntaxError(f'inconclusive: unsupported JVM syntax in {scope}', (str(path), errors[0], 0, ''))
        error.advisory = (not test_imports and not source_set
                          and (source_name == "main"
                               or source_name != "Main" and source_name.endswith("Main")))
        raise error
    resolved = path.resolve()
    file = File(syntax, resolved, project_root(resolved, scan_root, MODULE_MARKERS))
    context = JVM_SCAN_CONTEXT.get() or {}
    snapshot_root = context.get("boundary")
    file.kotest_root = snapshot_root or nearest_project_marker(resolved.parent, {".git"}) or (
        scan_root.resolve() if scan_root is not None and scan_root.is_dir() else file.module)
    boundary = nearest_project_marker(resolved.parent, MODULE_MARKERS | {"module.yaml", "settings.gradle", "settings.gradle.kts"}) or (
        snapshot_root or file.module or (scan_root or Path.cwd()).resolve())
    try:
        parts = resolved.relative_to(boundary).parts
    except ValueError:
        parts = ()
    source_name = next((parts[index + 1] for index in range(len(parts) - 1)
                        if parts[index] == "src"), "")
    production = source_name == "main" or source_name != "Main" and source_name.endswith("Main")
    if (boundary / "module.yaml").is_file() and parts:
        maven = len(parts) >= 3 and parts[0] == "src" and parts[2] in {"kotlin", "java"}
        if not maven:
            production = parts[0] == "src" or parts[0].startswith("src@")
    specification = None if production else file.kotest_specification()
    if specification is not None:
        raise SyntaxError(f"inconclusive: Kotest specification styles are not supported yet: {path}",
                          (str(path), line(specification), 0, ""))
    notes = list(comments(syntax))
    line_comments = {comment.line: comment.text for comment in notes}
    tests = []
    analyses = []
    test_bodies = set()
    fixed_sizes = defaultdict(set)
    for test, body, ignored, expected_exception in file.inventory():
        tests.append(test)
        test_bodies.add(node_key(body))
        if inventory:
            test.body_hash = hashlib.sha256(repr(shape(body)).encode()).hexdigest()
        if not ignored:
            flow, evidence = analyze(file, body)
            analyses.append((test, body, expected_exception, flow, evidence))
            for key, size in evidence.sizes:
                fixed_sizes[key].add(size)

    gap = next(file.inventory_gaps(test_bodies), None)
    if gap is not None:
        node, declaration = gap
        raise SyntaxError(f"inconclusive: test declaration {declaration!r} could not be inventoried",
                          (str(path), line(node), 0, ""))

    sizes = {key: next(iter(counts)) for key, counts in fixed_sizes.items() if len(counts) == 1}
    controls_by_test = []
    absences = []
    for index, (test, body, expected_exception, flow, evidence) in enumerate(analyses):
        if sizes and flow.loop_checks and not evidence.checked:
            flow, evidence = analyze(file, body, sizes)
        witnesses = (evidence.witnesses | capture_controls(file, body, evidence.witnesses)
                     | answer_controls(file, body, evidence.witnesses)
                     | split_collection_controls(file, body, evidence.witnesses))
        controls_by_test.append(shared_keys(witnesses))
        checked_reads = observed_mock_controls(evidence.witnesses)
        checks = list(flow.checks.values())
        test.issues.extend((site, "swallowed-assertion") for site in
                           swallowed_assertions(body, language, (check.node for check in checks)))
        test.issues.extend((site, "misordered-expected") for site in misordered_expected(file, body, checks))
        micro_snapshot(file, test, flow.checks)
        test.checks = len(checks) + int(expected_exception)
        opaque = flow.opaque_check or class_validation_check(file, body, test.name)
        missing = not test.checks and not opaque
        if not expected_exception:
            lint.record_completion(test, missing, no_crash_test(file, test, body, checks, notes, missing, evidence.checked))
        test.guarded = bool(checks) and not (evidence.checked or expected_exception)
        if test.guarded and flow.loop_checks.keys() == flow.checks.keys():
            source = next(iter(flow.loop_checks.values()))
            expression = " ".join(source.text().split())
            filtered = flow.filtered_source(source)
            if test.issue_messages is None:
                test.issue_messages = {}
            test.issue_messages[test.line, "guarded-assert"] = (
                f"The checks can all be skipped when filtering the result in `{expression}` leaves no items."
                if filtered else
                f"The checks can all be skipped when the loop over `{expression}` runs zero times.")
        has_real_check = any(
            not check.constant(syntax) and not compares_itself(syntax, check, test.name, line_comments, checks)
            for check in checks)
        for check in checks:
            site = line(check.node)
            lib_under_test = bool(check.owner and defines_assertion_api(file, check.owner))
            raw_const = (check.predicate is not None and not check.negated and check.operator == ""
                         and not check.message and unwrap(check.predicate) is not None
                         and unwrap(check.predicate).text() == "true")
            tail_guard = syntax.language == "kotlin" and has_real_check and raw_const
            if not lib_under_test and not tail_guard and check.constant(syntax):
                test.issues.append((site, "const-truth"))
            if not lib_under_test and compares_itself(syntax, check, test.name, line_comments, checks):
                test.issues.append((site, "self-compare"))
            if check.disabled:
                issue = site, "absence-no-control"
                test.issues.append(issue)
                if test.issue_messages is None:
                    test.issue_messages = {}
                test.issue_messages[issue] = (
                    "The fixture disables the collaborator whose absence is asserted. "
                    "Enable the collaborator to exercise the path checked here.")

            for key, present in check.observations:
                if present or key[1] in check.disabled:
                    continue
                related = check.controls.get(key, frozenset({key}))
                captured = next((recorder for channel, recorder in related if channel == "captured-call"), None)
                if captured is not None and (setting := disabled_output(
                        file, body, check.node, key[1], captured.shared[-1])) is not None:
                    issue = site, "absence-no-control"
                    test.issues.append(issue)
                    if test.issue_messages is None:
                        test.issue_messages = {}
                    test.issue_messages[issue] = (
                        f"The output path is disabled by `{setting} = false`. Enable it to exercise the path checked here.")
                    continue
                local_recs = {recorder.identity for channel, recorder in related
                              if channel == "size" and recorder.shared is None}
                if local_recs and _seeded_then_drained(file, body, check.node, local_recs):
                    continue
                shared_recs = [recorder for channel, recorder in related
                               if channel == "size" and recorder.shared is not None]
                if any(_fixture_result_verified(file, body, check.node, rec.shared, checks) for rec in shared_recs):
                    continue
                same_test_types = {rec.shared for ch, rec in witnesses if ch == "field-mock-type" and rec.shared is not None}
                if (not flow.throwing_fake_check and not related & (witnesses | checked_reads)
                        and not any(ch == "field-mock-type" and rec.shared in same_test_types for ch, rec in related)):
                    absences.append((index, test, site, shared_keys(related)))

    pending = []
    for index, test, site, shared in absences:
        if any(shared & controls for sibling, controls in enumerate(controls_by_test)
               if index != sibling or not any(key[0] in {"mock-method", "mock-type", "captured-mock", "spy-type"} for key in shared)):
            continue
        if shared and collection_controls is not None:
            pending.append((test, site, shared))
        else:
            test.issues.append((site, "absence-no-control"))
    if collection_controls is not None and any(controls_by_test):
        collection_controls.context["jvm", file.module, file.path] = set.union(*controls_by_test)
    if pending:
        def resolve(cache):
            wanted = set.union(*(shared for _, _, shared in pending))
            known = sibling_controls(file, wanted, cache)
            for test, site, shared in pending:
                if not shared & known:
                    test.issues.append((site, "absence-no-control"))
        collection_controls.deferred.append(resolve)
    if observe is not None:
        observe(path, tests, syntax_errors(syntax.root, missing=True), [])
    return tests, notes

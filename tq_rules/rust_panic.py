"""Read a stable libtest panic candidate and verify its written assertion site."""

from pathlib import Path
import unicodedata

from . import test_syntax


def panic_site(output, stderr, selector, no_capture, returns_unit):
    heading = f"---- {selector} stdout ----"
    lines = output.splitlines()
    if not no_capture:
        if lines.count(heading) != 1:
            raise ValueError("Missing or ambiguous selected libtest failure block")
        start = lines.index(heading)
        try:
            end = len(lines) - 1 - lines[::-1].index("failures:")
        except ValueError as error:
            raise ValueError("Missing libtest failure list") from error
        if end <= start or [line.strip() for line in lines[end + 1:] if line.strip()] != [selector]:
            raise ValueError("Libtest failure list differs from the selected test")
        lines = lines[start + 1:end]
    else:
        lines = stderr.splitlines()

    prefix = f"thread '{selector}'"
    candidate, thread = None, None
    for line in lines:
        # tq-mutant M-195 condition assumes=A-195 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_error_prefix_depends_on_selected_return_type
        # | if False:
        if not returns_unit and line.startswith("Error: "):
            raise ValueError("Libtest reported a returned error")
        if line.startswith(("note: panic did not contain", "note: test did not panic")):
            raise ValueError("Libtest reported an error or an unmet panic expectation")
        if line == prefix.removesuffix("'"):
            raise ValueError("Truncated panic header on the selected thread")
        if not line.startswith(prefix):
            continue
        info, marker, location = line[len(prefix):].partition(" panicked at ")
        if marker == "" or (info and not (
                info.startswith(" (") and info.endswith(")") and info[2:-1].isdecimal())):
            raise ValueError("Damaged panic header on the selected thread")
        parts = location.removesuffix(":").rsplit(":", 2)
        if (not location.endswith(":") or len(parts) != 3 or not parts[0]
                or not all(part.isdecimal() for part in parts[1:])):
            raise ValueError("Unparseable panic location on the selected thread")
        if thread is not None and thread != info:
            raise ValueError("Conflicting selected thread IDs in panic headers")
        thread = info
        file, row, column = parts
        # tq-mutant M-189 order assumes=A-189 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_terminal_panic_location_distinguishes_assertions_from_errors
        # | candidate = candidate or (file, int(row), int(column))
        candidate = (file, int(row), int(column))
    if candidate is None:
        raise ValueError("No panic location from the selected test thread")
    return candidate


def source_index(source, row, column):
    """Translate rustc's display column to Syntax.absolute's character index."""
    lines = source.split("\n")
    if not 1 <= row <= len(lines) or column < 1:
        raise ValueError("Unmappable Rust panic line or column")
    display = 1
    start = sum(len(line) + 1 for line in lines[:row - 1])
    for index, char in enumerate(lines[row - 1], start):
        if display == column:
            return index
        if char == "\t":
            display += 4
        elif unicodedata.category(char) not in {"Mn", "Me", "Cf"}:
            display += 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
    raise ValueError("Unmappable Rust panic line or column")


def covers(syntax, node, index):
    start = syntax.absolute(node)
    return start <= index < start + len(node.text())


def token_macro_at(syntax, tree, index):
    """A token tree may contain valid invocations whose enclosing form is opaque."""
    from .ast_grep import COMMENTS, parts

    tokens = [token for token in tree.children() if token.kind() not in COMMENTS]
    for bang in range(2, len(tokens) - 1):
        if tokens[bang].kind() != "!" or tokens[bang + 1].kind() != "token_tree":
            continue
        start = bang - 1
        name = parts(tokens[start])
        while name and start > 1 and tokens[start - 1].kind() == "::":
            start -= 1
            qualifier = parts(tokens[start - 1])
            if not qualifier:
                name = ("::", *name)
                break
            start -= 1
            name = (*qualifier, *name)
        if name and syntax.absolute(tokens[start]) == index:
            return name, tree
    return (), tree


def macro_at(syntax, node, index):
    from .ast_grep import macro_name, macro_tree, parts, query

    for outer in query(node, "macro_invocation"):
        if not covers(syntax, outer, index):
            continue
        if syntax.absolute(outer) == index:
            name = macro_name(outer)
            if not name and outer.text().startswith("::"):
                name = ("::", *(part for child in test_syntax.walk(outer.field("macro"))
                                if child.is_leaf() for part in parts(child)))
            return name, outer
        tree = macro_tree(outer)
        if tree is not None:
            for tokens in test_syntax.walk(tree):
                if tokens.kind() == "token_tree" and covers(syntax, tokens, index):
                    if (found := token_macro_at(syntax, tokens, index))[0]:
                        return found
    return (), node


def attrs(item):
    from .ast_grep import attribute_name, attributes

    return {attribute_name(attr): attr for attr in attributes(item)}


def cfg_value(tokens, features, test):
    from .ast_grep import COMMENTS
    from .test_syntax import string_text

    if len(tokens) == 1 and tokens[0].text() == "test":
        return test
    if len(tokens) == 3 and [token.text() for token in tokens[:2]] == ["feature", "="]:
        feature = string_text(tokens[2])
        return feature in features if feature is not None else None
    if len(tokens) != 2 or tokens[1].kind() != "token_tree":
        return None
    operator = tokens[0].text()
    arguments, current = [], []
    for token in tokens[1].children()[1:-1]:
        if token.kind() == ",":
            arguments.append(cfg_value(current, features, test))
            current = []
        elif token.kind() not in COMMENTS:
            current.append(token)
    if current:
        arguments.append(cfg_value(current, features, test))
    if operator == "not" and len(arguments) == 1:
        value, = arguments
        return None if value is None else not value
    if operator == "any":
        return True if True in arguments else None if None in arguments else False
    if operator == "all":
        return False if False in arguments else None if None in arguments else True
    return None


def item_cfg(item, features, test=True):
    from .ast_grep import attribute_name, attributes, children, COMMENTS, macro_tree

    predicates = [attr for attr in attributes(item) if attribute_name(attr) == ("cfg",)]
    predicates.extend(attr for attr in children(item) if attr.kind() == "inner_attribute_item"
                      and attribute_name(attr) == ("cfg",))
    unknown = False
    for attr in predicates:
        tree = macro_tree(children(attr)[0])
        if tree is None:
            unknown = True
            continue
        tokens = [node for node in tree.children()[1:-1] if node.kind() not in COMMENTS]
        value = cfg_value(tokens, features, test)
        if value is False:
            return False
        unknown |= value is None
    return None if unknown else True


def in_test_region(syntax, index, features):
    if not any(start <= index < end for start, end in test_syntax.rust_test_regions(syntax.root)):
        return False
    return any(covers(syntax, item, index) and (
        item.kind() == "function_item" and test_syntax.is_rust_test(item)
        or item_cfg(item, features, test=False) is False)
        for item in test_syntax.walk(syntax.root))


def normalized_namespace(owners):
    return tuple(owner.removeprefix("r#") for owner in owners)


def module_names(scopes):
    from .ast_grep import namespace, parts

    return tuple(name for _, item in scopes
                 for name in (*normalized_namespace(namespace(item)), *parts(item.field("name"))))


def module_chain(snapshot, root, goal, features, *, test=True, selector=None):
    """Find the file through written module declarations in the chosen Cargo target."""
    from .ast_grep import children

    def visit(path, base, scopes, seen):
        if path in seen:
            return None
        syntax = test_syntax.parse(snapshot.read(path).removeprefix("\ufeff").replace("\r\n", "\n"), "rust")
        if path == goal:
            enclosing = module_names(scopes)
            if selector is not None and tuple(selector.split("::"))[:len(enclosing)] != enclosing:
                return None
            return syntax, scopes
        return modules(syntax, syntax.root, path, base, scopes, seen | {path})

    def modules(syntax, scope, path, base, scopes, seen):
        for item in children(scope):
            if item.kind() != "mod_item" or item_cfg(item, features, test) is False:
                continue
            name = item.field("name").text()
            body = item.field("body")
            if body is not None:
                if found := modules(syntax, body, path, base / name, scopes, seen):
                    return found
                continue
            marker = attrs(item).get(("path",))
            if marker is not None:
                literal = next(iter(test_syntax.literals([marker])), None)
                candidates = [path.parent / literal] if literal is not None else []
            else:
                candidates = [base / f"{name}.rs", base / name / "mod.rs"]
            for child in candidates:
                child = child.resolve()
                if child.is_relative_to(snapshot.root) and child.relative_to(snapshot.root) in snapshot.files:
                    module_base = child.parent if child.name == "mod.rs" else child.with_suffix("")
                    if found := visit(child, module_base, [*scopes, (syntax, item)], seen):
                        return found
        return None

    return visit(root, root.parent, [], set())


def selected_test(snapshot, artifact, sources, test_path, selector):
    """Tie the exact registered test to a written function in a compiled input."""
    from .ast_grep import namespace, parts

    path = snapshot.selected_path(test_path).resolve()
    if path not in sources:
        raise ValueError("Requested Rust test file is outside the selected Cargo artifact")
    root = Path(artifact["target"]["src_path"]).resolve()
    features = set(artifact["features"])
    found = module_chain(snapshot, root, path, features, selector=selector)
    if found is None:
        raise ValueError("Requested Rust test file is outside the selected test's module")
    syntax, scopes = found
    modules = module_names(scopes)
    name = tuple(selector.split("::"))
    matches = [
        function for _, function in test_syntax.rust_functions(syntax)
        if (*modules, *normalized_namespace(namespace(function)), *parts(function.field("name"))) == name
        and test_syntax.is_rust_test(function)
        and all(item_cfg(item, features) is not False for item in (function, *function.ancestors()))
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected one written Rust test for {selector!r} in the requested file")
    return syntax.root, matches[0]


HOOK_CHANGES = {"resume_unwind", "set_hook", "take_hook", "update_hook"}


def check_panic_test(root, function):
    from .ast_grep import query, rust_imports

    risky = HOOK_CHANGES | {
        alias for item in query(root, "use_declaration")
        for source, alias in rust_imports(item.field("argument"))
        if alias is not None and source and source[-1] in HOOK_CHANGES}
    if ("should_panic",) in attrs(function) or any(
            node.kind() == "identifier" and node.text() in risky
            for node in test_syntax.walk(function)):
        raise ValueError("Selected test uses a panic expectation, hook change or hookless unwind")


def macro_binding(syntax, node, name, features, package):
    """Recognize the ordinary prelude and provable std/core imports in visible scopes."""
    from .ast_grep import attribute_name, children, rust_imports

    if not name or name[-1] not in test_syntax.RUST_ASSERTIONS:
        return False
    root = name[-2] if len(name) > 1 else ""
    # tq-mutant M-190 condition assumes=A-190 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_assertion_credit_depends_on_active_macro_binding replaces=2
    # | if root and root not in {"std", "core"}:
    # |     return True
    if root and root not in {"std", "core"}:
        return False
    if root and name not in {(root, name[-1]), ("::", root, name[-1])}:
        return False
    shadow = root or name[-1]
    start = syntax.absolute(node)
    for scope in node.ancestors():
        if scope.kind() not in {"source_file", "declaration_list", "block", "token_tree"}:
            continue
        for item in children(scope):
            attributes = attrs(item)
            if item_cfg(item, features) is False:
                continue
            kind = item.kind()
            if kind == "inner_attribute_item":
                if attribute_name(item) in {("no_implicit_prelude",), ("macro_use",), ("cfg_attr",)}:
                    return False
            if ("macro_use",) in attributes or ("cfg_attr",) in attributes and kind in {
                    "mod_item", "extern_crate_declaration", "macro_definition", "use_declaration"}:
                return False
            if kind == "macro_definition" and not root and item.field("name").text() == shadow:
                if syntax.absolute(item) < start or ("macro_export",) in attributes:
                    return False
            if kind in {"mod_item", "extern_crate_declaration"} and root:
                binding = item.field("alias") or item.field("name")
                if binding is not None and binding.text() == root:
                    return False
            if kind == "use_declaration":
                for source, local in rust_imports(item.field("argument")):
                    if local is None:
                        return False
                    if local == shadow:
                        if (not root and source in {("std", shadow), ("core", shadow)}
                                and item_cfg(item, features) is True):
                            if not macro_binding(syntax, item, source, features, package):
                                return False
                        else:
                            return False
            if (kind == "macro_invocation" and scope.kind() != "block"
                    and syntax.absolute(item) < start and item != node):
                return False
    if root:
        return all((dep.get("rename") or dep["name"]) != root for dep in package["dependencies"])
    return not any(
        token.kind() in {"macro_rules!", "use", "extern"}
        for scope in (node, *node.ancestors()) if scope.kind() == "token_tree"
        for token in scope.children())


def assertion_site(snapshot, artifact, package, path, row, column):
    root = Path(artifact["target"]["src_path"]).resolve()
    features = set(artifact["features"])
    found = module_chain(snapshot, root, path, features)
    if found is None:
        raise ValueError("Panic source does not belong to the selected Cargo test target")
    syntax, scopes = found
    index = source_index(syntax.source, row, column)
    name, node = macro_at(syntax, syntax.root, index)
    if (not macro_binding(syntax, node, name, features, package)
            or any(not macro_binding(parent, item, name, features, package) for parent, item in scopes)
            or name[-1].startswith("debug_") and not artifact["profile"]["debug_assertions"]):
        raise ValueError("Panic location has no verified standard Rust assertion invocation")
    test_only = (in_test_region(syntax, index, features)
                 or any(item_cfg(item, features, test=False) is False for _, item in scopes))
    if not test_only and "test" in artifact["target"]["kind"]:
        product_roots = (Path(target["src_path"]).resolve() for target in package["targets"]
                         if set(target["kind"]) & {"lib", "bin", "proc-macro"})
        test_only = not any(module_chain(snapshot, product, path, features, test=False)
                            for product in product_roots)
    if not test_only:
        raise ValueError("Panic location is outside test-only Rust code")

"""Resolve framework assertion owners from JVM source bindings and imports."""

from functools import lru_cache
from pathlib import Path

from .ast_grep import children, unwrap
from .ast_grep_jvm import LAMBDAS, body_of, call_of, child, name, node_key, source_roots
from .source import project_root


OWNERS = {
    "org.junit.Assert": "junit4", "junit.framework.Assert": "junit4",
    "junit.framework.TestCase": "junit4", "org.junit.jupiter.api.Assertions": "jupiter",
    "org.junit.jupiter.api": "jupiter", "kotlin.test": "kotlin",
    "org.hamcrest.MatcherAssert": "hamcrest", "org.hamcrest.Matchers": "hamcrest-matcher",
    "org.hamcrest.CoreMatchers": "hamcrest-matcher", "org.assertj.core.api.Assertions": "assertj",
    "org.assertj.core.api.AssertionsForClassTypes": "assertj",
    "org.assertj.core.api.AssertionsForInterfaceTypes": "assertj",
    "org.assertj.core.api.BDDAssertions": "assertj", "org.assertj.core.api.SoftAssertions": "soft-assertj",
    "org.assertj.core.api.AutoCloseableSoftAssertions": "soft-assertj",
    "org.assertj.core.api.BDDSoftAssertions": "soft-assertj",
    "org.assertj.core.api.AutoCloseableBDDSoftAssertions": "soft-assertj",
    "com.google.common.truth.Truth": "truth", "com.google.common.truth.Truth8": "truth",
    "com.google.common.truth.Expect": "truth", "com.google.common.truth.StandardSubjectBuilder": "truth",
    "org.skyscreamer.jsonassert.JSONAssert": "jsonassert",
    "org.mockito.Mockito": "mockito", "org.mockito.BDDMockito": "mockito",
    "org.mockito.InOrder": "mockito", "org.mockito.MockedStatic": "mockito",
    "io.mockk": "mockk",
    "io.mockk.bdd": "mockk",
    "assertk": "assertk", "assertk.assertions": "assertk",
    "reactor.test.StepVerifier": "stepverifier",
}
ASSERTION_OWNERS = {"junit4", "jupiter", "kotlin"}
COMMON_ASSERTIONS = {"assertTrue", "assertFalse", "assertEquals", "assertNotEquals", "assertSame",
                     "assertNotSame", "assertNull", "assertNotNull", "fail"}
JUNIT_METHODS = {
    "junit4": {"assertArrayEquals", "assertThat", "assertThrows"},
    "jupiter": {"assertArrayEquals", "assertIterableEquals", "assertLinesMatch", "assertInstanceOf",
                "assertThrows", "assertThrowsExactly", "assertDoesNotThrow", "assertTimeout",
                "assertTimeoutPreemptively", "assertAll"},
    "kotlin": {"assertFails", "assertFailsWith", "assertIs", "assertIsNot", "assertContains",
               "assertContentEquals", "assertNotContains"},
}
API_SOURCE_MARKERS = {
    "assertj": ("org/assertj/core/api/Assertions.java", "org/assertj/core/api/AbstractAssert.java"),
    "soft-assertj": ("org/assertj/core/api/SoftAssertions.java", "org/assertj/core/api/Assertions.java"),
    "jupiter": ("org/junit/jupiter/api/Assertions.java",),
    "junit4": ("org/junit/Assert.java", "junit/framework/Assert.java"),
    "truth": ("com/google/common/truth/Truth.java",),
}


def family(owner):
    if owner == "androidx.test.espresso" or owner.startswith("androidx.test.espresso."):
        return "espresso"
    if owner == "androidx.compose.ui.test" or owner.startswith("androidx.compose.ui.test."):
        return "compose-test"
    if owner == "assertk" or owner.startswith("assertk."):
        return "assertk"
    if owner.startswith(("io.kotest.matchers", "io.kotest.assertions")):
        return "kotest"
    if owner in OWNERS:
        return OWNERS[owner]
    if owner.startswith("org.assertj."):
        if owner.endswith(("SoftAssertions", "BDDSoftAssertions")):
            return "soft-assertj"
        if owner.startswith("org.assertj.core.internal.") or owner.endswith(
                ("Assertions", "BDDAssertions", "AssertionsForClassTypes", "AssertionsForInterfaceTypes")):
            return "assertj"
    if owner.startswith("com.google.common.truth.") and owner.endswith(("Truth", "Truth8")):
        return "truth"
    return "foreign"


@lru_cache(maxsize=64)
def _repo_defines_api(repo_root, owner):
    markers = API_SOURCE_MARKERS.get(owner)
    if not markers or repo_root is None:
        return False
    for root in source_roots(repo_root):
        main_java = root / "src" / "main" / "java"
        for marker in markers:
            try:
                if (main_java / marker).is_file():
                    return True
            except OSError:
                continue
    return False


def defines_assertion_api(file, owner):
    """Return True when the scanned repository's main source defines the given assertion API."""
    if owner not in API_SOURCE_MARKERS:
        return False
    if file.module is not None and _repo_defines_api(file.module, owner):
        return True
    repo_root = project_root(file.path, None, {".git"})
    return repo_root != file.module and _repo_defines_api(repo_root, owner)


def accepts(owner, method):
    if owner == "compose-test":
        return method.startswith("assert")
    if owner in ASSERTION_OWNERS:
        return method in COMMON_ASSERTIONS | JUNIT_METHODS[owner]
    if owner == "hamcrest":
        return method == "assertThat"
    if owner == "mockito":
        return method.startswith(("verify", "coVerify")) or method == "confirmVerified"
    if owner == "mockk":
        return (method.startswith(("verify", "coVerify"))
                or method in {"confirmVerified", "checkUnnecessaryStub", "checkUnnecessaryStubs",
                              "then", "coThen", "thenAll", "coThenAll", "thenOrder", "coThenOrder",
                              "thenSequence", "coThenSequence", "thenAny", "coThenAny"})
    if owner in {"assertj", "soft-assertj", "truth"}:
        return (method.startswith("assertThat")
                or method == "then"
                or method in {"assertAny", "assertWithMessage", "assert_", "assertSoftly", "assertAll", "fail"}
                or method.startswith(("thenExceptionOfType", "thenThrownBy", "thenCode", "thenNoException"))
                or (method.startswith("then") and method.endswith("Exception")))
    if owner == "stepverifier":
        return method in {"create", "withVirtualTime"} or method.startswith(("expect", "verify", "consume", "assert"))
    if owner == "jsonassert":
        return method in {"assertEquals", "assertNotEquals"}
    if owner == "kotest":
        return method.startswith(("assert", "should", "fail"))
    if owner == "assertk":
        return method.startswith(("assertThat", "assertFailure", "assertSuccess")) or method in {"assertAll", "fail"}
    return False


def imported_method(file, identifier):
    if (qualified := file.imports.get(identifier)) is not None:
        owner, _, method = qualified.rpartition(".")
        return family(owner), method
    possible = {family(owner) for owner in file.wildcard_imports if accepts(family(owner), identifier)}
    return (next(iter(possible)) if len(possible) == 1 else "", identifier)


def soft_callback(file, receiver):
    identifier = name(receiver)
    if not identifier:
        return False
    for callback in receiver.ancestors():
        if callback.kind() not in LAMBDAS:
            continue
        parameters = callback.field("parameters") or child(callback, "lambda_parameters")
        names = ([name(parameters)] if name(parameters) else
                 [name(part.field("name") or child(part, "simple_identifier") or part)
                  for part in children(parameters)] if parameters is not None else ["it"])
        if names != [identifier]:
            continue
        key = node_key(callback)
        for parent in callback.ancestors():
            if parent.kind() in LAMBDAS:
                break
            call = call_of(parent)
            if call is not None and any(node_key(arg) == key for arg in call.callbacks()):
                return signature(file, call) == ("soft-assertj", "assertSoftly")
    return False


def _is_local_soft_assertions(file, declared_type):
    local_type = file.types.get(declared_type)
    if local_type is None:
        return False
    text = local_type.text().split("{", 1)[0]
    return any(marker in text for marker in (
        "AbstractSoftAssertions", "SoftAssertionsProvider", "StandardSoftAssertionsProvider",
        "BDDSoftAssertions", "SoftAssertions"))


def _compose_provider(file, receiver, active=frozenset()):
    receiver = unwrap(receiver)
    if receiver is None or node_key(receiver) in active:
        return False
    active = active | {node_key(receiver)}
    if (identifier := name(receiver)):
        _, binding = file.visible_binding(receiver, identifier)
        if binding is not None:
            declared = file.declared_type(binding)
            if family(file.imports.get(declared, declared)) == "compose-test" and declared.rsplit(".", 1)[-1] in {
                    "ComposeTestRule", "ComposeContentTestRule", "AndroidComposeTestRule", "ComposeUiTest"}:
                return True
            return _compose_provider(file, file.initializer(binding), active)
    called = call_of(receiver)
    return (called is not None and file.resolve_name(called.method) in {
                "createComposeRule", "createAndroidComposeRule", "createEmptyComposeRule"}
            and (family(file.imports.get(called.method, "")) == "compose-test"
                 or "androidx.compose.ui.test.junit4" in file.wildcard_imports))


def _compose_receiver(file, receiver, active=frozenset()):
    receiver = unwrap(receiver)
    if receiver is None or node_key(receiver) in active:
        return False
    active = active | {node_key(receiver)}
    interactions = {"SemanticsNodeInteraction", "SemanticsNodeInteractionCollection"}
    wildcard = "androidx.compose.ui.test" in file.wildcard_imports
    if (identifier := name(receiver)):
        _, binding = file.visible_binding(receiver, identifier)
        if binding is not None:
            declared = file.declared_type(binding)
            qualified = file.imports.get(declared, declared)
            if (qualified.rsplit(".", 1)[-1] in interactions
                    and (family(qualified) == "compose-test" or wildcard and declared not in file.types)):
                return True
            return _compose_receiver(file, file.initializer(binding), active)
    if receiver.kind() == "indexing_expression":
        return _compose_receiver(file, next(iter(children(receiver)), None), active)
    called = call_of(receiver)
    if called is None:
        return False
    method = file.resolve_name(called.method)
    qualified = file.imports.get(called.method, called.method)
    if method in interactions and family(qualified) == "compose-test":
        return True
    if method == "onRoot" or method.startswith(("onNode", "onAllNodes")):
        return family(qualified) == "compose-test" or wildcard or _compose_provider(file, called.receiver)
    if method in {"onChild", "onChildren", "onFirst", "onLast", "onChildAt", "onParent", "onSiblings",
                  "filter", "filterToOne", "get", "performClick", "performTouchInput",
                  "performTextInput", "performTextReplacement", "performScrollTo",
                  "performScrollToNode", "performSemanticsAction"}:
        return _compose_receiver(file, called.receiver, active)
    if (local := file.helper(receiver, called)) is not None:
        origin, declaration = local
        expression = children(body_of(declaration))
        if len(expression) == 1:
            result = expression[0]
            if result.kind() in {"jump_expression", "return_statement"}:
                result = next(iter(children(result)), None)
            return _compose_receiver(origin, result, active)
    return False


def signature(file, call, *, resolve_receiver=True):
    receiver = unwrap(call.receiver)
    if receiver is None:
        return imported_method(file, call.method)
    method = file.resolve_name(call.method)
    if name(receiver) in file.types and file.visible_binding(receiver, name(receiver))[1] is None:
        return ("soft-assertj" if _is_local_soft_assertions(file, name(receiver)) else "foreign"), method
    if resolve_receiver and accepts("compose-test", method) and _compose_receiver(file, receiver):
        return "compose-test", method
    value = receiver
    seen = set()
    while name(value) and node_key(value) not in seen:
        seen.add(node_key(value))
        _, binding = file.visible_binding(value, name(value))
        initial = file.initializer(binding) if binding is not None else None
        if initial is None:
            break
        value = unwrap(initial)
    created = call_of(value)
    if not resolve_receiver and created is not None and created.method in file.types:
        return ("soft-assertj" if _is_local_soft_assertions(file, created.method) else "foreign"), method
    if (method.startswith(("assert", "check", "expect")) and (
            _compose_provider(file, receiver)
            or created is not None and created.method in {"fetchSemanticsNode", "fetchSemanticsNodes"}
            and (family(file.imports.get(created.method, "")) == "compose-test"
                 or "androidx.compose.ui.test" in file.wildcard_imports))):
        return "foreign", method
    constructed = (file.constructed_type(receiver)
                   if resolve_receiver and method.startswith(("assert", "check", "expect")) else None)
    if constructed is not None:
        origin, declared = constructed
        if _is_local_soft_assertions(origin, declared):
            return "soft-assertj", method
        if (family(origin.imports.get(declared, declared)) == "foreign"
                and (origin.type_named(declared) is not None
                     or created is not None and created.method[:1].isupper())):
            return "foreign", method
    static = receiver.text()
    root = static.split(".", 1)[0]
    if name(receiver) and file.visible_binding(receiver, root)[1] is not None:
        _, binding = file.visible_binding(receiver, root)
        declared_type = file.declared_type(binding)
        if declared_type:
            owner = family(file.imports.get(declared_type, declared_type))
            if owner in {"assertj", "soft-assertj", "truth", "mockito", "stepverifier", "espresso"}:
                return owner, call.method
            if declared_type in {"BDDSoftAssertions", "AutoCloseableBDDSoftAssertions", "SoftAssertions",
                                 "AutoCloseableSoftAssertions"} or _is_local_soft_assertions(file, declared_type):
                return "soft-assertj", call.method
            if declared_type in {"WithAssertions", "WithBDDAssertions", "BDDAssertions"}:
                return "assertj", call.method
            if declared_type in {"Expect", "StandardSubjectBuilder"}:
                return "truth", call.method
        value = file.initializer(binding)
        if value is not None:
            constructor = value.field("type") if value.kind() == "object_creation_expression" else None
            called = call_of(value)
            declared = constructor.text().split("<", 1)[0] if constructor is not None else called.method if called is not None else ""
            owner = family(file.imports.get(declared, declared))
            if owner == "soft-assertj" or declared in {"SoftAssertions", "AutoCloseableSoftAssertions",
                                                      "BDDSoftAssertions", "AutoCloseableBDDSoftAssertions"} or _is_local_soft_assertions(file, declared):
                return "soft-assertj", call.method
            if declared in {"WithAssertions", "WithBDDAssertions", "BDDAssertions"}:
                return "assertj", call.method
            if declared in {"Expect", "StandardSubjectBuilder"} or (
                    called is not None and called.method == "create" and name(called.receiver) == "Expect"):
                return "truth", call.method
            if declared == "inOrder" or owner == "mockito":
                return "mockito", call.method
        if declared_type == "var" and name(receiver) in {"order", "inOrder"} and call.method.startswith("verify"):
            return "mockito", call.method
        return ("soft-assertj" if soft_callback(file, receiver) else ""), call.method
    if call.method in file.imports:
        imported_owner, imported_name = imported_method(file, call.method)
        if imported_owner == "compose-test" and accepts(imported_owner, imported_name):
            return ("compose-test" if not resolve_receiver or _compose_receiver(file, receiver) else ""), imported_name
    if root in file.imports:
        qualified = file.imports[root] + static[len(root):]
        return family(qualified), call.method
    if static.startswith(("org.", "io.", "kotlin.", "com.", "junit.", "reactor.")):
        return family(static), call.method
    if soft_callback(file, receiver):
        return "soft-assertj", call.method
    if root in file.types or static == "this":
        return "foreign", call.method
    return {"Assert": "junit4", "Assertions": "jupiter", "MatcherAssert": "hamcrest",
            "SoftAssertions": "soft-assertj", "AutoCloseableSoftAssertions": "soft-assertj",
            "BDDSoftAssertions": "soft-assertj", "AutoCloseableBDDSoftAssertions": "soft-assertj",
            "BDDAssertions": "assertj", "Truth": "truth", "ProtoTruth": "truth",
            "Mockito": "mockito", "StepVerifier": "stepverifier"}.get(
                static, ""), call.method


def aggregate(file, call):
    owner, method = signature(file, call)
    if method == "assertAll" and owner in {"jupiter", ""}:
        return "executables"
    if method == "assertSoftly" and owner in {"soft-assertj", "kotest", ""}:
        return "soft"
    return ""


def soft_recorder(file, receiver):
    if soft_callback(file, receiver):
        return None
    return file.recorder(receiver)


def executable_callbacks(file, args):
    for arg in args:
        value = unwrap(arg)
        if value is None:
            continue
        if value.kind() in LAMBDAS:
            yield value
            continue
        initial = file.immutable_value(value)
        if initial is not None and node_key(initial) != node_key(value) and initial.kind() in LAMBDAS:
            yield initial
            continue
        call = call_of(value)
        if call is None:
            continue
        receiver = call.receiver.text() if call.receiver is not None else ""
        resolved = file.imports.get(receiver, receiver)
        if (resolved, call.method) in {
                ("java.util.List", "of"), ("java.util.Arrays", "asList"), ("java.util.stream.Stream", "of"),
                ("", "listOf"), ("", "arrayOf")}:
            yield from executable_callbacks(file, call.args)
        elif call.method == "map" and call.receiver is not None and len(call.callbacks()) == 1:
            from .ast_grep_jvm import body_of

            body = unwrap(body_of(call.callbacks()[0]))
            if body is not None and body.kind() == "block":
                steps = children(body)
                body = unwrap(next(iter(children(steps[0])), None)) if len(steps) == 1 and steps[0].kind() == "return_statement" else None
            if body is not None and body.kind() in LAMBDAS:
                yield body

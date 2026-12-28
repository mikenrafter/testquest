"""JVM history and single-test Gradle replay through the shipped CLI."""
import json
from pathlib import Path
import sys

from test_tq import FIXTURES, ROOT, TqCase

sys.path.insert(0, str(ROOT))


class JvmQualityTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.write("README", "fixture")
        self.commit("Base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def fixture(self, name):
        return self.copy(FIXTURES / "jvm_quality" / name)

    def assert_kotest_inconclusive(self, result, filename):
        self.assertEqual(len(result["findings"]), 1)
        row = result["findings"][0]
        self.assertEqual(row["rule"], "parse-error")
        self.assertIn(f"Kotest specification styles are not supported yet: {filename}", row["message"])

    def test_framework_history_rules_and_comment_ownership(self):
        # why: each JVM framework must get birth rules and own notes above its registration.
        # catches: silently skipping Kotlin or assigning the preceding test's notes
        for name in ("JUnit4.kt", "JUnit5.kt", "KotlinTest.kts", "Kotest.kt", "JavaTest.java"):
            self.fixture(name)
        self.commit("Tests\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        quality = [r for r in result["findings"] if r["rule"] in {"missing-why", "missing-catches"}]
        self.assertEqual(sorted((Path(r["path"]).name, r["rule"]) for r in quality),
                         sorted((name, rule) for name in ("JUnit4.kt", "JUnit5.kt", "KotlinTest.kts", "JavaTest.java")
                                for rule in ("missing-why", "missing-catches")))
        self.assertEqual(result.get("skipped", []), [])

    def test_compose_semantics_assertions_count_as_checks(self):
        # why: Compose semantics assertions fail on UI contract violations.
        # catches: reporting no-assert for imported extensions or semantics member checks
        cases = (
            ("import androidx.compose.ui.test.assertContentDescriptionEquals\n",
             'compose.onNodeWithTag("x").assertContentDescriptionEquals("description")'),
            ("import androidx.compose.ui.test.assertContentDescriptionEquals\n",
             'val ring = compose.onNodeWithTag("x"); ring.assertContentDescriptionEquals("description")'),
            ("import androidx.compose.ui.test.*\n",
             'val ring = compose.onNodeWithTag("x"); ring.assert(hasText("label"))'),
            ("import androidx.compose.ui.test.assertIsDisplayed\n",
             'compose.onNodeWithTag("x").assertIsDisplayed()'),
            ("import androidx.compose.ui.test.assertTextEquals\n",
             'compose.onNodeWithTag("x").assertTextEquals("label")'),
            ("import androidx.compose.ui.test.assertCountEquals\n",
             'compose.onAllNodesWithTag("x").assertCountEquals(2)'),
            ("import androidx.compose.ui.test.*\n",
             'compose.onNodeWithTag("x").assert(hasText("label"))'),
            ("import androidx.compose.ui.test.assertTextEquals as textMatches\n",
             'compose.onNodeWithTag("x").textMatches("label")'),
            ("import androidx.compose.ui.test.SemanticsNodeInteraction\n",
             'node.assert(hasText("label"))'),
            ("import androidx.compose.ui.test.SemanticsNodeInteractionCollection\n",
             'nodes.assertCountEquals(2)'),
        )
        for imports, assertion in cases:
            with self.subTest(assertion=assertion):
                self.write("ComposeTest.kt", 'import org.junit.Test\n' + imports +
                           'import androidx.compose.ui.test.onNodeWithTag\n'
                           'import androidx.compose.ui.test.onAllNodesWithTag\nclass ComposeTest {\n'
                           'lateinit var node: SemanticsNodeInteraction\n'
                           'lateinit var nodes: SemanticsNodeInteractionCollection\n'
                           '@Test fun renders() { ' + assertion + ' }\n}\n')
                result = json.loads(self.tq("lint", "ComposeTest.kt", "--json", code=(0,)))
                self.assertEqual(result["findings"], [])

    def test_compose_imports_do_not_certify_foreign_assertion_methods(self):
        # why: a UI framework import cannot certify arbitrary lookalike methods.
        # catches: counting every assert-prefixed call when Compose happens to be imported
        self.write("Foreign.kt", 'import org.junit.Test\nimport androidx.compose.ui.test.*\n'
                   'class Product { fun assertInvented() { } }\n'
                   'class Foreign {\n@Test fun renders() { val product = Product(); product.assertInvented() }\n}\n')
        result = json.loads(self.tq("lint", "Foreign.kt", "--json", code=(1,)))
        self.assertTrue(any(row["rule"] == "no-assert" for row in result["findings"]))

    def test_named_compose_import_does_not_certify_bound_foreign_receiver(self):
        # why: a bound receiver's actual type takes precedence over an imported extension.
        # catches: accepting a product method just because a Compose method shares its name
        for binding in ("val badge = Badge()", "val badge: Badge = makeBadge()"):
            with self.subTest(binding=binding):
                self.write("Foreign.kt", "import org.junit.Test\n"
                    "import androidx.compose.ui.test.assertIsDisplayed\n"
                    "class Badge { fun assertIsDisplayed() { } }\n"
                    "class Foreign { @Test fun renders() { " + binding +
                    "; badge.assertIsDisplayed() } }\n")
                result = json.loads(self.tq("lint", "Foreign.kt", "--json", code=(1,)))
                self.assertEqual([row["rule"] for row in result["findings"]], ["no-assert"])

    def test_compose_actions_are_not_assertions_on_any_receiver(self):
        # why: performing an action does not verify the UI's response.
        # catches: accepting performClick as a Compose assertion through any receiver form
        from tq_rules.ast_grep_jvm import File, call_of, parse_syntax
        from tq_rules.ast_grep_jvm_signatures import accepts, signature
        from tq_rules.ast_grep import query
        cases = ("compose.onNodeWithTag(\"x\").performClick()",
                 "val node = onNodeWithTag(\"x\"); node.performClick()",
                 "val node: SemanticsNodeInteraction = makeNode(); node.performClick()")
        for action in cases:
            with self.subTest(action=action):
                source = ("import org.junit.Test\nimport androidx.compose.ui.test.*\n"
                          "import androidx.compose.ui.test.SemanticsNodeInteraction\n"
                          "import androidx.compose.ui.test.onNodeWithTag\n"
                          "import androidx.compose.ui.test.performClick\n"
                          "class Actions { @Test fun clicks() { " + action + " } }\n")
                self.write("Actions.kt", source)
                result = json.loads(self.tq("lint", "Actions.kt", "--json", code=(1,)))
                self.assertEqual([row["rule"] for row in result["findings"]], ["no-assert"])
                file = File(parse_syntax(source, "kotlin"), self.repo / "Actions.kt", self.repo)
                call = next(call for node in query(file.syntax.root, "call_expression")
                            if (call := call_of(node)) is not None and call.method == "performClick")
                self.assertFalse(accepts(*signature(file, call)))

    def test_compose_noninteraction_factory_does_not_certify_assertions(self):
        # why: only node-query factories create supported Compose assertion receivers.
        # catches: treating every Compose helper result as a semantics interaction
        self.write("Factory.kt", "import org.junit.Test\n"
                   "import androidx.compose.ui.test.fetchSemanticsNode\n"
                   "class Factory { @Test fun checks() { "
                   "val node = fetchSemanticsNode(); node.assertIsDisplayed() } }\n")
        result = json.loads(self.tq("lint", "Factory.kt", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["no-assert"])

    def test_named_compose_action_import_has_no_assertion_signature(self):
        # why: importing a Compose action does not give it an assertion signature.
        # catches: removing method acceptance from named Compose import resolution
        from tq_rules.ast_grep_jvm import File, call_of, parse_syntax
        from tq_rules.ast_grep_jvm_signatures import signature
        from tq_rules.ast_grep import query
        source = ("import androidx.compose.ui.test.performClick\n"
                  "import androidx.compose.ui.test.onNodeWithTag\n"
                  "fun action() { compose.onNodeWithTag(\"x\").performClick() }\n")
        file = File(parse_syntax(source, "kotlin"), self.repo / "Actions.kt", self.repo)
        call = next(call for node in query(file.syntax.root, "call_expression")
                    if (call := call_of(node)) is not None and call.method == "performClick")
        self.assertNotEqual(signature(file, call)[0], "compose-test")

    def test_repeated_dynamic_titles_gate_as_one_unsupported_file(self):
        # why: two registrations with the same title expression are still two tests.
        # catches: leaving the dynamic-title ordinal fixed and overwriting one inventory entry
        self.write("Dynamic.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   "class Dynamic : FunSpec({\n"
                   'test("$value") { }\ntest("$value") { }\n})\n')
        self.commit("Generated tests\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assert_kotest_inconclusive(result, "Dynamic.kt")

    def test_mapped_specification_tests_gate_as_one_unsupported_file(self):
        # why: a supported test remains visible inside a collection callback.
        # catches: limiting inventory container walking to forEach
        self.write("Nested.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   "class Nested : FunSpec({ listOf(1).map { value ->\n"
                   'test("first") { }\ntest("second") { }\n} })\n')
        self.commit("Mapped tests\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assert_kotest_inconclusive(result, "Nested.kt")

    def test_withdata_in_unknown_spec_is_inconclusive(self):
        # why: unknown data registrations require a verdict even without a known import.
        # catches: omitting withData from unresolved specification coverage
        self.write("Unknown.kt", 'class Unknown : Base({ withData(1, 2) { value -> } })\n')
        result = json.loads(self.tq("lint", "Unknown.kt", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_custom_registration_with_a_title_is_inconclusive(self):
        # why: custom specification methods keep their declaration semantics.
        # catches: requiring a known registration spelling for a titled callback
        self.write("Custom.kt", "import io.kotest.core.spec.style.ProbeSpec\n"
                   'class Custom : ProbeSpec({ probe("value") { } })\n')
        result = json.loads(self.tq("lint", "Custom.kt", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_string_registration_expressions_cannot_disappear(self):
        # why: a constant or concatenated title still registers a test.
        # catches: recognising only string literals in string-style specifications
        for style in ("StringSpec", "FreeSpec", "WordSpec"):
            for title in ("TITLE", '("prefix " + Subject.TAG)'):
                with self.subTest(style=style, title=title):
                    body = title + " { }"
                    if style == "WordSpec":
                        body = '"subject" should { ' + body + " }"
                    self.write("Dynamic.kt", f"import io.kotest.core.spec.style.{style}\n"
                        'private const val TITLE = "value"\n'
                        f"class Dynamic : {style}({{ {body} }})\n")
                    result = json.loads(self.tq("lint", "Dynamic.kt", "--json", code=(1,)))
                    self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_spec_lifecycle_files_are_named_unsupported(self):
        # why: lifecycle hooks prepare specifications without adding tests.
        # catches: confusing afterSpec with a specification factory
        self.write("Base.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   "abstract class Base : FunSpec() { init { "
                   "beforeTest { reset() }; afterSpec { close() } } }\n")
        result = json.loads(self.tq("lint", "Base.kt", "--json", code=(1,)))
        self.assert_kotest_inconclusive(result, "Base.kt")

    def test_compose_constructor_receiver_is_not_a_node_interaction(self):
        # why: constructing a product object cannot give it Compose assertion semantics.
        # catches: certifying an imported assertion on a known foreign constructor result
        for imports in ("import androidx.compose.ui.test.assertIsDisplayed\n",
                        "import androidx.compose.ui.test.*\n"):
            with self.subTest(imports=imports):
                self.write("Foreign.kt", "import org.junit.Test\n" + imports +
                    "class Badge { fun assertIsDisplayed() { } }\n"
                    "class Foreign { @Test fun renders() { Badge().assertIsDisplayed() } }\n")
                result = json.loads(self.tq("lint", "Foreign.kt", "--json", code=(1,)))
                self.assertEqual([row["rule"] for row in result["findings"]], ["no-assert"])

    def test_compose_wildcard_import_resolves_local_node_interaction(self):
        # why: a local node query has the same type with either import style.
        # catches: requiring a named query import to recognise the local receiver
        self.write("Node.kt", "import org.junit.Test\nimport androidx.compose.ui.test.*\n"
                   "class Node { @Test fun renders() { "
                   'val node = rule.onNodeWithTag("value"); node.assertIsDisplayed() } }\n')
        result = json.loads(self.tq("lint", "Node.kt", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_unreadable_production_main_source_is_advisory(self):
        # why: unsupported production syntax does not invalidate unrelated test verdicts.
        # catches: turning an unreadable main source without test imports into a gating error
        path = "app/src/main/kotlin/Product.kt"
        self.write(path, "fun broken( {\n}\n")
        self.commit("Production source")
        for arguments in ((path,), ("--since", self.base)):
            with self.subTest(arguments=arguments):
                result = json.loads(self.tq("lint", *arguments, "--json", code=(0,)))
                self.assertEqual([(row["rule"], row["level"]) for row in result["findings"]],
                                 [("parse-error", "advisory")])
                self.assertIn("production code", result["findings"][0]["message"])

    def test_titled_helper_callbacks_are_not_custom_specifications(self):
        # why: a message or separator argument does not turn a helper into a registration.
        # catches: treating every string argument followed by a callback as a test title
        self.write("Helpers.kt", "import org.junit.Test\n"
                   'fun data(values: List<Int>) = values.joinToString(",") { it.toString() }\n'
                   'fun install() { awaitUntil("ready") { ready() } }\n')
        result = json.loads(self.tq("lint", "Helpers.kt", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_custom_registration_callback_on_a_typed_spec_is_inconclusive(self):
        # why: callback registrations declare tests without a concrete caller or a known DSL name.
        # catches: dropping custom registrations because the receiver style is unfamiliar
        self.write("Custom.kt", "import io.kotest.core.spec.style.ProbeSpec\n"
                   'fun install(spec: ProbeSpec) { spec.probe("value") { } }\n')
        result = json.loads(self.tq("lint", "Custom.kt", "--json", code=(1,)))
        self.assert_kotest_inconclusive(result, "Custom.kt")

    def test_compose_provider_member_query_is_a_node_interaction(self):
        # why: onNode is a provider member and does not need its own extension import.
        # catches: dropping checks on local interactions created through a known Compose rule
        self.write("Node.kt", "import org.junit.Test\n"
                   "import androidx.compose.ui.test.junit4.createAndroidComposeRule\n"
                   "import androidx.compose.ui.test.assertIsDisplayed\n"
                   "class Node { val rule = createAndroidComposeRule<Activity>(); "
                   "@Test fun renders() { val node = rule.onNode(matcher()); node.assertIsDisplayed() } }\n")
        result = json.loads(self.tq("lint", "Node.kt", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_compose_indexed_collection_remains_a_node_interaction(self):
        # why: indexing a node collection selects a node interaction.
        # catches: losing the receiver type between a collection query and its assertion
        self.write("Node.kt", "import org.junit.Test\nimport androidx.compose.ui.test.*\n"
                   'class Node { @Test fun renders() { rule.onAllNodesWithTag("row")[0].assertIsDisplayed() } }\n')
        result = json.loads(self.tq("lint", "Node.kt", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_espresso_view_checks_are_test_assertions(self):
        # why: Espresso's ViewInteraction is a test receiver with a failing check API.
        # catches: rejecting a known test API as an arbitrary product check method
        self.write("ViewTest.java", "import org.junit.Test;\n"
                   "import androidx.test.espresso.Espresso;\n"
                   "import androidx.test.espresso.assertion.ViewAssertions;\n"
                   "class ViewTest { @Test public void shows() { "
                   "Espresso.onView(matcher()).check(ViewAssertions.matches(matcher())); } }\n")
        result = json.loads(self.tq("lint", "ViewTest.java", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_kotlin_soft_keyword_calls_receive_real_history_verdicts(self):
        # why: open is a valid callable name and must not hide a real test.
        # catches: the older Kotlin grammar treating a soft keyword call as unreadable
        self.write("Keyword.kt", "import org.junit.Test\nimport org.junit.Assert.assertEquals\n"
                   "class Keyword { @Test fun value() { open(); assertEquals(37, actual()) }\n"
                   "private fun open() {}\n"
                   'private fun actual(): Int = System.getProperty("value", "37").toInt()\n}\n')
        self.commit("Keyword call\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        rules = {row["rule"] for row in result["findings"]}
        self.assertFalse("parse-error" in rules)
        self.assertTrue({"missing-why", "missing-catches"} <= rules)

    def test_jvm_launch_budget_and_legacy_edits(self):
        # why: a changed old JVM test is not a birth, while the thirteenth red birth needs a reason.
        # catches: charging legacy edits or skipping the JVM launch budget
        prefix = "import org.junit.Test\nimport org.junit.Assert.assertEquals\nclass Budget {\n"
        old = "@Test fun old() { assertEquals(37, actual()) }\n"
        self.write("Budget.kt", prefix + old + "}\n")
        self.commit("Old tests")
        self.base = self.git("rev-parse", "HEAD").strip()
        tests = "".join("// why: pins output\n// catches: wrong constant\n@Test fun t%02d() { assertEquals(37, actual()) }\n" % n for n in range(13))
        self.write("Budget.kt", prefix + old.replace("37", "41") + tests + "}\n")
        self.commit("New tests\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual([r["rule"] for r in result["findings"] if r["rule"] in
                          {"missing-why", "missing-catches", "launch-budget"}], ["launch-budget"])

    def test_unparseable_kotlin_never_passes(self):
        # why: unsupported syntax must retain a visible gating diagnostic.
        # catches: passing an empty JVM inventory after syntax recovery
        self.write("Broken.kt", "import org.junit.Test\nclass Broken { @Test fun bad( { }\n")
        self.fixture("Unparsed.kt")
        self.commit("Broken and unsupported tests\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual([(Path(r["path"]).name, r["rule"]) for r in result["findings"]],
                         [("Broken.kt", "parse-error"), ("Unparsed.kt", "parse-error")])

    def test_mixed_ledger_keeps_python_findings_with_unreadable_kotlin(self):
        # why: a JVM grammar gap must not discard another language's evidence.
        # catches: aborting record or lint before persisting Python tests
        self.write("test_a.py", "def test_a():\n    assert True\n")
        self.write("Product.kt", "val e = failure<Exception> { open(] }\n")
        self.commit("Mixed tests\n\nTest-Phase: red")
        local, shared = self.scratch / "local.jsonl", self.scratch / "shared.jsonl"
        args = ("--ledger", local, "--global-ledger", shared)
        output = self.tq("log", "record", "--since", self.base, *args, code=(3,))
        self.assertIn("inconclusive", output)
        events = [json.loads(line) for line in local.read_text().splitlines()]
        self.assertTrue(any(e["event"] == "born" and e["test"] == "test_a.py::test_a" for e in events))
        result = json.loads(self.tq("log", "lint", "--since", self.base, "--json", *args, code=(1,)))
        self.assertTrue(any(r["rule"] == "const-truth" and r["path"].endswith("test_a.py")
                            for r in result["findings"]))
        self.assertTrue(any(r["rule"] == "parse-error" for r in result["findings"]))
        events = [json.loads(line) for line in local.read_text().splitlines()]
        self.assertTrue(any(e["event"] == "lint" and e["test"] == "test_a.py::test_a" for e in events))

    def test_ledger_rename_from_unreadable_has_no_false_births(self):
        # why: repair and rename do not prove when a JVM test was born.
        # catches: recording births when only the old rename path was unreadable
        source = ('import org.junit.Test\nimport org.junit.Assert.assertEquals\nclass History {\n'
                  + "".join(f'@Test fun old{index}() {{ assertEquals(37, actual()) }}\n'
                            for index in range(12))
                  + 'fun helper() { open(] }\n}\n')
        self.write("Old.kt", source)
        self.commit("Old tests")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("mv", "Old.kt", "New.kt")
        self.write("New.kt", source.replace("open(]", "openFile()"))
        self.commit("Repair and rename")
        local = self.scratch / "ledger.jsonl"
        self.tq("log", "record", "--since", self.base, "--ledger", local,
                "--global-ledger", self.scratch / "shared.jsonl", code=(3,))
        events = [json.loads(line) for line in local.read_text().splitlines()]
        self.assertEqual([row for row in events if row["event"] in {"born", "died"}], [])

    def assert_unreadable_ledger_transition(self, *, rename=False, repair=False):
        source = ('import org.junit.Test\nimport org.junit.Assert.assertEquals\nclass History {\n'
                  + "".join(f'@Test fun old{index}() {{ assertEquals(37, actual()) }}\n'
                            for index in range(12))
                  + 'fun helper() { OPEN_CALL() }\n}\n')
        self.write("Old.kt", source.replace("OPEN_CALL()", "open(]" if repair else "openFile()"))
        self.commit("Old tests")
        self.base = self.git("rev-parse", "HEAD").strip()
        path = "New.kt" if rename else "Old.kt"
        if rename:
            self.git("mv", "Old.kt", path)
        self.write(path, source.replace("OPEN_CALL()", "openFile()" if repair else "open(]"))
        self.commit("Changed helper")
        local = self.scratch / "ledger.jsonl"
        self.tq("log", "record", "--since", self.base, "--ledger", local,
                "--global-ledger", self.scratch / "shared.jsonl", code=(3,))
        events = [json.loads(line) for line in local.read_text().splitlines()]
        self.assertEqual([row for row in events if row["event"] in {"born", "died"}], [])

    def test_ledger_excludes_unreadable_previous_tests(self):
        # why: a parser gap in the new file is not evidence of test deletion.
        # catches: dropping the unreadable exclusion from the previous inventory
        self.assert_unreadable_ledger_transition()

    def test_ledger_excludes_unreadable_current_tests(self):
        # why: repairing an old file does not prove its tests were just created.
        # catches: dropping the unreadable exclusion from the current inventory
        self.assert_unreadable_ledger_transition(repair=True)

    def test_ledger_propagates_unreadable_destination_to_rename_source(self):
        # why: an unreadable destination makes its readable rename source uncertain.
        # catches: forgetting rename propagation before ledger comparison
        self.assert_unreadable_ledger_transition(rename=True)

    def test_readable_rename_requires_notes_for_rewritten_python_test(self):
        # why: a rewritten test born during a rename still owns its note requirements.
        # catches: copying an unrelated legacy exemption across a readable rename
        self.assert_readable_rename_notes("test_old.py", "test_new.py",
                                        "def test_x():\n    assert actual() == {value}\n")

    def test_readable_rename_requires_notes_for_rewritten_kotlin_test(self):
        # why: Kotlin readable histories have the same birth rules as Python.
        # catches: exempting a rewritten JVM test merely because its file was renamed
        self.assert_readable_rename_notes("Old.kt", "New.kt",
            "import org.junit.Test\nimport org.junit.Assert.assertEquals\n"
            "class Sample {{ @Test fun x() {{ assertEquals({value}, actual()) }} }}\n")

    def assert_readable_rename_notes(self, old, new, source):
        marker = "#" if old.endswith(".py") else "//"
        source += "".join(f"{marker} shared context {index}\n" for index in range(20))
        self.write(old, source.format(value=37))
        self.commit("Existing test")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write(old, source.format(value=41))
        self.commit("Edit existing test")
        self.git("mv", old, new)
        self.write(new, source.format(value=43))
        self.commit("Rewrite renamed test\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual(sorted(row["rule"] for row in result["findings"]),
                         ["missing-catches", "missing-why"])

    def test_quality_history_propagates_unreadable_rename_source(self):
        # why: a renamed repair must retain the unavailable birth evidence.
        # catches: forgetting the unreadable source path when marking the new path
        source = ('import org.junit.Test\nimport org.junit.Assert.assertEquals\nclass History {\n'
                  + "".join('// why: pins output\n'
                            f'@Test fun old{index}() {{ assertEquals(37, actual()) }}\n'
                            for index in range(12))
                  + 'fun helper() { open(] }\n}\n')
        self.write("Old.kt", source)
        self.commit("Unreadable tests\n\nTest-Phase: red")
        self.git("mv", "Old.kt", "New.kt")
        self.write("New.kt", source.replace("open(]", "openFile()"))
        self.commit("Readable tests\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(3,)))
        self.assertEqual(result["findings"], [])
        self.assertEqual({row["rule"] for row in result["skipped"] if row["path"].endswith("New.kt")},
                         {"missing-why", "missing-catches", "launch-budget"})

    def test_unknown_spec_without_import_still_gates(self):
        # why: inheritance may register tests without importing a known framework.
        # catches: removing the unresolved-spec guard while import detection still works
        self.write("Unknown.kt", 'class Unknown : Base({ test("x") { } })\n')
        self.commit("Unknown specification\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_unknown_imported_spec_still_gates(self):
        # why: custom Kotest styles can use names outside the known style table.
        # catches: removing the Kotest spec import guard while known names still gate
        self.write("Unknown.kt", 'import io.kotest.core.spec.style.CustomSpec\n'
                   'class Unknown : CustomSpec({ customCase("x") { } })\n')
        self.commit("Custom specification\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_custom_spec_import_is_checked_next_to_junit(self):
        # why: custom test styles remain uncertain beside a fully inventoried class.
        # catches: applying the custom-framework guard only when the whole file has no tests
        self.write("Unknown.kt", 'import io.kotest.core.spec.style.CustomSpec\n'
                   'import org.junit.Test\nimport org.junit.Assert.assertEquals\n'
                   'class Known { @Test fun value() { assertEquals(37, actual()) } }\n'
                   'class Unknown : CustomSpec({ customCase("x") { } })\n')
        self.commit("Mixed frameworks\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_log_lint_retains_uncertain_history_rows(self):
        # why: ledger lint must preserve a partial verdict's missing history evidence.
        # catches: dropping skipped rows and turning an inconclusive ledger run into a pass
        source = ('import org.junit.Test\nimport org.junit.Assert.assertEquals\n'
                  'class History {\n// why: pins output\n'
                  '@Test fun old() { assertEquals(37, actual()) }\nfun helper() { open(] }\n}\n')
        self.write("History.kt", source)
        self.commit("Unreadable tests\n\nTest-Phase: red")
        self.write("History.kt", source.replace("open(]", "openFile()"))
        self.commit("Readable tests")
        result = json.loads(self.tq("log", "lint", "--since", self.base, "--json",
                                   "--ledger", self.scratch / "ledger.jsonl",
                                   "--global-ledger", self.scratch / "shared.jsonl", code=(3,)))
        self.assertEqual(result["findings"], [])
        self.assertEqual({row["rule"] for row in result["skipped"]},
                         {"missing-why", "missing-catches", "launch-budget"})

    def test_dynamic_kotest_titles_are_explicitly_unsupported(self):
        # why: generated names still declare tests whose empty bodies must be judged.
        # catches: silently dropping interpolated or constant Kotest titles
        for title in ('"x $v"', "TITLE"):
            with self.subTest(title=title):
                self.write("Dynamic.kt", 'import io.kotest.core.spec.style.FunSpec\n'
                           'class Dynamic : FunSpec({\nlistOf(1, 2).forEach { v -> test(' + title + ') { } }\n})\n')
                self.commit("Dynamic tests\n\nTest-Phase: red")
                result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
                self.assert_kotest_inconclusive(result, "Dynamic.kt")

    def test_main_dynamic_body_edit_keeps_its_history_identity(self):
        # why: editing a generated test body changes a test instead of creating one.
        # catches: trailing callbacks leaking into dynamic titles and causing false births
        prefix = ("import io.kotest.core.spec.style.FunSpec\n"
                  "import io.kotest.matchers.shouldBe\nclass Dynamic : FunSpec({\n")
        body = 'listOf(1).forEach { v -> test("$v") { f(v) shouldBe 37 } }\n'
        self.write("src/main/kotlin/Dynamic.kt", prefix + body + "})\n")
        self.commit("Old generated test")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("src/main/kotlin/Dynamic.kt", prefix + body.replace("37", "41") + "})\n")
        self.commit("Edit generated check\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(0,)))
        self.assertEqual(result["findings"], [])
        ledger = self.scratch / "ledger.jsonl"
        self.tq("log", "record", "--since", self.base, "--ledger", ledger,
                "--global-ledger", self.scratch / "shared.jsonl", code=(0,))
        events = [json.loads(row) for row in ledger.read_text().splitlines()]
        self.assertEqual([row["event"] for row in events
                          if row["event"] in {"born", "died", "changed"}], ["changed"])

    def test_main_same_dynamic_title_matches_existing_body_before_ordinal(self):
        # why: inserting an identical title above an old body must keep the new test new.
        # catches: ordinal matching transferring a legacy exemption to the inserted test
        prefix = ("import io.kotest.core.spec.style.FunSpec\n"
                  "import io.kotest.matchers.shouldBe\nclass Dynamic : FunSpec({\n")
        old = 'listOf(1).forEach { v -> test("$v") { f(v) shouldBe 37 } }\n'
        added = old.replace("37", "41")
        self.write("src/main/kotlin/Dynamic.kt", prefix + old + "})\n")
        self.commit("Old generated test")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("src/main/kotlin/Dynamic.kt", prefix + added + old + "})\n")
        self.commit("Insert generated test\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual(sorted(row["rule"] for row in result["findings"]),
                         ["missing-catches", "missing-why"])
        self.assertTrue(all(row["line"] == 4 for row in result["findings"]))
        ledger = self.scratch / "ledger.jsonl"
        self.tq("log", "record", "--since", self.base, "--ledger", ledger,
                "--global-ledger", self.scratch / "shared.jsonl", code=(0,))
        events = [json.loads(row) for row in ledger.read_text().splitlines()]
        born = [row for row in events if row["event"] == "born"]
        self.assertEqual(len(born), 1)
        self.assertIn("#1>", str(born[0]))

    def test_inserting_a_generated_test_remains_inconclusive(self):
        # why: source line movement must not transfer an old test's identity.
        # catches: a new generated title inheriting its predecessor's notes exemption
        prefix = ('import io.kotest.core.spec.style.FunSpec\n'
                  'import io.kotest.matchers.shouldBe\nclass Dynamic : FunSpec({\n')
        old = 'listOf(1).forEach { v -> test("old $v") { f(v) shouldBe 37 } }\n'
        self.write("Dynamic.kt", prefix + old + '})\n')
        self.commit("Old test")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("Dynamic.kt", prefix + old.replace("old $v", "new $v") + old + '})\n')
        self.commit("New test\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assert_kotest_inconclusive(result, "Dynamic.kt")

    def test_kotest_nested_registrations_cannot_silently_pass(self):
        # why: every registration must be inventoried or explicitly inconclusive.
        # catches: a recognised sibling hiding nested tests or data registrations
        containers = {
            "repeat": 'repeat(2) { test("x $it") { } }',
            "map": 'listOf(1).map { test("x $it") { } }',
            "onEach": 'listOf(1).onEach { test("x $it") { } }',
            "run": 'run { test("nested") { } }',
            "with": 'with(1) { test("nested") { } }',
            "local": 'fun register() { test("nested") { } }; register()',
            "local_config": 'fun register() { test("nested").config { } }; register()',
            "withData": 'withData(1, 2) { v -> }',
        }
        for name, nested in containers.items():
            with self.subTest(container=name):
                self.write("Nested.kt", 'import io.kotest.core.spec.style.FunSpec\n'
                           'import io.kotest.matchers.shouldBe\nclass Nested : FunSpec({\n'
                           '// why: pins output\n// catches: wrong value\n'
                           'test("ok") { actual() shouldBe 37 }\n' + nested + '\n})\n')
                self.commit("Nested tests\n\nTest-Phase: red")
                result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
                self.assertTrue(any(row["rule"] in {"no-assert", "parse-error"}
                                    for row in result["findings"]))

    def test_same_line_registrations_have_independent_inventory(self):
        # why: an inventoried body's line cannot cover a neighbouring registration.
        # catches: hiding data-driven tests behind a sibling on the same line
        self.write("Inline.kt", 'import io.kotest.core.spec.style.FunSpec\n'
                   'import io.kotest.matchers.shouldBe\n'
                   'class Inline : FunSpec({ test("ok") { actual() shouldBe 37 }; withData(1, 2) { v -> } })\n')
        result = json.loads(self.tq("lint", "Inline.kt", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_uninventoried_dynamic_string_registration_is_inconclusive(self):
        # why: interpolated StringSpec-style calls remain registrations without a static title.
        # catches: dropping dynamic string registrations beside a supported sibling
        sources = (
            'import io.kotest.core.spec.style.StringSpec\n'
            'import io.kotest.matchers.shouldBe\nclass Dynamic : StringSpec({\n'
            '"ok" { actual() shouldBe 37 }\n"x $value" { }\n})\n',
            'class Dynamic : Base({ "x $value" { } })\n',
        )
        for source in sources:
            with self.subTest(source=source):
                self.write("Dynamic.kt", source)
                result = json.loads(self.tq("lint", "Dynamic.kt", "--json", code=(1,)))
                self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_same_line_classes_have_independent_framework_checks(self):
        # why: a supported method cannot cover another class's annotation.
        # catches: accepting a foreign test whose declaration shares a supported body's line
        self.write("Inline.kt", 'import org.junit.Assert.assertEquals\n'
                   'class Known { @org.junit.Test fun ok() { assertEquals(37, actual()) } }; '
                   'class Unknown { @org.testng.annotations.Test fun bad() { } }\n')
        result = json.loads(self.tq("lint", "Inline.kt", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_unrecognised_jvm_frameworks_are_inconclusive(self):
        # why: missing framework support must remain visible instead of certifying zero tests.
        # catches: silently ignoring TestNG and inherited Kotest specifications
        sources = {
            "Ng.java": "import org.testng.annotations.Test;\nclass Ng { @Test public void value() {} }\n",
            "Abstract.java": "import org.junit.Test;\nabstract class Abstract { @Test abstract void value(); }\n",
            "Inherited.kt": 'import io.kotest.core.spec.style.FunSpec\nopen class Base(body: Base.() -> Unit) : FunSpec(body)\nclass Inherited : Base({ test("x") { } })\n',
        }
        for path, source in sources.items():
            with self.subTest(path=path):
                self.write(path, source)
                self.commit("Framework tests\n\nTest-Phase: red")
                result = json.loads(self.tq("lint", "--since", self.base, path, "--json", code=(1,)))
                self.assertTrue(any("inconclusive" in r["message"] for r in result["findings"]))

    def test_unrecognised_frameworks_are_checked_per_class(self):
        # why: recognised siblings cannot certify unsupported test declarations.
        # catches: unknown styles, string registrations, and qualified TestNG annotations
        known = ('import org.junit.Test\nimport org.junit.Assert.assertEquals\n'
                 'class Known {\n// why: output\n// catches: wrong output\n'
                 '@Test fun ok() { assertEquals(37, actual()) }\n}\n')
        cases = {
            "behavior": 'class A : Base({ given("x") { `when`("y") { then("z") { } } } })',
            "string": 'class A : Base({ "x" { } })',
            "qualified": 'class A { @org.testng.annotations.Test fun bad() { } }',
            "sibling": known + 'class A : Base({ test("x") { } })',
            "imported": 'import org.testng.annotations.Test as NgTest\n' + known +
                        'class A { @NgTest fun bad() { } }',
            "kotest_import": 'import io.kotest.core.spec.style.CustomSpec\n'
                             'class A : CustomSpec({ "x" { } })',
        }
        for label, source in cases.items():
            with self.subTest(case=label):
                self.write("Unknown.kt", source + "\n")
                self.commit("Unknown tests\n\nTest-Phase: red")
                result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
                self.assertTrue(any(row["rule"] == "parse-error"
                                    and "inconclusive" in row["message"] for row in result["findings"]))

    def test_framework_registration_coverage_is_file_wide(self):
        # why: framework declarations outside supported class bodies must never disappear.
        # catches: silently accepting shared specs, references, class tests, and meta annotations
        prefix = ("import io.kotest.core.spec.style.FunSpec\n"
                  "import io.kotest.matchers.shouldBe\n")
        cases = {
            "factory": ('import io.kotest.core.spec.style.funSpec\n'
                        'val shared = funSpec { test("x") { } }\n', "funSpec"),
            "extension": (prefix + 'fun FunSpec.common() { test("empty") { } }\n', "test"),
            "stored": (prefix + 'val body: FunSpec.() -> Unit = { test("x") { } }\n'
                       'class A : FunSpec(body)\n', "test"),
            "object": (prefix + 'val s = object : FunSpec({ test("x") { } }) { }\n', "test"),
            "custom": ('import io.kotest.core.spec.style.CustomSpec\n'
                       'class A : CustomSpec() { init { customCase("x") { } } }\n', "customCase"),
            "reference": (prefix + 'class A : FunSpec({ test("ok") { actual() shouldBe 37 }; '
                          'test("x", ::body) })\n', "test"),
            "named": (prefix + 'class A : FunSpec({ test("ok") { actual() shouldBe 37 }; '
                      'test("x", body = b) })\n', "test"),
            "include": (prefix + 'class A : FunSpec({ test("ok") { actual() shouldBe 37 }; '
                        'include(common()) })\n', "include"),
            "class": ('import org.testng.annotations.Test\n@Test class A { fun b() { } }\n', "A"),
            "meta": ('import org.junit.Test\n@Test annotation class Slow\n'
                     'class A { @Slow fun b() { } }\n', "Slow"),
        }
        for label, (source, declaration) in cases.items():
            with self.subTest(case=label):
                self.write("Unknown.kt", source)
                result = json.loads(self.tq("lint", "Unknown.kt", "--json", code=(1,)))
                rows = result["findings"]
                self.assertEqual([row["rule"] for row in rows], ["parse-error"])
                self.assertIn("inconclusive", rows[0]["message"])
                self.assertIn("Kotest specification styles are not supported yet: Unknown.kt"
                              if label not in {"class", "meta"} else declaration, rows[0]["message"])

    def test_aliased_framework_factory_is_inconclusive(self):
        # why: an imported alias keeps the registration semantics of its target.
        # catches: matching a factory's local spelling instead of its resolved framework name
        self.write("Factory.kt", "import io.kotest.core.spec.style.funSpec as cases\n"
                   'val shared = cases(::sharedBody)\n')
        result = json.loads(self.tq("lint", "Factory.kt", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_imported_custom_base_specification_is_inconclusive(self):
        # why: inherited specifications keep their registration contract across imports.
        # catches: treating a custom base as production because its name lacks Spec
        self.write("support/Base.kt", "package support\nimport io.kotest.core.spec.style.FunSpec\n"
                   "open class Base : FunSpec()\n")
        self.write("Derived.kt", "import support.Base\n"
                   'class Derived : Base() { init { customCase("x") { } } }\n')
        result = json.loads(self.tq("lint", "Derived.kt", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])

    def test_class_level_java_test_annotation_is_inconclusive(self):
        # why: TestNG also registers tests through a Java class annotation.
        # catches: treating a class-level annotation as an empty helper class
        self.write("Unknown.java", "import org.testng.annotations.Test;\n"
                   "@Test class A { public void b() { } }\n")
        result = json.loads(self.tq("lint", "Unknown.java", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"])
        self.assertIn("A", result["findings"][0]["message"])

    def test_production_registration_like_initializer_does_not_gate(self):
        # why: a normal initializer has no framework registration context.
        # catches: rejecting arbitrary production feature callbacks in inherited classes
        self.write("Product.kt", 'class P : B() { val a = feature("x") { 1 } }\n')
        result = json.loads(self.tq("lint", "Product.kt", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_unresolved_production_base_with_async_initializer_does_not_gate(self):
        # why: production callbacks in an init block do not establish a specification context.
        # catches: treating every unresolved ViewModel base as an unknown spec
        self.write("Screen.kt", "class Screen : ViewModel() { init { "
                   "viewModelScope.launch { load() } } }\n")
        result = json.loads(self.tq("lint", "Screen.kt", "--json"))
        self.assertEqual(result["findings"], [])

    def test_mockito_callback_in_java_helper_is_not_a_registration(self):
        # why: Mockito's typed stubbing callback does not declare a framework test.
        # catches: classifying an unrelated when method by its spelling alone
        self.write("Helper.java", "import org.junit.Test;\n"
                   "import org.mockito.MockedStatic;\n"
                   "class Helper { void stub(MockedStatic<Helper> mock) { "
                   "mock.when(() -> operation()); } }\n")
        result = json.loads(self.tq("lint", "Helper.java", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_framework_helpers_without_test_declarations_do_not_gate(self):
        # why: framework imports and production methods do not declare tests.
        # catches: treating a helper import, abstract base, or ordinary expect call as a suite
        sources = {
            "imports": "import kotlin.test.*\nfun helper() = 37\n",
            "assertions": 'import kotlin.test.*\nfun helper(actual: String) { assertEquals("north", actual) }\n',
            "method": 'class Product : Base() { fun work() { expect("a") { } } }\n',
        }
        for label, source in sources.items():
            with self.subTest(case=label):
                self.write("Helper.kt", source)
                self.commit("Helper")
                result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(0,)))
                self.assertEqual(result["findings"], [])

    def test_unreadable_birth_keeps_current_quality_and_history_diagnostics(self):
        # why: repairing parser-hostile syntax cannot erase birth obligations.
        # catches: losing catches and budget verdicts when a red revision was unreadable
        self.write("History.kt", 'import org.junit.Test\nimport org.junit.Assert.assertEquals\n'
                   'class History { @Test fun value() { open(]; assertEquals(37, actual()) } }\n')
        self.commit("Birth\n\nTest-Phase: red")
        self.write("History.kt", 'import org.junit.Test\nimport org.junit.Assert.assertEquals\n'
                   'class History { @Test fun value() { openFile(); assertEquals(37, actual()) } }\n')
        self.commit("Parseable\n\nTest-Phase: green")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1, 3)))
        self.assertTrue(any(r["rule"] == "missing-why" for r in result["findings"]))
        skipped = result.get("skipped", [])
        self.assertEqual({r["rule"] for r in skipped if "History.kt" in r["path"]},
                         {"missing-why", "missing-catches", "launch-budget"})
        self.assertTrue(all("unreadable JVM history" in r["reason"] for r in skipped))

    def test_legacy_notes_do_not_gate_after_unreadable_history(self):
        # why: a helper parser gap cannot turn an untouched legacy test into a birth.
        # catches: gating missing-why solely because an intermediate file was unreadable
        source = ('import org.junit.Test\nimport org.junit.Assert.assertEquals\nclass History {\n'
                  '@Test fun old() { assertEquals(37, actual()) }\n')
        self.write("History.kt", source + '}\n')
        self.commit("Old test")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("History.kt", source + 'fun helper() { open(] }\n}\n')
        self.commit("Helper")
        self.write("History.kt", source + 'fun helper() { openFile() }\n}\n')
        self.commit("Repair helper")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(3,)))
        self.assertEqual(result["findings"], [])
        self.assertEqual({row["rule"] for row in result["skipped"]},
                         {"missing-why", "missing-catches", "launch-budget"})

    def test_legacy_notes_do_not_gate_after_unreadable_rename(self):
        # why: renaming a repaired file cannot revoke an old test's note exemption.
        # catches: losing legacy identities while propagating uncertain paths across renames
        source = ('import org.junit.Test\nimport org.junit.Assert.assertEquals\nclass History {\n'
                  + "".join(f'@Test fun old{index}() {{ assertEquals(37, actual()) }}\n'
                            for index in range(12)))
        self.write("Old.kt", source + '}\n')
        self.commit("Old tests")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("Old.kt", source + 'fun helper() { open(] }\n}\n')
        self.commit("Helper")
        self.git("mv", "Old.kt", "New.kt")
        self.write("New.kt", source + 'fun helper() { openFile() }\n}\n')
        self.commit("Repair and rename")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(3,)))
        self.assertEqual(result["findings"], [])

    def test_unreadable_previous_span_selects_test_after_assertion_removal(self):
        # why: an old parse error cannot hide the removal of the only assertion.
        # catches: filtering the surviving test out when only old lines changed
        self.write("History.kt", 'import org.junit.Test\nimport org.junit.Assert.assertEquals\n'
                   'class History {\n@Test fun value() {\n    open(]\n    assertEquals(37, actual())\n}\n}\n')
        self.commit("Old tests")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("History.kt", 'import org.junit.Test\nimport org.junit.Assert.assertEquals\n'
                   'class History {\n@Test fun value() {\n}\n}\n')
        self.commit("Remove assertion")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertTrue(any(r["rule"] == "no-assert" for r in result["findings"]))
        self.assertTrue(any("unreadable JVM history" in r["reason"] for r in result.get("skipped", [])))

    def test_jvm_notes_before_annotations_and_inside_kdoc_belong_to_test(self):
        # why: annotations and KDoc are one declaration header for note ownership.
        # catches: starting at Test instead of the first annotation or skipping block terminators
        headers = (
            '// why: pins output\n// catches: wrong constant\n@DisplayName("q")\n@Test',
            '/**\n * why: pins output\n *\n * catches: wrong constant\n */\n@Test',
        )
        for header in headers:
            with self.subTest(header=header):
                self.write("Notes.kt", 'import org.junit.jupiter.api.Test\n'
                           'import org.junit.jupiter.api.DisplayName\n'
                           'import org.junit.jupiter.api.Assertions.assertEquals\nclass Notes {\n' +
                           header + '\nfun value() { assertEquals(37, actual()) }\n}\n')
                self.commit("Noted test\n\nTest-Phase: red")
                result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(0,)))
                self.assertEqual(result["findings"], [])

    def test_unreadable_production_diagnostic_names_its_scope(self):
        # why: a grammar limitation in product code must explain which scope is inconclusive.
        # catches: presenting a production parse error as an unqualified test failure
        self.write("Product.kt", "val e = failure<Exception> { open(] }\n")
        self.commit("Product syntax")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertIn("production code", result["findings"][0]["message"])

    def test_unreadable_test_helper_diagnostic_uses_source_set(self):
        # why: helpers in a test source set need a test-scope parser diagnostic.
        # catches: labelling a helper production code solely because it imports no framework
        self.write("app/src/test/kotlin/example/Environment.kt",
                   "val e = failure<Exception> { open(] }\n")
        self.commit("Test helper")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertIn("test code", result["findings"][0]["message"])
        self.assertNotIn("production code", result["findings"][0]["message"])

    def test_catches_discovers_jvm_notes_by_default(self):
        # why: the normal catches command must list JVM notes outside function bodies.
        # catches: a JVM test suite silently returning an empty catches list
        self.fixture("JUnit4.kt")
        self.fixture("JavaTest.java")
        self.commit("Tests")
        rows = json.loads(self.tq("catches", "--json"))
        self.assertEqual([(Path(r["path"]).name, r["description"], r["status"]) for r in rows],
                         [("JUnit4.kt", "wrong constant", "inconclusive"),
                          ("JavaTest.java", "wrong constant", "unreplayable")])

    def test_jvm_package_names_do_not_hide_lint_or_catches(self):
        # why: generated-output directory names are legal JVM package segments.
        # catches: silently pruning source packages from lint and pin discovery
        for directory in ("build", "dist", "coverage", "target"):
            for suffix in ("kt", "java"):
                with self.subTest(directory=directory, suffix=suffix):
                    path = f"app/src/test/kotlin/com/x/{directory}/PlanTest.{suffix}"
                    source = ('import org.junit.Test;\nclass PlanTest {\n'
                              '// catches: wrong output\n' +
                              ('@Test fun value() { }\n' if suffix == "kt" else
                               '@Test public void value() { }\n') + '}\n')
                    self.write(path, source)
                    self.commit("Package tests\n\nTest-Phase: red")
                    result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
                    self.assertTrue(any(row["rule"] == "no-assert" and row["path"].endswith(path)
                                        for row in result["findings"]))
                    rows = json.loads(self.tq("catches", "--json"))
                    self.assertTrue(any(row["path"].endswith(path) for row in rows))

    def test_tracked_jvm_tests_in_custom_source_directories_are_scanned(self):
        # why: Gradle source sets may put tracked package names outside a src directory.
        # catches: output-name pruning hiding real tracked Kotlin and Java tests
        for directory in ("app/test/com/x/build", "test/com/x/target"):
            for suffix in ("kt", "java"):
                with self.subTest(directory=directory, suffix=suffix):
                    path = f"{directory}/PlanTest.{suffix}"
                    method = ("@Test fun value() { }" if suffix == "kt"
                              else "@Test public void value() { }")
                    self.write(path, "import org.junit.Test;\nclass PlanTest {\n"
                               "// catches: wrong output\n" + method + "\n}\n")
                    self.commit("Custom source directory")
                    result = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                    self.assertTrue(any(row["path"].endswith(path) and row["rule"] == "no-assert"
                                        for row in result["findings"]))
                    catches = json.loads(self.tq("catches", "--json"))
                    self.assertTrue(any(row["path"].endswith(path) for row in catches))

    def test_output_filter_uses_src_relative_to_scan_root(self):
        # why: a checkout's ancestor directory is not one of its source sets.
        # catches: scanning untracked generated outputs when the checkout lives under src
        for directory in ("build", "target"):
            self.write(f"src/checkout/app/{directory}/generated/G.kt",
                       "import org.junit.Test\nclass G { @Test fun value() { } }\n")
        result = json.loads(self.tq("lint", "src/checkout", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])

    def test_untracked_jvm_source_packages_keep_output_named_segments(self):
        # why: source packages are valid before they are added to Git.
        # catches: removing the src exception while tracked sources still work
        self.write("app/src/test/kotlin/example/build/NewTest.kt",
                   "import org.junit.Test\nclass NewTest { @Test fun value() { } }\n")
        result = json.loads(self.tq("lint", ".", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in result["findings"]], ["no-assert"])

    def test_output_directory_exception_is_jvm_only(self):
        # why: JVM package discovery must preserve the existing output exclusions for other languages.
        # catches: scanning Python or Rust tests while walking a JVM target package
        prefix = "app/src/test/kotlin/example/target/"
        self.write(prefix + "test_product.py", "def test_product():\n    assert True\n")
        self.write(prefix + "product.rs", "#[test] fn product() { assert!(true); }\n")
        self.write(prefix + "ProductTest.kt", "import org.junit.Test\nclass ProductTest { @Test fun value() { } }\n")
        result = json.loads(self.tq("lint", ".", "--json", code=(1,)))
        self.assertEqual([(Path(row["path"]).suffix, row["rule"]) for row in result["findings"]],
                         [(".kt", "no-assert")])

    def test_catches_retains_notes_beside_unreadable_jvm_files(self):
        # why: Readable test descriptions remain useful when another noted test cannot be inventoried.
        # catches: Aborting catches at the first unreadable Kotlin file.
        self.write("Good.kt", "import org.junit.Test\nclass Good {\n"
                   "// catches: wrong value\n@Test fun value() { assert(actual()) }\n}\n")
        self.write("Bad.kt", "import org.junit.Test\nclass Bad {\n"
                   "// catches: lost test\n@Test fun value() { open(] }\n}\n")
        self.write("app/src/main/kotlin/Unused.kt", "// catches: ordinary comment\nval x = open(]\n")
        self.commit("Readable and unreadable notes")
        rows = json.loads(self.tq("catches", "--json", code=(3,)))
        self.assertEqual({(row["path"], row["status"]) for row in rows},
                         {("Good.kt", "inconclusive"), ("Bad.kt", "inconclusive"),
                          ("app/src/main/kotlin/Unused.kt", "inconclusive")})
        self.assertTrue(all(row["line"] > 0 and row["detail"] for row in rows
                            if row["status"] == "inconclusive"))

    def test_catches_names_each_unreadable_needed_pin_file(self):
        # why: A broken production pin is needed for replay while an unpinned production file is not.
        # catches: Dropping unreadable production pins under the lint advisory policy.
        for name in ("First", "Second"):
            self.write(f"app/src/main/kotlin/{name}.kt",
                       "// tq-mutant M-1 condition assumes=A-1 killed-by=Good.value\nval x = open(]\n")
        self.write("Good.kt", "import org.junit.Test\nclass Good {\n"
                   "// catches: wrong value\n@Test fun value() { assert(actual()) }\n}\n")
        self.commit("Unreadable production pins")
        rows = json.loads(self.tq("catches", "--json", code=(3,)))
        self.assertEqual({row["path"] for row in rows if row["status"] == "inconclusive"
                          and row.get("strategy") != "derived-source-v1"},
                         {"app/src/main/kotlin/First.kt", "app/src/main/kotlin/Second.kt"})
        self.assertTrue(any(row["path"] == "Good.kt" and row["status"] == "inconclusive"
                            and row.get("strategy") == "derived-source-v1" for row in rows))

    def test_unreadable_pin_candidates_only_block_jvm_replay(self):
        # why: adding JVM pins must preserve advisory handling of unreadable Python files without catches notes.
        # catches: extending the new JVM pin-blocking policy to existing Python scans
        self.write("broken.py", "# tq-mutant placeholder\nbroken(\n")
        self.commit("Unreadable Python without replay notes")
        self.assertEqual(json.loads(self.tq("catches", "--json")), [])
        self.write("Broken.kt", "// tq-mutant placeholder\nclass Broken { @Test fun (\n")
        self.commit("Unreadable JVM pin candidate")
        rows = json.loads(self.tq("catches", "--json", code=(3,)))
        self.assertEqual([(row["path"], row["status"]) for row in rows],
                         [("Broken.kt", "inconclusive")])

    def test_main_dynamic_titles_keep_distinct_ledger_entries(self):
        # why: main-source specs retain generated-title inventory and ledger identity.
        # catches: merging repeated title expressions into one test lifecycle
        self.write("src/main/kotlin/Dynamic.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   'class Dynamic : FunSpec({ test("$value") { check(actual()) }; test("$value") { check(other()) } })\n')
        self.commit("Generated tests\n\nTest-Phase: red")
        ledger = self.scratch / "dynamic.jsonl"
        self.tq("log", "record", "--since", self.base, "--ledger", ledger,
                "--global-ledger", self.scratch / "global.jsonl", code=(0, 1))
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        identities = {row.get("test") for row in rows if "<dynamic:" in str(row.get("test", ""))}
        self.assertEqual(len(identities), 2)



    def test_main_map_container_retains_both_nested_test_inventories(self):
        # why: a supported test remains visible inside a collection callback.
        # catches: limiting inventory container walking to forEach
        self.write("src/main/kotlin/Nested.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   "class Nested : FunSpec({ listOf(1).map { value ->\n"
                   'test("first") { }\ntest("second") { }\n} })\n')
        self.commit("Mapped tests\n\nTest-Phase: red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual(sum(row["rule"] == "missing-why" for row in result["findings"]), 2)
        self.assertFalse(any(row["rule"] == "parse-error" for row in result["findings"]))

    def test_main_spec_lifecycle_callbacks_do_not_declare_tests(self):
        # why: lifecycle hooks prepare specifications without adding tests.
        # catches: confusing afterSpec with a specification factory
        self.write("src/main/kotlin/Base.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   "abstract class Base : FunSpec() { init { "
                   "beforeTest { reset() }; afterSpec { close() } } }\n")
        result = json.loads(self.tq("lint", "src/main/kotlin/Base.kt", "--json", code=(0,)))
        self.assertEqual(result["findings"], [])



class GradleReplayTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.path = Path("app/src/test/kotlin/example/ValueTest.kt")
        self.write(str(self.path), "package example\nimport org.junit.Test\nimport org.junit.Assert.assertEquals\nclass ValueTest {\n@Test fun value() { assertEquals(37, product()) }\n@Test fun second() { assertEquals(37, product()) }\n}\n")
        self.write("app/src/main/kotlin/example/Product.kt", "fun product() = 37\n")
        script = self.write("gradlew", r'''
            import json
            from pathlib import Path
            import sys
            import time
            from xml.sax.saxutils import escape
            args = sys.argv[1:]
            Path("invocation.json").write_text(json.dumps(args))
            mode = Path("mode").read_text().strip() if Path("mode").exists() else "auto"
            broken = "= 41" in Path("app/src/main/kotlin/example/Product.kt").read_text().splitlines()[-1]
            with Path("observations.jsonl").open("a") as stream:
                stream.write(json.dumps({"broken": broken, "args": args}) + "\n")
            if mode == "compile":
                print("Compilation failed")
                sys.exit(1)
            if mode == "missing":
                sys.exit(0)
            if mode == "timeout" and broken:
                time.sleep(3)
            selector = args[args.index("--tests") + 1]
            owner, method = selector.rsplit(".", 1)
            name = "other" if mode == "wrong-test" else method
            failure = ""
            failing = broken or mode in {"assertion", "runtime", "product-assertion", "not-assertion-site",
                "wrong-owner", "wrong-method", "exit-zero-failure", "coroutine", "coroutine-wrong-method",
                "coroutine-wrong-site", "wrong-filename", "coroutine-wrong-function",
                "coroutine-nonnumeric", "multiple-failures", "symlink"}
            if failing:
                kind = "java.lang.IllegalStateException" if mode == "runtime" else "java.lang.AssertionError"
                line = 6 if method == "second" else 5
                site = "Product.kt:1" if mode == "product-assertion" else "ValueTest.kt:" + str(line)
                frame_owner, frame_method = owner, method
                if mode == "wrong-owner":
                    frame_owner = "example.OtherTest"
                if mode == "wrong-method":
                    frame_method = "helper"
                if mode == "not-assertion-site":
                    site = "ValueTest.kt:4"
                if mode.startswith("coroutine"):
                    frame_owner += "$" + ("other" if mode == "coroutine-wrong-method" else method) + "$1"
                    frame_method = "invokeSuspend"
                    if mode == "coroutine-wrong-site":
                        site = "ValueTest.kt:4"
                detail = "expected 37 but was 41\n\tat " + frame_owner + "." + frame_method + "(" + site + ")"
                if mode == "wrong-filename":
                    detail = detail.replace("ValueTest.kt:", "OtherTest.kt:")
                if mode == "coroutine-wrong-function":
                    detail = detail.replace(".invokeSuspend(", ".resume(")
                if mode == "coroutine-nonnumeric":
                    detail = detail.replace("$1.", "$helper.")
                if mode == "loader-prefix":
                    detail = "at app//org.junit.Assert.fail(Assert.java:88)" + chr(10) + detail.replace("at ", "at app//")
                failure = '<failure type="' + kind + '">' + escape(detail) + '</failure>'
                if mode == "multiple-failures":
                    failure *= 2
            if mode == "skipped":
                failure = "<skipped/>"
            if mode == "errored":
                failure = '<error type="java.lang.Exception">fixture failure</error>'
            case = '<testcase classname="' + owner + '" name="' + name + '">' + failure + '</testcase>'
            task = next(a for a in args if a.startswith(":"))
            report = Path(*task.strip(":").split(":")[:-1], "build", "test-results",
                          task.rsplit(":", 1)[-1], "TEST-example.ValueTest.xml")
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text('<testsuite>' + case * (2 if mode == "duplicate-case" else 1) + '</testsuite>')
            if mode == "symlink":
                target = Path("external-report.xml").resolve()
                report.rename(target)
                report.symlink_to(target)
            if mode == "exit-zero-failure":
                sys.exit(0)
            if mode == "exit-one-pass":
                sys.exit(1)
            sys.exit(1 if failing else 0)
        ''')
        script.write_text("#!" + sys.executable + "\n" + script.read_text())
        script.chmod(0o755)

    def run_case(self, mode):
        from tq_rules.test_runner import Runner
        self.write("mode", mode)
        return Runner("./gradlew :app:testDebugUnitTest --tests {test}").run(
            self.repo, self.path, "example.ValueTest.value")

    def test_gradle_requires_matching_fresh_test_result(self):
        # why: successful process exit without the selected test is not a passing test.
        # catches: trusting Gradle exit status, stale XML, or a different test's result
        self.assertEqual(self.run_case("auto").outcome, "pass")
        for mode in ("missing", "wrong-test", "compile"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_case(mode).outcome, "error")

    def test_gradle_only_credits_assertions_written_in_selected_test(self):
        # why: compilation and runtime crashes cannot count as mutation assertion kills.
        # catches: crediting a product assertion or arbitrary nonzero exit as a killed mutant
        self.assertEqual(self.run_case("assertion").outcome, "assertion")
        for mode in ("runtime", "product-assertion"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_case(mode).outcome, "error")
        args = json.loads((self.repo / "invocation.json").read_text())
        self.assertEqual(args[args.index("--tests") + 1], "example.ValueTest.value")
        self.assertIn("--rerun-tasks", args)

    def test_catches_names_unreadable_tests_needed_by_pins(self):
        # why: A pin needs its selected test even when that test has no catches note.
        # catches: Reporting only an unknown selector while hiding its unreadable test file.
        self.pin()
        self.write(self.path, "package example\nimport org.junit.Test\n"
                   "class ValueTest { @Test fun value() { open(] } }\n")
        self.commit("Unreadable selected test")
        rows = json.loads(self.tq("catches", "--json", code=(3,)))
        self.assertTrue(any(row["path"] == str(self.path) and row["status"] == "inconclusive"
                            for row in rows))
        self.assertTrue(all(row["status"] == "inconclusive" for row in rows))

    def test_catches_replays_inline_jvm_mutant_and_preserves_source(self):
        # why: the normal catches command must prove named inline faults on disposable source.
        # catches: listing pins without execution or leaving the source mutated after replay
        product = self.write("app/src/main/kotlin/example/Product.kt", "// tq-mutant M-1 constant assumes=A-1 killed-by=example.ValueTest.value\n// | fun product() = 41\nfun product() = 37\n")
        original = product.read_bytes()
        self.commit("Pinned fault")
        rows = json.loads(self.tq("catches", "--json", code=(0,)))
        self.assertEqual([(r["mutant"], r["test"], r["status"]) for r in rows],
                         [("M-1", "example.ValueTest.value", "red")])
        self.assertEqual(product.read_bytes(), original)

    def test_class_loader_frames_preserve_inline_pin_kills(self):
        # why: inline pins must attribute the same JUnit stack format as derived replays.
        # catches: class-loader prefixes hiding the selected pin killer's written assertion.
        # reaches: a pin passes clean and fails with app// framework and test frames.
        product = self.pin()
        original = product.read_bytes()
        self.write("mode", "loader-prefix")
        self.commit("Pin with class-loader stack frames")
        rows = json.loads(self.tq("catches", "--json", code=(0,)))
        self.assertEqual([(row["mutant"], row["status"]) for row in rows], [("M-1", "red")])
        self.assertEqual(product.read_bytes(), original)

    def test_inline_jvm_kills_keep_ledger_identity_and_errors(self):
        # why: the kill ledger needs a source hash and canonical test identity, including failed baselines.
        # catches: crashing log kill on a JVM pin or recording a failed baseline as a kill
        self.write("app/src/main/kotlin/example/Product.kt", "// tq-mutant M-1 constant assumes=A-1 killed-by=example.ValueTest.value\n// | fun product() = 41\nfun product() = 37\n")
        self.commit("Pinned fault")
        local, global_path = self.scratch / "kills.jsonl", self.scratch / "global.jsonl"
        self.tq("log", "kill", "--cmd", "./gradlew :app:testDebugUnitTest --tests {test}",
                "--ledger", local, "--global-ledger", global_path)
        events = [json.loads(line) for line in local.read_text().splitlines()]
        self.assertEqual(len(events), 1)
        identity = "app/src/test/kotlin/example/ValueTest.kt::ValueTest::value"
        self.assertEqual(events[0]["red"], [identity])
        self.assertEqual(len(events[0]["bodies"][identity]), 64)
        self.write("mode", "compile")
        self.commit("Failing baseline")
        self.tq("log", "kill", "--cmd", "./gradlew :app:testDebugUnitTest --tests {test}",
                "--ledger", local, "--global-ledger", global_path, code=(2,))
        self.assertEqual(len(local.read_text().splitlines()), 1)

    def pin(self, killers="example.ValueTest.value"):
        return self.write("app/src/main/kotlin/example/Product.kt",
                          "// tq-mutant M-1 constant assumes=A-1 killed-by=" + killers +
                          "\n// | fun product() = 41\nfun product() = 37\n")

    def replay(self):
        from tq_rules import gradle_adapter
        from tq_rules.source import scan_paths
        tests = [(path.relative_to(self.repo), test)
                 for path, found, _ in scan_paths([self.repo / self.path], [], inventory=True)
                 for test in found]
        product = Path("app/src/main/kotlin/example/Product.kt")
        return gradle_adapter.replay_pins(self.repo, [product], tests, None, {})

    def test_gradle_rejects_failed_baseline(self):
        # why: a mutant is killed only when its named test passed before the edit.
        # catches: crediting a pre-existing assertion failure
        self.pin()
        self.write("mode", "assertion")
        rows = self.replay()
        self.assertEqual(rows[0]["status"], "error")
        self.assertIn("Baseline did not pass", rows[0]["detail"])

    def test_gradle_rejects_skipped_errored_and_inconsistent_reports(self):
        # why: XML and the process must agree on one executed test.
        # catches: skipped cases, duplicate XML and contradictory exit status
        for mode in ("skipped", "errored", "exit-zero-failure", "exit-one-pass", "duplicate-case"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_case(mode).outcome, "error")

    def test_gradle_binds_task_to_selected_module(self):
        # why: matching test names in another module do not identify the selected source.
        # catches: accepting a report from a different Gradle module
        from tq_rules.test_runner import Runner
        result = Runner("./gradlew :other:testDebugUnitTest --tests {test}").run(
            self.repo, self.path, "example.ValueTest.value")
        self.assertEqual(result.outcome, "error")
        self.assertIn("source module", result.detail)

    def test_gradle_requires_written_site_and_exact_owner_and_method(self):
        # why: file and line alone cannot attribute an assertion to its selected test.
        # catches: non-assertion lines and another owner's or helper method's frames
        for mode in ("not-assertion-site", "wrong-owner", "wrong-method"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_case(mode).outcome, "error")

    def test_gradle_attributes_coroutine_frames_to_the_written_assertion(self):
        # why: runTest assertions execute in a synthetic continuation for the selected method.
        # catches: rejecting invokeSuspend or accepting another coroutine's assertion
        self.assertEqual(self.run_case("coroutine").outcome, "assertion")
        for mode in ("coroutine-wrong-method", "coroutine-wrong-site"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_case(mode).outcome, "error")

    def test_gradle_rejects_another_source_filename(self):
        # why: an owner's assertion frame must also name the selected source file.
        # catches: removing the filename match while owner and line still match
        self.assertEqual(self.run_case("wrong-filename").outcome, "error")

    def test_gradle_requires_coroutine_suspend_function(self):
        # why: a generated owner alone cannot identify the running continuation.
        # catches: accepting arbitrary methods on the selected continuation class
        self.assertEqual(self.run_case("coroutine-wrong-function").outcome, "error")

    def test_gradle_requires_numeric_continuation_suffix(self):
        # why: named nested classes are not Kotlin's numeric continuation frames.
        # catches: crediting a nested helper as the selected coroutine's assertion
        self.assertEqual(self.run_case("coroutine-nonnumeric").outcome, "error")

    def test_gradle_rejects_multiple_failures_in_one_case(self):
        # why: ambiguous failure evidence cannot certify one assertion kill.
        # catches: dropping the requirement for exactly one failure element
        self.assertEqual(self.run_case("multiple-failures").outcome, "error")

    def test_gradle_rejects_symlinked_result(self):
        # why: a fresh report path must contain its own result rather than an alias.
        # catches: accepting a report symlink even when its target looks valid
        self.assertEqual(self.run_case("symlink").outcome, "error")

    def test_gradle_passes_timeout_and_disables_build_cache(self):
        # why: replay cannot reuse cached outcomes or wait without its configured bound.
        # catches: omitting the timeout or the no-build-cache flag
        import os
        import subprocess
        from unittest.mock import patch
        from tq_rules import gradle_adapter
        report = self.repo / "app/build/test-results/testDebugUnitTest/TEST-value.xml"
        def invoke(argv, directory, environment, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 7)
            self.assertIn("--no-build-cache", argv)
            self.assertIn("--rerun-tasks", argv)
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text('<testsuite><testcase classname="example.ValueTest" name="value"/></testsuite>')
            return subprocess.CompletedProcess(argv, 0, "", ""), ""
        with patch.dict(os.environ, {"TQ_GRADLE_TIMEOUT": "7"}), patch.object(gradle_adapter.catches, "invoke", invoke):
            self.assertEqual(self.run_case("auto").outcome, "pass")

    def test_gradle_rejects_ambiguous_pin_test_and_duplicate_pin_ids(self):
        # why: pin identities and named test identities must both be unique.
        # catches: choosing the first matching test or running a duplicate pin twice
        from tq_rules import gradle_adapter
        from tq_rules.source import scan_paths
        self.pin("value")
        self.write("app/src/test/kotlin/example/OtherTest.kt",
                   "package example\nimport org.junit.Test\nimport org.junit.Assert.assertEquals\n"
                   "class OtherTest { @Test fun value() { assertEquals(37, product()) } }\n")
        tests = [(path.relative_to(self.repo), test)
                 for path, found, _ in scan_paths([self.repo / self.path, self.repo / "app/src/test/kotlin/example/OtherTest.kt"], [], inventory=True)
                 for test in found]
        product = Path("app/src/main/kotlin/example/Product.kt")
        rows = gradle_adapter.replay_pins(self.repo, [product], tests, None, {})
        self.assertEqual(rows[0]["status"], "error")
        self.assertIn("ambiguous", rows[0]["detail"])
        self.pin()
        self.write("app/src/main/kotlin/example/Other.kt",
                   "// tq-mutant M-1 constant assumes=A-1 killed-by=example.ValueTest.value\n"
                   "// | fun other() = 41\nfun other() = 37\n")
        with self.assertRaisesRegex(ValueError, "Duplicate mutant M-1"):
            gradle_adapter.replay_pins(self.repo, [product, Path("app/src/main/kotlin/example/Other.kt")], tests, None, {})

    def test_gradle_restores_before_each_killers_baseline(self):
        # why: the second killer needs the original product as its independent baseline.
        # catches: omitting restoration between killers
        product = self.pin("example.ValueTest.value,example.ValueTest.second")
        original = product.read_bytes()
        rows = self.replay()
        self.assertEqual([r["status"] for r in rows], ["red", "red"])
        observations = [json.loads(line) for line in (self.repo / "observations.jsonl").read_text().splitlines()]
        self.assertEqual([r["broken"] for r in observations], [False, True, False, True])
        self.assertEqual(product.read_bytes(), original)

    def test_gradle_restores_after_timeout_and_raised_apply(self):
        # why: abnormal mutant termination must restore bytes as well as successful replay.
        # catches: restoring only after a successful mutant run
        import os
        from unittest.mock import patch
        from tq_rules import pinned_mutants
        product = self.pin()
        original = product.read_bytes()
        self.write("mode", "timeout")
        with patch.dict(os.environ, {"TQ_GRADLE_TIMEOUT": "1"}):
            rows = self.replay()
        self.assertEqual(rows[0]["status"], "error")
        self.assertIn("timed out", rows[0]["detail"].lower())
        self.assertEqual(product.read_bytes(), original)
        apply = pinned_mutants.apply
        def raised(base, pin):
            apply(base, pin)
            raise OSError("apply interrupted after writing")
        self.write("mode", "auto")
        with patch.object(pinned_mutants, "apply", raised), self.assertRaisesRegex(OSError, "apply interrupted"):
            self.replay()
        self.assertEqual(product.read_bytes(), original)

    def test_jvm_pin_uses_gradle_default_for_another_languages_command(self):
        # why: a mixed-language command override must not route JVM pins to unittest.
        # catches: applying a Python command template to Gradle-only replay
        self.pin()
        self.commit("Pinned JVM fault")
        rows = json.loads(self.tq("catches", "--cmd", "python3 -m unittest {test}", "--json", code=(0,)))
        self.assertEqual([row["status"] for row in rows], ["red"])

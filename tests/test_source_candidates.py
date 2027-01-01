"""Candidate paths exercised by Android source checks and host proofs."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches
from tq_rules.kotlin_mutants import plan


class CandidateTests(TqCase):
    def candidates(self, body, helper=""):
        path = "app/src/test/kotlin/T.kt"
        self.write(path, f"""
            import org.junit.Test
            class T {{
                {helper}
                @Test fun selected() {{
                    {body}
                }}
            }}
        """)
        return plan(self.repo, path, "T.selected")["mutants"]

    def test_main_source_set_additions_only(self):
        self.write("app/build.gradle.kts", """
            kotlin.sourceSets {
                getByName("main").kotlin.srcDir("extra/kotlin")
                getByName("test").kotlin.srcDir("fixtures")
                // getByName("main").kotlin.srcDir("disabled")
            }
        """)
        for folder in ("extra/kotlin", "fixtures", "disabled"):
            self.write(f"app/{folder}/Logic.kt", "fun answer(): Boolean = true")
        rows = self.candidates("assert(answer())")
        self.assertEqual({m["path"] for m in rows}, {"app/extra/kotlin/Logic.kt"})

    def test_shared_root_is_relative_to_the_module(self):
        self.write("app/build.gradle.kts", 'android.sourceSets["main"].java.srcDirs("../shared/kotlin")')
        self.write("shared/kotlin/Logic.kt", "fun answer(): Boolean = true")
        rows = self.candidates("assert(answer())")
        self.assertEqual({m["path"] for m in rows}, {"shared/kotlin/Logic.kt"})

    def test_manifest_targets_the_service_named_in_the_selected_method(self):
        path = "shared/src/main/AndroidManifest.xml"
        self.write(path, """
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
              <!-- hé -->
              <application>
                <service android:name="Other" android:exported="false"/>
                <service android:name="a.Store" android:exported="false" android:process=":store">
                  <property android:name="label" android:value="ok"/>
                </service>
              </application>
            </manifest>
        """)
        rows = self.candidates('val manifest = File("../shared/src/main/AndroidManifest.xml"); check(manifest, "a.Store")')
        edits = {m["operator"]: m for m in rows}
        self.assertEqual(edits["flip-exported"]["after"], "true")
        self.assertEqual(edits["remove-process"]["after"], "")
        self.assertIn("a.Store", edits["drop-component"]["before"])
        for m in rows:
            blob = (self.repo / m["path"]).read_bytes()
            self.assertEqual(blob[m["start"]:m["end"]].decode(), m["before"])
            self.assertGreater(m["start"], blob.index(b'Other'))

    def test_task_source_filters_can_lose_one_root(self):
        self.write("app/src/main/kotlin/Checks.kt", """
            class SourceCheckTask {
                fun check() { if (bad()) throw Exception() }
            }
            fun register() {
                sources.from(fileTree("src") { include("*/kotlin/**/*.kt", "*/java/**/*.kt") })
            }
        """)
        rows = self.candidates('tasks.filterIsInstance<SourceCheckTask>().forEach { it.check() }')
        self.assertEqual({m["before"] for m in rows if m["operator"] == "omit-source-root"},
                         {'"*/kotlin/**/*.kt"', '"*/java/**/*.kt"'})

    def test_task_selected_by_class_literal(self):
        self.write("app/src/main/kotlin/Validation.kt", """
            class CheckExports {
                fun check() { if (exported()) throw Exception() }
            }
        """)
        rows = self.candidates('val task = tasks.create("check", CheckExports::class.java); task.check()')
        self.assertIn("negate-condition", {m["operator"] for m in rows})

    def test_implicit_receiver_delivery_and_retry(self):
        self.write("app/src/main/kotlin/Shell.kt", """
            class Shell {
                fun supply(actions: List<Action>) {
                    for (action in actions) {
                        val outcome = android.deliver(track, action, loan)
                        if (outcome == Result.Sent) unsent -= action
                    }
                    retention.unsent(unsent)
                    if (Result.Refused in failures.values) android.perform(track, Effect.CheckAt(soon()))
                }
            }
        """)
        rows = self.candidates("exercise { post(Tick) }",
                               "fun exercise(block: Shell.() -> Unit) { Shell().block() }")
        edits = {m["operator"]: m for m in rows}
        self.assertIn("android.deliver", edits["lose-send"]["before"])
        self.assertIn("retention.unsent", edits["drop-retry"]["before"])
        self.assertFalse(self.candidates("assert(true)"))

    def test_refused_result_inside_callback(self):
        self.write("app/src/main/kotlin/Shell.kt", """
            class Shell {
                fun bind(): Event? {
                    return request?.let { Ended(it, End.Refused) }
                }
            }
        """)
        rows = self.candidates("exercise { assertEquals(End.Refused, snapshot()) }",
                               "fun exercise(block: Shell.() -> Unit) { Shell().block() }")
        self.assertEqual(rows[0]["operator"], "drop-refusal")
        self.assertEqual(rows[0]["after"], "null")


class ScriptTests(TqCase):
    def run_script(self, shebang="#!/usr/bin/env python3", check="self.assertTrue(proof['ok'](2))",
                   body="return n >= 2"):
        self.git("init", "-q")
        self.write("tools/proof", shebang + f"\ndef ok(n):\n    {body}\n")
        self.write("tools/test_proof.py", f"""
            from pathlib import Path
            import runpy
            import unittest
            proof = runpy.run_path(str(Path(__file__).with_name("proof")))
            class T(unittest.TestCase):
                # catches: off by one at the boundary
                def test_ok(self):
                    {check}
                def test_sibling(self):
                    self.fail()
        """)
        self.commit("Add host proof")
        return catches.run(self.repo, False, None)[0]

    def test_exact_script_assertion(self):
        row = self.run_script()
        self.assertEqual(row["status"], "red", row)
        self.assertTrue(row["derived"]["baseline"]["isolated"])
        self.assertEqual({m["path"] for m in row["derived"]["mutants"]}, {"tools/proof"})

    def test_script_exception_is_not_a_kill(self):
        row = self.run_script(check="proof['ok'](2) or 1/0")
        self.assertEqual(row["status"], "inconclusive", row)
        self.assertEqual(row["derived"]["assertion_kills"], 0)

    def test_script_skipped_control(self):
        row = self.run_script(check="self.skipTest(str(proof['ok'](2)))")
        self.assertEqual(row["status"], "inconclusive", row)
        self.assertEqual(row["derived"]["attempted"], 0)

    def test_cover_distinct_conditions_before_mutating_a_site_twice(self):
        row = self.run_script(body="""if n < 1: return False
    if n > 3: return False
    if n != 2: return False
    if missing := not n: return False
    return True""")
        edits = row["derived"]["mutants"]
        self.assertEqual(len({m["line"] for m in edits}), 4)

    def test_assertion_from_product_never_counts(self):
        row = self.run_script(check="self.assertTrue(proof['ok'](2))",
                              body="assert n >= 2; return True")
        self.assertEqual(row["status"], "inconclusive", row)
        self.assertEqual(row["derived"]["assertion_kills"], 0)

    def test_broken_script_does_not_abort_other_notes(self):
        row = self.run_script(body="return n >")
        self.assertEqual(row["status"], "inconclusive", row)
        self.assertIn("proof", row["detail"])

    def test_non_python_shebang(self):
        self.assertEqual(self.run_script("#!/bin/sh")["status"], "unreplayable")


class InjectedParameterTests(TqCase):
    def test_tempdir_signature_must_match_the_selected_declaration(self):
        from subprocess import CompletedProcess
        from unittest.mock import patch
        from tq_rules import gradle_adapter

        path = Path("app/src/test/kotlin/T.kt")
        self.write(path, """
            import java.io.File
            import org.junit.jupiter.api.Test
            import org.junit.jupiter.api.io.TempDir
            class T {
                @Test fun selected(@TempDir root: File) { assert(root.exists()) }
            }
        """)
        selector = "T.selected"

        def invoke(*args, **kwargs):
            self.write("app/build/test-results/test/TEST-T.xml",
                       f'<testsuite><testcase classname="T" name="{name}"/></testsuite>')
            return CompletedProcess([], 0, "", ""), ""

        with patch.object(catches, "invoke", invoke):
            for name in ("selected(Path)", "selected(File)[1]", "sibling(File)", "selected(File)"):
                with self.subTest(name=name):
                    outcome, _ = gradle_adapter.run(["./gradlew", ":app:test", "--tests", selector],
                                                    self.repo, path, selector, {})
                    self.assertEqual(outcome, "pass" if name == "selected(File)" else "error")

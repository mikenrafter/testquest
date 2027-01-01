"""End-to-end Gradle tests of worker provenance and exact wait identity."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches
from tq_rules.source_edit import edit_row


@unittest.skipUnless(os.getenv("TQ_KOTLIN_GRADLE"), "requires Gradle and a JDK")
class Handoffs(TqCase):
    def setUp(self):
        super().setUp()
        self.write("settings.gradle", "rootProject.name = 'handoffs'")
        self.write("build.gradle", """
            plugins { id 'org.jetbrains.kotlin.jvm' version '2.0.21' }
            repositories { mavenCentral() }
            dependencies { testImplementation 'junit:junit:4.13.2' }
        """)
        self.product = self.write("src/main/kotlin/p/Product.kt", """
            package p
            import java.util.concurrent.*
            object Product {
                val pool = Executors.newCachedThreadPool()
                fun submit() = pool.submit(Callable { if (true) listOf(1) else listOf<Int>() })
                fun worker() = pool.submit(Callable {
                    if (true) listOf(2) else listOf<Int>()
                })
                fun slow() = pool.submit(Callable { if (true) 1 else { Thread.sleep(5000); 0 } })
                fun nested() = pool.submit(Callable { child(true) })
                fun child(ok: Boolean) = pool.submit(Callable { if (ok) 1 else error("lost") }).get()
                fun unrelated(): Future<List<Int>> {
                    val ok = true
                    return pool.submit(Callable { if (ok) listOf(3) else listOf<Int>() })
                }
            }
        """)
        self.path = Path("src/test/kotlin/p/Check.kt")
        self.write(str(self.path), """
            package p
            import java.util.concurrent.TimeUnit
            import org.junit.Test
            class Check {
                @Test fun submit() { Product.submit().get().single() }
                @Test fun worker() { Product.worker().get().single() }
                @Test fun slow() { Product.slow().get(500, TimeUnit.MILLISECONDS) }
                @Test fun nested() { Product.nested().get() }
                @Test fun unrelated() { Product.unrelated().get().single() }
                @Test fun otherList() {
                    val result = Product.submit().get()
                    if (result.isEmpty()) mutableListOf<Int>().single()
                }
            }
        """)

    def replay(self, name, function=None, cache=None):
        function = function or name
        source = self.product.read_bytes()
        start = source.index(b"true", source.index(("fun " + function + "(").encode()))
        edit = edit_row("fixture", str(self.product.relative_to(self.repo)), source, start, start + 4,
                        "false", "boolean-swap", "p.Product." + function)
        manifest = dict(operator_set="fixture", mutants=[edit])
        return catches.derived_replay(self.repo, self.path, "p.Check." + name, manifest,
                                      os.environ.copy(), "gradle --max-workers=2 :test --tests {test}",
                                      cache=cache)

    def test_waited_tasks(self):
        for name, rule in (("submit", "submitted-at-edit"), ("worker", "ran-at-edit"),
                           ("slow", "submitted-at-edit"), ("nested", "submitted-at-edit")):
            with self.subTest(name=name):
                status, _, evidence = self.replay(name)
                mutant, = evidence["mutants"]
                self.assertEqual(status, "caught-crash-handoff", mutant["detail"][:1200])
                self.assertEqual(evidence["handoff_kills"], 1)
                self.assertEqual(evidence["crash_kills"], 0)
                self.assertEqual(mutant["report"]["handoff"]["rule"], rule)
                if name == "nested":
                    self.assertGreaterEqual(mutant["report"]["handoff"]["hops"], 2)

    def test_unrelated_wait_and_list(self):
        self.assertEqual(self.replay("unrelated")[0], "inconclusive")
        self.assertEqual(self.replay("otherList", "submit")[0], "inconclusive")

    def test_failed_isolated_control(self):
        from tq_rules.test_runner import Run
        cache = catches.CompilationCache(self.repo)
        with patch.object(cache, "baseline", return_value=None), patch.object(
                cache, "isolated_control", return_value=Run("junit", "failure", "alone")):
            status, _, evidence = self.replay("submit", cache=cache)
        self.assertEqual(status, "error")
        self.assertEqual(evidence["handoff_kills"], 0)
        self.assertEqual(evidence["mutants"][0]["outcome"], "error")

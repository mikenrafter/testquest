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
            dependencies {
                implementation 'org.jetbrains.kotlinx:kotlinx-coroutines-core-jvm:1.9.0'
                testImplementation 'junit:junit:4.13.2'
            }
        """)
        self.product = self.write("src/main/kotlin/p/Product.kt", """
            package p
            import java.util.concurrent.*
            import kotlin.concurrent.thread
            import kotlinx.coroutines.*
            object Product {
                val pool = Executors.newCachedThreadPool()
                fun submit() = pool.submit(Callable { if (true) listOf(1) else listOf<Int>() })
                fun worker() = pool.submit(Callable {
                    if (true) listOf(2) else listOf<Int>()
                })
                fun slow() = pool.submit(Callable { if (true) 1 else { Thread.sleep(5000); 0 } })
                fun nested() = pool.submit(Callable { child(true) })
                fun child(ok: Boolean) = pool.submit(Callable { if (ok) 1 else error("lost") }).get()
                fun execute(): Future<List<Int>> {
                    val next = FutureTask(Callable { if (true) listOf(1) else listOf<Int>() })
                    pool.execute(next)
                    return next
                }
                private fun list(ok: Boolean) = pool.submit(Callable { if (ok) listOf(1) else listOf<Int>() })
                fun thread(): Future<List<Int>> {
                    val next = CompletableFuture<Future<List<Int>>>()
                    Thread { next.complete(list(true)) }.start()
                    return next.get()
                }
                fun kotlinThread(): Future<List<Int>> {
                    val next = CompletableFuture<Future<List<Int>>>()
                    thread { next.complete(list(true)) }
                    return next.get()
                }
                fun parent(): Future<List<Int>> {
                    val next = CompletableFuture<Future<List<Int>>>()
                    pool.submit {
                        val ok = true
                        next.complete(list(ok))
                    }
                    return next.get()
                }
                fun wrapped(work: Runnable): String {
                    val ok = true
                    return if (ok || keeps(work)) "same" else "other"
                }
                fun keeps(work: Runnable): Boolean {
                    var seen: Runnable? = null
                    val queue = object : ThreadPoolExecutor(1, 1, 1, TimeUnit.SECONDS, LinkedBlockingQueue()) {
                        override fun beforeExecute(thread: Thread, task: Runnable) { seen = task }
                    }
                    (queue as Executor).execute(work)
                    queue.shutdown()
                    check(queue.awaitTermination(5, TimeUnit.SECONDS))
                    return seen === work
                }
                val adding = object : ThreadPoolExecutor(1, 1, 1, TimeUnit.SECONDS, LinkedBlockingQueue()) {
                    override fun <T> submit(work: Callable<T>): Future<T> = super.submit(work)
                }
                fun ownPool() = adding.submit(Callable { if (true) listOf(1) else listOf<Int>() })
                fun coroutine(): Future<List<Int>> {
                    val next = CompletableFuture<Future<List<Int>>>()
                    CoroutineScope(Dispatchers.Default).launch { next.complete(list(true)) }
                    return next.get()
                }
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
            import org.junit.Assert.assertEquals
            import org.junit.Test
            class Check {
                @Test fun submit() { Product.submit().get().single() }
                @Test fun worker() { Product.worker().get().single() }
                @Test fun slow() { Product.slow().get(500, TimeUnit.MILLISECONDS) }
                @Test fun nested() { Product.nested().get() }
                @Test fun execute() { Product.execute().get().single() }
                @Test fun thread() { Product.thread().get().single() }
                @Test fun coroutine() { Product.coroutine().get().single() }
                @Test fun unrelated() { Product.unrelated().get().single() }
                @Test fun kotlinThread() { Product.kotlinThread().get().single() }
                @Test fun parent() { Product.parent().get().single() }
                @Test fun wrapped() { assertEquals("same", Product.wrapped(Runnable { })) }
                @Test fun otherEmpty() {
                    if (Product.submit().get().isEmpty()) emptyList<Int>().single()
                }
                @Test fun ownPool() { Product.ownPool().get().single() }
                @Test fun sameAnswer() {
                    val next = Product.submit()
                    if (next.get().isEmpty()) (if (next.get() === next.get()) mutableListOf<Int>() else next.get()).single()
                }
                @Test fun sameTask() {
                    val next = Product.submit()
                    if (next.get().isEmpty()) (if (Product.keeps(Runnable { })) mutableListOf<Int>() else next.get()).single()
                }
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

    # why: an owner reads a handoff credit as proof that the named wait failed through the edit.
    # catches: dropping the submitting stack, or the edit's own run on the waited task.
    def test_waited_tasks(self):
        for name, rule in (("submit", "submitted-at-edit"), ("worker", "ran-at-edit"),
                           ("slow", "submitted-at-edit"), ("nested", "submitted-at-edit")):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name)
                mutant, = evidence["mutants"]
                self.assertEqual(status, "caught-crash-handoff", mutant["detail"][:1200])
                self.assertEqual(evidence["handoff_kills"], 1)
                self.assertEqual(evidence["crash_kills"], 0)
                self.assertEqual(mutant["report"]["handoff"]["rule"], rule)
                self.assertIn(rule, reason)
                self.assertNotIn("Suppressed: java.lang.Exception: ", mutant["detail"])
                if name == "nested":
                    self.assertGreaterEqual(mutant["report"]["handoff"]["hops"], 2)

    # why: product code starts work through each of these, not only through submit.
    # catches: leaving Executor.execute, either way to start a thread, or coroutine dispatch untraced.
    def test_other_dispatchers(self):
        for name in ("execute", "thread", "kotlinThread", "coroutine", "ownPool"):
            with self.subTest(name=name):
                status, _, evidence = self.replay(name)
                mutant, = evidence["mutants"]
                self.assertEqual(status, "caught-crash-handoff", mutant["detail"][:1200])
                self.assertEqual(mutant["report"]["handoff"]["rule"],
                                 "ran-at-edit" if name == "execute" else "submitted-at-edit")

    # why: Android unit tests load the module from a jar in its build directory, not from class folders.
    # catches: tracing only class folders, which leaves the edit's own run unseen.
    def test_project_classes_from_a_jar(self):
        with (self.repo / "build.gradle").open("a") as build:
            build.write("\ntest { classpath = files(jar) + (classpath - sourceSets.main.output) }\n")
        status, _, evidence = self.replay("worker")
        mutant, = evidence["mutants"]
        self.assertEqual(status, "caught-crash-handoff", mutant["detail"][:1200])
        self.assertEqual(mutant["report"]["handoff"]["rule"], "ran-at-edit")

    # why: an edit that merely ran before the failure is no proof, and the reader needs the cause.
    # catches: crediting the test thread's or a parent task's own run of the edit, comparing the shared
    #   emptyList() object and so taking any empty list for the task's answer, or handing the test a new
    #   list or the pool a new task, which sends the traced run down another branch.
    def test_unrelated_wait_and_list(self):
        for name, function, cause in (
                ("unrelated", None, "the changed line ran outside any handed-off task and handed off none"),
                ("parent", None, "the failing wait was not waiting for it"),
                ("otherList", "submit", "the failing wait was not waiting for it"),
                ("otherEmpty", "submit", "the failing wait was not waiting for it"),
                ("sameAnswer", "submit", "the failing wait was not waiting for it"),
                ("sameTask", "submit", "the failing wait was not waiting for it")):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name, function)
                self.assertEqual(status, "inconclusive", evidence["mutants"][0]["detail"][:1200])
                self.assertIn(cause, reason)

    # why: the agent adds work of its own, so its effect must never become an assertion kill.
    # catches: judging the edit by a traced run that hands this pool another Runnable.
    def test_ordinary_verdict_is_untraced(self):
        status, _, evidence = self.replay("wrapped")
        self.assertEqual(status, "green", evidence["mutants"][0]["detail"][:1200])

    # why: a test that fails on clean code proves nothing about the edit.
    # catches: crediting a handoff before, or without, the isolated control.
    def test_failed_isolated_control(self):
        from tq_rules.test_runner import Run
        cache = catches.CompilationCache(self.repo)
        with patch.object(cache, "baseline", return_value=None), patch.object(
                cache, "isolated_control", return_value=Run("junit", "failure", "alone")):
            status, _, evidence = self.replay("submit", cache=cache)
        self.assertEqual(status, "error")
        self.assertEqual(evidence["handoff_kills"], 0)
        self.assertEqual(evidence["mutants"][0]["outcome"], "error")

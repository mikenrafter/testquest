"""End-to-end Gradle tests of worker provenance and exact wait identity."""
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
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
                fun post(queue: BlockingQueue<() -> Unit>) { if (true) queue.add { } }
                fun otherPost(queue: BlockingQueue<() -> Unit>) {
                    val ok = true
                    if (ok) queue.add { }
                }
                fun latePost(queue: BlockingQueue<() -> Unit>) {
                    if (true) queue.add { }
                    else pool.execute { Thread.sleep(2000); queue.add { } }
                }
                fun flagged(queue: BlockingQueue<() -> Unit>): Boolean { if (true) queue.add { } else return false; return true }
                fun flaggedFuture(done: CompletableFuture<Int>): Boolean {
                    if (true) pool.execute { done.complete(1) } else return false
                    return true
                }
                fun workerPost(queue: BlockingQueue<() -> Unit>) {
                    pool.execute {
                        if (true) queue.add { }
                    }
                }
                fun lag(queue: BlockingQueue<() -> Unit>) {
                    pool.execute {
                        Thread.sleep(if (true) 0L else 600L); queue.add { }
                    }
                }
                fun stall(queue: BlockingQueue<() -> Unit>) {
                    pool.execute {
                        Thread.sleep(if (true) 0L else 60_000L); queue.add { }
                    }
                }
                fun suspended(queue: BlockingQueue<() -> Unit>) {
                    CoroutineScope(Dispatchers.Default).launch {
                        delay(if (true) 1L else 60_000L); queue.add { }
                    }
                }
                val timer = Executors.newScheduledThreadPool(1)
                fun scheduled(queue: BlockingQueue<() -> Unit>) {
                    if (true) queue.add { }
                    else timer.schedule({ queue.add { } }, 60, TimeUnit.SECONDS)
                }
                fun lagFuture(done: CompletableFuture<Int>) {
                    val work = Runnable { done.complete(1) }
                    if (true) pool.execute(work)
                    pool.execute { Thread.sleep(600); work.run() }
                }
                fun twoPosts(queue: LinkedBlockingQueue<() -> Unit>) {
                    run {
                        queue += { }
                    }
                    queue += { }
                }
                fun finish(done: CompletableFuture<Int>) { if (true) pool.execute { done.complete(1) } }
                fun otherFinish(done: CompletableFuture<Int>) {
                    val ok = true
                    if (ok) pool.execute { done.complete(1) }
                }
                fun lateFinish(done: CompletableFuture<Int>) {
                    if (true) pool.execute { done.complete(1) }
                    else pool.execute { Thread.sleep(2000); done.complete(1) }
                }
                fun fill(done: CompletableFuture<List<Int>>) {
                    if (true) pool.execute { done.complete(listOf(1)) } else done.complete(listOf())
                }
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
            import java.util.concurrent.*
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
                private val queue = LinkedBlockingQueue<() -> Unit>()
                private fun work(tasks: Int) =
                    repeat(tasks) { checkNotNull(queue.poll(300, TimeUnit.MILLISECONDS)) { "no task came" }() }
                private fun finished(start: (CompletableFuture<Int>) -> Unit) {
                    val done = CompletableFuture<Int>()
                    start(done)
                    done.get(300, TimeUnit.MILLISECONDS)
                }
                @Test fun post() { Product.post(queue); work(1) }
                @Test(timeout = 2000) fun take() { Product.post(queue); queue.take()() }
                @Test fun bang() { Product.post(queue); queue.poll(300, TimeUnit.MILLISECONDS)!!() }
                @Test fun elvis() { Product.post(queue); (queue.poll(300, TimeUnit.MILLISECONDS) ?: error("none"))() }
                @Test fun local() {
                    Product.post(queue)
                    val next = queue.poll(300, TimeUnit.MILLISECONDS)
                    requireNotNull(next)()
                }
                @Test fun discarded() {
                    val ok = Product.flagged(queue)
                    queue.poll(300, TimeUnit.MILLISECONDS); (if (ok) listOf(1) else listOf<Int>()).single()
                }
                @Test fun discardedThrow() {
                    val ok = Product.flagged(queue)
                    val isEmpty = queue.poll(300, TimeUnit.MILLISECONDS) == null; check(ok) { "unrelated $isEmpty" }
                }
                @Test fun swallowed() {
                    val done = CompletableFuture<Int>()
                    val ok = Product.flaggedFuture(done)
                    try { done.get(300, TimeUnit.MILLISECONDS) } catch (late: TimeoutException) { }; check(ok) { "unrelated" }
                }
                @Test fun workerPost() { Product.workerPost(queue); work(1) }
                @Test fun lag() { Product.lag(queue); try { work(1) } finally { Thread.sleep(600) } }
                @Test fun stall() { Product.stall(queue); work(1) }
                @Test fun suspended() { Product.suspended(queue); work(1) }
                @Test fun scheduled() { Product.scheduled(queue); work(1) }
                @Test fun lagFuture() = try { finished(Product::lagFuture) } finally { Thread.sleep(600) }
                @Test fun twoPosts() { Product.twoPosts(queue); work(2) }
                @Test fun otherPost() { Product.otherPost(queue); work(1) }
                @Test fun latePost() { Product.latePost(queue); work(1) }
                @Test fun twins() {
                    val queues = List(2) { LinkedBlockingQueue<() -> Unit>() }
                    Product.post(queues[1])
                    checkNotNull(queues[1].poll(300, TimeUnit.MILLISECONDS)) { "no task came" }()
                }
                @Test fun ignoredPoll() {
                    Product.post(queue)
                    val isEmpty = queue.poll(300, TimeUnit.MILLISECONDS) == null
                    if (isEmpty) mutableListOf<Int>().single()
                }
                @Test fun finish() = finished(Product::finish)
                @Test fun otherFinish() = finished(Product::otherFinish)
                @Test fun lateFinish() = finished(Product::lateFinish)
                @Test fun fill() {
                    val done = CompletableFuture<List<Int>>()
                    Product.fill(done)
                    done.get().single()
                }
                @Test fun otherList() {
                    val result = Product.submit().get()
                    if (result.isEmpty()) mutableListOf<Int>().single()
                }
            }
        """)

    def edit(self, function, before="true", after="false"):
        source = self.product.read_bytes()
        start = source.index(before.encode(), source.index(("fun " + function + "(").encode()))
        return edit_row("fixture", str(self.product.relative_to(self.repo)), source, start, start + len(before),
                        after, "boolean-swap", "p.Product." + function)

    def cache(self):
        """As in a real run, keep the clean copy apart from the one that holds the edit."""
        control = Path(tempfile.mkdtemp(dir=self.scratch)) / "control"
        return catches.CompilationCache(shutil.copytree(self.repo, control))

    def replay(self, name, function=None, cache=None, edits=None, credit=True):
        manifest = dict(operator_set="fixture", mutants=edits or [self.edit(function or name)])
        return catches.derived_replay(self.repo, self.path, "p.Check." + name, manifest,
                                      os.environ.copy(), "gradle --max-workers=2 :test --tests {test}",
                                      cache=cache or self.cache(), handoff_credit=credit)

    # why: an owner reads a handoff credit as proof that the named wait failed through the edit.
    # catches: dropping the submitting stack, or the edit's own run on the waited task.
    def test_waited_tasks(self):
        for name, rule in (("submit", "submitted-at-edit"), ("worker", "ran-at-edit"),
                           ("slow", "submitted-at-edit"), ("nested", "submitted-at-edit")):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name)
                mutant, = evidence["mutants"]
                self.assertEqual(status, catches.EXPERIMENTAL_HANDOFF, mutant["detail"][:1200])
                self.assertEqual(evidence["crash_kills"], 0)
                self.assertEqual(mutant["report"]["handoff"]["rule"], rule)
                self.assertIn(rule, reason)
                if name == "nested":
                    self.assertGreaterEqual(mutant["report"]["handoff"]["hops"], 2)

    # why: a real crash earns only a diagnosis by default, and its report must not show the agent's own marks.
    # catches: a default that credits, or a detail taken from the traced run.
    def test_default_only_diagnoses(self):
        for name, rule in (("submit", "submitted-at-edit"), ("post", "missing-handoff")):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name, credit=False)
                self.assertEqual(status, "inconclusive")
                self.assertRegex(reason, rf"^trace: .*\({rule}, not credited\)")
                self.assertNotIn("tq.trace", evidence["mutants"][0]["detail"])

    # why: product code starts work through each of these, not only through submit.
    # catches: leaving Executor.execute, either way to start a thread, or coroutine dispatch untraced.
    def test_other_dispatchers(self):
        for name in ("execute", "thread", "kotlinThread", "coroutine", "ownPool"):
            with self.subTest(name=name):
                status, _, evidence = self.replay(name)
                mutant, = evidence["mutants"]
                self.assertEqual(status, catches.EXPERIMENTAL_HANDOFF, mutant["detail"][:1200])
                self.assertEqual(mutant["report"]["handoff"]["rule"],
                                 "ran-at-edit" if name == "execute" else "submitted-at-edit")

    # why: Android unit tests load the module from a jar in its build directory, not from class folders.
    # catches: tracing only class folders, which leaves the edit's own run unseen.
    def test_project_classes_from_a_jar(self):
        with (self.repo / "build.gradle").open("a") as build:
            build.write("\ntest { classpath = files(jar) + (classpath - sourceSets.main.output) }\n")
        status, _, evidence = self.replay("worker")
        mutant, = evidence["mutants"]
        self.assertEqual(status, catches.EXPERIMENTAL_HANDOFF, mutant["detail"][:1200])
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

    # why: a fault can stop the handoff itself, and then only the clean run shows what the wait was for.
    # catches: comparing the two runs by order alone, by line numbers that the edit moved, or only for polls.
    def test_missing_handoff(self):
        block = self.product.read_text().split("fun twoPosts", 1)[1]
        block = block[block.index("run {"):block.index("}\n", block.index("{ }") + 4) + 1]
        for name, edits in (("post", None), ("take", [self.edit("post")]), ("finish", None), ("fill", None),
                            ("workerPost", None), ("bang", [self.edit("post")]), ("elvis", [self.edit("post")]),
                            ("local", [self.edit("post")]),
                            ("twoPosts", [self.edit("twoPosts", block, "Unit")])):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name, edits=edits)
                mutant, = evidence["mutants"]
                self.assertEqual(status, catches.EXPERIMENTAL_HANDOFF, mutant["detail"][:1200])
                self.assertEqual(mutant["report"]["handoff"]["rule"], "missing-handoff")
                self.assertIn("missing-handoff", reason)
                wait = mutant["report"]["handoff"]["wait"]
                self.assertEqual(wait["read"], 2 if name == "twoPosts" else 1)
                self.assertRegex(wait["made"], r"^p\.Check\.\S+\(Check\.kt:\d+\)$")

    # why: a wait that came up empty is no proof by itself.
    # catches: crediting work that the clean run queued from another line, that the fault queued elsewhere
    #   and later, an empty poll which the crash had nothing to do with, or either one of two queues
    #   that the same line made.
    def test_handoff_is_not_missing(self):
        for name, function, cause in (
                ("otherPost", None, "the clean run queued the awaited work from another line"),
                ("otherFinish", None, "the clean run queued the awaited work from another line"),
                ("latePost", None, "the faulty run handed off work where the clean run did not"),
                ("lateFinish", None, "the faulty run handed off work where the clean run did not"),
                ("twins", "post", "the awaited queue or future has no single match in the clean run"),
                ("ignoredPoll", "post", "the crash was not in a traced wait")):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name, function)
                self.assertEqual(status, "inconclusive", evidence["mutants"][0]["detail"][:1200])
                self.assertIn(cause, reason)

    # why: a source line can hold an empty wait and an unrelated crash, so a shared stack proves nothing.
    # catches: comparing the crash with the wait by call path instead of by the value or exception it gave.
    def test_crash_beside_an_empty_wait(self):
        for name, function in (("discarded", "flagged"), ("discardedThrow", "flagged"),
                               ("swallowed", "flaggedFuture")):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name, function)
                self.assertEqual(status, "inconclusive", evidence["mutants"][0]["detail"][:1200])
                self.assertIn("the crash was not in a traced wait", reason)

    # why: a fault that only delays the work has not prevented the handoff.
    # catches: reading the faulty run up to the failed wait, when the offer comes later, or taking silence
    #   for proof while the task that would queue the work still runs, sleeps or waits for its time.
    def test_late_handoff_is_not_missing(self):
        late, pending = "the faulty run queued the awaited work too late", "may still have been about to queue"
        for name, cause in (("lag", late), ("lagFuture", late), ("stall", pending), ("suspended", pending),
                            ("scheduled", "the faulty run handed off work where the clean run did not")):
            with self.subTest(name=name):
                status, reason, evidence = self.replay(name)
                self.assertEqual(status, "inconclusive", evidence["mutants"][0]["detail"][:1200])
                self.assertIn(cause, reason)

    # why: compiling is the slow part of a replay, and tracing needs the same classes again.
    # catches: a traced run that compiles the copy again, or one clean trace per fault instead of per test.
    def test_tracing_compiles_nothing(self):
        outputs, invoke = [], catches.invoke

        def record(command, *args, **kwargs):
            result, error = invoke(command, *args, **kwargs)
            outputs.append(("--init-script" in command, result.stdout))
            return result, error

        edits = [self.edit("post"), self.edit("post", "queue.add { }", "Unit")]
        with patch.object(catches, "invoke", record):
            status, _, evidence = self.replay("post", edits=edits)
        self.assertEqual([m["outcome"] for m in evidence["mutants"]], [catches.EXPERIMENTAL_HANDOFF] * 2,
                         evidence["mutants"])
        compiles = {traced: sum(len(re.findall(r"(?m)^> Task :compile\w+$", text))
                                for is_traced, text in outputs if is_traced == traced) for traced in (True, False)}
        # Main and test classes of the clean copy and of the first fault, then main classes of the second fault.
        self.assertEqual(compiles, {True: 0, False: 5})
        self.assertEqual(sum(is_traced for is_traced, _ in outputs), 3)

    # why: a test that fails on clean code proves nothing about the edit.
    # catches: crediting a handoff before, or without, the isolated control.
    def test_failed_isolated_control(self):
        from tq_rules.test_runner import Run
        for name in ("submit", "post"):
            with self.subTest(name=name):
                cache = self.cache()
                with patch.object(cache, "baseline", return_value=None), patch.object(
                        cache, "isolated_control", return_value=Run("junit", "failure", "alone")):
                    status, _, evidence = self.replay(name, cache=cache)
                self.assertEqual(status, "error")
                self.assertEqual(evidence["mutants"][0]["outcome"], "error")
                self.assertIn("Isolated baseline did not pass", evidence["mutants"][0]["detail"])

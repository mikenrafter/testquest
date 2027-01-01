package tq.trace;

import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.function.Supplier;

/** Loaded by the bootstrap loader so Gradle's isolated test loaders share the same task identities. */
public final class Handoff {
    private static final ThreadLocal<Task> active = new ThreadLocal<>();
    private static final Map<Object, Task> tasks = Collections.synchronizedMap(new IdentityHashMap<>());
    private static final ThreadLocal<Result> result = new ThreadLocal<>();
    private static final String token = System.getProperty("tq.handoff");
    private static final String source = System.getProperty("tq.source");
    private static final int line = Integer.getInteger("tq.line");

    /** Say once where the changed line ran, so a crash without a join still names its cause. */
    private static final Set<String> notes = ConcurrentHashMap.newKeySet();

    public static void note(String fact) {
        if (!notes.add(fact)) return;
        try {
            Files.writeString(Path.of(System.getProperty("tq.notes")), fact + "\n",
                    StandardOpenOption.CREATE, StandardOpenOption.APPEND);
        } catch (java.io.IOException failure) {
            throw new java.io.UncheckedIOException(failure);
        }
    }

    private static boolean atEdit(StackTraceElement[] stack) {
        for (StackTraceElement frame : stack)
            if (frame.getLineNumber() == line && source.equals(frame.getFileName())) return true;
        return false;
    }

    private static Task current() {
        Task task = active.get();
        return task != null ? task : tasks.get(Thread.currentThread());
    }

    private static final class Task {
        Task() { if (atEdit(submit)) note("submitted"); }
        final Task parent = current();
        final StackTraceElement[] submit = Thread.currentThread().getStackTrace();
        volatile StackTraceElement[] hit;
        volatile Thread worker;
        volatile boolean started;

        <T> T run(Callable<T> work) throws Exception {
            Task previous = active.get();
            active.set(this);
            worker = Thread.currentThread();
            started = true;
            try {
                return work.call();
            } finally {
                worker = null;
                active.set(previous);
            }
        }

        Runnable wrap(Runnable work) {
            return () -> {
                try {
                    run(Executors.callable(work));
                } catch (RuntimeException | Error failure) {
                    throw failure;
                } catch (Exception impossible) {
                    throw new AssertionError(impossible);
                }
            };
        }
    }

    public static void hit() {
        Task task = current();
        note(task == null ? "ran-outside-task" : "ran-on-task");
        if (task != null && task.hit == null) task.hit = Thread.currentThread().getStackTrace();
    }

    public static void start(Object thread) {
        if (thread instanceof Thread) tasks.putIfAbsent(thread, new Task());
    }

    public static Runnable dispatch(Runnable work) {
        return new Task().wrap(work);
    }

    public static void execute(Executor executor, Runnable work) {
        Task task = new Task();
        if (work instanceof Future<?>) tasks.put(work, task);
        executor.execute(task.wrap(work));
    }

    private static <F extends Future<?>> F track(F future, Task task) {
        tasks.put(future, task);
        return future;
    }

    public static <T> Future<T> submit(ExecutorService executor, Callable<T> work) {
        Task task = new Task();
        return track(executor.submit(() -> task.run(work)), task);
    }

    public static Future<?> submit(ExecutorService executor, Runnable work) {
        Task task = new Task();
        return track(executor.submit(task.wrap(work)), task);
    }

    public static <T> Future<T> submit(ExecutorService executor, Runnable work, T value) {
        Task task = new Task();
        return track(executor.submit(task.wrap(work), value), task);
    }

    public static CompletableFuture<Void> runAsync(Runnable work, Executor executor) {
        Task task = new Task();
        return track(CompletableFuture.runAsync(task.wrap(work), executor), task);
    }

    public static CompletableFuture<Void> runAsync(Runnable work) {
        Task task = new Task();
        return track(CompletableFuture.runAsync(task.wrap(work)), task);
    }

    private static <T> Supplier<T> wrap(Task task, Supplier<T> work) {
        return () -> {
            try {
                return task.run(work::get);
            } catch (RuntimeException | Error failure) {
                throw failure;
            } catch (Exception impossible) {
                throw new AssertionError(impossible);
            }
        };
    }

    public static <T> CompletableFuture<T> supplyAsync(Supplier<T> work, Executor executor) {
        Task task = new Task();
        return track(CompletableFuture.supplyAsync(wrap(task, work), executor), task);
    }

    public static <T> CompletableFuture<T> supplyAsync(Supplier<T> work) {
        Task task = new Task();
        return track(CompletableFuture.supplyAsync(wrap(task, work)), task);
    }

    private record Result(Object value, Task task) {}

    /**
     * Remember the list that this wait returned, until the next one. Every empty immutable list is one shared object, so
     * hand out a new one: otherwise any other empty list would pass for the answer of this task.
     */
    private static Object returned(Future<?> future, Object value) {
        Task task = tasks.get(future);
        if (task != null && (value == List.of() || value == Collections.emptyList()
                || value != null && value.getClass().getName().equals("kotlin.collections.EmptyList")))
            value = new ArrayList<>();
        result.set(task != null && value instanceof List<?> ? new Result(value, task) : null);
        return value;
    }

    public static Object get(Future<?> future) throws Exception {
        try {
            return returned(future, future.get());
        } catch (ExecutionException failure) {
            link(failure, tasks.get(future));
            throw failure;
        }
    }

    public static Object get(Future<?> future, long duration, TimeUnit unit) throws Exception {
        try {
            return returned(future, future.get(duration, unit));
        } catch (ExecutionException | TimeoutException failure) {
            link(failure, tasks.get(future));
            throw failure;
        }
    }

    public static Object join(CompletableFuture<?> future) {
        try {
            return returned(future, future.join());
        } catch (CompletionException failure) {
            link(failure, tasks.get(future));
            throw failure;
        }
    }

    public static void single(Throwable failure, Object receiver) {
        Result wait = result.get();
        result.remove();
        if (failure instanceof NoSuchElementException && wait != null && receiver == wait.value())
            link(failure, wait.task());
    }

    private static void frames(StringBuilder text, String section, StackTraceElement[] stack) {
        text.append(section).append('\n');
        for (StackTraceElement frame : stack) text.append("at ").append(frame).append('\n');
    }

    // Attach to this very exception. A swallowed wait, a reused pool thread or a
    // failure in another test cannot provide evidence via a process-wide log.
    private static void link(Throwable failure, Task task) {
        if (task == null || !task.started) return;
        StringBuilder text = new StringBuilder();
        if (failure instanceof TimeoutException) {
            Thread worker = task.worker;
            if (worker == null) return;
            StackTraceElement[] dump = worker.getStackTrace();
            if (task.worker != worker || dump.length == 0) return;
            frames(text, "dump", dump);
        }
        // The wait is for this task, not for its ancestors. Those count only for what they submitted.
        if (task.hit != null) frames(text, "hit", task.hit);
        for (; task != null; task = task.parent) frames(text, "submit", task.submit);
        String data = Base64.getEncoder().encodeToString(text.toString().getBytes(StandardCharsets.UTF_8));
        Exception marker = new Exception(token + ":" + data);
        marker.setStackTrace(new StackTraceElement[0]);
        failure.addSuppressed(marker);
    }
}

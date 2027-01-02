package tq.trace;

import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Supplier;

/** Loaded by the bootstrap loader so Gradle's isolated test loaders share the same task identities. */
public final class Handoff {
    private static final ThreadLocal<Task> active = new ThreadLocal<>();
    private static final Map<Object, Task> tasks = Collections.synchronizedMap(new IdentityHashMap<>());
    /** Submitted work that has not begun. The tests and the pools keep seeing the very objects that were submitted. */
    private static final Map<Object, Deque<Task>> handedOff = new IdentityHashMap<>();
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

    private static final AtomicInteger numbers = new AtomicInteger();
    private static final Map<Object, Source> sources = Collections.synchronizedMap(new IdentityHashMap<>());

    /** A queue or future that project code created, and what its queue still holds. */
    private static final class Source {
        final int id = numbers.incrementAndGet();
        final Map<Integer, Object> held = new LinkedHashMap<>();

        synchronized int offer(Object item) {
            int number = numbers.incrementAndGet();
            held.put(number, item);
            return number;
        }

        synchronized void withdraw(int number) {
            held.remove(number);
        }

        /** The number of the oldest offer of this very object, or -1 if no traced call offered it. */
        synchronized int take(Object item) {
            for (Map.Entry<Integer, Object> each : held.entrySet())
                if (each.getValue() == item) {
                    held.remove(each.getKey());
                    return each.getKey();
                }
            return -1;
        }
    }

    /** One line per event, in order. handoffs.py reads them as {@code Events} and compares two runs. */
    private static synchronized void event(Object... fields) {
        StringJoiner row = new StringJoiner("\t", "", "\n");
        for (Object field : fields)
            if (field instanceof StackTraceElement[] stack) {
                StringJoiner frames = new StringJoiner("|");
                for (StackTraceElement frame : stack) frames.add(frame.toString());
                row.add(frames.toString());
            } else row.add(String.valueOf(field));
        try {
            Files.writeString(Path.of(System.getProperty("tq.notes")), row.toString(),
                    StandardOpenOption.CREATE, StandardOpenOption.APPEND);
        } catch (java.io.IOException failure) {
            throw new java.io.UncheckedIOException(failure);
        }
    }

    private static StackTraceElement[] here() {
        return Thread.currentThread().getStackTrace();
    }

    private static int currentTask() {
        Task task = current();
        return task == null ? 0 : task.id;
    }

    public static void created(Object source) {
        Source made = new Source();
        sources.put(source, made);
        event("source", made.id, source instanceof Future<?> ? "future" : "queue", here());
    }

    private static final ThreadLocal<Integer> lastWait = ThreadLocal.withInitial(() -> 0);
    /** For each poll() in the code, the number of its last wait on this thread if that came up empty, or else 0. */
    private static final ThreadLocal<Map<Integer, Integer>> emptyPolls = ThreadLocal.withInitial(HashMap::new);
    private static final ThreadLocal<Integer> checkedPoll = ThreadLocal.withInitial(() -> 0);

    /**
     * Tie an exception to the one wait that caused it. Two waits or crashes on one line stay apart. The number goes
     * below the stack, because Gradle 8.9 leaves suppressed exceptions out of its report of a NullPointerException.
     */
    private static void mark(Throwable failure, int wait) {
        if (wait == 0) return;
        StackTraceElement[] stack = failure.getStackTrace();
        StackTraceElement[] marked = Arrays.copyOf(stack, stack.length + 1);
        marked[stack.length] = new StackTraceElement("tq.trace.Wait", token, "Wait", wait);
        failure.setStackTrace(marked);
    }

    private static InterruptedException interrupted(InterruptedException failure, int wait) {
        mark(failure, wait);
        if (wait != 0) event("interrupted", wait);
        return failure;
    }

    public static Object polled(Object item, int site) {
        emptyPolls.get().put(site, item == null ? lastWait.get() : 0);
        return item;
    }

    /** Only the null branch of a check on this very poll leads to the throw. TraceAgent proves that. */
    public static void thrown(Throwable failure, int site) {
        mark(failure, emptyPolls.get().getOrDefault(site, 0));
    }

    public static void checking(int site) {
        checkedPoll.set(emptyPolls.get().getOrDefault(site, 0));
    }

    public static void checked() {
        checkedPoll.set(0);
    }

    /** Kotlin's own null check threw, for the value that checking() named. */
    public static void refused(Throwable failure) {
        mark(failure, checkedPoll.get());
        checkedPoll.set(0);
    }

    private interface Offer {
        boolean make() throws InterruptedException;
    }

    private static boolean offer(Object queue, Object item, Offer offer) throws InterruptedException {
        Source source = sources.get(queue);
        if (source == null) return offer.make();
        int number = source.offer(item);
        event("offer", source.id, number, currentTask(), Thread.currentThread().getId(), here());
        boolean isTaken = false;
        try {
            return isTaken = offer.make();
        } finally {
            if (!isTaken) {
                source.withdraw(number);
                event("refused", source.id, number);
            }
        }
    }

    public static boolean add(Collection<Object> queue, Object item) {
        if (!sources.containsKey(queue)) return queue.add(item);
        try {
            return offer(queue, item, () -> queue.add(item));
        } catch (InterruptedException impossible) {
            throw new AssertionError(impossible);
        }
    }

    public static boolean offer(BlockingQueue<Object> queue, Object item) {
        try {
            return offer(queue, item, () -> queue.offer(item));
        } catch (InterruptedException impossible) {
            throw new AssertionError(impossible);
        }
    }

    public static boolean offer(BlockingQueue<Object> queue, Object item, long duration, TimeUnit unit)
            throws InterruptedException {
        return offer(queue, item, () -> queue.offer(item, duration, unit));
    }

    public static void put(BlockingQueue<Object> queue, Object item) throws InterruptedException {
        offer(queue, item, () -> {
            queue.put(item);
            return true;
        });
    }

    public static boolean complete(CompletableFuture<Object> future, Object value) {
        Source source = sources.get(future);
        if (source != null) event("complete", source.id, currentTask(), Thread.currentThread().getId(), here());
        return future.complete(value);
    }

    /** A wait that never ends leaves no read, so record it before it blocks. */
    private static int waiting(Object from) {
        Source source = sources.get(from);
        lastWait.set(0);
        if (source == null) return 0;
        int number = numbers.incrementAndGet();
        lastWait.set(number);
        event("wait", number, source.id, Thread.currentThread().getId(), here());
        return number;
    }

    private static Object read(int wait, Object queue, Object item) {
        if (wait != 0) event("read", wait, item == null ? 0 : sources.get(queue).take(item));
        return item;
    }

    public static Object poll(BlockingQueue<?> queue) {
        return read(waiting(queue), queue, queue.poll());
    }

    public static Object poll(BlockingQueue<?> queue, long duration, TimeUnit unit) throws InterruptedException {
        int wait = waiting(queue);
        try {
            return read(wait, queue, queue.poll(duration, unit));
        } catch (InterruptedException failure) {
            throw interrupted(failure, wait);
        } finally {
            if (wait != 0) event("over", wait);
        }
    }

    public static Object take(BlockingQueue<?> queue) throws InterruptedException {
        int wait = waiting(queue);
        try {
            return read(wait, queue, queue.take());
        } catch (InterruptedException failure) {
            throw interrupted(failure, wait);
        } finally {
            if (wait != 0) event("over", wait);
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
        Task() {
            if (atEdit(submit)) note("submitted");
            event("task", id, parent == null ? 0 : parent.id, submit);
        }

        final int id = numbers.incrementAndGet();
        final Task parent = current();
        final StackTraceElement[] submit = Thread.currentThread().getStackTrace();
        volatile StackTraceElement[] hit;
        volatile Thread worker;
        volatile boolean started;

        volatile boolean isAmbiguous;
        /** A coroutine returns to its dispatcher whenever it suspends, so the end of a dispatch ends nothing. */
        volatile boolean isSegment;

        Task begin() {
            Task previous = active.get();
            active.set(this);
            worker = Thread.currentThread();
            started = true;
            return previous;
        }

        void end(Task previous) {
            worker = null;
            active.set(previous);
            if (!isSegment) event("end", id);
        }
    }

    private static Task handOff(Object work) {
        Task task = new Task();
        synchronized (handedOff) {
            Deque<Task> waiting = handedOff.computeIfAbsent(work, key -> new ArrayDeque<>());
            waiting.add(task);
            // One object submitted again before it ran: nothing tells which submission runs first.
            if (waiting.size() > 1) for (Task each : waiting) each.isAmbiguous = true;
        }
        return task;
    }

    private static Task begun(Object work) {
        synchronized (handedOff) {
            Deque<Task> waiting = handedOff.get(work);
            if (waiting == null) return null;
            Task task = waiting.remove();
            if (waiting.isEmpty()) handedOff.remove(work);
            return task;
        }
    }

    public static void run(Runnable work) {
        Task task = begun(work);
        if (task == null) {
            work.run();
            return;
        }
        Task previous = task.begin();
        try {
            work.run();
        } finally {
            task.end(previous);
        }
    }

    public static Object call(Callable<?> work) throws Exception {
        Task task = begun(work);
        if (task == null) return work.call();
        Task previous = task.begin();
        try {
            return work.call();
        } finally {
            task.end(previous);
        }
    }

    public static Object supply(Supplier<?> work) {
        Task task = begun(work);
        if (task == null) return work.get();
        Task previous = task.begin();
        try {
            return work.get();
        } finally {
            task.end(previous);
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
        handOff(work).isSegment = true;
        return work;
    }

    public static void execute(Executor executor, Runnable work) {
        Task task = handOff(work);
        if (work instanceof Future<?>) tasks.put(work, task);
        executor.execute(work);
    }

    private static <F extends Future<?>> F track(F future, Task task) {
        tasks.put(future, task);
        return future;
    }

    public static <T> Future<T> submit(ExecutorService executor, Callable<T> work) {
        Task task = handOff(work);
        return track(executor.submit(work), task);
    }

    public static Future<?> submit(ExecutorService executor, Runnable work) {
        Task task = handOff(work);
        return track(executor.submit(work), task);
    }

    public static <T> Future<T> submit(ExecutorService executor, Runnable work, T value) {
        Task task = handOff(work);
        return track(executor.submit(work, value), task);
    }

    public static ScheduledFuture<?> schedule(ScheduledExecutorService executor, Runnable work, long delay, TimeUnit unit) {
        Task task = handOff(work);
        return track(executor.schedule(work, delay, unit), task);
    }

    public static <T> ScheduledFuture<T> schedule(ScheduledExecutorService executor, Callable<T> work, long delay,
                                                  TimeUnit unit) {
        Task task = handOff(work);
        return track(executor.schedule(work, delay, unit), task);
    }

    public static CompletableFuture<Void> runAsync(Runnable work, Executor executor) {
        Task task = handOff(work);
        return track(CompletableFuture.runAsync(work, executor), task);
    }

    public static CompletableFuture<Void> runAsync(Runnable work) {
        Task task = handOff(work);
        return track(CompletableFuture.runAsync(work), task);
    }

    public static <T> CompletableFuture<T> supplyAsync(Supplier<T> work, Executor executor) {
        Task task = handOff(work);
        return track(CompletableFuture.supplyAsync(work, executor), task);
    }

    public static <T> CompletableFuture<T> supplyAsync(Supplier<T> work) {
        Task task = handOff(work);
        return track(CompletableFuture.supplyAsync(work), task);
    }

    /** The list that the last wait on this thread returned. It is consumed while single() takes it straight from there. */
    private record Result(Object value, Task task, int waitNumber, boolean isConsumed) {
        /** Empty lists are often one shared object, which says nothing about where a list came from. */
        boolean isOwn() {
            return value instanceof ArrayList<?> || value instanceof LinkedList<?> || value instanceof CopyOnWriteArrayList<?>;
        }
    }

    private static Object returned(Future<?> future, int wait, Object value) {
        Task task = tasks.get(future);
        if (wait != 0) event("read", wait, 1);
        result.set((task != null || wait != 0) && value instanceof List<?> ? new Result(value, task, wait, false) : null);
        return value;
    }

    public static void consumes() {
        Result last = result.get();
        if (last != null) result.set(new Result(last.value(), last.task(), last.waitNumber(), true));
    }

    public static void consumed() {
        Result last = result.get();
        if (last != null) result.set(new Result(last.value(), last.task(), last.waitNumber(), false));
    }

    public static Object get(Future<?> future) throws Exception {
        int wait = waiting(future);
        try {
            return returned(future, wait, future.get());
        } catch (ExecutionException failure) {
            link(failure, tasks.get(future));
            mark(failure, wait);
            throw failure;
        } catch (InterruptedException failure) {
            throw interrupted(failure, wait);
        } finally {
            if (wait != 0) event("over", wait);
        }
    }

    public static Object get(Future<?> future, long duration, TimeUnit unit) throws Exception {
        int wait = waiting(future);
        try {
            return returned(future, wait, future.get(duration, unit));
        } catch (ExecutionException | TimeoutException failure) {
            link(failure, tasks.get(future));
            mark(failure, wait);
            throw failure;
        } catch (InterruptedException failure) {
            throw interrupted(failure, wait);
        } finally {
            if (wait != 0) event("over", wait);
        }
    }

    public static Object join(CompletableFuture<?> future) {
        int wait = waiting(future);
        try {
            return returned(future, wait, future.join());
        } catch (CompletionException failure) {
            link(failure, tasks.get(future));
            mark(failure, wait);
            throw failure;
        } finally {
            if (wait != 0) event("over", wait);
        }
    }

    public static void single(Throwable failure, Object receiver) {
        Result wait = result.get();
        result.remove();
        if (failure instanceof NoSuchElementException && wait != null && receiver == wait.value()
                && (wait.isConsumed() || wait.isOwn())) {
            link(failure, wait.task());
            mark(failure, wait.waitNumber());
            if (wait.waitNumber() != 0) event("empty", wait.waitNumber());
        }
    }

    private static void frames(StringBuilder text, String section, StackTraceElement[] stack) {
        text.append(section).append('\n');
        for (StackTraceElement frame : stack) text.append("at ").append(frame).append('\n');
    }

    // Attach to this very exception. A swallowed wait, a reused pool thread or a
    // failure in another test cannot provide evidence via a process-wide log.
    private static void link(Throwable failure, Task task) {
        if (task == null || !task.started) return;
        for (Task each = task; each != null; each = each.parent) if (each.isAmbiguous) return;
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

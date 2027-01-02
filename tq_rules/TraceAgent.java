package tq.trace;

import java.lang.instrument.*;
import java.security.ProtectionDomain;
import java.nio.file.Path;
import java.util.*;
import java.util.concurrent.*;
import jdk.internal.org.objectweb.asm.*;
import jdk.internal.org.objectweb.asm.tree.*;
import jdk.internal.org.objectweb.asm.tree.analysis.*;
import static jdk.internal.org.objectweb.asm.Opcodes.*;

/** Instrument test and project call sites in the mutant test JVM only. */
public final class TraceAgent implements ClassFileTransformer {
    private static final String HOOKS = "tq/trace/Handoff";
    private static final String CONCURRENT = "java/util/concurrent/";
    private final Set<String> bridges = new HashSet<>();
    private final String source = System.getProperty("tq.source");
    private final int line = Integer.getInteger("tq.line");
    private final Path root;
    private int pollSites;

    public static void premain(String options, Instrumentation instrumentation) throws Exception {
        instrumentation.addTransformer(new TraceAgent(), true);
        // These run the submitted work. The JVM never shows an agent a class that loads during a transformation,
        // as one of them could while rewrite() looks at types, so load them all first.
        for (Class<?> runner : List.of(ThreadPoolExecutor.class, FutureTask.class, Executors.class,
                CompletableFuture.class, ForkJoinPool.class, ForkJoinTask.class)) runner.getDeclaredClasses();
        for (Class<?> type : instrumentation.getAllLoadedClasses())
            if (type.getName().startsWith("java.util.concurrent.") && instrumentation.isModifiableClass(type))
                instrumentation.retransformClasses(type);
    }

    private TraceAgent() throws java.io.IOException {
        root = Path.of(System.getProperty("tq.root")).toRealPath();
        for (var method : Handoff.class.getDeclaredMethods())
            bridges.add(method.getName() + Type.getMethodDescriptor(method));
    }

    private static MethodInsnNode call(String name, String descriptor) {
        return new MethodInsnNode(INVOKESTATIC, HOOKS, name, descriptor, false);
    }

    /** Mark where submitted work begins. The work is the receiver, so the call itself stays as it was. */
    private boolean rewriteBegin(InsnList code, MethodInsnNode site) {
        if (site.getOpcode() != INVOKEINTERFACE && site.getOpcode() != INVOKEVIRTUAL) return false;
        String call = site.owner + "." + site.name + site.desc;
        String hook = switch (call) {
            case "java/lang/Runnable.run()V", "java/util/concurrent/FutureTask.run()V",
                 "kotlinx/coroutines/scheduling/Task.run()V" -> "run(Ljava/lang/Runnable;)V";
            case "java/util/concurrent/Callable.call()Ljava/lang/Object;" ->
                "call(Ljava/util/concurrent/Callable;)Ljava/lang/Object;";
            case "java/util/function/Supplier.get()Ljava/lang/Object;" ->
                "supply(Ljava/util/function/Supplier;)Ljava/lang/Object;";
            default -> null;
        };
        if (hook == null) return false;
        int split = hook.indexOf('(');
        code.set(site, call(hook.substring(0, split), hook.substring(split)));
        return true;
    }

    /** Mark a single() whose list comes straight from a wait, through nothing but casts and null checks. */
    private boolean rewriteSingle(InsnList code, MethodInsnNode site) {
        if (!site.owner.equals("kotlin/collections/CollectionsKt") || !site.name.equals("single")
                || Type.getArgumentTypes(site.desc).length != 1) return false;
        AbstractInsnNode from = site.getPrevious();
        while (from != null && (from.getOpcode() < 0 || from.getOpcode() == CHECKCAST || from.getOpcode() == DUP
                || from.getOpcode() == LDC || from instanceof MethodInsnNode check
                        && check.owner.equals("kotlin/jvm/internal/Intrinsics"))) from = from.getPrevious();
        if (!(from instanceof MethodInsnNode wait) || !wait.owner.equals(HOOKS)
                || !wait.name.equals("get") && !wait.name.equals("join")) return false;
        code.insertBefore(site, call("consumes", "()V"));
        code.insert(site, call("consumed", "()V"));
        return true;
    }

    /** Follow one value through locals, copies and casts to the instruction that made it. */
    private static final class Origins extends SourceInterpreter {
        Origins() { super(ASM8); }

        @Override public SourceValue copyOperation(AbstractInsnNode op, SourceValue from) { return from; }

        @Override public SourceValue unaryOperation(AbstractInsnNode op, SourceValue from) {
            return op.getOpcode() == CHECKCAST ? from : super.unaryOperation(op, from);
        }
    }

    private static Set<AbstractInsnNode> reachable(AbstractInsnNode start, AbstractInsnNode stop) {
        Set<AbstractInsnNode> seen = new HashSet<>();
        Deque<AbstractInsnNode> next = new ArrayDeque<>(List.of(start));
        while (!next.isEmpty()) {
            AbstractInsnNode op = next.pop();
            if (op == stop || !seen.add(op)) continue;
            int code = op.getOpcode();
            if (op instanceof JumpInsnNode jump) next.add(jump.label);
            if (op instanceof TableSwitchInsnNode table) {
                next.addAll(table.labels);
                next.add(table.dflt);
            } else if (op instanceof LookupSwitchInsnNode lookup) {
                next.addAll(lookup.labels);
                next.add(lookup.dflt);
            } else if (code != GOTO && code != ATHROW && (code < IRETURN || code > RETURN) && op.getNext() != null)
                next.add(op.getNext());
        }
        return seen;
    }

    /**
     * Tie a throw to the poll() whose null caused it. That holds when a null check tests this very result, and the
     * throw can follow the null branch but not the other one, short of polling again.
     */
    private boolean followPolls(String owner, MethodNode method) {
        InsnList code = method.instructions;
        Map<AbstractInsnNode, Integer> sites = new LinkedHashMap<>();
        for (AbstractInsnNode op : code.toArray())
            if (op instanceof MethodInsnNode call && call.name.equals("poll") && call.owner.startsWith("java/util/")
                    && call.getOpcode() != INVOKESPECIAL && call.getOpcode() != INVOKESTATIC) {
                try {
                    if (isA(call.owner, CONCURRENT + "BlockingQueue")) sites.put(call, ++pollSites);
                } catch (ClassNotFoundException ignored) {
                    // Not one of the JDK's queues, so rewrite() leaves it alone too.
                }
            }
        if (sites.isEmpty()) return false;
        Frame<SourceValue>[] frames;
        try {
            frames = new Analyzer<>(new Origins()).analyze(owner, method);
        } catch (AnalyzerException failure) {
            throw new IllegalStateException(failure);
        }
        Map<AbstractInsnNode, Integer> thrown = new LinkedHashMap<>(), checked = new LinkedHashMap<>();
        for (int i = 0; i < frames.length; i++) {
            AbstractInsnNode op = code.get(i);
            boolean isBranch = op.getOpcode() == IFNULL || op.getOpcode() == IFNONNULL;
            boolean isCheck = op instanceof MethodInsnNode call && call.owner.equals("kotlin/jvm/internal/Intrinsics")
                    && call.name.startsWith("checkNotNull");
            if (frames[i] == null || !isBranch && !isCheck) continue;
            int depth = isBranch ? 1 : Type.getArgumentTypes(((MethodInsnNode) op).desc).length;
            Set<AbstractInsnNode> origins = frames[i].getStack(frames[i].getStackSize() - depth).insns;
            AbstractInsnNode poll = origins.size() == 1 ? origins.iterator().next() : null;
            if (!sites.containsKey(poll)) continue;
            if (isCheck) {
                checked.put(op, sites.get(poll));
                continue;
            }
            AbstractInsnNode jump = ((JumpInsnNode) op).label, fall = op.getNext();
            boolean jumpsOnNull = op.getOpcode() == IFNULL;
            Set<AbstractInsnNode> otherwise = reachable(jumpsOnNull ? fall : jump, poll);
            for (AbstractInsnNode each : reachable(jumpsOnNull ? jump : fall, poll))
                if (each.getOpcode() == ATHROW && !otherwise.contains(each)) thrown.put(each, sites.get(poll));
        }
        sites.forEach((poll, site) -> {
            code.insert(poll, call("polled", "(Ljava/lang/Object;I)Ljava/lang/Object;"));
            code.insert(poll, new LdcInsnNode(site));
        });
        thrown.forEach((op, site) -> {
            code.insertBefore(op, new InsnNode(DUP));
            code.insertBefore(op, new LdcInsnNode(site));
            code.insertBefore(op, call("thrown", "(Ljava/lang/Throwable;I)V"));
        });
        checked.forEach((op, site) -> {
            code.insertBefore(op, new LdcInsnNode(site));
            code.insertBefore(op, call("checking", "(I)V"));
            code.insert(op, call("checked", "()V"));
        });
        return true;
    }

    private static boolean isA(String type, String parent) throws ClassNotFoundException {
        return Class.forName(parent.replace('/', '.'), false, null)
                .isAssignableFrom(Class.forName(type.replace('/', '.'), false, null));
    }

    /** Record each queue and future that this class makes. A call to its own super constructor makes none. */
    private boolean rewriteCreation(InsnList code, MethodInsnNode site, String superName) {
        if (!site.name.equals("<init>") || !site.owner.startsWith(CONCURRENT) || site.owner.equals(superName)) return false;
        try {
            if (!isA(site.owner, CONCURRENT + "BlockingQueue") && !isA(site.owner, CONCURRENT + "CompletableFuture"))
                return false;
        } catch (ClassNotFoundException ignored) {
            return false;
        }
        code.insert(site, call("created", "(Ljava/lang/Object;)V"));
        code.insert(site, new InsnNode(DUP));
        return true;
    }

    private boolean rewrite(InsnList code, MethodInsnNode site) {
        // A super call must stay one: as a hook it would call the override again, without end.
        if (site.getOpcode() == INVOKESPECIAL) return false;
        String name = site.name, desc = site.desc;
        if (name.equals("start") && desc.equals("()V") && site.getOpcode() == INVOKEVIRTUAL) {
            code.insertBefore(site, new InsnNode(DUP));
            code.insertBefore(site, call("start", "(Ljava/lang/Object;)V"));
            return true;
        }
        if (site.owner.equals("kotlinx/coroutines/CoroutineDispatcher") && name.equals("dispatch")
                && desc.endsWith("Ljava/lang/Runnable;)V")) {
            code.insertBefore(site, call("dispatch", "(Ljava/lang/Runnable;)Ljava/lang/Runnable;"));
            return true;
        }
        if (!site.owner.startsWith("java/util/")) return false;
        String receiver = switch (name) {
            case "submit" -> CONCURRENT + "ExecutorService";
            case "execute" -> CONCURRENT + "Executor";
            case "schedule" -> CONCURRENT + "ScheduledExecutorService";
            case "get" -> CONCURRENT + "Future";
            case "join", "complete" -> CONCURRENT + "CompletableFuture";
            case "poll", "take", "offer", "put" -> CONCURRENT + "BlockingQueue";
            case "add" -> "java/util/Collection";
            case "runAsync", "supplyAsync" -> "";
            default -> null;
        };
        if (receiver == null) return false;
        if (receiver.isEmpty()) {
            if (!site.owner.equals(CONCURRENT + "CompletableFuture")) return false;
        } else {
            if (site.getOpcode() == INVOKESTATIC) return false;
            // In particular, ConcurrentMap.get and AtomicReference.get are not waits.
            try {
                if (!isA(site.owner, receiver)) return false;
            } catch (ClassNotFoundException ignored) {
                return false;
            }
            desc = "(L" + receiver + ";" + desc.substring(1);
        }
        if (!bridges.contains(name + desc)) return false;
        code.set(site, call(name, desc));
        return true;
    }

    /** Class folders and jars built in the replay's copy. Android unit tests load their module from such a jar. */
    private boolean isFromProject(ProtectionDomain domain) {
        if (domain == null || domain.getCodeSource() == null) return false;
        try {
            return Path.of(domain.getCodeSource().getLocation().toURI()).toRealPath().startsWith(root);
        } catch (java.io.IOException | java.net.URISyntaxException | RuntimeException notAFile) {
            return false;
        }
    }

    /** The JVM drops what a transformer throws and runs the class untraced, so say it in the notes. */
    public byte[] transform(ClassLoader loader, String name, Class<?> redefining,
                            ProtectionDomain domain, byte[] bytes) {
        try {
            return trace(loader, name, domain, bytes);
        } catch (RuntimeException | LinkageError failure) {
            Handoff.note("failed " + name + ": " + failure);
            return null;
        }
    }

    private byte[] trace(ClassLoader loader, String name, ProtectionDomain domain, byte[] bytes) {
        if (name == null || name.startsWith("tq/trace/")) return null;
        boolean jdk = name.startsWith(CONCURRENT);
        if (loader == null && !jdk) return null;
        boolean collections = name.equals("kotlin/collections/CollectionsKt___CollectionsKt");
        boolean coroutine = name.startsWith("kotlinx/coroutines/");
        boolean threads = name.equals("kotlin/concurrent/ThreadsKt");
        boolean checks = name.equals("kotlin/jvm/internal/Intrinsics");
        if (!jdk && !checks && !collections && !coroutine && !threads && !isFromProject(domain)) return null;
        ClassReader reader = new ClassReader(bytes);
        ClassNode type = new ClassNode();
        reader.accept(type, 0);
        boolean modified = false;
        for (MethodNode method : type.methods) {
            InsnList code = method.instructions;
            boolean isProject = !jdk && !coroutine && !checks && !collections && !threads;
            if (isProject) modified |= followPolls(name, method);
            for (AbstractInsnNode op : code.toArray()) {
                if (op instanceof LineNumberNode mark && mark.line == line && source.equals(type.sourceFile)) {
                    AbstractInsnNode first = mark.getNext();
                    while (first != null && first.getOpcode() < 0) first = first.getNext();
                    if (first != null) {
                        code.insertBefore(first, call("hit", "()V"));
                        Handoff.note("loaded");
                        modified = true;
                    }
                } else if (collections && method.name.equals("single") && op.getOpcode() == ATHROW) {
                    code.insertBefore(op, new InsnNode(DUP));
                    code.insertBefore(op, new VarInsnNode(ALOAD, 0));
                    code.insertBefore(op, call("single", "(Ljava/lang/Throwable;Ljava/lang/Object;)V"));
                    modified = true;
                } else if (checks && op.getOpcode() == ATHROW) {
                    code.insertBefore(op, new InsnNode(DUP));
                    code.insertBefore(op, call("refused", "(Ljava/lang/Throwable;)V"));
                    modified = true;
                } else if (op instanceof MethodInsnNode site) {
                    modified |= rewriteBegin(code, site) || isProject && rewriteSingle(code, site)
                            || isProject && rewriteCreation(code, site, type.superName)
                            || (isProject || threads || coroutine && site.name.equals("dispatch")) && rewrite(code, site);
                }
            }
        }
        if (!modified) return null;
        ClassWriter writer = new ClassWriter(reader, ClassWriter.COMPUTE_MAXS);
        type.accept(writer);
        return writer.toByteArray();
    }
}

package tq.trace;

import java.lang.instrument.*;
import java.security.ProtectionDomain;
import java.nio.file.Path;
import java.util.*;
import java.util.concurrent.*;
import jdk.internal.org.objectweb.asm.*;
import jdk.internal.org.objectweb.asm.tree.*;
import static jdk.internal.org.objectweb.asm.Opcodes.*;

/** Instrument test and project call sites in the mutant test JVM only. */
public final class TraceAgent implements ClassFileTransformer {
    private static final String HOOKS = "tq/trace/Handoff";
    private static final String CONCURRENT = "java/util/concurrent/";
    private final Set<String> bridges = new HashSet<>();
    private final String source = System.getProperty("tq.source");
    private final int line = Integer.getInteger("tq.line");
    private final Path root;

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
        if (!jdk && !collections && !coroutine && !threads && !isFromProject(domain)) return null;
        ClassReader reader = new ClassReader(bytes);
        ClassNode type = new ClassNode();
        reader.accept(type, 0);
        boolean modified = false;
        for (MethodNode method : type.methods) {
            InsnList code = method.instructions;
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
                } else if (op instanceof MethodInsnNode site) {
                    boolean isProject = !jdk && !coroutine;
                    modified |= rewriteBegin(code, site) || isProject && rewriteSingle(code, site)
                            || isProject && rewriteCreation(code, site, type.superName)
                            || (isProject || coroutine && site.name.equals("dispatch")) && rewrite(code, site);
                }
            }
        }
        if (!modified) return null;
        ClassWriter writer = new ClassWriter(reader, ClassWriter.COMPUTE_MAXS);
        type.accept(writer);
        return writer.toByteArray();
    }
}

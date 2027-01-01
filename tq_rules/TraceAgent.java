package tq.trace;

import java.lang.instrument.*;
import java.security.ProtectionDomain;
import java.nio.file.Path;
import java.util.*;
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

    public static void premain(String options, Instrumentation instrumentation) throws java.io.IOException {
        instrumentation.addTransformer(new TraceAgent());
    }

    private TraceAgent() throws java.io.IOException {
        root = Path.of(System.getProperty("tq.root")).toRealPath();
        for (var method : Handoff.class.getDeclaredMethods())
            bridges.add(method.getName() + Type.getMethodDescriptor(method));
    }

    private static MethodInsnNode call(String name, String descriptor) {
        return new MethodInsnNode(INVOKESTATIC, HOOKS, name, descriptor, false);
    }

    private boolean rewrite(InsnList code, MethodInsnNode site) {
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
        if (!site.owner.startsWith(CONCURRENT)) return false;
        String receiver = switch (name) {
            case "submit" -> "ExecutorService";
            case "execute" -> "Executor";
            case "get" -> "Future";
            case "join" -> "CompletableFuture";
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
                Class<?> type = Class.forName(site.owner.replace('/', '.'), false, null);
                if (!Class.forName("java.util.concurrent." + receiver).isAssignableFrom(type)) return false;
            } catch (ClassNotFoundException ignored) {
                return false;
            }
            desc = "(L" + CONCURRENT + receiver + ";" + desc.substring(1);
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

    public byte[] transform(ClassLoader loader, String name, Class<?> redefining,
                            ProtectionDomain domain, byte[] bytes) {
        if (loader == null || name == null || name.startsWith("tq/trace/")) return null;
        boolean collections = name.equals("kotlin/collections/CollectionsKt___CollectionsKt");
        boolean coroutine = name.startsWith("kotlinx/coroutines/");
        boolean threads = name.equals("kotlin/concurrent/ThreadsKt");
        if (!collections && !coroutine && !threads && !isFromProject(domain)) return null;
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
                } else if (op instanceof MethodInsnNode site && (!coroutine || site.name.equals("dispatch"))) {
                    modified |= rewrite(code, site);
                }
            }
        }
        if (!modified) return null;
        ClassWriter writer = new ClassWriter(reader, ClassWriter.COMPUTE_MAXS);
        type.accept(writer);
        return writer.toByteArray();
    }
}

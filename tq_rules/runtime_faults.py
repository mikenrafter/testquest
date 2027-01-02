"""Compile one guarded JVM snapshot, then run each selection in a fresh test JVM."""
from collections import defaultdict
import hashlib
from itertools import combinations
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
from time import monotonic
from urllib.parse import unquote

from . import catches, gradle_adapter
from .test_runner import Run


def guard(source, candidates, flags):
    from .fault_guards import guard as rewrite
    return rewrite(source, candidates, flags)


# The original test task supplies the classpath, JVM
# options and framework. Distinct Test tasks isolate static state and reports.
# They must be ordered because child JVMs also read the selection file.
INIT = """
initscript {
    dependencies { classpath fileTree(dir: new File(gradle.gradleHomeDir, "lib"), include: "asm-*.jar") }
}
// Bootstrap arguments are ordered and typed. A method handle can change even
// when the surrounding class, declared methods and number of calls all match.
class TqNames {
    static Object constant(Object value) {
        if (value instanceof org.objectweb.asm.Handle) {
            return ['handle', value.tag, value.owner, value.name, value.desc, value.isInterface()]
        }
        if (value instanceof org.objectweb.asm.Type) return ['type', value.descriptor]
        if (value instanceof org.objectweb.asm.ConstantDynamic) {
            def args = (0..<value.bootstrapMethodArgumentCount).collect {
                constant(value.getBootstrapMethodArgument(it))
            }
            return ['dynamic', value.name, value.descriptor, constant(value.bootstrapMethod), args]
        }
        if (value instanceof Float) return ['float', Float.floatToRawIntBits(value)]
        if (value instanceof Double) return ['double', Double.doubleToRawLongBits(value)]
        return [value.getClass().name, value]
    }

    static Object annotationValue(value) {
        if (value instanceof org.objectweb.asm.tree.AnnotationNode) {
            def elements = [:]
            def pairs = value.values ?: []
            for (int i = 0; i < pairs.size(); i += 2) {
                elements[pairs[i]] = annotationValue(pairs[i + 1])
            }
            return [value.desc, elements.sort()]
        }
        if (value instanceof List || value.getClass().isArray()) {
            return value.collect { annotationValue(it) }
        }
        return constant(value)
    }

    static void annotations(entries, owner, node) {
        for (def visibility in ['visible', 'invisible']) {
            node[visibility + 'Annotations']?.each { a ->
                // SMAP embeds line numbers, including the file length after adding TqFlags.
                if (a.desc == 'Lkotlin/jvm/internal/SourceDebugExtension;') {
                    entries.add(['annotation', owner, visibility, a.desc])
                } else if (a.desc != 'Lkotlin/Metadata;') {
                    entries.add(['annotation', owner, visibility, annotationValue(a)])
                }
            }
            node[visibility + 'TypeAnnotations']?.each { a ->
                entries.add(['typeAnnotation', owner, visibility, a.typeRef, a.typePath?.toString(),
                             annotationValue(a)])
            }
            if (node instanceof org.objectweb.asm.tree.MethodNode) {
                node[visibility + 'ParameterAnnotations']?.eachWithIndex { values, i ->
                    values?.each { a ->
                        entries.add(['parameterAnnotation', owner, visibility, i, annotationValue(a)])
                    }
                }
            }
        }
    }

    static List inventory(node) {
        def entries = [['class', node.signature, node.superName, node.interfaces]]
        annotations(entries, 'class', node)
        node.recordComponents?.each {
            def owner = ['component', it.name, it.descriptor, it.signature]
            entries.add(owner)
            annotations(entries, owner, it)
        }
        node.innerClasses.each {
            entries.add(['inner', it.name, it.outerName, it.innerName, it.access])
        }
        node.nestMembers?.each { entries.add(['nest', it]) }
        node.fields.each {
            def field = ['field', it.name, it.desc, it.access, it.signature]
            entries.add(field)
            annotations(entries, field, it)
        }
        node.methods.each { method ->
            def member = ['method', method.name, method.desc, method.access, method.signature, method.exceptions]
            entries.add(member)
            annotations(entries, member, method)
            if (method.annotationDefault != null) {
                entries.add(['default', member, annotationValue(method.annotationDefault)])
            }
            for (insn in method.instructions) {
                if (insn instanceof org.objectweb.asm.tree.InvokeDynamicInsnNode) {
                    entries.add(['indy', method.name, method.desc, insn.name, insn.desc,
                        constant(insn.bsm), insn.bsmArgs.collect { constant(it) }])
                }
            }
        }
        // Sort the records, retaining duplicate sites and altMetafactory flags.
        return entries.collect { groovy.json.JsonOutput.toJson(it) }.sort()
    }
}

gradle.projectsEvaluated {
    if (gradle.parent != null) return
    def dir = new File(System.getProperty('tq.batch'))
    def plan = new groovy.json.JsonSlurper().parse(new File(dir, 'plan.json'))
    def original = gradle.rootProject.tasks.getByPath(plan.task)
    def project = original.project
    // Inspect the class files from this compilation, before any test JVM starts.
    // SourceFile alone can refer to the *definition* of an inlined function.
    // EnclosingMethod also identifies the caller that emitted the new class.
    def check = project.tasks.create('tqClasses')
    check.dependsOn(plan.compile)
    check.doLast {
        def classes = [:]
        def paths = [:]
        def clean = new File(plan.clean)
        def baseline = System.getProperty('tq.inventory') == 'clean'
        gradle.taskGraph.allTasks.findAll { it.name.startsWith('compile') }.each { compiler ->
            compiler.outputs.files.asFileTree.matching { include '**/*.class' }.each { file ->
                def node = new org.objectweb.asm.tree.ClassNode()
                def reader = new org.objectweb.asm.ClassReader(file.bytes)
                reader.accept(node, reader.SKIP_FRAMES)
                def key = compiler.path + ':' + node.name
                def pkg = node.name.substring(0, node.name.lastIndexOf('/') + 1)
                def source = node.sourceFile ? compiler.path + ':' + pkg + node.sourceFile : null
                def name = node.name.tokenize('/').last()
                if (!baseline && plan.helpers.containsKey(name)) {
                    if (source) paths[source] = plan.helpers[name]
                } else {
                    classes.get(key, []).add([source,
                        node.outerClass ? compiler.path + ':' + node.outerClass : null,
                        node.outerMethod, node.outerMethodDesc, node.nestHostClass, node.access,
                        TqNames.inventory(node)])
                }
            }
        }
        classes.values().each { rows ->
            if (rows.size() > 1) rows.sort { groovy.json.JsonOutput.toJson(it) }
        }
        if (baseline) {
            clean.text = groovy.json.JsonOutput.toJson(classes)
            return
        }
        def originalClasses = new groovy.json.JsonSlurper().parse(clean)
        def sources = plan.helpers.values() as Set
        def changed = sources - paths.values()
        (originalClasses.keySet() + classes.keySet()).each { key ->
            if (originalClasses[key] == classes[key]) return
            def files = [originalClasses, classes].collectMany { inventory ->
                (inventory[key] ?: []).collectMany { row ->
                    def outer = row[1] ? inventory[row[1]] : null
                    [row[0]] + (outer ?: []).collect { it[0] }
                }
            }.findResults { it ? paths[it] : null }
            changed.addAll(files ?: sources)
        }
        if (changed) {
            new File(dir, 'changed.json').text = groovy.json.JsonOutput.toJson(changed)
            throw new GradleException('guard changed emitted classes')
        }
    }
    if (System.getProperty('tq.inventory') == 'clean') return
    def aggregate = project.tasks.create('tqReplay')
    def previous = null
    plan.runs.eachWithIndex { run, i ->
        def target = new File(dir, i.toString())
        def task = project.tasks.create("tqRun$i", Test)
        original.copyTo(task)
        task.testClassesDirs = original.testClassesDirs
        task.classpath = original.classpath
        task.javaLauncher.set(original.javaLauncher)
        task.dependsOn(check)
        task.dependsOn(original.dependsOn)
        if (original.options instanceof org.gradle.api.tasks.testing.junitplatform.JUnitPlatformOptions) {
            task.useJUnitPlatform { copyFrom(original.options) }
        } else if (original.options instanceof org.gradle.api.tasks.testing.junit.JUnitOptions) {
            task.useJUnit {
                includeCategories(original.options.includeCategories as String[])
                excludeCategories(original.options.excludeCategories as String[])
            }
        } else {
            throw new GradleException('tq requires a JUnit test task')
        }
        task.filter.setIncludePatterns(run.test)
        task.reports.junitXml.outputLocation.set(target)
        task.reports.junitXml.required.set(true)
        task.reports.html.required.set(false)
        task.ignoreFailures = true
        task.timeout.set(java.time.Duration.ofSeconds(plan.timeout))
        task.outputs.upToDateWhen { false }
        if (previous) task.mustRunAfter(previous)
        previous = task
        aggregate.dependsOn(task)
        def flags = new File(dir, 'flags')
        def suiteStatus = null
        task.doFirst {
            flags.text = run.flags
            new File(dir, "started-$i").createNewFile()
        }
        task.afterSuite { desc, result ->
            if (!desc.parent) suiteStatus = result.resultType.name()
        }
        // A worker can die after reporting a suite. Confirm only after the
        // Test action has finished writing its XML and returned normally.
        task.doLast {
            if (flags.text != run.flags) throw new GradleException('tq switches changed')
            if (suiteStatus != null) new File(dir, "status-$i").text = suiteStatus
        }
    }
}
"""


def diagnostic_paths(result, directory, guarded):
    """Only compiler diagnostics naming a guarded source can narrow a retry."""
    if result is None or result.returncode != 1:
        return set()
    paths = set()
    for line in ((result.stderr or "") + "\n" + (result.stdout or "")).splitlines():
        line = line.strip()
        if not gradle_adapter.compiler_diagnostic(line):
            continue
        source = line.removeprefix("e: ").removeprefix("[ksp] ")
        name = source.removeprefix("file://").partition(":")[0]
        if source.startswith("file://"):
            name = unquote(name)
        path = (directory / name).resolve()
        if path.is_relative_to(directory):
            relative = path.relative_to(directory).as_posix()
            if relative in guarded:
                paths.add(relative)
    return paths


class Batch:
    def __init__(self, plan, template, task):
        self.plan, self.template, self.task = plan, template, task
        self.root = Path(tempfile.mkdtemp(dir=plan.temp, prefix="toggles-")).resolve()
        self.directory = self.root / "source"
        self.paths = {}
        self.candidates = {}
        self.selected = defaultdict(dict)
        self.refused = {}
        self.results = {}
        self.unconfirmed = {}
        self.groups = defaultdict(list)
        self.guarded_compiles = 0

    def selections(self):
        enabled = self.candidates.keys() - self.refused.keys()
        if not enabled:
            return
        for selector, candidates in self.selected.items():
            yield selector, ()
            for key in candidates:
                if key in enabled:
                    yield selector, (key,)
        # A fatal combination must not prevent a later selector's control or
        # single-fault executions. Only combinations follow this point.
        for selector, candidates in self.selected.items():
            if self.plan.mode == "pairs":
                for pair in combinations(sorted(enabled), 2):
                    a, b = pair
                    if ((a in candidates or b in candidates)
                            and self.candidates[a]["path"] == self.candidates[b]["path"]):
                        yield selector, pair
            elif self.plan.mode == "all":
                yield selector, "all"

    def prepare(self):
        files = defaultdict(list)
        for candidate in self.candidates.values():
            files[candidate["path"]].append(candidate)
        shutil.copytree(self.plan.base, self.directory, symlinks=True)
        for path, edits in files.items():
            product = self.directory / path
            if product.suffix not in {".java", ".kt"}:
                for edit in edits:
                    self.refused[edit["id"]] = "Only method edits in .kt or .java files can use JVM toggles"
                continue
            source, refused = guard(product.read_bytes().decode(), edits, self.root / "flags")
            self.refused.update(refused)
            try:
                product.write_bytes(source.encode())
            except PermissionError as error:
                # A read-only copy must not prevent replay of the other notes.
                self.refuse_remaining(f"Cannot write guarded source: {error}")
                return
        if not self.candidates.keys() - self.refused.keys():
            return
        plan = self.plan
        script = self.root / "init.gradle"
        script.write_text(INIT)
        command = gradle_adapter.compile_command(self.template, "{test}", self.task)
        prefix = self.task.rpartition(":")[0]
        options = ["--no-configuration-cache", f"--init-script={script}", f"-Dtq.batch={self.root}"]
        timeout = int(plan.environment.get("TQ_GRADLE_TIMEOUT", "600"))
        if timeout <= 0:
            raise ValueError("TQ_GRADLE_TIMEOUT must be positive.")
        test_task = next(arg for arg in self.template[1:] if gradle_adapter.task_name(arg))
        clean = plan.inventories.setdefault(command, self.root / "clean.json")
        request = dict(task=":" + test_task.lstrip(":"), compile=self.task, clean=str(clean), timeout=timeout)
        config = self.root / "plan.json"
        config.write_text(json.dumps(request))

        def inventory():
            argv = [*command, prefix + ":tqClasses", *options, "-Dtq.inventory=clean"]
            result, error = catches.invoke(argv, plan.cache.control, plan.environment, timeout=timeout)
            if result is None or result.returncode:
                return "error", error if result is None else (result.stderr or result.stdout)[-1200:]
            return "pass", ""

        if plan.cache.control is None:
            plan.cache.control = shutil.copytree(plan.base, self.root / "control", symlinks=True)
        outcome, detail, _ = plan.cache.run(command, None, inventory)
        if outcome != "pass":
            self.refuse_remaining("Clean class inventory failed. Check the Gradle compile task. " + detail)
            return
        if not clean.is_file():
            self.refuse_remaining("Gradle did not write the clean class inventory. Check the tqClasses task.")
            return

        from .fault_guards import helper_name
        changed = self.root / "changed.json"
        for attempt in range(2):
            selections = list(self.selections())
            if not selections:
                return
            helpers = {helper_name(path): path for path, edits in files.items()
                       if any(edit["id"] not in self.refused for edit in edits)}
            runs = [dict(test=test, flags="all" if ids == "all" else ",".join(ids)) for test, ids in selections]
            config.write_text(json.dumps(dict(request, runs=runs, helpers=helpers)))
            argv = [*command, prefix + ":tqReplay", *options]
            if "--continue" not in argv:
                argv.append("--continue")
            self.guarded_compiles += 1
            result, error = self.invoke_tasks(argv, len(runs), timeout)
            if changed.exists():
                names = set(json.loads(changed.read_text()))
                changed.unlink()
                reason = "guard changed emitted classes. Edit a smaller expression that does not duplicate a call"
            elif not any(self.root.glob("started-*")) and (
                    names := diagnostic_paths(result, self.directory, helpers.values())):
                reason = "guard failed to compile. Use a smaller expression with the original static type"
            else:
                self.collect(selections, result, error)
                return
            if attempt:
                self.refuse_remaining(reason + " (retry limit reached)")
                return
            for path, edits in files.items():
                if path in names:
                    shutil.copyfile(plan.base / path, self.directory / path)
                    for edit in edits:
                        self.refused.setdefault(edit["id"], reason)

    def invoke_tasks(self, argv, count, timeout):
        # Gradle interrupts each Test task independently. Keep a client watchdog
        # for a stalled compilation or a worker that ignores the interrupt.
        current = -1
        deadline = monotonic() + timeout

        def stalled():
            nonlocal current, deadline
            while current + 1 < count and (self.root / f"started-{current + 1}").exists():
                current += 1
                deadline = monotonic() + timeout + 10  # allow Gradle to reap the worker
            if monotonic() >= deadline:
                raise subprocess.TimeoutExpired(argv, timeout)
            return False

        return catches.invoke(argv, self.directory, self.plan.environment,
                              timeout=timeout + count * (timeout + 10), cancelled=stalled)

    def refuse_remaining(self, reason):
        self.refused.update(dict.fromkeys(self.candidates.keys() - self.refused.keys(), reason))

    def collect(self, selections, result, error):
        failed = result is None or result.returncode != 0
        failure = error if result is None else (result.stderr or result.stdout or "").strip()[-1200:]
        if not any(self.root.glob("status-*")) and not any(self.root.glob("started-*")):
            reason = ("Guarded Gradle batch failed. Check the test task or narrow the edit. " + failure
                      if failed else "Gradle did not confirm the control. Use a JUnit test task with XML reports")
            self.refuse_remaining(reason)
            return
        for i, (test, ids) in enumerate(selections):
            report = dict(selector=test, fresh_xml=False, exactly_one=False)
            status = self.root / f"status-{i}"
            state = status.read_text() if status.exists() else ""
            if state in {"SUCCESS", "FAILURE"}:
                command = [part.replace("{test}", test) for part in self.template]
                # Only derived singles identify one source line. Trace on an edited
                # copy later, never on the shared guarded build or a group.
                edit = self.candidates[ids[0]] if len(ids) == 1 else None
                outcome, detail = gradle_adapter.run_once(
                    command, self.directory, self.paths[test], test, self.plan.environment,
                    candidate=edit if edit and "target" in edit else None,
                    baseline=not ids, report=report, captured=(self.root / str(i), state == "FAILURE"))
            elif failed and (ids == "all" or len(ids) > 1):
                if (self.root / f"started-{i}").is_file():
                    outcome, detail = "crashed", failure
                else:
                    outcome, detail = "not-run", "Gradle stopped before this set completed."
            else:
                outcome, detail = "error", "Gradle did not confirm a complete test execution."
            run = Run("junit", outcome, detail)
            if ids == "all" or len(ids) > 1:
                active = sorted(self.candidates.keys() - self.refused.keys()) if ids == "all" else list(ids)
                failed_test = state == "FAILURE" or outcome == "crashed"
                self.groups[test].append(dict(attribution="set", active=active, outcome=outcome, detail=detail,
                                              test=test, failed_tests=[test] if failed_test else []))
            elif state not in {"SUCCESS", "FAILURE"} or not report["exactly_one"]:
                what = "single" if ids else "control"
                self.unconfirmed[test, ids] = f"Guarded {what} unconfirmed. Replaying from source. " + (
                    failure if failed else detail)
            else:
                self.results[test, ids] = run, report

    def fallback(self, test, key):
        return (self.refused.get(key) or self.unconfirmed.get((test, ()))
                or self.unconfirmed.get((test, (key,))))

    def control(self, test):
        return self.results[test, ()][0]

    def result(self, test, key):
        run, report = self.results[test, (key,)]
        return dict(self.candidates[key], selector=test, compiled=True, report=report.copy(),
                    outcome=run.outcome, detail=run.detail, active=[key])

    def sets(self, test):
        return self.groups[test]


def materialize(base, temp, environment, *, patch=None, pin=None):
    """Let the normal applier define the exact edit. Accept only one production file."""
    from . import pinned_mutants

    if pin:
        path = pin.file
    else:
        try:
            patch = catches.relative_patch(base, patch)
        except ValueError:
            return None
        result, _ = catches.invoke(["git", "apply", "--numstat", "-z", "--", str(patch)], base, environment)
        if not result or result.returncode or result.stdout.count("\0") != 1:
            return None
        path = Path(result.stdout.rstrip("\0").split("\t", 2)[-1])
    if (path.is_absolute() or ".." in path.parts or path.suffix not in {".java", ".kt"}
            or (base / path).resolve() != base / path or not (base / path).is_file()
            or not any(parent.name == "main" and parent.parent.name == "src" for parent in path.parents)):
        return None
    with tempfile.TemporaryDirectory(dir=temp) as scratch:
        root = Path(scratch)
        (root / path).parent.mkdir(parents=True)
        shutil.copy2(base / path, root / path)
        if pin:
            if pinned_mutants.apply(root, pin).outcome is not None:
                return None
        else:
            applied, _ = catches.invoke(["git", "apply", "--", str(patch)], root, environment)
            if not applied or applied.returncode:
                return None
        target = root / path
        if (target.is_symlink() or not target.is_file()
                or target.stat().st_mode != (base / path).stat().st_mode):
            return None
        before, after = (base / path).read_bytes().decode(), target.read_bytes().decode()
    if before == after:
        return None
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end, replacement = len(before), len(after)
    while min(end, replacement) > start and before[end - 1] == after[replacement - 1]:
        end -= 1
        replacement -= 1
    return dict(path=str(path), source_hash=hashlib.sha256(before.encode()).hexdigest(),
                id=hashlib.sha256(str(path).encode() + b"\0" + after.encode()).hexdigest(),
                start=len(before[:start].encode()), end=len(before[:end].encode()),
                before=before[start:end], after=after[start:replacement])


class Plan:
    def __init__(self, base, temp, environment, command, compile_task, mode, cache=None):
        self.base, self.temp = base, temp
        self.environment, self.command = environment, command
        self.compile_task, self.mode = compile_task, mode
        self.cache = cache or catches.CompilationCache(None)
        self.inventories = {}
        self.batches = {}
        self.derived = {}
        self.explicit = {}
        self.reasons = {}

    def register(self, path, test, candidates):
        template = tuple(shlex.split(self.command or gradle_adapter.command(path)))
        if sum(part.count("{test}") for part in template) != 1 or "{test}" not in template:
            return None
        argv = [part.replace("{test}", test) for part in template]
        try:
            task = gradle_adapter.compilation_task(argv, path, test, explicit=self.compile_task)
        except ValueError:
            return None
        if not gradle_adapter.project_exists(self.base, path):
            return None
        if (template, task) not in self.batches:
            self.batches[template, task] = Batch(self, template, task)
        batch = self.batches[template, task]
        batch.paths[test] = path
        for candidate in candidates:
            batch.candidates[candidate["id"]] = candidate
            batch.selected[test][candidate["id"]] = candidate
        return batch

    def add_explicit(self, key, path, test, **edit):
        try:
            candidate = materialize(self.base, self.temp, self.environment, **edit)
        except (OSError, ValueError):
            candidate = None
        if candidate:
            batch = self.register(path, test, [candidate])
            if batch:
                self.explicit[key] = batch, candidate["id"]
                return
        self.reasons[key] = "Use a single production method edit and one exact Gradle --tests selector."

    def prepare(self):
        for batch in self.batches.values():
            batch.prepare()
        for key, (batch, fault) in self.explicit.items():
            if fault in batch.refused:
                self.reasons[key] = batch.refused[fault]

    def replay(self, key, selector):
        if key not in self.explicit or key in self.reasons:
            return None
        batch, fault = self.explicit[key]
        if batch.fallback(selector, fault):
            return None
        clean = batch.control(selector)
        if clean.outcome != "pass":
            return "error", "Isolated guarded baseline did not pass. " + clean.detail
        result = batch.result(selector, fault)
        return {"assertion": "red", "pass": "green"}.get(result["outcome"], "error"), result["detail"]

    def annotate(self, row, key, selector):
        if key in self.explicit:
            row["guarded_compiles"] = self.explicit[key][0].guarded_compiles
        if key in self.reasons:
            row["fallback"] = self.reasons[key]
        elif key in self.explicit:
            batch, fault = self.explicit[key]
            if reason := batch.fallback(selector, fault):
                row["fallback"] = reason
            else:
                row.update(active=[fault], fault_sets=batch.sets(selector))


def prepare(base, temp, environment, command, compile_task, mode, notes, manifests, pins, build, cache=None):
    if mode == "source":
        return None
    plan = Plan(base, temp, environment, command, compile_task, mode, cache)
    for index, manifest in manifests.items():
        path, _, selector = notes[index][:3]
        if manifest["mutants"]:
            plan.derived[index] = plan.register(path, selector, manifest["mutants"])
            if plan.derived[index] is None:
                manifest["fallback"] = ("Cannot share this build. Use a direct Gradle test task with "
                                        "{test} only after --tests")
    for index, (path, _, selector, _, patch, _) in enumerate(notes):
        if patch and path.suffix in {".kt", ".java", ".kts"}:
            if build:
                plan.reasons[index] = "A custom build command needs source replay. Use a direct Gradle task."
            else:
                plan.add_explicit(index, path, selector, patch=patch.strip())
    for pin, name, matches in pins:
        if len(matches) == 1:
            path, test = matches[0]
            plan.add_explicit((pin.id, name), path, test.identifier, pin=pin)
    plan.prepare()
    return plan

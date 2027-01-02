from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from threading import local, Lock
from functools import partial
import hashlib
import io
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
from time import monotonic
from pathlib import Path

from . import repo
from .ast_grep_languages import C_LANGUAGES, ECMASCRIPT_LANGUAGES
from .source import note_owners, scan_paths
from .quality_notes import catches_notes, fault_note, notes_by_test


TIMEOUT = 60
EXPERIMENTAL_HANDOFF = "caught-crash-handoff (experimental)"


def submodules(repository, revision):
    """Map each gitlink path the revision pins (the index when revision is None) to its commit."""
    listing = (repo.git(repository, "ls-files", "-s", "-z") if revision is None
               else repo.git(repository, "ls-tree", "-r", "-z", revision))
    pins = {}
    for entry in listing.split(b"\0"):
        if not entry.startswith(b"160000 "):
            continue
        meta, _, name = entry.partition(b"\t")
        fields = meta.split()
        # The index lists a conflicted gitlink once per stage. Keep one entry; worktree copies ignore the commit.
        pins.setdefault(Path(os.fsdecode(name)), (fields[1] if revision is None else fields[2]).decode())
    return pins


def available(repository, commit=None):
    """Whether a submodule checkout is a usable repository, holding commit when one is given."""
    if not (repository / ".git").exists():
        return False
    try:
        repo.git(repository, "rev-parse", "--git-dir")
        if commit is not None:
            repo.git(repository, "cat-file", "-e", f"{commit}^{{commit}}")
    except subprocess.CalledProcessError:
        return False
    return True


def snapshot(repository, destination, worktree, revision, prefix=Path()):
    """Copy the revision (or tracked working files) into destination/prefix, submodules included.

    Symlinks are checked against the whole replay copy, so a submodule may link to a superproject file.
    A submodule that is not checked out, or lacks its pinned commit, stays an empty directory.
    """
    pins = submodules(repository, None if worktree else revision)
    for relative, commit in pins.items():
        inner = repository / relative
        (destination / prefix / relative).mkdir(parents=True, exist_ok=True)
        if available(inner, None if worktree else commit):
            snapshot(inner, destination, worktree, commit, prefix / relative)
    if not worktree:
        archive = repo.git(repository, "archive", f"--prefix={prefix.as_posix()}/" if prefix.parts else "--prefix=",
                           revision)
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(destination, filter="data")
        return

    for relative in repo.tracked(repository):
        if relative in pins:
            continue
        source = repository / relative
        if source.parent.resolve() != source.parent:
            raise ValueError(f"Tracked file has a symlinked parent directory: {relative}")
        output = destination / prefix / relative
        if source.is_symlink():
            target = source.readlink()
            if target.is_absolute() or not (output.parent / target).resolve().is_relative_to(destination):
                raise ValueError(f"Tracked symlink leaves the replay copy: {prefix / relative}")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.symlink_to(target)
        elif source.is_file():
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, output)


def communicate(process, timeout, cancelled):
    if cancelled is None:
        return process.communicate(timeout=timeout)
    deadline = monotonic() + timeout
    while not cancelled():
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        try:
            return process.communicate(timeout=min(remaining, 0.1))
        except subprocess.TimeoutExpired:
            continue
    raise InterruptedError("Process cancelled by the Cargo JSON wrapper")


def invoke(command, directory, environment, *, timeout=TIMEOUT, cancelled=None, on_timeout=None):
    try:
        with subprocess.Popen(command, cwd=directory, env=environment, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, errors="replace",
                              start_new_session=True) as process:
            try:
                out, err = communicate(process, timeout, cancelled)
            except BaseException as error:
                try:
                    if on_timeout is not None and isinstance(error, subprocess.TimeoutExpired):
                        on_timeout()
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate()
                raise
            return subprocess.CompletedProcess(command, process.returncode, out, err), ""
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, str(error)


def relative_patch(directory, patch):
    path = (directory / patch).resolve()
    if Path(patch).is_absolute() or not path.is_relative_to(directory) or not path.is_file():
        raise ValueError(f"Patch must name a file in the replay snapshot: {patch}")
    return path


def build_failure(command, directory, environment):
    result, error = invoke(command, directory, environment)
    if result is None:
        return error
    if result.returncode:
        return f"Exit {result.returncode}. {(result.stderr or result.stdout).strip()}".strip()
    return None


def replay(base, patch, command, temp, environment, *, build=None, run_test=None):
    try:
        path = relative_patch(base, patch)
    except ValueError as error:
        return "patch-failed", str(error)

    with tempfile.TemporaryDirectory(dir=temp, prefix="fault-") as directory:
        mutant = Path(directory) / "mutant"
        shutil.copytree(base, mutant, symlinks=True)
        applied, error = invoke(["git", "apply", "--", str(path)], mutant, environment)
        if not applied or applied.returncode != 0:
            return "patch-failed", error or applied.stderr.strip()

        baseline = Path(directory) / "baseline"
        shutil.copytree(base, baseline, symlinks=True)
        if build and (failure := build_failure(build, baseline, environment)) is not None:
            return "error", f"Baseline build failed. {failure}"
        if run_test:
            clean = run_test(baseline)
            if clean.outcome == "refused":
                return "error", clean.detail
            if clean.outcome != "pass":
                return "error", f"Baseline did not pass. {clean.detail}"
        else:
            clean, error = invoke(command, baseline, environment)
            if not clean or clean.returncode:
                detail = error or (clean.stderr or clean.stdout).strip()
                return "error", f"Baseline did not pass. {detail}"

        if build and (failure := build_failure(build, mutant, environment)) is not None:
            return "error", f"Mutant build failed. {failure}"
        if run_test:
            result = run_test(mutant)
            return {"assertion": "red", "pass": "green", "error": "error", "refused": "error"}[result.outcome], result.detail
        result, error = invoke(command, mutant, environment)
        if not result:
            return "error", error
        if result.returncode == 0:
            return "green", ""
        if result.returncode in {1, 101} or (build and (
                result.returncode > 0 or result.returncode == -signal.SIGABRT)):
            return "red", (result.stderr or result.stdout).strip()
        return "error", f"Test command exited {result.returncode}. {(result.stderr or result.stdout).strip()}"


def may_hold_notes(path):
    """Whether a file tq could not read may hold a `catches:` note. A broken file that a replayed test
    imports still fails that test's baseline run."""
    try:
        source = path.read_bytes()
        return b"catches:" in source or (path.suffix in {".kt", ".kts", ".java"} and b"tq-mutant" in source)
    except OSError:
        return True


def tree_hash(directory):
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if not (path.is_file() or path.is_symlink()):
            continue
        relative = str(path.relative_to(directory))
        content = str(path.readlink()).encode() if path.is_symlink() else path.read_bytes()
        digest.update(relative.encode() + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def build_identity(base, argv, task, environment, source_tree):
    java = (str(Path(environment["JAVA_HOME"]) / "bin/java") if environment.get("JAVA_HOME")
            else shutil.which("java", path=environment.get("PATH")))
    toolchain = {}
    if java:
        executable = Path(java).resolve()
        for name, path in (("java", executable), ("jdk_release", executable.parent.parent / "release")):
            if path.is_file():
                toolchain[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    import json
    task_hash = hashlib.sha256(json.dumps([argv, task], separators=(",", ":")).encode()).hexdigest()
    return dict(source_tree=source_tree, task_fingerprint=task_hash, toolchain=toolchain,
                compile_task=task, dependency_verdict_cache="disabled",
                cache="run-local-clean-compile-and-rejections",
                environment={key: environment[key] for key in
                             ("JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "TQ_GRADLE_TIMEOUT")
                             if key in environment})


class CompilationCache:
    """Share one clean gate and identical rejections within a single replay snapshot."""

    def __init__(self, control):
        self.control = control
        self.control_lock = Lock()
        self.locks = {}
        self.results = {}
        self.batches = {}
        self.batch_passes = {}
        self.isolated = {}
        self.clean_traces = {}

    def add_control(self, path, selector, command, compile_task):
        from . import gradle_adapter

        template = shlex.split(command or gradle_adapter.command(path))
        if ("{test}" not in template or template[template.index("{test}") - 1] != "--tests"
                or sum(part.count("{test}") for part in template) != 1):
            return
        argv = [part.replace("{test}", selector) for part in template]
        try:
            task = gradle_adapter.compilation_task(argv, path, selector, explicit=compile_task)
        except ValueError:
            return  # The individual replay reports the validation error.
        self.batches.setdefault((tuple(template), task), []).append(selector)

    def baseline(self, runner, path, selector, task, argv):
        from . import gradle_adapter
        from .test_runner import runner_environment

        key = tuple(runner.template), task
        batch = self.batches.pop(key, [])
        if len(batch) > 1 and len(set(batch)) == len(batch):
            outcome, _ = gradle_adapter.run(argv, self.control, path, selector, runner_environment(self.control),
                                            compiled=True, baseline=True, controls=batch)
            if outcome == "pass":
                self.batch_passes[key] = set(batch)
        if selector in self.batch_passes.get(key, ()):
            return None  # Safe to try edits, insufficient to credit a kill.
        return self.isolated_control(runner, path, selector, task)

    def isolated_control(self, runner, path, selector, task):
        # The caller holds control_lock across the lookup and the clean Gradle run.
        key = tuple(runner.template), task, selector
        if key not in self.isolated:
            self.isolated[key] = runner.run(self.control, path, selector, compiled=True, baseline=True)
        return self.isolated[key]

    def clean_trace(self, runner, path, selector, task):
        """Trace the clean test once, whatever number of its faults ask for it. Raise each of them the same error."""
        from . import gradle_adapter
        from .test_runner import runner_environment

        key = tuple(runner.template), task, selector
        with self.control_lock:
            if key not in self.clean_traces:
                argv = [part.replace("{test}", selector) for part in runner.template]
                try:
                    self.clean_traces[key] = gradle_adapter.trace_clean(argv, self.control, path, selector,
                                                                        runner_environment(self.control))
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    self.clean_traces[key] = error
        if isinstance(self.clean_traces[key], Exception):
            raise self.clean_traces[key]
        return self.clean_traces[key]

    def run(self, command, edit, build):
        key = command, edit
        # Different edits can compile concurrently in separate workers.
        with self.locks.setdefault(key, Lock()):
            if key in self.results:
                return *self.results[key], True
            outcome, detail = build()
            if outcome in {"rejected", "compile-rejected"} or (edit is None and outcome == "pass"):
                self.results[key] = outcome, detail
            return outcome, detail, False


def source_evidence(manifest, selector, source_commit, source_tree):
    return dict(manifest, seed=manifest["operator_set"], source_commit=source_commit,
                source_tree=source_tree, selector=selector,
                baseline=dict(outcome="not-run", detail=""), attempted=0,
                compile=dict(passed=0, rejected=0, errors=0), executed=0,
                assertion_kills=0, crash_kills=0, survivors=0, execution_errors=0, mutants=[])


def script_replay(base, path, selector, manifest, environment, source_commit, source_tree, emit, classifier):
    import json

    evidence = source_evidence(manifest, selector, source_commit, source_tree)
    if not manifest["mutants"]:
        return "inconclusive", "; ".join(manifest["gaps"]), evidence
    probe = Path(__file__).resolve().with_name("unittest_probe.py")
    argv = [sys.executable, "-I", "-B", str(probe), classifier, selector, str(path)]
    evidence["test_command"] = argv

    def run(directory, edit=None):
        args = [edit["path"], str(edit["line"])] if edit else []
        result, error = invoke([*argv, *args], directory, environment)
        if result is None:
            if "timed out" in error:
                return "error", "timeout, no frame on the changed line. " + error
            return "error", error
        if result.returncode == 0:
            try:
                name, outcome, detail = json.loads(result.stdout.splitlines()[-1])
                if name == selector and outcome in {"pass", "assertion", "caught-crash", "error"}:
                    return outcome, detail
            except (IndexError, TypeError, ValueError):
                pass
        return "error", f"No exact {classifier} result. " + result.stderr.strip()

    def run_edit(directory, edit, report):
        outcome, detail = run(directory, edit)
        report.clear()
        report.update(selector=selector, classifier=classifier,
                      exactly_one=outcome in {"pass", "assertion", "caught-crash"})
        return outcome, detail, False

    with tempfile.TemporaryDirectory(dir=base.parent) as temp:
        outcome, detail = run(shutil.copytree(base, Path(temp) / "clean", symlinks=True))
    evidence["baseline"] = dict(test=selector, classifier=classifier, outcome=outcome, detail=detail, isolated=True)
    if outcome != "pass":
        return baseline_failure(evidence)
    mutants = []
    for candidate in manifest["mutants"]:
        with tempfile.TemporaryDirectory(dir=base.parent) as temp:
            directory = shutil.copytree(base, Path(temp) / "mutant", symlinks=True)
            mutant = replay_candidate(directory, candidate, selector, run_edit)
        mutants.append(mutant)
        emit(dict(event="fault", mutant=mutant))
    return summarize(evidence, mutants)


def derived_replay(base, path, selector, manifest, environment, command=None, *, compile_task=None,
                   source_commit=None, source_tree=None, emit=None, jobs=1, snapshot_base=None, cache=None,
                   batch=None, handoff_credit=False):
    from . import gradle_adapter
    from .test_runner import Runner

    evidence = source_evidence(manifest, selector, source_commit, source_tree)
    if not manifest["mutants"]:
        return "inconclusive", "No supported source candidates; sensitivity is unresolved.", evidence
    try:
        runner = Runner(command if command is not None else gradle_adapter.command(path))
        argv = [part.replace("{test}", selector) for part in runner.template]
        task = gradle_adapter.compilation_task(argv, path, selector, explicit=compile_task)
        if not gradle_adapter.project_exists(base, path):
            return "inconclusive", "Derived source replay requires a Gradle project.", evidence
    except ValueError as error:
        return "inconclusive", str(error), evidence
    evidence["compile_task"] = task
    evidence["test_command"] = argv
    evidence["build_inputs"] = build_identity(base, argv, task, environment, source_tree)
    cache = cache or CompilationCache(base)
    compile_command = gradle_adapter.compile_command(argv, selector, task)

    def compile_source(directory):
        return gradle_adapter.compile_source_set(argv, directory, path, selector, environment,
                                                 explicit=compile_task)

    clean_trace = partial(cache.clean_trace, runner, path, selector, task)

    def run_edit(directory, edit, report, *, crash=None):
        def build():
            # An arbitrary user-defined task may not be a dependency of the test.
            # --continue can run independent tests even after compilation failed.
            if compile_task or "--continue" in argv:
                outcome, detail = compile_source(directory)
                if outcome != "pass":
                    return "compile-" + outcome, detail
                gate = None
            else:
                gate = task
            if crash:
                from .test_runner import runner_environment
                return gradle_adapter.trace_crash(argv, directory, path, selector, runner_environment(directory),
                                                  edit, report, *crash, clean_trace, compiled=True, compile_task=gate)
            result = runner.run(directory, path, selector, compiled=True, report=report,
                                compile_task=gate, candidate=edit,
                                clean_trace=clean_trace)
            return result.outcome, result.detail

        return cache.run(compile_command, edit["id"], build)

    # Keep mutant class files out of the clean Gradle build. Its compile
    # and named tests share a directory even when several workers are active.
    if batch:
        evidence["guarded_compiles"] = batch.guarded_compiles
        evidence["fault_sets"] = batch.sets(selector)
    if batch and (selector, ()) in batch.results:
        clean = batch.control(selector)
    else:
        with cache.control_lock:
            outcome, detail, _ = cache.run(compile_command, None, partial(compile_source, cache.control))
            if outcome != "pass":
                evidence["baseline"] = dict(outcome="compile-" + outcome, detail=detail)
                status = "error" if outcome == "rejected" else "inconclusive"
                return status, "Baseline compilation did not pass. " + detail, evidence
            if batch and (selector, ()) in batch.unconfirmed:
                clean = cache.isolated_control(runner, path, selector, task)
            else:
                clean = cache.baseline(runner, path, selector, task, argv)
    if clean is None:
        evidence["baseline"] = dict(test=selector, classifier="junit", outcome="pass", detail="", isolated=False)
    else:
        evidence["baseline"] = dict(clean.row(selector), isolated=True)
        if clean.outcome != "pass":
            return baseline_failure(evidence)

    def replay(candidate, **options):
        directory = base if jobs == 1 else worker_copy(snapshot_base or base, base.parent, workers)
        return replay_candidate(directory, candidate, selector, partial(run_edit, **options))

    def execute(candidate):
        fallback = batch.fallback(selector, candidate["id"]) if batch else None
        if batch and not fallback:
            mutant = batch.result(selector, candidate["id"])
            kind, _ = mutant["report"].pop("unattributed_crash", (None, None))
            if kind:
                traced = replay(candidate, crash=(kind, mutant["detail"]))
                if traced["compiled"]:
                    mutant["detail"] = traced["detail"]
                    if "handoff" in traced["report"]:
                        mutant["report"]["handoff"] = traced["report"]["handoff"]
                else:
                    mutant["detail"] = f"Handoff tracing unavailable ({traced['detail']}). " + mutant["detail"]
        else:
            mutant = replay(candidate)
            if batch:
                mutant["fallback"] = fallback
            elif "fallback" in manifest:
                mutant["fallback"] = manifest["fallback"]
        if handoff_credit and mutant["outcome"] == "error" and mutant.get("report", {}).get("handoff"):
            mutant["outcome"] = EXPERIMENTAL_HANDOFF
        if clean is None and mutant["outcome"] in {"assertion", "caught-crash", EXPERIMENTAL_HANDOFF}:
            # Verify before streaming. A sibling in the batch may have prepared
            # JVM state that the named test cannot reproduce on its own.
            with cache.control_lock:
                isolated = cache.isolated_control(runner, path, selector, task)
                evidence["baseline"] = dict(isolated.row(selector), isolated=True)
            if isolated.outcome != "pass":
                mutant.update(outcome="error", detail="Isolated baseline did not pass. " + mutant["detail"])
        if emit:
            emit(dict(event="fault", mutant=mutant))
        return mutant

    if jobs == 1:
        mutants = list(map(execute, manifest["mutants"]))
    else:
        workers = local()
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            mutants = list(pool.map(execute, manifest["mutants"]))
    return summarize(evidence, mutants)


def worker_copy(snapshot, temp, workers):
    """Keep each worker's build outputs warm, never cloning a mutated or built tree."""
    if not hasattr(workers, "directory"):
        directory = Path(tempfile.mkdtemp(dir=temp, prefix="worker-"))
        workers.directory = shutil.copytree(snapshot, directory, symlinks=True, dirs_exist_ok=True)
    return workers.directory


def replay_candidate(base, candidate, selector, run_edit):
    mutant = dict(candidate, selector=selector, compiled=False, outcome="not-run", detail="")
    source = base / candidate["path"]
    original = None
    stage = "source"
    try:
        original = source.read_bytes()
        # Verify the full source blob and exact span before writing any candidate.
        if (hashlib.sha256(original).hexdigest() != candidate["source_hash"]
                or original[candidate["start"]:candidate["end"]].decode("utf-8") != candidate["before"]):
            raise ValueError("Source candidate does not match the replay snapshot")
        source.write_bytes(original[:candidate["start"]] + candidate["after"].encode("utf-8")
                           + original[candidate["end"]:])
        stage = "compile"
        report = dict(selector=selector, fresh_xml=False, exactly_one=False)
        outcome, detail, reused = run_edit(base, candidate, report)
        mutant.update(outcome=outcome, detail=detail)
        if reused:
            mutant["reused_compile"] = True
        if outcome not in {"compile-rejected", "compile-error"}:
            mutant.update(compiled=True, report=report)
    except Exception as error:
        mutant.update(outcome="compile-error" if stage == "compile" else "error", detail=str(error))
    finally:
        if original is not None:
            try:
                current = source.read_bytes()
            except OSError:
                current = None
            if current != original:
                source.write_bytes(original)
                if source.read_bytes() != original:
                    raise OSError("Source restoration did not restore the original bytes")
    return mutant


def baseline_failure(evidence):
    baseline = evidence["baseline"]
    status = "error" if baseline["outcome"] in {"failure", "assertion"} else "inconclusive"
    return status, "Isolated baseline did not pass or could not be attributed. " + baseline["detail"], evidence


def summarize(evidence, mutants):
    evidence["mutants"] = mutants
    evidence["attempted"] = len(mutants)
    counters = {"pass": "survivors", "assertion": "assertion_kills", "caught-crash": "crash_kills"}
    for mutant in mutants:
        outcome = mutant["outcome"]
        if outcome in {"compile-rejected", "compile-error"}:
            evidence["compile"]["rejected" if outcome == "compile-rejected" else "errors"] += 1
        else:
            if mutant["compiled"]:
                evidence["compile"]["passed"] += 1
            if outcome in counters:
                evidence["executed"] += 1
                evidence[counters[outcome]] += 1
            else:
                evidence["execution_errors"] += 1
    if evidence["baseline"]["outcome"] != "pass":
        return baseline_failure(evidence)
    if evidence["assertion_kills"]:
        return "red", "", evidence
    if evidence["crash_kills"]:
        return "caught-crash", "", evidence
    experimental = [mutant for mutant in mutants if mutant["outcome"] == EXPERIMENTAL_HANDOFF]
    if experimental:
        joins = dict.fromkeys(f"{rule}: {m['path']}:{m['line']}" for m in experimental
                              for rule in [m["report"]["handoff"]["rule"]])
        return EXPERIMENTAL_HANDOFF, "; ".join(joins), evidence
    if evidence["execution_errors"] or evidence["compile"]["errors"] or not evidence["executed"]:
        causes = dict.fromkeys(m["detail"].splitlines()[0] for m in mutants
                               if m["outcome"] in {"error", "compile-error"} and m["detail"])
        return "inconclusive", "; ".join(causes) or "No source fault executed.", evidence
    return "green", "Compiled source faults survived; candidate-budget results are informational.", evidence

def run(repository, worktree, command, *, build_command=None, inventory=False, revision="HEAD", parser=None,
        candidate_budget=4, compile_task=None, selectors=None, paths=None, emit=None, jobs=1,
        fault_sets="source", handoff_credit=False):
    if jobs < 1:
        raise ValueError("--jobs must be at least 1")
    repository = repo.root(repository)
    if candidate_budget < 1:
        raise ValueError("Kotlin candidate budget must be positive")
    selectors = set(selectors or ())
    template = shlex.split("python3 -m unittest {test}" if command is None else command)
    if not template:
        raise ValueError("--cmd requires a test command")
    build_template = shlex.split(build_command) if build_command is not None else None
    if build_template == []:
        raise ValueError("--build-cmd requires a build command")
    environment = repo.git_environment()
    rows = []

    output_lock = Lock()

    def publish(event):
        if emit:
            with output_lock:
                emit(event)

    def record(row):
        rows.append(row)
        publish(dict(event="note", row=row))

    with tempfile.TemporaryDirectory(prefix="tq-catches-") as temp:
        base = Path(temp).resolve() / "source"
        environment["GIT_CEILING_DIRECTORIES"] = str(base.parent)
        base.mkdir()
        snapshot(repository, base, worktree, revision)
        errors = []
        # The replay snapshot contains tracked sources but has no Git index.
        roots = [Path(path) for path in paths or ["."]]
        for root in roots:
            if (root.is_absolute() or ".." in root.parts or not (base / root).exists()
                    or (base / root).resolve() != base / root):
                raise ValueError(f"Expected an existing repository-relative replay path: {root}")
        jvm_sources = [path.relative_to(base) for root in roots for path in (base / root).rglob("*")
                       if path.suffix in {".kt", ".kts", ".java"} and path.is_file()]
        with chdir(base):
            notes = []
            jvm_files, jvm_tests = [], []
            for path, tests, comments in scan_paths([*roots, *jvm_sources], errors, inventory=inventory, parser=parser,
                                                    include_dart=may_hold_notes, include_ecmascript=not inventory,
                                                    kotest_root=base):
                if path.suffix in {'.kt', '.kts', '.java'}:
                    jvm_files.append(path)
                    jvm_tests.extend((path, test) for test in tests)
                if path.suffix in ECMASCRIPT_LANGUAGES or path.suffix in {'.py', '.dart', '.kt', '.kts', '.java'}:
                    lines = path.read_text(encoding="utf-8").splitlines()
                    notes.extend((path, line, test.identifier, description, patch, test)
                                 for test, owned in notes_by_test(path, lines, tests, comments)
                                 for line, description, patch in catches_notes(owned))
                else:
                    notes.extend((path, comment.line, test.identifier, *fault, test)
                                 for comment in comments if (fault := fault_note(comment.text)) is not None
                                 for test in note_owners(path, tests, comment, inventory=inventory))
        # Keep a named result for each unreadable replay dependency and continue with readable notes.
        for error in errors:
            path = base / error["path"]
            message = error["message"].removeprefix("advisory: ")
            needed = may_hold_notes(path)
            if needed:
                record(dict(path=error["path"], line=error["line"], test="<unknown>",
                            description="Unreadable replay dependency", status="inconclusive",
                            detail=message))
            else:
                print(f'advisory: {error["path"]}:{error["line"]}: {message}. '
                      "It has no `catches:` note, so no replay depends on it.", file=sys.stderr)
        if selectors:
            matched = {note[2] for note in notes}
            for selector in sorted(selectors - matched):
                record(dict(path="<selection>", line=1, test=selector,
                            description="No matching catches note", status="inconclusive",
                            detail=f"No catches note matches --test {selector}."))
            notes = [note for note in notes if note[2] in selectors]
        notes.sort(key=lambda note: note[:4])
        groups = {}
        scripts = {}
        script_runner = None
        if (template[1:] in (["-m", "unittest", "{test}"], ["-m", "pytest", "{test}"])
                and Path(template[0]).name in {"python", "python3", Path(sys.executable).name}):
            script_runner = template[2]
        elif template == ["pytest", "{test}"]:
            script_runner = "pytest"
        for index, note in enumerate(notes):
            path, _, test, _, patch, declaration = note
            if path.suffix == ".py" and not patch and script_runner:
                from .script_mutants import plan as script_plan
                script = script_plan(base, path, test, candidate_budget)
                if script:
                    scripts[index] = script
            key = ((path, test, declaration.body_hash)
                   if not patch and (path.suffix == ".kt" or index in scripts) else index)
            groups.setdefault(key, []).append(index)
        derived = any(isinstance(key, tuple) for key in groups)
        source_tree = tree_hash(base) if derived else None
        source_commit = repo.resolve(repository, revision) if derived else None
        from . import gradle_adapter
        pins = list(gradle_adapter.pin_tests(base, jvm_files, jvm_tests)) if not selectors else []
        control = shutil.copytree(base, Path(temp) / "control", symlinks=True) if derived else None
        cache = CompilationCache(control)
        manifests = {}
        if derived:
            for key, indices in groups.items():
                if isinstance(key, tuple) and indices[0] not in scripts:
                    from .kotlin_mutants import plan
                    path, test, _ = key
                    manifest = plan(base, path, test, budget=candidate_budget)
                    manifests[indices[0]] = manifest
                    if manifest["mutants"]:
                        cache.add_control(path, test, command, compile_task)
        from . import runtime_faults
        toggles = runtime_faults.prepare(base, temp, environment, command, compile_task, fault_sets,
                                         notes, manifests, pins, build_template, cache)
        workers = local()
        results = [None] * len(notes)
        width = max(1, jobs // max(1, len(groups)))

        def execute_group(indices):
            result = None
            for index in indices:
                row = replay_note(index, result)
                result = row
                results[index] = row
                publish(dict(event="note", row=row))

        def replay_note(index, previous):
            path, line, test, description, patch, declaration = notes[index]
            qualified, body_hash = declaration.qualified, declaration.body_hash
            derived = None
            switched = toggles.replay(index, test) if toggles and patch else None
            if switched:
                status, detail = switched
            elif patch:
                is_c = path.suffix in C_LANGUAGES
                if is_c and (build_template is None or command is None):
                    status, detail = "error", "C fault replay requires --build-cmd and a test executable in --cmd."
                elif path.suffix in ECMASCRIPT_LANGUAGES:
                    from .test_runner import Runner, run_ecmascript

                    try:
                        runner = Runner(command) if command is not None else None
                    except ValueError as error:
                        status, detail = "error", str(error)
                    else:
                        run_js = partial(run_ecmascript, repository=repository, runner=runner,
                                         path=path, test=declaration)
                        status, detail = replay(base, patch.strip(), [], temp, environment, run_test=run_js)
                elif path.suffix in {".kt", ".kts", ".java"}:
                    from .test_runner import Runner

                    from .gradle_adapter import command as gradle_command
                    jvm_command = command or gradle_command(path)
                    if not any("{test}" in part for part in shlex.split(jvm_command)):
                        status, detail = "error", "JVM fault replay requires --cmd with a {test} placeholder."
                    else:
                        run_junit = partial(Runner(jvm_command).run, path=path, selector=test)
                        build = [part.replace("{test}", test) for part in build_template] if build_template else None
                        status, detail = replay(base, patch.strip(), [], temp, environment,
                                                build=build, run_test=run_junit)
                else:
                    argv = [part.replace("{test}", test) for part in template]
                    build = [part.replace("{test}", test) for part in build_template] if is_c else None
                    status, detail = replay(base, patch.strip(), argv, temp, environment, build=build)
            elif index in scripts:
                if previous is None:
                    status, detail, derived = script_replay(
                        base, path, test, scripts[index], environment, source_commit, source_tree, publish,
                        script_runner)
                else:
                    status, detail, derived = previous["status"], previous["detail"], previous["derived"]
            elif path.suffix == ".kt":
                if previous is None:
                    manifest = manifests[index]
                    directory = worker_copy(base, temp, workers) if manifest["mutants"] else base
                    status, detail, derived = derived_replay(
                        directory, path, test, manifest, environment, command, compile_task=compile_task,
                        source_commit=source_commit, source_tree=source_tree, emit=publish,
                        jobs=width, snapshot_base=base, cache=cache, handoff_credit=handoff_credit,
                        batch=toggles.derived.get(index) if toggles else None)
                else:
                    status, detail, derived = previous["status"], previous["detail"], previous["derived"]
            else:
                status, detail = "unreplayable", ""
            row = dict(path=str(path), line=line, test=test, description=description,
                       status=status, detail=detail)
            if toggles and patch:
                toggles.annotate(row, index, test)
            if derived is not None:
                row.update(strategy="derived-source-v1", note_relation="unverified", derived=derived)
                if inventory:
                    row["test"] = f"{path}::{qualified}"
                    row["body_hash"] = body_hash
            if inventory and derived is None and status in {"red", "green"}:
                content = relative_patch(base, patch.strip()).read_bytes()
                row["mutant"] = hashlib.sha256(content).hexdigest()
                row["test"] = f"{path}::{qualified}"
                row["body_hash"] = body_hash
            return row

        if jobs == 1:
            for indices in groups.values():
                execute_group(indices)
        else:
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                list(pool.map(execute_group, groups.values()))
        rows.extend(results)
        if pins:
            unreadable = [error for error in errors
                          if Path(error["path"]).suffix in {".kt", ".kts", ".java"}
                          and error.get("level") != "advisory"]

            def execute_pin(entry):
                directory = base if jobs == 1 else worker_copy(base, temp, workers)
                completed = []
                for row in gradle_adapter.pin_rows(directory, entry, command, inventory, unreadable, toggles):
                    completed.append(row)
                    publish(dict(event="note", row=row))
                return completed

            if jobs == 1:
                for entry in pins:
                    rows.extend(execute_pin(entry))
            else:
                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    for completed in pool.map(execute_pin, pins):
                        rows.extend(completed)
    return rows

"""JVM method-body schemata. Each selected test still gets a fresh Gradle test process."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import tempfile
from threading import Lock

from . import gradle_adapter
from .test_runner import Runner


# The daemon acknowledges the same marker that every JVM reads, including children.
INIT = """allprojects {
    tasks.withType(Test).configureEach {
        def fault = System.getProperty("tq.fault", "")
        def switches = new File(System.getProperty("tq.switchDir"))
        doFirst {
            if (switches.list()?.toList() != (fault ? [fault] : [])) {
                throw new GradleException("Unexpected active tq fault")
            }
            logger.lifecycle("tq.fault=" + fault)
        }
    }
}
"""


def method_bodies(source, java):
    from .ast_grep import offset, query
    from .ast_grep_jvm import body_of, parse_syntax

    syntax = parse_syntax(source, "java" if java else "kotlin")
    bodies = {}
    if not syntax.errors():
        for fn in query(syntax.root, "method_declaration" if java else "function_declaration"):
            body = body_of(fn)
            if body is None or any(parent.kind() in {"function_declaration", "method_declaration"}
                                   for parent in fn.ancestors()):
                continue
            start = len(source[:offset(body)].encode())
            end = start + len(body.text().encode())
            expression = body.text().startswith("=")
            if expression and not any(child.kind() == ":" for child in fn.children()):
                # An inferred result could widen, allowing an invalid edit to compile.
                continue
            bodies[start + 1, end if expression else end - 1] = body
    return bodies


# Duplicating a body can change names visible through reflection and
# serialization even in later methods. Syntax alone cannot tell which
# switches use enum mapping classes, so treat all subject switches alike.
GENERATES_NAMES = {
    "class_body", "class_declaration", "record_declaration", "enum_declaration",
    "object_literal", "object_declaration", "function_declaration", "anonymous_function",
    "lambda_literal", "lambda_expression", "method_reference", "callable_reference",
    "switch_block", "when_subject",
}


def generates_names(node):
    if node.kind() in GENERATES_NAMES or node.kind() == "::":
        return True
    return any(generates_names(child) for child in node.children())


def guard(source, candidates, switches):
    """Replace each method once. Each arm starts from the same unmodified bytes."""
    java = candidates[0]["path"].endswith(".java")
    bodies = method_bodies(source, java)
    blob = source.encode()
    digest = hashlib.sha256(blob).hexdigest()
    refused, arms = {}, defaultdict(list)
    for candidate in candidates:
        key = candidate["id"]
        start, end = candidate["start"], candidate["end"]
        if digest != candidate["source_hash"] or blob[start:end] != candidate["before"].encode():
            refused[key] = "source mismatch"
            continue
        matches = [span for span in bodies if span[0] <= start <= end <= span[1]]
        if len(matches) != 1:
            refused[key] = "outside a single method body with a stable result type"
            continue
        if candidate.get("type_basis") == "compile-check" and candidate["after"] == "null":
            refused[key] = "null replacement without a declared nullable result"
            continue
        left, right = span = matches[0]
        replacement = candidate["after"].encode()
        if generates_names(bodies[span]):
            refused[key] = "duplicating the original body could renumber generated classes"
            continue
        # A patch or inline pin can introduce a synthetic class into an
        # otherwise safe method. Verify the new body and its exact extent.
        changed = blob[:start] + replacement + blob[end:]
        edited = method_bodies(changed.decode(), java).get((left, right + len(changed) - len(blob)))
        if edited is None or generates_names(edited):
            refused[key] = "replacement could change method boundaries or generated names"
            continue
        arms[span].append((key, blob[left:start] + replacement + blob[end:right]))

    parts, lines = [], {}
    line, cursor = 1, 0

    def add(data):
        nonlocal line
        parts.append(data)
        line += data.count(b"\n")

    for (left, right), variants in sorted(arms.items()):
        # Kotlin can widen the entire if-expression to Any and report the
        # type error on its opening line. Check each return against the
        # declared type separately so the diagnostic identifies one arm.
        expression = blob[left - 1:left] == b"="
        if expression:
            add(blob[cursor:left - 1] + b"{")
        else:
            add(blob[cursor:left])

        def arm(content):
            return b"return (\n" + content + b"\n)" if expression else content

        for key, variant in variants:
            marker = json.dumps(str(switches / key), ensure_ascii=False)
            if not java:
                marker = marker.replace("$", r"\$")
            check = (f"new java.io.File({marker}).isFile()" if java
                     else f"java.io.File({marker}).isFile")
            add(f" if ({check}) {{\n".encode())
            first = line
            add(arm(variant))
            lines.update(dict.fromkeys(range(first, line + 1), key))
            add(b"\n} else")
        add(b" {\n" + arm(blob[left:right]) + b"\n}")
        if expression:
            add(b"}")
        cursor = right
    add(blob[cursor:])
    return b"".join(parts).decode(), lines, refused


class Batch:
    """One instrumented copy per Gradle task, with rejected edits left to replay_candidate."""

    def __init__(self, base, temp, command, path, selector, environment, compile_task):
        self.base = base
        self.directory = Path(tempfile.mkdtemp(dir=temp, prefix="guarded-"))
        self.switches = Path(tempfile.mkdtemp(dir=temp, prefix="switches-")).resolve()
        self.lock = Lock()
        self.command = command
        self.path = path
        self.selector = selector
        self.environment = environment
        self.compile_task = compile_task
        self.candidates = {}
        self.refused = {}
        self.script = None
        self.rejections = {}

    def prepare(self):
        shutil.copytree(self.base, self.directory, symlinks=True, dirs_exist_ok=True)
        files = defaultdict(list)
        for candidate in self.candidates.values():
            files[candidate["path"]].append(candidate)
        argv = [part.replace("{test}", self.selector) for part in shlex.split(self.command)]
        # A diagnostic inside a generated arm identifies exactly which edit to eject.
        # Unknown diagnostics invalidate the batch, never the individual faults.
        while True:
            locations = {}
            for path, candidates in files.items():
                source = (self.base / path).read_bytes().decode()
                active = [c for c in candidates if c["id"] not in self.refused]
                if active:
                    source, lines, refused = guard(source, active, self.switches)
                    self.refused.update(refused)
                    locations.update({(str(self.directory / path), n): key for n, key in lines.items()})
                (self.directory / path).write_bytes(source.encode())
            remaining = self.candidates.keys() - self.refused.keys()
            if not remaining:
                return
            outcome, detail = gradle_adapter.compile_source_set(
                argv, self.directory, self.path, self.selector, self.environment, explicit=self.compile_task)
            if outcome == "pass":
                self.script = self.directory.parent / "tq-fault.gradle"
                self.script.write_text(INIT)
                return
            rejected = set()
            if outcome == "rejected":
                for path, line in re.findall(r"(?:file://)?(/[^\n:]+\.(?:kt|java)):(\d+):", detail):
                    if key := locations.get((path, int(line))):
                        rejected.add(key)
            if not rejected:
                self.refused.update(dict.fromkeys(remaining, "guarded build failed without an attributable arm"))
                return
            self.refused.update(dict.fromkeys(rejected, "compiler rejected guarded arm"))

    def run(self, path, selector, key="", *, report=None):
        template = [*shlex.split(self.command), f"--init-script={self.script}",
                    f"-Dtq.switchDir={self.switches}", f"-Dtq.fault={key}"]
        # Hold the marker across the entire invocation, including XML verification.
        # The Gradle report lock alone would allow another worker to switch it first.
        with self.lock:
            marker = self.switches / key
            if key:
                marker.touch(exist_ok=False)
            try:
                return Runner(shlex.join(template)).run(self.directory, path, selector, compiled=True,
                                                       baseline=not key, report=report, fault=key)
            finally:
                if key:
                    marker.unlink()


def materialize(base, temp, environment, *, patch=None, pin=None):
    """Let the normal applier define the exact edit. Accept only one production file."""
    from . import catches, pinned_mutants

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
    def __init__(self, base, temp, environment, command, compile_task):
        self.base, self.temp = base, temp
        self.environment, self.command, self.compile_task = environment, command, compile_task
        self.batches = {}
        self.derived = {}
        self.explicit = {}

    def register(self, path, test, candidates):
        command = self.command or gradle_adapter.command(path)
        # A second selector-dependent option would also vary the compile inputs.
        if command.count("{test}") != 1:
            return None
        argv = [part.replace("{test}", test) for part in shlex.split(command)]
        try:
            task = gradle_adapter.compilation_task(argv, path, test, explicit=self.compile_task)
        except ValueError:
            return None  # Source replay reports the original mapping error.
        if not gradle_adapter.project_exists(self.base, path):
            return None
        key = (command, task)
        if key not in self.batches:
            self.batches[key] = Batch(self.base, self.temp, command, path, test,
                                      self.environment, self.compile_task)
        batch = self.batches[key]
        batch.candidates.update((c["id"], c) for c in candidates)
        return batch

    def add_explicit(self, key, path, test, **edit):
        try:
            candidate = materialize(self.base, self.temp, self.environment, **edit)
        except (OSError, ValueError):
            # Let the original applier report the failure in the note's own result.
            return
        if candidate is not None:
            batch = self.register(path, test, [candidate])
            if batch:
                self.explicit[key] = batch, candidate["id"]

    def prepare(self):
        for batch in self.batches.values():
            batch.prepare()

    def replay(self, key, path, selector):
        if key not in self.explicit:
            return None
        batch, fault = self.explicit[key]
        if fault in batch.refused or batch.run(path, selector).outcome != "pass":
            return None
        result = batch.run(path, selector, fault)
        if result.detail == gradle_adapter.UNCONFIRMED_FAULT:
            return None
        return {"assertion": "red", "pass": "green"}.get(result.outcome, "error"), result.detail

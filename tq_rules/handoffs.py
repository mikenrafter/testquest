"""Trace which task each failed wait was for, in a second run of a fault that crashed.

TraceAgent.java rewrites the call sites and Handoff.java records the tasks. The
agent changes timing and stacks, so its run supplies evidence for a crash and
never a verdict.
"""
import atexit
import base64
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile


EXPORTS = [f"--add-exports=java.base/jdk.internal.org.objectweb.asm{suffix}=ALL-UNNAMED"
           for suffix in ("", ".tree")]
MARKER = r"(?m)^\s*Suppressed: java\.lang\.Exception: %s:(\S+)"


@lru_cache
def agent(javac):
    scratch = tempfile.TemporaryDirectory(prefix="tq-handoffs-")
    atexit.register(scratch.cleanup)
    root = Path(scratch.name)
    sources = [Path(__file__).with_name(name) for name in ("TraceAgent.java", "Handoff.java")]
    build = subprocess.run([javac, "-source", "17", "-target", "17", *EXPORTS, "-d", root, *sources],
                           capture_output=True, text=True, timeout=30)
    if build.returncode:
        raise ValueError("javac failed: " + build.stderr.strip())
    with zipfile.ZipFile(root / "hooks.jar", "w") as hooks, zipfile.ZipFile(root / "agent.jar", "w") as jar:
        jar.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nPremain-Class: tq.trace.TraceAgent\n"
                     "Can-Retransform-Classes: true\n"
                     "Boot-Class-Path: hooks.jar\n\n")
        for path in root.rglob("*.class"):
            destination = hooks if path.name.startswith("Handoff") else jar
            destination.write(path, path.relative_to(root))
    init = root / "trace.gradle"
    init.write_text("""
allprojects {
    tasks.withType(org.gradle.api.tasks.testing.Test).configureEach {
        doFirst {
            if (javaLauncher.get().metadata.languageVersion.asInt() < 17)
                throw new GradleException('handoff tracing needs Java 17 or later')
            jvmArgs System.getProperty('tq.agent'), %s
            ['tq.source', 'tq.line', 'tq.handoff', 'tq.notes'].each { key ->
                systemProperty key, System.getProperty(key)
            }
            systemProperty 'tq.root', rootDir.path
        }
    }
}
""" % ", ".join(repr(flag) for flag in EXPORTS))
    return init


@dataclass(frozen=True)
class Trace:
    """One traced run: the command, the token on its evidence, and the agent's notes."""
    argv: list
    token: str
    notes: Path

    def cause(self):
        """Say why no wait could be joined to the changed line."""
        facts = set(self.notes.read_text().split()) if self.notes.exists() else set()
        if "loaded" not in facts:
            return "the agent saw no code for the changed line"
        facts.remove("loaded")
        if not facts:
            return "the changed line did not run"
        if facts == {"ran-outside-task"}:
            return "the changed line ran outside any handed-off task and handed off none"
        where = {"ran-outside-task": "ran outside any handed-off task", "ran-on-task": "ran on a handed-off task",
                 "submitted": "handed off a task"}
        return ("the changed line " + " and ".join(text for fact, text in where.items() if fact in facts)
                + ", but the failing wait was not waiting for it")


def instrument(argv, environment, candidate):
    """Return a Trace, or raise ValueError or OSError when this JDK cannot build the agent."""
    home = environment.get("JAVA_HOME")
    javac = shutil.which("javac", path=str(Path(home) / "bin") if home else environment.get("PATH"))
    if not javac:
        raise ValueError("no javac")
    init = agent(javac)
    token = uuid.uuid4().hex
    notes = init.parent / token
    return Trace([argv[0], "--init-script", str(init), f"-Dtq.agent=-javaagent:{init.parent / 'agent.jar'}",
                  f"-Dtq.source={Path(candidate['path']).name}", f"-Dtq.line={candidate['line']}",
                  f"-Dtq.handoff={token}", f"-Dtq.notes={notes}", *argv[1:]], token, notes)


def join(detail, token, stacks, is_test, is_edit, source_frames):
    """Join a crash to the changed line through the task that its wait was for, or return None."""
    if not any(is_test(frame) for stack in stacks for frame in stack if frame):
        return None
    matches = []
    for data in re.findall(MARKER % token, detail):
        record = base64.b64decode(data, validate=True).decode()
        sections = re.split(r"(?m)^(submit|hit|dump)\n", record)
        parts = [(tag, list(source_frames(text))) for tag, text in zip(sections[1::2], sections[2::2])]
        submissions = [frames for tag, frames in parts if tag == "submit"]
        if not any(is_test(frame) for frames in submissions for frame in frames):
            continue
        for tag, rule in (("submit", "submitted-at-edit"), ("hit", "ran-at-edit")):
            frame = next((f for part, frames in parts if part == tag for f in frames if is_edit(f)), None)
            if frame:
                matches.append(dict(rule=rule, hops=len(submissions), frame=frame, trace=record))
                break
    return max(matches, key=lambda row: row["hops"], default=None)


def without_markers(detail, token):
    return re.sub(MARKER % token + r"\n?", "", detail)

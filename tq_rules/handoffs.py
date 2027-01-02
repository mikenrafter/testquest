"""Trace which task each failed wait was for, in a second run of a fault that crashed.

TraceAgent.java rewrites the call sites and Handoff.java records the tasks. The
agent changes timing and stacks, so its run supplies evidence for a crash and
never a verdict.
"""
import atexit
import base64
from collections import Counter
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
           for suffix in ("", ".tree", ".tree.analysis")]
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
        errors = [line for line in build.stderr.splitlines() if "error:" in line]
        raise ValueError("javac failed: " + "; ".join(errors or [build.stderr.strip()]))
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

    def lines(self):
        return self.notes.read_text().splitlines() if self.notes.exists() else []

    def cause(self):
        """Say why no wait could be joined to the changed line."""
        facts = {line for line in self.lines() if "\t" not in line}
        failed = sorted(fact for fact in facts if fact.startswith("failed "))
        if failed:
            return f"the agent {failed[0]}"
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


def instrument(argv, environment, candidate=None):
    """Return a Trace of the edit, or of clean code without one, or raise ValueError or OSError when this JDK cannot build the agent."""
    home = environment.get("JAVA_HOME")
    javac = shutil.which("javac", path=str(Path(home) / "bin") if home else environment.get("PATH"))
    if not javac:
        raise ValueError("no javac")
    init = agent(javac)
    token = uuid.uuid4().hex
    notes = init.parent / token
    source, line = (Path(candidate["path"]).name, candidate["line"]) if candidate else ("", -1)
    return Trace([argv[0], "--init-script", str(init), f"-Dtq.agent=-javaagent:{init.parent / 'agent.jar'}",
                  f"-Dtq.source={source}", f"-Dtq.line={line}",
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


def marked_waits(detail, token):
    """The waits that the crash came from. One tab: the frame belongs to the crash itself or one of its causes."""
    return re.findall(rf"(?m)^\tat tq\.trace\.Wait\.{token}\(Wait:(\d+)\)", detail)


DIAGNOSES = {
    "submitted-at-edit": "the changed line handed off the awaited task",
    "ran-at-edit": "the awaited task ran the changed line",
    "missing-handoff": "the awaited task was never queued",
}
LIBRARIES = ("java.", "javax.", "jdk.", "sun.", "kotlin.", "kotlinx.", "junit.", "org.junit.", "org.gradle.",
             "worker.", "tq.trace.")


class Events:
    """The waits of one traced run and the work handed off for them. A wait, offer or task names its stack."""

    def __init__(self, lines, source_frames, moved=lambda frame: frame):
        self.sources, self.tasks, self.waits, self.offers, self.completions = {}, {}, {}, [], []
        self.refused, self.ended = set(), set()

        def stack(text):
            return list(source_frames("\n".join("at " + frame for frame in text.split("|"))))

        self.place = lambda frames: tuple(
            (moved(f)[0].rpartition(".")[0], *moved(f)[2:]) for f in frames if not f[0].startswith(LIBRARIES))
        for index, line in enumerate(line for line in lines if "\t" in line):
            kind, *fields = line.split("\t")
            if kind == "source":
                frames = stack(fields[2])
                self.sources[fields[0]] = dict(kind=fields[1], place=self.place(frames), stack=frames)
            elif kind == "task":
                self.tasks[fields[0]] = dict(index=index, parent=fields[1], stack=stack(fields[2]))
            elif kind == "offer":
                self.offers.append(dict(index=index, source=fields[0], item=fields[1], task=fields[2],
                                        thread=fields[3], stack=stack(fields[4])))
            elif kind == "refused":
                self.refused.add(fields[0])
            elif kind == "complete":
                self.completions.append(dict(index=index, source=fields[0], task=fields[1], thread=fields[2],
                                             stack=stack(fields[3])))
            elif kind == "end":
                self.ended.add(fields[0])
            elif kind == "over":
                row = self.waits[fields[0]]
                row.update(end=row["end"] or index, isOpen=row.get("isInterrupted", False))
            elif kind == "interrupted":
                self.waits[fields[0]]["isInterrupted"] = True
            elif kind == "wait":
                self.waits[fields[0]] = dict(source=fields[1], thread=fields[2], stack=stack(fields[3]), item=None,
                                             end=None, isOpen=True)
            elif kind == "read":
                self.waits[fields[0]].update(item=fields[1], end=index)
            elif kind == "empty":
                self.waits[fields[0]].update(item="0", end=index)

    def handoffs(self, work):
        """The stack of each task that led to this work, nearest first."""
        stacks, task = [], self.tasks.get(work["task"])
        while task:
            stacks.append(task["stack"])
            task = self.tasks.get(task["parent"])
        return stacks

    def unfinished(self):
        """Where the tasks came from that never ended, as far as the trace can tell."""
        return {self.place(task["stack"]) for key, task in self.tasks.items() if key not in self.ended}

    def reads(self, source):
        rows = [wait for wait in self.waits.values() if wait["source"] == source and wait["item"] not in {None, "0"}]
        return sorted(rows, key=lambda wait: wait["end"])


def moved_by(candidate):
    """Map a frame of the faulty copy to its line in the clean source."""
    last = candidate["line"] + candidate["after"].count("\n")
    shift = candidate["before"].count("\n") - candidate["after"].count("\n")
    name = Path(candidate["path"]).name

    def moved(frame):
        owner, method, filename, number = frame
        return owner, method, filename, number + shift if filename == name and number > last else number
    return moved


def missing(faulty, clean, crashes, marked, is_edit, was_edit):
    """Join a crash to work that the changed line handed off in the clean run and nothing ever did in the faulty one.

    Return (join, None) or (None, why not). The crash must come from one wait: the wait threw it, a null check
    of the wait's own result did, or a timeout caught the thread inside the wait. Its queue or future is the one made in the same place in both runs, where no other was made. A queue's wait number k is
    its k-th item, so the clean run's first k items hold exactly one that the faulty run never got.

    Late work is not missing work. Nothing may reach the queue or future after the wait, up to the end of the
    JVM. If a task queued the work in the clean run, its like must be absent from the faulty run or have ended.
    """
    def raw(frames):
        return tuple(frame for frame in frames if not frame[0].startswith(LIBRARIES))

    def edited(stacks, check):
        return next((frame for frames in stacks for frame in frames if check(frame)), None)

    def blocked(wait):
        return wait["isOpen"] and any(
            any(frame[0] == "tq.trace.Handoff" for frame in frames if frame)
            and raw(frame for frame in frames if frame) == raw(wait["stack"]) for frames in crashes)

    number = next((key for key in marked if key in faulty.waits), None) if crashes else None
    number = number or next((key for key in reversed(faulty.waits) if blocked(faulty.waits[key])), None)
    wait = faulty.waits.get(number)
    if not wait or wait["item"] not in {None, "0"}:
        return None, "the crash was not in a traced wait"
    source = wait["source"]
    made = faulty.sources[source]
    twins = [[key for key, row in run.sources.items() if (row["kind"], row["place"]) == (made["kind"], made["place"])]
             for run in (faulty, clean)]
    if not made["place"] or any(len(rows) != 1 for rows in twins):
        return None, "the awaited queue or future has no single match in the clean run"
    twin = twins[1][0]
    if source in faulty.refused or twin in clean.refused:
        return None, "the awaited queue refused an item"

    end = wait["end"] or float("inf")
    clean_places = {clean.place(task["stack"]) for task in clean.tasks.values()}
    tasks = faulty.tasks.values()
    offers, completions = ([row for row in rows if row["source"] == source]
                           for rows in (faulty.offers, faulty.completions))
    if any(place and place not in clean_places for place in (faulty.place(task["stack"]) for task in tasks)):
        return None, "the faulty run handed off work where the clean run did not"
    if any(row["index"] > end for row in [*offers, *completions]):
        return None, "the faulty run queued the awaited work too late"
    if edited((row["stack"] for row in [*tasks, *offers]), is_edit):
        return None, "the changed line still handed off work"
    if made["kind"] == "queue":
        read = [row for row in faulty.reads(source) if row["end"] < end]
        got = clean.reads(twin)[:len(read) + 1]
        known = {row["item"]: row for row in clean.offers}
        if len(got) <= len(read):
            return None, "the clean run did not fill that wait either"
        if ({row["item"] for row in read} != {row["item"] for row in offers} or any(r["item"] not in known for r in got)
                or len({r["thread"] for r in got}) != 1 or any(r["thread"] != wait["thread"] for r in read)):
            return None, "the awaited queue was also used in ways that are not traced"
        items = [known[row["item"]] for row in got]
        places = Counter(faulty.place(row["stack"]) for row in offers)
        lost = Counter(clean.place(row["stack"]) for row in items)
        if places - lost:
            return None, "the faulty run handed off work where the clean run did not"
        lost = lost - places
        work = [row for row in items if clean.place(row["stack"]) in lost]
    else:
        if any(row["task"] != "0" for row in completions):
            return None, "a task of the faulty run completed the awaited future"
        work = [row for row in clean.completions if row["source"] == twin][:1]
        if not work or work[0]["task"] == "0":
            return None, "no traced task of the clean run completed the awaited future"
        got, read = [], []
    unfinished = faulty.unfinished()
    for row in work:
        if row["task"] == "0" and row["thread"] != got[0]["thread"]:
            return None, "the clean run queued the awaited work on a thread that is not traced"
        # A coroutine that a timer resumes has no project frame, so nothing tells which task it belongs to.
        if any(not place or place in unfinished for place in map(clean.place, clean.handoffs(row))):
            return None, "a task of the faulty run may still have been about to queue the awaited work"
    # A completion is not a handoff. The task that made it was handed off.
    stacks = [[row["stack"]] * (made["kind"] == "queue") + clean.handoffs(row) for row in work]
    frames = [edited(rows, was_edit) for rows in stacks]
    if not all(frames):
        return None, "the clean run queued the awaited work from another line"
    trace = "\n\n".join("\n".join(f"at {o}.{m}({f}:{n})" for o, m, f, n in raw(rows)) for rows in stacks[0])
    owner, method, filename, line = raw(made["stack"])[0]
    identity = dict(number=int(number), read=len(read) + 1, kind=made["kind"], source=int(source),
                    made=f"{owner}.{method}({filename}:{line})")
    return dict(rule="missing-handoff", hops=len(stacks[0]), frame=frames[0], trace=trace, wait=identity), None

from contextlib import chdir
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
from .ast_grep_languages import C_LANGUAGES
from .source import note_owners, scan_paths
from .quality_notes import catches_notes, fault_note


TIMEOUT = 60


def snapshot(repository, destination, worktree, revision):
    if not worktree:
        archive = repo.git(repository, "archive", revision)
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(destination, filter="data")
        return

    for relative in repo.tracked(repository):
        source = repository / relative
        if source.parent.resolve() != source.parent:
            raise ValueError(f"Tracked file has a symlinked parent directory: {relative}")
        output = destination / relative
        if source.is_symlink():
            target = source.readlink()
            if target.is_absolute() or not (output.parent / target).resolve().is_relative_to(destination):
                raise ValueError(f"Tracked symlink leaves the replay copy: {relative}")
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
            except (InterruptedError, subprocess.TimeoutExpired) as error:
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
            return {"assertion": "red", "pass": "green", "error": "error"}[result.outcome], result.detail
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


def run(repository, worktree, command, *, build_command=None, inventory=False, revision="HEAD", parser=None):
    repository = repo.root(repository)
    template = shlex.split("python3 -m unittest {test}" if command is None else command)
    if not template:
        raise ValueError("--cmd requires a test command")
    build_template = shlex.split(build_command) if build_command is not None else None
    if build_template == []:
        raise ValueError("--build-cmd requires a build command")
    environment = repo.git_environment()
    rows = []
    with tempfile.TemporaryDirectory(prefix="tq-catches-") as temp:
        base = Path(temp).resolve() / "source"
        environment["GIT_CEILING_DIRECTORIES"] = str(base.parent)
        base.mkdir()
        snapshot(repository, base, worktree, revision)
        errors = []
        # The replay snapshot contains tracked sources but has no Git index.
        jvm_sources = [path.relative_to(base) for path in base.rglob("*")
                       if path.suffix in {".kt", ".kts", ".java"} and path.is_file()]
        with chdir(base):
            notes = []
            jvm_files, jvm_tests = [], []
            for path, tests, comments in scan_paths([Path("."), *jvm_sources], errors, inventory=inventory, parser=parser,
                                                    include_dart=may_hold_notes):
                if path.suffix in {'.kt', '.kts', '.java'}:
                    jvm_files.append(path)
                    jvm_tests.extend((path, test) for test in tests)
                if path.suffix in {'.py', '.dart', '.kt', '.kts', '.java'}:
                    lines = path.read_text(encoding="utf-8").splitlines()
                    notes.extend((path, line, test.identifier, description, patch, test.qualified, test.body_hash)
                                 for test in tests
                                 for line, description, patch in catches_notes(lines, test, comments, path.suffix))
                else:
                    notes.extend((path, comment.line, test.identifier, *fault, test.qualified, test.body_hash)
                                 for comment in comments if (fault := fault_note(comment.text)) is not None
                                 for test in note_owners(path, tests, comment, inventory=inventory))
        # Keep a named result for each unreadable replay dependency and continue with readable notes.
        for error in errors:
            path = base / error["path"]
            jvm = path.suffix in {".kt", ".kts", ".java"}
            message = error["message"].removeprefix("advisory: ")
            needed = may_hold_notes(path)
            if jvm and error.get("level") == "advisory":
                needed = b"tq-mutant" in path.read_bytes()
            if needed:
                rows.append(dict(path=error["path"], line=error["line"], test="<unknown>",
                                 description="Unreadable replay dependency", status="inconclusive",
                                 detail=message))
            elif not jvm:
                print(f'advisory: {error["path"]}:{error["line"]}: {message}. '
                      "It has no `catches:` note, so no replay depends on it.", file=sys.stderr)
        for path, line, test, description, patch, qualified, body_hash in sorted(notes, key=lambda note: note[:4]):
            if patch:
                is_c = path.suffix in C_LANGUAGES
                if is_c and (build_template is None or command is None):
                    status, detail = "error", "C fault replay requires --build-cmd and a test executable in --cmd."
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
            else:
                status, detail = "unreplayable", ""
            row = dict(path=str(path), line=line, test=test, description=description,
                       status=status, detail=detail)
            if inventory and status in {"red", "green"}:
                content = relative_patch(base, patch.strip()).read_bytes()
                row["mutant"] = hashlib.sha256(content).hexdigest()
                row["test"] = f"{path}::{qualified}"
                row["body_hash"] = body_hash
            rows.append(row)
        if jvm_files:
            from .gradle_adapter import replay_pins
            unreadable_tests = [error for error in errors
                                if Path(error["path"]).suffix in {".kt", ".kts", ".java"}
                                and error.get("level") != "advisory"]
            rows.extend(replay_pins(base, jvm_files, jvm_tests, command, environment,
                                    inventory=inventory, unreadable=unreadable_tests))
    return rows

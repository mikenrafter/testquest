"""Run one native libtest case via Cargo and classify its evidence."""

from dataclasses import dataclass
import json
from pathlib import Path

from . import catches
from .rust_cargo_source import Snapshot, build_target
from .rust_panic import assertion_site, check_panic_test, panic_site, selected_test

BUILD_TIMEOUT = 600
METADATA_VALUES = {"--manifest-path", "--features", "-F"}
METADATA_FLAGS = {"--locked", "--offline", "--frozen", "--all-features", "--no-default-features"}
CARGO_VALUES = METADATA_VALUES | {
    "--package", "-p", "--exclude", "--test", "--bin", "--bench", "--example",
    "--profile", "--target", "--target-dir", "--jobs", "-j", "--color", "--message-format",
}
CARGO_FLAGS = METADATA_FLAGS | {
    "-q", "--quiet", "-v", "-vv", "--verbose", "--workspace", "--all", "--lib", "--tests",
    "--bins", "--benches", "--examples", "--all-targets", "-r", "--release", "--ignore-rust-version",
}
LIBTEST_FLAGS = {"--exact", "--include-ignored", "--ignored", "--nocapture", "--no-capture",
                 "--show-output", "--force-run-in-process"}
LIBTEST_VALUES = {"--skip", "--format", "--color", "--test-threads"}


class EvidenceError(ValueError):
    """Cargo or libtest did not establish the evidence required for credit."""


def direct_command(command):
    return bool(command and Path(command[0]).name == "cargo")


def split_options(arguments, values, flags):
    """Keep option boundaries, leaving positional arguments as single entries."""
    remaining = iter(arguments)
    for arg in remaining:
        option, equals, value = arg.partition("=")
        if not equals and len(arg) > 2 and arg[:2] in values and not arg.startswith("--"):
            yield arg[:2], arg[2:]
        elif option in values:
            value = value if equals else next(remaining, None)
            if value is None or value == "":
                raise EvidenceError(f"Missing value for {option}")
            yield option, value
        elif not equals and arg in flags:
            yield arg, None
        elif not arg.startswith("-"):
            yield None, arg
        else:
            raise EvidenceError(f"Unsupported Cargo/libtest option {arg}")


@dataclass
class CargoTest:
    executable: list[str]
    cargo: list[str]
    metadata: list[str]
    libtest: list[str]
    target: str | None
    nocapture: bool

    @classmethod
    def parse(cls, command, selector, env):
        executable, *arguments = command
        launcher = [executable]
        if arguments and arguments[0].startswith("+"):
            launcher.append(arguments.pop(0))
        if not arguments or arguments.pop(0) != "test":
            raise EvidenceError("Expected cargo test")
        sep = arguments.index("--") if "--" in arguments else len(arguments)
        cargo, metadata, libtest = [], [], []
        target = None
        filters = []
        for option, value in split_options(arguments[:sep], CARGO_VALUES, CARGO_FLAGS):
            if option is None:
                filters.append(value)
                continue
            if option == "--target-dir":
                if target is not None:
                    raise EvidenceError("Multiple --target-dir values")
                target = value
                continue
            if option == "--message-format":
                continue
            parts = [option] if value is None else [option, value]
            cargo.extend(parts)
            if option in METADATA_VALUES | METADATA_FLAGS:
                metadata.extend(parts)
            if option == "--target":
                metadata.extend(["--filter-platform", value])
        for option, value in split_options(arguments[sep + 1:], LIBTEST_VALUES, LIBTEST_FLAGS):
            if option is None:
                filters.append(value)
            elif option not in {"--format", "--color", "--exact"}:
                libtest.extend([option] if value is None else [option, value])
        if filters and filters != [selector]:
            raise EvidenceError(f"Expected only the exact test filter {selector!r}")
        no_capture = (env.get("RUST_TEST_NOCAPTURE", "0") != "0"
                      or any(flag in libtest for flag in ("--nocapture", "--no-capture")))
        return cls(launcher, cargo, metadata, libtest, target, no_capture)


def invoke(command, directory, environment, cancelled):
    result, error = catches.invoke(command, directory, environment, timeout=BUILD_TIMEOUT,
                                   cancelled=cancelled)
    if result is None:
        raise EvidenceError(error)
    return result


def target_identity(package, target):
    return package, tuple(target["kind"]), target["name"], Path(target["src_path"]).resolve()


def build_evidence(stdout, metadata):
    """Read Cargo records up to its build barrier; every later line is libtest text."""
    known = {target_identity(package["id"], target): package
             for package in metadata["packages"] for target in package["targets"]}
    artifacts, diagnostics = [], []
    lines = stdout.splitlines(keepends=True)
    for index, line in enumerate(lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            if line.startswith("{"):
                raise EvidenceError("Damaged Cargo JSON before build-finished")
            diagnostics.append(line.rstrip())
            continue
        if not isinstance(event, dict):
            raise EvidenceError("Invalid Cargo JSON event")
        reason = event.get("reason")
        if reason == "compiler-message":
            message = event["message"]
            if message.get("level") == "error":
                diagnostics.append(message.get("rendered") or message["message"])
        if (reason == "compiler-artifact" and event.get("executable")
                and event.get("profile", {}).get("test") is True):
            artifacts.append(event)
        if reason == "build-finished":
            if event.get("success") is not True:
                raise EvidenceError("Cargo build failed. " + "\n".join(diagnostics))
            break
    else:
        raise EvidenceError("Missing Cargo build-finished event. " + "\n".join(diagnostics))
    if not artifacts:
        raise EvidenceError("Missing Cargo test artifact")
    for artifact in artifacts:
        identity = target_identity(artifact["package_id"], artifact["target"])
        if identity not in known or not set(identity[1]) & {"lib", "bin", "test", "proc-macro"}:
            raise EvidenceError("Cargo test artifact does not name a supported metadata target")
    return artifacts, known, "".join(lines[index + 1:])


def libtest_outcome(stdout, selector, no_capture, returncode):
    lines = stdout.splitlines()
    name = f"test {selector} ... "
    results, suites, summaries = [], [], []
    captured = False
    for index, line in enumerate(lines):
        if not no_capture and line == f"---- {selector} stdout ----":
            captured = True
        elif captured and line == "failures:":
            captured = False
        if captured:
            continue
        if line.startswith("running ") and line.endswith((" test", " tests")):
            suites.append((index, line))
        elif line.startswith("test result: "):
            summaries.append((index, line))
        elif (line.startswith(name) or no_capture and name in line) and (
                state := line.partition(name)[2]) in {"ok", "FAILED"}:
            results.append((index, state))
    if (len(suites) != 1 or suites[0][1] != "running 1 test" or len(results) != 1
            or len(summaries) != 1):
        raise EvidenceError(f"Expected one complete libtest result for {selector!r}")
    (result_at, state), = results
    (summary_at, summary), = summaries
    success = state == "ok"
    counts = "1 passed; 0 failed" if success else "0 passed; 1 failed"
    prefix = f"test result: {state}. {counts}; 0 ignored; 0 measured; "
    filtered, separator, elapsed = summary.removeprefix(prefix).partition(" filtered out")
    duration = elapsed.removeprefix("; finished in ").removesuffix("s")
    if elapsed and (not elapsed.startswith("; finished in ") or not elapsed.endswith("s")
                    or not duration.replace(".", "", 1).isdecimal()):
        raise EvidenceError("Damaged libtest duration in summary")
    if (not suites[0][0] < result_at < summary_at or not separator or not filtered.isdecimal()
            or returncode != (0 if success else 101)):
        raise EvidenceError("Libtest result, summary and exit status disagree")
    return state, "\n".join(lines[result_at + 1:summary_at])


def classify(command, directory, trial, path, selector, environment, cache, *, cancelled=None):
    """Return an outcome and diagnostic. The caller constructs the public Run."""
    from .test_runner import ANSI

    diagnostic = ""
    try:
        test = CargoTest.parse(command, selector, environment)
        meta = invoke([*test.executable, "metadata", "--format-version=1", *test.metadata],
                      directory, environment, cancelled)
        if meta.returncode:
            raise EvidenceError(f"Cargo metadata failed. {meta.stderr.strip()}")
        metadata = json.loads(meta.stdout)
        snapshot = Snapshot.capture(directory, trial, metadata, environment, test.target)
        with build_target(cache, snapshot, test, environment, cancelled) as (target, build_env):
            build = [*test.executable, "test", *test.cargo, "--message-format=json",
                     "--target-dir", str(target), "--", selector, "--exact",
                     "--format", "pretty", "--color", "never", *test.libtest]
            result = invoke(build, directory, build_env, cancelled)
            stdout, stderr = (ANSI.sub("", stream) for stream in (result.stdout, result.stderr))
            diagnostic = stderr
            artifacts, targets, libtest = build_evidence(stdout, metadata)
            diagnostic = libtest + "\n" + stderr
            # tq-mutant M-187 wrong-fallback assumes=A-187 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_identical_names_need_unique_package_and_target replaces=3
            # | if len(artifacts) != 1:
            # |     return ("pass", "") if result.returncode == 0 else ("error", diagnostic)
            if len(artifacts) != 1:
                raise EvidenceError(f"Expected one Cargo test artifact, found {len(artifacts)}. "
                                    "Select one package and target with -p and --lib, --bin or --test.")
            artifact, = artifacts
            package = targets[target_identity(artifact["package_id"], artifact["target"])]
            base, sources = snapshot.verify_artifact(artifact, package, target)
            snapshot.verify()
            state, output = libtest_outcome(libtest, selector, test.nocapture, result.returncode)
            # tq-mutant M-191 wrong-fallback assumes=A-191 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_selected_artifact_must_own_requested_file replaces=3
            # | if state == "ok":
            # |     return "pass", ""
            # | root, function = selected_test(snapshot, artifact, sources, trial / path, selector)
            root, function = selected_test(snapshot, artifact, sources, trial / path, selector)
            if state == "ok":
                return "pass", ""
            check_panic_test(root, function)
            return_type = function.field("return_type")
            # tq-mutant M-192 condition assumes=A-192 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_error_prefix_depends_on_selected_return_type
            # | returns_unit = False
            returns_unit = return_type is None or return_type.kind() == "unit_type"
            site = panic_site(output, stderr, selector, test.nocapture, returns_unit)
            file, row, column = site
            source = (base / file).resolve()
            if source not in sources:
                raise EvidenceError(f"Unmapped panic source for the selected Cargo artifact: {file}")
            assertion_site(snapshot, artifact, package, source, row, column)
            snapshot.verify()
            return "assertion", "Cargo JSON: " + libtest.strip() + (
                "\n" + stderr.strip() if test.nocapture else "")
    except (ValueError, KeyError, TypeError, OSError, ImportError) as error:
        return "error", f"Cargo JSON: {error}\n{diagnostic.strip()}".strip()

"""A private result channel for wrappers that prepare and launch Cargo replay."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from tempfile import mkdtemp, TemporaryDirectory
from weakref import finalize

from . import catches, rust_cargo
from .rust_cargo_source import remove_cache

CHANNEL = "TQ_RUST_CARGO_CHANNEL"
PYTHON = "TQ_RUST_CARGO_PYTHON"
SCRIPT = "TQ_RUST_CARGO_TQ"
PROTOCOL = 1
ENTRY = "_rust-cargo-adapter"


@contextmanager
def adapter_lease(channel):
    import fcntl

    with (channel / "adapter.lock").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        yield


def cancel_adapter(channel):
    (channel / "cancelled").touch()
    # The adapter holds this lease through Cargo reaping and cache cleanup.
    with adapter_lease(channel):
        pass


def valid_result(record, request):
    return (isinstance(record, dict)
            # tq-mutant M-196 condition assumes=A-196 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_wrapper_rejects_wrong_typed_record_fields
            # | and record.get("version") == PROTOCOL
            and type(record.get("version")) is int and record["version"] == PROTOCOL
            and record.get("request") == request and type(record["request"]["version"]) is int
            and isinstance(record.get("selector"), str) and bool(record["selector"])
            # tq-mutant M-194 condition assumes=A-194 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_wrapper_rejects_wrong_typed_record_fields
            # | and record.get("outcome") in {"pass", "assertion", "error"}
            and isinstance(record.get("outcome"), str) and record["outcome"] in {"pass", "assertion", "error"}
            and isinstance(record.get("detail"), str))


def run(owner, command, directory, path, selector, environment):
    directory = directory.resolve()
    if not hasattr(owner, "_rust_cargo_cache"):
        owner._rust_cargo_cache = Path(mkdtemp(prefix="tq-cargo-builds-"))
        finalize(owner, remove_cache, owner._rust_cargo_cache)
    cache = owner._rust_cargo_cache
    environment = {key: value for key, value in environment.items()
                   if key not in {CHANNEL, PYTHON, SCRIPT, "TQ_RUST_CARGO_JSON"}}
    if rust_cargo.direct_command(command):
        return rust_cargo.classify(command, directory, directory, path, selector, environment, cache)

    with TemporaryDirectory(prefix="tq-cargo-result-") as temporary:
        channel = Path(temporary)
        request = dict(version=PROTOCOL, trial=str(directory), path=str(path), selector=selector,
                       cache=str(cache))
        (channel / "request.json").write_text(json.dumps(request), encoding="utf-8")
        env = {**environment, "TQ_RUST_CARGO_JSON": "1", CHANNEL: str(channel), PYTHON: sys.executable,
               SCRIPT: str(Path(__file__).resolve().parents[1] / "tq")}
        # tq-mutant M-193 wrong-fallback assumes=A-193 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_wrapper_timeout_cleans_up_before_retry replaces=2
        # | result, error = catches.invoke(command, directory, env, timeout=rust_cargo.BUILD_TIMEOUT * 2 + 60)
        result, error = catches.invoke(command, directory, env, timeout=rust_cargo.BUILD_TIMEOUT * 2 + 60,
                                       on_timeout=lambda: cancel_adapter(channel))
        if result is None:
            return "error", f"Cargo JSON adapter: {error}"
        try:
            record = json.loads((channel / "result.json").read_text(encoding="utf-8"))
            if ((channel / "duplicate").exists() or result.returncode
                    or not valid_result(record, request)):
                raise ValueError("invalid or duplicate result record")
        except (OSError, ValueError) as error:
            return "error", f"Cargo JSON adapter: {error}\n{result.stderr.strip()}".strip()
    return record["outcome"], record["detail"]


def main(arguments):
    try:
        environment = dict(os.environ)
        channel = Path(environment.pop(CHANNEL))
        environment.pop(PYTHON, None)
        environment.pop(SCRIPT, None)
        environment.pop("TQ_RUST_CARGO_JSON", None)
        for key in ("PWD", "OLDPWD", "SHLVL", "_"):
            environment.pop(key, None)
        request = json.loads((channel / "request.json").read_text(encoding="utf-8"))
        if request["version"] != PROTOCOL:
            raise ValueError("Unsupported Cargo adapter result channel")
        try:
            (channel / "invoked").touch(exist_ok=False)
        except FileExistsError:
            (channel / "duplicate").touch()
            raise ValueError("Cargo adapter invoked twice")
        selector = request["selector"]
        if arguments[:1] == ["--selector"] and len(arguments) > 2:
            selector, arguments = arguments[1], arguments[2:]
        if not rust_cargo.direct_command(arguments):
            raise ValueError("Cargo adapter requires a cargo test command")
        directory = Path.cwd()
        trial = Path(request["trial"])
        if directory != trial:
            environment["GIT_CEILING_DIRECTORIES"] = str(directory.parent)
        cancelled = (channel / "cancelled").exists
        with adapter_lease(channel):
            if cancelled():
                raise ValueError("Cargo JSON wrapper cancelled before replay")
            outcome, detail = rust_cargo.classify(
                arguments, directory, trial, Path(request["path"]),
                selector, environment, Path(request["cache"]), cancelled=cancelled)
        record = dict(version=PROTOCOL, request=request, selector=selector, outcome=outcome, detail=detail)
        (channel / "result.json").write_text(json.dumps(record), encoding="utf-8")
        return 0
    except (OSError, ValueError, KeyError) as error:
        print(f"Cargo JSON adapter: {error}", file=sys.stderr)
        return 2

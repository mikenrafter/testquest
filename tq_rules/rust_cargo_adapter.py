"""A private result channel for wrappers that prepare and launch Cargo replay."""

import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import mkdtemp, TemporaryDirectory
from weakref import finalize

from . import catches, rust_cargo

CHANNEL = "TQ_RUST_CARGO_CHANNEL"
PYTHON = "TQ_RUST_CARGO_PYTHON"
SCRIPT = "TQ_RUST_CARGO_TQ"
PROTOCOL = 1
ENTRY = "_rust-cargo-adapter"


def run(owner, command, directory, path, selector, environment):
    directory = directory.resolve()
    if not hasattr(owner, "_rust_cargo_cache"):
        owner._rust_cargo_cache = Path(mkdtemp(prefix="tq-cargo-builds-"))
        finalize(owner, shutil.rmtree, owner._rust_cargo_cache, ignore_errors=True)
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
        result, error = catches.invoke(command, directory, env, timeout=rust_cargo.BUILD_TIMEOUT * 2 + 60)
        if result is None:
            return "error", f"Cargo JSON adapter: {error}"
        try:
            record = json.loads((channel / "result.json").read_text(encoding="utf-8"))
            if ((channel / "duplicate").exists() or result.returncode
                    or not isinstance(record, dict) or record.get("version") != PROTOCOL
                    or record.get("request") != request
                    or not isinstance(record.get("selector"), str) or not record["selector"]
                    or record.get("outcome") not in {"pass", "assertion", "error"}
                    or not isinstance(record.get("detail"), str)):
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
        outcome, detail = rust_cargo.classify(
            arguments, directory, trial, Path(request["path"]),
            selector, environment, Path(request["cache"]))
        record = dict(version=PROTOCOL, request=request, selector=selector, outcome=outcome, detail=detail)
        (channel / "result.json").write_text(json.dumps(record), encoding="utf-8")
        return 0
    except (OSError, ValueError, KeyError) as error:
        print(f"Cargo JSON adapter: {error}", file=sys.stderr)
        return 2

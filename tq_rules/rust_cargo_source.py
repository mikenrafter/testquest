"""Source snapshots and private Cargo build directories for structured replay."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import mkdtemp
from time import sleep


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def walk_error(error):
    raise error


def files_in(root, excluded):
    files = {}
    for directory, dirs, names in os.walk(root, onerror=walk_error):
        directory = Path(directory)
        for name in dirs[:]:
            if name == ".git" or directory / name in excluded:
                dirs.remove(name)
            elif (directory / name).is_symlink():
                raise ValueError(f"Missing provenance for symlinked Cargo input {directory / name}")
        for name in names:
            path = directory / name
            if name == ".git":
                continue
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Missing provenance for Cargo input {path}")
            files[path.relative_to(root)] = digest(path)
    return files


def config_locations(directory, environment):
    home = Path(environment.get("CARGO_HOME", Path.home() / ".cargo"))
    home = directory / home
    yield home / "config"
    yield home / "config.toml"
    for parent in (directory, *directory.parents):
        yield parent / ".cargo" / "config"
        yield parent / ".cargo" / "config.toml"
        yield parent / "rust-toolchain"
        yield parent / "rust-toolchain.toml"


@dataclass
class Snapshot:
    root: Path
    directory: Path
    trial: Path
    excluded: tuple[Path, ...]
    files: dict[Path, str]
    config: dict[Path, str | None]
    requested: Path | None

    @classmethod
    def capture(cls, directory, trial, metadata, environment, target):
        root = Path(metadata["workspace_root"]).resolve()
        if not root.is_relative_to(directory):
            raise ValueError("Missing provenance for Cargo workspace outside the invocation tree")
        requested = (directory / target).resolve() if target is not None else None
        cargo_target = Path(metadata["target_directory"]).resolve()
        excluded = tuple(path for path in (root / "target", cargo_target, requested)
                         if path is not None and path != root)
        for package in metadata["packages"]:
            if package["source"] is None:
                sources = [Path(package["manifest_path"]), *(Path(target["src_path"])
                           for target in package["targets"])]
                if any(not path.resolve().is_relative_to(root)
                       or any(path.resolve().is_relative_to(out) for out in excluded)
                       for path in sources):
                    raise ValueError(f"Missing provenance for local Cargo package {package['id']}")
        files = files_in(root, excluded)
        config = {path: digest(path) if path.is_file() else None
                  for path in config_locations(directory, environment)}
        if directory != trial:
            expected = trial / root.relative_to(directory)
            # The staged workspace must also contain this trial's tests,
            # manifests, build inputs and fixtures.
            trial_excluded = tuple(expected / path.relative_to(root) for path in excluded
                                   if path.is_relative_to(root))
            if files_in(expected, trial_excluded) != files:
                raise ValueError("Source mismatch between replay input and staged Cargo workspace")
        return cls(root, directory, trial, excluded, files, config, requested)

    def verify(self):
        if (files_in(self.root, self.excluded) != self.files
                or any((digest(path) if path.is_file() else None) != value
                       for path, value in self.config.items())):
            raise ValueError("Source mismatch during Cargo trial")

    def selected_path(self, path):
        return self.directory / path.relative_to(self.trial)

    def require_input(self, path):
        path = path.resolve()
        if not path.is_relative_to(self.root) or path.relative_to(self.root) not in self.files:
            raise ValueError(f"Unmapped Rust source location {path}")
        return path

    def verify_artifact(self, artifact, package, target):
        executable = Path(artifact["executable"]).resolve()
        if not executable.is_relative_to(target) or not executable.is_file():
            raise ValueError("Missing provenance for Cargo artifact outside the build directory")
        dep_file = executable.with_suffix(".d")
        if not dep_file.is_file():
            raise ValueError("Missing Cargo test artifact dependency info")
        # rustc's first dep-info rule is a make-style list of paths. A
        # backslash quotes whitespace and a doubled dollar quotes a dollar.
        rule = dep_file.read_text(encoding="utf-8").partition("\n")[0]
        _, separator, dependencies = rule.partition(": ")
        if not separator:
            raise ValueError("Damaged Cargo test artifact dependency info")
        package_root = Path(package["manifest_path"]).parent
        source_root = Path(artifact["target"]["src_path"]).resolve()
        paths = tuple(make_paths(dependencies))
        for base in (self.root, package_root, self.directory):
            if any((base / path).resolve() == source_root for path in paths):
                return base, {self.require_input(base / path) for path in paths}
        raise ValueError("Cargo test artifact dependency info omits its target source")

    def read(self, path):
        path = self.require_input(path)
        data = path.read_bytes()
        if sha256(data).hexdigest() != self.files[path.relative_to(self.root)]:
            raise ValueError(f"Source mismatch at {path}")
        return data.decode("utf-8")


def make_paths(rule):
    path, escaped = [], False
    for char in rule:
        if escaped:
            path.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char.isspace():
            if path:
                yield "".join(path).replace("$$", "$")
                path.clear()
        else:
            path.append(char)
    if escaped:
        raise ValueError("Truncated dependency path in Cargo artifact")
    if path:
        yield "".join(path).replace("$$", "$")


@contextmanager
def build_target(cache, snapshot, test, environment, cancelled):
    """Lease one of two snapshot-keyed targets for the duration of the run."""
    requested = snapshot.requested
    if requested is not None and requested.exists():
        if not requested.is_dir():
            raise ValueError(f"Cargo --target-dir must be a directory: {requested}")
        if any(requested.iterdir()):
            # tq-mutant M-188 wrong-fallback assumes=A-188 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_prebuilt_panic_cannot_borrow_new_source_coordinates replaces=1
            # | yield requested, environment
            # | return
            raise ValueError(f"Missing provenance for existing Cargo --target-dir {requested}")

    # Selector and test flags are runtime inputs. The configured Cargo launcher,
    # Cargo flags, environment, config bytes and workspace location affect the build.
    context = [str(snapshot.root), test.executable, test.cargo, sorted(environment.items()),
               sorted((str(path), value) for path, value in snapshot.config.items()),
               sorted((str(path), value) for path, value in snapshot.files.items())]
    key = sha256(json.dumps(context).encode()).hexdigest()
    interrupted_prefix = ".interrupted-"
    import fcntl

    with (cache / "lease").open("a") as lease:
        if cancelled is None:
            fcntl.flock(lease, fcntl.LOCK_EX)
        else:
            while not cancelled():
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    sleep(0.1)
            else:
                raise InterruptedError("Cargo JSON wrapper cancelled while waiting for a build lease")
        target = cache / key
        if not target.exists():
            existing = sorted(
                (path for path in cache.iterdir()
                 if not path.name.startswith(interrupted_prefix) and path.is_dir()),
                key=lambda path: path.stat().st_mtime_ns,
            )
            for stale in existing[:-1]:
                shutil.rmtree(stale)
            target.mkdir(mode=0o700)
        build_env = {**environment, "CARGO_BUILD_BUILD_DIR": str(target)}
        try:
            yield target, build_env
            if cancelled is not None and cancelled():
                raise InterruptedError("Cargo JSON wrapper cancelled before replay completed")
        except BaseException:
            if target.exists():
                # CLAIM(interrupted-target): move the build out of the cache key before
                # deletion can fail [test_wrapper_timeout_retries_clean_when_deletion_fails].
                # tq-mutant M-197 wrong-fallback assumes=A-197 killed-by=tests/test_tq_rust_cargo_json.py::CargoJsonRunnerTests::test_wrapper_timeout_retries_clean_when_deletion_fails replaces=3
                # | shutil.rmtree(target, ignore_errors=True)
                quarantine = Path(mkdtemp(prefix=interrupted_prefix, dir=cache))
                target.rename(quarantine / target.name)  # ↳ CLAIM(interrupted-target)
                shutil.rmtree(quarantine, ignore_errors=True)
            raise
        else:
            os.utime(target)

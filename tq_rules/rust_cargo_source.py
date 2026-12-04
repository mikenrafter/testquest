"""Source snapshots and private Cargo build directories for structured replay."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import stat
import sys
from tempfile import mkdtemp, NamedTemporaryFile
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


CACHE_SLOTS = 2
RESIDUE_LIMIT = 3


@contextmanager
def cache_lease(cache, cancelled=None):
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
        yield


def read_index(index):
    try:
        if not stat.S_ISREG(index.lstat().st_mode):
            return {}
        slots = json.loads(index.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    if not isinstance(slots, dict) or len(slots) > CACHE_SLOTS:
        return {}
    if any(not isinstance(name, str) or not name.startswith("slot-")
           or Path(name).name != name or "\0" in name for name in slots.values()):
        return {}
    if len(set(slots.values())) != len(slots):
        return {}
    return {key: name for key, name in slots.items()
            if not (index.parent / name).is_symlink() and (index.parent / name).is_dir()}


def write_index(index, slots):
    output = NamedTemporaryFile(mode="w", encoding="utf-8", dir=index.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            json.dump(slots, output)
        os.replace(temporary, index)
    finally:
        temporary.unlink(missing_ok=True)


def retry_remove(remove, path, error):
    if isinstance(error, FileNotFoundError):
        return
    if not isinstance(error, PermissionError):
        raise error
    path = Path(path)
    if remove in (os.open, os.scandir, os.lstat):
        # rmtree reports lstat for a child of the directory that lacks search permission.
        directory = path.parent if remove is os.lstat else path
        mode = directory.lstat().st_mode
        if not stat.S_ISDIR(mode) or mode & stat.S_IRWXU == stat.S_IRWXU:
            raise error
        fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # tq-mutant M-199 wrong-fallback assumes=A-199 killed-by=tests/test_tq_rust_cargo_json.py::CargoBuildCacheTests::test_sweep_reclaims_unreadable_output_directories replaces=2
            # | raise error
            os.chmod(directory.name, stat.S_IMODE(mode) | stat.S_IRWXU,
                     dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
        remove_tree(directory)
        return
    if remove not in (os.unlink, os.rmdir):
        raise error
    parent = path.parent
    mode = parent.lstat().st_mode
    if not stat.S_ISDIR(mode):
        raise error
    # Retry through the same directory descriptor used to repair permissions.
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, stat.S_IMODE(mode) | stat.S_IRWXU)
        remove(path.name, dir_fd=fd)
    finally:
        os.close(fd)


def remove_tree(path):
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry_remove)
    else:
        shutil.rmtree(path, onerror=lambda remove, name, exc: retry_remove(remove, name, exc[1]))


def sweep_cache(cache, keep, limit):
    failures = []
    for path in cache.iterdir():
        if path.name in keep:
            continue
        try:
            if stat.S_ISDIR(path.lstat().st_mode):
                remove_tree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            failures.append(error)
    if len(failures) > limit:
        raise OSError(f"Cargo build cache residue at {cache}: could not remove {len(failures)} "
                      f"entries (available capacity {limit}). {failures[-1]}") from failures[-1]


def remove_cache(cache):
    with cache_lease(cache):
        sweep_cache(cache, {"lease"}, 0)
        (cache / "lease").unlink()
        cache.rmdir()


@contextmanager
def build_target(cache, snapshot, test, environment, cancelled):
    """Lease a private Cargo target and list it for reuse after replay completes."""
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
    index = cache / "index.json"
    with cache_lease(cache, cancelled):
        slots = read_index(index)
        if key not in slots and len(slots) == CACHE_SLOTS:
            slots.popitem()
            write_index(index, slots)
        keep = {"lease", *slots.values()}
        if not index.is_symlink() and index.is_file():
            keep.add(index.name)
        # Tolerate two undeletable leftovers; this lease can leave one more.
        sweep_cache(cache, keep, RESIDUE_LIMIT - 1)
        name = slots.pop(key, None)
        if name is None:
            target = Path(mkdtemp(prefix="slot-", dir=cache))
        else:
            # Commit retirement before letting Cargo touch the warm slot.
            write_index(index, slots)
            target = cache / name
        build_env = {**environment, "CARGO_BUILD_BUILD_DIR": str(target)}
        yield target, build_env
        if cancelled is not None and cancelled():
            raise InterruptedError("Cargo JSON wrapper cancelled before replay completed")
        # CLAIM(completed-slot): successful replay publishes the slot for reuse.
        # tq-mutant M-198 wrong-fallback assumes=A-198 killed-by=tests/test_tq_rust_cargo_json.py::CargoBuildCacheTests::test_success_relists_slot_and_retains_two_most_recent_builds
        # | pass
        write_index(index, dict([(key, target.name), *slots.items()][:CACHE_SLOTS]))

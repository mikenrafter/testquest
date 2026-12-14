"""JVM framework-source discovery stays within the scanned project."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tq_rules.source import project_root
from tq_rules.ast_grep_jvm import _repo_package_directories
from tq_rules.ast_grep_jvm_signatures import _repo_defines_api, defines_assertion_api


class JvmSourceScope(unittest.TestCase):
    def setUp(self):
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        _repo_package_directories.cache_clear()
        _repo_defines_api.cache_clear()
        self.addCleanup(_repo_defines_api.cache_clear)

    def api(self, module):
        source = module / "src/main/java/org/junit/Assert.java"
        source.parent.mkdir(parents=True)
        source.write_text("package org.junit; public class Assert {}")
        return source

    def test_unmarked_probe_does_not_inspect_temporary_neighbors(self):
        # why: registry parser probes may live beside protected system temp directories.
        # catches: treating an unmarked probe directory as a multi-module repository.
        (self.root / ".git").mkdir()  # An empty marker is not a Git repository.
        neighbor = self.root / "unrelated"
        neighbor.mkdir()
        attempted = []
        original = Path.is_file
        original_directory = Path.is_dir
        def stat(path):
            attempted.append(path)
            if path.is_relative_to(neighbor):
                raise PermissionError("protected neighbor")
            return original(path)
        def directory(path):
            attempted.append(path)
            if path.is_relative_to(neighbor) or not path.is_relative_to(self.root):
                raise PermissionError("outside probe scope")
            return original_directory(path)
        file = SimpleNamespace(path=self.root / "Probe.java", module=self.root)
        with patch.object(Path, "is_file", stat):
            self.assertFalse(defines_assertion_api(file, "junit4"))
        with patch.object(Path, "is_dir", directory):
            self.assertEqual(_repo_package_directories(self.root, self.root.parent, ("org", "junit")), ())
        self.assertFalse(any(path.is_relative_to(neighbor) for path in attempted))
        own = self.root / "own"
        source = self.api(own)
        self.assertTrue(defines_assertion_api(SimpleNamespace(path=own / "Test.java", module=own), "junit4"))
        self.assertTrue(source.is_file())
        # A valid repository outside the replay ceiling is unrelated too.
        shared = self.root / "shared"
        (shared / ".git").mkdir(parents=True)
        (shared / ".git/HEAD").write_text("ref: refs/heads/main\n")
        replay = shared / "copy"
        replay.mkdir()
        probe = replay / "Test.java"
        self.assertEqual(project_root(probe, None, {".git"}), shared)
        with patch.dict(os.environ, GIT_CEILING_DIRECTORIES=str(shared)):
            self.assertEqual(project_root(probe, None, {".git"}), replay)
            self.assertEqual(_repo_package_directories(replay, shared, ("org", "junit")), ())
        self.assertIn(source.parent, _repo_package_directories(own, own.parent, ("org", "junit")))

    def test_marked_repository_continues_past_unreadable_module(self):
        # why: an inaccessible unrelated module must not suppress a later real API owner.
        # catches: aborting discovery at the first failed marker stat or skipping all siblings.
        (self.root / ".git").mkdir()
        (self.root / ".git/HEAD").write_text("ref: refs/heads/main\n")
        denied = self.root / "denied"
        denied.mkdir()
        module = self.root / "framework"
        expected = self.api(module)
        attempted = []
        original_stat, original_iter = Path.is_file, Path.iterdir
        def stat(path):
            attempted.append(path)
            if path.is_relative_to(denied):
                raise PermissionError("unreadable module")
            return original_stat(path)
        def entries(path):
            return iter([denied, module]) if path == self.root else original_iter(path)
        with patch.object(Path, "is_file", stat), patch.object(Path, "iterdir", entries):
            self.assertTrue(_repo_defines_api(self.root, "junit4"))
        self.assertIn(denied / "src/main/java/org/junit/Assert.java", attempted)
        self.assertIn(expected, attempted)
        # An unmarked grouping directory inside the marked repository still
        # contains legitimate source modules, as Gradle/Maven layouts do.
        group = self.root / "group"
        nested = self.api(group / "library")
        self.assertTrue(_repo_defines_api(group, "junit4"))
        self.assertIn(nested.parent, _repo_package_directories(self.root, group, ("org", "junit")))


    def test_sibling_symlink_does_not_import_an_external_api_owner(self):
        # why: a directory link cannot silently make unrelated source the assertion owner.
        # catches: following an outside sibling and misclassifying the scanned project's tests.
        project = self.root / "project"
        (project / ".git").mkdir(parents=True)
        (project / ".git/HEAD").write_text("ref: refs/heads/main\n")
        outside = self.root / "outside"
        self.api(outside)
        (project / "linked").symlink_to(outside, target_is_directory=True)
        self.assertFalse(_repo_defines_api(project, "junit4"))
        self.assertTrue(_repo_defines_api(outside, "junit4"))

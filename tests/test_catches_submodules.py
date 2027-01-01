"""Replay copies carry the submodule contents the revision pins."""
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches


class CatchesSubmodules(TqCase):
    def setUp(self):
        super().setUp()
        self.library = self.scratch / "library"
        self.library.mkdir()
        self.run_git(self.library, "init", "-q")
        (self.library / "lib.txt").write_text("pinned\n", encoding="utf-8")
        self.run_git(self.library, "add", "lib.txt")
        self.run_git(self.library, "commit", "-q", "-m", "Pinned")
        self.git("init", "-q")
        self.write("app.txt", "app\n")
        self.run_git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                     str(self.library), "sub")
        self.commit("App with a submodule")
        self.revision = self.run_git(self.repo, "rev-parse", "HEAD").strip()
        (self.library / "lib.txt").write_text("later\n", encoding="utf-8")
        self.run_git(self.library, "commit", "-q", "-am", "Later")

    def run_git(self, directory, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Tq Tests", "-c", "user.email=tq@example.test",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=directory, capture_output=True, text=True, check=True).stdout

    def snapshot(self, worktree):
        destination = self.scratch / ("copy-worktree" if worktree else "copy-revision")
        destination.mkdir()
        catches.snapshot(self.repo, destination, worktree, self.revision)
        return destination

    def test_revision_copy_holds_the_pinned_submodule_files(self):
        # catches: a replay copy made with git archive alone, which leaves the submodule empty.
        copy = self.snapshot(False)
        self.assertEqual((copy / "app.txt").read_text(), "app\n")
        self.assertEqual((copy / "sub" / "lib.txt").read_text(), "pinned\n")

    def test_worktree_copy_holds_the_checked_out_submodule_files(self):
        # catches: the worktree copy skipping the submodule because its gitlink is a directory.
        (self.repo / "sub" / "lib.txt").write_text("edited\n", encoding="utf-8")
        copy = self.snapshot(True)
        self.assertEqual((copy / "sub" / "lib.txt").read_text(), "edited\n")

    def test_uninitialised_submodule_leaves_an_empty_directory(self):
        # catches: failing the whole replay when a submodule was never checked out.
        self.run_git(self.repo, "submodule", "deinit", "-q", "-f", "sub")
        copy = self.snapshot(False)
        self.assertEqual((copy / "app.txt").read_text(), "app\n")
        self.assertFalse((copy / "sub" / "lib.txt").exists())

    def test_missing_pinned_commit_leaves_an_empty_directory(self):
        # catches: git archive of an unfetched submodule commit aborting the replay copy.
        inner = self.repo / "sub"
        self.run_git(inner, "checkout", "-q", "--detach")
        self.run_git(self.repo, "update-index", "--cacheinfo",
                     f"160000,{'1' * 40},sub")
        self.git("commit", "-qm", "Pin a commit the submodule does not have")
        self.revision = self.run_git(self.repo, "rev-parse", "HEAD").strip()
        copy = self.snapshot(False)
        self.assertEqual((copy / "app.txt").read_text(), "app\n")
        self.assertFalse((copy / "sub" / "lib.txt").exists())


if __name__ == "__main__":
    unittest.main()

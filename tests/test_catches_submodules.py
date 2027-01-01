"""Replay copies carry the submodule contents the revision pins."""
from pathlib import Path
import shutil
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

    def run_git(self, directory, *args, input_text=None):
        return subprocess.run(
            ["git", "-c", "user.name=Tq Tests", "-c", "user.email=tq@example.test",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=directory, capture_output=True, text=True, check=True, input=input_text).stdout

    def snapshot(self, worktree):
        destination = self.scratch / ("copy-worktree" if worktree else "copy-revision")
        destination.mkdir()
        catches.snapshot(self.repo, destination, worktree, self.revision)
        return destination

    def test_revision_copy_holds_the_pinned_submodule_files(self):
        # catches: a replay copy made with git archive alone, which leaves the submodule empty,
        # or one that copies the submodule's checked-out HEAD instead of the pinned commit.
        inner = self.repo / "sub"
        self.run_git(inner, "-c", "protocol.file.allow=always", "pull", "-q", "origin", "HEAD")
        self.assertEqual((inner / "lib.txt").read_text(), "later\n")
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
        self.assertEqual(list((copy / "sub").iterdir()), [])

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
        self.assertEqual(list((copy / "sub").iterdir()), [])

    def test_conflicted_gitlink_is_copied_once(self):
        # catches: recursing once per conflict stage, which fails on the second copy of a symlink.
        inner = self.repo / "sub"
        (inner / "link").symlink_to("lib.txt")
        self.run_git(inner, "add", "link")
        self.run_git(inner, "commit", "-q", "-m", "Link")
        pinned = self.run_git(inner, "rev-parse", "HEAD").strip()
        self.run_git(self.repo, "update-index", "--index-info", input_text="".join(
            f"160000 {pinned} {stage}\tsub\n" for stage in (1, 2, 3)))
        copy = self.snapshot(True)
        self.assertTrue((copy / "sub" / "link").is_symlink())

    def test_stale_submodule_gitdir_leaves_an_empty_directory(self):
        # catches: trusting a .git file whose gitdir is gone, which aborts the worktree copy.
        inner = self.repo / "sub"
        git_file = inner / ".git"
        if git_file.is_dir():
            shutil.rmtree(git_file)
        git_file.write_text("gitdir: ../missing-gitdir\n", encoding="utf-8")
        copy = self.snapshot(True)
        self.assertEqual((copy / "app.txt").read_text(), "app\n")
        self.assertEqual(list((copy / "sub").iterdir()), [])

    def test_submodule_symlink_may_point_into_the_superproject(self):
        # catches: checking a submodule symlink against the submodule directory instead of the whole copy.
        inner = self.repo / "sub"
        (inner / "shared").symlink_to("../app.txt")
        self.run_git(inner, "add", "shared")
        self.run_git(inner, "commit", "-q", "-m", "Link to the app")
        self.git("add", "sub")
        self.git("commit", "-qm", "Pin the linking commit")
        self.revision = self.run_git(self.repo, "rev-parse", "HEAD").strip()
        for worktree in (False, True):
            copy = self.snapshot(worktree)
            self.assertEqual((copy / "sub" / "shared").read_text(), "app\n")


if __name__ == "__main__":
    unittest.main()

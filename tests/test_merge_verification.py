"""使用真实 Git 验证手动合并；也可用 unittest 单独运行。"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_hub.workspace import Workspace, WorkspaceError


class MergeVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-qm", "initial")
        self.git("checkout", "-qb", "task-1")
        (self.root / "feature.txt").write_text("feature\n", encoding="utf-8")
        self.git("add", "feature.txt")
        self.git("commit", "-qm", "feature")
        self.commit = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.ws = Workspace(self.root)

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def test_rejects_unmerged_branch(self):
        with self.assertRaisesRegex(WorkspaceError, "不能标记"):
            self.ws.verify_merged(1)

    def test_accepts_real_merge(self):
        self.git("merge", "--no-ff", "-qm", "merge feature", "task-1")
        self.ws.verify_merged(1, self.commit)

    def test_accepts_fast_forward(self):
        self.git("merge", "--ff-only", "task-1")
        self.ws.verify_merged(1)

    def test_accepts_recorded_commit_after_branch_deleted(self):
        self.git("merge", "--ff-only", "task-1")
        self.git("branch", "-d", "task-1")
        self.ws.verify_merged(1, self.commit[:12])

    def test_rejects_unmerged_commit_after_branch_deleted(self):
        self.git("branch", "-D", "task-1")
        with self.assertRaisesRegex(WorkspaceError, "不能标记"):
            self.ws.verify_merged(1, self.commit)

    def test_rejects_missing_evidence(self):
        self.git("branch", "-D", "task-1")
        with self.assertRaisesRegex(WorkspaceError, "无法验证"):
            self.ws.verify_merged(1)

    def test_rejects_invalid_or_unknown_commit(self):
        for commit in ("HEAD", "--help", "0" * 40):
            with self.subTest(commit=commit), self.assertRaises(WorkspaceError):
                self.ws.verify_merged(1, commit)

    def test_checks_branch_tip_even_if_recorded_commit_is_merged(self):
        self.git("merge", "--ff-only", "task-1")
        self.git("checkout", "-q", "task-1")
        self.git("commit", "--allow-empty", "-qm", "unmerged follow-up")
        self.git("checkout", "-q", "main")
        with self.assertRaisesRegex(WorkspaceError, "不能标记"):
            self.ws.verify_merged(1, self.commit)


if __name__ == "__main__":
    unittest.main()

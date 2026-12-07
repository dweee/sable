"""Regression tests for deterministic Forgejo upstream-sync conflict reporting."""
import importlib.util
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("sync_upstream", ROOT / "ci/sync-upstream.py")
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class SyncUpstreamConflictTests(unittest.TestCase):
    POLICY = {
        "base": "main",
        "upstream": "https://example.invalid/upstream.git",
        "branch": "main",
        "required_workflows": ["pr-checks.yml"],
    }

    def _run_conflict(self, existing_issues, repo="d/fixture"):
        calls = []

        def fake_api(path, payload=None, method=None, repo=None):
            calls.append((method or ("POST" if payload is not None else "GET"), path, payload))
            if path.startswith("/issues?"):
                return existing_issues
            if path == "/issues" and payload is not None:
                return {"number": 12, "html_url": f"https://git.monke.fail/{repo}/issues/12"}
            return {"number": 12, "html_url": f"https://git.monke.fail/{repo}/issues/12"}

        err = subprocess.CalledProcessError(
            1, ["git", "merge-tree"],
            output="100644 blob 1 a.txt\nCONFLICT (content): Merge conflict in a.txt\nCONFLICT (content): Merge conflict in b.txt\n",
        )

        def fake_git(*args, data=None):
            if args == ("rev-parse", "HEAD"):
                return "a" * 40
            if args[:2] == ("merge-tree", "--write-tree"):
                raise err
            raise AssertionError(f"unexpected git args: {args}")

        with patch.dict(os.environ, {"GITHUB_REPOSITORY": repo, "UPDATE_TOKEN": "tok", "TOKEN": "tok"}), \
             patch.object(MOD, "load_policy", return_value=self.POLICY), \
             patch.object(MOD, "git", side_effect=fake_git), \
             patch.object(MOD, "resolve_upstream", return_value="b" * 40), \
             patch.object(MOD.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)), \
             patch.object(MOD, "current_login", return_value="flakey-updater"), \
             patch.object(MOD, "api", side_effect=fake_api):
            MOD.sync()
        return calls

    def test_conflict_opens_attributed_tracking_issue(self):
        calls = self._run_conflict(existing_issues=[])
        post = next(c for c in calls if c[0] == "POST" and c[1] == "/issues")
        payload = post[2]
        self.assertEqual(payload["title"], "Upstream merge conflict: main " + "b" * 12)
        self.assertIn("**Posted by:** `Forgejo Actions`", payload["body"])
        self.assertIn("**Account:** `flakey-updater`", payload["body"])
        self.assertIn(MOD.CONFLICT_MARKER, payload["body"])
        self.assertIn("CONFLICT (content): Merge conflict in a.txt", payload["body"])

    def test_existing_conflict_issue_is_deduplicated_and_noop_when_unchanged(self):
        first = self._run_conflict(existing_issues=[])
        created_payload = next(c[2] for c in first if c[0] == "POST")
        existing = [{
            "number": 9,
            "title": created_payload["title"],
            "body": created_payload["body"],
            "html_url": "https://git.monke.fail/d/fixture/issues/9",
        }]
        second = self._run_conflict(existing_issues=existing)
        self.assertFalse(any(c[0] in ("POST", "PATCH") for c in second))

        existing[0]["title"] = "Upstream merge conflict: main " + "0" * 12
        third = self._run_conflict(existing_issues=existing)
        patches = [c for c in third if c[0] == "PATCH" and c[1] == "/issues/9"]
        self.assertEqual(len(patches), 1)
        self.assertFalse(any(c[0] == "POST" for c in third))

    def test_issues_disabled_410_is_ignored_cleanly(self):
        def fake_api(path, payload=None, method=None, repo=None):
            raise MOD.ApiError("GET", path, 410)

        with patch.object(MOD, "current_login", return_value="flakey-updater"), \
             patch.object(MOD, "api", side_effect=fake_api):
            MOD.report_conflict_issue(self.POLICY, "d/fixture", "a" * 40, "b" * 40, "reason", "CONFLICT x")

    def test_clean_ancestry_closes_open_conflict_issue(self):
        calls = []

        def fake_api(path, payload=None, method=None, repo=None):
            calls.append((method or "GET", path, payload))
            if path.startswith("/issues?"):
                return [{"number": 5, "body": MOD.CONFLICT_MARKER + "\nold", "html_url": "https://git.monke.fail/d/fixture/issues/5"}]
            return {}

        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "d/fixture", "UPDATE_TOKEN": "tok", "TOKEN": "tok"}), \
             patch.object(MOD, "load_policy", return_value=self.POLICY), \
             patch.object(MOD, "git", return_value="a" * 40), \
             patch.object(MOD, "resolve_upstream", return_value="a" * 40), \
             patch.object(MOD.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(MOD, "api", side_effect=fake_api):
            MOD.sync()
        self.assertIn(("PATCH", "/issues/5", {"state": "closed"}), calls)


if __name__ == "__main__":
    unittest.main()

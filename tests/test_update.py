"""GitHub is simulated. Both deployment and rollback run the platform installer."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import update

REPO = Path(__file__).resolve().parents[1]
A, B = "a" * 40, "b" * 40


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "home with spaces"
        self.home.mkdir()
        self.state = self.home / "state"
        self.state.mkdir()
        self.target = self.home / ".config/starship.toml"
        self.patch(patch.object(update, "STATE", self.state))
        self.patch(patch.dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME="", NVIM_APPNAME=""))
        if os.name == "nt":
            # Never target the runner's real profile or redirected Documents.
            native_run = subprocess.run

            def isolated(command, **kwargs):
                if command[0] != "pwsh":
                    return native_run(command, **kwargs)
                return native_run(command + ["-UserHome", str(self.home),
                                             "-LocalAppData", str(self.home / "AppData/Local"),
                                             "-ProfilePath", str(self.home / "Documents/profile.ps1")], **kwargs)
            self.patch(patch.object(update.subprocess, "run", isolated))
        self.head = self.patch(patch.object(update, "head", return_value=A))
        self.ci = self.patch(patch.object(update, "validation", return_value="success"))
        self.download = self.patch(patch.object(update, "download", side_effect=self.snapshot))

    def patch(self, context):
        self.addCleanup(context.stop)
        return context.start()

    @staticmethod
    def snapshot(sha, dest):
        with ZipFile(dest, "w") as archive:
            archive.comment = sha.encode()
            for item in subprocess.check_output(["git", "ls-files", "-z"], cwd=REPO).decode().split("\0"):
                if not item:
                    continue
                data = (REPO / item).read_bytes()
                if item == ".config/starship.toml":
                    data += f"\n# {sha}\n".encode()
                archive.writestr(f"dotfiles-{sha}/{item}", data)

    def state_json(self):
        return json.loads((self.state / "state.json").read_text())

    def test_deploy_skip_drift_and_offline_rollback(self):
        self.target.parent.mkdir()
        extra = self.target.parent / "extra"
        extra.write_text("machine override")
        update.run("update")
        original = self.target.read_bytes()
        self.assertIn(A.encode(), original)
        self.assertFalse((self.home / ".tmux/plugins").exists())
        self.assertFalse((self.home / ".local/share/nvim").exists())
        self.assertEqual(extra.read_text(), "machine override")
        update.run("update")
        self.assertEqual(self.download.call_count, 1)
        self.head.return_value = B
        self.target.write_text("local edits")
        with self.assertRaisesRegex(RuntimeError, "starship"):
            update.run("update")
        self.assertEqual(self.target.read_text(), "local edits")
        self.assertEqual(self.state_json()["installed"], A)
        self.target.write_bytes(original)
        update.run("update")
        self.assertIn(B.encode(), self.target.read_bytes())
        self.head.side_effect = OSError("offline")
        update.run("rollback")
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(self.state_json()["installed"], A)
        self.assertTrue(self.state_json()["paused"])
        update.run("poll")
        self.head.side_effect = None
        update.run("resume")
        self.assertIn(B.encode(), self.target.read_bytes())

    def test_main_moves_during_download(self):
        self.head.side_effect = [A, B]
        with self.assertRaisesRegex(RuntimeError, "main changed"):
            update.run("update")
        self.assertFalse(self.target.exists())

    def test_interrupted_apply_does_not_advance_or_retry(self):
        update.save({"installed": A, "files": {}})
        self.head.return_value = B
        with patch.object(update, "bootstrap", side_effect=[
                [f"INSTALL   {self.target}"], RuntimeError("disk full")]):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                update.run("update")
        self.assertEqual(self.state_json()["installed"], A)
        self.assertEqual(self.state_json()["pending"], B)
        self.head.reset_mock()
        update.run("poll")
        self.head.assert_not_called()
        self.assertIn("disk full", self.state_json()["failure"])

    def test_first_apply_backs_up_prior_configuration(self):
        self.target.parent.mkdir()
        self.target.write_text("before enrollment")
        with patch.object(update, "install"), patch.object(update, "COMMAND", self.home / "dotfiles"):
            update.run("install", accept=True)
            with self.assertRaisesRegex(RuntimeError, "first installation"):
                update.run("install", accept=True)
        update.run("rollback")
        self.assertEqual(self.target.read_text(), "before enrollment")
        self.assertIsNone(self.state_json()["installed"])

    def test_existing_unmanaged_file_is_preserved(self):
        self.target.parent.mkdir()
        self.target.write_text("unmanaged")
        with self.assertRaisesRegex(RuntimeError, "starship"):
            update.run("update")
        self.assertEqual(self.target.read_text(), "unmanaged")
        self.assertFalse((self.home / ".gitconfig").exists())

    def test_no_download_without_success(self):
        for result in ("pending", "missing", "failure", "cancelled", None):
            self.ci.return_value = result
            update.run("update")
        self.head.side_effect = OSError("offline")
        with self.assertRaises(OSError):
            update.run("update")
        self.download.assert_not_called()
        self.assertFalse((self.state / "state.json").exists())

    def test_wrong_archive_and_unsafe_path(self):
        path = self.state / "bad.zip"
        with ZipFile(path, "w") as archive:
            archive.comment = A.encode()
            archive.writestr(f"dotfiles-{A}/../outside", "bad")
        for sha in (A, B):
            with self.assertRaises(ValueError):
                update.extract(path, sha, self.state)
        self.assertFalse((self.state / "outside").exists())


class ValidationTests(unittest.TestCase):
    def test_exact_push_workflow(self):
        run = dict(head_sha=A, head_branch="main", event="push", status="completed",
                   conclusion="success", path=".github/workflows/validate.yml",
                   head_repository={"full_name": update.REPO})
        with patch.object(update, "api", return_value={"workflow_runs": [run]}) as request:
            self.assertEqual(update.validation(A), "success")
            self.assertIn("head_sha=" + A, request.call_args[0][0])
            run["status"] = "in_progress"
            self.assertEqual(update.validation(A), "pending")
            run["status"] = "completed"
            for change in (dict(head_sha=B), dict(event="pull_request"), dict(head_branch="dev"),
                           dict(path="other.yml"), dict(head_repository={"full_name": "another/repo"})):
                request.return_value = {"workflow_runs": [dict(run, **change)]}
                with self.assertRaises(ValueError):
                    update.validation(A)

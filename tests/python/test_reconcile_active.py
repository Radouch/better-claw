"""Tests for the read-only verification and single journal write in reconcile-active."""
import contextlib
import importlib.util
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("reconcile_upgrade", Path(__file__).resolve().parents[2] / "scripts/upgrade.py")
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


class ReconcileActive(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.account = SimpleNamespace(pw_dir=str(home), pw_uid=os.geteuid(), pw_name="owner")
        self.state = home / "data/deploy"
        self.rev = "a" * 40
        self.id = "u-20261223T152102Z-" + "b" * 32
        self.candidate = self.state / "releases" / self.rev
        self.guard_path = self.candidate / "scripts/guarded-release.py"
        self.guard_path.parent.mkdir(parents=True)
        self.guard_path.write_bytes(b"guard")
        (self.candidate / ".blackdog-release-tested").write_text(self.rev)
        (self.candidate / "dist").mkdir()
        (self.candidate / "dist/index.js").touch()
        self.supervisor = home / ".local/lib/blackdogbot/guarded-release.py"
        self.supervisor.parent.mkdir(parents=True)
        self.supervisor.write_bytes(b"guard")
        self.current = self.state / "current"
        self.current.symlink_to(self.candidate)
        for name in ("upgrade", "deploy", "activation"):
            (self.state / (name + ".lock")).touch()
        self.pointer = self.state / "upgrades/latest.json"
        self.journal = self.pointer.parent / self.id / "journal.json"
        self.op = {"formatVersion": 1, "id": self.id, "phase": "recovery_required",
                   "deploymentStatus": "activation_committed_unhealthy", "state": str(self.state),
                   "dataDir": str(self.state.parent), "revision": self.rev, "candidate": str(self.candidate),
                   "guarded": True, "service": {"scope": "user", "owner": "owner", "uid": os.geteuid(),
                                                "unit": "blackdogbot.service"},
                   "files": [{"path": str(self.supervisor), "afterSha256": upgrade.digest(b"guard")}]}
        upgrade.write_json(self.pointer, {"operation": str(self.journal)})
        upgrade.write_json(self.journal, self.op)
        self.guard = Mock()
        self.guard.activation_lock.side_effect = lambda _: contextlib.nullcontext()
        self.guard.read_activation.return_value = {"candidatePath": str(self.candidate),
            "revision": self.rev, "nonce": "nonce", "status": "committed"}
        self.identity = ("active", 120, "c" * 32)
        self.guard.service_identity.return_value = self.identity
        self.guard.activation_released.return_value = True
        self.guard.activation_ready.return_value = {"pid": 121}
        self.guard.runtime_process_pid.return_value = 121
        self.guard.health.return_value = True
        stack.enter_context(patch.object(upgrade, "load_guard", return_value=self.guard))
        stack.enter_context(patch.object(upgrade, "git_revision", return_value=self.rev))
        stack.enter_context(patch.object(upgrade, "run", return_value=SimpleNamespace(stdout="")))
        resolve = Path.resolve
        stack.enter_context(patch.object(Path, "resolve", autospec=True, side_effect=lambda p, **kw:
            self.candidate if p == Path("/proc/121/cwd") else resolve(p, **kw)))
        self.write = stack.enter_context(patch.object(upgrade, "write_json", wraps=upgrade.write_json))

    def apply(self):
        return upgrade.reconcile_active(self.state, self.id, self.rev, self.account, 22)

    def rejected(self):
        before = self.journal.read_bytes()
        with self.assertRaises(upgrade.UpgradeError):
            self.apply()
        self.write.assert_not_called()
        self.assertEqual(self.journal.read_bytes(), before)
        self.guard.activate.assert_not_called()
        self.guard.stop_and_verify.assert_not_called()

    def test_only_selected_journal_and_normal_plan_accepts_terminal_state(self):
        pointer = self.pointer.read_bytes()
        updated = self.apply()
        self.write.assert_called_once_with(self.journal, updated)
        self.assertEqual(self.pointer.read_bytes(), pointer)
        self.assertEqual(upgrade.load_operation(self.state)["phase"], "healthy")
        self.assertEqual(updated["reconciledActive"]["previousPhase"], "recovery_required")
        self.assertEqual(updated["files"], self.op["files"])
        self.assertIn(updated["phase"], upgrade.TERMINAL)
        self.guard.activate.assert_not_called()

    def test_failed_probe_does_not_stop_or_write(self):
        self.guard.health.return_value = False
        self.rejected()

    def test_changed_invocation_does_not_write(self):
        self.guard.service_identity.side_effect = [self.identity, ("active", 500, "d" * 32)]
        self.rejected()

    def test_not_released(self):
        self.guard.activation_released.return_value = False
        self.rejected()

    def test_pointer_changed_during_probe(self):
        def changed(*args, **kwargs):
            self.pointer.write_text('{"operation": "/another/journal.json"}')
            return True
        self.guard.health.side_effect = changed
        self.rejected()

    def test_current_changed_during_probe(self):
        def changed(*args, **kwargs):
            self.current.unlink()
            self.current.symlink_to(self.state)
            return True
        self.guard.health.side_effect = changed
        self.rejected()

    def test_modified_supervisor_is_rejected(self):
        self.supervisor.write_bytes(b"changed")
        self.rejected()

    def test_missing_original_marker(self):
        (self.candidate / ".blackdog-release-tested").write_text("different")
        self.rejected()


if __name__ == "__main__":
    unittest.main()


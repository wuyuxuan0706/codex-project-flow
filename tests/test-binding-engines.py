#!/usr/bin/env python3
"""Exercise real engine entrypoints; Git Bash on Windows is not Linux evidence."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid


REPO = Path(__file__).resolve().parents[1]


def runtimes():
    powershell = shutil.which("pwsh")
    if os.name == "nt":
        bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        posix = str(bash) if bash.is_file() else None
    else:
        posix = shutil.which("sh")
    return {"powershell": powershell, "posix": posix}


@contextlib.contextmanager
def transaction_lock(path):
    with path.open("w+b", buffering=0) as handle:
        handle.write(b"\0")
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class EngineBindingGuards(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cpf-binding-entrypoints-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()

    def engine(self, kind, command, root, **options):
        runtime = runtimes()[kind]
        if runtime is None:
            self.skipTest(f"{kind} runtime unavailable on {sys.platform}")
        if kind == "powershell":
            args = [runtime, "-NoProfile", "-NonInteractive", "-File", str(REPO / "scripts/project-flow.ps1"), command, "-Target", str(root)]
            names = {"project_id": "ProjectId", "owner_id": "OwnerId", "phase": "Phase"}
            for key, value in options.items():
                args += ["-" + names[key], value]
        else:
            args = [runtime, str(REPO / "scripts/project-flow.sh"), command, "--target", str(root)]
            for key, value in options.items():
                args += ["--" + key.replace("_", "-"), value]
        env = dict(os.environ, PYTHON=sys.executable.replace("\\", "/"), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=45)

    def fixture(self, kind):
        root = self.base / kind
        control = root / ".project-flow"
        control.mkdir(parents=True)
        self.project_id = "binding-project"
        self.hub_id = str(uuid.uuid4())
        (control / "hub.json").write_text(json.dumps({
            "schemaVersion": 1, "projectId": self.project_id, "projectPath": str(root),
            "threadId": self.hub_id, "hubTitle": "Binding fixture", "updatedAt": "2026-11-05T00:00:00Z",
        }), encoding="utf-8")
        normal = self.engine(kind, "hub-read", root, project_id=self.project_id)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertEqual(json.loads(normal.stdout)["threadId"], self.hub_id)
        return root, control

    def raw_posix(self, arguments, cwd):
        runtime = runtimes()["posix"]
        if runtime is None:
            self.skipTest(f"POSIX runtime unavailable on {sys.platform}")
        env = dict(os.environ, PYTHON=sys.executable.replace("\\", "/"), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([runtime, str(REPO / "scripts/project-flow.sh"), *arguments], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=45)

    def test_posix_default_cwd_identity_options(self):
        root, control = self.fixture("posix")
        normal = self.raw_posix(["hub-read", "--project-id", self.project_id], root)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertEqual(json.loads(normal.stdout)["threadId"], self.hub_id)
        (control / "project-binding.journal.json").write_bytes(b"not-json")
        before = self.snapshot(root)
        blocked = self.raw_posix(["hub-read", "--project-id", self.project_id], root)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("binding migration is pending", blocked.stderr)
        self.assertEqual(self.snapshot(root), before)

    def test_posix_install_target_option_order(self):
        root = self.base / "install-default"
        root.mkdir()
        variants = [
            ["install", "--project-name", "Named Fixture", "--dry-run"],
            ["install", "--project-name", "Named Fixture", "--dry-run", str(root)],
            ["install", str(root), "--project-name", "Named Fixture", "--dry-run"],
            ["install", "--project-name", "Named Fixture", "--target=" + str(root), "--dry-run"],
        ]
        for arguments in variants:
            with self.subTest(arguments=arguments):
                result = self.raw_posix(arguments, root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((root / ".project-flow").exists())

    @staticmethod
    def snapshot(root):
        return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    def check_uninitialized_reads(self, kind):
        root = self.base / kind
        root.mkdir()
        probe = self.engine(kind, "probe", root)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertFalse((root / ".project-flow").exists())
        inspect = self.engine(kind, "bootstrap-lock-inspect", root, project_id="binding-project")
        self.assertNotEqual(inspect.returncode, 0)
        self.assertFalse((root / ".project-flow").exists())

    def check_pending_marker(self, kind):
        root, control = self.fixture(kind)
        marker = control / "project-binding.journal.json"
        for form in ("malformed", "directory"):
            with self.subTest(marker=form):
                if form == "malformed":
                    marker.write_bytes(b"not-json")
                else:
                    marker.mkdir()
                before = self.snapshot(root)
                for command in ("probe", "hub-read", "bootstrap-lock-inspect", "bootstrap-lock-acquire"):
                    kwargs = {} if command == "probe" else {"project_id": self.project_id}
                    if command == "bootstrap-lock-acquire":
                        kwargs.update(owner_id="binding-owner", phase="claim")
                    result = self.engine(kind, command, root, **kwargs)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("binding migration is pending", result.stderr)
                    self.assertEqual(self.snapshot(root), before)
                marker.unlink() if form == "malformed" else marker.rmdir()

    def check_transaction_exclusion(self, kind):
        root, control = self.fixture(kind)
        with transaction_lock(control / "transaction.lock"):
            for command in ("hub-read", "bootstrap-lock-inspect", "bootstrap-lock-acquire"):
                kwargs = {"project_id": self.project_id}
                if command == "bootstrap-lock-acquire":
                    kwargs.update(owner_id="binding-owner", phase="claim")
                result = self.engine(kind, command, root, **kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, "transaction lock|Writer lock")
                self.assertFalse((control / "bootstrap.lock").exists())
        restored = self.engine(kind, "hub-read", root, project_id=self.project_id)
        self.assertEqual(restored.returncode, 0, restored.stderr)

    def check_readonly_lock_lifecycle(self, kind):
        root, control = self.fixture(kind)
        lock = control / "transaction.lock"
        self.assertFalse(lock.exists(), "successful hub-read retained its temporary coordination lock")
        for command in ("probe", "validate", "plan", "upgrade"):
            with self.subTest(command=command):
                result = self.engine(kind, command, root)
                if command == "probe":
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0, "incomplete fixture unexpectedly validated")
                self.assertFalse(lock.exists(), "read-only success/failure retained its temporary lock")
        lock.write_bytes(b"\0existing-owner-file")
        before = lock.read_bytes()
        result = self.engine(kind, "hub-read", root, project_id=self.project_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lock.read_bytes(), before, "reader deleted or changed an existing lock file")

    def posix_lock_implementation(self):
        if os.name == "nt":
            self.skipTest("real detached-inode flock races require POSIX; Windows uses exclusive native DeleteOnClose handles")
        source = (REPO / "scripts/project-flow.sh").read_text(encoding="utf-8")
        body = source.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        definitions = body.split('try:\n    reject_control(COMMAND, "Command")', 1)[0]
        namespace = {"__name__": "binding_engine_lock_test"}
        with mock.patch.object(sys, "argv", ["project-flow.sh", str(REPO), "probe"]):
            exec(compile(definitions, str(REPO / "scripts/project-flow.sh"), "exec"), namespace)
        root = self.base / "inode-race"
        root.mkdir()
        target = namespace["Target"](str(root))
        (root / ".project-flow").mkdir()
        return namespace, target, root / ".project-flow/transaction.lock"

    def test_posix_late_detached_inode_writer_rejected(self):
        namespace, target, lock = self.posix_lock_implementation()
        lock.write_bytes(b"\0")
        old = lock.open("r+b", buffering=0)
        lock.unlink()
        lock.write_bytes(b"new-owner")
        namespace["_open_transaction_handle"] = lambda *_: (old, False)
        with self.assertRaises(namespace["FlowFailure"]):
            namespace["acquire_writer_lock"](target)
        namespace["release_writer_locks"]()
        self.assertEqual(lock.read_bytes(), b"new-owner")

    def test_posix_reader_losing_lock_race_keeps_active_inode(self):
        namespace, target, lock = self.posix_lock_implementation()
        import fcntl

        real_flock = fcntl.flock
        competitor = None

        def competitor_wins(descriptor, operation):
            nonlocal competitor
            competitor = lock.open("r+b", buffering=0)
            real_flock(competitor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real_flock(descriptor, operation)

        try:
            with mock.patch.object(fcntl, "flock", side_effect=competitor_wins):
                with self.assertRaises(namespace["FlowFailure"]):
                    namespace["acquire_writer_lock"](target, temporary_if_missing=True)
            namespace["release_writer_locks"]()
            self.assertTrue(lock.exists(), "losing reader unlinked a competitor's active lock")
            with lock.open("r+b", buffering=0) as third:
                with self.assertRaises(OSError):
                    real_flock(third.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            if competitor is not None:
                competitor.close()

    def test_posix_temporary_cleanup_keeps_replacement_file(self):
        namespace, target, lock = self.posix_lock_implementation()
        namespace["acquire_writer_lock"](target, temporary_if_missing=True)
        lock.unlink()
        lock.write_bytes(b"third-party")
        with self.assertRaises(namespace["FlowFailure"]):
            namespace["release_writer_locks"]()
        self.assertEqual(lock.read_bytes(), b"third-party")


for _kind in runtimes():
    for _check in ("uninitialized_reads", "pending_marker", "transaction_exclusion", "readonly_lock_lifecycle"):
        def _test(self, kind=_kind, check=_check):
            getattr(self, "check_" + check)(kind)

        setattr(EngineBindingGuards, f"test_{_kind}_{_check}", _test)


if __name__ == "__main__":
    print(f"Engine guard platform: {sys.platform}; Windows POSIX runs use Git Bash only.", flush=True)
    unittest.main(verbosity=2)

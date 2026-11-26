"""Exercise actual binding persistence/locks in isolated projects, not desktop APIs."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".agents/skills/project-workflow-manager/scripts/project-memory.py"
spec = importlib.util.spec_from_file_location("binding_memory", HELPER)
memory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(memory)


def uid():
    return str(uuid.uuid4())


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(value, ensure_ascii=False) + "\n").encode())


class Fixture:
    def __init__(self, directory, generations=1):
        self.root = Path(directory).resolve() / "project"
        self.root.mkdir()
        workflow = self.root / ".agents/workflow.json"
        workflow.parent.mkdir()
        workflow.write_bytes((ROOT / ".agents/workflow.json").read_bytes())
        (self.root / "docs").mkdir()
        (self.root / "docs/PROJECT_PLAN.md").write_text("# Plan\n", encoding="utf-8")
        (self.root / "docs/PROJECT_STATE.md").write_text("# 项目状态\n", encoding="utf-8")
        self.old, self.new, self.hub, self.token = uid(), uid(), uid(), uid()
        self.thread = uid()
        (self.root / ".project-flow").mkdir()
        self.project = memory.Project(str(self.root))
        write_json(self.root / ".project-flow/hub.json", {
            "schemaVersion": 1, "projectId": self.old, "projectPath": str(self.root),
            "threadId": self.hub, "hubTitle": "test hub", "updatedAt": "2026-11-05T00:00:00Z",
        })
        planning = {
            "schemaVersion": 1, "projectId": self.old, "projectPath": str(self.root),
            "hubThreadId": self.hub, "creationToken": self.token, "state": "bound",
            "threadId": self.thread, "clientThreadId": None, "reboundFromHubThreadId": None,
            "generation": 1, "continuations": [], "createdAt": "2026-11-05T00:00:00Z", "updatedAt": "2026-11-05T00:00:00Z",
        }
        for generation in range(2, generations + 1):
            successor = uid()
            planning["continuations"].append({
                "generation": generation, "predecessorThreadId": planning["threadId"], "hubThreadId": self.hub,
                "rotationRequest": f"[codex-project-flow:execution:v3] projectId={self.old}; hubThreadId={self.hub}; requestId={self.token}; predecessorThreadId={planning['threadId']}; generation={generation}",
                "rotationToken": uid(), "intent": "real", "threadId": successor, "clientThreadId": None,
                "createdAt": "2026-11-05T00:00:00Z",
            })
            planning.update(generation=generation, threadId=successor)
        write_json(self.root / ".project-flow/planning.json", planning)
        self.planning = planning
        self.input = self.new_input()

    def new_input(self, old=None, new=None):
        old, new = old or self.old, new or self.new
        return {
            "schemaVersion": 1, "migrationId": uid(), "ownerId": uid(), "projectPath": str(self.root),
            "oldProjectId": old, "newProjectId": new, "hubThreadId": self.hub,
            "requestId": uid(), "executorThreadId": uid(), "expected": memory._binding_snapshot(self.project)[1],
            "evidence": {"authority": "caller-supplied-not-authenticated",
                "nativeProjects": [{"projectId": new, "projectPath": str(self.root), "hostId": "local"}],
                "nativeRefs": ["native:list-projects:turn1"], "authorizationRefs": ["native:user-approved:turn2"],
                "barrierRefs": ["native:provisional-barrier:turn3"], "emptySnapshotRefs": ["native:all-archives-exhausted:turn4"],
                "confirmedOldHubInactive": True, "confirmedOldChatsPaused": True, "confirmedEmptySnapshot": True},
        }

    def apply(self):
        memory._binding_validate_input(self.project, self.input)
        return memory._binding_apply(self.project, self.input)

    def resume(self):
        return memory._binding_resume(self.project, self.input["migrationId"], self.input["ownerId"])

    def raw(self, key):
        return (self.root / memory.BINDING_FILES[key]).read_bytes()

    def value(self, key):
        return json.loads(self.raw(key))


class BindingTests(unittest.TestCase):
    def fixture(self, generations=1):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Fixture(temp.name, generations)

    def assert_committed(self, fixture):
        self.assertEqual(fixture.value("hub")["projectId"], fixture.new)
        self.assertEqual(fixture.value("planning")["projectId"], fixture.new)
        self.assertEqual(fixture.value("hub")["threadId"], fixture.hub)
        self.assertFalse((fixture.root / memory.BINDING_JOURNAL).exists())
        self.assertFalse((fixture.root / ".project-flow/bootstrap.lock").exists())
        self.assertTrue(memory.read_memory(fixture.project)["planning"])

    def test_normal_read_plan_apply_idempotent_and_no_business_changes(self):
        fixture = self.fixture()
        state = (fixture.root / "docs/PROJECT_STATE.md").read_bytes()
        plan = memory._binding_plan(fixture.project, fixture.input)
        self.assertEqual(len(plan["files"]), 2)
        self.assertFalse(memory._binding_read(fixture.project)["pending"])
        self.assertTrue(fixture.apply()["committed"])
        self.assert_committed(fixture)
        self.assertTrue(fixture.apply()["alreadyCommitted"])
        self.assertTrue(fixture.resume()["alreadyCommitted"])
        self.assertEqual(state, (fixture.root / "docs/PROJECT_STATE.md").read_bytes())
        changed = copy.deepcopy(fixture.input)
        changed["requestId"] = uid()
        with self.assertRaisesRegex(memory.MemoryError, "different original inputs"):
            memory._binding_apply(fixture.project, changed)

    def test_cli_roundtrip(self):
        fixture = self.fixture()
        input_file = fixture.root.parent / "input.json"
        write_json(input_file, fixture.input)
        for command, extras in (("project-binding-read", []), ("project-binding-plan", ["--input-file", str(input_file)]), ("project-binding-apply", ["--input-file", str(input_file)]), ("project-binding-resume", ["--migration-id", fixture.input["migrationId"], "--owner-id", fixture.input["ownerId"]])):
            result = subprocess.run([sys.executable, "-X", "utf8", str(HELPER), command, "--project", str(fixture.root), *extras], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsInstance(json.loads(result.stdout), dict)

    def test_multiple_generations_raw_keys_and_repeated_migration(self):
        fixture = self.fixture(4)
        original = fixture.planning["continuations"]
        fixture.apply()
        self.assertEqual(original, fixture.value("planning")["continuations"])
        memory._validate_planning(fixture.project, fixture.value("planning"))
        first_id = fixture.new
        fixture.new = uid()
        fixture.input = fixture.new_input(first_id, fixture.new)
        fixture.apply()
        self.assert_committed(fixture)
        self.assertEqual(original, fixture.value("planning")["continuations"])
        forged = fixture.value("planning")
        forged["continuations"][0]["rotationRequest"] = forged["continuations"][0]["rotationRequest"].replace(fixture.old, uid())
        with self.assertRaisesRegex(memory.MemoryError, "rotationRequest"):
            memory._validate_planning(fixture.project, forged)
        forged = fixture.value("planning")
        forged["threadId"] = uid()
        forged["continuations"][-1]["threadId"] = forged["threadId"]
        with self.assertRaisesRegex(memory.MemoryError, "rotationRequest"):
            memory._validate_planning(fixture.project, forged)

    def test_committed_history_corruption_blocks_ordinary_helpers(self):
        fixture = self.fixture()
        fixture.apply()
        history = fixture.root / memory._binding_history_path(fixture.input["migrationId"])
        history.write_bytes(b"corrupted")
        with self.assertRaisesRegex(memory.MemoryError, "history is missing or changed"):
            memory.read_memory(fixture.project)

    def test_planning_can_continue_after_migration_without_rewriting_old_keys(self):
        fixture = self.fixture(3)
        fixture.apply()
        original = copy.deepcopy(fixture.value("planning")["continuations"])
        predecessor = fixture.value("planning")["threadId"]
        successor = uid()
        key = f"[codex-project-flow:execution:v3] projectId={fixture.new}; hubThreadId={fixture.hub}; requestId={fixture.token}; predecessorThreadId={predecessor}; generation=4"
        result = memory.planning_continue(fixture.project, fixture.token, predecessor, 3, uid(), key, thread_id=successor, client_thread_id=None)
        self.assertEqual(result["threadId"], successor)
        self.assertEqual(fixture.value("planning")["continuations"][:2], original)
        memory.read_memory(fixture.project)

    def test_queued_planning_identity_can_resolve_after_migration(self):
        fixture = self.fixture(2)
        planning = fixture.value("planning")
        client_id = uid()
        planning.update(state="queued", threadId=None, clientThreadId=client_id)
        planning["continuations"][-1].update(intent="queued", threadId=None, clientThreadId=client_id)
        write_json(fixture.root / ".project-flow/planning.json", planning)
        fixture.input = fixture.new_input()
        fixture.apply()
        successor = uid()
        memory.planning_resolve(fixture.project, fixture.token, client_id, successor)
        current = fixture.value("planning")
        self.assertEqual(current["threadId"], successor)
        self.assertEqual(current["clientThreadId"], client_id)
        self.assertEqual(current["continuations"][-1]["rotationRequest"], planning["continuations"][-1]["rotationRequest"])
        memory.read_memory(fixture.project)

    def test_resume_registry_scope_approval_and_evidence_preserved(self):
        fixture = self.fixture()
        for relative in memory.RESUME_RULE_PATHS:
            target = fixture.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / relative).read_bytes())
        write_json(fixture.root / ".project-flow/manifest.json", {"schema_version": 1, "workflow_version": "0.17.0"})
        stored = {"schemaVersion": 1, "projectId": fixture.old, "projectPath": str(fixture.root), "upgradeRequestId": uid(), "records": [{"threadId": uid(), "role": "execution", "requestId": uid(), "generation": 1, "scopeRef": "native:original-scope", "checkpointRef": "native:checkpoint", "approvalRefs": ["native:real-human-approval"], "state": "paused_archived"}]}
        input_file = fixture.root.parent / "resume.json"
        write_json(input_file, stored)
        memory.resume_register(fixture.project, str(input_file), "missing")
        before = fixture.value("resume")
        fixture.input = fixture.new_input()
        fixture.apply()
        after = fixture.value("resume")
        self.assertEqual(after["records"], before["records"])
        self.assertEqual(after["projectId"], fixture.new)
        self.assertEqual(memory.resume_read(fixture.project)["registry"], after)

    def test_old_complete_intent_original_bytes_retained(self):
        fixture = self.fixture()
        intent = {"projectId": fixture.old, "requestId": uid(), "claimId": uid(), "upgradeThreadId": uid(), "oldHubThreadId": uid(), "oldRegistryToken": "sha256:" + "1" * 64, "targetVersion": "0.14.0", "schemaVersion": 1, "projectPath": str(fixture.root), "ownerId": uid(), "creationToken": uid(), "state": "complete", "threadId": fixture.hub, "clientThreadId": None, "planningIdentity": None, "createdAt": "2026-11-05T00:00:00Z", "updatedAt": "2026-11-05T00:00:00Z"}
        path = fixture.root / ".project-flow/upgrade-hub.json"
        path.write_bytes(json.dumps(intent, indent=2).replace("\n", "\r\n").encode())
        original = path.read_bytes()
        fixture.input = fixture.new_input()
        fixture.apply()
        archive = fixture.root / f".project-flow/project-binding-history/{fixture.input['migrationId']}.upgrade-hub.json"
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)

    def test_unfinished_refresh_blocks(self):
        fixture = self.fixture()
        write_json(fixture.root / ".project-flow/upgrade-hub.json", {"state": "creating", "projectId": fixture.old, "projectPath": str(fixture.root)})
        fixture.input = fixture.new_input()
        with self.assertRaises(memory.MemoryError):
            fixture.apply()
        self.assertFalse((fixture.root / memory.BINDING_JOURNAL).exists())

    def test_completed_old_intent_migration_then_one_new_refresh_creation(self):
        fixture = self.fixture(3)
        old_intent = {
            "schemaVersion": 1, "projectId": fixture.old, "projectPath": str(fixture.root),
            "requestId": uid(), "claimId": uid(), "upgradeThreadId": uid(),
            "oldHubThreadId": uid(), "oldRegistryToken": "sha256:" + "a" * 64,
            "targetVersion": "0.14.0", "ownerId": uid(), "creationToken": uid(),
            "state": "complete", "threadId": fixture.hub, "clientThreadId": None,
            "planningIdentity": None, "createdAt": "2026-11-05T00:00:00Z", "updatedAt": "2026-11-05T00:00:00Z",
        }
        intent_path = fixture.root / memory.BINDING_FILES["upgradeHub"]
        old_raw = json.dumps(old_intent, indent=2).replace("\n", "\r\n").encode()
        intent_path.write_bytes(old_raw)
        fixture.input = fixture.new_input()
        fixture.apply()
        archive = fixture.root / f".project-flow/project-binding-history/{fixture.input['migrationId']}.upgrade-hub.json"
        history_path = fixture.root / memory._binding_history_path(fixture.input["migrationId"])
        frozen_history = history_path.read_bytes()
        hub_token = memory._sha(fixture.raw("hub"))
        arguments = (fixture.project, fixture.new, uid(), uid(), uid(), fixture.hub, hub_token, "0.17.0")
        first = memory.upgrade_hub_begin(*arguments)
        repeated = memory.upgrade_hub_begin(*arguments)
        self.assertEqual(first["action"], "create")
        self.assertEqual(repeated["action"], "recover")
        for key in ("creationToken", "ownerId", "requestId", "claimId"):
            self.assertEqual(first[key], repeated[key])
        self.assertEqual(first["oldRegistryToken"], hub_token)
        self.assertEqual(first["projectId"], fixture.new)
        self.assertEqual(first["planningIdentity"]["creationToken"], fixture.token)
        self.assertEqual(first["planningIdentity"]["projectId"], fixture.new)
        self.assertEqual(first["planningIdentity"]["threadId"], fixture.value("planning")["threadId"])
        self.assertIsNone(first["threadId"])
        self.assertEqual(archive.read_bytes(), old_raw)
        self.assertEqual(history_path.read_bytes(), frozen_history)
        registry, records = memory._binding_registry(fixture.project)
        self.assertEqual(registry["projectId"], fixture.new)
        self.assertEqual(len(records), 1)
        self.assertEqual(memory._binding_unblob(next(item["before"] for item in records[0]["files"] if item["path"] == memory.BINDING_FILES["upgradeHub"])), old_raw)

    def test_invalid_input_and_native_ambiguity_zero_registry_writes(self):
        fixture = self.fixture()
        original = fixture.raw("hub")
        changes = [
            {"newProjectId": fixture.old}, {"projectPath": str(fixture.root.parent)},
            {"executorThreadId": fixture.hub}, {"oldProjectId": "unsafe\nidentity"},
            {"migrationId": "not-uuid"}, {"expected": {}},
        ]
        for change in changes:
            supplied = dict(fixture.input, **change)
            with self.subTest(change=change), self.assertRaises(memory.MemoryError):
                memory._binding_validate_input(fixture.project, supplied)
        for mutation in ("old-exists", "duplicate-path", "remote", "no-authority", "no-empty", "no-approval"):
            supplied = copy.deepcopy(fixture.input)
            evidence = supplied["evidence"]
            if mutation == "old-exists":
                evidence["nativeProjects"].append({"projectId": fixture.old, "projectPath": str(fixture.root.parent), "hostId": "local"})
            elif mutation == "duplicate-path":
                evidence["nativeProjects"].append({"projectId": uid(), "projectPath": str(fixture.root), "hostId": "local"})
            elif mutation == "remote":
                evidence["nativeProjects"][0]["hostId"] = "remote"
            elif mutation == "no-authority":
                evidence["authority"] = "authenticated"
            elif mutation == "no-empty":
                evidence["confirmedEmptySnapshot"] = False
            else:
                evidence["authorizationRefs"] = []
            with self.subTest(mutation=mutation), self.assertRaises(memory.MemoryError):
                memory._binding_validate_input(fixture.project, supplied)
        self.assertEqual(original, fixture.raw("hub"))

    def test_cas_and_preexisting_bootstrap_do_not_publish_marker(self):
        fixture = self.fixture()
        original = fixture.raw("hub")
        fixture.input["expected"]["hub"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(memory.MemoryError, "CAS"):
            fixture.apply()
        fixture.input = fixture.new_input()
        lease = fixture.root / ".project-flow/bootstrap.lock"
        lease.write_bytes(b'{"foreign":"owner"}')
        before = lease.read_bytes()
        with self.assertRaisesRegex(memory.MemoryError, "Existing bootstrap lock"):
            fixture.apply()
        self.assertEqual(lease.read_bytes(), before)
        self.assertEqual(original, fixture.raw("hub"))
        self.assertFalse((fixture.root / memory.BINDING_JOURNAL).exists())

    def test_every_registry_replace_interrupt_and_resume(self):
        for target in ("hub", "planning", "binding"):
            fixture = self.fixture(3)
            original_write = memory._atomic_write
            def interrupted(path, raw, root):
                original_write(path, raw, root)
                if path == fixture.root / memory.BINDING_FILES[target]:
                    raise RuntimeError("simulated crash")
            with self.subTest(target=target):
                with patch.object(memory, "_atomic_write", interrupted), self.assertRaisesRegex(RuntimeError, "simulated crash"):
                    fixture.apply()
                self.assertTrue(memory._binding_read(fixture.project)["pending"])
                self.assertTrue((fixture.root / ".project-flow/bootstrap.lock").exists())
                for ordinary in (memory.read_memory, memory.recover, memory.resume_read):
                    with self.assertRaisesRegex(memory.MemoryError, "binding migration is pending"):
                        ordinary(fixture.project)
                with self.assertRaisesRegex(memory.MemoryError, "identity/owner"):
                    memory._binding_resume(fixture.project, fixture.input["migrationId"], uid())
                fixture.resume()
                self.assert_committed(fixture)

    def test_publication_interrupts_and_marker_removal_interrupt(self):
        for stage in ("journal", "history", "clear"):
            fixture = self.fixture()
            original = memory._binding_immutable
            def interrupted(project, relative, raw):
                original(project, relative, raw)
                if (stage == "journal" and relative == memory.BINDING_JOURNAL) or (stage == "history" and relative.endswith(f"{fixture.input['migrationId']}.json")):
                    raise RuntimeError("simulated crash")
            with self.subTest(stage=stage):
                if stage == "clear":
                    with patch.object(memory, "_binding_clear_marker", side_effect=RuntimeError("simulated crash")), self.assertRaises(RuntimeError):
                        fixture.apply()
                else:
                    with patch.object(memory, "_binding_immutable", interrupted), self.assertRaises(RuntimeError):
                        fixture.apply()
                fixture.resume()
                self.assert_committed(fixture)

    def test_third_party_modification_blocks_recovery(self):
        fixture = self.fixture()
        with patch.object(memory, "_binding_finish", side_effect=RuntimeError("crash")), self.assertRaises(RuntimeError):
            fixture.apply()
        path = fixture.root / ".project-flow/planning.json"
        path.write_bytes(b"third-party contents")
        with self.assertRaisesRegex(memory.MemoryError, "Third-party"):
            fixture.resume()
        self.assertEqual(path.read_bytes(), b"third-party contents")
        self.assertTrue((fixture.root / memory.BINDING_JOURNAL).exists())

    def test_foreign_bootstrap_race_keeps_journal_and_never_deletes_foreign_lock(self):
        fixture = self.fixture()
        publish = memory._binding_immutable
        lock = fixture.root / ".project-flow/bootstrap.lock"
        def competing_legacy(project, relative, raw):
            publish(project, relative, raw)
            if relative == memory.BINDING_JOURNAL:
                lock.write_bytes(b'{"foreign":"lease"}')
        with patch.object(memory, "_binding_immutable", competing_legacy), self.assertRaisesRegex(memory.MemoryError, "another operation"):
            fixture.apply()
        self.assertTrue(memory._binding_read(fixture.project)["pending"])
        with self.assertRaisesRegex(memory.MemoryError, "another operation"):
            fixture.resume()
        self.assertEqual(lock.read_bytes(), b'{"foreign":"lease"}')

    def test_unprovable_empty_or_partial_bootstrap_crash_fails_closed(self):
        for unknown in (b"", b'{"ownerId":'):
            fixture = self.fixture()
            with patch.object(memory, "_binding_finish", side_effect=RuntimeError("crash")), self.assertRaises(RuntimeError):
                fixture.apply()
            lock = fixture.root / ".project-flow/bootstrap.lock"
            lock.write_bytes(unknown)
            with self.assertRaises(memory.MemoryError):
                fixture.resume()
            self.assertEqual(lock.read_bytes(), unknown)
            self.assertTrue((fixture.root / memory.BINDING_JOURNAL).exists())

    def test_replaced_journal_is_never_cleared(self):
        fixture = self.fixture()
        finish = memory._binding_finish
        marker = fixture.root / memory.BINDING_JOURNAL
        def change_journal(project, journal):
            result = finish(project, journal)
            marker.write_bytes(b'{"foreign":"journal"}')
            return result
        with patch.object(memory, "_binding_finish", change_journal), self.assertRaisesRegex(memory.MemoryError, "journal changed"):
            fixture.apply()
        self.assertEqual(marker.read_bytes(), b'{"foreign":"journal"}')

    def test_absent_registry_appearing_during_recovery_blocks(self):
        fixture = self.fixture()
        with patch.object(memory, "_binding_finish", side_effect=RuntimeError("crash")), self.assertRaises(RuntimeError):
            fixture.apply()
        write_json(fixture.root / memory.BINDING_FILES["resume"], {"foreign": "content"})
        with self.assertRaisesRegex(memory.MemoryError, "previously missing registry appeared"):
            fixture.resume()

    def test_dual_locks_exclude_other_process(self):
        fixture = self.fixture()
        record = memory._binding_prepare(fixture.project, fixture.input)
        with memory._locked(fixture.project):
            with memory._binding_bootstrap(fixture.project, record):
                child = subprocess.run([sys.executable, str(HELPER), "project-binding-read", "--project", str(fixture.root)], capture_output=True, text=True)
                self.assertEqual(child.returncode, 3)
                self.assertIn("Transaction lock", child.stderr)
                lock_path = str(fixture.root / ".project-flow/bootstrap.lock")
                if os.name == "nt":
                    script = "import os,sys; p=sys.argv[1]; f=os.open(p,os.O_RDWR); os.close(f)"
                else:
                    script = "import fcntl,sys; f=open(sys.argv[1],'r+b'); fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)"
                child = subprocess.run([sys.executable, "-c", script, lock_path], capture_output=True, text=True)
                self.assertNotEqual(child.returncode, 0)
        self.assertFalse((fixture.root / ".project-flow/bootstrap.lock").exists())

    def test_transaction_lock_post_acquire_identity_mismatch_is_rejected(self):
        fixture = self.fixture()
        original_lstat = Path.lstat
        for recovery in (False, True):
            fixture.project.lock_path.write_bytes(b"lock")
            calls = 0
            def changed_identity(path, *args, **kwargs):
                nonlocal calls
                info = original_lstat(path, *args, **kwargs)
                if path == fixture.project.lock_path:
                    calls += 1
                    if calls >= 2:
                        return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=info.st_ino + 1, st_file_attributes=getattr(info, "st_file_attributes", 0))
                return info
            with self.subTest(binding_recovery=recovery):
                with patch.object(Path, "lstat", changed_identity), self.assertRaisesRegex(memory.MemoryError, "detached lock inode"):
                    with memory._locked(fixture.project, binding_recovery=recovery):
                        self.fail("Detached descriptor must never enter the protected section")

    @unittest.skipIf(os.name == "nt", "POSIX permits unlinking the open lock inode; Windows denies deletion")
    def test_posix_late_acquirer_rejects_unlinked_then_recreated_lock_inode(self):
        import fcntl
        fixture = self.fixture()
        original_flock = fcntl.flock
        path = fixture.project.lock_path
        for recovery in (False, True):
            replaced = False
            def delayed_acquisition(descriptor, operation):
                nonlocal replaced
                if operation == (fcntl.LOCK_EX | fcntl.LOCK_NB) and not replaced:
                    # The helper has opened the old inode but has not acquired it.
                    path.unlink()
                    path.write_bytes(b"new inode")
                    replaced = True
                return original_flock(descriptor, operation)
            with self.subTest(binding_recovery=recovery):
                with patch.object(fcntl, "flock", delayed_acquisition), self.assertRaisesRegex(memory.MemoryError, "detached lock inode"):
                    with memory._locked(fixture.project, binding_recovery=recovery):
                        self.fail("Locking an unlinked inode cannot protect the current pathname")
                self.assertEqual(path.read_bytes(), b"new inode")

    def test_malformed_marker_closes_all_ordinary_helper_operations(self):
        fixture = self.fixture()
        (fixture.root / memory.BINDING_JOURNAL).write_bytes(b"bad-json")
        for command in ("read", "recover", "resume-read", "upgrade-hub-read"):
            result = subprocess.run([sys.executable, str(HELPER), command, "--project", str(fixture.root)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertIn("binding migration is pending", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)

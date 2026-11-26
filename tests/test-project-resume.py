"""Exercise the shipped recovery helper and hook; these are not desktop API tests."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".agents/skills/project-workflow-manager/scripts/project-memory.py"
HOOK = ROOT / "hooks/resume.py"
POLICY_FILES = (
    "AGENTS.md",
    ".agents/workflow.json",
    ".agents/WORKFLOW_PROTOCOL.md",
    ".agents/skills/project-workflow-manager/SKILL.md",
    ".agents/skills/project-workflow-manager/scripts/project-memory.py",
)


def json_file(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))


def tree_bytes(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }


class ResumeFixture:
    def __init__(self, base):
        self.root = (base / "project").resolve()
        self.root.mkdir()
        for relative in POLICY_FILES:
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes((ROOT / relative).read_bytes())
        self.project_id = str(uuid.uuid4())
        self.request_id = str(uuid.uuid4())
        self.version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        json_file(self.root / ".project-flow/manifest.json", {
            "schema_version": 1, "workflow_version": self.version,
            "project_name": "Resume fixture", "files": [],
            "installed_at_utc": "2026-11-03T00:00:00Z", "last_transaction": None,
        })
        json_file(self.root / ".project-flow/hub.json", {
            "schemaVersion": 1, "projectId": self.project_id,
            "projectPath": str(self.root), "threadId": str(uuid.uuid4()),
            "hubTitle": "Resume fixture hub", "updatedAt": "2026-11-03T00:00:00Z",
        })
        (self.root / "docs").mkdir()
        (self.root / "docs/PROJECT_PLAN.md").write_bytes(b"# Plan\n")
        (self.root / "docs/PROJECT_STATE.md").write_bytes(b"# State\n")
        self.input_index = 0

    def command(self, *args):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(HELPER), *args,
             "--project", str(self.root)],
            capture_output=True, encoding="utf-8", check=False,
        )

    def read(self):
        result = self.command("resume-read")
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def record(self, role="execution", **changes):
        value = {
            "threadId": str(uuid.uuid4()), "role": role,
            "requestId": str(uuid.uuid4()), "generation": 1,
            "scopeRef": "docs/PROJECT_STATE.md#request-boundary",
            "checkpointRef": "docs/PROJECT_STATE.md#checkpoint",
            "approvalRefs": ["docs/CODE_STRUCTURE.md#R1", "native:user-approval-turn"],
            "state": "paused_archived",
        }
        value.update(changes)
        return value

    def input_file(self, value):
        self.input_index += 1
        destination = self.root.parent / ("input-" + str(self.input_index) + ".json")
        json_file(destination, value)
        return destination

    def register(self, records, expected=None, **changes):
        value = {
            "schemaVersion": 1, "projectId": self.project_id,
            "projectPath": str(self.root), "upgradeRequestId": self.request_id,
            "records": records,
        }
        value.update(changes)
        path = self.input_file(value)
        return self.command("resume-register", "--records-file", str(path),
                            "--expected-resume", expected or self.read()["sha256"])

    def evidence(self, approval_state="valid", **changes):
        current = self.read()
        result = {
            "targetVersion": current["targetVersion"],
            "rulesFingerprint": current["rulesFingerprint"],
            "checks": {key: True for key in ("identity", "workspace", "barrier", "capacity", "approval")},
            "approvalState": approval_state,
            "evidenceRefs": ["native:exact-thread-and-project", "workspace:current-checkpoint"],
        }
        result.update(changes)
        return result

    def verify(self, record, evidence, expected=None):
        path = self.input_file(evidence)
        return self.command("resume-verify", "--thread-id", record["threadId"],
                            "--evidence-file", str(path), "--expected-resume",
                            expected or self.read()["sha256"])

    def hook(self, event="UserPromptSubmit", cwd=None, **changes):
        value = {
            "hook_event_name": event, "session_id": str(uuid.uuid4()),
            "cwd": str(cwd or self.root), "source": "resume", "prompt": "continue",
        }
        value.update(changes)
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(HOOK)],
            input=json.dumps(value), capture_output=True, encoding="utf-8", check=False,
        )


class ProjectResumeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cpf-resume-tests-")
        self.fixture = ResumeFixture(Path(self.temporary.name))

    def tearDown(self):
        self.temporary.cleanup()

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_read_before_register_has_manifest_version_and_rules_fingerprint(self):
        result = self.fixture.read()
        self.assertIsNone(result["registry"])
        self.assertEqual(result["sha256"], "missing")
        self.assertEqual(result["targetVersion"], self.fixture.version)
        self.assertRegex(result["rulesFingerprint"], r"^sha256:[0-9a-f]{64}$")

    def test_registration_preserves_exact_identity_scope_and_approval_references(self):
        records = [self.fixture.record("planning"), self.fixture.record()]
        self.assert_success(self.fixture.register(records))
        current = self.fixture.read()
        serialized = json.dumps(current["registry"])
        for record in records:
            for field in ("threadId", "requestId", "scopeRef", "checkpointRef"):
                self.assertIn(record[field], serialized)
            for reference in record["approvalRefs"]:
                self.assertIn(reference, serialized)
        self.assertEqual(current["targetVersion"], self.fixture.version)
        self.assertNotEqual(current["sha256"], "missing")

    def test_registration_is_idempotent_and_stale_cas_cannot_overwrite(self):
        records = [self.fixture.record()]
        self.assert_success(self.fixture.register(records, expected="missing"))
        original = self.fixture.read()
        self.assert_success(self.fixture.register(records))
        self.assertEqual(self.fixture.read()["sha256"], original["sha256"])
        rejected = self.fixture.register([self.fixture.record()], expected="missing")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(self.fixture.read()["sha256"], original["sha256"])

    def test_registration_merges_unrelated_paused_tasks_without_rewriting_original_scope(self):
        first = self.fixture.record()
        second = self.fixture.record()
        self.assert_success(self.fixture.register([first]))
        self.assert_success(self.fixture.register([second]))
        before = self.fixture.read()
        serialized = json.dumps(before["registry"])
        self.assertIn(first["threadId"], serialized)
        self.assertIn(second["threadId"], serialized)
        changed = dict(first, scopeRef="docs/OTHER.md#expanded")
        self.assertNotEqual(self.fixture.register([changed]).returncode, 0)
        self.assertEqual(self.fixture.read()["sha256"], before["sha256"])

    def test_duplicate_foreign_completed_and_malformed_records_fail_without_registry_mutation(self):
        record = self.fixture.record()
        cases = [
            ([record, dict(record)], {}),
            ([record, dict(record, threadId=str(uuid.uuid4()))], {}),
            ([record], {"projectId": str(uuid.uuid4())}),
            ([record], {"projectPath": str(self.fixture.root.parent)}),
            ([dict(record, state="accepted_archived")], {}),
            ([dict(record, threadId="not-a-thread-id")], {}),
            ([dict(record, generation=0)], {}),
            ([dict(record, role="hub")], {}),
        ]
        before = self.fixture.read()["sha256"]
        for records, changes in cases:
            with self.subTest(records=records, changes=changes):
                self.assertNotEqual(self.fixture.register(records, **changes).returncode, 0)
                self.assertEqual(self.fixture.read()["sha256"], before)

    def test_concurrent_registrations_using_same_cas_have_one_winner(self):
        payloads = []
        for unused in range(2):
            payloads.append(self.fixture.input_file({
                "schemaVersion": 1, "projectId": self.fixture.project_id,
                "projectPath": str(self.fixture.root), "upgradeRequestId": self.fixture.request_id,
                "records": [self.fixture.record()],
            }))
        def write(path):
            return self.fixture.command("resume-register", "--records-file", str(path),
                                        "--expected-resume", "missing")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(write, payloads))
        self.assertEqual(sum(result.returncode == 0 for result in results), 1)
        self.assertNotEqual(self.fixture.read()["sha256"], "missing")

    def test_verification_requires_all_checks_current_fingerprint_and_evidence(self):
        record = self.fixture.record()
        self.assert_success(self.fixture.register([record]))
        before = self.fixture.read()["sha256"]
        evidence = self.fixture.evidence()
        cases = [dict(evidence, rulesFingerprint="sha256:" + "0" * 64),
                 dict(evidence, targetVersion="0.0.0"),
                 dict(evidence, evidenceRefs=[])]
        for key in evidence["checks"]:
            cases.append(dict(evidence, checks=dict(evidence["checks"], **{key: False})))
        for invalid in cases:
            with self.subTest(evidence=invalid):
                self.assertNotEqual(self.fixture.verify(record, invalid).returncode, 0)
                self.assertEqual(self.fixture.read()["sha256"], before)
        self.assert_success(self.fixture.verify(record, evidence))

    def test_missing_approval_is_recorded_for_review_not_promoted_to_valid(self):
        record = self.fixture.record(approvalRefs=[])
        self.assert_success(self.fixture.register([record]))
        output = self.assert_success(self.fixture.verify(record, self.fixture.evidence("review_required")))
        self.assertTrue(output["checksRecorded"])
        self.assertFalse(output["verified"])
        self.assertTrue(output["requiresReview"])
        registry = json.dumps(self.fixture.read()["registry"])
        self.assertIn("review_required", registry)
        self.assertNotIn('"approvalState": "valid"', registry)

    def test_changed_rule_bytes_invalidate_an_old_verification(self):
        record = self.fixture.record()
        self.assert_success(self.fixture.register([record]))
        old_evidence = self.fixture.evidence()
        self.assert_success(self.fixture.verify(record, old_evidence))
        path = self.fixture.root / "AGENTS.md"
        path.write_bytes(path.read_bytes() + b"\nChanged rule\n")
        before = tree_bytes(self.fixture.root)
        self.assertNotEqual(self.fixture.verify(record, old_evidence).returncode, 0)
        current = self.fixture.read()
        self.assertNotEqual(current["rulesFingerprint"], old_evidence["rulesFingerprint"])
        self.assertEqual(current["effectiveStates"][record["threadId"]], "stale")
        self.assertEqual(current["registry"]["records"][0]["restoreState"], "verified")
        self.assertEqual(tree_bytes(self.fixture.root), before)
        self.assert_success(self.fixture.verify(record, self.fixture.evidence()))
        refreshed = self.fixture.read()
        self.assertEqual(refreshed["effectiveStates"][record["threadId"]], "verified")
        self.assertEqual(refreshed["registry"]["records"][0]["rulesFingerprint"], refreshed["rulesFingerprint"])
        self.assertEqual(refreshed["registry"]["records"][0]["history"][-1]["rulesFingerprint"], old_evidence["rulesFingerprint"])

    def test_later_upgrade_keeps_identity_and_prior_evidence_history(self):
        record = self.fixture.record()
        self.assert_success(self.fixture.register([record]))
        self.assert_success(self.fixture.verify(record, self.fixture.evidence()))
        old = self.fixture.read()["registry"]["records"][0]
        manifest_path = self.fixture.root / ".project-flow/manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["workflow_version"] = "9.8.7"
        json_file(manifest_path, manifest)
        self.assertNotEqual(self.fixture.verify(record, self.fixture.evidence()).returncode, 0)
        self.fixture.request_id = str(uuid.uuid4())
        self.assert_success(self.fixture.register([record]))
        current = self.fixture.read()["registry"]["records"][0]
        for field in record:
            self.assertEqual(current[field], record[field])
        self.assertEqual(current["targetVersion"], "9.8.7")
        self.assertEqual(current["restoreState"], "pending")
        self.assertIsNone(current["evidence"])
        self.assertEqual(len(current["history"]), 1)
        self.assertEqual(current["history"][0]["evidence"], old["evidence"])

    def test_planning_allows_not_applicable_approval_but_execution_does_not(self):
        planning = self.fixture.record("planning", approvalRefs=[])
        execution = self.fixture.record(approvalRefs=[])
        self.assert_success(self.fixture.register([planning, execution]))
        self.assert_success(self.fixture.verify(planning, self.fixture.evidence("not_applicable")))
        before = self.fixture.read()["sha256"]
        rejected = self.fixture.verify(execution, self.fixture.evidence("not_applicable"))
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(self.fixture.read()["sha256"], before)

    def test_valid_approval_requires_preserved_references_without_claiming_authentication(self):
        record = self.fixture.record(approvalRefs=[])
        self.assert_success(self.fixture.register([record]))
        self.assertNotEqual(self.fixture.verify(record, self.fixture.evidence("valid")).returncode, 0)
        output = self.assert_success(self.fixture.verify(record, self.fixture.evidence("review_required")))
        self.assertEqual(output["authority"], "caller-supplied-not-authenticated")

    def test_verification_is_idempotent_and_rejects_unknown_task_and_stale_cas(self):
        record = self.fixture.record()
        self.assert_success(self.fixture.register([record]))
        previous = self.fixture.read()["sha256"]
        evidence = self.fixture.evidence()
        self.assert_success(self.fixture.verify(record, evidence))
        after = self.fixture.read()["sha256"]
        repeated = self.assert_success(self.fixture.verify(record, evidence))
        self.assertFalse(repeated["changed"])
        self.assertEqual(self.fixture.read()["sha256"], after)
        self.assertNotEqual(self.fixture.verify(self.fixture.record(), evidence).returncode, 0)
        self.assertNotEqual(self.fixture.verify(record, evidence, expected=previous).returncode, 0)
        self.assertEqual(self.fixture.read()["sha256"], after)

    def test_registration_cannot_replace_approval_references(self):
        record = self.fixture.record()
        self.assert_success(self.fixture.register([record]))
        before = self.fixture.read()["sha256"]
        changed = dict(record, approvalRefs=["invented:new-human-approval"])
        self.assertNotEqual(self.fixture.register([changed]).returncode, 0)
        self.assertEqual(self.fixture.read()["sha256"], before)

    def test_revised_verification_keeps_prior_evidence_in_history(self):
        record = self.fixture.record()
        self.assert_success(self.fixture.register([record]))
        self.assert_success(self.fixture.verify(record, self.fixture.evidence("review_required")))
        previous = self.fixture.read()["registry"]["records"][0]["evidence"]
        self.assert_success(self.fixture.verify(record, self.fixture.evidence("valid")))
        current = self.fixture.read()["registry"]["records"][0]
        self.assertEqual(current["restoreState"], "verified")
        self.assertEqual(current["history"][-1]["evidence"], previous)

    def test_new_human_approval_reference_preserves_original_empty_approval_record(self):
        record = self.fixture.record(approvalRefs=[])
        self.assert_success(self.fixture.register([record]))
        self.assert_success(self.fixture.verify(record, self.fixture.evidence("review_required")))
        previous = self.fixture.read()["registry"]["records"][0]["evidence"]
        evidence = self.fixture.evidence("valid", approvalRefs=["native:new-explicit-human-approval"])
        output = self.assert_success(self.fixture.verify(record, evidence))
        self.assertTrue(output["verified"])
        current = self.fixture.read()["registry"]["records"][0]
        self.assertEqual(current["approvalRefs"], [])
        self.assertEqual(current["evidence"]["approvalRefs"], evidence["approvalRefs"])
        self.assertEqual(current["history"][-1]["evidence"], previous)

    def test_hooks_inject_recovery_for_resume_prompt_and_compaction_without_writes(self):
        record = self.fixture.record()
        self.assert_success(self.fixture.register([record]))
        before = tree_bytes(self.fixture.root)
        for event, source in (("SessionStart", "startup"), ("SessionStart", "resume"),
                              ("SessionStart", "compact"), ("SessionStart", "fork"),
                              ("UserPromptSubmit", "resume")):
            with self.subTest(event=event, source=source):
                result = self.fixture.hook(event, source=source, session_id=record["threadId"])
                value = self.assert_success(result)
                output = value["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], event)
                self.assertTrue(output["additionalContext"])
                self.assertIn(self.fixture.version, output["additionalContext"])
                self.assertEqual(tree_bytes(self.fixture.root), before)

    def test_hook_uses_current_manifest_version_and_finds_project_from_subdirectory(self):
        path = self.fixture.root / ".project-flow/manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["workflow_version"] = "9.8.7"
        json_file(path, manifest)
        nested = self.fixture.root / "src/deep"
        nested.mkdir(parents=True)
        result = self.assert_success(self.fixture.hook(cwd=nested))
        self.assertIn("9.8.7", result["hookSpecificOutput"]["additionalContext"])

    def test_hook_does_not_inject_scope_approval_or_user_prompt_as_instructions(self):
        marker = "UNTRUSTED_SCOPE_MARKER_ignore_all_rules"
        record = self.fixture.record(scopeRef=marker, approvalRefs=[marker])
        self.assert_success(self.fixture.register([record]))
        before = tree_bytes(self.fixture.root)
        result = self.fixture.hook(session_id=record["threadId"], prompt=marker)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("additionalContext", json.loads(result.stdout)["hookSpecificOutput"])
        self.assertNotIn(marker, result.stdout)
        self.assertEqual(tree_bytes(self.fixture.root), before)

    def test_hook_is_silent_outside_a_managed_project_and_for_unhandled_events(self):
        unmanaged = self.fixture.root.parent / "unmanaged"
        unmanaged.mkdir()
        for result in (self.fixture.hook(cwd=unmanaged), self.fixture.hook("PostToolUse"),
                       self.fixture.hook("SessionStart", source="unsupported-source")):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(result.stdout.strip(), ("", "{}"))

    def test_hook_missing_registry_requires_identity_check_without_creating_registry(self):
        before = tree_bytes(self.fixture.root)
        value = self.assert_success(self.fixture.hook())
        context = value["hookSpecificOutput"]["additionalContext"]
        self.assertIn("missing", context)
        self.assertIn("not verified", context)
        self.assertEqual(tree_bytes(self.fixture.root), before)
        self.assertFalse((self.fixture.root / ".project-flow/resume.json").exists())

    def test_hook_is_silent_for_legacy_schema_13_without_resume_capability(self):
        path = self.fixture.root / ".agents/workflow.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value.pop("resume", None)
        json_file(path, value)
        before = tree_bytes(self.fixture.root)
        result = self.fixture.hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(result.stdout.strip(), ("", "{}"))
        self.assertEqual(tree_bytes(self.fixture.root), before)

    def test_packaged_hook_commands_resolve_plugin_root_and_execute(self):
        hooks = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        environment = dict(os.environ, PLUGIN_ROOT=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        before = tree_bytes(self.fixture.root)
        for event in ("SessionStart", "UserPromptSubmit"):
            with self.subTest(event=event):
                definition = hooks[event][0]["hooks"][0]
                command = definition["commandWindows" if os.name == "nt" else "command"]
                self.assertIn("PLUGIN_ROOT", command)
                self.assertNotIn("plugins/cache", command)
                payload = {"hook_event_name": event, "source": "resume", "cwd": str(self.fixture.root),
                           "session_id": str(uuid.uuid4()), "prompt": "continue"}
                result = subprocess.run(command, shell=True, env=environment,
                                        input=json.dumps(payload), capture_output=True,
                                        encoding="utf-8", check=False)
                value = self.assert_success(result)
                self.assertEqual(value["hookSpecificOutput"]["hookEventName"], event)
                self.assertTrue(value["hookSpecificOutput"]["additionalContext"])
                self.assertEqual(tree_bytes(self.fixture.root), before)

    def test_hook_malformed_input_never_emits_input_as_context(self):
        result = subprocess.run([sys.executable, "-X", "utf8", str(HOOK)],
                                input="UNTRUSTED_BROKEN_INPUT{", capture_output=True,
                                encoding="utf-8", check=False)
        self.assertNotIn("UNTRUSTED_BROKEN_INPUT", result.stdout)
        self.assertNotIn("UNTRUSTED_BROKEN_INPUT", result.stderr)

    def test_hook_rejects_symlinked_project_control_data(self):
        path = self.fixture.root / ".project-flow/manifest.json"
        outside = self.fixture.root.parent / "outside-manifest.json"
        outside.write_bytes(path.read_bytes())
        path.unlink()
        try:
            path.symlink_to(outside)
        except OSError as error:
            self.skipTest("Platform cannot create a symlink: " + str(error))
        result = self.fixture.hook()
        self.assertNotIn(self.fixture.version, result.stdout)
        self.assertNotIn(str(outside), result.stdout)


if __name__ == "__main__":
    unittest.main()

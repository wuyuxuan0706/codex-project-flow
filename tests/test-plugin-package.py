"""Exercise real plugin validators against isolated package copies.

This establishes discoverable bundled files and metadata, not native Codex skill
selection or the quality of the interactive interview.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
BUNDLED_SKILLS = ("grilling", "grill-me", "drawio-review", "guided-coding", "code-review", "unit-test-tsv")
parser = argparse.ArgumentParser(add_help=False)
parser.add_argument("--engine", choices=("powershell", "posix"),
                    default="powershell" if os.name == "nt" else "posix")
OPTIONS, UNITTEST_ARGS = parser.parse_known_args()
SHELL = shutil.which("pwsh" if OPTIONS.engine == "powershell" else "sh")
if not SHELL and OPTIONS.engine == "posix" and os.name == "nt":
    git_shell = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/sh.exe"
    if git_shell.is_file():
        SHELL = str(git_shell)


class PluginPackageTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(SHELL, f"{OPTIONS.engine} shell is required")
        temporary = tempfile.TemporaryDirectory(prefix="codex-flow-package-")
        self.addCleanup(temporary.cleanup)
        self.package = Path(temporary.name) / "plugin"
        self.package.mkdir()
        for relative in (".agents", ".codex-plugin", "baselines", "baseline-variants", "docs", "scripts",
                         "skills", "hooks", "templates", "third_party", "AGENTS.md",
                         "README.md", "VERSION", "managed-files.json"):
            source = ROOT / relative
            destination = self.package / relative
            if source.is_dir():
                shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copyfile(source, destination)

    def validate(self):
        if OPTIONS.engine == "powershell":
            command = [SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                       str(self.package / "scripts/project-flow.ps1"), "validate",
                       "-Target", str(self.package), "-AllowPlaceholders"]
        else:
            command = [SHELL, str(self.package / "scripts/project-flow.sh"),
                       "validate", "--target", str(self.package), "--allow-placeholders"]
        environment = dict(os.environ, PYTHON=sys.executable, PYTHONIOENCODING="utf-8")
        return subprocess.run(command, cwd=self.package, env=environment,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=90)

    def require_rejected(self, expected):
        result = self.validate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(expected, output)

    def test_complete_package_is_valid(self):
        result = self.validate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mcu_baseline_variant_is_checked_in_source_package(self):
        variant = self.package / "baseline-variants/0.17.0-mcu"
        agents = variant / "AGENTS.md"
        original = agents.read_bytes()
        with self.subTest(change="missing template"):
            agents.unlink()
            try:
                self.require_rejected("AGENTS.md")
            finally:
                agents.write_bytes(original)
        with self.subTest(change="damaged template"):
            agents.write_bytes(original + b"\nchanged\n")
            try:
                self.require_rejected("Baseline content hash mismatch for AGENTS.md")
            finally:
                agents.write_bytes(original)
        with self.subTest(change="extra file"):
            extra = variant / "unexpected.txt"
            extra.touch()
            try:
                self.require_rejected("baseline variant tree" if OPTIONS.engine == "powershell" else "Baseline variant tree")
            finally:
                extra.unlink()
        with self.subTest(change="different contract"):
            metadata = variant / "managed-files.json"
            original = metadata.read_bytes()
            variant_contract = json.loads(original)
            variant_contract["files"][0]["render"] = "none"
            metadata.write_text(json.dumps(variant_contract), encoding="utf-8")
            self.require_rejected("Baseline variant contract differs from canonical")

    def test_upstream_provenance_matches_bundled_bytes(self):
        provenance = json.loads((self.package / "third_party/mattpocock-skills/provenance.json").read_text(encoding="utf-8"))
        self.assertEqual(provenance["repository"], "https://github.com/mattpocock/skills")
        self.assertEqual(provenance["commit"], "49dd158d1076134a641b33efb035946536778336")
        records = {item["bundled_path"]: item for item in provenance["files"]}
        expected = {f"skills/{skill}/{file}" for skill in ("grilling", "grill-me")
                    for file in ("SKILL.md", "agents/openai.yaml")}
        expected.add("third_party/mattpocock-skills/LICENSE")
        self.assertEqual(set(records), expected)
        for relative, record in records.items():
            with self.subTest(path=relative):
                digest = hashlib.sha256((self.package / relative).read_bytes()).hexdigest()
                self.assertEqual(digest, record["bundled_sha256"])
                if relative != "skills/grill-me/SKILL.md":
                    self.assertEqual(digest, record["upstream_sha256"])
        # Pin the unmodified upstream behavior, independently of editable metadata.
        self.assertEqual(records["skills/grilling/SKILL.md"]["upstream_sha256"],
                         "befdff1e27a1dfe2a294d5871169ac1afe16d983911daa4f32627514a48c1e15")

    def test_each_bundled_skill_is_required(self):
        for skill in BUNDLED_SKILLS:
            with self.subTest(skill=skill):
                path = self.package / "skills" / skill / "SKILL.md"
                original = path.read_bytes()
                path.unlink()
                try:
                    self.require_rejected("skill-files" if OPTIONS.engine == "powershell" else "expected Skill files")
                finally:
                    path.write_bytes(original)

    def test_native_tools_reference_is_required(self):
        path = self.package / "skills/bootstrap-project-flow/references/native-tools.md"
        path.unlink()
        self.require_rejected("skill-files" if OPTIONS.engine == "powershell" else "expected Skill files")

    def test_code_review_contract_rejects_unsafe_lifecycle_changes(self):
        path = self.package / ".agents/workflow.json"
        original = path.read_bytes()
        for field, value in (
            ("trigger", "automatic"),
            ("max_active_per_request", 2),
            ("occupies_slot", False),
            ("unknown_creation", "retry_new"),
            ("freeze", "none"),
            ("reviewer_actions", ["read", "modify"]),
            ("dimensions", ["correctness"]),
            ("report_fields", ["severity", "title", "description", "dimension"]),
            ("acceptance", "reviewer_automatic"),
        ):
            with self.subTest(field=field):
                workflow = json.loads(original)
                workflow["code_review"][field] = value
                path.write_text(json.dumps(workflow, ensure_ascii=False), encoding="utf-8")
                try:
                    self.require_rejected("code-review" if OPTIONS.engine == "powershell" else "code review contract")
                finally:
                    path.write_bytes(original)

    def test_unit_test_tsv_contract_rejects_invalid_format_and_execution(self):
        path = self.package / ".agents/workflow.json"
        original = path.read_bytes()
        for field, value in (
            ("trigger", "automatic"),
            ("columns", ["用例编号（Test ID）", "用例名称（Test Name）"]),
            ("format", "excel_workbook"),
            ("ordering", "unsorted"),
            ("missing_requirement", "drop_empty_last_column"),
            ("automatic_test_execution", True),
        ):
            with self.subTest(field=field):
                workflow = json.loads(original)
                workflow["unit_test_tsv"][field] = value
                path.write_text(json.dumps(workflow, ensure_ascii=False), encoding="utf-8")
                try:
                    self.require_rejected("unit-test-tsv" if OPTIONS.engine == "powershell" else "unit test TSV contract")
                finally:
                    path.write_bytes(original)

    def test_unit_test_tsv_example_uses_real_tabs_and_exact_columns(self):
        workflow = json.loads((self.package / ".agents/workflow.json").read_text(encoding="utf-8"))
        skill = (self.package / "skills/unit-test-tsv/SKILL.md").read_text(encoding="utf-8")
        blocks = re.findall(r"^```tsv\n(.*?)\n```$", skill, re.M | re.S)
        self.assertEqual(len(blocks), 1)
        rows = [line.split("\t") for line in blocks[0].splitlines()]
        self.assertGreater(len(rows), 1)
        self.assertEqual(rows[0], workflow["unit_test_tsv"]["columns"])
        self.assertTrue(all(len(row) == 7 for row in rows))
        ids = [row[0] for row in rows[1:]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_code_structure_template_is_required(self):
        path = self.package / "skills/guided-coding/references/code-structure-template.md"
        path.unlink()
        self.require_rejected("skill-files" if OPTIONS.engine == "powershell" else "expected Skill files")

    def test_resume_reference_is_required(self):
        path = self.package / "skills/upgrade-project-flow/references/resume-check.md"
        path.unlink()
        self.require_rejected("skill-files" if OPTIONS.engine == "powershell" else "expected Skill files")

    def test_recovery_hook_files_are_required(self):
        for relative in ("hooks/hooks.json", "hooks/resume.py"):
            with self.subTest(path=relative):
                path = self.package / relative
                original = path.read_bytes()
                path.unlink()
                try:
                    self.require_rejected("hook")
                finally:
                    path.write_bytes(original)

    def test_recovery_hook_manifest_and_events_are_required(self):
        path = self.package / ".codex-plugin/plugin.json"
        original = path.read_bytes()
        manifest = json.loads(original)
        manifest["hooks"] = "./missing-hooks.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        self.require_rejected("hooks")
        path.write_bytes(original)
        hooks_path = self.package / "hooks/hooks.json"
        hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        del hooks["hooks"]["UserPromptSubmit"]
        hooks_path.write_text(json.dumps(hooks), encoding="utf-8")
        self.require_rejected("hook")

    def test_recovery_contract_cannot_enable_automatic_wake(self):
        path = self.package / ".agents/workflow.json"
        workflow = json.loads(path.read_text(encoding="utf-8"))
        workflow["resume"]["automatic_wake"] = True
        path.write_text(json.dumps(workflow), encoding="utf-8")
        self.require_rejected("resume" if OPTIONS.engine == "powershell" else "recovery contract")

    def test_each_bundled_skill_name_must_match_its_invocation(self):
        for skill in BUNDLED_SKILLS:
            with self.subTest(skill=skill):
                path = self.package / "skills" / skill / "SKILL.md"
                original = path.read_bytes()
                text = original.decode("utf-8")
                changed, count = re.subn(r"(?m)^name:.*$", "name: unrelated-skill", text, count=1)
                self.assertEqual(count, 1)
                path.write_text(changed, encoding="utf-8")
                try:
                    self.require_rejected(f"{skill} Skill name must be {skill}")
                finally:
                    path.write_bytes(original)

    def test_empty_description_is_rejected(self):
        for skill in BUNDLED_SKILLS:
            with self.subTest(skill=skill):
                path = self.package / "skills" / skill / "SKILL.md"
                original = path.read_bytes()
                text, count = re.subn(r"(?m)^description:.*$", 'description: ""',
                                     original.decode("utf-8"), count=1)
                self.assertEqual(count, 1)
                path.write_text(text, encoding="utf-8")
                try:
                    self.require_rejected(f"{skill} Skill description must be a nonempty")
                finally:
                    path.write_bytes(original)

    def test_manifest_must_expose_bundled_skills(self):
        path = self.package / ".codex-plugin/plugin.json"
        manifest = json.loads(path.read_text(encoding="utf-8-sig"))
        manifest["skills"] = "./missing-skills/"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        self.require_rejected("plugin-skills" if OPTIONS.engine == "powershell" else "Plugin skills must expose")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], *UNITTEST_ARGS], verbosity=2)

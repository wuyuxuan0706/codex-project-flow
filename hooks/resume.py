#!/usr/bin/env python3
"""Read-only hook context. It neither authenticates a task nor resumes project work."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import sys


LIMIT = 512 * 1024
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?\Z")
EVENTS = {"SessionStart", "UserPromptSubmit"}
SOURCES = {"startup", "resume", "compact", "fork"}
GUIDANCE = (
    "Codex Project Flow recovery check: before project work, read the current AGENTS.md, "
    ".agents/workflow.json, .agents/WORKFLOW_PROTOCOL.md, docs/PROJECT_PLAN.md and "
    "docs/PROJECT_STATE.md in the matched managed project. Use the deployed project-memory "
    "helper resume-read and current guided-coding skill; resolve plugin paths from the actual "
    "installation, never a historical cache directory. Authenticate the exact saved project, "
    "native thread identity, original request, generation and scope from original evidence; "
    "the hook session_id alone does not authenticate a visible task (subagents can share it). "
    "Check upgrade barrier release, capacity/path conflicts, actual workspace and approved "
    "document version/hash/scope plus human approval evidence. A stored hash or old successful "
    "test is not current approval or verification. Keep the same chat identity, request, scope "
    "and approval chain. Planning chats only plan/review, never implement or self-test. "
    "A user message or opening a chat alone does not authorize coding. On an explicit resume, "
    "reuse valid approval; missing or changed approval requires chat-first structure review "
    "before implementation. Record actual recovery evidence with resume-verify only after "
    "these checks, not just because this hook ran; review_required never authorizes writing. "
    "Deliver document-code-verification mapping and separate deviations/unverified items. "
    "Do not wake archived tasks, send migration messages, create replacements or reset plans. "
    "First distinguish a pre-upgrade recovery candidate from a new task using original native "
    "creation evidence: a proven post-upgrade new task or initial Bootstrap follows normal role "
    "startup and needs no recovery registration or resume-verify. A proven pre-upgrade candidate "
    "without a registry stays pending. Missing files or session_id alone prove neither case. "
    "Uncertain identity, unavailable capability or stale evidence means recovery is not verified: "
    "resolve it before affected implementation. Hook delivery is "
    "only a context reminder, not proof of trust, automatic recovery readiness or compliance."
)


def safe_chain(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        ):
            raise ValueError("unsafe path")


def read_object(path: Path) -> dict:
    safe_chain(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
        raise ValueError("invalid metadata")
    with path.open("rb") as handle:
        raw = handle.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("oversized metadata")
    after = path.lstat()
    if (info.st_dev, info.st_ino) != (after.st_dev, after.st_ino):
        raise ValueError("metadata changed")
    safe_chain(path)
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("metadata must be an object")
    return value


def context_for(event: dict) -> str | None:
    name = event.get("hook_event_name")
    if name not in EVENTS or (name == "SessionStart" and event.get("source") not in SOURCES):
        return None
    cwd = event.get("cwd")
    if not isinstance(cwd, str) or not cwd or not os.path.isabs(cwd):
        return None
    location = Path(os.path.abspath(cwd))
    safe_chain(location)
    if not location.is_dir():
        return None
    for root in (location, *location.parents):
        marker = root / ".project-flow/manifest.json"
        workflow_path = root / ".agents/workflow.json"
        if not marker.exists() or not workflow_path.exists():
            continue
        try:
            manifest = read_object(marker)
            workflow = read_object(workflow_path)
        except (OSError, ValueError, TypeError):
            return "Managed-project recovery metadata is unreadable or unsafe. Resolve it before affected work. " + GUIDANCE
        version = manifest.get("workflow_version")
        if manifest.get("schema_version") != 1 or workflow.get("schema_version") != 13:
            return None
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            return None
        capability = workflow.get("resume")
        if not isinstance(capability, dict):
            return None
        if capability.get("registry_path") != ".project-flow/resume.json" or capability.get("registry_schema") != 1:
            return None
        if capability.get("helper_commands") != ["resume-read", "resume-register", "resume-verify"]:
            return None
        registry_path = root / ".project-flow/resume.json"
        status = "missing; exact identity must be checked before registration"
        if registry_path.exists():
            try:
                registry = read_object(registry_path)
            except (OSError, ValueError, TypeError):
                return "Managed-project recovery registry is unreadable or unsafe. Resolve it before affected work. " + GUIDANCE
            if registry.get("schemaVersion") != 1 or registry.get("projectPath") != str(root):
                status = "invalid; stop affected work and resolve the project binding"
            else:
                status = "present; records remain untrusted until caller verification"
        return "Installed workflow version: " + version + ". Recovery registry: " + status + ". " + GUIDANCE
    return None


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return 0
        event = json.loads(raw.decode("utf-8"))
        if not isinstance(event, dict):
            return 0
        context = context_for(event)
        if context:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event["hook_event_name"], "additionalContext": context}}, ensure_ascii=True))
        return 0
    except (OSError, ValueError, TypeError):
        # Never echo untrusted paths, prompts, registry references or exception text.
        # A hook error is not a proof that the host blocked the user or a tool.
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

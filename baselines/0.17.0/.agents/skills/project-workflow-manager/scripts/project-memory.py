#!/usr/bin/env python3
"""Fail-closed local persistence for project plan and state Markdown files."""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import unicodedata
import uuid


CONTROL = ".project-flow"
LOCK_REL = ".project-flow/transaction.lock"
JOURNAL_REL = ".project-flow/project-memory.journal.json"
BINDING_JOURNAL = ".project-flow/project-binding.journal.json"
BINDING_INDEX = ".project-flow/project-binding.json"
BINDING_FILES = {
    "hub": ".project-flow/hub.json", "planning": ".project-flow/planning.json",
    "resume": ".project-flow/resume.json", "upgradeHub": ".project-flow/upgrade-hub.json",
    "binding": BINDING_INDEX,
}
HASH_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
STEP_RE = re.compile(r"- \[([ x])\] (S[0-9]{2,}) \| (\S(?:.*\S)?)\Z")
PROGRESS_RE = re.compile(r"- 已验收：[0-9]+ / [0-9]+ 个步骤。\Z")
HEADING_RE = re.compile(r"(#{1,6})[ \t]+(.+?)\s*\Z")


class MemoryError(RuntimeError):
    """A user-correctable, fail-closed contract error."""


def _fail(message: str) -> None:
    raise MemoryError(message)


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return (
        _datetime.datetime.now(_datetime.timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _json_line(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _safe_relative(value: object, label: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value:
        _fail(f"{label} must be a non-empty portable relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        _fail(f"{label} escapes the project: {value!r}")
    if re.match(r"^[A-Za-z]:", value):
        _fail(f"{label} escapes the project: {value!r}")
    return path


def _check_chain(path: Path, *, final_kind: str | None = None) -> None:
    """Reject links/reparse points in every existing component of an absolute path."""
    path = Path(os.path.abspath(os.fspath(path)))
    parts = path.parts
    if not parts:
        _fail(f"Invalid path: {path}")
    current = Path(parts[0])
    start = 1
    if os.name == "nt" and len(parts) > 1 and parts[0].endswith("\\"):
        current = Path(parts[0])
    for index, part in enumerate(parts[start:], start=start):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if index != len(parts) - 1:
                _fail(f"Path parent is missing: {current}")
            return
        if _is_reparse(info):
            _fail(f"Path uses a symbolic link or reparse point: {current}")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            _fail(f"Path parent is not a directory: {current}")
    if final_kind is not None:
        info = path.lstat()
        if final_kind == "directory" and not stat.S_ISDIR(info.st_mode):
            _fail(f"Expected a directory: {path}")
        if final_kind == "file" and not stat.S_ISREG(info.st_mode):
            _fail(f"Expected a regular file: {path}")


def _read_bytes(path: Path, label: str, *, missing_ok: bool = False) -> bytes | None:
    try:
        _check_chain(path, final_kind="file")
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    except MemoryError:
        if missing_ok and not path.exists():
            return None
        raise
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        if missing_ok:
            return None
        _fail(f"{label} is missing: {path}")
    except OSError as exc:
        _fail(f"Cannot safely open {label}: {exc}")
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            _fail(f"{label} is not a regular file: {path}")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            data = handle.read()
        current = path.lstat()
        if _is_reparse(current) or not stat.S_ISREG(current.st_mode):
            _fail(f"{label} changed to an unsafe file while reading")
        if opened.st_dev != current.st_dev or opened.st_ino != current.st_ino:
            _fail(f"{label} changed while reading")
        return data
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _decode(data: bytes, label: str) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        _fail(f"{label} must be UTF-8 without a byte-order mark")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        _fail(f"{label} is not UTF-8: {exc}")


def _load_object(path: Path, label: str, *, missing_ok: bool = False) -> dict | None:
    raw = _read_bytes(path, label, missing_ok=missing_ok)
    if raw is None:
        return None
    try:
        value = json.loads(_decode(raw, label))
    except json.JSONDecodeError as exc:
        _fail(f"{label} is invalid JSON: {exc}")
    if not isinstance(value, dict):
        _fail(f"{label} JSON root must be an object")
    return value


def _ensure_directory(path: Path, root: Path) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        _fail(f"Refusing to create a directory outside the project: {path}")
    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
            except FileExistsError:
                pass
            info = current.lstat()
        if _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
            _fail(f"Directory path is not a real directory: {current}")


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        # The file fsync is authoritative where directory fsync is unsupported.
        pass


def _write_exclusive(path: Path, data: bytes, root: Path) -> None:
    _ensure_directory(path.parent, root)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        _fail(f"Cannot create transaction file {path}: {exc}")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _install_temp(temporary: Path, target: Path) -> None:
    os.replace(temporary, target)
    _fsync_directory(target.parent)


def _atomic_write(path: Path, data: bytes, root: Path) -> None:
    _ensure_directory(path.parent, root)
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (_is_reparse(info) or not stat.S_ISREG(info.st_mode)):
        _fail(f"Refusing to replace an unsafe target: {path}")
    temporary = path.with_name(path.name + ".memory-tmp-" + uuid.uuid4().hex)
    try:
        _write_exclusive(temporary, data, root)
        _install_temp(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


class Project:
    def __init__(self, root_value: str):
        supplied_root = Path(os.path.abspath(root_value))
        _check_chain(supplied_root, final_kind="directory")
        self.root = Path(os.path.realpath(supplied_root))
        _check_chain(self.root, final_kind="directory")
        workflow_path = self.root / ".agents" / "workflow.json"
        workflow = _load_object(workflow_path, "workflow configuration")
        if workflow.get("schema_version") != 13:
            _fail("workflow configuration must use schema_version 13")
        paths = workflow.get("paths")
        planning = workflow.get("planning")
        memory = workflow.get("project_memory")
        if not isinstance(paths, dict) or not isinstance(planning, dict) or not isinstance(memory, dict):
            _fail("workflow configuration is missing project memory or planning fields")
        if memory.get("step_format") != "- [ ] S01 | 步骤内容":
            _fail("workflow project_memory.step_format is unknown")
        if memory.get("step_completion") != "explicit_user_acceptance_only":
            _fail("workflow project_memory.step_completion is unknown")
        fixed_paths = {
            "project_plan": "docs/PROJECT_PLAN.md",
            "project_state": "docs/PROJECT_STATE.md",
            "project_memory": ".agents/skills/project-workflow-manager/scripts/project-memory.py",
        }
        for key, fixed in fixed_paths.items():
            if paths.get(key) != fixed:
                _fail(f"workflow paths.{key} must be exactly {fixed!r}")
        if planning.get("registry_path") != ".project-flow/planning.json":
            _fail("workflow planning.registry_path must be exactly '.project-flow/planning.json'")
        self.plan_rel = _safe_relative(paths.get("project_plan"), "project plan path")
        self.state_rel = _safe_relative(paths.get("project_state"), "project state path")
        self.planning_rel = _safe_relative(planning.get("registry_path"), "planning registry path")
        if self.plan_rel == self.state_rel:
            _fail("project plan and state paths must differ")
        if self.planning_rel.parts[0] != CONTROL:
            _fail("planning registry must be inside .project-flow")
        self.plan_path = self._path(self.plan_rel)
        self.state_path = self._path(self.state_rel)
        self.planning_path = self._path(self.planning_rel)
        self.lock_path = self._path(_safe_relative(LOCK_REL, "transaction lock path"))
        self.journal_path = self._path(_safe_relative(JOURNAL_REL, "memory journal path"))

    def _path(self, relative: PurePosixPath) -> Path:
        result = self.root.joinpath(*relative.parts)
        try:
            if os.path.commonpath((str(self.root), str(result))) != str(self.root):
                _fail(f"Configured path escapes the project: {relative}")
        except ValueError:
            _fail(f"Configured path escapes the project: {relative}")
        _check_chain(result)
        return result


@contextlib.contextmanager
def _locked(project: Project, *, binding_recovery: bool = False):
    _ensure_directory(project.lock_path.parent, project.root)
    try:
        info = project.lock_path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (_is_reparse(info) or not stat.S_ISREG(info.st_mode)):
        _fail("Transaction lock is not a safe regular file")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(project.lock_path, flags, 0o600)
        handle = os.fdopen(descriptor, "r+b", buffering=0)
    except OSError as exc:
        _fail(f"Transaction lock is unavailable: {exc}")
    try:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            _fail("Transaction lock is not a regular file")
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            _fail(f"Transaction lock is busy: {exc}")
        try:
            opened = os.fstat(handle.fileno())
            try:
                current = project.lock_path.lstat()
            except OSError as exc:
                _fail(f"Transaction lock no longer names the locked file: {exc}")
            if (
                _is_reparse(current)
                or not stat.S_ISREG(current.st_mode)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
            ):
                _fail("Transaction lock changed after open; refusing a detached lock inode")
            if not binding_recovery:
                _binding_gate(project)
                registry, _ = _binding_registry(project)
                if registry is not None and _current_hub(project)["projectId"] != registry["projectId"]:
                    _fail("Current hub project identity disagrees with committed binding history")
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _headings(text: str, label: str) -> list[tuple[int, str, int]]:
    first_nonempty = next((line for line in text.splitlines() if line.strip()), None)
    if first_nonempty is None or HEADING_RE.fullmatch(first_nonempty) is None:
        _fail(f"{label} first non-empty line must be a heading")
    result: list[tuple[int, str, int]] = []
    in_fence = False
    for index, line in enumerate(text.splitlines()):
        if re.match(r"^[ \t]*(```|~~~)", line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING_RE.fullmatch(line)
        if match:
            result.append((len(match.group(1)), match.group(2), index))
    if not result or result[0][0] != 1:
        _fail(f"{label} first non-empty heading must be level 1")
    previous = 0
    for level, _, _ in result:
        if previous and level > previous + 1:
            _fail(f"{label} skips a heading level")
        previous = level
    return result


def _validate_state(text: str) -> None:
    headings = _headings(text, "project state")
    if headings[0][1] != "项目状态":
        _fail("project state must begin with '# 项目状态'")
    if sum(1 for level, title, _ in headings if level == 2 and title == "验收记录") > 1:
        _fail("project state has duplicate 验收记录 sections")


def _plan_details(text: str, *, exact_sections: bool = False) -> dict:
    headings = _headings(text, "project plan")
    if headings[0][1] not in {"项目计划", "项目计划书"}:
        _fail("project plan must begin with '# 项目计划书' (or legacy '# 项目计划')")
    required = ["目标", "总体进度", "任务步骤"]
    h2 = [(title, line) for level, title, line in headings if level == 2]
    if exact_sections and [title for title, _ in h2] != required:
        _fail("candidate project plan must contain only 目标, 总体进度, 任务步骤 H2 sections")
    for title in required:
        if sum(1 for candidate, _ in h2 if candidate == title) != 1:
            _fail(f"project plan must contain exactly one '## {title}' section")
    positions = [next(line for title, line in h2 if title == required_title) for required_title in required]
    if positions != sorted(positions):
        _fail("project plan sections must be ordered as 目标, 总体进度, 任务步骤")
    lines = text.splitlines(keepends=True)
    step_start = positions[2] + 1
    step_end = next((line for title, line in h2 if line > positions[2]), len(lines))
    steps = []
    seen = set()
    for index in range(step_start, step_end):
        value = lines[index].rstrip("\r\n")
        match = STEP_RE.fullmatch(value)
        if match:
            step_id = match.group(2)
            if step_id in seen:
                _fail(f"project plan has duplicate step {step_id}")
            seen.add(step_id)
            steps.append({
                "id": step_id,
                "accepted": match.group(1) == "x",
                "content": match.group(3),
                "line": index,
            })
        elif re.match(r"^- \[[^]]*\]", value):
            _fail(f"project plan has an invalid step at line {index + 1}")
    return {
        "lines": lines,
        "steps": steps,
        "progressLine": positions[1],
        "progressEnd": positions[2],
    }


def _derive_progress(text: str, *, exact_sections: bool = False) -> str:
    details = _plan_details(text, exact_sections=exact_sections)
    lines = details["lines"]
    start = details["progressLine"] + 1
    end = details["progressEnd"]
    indexes = [index for index in range(start, end) if PROGRESS_RE.fullmatch(lines[index].rstrip("\r\n"))]
    if len(indexes) > 1:
        _fail("project plan has duplicate derived progress lines")
    accepted = sum(1 for step in details["steps"] if step["accepted"])
    progress = f"- 已验收：{accepted} / {len(details['steps'])} 个步骤。\n"
    if indexes:
        lines[indexes[0]] = progress
    else:
        insertion = start
        while insertion < end and not lines[insertion].strip():
            insertion += 1
        lines.insert(insertion, progress)
    return "".join(lines)


def _accept_step(text: str, step_id: str) -> tuple[str, bool]:
    if not re.fullmatch(r"S[0-9]{2,}", step_id):
        _fail("--step must use the S01 form")
    details = _plan_details(text, exact_sections=True)
    matching = [step for step in details["steps"] if step["id"] == step_id]
    if not matching:
        _fail(f"project plan does not contain step {step_id}")
    step = matching[0]
    already = step["accepted"]
    lines = details["lines"]
    if not already:
        lines[step["line"]] = lines[step["line"]].replace("- [ ] ", "- [x] ", 1)
    return _derive_progress("".join(lines), exact_sections=True), already


def _record_acceptance(text: str, step_id: str, acceptance: str) -> tuple[str, bool]:
    if not acceptance.strip():
        _fail("--user-acceptance must contain the exact, non-empty human acceptance text")
    _validate_state(text)
    record_prefix = f"- {step_id} | 用户验收："
    record = record_prefix + json.dumps(acceptance, ensure_ascii=False) + "\n"
    lines = text.splitlines(keepends=True)
    existing = [line.rstrip("\r\n") for line in lines if line.startswith(record_prefix)]
    if existing:
        if record.rstrip("\n") in existing:
            return text, True
        _fail(f"project state already records different acceptance text for {step_id}")
    headings = _headings(text, "project state")
    acceptance_heading = next(
        (line for level, title, line in headings if level == 2 and title == "验收记录"), None
    )
    if acceptance_heading is None:
        result = text
        if result and not result.endswith("\n"):
            result += "\n"
        if result and not result.endswith("\n\n"):
            result += "\n"
        result += "## 验收记录\n\n" + record
        return result, False
    end = next(
        (line for level, _, line in headings if level == 2 and line > acceptance_heading), len(lines)
    )
    insertion = end
    while insertion > acceptance_heading + 1 and not lines[insertion - 1].strip():
        insertion -= 1
    lines.insert(insertion, record)
    return "".join(lines), False


def _assert_hash(value: str, label: str) -> None:
    if not isinstance(value, str) or not HASH_RE.fullmatch(value):
        _fail(f"{label} must be a lowercase sha256:<64 hex> value")


def _journal_exists(project: Project) -> bool:
    try:
        info = project.journal_path.lstat()
    except FileNotFoundError:
        return False
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        _fail("Project memory journal is not a safe regular file")
    return True


def _require_no_journal(project: Project) -> None:
    if _journal_exists(project):
        _fail("Project memory has a pending pair transaction; run recover before any other operation")


def _relative_string(project: Project, path: Path) -> str:
    return path.relative_to(project.root).as_posix()


def _pair_write(project: Project, plan: bytes, state: bytes, old_plan: bytes, old_state: bytes) -> None:
    token = str(uuid.uuid4())
    temporary_plan = project.plan_path.with_name(project.plan_path.name + f".memory-{token}.tmp")
    temporary_state = project.state_path.with_name(project.state_path.name + f".memory-{token}.tmp")
    records = [
        {
            "role": "plan",
            "path": project.plan_rel.as_posix(),
            "temporaryPath": _relative_string(project, temporary_plan),
            "oldSha256": _sha(old_plan),
            "newSha256": _sha(plan),
        },
        {
            "role": "state",
            "path": project.state_rel.as_posix(),
            "temporaryPath": _relative_string(project, temporary_state),
            "oldSha256": _sha(old_state),
            "newSha256": _sha(state),
        },
    ]
    journal = {
        "schemaVersion": 1,
        "kind": "project-memory-pair",
        "transactionId": token,
        "projectPath": str(project.root),
        "state": "prepared",
        "files": records,
    }
    created = []
    journal_written = False
    try:
        _write_exclusive(temporary_plan, plan, project.root)
        created.append(temporary_plan)
        _write_exclusive(temporary_state, state, project.root)
        created.append(temporary_state)
        _atomic_write(
            project.journal_path, (_json_line(journal) + "\n").encode("utf-8"), project.root
        )
        journal_written = True
        _fsync_directory(project.journal_path.parent)
        _install_temp(temporary_plan, project.plan_path)
        _install_temp(temporary_state, project.state_path)
        if _sha(_read_bytes(project.plan_path, "project plan")) != records[0]["newSha256"]:
            _fail("Project plan verification failed after pair write")
        if _sha(_read_bytes(project.state_path, "project state")) != records[1]["newSha256"]:
            _fail("Project state verification failed after pair write")
        project.journal_path.unlink()
        _fsync_directory(project.journal_path.parent)
    except BaseException as exc:
        if journal_written or _journal_exists(project):
            raise MemoryError(
                f"Pair transaction is incomplete ({exc}); run recover and do not archive or create a task"
            ) from exc
        for path in created:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        raise


def _validate_journal(project: Project, value: dict) -> list[dict]:
    expected = {"schemaVersion", "kind", "transactionId", "projectPath", "state", "files"}
    if set(value) != expected or value.get("schemaVersion") != 1:
        _fail("Project memory journal has an unknown schema")
    if value.get("kind") != "project-memory-pair" or value.get("state") != "prepared":
        _fail("Project memory journal has an unknown transaction state")
    token = value.get("transactionId")
    try:
        if str(uuid.UUID(str(token))) != token:
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        _fail("Project memory journal transactionId is invalid")
    if value.get("projectPath") != str(project.root):
        _fail("Project memory journal belongs to a different project path")
    files = value.get("files")
    if not isinstance(files, list) or len(files) != 2:
        _fail("Project memory journal must describe exactly two files")
    expected_roles = {"plan": project.plan_rel.as_posix(), "state": project.state_rel.as_posix()}
    seen = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {
            "role", "path", "temporaryPath", "oldSha256", "newSha256"
        }:
            _fail("Project memory journal file record has an unknown schema")
        role = item.get("role")
        if role in seen or expected_roles.get(role) != item.get("path"):
            _fail("Project memory journal file binding is invalid")
        seen.add(role)
        _assert_hash(item.get("oldSha256"), "journal old hash")
        _assert_hash(item.get("newSha256"), "journal new hash")
        temporary = _safe_relative(item.get("temporaryPath"), "journal temporary path")
        expected_target = project.plan_path if role == "plan" else project.state_path
        expected_name = expected_target.name + f".memory-{token}.tmp"
        if temporary.parent.as_posix() != PurePosixPath(item["path"]).parent.as_posix() or temporary.name != expected_name:
            _fail("Project memory journal temporary path is invalid")
    return files


def recover(project: Project) -> dict:
    with _locked(project):
        if not _journal_exists(project):
            return {"action": "none", "recovered": False}
        journal = _load_object(project.journal_path, "project memory journal")
        files = _validate_journal(project, journal)
        for item in files:
            target = project._path(_safe_relative(item["path"], "journal target path"))
            temporary = project._path(
                _safe_relative(item["temporaryPath"], "journal temporary path")
            )
            current = _read_bytes(target, f"journal {item['role']} target")
            current_hash = _sha(current)
            if current_hash == item["newSha256"]:
                continue
            if current_hash != item["oldSha256"]:
                _fail(
                    f"Cannot recover {item['role']}: target matches neither journal old nor new hash"
                )
            staged = _read_bytes(temporary, f"journal {item['role']} temporary")
            if _sha(staged) != item["newSha256"]:
                _fail(f"Cannot recover {item['role']}: staged content hash differs")
            _install_temp(temporary, target)
        for item in files:
            target = project._path(_safe_relative(item["path"], "journal target path"))
            if _sha(_read_bytes(target, f"recovered {item['role']}")) != item["newSha256"]:
                _fail(f"Recovered {item['role']} failed verification")
            temporary = project._path(
                _safe_relative(item["temporaryPath"], "journal temporary path")
            )
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        project.journal_path.unlink()
        _fsync_directory(project.journal_path.parent)
        return {"action": "recovered", "recovered": True}


def _canonical_uuid(value: str, label: str) -> str:
    try:
        parsed = str(uuid.UUID(value))
    except (ValueError, AttributeError):
        _fail(f"{label} must be a canonical UUID")
    if parsed != value:
        _fail(f"{label} must be a canonical lowercase UUID")
    return value


def _opaque_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{label} must be a non-empty opaque identifier")
    if any(unicodedata.category(character) == "Cc" for character in value):
        _fail(f"{label} contains a control character")
    return value


def _current_hub(project: Project) -> dict:
    path = project.root / CONTROL / "hub.json"
    value = _load_object(path, "hub registry")
    if set(value) != {"schemaVersion", "projectId", "projectPath", "threadId", "hubTitle", "updatedAt"}:
        _fail("hub registry has an unknown schema")
    if value.get("schemaVersion") != 1:
        _fail("hub registry schemaVersion must be 1")
    if value.get("projectPath") != str(project.root):
        _fail("hub registry does not match the exact project path")
    _opaque_identifier(value.get("projectId"), "hub registry projectId")
    _canonical_uuid(value.get("threadId"), "hub registry threadId")
    return value


def _hub(project: Project, project_id: str, hub_thread_id: str) -> dict:
    value = _current_hub(project)
    if value.get("projectId") != project_id or value.get("threadId") != hub_thread_id:
        _fail("hub registry does not match the exact project and hub binding")
    return value


def _validate_planning(project: Project, value: dict) -> dict:
    legacy_fields = {
        "schemaVersion", "projectId", "projectPath", "hubThreadId", "creationToken",
        "state", "threadId", "clientThreadId", "reboundFromHubThreadId",
        "createdAt", "updatedAt",
    }
    current_fields = legacy_fields | {"generation", "continuations"}
    if set(value) == legacy_fields:
        value = dict(value)
        value["generation"] = 1
        value["continuations"] = []
    elif set(value) != current_fields:
        _fail("planning registry has an unknown schema")
    if value.get("schemaVersion") != 1:
        _fail("planning registry has an unknown schema")
    _opaque_identifier(value.get("projectId"), "planning projectId")
    _canonical_uuid(value.get("hubThreadId"), "planning hubThreadId")
    _canonical_uuid(value.get("creationToken"), "planning creationToken")
    if value.get("projectPath") != str(project.root):
        _fail("planning registry belongs to a different project path")
    state = value.get("state")
    thread_id = value.get("threadId")
    client_id = value.get("clientThreadId")
    rebound_from = value.get("reboundFromHubThreadId")
    if thread_id is not None:
        _canonical_uuid(thread_id, "planning threadId")
    if client_id is not None:
        _canonical_uuid(client_id, "planning clientThreadId")
    if rebound_from is not None:
        _canonical_uuid(rebound_from, "planning reboundFromHubThreadId")
    if state == "creating" and (thread_id is not None or client_id is not None):
        _fail("creating planning registry must not have an identity")
    if state == "queued" and (thread_id is not None or client_id is None):
        _fail("queued planning registry must have only clientThreadId")
    if state == "bound" and thread_id is None:
        _fail("bound planning registry must have threadId")
    if state not in {"creating", "queued", "bound"}:
        _fail("planning registry state is unknown")
    if not isinstance(value.get("createdAt"), str) or not isinstance(value.get("updatedAt"), str):
        _fail("planning registry timestamps are invalid")
    generation = value.get("generation")
    continuations = value.get("continuations")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        _fail("planning registry generation must be a positive integer")
    if not isinstance(continuations, list) or len(continuations) != generation - 1:
        _fail("planning registry continuation lineage does not match generation")
    previous = None
    seen_real_identities = set()
    rotation_tokens = set()
    continuation_fields = {
        "generation", "predecessorThreadId", "hubThreadId", "rotationRequest", "rotationToken",
        "intent", "threadId", "clientThreadId", "createdAt",
    }
    for expected_generation, continuation in enumerate(continuations, start=2):
        if not isinstance(continuation, dict) or set(continuation) != continuation_fields:
            _fail("planning continuation has an unknown schema")
        if continuation.get("generation") != expected_generation:
            _fail("planning continuation generations are not contiguous")
        predecessor = _canonical_uuid(
            continuation.get("predecessorThreadId"), "planning continuation predecessorThreadId"
        )
        seen_real_identities.add(predecessor)
        continuation_hub = _canonical_uuid(
            continuation.get("hubThreadId"), "planning continuation hubThreadId"
        )
        rotation_request = _opaque_identifier(
            continuation.get("rotationRequest"), "planning continuation rotationRequest"
        )
        expected_rotation_request = (
            "[codex-project-flow:execution:v3] "
            f"projectId={value['projectId']}; hubThreadId={continuation_hub}; "
            f"requestId={value['creationToken']}; predecessorThreadId={predecessor}; "
            f"generation={expected_generation}"
        )
        if rotation_request != expected_rotation_request and not _binding_historical_rotation(project, value, continuation):
            _fail("stored planning continuation rotationRequest is invalid")
        rotation_token = _canonical_uuid(
            continuation.get("rotationToken"), "planning continuation rotationToken"
        )
        if rotation_token in rotation_tokens:
            _fail("planning continuation rotationToken is duplicated")
        rotation_tokens.add(rotation_token)
        continuation_thread = continuation.get("threadId")
        continuation_client = continuation.get("clientThreadId")
        if continuation_thread is not None:
            _canonical_uuid(continuation_thread, "planning continuation threadId")
            if continuation_thread in seen_real_identities:
                _fail("planning continuation real identity creates a predecessor cycle")
        if continuation_client is not None:
            _canonical_uuid(continuation_client, "planning continuation clientThreadId")
        intent = continuation.get("intent")
        if intent == "real":
            if continuation_thread is None or continuation_client is not None:
                _fail("real planning continuation must have only threadId")
        elif intent == "queued":
            if continuation_client is None:
                _fail("queued planning continuation must retain clientThreadId")
        else:
            _fail("planning continuation intent is unknown")
        if not isinstance(continuation.get("createdAt"), str):
            _fail("planning continuation createdAt is invalid")
        if previous is not None:
            if previous.get("threadId") is None or predecessor != previous["threadId"]:
                _fail("planning continuation predecessor lineage is broken")
        previous = continuation
        if continuation_thread is not None:
            seen_real_identities.add(continuation_thread)
    if generation == 1:
        if continuations:
            raise AssertionError("generation-one planning registry has lineage")
    else:
        if state == "creating":
            _fail("continued planning registry cannot return to creating")
        last = continuations[-1]
        if client_id != last["clientThreadId"] or thread_id != last["threadId"]:
            _fail("current planning identity does not match continuation lineage")
        if state == "queued" and (last["intent"] != "queued" or last["threadId"] is not None):
            _fail("queued planning state does not match continuation intent")
    return value


def _planning_result(action: str, value: dict) -> dict:
    result = dict(value)
    result["action"] = action
    return result


def planning_begin(project: Project, project_id: str, hub_thread_id: str) -> dict:
    project_id = _opaque_identifier(project_id, "--project-id")
    hub_thread_id = _canonical_uuid(hub_thread_id, "--hub-thread-id")
    with _locked(project):
        _require_no_journal(project)
        _hub(project, project_id, hub_thread_id)
        current = _load_object(project.planning_path, "planning registry", missing_ok=True)
        if current is not None:
            current = _validate_planning(project, current)
            if current["projectId"] != project_id or current["hubThreadId"] != hub_thread_id:
                _fail("planning registry is bound to a different project or hub")
            action = "recover" if current["state"] == "creating" else "reuse"
            return _planning_result(action, current)
        now = _utc_now()
        value = {
            "schemaVersion": 1,
            "projectId": project_id,
            "projectPath": str(project.root),
            "hubThreadId": hub_thread_id,
            "creationToken": str(uuid.uuid4()),
            "state": "creating",
            "threadId": None,
            "clientThreadId": None,
            "reboundFromHubThreadId": None,
            "generation": 1,
            "continuations": [],
            "createdAt": now,
            "updatedAt": now,
        }
        _atomic_write(project.planning_path, (_json_line(value) + "\n").encode(), project.root)
        return _planning_result("create", value)


def planning_bind(
    project: Project, token: str, *, thread_id: str | None, client_thread_id: str | None
) -> dict:
    token = _canonical_uuid(token, "--token")
    if (thread_id is None) == (client_thread_id is None):
        _fail("planning-bind requires exactly one of --thread-id or --client-thread-id")
    if thread_id is not None:
        thread_id = _canonical_uuid(thread_id, "--thread-id")
    if client_thread_id is not None:
        client_thread_id = _canonical_uuid(client_thread_id, "--client-thread-id")
    with _locked(project):
        _require_no_journal(project)
        value = _validate_planning(
            project, _load_object(project.planning_path, "planning registry")
        )
        _hub(project, value["projectId"], value["hubThreadId"])
        if value["creationToken"] != token:
            _fail("planning creation token does not match")
        if value["state"] == "creating":
            value["threadId"] = thread_id
            value["clientThreadId"] = client_thread_id
            value["state"] = "bound" if thread_id else "queued"
            value["updatedAt"] = _utc_now()
            _atomic_write(project.planning_path, (_json_line(value) + "\n").encode(), project.root)
            return _planning_result("bound" if thread_id else "queued", value)
        if thread_id is not None and value["threadId"] == thread_id:
            return _planning_result("reuse", value)
        if client_thread_id is not None and value["clientThreadId"] == client_thread_id:
            return _planning_result("reuse", value)
        _fail("planning registry already has a different identity; refusing duplicate bind")


def planning_resolve(
    project: Project, token: str, client_thread_id: str, thread_id: str
) -> dict:
    token = _canonical_uuid(token, "--token")
    client_thread_id = _canonical_uuid(client_thread_id, "--client-thread-id")
    thread_id = _canonical_uuid(thread_id, "--thread-id")
    with _locked(project):
        _require_no_journal(project)
        value = _validate_planning(
            project, _load_object(project.planning_path, "planning registry")
        )
        _hub(project, value["projectId"], value["hubThreadId"])
        if value["creationToken"] != token:
            _fail("planning creation token does not match")
        if value["state"] == "bound" and value["clientThreadId"] == client_thread_id and value["threadId"] == thread_id:
            return _planning_result("reuse", value)
        if value["state"] != "queued" or value["clientThreadId"] != client_thread_id:
            _fail("planning-resolve requires the exact queued token and clientThreadId")
        if value["generation"] > 1:
            continuation = value["continuations"][-1]
            if (
                continuation["intent"] != "queued"
                or continuation["clientThreadId"] != client_thread_id
                or continuation["threadId"] is not None
            ):
                _fail("queued planning continuation does not match current identity")
            used_real_identities = {
                item["predecessorThreadId"] for item in value["continuations"]
            }
            used_real_identities.update(
                item["threadId"]
                for item in value["continuations"]
                if item["threadId"] is not None
            )
            if thread_id in used_real_identities:
                _fail("planning-resolve real identity would create a predecessor cycle")
            continuation["threadId"] = thread_id
        value["threadId"] = thread_id
        value["state"] = "bound"
        value["updatedAt"] = _utc_now()
        _atomic_write(project.planning_path, (_json_line(value) + "\n").encode(), project.root)
        return _planning_result("resolved", value)


def planning_continue(
    project: Project,
    token: str,
    expected_predecessor_thread_id: str,
    expected_generation: int,
    rotation_token: str,
    rotation_request: str,
    *,
    thread_id: str | None,
    client_thread_id: str | None,
) -> dict:
    token = _canonical_uuid(token, "--token")
    expected_predecessor_thread_id = _canonical_uuid(
        expected_predecessor_thread_id, "--expected-predecessor-thread-id"
    )
    if isinstance(expected_generation, bool) or expected_generation < 1:
        _fail("--expected-generation must be a positive integer")
    rotation_token = _canonical_uuid(rotation_token, "--rotation-token")
    rotation_request = _opaque_identifier(rotation_request, "--rotation-request")
    if (thread_id is None) == (client_thread_id is None):
        _fail("planning-continue requires exactly one of --thread-id or --client-thread-id")
    if thread_id is not None:
        thread_id = _canonical_uuid(thread_id, "--thread-id")
    if client_thread_id is not None:
        client_thread_id = _canonical_uuid(client_thread_id, "--client-thread-id")
    requested_identity = thread_id if thread_id is not None else client_thread_id
    if requested_identity == expected_predecessor_thread_id:
        _fail("planning successor identity must differ from its predecessor")
    with _locked(project):
        _require_no_journal(project)
        value = _validate_planning(
            project, _load_object(project.planning_path, "planning registry")
        )
        _hub(project, value["projectId"], value["hubThreadId"])
        if value["creationToken"] != token:
            _fail("planning creation token does not match")
        if value["generation"] == expected_generation + 1 and value["continuations"]:
            last = value["continuations"][-1]
            identity_matches = (
                last["threadId"] == thread_id
                if thread_id is not None
                else last["clientThreadId"] == client_thread_id
            )
            if (
                last["generation"] == expected_generation + 1
                and last["predecessorThreadId"] == expected_predecessor_thread_id
                and last["rotationRequest"] == rotation_request
                and last["rotationToken"] == rotation_token
                and last["intent"] == ("real" if thread_id is not None else "queued")
                and identity_matches
            ):
                return _planning_result("reuse", value)
        if value["generation"] != expected_generation:
            _fail("planning generation changed; refusing continuation")
        if value["state"] != "bound" or value["threadId"] != expected_predecessor_thread_id:
            _fail("planning continuation requires the exact current bound real predecessor")
        expected_rotation_request = (
            "[codex-project-flow:execution:v3] "
            f"projectId={value['projectId']}; hubThreadId={value['hubThreadId']}; "
            f"requestId={value['creationToken']}; "
            f"predecessorThreadId={expected_predecessor_thread_id}; "
            f"generation={expected_generation + 1}"
        )
        if rotation_request != expected_rotation_request:
            _fail("--rotation-request does not exactly match the current machine rotation.key")
        used_identities = {value["threadId"]}
        if value["clientThreadId"] is not None:
            used_identities.add(value["clientThreadId"])
        used_rotation_tokens = set()
        for continuation in value["continuations"]:
            used_identities.add(continuation["predecessorThreadId"])
            if continuation["threadId"] is not None:
                used_identities.add(continuation["threadId"])
            if continuation["clientThreadId"] is not None:
                used_identities.add(continuation["clientThreadId"])
            used_rotation_tokens.add(continuation["rotationToken"])
        if requested_identity in used_identities:
            _fail("planning successor identity was already used in this lineage")
        if rotation_token in used_rotation_tokens:
            _fail("planning rotation token was already used")
        now = _utc_now()
        successor_generation = expected_generation + 1
        continuation = {
            "generation": successor_generation,
            "predecessorThreadId": expected_predecessor_thread_id,
            "hubThreadId": value["hubThreadId"],
            "rotationRequest": rotation_request,
            "rotationToken": rotation_token,
            "intent": "real" if thread_id is not None else "queued",
            "threadId": thread_id,
            "clientThreadId": client_thread_id,
            "createdAt": now,
        }
        value["continuations"].append(continuation)
        value["generation"] = successor_generation
        value["state"] = "bound" if thread_id is not None else "queued"
        value["threadId"] = thread_id
        value["clientThreadId"] = client_thread_id
        value["updatedAt"] = now
        _atomic_write(project.planning_path, (_json_line(value) + "\n").encode(), project.root)
        return _planning_result("continued", value)


def planning_rebind(
    project: Project, token: str, expected_old_hub_thread_id: str, hub_thread_id: str
) -> dict:
    token = _canonical_uuid(token, "--token")
    expected_old_hub_thread_id = _canonical_uuid(
        expected_old_hub_thread_id, "--expected-old-hub-thread-id"
    )
    hub_thread_id = _canonical_uuid(hub_thread_id, "--hub-thread-id")
    if expected_old_hub_thread_id == hub_thread_id:
        _fail("planning-rebind requires different old and new hub thread IDs")
    with _locked(project):
        _require_no_journal(project)
        value = _validate_planning(
            project, _load_object(project.planning_path, "planning registry")
        )
        if value["creationToken"] != token:
            _fail("planning creation token does not match")
        _hub(project, value["projectId"], hub_thread_id)
        if value["hubThreadId"] == hub_thread_id:
            if value["reboundFromHubThreadId"] != expected_old_hub_thread_id:
                _fail("planning registry was not rebound from the expected old hub")
            return _planning_result("reuse", value)
        if value["hubThreadId"] != expected_old_hub_thread_id:
            _fail("planning registry does not match the expected old hub")
        identity = (
            value["creationToken"], value["threadId"], value["clientThreadId"], value["state"]
        )
        value["hubThreadId"] = hub_thread_id
        value["reboundFromHubThreadId"] = expected_old_hub_thread_id
        value["updatedAt"] = _utc_now()
        if identity != (
            value["creationToken"], value["threadId"], value["clientThreadId"], value["state"]
        ):
            raise AssertionError("planning identity changed during rebind")
        _atomic_write(project.planning_path, (_json_line(value) + "\n").encode(), project.root)
        return _planning_result("rebound", value)


def _refresh_path(project: Project) -> Path:
    return project.root / CONTROL / "upgrade-hub.json"


def _refresh_read(project: Project, *, missing_ok: bool = False) -> dict | None:
    value = _load_object(_refresh_path(project), "upgrade hub intent", missing_ok=missing_ok)
    if value is None:
        return None
    fields = {"schemaVersion", "projectId", "projectPath", "requestId", "claimId",
              "upgradeThreadId", "oldHubThreadId", "oldRegistryToken", "targetVersion",
              "ownerId", "creationToken", "state", "threadId", "clientThreadId",
              "planningIdentity", "createdAt", "updatedAt"}
    if set(value) != fields or value.get("schemaVersion") != 1:
        _fail("upgrade hub intent has an unknown schema")
    if value.get("projectPath") != str(project.root):
        _fail("upgrade hub intent belongs to another project path")
    _opaque_identifier(value["projectId"], "refresh projectId")
    for field in ("requestId", "claimId", "upgradeThreadId", "oldHubThreadId", "ownerId", "creationToken"):
        _canonical_uuid(value[field], "refresh " + field)
    if not isinstance(value["oldRegistryToken"], str) or not HASH_RE.fullmatch(value["oldRegistryToken"]):
        _fail("refresh registry token is invalid")
    if not isinstance(value["targetVersion"], str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value["targetVersion"]):
        _fail("refresh target version is invalid")
    state = value["state"]
    if state not in {"creating", "queued", "bound", "committed", "retired", "complete"}:
        _fail("refresh state is invalid")
    for field in ("threadId", "clientThreadId"):
        if value[field] is not None:
            _canonical_uuid(value[field], "refresh " + field)
            if value[field] in (value["oldHubThreadId"], value["upgradeThreadId"]):
                _fail("new hub must differ from old hub and upgrade task")
    if state == "creating" and (value["threadId"] is not None or value["clientThreadId"] is not None):
        _fail("creating refresh has an identity")
    if state == "queued" and (value["threadId"] is not None or value["clientThreadId"] is None):
        _fail("queued refresh requires only client identity")
    if state not in {"creating", "queued"} and value["threadId"] is None:
        _fail("bound refresh requires real identity")
    for field in ("createdAt", "updatedAt"):
        _opaque_identifier(value[field], "refresh " + field)
    if value["planningIdentity"] is not None and not isinstance(value["planningIdentity"], dict):
        _fail("refresh planning identity is invalid")
    return value


def _refresh_save(project: Project, value: dict, action: str) -> dict:
    value["updatedAt"] = _utc_now()
    _atomic_write(_refresh_path(project), (_json_line(value) + "\n").encode(), project.root)
    return _planning_result(action, value)


def _planning_identity(project: Project) -> dict | None:
    value = _load_object(project.planning_path, "planning registry", missing_ok=True)
    if value is None:
        return None
    value = _validate_planning(project, value)
    if value["state"] == "creating":
        _fail("resolve the original creating planning identity before hub refresh")
    return {key: item for key, item in value.items()
            if key not in {"hubThreadId", "reboundFromHubThreadId", "updatedAt"}}


def _refresh_hub(project: Project, value: dict, *, committed: bool = False) -> dict:
    expected = value["threadId"] if committed else value["oldHubThreadId"]
    hub = _hub(project, value["projectId"], expected)
    if not committed:
        raw = _read_bytes(project.root / CONTROL / "hub.json", "hub registry")
        if _sha(raw) != value["oldRegistryToken"]:
            _fail("old hub registry token changed; refusing refresh")
    return hub


def upgrade_hub_begin(project: Project, project_id: str, request_id: str, claim_id: str,
                      upgrade_thread_id: str, old_hub_thread_id: str,
                      old_registry_token: str, target_version: str) -> dict:
    supplied = {"projectId": _opaque_identifier(project_id, "--project-id"),
                "requestId": _canonical_uuid(request_id, "--request-id"),
                "claimId": _canonical_uuid(claim_id, "--claim-id"),
                "upgradeThreadId": _canonical_uuid(upgrade_thread_id, "--upgrade-thread-id"),
                "oldHubThreadId": _canonical_uuid(old_hub_thread_id, "--old-hub-thread-id"),
                "oldRegistryToken": old_registry_token, "targetVersion": target_version}
    if not HASH_RE.fullmatch(old_registry_token):
        _fail("--old-registry-token must be the exact engine sha256:<64 hex> registry token")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", target_version):
        _fail("--target-version must be an exact release version")
    if upgrade_thread_id == old_hub_thread_id:
        _fail("upgrade task must differ from old permanent hub")
    with _locked(project):
        _require_no_journal(project)
        current = _refresh_read(project, missing_ok=True)
        if current is not None and all(current[key] == item for key, item in supplied.items()):
            _refresh_hub(project, current, committed=current["state"] in {"committed", "retired", "complete"})
            return _planning_result("recover" if current["state"] == "creating" else "reuse", current)
        if current is not None and current["state"] != "complete":
            _fail("another upgrade hub intent is unresolved; refusing another create")
        _refresh_hub(project, supplied)
        planning = _planning_identity(project)
        if planning is not None:
            original = _validate_planning(project, _load_object(project.planning_path, "planning registry"))
            if original["hubThreadId"] != old_hub_thread_id or original["projectId"] != project_id:
                _fail("planning registry is not bound to exact old hub")
        now = _utc_now()
        value = dict(supplied, schemaVersion=1, projectPath=str(project.root),
                     ownerId=str(uuid.uuid4()), creationToken=str(uuid.uuid4()), state="creating",
                     threadId=None, clientThreadId=None, planningIdentity=planning,
                     createdAt=now, updatedAt=now)
        return _refresh_save(project, value, "create")


def upgrade_hub_bind(project: Project, token: str, *, thread_id: str | None,
                     client_thread_id: str | None, resolve: bool = False) -> dict:
    token = _canonical_uuid(token, "--token")
    if resolve:
        if thread_id is None or client_thread_id is None:
            _fail("upgrade-hub-resolve requires both exact identities")
    elif (thread_id is None) == (client_thread_id is None):
        _fail("upgrade-hub-bind requires exactly one identity")
    for label, item in (("--thread-id", thread_id), ("--client-thread-id", client_thread_id)):
        if item is not None:
            _canonical_uuid(item, label)
    with _locked(project):
        _require_no_journal(project)
        value = _refresh_read(project)
        if value["creationToken"] != token:
            _fail("refresh creation token does not match")
        _refresh_hub(project, value, committed=value["state"] in {"committed", "retired", "complete"})
        if thread_id in (value["oldHubThreadId"], value["upgradeThreadId"]) or client_thread_id in (value["oldHubThreadId"], value["upgradeThreadId"]):
            _fail("new hub must differ from old hub and upgrade task")
        if resolve:
            if value["clientThreadId"] != client_thread_id:
                _fail("queued refresh client identity changed")
            if value["threadId"] == thread_id:
                return _planning_result("reuse", value)
            if value["state"] != "queued":
                _fail("refresh is not the exact queued identity")
        elif value["state"] != "creating":
            if ((thread_id is not None and value["threadId"] == thread_id) or
                    (client_thread_id is not None and value["clientThreadId"] == client_thread_id)):
                return _planning_result("reuse", value)
            _fail("refresh already has another identity; refusing duplicate bind")
        value["threadId"] = thread_id
        value["clientThreadId"] = client_thread_id
        value["state"] = "bound" if thread_id is not None else "queued"
        return _refresh_save(project, value, "resolved" if resolve else value["state"])


def upgrade_hub_stage(project: Project, token: str, stage: str, confirmed: bool) -> dict:
    token = _canonical_uuid(token, "--token")
    if not confirmed:
        _fail("refresh stage requires caller-verified exact native mutation evidence")
    with _locked(project):
        _require_no_journal(project)
        value = _refresh_read(project)
        if value["creationToken"] != token:
            _fail("refresh creation token does not match")
        _refresh_hub(project, value, committed=True)
        if stage not in {"committed", "retired", "complete"}:
            _fail("unknown refresh stage")
        order = {"bound": 0, "committed": 1, "retired": 2, "complete": 3}
        if value["state"] not in order or order[stage] > order[value["state"]] + 1:
            _fail("refresh stages must progress in order")
        if stage == "complete":
            lock = project.root / CONTROL / "bootstrap.lock"
            if lock.exists() or lock.is_symlink():
                _fail("release the exact bootstrap replacement lock before completing refresh")
            if _planning_identity(project) != value["planningIdentity"]:
                _fail("planning identity or lineage changed during hub refresh")
            if value["planningIdentity"] is not None:
                planning = _validate_planning(project, _load_object(project.planning_path, "planning registry"))
                if planning["hubThreadId"] != value["threadId"] or planning["reboundFromHubThreadId"] != value["oldHubThreadId"]:
                    _fail("planning identity was not rebound from exact old hub")
        if order[stage] <= order[value["state"]]:
            return _planning_result("reuse", value)
        value["state"] = stage
        return _refresh_save(project, value, stage)


def read_memory(project: Project) -> dict:
    with _locked(project):
        _require_no_journal(project)
        plan = _read_bytes(project.plan_path, "project plan")
        state = _read_bytes(project.state_path, "project state")
        plan_text = _decode(plan, "project plan")
        state_text = _decode(state, "project state")
        plan_format_supported = True
        plan_warning = None
        try:
            _plan_details(plan_text, exact_sections=True)
        except MemoryError as exc:
            plan_format_supported = False
            plan_warning = (
                "project plan is preserved as raw Markdown but its format is unsupported: "
                f"{exc}; use save-plan with explicit human confirmation to normalize it"
            )
        _validate_state(state_text)
        planning = _load_object(project.planning_path, "planning registry", missing_ok=True)
        planning_status = {"bindingMismatch": False, "warning": None}
        if planning is not None:
            planning = _validate_planning(project, planning)
            hub = _current_hub(project)
            if hub["projectId"] != planning["projectId"] or hub["threadId"] != planning["hubThreadId"]:
                planning_status = {
                    "bindingMismatch": True,
                    "warning": (
                        "planning registry does not match the current hub; preserve its identity "
                        "and use planning-rebind only after a formally completed hub replacement"
                    ),
                }
        return {
            "plan": {"path": project.plan_rel.as_posix(), "sha256": _sha(plan), "content": plan_text},
            "state": {"path": project.state_rel.as_posix(), "sha256": _sha(state), "content": state_text},
            "planFormatSupported": plan_format_supported,
            "planWarning": plan_warning,
            "planning": planning,
            "planningStatus": planning_status,
        }


def save_state(project: Project, state_file: str, expected_state: str) -> dict:
    _assert_hash(expected_state, "--expected-state")
    source = _input_bytes(state_file, "state input file")
    _validate_state(_decode(source, "state input file"))
    with _locked(project):
        _require_no_journal(project)
        current = _read_bytes(project.state_path, "project state")
        if _sha(current) != expected_state:
            _fail("project state hash conflict; zero files were written")
        if source != current:
            _atomic_write(project.state_path, source, project.root)
        return {
            "saved": source != current,
            "state": {"path": project.state_rel.as_posix(), "sha256": _sha(source)},
        }


def _input_bytes(value: str, label: str) -> bytes:
    supplied = Path(os.path.abspath(value))
    _check_chain(supplied, final_kind="file")
    return _read_bytes(Path(os.path.realpath(supplied)), label)


def save_plan(
    project: Project,
    plan_file: str,
    state_file: str,
    user_confirmation: str,
    expected_plan: str,
    expected_state: str,
) -> dict:
    _assert_hash(expected_plan, "--expected-plan")
    _assert_hash(expected_state, "--expected-state")
    if not user_confirmation.strip():
        _fail("--user-confirmation must contain the exact, non-empty human confirmation text")
    candidate_plan_text = _decode(_input_bytes(plan_file, "plan input file"), "plan input file")
    _plan_details(candidate_plan_text, exact_sections=True)
    candidate_plan_text = _derive_progress(candidate_plan_text, exact_sections=True)
    candidate_details = _plan_details(candidate_plan_text, exact_sections=True)
    candidate_plan = candidate_plan_text.encode("utf-8")
    candidate_state = _input_bytes(state_file, "state input file")
    _validate_state(_decode(candidate_state, "state input file"))
    with _locked(project):
        _require_no_journal(project)
        old_plan = _read_bytes(project.plan_path, "project plan")
        old_state = _read_bytes(project.state_path, "project state")
        if _sha(old_plan) != expected_plan or _sha(old_state) != expected_state:
            _fail("project plan or state hash conflict; zero files were written")
        try:
            old_details = _plan_details(_decode(old_plan, "project plan"), exact_sections=True)
        except MemoryError:
            old_details = None
        candidate_accepted = {
            step["id"]: step["content"]
            for step in candidate_details["steps"]
            if step["accepted"]
        }
        if old_details is None:
            if candidate_accepted:
                _fail("normalized candidate cannot infer accepted steps from an unsupported legacy plan")
        else:
            old_accepted = {
                step["id"]: step["content"]
                for step in old_details["steps"]
                if step["accepted"]
            }
            if candidate_accepted != old_accepted:
                _fail(
                    "candidate must preserve every accepted step ID, content, and checked state "
                    "and must not add newly checked steps"
                )
        changed = candidate_plan != old_plan or candidate_state != old_state
        if changed:
            _pair_write(project, candidate_plan, candidate_state, old_plan, old_state)
        return {
            "saved": changed,
            "confirmationAuthority": "caller-supplied-not-authenticated",
            "planSha256": _sha(candidate_plan),
            "stateSha256": _sha(candidate_state),
            "planFormatSupported": True,
        }


def accept_step(
    project: Project, step_id: str, acceptance: str, expected_plan: str, expected_state: str
) -> dict:
    _assert_hash(expected_plan, "--expected-plan")
    _assert_hash(expected_state, "--expected-state")
    with _locked(project):
        _require_no_journal(project)
        old_plan = _read_bytes(project.plan_path, "project plan")
        old_state = _read_bytes(project.state_path, "project state")
        if _sha(old_plan) != expected_plan or _sha(old_state) != expected_state:
            _fail("project plan or state hash conflict; zero files were written")
        new_plan_text, was_checked = _accept_step(_decode(old_plan, "project plan"), step_id)
        new_state_text, had_record = _record_acceptance(
            _decode(old_state, "project state"), step_id, acceptance
        )
        new_plan = new_plan_text.encode("utf-8")
        new_state = new_state_text.encode("utf-8")
        changed = new_plan != old_plan or new_state != old_state
        if changed:
            _pair_write(project, new_plan, new_state, old_plan, old_state)
        return {
            "accepted": True,
            "changed": changed,
            "alreadyAccepted": was_checked and had_record,
            "step": step_id,
            "acceptanceAuthority": "caller-supplied-not-authenticated",
            "planSha256": _sha(new_plan),
            "stateSha256": _sha(new_state),
        }


RESUME_REL = ".project-flow/resume.json"
RESUME_RULE_PATHS = (
    "AGENTS.md", ".agents/workflow.json", ".agents/WORKFLOW_PROTOCOL.md",
    ".agents/skills/project-workflow-manager/SKILL.md",
    ".agents/skills/project-workflow-manager/scripts/project-memory.py",
)
RESUME_RECORD_FIELDS = {
    "threadId", "role", "requestId", "generation", "scopeRef", "checkpointRef",
    "approvalRefs", "state",
}
RESUME_STORED_FIELDS = RESUME_RECORD_FIELDS | {
    "targetVersion", "rulesFingerprint", "upgradeRequestId", "restoreState", "evidence", "history",
}
RESUME_CHECKS = {"identity", "workspace", "barrier", "capacity", "approval"}
RESUME_HISTORY_FIELDS = {"targetVersion", "rulesFingerprint", "upgradeRequestId", "restoreState", "evidence", "checkpointRef", "state"}
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?\Z")


def _resume_reference(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        _fail(f"{label} must be a non-empty reference of at most 512 characters")
    if any(unicodedata.category(c).startswith("C") for c in value):
        _fail(f"{label} must not contain control characters or document text")
    return value


def _resume_references(value: object, label: str, *, required: bool = False) -> list:
    if not isinstance(value, list) or len(value) > 32 or (required and not value):
        _fail(f"{label} must be a bounded list of evidence references")
    for item in value:
        _resume_reference(item, label)
    if len(set(value)) != len(value):
        _fail(f"{label} contains duplicate references")
    return value


def _resume_json(path: Path, label: str) -> dict:
    raw = _read_bytes(path, label)
    if len(raw) > 512 * 1024:
        _fail(f"{label} exceeds the metadata size limit")
    try:
        value = json.loads(_decode(raw, label))
    except json.JSONDecodeError as exc:
        _fail(f"{label} is invalid JSON: {exc}")
    if not isinstance(value, dict):
        _fail(f"{label} must be an object")
    return value


def _resume_rules(project: Project) -> dict:
    manifest = _load_object(project._path(PurePosixPath(".project-flow/manifest.json")), "installed manifest")
    version = manifest.get("workflow_version")
    if manifest.get("schema_version") != 1 or not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        _fail("installed manifest has no valid workflow_version")
    hashes = {}
    for relative in RESUME_RULE_PATHS:
        path = project._path(PurePosixPath(relative))
        hashes[relative] = _sha(_read_bytes(path, "current recovery rule"))
    fingerprint = _sha(_json_line({"version": version, "rules": hashes}).encode("utf-8"))
    return {"targetVersion": version, "rulesFingerprint": fingerprint}


def _resume_validate_record(value: object, *, stored: bool = False) -> dict:
    fields = RESUME_STORED_FIELDS if stored else RESUME_RECORD_FIELDS
    if not isinstance(value, dict) or set(value) != fields:
        _fail("recovery record has an unknown schema")
    _canonical_uuid(value["threadId"], "recovery threadId")
    _canonical_uuid(value["requestId"], "recovery requestId")
    if not isinstance(value["role"], str) or value["role"] not in {"planning", "execution"}:
        _fail("recovery role must be planning or execution")
    if type(value["generation"]) is not int or value["generation"] < 1:
        _fail("recovery generation must be a positive integer")
    if not isinstance(value["state"], str) or value["state"] not in {"paused_archived", "waiting"}:
        _fail("only unfinished paused or waiting tasks may be registered for recovery")
    for field in ("scopeRef", "checkpointRef"):
        _resume_reference(value[field], "recovery " + field)
    _resume_references(value["approvalRefs"], "recovery approvalRefs")
    if stored:
        if not isinstance(value["targetVersion"], str) or not VERSION_RE.fullmatch(value["targetVersion"]):
            _fail("recovery targetVersion is invalid")
        _assert_hash(value["rulesFingerprint"], "recovery rulesFingerprint")
        _canonical_uuid(value["upgradeRequestId"], "recovery upgradeRequestId")
        if value["restoreState"] not in {"pending", "verified", "review_required"}:
            _fail("recovery restoreState is invalid")
        if not isinstance(value["history"], list) or len(value["history"]) > 100:
            _fail("recovery history must be a bounded list")
        for historical in value["history"]:
            if not isinstance(historical, dict) or set(historical) != RESUME_HISTORY_FIELDS:
                _fail("recovery history has an unknown schema")
            if not isinstance(historical["targetVersion"], str) or not VERSION_RE.fullmatch(historical["targetVersion"]):
                _fail("recovery history version is invalid")
            _assert_hash(historical["rulesFingerprint"], "recovery history fingerprint")
            _canonical_uuid(historical["upgradeRequestId"], "recovery history upgrade request")
            if historical["restoreState"] not in {"pending", "verified", "review_required"}:
                _fail("recovery history state is invalid")
            if historical["state"] not in {"paused_archived", "waiting"}:
                _fail("recovery history task state is invalid")
            _resume_reference(historical["checkpointRef"], "historical recovery checkpoint")
            _resume_validate_evidence(historical["evidence"], historical["restoreState"])
        _resume_validate_evidence(value["evidence"], value["restoreState"])
    return value


def _resume_validate_evidence(value: object, state: str) -> None:
    if state == "pending":
        if value is not None:
            _fail("pending recovery must not contain verification evidence")
        return
    if not isinstance(value, dict) or set(value) != {"targetVersion", "rulesFingerprint", "checks", "approvalState", "approvalRefs", "evidenceRefs", "recordedAt", "authority"}:
        _fail("recovery evidence has an unknown schema")
    if not isinstance(value["targetVersion"], str) or not VERSION_RE.fullmatch(value["targetVersion"]):
        _fail("recovery evidence target version is invalid")
    _assert_hash(value["rulesFingerprint"], "recovery evidence fingerprint")
    if not isinstance(value["checks"], dict) or set(value["checks"]) != RESUME_CHECKS or not all(v is True for v in value["checks"].values()):
        _fail("all recovery checks need explicit caller attestations")
    if not isinstance(value["approvalState"], str) or value["approvalState"] not in {"valid", "review_required", "not_applicable"}:
        _fail("recovery approvalState is invalid")
    if (state == "review_required") != (value["approvalState"] == "review_required"):
        _fail("recovery evidence does not match its review state")
    _resume_references(value["evidenceRefs"], "recovery evidenceRefs", required=True)
    _resume_references(value["approvalRefs"], "recovery new approvalRefs")
    if value["authority"] != "caller-supplied-not-authenticated":
        _fail("recovery helper cannot authenticate native or human evidence")
    _resume_reference(value["recordedAt"], "recovery evidence timestamp")


def _resume_current(project: Project) -> tuple[dict | None, str]:
    path = project._path(PurePosixPath(RESUME_REL))
    raw = _read_bytes(path, "recovery registry", missing_ok=True)
    if raw is None:
        return None, "missing"
    if len(raw) > 512 * 1024:
        _fail("recovery registry exceeds the metadata size limit")
    value = _resume_json(path, "recovery registry")
    if set(value) != {"schemaVersion", "projectId", "projectPath", "records", "createdAt", "updatedAt"} or value.get("schemaVersion") != 1:
        _fail("recovery registry has an unknown schema")
    hub = _current_hub(project)
    if value["projectId"] != hub["projectId"] or value["projectPath"] != str(project.root):
        _fail("recovery registry does not match the exact saved project")
    if not isinstance(value["records"], list) or len(value["records"]) > 100:
        _fail("recovery registry records must be a bounded list")
    seen = set()
    requests = set()
    for record in value["records"]:
        _resume_validate_record(record, stored=True)
        if record["threadId"] in seen:
            _fail("recovery registry has duplicate task identities")
        seen.add(record["threadId"])
        key = (record["role"], record["requestId"], record["generation"])
        if key in requests:
            _fail("recovery registry has multiple tasks for the same request generation")
        requests.add(key)
    return value, _sha(raw)


def _resume_expected(actual: str, expected: str) -> None:
    if expected != "missing":
        _assert_hash(expected, "--expected-resume")
    if actual != expected:
        _fail("Recovery registry changed; reread and merge before saving")


def resume_read(project: Project) -> dict:
    with _locked(project):
        _require_no_journal(project)
        value, digest = _resume_current(project)
        rules = _resume_rules(project)
        effective = {}
        for record in (value or {}).get("records", []):
            same_rules = all(record[field] == rules[field] for field in rules)
            effective[record["threadId"]] = record["restoreState"] if same_rules else "stale"
        return {"registry": value, "sha256": digest, "effectiveStates": effective, **rules}


def resume_register(project: Project, records_file: str, expected: str) -> dict:
    supplied = _resume_json(Path(os.path.abspath(records_file)), "recovery registration input")
    if set(supplied) != {"schemaVersion", "projectId", "projectPath", "upgradeRequestId", "records"} or supplied["schemaVersion"] != 1:
        _fail("recovery registration input has an unknown schema")
    _opaque_identifier(supplied["projectId"], "recovery projectId")
    _canonical_uuid(supplied["upgradeRequestId"], "recovery upgradeRequestId")
    if supplied["projectPath"] != str(project.root):
        _fail("recovery registration belongs to another project path")
    if not isinstance(supplied["records"], list) or len(supplied["records"]) > 100:
        _fail("recovery registration records must be a bounded list")
    incoming = {}
    for record in supplied["records"]:
        _resume_validate_record(record)
        if record["threadId"] in incoming:
            _fail("recovery input contains duplicate task identities")
        incoming[record["threadId"]] = record
    with _locked(project):
        _require_no_journal(project)
        hub = _current_hub(project)
        if hub["projectId"] != supplied["projectId"]:
            _fail("recovery registration does not match native project binding")
        if hub["threadId"] in incoming:
            _fail("permanent hub is not a recoverable execution task")
        current, digest = _resume_current(project)
        _resume_expected(digest, expected)
        rules = _resume_rules(project)
        records = {item["threadId"]: dict(item) for item in (current or {}).get("records", [])}
        changed = False
        for identifier, record in incoming.items():
            previous = records.get(identifier)
            if previous is not None:
                for field in ("role", "requestId", "generation", "scopeRef", "approvalRefs"):
                    if previous[field] != record[field]:
                        _fail("Recovery registration cannot change original identity, scope, generation or approval references")
                if all(previous[field] == record[field] for field in RESUME_RECORD_FIELDS) and all(previous[field] == rules[field] for field in rules) and previous["upgradeRequestId"] == supplied["upgradeRequestId"]:
                    continue
                history = list(previous["history"])
                history.append({field: previous[field] for field in RESUME_HISTORY_FIELDS})
            else:
                history = []
            if len(history) > 100:
                _fail("Recovery history limit reached; preserve history and resolve explicitly")
            records[identifier] = dict(record, **rules, upgradeRequestId=supplied["upgradeRequestId"], restoreState="pending", evidence=None, history=history)
            changed = True
        if len(records) > 100:
            _fail("Recovery registry task limit reached")
        request_bindings = [(item["role"], item["requestId"], item["generation"]) for item in records.values()]
        if len(set(request_bindings)) != len(request_bindings):
            _fail("Recovery registration cannot bind multiple tasks to the same request generation")
        if not changed and current is not None:
            return {"registered": True, "changed": False, "sha256": digest, "records": len(records), **rules}
        now = _utc_now()
        value = {"schemaVersion": 1, "projectId": supplied["projectId"], "projectPath": str(project.root), "records": list(records.values()), "createdAt": (current or {}).get("createdAt", now), "updatedAt": now}
        raw = (_json_line(value) + "\n").encode("utf-8")
        if len(raw) > 512 * 1024:
            _fail("recovery registry exceeds the metadata size limit")
        if _resume_rules(project) != rules:
            _fail("Recovery rules changed during registration; reread and retry")
        _resume_expected(_resume_current(project)[1], digest)
        _atomic_write(project._path(PurePosixPath(RESUME_REL)), raw, project.root)
        return {"registered": True, "changed": True, "sha256": _sha(raw), "records": len(records), **rules}


def resume_verify(project: Project, thread_id: str, evidence_file: str, expected: str) -> dict:
    _canonical_uuid(thread_id, "--thread-id")
    evidence = _resume_json(Path(os.path.abspath(evidence_file)), "recovery verification input")
    required = {"targetVersion", "rulesFingerprint", "checks", "approvalState", "evidenceRefs"}
    if set(evidence) not in (required, required | {"approvalRefs"}):
        _fail("recovery verification input has an unknown schema")
    evidence.setdefault("approvalRefs", [])
    evidence = dict(evidence, recordedAt=_utc_now(), authority="caller-supplied-not-authenticated")
    state = "review_required" if evidence["approvalState"] == "review_required" else "verified"
    _resume_validate_evidence(evidence, state)
    with _locked(project):
        _require_no_journal(project)
        value, digest = _resume_current(project)
        _resume_expected(digest, expected)
        if value is None:
            _fail("No recovery registry exists; verify exact identity before registration")
        record = next((item for item in value["records"] if item["threadId"] == thread_id), None)
        if record is None:
            _fail("Exact task is not registered for recovery")
        rules = _resume_rules(project)
        if evidence["targetVersion"] != rules["targetVersion"] or record["targetVersion"] != rules["targetVersion"]:
            _fail("Recovery target version changed; register the current upgrade and repeat recovery checks")
        if evidence["rulesFingerprint"] != rules["rulesFingerprint"]:
            _fail("Recovery rules changed; repeat checks using the current rules fingerprint")
        if evidence["approvalState"] == "valid" and not (record["approvalRefs"] or evidence["approvalRefs"]):
            _fail("Valid approval requires preserved human-approval evidence references")
        if record["role"] == "execution" and evidence["approvalState"] == "not_applicable":
            _fail("Execution recovery needs approval verification or review_required")
        if record["restoreState"] == state and record["evidence"] is not None:
            previous = {key: val for key, val in record["evidence"].items() if key != "recordedAt"}
            fresh = {key: val for key, val in evidence.items() if key != "recordedAt"}
            if previous == fresh:
                return {"checksRecorded": True, "verified": state == "verified", "requiresReview": state == "review_required", "changed": False, "restoreState": state, "sha256": digest, "authority": evidence["authority"]}
        if record["evidence"] is not None or record["rulesFingerprint"] != rules["rulesFingerprint"]:
            if len(record["history"]) >= 100:
                _fail("Recovery history limit reached; preserve evidence and resolve explicitly")
            record["history"].append({field: record[field] for field in RESUME_HISTORY_FIELDS})
        record["rulesFingerprint"] = rules["rulesFingerprint"]
        record["restoreState"] = state
        record["evidence"] = evidence
        value["updatedAt"] = _utc_now()
        raw = (_json_line(value) + "\n").encode("utf-8")
        if len(raw) > 512 * 1024:
            _fail("recovery registry exceeds the metadata size limit")
        if _resume_rules(project) != rules:
            _fail("Recovery rules changed during verification; reread and repeat checks")
        _resume_expected(_resume_current(project)[1], digest)
        _atomic_write(project._path(PurePosixPath(RESUME_REL)), raw, project.root)
        return {"checksRecorded": True, "verified": state == "verified", "requiresReview": state == "review_required", "changed": True, "restoreState": state, "sha256": _sha(raw), "authority": evidence["authority"]}


def _binding_path(project: Project, relative: str) -> Path:
    return project._path(_safe_relative(relative, "project binding path"))


def _binding_gate(project: Project) -> None:
    # lexists also closes the gate for broken links and malformed journals.
    if os.path.lexists(project.root / BINDING_JOURNAL):
        _fail("Project binding migration is pending; use project-binding-read/resume")


def _binding_bytes(project: Project, relative: str) -> bytes | None:
    return _read_bytes(_binding_path(project, relative), relative, missing_ok=True)


def _binding_hash(raw: bytes | None) -> str:
    return "missing" if raw is None else _sha(raw)


def _binding_json(raw: bytes, label: str) -> dict:
    try:
        value = json.loads(_decode(raw, label))
    except (ValueError, TypeError) as exc:
        _fail(f"Invalid {label}: {exc}")
    if not isinstance(value, dict):
        _fail(f"{label} must be an object")
    return value


def _binding_blob(raw: bytes | None) -> str | None:
    return None if raw is None else base64.b64encode(raw).decode("ascii")


def _binding_unblob(value: object) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _fail("Invalid binding snapshot")
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        _fail(f"Invalid binding snapshot: {exc}")


def _binding_history_path(migration_id: str) -> str:
    return f".project-flow/project-binding-history/{migration_id}.json"


def _binding_registry(project: Project) -> tuple[dict | None, list[dict]]:
    raw = _binding_bytes(project, BINDING_INDEX)
    if raw is None:
        return None, []
    value = _binding_json(raw, "binding registry")
    if set(value) != {"schemaVersion", "projectPath", "projectId", "records"} or value["schemaVersion"] != 1:
        _fail("Unknown project binding registry schema")
    if value["projectPath"] != str(project.root) or not isinstance(value["records"], list) or not 0 < len(value["records"]) <= 100:
        _fail("Invalid project binding registry path or chain")
    _opaque_identifier(value["projectId"], "binding projectId")
    records = []
    previous_hash = "missing"
    previous_project = None
    seen_ids = set()
    for pointer in value["records"]:
        if not isinstance(pointer, dict) or set(pointer) != {"migrationId", "sha256"}:
            _fail("Invalid project binding history pointer")
        migration_id = _canonical_uuid(pointer["migrationId"], "migrationId")
        _assert_hash(pointer["sha256"], "history sha256")
        record_raw = _binding_bytes(project, _binding_history_path(migration_id))
        if record_raw is None or _sha(record_raw) != pointer["sha256"]:
            _fail("Project binding history is missing or changed")
        record = _binding_json(record_raw, "binding history")
        _binding_validate_record(project, record)
        for snapshot in record["files"]:
            if snapshot["path"] == BINDING_FILES["upgradeHub"]:
                archive = f".project-flow/project-binding-history/{migration_id}.upgrade-hub.json"
                if _binding_bytes(project, archive) != _binding_unblob(snapshot["before"]):
                    _fail("Immutable historical hub intent archive is missing or changed")
        if record["migrationId"] != migration_id or record["previousRecordHash"] != previous_hash:
            _fail("Project binding history chain is broken")
        if previous_project is not None and record["oldProjectId"] != previous_project:
            _fail("Project binding identity chain is broken")
        if record["oldProjectId"] == record["newProjectId"] or record["newProjectId"] in seen_ids:
            _fail("Project binding identity chain contains a cycle")
        seen_ids.add(record["oldProjectId"])
        seen_ids.add(record["newProjectId"])
        previous_project = record["newProjectId"]
        previous_hash = pointer["sha256"]
        records.append(record)
    if previous_project != value["projectId"]:
        _fail("Project binding current identity does not match history")
    return value, records


def _binding_historical_rotation(project: Project, planning: dict, continuation: dict) -> bool:
    registry, records = _binding_registry(project)
    if registry is None or registry["projectId"] != planning["projectId"]:
        return False
    immutable = ("generation", "predecessorThreadId", "hubThreadId", "rotationRequest", "rotationToken", "intent", "clientThreadId")
    for record in records:
        snapshot = next((item for item in record["files"] if item["path"] == BINDING_FILES["planning"]), None)
        if snapshot is None or snapshot["before"] is None:
            continue
        original = _binding_json(_binding_unblob(snapshot["before"]), "historical planning")
        if original["creationToken"] != planning["creationToken"]:
            continue
        for old in original.get("continuations", []):
            if all(old.get(key) == continuation.get(key) for key in immutable) and (old.get("threadId") is None or old["threadId"] == continuation.get("threadId")):
                return True
    return False


def _binding_validate_input(project: Project, supplied: dict) -> None:
    fields = {"schemaVersion", "migrationId", "ownerId", "projectPath", "oldProjectId", "newProjectId", "hubThreadId", "requestId", "executorThreadId", "expected", "evidence"}
    if set(supplied) != fields or supplied["schemaVersion"] != 1:
        _fail("Unknown project binding input schema")
    for key in ("migrationId", "ownerId", "hubThreadId", "requestId", "executorThreadId"):
        _canonical_uuid(supplied[key], key)
    for key in ("oldProjectId", "newProjectId"):
        _opaque_identifier(supplied[key], key)
    if supplied["oldProjectId"] == supplied["newProjectId"] or supplied["hubThreadId"] == supplied["executorThreadId"]:
        _fail("Binding migration requires different project IDs and a separate executor")
    if supplied["projectPath"] != str(project.root):
        _fail("Binding migration path does not match the exact project")
    expected = supplied["expected"]
    if not isinstance(expected, dict) or set(expected) != set(BINDING_FILES):
        _fail("Binding migration needs exact CAS values for every registry")
    for digest in expected.values():
        if digest != "missing":
            _assert_hash(digest, "expected binding hash")
    evidence = supplied["evidence"]
    evidence_fields = {"authority", "nativeProjects", "nativeRefs", "authorizationRefs", "barrierRefs", "emptySnapshotRefs", "confirmedOldHubInactive", "confirmedOldChatsPaused", "confirmedEmptySnapshot"}
    if not isinstance(evidence, dict) or set(evidence) != evidence_fields or evidence["authority"] != "caller-supplied-not-authenticated":
        _fail("Binding evidence must be explicit caller-supplied, not helper-authenticated")
    for key in ("nativeRefs", "authorizationRefs", "barrierRefs", "emptySnapshotRefs"):
        _resume_references(evidence[key], key, required=True)
    for key in ("confirmedOldHubInactive", "confirmedOldChatsPaused", "confirmedEmptySnapshot"):
        if evidence[key] is not True:
            _fail(f"Binding evidence requires {key}")
    projects = evidence["nativeProjects"]
    if not isinstance(projects, list) or len(projects) > 1000:
        _fail("Native project evidence must be a bounded complete list")
    seen = set()
    matches = []
    for native in projects:
        if not isinstance(native, dict) or set(native) != {"projectId", "projectPath", "hostId"}:
            _fail("Invalid native project evidence schema")
        _opaque_identifier(native["projectId"], "native projectId")
        _opaque_identifier(native["projectPath"], "native projectPath")
        _opaque_identifier(native["hostId"], "native hostId")
        if native["projectId"] in seen or native["projectId"] == supplied["oldProjectId"]:
            _fail("Old native project still exists or project evidence is ambiguous")
        seen.add(native["projectId"])
        same_path = os.path.normcase(os.path.abspath(native["projectPath"])) == os.path.normcase(str(project.root))
        if same_path or native["projectId"] == supplied["newProjectId"]:
            matches.append(native)
    if len(matches) != 1 or matches[0]["projectId"] != supplied["newProjectId"] or matches[0]["hostId"] != "local" or os.path.normcase(os.path.abspath(matches[0]["projectPath"])) != os.path.normcase(str(project.root)):
        _fail("New native project must uniquely bind this exact local path")


def _binding_input(project: Project, input_file: str) -> dict:
    raw = _input_bytes(input_file, "binding input")
    if len(raw) > 1024 * 1024:
        _fail("Binding input exceeds metadata limit")
    supplied = _binding_json(raw, "binding input")
    _binding_validate_input(project, supplied)
    return supplied


def _binding_snapshot(project: Project) -> tuple[dict, dict]:
    snapshots = {key: _binding_bytes(project, path) for key, path in BINDING_FILES.items()}
    return snapshots, {key: _binding_hash(raw) for key, raw in snapshots.items()}


def _binding_prepare(project: Project, supplied: dict) -> dict:
    if _journal_exists(project):
        _fail("Project memory pair transaction must be recovered before binding migration")
    snapshots, hashes = _binding_snapshot(project)
    if hashes != supplied["expected"]:
        _fail("Project binding CAS conflict; reread every registry")
    hub = _hub(project, supplied["oldProjectId"], supplied["hubThreadId"])
    registry, records = _binding_registry(project)
    if registry is not None and registry["projectId"] != supplied["oldProjectId"]:
        _fail("Binding registry disagrees with old project identity")
    if any(supplied["newProjectId"] in (item["oldProjectId"], item["newProjectId"]) for item in records):
        _fail("Project migration cannot return to a historical project identity")
    files = []
    for key in ("hub", "planning", "resume", "upgradeHub"):
        before = snapshots[key]
        if before is None:
            continue
        value = _binding_json(before, key)
        if value.get("projectId") != supplied["oldProjectId"] or value.get("projectPath") != str(project.root):
            # Completed refresh intents are historical, and can predate earlier migrations.
            if key != "upgradeHub" or value.get("state") != "complete":
                _fail(f"{key} does not match the old project binding")
        if key == "planning":
            _validate_planning(project, value)
            if value["hubThreadId"] != hub["threadId"] or value["state"] == "creating":
                _fail("Resolve original planning identity before migration")
        elif key == "resume":
            _resume_current(project)
        elif key == "upgradeHub":
            _refresh_read(project)
            if value["state"] != "complete":
                _fail("An unfinished old hub refresh blocks project migration")
        if key != "upgradeHub":
            value["projectId"] = supplied["newProjectId"]
            after = (_json_line(value) + "\n").encode("utf-8")
        else:
            after = before
        files.append({"path": BINDING_FILES[key], "beforeSha256": _sha(before), "afterSha256": _sha(after), "before": _binding_blob(before), "after": _binding_blob(after)})
    return dict(supplied, previousRecordHash="missing" if not records else registry["records"][-1]["sha256"], createdAt=_utc_now(), files=files)


def _binding_validate_record(project: Project, record: dict) -> None:
    input_fields = {"schemaVersion", "migrationId", "ownerId", "projectPath", "oldProjectId", "newProjectId", "hubThreadId", "requestId", "executorThreadId", "expected", "evidence"}
    if set(record) != input_fields | {"previousRecordHash", "createdAt", "files"}:
        _fail("Invalid binding history record schema")
    _binding_validate_input(project, {key: record[key] for key in input_fields})
    if record["previousRecordHash"] != "missing":
        _assert_hash(record["previousRecordHash"], "previousRecordHash")
    _opaque_identifier(record["createdAt"], "binding timestamp")
    files = record["files"]
    if not isinstance(files, list) or not files or len(files) > 4:
        _fail("Invalid binding file snapshots")
    seen = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "beforeSha256", "afterSha256", "before", "after"}:
            _fail("Invalid binding file snapshot schema")
        if item["path"] not in set(BINDING_FILES.values()) - {BINDING_INDEX} or item["path"] in seen:
            _fail("Invalid or duplicate binding snapshot path")
        seen.add(item["path"])
        for phase in ("before", "after"):
            raw = _binding_unblob(item[phase])
            if raw is None or len(raw) > 2 * 1024 * 1024 or _binding_hash(raw) != item[phase + "Sha256"]:
                _fail("Binding snapshot hash mismatch")
        key = next(key for key, path in BINDING_FILES.items() if path == item["path"])
        if record["expected"][key] != item["beforeSha256"]:
            _fail("Binding snapshot does not match original CAS")
        before_value = _binding_json(_binding_unblob(item["before"]), "original binding snapshot")
        if before_value.get("projectPath") != str(project.root):
            _fail("Binding snapshot belongs to another path")
        if key == "upgradeHub":
            if before_value.get("state") != "complete" or item["before"] != item["after"]:
                _fail("Historical refresh intent must remain byte-identical and complete")
        else:
            if before_value.get("projectId") != record["oldProjectId"]:
                _fail("Binding snapshot has a different original identity")
            after_value = dict(before_value, projectId=record["newProjectId"])
            if _binding_unblob(item["after"]) != (_json_line(after_value) + "\n").encode():
                _fail("Binding migration may only change the top-level current project identity")
        if key == "hub" and before_value.get("threadId") != record["hubThreadId"]:
            _fail("Binding snapshot does not bind the exact original hub")
    if BINDING_FILES["hub"] not in seen:
        _fail("Binding snapshot is missing original hub")
    if seen != {path for key, path in BINDING_FILES.items() if key != "binding" and record["expected"][key] != "missing"}:
        _fail("Binding snapshot set differs from original CAS inventory")


def _binding_read(project: Project) -> dict:
    with _locked(project, binding_recovery=True):
        journal = _load_object(_binding_path(project, BINDING_JOURNAL), "binding journal", missing_ok=True)
        _, hashes = _binding_snapshot(project)
        if journal is not None:
            _binding_validate_journal(project, journal)
            record = journal["record"]
            return {"pending": True, "migrationId": record["migrationId"], "ownerId": record["ownerId"], "oldProjectId": record["oldProjectId"], "newProjectId": record["newProjectId"], "projectPath": str(project.root), "expected": hashes, "authority": "caller-supplied-not-authenticated"}
        registry, records = _binding_registry(project)
        hub = _current_hub(project)
        history = [{key: record[key] for key in ("migrationId", "oldProjectId", "newProjectId", "hubThreadId", "requestId", "executorThreadId")} for record in records]
        return {"pending": False, "projectPath": str(project.root), "projectId": hub["projectId"], "hubThreadId": hub["threadId"], "binding": registry, "records": len(records), "history": history, "expected": hashes, "authority": "caller-supplied-not-authenticated"}


def _binding_plan(project: Project, supplied: dict) -> dict:
    with _locked(project):
        record = _binding_prepare(project, supplied)
        if os.path.lexists(project.root / ".project-flow/bootstrap.lock"):
            _fail("Existing bootstrap lock blocks project migration")
        return {"migrationId": record["migrationId"], "oldProjectId": record["oldProjectId"], "newProjectId": record["newProjectId"], "projectPath": str(project.root), "files": [{key: item[key] for key in ("path", "beforeSha256", "afterSha256")} for item in record["files"]], "authority": "caller-supplied-not-authenticated"}


@contextlib.contextmanager
def _binding_bootstrap(project: Project, record: dict):
    """Hold the same bootstrap exclusion as both engines, without stealing leases."""
    path = _binding_path(project, ".project-flow/bootstrap.lock")
    created = not os.path.lexists(path)
    supplied = {key: value for key, value in record.items() if key not in {"previousRecordHash", "createdAt", "files"}}
    input_hash = hashlib.sha256(json.dumps(supplied, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    expected_phase = "project_binding:" + record["migrationId"] + ":" + input_hash
    descriptor = -1
    native = None
    kernel = None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        kernel.SetFileInformationByHandle.restype = wintypes.BOOL
        native = kernel.CreateFileW(str(path), 0xC0010000, 0, None, 1 if created else 3, 0x00200080, None)
        if native == wintypes.HANDLE(-1).value:
            _fail(f"Bootstrap lock is busy or unavailable: {ctypes.get_last_error()}")
        descriptor = msvcrt.open_osfhandle(native, os.O_RDWR | os.O_BINARY)
    else:
        import fcntl
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if created:
            flags |= os.O_CREAT | os.O_EXCL
        try:
            descriptor = os.open(path, flags, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if descriptor >= 0:
                os.close(descriptor)
            _fail(f"Bootstrap lock is busy or unavailable: {exc}")
    cleanup = False
    try:
        if created:
            now = _utc_now()
            lease = {"schemaVersion": 2, "projectId": record["oldProjectId"], "projectPath": str(project.root), "ownerId": record["ownerId"], "threadId": record["executorThreadId"], "phase": expected_phase, "createdAt": now, "renewedAt": now, "expiresAt": (_datetime.datetime.now(_datetime.timezone.utc) + _datetime.timedelta(seconds=300)).isoformat().replace("+00:00", "Z"), "replacement": None}
            os.write(descriptor, (_json_line(lease) + "\n").encode())
            os.fsync(descriptor)
        else:
            with os.fdopen(os.dup(descriptor), "rb") as reader:
                lease = _binding_json(reader.read(), "migration bootstrap lock")
            if any(lease.get(key) != value for key, value in {"schemaVersion": 2, "projectId": record["oldProjectId"], "projectPath": str(project.root), "ownerId": record["ownerId"], "threadId": record["executorThreadId"], "phase": expected_phase, "replacement": None}.items()):
                _fail("Existing bootstrap lock belongs to another operation; never removed")
        yield
        cleanup = True
    finally:
        # Before publication no registry write occurred; discard only a lease we created.
        if created and not os.path.lexists(project.root / BINDING_JOURNAL):
            cleanup = True
        if cleanup:
            if os.name == "nt":
                import ctypes
                delete = ctypes.c_ubyte(1)
                if not kernel.SetFileInformationByHandle(native, 4, ctypes.byref(delete), 1):
                    os.close(descriptor)
                    _fail(f"Cannot release migration bootstrap lock: {ctypes.get_last_error()}")
            else:
                current = path.lstat()
                opened = os.fstat(descriptor)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    os.close(descriptor)
                    _fail("Bootstrap lock path changed; refusing removal")
                path.unlink()
        os.close(descriptor)


def _binding_validate_journal(project: Project, journal: dict) -> None:
    if set(journal) != {"schemaVersion", "record", "beforeIndex", "afterIndex"} or journal["schemaVersion"] != 1:
        _fail("Invalid project binding journal schema")
    _binding_validate_record(project, journal["record"])
    before = _binding_unblob(journal["beforeIndex"])
    if _binding_hash(before) != journal["record"]["expected"]["binding"]:
        _fail("Binding journal original index hash mismatch")
    after = _binding_unblob(journal["afterIndex"])
    if after is None:
        _fail("Binding journal has no target index")
    index = _binding_json(after, "binding target index")
    original = [] if before is None else _binding_json(before, "binding original index")["records"]
    record = journal["record"]
    expected = {"schemaVersion": 1, "projectPath": str(project.root), "projectId": record["newProjectId"], "records": original + [{"migrationId": record["migrationId"], "sha256": _sha((_json_line(record) + "\n").encode())}]}
    if index != expected:
        _fail("Binding journal target index is inconsistent")


def _binding_immutable(project: Project, relative: str, raw: bytes) -> None:
    _ensure_directory(project.root.joinpath(*_safe_relative(relative, "immutable binding path").parts).parent, project.root)
    existing = _binding_bytes(project, relative)
    if existing is None:
        path = _binding_path(project, relative)
        temporary = path.with_name(path.name + ".binding-tmp-" + uuid.uuid4().hex)
        try:
            _write_exclusive(temporary, raw, project.root)
            # A hard-link publish is atomic and never overwrites an existing immutable name.
            try:
                os.link(temporary, path)
            except FileExistsError:
                if _binding_bytes(project, relative) != raw:
                    _fail("Immutable binding history appeared with conflicting content")
            _fsync_directory(path.parent)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
    elif existing != raw:
        _fail("Immutable project binding history changed; refusing overwrite")


def _binding_finish(project: Project, journal: dict) -> dict:
    _binding_validate_journal(project, journal)
    _binding_marker_matches(project, journal)
    record = journal["record"]
    record_raw = (_json_line(record) + "\n").encode()
    # Preflight all targets before any recovery write; unknown bytes are never overwritten.
    for item in record["files"]:
        current = _binding_bytes(project, item["path"])
        if _binding_hash(current) not in (item["beforeSha256"], item["afterSha256"]):
            _fail("Third-party registry changes block binding recovery")
    for key, path in BINDING_FILES.items():
        if key != "binding" and record["expected"][key] == "missing" and _binding_bytes(project, path) is not None:
            _fail("A previously missing registry appeared during binding recovery")
    before_index = _binding_unblob(journal["beforeIndex"])
    after_index = _binding_unblob(journal["afterIndex"])
    if _binding_bytes(project, BINDING_INDEX) not in (before_index, after_index):
        _fail("Third-party binding index changes block recovery")
    # Caller holds transaction then bootstrap; recovery never reacquires them out of order.
    with contextlib.nullcontext():
        _binding_immutable(project, _binding_history_path(record["migrationId"]), record_raw)
        for item in record["files"]:
            _binding_marker_matches(project, journal)
            if item["path"] == BINDING_FILES["upgradeHub"]:
                _binding_immutable(project, f".project-flow/project-binding-history/{record['migrationId']}.upgrade-hub.json", _binding_unblob(item["before"]))
            after = _binding_unblob(item["after"])
            current = _binding_bytes(project, item["path"])
            if _binding_hash(current) == item["beforeSha256"] and current != after:
                _atomic_write(_binding_path(project, item["path"]), after, project.root)
            elif current != after:
                _fail("Registry changed during binding recovery")
        _binding_marker_matches(project, journal)
        if _binding_bytes(project, BINDING_INDEX) == before_index:
            _atomic_write(_binding_path(project, BINDING_INDEX), after_index, project.root)
        elif _binding_bytes(project, BINDING_INDEX) != after_index:
            _fail("Binding index changed during commit")
        _binding_registry(project)
        _hub(project, record["newProjectId"], record["hubThreadId"])
        if _binding_bytes(project, BINDING_FILES["planning"]) is not None:
            _validate_planning(project, _load_object(project.planning_path, "planning registry"))
    return {"committed": True, "migrationId": record["migrationId"], "ownerId": record["ownerId"], "projectId": record["newProjectId"], "authority": "caller-supplied-not-authenticated"}


def _binding_marker_matches(project: Project, journal: dict) -> None:
    if _binding_bytes(project, BINDING_JOURNAL) != (_json_line(journal) + "\n").encode():
        _fail("Project binding journal changed; refusing another owner's contents")


def _binding_clear_marker(project: Project, journal: dict) -> None:
    # Called only after the bootstrap handle was successfully released.
    _binding_marker_matches(project, journal)
    _binding_path(project, BINDING_JOURNAL).unlink()
    _fsync_directory(project.root / CONTROL)


def _binding_apply(project: Project, supplied: dict) -> dict:
    with _locked(project):
        _, records = _binding_registry(project)
        for previous in records:
            if previous["migrationId"] == supplied["migrationId"]:
                if any(previous.get(key) != value for key, value in supplied.items()):
                    _fail("Migration ID already belongs to different original inputs")
                _hub(project, supplied["newProjectId"], supplied["hubThreadId"])
                return {"committed": True, "alreadyCommitted": True, "migrationId": supplied["migrationId"], "ownerId": supplied["ownerId"], "projectId": supplied["newProjectId"]}
        record = _binding_prepare(project, supplied)
        before = _binding_bytes(project, BINDING_INDEX)
        current = [] if before is None else _binding_json(before, "binding index")["records"]
        after = {"schemaVersion": 1, "projectPath": str(project.root), "projectId": supplied["newProjectId"], "records": current + [{"migrationId": supplied["migrationId"], "sha256": _sha((_json_line(record) + "\n").encode())}]}
        journal = {"schemaVersion": 1, "record": record, "beforeIndex": _binding_blob(before), "afterIndex": _binding_blob((_json_line(after) + "\n").encode())}
        if os.path.lexists(project.root / ".project-flow/bootstrap.lock"):
            _fail("Existing bootstrap lock blocks project migration")
        # Publish recoverable inputs before any owner resource can be left behind.
        # Updated engines serialize on transaction.lock; unsupported old engines
        # must already be stopped by the caller's native coordination gate.
        _binding_immutable(project, BINDING_JOURNAL, (_json_line(journal) + "\n").encode())
        with _binding_bootstrap(project, record):
            result = _binding_finish(project, journal)
        _binding_clear_marker(project, journal)
        return result


def _binding_resume(project: Project, migration_id: str, owner_id: str) -> dict:
    _canonical_uuid(migration_id, "migrationId")
    _canonical_uuid(owner_id, "ownerId")
    with _locked(project, binding_recovery=True):
        journal = _load_object(_binding_path(project, BINDING_JOURNAL), "binding journal", missing_ok=True)
        if journal is None:
            _, records = _binding_registry(project)
            matches = [item for item in records if item["migrationId"] == migration_id and item["ownerId"] == owner_id]
            if len(matches) != 1:
                _fail("No exact migration/owner exists to resume")
            _hub(project, matches[0]["newProjectId"], matches[0]["hubThreadId"])
            return {"committed": True, "alreadyCommitted": True, "migrationId": migration_id, "ownerId": owner_id, "projectId": matches[0]["newProjectId"]}
        _binding_validate_journal(project, journal)
        if journal["record"]["migrationId"] != migration_id or journal["record"]["ownerId"] != owner_id:
            _fail("Pending migration identity/owner does not match; no new attempt permitted")
        if _journal_exists(project):
            _fail("Pending project memory journal blocks binding recovery")
        with _binding_bootstrap(project, journal["record"]):
            result = _binding_finish(project, journal)
        _binding_clear_marker(project, journal)
        return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local CAS persistence for project plan/state; it does not call chat APIs or schedule tasks.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    read = sub.add_parser("read", help="read both business documents and planning registry")
    read.add_argument("--project", required=True)
    save = sub.add_parser("save", help="CAS-save a caller-prepared project state document")
    save.add_argument("--project", required=True)
    save.add_argument("--state-file", required=True)
    save.add_argument("--expected-state", required=True)
    save_plan_parser = sub.add_parser(
        "save-plan",
        help="CAS-save a human-confirmed canonical plan and state as one recoverable pair",
        description=(
            "Save one canonical project plan/state pair after the human confirms the goal and steps. "
            "This is not per-file approval, and this helper cannot authenticate a real user. The "
            "caller MUST pass the exact human confirmation text. Accepted steps can only originate "
            "from the existing canonical plan and remain unchanged."
        ),
    )
    save_plan_parser.add_argument("--project", required=True)
    save_plan_parser.add_argument("--plan-file", required=True)
    save_plan_parser.add_argument("--state-file", required=True)
    save_plan_parser.add_argument("--user-confirmation", required=True)
    save_plan_parser.add_argument("--expected-plan", required=True)
    save_plan_parser.add_argument("--expected-state", required=True)
    accept = sub.add_parser(
        "accept",
        help="record an explicit human acceptance supplied by the caller",
        description=(
            "Record one accepted plan step. This helper cannot authenticate a real user. "
            "The caller MUST invoke it only after receiving explicit human acceptance and MUST "
            "pass the exact human text. A failed or pending transaction forbids archive/task creation."
        ),
    )
    accept.add_argument("--project", required=True)
    accept.add_argument("--step", required=True)
    accept.add_argument("--user-acceptance", required=True)
    accept.add_argument("--expected-plan", required=True)
    accept.add_argument("--expected-state", required=True)
    recover_parser = sub.add_parser(
        "recover", help="finish a journaled plan/state pair before further work"
    )
    recover_parser.add_argument("--project", required=True)
    begin = sub.add_parser("planning-begin", help="durably reserve one planning-chat creation")
    begin.add_argument("--project", required=True)
    begin.add_argument("--project-id", required=True)
    begin.add_argument("--hub-thread-id", required=True)
    bind = sub.add_parser("planning-bind", help="bind the one exact real or queued planning identity")
    bind.add_argument("--project", required=True)
    bind.add_argument("--token", required=True)
    identity = bind.add_mutually_exclusive_group(required=True)
    identity.add_argument("--thread-id")
    identity.add_argument("--client-thread-id")
    resolve = sub.add_parser("planning-resolve", help="upgrade an exact queued identity to its real task id")
    resolve.add_argument("--project", required=True)
    resolve.add_argument("--token", required=True)
    resolve.add_argument("--client-thread-id", required=True)
    resolve.add_argument("--thread-id", required=True)
    continue_parser = sub.add_parser(
        "planning-continue",
        help="CAS-register one already-created real or queued planning successor",
        description=(
            "Register exactly one planning successor after the caller saved durable intent and the "
            "successor identity in project state. --rotation-request is the exact existing machine "
            "rotation.key first line, not a paraphrase or user description. --rotation-token is the "
            "UUID already included in the successor's planning-continuation key. This helper does "
            "not create or archive chats; only a successful continued/reuse result permits the "
            "caller to proceed with separately authorized predecessor archival."
        ),
    )
    continue_parser.add_argument("--project", required=True)
    continue_parser.add_argument("--token", required=True)
    continue_parser.add_argument("--expected-predecessor-thread-id", required=True)
    continue_parser.add_argument("--expected-generation", required=True, type=int)
    continue_parser.add_argument("--rotation-token", required=True)
    continue_parser.add_argument("--rotation-request", required=True)
    continuation_identity = continue_parser.add_mutually_exclusive_group(required=True)
    continuation_identity.add_argument("--thread-id")
    continuation_identity.add_argument("--client-thread-id")
    rebind = sub.add_parser(
        "planning-rebind",
        help="CAS-rebind the same planning identity after a completed formal hub replacement",
        description=(
            "Rebind an existing planning registry to the current replacement hub without creating "
            "or changing the planning identity. The caller MUST use this only after the formal hub "
            "replacement and retirement sequence completed successfully."
        ),
    )
    rebind.add_argument("--project", required=True)
    rebind.add_argument("--token", required=True)
    rebind.add_argument("--expected-old-hub-thread-id", required=True)
    rebind.add_argument("--hub-thread-id", required=True)
    refresh = sub.add_parser("upgrade-hub-begin", help="reserve one upgrade hub creation after verified apply")
    for flag in ("project", "project-id", "request-id", "claim-id", "upgrade-thread-id", "old-hub-thread-id", "old-registry-token", "target-version"):
        refresh.add_argument("--" + flag, required=True)
    for name in ("upgrade-hub-bind", "upgrade-hub-resolve"):
        command = sub.add_parser(name, help="bind or resolve the one cold-start upgrade hub")
        command.add_argument("--project", required=True)
        command.add_argument("--token", required=True)
        if name.endswith("bind"):
            group = command.add_mutually_exclusive_group(required=True)
            group.add_argument("--thread-id")
            group.add_argument("--client-thread-id")
        else:
            command.add_argument("--thread-id", required=True)
            command.add_argument("--client-thread-id", required=True)
    refresh_read = sub.add_parser("upgrade-hub-read", help="read durable refresh intent without creating")
    refresh_read.add_argument("--project", required=True)
    refresh_stage = sub.add_parser("upgrade-hub-stage", help="checkpoint verified handoff and retirement")
    refresh_stage.add_argument("--project", required=True)
    refresh_stage.add_argument("--token", required=True)
    refresh_stage.add_argument("--stage", required=True, choices=("committed", "retired", "complete"))
    refresh_stage.add_argument("--confirmed-native-evidence", action="store_true")
    resume_read_parser = sub.add_parser("resume-read", help="read pending recovery metadata and current rule fingerprints")
    resume_read_parser.add_argument("--project", required=True)
    resume_register_parser = sub.add_parser("resume-register", help="CAS-merge exact paused task references after a verified upgrade")
    resume_register_parser.add_argument("--project", required=True)
    resume_register_parser.add_argument("--records-file", required=True)
    resume_register_parser.add_argument("--expected-resume", required=True)
    resume_verify_parser = sub.add_parser("resume-verify", help="record caller-supplied recovery evidence; does not authenticate native or human approval")
    resume_verify_parser.add_argument("--project", required=True)
    resume_verify_parser.add_argument("--thread-id", required=True)
    resume_verify_parser.add_argument("--evidence-file", required=True)
    resume_verify_parser.add_argument("--expected-resume", required=True)
    for name in ("project-binding-read", "project-binding-plan", "project-binding-apply", "project-binding-resume"):
        binding = sub.add_parser(name, help="same-path project binding migration; native/human evidence is caller supplied")
        binding.add_argument("--project", required=True)
        if name in ("project-binding-plan", "project-binding-apply"):
            binding.add_argument("--input-file", required=True)
        elif name == "project-binding-resume":
            binding.add_argument("--migration-id", required=True)
            binding.add_argument("--owner-id", required=True)
    return parser


def run(arguments: list[str]) -> dict:
    args = _parser().parse_args(arguments)
    project = Project(args.project)
    if args.command == "project-binding-read":
        return _binding_read(project)
    if args.command == "project-binding-plan":
        return _binding_plan(project, _binding_input(project, args.input_file))
    if args.command == "project-binding-apply":
        return _binding_apply(project, _binding_input(project, args.input_file))
    if args.command == "project-binding-resume":
        return _binding_resume(project, args.migration_id, args.owner_id)
    if args.command == "resume-read":
        return resume_read(project)
    if args.command == "resume-register":
        return resume_register(project, args.records_file, args.expected_resume)
    if args.command == "resume-verify":
        return resume_verify(project, args.thread_id, args.evidence_file, args.expected_resume)
    if args.command == "read":
        return read_memory(project)
    if args.command == "save":
        return save_state(project, args.state_file, args.expected_state)
    if args.command == "save-plan":
        return save_plan(
            project, args.plan_file, args.state_file, args.user_confirmation,
            args.expected_plan, args.expected_state,
        )
    if args.command == "accept":
        return accept_step(
            project, args.step, args.user_acceptance, args.expected_plan, args.expected_state
        )
    if args.command == "recover":
        return recover(project)
    if args.command == "upgrade-hub-read":
        with _locked(project):
            _require_no_journal(project)
            return {"intent": _refresh_read(project, missing_ok=True)}
    if args.command == "upgrade-hub-begin":
        return upgrade_hub_begin(project, args.project_id, args.request_id, args.claim_id,
                                 args.upgrade_thread_id, args.old_hub_thread_id,
                                 args.old_registry_token, args.target_version)
    if args.command in {"upgrade-hub-bind", "upgrade-hub-resolve"}:
        return upgrade_hub_bind(project, args.token, thread_id=args.thread_id,
                                client_thread_id=args.client_thread_id,
                                resolve=args.command == "upgrade-hub-resolve")
    if args.command == "upgrade-hub-stage":
        return upgrade_hub_stage(project, args.token, args.stage, args.confirmed_native_evidence)
    if args.command == "planning-begin":
        return planning_begin(project, args.project_id, args.hub_thread_id)
    if args.command == "planning-bind":
        return planning_bind(
            project, args.token, thread_id=args.thread_id, client_thread_id=args.client_thread_id
        )
    if args.command == "planning-resolve":
        return planning_resolve(
            project, args.token, args.client_thread_id, args.thread_id
        )
    if args.command == "planning-continue":
        return planning_continue(
            project, args.token, args.expected_predecessor_thread_id,
            args.expected_generation, args.rotation_token, args.rotation_request,
            thread_id=args.thread_id, client_thread_id=args.client_thread_id,
        )
    if args.command == "planning-rebind":
        return planning_rebind(
            project, args.token, args.expected_old_hub_thread_id, args.hub_thread_id
        )
    raise AssertionError(args.command)


def main() -> int:
    try:
        print(_json_line(run(sys.argv[1:])))
        return 0
    except MemoryError as exc:
        print("ERROR " + str(exc), file=sys.stderr)
        print(
            "ACTION REQUIRED: resolve the error (and run recover when requested) before archive or task creation.",
            file=sys.stderr,
        )
        return 3
    except KeyboardInterrupt:
        print(
            "ERROR interrupted; if a project-memory journal exists, run recover before archive or task creation",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

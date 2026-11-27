#!/usr/bin/env python3
"""Claude job runner: durable, resumable Claude Code invocations under Codex supervision.

All commands output a single JSON object to stdout and exit 0 for expected
operational states or 2 for invalid input / illegal transitions / lock contention.
Never use shell=True; never start the model outside of `run`.

Snapshot cost note: files <=2 MiB are content-hashed; larger files use size+mtime only
and may miss same-size binary changes. Large projects have non-trivial scan cost.
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

STATE_FILE = "state.json"
CANCEL_FLAG = "cancel_requested"
SNAPSHOT_EXCLUDES = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
LARGE_FILE_THRESHOLD = 2 * 1024 * 1024  # 2 MiB
MAX_RESULT_CHARS = 8000

QUOTA_PATTERNS = [
    re.compile(r"you'?ve hit your limit", re.IGNORECASE),
    re.compile(r"session limit", re.IGNORECASE),
    re.compile(r"weekly limit", re.IGNORECASE),
    re.compile(r"usage limit reached", re.IGNORECASE),
]
QUOTA_RATE_LIMIT_TYPES = {"five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"}
RESET_BUFFER = timedelta(seconds=60)

# Credential vars: ANY nonempty value is rejected (even "false")
_CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
# Cloud flag vars: only truthy values are rejected
_CLOUD_FLAG_VARS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
AUTH_ENV_VARS = _CREDENTIAL_VARS + _CLOUD_FLAG_VARS


# ---------------------------------------------------------------------------
# JSON output helpers
# ---------------------------------------------------------------------------

def out(value: Any, code: int = 0) -> None:
    print(json.dumps(value, default=str), flush=True)
    sys.exit(code)


def err(message: str, **extra: Any) -> None:
    out({"error": message, **extra}, code=2)


# ---------------------------------------------------------------------------
# Argparse with JSON errors
# ---------------------------------------------------------------------------

class _JSONArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        print(json.dumps({"error": f"argument error: {message}"}), flush=True)
        sys.exit(2)


# ---------------------------------------------------------------------------
# Per-job state lock (short transactions only)
# ---------------------------------------------------------------------------

class _JobLock:
    """Blocking exclusive flock per job directory for short state transactions."""

    def __init__(self, job_dir: pathlib.Path) -> None:
        self._path = job_dir / "state.lock"
        self._fd: int | None = None

    def __enter__(self) -> "_JobLock":
        self._fd = os.open(str(self._path), os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


# ---------------------------------------------------------------------------
# State read/write
# ---------------------------------------------------------------------------

def _state_path(job_dir: pathlib.Path) -> pathlib.Path:
    return job_dir / STATE_FILE


def read_state(job_dir: pathlib.Path) -> dict:
    return json.loads(_state_path(job_dir).read_bytes())


def write_state(job_dir: pathlib.Path, state: dict) -> None:
    """Atomically replace state.json with a unique temp file."""
    target = _state_path(job_dir)
    fd, tmp = tempfile.mkstemp(dir=str(job_dir), prefix=".state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, default=str, indent=2)
        os.replace(tmp, str(target))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_state_preserve_schedule(job_dir: pathlib.Path, state: dict) -> None:
    """Write state, always using the on-disk schedule_id (it may have been updated
    concurrently by cmd_schedule or a prior call during this run)."""
    with _JobLock(job_dir):
        _write_state_preserve_schedule_unlocked(job_dir, state)


def _write_state_preserve_schedule_unlocked(job_dir: pathlib.Path, state: dict) -> None:
    """Same as above but caller already holds _JobLock; avoids nested flock."""
    try:
        current = read_state(job_dir)
        if current.get("schedule_id"):
            state["schedule_id"] = current["schedule_id"]
    except OSError:
        pass
    write_state(job_dir, state)


# ---------------------------------------------------------------------------
# Global worker lock — user-specific path, independent of TMPDIR
# ---------------------------------------------------------------------------

class WorkerLock:
    """Non-blocking advisory flock. Path uses /tmp + uid so TMPDIR does not affect it."""

    def __init__(self) -> None:
        uid = os.getuid()
        self._path = pathlib.Path("/tmp") / f"claude_job_worker_{uid}.lock"
        self._fd: int | None = None

    @property
    def fd(self) -> int | None:
        return self._fd

    def acquire(self) -> bool:
        self._fd = os.open(str(self._path), os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            os.close(self._fd)
            self._fd = None
            return False

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


# ---------------------------------------------------------------------------
# Process aliveness
# ---------------------------------------------------------------------------

def _pid_alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Cannot signal, but process exists.
        return True


# ---------------------------------------------------------------------------
# Process group termination
# ---------------------------------------------------------------------------

def _kill_pgid(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


def _terminate_pgid(pgid: int) -> None:
    _kill_pgid(pgid, signal.SIGTERM)
    time.sleep(0.5)
    _kill_pgid(pgid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# Workspace snapshot
# ---------------------------------------------------------------------------

def _file_fingerprint(path: pathlib.Path) -> dict:
    stat = path.stat()
    if stat.st_size <= LARGE_FILE_THRESHOLD:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return {"size": stat.st_size, "sha256": digest}
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _path_has_excluded_component(rel: str) -> bool:
    return any(part in SNAPSHOT_EXCLUDES for part in pathlib.PurePosixPath(rel).parts)


def take_snapshot(project: pathlib.Path, job_store: pathlib.Path) -> dict:
    """Record workspace state. Excludes job store and generated caches."""
    snap: dict[str, Any] = {"files": {}, "symlinks": {}, "git_head": None}

    # Try git ls-files (respects .gitignore, handles renames)
    try:
        result = subprocess.run(
            ["git", "ls-files", "-co", "--exclude-standard", "-z"],
            capture_output=True, cwd=project, timeout=30,
        )
        if result.returncode == 0:
            for raw in result.stdout.split(b"\x00"):
                if not raw:
                    continue
                rel = raw.decode("utf-8", errors="surrogateescape")
                fp = project / rel
                # Skip job store
                try:
                    fp.relative_to(job_store)
                    continue
                except ValueError:
                    pass
                # Skip cache dirs
                if _path_has_excluded_component(rel):
                    continue
                if fp.is_symlink():
                    try:
                        snap["symlinks"][str(fp)] = str(fp.readlink())
                    except OSError as exc:
                        raise RuntimeError(f"Cannot read symlink {fp}: {exc}") from exc
                    continue
                if fp.is_dir():
                    # Git-tracked directory = submodule; not supported in this release.
                    raise RuntimeError(
                        f"Git submodule detected at {fp}; submodules are not supported "
                        "in this release. Remove or deinit the submodule before running."
                    )
                if not fp.exists():
                    snap["files"][str(fp)] = {"deleted": True}
                    continue
                try:
                    snap["files"][str(fp)] = _file_fingerprint(fp)
                except OSError as exc:
                    raise RuntimeError(f"Cannot fingerprint {fp}: {exc}") from exc
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True, cwd=project, timeout=10,
            )
            if head.returncode == 0:
                snap["git_head"] = head.stdout.decode().strip()
            return snap
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # Fallback: manual walk without following symlinks
    def _walk_onerror(exc: OSError) -> None:
        raise RuntimeError(f"Unexpected walk IO error: {exc}") from exc

    for root, dirs, files in os.walk(str(project), followlinks=False, onerror=_walk_onerror):
        root_path = pathlib.Path(root)
        keep_dirs: list[str] = []
        for d in dirs:
            dp = root_path / d
            if d in SNAPSHOT_EXCLUDES:
                continue
            try:
                dp.relative_to(job_store)
                continue
            except ValueError:
                pass
            if dp.is_symlink():
                # Record directory symlink; do not descend
                try:
                    snap["symlinks"][str(dp)] = str(dp.readlink())
                except OSError as exc:
                    raise RuntimeError(f"Cannot read dir symlink {dp}: {exc}") from exc
                continue
            keep_dirs.append(d)
        dirs[:] = keep_dirs

        for fname in files:
            fp = root_path / fname
            if fp.is_symlink():
                try:
                    snap["symlinks"][str(fp)] = str(fp.readlink())
                except OSError as exc:
                    raise RuntimeError(f"Cannot read symlink {fp}: {exc}") from exc
            else:
                try:
                    snap["files"][str(fp)] = _file_fingerprint(fp)
                except OSError as exc:
                    raise RuntimeError(f"Cannot stat {fp}: {exc}") from exc
    return snap


def snapshots_differ(old: dict, new: dict) -> bool:
    return (old.get("files") != new.get("files")
            or old.get("symlinks") != new.get("symlinks")
            or old.get("git_head") != new.get("git_head"))


# ---------------------------------------------------------------------------
# Preflight checks
# ---------------------------------------------------------------------------

def preflight_env() -> None:
    """Reject any forbidden environment. Raises RuntimeError with sanitized message."""
    for var in _CREDENTIAL_VARS:
        if os.environ.get(var, ""):  # any nonempty value forbidden
            raise RuntimeError(f"Forbidden environment variable set: {var}")
    for var in _CLOUD_FLAG_VARS:
        val = os.environ.get(var, "")
        if val and val.lower() not in ("0", "false", "no"):
            raise RuntimeError(f"Forbidden environment variable set: {var}")


def _run_auth(claude: str, cancel_flag: pathlib.Path,
              cancelled_ref: list[bool], lock_fd: int | None,
              timeout_seconds: int = 30,
              on_spawn: Any = None,
              on_cleanup: Any = None) -> None:
    """Run auth check as supervised subprocess; honor cancel_flag and cancelled_ref.

    Drains stdout/stderr in background threads while polling for cancel/deadline
    so inherited pipe write-ends never block indefinitely. Terminates PGID in
    finally even after leader exit.
    """
    pass_fds = (lock_fd,) if lock_fd is not None else ()
    auth_limit = min(30, timeout_seconds)
    auth_deadline = time.monotonic() + auth_limit
    proc = subprocess.Popen(
        [claude, "--setting-sources", "", "auth", "status", "--json"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
        pass_fds=pass_fds,
    )
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid

    stdout_buf: list[bytes] = []
    stderr_buf: list[bytes] = []

    def _drain(pipe: Any, buf: list[bytes]) -> None:
        try:
            buf.append(pipe.read())
        except OSError:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_buf), daemon=True)
    t_out.start()
    t_err.start()

    try:
        if on_spawn is not None:
            on_spawn(proc.pid)

        while True:
            if cancel_flag.exists() or cancelled_ref[0]:
                raise RuntimeError("Cancelled during auth")
            if time.monotonic() > auth_deadline:
                raise RuntimeError(f"Auth check timed out after {auth_limit}s")
            ret = proc.poll()
            if ret is not None:
                break
            time.sleep(0.05)

        # Join drain threads with a short timeout; kill group first so pipes close
        _kill_pgid(pgid, signal.SIGTERM)
        time.sleep(0.05)
        _kill_pgid(pgid, signal.SIGKILL)
        t_out.join(timeout=2)
        t_err.join(timeout=2)

        if proc.returncode != 0:
            raise RuntimeError(f"Auth check failed (exit {proc.returncode})")
        raw = b"".join(stdout_buf).decode(errors="replace").strip()
        try:
            info = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            raise RuntimeError("Auth check returned non-JSON output")
        if not isinstance(info, dict):
            raise RuntimeError("Auth check returned non-object JSON")
        if not info.get("loggedIn"):
            raise RuntimeError("Not logged in (loggedIn false)")
        if info.get("authMethod") != "claude.ai":
            raise RuntimeError("Unexpected authMethod (expected claude.ai)")
        if "apiProvider" in info and info["apiProvider"] != "firstParty":
            raise RuntimeError("Unexpected apiProvider (expected firstParty)")
    finally:
        # Always terminate the group, even if leader already exited.
        _kill_pgid(pgid, signal.SIGTERM)
        time.sleep(0.05)
        _kill_pgid(pgid, signal.SIGKILL)
        if proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        if on_cleanup is not None:
            on_cleanup()


# ---------------------------------------------------------------------------
# Time / quota helpers
# ---------------------------------------------------------------------------

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError(f"Datetime must be timezone-aware: {s!r}")
    return dt


def _is_quota_message(text: str) -> bool:
    return any(p.search(text) for p in QUOTA_PATTERNS)


def _classify_rate_limit_event(event: dict) -> tuple[bool, datetime | None]:
    """Only a rejected subscription window with future epoch seconds supplies a reset."""
    info = event.get("rate_limit_info")
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return False, None
    kind = info.get("rateLimitType", info.get("rate_limit_type"))
    if not isinstance(kind, str) or kind not in QUOTA_RATE_LIMIT_TYPES:
        return False, None
    seconds = info.get("resetsAt", info.get("resets_at"))
    if type(seconds) not in (int, float):
        return True, None
    try:
        reset = datetime.fromtimestamp(seconds, tz=timezone.utc)
        if _now_utc() < reset <= datetime.max.replace(tzinfo=timezone.utc) - RESET_BUFFER:
            return True, reset
    except (OverflowError, OSError, ValueError):
        pass
    return True, None


def _observed_session(state: dict) -> bool:
    sid = state.get("session_id")
    return state.get("session_started") is True and isinstance(sid, str) and bool(sid.strip())


def _waiting_deadline(state: dict) -> tuple[datetime | None, str | None]:
    """Validate both the due time and its evidence. Legacy next_retry_at alone is unproven."""
    if not _observed_session(state):
        return None, "The CLI did not confirm the original session ID"
    try:
        reset_at = state.get("quota_reset_at")
        minimum = _parse_iso(reset_at) + RESET_BUFFER if reset_at is not None else None
        source = state.get("retry_source")
        if source == "quota_event":
            verified = minimum
        elif source == "explicit_defer":
            verified = _parse_iso(state["verified_retry_at"])
        else:
            return None, "Waiting for a verified subscription reset time"
        due = _parse_iso(state["next_retry_at"])
        if due != verified or (minimum is not None and due < minimum):
            return None, "Retry time does not match the confirmed reset"
        last = state.get("last_quota_retry_at")
        if last is not None and due <= _parse_iso(last):
            return None, "This quota retry time was already claimed"
        return due, None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None, "Waiting for a valid, timezone-aware retry time"


def _status_view(state: dict) -> dict:
    result = {**state, "due": False}
    if state["status"] == "waiting_quota":
        due, reason = _waiting_deadline(state)
        result.update(next_retry_at=due.isoformat() if due is not None else None,
                      due=due is not None and _now_utc() >= due, quota_wait_reason=reason)
    elif state["status"] == "ready":
        result["due"] = state.get("attempts", 0) == 0 or _observed_session(state)
        if not result["due"]:
            result["attention_reason"] = "Cannot restart an attempted job without its confirmed session ID"
    return result


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------

def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _document_update(label: str, content: str, path: str, previous: dict) -> tuple[str, str]:
    complete = (label + " (complete current version)", content)
    if not previous:
        return complete
    length = previous["chars"]
    if 0 < length < len(content) and _text_digest(content[:length]) == previous["sha256"]:
        return "APPEND TO " + label, content[length:]

    # Revisions are archived separately. Use one only if it still matches the receipt.
    old_path = previous.get("file")
    if not isinstance(old_path, str) or old_path == path or not content.endswith("\n"):
        return complete
    try:
        old = pathlib.Path(old_path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return complete
    if not old.endswith("\n") or _text_digest(old) != previous["sha256"]:
        return complete
    delta = "".join(difflib.unified_diff(old.splitlines(keepends=True), content.splitlines(keepends=True),
                                         fromfile="previous", tofile="current", n=2))
    if delta and len(delta) < len(content):
        return label + " (requirements updated by this diff)", delta
    return complete


def _build_prompt(files: dict[str, str], delivered: dict) -> tuple[str, dict]:
    if delivered:
        instruction = "Continue the approved task from existing work. Apply any updates below. Codex owns tests."
    else:
        instruction = (
            "Implement only the approved task below. Preserve existing and partial work. "
            "Report modified files and open questions. Codex owns tests."
        )
    sections = [instruction]
    versions = {}
    for label, path in files.items():
        content = pathlib.Path(path).read_text(encoding="utf-8")
        digest = _text_digest(content)
        versions[label] = {"chars": len(content), "sha256": digest, "file": path}
        previous = delivered.get(label, {})
        if previous.get("sha256") == digest:
            continue
        heading, content = _document_update(label, content, path, previous)
        sections.append(f"=== {heading} ===\n{content}")
    return "\n\n".join(sections) + "\n", versions


# ---------------------------------------------------------------------------
# Stream-JSON parsing
# ---------------------------------------------------------------------------

def _acknowledges_prompt(event: dict, session_id: str, prompt: str) -> bool:
    if event.get("session_id") != session_id or event.get("error") or event.get("is_error"):
        return False
    message = event.get("message")
    if not isinstance(message, dict):
        return False
    blocks = message.get("content")
    if event.get("type") == "user" and message.get("role") == "user":
        return blocks == prompt or blocks == [{"type": "text", "text": prompt}]
    if (event.get("type") != "assistant" or message.get("role") != "assistant"
            or message.get("model") in (None, "", "<synthetic>") or not isinstance(blocks, list)):
        return False
    return any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)


def _parse_stream_output(
    stdout_path: pathlib.Path, session_id: str, prompt: str,
) -> tuple[dict | None, dict | None, list[str], bool, bool]:
    final: dict | None = None
    first_error: dict | None = None
    permission_denials: list[str] = []
    has_malformed = False
    acknowledged = False
    if not stdout_path.exists():
        return None, None, [], False, False
    for line in stdout_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            has_malformed = True
            continue
        if not isinstance(event, dict):
            has_malformed = True
            continue
        if event.get("type") == "result":
            final = event
        acknowledged = acknowledged or _acknowledges_prompt(event, session_id, prompt)
        denials = event.get("permission_denials")
        if denials and isinstance(denials, list):
            for d in denials:
                s = (d if isinstance(d, str) else json.dumps(d))[:MAX_RESULT_CHARS]
                permission_denials.append(s)
        if first_error is None and event.get("is_error"):
            first_error = event
    return final, first_error, permission_denials, has_malformed, acknowledged


def _extract_session_id_from_file(stdout_path: pathlib.Path) -> str | None:
    if not stdout_path.exists():
        return None
    for line in stdout_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (isinstance(event, dict)
                and event.get("type") == "system"
                and event.get("subtype") == "init"):
            sid = event.get("session_id")
            if sid and isinstance(sid, str):
                return sid
    return None


def _detect_quota_in_output(stdout_path: pathlib.Path) -> tuple[bool, datetime | None]:
    if not stdout_path.exists():
        return False, None
    found_quota = False
    resets: list[datetime] = []
    missing_reset = False
    for line in stdout_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if _is_quota_message(str(event.get("result", ""))):
            found_quota = True
        if event.get("type") == "rate_limit_event":
            is_sub, reset = _classify_rate_limit_event(event)
            if is_sub:
                found_quota = True
                if reset is None:
                    missing_reset = True
                else:
                    resets.append(reset)
    # Every rejected window must have reopened before the session can continue.
    return found_quota, None if missing_reset else max(resets, default=None)


# ---------------------------------------------------------------------------
# CMD: init
# ---------------------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> None:
    project = pathlib.Path(args.project).resolve()
    plan_src = pathlib.Path(args.plan).resolve()
    task_src = pathlib.Path(args.task).resolve()

    if not project.is_dir():
        err("--project must be an existing directory", project=str(project))
    if not plan_src.is_file() or not plan_src.read_bytes().strip():
        err("--plan must be a nonempty file", plan=str(plan_src))
    if not task_src.is_file() or not task_src.read_bytes().strip():
        err("--task must be a nonempty file", task=str(task_src))

    claude_exe = args.claude or shutil.which("claude")
    if not claude_exe:
        err("Cannot find claude executable; specify --claude")
    claude_exe = str(pathlib.Path(claude_exe).resolve())

    job_id = str(uuid.uuid4())
    job_store = project / ".research" / "claude-jobs"
    job_dir = job_store / job_id
    job_dir.mkdir(parents=True, exist_ok=False)

    plan_dst = job_dir / "plan.md"
    task_dst = job_dir / "task.md"
    shutil.copy2(plan_src, plan_dst)
    shutil.copy2(task_src, task_dst)

    snapshot = take_snapshot(project, job_store)

    state: dict = {
        "job_id": job_id,
        "job_dir": str(job_dir),
        "project": str(project),
        "claude": claude_exe,
        "model": args.model,
        "session_id": str(uuid.uuid4()),
        "session_started": False,
        "status": "ready",
        "attempts": 0,
        "quota_failures": 0,
        "next_retry_at": None,
        "retry_source": None,
        "quota_reset_at": None,
        "verified_retry_at": None,
        "last_quota_retry_at": None,
        "worker_pid": None,
        "child_pid": None,
        "snapshot": snapshot,
        "timeout_seconds": args.timeout_seconds,
        "max_quota_retries": args.max_quota_retries,
        "schedule_id": None,
        "plan_file": str(plan_dst),
        "task_file": str(task_dst),
        "last_result": None,
        "last_error": None,
        "recovery_note": None,
        "created_at": _utc_iso(),
    }
    write_state(job_dir, state)
    out(state)


# ---------------------------------------------------------------------------
# CMD: status
# ---------------------------------------------------------------------------

def cmd_status(args: argparse.Namespace) -> None:
    job_dir = pathlib.Path(args.job).resolve()
    if not _state_path(job_dir).exists():
        err("Job state not found", job=str(job_dir))
    out(_status_view(read_state(job_dir)))


# ---------------------------------------------------------------------------
# CMD: defer
# ---------------------------------------------------------------------------

def cmd_defer(args: argparse.Namespace) -> None:
    job_dir = pathlib.Path(args.job).resolve()
    with _JobLock(job_dir):
        state = read_state(job_dir)
        if state["status"] != "waiting_quota":
            err("defer only valid for waiting_quota jobs", status=state["status"])
        try:
            dt = _parse_iso(args.until).astimezone(timezone.utc)
        except (ValueError, OverflowError) as exc:
            err(f"--until must be timezone-aware ISO 8601: {exc}")
        state.update(next_retry_at=dt.isoformat(), verified_retry_at=dt.isoformat(),
                     retry_source="explicit_defer")
        _, reason = _waiting_deadline(state)
        if reason:
            err(reason, status=state["status"])
        write_state(job_dir, state)
    out(_status_view(state))


# ---------------------------------------------------------------------------
# CMD: recover
# ---------------------------------------------------------------------------

def cmd_recover(args: argparse.Namespace) -> None:
    job_dir = pathlib.Path(args.job).resolve()
    # Initial check outside lock — fast rejection for obviously wrong states
    state = read_state(job_dir)
    if state["status"] not in ("needs_attention", "running"):
        err("recover only valid for needs_attention or running jobs", status=state["status"])

    note_path = pathlib.Path(args.note_file).resolve()
    if not note_path.is_file() or not note_path.read_bytes().strip():
        err("--note-file must be a nonempty file")

    # Must not hold an active worker or orphan child
    if _pid_alive(state.get("worker_pid")) or _pid_alive(state.get("child_pid")):
        err("Worker or child process is still alive; cannot recover",
            worker_pid=state.get("worker_pid"), child_pid=state.get("child_pid"))

    # Acquire global lock — orphan child keeps it open via inherited fd
    lock = WorkerLock()
    if not lock.acquire():
        err("Another worker holds the lock (orphan child may still be alive); cannot recover")
    try:
        with _JobLock(job_dir):
            state = read_state(job_dir)
            if state["status"] not in ("needs_attention", "running"):
                err("State changed; recover no longer valid", status=state["status"])
            if _pid_alive(state.get("worker_pid")) or _pid_alive(state.get("child_pid")):
                err("Worker or child became alive; cannot recover")

            note_text = note_path.read_text(encoding="utf-8")
            note_dst = job_dir / f"recovery_note_{int(time.time())}.md"
            note_dst.write_text(note_text, encoding="utf-8")

            project = pathlib.Path(state["project"])
            job_store = project / ".research" / "claude-jobs"
            snapshot = take_snapshot(project, job_store)

            state["status"] = "ready"
            state["worker_pid"] = None
            state["child_pid"] = None
            state["snapshot"] = snapshot
            state["recovery_note"] = str(note_dst)
            write_state(job_dir, state)
    finally:
        lock.release()
    out(state)


# ---------------------------------------------------------------------------
# CMD: accept
# ---------------------------------------------------------------------------

def cmd_accept(args: argparse.Namespace) -> None:
    job_dir = pathlib.Path(args.job).resolve()
    with _JobLock(job_dir):
        state = read_state(job_dir)
        if state["status"] != "awaiting_review":
            err("accept only valid for awaiting_review jobs", status=state["status"])
        evidence_src = pathlib.Path(args.evidence).resolve()
        if not evidence_src.is_file() or not evidence_src.read_bytes().strip():
            err("--evidence must be a nonempty file")
        evidence_dst = job_dir / f"evidence_{int(time.time())}{evidence_src.suffix}"
        shutil.copy2(evidence_src, evidence_dst)
        state["status"] = "completed"
        state["evidence_file"] = str(evidence_dst)
        state["completed_at"] = _utc_iso()
        write_state(job_dir, state)
    out(state)


# ---------------------------------------------------------------------------
# CMD: revise
# ---------------------------------------------------------------------------

def cmd_revise(args: argparse.Namespace) -> None:
    job_dir = pathlib.Path(args.job).resolve()
    with _JobLock(job_dir):
        state = read_state(job_dir)
        if state["status"] != "awaiting_review":
            err("revise only valid for awaiting_review jobs", status=state["status"])
        task_src = pathlib.Path(args.task).resolve()
        if not task_src.is_file() or not task_src.read_bytes().strip():
            err("--task must be a nonempty file")
        task_dst = job_dir / f"task_revision_{time.time_ns()}.md"
        shutil.copy2(task_src, task_dst)
        project = pathlib.Path(state["project"])
        job_store = project / ".research" / "claude-jobs"
        snapshot = take_snapshot(project, job_store)
        state["task_file"] = str(task_dst)
        state["status"] = "ready"
        state["snapshot"] = snapshot
        state["recovery_note"] = None
        write_state(job_dir, state)
    out(state)


# ---------------------------------------------------------------------------
# CMD: cancel
# ---------------------------------------------------------------------------

def cmd_cancel(args: argparse.Namespace) -> None:
    job_dir = pathlib.Path(args.job).resolve()
    with _JobLock(job_dir):
        state = read_state(job_dir)
        status = state["status"]
        if status in ("completed", "cancelled"):
            err("Job already completed or cancelled", status=status)
        if status == "running":
            (job_dir / CANCEL_FLAG).touch()
            state["cancel_requested"] = True
            write_state(job_dir, state)
        else:
            state["status"] = "cancelled"
            state["cancelled_at"] = _utc_iso()
            write_state(job_dir, state)
    out(state)


# ---------------------------------------------------------------------------
# CMD: schedule
# ---------------------------------------------------------------------------

def cmd_schedule(args: argparse.Namespace) -> None:
    job_dir = pathlib.Path(args.job).resolve()
    with _JobLock(job_dir):
        state = read_state(job_dir)
        state["schedule_id"] = args.id
        write_state(job_dir, state)
    out(state)


# ---------------------------------------------------------------------------
# CMD: run helpers
# ---------------------------------------------------------------------------

def _attempt_stdout_path(job_dir: pathlib.Path, attempt: int) -> pathlib.Path:
    return job_dir / f"attempt_{attempt:04d}_stdout.jsonl"


def _attempt_stderr_path(job_dir: pathlib.Path, attempt: int) -> pathlib.Path:
    return job_dir / f"attempt_{attempt:04d}_stderr.txt"


def _build_claude_argv(state: dict, is_continuation: bool) -> list[str]:
    session_id = state["session_id"]
    argv = [
        state["claude"], "-p",
        "--output-format", "stream-json",
        "--verbose",
        "--tools", "Read,Glob,Grep,Write,Edit",
        "--allowedTools", "Read,Glob,Grep,Write,Edit",
        "--permission-mode", "dontAsk",
        "--setting-sources", "",
        "--strict-mcp-config",
        "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands",
        "--no-chrome",
    ]
    if is_continuation:
        argv += ["--resume", session_id]
    else:
        argv += ["--session-id", session_id]
    if state.get("model"):
        argv += ["--model", state["model"]]
    return argv


# ---------------------------------------------------------------------------
# CMD: run
# ---------------------------------------------------------------------------

def _guard_run(state: dict, expected_retry: datetime | None) -> None:
    view = _status_view(state)
    if expected_retry is not None:
        deadline = view.get("next_retry_at")
        if (state["status"] != "waiting_quota" or deadline is None
                or _parse_iso(deadline) != expected_retry):
            out({**view, "skipped": "retry_window_changed"})
    if state["status"] not in ("ready", "waiting_quota"):
        err(f"Cannot run job with status={state['status']}", status=state["status"])
    if not view["due"]:
        out(view)


def cmd_run(args: argparse.Namespace) -> None:
    """Outer wrapper: validates eligibility (exit 2 on bad input/state), acquires
    the global worker lock, then delegates to _cmd_run_locked which holds the lock
    through every final state write via out() → sys.exit() → finally."""
    job_dir = pathlib.Path(args.job).resolve()

    # Quick eligibility check before acquiring any locks (exit 2 for invalid state)
    if not _state_path(job_dir).exists():
        err("Job state not found", job=str(job_dir))
    expected_retry = None
    if args.expected_retry_at is not None:
        try:
            expected_retry = _parse_iso(args.expected_retry_at).astimezone(timezone.utc)
        except (ValueError, OverflowError) as exc:
            err(f"--expected-retry-at must be timezone-aware ISO 8601: {exc}")
    _guard_run(read_state(job_dir), expected_retry)

    lock = WorkerLock()
    if not lock.acquire():
        err("Another Claude job is running on this host (worker lock held)")

    original_sigint = signal.getsignal(signal.SIGINT)
    original_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        _cmd_run_locked(job_dir, lock, original_sigint, original_sigterm, expected_retry)
    finally:
        signal.signal(signal.SIGINT, original_sigint)
        signal.signal(signal.SIGTERM, original_sigterm)
        lock.release()


def _cmd_run_locked(  # noqa: C901
    job_dir: pathlib.Path,
    lock: WorkerLock,
    original_sigint: Any,
    original_sigterm: Any,
    expected_retry: datetime | None,
) -> None:
    """Runs holding the global worker lock. All paths end with out() → sys.exit(),
    which unwinds cmd_run's finally to release the lock exactly once."""
    lock_fd = lock.fd
    cancel_flag = job_dir / CANCEL_FLAG

    # Re-read and revalidate under job lock, then mark running+worker_pid atomically.
    with _JobLock(job_dir):
        state = read_state(job_dir)
        _guard_run(state, expected_retry)
        if state["status"] == "waiting_quota":
            # Claim before either external call. A duplicate wake cannot spend this window again.
            state["last_quota_retry_at"] = state["next_retry_at"]
            state["next_retry_at"] = None
        state["status"] = "running"
        state["worker_pid"] = os.getpid()
        state["child_pid"] = None
        _write_state_preserve_schedule_unlocked(job_dir, state)

    project = pathlib.Path(state["project"])
    job_store = project / ".research" / "claude-jobs"
    timeout_seconds = state.get("timeout_seconds", 1200)

    # Shared cancel flag (signal handler + cancel_flag file)
    cancelled_ref: list[bool] = [False]
    child_pgid_ref: list[int | None] = [None]

    def _handle_signal(signum: int, frame: Any) -> None:
        cancelled_ref[0] = True
        pgid = child_pgid_ref[0]
        if pgid is not None:
            _kill_pgid(pgid, signal.SIGTERM)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    def _finish(new_state: dict) -> None:
        """Write final state (preserving on-disk schedule_id) and exit 0.

        Holds the job lock during the write so a concurrent cmd_cancel racing
        post-model snapshot cannot be silently lost. If the cancel flag is set
        at the moment we acquire the lock, the final state is always cancelled.
        """
        with _JobLock(job_dir):
            if (cancel_flag.exists() or cancelled_ref[0]) and new_state.get("status") != "cancelled":
                new_state["status"] = "cancelled"
                new_state["cancelled_at"] = _utc_iso()
                new_state["worker_pid"] = None
                new_state["child_pid"] = None
            _write_state_preserve_schedule_unlocked(job_dir, new_state)
        out(_status_view(new_state))

    # --- Pre-model checks (operational failures → needs_attention) ---
    def _attention(reason: str, exc_text: str = "") -> None:
        state["status"] = "needs_attention"
        state["attention_reason"] = reason[:MAX_RESULT_CHARS]
        if exc_text:
            state["last_error"] = exc_text[:MAX_RESULT_CHARS]
        state["worker_pid"] = None
        state["child_pid"] = None
        _finish(state)

    # Snapshot comparison
    try:
        current_snap = take_snapshot(project, job_store)
    except Exception as exc:
        _attention(f"Snapshot failed: {exc}")

    if snapshots_differ(state["snapshot"], current_snap):
        state["snapshot"] = current_snap
        _attention("Workspace changed since last snapshot; review before resuming")

    # Preflight env
    try:
        preflight_env()
    except RuntimeError as exc:
        _attention(str(exc))

    # Check cancel before auth
    if cancel_flag.exists() or cancelled_ref[0]:
        state["status"] = "cancelled"
        state["cancelled_at"] = _utc_iso()
        state["worker_pid"] = None
        _finish(state)

    def _auth_on_spawn(pid: int) -> None:
        with _JobLock(job_dir):
            state["child_pid"] = pid
            _write_state_preserve_schedule_unlocked(job_dir, state)

    def _auth_on_cleanup() -> None:
        with _JobLock(job_dir):
            state["child_pid"] = None
            _write_state_preserve_schedule_unlocked(job_dir, state)

    # Auth (cancel-aware, time-bounded, inherits lock fd)
    try:
        _run_auth(state["claude"], cancel_flag, cancelled_ref, lock_fd, timeout_seconds,
                  on_spawn=_auth_on_spawn, on_cleanup=_auth_on_cleanup)
    except (RuntimeError, OSError) as exc:
        msg = str(exc)
        if "Cancelled" in msg or cancelled_ref[0]:
            state["status"] = "cancelled"
            state["cancelled_at"] = _utc_iso()
            state["worker_pid"] = None
            _finish(state)
        _attention(f"Auth preflight failed: {type(exc).__name__}: {msg[:MAX_RESULT_CHARS]}")

    # Check cancel after auth
    if cancel_flag.exists() or cancelled_ref[0]:
        state["status"] = "cancelled"
        state["cancelled_at"] = _utc_iso()
        state["worker_pid"] = None
        _finish(state)

    # Load plan/task (operational errors → needs_attention)
    attempt = state["attempts"] + 1
    is_continuation = state.get("session_started", False)
    files = {"APPROVED PLAN": state["plan_file"], "CURRENT TASK": state["task_file"]}
    if state.get("recovery_note"):
        files["SUPERVISOR RECOVERY NOTE"] = state["recovery_note"]
    receipt = state.get("delivered_prompt")
    delivered = {}
    if (is_continuation and isinstance(receipt, dict) and receipt.get("session_id") == state["session_id"]
            and isinstance(receipt.get("documents"), dict)):
        delivered = {label: version for label, version in receipt["documents"].items()
                     if label in files and isinstance(version, dict)
                     and isinstance(version.get("chars"), int) and version["chars"] >= 0
                     and isinstance(version.get("sha256"), str)}
    try:
        prompt, versions = _build_prompt(files, delivered)
    except (OSError, ValueError) as exc:
        _attention(f"Cannot read instructions: {exc}")
    argv = _build_claude_argv(state, is_continuation)
    stdout_path = _attempt_stdout_path(job_dir, attempt)
    stderr_path = _attempt_stderr_path(job_dir, attempt)

    with _JobLock(job_dir):
        state["attempts"] = attempt
        # A crash can leave the session with either version of a changed document.
        # Keep only versions known to be current until this turn consumes its input.
        state["delivered_prompt"] = {
            "session_id": state["session_id"],
            "documents": {label: versions[label] for label, old in delivered.items()
                          if old["sha256"] == versions[label]["sha256"]},
        }
        _write_state_preserve_schedule_unlocked(job_dir, state)

    # --- Model subprocess lifecycle ---
    proc: subprocess.Popen | None = None
    child_pgid: int | None = None
    timed_out = False
    exit_code = -1
    final_result: dict | None = None
    first_error: dict | None = None
    permission_denials: list[str] = []
    has_malformed = False
    prompt_input = None

    try:
        # Verify CLI is executable before spawning (operational check)
        claude_path = state["claude"]
        if not os.path.isfile(claude_path) or not os.access(claude_path, os.X_OK):
            raise OSError(f"Claude executable not found or not executable: {claude_path}")

        # A pipe accepts small writes even when the CLI exits without reading.
        # The shared file offset tells us how much stdin the child actually read.
        prompt_input = tempfile.TemporaryFile(dir=job_dir)
        prompt_size = prompt_input.write(prompt.encode("utf-8"))
        prompt_input.seek(0)
        with stdout_path.open("wb") as stdout_f, stderr_path.open("wb") as stderr_f:
            pass_fds = (lock_fd,) if lock_fd is not None else ()
            proc = subprocess.Popen(
                argv,
                stdin=prompt_input,
                stdout=stdout_f,
                stderr=stderr_f,
                cwd=str(project),
                start_new_session=True,
                close_fds=True,
                pass_fds=pass_fds,
            )

        try:
            child_pgid = os.getpgid(proc.pid)
        except OSError:
            child_pgid = proc.pid
        child_pgid_ref[0] = child_pgid

        with _JobLock(job_dir):
            state["child_pid"] = proc.pid
            _write_state_preserve_schedule_unlocked(job_dir, state)

        deadline = time.monotonic() + timeout_seconds
        session_id_saved = is_continuation  # if continuing, session_id already set

        while True:
            ret = proc.poll()
            if ret is not None:
                break
            if not session_id_saved:
                sid = _extract_session_id_from_file(stdout_path)
                if sid:
                    with _JobLock(job_dir):
                        state["session_id"] = sid
                        state["session_started"] = True
                        _write_state_preserve_schedule_unlocked(job_dir, state)
                    session_id_saved = True
            if cancel_flag.exists() or cancelled_ref[0]:
                cancelled_ref[0] = True
                _terminate_pgid(child_pgid)
                break
            if time.monotonic() > deadline:
                timed_out = True
                _terminate_pgid(child_pgid)
                break
            time.sleep(0.1)

        if proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_pgid(child_pgid, signal.SIGKILL)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass

        exit_code = proc.returncode if proc.returncode is not None else -1

        # Drain session_id one final time (handles fast exit before first poll)
        if not session_id_saved:
            sid = _extract_session_id_from_file(stdout_path)
            if sid:
                state["session_id"] = sid
                state["session_started"] = True

        final_result, first_error, permission_denials, has_malformed, acknowledged = _parse_stream_output(
            stdout_path, state["session_id"], prompt)
        successful_turn = (final_result and final_result.get("session_id") == state["session_id"]
                           and final_result.get("is_error") is False and final_result.get("subtype") == "success"
                           and exit_code == 0)
        if ((acknowledged or successful_turn) and not has_malformed and state["session_started"]
                and os.lseek(prompt_input.fileno(), 0, os.SEEK_CUR) == prompt_size):
            state["delivered_prompt"] = {"session_id": state["session_id"], "documents": versions}

        # Kill any surviving group members (orphan grandchildren)
        _kill_pgid(child_pgid, signal.SIGTERM)
        time.sleep(0.1)
        _kill_pgid(child_pgid, signal.SIGKILL)

        # Post-run snapshot — failure is itself needs_attention
        try:
            post_snap = take_snapshot(project, job_store)
        except Exception as exc:
            state["snapshot"] = state.get("snapshot", {})  # keep prior as evidence
            state["worker_pid"] = None
            state["child_pid"] = None
            _attention(f"Post-run snapshot failed: {exc}")
        state["snapshot"] = post_snap
        state["worker_pid"] = None
        state["child_pid"] = None

    except Exception as exc:
        # Operational/spawn error: preserve partial code, leave inspectable state
        if child_pgid is not None:
            _kill_pgid(child_pgid, signal.SIGKILL)
        state["worker_pid"] = None
        state["child_pid"] = None
        _attention(
            f"Runner error during model execution: {type(exc).__name__}",
            str(exc)[:MAX_RESULT_CHARS],
        )
    finally:
        if prompt_input is not None:
            prompt_input.close()

    # --- Classify outcome ---

    if cancelled_ref[0]:
        state["status"] = "cancelled"
        state["cancelled_at"] = _utc_iso()
        _finish(state)

    if timed_out:
        state["status"] = "needs_attention"
        state["attention_reason"] = f"Timed out after {timeout_seconds}s"
        _finish(state)

    if has_malformed:
        state["status"] = "needs_attention"
        state["attention_reason"] = "Malformed NDJSON lines in CLI output"
        state["last_error"] = (
            str(first_error.get("result", ""))[:MAX_RESULT_CHARS] if first_error else "malformed output"
        )
        _finish(state)

    nonempty_denials = [d for d in permission_denials if d]

    if (final_result
            and final_result.get("type") == "result"
            and final_result.get("is_error") is False
            and final_result.get("subtype") == "success"
            and exit_code == 0
            and not nonempty_denials):
        state["status"] = "awaiting_review"
        state["last_result"] = str(final_result.get("result", ""))[:MAX_RESULT_CHARS]
        _finish(state)

    if nonempty_denials:
        state["status"] = "needs_attention"
        state["attention_reason"] = "Permission denied by CLI"
        state["last_error"] = str(nonempty_denials[:3])[:MAX_RESULT_CHARS]
        _finish(state)

    is_quota, explicit_reset = _detect_quota_in_output(stdout_path)
    if not is_quota and final_result and final_result.get("is_error"):
        if _is_quota_message(str(final_result.get("result", ""))):
            is_quota = True

    if is_quota:
        qf = state["quota_failures"] + 1
        max_retries = state.get("max_quota_retries", 12)
        state.update(quota_failures=qf, quota_reset_at=None, retry_source=None,
                     verified_retry_at=None, next_retry_at=None)
        if qf > max_retries:
            state["status"] = "needs_attention"
            state["attention_reason"] = f"Quota exhausted after {qf} quota failures"
        else:
            state["status"] = "waiting_quota"
            if explicit_reset is not None:
                state["quota_reset_at"] = explicit_reset.isoformat()
                state["retry_source"] = "quota_event"
                if _observed_session(state):
                    state["next_retry_at"] = (explicit_reset + RESET_BUFFER).isoformat()
        _finish(state)

    if first_error:
        err_text = str(first_error.get("result", first_error))[:MAX_RESULT_CHARS]
    elif final_result:
        err_text = str(final_result.get("result", final_result))[:MAX_RESULT_CHARS]
    else:
        err_text = f"No final result; exit code {exit_code}"
    state["status"] = "needs_attention"
    state["attention_reason"] = "Run failed without recognized quota signal"
    state["last_error"] = err_text
    _finish(state)


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def build_parser() -> _JSONArgumentParser:
    p = _JSONArgumentParser(
        prog="claude_job.py",
        description="Durable Claude Code job runner. All output is JSON.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    pi = sub.add_parser("init", help="Create a new job")
    pi.add_argument("--project", required=True, help="Existing project directory")
    pi.add_argument("--plan", required=True, help="Approved plan file (copied)")
    pi.add_argument("--task", required=True, help="Task file (copied)")
    pi.add_argument("--claude", default=None, help="Path to claude executable")
    pi.add_argument("--model", default=None, help="Model alias")
    pi.add_argument("--timeout-seconds", type=int, default=1200)
    pi.add_argument("--max-quota-retries", type=int, default=12)

    ps = sub.add_parser("status", help="Read job state")
    ps.add_argument("job", metavar="JOB")

    pr = sub.add_parser("run", help="Execute a ready or due job")
    pr.add_argument("job", metavar="JOB")
    pr.add_argument("--expected-retry-at",
                    help="For a one-shot wake, run only the waiting job with this exact verified due time")

    pd = sub.add_parser("defer", help="Reschedule a waiting_quota job")
    pd.add_argument("job", metavar="JOB")
    pd.add_argument("--until", required=True,
                    help="Verified absolute retry time, including the 60-second reset buffer (ISO 8601 with timezone)")

    prec = sub.add_parser("recover", help="Reset needs_attention/abandoned running job")
    prec.add_argument("job", metavar="JOB")
    prec.add_argument("--note-file", required=True, help="Supervisor recovery note")

    pa = sub.add_parser("accept", help="Mark reviewed job completed with evidence")
    pa.add_argument("job", metavar="JOB")
    pa.add_argument("--evidence", required=True, help="Evidence file")

    pv = sub.add_parser("revise", help="Submit revised task for awaiting_review job")
    pv.add_argument("job", metavar="JOB")
    pv.add_argument("--task", required=True, help="Revised task file")

    pc = sub.add_parser("cancel", help="Cancel a job")
    pc.add_argument("job", metavar="JOB")

    psch = sub.add_parser("schedule", help="Record schedule ID from Codex heartbeat")
    psch.add_argument("job", metavar="JOB")
    psch.add_argument("--id", required=True, help="Schedule ID from automation_update")

    return p


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    dispatch = {
        "init": cmd_init,
        "status": cmd_status,
        "run": cmd_run,
        "defer": cmd_defer,
        "recover": cmd_recover,
        "accept": cmd_accept,
        "revise": cmd_revise,
        "cancel": cmd_cancel,
        "schedule": cmd_schedule,
    }
    try:
        dispatch[args.command](args)
    except SystemExit:
        raise
    except json.JSONDecodeError as exc:
        err(f"JSON parse error: {exc}")
    except FileNotFoundError as exc:
        err(f"File not found: {exc}")
    except PermissionError as exc:
        err(f"Permission error: {exc}")
    except Exception as exc:  # noqa: BLE001
        err(f"Unexpected error: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()

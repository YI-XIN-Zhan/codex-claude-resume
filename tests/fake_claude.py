#!/usr/bin/env python3
"""Synthetic external CLI boundary. Never imports or replaces runner internals."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time


def emit(value):
    print(json.dumps(value), flush=True)


args = sys.argv[1:]
is_auth = "auth" in args and "status" in args
mode = os.environ.get("TEST_CLAUDE_MODE", "success")
prompt = "" if is_auth else (None if mode in ("no_read_stdin", "unread_quota") else sys.stdin.read())
log = Path(os.environ["TEST_CLAUDE_LOG"])
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"kind": "auth" if is_auth else "model", "argv": args,
                             "prompt": prompt, "cwd": os.getcwd(), "pid": os.getpid()}) + "\n")

if is_auth:
    auth_mode = os.environ.get("TEST_CLAUDE_AUTH", "ok")
    if auth_mode in ("sleep", "wait_for_release"):
        Path(os.environ["TEST_CLAUDE_PID_FILE"]).write_text(json.dumps({"parent": os.getpid()}))
        if auth_mode == "sleep":
            while True:
                time.sleep(0.1)
        auth_release = Path(os.environ["TEST_CLAUDE_AUTH_RELEASE"])
        while not auth_release.exists():
            time.sleep(0.03)
    if auth_mode == "malformed":
        print("not JSON auth status", flush=True)
        sys.exit(1)
    auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
            "email": "private-account@example.invalid", "userId": "private-user-id"}
    if auth_mode == "logged_out":
        auth["loggedIn"] = False
    elif auth_mode == "api_key":
        auth["authMethod"] = "api_key"
    elif auth_mode == "other_provider":
        auth["apiProvider"] = "bedrock"
    elif auth_mode == "provider_missing":
        del auth["apiProvider"]
    emit(auth)
    sys.exit(0)

session_flag = "--resume" if "--resume" in args else "--session-id"
session = os.environ.get("TEST_CLAUDE_SESSION_ID", args[args.index(session_flag) + 1])
if not os.environ.get("TEST_CLAUDE_SKIP_INIT"):
    emit({"type": "system", "subtype": "init", "session_id": session})
calls = [json.loads(line) for line in log.read_text().splitlines()]
model_count = sum(item["kind"] == "model" for item in calls)
failure = {"type": "result", "subtype": "error_during_execution", "is_error": True,
           "session_id": session, "result": "The operation failed."}
success = {"type": "result", "subtype": "success", "is_error": False,
           "session_id": session, "result": "Code written. Tests are for Codex.",
           "permission_denials": []}

if mode in ("unread_quota", "consumed_quota"):
    if mode == "consumed_quota":
        emit({"type": "assistant", "session_id": session, "error": "rate_limit",
              "message": {"role": "assistant", "model": "<synthetic>",
                          "content": [{"type": "text", "text": "You've hit your limit."}]}})
    failure["result"] = "You've hit your limit. Please try again later."
    emit(failure)
    sys.exit(1)

if mode in ("no_read_stdin", "wait_for_release"):
    Path(os.environ["TEST_CLAUDE_PID_FILE"]).write_text(json.dumps({"parent": os.getpid()}))
    if mode == "no_read_stdin":
        while True:
            time.sleep(0.1)
    release = Path(os.environ["TEST_CLAUDE_RELEASE"])
    while not release.exists():
        time.sleep(0.03)

if mode == "sleep":
    Path("result.py").write_text("PARTIAL\n", encoding="utf-8")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    pid_file = os.environ.get("TEST_CLAUDE_PID_FILE")
    if pid_file:
        Path(pid_file).write_text(json.dumps({"parent": os.getpid(), "child": child.pid}))
    while True:
        time.sleep(0.1)

if mode in ("quota", "quota_ambiguous_clock", "quota_exit_zero") or (mode == "quota_then_success" and model_count == 1):
    emit({"type": "assistant", "session_id": session,
          "message": {"role": "assistant", "model": "fixture-model",
                      "content": [{"type": "tool_use", "name": "Write", "id": "partial-edit",
                                   "input": {"file_path": "result.py", "content": "PARTIAL\n"}}]}})
    Path("result.py").write_text("PARTIAL\n", encoding="utf-8")
    failure["result"] = "You've hit your limit. Please try again later."
    if mode == "quota_ambiguous_clock":
        failure["result"] = "You've hit your limit · resets 9pm (local timezone unknown)."
    emit(failure)
    sys.exit(0 if mode == "quota_exit_zero" else 1)

if mode in ("rejected_quota", "rejected_without_result", "unknown_rate_schema", "api429", "warning", "rejected_then_success"):
    event = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed_warning" if mode == "warning" else "rejected",
        "rate_limit_type": os.environ.get("TEST_CLAUDE_LIMIT_TYPE", "five_hour")}}
    if mode == "unknown_rate_schema":
        event["rate_limit_info"]["rate_limit_type"] = "organization_tokens"
    if mode == "api429":
        event = {"type": "error", "error": {"type": "rate_limit_error", "status": 429,
                                             "message": "Too many requests"}}
    if "TEST_CLAUDE_RESET" in os.environ:
        event.setdefault("rate_limit_info", {})["resets_at"] = json.loads(os.environ["TEST_CLAUDE_RESET"])
    if os.environ.get("TEST_CLAUDE_CAMEL_CASE"):
        info = event["rate_limit_info"]
        info["rateLimitType"] = info.pop("rate_limit_type")
        if "resets_at" in info:
            info["resetsAt"] = info.pop("resets_at")
    emit(event)
    if mode == "rejected_without_result":
        sys.exit(1)
    emit(success if mode in ("warning", "rejected_then_success") else failure)
    sys.exit(0 if mode in ("warning", "rejected_then_success") else 1)

if mode == "malformed":
    print("{broken JSON", flush=True)
    sys.exit(0)
if mode == "malformed_then_success":
    print("{broken JSON before final result", flush=True)
    emit(success)
    sys.exit(0)
if mode == "success_then_malformed":
    emit(success)
    print("{broken JSON after final result", flush=True)
    sys.exit(0)
if mode == "no_result":
    emit({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Working"}]}})
    sys.exit(0)
if mode == "crash":
    print("synthetic CLI crash", file=sys.stderr, flush=True)
    sys.exit(3)
if mode == "permission_denial":
    success["permission_denials"] = [{"tool_name": "Bash", "tool_use_id": "denied-1", "tool_input": {"command": "pytest"}}]
    emit(success)
    sys.exit(0)
if mode == "success_nonzero":
    emit(success)
    sys.exit(3)
if mode == "failed_result_zero":
    emit(failure)
    sys.exit(0)
if mode == "long_error":
    failure["result"] = "Synthetic failure: " + "x" * 12000
    emit(failure)
    sys.exit(1)

Path("result.py").write_text("COMPLETE\n", encoding="utf-8")
if mode == "success_orphan":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    Path(os.environ["TEST_CLAUDE_PID_FILE"]).write_text(json.dumps({"parent": os.getpid(), "child": child.pid}))
emit(success)
if mode == "trailing_event":
    emit({"type": "system", "subtype": "status", "status": "idle"})

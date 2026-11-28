#!/usr/bin/env python3
"""Claim one Desktop retry after checking its visible latest turn. Does not operate the UI."""
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
from uuid import UUID


CHAT = "claude_desktop_chat"
CODE = "claude_desktop_code"
ID_FIELD = {CHAT: "conversation_id", CODE: "desktop_session_id"}
READY = {"waiting_quota", "waiting_for_reset", "scheduled", "wake_received"}
STOP_FIELDS = ("blocker", "handoff", "user_took_over", "needs_user_action", "report_complete",
               "observed_resume", "resume_verified", "dispatch_verified_at",
               "desktop_ui_resume_validated", "real_quota_resume_validated", "resume_sent")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def unique_fields(pairs):
    record = {}
    for key, value in pairs:
        require(key not in record, "ambiguous JSON field")
        record[key] = value
    return record


def fingerprint(path):
    stat = path.stat()
    return stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size


def read(path, observed):
    observed[path] = fingerprint(path)
    record = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    require(isinstance(record, dict), "expected a JSON object")
    return record


def instant(value):
    require(isinstance(value, str), "missing timestamp")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    require(parsed.tzinfo is not None, "timestamp needs a UTC offset")
    return parsed.astimezone(timezone.utc)


def no_stops(record):
    for key in STOP_FIELDS:
        value = record.get(key)
        require(value is None or value is False, "existing stop or dispatch marker: " + key)
    # Only null is an empty pending record in the monitor schema.
    require(record.get("pending_dispatch") is None, "pending dispatch")


def ready(record):
    require(record.get("status") in READY, "current status does not permit dispatch")
    no_stops(record)
    require("pending_dispatch" in record, "dispatch history missing")


def check_event(record, prompt):
    ready(record)
    require(record.get("resume_sent") is False, "missing dispatch history")
    require(type(record.get("resume_attempts")) is int and record["resume_attempts"] == 0,
            "an attempt already exists or attempt history is unknown")
    require(record.get("last_dispatch_evidence") is None, "previous dispatch evidence")
    require(record.get("latest_user_prompt") == prompt, "latest user turn changed")


def identity(surface, value):
    require(isinstance(value, str) and value.strip() == value and value, "missing Desktop session ID")
    if surface == CHAT:
        return str(UUID(value))
    if value.startswith("local_"):
        return "local_" + str(UUID(value[6:]))
    return value


def window_stamp(reset):
    return hashlib.sha256(reset.isoformat().encode()).hexdigest()


def check_current(path, surface, conversation, reset, wake, prompt, observed):
    field = ID_FIELD[surface]
    key = identity(surface, conversation)
    event = read(path, observed)
    require(event.get("event_id") == path.parent.name, "event ID mismatch")
    require(event.get("surface") == surface and event.get(field) == conversation, "target mismatch")
    if surface == CHAT:
        require(event.get("conversation_url") == "https://claude.ai/chat/" + conversation,
                "conversation URL mismatch")
    require(instant(event.get("quota_reset_at")) == reset and instant(event.get("next_wake_at")) == wake,
            "callback times differ from the saved booking")
    detected = instant(event.get("detected_at"))
    require(detected < reset and wake == reset + timedelta(seconds=60) and wake <= datetime.now(timezone.utc),
            "booking is invalid or not due")
    banner = event.get("quota_ui_text")
    require(isinstance(banner, str) and banner.strip(), "missing explicit quota evidence")
    check_event(event, prompt)

    events_dir = path.parent.parent
    observed[events_dir] = fingerprint(events_dir)
    state = read(events_dir.parent / "state.json", observed)
    require(state.get("active_resume_event_path") == str(path), "active event changed")
    require(state.get("monitor_status") in READY | {"paused_manual"}, "monitor status unavailable or inactive")
    no_stops(state)
    require(state.get("scheduled_session_id") in (None, conversation), "another session owns the booking")
    if state.get("next_wake_at") is not None:
        require(instant(state["next_wake_at"]) == wake, "another wake owns the booking")
    sessions = state.get("sessions")
    require(isinstance(sessions, list) and all(isinstance(s, dict) for s in sessions),
            "invalid session registry")
    matches = [s for s in sessions if s.get("surface") == surface and identity(surface, s.get(field)) == key]
    require(len(matches) == 1, "no unique registered conversation")
    session = matches[0]
    ready(session)
    require(session.get("event_path") == str(path)
            and instant(session.get("quota_reset_at")) == reset, "registered session changed")
    if surface == CHAT and "conversation_url" in session:
        require(session["conversation_url"] == event["conversation_url"], "registered conversation URL changed")
    receipt = session.get("last_dispatch_evidence")
    receipt_at = None
    if receipt is not None:
        require(isinstance(receipt, dict), "invalid session dispatch evidence")
        receipt_at = instant(receipt.get("verified_at"))
        require(receipt_at <= detected, "session has current dispatch evidence")
    # The registry may retain a previous window's receipt and cumulative attempts.
    attempts = session.get("resume_attempts")
    require(type(attempts) is int and attempts >= 0, "invalid session attempt count")

    limit = state.get("max_resume_attempts_per_session", 12)
    require(type(limit) is int and limit > 0, "invalid session attempt limit")
    limit = min(limit, 12)
    require(attempts < limit, "session attempt limit reached")
    history = {}
    for folder in events_dir.iterdir():
        require(not folder.is_symlink(), "ambiguous link in event archive")
        if folder == path.parent or not folder.is_dir():
            continue
        sibling = folder / "event.json"
        other = read(sibling, observed)
        require(isinstance(other.get("surface"), str) and other["surface"], "unknown sibling surface")
        if other["surface"] != surface or identity(surface, other.get(field)) != key:
            del observed[sibling]
            continue
        require(other.get("event_id") == folder.name, "unidentifiable sibling event")
        other_reset = instant(other.get("quota_reset_at"))
        if other_reset == reset:
            check_event(other, prompt)
        else:
            require(other_reset < reset and instant(other.get("detected_at")) < detected,
                    "a newer quota event exists")
            history.setdefault(window_stamp(other_reset), []).append(other)
    return limit, attempts, receipt_at, detected, history


def past_attempts(events, reservation, detected):
    """Count this window once and reconcile an uncertain action against its own archive."""
    reset = instant(events[0]["quota_reset_at"])
    count = 0
    action_times = []
    work_times = []
    receipts = []
    sent = False
    has_pending = reservation is not None
    if reservation is not None:
        action_times.append(instant(reservation.get("claimed_at")))
    for event in events:
        attempts = event.get("resume_attempts")
        require(type(attempts) is int and attempts >= 0, "invalid past attempt count")
        pending = event.get("pending_dispatch")
        has_pending = has_pending or pending is not None
        sent = sent or event.get("resume_sent") is True
        count = max(count, attempts)
        if isinstance(pending, dict) and "attempted_at" in pending:
            action_times.append(instant(pending["attempted_at"]))
        work = event.get("observed_resume")
        if isinstance(work, dict) and work.get("observed_at") is not None:
            work_times.append(work["observed_at"])
        receipt = event.get("last_dispatch_evidence")
        if isinstance(receipt, dict) and receipt.get("verified_at") is not None:
            receipts.append(receipt["verified_at"])
        if event.get("dispatch_verified_at"):
            receipts.append(event["dispatch_verified_at"])
    if not (count or receipts or has_pending or sent):
        return 0, False
    since = max([reset, *action_times])
    require(since < detected, "previous dispatch overlaps the current quota stop")
    verified = [instant(t) for t in receipts]
    # A direct rejection can simultaneously confirm delivery and identify the next stop.
    confirmed_at_stop = detected in verified and bool(action_times or sent)
    # Older events may record confirmed delivery with only resume_sent=true.
    legacy_delivery = sent and not has_pending and not receipts
    delivered = confirmed_at_stop or legacy_delivery or any(since < t < detected for t in verified)
    require(delivered or (action_times and any(since < instant(t) < detected for t in work_times)),
            "previous dispatch remains unconfirmed")
    return max(count, 1), confirmed_at_stop


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def claim(args):
    original = args.event
    require(original.is_absolute() and original.name == "event.json" and
            not original.is_symlink() and not original.parent.is_symlink(), "expected an absolute event file")
    path = original.resolve(strict=True)
    require(path.parent.parent.name == "resume-events", "event is outside its monitor")
    prompt = sys.stdin.buffer.read().decode("utf-8")
    require(prompt.strip() and args.conversation_id.strip(), "missing visible conversation or latest turn")
    reset, wake = instant(args.reset_at), instant(args.wake_at)
    observed = {}
    limit, attempts, receipt_at, detected, history = check_current(
        path, args.surface, args.conversation_id, reset, wake, prompt, observed)

    monitor = path.parent.parent.parent
    claims = monitor / "dispatch-claims"
    claims.mkdir(mode=0o700, exist_ok=True)
    require(not claims.is_symlink(), "ambiguous claim store")
    sync_directory(monitor)
    key = json.dumps([args.surface, identity(args.surface, args.conversation_id)]).encode()
    prefix = hashlib.sha256(key).hexdigest() + "-"
    marker = claims / (prefix + window_stamp(reset) + ".json")
    # The directory lock serializes the per-session budget even if successive windows race.
    directory = os.open(claims, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        prior_claims = {}
        last_number = 0
        for entry in claims.iterdir():
            if entry.name.startswith(prefix):
                require(entry != marker, "this conversation and reset window already have a dispatch claim")
                prior = read(entry, observed)
                number = prior.get("attempt_number")
                require(type(number) is int and number > 0, "existing dispatch claim has unknown attempt number")
                last_number = max(last_number, number)
                stamp = entry.stem[len(prefix):]
                require(stamp in history, "prior dispatch claim has no matching archived window")
                prior_claims[stamp] = prior
        reconciled = [past_attempts(events, prior_claims.get(stamp), detected) for stamp, events in history.items()]
        archived_attempts = sum(count for count, _ in reconciled)
        if receipt_at == detected:
            require(sum(at_stop for _, at_stop in reconciled) == 1, "current receipt is not tied to one prior action")
        require(receipt_at is not None or attempts <= archived_attempts, "session attempts cannot be attributed")
        number = max(attempts, last_number, archived_attempts) + 1
        require(number <= limit, "session attempt limit reached")
        reservation = {"event_id": path.parent.name, "surface": args.surface,
                       ID_FIELD[args.surface]: args.conversation_id, "quota_reset_at": reset.isoformat(),
                       "claimed_at": datetime.now(timezone.utc).isoformat(), "attempt_number": number,
                       "status": "pending_dispatch"}
        # A partial or empty marker still consumes the window after an interrupted write.
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(reservation, out)
            out.flush()
            os.fsync(out.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)
    require(all(fingerprint(item) == old for item, old in observed.items()), "monitor changed during claim")
    return {"decision": "claimed", "claim_path": str(marker)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path, required=True)
    parser.add_argument("--surface", choices=tuple(ID_FIELD), default=CHAT)
    parser.add_argument("--conversation-id", required=True, help="observed original chat UUID or Desktop Code session ID")
    parser.add_argument("--reset-at", required=True, help="explicit reset saved in the callback")
    parser.add_argument("--wake-at", required=True, help="explicit wake saved in the callback")
    parser.add_argument("--latest-user-stdin", required=True, action="store_true",
                        help="supply the complete latest user message read from the UI on stdin")
    try:
        result = claim(parser.parse_args())
    except (ValueError, OSError, TypeError, OverflowError, RecursionError) as error:
        print(json.dumps({"decision": "skip", "reason": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())

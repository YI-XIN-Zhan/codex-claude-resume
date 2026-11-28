"""Offline Desktop dispatch tests. All mutable monitor records live under a temporary root."""
import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "research-with-claude/scripts/claim_resume.py"
CHAT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
RESET = "2020-04-15T12:30:00+00:00"
WAKE = "2020-04-15T12:31:00+00:00"
PROMPT = "Continue the sample parser.\n保留範例註解。"


def write(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


class DesktopClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.monitor = Path(self.temp.name).resolve()
        self.events = self.monitor / "resume-events"
        self.record = {
            "event_id": "sample-A", "surface": "claude_desktop_chat",
            "conversation_id": CHAT, "conversation_url": "https://claude.ai/chat/" + CHAT,
            "status": "waiting_quota", "latest_user_prompt": PROMPT,
            "detected_at": "2020-04-15T11:15:00+00:00", "quota_reset_at": RESET,
            "next_wake_at": WAKE, "quota_ui_text": "Usage limit reached. Resets at 20:30 (UTC+08:00).",
            "resume_attempts": 0, "pending_dispatch": None, "resume_sent": False,
        }
        self.event = self.events / "sample-A/event.json"
        write(self.event, self.record)
        self.session = {
            "surface": "claude_desktop_chat", "conversation_id": CHAT,
            "event_path": str(self.event), "quota_reset_at": RESET,
            "status": "waiting_quota", "pending_dispatch": None, "resume_attempts": 0,
        }
        self.state = {
            "active_resume_event_path": str(self.event), "sessions": [self.session],
            "monitor_status": "paused_manual", "scheduled_session_id": CHAT, "next_wake_at": WAKE,
        }
        self.store_state()

    def store_state(self):
        write(self.monitor / "state.json", self.state)

    def claim(self, *, event=None, conversation=CHAT, reset=RESET, wake=WAKE, prompt=PROMPT, surface="claude_desktop_chat"):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--event", str(event or self.event),
             "--surface", surface, "--conversation-id", conversation, "--reset-at", reset, "--wake-at", wake,
             "--latest-user-stdin"],
            input=prompt, text=True, capture_output=True, timeout=10)

    def refused(self, **args):
        result = self.claim(**args)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)["decision"], "skip")

    def duplicate(self, **changes):
        event = dict(self.record, event_id="sample-B")
        event.update(changes)
        path = self.events / "sample-B/event.json"
        write(path, event)
        return path

    def claim_at_historical_wake(self):
        result = self.claim()
        self.assertEqual(result.returncode, 0, result.stdout)
        marker = Path(json.loads(result.stdout)["claim_path"])
        # Advance a synthetic timeline while preserving the real helper's claim format.
        write(marker, dict(json.loads(marker.read_text()), claimed_at=WAKE))
        return marker

    def book_later_window(self, **session_changes):
        detected = "2020-04-15T13:20:00Z"
        reset, wake = "2020-04-15T13:30:00Z", "2020-04-15T13:31:00Z"
        event = self.duplicate(detected_at=detected, quota_reset_at=reset, next_wake_at=wake)
        self.state.update(active_resume_event_path=str(event), next_wake_at=wake)
        self.session.update(event_path=str(event), quota_reset_at=reset, **session_changes)
        self.store_state()
        return {"event": event, "reset": reset, "wake": wake}

    def test_first_callback_owns_one_action_replayed_by_a_different_event_dir(self):
        winner = self.claim()
        self.assertEqual(winner.returncode, 0, winner.stderr + winner.stdout)
        self.assertEqual(json.loads(winner.stdout)["decision"], "claimed")
        self.refused()
        other = self.duplicate(quota_reset_at="2020-04-15T20:30:00+08:00")
        self.state["active_resume_event_path"] = self.session["event_path"] = str(other)
        self.store_state()
        self.refused(event=other, reset="2020-04-15T20:30:00+08:00")

    def test_concurrent_processes_get_one_claim(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(lambda _: self.claim(), range(10)))
        self.assertEqual([r.returncode for r in results].count(0), 1)
        self.assertTrue(all(json.loads(r.stdout)["decision"] in {"claimed", "skip"} for r in results))

    def test_callback_rejects_wrong_chat_times_or_latest_turn(self):
        for change in [{"conversation": "different"}, {"reset": WAKE}, {"wake": RESET},
                       {"prompt": PROMPT + "\n"}, {"reset": "2020-04-15T12:30:00"}]:
            with self.subTest(change=change):
                self.refused(**change)
        self.assertEqual(self.claim().returncode, 0)

    def test_malformed_early_or_unverified_window_cannot_claim(self):
        for changes in [
            {"next_wake_at": "2099-04-15T12:31:00Z", "quota_reset_at": "2099-04-15T12:30:00Z"}, {"next_wake_at": RESET}, {"detected_at": WAKE},
            {"quota_ui_text": ""}, {"quota_reset_at": "tomorrow"},
            {"next_wake_at": "2020-04-15T12:29:00Z"},
            {"event_id": "different"}, {"conversation_url": "https://claude.ai/chat/other"},
        ]:
            with self.subTest(changes=changes):
                event = dict(self.record, **changes)
                write(self.event, event)
                self.session["quota_reset_at"] = event["quota_reset_at"]
                self.state["next_wake_at"] = event["next_wake_at"]
                self.store_state()
                self.refused(wake=event["next_wake_at"], reset=event["quota_reset_at"])

    def test_legacy_pending_verified_terminal_locked_or_handoff_wins_in_duplicate(self):
        for change in [{"resume_sent": True}, {"resume_attempts": 1}, {"pending_dispatch": {}},
                       {"dispatch_verified_at": WAKE}, {"last_dispatch_evidence": {}},
                       {"real_quota_resume_validated": True}, {"observed_resume": {}},
                       {"status": "watching_existing_run"}, {"status": "completed"},
                       {"status": "new_unknown_state"}, {"blocker": "mac_locked"},
                       {"report_complete": True}, {"handoff": True}]:
            with self.subTest(change=change):
                self.duplicate(**change)
                self.refused()

    def test_after_manual_unlock_original_event_can_be_claimed_once(self):
        write(self.event, dict(self.record, status="needs_attention", blocker="mac_locked"))
        self.session.update(status="needs_attention", blocker="mac_locked")
        self.store_state()
        self.refused()
        write(self.event, dict(self.record, blocker_detail="Mac was locked", blocker_resolved_at=WAKE))
        self.session.update(status="waiting_quota", blocker=None)
        self.store_state()
        self.assertEqual(self.claim().returncode, 0)
        self.refused()

    def test_unreadable_uncertain_claim_is_never_reissued(self):
        winner = self.claim()
        marker = Path(json.loads(winner.stdout)["claim_path"])
        self.assertEqual(json.loads(marker.read_text())["status"], "pending_dispatch")
        marker.write_bytes(b"")
        self.refused()

    def test_same_conversation_with_case_changed_id_still_uses_one_claim(self):
        self.assertEqual(self.claim().returncode, 0)
        upper = CHAT.upper()
        changes = {"conversation_id": upper, "conversation_url": "https://claude.ai/chat/" + upper}
        other = self.duplicate(**changes)
        self.state["active_resume_event_path"] = self.session["event_path"] = str(other)
        self.state["scheduled_session_id"] = self.session["conversation_id"] = upper
        self.store_state()
        self.refused(event=other, conversation=upper)

    def test_new_explicit_window_with_earlier_receipt_is_eligible(self):
        self.duplicate(detected_at="2020-04-14T11:00:00Z", quota_reset_at="2020-04-14T12:30:00Z",
                       next_wake_at="2020-04-14T12:31:00Z", status="resume_verified",
                       resume_sent=True)
        self.session["last_dispatch_evidence"] = {"verified_at": "2020-04-14T12:33:00Z"}
        self.store_state()
        self.assertEqual(self.claim().returncode, 0)

    def test_independent_work_after_uncertain_action_allows_only_the_new_window(self):
        marker = self.claim_at_historical_wake()
        archived_claim = marker.read_bytes()
        attempted = "2020-04-15T12:32:00Z"
        pending = {"attempted_at": attempted}
        old = dict(self.record, status="needs_attention", pending_dispatch=pending, resume_attempts=1)
        write(self.event, old)
        self.refused()

        callback = self.book_later_window(resume_attempts=1)
        for observation in [None, WAKE, attempted, "2020-04-15T13:20:00Z"]:
            with self.subTest(observation=observation):
                write(self.event, dict(old, observed_resume={"observed_at": observation}))
                self.refused(**callback)
        write(self.event, dict(old, observed_resume={"observed_at": "2020-04-15T12:40:00Z"}))
        new_claim = self.claim(**callback)
        self.assertEqual(new_claim.returncode, 0, new_claim.stdout)
        second = Path(json.loads(new_claim.stdout)["claim_path"])
        self.assertEqual(json.loads(second.read_bytes())["attempt_number"], 2)
        self.assertEqual(json.loads(Path(json.loads(new_claim.stdout)["claim_path"]).read_text())["attempt_number"], 2)
        self.refused(**callback)
        self.refused()
        self.assertEqual(marker.read_bytes(), archived_claim)
        archive = json.loads(self.event.read_text())
        self.assertEqual(archive["pending_dispatch"], pending)
        self.assertFalse(archive["resume_sent"])

    def test_uncertain_claim_without_reconciled_work_blocks_a_later_window(self):
        self.claim_at_historical_wake()
        self.refused(**self.book_later_window())

    def test_prior_delivery_can_be_verified_by_an_immediate_new_quota_rejection(self):
        self.claim_at_historical_wake()
        stopped = "2020-04-15T13:20:00Z"
        callback = self.book_later_window(resume_attempts=1, last_dispatch_evidence={"verified_at": stopped})
        pending = dict(self.record, status="needs_attention", pending_dispatch={"attempted_at": WAKE})
        # The session timestamp alone cannot tell which action was delivered.
        write(self.event, dict(pending, observed_resume={"observed_at": "2020-04-15T12:40:00Z"}))
        self.refused(**callback)
        # The immediate rejection itself is the old action's delivery receipt.
        write(self.event, dict(pending, last_dispatch_evidence={"verified_at": stopped}))
        result = self.claim(**callback)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.refused(**callback)

    def test_pending_without_a_dated_receipt_cannot_use_a_legacy_sent_flag(self):
        old = self.duplicate(detected_at="2020-04-14T11:00:00Z", quota_reset_at="2020-04-14T12:30:00Z",
                             next_wake_at="2020-04-14T12:31:00Z", status="needs_attention",
                             pending_dispatch={"attempted_at": "2020-04-14T12:32:00Z"})
        previous = json.loads(old.read_text())
        write(self.events / "sample-C/event.json", dict(previous, event_id="sample-C", pending_dispatch=None,
                                                       resume_sent=True, status="resume_verified"))
        self.refused()
        write(old, dict(previous, dispatch_verified_at="2020-04-14T12:35:00Z"))
        self.assertEqual(self.claim().returncode, 0)

    def test_passive_legacy_observation_does_not_require_dispatch_chronology(self):
        self.duplicate(detected_at="2020-04-14T11:00:00Z", quota_reset_at="2020-04-14T12:30:00Z",
                       next_wake_at="2020-04-14T12:31:00Z", status="watching_existing_run",
                       observed_resume={"observed_at": "unknown"})
        result = self.claim()
        self.assertEqual(result.returncode, 0, result.stdout)
        marker = Path(json.loads(result.stdout)["claim_path"])
        self.assertEqual(json.loads(marker.read_bytes())["attempt_number"], 1)

    def test_newer_distinct_event_blocks_stale_state(self):
        self.duplicate(detected_at="2020-04-15T17:10:00Z", quota_reset_at="2020-04-15T17:30:00Z",
                       next_wake_at="2020-04-15T17:31:00Z")
        self.refused()

    def test_state_must_still_select_this_event_and_eligible_unique_session(self):
        for changes in [
            {"active_resume_event_path": None}, {"active_resume_event_path": str(self.events / "new/event.json")},
            {"scheduled_session_id": "another"}, {"next_wake_at": "2020-04-15T17:31:00Z"},
            {"sessions": []}, {"sessions": [self.session, self.session]},
            {"sessions": [dict(self.session, status="running")]},
            {"sessions": [dict(self.session, pending_dispatch={})]},
            {"sessions": [dict(self.session, event_path=str(self.monitor / "old" / "event.json"))]},
            {"sessions": [dict(self.session, last_dispatch_evidence={"verified_at": WAKE})]},
            {"monitor_status": "handoff"}, {"pending_dispatch": {}},
        ]:
            with self.subTest(changes=changes):
                write(self.monitor / "state.json", dict(self.state, **changes))
                self.refused()

    def test_fail_closed_on_unreadable_sibling_or_ambiguous_status(self):
        path = self.duplicate()
        path.write_text("{", encoding="utf-8")
        self.refused()
        self.duplicate()
        for missing in ["status", "pending_dispatch", "resume_sent", "resume_attempts"]:
            event = dict(self.record)
            del event[missing]
            write(self.event, event)
            self.refused()

    def test_desktop_code_uses_observed_desktop_id_and_ignores_unrelated_chat(self):
        code = "local_bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        self.duplicate()
        for record in [self.session, self.record]:
            record.pop("conversation_id")
            record.pop("conversation_url", None)
            record.update(surface="claude_desktop_code", desktop_session_id=code)
        self.state["scheduled_session_id"] = code
        self.store_state()
        write(self.event, self.record)
        self.refused(conversation=code)
        self.assertEqual(self.claim(conversation=code, surface="claude_desktop_code").returncode, 0)
        self.refused(conversation=code, surface="claude_desktop_code")

    def test_unrelated_cli_event_does_not_block_chat(self):
        write(self.events / "cli/event.json", {"surface": "interactive_cli", "event_id": "cli",
                                               "cli_session_id": "other"})
        self.assertEqual(self.claim().returncode, 0)

    def test_configured_session_budget_and_twelve_attempt_ceiling(self):
        self.session["last_dispatch_evidence"] = {"verified_at": "2019-04-15T12:15:00Z"}
        for attempts, cap in [(12, 20), (2, 2)]:
            with self.subTest(attempts=attempts, cap=cap):
                self.session["resume_attempts"] = attempts
                self.state["max_resume_attempts_per_session"] = cap
                self.store_state()
                self.refused()

    def test_earlier_claim_counts_toward_budget_when_event_counter_is_zero(self):
        self.state["max_resume_attempts_per_session"] = 1
        self.store_state()
        self.claim_at_historical_wake()
        write(self.event, dict(self.record, observed_resume={"observed_at": "2020-04-15T12:40:00Z"}))
        callback = self.book_later_window()
        self.refused(**callback)
        self.state["max_resume_attempts_per_session"] = 2
        self.store_state()
        self.assertEqual(self.claim(**callback).returncode, 0)

    def test_historical_session_counter_plus_unverified_claim_exhaust_budget(self):
        self.state["max_resume_attempts_per_session"] = 2
        self.session.update(resume_attempts=1, last_dispatch_evidence={"verified_at": "2019-04-01T12:00:00Z"})
        self.store_state()
        self.claim_at_historical_wake()
        write(self.event, dict(self.record, observed_resume={"observed_at": "2020-04-15T12:40:00Z"}))
        callback = self.book_later_window()
        self.refused(**callback)
        self.state["max_resume_attempts_per_session"] = 3
        self.store_state()
        self.assertEqual(self.claim(**callback).returncode, 0)

    def test_archived_events_cannot_be_dispatched_again(self):
        # Exercise each saved event in isolation so another archived record cannot
        # mask a replay bug in the record under test.
        archived = [
            {"status": "resume_verified", "resume_sent": True, "resume_attempts": 1,
             "dispatch_verified_at": WAKE, "last_dispatch_evidence": {"verified_at": WAKE},
             "real_quota_resume_validated": True, "desktop_ui_resume_validated": True},
            {"status": "watching_existing_run", "report_complete": False,
             "observed_resume": {"observed_at": WAKE}},
            {"status": "needs_attention", "blocker": "mac_locked"},
        ]
        for history in archived:
            with self.subTest(status=history["status"]):
                write(self.event, dict(self.record, **history))
                self.refused()
                self.assertFalse((self.monitor / "dispatch-claims").exists())


if __name__ == "__main__":
    unittest.main()

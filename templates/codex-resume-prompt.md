# Codex resume prompt

Use this as the saved prompt for a schedule attached to the same Codex chat. During setup, replace every placeholder with the actual local value:

- `[PROJECT_ROOT]`: absolute path to this repo.
- `[STATE_PATH]`: absolute path to `.research/claude-monitor/state.json`.
- `[SCHEDULE_ID]`: the ID returned by the native scheduling tool. Reuse a matching schedule when available.

This file is a template, not an installed schedule.

---

Resume the selected Claude Desktop or CLI conversation after a verified subscription usage limit. Preserve the user's requested scope in every booking. A single-check request ends after the check. A request to supervise through completion covers later verified quota windows on this task and ends when its deliverable is verified, the user cancels, or a blocker needs their intervention.

Project: [PROJECT_ROOT]
State file: [STATE_PATH]
Schedule ID: [SCHEDULE_ID]

## When the user requests a booking

1. Read local state and identify the registered task, original session, interface, and working directory. If state is missing or unclear, pause and ask for the missing information. Do not create a replacement task.
2. Allow only one pending booking. Preserve another session's booking unless the user explicitly requests a replacement. Store the selected session in `scheduled_session_id`.
3. Confirm that the latest unfinished turn stopped because of a subscription limit. An earlier stopped stage can remain visible while the current turn streams or runs tools. A percentage warning, generic HTTP 429, login error or manual stop is insufficient to book.
4. Confirm that the user has disabled paid extra usage. Use only the existing subscription; do not buy credits, switch accounts or providers, or weaken permissions.
5. Read the exact reset date, time, and timezone. Store `quota_reset_at` and schedule exactly 60 seconds later. Save the event path with the selected session and as `active_resume_event_path` in the monitor state. Missing, malformed, or previously estimated times require one notice and no booking or Claude call.
6. Save the paused configuration, then use the native scheduler for one occurrence, bound to this event. Include the original task, supervision scope and requested deliverable in its instructions. Confirm success and the actual next occurrence including its date before reporting a booking. If a single occurrence cannot be verified, leave the schedule paused.

## When the schedule wakes

1. Match the waking event to the pending booking. Ignore a superseded callback without touching its replacement. For a match, restore the saved configuration with status PAUSED and confirm before acting. Check the selected conversation, reset window and due time. An early or unidentified event cannot dispatch.
2. Verify current allowance and that extra paid usage is still disabled. Time passing alone does not prove recovery; do not send a Claude request just to probe quota.
3. Check the latest turn and activity. Preserve drafts, unanswered questions, permission prompts, new user instructions, and manual stops. If the user is interacting with the window, leave it alone. Skip dispatch for completed, canceled or archived work. If the task is already running or resuming, proceed directly to step 8.
4. For Desktop, reserve one action per conversation and reset window with `research-with-claude/scripts/claim_resume.py`. The [recovery guide](../research-with-claude/references/recovery.md) describes its arguments and the event record. Only a successful claim permits an action. Persist `pending_dispatch` and recheck the visible turn immediately before acting. A pending, verified or uncertain attempt consumes this window.
5. Keep Desktop work in its original conversation and interactive CLI work in its original terminal. If the task already uses the bundled runner, run `claude_job.py run JOB --expected-retry-at BOOKED_DUE_ISO` with the absolute due time from this booking. A stale wake then skips a later reset window.
6. On Desktop, prefer the quota-specific retry control inside the latest interrupted response. If it is absent and the composer is empty, send one short continuation. A locked Mac or a frozen interface requires a fresh inspection after unlock. For a runner, resume the saved session with a short instruction when it already has the current plan and task. Supply new or unconfirmed requirements as needed. Example continuation:

   > Continue the unfinished, authorized work from where the usage limit interrupted it. Check existing progress and preserve completed work. Resume only unfinished subtasks. Do not expand scope or add paid usage. If the task is complete or needs my answer, stop and explain.

7. Mark `resume_sent` only with evidence tying delivery to this specific action in the original conversation. Save its time, method and receipt. If later work is visible but the cause is unclear, record the activity and observation time separately. Retain the uncertain attempt, pending marker and durable claim. That window is spent.
8. Clear `next_wake_at` and `scheduled_session_id` only for the booking just consumed. Leave the schedule paused. If supervision through completion was requested, follow the steps below from this same Codex turn.

## When supervising through completion

While the task is running, wait between read-only observations of the original conversation or runner in the current turn. Keep routine polling off the scheduler. Silence between updates and old progress-panel entries do not establish completion. If the latest unfinished turn stops on a new verified quota window, book one check at its reset plus 60 seconds under the existing authorization. Follow the [recovery guide](../research-with-claude/references/recovery.md) to roll the event forward while preserving earlier receipts, uncertain attempts, claims and the cumulative limit of at most 12 attempts.

Read the final report in the original conversation or open the linked deliverable and check its contents against the request. Return a brief summary of the substantive result, material limitations and its available link or file path in the user's language. If the final artifact is inaccessible, report the specific access needed and what you could verify.

## Manual checks and failures

If the user explicitly requests an immediate check after reset, apply the same safeguards without inventing a booking or overwriting another pending booking.

On an unknown error, missing access, unclear timing, or an unidentifiable session, stay paused and report the specific issue once. Never submit or modify the user's draft, answer questions for them, or increase permissions.

Record schedule registration, background access, same-session continuation, and real quota recovery separately. Mark only observed results as verified. Do not infer real quota recovery from a controlled test.

Keep records local and read only the necessary recent events. Avoid full-history scans, credential output, and repetitive status reports. Report verified bookings, confirmed resumes, the requested outcome, and issues requiring user action.

When the user cancels, pause the schedule and clear its pending session and wake time. Canceling this schedule does not stop a Claude task that is already running.

# codex-claude-resume

A manual workflow for resuming an existing Claude Desktop or CLI conversation with Codex after a subscription usage-limit reset.

**Report the limit → schedule one check → resume the same session → pause again.**

The repository includes the [Codex skill](research-with-claude/SKILL.md), its CLI runner, and the Desktop retry helper. Codex schedules the wake-up. The helper records which conversation and reset window may receive a retry.

## Requirements

- Codex with native scheduling and access to your local Claude Code work.
- Claude Code signed in with your subscription; paid extra usage disabled.
- Your computer awake and online, with Codex and Claude available when the check runs.
- Python 3.10 or newer on macOS or Linux for the bundled tools. Desktop recovery also needs access to the original, unlocked window.

## Quick start

### 1. Open this repo in Codex

```bash
git clone https://github.com/YI-XIN-Zhan/codex-claude-resume.git
cd codex-claude-resume
```

### 2. Set up once

Paste into a Codex chat:

```text
Read research-with-claude/SKILL.md and templates/codex-resume-prompt.md in this checkout.
Use the recovery rules and helper scripts from this directory.
Set up this workflow for my existing Claude Code task.
Confirm the original session and that paid extra usage is off.
Create local state from examples/state.example.json.
Reuse or create a schedule, and keep it paused until I request a resume.
```

### 3. When Claude hits a limit

Return to the same chat and send:

```text
Claude hit its usage limit. Please arrange a resume.
Task: [task name and original Desktop conversation or CLI session]
Reset time: [date, time, and timezone shown by Claude]
Check one minute after reset, continue the same task, then pause again.
```

Replace the bracketed fields. Codex should confirm the booking or explain why it cannot schedule it.

For a one-time resume, report the limit manually. To supervise the same job through delivery, say “Watch this conversation until the report is finished, handle any new subscription limits, and give me a short summary with the report link.” Codex watches the active run in the current chat. Each confirmed interruption with a new reset time gets one check 60 seconds after reset. A usage warning alone leaves the work running.

Only one session can have a pending booking. An unknown reset leaves the schedule paused. On Desktop, Codex uses the latest interrupted turn’s quota-specific retry button when available. It leaves drafts, questions and active work alone. If the Mac is locked, unlock it and request another check in the same Codex chat. At delivery, Codex opens the result and summarizes its findings and limitations.

**Cancel:** “Cancel the pending Claude resume.”

**Without scheduling:** After reset, say “Check and resume my Claude task now, without scheduling.”

## Status

A controlled test covered scheduled wake-up and continuation of the same non-interactive CLI session. An existing Claude Desktop Chat also resumed after a real subscription reset through the retry button in the interrupted response. Desktop Code and interactive terminal input have separate verification status. See the [CLI test report](docs/testing.md).

Local state and credentials stay on your computer. Setup and scheduled runs still consume model usage. Detailed rules are in the [prompt template](templates/codex-resume-prompt.md).

## License

[MIT](LICENSE). Independent project; not affiliated with OpenAI or Anthropic.

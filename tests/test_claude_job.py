"""Black-box integration tests using actual files, subprocesses, and flock."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


HERE = Path(__file__).resolve().parent
RUNNER = HERE.parent / "research-with-claude" / "scripts" / "claude_job.py"
AUTH_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")


class ClaudeJobIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claude-job-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        self.plan = self.root / "approved plan.md"
        self.plan.write_text("Approved research plan: implement the independent parser.\n")
        self.task = self.root / "task.md"
        self.task.write_text("Implement the parser in result.py; Codex owns all testing.\n")
        self.claude = self.root / "synthetic claude"
        shutil.copyfile(HERE / "fake_claude.py", self.claude)
        self.claude.chmod(0o755)
        self.log = self.root / "external-cli-log.jsonl"
        self.env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TMPDIR")
                    if key in os.environ}
        self.env.update(HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.env.update(TEST_CLAUDE_LOG=str(self.log), TEST_CLAUDE_MODE="success")
        self.pid_file = self.root / "external-process-pids.json"
        self.env["TEST_CLAUDE_PID_FILE"] = str(self.pid_file)
        self.release_file = self.root / "external-cli-release"
        self.env["TEST_CLAUDE_RELEASE"] = str(self.release_file)
        self.auth_release_file = self.root / "external-auth-release"
        self.env["TEST_CLAUDE_AUTH_RELEASE"] = str(self.auth_release_file)
        self.addCleanup(self.cleanup_recorded_children)

    def call(self, *args, expected=0, env=None, timeout=15, now=None):
        cli = [sys.executable, str(RUNNER), *map(str, args)]
        if now is not None:
            # Freeze just the runner's quota clock. CLI supervision uses real monotonic time.
            bootstrap = (
                "import runpy, sys; from datetime import datetime; "
                "frozen = datetime.fromisoformat(sys.argv[1]); sys.argv = sys.argv[2:]; "
                "main = runpy.run_path(sys.argv[0])['main']; "
                "main.__globals__['_now_utc'] = lambda: frozen; main()"
            )
            cli[1:1] = ["-c", bootstrap, now.isoformat()]
        result = subprocess.run(cli,
                                env=env or self.env, capture_output=True, text=True,
                                timeout=timeout)
        self.assertEqual(result.returncode, expected,
                         f"command={args!r}\nstdout={result.stdout}\nstderr={result.stderr}")
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError:
            self.fail(f"Runner did not emit one JSON value: {result.stdout!r}; stderr={result.stderr!r}")
        self.assertIsInstance(value, dict)
        return value

    def init_job(self, *extra, project=None):
        return self.call("init", "--project", project or self.project,
                         "--plan", self.plan, "--task", self.task,
                         "--claude", self.claude, *extra)

    def events(self, kind=None):
        values = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return values if kind is None else [value for value in values if value["kind"] == kind]

    @staticmethod
    def timestamp(value):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise AssertionError(f"Timestamp must include a timezone: {value}")
        return parsed.timestamp()

    def due_now(self, job):
        return self.call("defer", job, "--until",
                         (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat())

    def read_state(self, job):
        return json.loads((Path(job) / "state.json").read_text())

    def wait_for(self, predicate, description, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.03)
        self.fail(f"Timed out waiting for {description}")

    @staticmethod
    def process_alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # A terminated grandchild can briefly remain a zombie until the OS reaps it.
        try:
            result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                    text=True, capture_output=True)
        except (PermissionError, FileNotFoundError):
            # Sandbox denial is not evidence that a process has stopped.
            return True
        if result.returncode != 0:
            return True
        return bool(result.stdout.strip()) and not result.stdout.lstrip().startswith("Z")

    def stop_process(self, process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for pipe in (process.stdout, process.stderr):
            if pipe:
                pipe.close()
        self.cleanup_recorded_children()

    def cleanup_recorded_children(self):
        if self.pid_file.exists():
            self.stop_recorded_children(json.loads(self.pid_file.read_text()))

    def stop_recorded_children(self, pids):
        failures = []
        # These are only PIDs emitted by this test's synthetic executable. Do not
        # make cleanup depend on ps, which sandboxed environments may prohibit.
        for pid in pids.values():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                failures.append(f"PID {pid}: {exc}")
        if failures:
            self.fail("Unable to terminate recorded synthetic processes: " + "; ".join(failures))

    def start_runner(self, job):
        process = subprocess.Popen([sys.executable, str(RUNNER), "run", str(job)],
                                   env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, start_new_session=True)
        self.addCleanup(self.stop_process, process)
        return process

    def start_sleeping(self, job):
        self.env["TEST_CLAUDE_MODE"] = "sleep"
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "synthetic Claude and grandchild to start")
        self.wait_for(lambda: self.read_state(job).get("session_started"), "persisted system/init session")
        pids = json.loads(self.pid_file.read_text())
        self.addCleanup(self.stop_recorded_children, pids)
        return process, pids

    def finish_runner(self, process, timeout=10):
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"Runner did not finish within {timeout}s; its recorded children will be cleaned up")
        self.assertEqual(process.returncode, 0, stderr)
        return json.loads(stdout)

    def assert_children_stopped(self, pids):
        self.wait_for(lambda: not any(self.process_alive(pid) for pid in pids.values()),
                      "Claude process group termination")

    def test_partial_quota_defer_same_session_resume_review_accept(self):
        # Catches lost partial files, fresh-session retries, and premature completion.
        initial = self.init_job()
        job = Path(initial["job_dir"])
        self.assertEqual(initial["status"], "ready")
        self.assertEqual(self.events(), [])
        self.env["TEST_CLAUDE_MODE"] = "quota_then_success"
        blocked = self.call("run", job)
        self.assertEqual(blocked["status"], "waiting_quota")
        self.assertTrue(blocked["session_started"])
        self.assertEqual(blocked["session_id"], initial["session_id"])
        self.assertEqual((self.project / "result.py").read_text(), "PARTIAL\n")
        self.assertEqual(blocked["attempts"], 1)
        self.assertEqual(blocked["quota_failures"], 1)
        self.assertIsNone(blocked["next_retry_at"])
        past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        self.call("defer", job, "--until", past)
        resumed = self.call("run", job)
        self.assertEqual(resumed["status"], "awaiting_review")
        self.assertEqual(resumed["session_id"], initial["session_id"])
        self.assertEqual((self.project / "result.py").read_text(), "COMPLETE\n")
        calls = self.events("model")
        self.assertEqual(len(calls), 2)
        self.assertIn("--session-id", calls[0]["argv"])
        self.assertIn("--resume", calls[1]["argv"])
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--resume") + 1], initial["session_id"])
        self.assertRegex(calls[1]["prompt"].lower(), r"partial|remaining|continu")
        evidence = self.root / "review evidence.md"
        evidence.write_text("Codex reviewed the parser and ran the planned checks successfully.\n")
        accepted = self.call("accept", job, "--evidence", evidence)
        self.assertEqual(accepted["status"], "completed")
        self.assertEqual(len(self.events("model")), 2)
        self.call("run", job, expected=2)

    def test_init_copies_inputs_is_unique_and_never_calls_cli(self):
        # Catches mutable source plans, reused jobs, and model calls during init/status.
        first = self.init_job("--model", "sonnet", "--timeout-seconds", "17", "--max-quota-retries", "3")
        second = self.init_job()
        self.assertNotEqual(first["job_dir"], second["job_dir"])
        self.assertNotEqual(first["session_id"], second["session_id"])
        uuid.UUID(first["session_id"])
        self.assertTrue(Path(first["job_dir"]).is_absolute())
        self.assertEqual(Path(first["job_dir"]).parent, self.project.resolve() / ".research" / "claude-jobs")
        self.assertEqual(first["project"], str(self.project.resolve()))
        self.assertEqual(first["claude"], str(self.claude.resolve()))
        for key, expected in {"session_started": False, "attempts": 0, "quota_failures": 0,
                              "next_retry_at": None, "worker_pid": None, "child_pid": None,
                              "schedule_id": None, "timeout_seconds": 17, "max_quota_retries": 3}.items():
            self.assertEqual(first[key], expected, key)
        self.assertIn("snapshot", first)
        job = Path(first["job_dir"])
        self.assertEqual((job / "plan.md").read_text(), self.plan.read_text())
        self.assertEqual((job / "task.md").read_text(), self.task.read_text())
        original_plan = self.plan.read_text()
        original_task = self.task.read_text()
        self.plan.write_text("CHANGED SOURCE PLAN")
        self.task.write_text("CHANGED SOURCE TASK")
        status = self.call("status", job)
        self.assertTrue(status["due"])
        self.assertEqual(self.events(), [])
        self.call("run", job)
        prompt = self.events("model")[0]["prompt"]
        self.assertIn(original_plan.strip(), prompt)
        self.assertIn(original_task.strip(), prompt)
        self.assertNotIn("CHANGED SOURCE", prompt)

    def test_execution_args_restrict_tools_and_use_subscription_auth(self):
        # Catches accidentally allowing Bash/MCP, losing persistence, or invoking a shell.
        job = self.init_job("--model", "sonnet")["job_dir"]
        self.call("run", job)
        self.assertEqual(self.events("auth")[0]["argv"], ["--setting-sources", "", "auth", "status", "--json"])
        model = self.events("model")[0]
        args = model["argv"]
        for flag, expected in {"--output-format": "stream-json", "--tools": "Read,Glob,Grep,Write,Edit",
                               "--allowedTools": "Read,Glob,Grep,Write,Edit", "--permission-mode": "dontAsk",
                               "--setting-sources": "", "--model": "sonnet"}.items():
            self.assertIn(flag, args)
            self.assertEqual(args[args.index(flag) + 1], expected)
        for flag in ("-p", "--verbose", "--strict-mcp-config", "--disable-slash-commands", "--no-chrome"):
            self.assertIn(flag, args)
        self.assertEqual(json.loads(args[args.index("--mcp-config") + 1]), {"mcpServers": {}})
        for forbidden in ("--bare", "--no-session-persistence", "--dangerously-skip-permissions"):
            self.assertNotIn(forbidden, args)
        self.assertEqual(model["cwd"], str(self.project.resolve()))
        self.assertRegex(model["prompt"].lower(), r"codex")

    def test_early_retry_and_status_do_not_invoke_auth_or_model(self):
        # Catches a heartbeat spending quota before next_retry_at.
        self.env["TEST_CLAUDE_MODE"] = "quota"
        job = self.init_job()["job_dir"]
        blocked = self.call("run", job)
        before = self.events()
        self.assertFalse(self.call("status", job)["due"])
        skipped = self.call("run", job)
        self.assertEqual(skipped["status"], "waiting_quota")
        self.assertFalse(skipped["due"])
        self.assertEqual(skipped["attempts"], blocked["attempts"])
        self.assertEqual(self.events(), before)
        self.call("defer", job, "--until", "2030-01-01T00:00:00", expected=2)
        self.call("defer", job, "--until", "not-a-date", expected=2)
        self.assertEqual(self.events(), before)

    def test_subscription_quota_classification_and_success_precedence(self):
        # Catches treating warnings/API 429 as subscription exhaustion or ignoring success.
        scenarios = [("quota", "waiting_quota"), ("quota_exit_zero", "waiting_quota"),
                     ("rejected_quota", "waiting_quota"), ("rejected_without_result", "waiting_quota"),
                     ("unknown_rate_schema", "needs_attention"), ("api429", "needs_attention"),
                     ("warning", "awaiting_review"), ("rejected_then_success", "awaiting_review")]
        for mode, expected in scenarios:
            with self.subTest(mode=mode):
                self.env["TEST_CLAUDE_MODE"] = mode
                job = self.init_job()["job_dir"]
                state = self.call("run", job)
                self.assertEqual(state["status"], expected)
                self.assertEqual(state["quota_failures"], 1 if expected == "waiting_quota" else 0)

    def test_all_recognized_subscription_windows_use_numeric_reset_plus_buffer(self):
        # Catches wrong event types and mistaking seconds for milliseconds.
        reset = int(time.time()) + 7200
        self.env.update(TEST_CLAUDE_MODE="rejected_quota", TEST_CLAUDE_RESET=str(reset))
        for kind in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
            with self.subTest(kind=kind):
                self.env["TEST_CLAUDE_LIMIT_TYPE"] = kind
                state = self.call("run", self.init_job()["job_dir"])
                self.assertEqual(state["status"], "waiting_quota")
                self.assertAlmostEqual(self.timestamp(state["next_retry_at"]), reset + 60, delta=1)

    def test_unknown_reset_waits_without_auth_or_model_until_explicit_defer(self):
        self.env["TEST_CLAUDE_MODE"] = "quota_ambiguous_clock"
        job = self.init_job("--max-quota-retries", "1")["job_dir"]
        state = self.call("run", job)
        self.assertEqual(state["status"], "waiting_quota")
        self.assertIsNone(state["next_retry_at"])
        calls = self.events()
        far_later = datetime.now(timezone.utc) + timedelta(days=90)
        for command in ("status", "run", "run"):
            self.assertFalse(self.call(command, job, now=far_later)["due"])
        self.assertEqual(self.events(), calls)
        due = self.due_now(job)
        self.assertTrue(self.call("status", job)["due"])
        exhausted = self.call("run", job)
        self.assertEqual(exhausted["status"], "needs_attention")
        self.assertEqual(exhausted["quota_failures"], 2)
        self.assertEqual(exhausted["last_quota_retry_at"], due["next_retry_at"])
        self.assertIsNone(exhausted["next_retry_at"])
        self.call("run", job, expected=2)
        self.assertEqual(len(self.events("model")), 2)

    def test_unusable_reset_values_hold_even_with_a_recognized_quota_event(self):
        self.env["TEST_CLAUDE_MODE"] = "rejected_quota"
        for reset in (0, int(time.time())-10, "9 pm", True, None, 10**30):
            with self.subTest(reset=reset):
                self.env["TEST_CLAUDE_RESET"] = json.dumps(reset)
                job = self.init_job()["job_dir"]
                state = self.call("run", job)
                self.assertEqual(state["status"], "waiting_quota")
                self.assertIsNone(state["next_retry_at"])
                calls = self.events()
                self.assertFalse(self.call("run", job)["due"])
                self.assertEqual(self.events(), calls)

    def test_old_or_malformed_retry_time_never_authorizes_a_call(self):
        initial = self.init_job()
        job = initial["job_dir"]
        past = "2020-01-01T00:00:00+00:00"
        legacy = {**initial, "status": "waiting_quota", "attempts": 1, "session_started": True}
        for next_retry in (past, "broken", 123, None):
            with self.subTest(next_retry=next_retry):
                (Path(job)/"state.json").write_text(json.dumps({**legacy, "next_retry_at": next_retry}))
                self.assertFalse(self.call("status", job)["due"])
                self.assertFalse(self.call("run", job)["due"])
                self.assertEqual(self.events(), [])
        self.call("defer", job, "--until", past)
        self.assertTrue(self.call("status", job)["due"])
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")

    def test_buffer_boundary_replayed_reset_and_duplicate_defer_dispatch_once(self):
        base = datetime(2031, 1, 1, tzinfo=timezone.utc)
        reset = base + timedelta(minutes=5)
        due = reset + timedelta(seconds=60)
        self.env.update(TEST_CLAUDE_MODE="rejected_quota", TEST_CLAUDE_CAMEL_CASE="1",
                        TEST_CLAUDE_RESET=str(int(reset.timestamp())))
        job = self.init_job()["job_dir"]
        first = self.call("run", job, now=base)
        self.assertEqual(first["status"], "waiting_quota")
        self.assertEqual(self.timestamp(first["next_retry_at"]), due.timestamp())
        self.call("defer", job, "--until", reset.isoformat(), expected=2)
        before = self.events()
        self.assertFalse(self.call("run", job, now=due-timedelta(milliseconds=1))["due"])
        self.assertEqual(self.events(), before)
        replay = self.call("run", job, now=due)
        self.assertEqual(replay["status"], "waiting_quota")
        self.assertIsNone(replay["next_retry_at"])
        self.assertIn("--resume", self.events("model")[-1]["argv"])
        self.assertEqual(len(self.events("model")), 2)
        self.assertEqual(len(self.events("auth")), 2)
        before = self.events()
        for duplicate in (due, due-timedelta(seconds=1)):
            self.call("defer", job, "--until", duplicate.isoformat(), expected=2)
            self.assertFalse(self.call("status", job, now=due)["due"])
            self.assertFalse(self.call("run", job, now=due)["due"])
        self.assertEqual(self.events(), before)

    def test_quota_before_session_init_cannot_restart_or_guess_a_session(self):
        self.env.update(TEST_CLAUDE_MODE="rejected_quota", TEST_CLAUDE_SKIP_INIT="1",
                        TEST_CLAUDE_RESET=str(int(time.time()) + 3600))
        job = self.init_job()["job_dir"]
        state = self.call("run", job)
        self.assertFalse(state["session_started"])
        self.assertIsNone(state["next_retry_at"])
        calls = self.events()
        later = datetime.now(timezone.utc) + timedelta(days=1)
        self.assertFalse(self.call("status", job, now=later)["due"])
        self.assertFalse(self.call("run", job, now=later)["due"])
        self.call("defer", job, "--until", later.isoformat(), expected=2)
        self.assertEqual(self.events(), calls)

    def test_scheduled_wake_is_bound_to_its_original_window_even_after_later_reset(self):
        base = datetime(2031, 1, 1, tzinfo=timezone.utc)
        first = base + timedelta(hours=1)
        second = first + timedelta(hours=4)
        job = self.init_job()["job_dir"]
        for deadline in (first, second):
            self.call("run", job, "--expected-retry-at", deadline.isoformat(), now=second)
        self.assertEqual(self.events(), [], "A stale wake cannot start a ready job")
        self.env.update(TEST_CLAUDE_MODE="rejected_quota",
                        TEST_CLAUDE_RESET=str(int(first.timestamp()) - 60))
        self.call("run", job, now=base)
        self.env["TEST_CLAUDE_RESET"] = str(int(second.timestamp()) - 60)
        state = self.call("run", job, "--expected-retry-at", first.isoformat(), now=first)
        self.assertEqual(self.timestamp(state["next_retry_at"]), second.timestamp())
        self.assertEqual(len(self.events("model")), 2)
        before = self.events()
        self.call("run", job, "--expected-retry-at", first.isoformat(), now=second)
        self.assertEqual(self.events(), before, "An old wake cannot consume the newer due window")
        self.env["TEST_CLAUDE_MODE"] = "success"
        state = self.call("run", job, "--expected-retry-at", second.isoformat(), now=second)
        self.assertEqual(state["status"], "awaiting_review")
        before = self.events()
        self.call("run", job, "--expected-retry-at", second.isoformat(), now=second)
        self.assertEqual(self.events(), before, "Delivering the same wake twice consumes one turn")

    def test_auth_rejections_are_attention_and_do_not_expose_account_identifiers(self):
        # Catches starting code work with non-subscription or invalid authentication.
        for auth in ("logged_out", "api_key", "other_provider", "malformed"):
            with self.subTest(auth=auth):
                self.env["TEST_CLAUDE_AUTH"] = auth
                state = self.call("run", self.init_job()["job_dir"])
                self.assertEqual(state["status"], "needs_attention")
                self.assertEqual(self.events("model"), [])
                encoded = json.dumps(state)
                self.assertNotIn("private-account@example.invalid", encoded)
                self.assertNotIn("private-user-id", encoded)

    def test_optional_provider_missing_still_allows_subscription_auth(self):
        self.env["TEST_CLAUDE_AUTH"] = "provider_missing"
        state = self.call("run", self.init_job()["job_dir"])
        self.assertEqual(state["status"], "awaiting_review")

    def test_api_credentials_and_cloud_flags_block_before_auth_without_printing_values(self):
        # Catches a supposedly subscription-only run inheriting a paid API route.
        for key in AUTH_ENV:
            with self.subTest(key=key):
                job = self.init_job()["job_dir"]
                env = dict(self.env)
                value = "1" if key.startswith("CLAUDE_CODE_USE_") else "secret-sentinel-do-not-print"
                env[key] = value
                state = self.call("run", job, env=env)
                self.assertEqual(state["status"], "needs_attention")
                self.assertEqual(self.events(), [])
                self.assertNotIn("secret-sentinel-do-not-print", json.dumps(state))
        env = dict(self.env)
        env.update({key: "false" for key in AUTH_ENV if key.startswith("CLAUDE_CODE_USE_")})
        state = self.call("run", self.init_job()["job_dir"], env=env)
        self.assertEqual(state["status"], "awaiting_review")

    def test_nonempty_api_environment_is_rejected_even_when_values_look_false(self):
        # Catches applying cloud-flag truthiness rules to API credentials/URLs.
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
            for value in ("false", "0", "no"):
                with self.subTest(key=key, value=value):
                    job = self.init_job()["job_dir"]
                    env = dict(self.env)
                    env[key] = value
                    before = self.events()
                    state = self.call("run", job, env=env)
                    self.assertEqual(state["status"], "needs_attention")
                    self.assertEqual(self.events(), before, "Preflight must reject before calling auth or the model")

    def test_denied_tools_malformed_missing_final_and_nonzero_exit_need_attention(self):
        # Catches accepting a partially failed or unreviewable implementation.
        for mode in ("permission_denial", "malformed", "no_result", "crash", "success_nonzero", "failed_result_zero"):
            with self.subTest(mode=mode):
                self.env["TEST_CLAUDE_MODE"] = mode
                initial = self.init_job()
                state = self.call("run", initial["job_dir"])
                self.assertEqual(state["status"], "needs_attention")
                self.assertEqual(state["quota_failures"], 0)
                self.assertTrue(state["session_started"])
                self.assertEqual(state["session_id"], initial["session_id"])

    def test_final_result_is_found_before_a_trailing_non_result_event(self):
        self.env["TEST_CLAUDE_MODE"] = "trailing_event"
        state = self.call("run", self.init_job()["job_dir"])
        self.assertEqual(state["status"], "awaiting_review")

    def test_malformed_ndjson_cannot_be_hidden_by_a_success_result(self):
        # Catches silently dropping malformed output and accepting the surviving final result.
        for mode in ("malformed_then_success", "success_then_malformed"):
            with self.subTest(mode=mode):
                self.env["TEST_CLAUDE_MODE"] = mode
                state = self.call("run", self.init_job()["job_dir"])
                self.assertEqual(state["status"], "needs_attention")
                self.assertEqual(state["quota_failures"], 0)

    def test_error_and_result_details_are_retained_but_bounded(self):
        # Catches state growth from copying arbitrarily large CLI failures.
        self.env["TEST_CLAUDE_MODE"] = "long_error"
        state = self.call("run", self.init_job()["job_dir"])
        self.assertEqual(state["status"], "needs_attention")
        self.assertIn("Synthetic failure:", json.dumps(state))

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for child in value.values():
                    yield from strings(child)
            elif isinstance(value, list):
                for child in value:
                    yield from strings(child)

        for value in strings(state):
            self.assertLessEqual(len(value), 8000)

    def test_external_edit_is_preserved_and_requires_reviewed_recovery(self):
        # Catches silently resuming into another person's edits or restoring old files.
        original = self.project / "shared file\nwith newline.py"
        original.write_text("initial\n")
        initial = self.init_job()
        job = initial["job_dir"]
        original.write_text("another person's edit\n")
        state = self.call("run", job)
        self.assertEqual(state["status"], "needs_attention")
        self.assertEqual(self.events(), [])
        self.assertEqual(original.read_text(), "another person's edit\n")
        empty = self.root / "empty-note.md"
        empty.write_text("")
        self.call("recover", job, "--note-file", empty, expected=2)
        note = self.root / "supervisor-note.md"
        note.write_text("Reviewed the intervening edit; it is compatible with the current task.\n")
        recovered = self.call("recover", job, "--note-file", note)
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["session_id"], initial["session_id"])
        self.assertEqual(original.read_text(), "another person's edit\n")
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")
        self.assertIn(note.read_text().strip(), self.events("model")[-1]["prompt"],
                      "The supervisor's reconciliation must reach Claude before it edits again")

    def test_drift_while_waiting_blocks_resume_but_preserves_partial_output(self):
        self.env["TEST_CLAUDE_MODE"] = "quota"
        job = self.init_job()["job_dir"]
        self.call("run", job)
        (self.project / "colleague.py").write_text("new user work\n")
        self.due_now(job)
        before = self.events()
        state = self.call("run", job)
        self.assertEqual(state["status"], "needs_attention")
        self.assertEqual(self.events(), before)
        self.assertEqual((self.project / "result.py").read_text(), "PARTIAL\n")
        self.assertEqual((self.project / "colleague.py").read_text(), "new user work\n")

    def test_generated_caches_and_job_store_changes_do_not_trigger_drift(self):
        job = Path(self.init_job()["job_dir"])
        for name in ("__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"):
            folder = self.project / name
            folder.mkdir()
            (folder / "generated").write_text("cache\n")
        (job / "supervisor-log.md").write_text("job-store metadata\n")
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")

    def test_symlink_target_content_is_not_followed_but_link_retargeting_is_drift(self):
        target = self.root / "outside.txt"
        target.write_text("before\n")
        link = self.project / "linked.txt"
        link.symlink_to(target)
        job = self.init_job()["job_dir"]
        target.write_text("outside changed\n")
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")
        job2 = self.init_job()["job_dir"]
        link.unlink()
        link.symlink_to(self.root / "different-target.txt")
        before = len(self.events("model"))
        self.assertEqual(self.call("run", job2)["status"], "needs_attention")
        self.assertEqual(len(self.events("model")), before)

    def test_non_git_directory_symlink_retargeting_is_detected_without_following_contents(self):
        # Catches os.walk excluding directory symlinks from both files and directories.
        target_a = self.root / "external directory A"
        target_b = self.root / "external directory B"
        target_a.mkdir()
        target_b.mkdir()
        (target_a / "outside.py").write_text("outside version 1\n")
        (target_b / "outside.py").write_text("outside version 2\n")
        link = self.project / "linked directory"
        link.symlink_to(target_a, target_is_directory=True)
        job = self.init_job()["job_dir"]
        (target_a / "outside.py").write_text("outside edits are not project edits\n")
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")
        next_job = self.init_job()["job_dir"]
        link.unlink()
        link.symlink_to(target_b, target_is_directory=True)
        before = self.events()
        self.assertEqual(self.call("run", next_job)["status"], "needs_attention")
        self.assertEqual(self.events(), before)
        self.assertEqual(link.readlink(), target_b)
        self.assertEqual((target_a / "outside.py").read_text(), "outside edits are not project edits\n")

    def test_git_tracked_deletion_is_drift_and_never_restores_the_deleted_file(self):
        # Catches fingerprinting deleted tracked paths as an uncaught filesystem error.
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True, env=self.env)
        tracked = self.project / "tracked deleted.py"
        tracked.write_text("user may delete this file\n")
        subprocess.run(["git", "-C", str(self.project), "add", "--", tracked.name], check=True, capture_output=True, env=self.env)
        job = self.init_job()["job_dir"]
        tracked.unlink()
        state = self.call("run", job)
        self.assertEqual(state["status"], "needs_attention")
        self.assertEqual(self.events(), [])
        self.assertFalse(tracked.exists())
        self.assertEqual(self.call("status", job)["status"], "needs_attention")

    def test_git_snapshot_excludes_generated_caches_even_if_git_lists_them(self):
        # Catches implementing cache exclusions only in the non-git filesystem walk.
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True, env=self.env)
        (self.project / "main.py").write_text("project source\n")
        subprocess.run(["git", "-C", str(self.project), "add", "main.py"], check=True, capture_output=True, env=self.env)
        job = self.init_job()["job_dir"]
        caches = []
        for name in ("__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"):
            folder = self.project / "nested" / name
            folder.mkdir(parents=True)
            generated = folder / "generated-cache"
            generated.write_text("generated data\n")
            caches.append(str(generated.relative_to(self.project)))
        subprocess.run(["git", "-C", str(self.project), "add", "--force", "--", *caches],
                       check=True, capture_output=True, env=self.env)
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")

    def test_git_ignore_is_respected_but_tracked_code_and_head_changes_are_drift(self):
        # Catches walking ignored files, omitting tracked ignored files, or ignoring HEAD.
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True, env=self.env)
        (self.project / ".gitignore").write_text("ignored.log\n")
        tracked = self.project / "tracked file.py"
        tracked.write_text("initial\n")
        subprocess.run(["git", "-C", str(self.project), "add", "."], check=True, capture_output=True, env=self.env)
        git_commit = ["git", "-C", str(self.project), "-c", "user.name=Integration Test",
                      "-c", "user.email=test@example.invalid", "commit", "-qm"]
        subprocess.run([*git_commit, "initial"], check=True, capture_output=True, env=self.env)
        job = self.init_job()["job_dir"]
        (self.project / "ignored.log").write_text("untracked ignored content\n")
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")
        job2 = self.init_job()["job_dir"]
        subprocess.run([*git_commit, "head only", "--allow-empty"], check=True, capture_output=True, env=self.env)
        self.assertEqual(self.call("run", job2)["status"], "needs_attention")
        job3 = self.init_job()["job_dir"]
        tracked.write_text("updated tracked code\n")
        self.assertEqual(self.call("run", job3)["status"], "needs_attention")

    def test_review_evidence_revision_and_terminal_transitions(self):
        # Catches marking CLI success complete or losing the session on a revision.
        initial = self.init_job()
        job = initial["job_dir"]
        evidence = self.root / "evidence.md"
        evidence.write_text(" ")
        self.call("accept", job, "--evidence", evidence, expected=2)
        self.call("run", job)
        self.call("accept", job, "--evidence", self.root / "missing.md", expected=2)
        self.call("accept", job, "--evidence", evidence, expected=2)
        revision = self.root / "revision.md"
        revision.write_text("Handle the empty input case without changing the public interface.\n")
        ready = self.call("revise", job, "--task", revision)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["session_id"], initial["session_id"])
        self.call("run", job)
        model = self.events("model")[-1]
        self.assertIn("--resume", model["argv"])
        self.assertIn(revision.read_text().strip(), model["prompt"])
        evidence.write_text("Codex reviewed the revision and verified empty input behavior.\n")
        self.call("accept", job, "--evidence", evidence)
        note = self.root / "note.md"
        note.write_text("reviewed\n")
        self.call("recover", job, "--note-file", note, expected=2)
        self.call("revise", job, "--task", revision, expected=2)

    def test_schedule_only_records_an_existing_id_and_cancel_is_terminal(self):
        job = self.init_job()["job_dir"]
        state = self.call("schedule", job, "--id", "already-created-heartbeat-123")
        self.assertEqual(state["schedule_id"], "already-created-heartbeat-123")
        self.assertEqual(self.call("status", job)["schedule_id"], "already-created-heartbeat-123")
        cancelled = self.call("cancel", job)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFalse(self.call("status", job)["due"])
        self.call("run", job, expected=2)
        self.assertEqual(self.events(), [])

    def test_timeout_terminates_child_group_and_preserves_partial_files(self):
        job = self.init_job("--timeout-seconds", "1")["job_dir"]
        self.env["TEST_CLAUDE_MODE"] = "sleep"
        state = self.call("run", job, timeout=10)
        self.assertEqual(state["status"], "needs_attention")
        self.assertTrue(state["session_started"])
        self.assertEqual((self.project / "result.py").read_text(), "PARTIAL\n")
        self.assertIsNone(state["worker_pid"])
        self.assertIsNone(state["child_pid"])
        self.assert_children_stopped(json.loads(self.pid_file.read_text()))

    def test_cancel_during_auth_preflight_stops_auth_and_never_starts_model(self):
        # Catches cancellation being ignored until the synchronous auth call returns.
        job = self.init_job("--timeout-seconds", "30")["job_dir"]
        self.env["TEST_CLAUDE_AUTH"] = "sleep"
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "synthetic auth process to start")
        pids = json.loads(self.pid_file.read_text())
        self.addCleanup(self.stop_recorded_children, pids)
        self.call("cancel", job)
        state = self.finish_runner(process, timeout=8)
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(self.events("model"), [])
        self.assert_children_stopped(pids)
        self.assertEqual(self.call("status", job)["status"], "cancelled")

    def test_configured_timeout_covers_auth_preflight_and_stops_its_process(self):
        # Catches auth escaping the job's configured deadline before model startup.
        job = self.init_job("--timeout-seconds", "1")["job_dir"]
        self.env["TEST_CLAUDE_AUTH"] = "sleep"
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "synthetic auth process to start")
        pids = json.loads(self.pid_file.read_text())
        self.addCleanup(self.stop_recorded_children, pids)
        state = self.finish_runner(process, timeout=8)
        self.assertEqual(state["status"], "needs_attention")
        self.assertEqual(state["quota_failures"], 0)
        self.assertEqual(self.events("model"), [])
        self.assertIsNone(state["worker_pid"])
        self.assertIsNone(state["child_pid"])
        self.assert_children_stopped(pids)
        self.assertEqual(self.call("status", job)["status"], "needs_attention")

    def test_orphaned_auth_pid_is_inspectable_and_recovery_waits_for_its_exit(self):
        # Catches an auth process holding the inherited host lock with no saved PID.
        initial = self.init_job("--timeout-seconds", "30")
        job = initial["job_dir"]
        self.env["TEST_CLAUDE_AUTH"] = "sleep"
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "supervised auth process to start")
        pids = json.loads(self.pid_file.read_text())
        self.addCleanup(self.stop_recorded_children, pids)
        running = self.call("status", job)
        self.assertEqual(running["status"], "running")
        # Keep exercising orphan refusal and cleanup even if PID persistence fails.
        with self.subTest(phase="auth child PID persisted while worker is running"):
            self.assertEqual(running["child_pid"], pids["parent"])
        process.kill()
        process.wait(timeout=5)
        self.assertTrue(self.process_alive(pids["parent"]))
        self.assertEqual(self.call("status", job)["status"], "running")
        note = self.root / "auth-orphan-recovery.md"
        note.write_text("Codex inspected the interrupted authentication and stopped its recorded process.\n")
        self.call("recover", job, "--note-file", note, expected=2)
        self.stop_recorded_children(pids)
        self.assert_children_stopped(pids)
        recovered = self.call("recover", job, "--note-file", note)
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["session_id"], initial["session_id"])
        self.assertFalse(recovered["session_started"])
        self.assertIsNone(recovered["worker_pid"])
        self.assertIsNone(recovered["child_pid"])
        self.assertEqual(self.events("model"), [])

    def test_missing_cli_after_init_is_a_recorded_operational_failure(self):
        # Catches executable lookup errors escaping as exit 2 while state stays ready.
        job = self.init_job()["job_dir"]
        self.claude.rename(self.root / "moved synthetic claude")
        state = self.call("run", job)
        self.assertEqual(state["status"], "needs_attention")
        self.assertEqual(self.events(), [])
        self.assertIsNone(state["worker_pid"])
        self.assertIsNone(state["child_pid"])
        self.assertEqual(self.call("status", job)["status"], "needs_attention")

    def test_missing_copied_task_is_recorded_without_a_dead_running_worker(self):
        # Catches prompt-loading exceptions leaving a running state with a dead PID.
        job = self.init_job()["job_dir"]
        (Path(job) / "task.md").unlink()
        state = self.call("run", job)
        self.assertEqual(state["status"], "needs_attention")
        self.assertEqual(self.events("model"), [])
        self.assertIsNone(state["worker_pid"])
        self.assertIsNone(state["child_pid"])
        persisted = self.call("status", job)
        self.assertEqual(persisted["status"], "needs_attention")
        self.assertIsNone(persisted["worker_pid"])

    def test_large_prompt_backpressure_does_not_disable_execution_timeout(self):
        # Catches a blocking stdin.write preventing timeout/cancel polling.
        self.task.write_text("Implement the approved data parser.\n" + "input-data " * 26000)
        job = self.init_job("--timeout-seconds", "1")["job_dir"]
        self.env["TEST_CLAUDE_MODE"] = "no_read_stdin"
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "Claude deliberately leaving stdin unread")
        pids = json.loads(self.pid_file.read_text())
        self.addCleanup(self.stop_recorded_children, pids)
        state = self.finish_runner(process, timeout=8)
        self.assertEqual(state["status"], "needs_attention")
        self.assertEqual(state["quota_failures"], 0)
        self.assert_children_stopped(pids)

    def test_successful_cli_exit_still_cleans_up_its_remaining_process_group(self):
        # Catches only killing a group when its immediate leader is still alive.
        self.env["TEST_CLAUDE_MODE"] = "success_orphan"
        job = self.init_job()["job_dir"]
        state = self.call("run", job)
        self.assertEqual(state["status"], "awaiting_review")
        pids = json.loads(self.pid_file.read_text())
        self.addCleanup(self.stop_recorded_children, pids)
        self.assert_children_stopped(pids)

    def test_schedule_written_during_run_is_not_lost_when_worker_finishes(self):
        # Catches retaining an old nonempty heartbeat ID over a concurrent replacement.
        self.env["TEST_CLAUDE_MODE"] = "wait_for_release"
        job = self.init_job("--timeout-seconds", "30")["job_dir"]
        self.call("schedule", job, "--id", "old-heartbeat-before-run")
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "Claude to wait for release")
        self.wait_for(lambda: self.read_state(job).get("session_started"), "persisted running session")
        scheduled = self.call("schedule", job, "--id", "existing-heartbeat-during-run")
        self.assertEqual(scheduled["schedule_id"], "existing-heartbeat-during-run")
        self.release_file.write_text("finish\n")
        state = self.finish_runner(process)
        self.assertEqual(state["status"], "awaiting_review")
        self.assertEqual(state["schedule_id"], "existing-heartbeat-during-run")
        self.assertEqual(self.call("status", job)["schedule_id"], "existing-heartbeat-during-run")

    def test_schedule_written_during_auth_survives_model_start_and_completion(self):
        # Catches auth-to-model state writes losing a heartbeat registered during preflight.
        self.env.update(TEST_CLAUDE_AUTH="wait_for_release", TEST_CLAUDE_MODE="wait_for_release")
        job = self.init_job("--timeout-seconds", "30")["job_dir"]
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "auth held before its successful response")
        auth_pids = json.loads(self.pid_file.read_text())
        self.addCleanup(self.stop_recorded_children, auth_pids)
        self.assertEqual(self.events("model"), [])
        scheduled = self.call("schedule", job, "--id", "heartbeat-registered-during-auth")
        self.assertEqual(scheduled["schedule_id"], "heartbeat-registered-during-auth")
        self.auth_release_file.write_text("auth may finish\n")
        self.wait_for(lambda: self.read_state(job).get("session_started"),
                      "model init after controlled auth completion")
        running = self.read_state(job)
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["schedule_id"], "heartbeat-registered-during-auth")
        self.release_file.write_text("model may finish\n")
        final = self.finish_runner(process)
        self.assertEqual(final["status"], "awaiting_review")
        self.assertEqual(final["schedule_id"], "heartbeat-registered-during-auth")
        self.assertEqual(self.call("status", job)["schedule_id"], "heartbeat-registered-during-auth")

    def test_observed_system_init_id_is_saved_immediately_and_used_for_resume(self):
        # Catches retaining the requested UUID after Claude reports a different actual session.
        observed = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        self.env.update(TEST_CLAUDE_MODE="wait_for_release", TEST_CLAUDE_SESSION_ID=observed)
        initial = self.init_job("--timeout-seconds", "30")
        self.assertNotEqual(initial["session_id"], observed)
        job = initial["job_dir"]
        process = self.start_runner(job)
        self.wait_for(self.pid_file.exists, "Claude's system/init output")
        self.wait_for(lambda: self.read_state(job).get("session_started"), "saved session while Claude is still running")
        state = self.read_state(job)
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["session_id"], observed)
        self.release_file.write_text("finish\n")
        self.assertEqual(self.finish_runner(process)["status"], "awaiting_review")
        revision = self.root / "actual-session-revision.md"
        revision.write_text("Handle escaped delimiters in the parser.\n")
        self.call("revise", job, "--task", revision)
        self.env["TEST_CLAUDE_MODE"] = "success"
        self.call("run", job)
        args = self.events("model")[-1]["argv"]
        self.assertIn("--resume", args)
        self.assertEqual(args[args.index("--resume") + 1], observed)

    def test_cancel_running_job_terminates_child_group(self):
        job = self.init_job("--timeout-seconds", "30")["job_dir"]
        process, pids = self.start_sleeping(job)
        self.call("cancel", job)
        stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "cancelled")
        self.assertEqual(self.call("status", job)["status"], "cancelled")
        self.assert_children_stopped(pids)
        self.assertEqual((self.project / "result.py").read_text(), "PARTIAL\n")

    def test_cancel_during_post_run_snapshot_is_not_overwritten_by_success(self):
        # Catches the completion path checking only the in-memory cancel boolean.
        job = self.init_job()["job_dir"]
        entered = self.root / "post-snapshot-entered"
        release = self.root / "post-snapshot-release"
        process = subprocess.Popen(
            [sys.executable, str(HERE / "snapshot_gate_runner.py"), str(RUNNER),
             str(job), str(entered), str(release)],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True)
        self.addCleanup(self.stop_process, process)
        self.wait_for(entered.exists, "second snapshot after the model has exited")
        model_calls = self.events("model")
        self.assertEqual(len(model_calls), 1)
        self.assertFalse(self.process_alive(model_calls[0]["pid"]))
        self.assertEqual(self.call("status", job)["status"], "running")
        self.call("cancel", job)
        release.write_text("finish the real post-run filesystem scan\n")
        state = self.finish_runner(process)
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(self.call("status", job)["status"], "cancelled")
        self.assertEqual((self.project / "result.py").read_text(), "COMPLETE\n")
        self.assertEqual(len(self.events("model")), 1)

    def test_signal_terminates_child_group_and_leaves_inspectable_state(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig):
                if self.pid_file.exists():
                    self.pid_file.unlink()
                job = self.init_job("--timeout-seconds", "30")["job_dir"]
                process, pids = self.start_sleeping(job)
                process.send_signal(sig)
                process.communicate(timeout=10)
                state = self.read_state(job)
                self.assertIn(state["status"], ("needs_attention", "cancelled"))
                self.assertTrue(state["session_started"])
                self.assert_children_stopped(pids)
                self.assertEqual((self.project / "result.py").read_text(), "PARTIAL\n")

    def test_user_wide_lock_prevents_parallel_claude_jobs(self):
        # Catches project/TMPDIR-local locks or releasing the lock before the child exits.
        project2 = self.root / "second project"
        project2.mkdir()
        job1 = self.init_job("--timeout-seconds", "30")["job_dir"]
        job2 = self.init_job(project=project2)["job_dir"]
        process, pids = self.start_sleeping(job1)
        before = self.events()
        self.call("run", job2, expected=2)
        self.call("run", job1, expected=2)
        self.assertEqual(self.events(), before)
        alternate_tmp = self.root / "different worker temporary directory"
        alternate_tmp.mkdir()
        alternate_env = {**self.env, "TMPDIR": str(alternate_tmp), "TEST_CLAUDE_MODE": "success"}
        self.call("run", job2, expected=2, env=alternate_env)
        self.assertEqual(self.events(), before,
                         "Changing TMPDIR must not bypass the user-wide lock or invoke auth/model")
        self.assertEqual(self.call("status", job2)["status"], "ready")
        self.call("cancel", job1)
        process.communicate(timeout=10)
        self.assert_children_stopped(pids)
        self.env["TEST_CLAUDE_MODE"] = "success"
        self.assertEqual(self.call("run", job2)["status"], "awaiting_review")

    def test_recover_rejects_live_worker_or_orphan_child_then_resumes_same_session(self):
        # Catches a stale-state reset spawning a second process over an orphan child.
        initial = self.init_job("--timeout-seconds", "30")
        job = initial["job_dir"]
        other_project = self.root / "other project during orphan lifetime"
        other_project.mkdir()
        other_job = self.init_job(project=other_project)["job_dir"]
        process, pids = self.start_sleeping(job)
        note = self.root / "recovery.md"
        note.write_text("Codex inspected preserved partial files and the stopped worker.\n")
        self.call("recover", job, "--note-file", note, expected=2)
        process.kill()
        process.wait(timeout=5)
        self.assertEqual(self.call("status", job)["status"], "running")
        self.assertTrue(self.process_alive(pids["parent"]))
        self.call("recover", job, "--note-file", note, expected=2)
        before = self.events()
        other_env = {**self.env, "TEST_CLAUDE_MODE": "success"}
        self.call("run", other_job, expected=2, env=other_env)
        self.assertEqual(self.events(), before,
                         "An orphan Claude must retain exclusive access across projects")
        os.killpg(pids["parent"], signal.SIGTERM)
        self.assert_children_stopped(pids)
        recovered = self.call("recover", job, "--note-file", note)
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["session_id"], initial["session_id"])
        self.assertTrue(recovered["session_started"])
        self.assertEqual((self.project / "result.py").read_text(), "PARTIAL\n")
        self.env["TEST_CLAUDE_MODE"] = "success"
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")
        self.assertIn("--resume", self.events("model")[-1]["argv"])

    def test_invalid_cli_and_empty_initial_inputs_emit_json_errors(self):
        self.call("not-a-command", expected=2)
        self.call("status", self.root / "missing-job", expected=2)
        self.task.write_text(" \n")
        self.call("init", "--project", self.project, "--plan", self.plan,
                  "--task", self.task, "--claude", self.claude, expected=2)
        self.assertEqual(self.events(), [])

    def test_prompt_resume_uses_session_context_without_repeating_documents(self):
        job = self.init_job()["job_dir"]
        self.env["TEST_CLAUDE_MODE"] = "quota_then_success"
        self.assertEqual(self.call("run", job)["status"], "waiting_quota")
        self.due_now(job)
        self.call("run", job)
        initial, resumed = self.events("model")
        for document in (self.plan.read_text(), self.task.read_text()):
            self.assertIn(document, initial["prompt"])
            self.assertNotIn(document.strip(), resumed["prompt"])
        self.assertIn("--resume", resumed["argv"])
        self.assertLess(len(resumed["prompt"]), 220)

    def test_prompt_appends_amendments_and_replaces_rewritten_documents(self):
        job = Path(self.init_job()["job_dir"])
        self.call("run", job)
        revision = self.root / "amended task.md"
        extra = "追加條件：保留 UTF-8 註解。"
        revision.write_text(self.task.read_text() + extra + "\n")
        self.call("revise", job, "--task", revision)
        self.call("run", job)
        amended = self.events("model")[-1]["prompt"]
        self.assertIn(extra, amended)
        self.assertNotIn(self.task.read_text().strip(), amended)
        self.assertNotIn(self.plan.read_text().strip(), amended)

        replacement = "Implement the new authorized formatter; preserve the parser.\n"
        revision.write_text(replacement)
        self.call("revise", job, "--task", revision)
        new_plan = "The formatter now accepts structured Python input.\n"
        (job / "plan.md").write_text(new_plan)
        self.call("run", job)
        rewritten = self.events("model")[-1]["prompt"]
        self.assertIn(replacement, rewritten)
        self.assertIn(new_plan, rewritten)
        self.assertNotIn(extra, rewritten)

    def test_prompt_reconciliation_note_is_delivered_once(self):
        job = self.init_job()["job_dir"]
        self.env["TEST_CLAUDE_MODE"] = "quota"
        self.call("run", job)
        (self.project / "result.py").write_text("external edit\n")
        self.due_now(job)
        self.assertEqual(self.call("run", job)["status"], "needs_attention")
        note = self.root / "reconciliation.md"
        note.write_text("Preserve the externally updated result schema.\n")
        self.call("recover", job, "--note-file", note)
        self.call("run", job)
        recovered = self.events("model")[-1]["prompt"]
        self.assertIn(note.read_text(), recovered)
        self.assertNotIn(self.plan.read_text().strip(), recovered)
        self.due_now(job)
        self.call("run", job)
        self.assertNotIn(note.read_text().strip(), self.events("model")[-1]["prompt"])

    def test_prompt_one_line_amendment_in_archived_task_sends_local_change(self):
        lines = [f"Preserve behavior for input format {number:02d}.\n" for number in range(50)]
        self.task.write_text("".join(lines))
        job = self.init_job()["job_dir"]
        self.call("run", job)
        revision = self.root / "updated formats.md"
        change = "Reject retired format 25 and report its replacement.\n"
        revision.write_text(self.task.read_text().replace(lines[25], change))
        self.call("revise", job, "--task", revision)
        self.call("run", job)
        amended = self.events("model")[-1]["prompt"]
        self.assertIn(change, amended)
        self.assertIn("-" + lines[25], amended)
        self.assertNotIn(lines[0], amended)
        self.assertNotIn(lines[-1], amended)

    def test_prompt_unread_or_legacy_session_gets_full_context(self):
        self.task.write_text("Do the authorized work.\n" + "工" * 100000 + "\nEND OF TASK\n")
        job = Path(self.init_job("--timeout-seconds", "1")["job_dir"])
        self.env["TEST_CLAUDE_MODE"] = "no_read_stdin"
        interrupted = self.call("run", job)
        self.assertEqual(interrupted["status"], "needs_attention")
        self.assertTrue(interrupted["session_started"])
        note = self.root / "recovery.md"
        note.write_text("Resume after the blocked input pipe.\n")
        self.call("recover", job, "--note-file", note)
        self.env["TEST_CLAUDE_MODE"] = "quota"
        self.call("run", job)
        recovered = self.events("model")[-1]
        self.assertIn("--resume", recovered["argv"])
        self.assertIn(self.plan.read_text(), recovered["prompt"])
        self.assertIn("END OF TASK", recovered["prompt"])
        self.assertIn(note.read_text(), recovered["prompt"])

        # A pre-upgrade job only recorded the session ID, never delivered versions.
        state_file = job / "state.json"
        legacy_state = self.read_state(job)
        legacy_state.pop("delivered_prompt", None)
        state_file.write_text(json.dumps(legacy_state))
        self.due_now(job)
        self.call("run", job)
        legacy = self.events("model")[-1]["prompt"]
        self.assertIn(self.plan.read_text(), legacy)
        self.assertIn("END OF TASK", legacy)
        self.due_now(job)
        self.call("run", job)
        self.assertTrue("END OF TASK" not in self.events("model")[-1]["prompt"])

    def test_prompt_rejected_before_input_on_revision_replays_only_uncertain_context(self):
        job = self.init_job()["job_dir"]
        self.call("run", job)
        revision = self.root / "new task.md"
        revision.write_text("Preserve the timezone when parsing dates.\n")
        self.call("revise", job, "--task", revision)
        self.env["TEST_CLAUDE_MODE"] = "unread_quota"
        self.assertEqual(self.call("run", job)["status"], "waiting_quota")
        self.due_now(job)
        self.env["TEST_CLAUDE_MODE"] = "success"
        self.call("run", job)
        recovered = self.events("model")[-1]["prompt"]
        self.assertIn(revision.read_text(), recovered)
        self.assertNotIn(self.plan.read_text().strip(), recovered)

    def test_prompt_consumed_but_rejected_before_work_repeats_unconfirmed_task(self):
        job = self.init_job()["job_dir"]
        self.call("run", job)
        revision = self.root / "task-rejected-after-read.md"
        revision.write_text("Keep fractional seconds when parsing timestamps.\n")
        self.call("revise", job, "--task", revision)
        self.env["TEST_CLAUDE_MODE"] = "consumed_quota"
        self.assertEqual(self.call("run", job)["status"], "waiting_quota")
        self.assertIn(revision.read_text(), self.events("model")[-1]["prompt"])
        self.due_now(job)
        self.env["TEST_CLAUDE_MODE"] = "success"
        self.call("run", job)
        replay = self.events("model")[-1]["prompt"]
        self.assertIn(revision.read_text(), replay)
        self.assertNotIn(self.plan.read_text().strip(), replay)

    def test_prompt_partial_version_metadata_uses_full_documents(self):
        job = Path(self.init_job()["job_dir"])
        state = self.call("run", job)
        self.call("revise", job, "--task", self.task)
        state = self.read_state(job)
        state["delivered_prompt"] = {"session_id": state["session_id"],
                                     "documents": {"CURRENT TASK": 3, "APPROVED PLAN": {"chars": 2}}}
        (job / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.call("run", job)["status"], "awaiting_review")
        replay = self.events("model")[-1]["prompt"]
        self.assertIn(self.plan.read_text(), replay)
        self.assertIn(self.task.read_text(), replay)


if __name__ == "__main__":
    unittest.main()

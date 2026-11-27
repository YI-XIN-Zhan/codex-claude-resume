"""Isolated runner bootstrap with a deterministic slow-filesystem boundary.

Only the timing of the second snapshot is controlled. Both snapshots still call
the production filesystem scanner; state, CLI parsing, subprocesses, locking,
and cancellation remain the real runner implementation.
"""

import importlib.util
from pathlib import Path
import sys
import time


runner_path, job, entered_path, release_path = sys.argv[1:]
spec = importlib.util.spec_from_file_location("claude_job_snapshot_subject", runner_path)
subject = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = subject
spec.loader.exec_module(subject)
original_snapshot = subject.take_snapshot
calls = 0


def gated_snapshot(*args, **kwargs):
    global calls
    calls += 1
    if calls == 2:
        Path(entered_path).write_text("post-run snapshot entered\n")
        release = Path(release_path)
        deadline = time.monotonic() + 30
        while not release.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("Test snapshot gate was not released")
            time.sleep(0.03)
    return original_snapshot(*args, **kwargs)


subject.take_snapshot = gated_snapshot
sys.argv = [runner_path, "run", job]
subject.main()

"""Check that real playback regressions fail against deliberately broken code.

Run with the project's Python environment. Each provider fixture runs in its
own process. Mutate a temporary source tree only, never the running checkout.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
DISPATCH = "download_backpressure"
# Source module, unique edit, regression module, test name or pytest selector.
# The old downloader and its semaphore have been replaced by AudioJobs and
# the streaming relay. Exercise the active code paths for these contracts.
MUTATIONS = [
    ("server", "if _rate_limit_warning_present(stderr):", "if False:",
     DISPATCH, "429_wording_is_not_permanent"),
    ("server", "if not stripped.startswith('ERROR'):", "if False:",
     DISPATCH, "only_an_error_line_429"),
    ("server", "if track_changed:\n        # Invalidate URL preparation",
     "if False:\n        # Invalidate URL preparation", DISPATCH, "track_change_bumps_generation"),
    ("server", "return _current_playback_generation() != generation", "return False",
     DISPATCH, "stale_generation_is_superseded"),
    ("server", "seq <= previous", "seq < previous", DISPATCH, "a_repeated_sequence"),
    ("queue_routes", "if not runtime._claim_play_intent(", "if False and not runtime._claim_play_intent(",
     DISPATCH, "superseded_click_neither_dispatches"),
    ("server", "if _trigger_in_flight(serial, max_age=TRIGGER_REUSE_WINDOW):", "if False:",
     DISPATCH, "clicks_spaced_past_the_debounce"),
    ("server", "if time.time() - sent_at > limit:", "if False:",
     DISPATCH, "in_flight_marker_expires"),
    ("server", "max_age=TRIGGER_REUSE_WINDOW", "max_age=None",
     DISPATCH, "old_unserved_trigger_is_replaced"),
    ("skill_identity_routes", "runtime._clear_trigger_inflight(serial)", "pass",
     DISPATCH, "a_new_trigger_is_sent_once"),
    ("queue_routes", "replaced = runtime._schedule_play_dispatch(serial, video_id)",
     "replaced = runtime._dispatch_play_with_retry(serial, video_id, 0)",
     DISPATCH, "endpoint_burst_sends_one_trigger"),
    ("playback_confirmation", "if runtime._ytdlp_rate_limited():", "if False:",
     DISPATCH, "resend_is_skipped_during_cooldown"),
    ("playback_confirmation", "buffering_deadline = time.time() + runtime.PLAYBACK_BUFFERING_FEEDBACK_DELAY",
     "buffering_deadline = deadline + 1", DISPATCH, "buffering_hint_is_emitted"),
    ("playback_confirmation", "return runtime._audio_jobs.contains(runtime._audio_job_key(video_id))",
     "return False", "audio_jobs", "repeated_prepare_calls"),
    ("audio_jobs", "return old['future']", "return Future()", "audio_jobs", "duplicate_requests"),
    ("audio_jobs", "IDENTITY.set(job['identity'])", "IDENTITY.set('owner')",
     "audio_jobs", "job_runs_with_the_identity"),
    ("audio_jobs", "len(self.jobs) >= self.capacity", "len(self.jobs) > self.capacity",
     "audio_jobs", "saturation_rejects"),
    ("audio_jobs", "old.update(prefetch=False, action=action)", "old.update(prefetch=False)",
     "audio_jobs", "foreground_promotes"),
    ("audio_jobs", "self.prefetch_active < self.prefetch_workers", "True",
     "audio_jobs", "prefetch_leaves_worker"),
    ("youtube_stream", "            self.release()\n", "            pass\n",
     "youtube_stream", "first_bytes_and_close_uniterated"),
    ("audio_routes", "runtime._playback_revision_state.prefetched_next['delivered'] = True",
     "pass", "youtube_stream_routes", "next_prefetch_is_evidence"),
    ("playback_store", "if queue is not self._queue:", "if True:",
     "player_revisions", "alternating_users"),
    ("server", "state = copy.deepcopy(_default_playback_state)", "state = dict(_default_playback_state)",
     "player_revisions", "empty_players"),
    ("server", "_player_registry, _playback_revisions, _playback_output_registry",
     "_player_registry, _playback_output_registry", "player_revisions", "download_generation_seek"),
    ("now_playing_routes", "snapshot.pop('queue', None)\n        return jsonify(",
     "pass\n        return jsonify(", "player_revisions", "snapshot_releases_lock"),
    ("queue_advance", "queue[index] = dict(item, thumbnail=thumb)", "item['thumbnail'] = thumb",
     "playback_lock_contract", "thumbnail_backfill"),
    ("queue_advance", "updated[index] = {**row, **fields}", "row.update(fields)",
     "metadata_recovery", "late_metadata"),
    ("catalog_clients", "if self._epochs.get(identity) is epoch:", "if True:",
     "catalog_clients", "slow_account"),
    ("catalog_clients", "if credential_stamp(path) != stamp[1]:", "if False:",
     "catalog_clients", "replacing_credentials"),
]


def check(directory, suite, selector, *, mutated):
    with tempfile.TemporaryDirectory() as scratch:
        state = Path(scratch)
        report = state / "results.xml"
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(directory), str(directory / "tests"))),
                   PYTHONDONTWRITEBYTECODE="1", DB_FILE=str(state / "state.db"),
                   YOUTUBE_STREAMING="0", AUDIO_CACHE_DIR=str(state / "audio"),
                   STATUS_JOURNAL_FILE=str(state / "status.db"), SECRET_KEY="mutation-test-only")
        (state / "audio").mkdir()
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "-x", f"tests/test_{suite}.py",
             "-k", selector, f"--junitxml={report}"], cwd=directory, env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        # Syntax errors, import failures, timeouts and empty selections cannot
        # demonstrate that a regression assertion detected the mutation.
        if report.exists():
            cases = ElementTree.parse(report).findall(".//testcase")
            failed = [case for case in cases if case.find("failure") is not None]
            if (cases and not any(case.find("error") is not None or case.find("skipped") is not None
                                  for case in cases) and proc.returncode == int(mutated)
                    and bool(failed) == mutated):
                return True
        print(proc.stdout[-1100:])
        return False


def main():
    with tempfile.TemporaryDirectory(prefix="musicbox-mutations-") as tmp:
        root = Path(tmp) / "flask-server"
        # Copy only Python source, excluding local credentials, databases and caches.
        for path in [*ROOT.glob("*.py"), *ROOT.glob("multiuser/**/*.py"), *ROOT.glob("tests/*.py")]:
            destination = root / path.relative_to(ROOT)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
        suites = {}
        for module, old, new, suite, selector in MUTATIONS:
            suites.setdefault(suite, []).append(selector)
            source = (root / f"{module}.py").read_text()
            if source.count(old) != 1:
                raise ValueError(f"Expected one mutation target in {module} for {selector}")
            compile(source.replace(old, new), module, "exec")
        for suite, selectors in suites.items():
            if not check(root, suite, " or ".join(selectors), mutated=False):
                print(f"Baseline failed for {suite}")
                return 1

        missed = []
        for module, old, new, suite, selector in MUTATIONS:
            path = root / f"{module}.py"
            original = path.read_text()
            path.write_text(original.replace(old, new))
            try:
                caught = check(root, suite, selector, mutated=True)
            finally:
                path.write_text(original)
            print("CAUGHT" if caught else "MISSED", module, selector, flush=True)
            if not caught:
                missed.append(selector)
        print(f"{len(MUTATIONS) - len(missed)}/{len(MUTATIONS)} mutations detected")
        return int(bool(missed))


if __name__ == "__main__":
    sys.exit(main())

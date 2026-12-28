"""Generated trials in Harbor's on-disk layout; no containers or model calls."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "scenario_review")]
import make_smoke_task
import record_provenance as provenance

DETERMINISTIC = {"scorer_version": "1.0.0", "judge_model": "none"}
JUDGED = {
    "scorer_version": "2.0.0",
    "judge_model": "provider/judge-2026-01-01",
    "judge_prompt_sha256": "a" * 64,
}


class RecordProvenance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.task = make_smoke_task.make_task(self.repo / "tasks" / "smoke")
        self.git("init", "-q")
        self.git(
            "remote", "add", "origin", f"https://{'user:token'}@example.com/o/tasks.git"
        )
        self.first = self.commit()

    def git(self, *arguments):
        return subprocess.run(
            [
                "git",
                "-C",
                self.repo,
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "-c",
                "commit.gpgsign=false",
                *arguments,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        return self.git("rev-parse", "HEAD")

    def edit(self, name, text="\n# changed\n"):
        with (self.task / name).open("a") as file:
            file.write(text)

    def trial(self, name, scorer=DETERMINISTIC, source=None, **result):
        """Write what Harbor leaves behind, using the task as it is now."""
        trial = self.root / "jobs" / name / f"smoke__{name}"
        (trial / "verifier").mkdir(parents=True)
        (trial.parent / "lock.json").write_text('{"harbor": {"version": "0.25.0"}}')
        (trial / "trial.log").touch()
        lock = {
            "task": {
                "name": "smoke",
                "type": "local",
                "path": str(self.task),
                "digest": provenance.task_digest(self.task),
            }
        }
        if source:
            source_lock = json.loads((source / "lock.json").read_text())
            lock["source_trial"] = {
                "action": "regrade",
                "type": "local",
                "path": str(source),
                "trial_id": source.name,
                "task": source_lock["task"],
            }
        (trial / "lock.json").write_text(json.dumps(lock))
        (trial / "result.json").write_text(
            json.dumps(
                {
                    "id": trial.name,
                    "trial_name": trial.name,
                    "finished_at": "2027-01-01T00:00:00Z",
                    "agent_info": {
                        "name": "a",
                        "version": "1",
                        "model_info": {"name": "m", "provider": "p"},
                    },
                    "verifier_result": {"rewards": {"reward": 1.0}},
                    "verifier_environment_mode": "separate",
                    **result,
                }
            )
        )
        if scorer is not None:
            (trial / "verifier" / "scorer.json").write_text(json.dumps(scorer))
        return trial

    def record(self, trial, **options):
        provenance.record_trial(trial, **options)
        return json.loads((trial / "provenance.json").read_text())

    def test_deterministic_run_is_fully_recorded(self):
        record = self.record(self.trial("one"))
        self.assertEqual(record["missing"], {})
        self.assertEqual(record["scorer"]["scorer_version"], "1.0.0")
        self.assertEqual(record["scorer"]["judge_model"], "none")
        self.assertEqual(record["scenario"]["task_commit"], self.first)
        self.assertEqual(record["agent"]["model"], "p/m")
        self.assertEqual(record["harbor_version"], "0.25.0")

    def test_remote_credentials_are_not_recorded(self):
        record = self.record(self.trial("one"))
        self.assertEqual(
            record["scenario"]["task_repository"], "https://example.com/o/tasks.git"
        )
        self.assertNotIn("token", json.dumps(record))

    def test_second_evaluation_adds_a_record_and_leaves_the_first_unchanged(self):
        first = self.trial("one")
        original = self.record(first)
        before = (first / "provenance.json").read_bytes()
        self.edit("tests/verify.py")
        second_commit = self.commit()
        regrade = self.trial("two", JUDGED, source=first)
        record = self.record(regrade)
        self.assertEqual((first / "provenance.json").read_bytes(), before)
        self.assertEqual(record["regrade_of"], first.name)
        self.assertEqual(record["scenario"], original["scenario"])
        self.assertEqual(record["scorer"]["task_commit"], second_commit)
        self.assertEqual(record["scorer"]["judge_model"], JUDGED["judge_model"])

    def test_regrade_of_a_regrade_keeps_the_scenario_the_agent_ran(self):
        first = self.trial("one")
        digest = provenance.task_digest(self.task)
        self.record(first)
        for name in ("two", "three"):
            self.edit("tests/verify.py")
            self.commit()
            first = self.trial(name, source=first)
        self.assertEqual(self.record(first)["scenario"]["task_digest"], digest)

    def test_regrade_without_its_source_is_refused(self):
        source = self.trial("one")
        regrade = self.trial("two", source=source)
        (source / "lock.json").unlink()
        with self.assertRaisesRegex(provenance.ProvenanceError, "source trial"):
            self.record(regrade, allow_missing=True)

    def test_scenario_digest_ignores_grading_and_tracks_the_agent_side(self):
        original = provenance.scenario_digest(self.task)
        for name in ("tests/verify.py", "solution/solve.sh", "README.md"):
            self.edit(name)
        config = self.task / "task.toml"
        text = config.read_text()
        config.write_text(text.replace("[verifier]\n", '[verifier]\nuser = "root"\n'))
        self.assertEqual(provenance.scenario_digest(self.task), original)
        config.write_text(
            text.replace("[agent]\ntimeout_sec = 60", "[agent]\ntimeout_sec = 90")
        )
        self.assertNotEqual(provenance.scenario_digest(self.task), original)
        config.write_text(text)
        for name in ("instruction.md", "environment/Dockerfile"):
            before = provenance.scenario_digest(self.task)
            self.edit(name)
            self.assertNotEqual(provenance.scenario_digest(self.task), before)

    def test_uncommitted_task_is_not_credited_to_head(self):
        self.edit("instruction.md")
        trial = self.trial("one")
        with self.assertRaisesRegex(provenance.ProvenanceError, "scenario.task_commit"):
            self.record(trial)
        self.assertFalse((trial / "provenance.json").exists())
        record = self.record(trial, allow_missing=True)
        self.assertIsNone(record["scenario"]["task_commit"])
        self.assertIn("scenario.task_commit", record["missing"])

    def test_moved_on_checkout_needs_a_matching_task_dir(self):
        trial = self.trial("one")
        self.edit("instruction.md")
        self.commit()
        with self.assertRaisesRegex(provenance.ProvenanceError, "--task-dir"):
            self.record(trial, task_dirs=[self.task])
        self.git("worktree", "add", "-q", str(self.root / "old"), self.first)
        record = self.record(trial, task_dirs=[self.root / "old/tasks/smoke"])
        self.assertEqual(record["scenario"]["task_commit"], self.first)

    def test_undeclared_scorer_is_reported_not_guessed(self):
        trial = self.trial("one", scorer=None)
        with self.assertRaisesRegex(provenance.ProvenanceError, "judge_model"):
            self.record(trial)
        self.assertIsNone(
            self.record(trial, allow_missing=True)["scorer"]["judge_model"]
        )

    def test_malformed_declarations_are_rejected(self):
        bad = [
            {"scorer_version": "1"},
            {**DETERMINISTIC, "scorer_version": 1},
            {**JUDGED, "judge_prompt_sha256": None},
            {**JUDGED, "judge_prompt_sha256": "abc"},
            {**DETERMINISTIC, "judge_prompt_sha256": "a" * 64},
            {**DETERMINISTIC, "extra": 1},
        ]
        for number, scorer in enumerate(bad):
            with self.subTest(scorer), self.assertRaises(provenance.ProvenanceError):
                self.record(self.trial(f"bad{number}", scorer), allow_missing=True)

    def test_run_that_failed_before_grading_is_recorded_as_unscored(self):
        record = self.record(self.trial("one", scorer=None, verifier_result=None))
        self.assertFalse(record["scored"])
        self.assertIsNone(record["scorer"])
        self.assertEqual(record["missing"], {})

    def test_result_changed_after_recording_is_detected(self):
        trial = self.trial("one")
        self.record(trial)
        self.assertEqual(provenance.record_trial(trial), "kept")
        with (trial / "result.json").open("a") as file:
            file.write(" ")
        with self.assertRaisesRegex(provenance.ProvenanceError, "changed after"):
            provenance.record_trial(trial)

    def test_job_reports_each_trial_and_fails_on_any_gap(self):
        good = self.trial("one")
        self.assertEqual(provenance.main([str(good.parent)]), 0)
        bad = self.trial("two", scorer=None)
        self.assertEqual(provenance.main([str(bad.parent)]), 1)
        self.assertEqual(provenance.main([str(bad), "--allow-missing"]), 0)


if __name__ == "__main__":
    unittest.main()

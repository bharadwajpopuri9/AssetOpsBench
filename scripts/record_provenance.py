#!/usr/bin/env python3
"""Record which scenario, task commit, scorer and judge produced each Harbor result.

Reads a finished job or trial and writes provenance.json beside each trial's
result.json. It never runs a task or a model and never replaces a record.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

SCHEMA = "aob.run-provenance.v1"
RECORD = "provenance.json"
DECLARATION = "verifier/scorer.json"
# task.toml tables that never reach the agent. Anything else counts as scenario, so a
# setting added by a later Harbor release changes the hash instead of being ignored.
NOT_SCENARIO = {
    "schema_version",
    "task",
    "metadata",
    "verifier",
    "solution",
    "artifacts",
    "source",
}


class ProvenanceError(ValueError):
    """The trial cannot be recorded as it stands."""


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ProvenanceError(f"no readable {path.name} in {path.parent}") from None
    if not isinstance(value, dict):
        raise ProvenanceError(f"{path} is not a JSON object")
    return value


def task_digest(task_dir):
    """Harbor's own digest of the whole task, as stored in lock.json."""
    from harbor.publisher.packager import Packager

    return "sha256:" + Packager.compute_content_hash(task_dir)[0]


def scenario_digest(task_dir):
    """Hash only what defines the agent's side: instruction, environment/ and settings."""
    from harbor.publisher.packager import Packager

    root = task_dir.resolve()
    settings = tomllib.loads((root / "task.toml").read_text())
    if settings.get("steps"):
        raise ProvenanceError("multi-step tasks are not supported")
    settings = {k: v for k, v in settings.items() if k not in NOT_SCENARIO}
    outer = hashlib.sha256()
    outer.update(json.dumps(settings, sort_keys=True, default=str).encode() + b"\n")
    for file in Packager.collect_files(root):
        name = file.relative_to(root).as_posix()
        if name == "instruction.md" or name.startswith("environment/"):
            outer.update(f"{name}\0{sha256(file)}\n".encode())
    return "sha256:" + outer.hexdigest()


def git(directory, *arguments):
    run = subprocess.run(
        ["git", "-C", str(directory), *arguments], capture_output=True, check=False
    )
    return run.stdout if run.returncode == 0 else None


def public_url(url):
    """Keep a remote's address but never a username, token or query string."""
    if not url or "://" not in url:
        # scp-style addresses (git@host:path) hold no secret; local paths are private.
        return url if url and re.fullmatch(r"[\w.-]+@[\w.-]+:[^\s]+", url) else None
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http", "ssh", "git"} or not parts.hostname:
        return None
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def checkout_commit(task_dir, digest):
    """Return (commit, repository) only if HEAD holds exactly the task that ran."""
    head = git(task_dir, "rev-parse", "HEAD")
    archive = git(task_dir, "archive", "--format=tar", "HEAD")
    if head is None or archive is None:
        return None
    with tempfile.TemporaryDirectory() as temp:
        tar = Path(temp) / "task.tar"
        tar.write_bytes(archive)
        committed = Path(temp) / "task"
        with tarfile.open(tar) as bundle:
            bundle.extractall(committed, filter="data")
        if task_digest(committed) != digest:
            return None
    remote = git(task_dir, "remote", "get-url", "origin")
    return head.decode().strip(), public_url(remote.decode().strip() if remote else "")


def candidate_dirs(lock, task_dirs):
    """Places the task files may still be. Callers accept one only on a digest match."""
    from harbor.models.task.id import GitTaskId

    yield from task_dirs
    if lock.get("git_url"):
        for commit in (lock.get("git_commit_id"), None):
            yield GitTaskId(
                git_url=lock["git_url"], git_commit_id=commit, path=lock["path"]
            ).get_local_path()
    elif lock.get("path"):
        yield Path(lock["path"]).expanduser()


def describe_task(lock, task_dirs):
    """Resolve a task lock to its digests and commit, plus reasons for any gap."""
    digest = lock["digest"]
    matches = [
        d
        for d in candidate_dirs(lock, task_dirs)
        if (d / "task.toml").is_file() and task_digest(d) == digest
    ]
    task = {
        "task_name": lock["name"],
        "task_digest": digest,
        "task_commit": lock.get("git_commit_id"),
        "task_repository": public_url(lock.get("git_url")),
        "scenario_digest": scenario_digest(matches[0]) if matches else None,
    }
    gaps = {}
    if not matches:
        gaps["scenario_digest"] = (
            "task files matching the recorded digest were not found; pass --task-dir"
        )
    if task["task_commit"] is None:
        for directory in matches:
            found = checkout_commit(directory, digest)
            if found:
                task["task_commit"], task["task_repository"] = found
                break
        else:
            gaps["task_commit"] = (
                "no git commit contains exactly the task that ran; commit it, or pass "
                "--task-dir with a checkout at the right commit"
            )
    return task, gaps


def describe_scenario(lock, task_dirs):
    """The task the agent saw. A regrade's own lock names the task that graded it."""
    while source := lock.get("source_trial"):
        # A regrade of a regrade records only its immediate source, so follow the chain.
        path = Path(source["path"]) if source.get("path") else None
        if path is None or not (path / "lock.json").is_file():
            raise ProvenanceError(
                "the source trial of this regrade is unavailable, so the task the agent "
                "ran cannot be confirmed"
            )
        lock = load(path / "lock.json")
        if (path / RECORD).is_file():
            # The task files have usually moved on by now; the first record has not.
            scenario = confirm_record(path)["scenario"]
            if scenario["scenario_digest"] and scenario["task_commit"]:
                return scenario, {}
    return describe_task(lock["task"], task_dirs)


def confirm_record(trial_dir):
    """Load a trial's record after checking it still matches the files it describes."""
    record = load(trial_dir / RECORD)
    for name in ("result", "lock"):
        if record.get(f"{name}_sha256") != sha256(trial_dir / f"{name}.json"):
            raise ProvenanceError(
                f"{name}.json in {trial_dir.name} changed after it was recorded"
            )
    return record


def read_scorer(trial_dir):
    """Read the verifier's declaration. An absent one is a gap, a malformed one an error."""
    fields = ("scorer_version", "judge_model", "judge_prompt_sha256")
    path = trial_dir / DECLARATION
    if not path.exists():
        reason = f"the verifier did not write {DECLARATION}"
        return dict.fromkeys(fields), {"scorer_version": reason, "judge_model": reason}
    declared = load(path)
    if set(declared) - set(fields):
        raise ProvenanceError(f"unknown fields in {DECLARATION}")
    for name in fields[:2]:
        if not isinstance(declared.get(name), str) or not declared[name].strip():
            raise ProvenanceError(f"{DECLARATION} needs a nonempty {name}")
    prompt = declared.get("judge_prompt_sha256")
    if declared["judge_model"] == "none":
        if prompt is not None:
            raise ProvenanceError(f"{DECLARATION} has a judge prompt but no judge")
    elif not isinstance(prompt, str) or not re.fullmatch(r"[0-9a-f]{64}", prompt):
        raise ProvenanceError(f"{DECLARATION} needs judge_prompt_sha256 for its judge")
    return {name: declared.get(name) for name in fields}, {}


def build_record(trial_dir, task_dirs=()):
    result, lock = load(trial_dir / "result.json"), load(trial_dir / "lock.json")
    if not result.get("finished_at"):
        raise ProvenanceError("the trial has not finished")
    if result.get("step_results"):
        raise ProvenanceError("multi-step tasks are not supported")
    missing = {}

    scenario, gaps = describe_scenario(lock, task_dirs)
    missing.update({f"scenario.{k}": v for k, v in gaps.items()})

    # A trial that failed before grading has no score, so it owes no scorer details.
    scored = result.get("verifier_result") is not None
    scorer = None
    if scored:
        scorer, gaps = read_scorer(trial_dir)
        missing.update({f"scorer.{k}": v for k, v in gaps.items()})
        graded_by, gaps = describe_task(lock["task"], task_dirs)
        for name in ("task_digest", "task_commit", "task_repository"):
            scorer[name] = graded_by[name]
        if "task_commit" in gaps:
            missing["scorer.task_commit"] = gaps["task_commit"]
        scorer["environment_mode"] = result.get("verifier_environment_mode")

    job_lock = trial_dir.parent / "lock.json"
    harbor = load(job_lock).get("harbor", {}) if job_lock.is_file() else {}
    if not harbor.get("version"):
        missing["harbor_version"] = "the job's lock.json does not record it"

    agent = result["agent_info"]
    model = agent.get("model_info") or {}
    return {
        "schema": SCHEMA,
        "trial_id": result["id"],
        "trial_name": result["trial_name"],
        "regrade_of": (lock.get("source_trial") or {}).get("trial_id"),
        "finished_at": result["finished_at"],
        "harbor_version": harbor.get("version"),
        "agent": {
            "name": agent["name"],
            "version": agent["version"],
            "model": "/".join(filter(None, (model.get("provider"), model.get("name"))))
            or None,
        },
        "scenario": scenario,
        "scored": scored,
        "scorer": scorer,
        "result_sha256": sha256(trial_dir / "result.json"),
        "lock_sha256": sha256(trial_dir / "lock.json"),
        "missing": missing,
    }


def record_trial(trial_dir, task_dirs=(), allow_missing=False):
    """Write one record, or confirm that the existing one still matches the result."""
    trial_dir = Path(trial_dir).resolve()
    target = trial_dir / RECORD
    if target.exists():
        confirm_record(trial_dir)
        return "kept"
    record = build_record(trial_dir, task_dirs)
    if record["missing"] and not allow_missing:
        # Records are permanent, so give the caller a chance to supply the gap first.
        raise ProvenanceError(
            "; ".join(f"{k}: {v}" for k, v in record["missing"].items())
        )
    with target.open("x") as file:
        file.write(json.dumps(record, indent=2) + "\n")
    return "recorded"


def find_trials(path):
    """Accept one trial, or a job directory whose children are trials."""
    if (path / "trial.log").is_file():
        return [path]
    return sorted(p.parent for p in path.glob("*/trial.log"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="Harbor job or trial directory")
    parser.add_argument(
        "--task-dir",
        type=Path,
        action="append",
        default=[],
        help="where to find a task's files if they moved; used only on a digest match",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="record a trial with gaps, listing the reason for each",
    )
    args = parser.parse_args(argv)
    trials = find_trials(args.path)
    if not trials:
        parser.error(f"no Harbor trials found in {args.path}")
    failed = False
    for trial in trials:
        try:
            status = record_trial(trial, args.task_dir, args.allow_missing)
        except ProvenanceError as error:
            failed, status = True, f"NOT RECORDED: {error}"
        print(f"{trial.name}: {status}")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

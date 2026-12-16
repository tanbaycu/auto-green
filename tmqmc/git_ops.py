"""Timezone-safe local Git ledger inspection, explicit-timestamp commits, and rebase-safe push."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, tzinfo
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Sequence

_COMMIT_SHA_RE = re.compile(r"\[[^\]]+\s+([0-9a-f]{7,40})\]")


@dataclass
class LocalGitLedger:
    """Aggregated local repository commit counts & latest timestamps in Asia/Ho_Chi_Minh."""

    counts_by_vn_date: dict[str, int] = field(default_factory=dict)
    latest_dt_by_vn_date: dict[str, datetime] = field(default_factory=dict)
    used_messages: set[str] = field(default_factory=set)


def _run_git(
    repo_dir: Path,
    args: Sequence[str],
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def get_local_commits_by_vn_date(
    repo_dir: Path,
    tz: tzinfo,
    since_days: int = 45,
) -> LocalGitLedger:
    """Inspect local git log and group author timestamps by Asia/Ho_Chi_Minh calendar date."""
    ledger = LocalGitLedger()
    proc = _run_git(
        repo_dir,
        ["log", f"--since={since_days} days ago", "--format=%aI%x1f%s"],
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return ledger

    for line in proc.stdout.splitlines():
        if "\x1f" not in line:
            continue
        iso_raw, msg = line.split("\x1f", 1)
        msg = msg.strip()
        if msg:
            ledger.used_messages.add(msg)
        try:
            dt = datetime.fromisoformat(iso_raw.strip().replace("Z", "+00:00")).astimezone(tz)
        except ValueError:
            continue
        d_str = dt.date().isoformat()
        ledger.counts_by_vn_date[d_str] = ledger.counts_by_vn_date.get(d_str, 0) + 1
        prev_latest = ledger.latest_dt_by_vn_date.get(d_str)
        if prev_latest is None or dt > prev_latest:
            ledger.latest_dt_by_vn_date[d_str] = dt

    return ledger


def ensure_local_git_identity(repo_dir: Path, author_name: str, author_email: str) -> None:
    """Configure repository-local git author identity (never mutates --global config)."""
    _run_git(repo_dir, ["config", "--local", "user.name", author_name])
    _run_git(repo_dir, ["config", "--local", "user.email", author_email])


def commit_with_timestamp(
    repo_dir: Path,
    rel_paths: Sequence[str],
    message: str,
    dt_vn: datetime,
    author_name: str,
    author_email: str,
    configure_identity: bool = True,
) -> str | None:
    """Stage `rel_paths` and commit with explicit ISO +07:00 GIT_AUTHOR_DATE/GIT_COMMITTER_DATE."""
    if configure_identity:
        ensure_local_git_identity(repo_dir, author_name, author_email)
    existing = [p for p in rel_paths if (repo_dir / p).exists()]
    if not existing:
        return None

    add_proc = _run_git(repo_dir, ["add", "--", *existing])
    if add_proc.returncode != 0:
        raise RuntimeError(f"git add failed: {add_proc.stderr.strip()}")

    iso_ts = dt_vn.isoformat(timespec="seconds")
    commit_env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
        "GIT_AUTHOR_DATE": iso_ts,
        "GIT_COMMITTER_DATE": iso_ts,
    }
    c_proc = _run_git(
        repo_dir,
        ["commit", "--no-gpg-sign", "--no-verify", "-m", message],
        env_extra=commit_env,
    )
    if c_proc.returncode != 0:
        combined = f"{c_proc.stdout}\n{c_proc.stderr}".lower()
        if "nothing to commit" in combined or "nothing added to commit" in combined or "no changes added to commit" in combined:
            return None
        raise RuntimeError(f"git commit failed: {c_proc.stderr.strip() or c_proc.stdout.strip()}")

    m = _COMMIT_SHA_RE.search(c_proc.stdout)
    return m.group(1) if m else "committed"


def retire_legacy_log(
    repo_dir: Path,
    dt_vn: datetime,
    author_name: str,
    author_email: str,
) -> str | None:
    """Remove legacy LAST_UPDATED.txt if tracked by git and commit cleanup cleanly."""
    legacy = repo_dir / "LAST_UPDATED.txt"
    if not legacy.exists():
        return None
    tracked = _run_git(repo_dir, ["ls-files", "--error-unmatch", "LAST_UPDATED.txt"])
    if tracked.returncode != 0:
        return None

    ensure_local_git_identity(repo_dir, author_name, author_email)
    rm_proc = _run_git(repo_dir, ["rm", "-f", "LAST_UPDATED.txt"])
    if rm_proc.returncode != 0:
        return None

    iso_ts = dt_vn.isoformat(timespec="seconds")
    commit_env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
        "GIT_AUTHOR_DATE": iso_ts,
        "GIT_COMMITTER_DATE": iso_ts,
    }
    msg = "chore(corpus): supersede flat timestamp log with structured JSONL/CSV observatory"
    c_proc = _run_git(repo_dir, ["commit", "-m", msg], env_extra=commit_env)
    if c_proc.returncode != 0:
        raise RuntimeError(f"git commit (retire legacy log) failed: {c_proc.stderr.strip()}")
    sha_proc = _run_git(repo_dir, ["rev-parse", "--short", "HEAD"])
    return sha_proc.stdout.strip() if sha_proc.returncode == 0 else "retired"


def pull_rebase_and_push(repo_dir: Path, branch: str = "main", retries: int = 3) -> bool:
    """Rebase onto remote origin/<branch> with exponential backoff before pushing."""
    last_err = ""
    for attempt in range(retries):
        pull_proc = _run_git(
            repo_dir,
            ["pull", "--rebase", "-X", "theirs", "origin", branch],
        )
        if pull_proc.returncode != 0:
            last_err = pull_proc.stderr.strip() or pull_proc.stdout.strip()
            _run_git(repo_dir, ["rebase", "--abort"])
            time.sleep(2 ** attempt)
            continue

        push_proc = _run_git(repo_dir, ["push", "origin", branch])
        if push_proc.returncode == 0:
            return True
        last_err = push_proc.stderr.strip() or push_proc.stdout.strip()
        time.sleep(2 ** attempt)

    raise RuntimeError(f"Failed to rebase/push after {retries} attempts: {last_err}")

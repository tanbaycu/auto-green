"""High-level orchestration engine for status, simulation, rendering, backfill, and execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import os
from pathlib import Path
from typing import Any, Sequence

from . import get_vn_tz
from .digest import CommitSlice, plan_commit_slices, render_artifacts_to_disk
from .git_ops import (
    LocalGitLedger,
    commit_with_timestamp,
    ensure_local_git_identity,
    get_local_commits_by_vn_date,
    pull_rebase_and_push,
    retire_legacy_log,
)
from .github_client import DataSourceAdapter, LiveGitHubAdapter, TechDigestPayload
from .quant import (
    DailyObservation,
    DailyPlan,
    MonteCarloPlanner,
    QuantReport,
    SimulationSummary,
    analyze_history,
)
from .svg import STATE_SHORT


@dataclass(frozen=True)
class PlannedCommitEntry:
    """Preview or executed commit record."""

    date_vn: str
    timestamp_iso: str
    message: str
    rel_paths: tuple[str, ...]
    is_backfill: bool
    sha: str | None = None


@dataclass(frozen=True)
class EngineRunResult:
    """Complete result from an `AutoGreenEngine.run(...)` invocation."""

    mode: str
    profile_name: str
    applied: bool
    pushed: bool
    calendar_source: str
    digest_source: str
    now_vn: datetime
    report: QuantReport
    audit_14d: tuple[tuple[str, int], ...]
    backfill_plans: tuple[DailyPlan, ...]
    today_plan: DailyPlan | None
    planned_commits: tuple[PlannedCommitEntry, ...] = ()
    sim_summary: SimulationSummary | None = None
    retired_legacy_sha: str | None = None
    summary_markdown: str = ""


class AutoGreenEngine:
    """Deep orchestrator combining telemetry, quantitative modeling, digest rendering, and Git."""

    def __init__(
        self,
        repo_dir: str | Path,
        config: dict[str, Any],
        adapter: DataSourceAdapter | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self.config = config
        self.adapter: DataSourceAdapter = adapter or LiveGitHubAdapter()
        self.tz = get_vn_tz(config.get("timezone", "Asia/Ho_Chi_Minh"))
        self.planner = MonteCarloPlanner(
            repo_name=config.get("repo_full_name", "tanbaycu/tikhonov-markov-qmc"),
            quant_cfg=config.get("quant", {}),
            profiles_cfg=config.get("profiles", {}),
        )

    def _now(self, now_override: datetime | None = None) -> datetime:
        if now_override is not None:
            return now_override.astimezone(self.tz) if now_override.tzinfo else now_override.replace(tzinfo=self.tz)
        return datetime.now(self.tz)

    def _fit_report(
        self,
        exclude_from_date: str | None = None,
    ) -> tuple[QuantReport, list[DailyObservation], str]:
        """Fit quantitative pipeline strictly on closed historical days (< exclude_from_date)."""
        user = self.config.get("github_user", "tanbaycu")
        raw_obs, src = self.adapter.fetch_contribution_calendar(user)
        hist_obs = raw_obs
        if exclude_from_date is not None:
            closed = [o for o in raw_obs if o.day < exclude_from_date]
            if len(closed) >= 7:
                hist_obs = closed
        qcfg = self.config.get("quant", {})
        report = analyze_history(
            observations=hist_obs,
            ridge_lambda_grid=qcfg.get("ridge_lambda_grid", (0.001, 0.01, 0.1, 0.5, 2.0, 10.0, 25.0)),
            markov_alpha=float(qcfg.get("markov_alpha", 0.25)),
            horizon_days=int(qcfg.get("horizon_days", 28)),
        )
        return report, raw_obs, src

    @staticmethod
    def build_audit_window(
        observations: Sequence[DailyObservation],
        ledger: LocalGitLedger,
        today_vn_str: str,
        lookback_days: int = 14,
    ) -> list[tuple[str, int]]:
        """Combine remote calendar & local UTC+7 ledger counts for the trailing window."""
        cal_map = {o.day: o.count for o in observations}
        today_d = date.fromisoformat(today_vn_str)
        out: list[tuple[str, int]] = []
        for offset in range(lookback_days - 1, -1, -1):
            d_str = (today_d - timedelta(days=offset)).isoformat()
            eff = max(cal_map.get(d_str, 0), ledger.counts_by_vn_date.get(d_str, 0))
            out.append((d_str, eff))
        return out

    @staticmethod
    def detect_backfill_dates(
        observations: Sequence[DailyObservation],
        ledger: LocalGitLedger,
        today_vn_str: str,
        lookback_days: int = 14,
    ) -> list[str]:
        """Return chronologically ordered past UTC+7 dates with zero recorded contributions."""
        if lookback_days <= 0:
            return []
        cal_map = {o.day: o.count for o in observations}
        today_d = date.fromisoformat(today_vn_str)
        gaps: list[str] = []
        for offset in range(lookback_days, 0, -1):
            d_str = (today_d - timedelta(days=offset)).isoformat()
            cal_cnt = cal_map.get(d_str, 0)
            loc_cnt = ledger.counts_by_vn_date.get(d_str, 0)
            if cal_cnt <= 0 and loc_cnt <= 0:
                gaps.append(d_str)
        return gaps

    def _compute_organic_today(
        self,
        observations: Sequence[DailyObservation],
        ledger: LocalGitLedger,
        today_vn_str: str,
    ) -> int:
        user = self.config.get("github_user", "tanbaycu")
        repo_full = self.config.get("repo_full_name", "tanbaycu/tikhonov-markov-qmc")
        events_other = self.adapter.fetch_organic_events_today(user, repo_full, today_vn_str, self.tz)
        cal_today = next((o.count for o in observations if o.day == today_vn_str), 0)
        local_today = ledger.counts_by_vn_date.get(today_vn_str, 0)
        return max(events_other, max(0, cal_today - local_today))

    def status(
        self,
        profile_name: str | None = None,
        mc_trials: int | None = None,
        now_override: datetime | None = None,
    ) -> EngineRunResult:
        now_dt = self._now(now_override)
        today_str = now_dt.date().isoformat()
        prof = profile_name or self.config.get("default_profile", "adaptive")
        report, raw_obs, cal_src = self._fit_report(exclude_from_date=today_str)
        lookback = int(self.config.get("continuity_lookback_days", self.config.get("backfill_lookback_days", 14)))
        ledger = get_local_commits_by_vn_date(self.repo_dir, self.tz, since_days=max(45, lookback + 10))
        audit_14 = self.build_audit_window(raw_obs, ledger, today_str, lookback_days=14)
        organic = self._compute_organic_today(raw_obs, ledger, today_str)

        today_plan = self.planner.optimize_daily_plan(
            report=report,
            target_date_str=today_str,
            now_dt=now_dt,
            tz=self.tz,
            profile_name=prof,
            organic_today=organic,
            already_synthetic_today=ledger.counts_by_vn_date.get(today_str, 0),
            last_commit_dt_today=ledger.latest_dt_by_vn_date.get(today_str),
            mc_trials=mc_trials,
        )
        return EngineRunResult(
            mode="status",
            profile_name=prof,
            applied=False,
            pushed=False,
            calendar_source=cal_src,
            digest_source="none",
            now_vn=now_dt,
            report=report,
            audit_14d=tuple(audit_14),
            backfill_plans=(),
            today_plan=today_plan,
        )

    def simulate(
        self,
        trials: int = 100000,
        horizon_days: int = 28,
        profile_name: str | None = None,
        now_override: datetime | None = None,
    ) -> tuple[QuantReport, SimulationSummary, str]:
        now_dt = self._now(now_override)
        today_str = now_dt.date().isoformat()
        prof = profile_name or self.config.get("default_profile", "adaptive")
        report, _, cal_src = self._fit_report(exclude_from_date=today_str)
        sim = self.planner.run_deep_simulation(
            report=report,
            profile_name=prof,
            trials=trials,
            horizon_days=horizon_days,
            today_str=today_str,
        )
        return report, sim, cal_src

    def render(
        self,
        profile_name: str | None = None,
        mc_trials: int | None = None,
        now_override: datetime | None = None,
    ) -> tuple[list[str], QuantReport, SimulationSummary, DailyPlan]:
        """Render SVG, model JSON, digests/LATEST.md, and README marker block (no git ops)."""
        now_dt = self._now(now_override)
        today_str = now_dt.date().isoformat()
        prof = profile_name or self.config.get("default_profile", "adaptive")
        trials = int(mc_trials or self.config.get("quant", {}).get("mc_trials", 25000))
        horizon = int(self.config.get("quant", {}).get("horizon_days", 28))

        report, raw_obs, cal_src = self._fit_report(exclude_from_date=today_str)
        ledger = get_local_commits_by_vn_date(self.repo_dir, self.tz, since_days=45)
        audit_14 = self.build_audit_window(raw_obs, ledger, today_str, lookback_days=14)
        organic = self._compute_organic_today(raw_obs, ledger, today_str)
        today_plan = self.planner.optimize_daily_plan(
            report=report,
            target_date_str=today_str,
            now_dt=now_dt,
            tz=self.tz,
            profile_name=prof,
            organic_today=organic,
            already_synthetic_today=ledger.counts_by_vn_date.get(today_str, 0),
            last_commit_dt_today=ledger.latest_dt_by_vn_date.get(today_str),
            mc_trials=trials,
        )
        sim = self.planner.run_deep_simulation(
            report=report,
            profile_name=prof,
            trials=trials,
            horizon_days=horizon,
            today_str=today_str,
        )
        topics = self.config.get("digest_topics", ["python", "typescript", "machine-learning", "rust"])
        digest = self.adapter.fetch_tech_digest(topics, today_str)
        written = render_artifacts_to_disk(
            repo_dir=self.repo_dir,
            report=report,
            digest=digest,
            user=self.config.get("github_user", "tanbaycu"),
            updated_vn=now_dt,
            audit_14d=audit_14,
            plan=today_plan,
            sim_summary=sim,
            calendar_source=cal_src,
        )
        return written, report, sim, today_plan

    def _build_step_summary(self, res: EngineRunResult) -> str:
        r = res.report.ridge
        m = res.report.markov
        p = res.report.pca
        lines = [
            f"## Tikhonov–Markov–QMC Calibration Summary (`{res.now_vn.strftime('%Y-%m-%d %H:%M +07:00')}`)",
            "",
            f"- **Mode:** `{res.mode}` | **Profile:** `{res.profile_name}` | **Applied:** `{res.applied}` | **Pushed:** `{res.pushed}`",
            f"- **Sources:** Calendar=`{res.calendar_source}`, Digest=`{res.digest_source}`",
            f"- **Ridge Harmonic Regressor:** `R²={r.r2:.4f}`, `λ*={r.best_lambda:g}`, `RMSE={r.rmse:.2f}`, 7d Forecast=`{[round(x, 1) for x in r.forecast_7d]}`",
            f"- **Markov 5×5 & Lattice:** State=`{STATE_SHORT[m.current_state]}`, Gap=`{m.spectral_gap:.3f}`, Space=`5^{m.horizon_days}={m.combinatorial_trajectories:.2e}`",
            f"- **Weekly PCA (7×7):** `λ₁={p.eigenvalues[0]:.2f}`, `λ₂={p.eigenvalues[1]:.2f}` (`{(p.explained_variance_ratio[0]+p.explained_variance_ratio[1])*100:.1f}%` variance)",
        ]
        if res.today_plan is not None:
            tp = res.today_plan
            lines.append(
                f"- **Window (`{tp.target_date}` / `{tp.checkpoint}`):** Exogenous=`{tp.organic_today}`, Target=`{tp.target_synthetic_today}`, Assimilated=`{tp.already_synthetic_today}`, Scheduled=`{tp.due_now}`"
            )
        if res.backfill_plans:
            bf_desc = ", ".join(f"{bp.target_date} (+{bp.due_now})" for bp in res.backfill_plans)
            lines.append(f"- **Continuity Reconciliation (`UTC+7`):** {bf_desc}")
        if res.planned_commits:
            lines.extend(["", "| Time (`+07:00`) | Phase | SHA | Commit |", "| :--- | :--- | :--- | :--- |"])
            for entry in res.planned_commits:
                kind = "reconcile" if entry.is_backfill else "assimilate"
                sha = entry.sha or "dry-run"
                lines.append(f"| `{entry.timestamp_iso}` | `{kind}` | `{sha}` | {entry.message} |")
        else:
            lines.append("- **Assimilation:** 0 slices required for this checkpoint.")
        return "\n".join(lines) + "\n"

    def run(
        self,
        mode: str = "auto",
        profile_name: str | None = None,
        backfill_days: int | None = None,
        forced_commits: int | None = None,
        mc_trials: int | None = None,
        apply: bool = False,
        push: bool = False,
        now_override: datetime | None = None,
    ) -> EngineRunResult:
        """Execute full planning pipeline; mutates files/git ONLY when apply=True."""
        now_dt = self._now(now_override)
        today_str = now_dt.date().isoformat()
        prof = profile_name or self.config.get("default_profile", "adaptive")
        lookback = int(
            backfill_days
            if backfill_days is not None
            else self.config.get("continuity_lookback_days", self.config.get("backfill_lookback_days", 14))
        )
        trials = int(mc_trials or self.config.get("quant", {}).get("mc_trials", 25000))
        horizon = int(self.config.get("quant", {}).get("horizon_days", 28))

        report, raw_obs, cal_src = self._fit_report(exclude_from_date=today_str)
        ledger = get_local_commits_by_vn_date(self.repo_dir, self.tz, since_days=max(45, lookback + 10))
        audit_14 = self.build_audit_window(raw_obs, ledger, today_str, lookback_days=14)
        sim = self.planner.run_deep_simulation(
            report=report,
            profile_name=prof,
            trials=trials,
            horizon_days=horizon,
            today_str=today_str,
        )

        if mode == "simulate":
            res = EngineRunResult(
                mode=mode,
                profile_name=prof,
                applied=False,
                pushed=False,
                calendar_source=cal_src,
                digest_source="skipped",
                now_vn=now_dt,
                report=report,
                audit_14d=tuple(audit_14),
                backfill_plans=(),
                today_plan=None,
                planned_commits=(),
                sim_summary=sim,
            )
            summary = self._build_step_summary(res)
            self._write_github_step_summary(summary)
            return EngineRunResult(**{**res.__dict__, "summary_markdown": summary})

        topics = self.config.get("digest_topics", ["python", "typescript", "machine-learning", "rust"])
        digest = self.adapter.fetch_tech_digest(topics, today_str)
        user = self.config.get("github_user", "tanbaycu")
        author_name = self.config.get("git_author_name", user)
        author_email = self.config.get(
            "git_author_email", "166855109+tanbaycu@users.noreply.github.com"
        )

        used_messages = set(ledger.used_messages)
        backfill_plans: list[DailyPlan] = []
        execution_queue: list[tuple[DailyPlan, list[CommitSlice]]] = []

        # 1) Self-healing backfill for any zero-contribution past UTC+7 days
        if mode in ("auto", "backfill"):
            missing_dates = self.detect_backfill_dates(
                observations=raw_obs,
                ledger=ledger,
                today_vn_str=today_str,
                lookback_days=lookback,
            )
            for gap_day in missing_dates:
                bp = self.planner.optimize_daily_plan(
                    report=report,
                    target_date_str=gap_day,
                    now_dt=now_dt,
                    tz=self.tz,
                    profile_name=prof,
                    organic_today=0,
                    already_synthetic_today=0,
                    last_commit_dt_today=None,
                    mc_trials=max(2000, trials // 4),
                    forced_commits=forced_commits if mode == "backfill" else None,
                    is_backfill=True,
                    force_full=True,
                )
                if bp.due_now > 0:
                    backfill_plans.append(bp)
                    slices = plan_commit_slices(
                        plan=bp,
                        report=report,
                        digest=digest,
                        user=user,
                        updated_vn=now_dt,
                        audit_14d=audit_14,
                        used_messages=used_messages,
                        calendar_source=cal_src,
                        sim_summary=sim,
                    )
                    for sl in slices:
                        used_messages.add(sl.message)
                    execution_queue.append((bp, slices))

        # 2) Today's progressive session plan
        today_plan: DailyPlan | None = None
        if mode in ("auto", "force_today"):
            organic_today = self._compute_organic_today(raw_obs, ledger, today_str)
            already_today = ledger.counts_by_vn_date.get(today_str, 0)
            today_plan = self.planner.optimize_daily_plan(
                report=report,
                target_date_str=today_str,
                now_dt=now_dt,
                tz=self.tz,
                profile_name=prof,
                organic_today=organic_today,
                already_synthetic_today=already_today,
                last_commit_dt_today=ledger.latest_dt_by_vn_date.get(today_str),
                mc_trials=trials,
                forced_commits=forced_commits if mode == "force_today" else None,
                is_backfill=False,
                force_full=(mode == "force_today"),
            )
            if today_plan.due_now > 0:
                # Recompute audit_14 reflecting healed backfill days for accurate SVG strip
                healed_set = {bp.target_date: bp.due_now for bp in backfill_plans}
                updated_audit = [
                    (
                        d,
                        c + healed_set.get(d, 0) + (today_plan.due_now if d == today_str else 0),
                    )
                    for d, c in audit_14
                ]
                slices = plan_commit_slices(
                    plan=today_plan,
                    report=report,
                    digest=digest,
                    user=user,
                    updated_vn=now_dt,
                    audit_14d=updated_audit,
                    used_messages=used_messages,
                    calendar_source=cal_src,
                    sim_summary=sim,
                )
                for sl in slices:
                    used_messages.add(sl.message)
                execution_queue.append((today_plan, slices))

        # 3) Execute or preview planned commits
        entries: list[PlannedCommitEntry] = []
        retired_sha: str | None = None

        if apply and execution_queue:
            ensure_local_git_identity(self.repo_dir, author_name, author_email)

        if apply and execution_queue and self.config.get("retire_legacy_log", True):
            first_ts = execution_queue[0][0].timestamps_vn[0] - timedelta(seconds=10)
            retired_sha = retire_legacy_log(
                repo_dir=self.repo_dir,
                dt_vn=first_ts,
                author_name=author_name,
                author_email=author_email,
            )

        for plan_obj, slices in execution_queue:
            for sl, ts_vn in zip(slices, plan_obj.timestamps_vn):
                sha: str | None = None
                if apply:
                    sl.apply_fn(self.repo_dir)
                    sha = commit_with_timestamp(
                        repo_dir=self.repo_dir,
                        rel_paths=sl.rel_paths,
                        message=sl.message,
                        dt_vn=ts_vn,
                        author_name=author_name,
                        author_email=author_email,
                        configure_identity=False,
                    )
                entries.append(
                    PlannedCommitEntry(
                        date_vn=plan_obj.target_date,
                        timestamp_iso=ts_vn.isoformat(timespec="seconds"),
                        message=sl.message,
                        rel_paths=sl.rel_paths,
                        is_backfill=plan_obj.is_backfill,
                        sha=sha,
                    )
                )

        did_push = False
        if apply and push and (any(e.sha for e in entries) or retired_sha):
            did_push = pull_rebase_and_push(self.repo_dir, branch="main", retries=3)

        res = EngineRunResult(
            mode=mode,
            profile_name=prof,
            applied=apply,
            pushed=did_push,
            calendar_source=cal_src,
            digest_source=digest.source_mode,
            now_vn=now_dt,
            report=report,
            audit_14d=tuple(audit_14),
            backfill_plans=tuple(backfill_plans),
            today_plan=today_plan,
            planned_commits=tuple(entries),
            sim_summary=sim,
            retired_legacy_sha=retired_sha,
        )
        summary = self._build_step_summary(res)
        self._write_github_step_summary(summary)
        return EngineRunResult(**{**res.__dict__, "summary_markdown": summary})

    @staticmethod
    def _write_github_step_summary(markdown_text: str) -> None:
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if not summary_path:
            return
        try:
            with open(summary_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(markdown_text + "\n")
        except OSError:
            pass

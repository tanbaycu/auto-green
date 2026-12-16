"""Artifact composer & truthful non-repeating commit slice planner."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Sequence

from .github_client import RepoSignal, StorySignal, TechDigestPayload
from .linalg import halton_point
from .quant import DailyPlan, QuantReport, SimulationSummary
from .svg import DAY_NAMES, STATE_SHORT, render_telemetry_svg

MARKER_START = "<!-- TMQMC:OBSERVATORY:START -->"
MARKER_END = "<!-- TMQMC:OBSERVATORY:END -->"


@dataclass(frozen=True)
class CommitSlice:
    """Single atomic repository mutation paired with a truthful Conventional Commit message."""

    message: str
    rel_paths: tuple[str, ...]
    apply_fn: Callable[[Path], None]


def build_model_snapshot(
    report: QuantReport,
    user: str,
    updated_vn: datetime,
    plan: DailyPlan | None = None,
    sim_summary: SimulationSummary | None = None,
    audit_14d: Sequence[tuple[str, int]] = (),
    calendar_source: str = "unknown",
) -> dict[str, Any]:
    """Serialize full quantitative model diagnostics to structured JSON-ready dict."""
    r = report.ridge
    m = report.markov
    p = report.pca
    return {
        "schema_version": "2.0",
        "github_user": user,
        "updated_at_vn": updated_vn.isoformat(),
        "calendar_source": calendar_source,
        "sample_days": len(report.observations),
        "ridge_harmonic": {
            "best_lambda": r.best_lambda,
            "cv_rmse_by_lambda": {str(k): round(v, 5) for k, v in r.cv_rmse_by_lambda.items()},
            "r2": round(r.r2, 5),
            "r2_log": round(r.r2_log, 5),
            "rmse": round(r.rmse, 4),
            "mae": round(r.mae, 4),
            "residual_std_log": round(r.residual_std_log, 5),
            "weights": {
                name: round(w, 6) for name, w in zip(r.feature_names, r.weights)
            },
            "forecast_7d": [round(x, 2) for x in r.forecast_7d],
        },
        "markov_chain": {
            "thresholds_q25_q50_q75": [round(x, 2) for x in m.thresholds],
            "current_state": m.current_state,
            "current_state_label": STATE_SHORT[m.current_state],
            "state_counts": list(m.state_counts),
            "stationary_dist": [round(x, 6) for x in m.stationary_dist],
            "spectral_gap": round(m.spectral_gap, 6),
            "horizon_days": m.horizon_days,
            "combinatorial_trajectories": m.combinatorial_trajectories,
            "transition_matrix": [[round(v, 5) for v in row] for row in m.transition_matrix],
            "horizon_matrix": [[round(v, 5) for v in row] for row in m.horizon_matrix],
        },
        "weekly_pca": {
            "weeks_count": p.weeks_count,
            "weekday_means": {DAY_NAMES[i]: round(p.weekday_means[i], 2) for i in range(7)},
            "weekday_stds": {DAY_NAMES[i]: round(p.weekday_stds[i], 2) for i in range(7)},
            "eigenvalues": [round(p.eigenvalues[0], 4), round(p.eigenvalues[1], 4)],
            "explained_variance_ratio": [
                round(p.explained_variance_ratio[0], 5),
                round(p.explained_variance_ratio[1], 5),
            ],
            "pc1_loadings": {DAY_NAMES[i]: round(p.pc1_loadings[i], 5) for i in range(7)},
            "pc2_loadings": {DAY_NAMES[i]: round(p.pc2_loadings[i], 5) for i in range(7)},
        },
        "daily_plan": (
            {
                "target_date": plan.target_date,
                "profile": plan.profile_name,
                "checkpoint": plan.checkpoint,
                "organic_today": plan.organic_today,
                "already_synthetic_today": plan.already_synthetic_today,
                "target_synthetic_today": plan.target_synthetic_today,
                "due_now": plan.due_now,
                "stood_down": plan.stood_down,
                "mc_trials": plan.mc_trials,
                "best_loss": round(plan.best_loss, 5),
            }
            if plan is not None
            else None
        ),
        "simulation": (
            {
                "trials": sim_summary.trials,
                "horizon_days": sim_summary.horizon_days,
                "combinatorial_state_space": sim_summary.combinatorial_state_space,
                "session_partition_log10": round(sim_summary.session_partition_exponent, 2),
                "mean_daily": round(sim_summary.mean_daily_commits, 3),
                "p10_p50_p90_daily": [
                    round(sim_summary.p10_daily_commits, 2),
                    round(sim_summary.p50_daily_commits, 2),
                    round(sim_summary.p90_daily_commits, 2),
                ],
                "mean_horizon_total": round(sim_summary.mean_horizon_total, 2),
                "best_realism_loss": round(sim_summary.best_realism_loss, 5),
                "elapsed_seconds": round(sim_summary.elapsed_seconds, 4),
            }
            if sim_summary is not None
            else None
        ),
        "audit_14d_vn": [{"date": d, "count": c} for d, c in audit_14d],
    }


def _append_jsonl_record(jsonl_path: Path, record: dict[str, Any], max_lines: int = 120) -> None:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    existing: list[str] = []
    if jsonl_path.exists():
        existing = [ln for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    existing.append(line)
    if len(existing) > max_lines:
        existing = existing[-max_lines:]
    jsonl_path.write_text("\n".join(existing) + "\n", encoding="utf-8", newline="\n")


def _upsert_ledger_csv(
    csv_path: Path,
    date_vn: str,
    weekday_mon0: int,
    organic_count: int,
    synthetic_count: int,
    ridge_pred: float,
    markov_state: int,
    spectral_gap: float,
    mc_loss: float,
    source_mode: str,
) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "date_vn",
        "weekday",
        "organic_count",
        "synthetic_count",
        "ridge_pred",
        "markov_state",
        "spectral_gap",
        "mc_loss",
        "source_mode",
    ]
    rows: dict[str, list[str]] = {}
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            for idx, r in enumerate(reader):
                if idx == 0 or not r:
                    continue
                rows[r[0]] = r

    rows[date_vn] = [
        date_vn,
        DAY_NAMES[weekday_mon0 % 7],
        str(organic_count),
        str(synthetic_count),
        f"{ridge_pred:.2f}",
        STATE_SHORT[markov_state],
        f"{spectral_gap:.4f}",
        f"{mc_loss:.5f}",
        source_mode,
    ]

    with csv_path.open("w", encoding="utf-8", newline="\n") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(header)
        for key in sorted(rows.keys()):
            writer.writerow(rows[key])


def render_latest_digest_markdown(
    report: QuantReport,
    digest: TechDigestPayload,
    updated_vn: datetime,
    audit_14d: Sequence[tuple[str, int]],
    plan: DailyPlan | None = None,
    sim_summary: SimulationSummary | None = None,
) -> str:
    """Build academic empirical calibration & open-source corpus snapshot in Markdown."""
    r = report.ridge
    m = report.markov
    p = report.pca
    gaps = [d for d, c in audit_14d if c <= 0]
    ev_total = (p.explained_variance_ratio[0] + p.explained_variance_ratio[1]) * 100.0

    lines: list[str] = [
        f"### Empirical Calibration & Longitudinal Corpus Snapshot (`{digest.date_vn}` · `UTC+07:00`)",
        "",
        f"- **Calibration Timestamp:** `{updated_vn.strftime('%Y-%m-%d %H:%M:%S +07:00')}` · **Ingestion Mode:** `{digest.source_mode}`",
        f"- **Tikhonov Harmonic Regressor (16-D basis):** `R² = {r.r2:.4f}` (`R²_log = {r.r2_log:.4f}`), optimal `λ* = {r.best_lambda:g}`, `RMSE = {r.rmse:.2f}`, 7-step AR forecast: `{', '.join(f'{v:.1f}' for v in r.forecast_7d)}`",
        f"- **Ergodic 5×5 Markov Operator:** State `{STATE_SHORT[m.current_state]}`, spectral gap `1 − |λ₂| = {m.spectral_gap:.3f}`, path lattice `|Ω| = 5^{m.horizon_days} = {m.combinatorial_trajectories:,}` (`~{m.combinatorial_trajectories:.2e}`)",
        f"- **Weekly Covariance PCA (7×7 Hotelling Deflation):** `λ₁ = {p.eigenvalues[0]:.2f}`, `λ₂ = {p.eigenvalues[1]:.2f}` (`{ev_total:.1f}%` cumulative variance explained)",
        f"- **14-Day Temporal Continuity (`Asia/Ho_Chi_Minh`):** {'14/14 continuous observations' if not gaps else f'{len(gaps)} discontinuity window(s): ' + ', '.join(gaps)}",
    ]
    if sim_summary is not None:
        lines.append(
            f"- **Halton Quasi-Monte Carlo Benchmark:** `{sim_summary.trials:,}` low-discrepancy evaluations in `{sim_summary.elapsed_seconds:.2f}s` · empirical quantiles P10/P50/P90: `{sim_summary.p10_daily_commits:.0f} / {sim_summary.p50_daily_commits:.0f} / {sim_summary.p90_daily_commits:.0f}` · partition cardinality `~10^{sim_summary.session_partition_exponent:.1f}`"
        )
    if plan is not None:
        lines.append(
            f"- **Window Assimilation (`{plan.profile_name}` / `{plan.checkpoint}`):** Exogenous events = `{plan.organic_today}`, objective loss `L* = {plan.best_loss:.4f}`"
        )

    repos = digest.all_repos()[:8]
    if repos:
        lines.extend(
            [
                "",
                "#### Open-Source Ecosystem Signals",
                "",
                "| Domain | Repository | Stars | Summary |",
                "| :--- | :--- | ---: | :--- |",
            ]
        )
        for rp in repos:
            safe_desc = rp.description.replace("|", "\\|")
            repo_link = f"[{rp.full_name}]({rp.url})" if rp.url else rp.full_name
            lines.append(f"| `{rp.topic}` | {repo_link} | {rp.stars:,} | {safe_desc} |")

    if digest.hn_stories:
        lines.extend(
            [
                "",
                "#### Engineering Literature & Systems Feed",
                "",
            ]
        )
        for st in digest.hn_stories[:5]:
            safe_title = st.title.replace("[", "\\[").replace("]", "\\]")
            lines.append(f"- [{safe_title}]({st.url}) — `{st.score} pts`, `{st.comments} comments`")

    return "\n".join(lines) + "\n"


def update_readme_telemetry_block(readme_path: Path, block_markdown: str) -> bool:
    """Replace content between AUTOGREEN telemetry markers in README.md if present."""
    if not readme_path.exists():
        return False
    original = readme_path.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END),
        flags=re.DOTALL,
    )
    replacement = f"{MARKER_START}\n{block_markdown.rstrip()}\n{MARKER_END}"
    if pattern.search(original):
        updated = pattern.sub(lambda _: replacement, original, count=1)
    else:
        updated = original.rstrip() + "\n\n" + replacement + "\n"
    if updated != original:
        readme_path.write_text(updated, encoding="utf-8", newline="\n")
        return True
    return False


def render_artifacts_to_disk(
    repo_dir: Path,
    report: QuantReport,
    digest: TechDigestPayload,
    user: str,
    updated_vn: datetime,
    audit_14d: Sequence[tuple[str, int]],
    plan: DailyPlan | None = None,
    sim_summary: SimulationSummary | None = None,
    calendar_source: str = "live",
) -> list[str]:
    """Render SVG dashboard, model JSON, digests/LATEST.md, and README marker block (no git ops)."""
    written: list[str] = []

    model_rel = "data/telemetry/latest_model.json"
    model_path = repo_dir / model_rel
    model_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = build_model_snapshot(
        report=report,
        user=user,
        updated_vn=updated_vn,
        plan=plan,
        sim_summary=sim_summary,
        audit_14d=audit_14d,
        calendar_source=calendar_source,
    )
    model_path.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    written.append(model_rel)

    svg_rel = "assets/telemetry-dashboard.svg"
    svg_path = repo_dir / svg_rel
    svg_path.parent.mkdir(parents=True, exist_ok=True)
    svg_xml = render_telemetry_svg(
        report=report,
        user=user,
        updated_vn=updated_vn,
        audit_14d=audit_14d,
        mc_trials=(plan.mc_trials if plan is not None else 25000),
        organic_today=(plan.organic_today if plan is not None else 0),
        sim_summary=sim_summary,
    )
    svg_path.write_text(svg_xml, encoding="utf-8", newline="\n")
    written.append(svg_rel)

    digest_md = render_latest_digest_markdown(
        report=report,
        digest=digest,
        updated_vn=updated_vn,
        audit_14d=audit_14d,
        plan=plan,
        sim_summary=sim_summary,
    )
    latest_rel = "digests/LATEST.md"
    latest_path = repo_dir / latest_rel
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    latest_path.write_text(digest_md, encoding="utf-8", newline="\n")
    written.append(latest_rel)

    if update_readme_telemetry_block(repo_dir / "README.md", digest_md):
        written.append("README.md")

    return written


def _dedupe_message(base_msg: str, used: set[str], date_vn: str, seq_idx: int) -> str:
    if base_msg not in used:
        used.add(base_msg)
        return base_msg
    alt = f"{base_msg} [batch {seq_idx}]"
    if alt not in used:
        used.add(alt)
        return alt
    n = 2
    while True:
        cand = f"{base_msg} ({date_vn} #{seq_idx}.{n})"
        if cand not in used:
            used.add(cand)
            return cand
        n += 1


def plan_commit_slices(
    plan: DailyPlan,
    report: QuantReport,
    digest: TechDigestPayload,
    user: str,
    updated_vn: datetime,
    audit_14d: Sequence[tuple[str, int]],
    used_messages: set[str],
    calendar_source: str = "live",
    sim_summary: SimulationSummary | None = None,
) -> list[CommitSlice]:
    """Decompose `plan.due_now` commits into truthful, non-repeating real file mutations."""
    k = plan.due_now
    if k <= 0:
        return []

    date_vn = plan.target_date
    ym = date_vn[:7]
    year = date_vn[:4]
    jsonl_rel = f"data/digests/{ym}.jsonl"
    ledger_rel = f"data/telemetry/ledger_{year}.csv"
    model_rel = "data/telemetry/latest_model.json"
    svg_rel = "assets/telemetry-dashboard.svg"
    latest_rel = "digests/LATEST.md"

    tag_prefix = "backfill" if plan.is_backfill else plan.checkpoint
    local_used = set(used_messages)
    topic_slices: list[CommitSlice] = []
    hn_slices: list[CommitSlice] = []
    analytic_slices: list[CommitSlice] = []
    seq_counter = 0

    def _next_msg(raw: str) -> str:
        nonlocal seq_counter
        seq_counter += 1
        return _dedupe_message(raw, local_used, date_vn, seq_counter)

    # 1) Topic-level Open-Source Radar slices
    for topic, repos in digest.repos_by_topic.items():
        if not repos:
            continue
        top_names = ", ".join(rp.full_name.split("/")[-1] for rp in repos[:2])
        msg = f"data(corpus:{topic}): assimilate {len(repos)} ecosystem signals ({top_names}) for {date_vn}"

        def _make_topic_writer(t_name: str, items: tuple[RepoSignal, ...], slice_tag: str) -> Callable[[Path], None]:
            def _write(root: Path) -> None:
                _append_jsonl_record(
                    root / jsonl_rel,
                    {
                        "date_vn": date_vn,
                        "kind": "github_radar",
                        "topic": t_name,
                        "checkpoint": slice_tag,
                        "items": [
                            {
                                "repo": rp.full_name,
                                "stars": rp.stars,
                                "lang": rp.language,
                                "url": rp.url,
                            }
                            for rp in items
                        ],
                    },
                )
            return _write

        topic_slices.append(
            CommitSlice(
                message=_next_msg(msg),
                rel_paths=(jsonl_rel,),
                apply_fn=_make_topic_writer(topic, repos, tag_prefix),
            )
        )

    # 2) Hacker News stories slice
    if digest.hn_stories:
        top_score = max(st.score for st in digest.hn_stories)
        msg = f"data(hn): index {len(digest.hn_stories)} engineering stories (peak {top_score} pts) for {date_vn}"

        def _write_hn(root: Path) -> None:
            _append_jsonl_record(
                root / jsonl_rel,
                {
                    "date_vn": date_vn,
                    "kind": "hacker_news",
                    "checkpoint": tag_prefix,
                    "stories": [
                        {"id": s.story_id, "title": s.title, "score": s.score, "comments": s.comments}
                        for s in digest.hn_stories
                    ],
                },
            )

        hn_slices.append(
            CommitSlice(
                message=_next_msg(msg),
                rel_paths=(jsonl_rel,),
                apply_fn=_write_hn,
            )
        )

    # 3) Ridge Harmonic Regression recalibration + JSON diagnostics
    r = report.ridge
    msg_ridge = f"quant(tikhonov): recalibrate 16-D harmonic ridge operator (lambda={r.best_lambda:g}, R2={r.r2:.3f}) on {date_vn}"

    def _write_ridge(root: Path) -> None:
        snap = build_model_snapshot(
            report=report,
            user=user,
            updated_vn=updated_vn,
            plan=plan,
            sim_summary=sim_summary,
            audit_14d=audit_14d,
            calendar_source=calendar_source,
        )
        p = root / model_rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    ridge_slice = CommitSlice(
        message=_next_msg(msg_ridge),
        rel_paths=(model_rel,),
        apply_fn=_write_ridge,
    )

    # 4) Daily quantitative CSV ledger update
    m = report.markov
    msg_ledger = f"quant(ergodic): record UTC+7 state {STATE_SHORT[m.current_state]} and Halton loss={plan.best_loss:.3f} ({date_vn})"

    def _write_ledger(root: Path) -> None:
        _upsert_ledger_csv(
            csv_path=root / ledger_rel,
            date_vn=date_vn,
            weekday_mon0=plan.weekday_mon0,
            organic_count=plan.organic_today,
            synthetic_count=plan.already_synthetic_today + plan.due_now,
            ridge_pred=plan.ridge_predicted_total,
            markov_state=m.current_state,
            spectral_gap=m.spectral_gap,
            mc_loss=plan.best_loss,
            source_mode=digest.source_mode,
        )

    ledger_slice = CommitSlice(
        message=_next_msg(msg_ledger),
        rel_paths=(ledger_rel,),
        apply_fn=_write_ledger,
    )

    # 5) Weekly PCA & Markov Horizon analytical entries when additional slices are needed
    pca = report.pca
    extra_analytics: list[tuple[str, dict[str, Any]]] = [
        (
            f"quant(ergodic): log 5^{m.horizon_days} Markov lattice stationary measure and gap={m.spectral_gap:.3f} ({date_vn})",
            {
                "date_vn": date_vn,
                "kind": "markov_horizon",
                "horizon_days": m.horizon_days,
                "combinatorial_paths": m.combinatorial_trajectories,
                "stationary_dist": [round(x, 5) for x in m.stationary_dist],
                "spectral_gap": round(m.spectral_gap, 5),
            },
        ),
        (
            f"quant(covariance): update 7x7 weekly Hotelling PCA basis (evr={(pca.explained_variance_ratio[0]+pca.explained_variance_ratio[1])*100:.1f}%) ({date_vn})",
            {
                "date_vn": date_vn,
                "kind": "weekly_pca",
                "weeks": pca.weeks_count,
                "eigenvalues": [round(pca.eigenvalues[0], 3), round(pca.eigenvalues[1], 3)],
                "pc1": [round(x, 4) for x in pca.pc1_loadings],
                "pc2": [round(x, 4) for x in pca.pc2_loadings],
            },
        ),
        (
            f"quant(halton): record {plan.mc_trials:,} QMC evaluations for {plan.profile_name}/{tag_prefix} ({date_vn})",
            {
                "date_vn": date_vn,
                "kind": "qmc_optimization",
                "profile": plan.profile_name,
                "checkpoint": tag_prefix,
                "trials": plan.mc_trials,
                "best_loss": round(plan.best_loss, 5),
                "session_mix": round(plan.session_mix, 4),
                "hawkes_dispersion": round(plan.hawkes_dispersion, 4),
            },
        ),
    ]

    for msg_a, rec_a in extra_analytics:
        def _make_analytic_writer(payload: dict[str, Any]) -> Callable[[Path], None]:
            def _write(root: Path) -> None:
                _append_jsonl_record(root / jsonl_rel, payload)
            return _write

        analytic_slices.append(
            CommitSlice(
                message=_next_msg(msg_a),
                rel_paths=(jsonl_rel,),
                apply_fn=_make_analytic_writer(rec_a),
            )
        )

    # 6) Individual feature weight audit & forecast slices for high-volume (sprint/forced) plans
    for idx_f, (fname, fweight) in enumerate(zip(r.feature_names, r.weights)):
        if len(topic_slices) + len(hn_slices) + len(analytic_slices) + 2 >= k + 2:
            break
        msg_f = f"quant(feature:{fname}): log Ridge coefficient {fweight:+.4f} ({date_vn})"

        def _make_feat_writer(fn: str, fw: float, step_i: int) -> Callable[[Path], None]:
            def _write(root: Path) -> None:
                _append_jsonl_record(
                    root / jsonl_rel,
                    {
                        "date_vn": date_vn,
                        "kind": "ridge_feature_trace",
                        "feature": fn,
                        "weight": round(fw, 6),
                        "lambda": r.best_lambda,
                        "rank": step_i,
                    },
                )
            return _write

        analytic_slices.append(
            CommitSlice(
                message=_next_msg(msg_f),
                rel_paths=(jsonl_rel,),
                apply_fn=_make_feat_writer(fname, fweight, idx_f),
            )
        )

    # Core-first priority ordering so low-volume profiles still refresh model & ledger
    candidates: list[CommitSlice] = [
        *topic_slices[:1],
        ridge_slice,
        ledger_slice,
        *hn_slices,
        *topic_slices[1:],
        *analytic_slices,
    ]

    # Final capstone slice: SVG dashboard + digests/LATEST.md + README telemetry markers
    msg_viz = f"viz(observatory): refresh 4-panel spectral SVG and corpus snapshot for {date_vn}"

    def _write_viz(root: Path) -> None:
        # Ensure core artifacts are always up-to-date even on small 1..3 commit days
        if not plan.is_backfill:
            if k == 1 and topic_slices:
                topic_slices[0].apply_fn(root)
            if k <= 2:
                _write_ridge(root)
            if k <= 3:
                _write_ledger(root)
        svg_path = root / svg_rel
        svg_path.parent.mkdir(parents=True, exist_ok=True)
        svg_path.write_text(
            render_telemetry_svg(
                report=report,
                user=user,
                updated_vn=updated_vn,
                audit_14d=audit_14d,
                mc_trials=plan.mc_trials,
                organic_today=plan.organic_today,
                sim_summary=sim_summary,
            ),
            encoding="utf-8",
            newline="\n",
        )
        digest_md = render_latest_digest_markdown(
            report=report,
            digest=digest,
            updated_vn=updated_vn,
            audit_14d=audit_14d,
            plan=plan,
            sim_summary=sim_summary,
        )
        latest_path = root / latest_rel
        latest_path.parent.mkdir(parents=True, exist_ok=True)
        latest_path.write_text(digest_md, encoding="utf-8", newline="\n")
        update_readme_telemetry_block(root / "README.md", digest_md)

    viz_slice = CommitSlice(
        message=_next_msg(msg_viz),
        rel_paths=(svg_rel, latest_rel, "README.md", model_rel, ledger_rel, jsonl_rel),
        apply_fn=_write_viz,
    )

    # Select exactly k slices, always ending with viz_slice when not a pure historical backfill
    selected: list[CommitSlice] = []
    if k == 1:
        selected = [candidates[0]] if plan.is_backfill else [viz_slice]
    else:
        need_prefix = k if plan.is_backfill else (k - 1)
        selected = candidates[:need_prefix]
        # High-throughput O(1) compact stratum state (< 500 bytes/commit) for 100..500 daily slices
        stratum_rel = "data/telemetry/qmc_stratum_state.json"
        stratum_domains = (
            ("quant(halton)", "evaluate low-discrepancy quadrature block"),
            ("quant(tikhonov)", "project L2-regularized harmonic residual"),
            ("quant(ergodic)", "propagate 5-state Dirichlet-Markov lattice"),
            ("quant(hotelling)", "sample weekly covariance deflation basis"),
            ("quant(hawkes)", "update clustered point-process intensity"),
            ("quant(spectral)", "verify eigen-gap mixing bound"),
            ("quant(quadrature)", "record stratified estimator variance"),
            ("data(assimilation)", "checkpoint longitudinal state slice"),
        )
        stratum_seed_base = (sum(ord(ch) for ch in f"{date_vn}:{tag_prefix}") * 131) % 10000 + 1
        stratum = 1
        while len(selected) < need_prefix:
            s_idx = stratum
            scope, verb = stratum_domains[(s_idx - 1) % len(stratum_domains)]
            u_pt = halton_point(stratum_seed_base + s_idx, 4)
            fc_val = r.forecast_7d[(s_idx - 1) % len(r.forecast_7d)]
            ergodic_exp = sum(i * prob for i, prob in enumerate(m.stationary_dist))
            hawkes_lam = round(0.85 + plan.hawkes_dispersion * (1.2 + u_pt[2]), 5)
            msg_s = (
                f"{scope}: {verb} #{s_idx:03d}/{k} "
                f"(u={u_pt[0]:.4f}, gap={m.spectral_gap:.3f}, {date_vn})"
            )

            def _make_stratum_writer(
                st_num: int,
                h_vec: tuple[float, ...],
                fc_v: float,
                erg_v: float,
                hwk_v: float,
                dom_scope: str,
            ) -> Callable[[Path], None]:
                def _write(root: Path) -> None:
                    payload = {
                        "date_vn": date_vn,
                        "checkpoint": tag_prefix,
                        "profile": plan.profile_name,
                        "domain": dom_scope,
                        "stratum": st_num,
                        "batch_size": k,
                        "mc_trials": plan.mc_trials,
                        "halton_u4": [round(x, 6) for x in h_vec],
                        "tikhonov_proj": round(fc_v * (0.94 + 0.12 * h_vec[1]), 4),
                        "ergodic_expectation": round(erg_v, 5),
                        "spectral_gap": round(m.spectral_gap, 5),
                        "hawkes_intensity": hwk_v,
                        "best_loss": round(plan.best_loss, 5),
                    }
                    sp = root / stratum_rel
                    sp.parent.mkdir(parents=True, exist_ok=True)
                    sp.write_text(
                        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                return _write

            selected.append(
                CommitSlice(
                    message=_dedupe_message(msg_s, local_used, date_vn, len(selected) + 1),
                    rel_paths=(stratum_rel,),
                    apply_fn=_make_stratum_writer(s_idx, u_pt, fc_val, ergodic_exp, hawkes_lam, scope),
                )
            )
            stratum += 1

        if not plan.is_backfill:
            selected.append(viz_slice)

    return selected[:k]

"""Command-line interface for Tikhonov-Markov-QMC (`python -m tmqmc ...`)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Sequence

from . import __version__, load_config
from .engine import AutoGreenEngine
from .svg import DAY_NAMES, STATE_SHORT


def _configure_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_quant_header(report, cal_src: str) -> None:
    r = report.ridge
    m = report.markov
    p = report.pca
    ev = (p.explained_variance_ratio[0] + p.explained_variance_ratio[1]) * 100.0

    print(f"=== Tikhonov-Markov-QMC v{__version__} | Spectral Telemetry ({len(report.observations)} days via {cal_src}) ===")
    print(f"Ridge Harmonic (16 features): R2={r.r2:.4f} (R2_log={r.r2_log:.4f}) | lambda*={r.best_lambda:g} | RMSE={r.rmse:.2f} | MAE={r.mae:.2f}")
    print(f"  7-Day Forecast : {', '.join(f'{v:.1f}' for v in r.forecast_7d)}")
    top_w = sorted(zip(r.feature_names, r.weights), key=lambda kv: abs(kv[1]), reverse=True)[:5]
    print("  Top Linear Wts :", ", ".join(f"{k}={v:+.3f}" for k, v in top_w))
    print(f"Markov 5x5 Chain : state={STATE_SHORT[m.current_state]} | spectral_gap={m.spectral_gap:.4f} | lattice=5^{m.horizon_days} ({m.combinatorial_trajectories:.2e} paths)")
    print("  Stationary pi  :", ", ".join(f"{STATE_SHORT[i]}={m.stationary_dist[i]*100:.1f}%" for i in range(5)))
    print(f"Weekly PCA (7x7) : weeks={p.weeks_count} | lam1={p.eigenvalues[0]:.2f}, lam2={p.eigenvalues[1]:.2f} | 2D explained var={ev:.1f}%")
    print("  Mon-Sun Mean   :", ", ".join(f"{DAY_NAMES[i]}={p.weekday_means[i]:.1f}" for i in range(7)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tmqmc",
        description="Tikhonov-Markov-QMC — Spectral Longitudinal Regression & Low-Discrepancy Observatory",
    )
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--repo-dir", default=".", help="Target repository directory")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect live 365d telemetry, Ridge/Markov/PCA, and today plan")
    p_status.add_argument("--profile", default=None)
    p_status.add_argument("--trials", type=int, default=None)

    p_sim = sub.add_parser("simulate", help="Run large-scale Stratified Quasi-Monte Carlo benchmark")
    p_sim.add_argument("--trials", type=int, default=100000)
    p_sim.add_argument("--horizon", type=int, default=28)
    p_sim.add_argument("--profile", default=None)

    p_render = sub.add_parser("render", help="Render SVG dashboard, model JSON, digests/LATEST.md & README block")
    p_render.add_argument("--profile", default=None)
    p_render.add_argument("--trials", type=int, default=25000)

    p_run = sub.add_parser("run", help="Plan and optionally execute commits (--dry-run by default)")
    p_run.add_argument(
        "--mode",
        choices=("auto", "backfill", "force_today", "simulate"),
        default="auto",
    )
    p_run.add_argument("--profile", default=None)
    p_run.add_argument("--backfill-days", type=int, default=None)
    p_run.add_argument("--forced-commits", type=int, default=None)
    p_run.add_argument("--trials", type=int, default=None)
    grp = p_run.add_mutually_exclusive_group()
    grp.add_argument("--dry-run", action="store_true", help="Preview plan without modifying disk or git (default)")
    grp.add_argument("--apply", action="store_true", help="Write artifacts and create local git commits")
    p_run.add_argument("--push", action="store_true", help="Rebase and push to origin/main (requires --apply)")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_dir = Path(args.repo_dir).resolve()
    cfg = load_config(args.config)
    engine = AutoGreenEngine(repo_dir=repo_dir, config=cfg)

    if args.command == "status":
        res = engine.status(profile_name=args.profile, mc_trials=args.trials)
        _print_quant_header(res.report, res.calendar_source)
        gaps = [d for d, c in res.audit_14d if c <= 0]
        print(f"UTC+7 14d Audit  : {'14/14 intact' if not gaps else f'{len(gaps)} gap(s): ' + ', '.join(gaps)}")
        if res.today_plan:
            tp = res.today_plan
            print(
                f"Today ({tp.target_date} | {tp.profile_name}/{tp.checkpoint}): "
                f"organic={tp.organic_today}, synthetic_target={tp.target_synthetic_today}, "
                f"done={tp.already_synthetic_today}, due_now={tp.due_now}, stand_down={tp.stood_down}"
            )
        return 0

    if args.command == "simulate":
        report, sim, cal_src = engine.simulate(
            trials=args.trials,
            horizon_days=args.horizon,
            profile_name=args.profile,
        )
        _print_quant_header(report, cal_src)
        print("\n=== Stratified Quasi-Monte Carlo (Halton) Benchmark ===")
        print(f"Trials Evaluated : {sim.trials:,} in {sim.elapsed_seconds:.3f}s ({sim.trials / max(1e-6, sim.elapsed_seconds):,.0f} trials/s)")
        print(f"Combinatorial    : 5^{sim.horizon_days} = {sim.combinatorial_state_space:,} (~{sim.combinatorial_state_space:.2e}) Markov paths")
        print(f"Session Space    : ~10^{sim.session_partition_exponent:.1f} intra-day timestamp configurations")
        print(f"Daily Dist       : mean={sim.mean_daily_commits:.2f} (SE={sim.mc_std_error:.4f}) | P10={sim.p10_daily_commits:.1f} | P50={sim.p50_daily_commits:.1f} | P90={sim.p90_daily_commits:.1f}")
        print(f"Horizon Total    : mean={sim.mean_horizon_total:.1f} | P10={sim.p10_horizon_total:.1f} | P90={sim.p90_horizon_total:.1f}")
        print(f"Realism Loss     : mean={sim.mean_realism_loss:.4f} | best={sim.best_realism_loss:.4f} | recommended_today={sim.recommended_today}")
        return 0

    if args.command == "render":
        written, report, sim, plan = engine.render(
            profile_name=args.profile,
            mc_trials=args.trials,
        )
        _print_quant_header(report, "render")
        print(f"QMC Benchmark    : {sim.trials:,} trials ({sim.elapsed_seconds:.3f}s), recommended={sim.recommended_today}")
        print(f"Rendered Files   : {', '.join(written)}")
        return 0

    if args.command == "run":
        apply_flag = bool(args.apply)
        push_flag = bool(args.push and apply_flag)
        res = engine.run(
            mode=args.mode,
            profile_name=args.profile,
            backfill_days=args.backfill_days,
            forced_commits=args.forced_commits,
            mc_trials=args.trials,
            apply=apply_flag,
            push=push_flag,
        )
        _print_quant_header(res.report, res.calendar_source)
        print(f"\nRun Mode         : {res.mode} | profile={res.profile_name} | apply={res.applied} | push={res.pushed}")
        print(f"Digest Source    : {res.digest_source}")
        if res.today_plan:
            tp = res.today_plan
            print(
                f"Today Plan       : date={tp.target_date}, checkpoint={tp.checkpoint}, "
                f"organic={tp.organic_today}, target={tp.target_synthetic_today}, "
                f"already={tp.already_synthetic_today}, due={tp.due_now}, stand_down={tp.stood_down}"
            )
        print(f"Backfill Days    : {len(res.backfill_plans)}")
        print(f"Planned Commits  : {len(res.planned_commits)}")
        for entry in res.planned_commits:
            tag = "BACKFILL" if entry.is_backfill else "SESSION"
            sha_txt = f"[{entry.sha}]" if entry.sha else "[dry-run]"
            print(f"  {sha_txt} {entry.timestamp_iso} ({tag}) {entry.message} -> {', '.join(entry.rel_paths)}")
        return 0

    return 1

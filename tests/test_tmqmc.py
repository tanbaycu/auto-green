"""Comprehensive unit & end-to-end integration tests for Tikhonov-Markov-QMC (tmqmc)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from pathlib import Path
import random
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from tmqmc import get_vn_tz, load_config
from tmqmc.digest import plan_commit_slices
from tmqmc.engine import AutoGreenEngine
from tmqmc.github_client import OfflineSyntheticAdapter, parse_public_contributions_html
from tmqmc.linalg import (
    dot,
    halton_point,
    mat_add_ridge,
    mat_mul,
    mat_power,
    mat_transpose,
    mat_vec_mul,
    solve_linear_system,
    top_k_eigen_symmetric,
    weekly_pca_projection,
)
from tmqmc.quant import (
    DailyObservation,
    MarkovActivityChain,
    MonteCarloPlanner,
    RidgeHarmonicRegressor,
    analyze_history,
    commits_due_now,
    daily_seed,
    sample_session_timestamps,
)
from tmqmc.svg import render_telemetry_svg


class TestLinearAlgebra(unittest.TestCase):
    def test_solve_linear_system_exact(self) -> None:
        A = [
            [4.0, 1.0, 2.0],
            [1.0, 5.0, 1.0],
            [2.0, 1.0, 6.0],
        ]
        A_reg = mat_add_ridge(A, 0.5, skip_first=False)
        x_true = [2.5, -1.25, 3.75]
        b = mat_vec_mul(A_reg, x_true)
        x_sol = solve_linear_system(A_reg, b)
        for a, b_val in zip(x_true, x_sol):
            self.assertAlmostEqual(a, b_val, places=9)

    def test_mat_power_stochastic_invariant(self) -> None:
        P = [
            [0.2, 0.4, 0.2, 0.1, 0.1],
            [0.1, 0.3, 0.3, 0.2, 0.1],
            [0.05, 0.2, 0.4, 0.25, 0.1],
            [0.05, 0.1, 0.25, 0.4, 0.2],
            [0.05, 0.05, 0.2, 0.3, 0.4],
        ]
        P28 = mat_power(P, 28)
        for row in P28:
            self.assertAlmostEqual(sum(row), 1.0, places=9)
            for v in row:
                self.assertGreaterEqual(v, 0.0)

    def test_top_k_eigen_symmetric_exact(self) -> None:
        # Construct symmetric matrix with known eigenvalues 9.0, 4.0, 1.0 via orthogonal similarity
        inv_s2 = 1.0 / math.sqrt(2.0)
        Q = [
            [inv_s2, inv_s2, 0.0],
            [inv_s2, -inv_s2, 0.0],
            [0.0, 0.0, 1.0],
        ]
        D = [
            [9.0, 0.0, 0.0],
            [0.0, 4.0, 0.0],
            [0.0, 0.0, 1.0],
        ]
        A = mat_mul(mat_mul(Q, D), mat_transpose(Q))
        pairs = top_k_eigen_symmetric(A, k=2)
        self.assertAlmostEqual(pairs[0][0], 9.0, places=7)
        self.assertAlmostEqual(pairs[1][0], 4.0, places=7)
        self.assertAlmostEqual(abs(dot(pairs[0][1], pairs[1][1])), 0.0, places=8)

    def test_weekly_pca_projection_shape_and_variance(self) -> None:
        rng = random.Random(42)
        counts = []
        wds = []
        start = date(2026, 1, 5)  # Monday
        for i in range(140):
            d = start + timedelta(days=i)
            wd = d.weekday()
            base = 20.0 if wd < 5 else 8.0
            counts.append(max(1.0, base + 4.0 * math.sin(i / 7.0) + rng.uniform(-1.5, 1.5)))
            wds.append(wd)
        res = weekly_pca_projection(counts, weekdays_mon0=wds)
        self.assertEqual(res.weeks_count, 20)
        self.assertEqual(len(res.projected_weeks), 20)
        self.assertGreaterEqual(res.eigenvalues[0], res.eigenvalues[1])
        self.assertLessEqual(sum(res.explained_variance_ratio), 1.0001)

    def test_halton_points_strictly_unit_hypercube(self) -> None:
        for i in range(1, 200):
            pt = halton_point(i, 5)
            self.assertEqual(len(pt), 5)
            for coord in pt:
                self.assertGreater(coord, 0.0)
                self.assertLess(coord, 1.0)


class TestQuantitativeModels(unittest.TestCase):
    def _synthetic_periodic_series(self, n: int = 120) -> list[DailyObservation]:
        rng = random.Random(123)
        start = date(2026, 7, 1)
        obs = []
        for t in range(n):
            d = start + timedelta(days=t)
            signal = 22.0 + 11.0 * math.sin(2.0 * math.pi * t / 7.0) + 0.14 * t + rng.gauss(0.0, 1.1)
            obs.append(DailyObservation(day=d.isoformat(), count=max(1, int(round(signal))), weekday_mon0=d.weekday()))
        return obs

    def test_ridge_harmonic_recovers_sinusoid_trend(self) -> None:
        obs = self._synthetic_periodic_series(120)
        grid = (0.001, 0.01, 0.1, 0.5, 2.0, 10.0)
        fit = RidgeHarmonicRegressor(lambda_grid=grid).fit(obs)
        self.assertIn(fit.best_lambda, grid)
        self.assertGreater(fit.r2, 0.85)
        self.assertEqual(len(fit.forecast_7d), 7)
        self.assertTrue(all(x >= 0.0 for x in fit.forecast_7d))

    def test_markov_stationary_and_combinatorial_space(self) -> None:
        obs = self._synthetic_periodic_series(120)
        mc = MarkovActivityChain(alpha=0.25, horizon_days=28).fit([o.count for o in obs])
        self.assertEqual(mc.combinatorial_trajectories, 5 ** 28)
        self.assertEqual(mc.combinatorial_trajectories, 37_252_902_984_619_140_625)
        self.assertAlmostEqual(sum(mc.stationary_dist), 1.0, places=9)
        # Verify P^T @ pi == pi
        PT = mat_transpose(mc.transition_matrix)
        pi_next = mat_vec_mul(PT, mc.stationary_dist)
        l1_err = sum(abs(a - b) for a, b in zip(pi_next, mc.stationary_dist))
        self.assertLess(l1_err, 1e-9)
        for row in mc.horizon_matrix:
            self.assertAlmostEqual(sum(row), 1.0, places=9)

    def test_planner_activity_aware_and_progressive_idempotency(self) -> None:
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.json")
        obs = self._synthetic_periodic_series(120)
        report = analyze_history(obs)
        planner = MonteCarloPlanner("tanbaycu/tikhonov-markov-qmc", cfg["quant"], cfg["profiles"])
        tz = get_vn_tz()

        # Deterministic seed invariant
        self.assertEqual(daily_seed("tanbaycu/tikhonov-markov-qmc", "2026-12-16"), daily_seed("tanbaycu/tikhonov-markov-qmc", "2026-12-16"))
        self.assertNotEqual(daily_seed("tanbaycu/tikhonov-markov-qmc", "2026-12-16"), daily_seed("tanbaycu/tikhonov-markov-qmc", "2026-12-17"))

        # Exogenous stand-down when organic >= 5 (stealth_light profile)
        now_afternoon = datetime(2026, 12, 16, 15, 0, 0, tzinfo=tz)
        stand_down_plan = planner.optimize_daily_plan(
            report=report,
            target_date_str="2026-12-16",
            now_dt=now_afternoon,
            tz=tz,
            profile_name="stealth_light",
            organic_today=15,
            mc_trials=2000,
        )
        self.assertTrue(stand_down_plan.stood_down)
        self.assertEqual(stand_down_plan.target_synthetic_today, 0)
        self.assertEqual(stand_down_plan.due_now, 0)

        # Progressive 3 checkpoints converge monotonically and stay idempotent
        ratios = cfg["quant"]["checkpoint_ratios"]
        t_morn = datetime(2026, 12, 16, 9, 0, 0, tzinfo=tz)
        t_aft = datetime(2026, 12, 16, 15, 0, 0, tzinfo=tz)
        t_eve = datetime(2026, 12, 16, 20, 30, 0, tzinfo=tz)
        target = 10

        cp1, due1 = commits_due_now(target, 0, t_morn, ratios)
        self.assertEqual(cp1, "morning")
        self.assertEqual(due1, 5)  # ceil(10 * 0.42)
        # Re-running morning checkpoint is strictly idempotent
        _, due1_repeat = commits_due_now(target, due1, t_morn, ratios)
        self.assertEqual(due1_repeat, 0)

        cp2, due2 = commits_due_now(target, due1, t_aft, ratios)
        self.assertEqual(cp2, "afternoon")
        self.assertEqual(due1 + due2, 8)  # ceil(10 * 0.78)

        cp3, due3 = commits_due_now(target, due1 + due2, t_eve, ratios)
        self.assertEqual(cp3, "evening")
        self.assertEqual(due1 + due2 + due3, target)

        # Sampled timestamps strictly increasing, +07:00, <= now_vn
        ts = sample_session_timestamps(
            target_date_str="2026-12-16",
            count=6,
            seed=999,
            tz=tz,
            max_dt=t_aft,
        )
        self.assertEqual(len(ts), 6)
        for i, dt in enumerate(ts):
            self.assertEqual(dt.utcoffset(), timedelta(hours=7))
            self.assertEqual(dt.date().isoformat(), "2026-12-16")
            self.assertLessEqual(dt, t_aft)
            if i > 0:
                self.assertGreater(dt, ts[i - 1])

    def test_svg_renderer_produces_valid_xml(self) -> None:
        obs = self._synthetic_periodic_series(100)
        report = analyze_history(obs)
        tz = get_vn_tz()
        audit_14 = [(o.day, o.count) for o in obs[-14:]]
        svg_xml = render_telemetry_svg(
            report=report,
            user="tanbaycu",
            updated_vn=datetime(2026, 12, 16, 9, 30, 0, tzinfo=tz),
            audit_14d=audit_14,
            mc_trials=25000,
            organic_today=3,
        )
        root = ET.fromstring(svg_xml)
        self.assertTrue(root.tag.endswith("svg"))

    def test_public_html_parser(self) -> None:
        sample_html = (
            '<td id="c-1" data-date="2026-12-14" data-level="2"></td>'
            '<td id="c-2" data-date="2026-12-15" data-level="0"></td>'
            '<tool-tip for="c-1">19 contributions on December 14th.</tool-tip>'
            '<tool-tip for="c-2">No contributions on December 15th.</tool-tip>'
        )
        parsed = parse_public_contributions_html(sample_html)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].day, "2026-12-14")
        self.assertEqual(parsed[0].count, 19)
        self.assertEqual(parsed[1].day, "2026-12-15")
        self.assertEqual(parsed[1].count, 0)

    def test_hard_200_ceiling_and_compact_slices(self) -> None:
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.json")
        obs = self._synthetic_periodic_series(120)
        report = analyze_history(obs)
        planner = MonteCarloPlanner("tanbaycu/tikhonov-markov-qmc", cfg["quant"], cfg["profiles"])
        tz = get_vn_tz()

        # 1) Across 30 consecutive days with 0 exogenous activity, targets span [25, 165] naturally
        targets_zero_exog: list[int] = []
        start = date(2026, 12, 1)
        for offset in range(30):
            d_str = (start + timedelta(days=offset)).isoformat()
            now_dt = datetime.fromisoformat(f"{d_str}T17:15:00+07:00")
            pl = planner.optimize_daily_plan(
                report=report,
                target_date_str=d_str,
                now_dt=now_dt,
                tz=tz,
                profile_name="adaptive",
                organic_today=0,
                mc_trials=1000,
            )
            self.assertFalse(pl.stood_down)
            self.assertGreaterEqual(pl.target_synthetic_today, 25)
            self.assertLessEqual(pl.target_synthetic_today, 165)
            targets_zero_exog.append(pl.target_synthetic_today)

        self.assertGreaterEqual(max(targets_zero_exog) - min(targets_zero_exog), 60)

        # 2) With exogenous activity from other repos (0..300), total NEVER exceeds 200
        for exog in (0, 50, 120, 175, 200, 260, 300):
            pl = planner.optimize_daily_plan(
                report=report,
                target_date_str="2026-12-17",
                now_dt=datetime(2026, 12, 17, 17, 15, 0, tzinfo=tz),
                tz=tz,
                profile_name="adaptive",
                organic_today=exog,
                mc_trials=1000,
            )
            if exog >= 200:
                self.assertEqual(pl.target_synthetic_today, 0)
                self.assertTrue(pl.stood_down)
            else:
                self.assertLessEqual(exog + pl.target_synthetic_today, 200)
                self.assertLessEqual(pl.target_synthetic_today, 200)

        # 3) Verify 180 slices have 0 duplicate messages and compact O(1) stratum JSON (< 2048 bytes)
        plan_180 = planner.optimize_daily_plan(
            report=report,
            target_date_str="2026-12-16",
            now_dt=datetime(2026, 12, 16, 17, 15, 0, tzinfo=tz),
            tz=tz,
            profile_name="adaptive",
            forced_commits=180,
            mc_trials=1000,
        )
        adapter = OfflineSyntheticAdapter(end_date_str="2026-12-16")
        digest = adapter.fetch_tech_digest(cfg["digest_topics"], "2026-12-16")
        slices = plan_commit_slices(
            plan=plan_180,
            report=report,
            digest=digest,
            user="tanbaycu",
            updated_vn=datetime(2026, 12, 16, 17, 15, 0, tzinfo=tz),
            audit_14d=[(o.day, o.count) for o in obs[-14:]],
            used_messages=set(),
        )
        self.assertEqual(len(slices), 180)
        self.assertEqual(len({s.message for s in slices}), 180)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slices[100].apply_fn(root)
            st_file = root / "data" / "telemetry" / "qmc_stratum_state.json"
            self.assertTrue(st_file.exists())
            self.assertLess(st_file.stat().st_size, 2048)

    def test_regression_no_midday_escalation_and_quiet_hours(self) -> None:
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.json")
        tz = get_vn_tz()

        # Regression 1: Delayed cron waking up at 01:30 AM VN must NOT fire morning commits
        ratios = cfg["quant"]["checkpoint_ratios"]
        t_midnight_delayed = datetime(2026, 12, 18, 1, 30, 0, tzinfo=tz)
        cp_quiet, due_quiet = commits_due_now(120, 0, t_midnight_delayed, ratios, force_full=False)
        self.assertEqual(cp_quiet, "quiet_hours")
        self.assertEqual(due_quiet, 0)

        # Regression 2: Excluding partial today (< today_str) prevents L2 -> L3 -> L4 target jump
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            targets_seen: list[int] = []
            for partial_today_cnt, hour in ((5, 7), (120, 12), (350, 17)):
                adapter = OfflineSyntheticAdapter(
                    end_date_str="2026-12-18",
                    days=90,
                    organic_today=partial_today_cnt,
                )
                engine = AutoGreenEngine(repo_dir=repo, config=cfg, adapter=adapter)
                rep, _, _ = engine._fit_report(exclude_from_date="2026-12-18")
                self.assertTrue(all(o.day < "2026-12-18" for o in rep.observations))
                pl = engine.planner.optimize_daily_plan(
                    report=rep,
                    target_date_str="2026-12-18",
                    now_dt=datetime(2026, 12, 18, hour, 20, 0, tzinfo=tz),
                    tz=tz,
                    profile_name="adaptive",
                    organic_today=0,
                    mc_trials=1000,
                )
                targets_seen.append(pl.target_synthetic_today)

            # All 3 checkpoints MUST compute the exact same daily target (zero mid-day ratcheting)
            self.assertEqual(len(set(targets_seen)), 1)


class TestEndToEndTempGitRepo(unittest.TestCase):
    def test_backfill_and_today_apply_in_isolated_git_repo(self) -> None:
        tz = get_vn_tz()
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.json")
        cfg["quant"]["mc_trials"] = 1500  # Fast CI unit test execution

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "--local", "user.name", "init-user"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "--local", "user.email", "init@example.com"], cwd=tmp, check=True, capture_output=True)

            (repo / "README.md").write_text(
                "# Test Repo\n\n<!-- TMQMC:OBSERVATORY:START -->\nold\n<!-- TMQMC:OBSERVATORY:END -->\n",
                encoding="utf-8",
            )
            (repo / "LAST_UPDATED.txt").write_text("legacy\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True, capture_output=True)
            init_env = {
                **__import__("os").environ,
                "GIT_AUTHOR_DATE": "2026-09-01T10:00:00+07:00",
                "GIT_COMMITTER_DATE": "2026-09-01T10:00:00+07:00",
            }
            subprocess.run(["git", "commit", "-m", "chore: initial"], cwd=tmp, env=init_env, check=True, capture_output=True)

            adapter = OfflineSyntheticAdapter(
                end_date_str="2026-12-16",
                days=90,
                organic_today=0,
                zero_dates=("2026-12-02", "2026-12-15"),
            )
            engine = AutoGreenEngine(repo_dir=repo, config=cfg, adapter=adapter)
            now_fixed = datetime(2026, 12, 16, 20, 30, 0, tzinfo=tz)

            res = engine.run(
                mode="auto",
                profile_name="stealth_light",
                backfill_days=15,
                mc_trials=1500,
                apply=True,
                push=False,
                now_override=now_fixed,
            )

            self.assertTrue(res.applied)
            self.assertFalse(res.pushed)
            self.assertIsNotNone(res.retired_legacy_sha)
            self.assertFalse((repo / "LAST_UPDATED.txt").exists())

            # Verify both missed UTC+7 days were backfilled
            bf_dates = {bp.target_date for bp in res.backfill_plans}
            self.assertEqual(bf_dates, {"2026-12-02", "2026-12-15"})
            self.assertGreater(len(res.planned_commits), 0)

            # Inspect git log for author email, uniqueness, and exact UTC+7 author dates
            full_log = subprocess.run(
                ["git", "log", "--format=%ae%x1f%aI%x1f%s"],
                cwd=tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            lines = [ln for ln in full_log.stdout.splitlines() if "chore: initial" not in ln]
            self.assertGreaterEqual(len(lines), 4)

            seen_msgs: set[str] = set()
            commit_vn_dates: set[str] = set()
            for ln in lines:
                email, iso_dt, msg = ln.split("\x1f", 2)
                self.assertEqual(email, "166855109+tanbaycu@users.noreply.github.com")
                self.assertNotIn(msg, seen_msgs, f"Duplicate commit message detected: {msg}")
                seen_msgs.add(msg)
                dt_vn = datetime.fromisoformat(iso_dt).astimezone(tz)
                self.assertEqual(dt_vn.utcoffset(), timedelta(hours=7))
                commit_vn_dates.add(dt_vn.date().isoformat())

            self.assertIn("2026-12-02", commit_vn_dates)
            self.assertIn("2026-12-15", commit_vn_dates)
            self.assertIn("2026-12-16", commit_vn_dates)

            # Verify generated data artifacts & valid SVG XML
            svg_path = repo / "assets" / "telemetry-dashboard.svg"
            self.assertTrue(svg_path.exists())
            ET.fromstring(svg_path.read_text(encoding="utf-8"))
            self.assertTrue((repo / "data" / "telemetry" / "latest_model.json").exists())
            self.assertTrue((repo / "data" / "telemetry" / "ledger_2026.csv").exists())
            self.assertTrue((repo / "data" / "digests" / "2026-12.jsonl").exists())
            self.assertTrue((repo / "digests" / "LATEST.md").exists())
            readme_txt = (repo / "README.md").read_text(encoding="utf-8")
            self.assertIn("Tikhonov Harmonic Regressor", readme_txt)

            # Verify idempotency: running again at same timestamp produces 0 new commits
            res_repeat = engine.run(
                mode="auto",
                profile_name="stealth_light",
                backfill_days=15,
                mc_trials=1500,
                apply=True,
                push=False,
                now_override=now_fixed,
            )
            self.assertEqual(len(res_repeat.planned_commits), 0)
            self.assertEqual(len(res_repeat.backfill_plans), 0)


if __name__ == "__main__":
    unittest.main()

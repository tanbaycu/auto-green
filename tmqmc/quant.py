"""Quantitative modeling engine: Harmonic Ridge Regression, Markov operator, and QMC planner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
import hashlib
import hmac
import math
import random
from typing import Any, Sequence

from .linalg import (
    Matrix,
    Vector,
    WeeklyPCAResult,
    dot,
    halton_sequence,
    mat_add_ridge,
    mat_mul,
    mat_power,
    mat_transpose,
    mat_vec_mul,
    solve_linear_system,
    vec_norm,
    weekly_pca_projection,
)

FEATURE_NAMES: tuple[str, ...] = (
    "bias",
    "trend_linear",
    "trend_quad",
    "sin_wk_1",
    "cos_wk_1",
    "sin_wk_2",
    "cos_wk_2",
    "sin_wk_3",
    "cos_wk_3",
    "sin_month",
    "cos_month",
    "is_weekend",
    "lag1_log",
    "ma7_log",
    "ma30_log",
    "momentum_1v7",
)

STATE_LABELS: tuple[str, ...] = ("Rest (L0)", "Light (L1)", "Moderate (L2)", "High (L3)", "Peak (L4)")


@dataclass(frozen=True)
class DailyObservation:
    """Single day in the contribution time series (date in YYYY-MM-DD)."""

    day: str
    count: int
    weekday_mon0: int  # 0=Mon .. 6=Sun


@dataclass(frozen=True)
class RidgeFitResult:
    """Immutable diagnostics and weights from Harmonic Ridge Regression."""

    best_lambda: float
    cv_rmse_by_lambda: dict[float, float]
    weights: tuple[float, ...]
    feature_names: tuple[str, ...]
    fitted_counts: tuple[float, ...]
    fitted_logs: tuple[float, ...]
    r2: float
    r2_log: float
    rmse: float
    mae: float
    residual_std_log: float
    forecast_7d: tuple[float, ...]
    forecast_7d_log: tuple[float, ...]
    n_samples: int


@dataclass(frozen=True)
class MarkovResult:
    """Immutable 5-state GitHub intensity Markov chain diagnostics."""

    thresholds: tuple[float, float, float]  # (q25, q50, q75)
    transition_matrix: Matrix
    horizon_matrix: Matrix
    stationary_dist: tuple[float, ...]
    spectral_gap: float
    horizon_days: int
    combinatorial_trajectories: int
    current_state: int
    state_counts: tuple[int, ...]


@dataclass(frozen=True)
class DailyPlan:
    """Optimized execution plan for a specific Vietnam calendar date."""

    target_date: str
    weekday_mon0: int
    profile_name: str
    checkpoint: str
    organic_today: int
    already_synthetic_today: int
    ridge_predicted_total: float
    markov_prev_state: int
    optimal_total_target: int
    target_synthetic_today: int
    due_now: int
    stood_down: bool
    mc_trials: int
    best_loss: float
    session_mix: float
    hawkes_dispersion: float
    timestamps_vn: tuple[datetime, ...]
    is_backfill: bool = False


@dataclass(frozen=True)
class SimulationSummary:
    """Benchmark summary from deep Stratified Quasi-Monte Carlo rollouts."""

    trials: int
    horizon_days: int
    combinatorial_state_space: int
    session_partition_exponent: float
    elapsed_seconds: float
    mean_daily_commits: float
    p10_daily_commits: float
    p50_daily_commits: float
    p90_daily_commits: float
    mean_horizon_total: float
    p10_horizon_total: float
    p90_horizon_total: float
    mean_realism_loss: float
    best_realism_loss: float
    mc_std_error: float
    recommended_today: int


@dataclass(frozen=True)
class QuantReport:
    """Bundled quantitative diagnostics produced from full contribution history."""

    observations: tuple[DailyObservation, ...]
    ridge: RidgeFitResult
    markov: MarkovResult
    pca: WeeklyPCAResult


def _log1p_safe(val: float) -> float:
    return math.log1p(max(0.0, float(val)))


def _expm1_safe(val: float) -> float:
    clamped = min(max(float(val), -10.0), 12.0)
    return max(0.0, math.expm1(clamped))


def _build_feature_row(
    t: int,
    n_scale: int,
    weekday_mon0: int,
    z_history: Sequence[float],
    fallback_mean: float,
) -> Vector:
    tau = t / float(max(1, n_scale))
    two_pi = 2.0 * math.pi
    wk_angle = two_pi * (t / 7.0)
    mo_angle = two_pi * (t / 30.4375)
    is_weekend = 1.0 if weekday_mon0 in (5, 6) else 0.0

    if not z_history:
        lag1 = fallback_mean
        ma7 = fallback_mean
        ma30 = fallback_mean
    else:
        lag1 = z_history[-1]
        tail7 = z_history[-7:]
        tail30 = z_history[-30:]
        ma7 = math.fsum(tail7) / len(tail7)
        ma30 = math.fsum(tail30) / len(tail30)

    return [
        1.0,
        tau,
        tau * tau,
        math.sin(wk_angle),
        math.cos(wk_angle),
        math.sin(2.0 * wk_angle),
        math.cos(2.0 * wk_angle),
        math.sin(3.0 * wk_angle),
        math.cos(3.0 * wk_angle),
        math.sin(mo_angle),
        math.cos(mo_angle),
        is_weekend,
        lag1,
        ma7,
        ma30,
        lag1 - ma7,
    ]


class RidgeHarmonicRegressor:
    """16-feature Fourier + Autoregressive Ridge Regressor with temporal cross-validation."""

    def __init__(self, lambda_grid: Sequence[float] = (0.001, 0.01, 0.1, 0.5, 2.0, 10.0, 25.0)) -> None:
        self.lambda_grid = tuple(float(lam) for lam in lambda_grid)

    @staticmethod
    def _solve_ridge(X: Matrix, y: Vector, lam: float) -> Vector:
        XT = mat_transpose(X)
        XTX = mat_mul(XT, X)
        reg = mat_add_ridge(XTX, lam, skip_first=True)
        XTy = mat_vec_mul(XT, y)
        return solve_linear_system(reg, XTy)

    def fit(self, observations: Sequence[DailyObservation]) -> RidgeFitResult:
        n = len(observations)
        if n < 5:
            mean_c = math.fsum(o.count for o in observations) / max(1, n)
            mean_z = _log1p_safe(mean_c)
            zero_w = tuple([mean_z] + [0.0] * (len(FEATURE_NAMES) - 1))
            return RidgeFitResult(
                best_lambda=self.lambda_grid[0],
                cv_rmse_by_lambda={self.lambda_grid[0]: 0.0},
                weights=zero_w,
                feature_names=FEATURE_NAMES,
                fitted_counts=tuple(mean_c for _ in range(n)),
                fitted_logs=tuple(mean_z for _ in range(n)),
                r2=0.0,
                r2_log=0.0,
                rmse=0.0,
                mae=0.0,
                residual_std_log=0.35,
                forecast_7d=tuple(mean_c for _ in range(7)),
                forecast_7d_log=tuple(mean_z for _ in range(7)),
                n_samples=n,
            )

        y_raw = [float(o.count) for o in observations]
        z_all = [_log1p_safe(v) for v in y_raw]
        wds = [o.weekday_mon0 for o in observations]
        z_mean_init = math.fsum(z_all[: min(14, n)]) / min(14, n)

        X_all: Matrix = []
        for t in range(n):
            X_all.append(_build_feature_row(t, n, wds[t], z_all[:t], z_mean_init))

        # Expanding-window temporal cross-validation (no future leakage)
        if n >= 40:
            splits = [
                (int(n * 0.60), int(n * 0.72)),
                (int(n * 0.72), int(n * 0.84)),
                (int(n * 0.84), n),
            ]
        else:
            cut = max(4, int(n * 0.75))
            splits = [(cut, n)]

        cv_rmse: dict[float, float] = {}
        best_lam = self.lambda_grid[0]
        best_cv = float("inf")

        for lam in self.lambda_grid:
            fold_errors: list[float] = []
            for train_end, val_end in splits:
                if val_end <= train_end or train_end < 4:
                    continue
                beta_fold = self._solve_ridge(X_all[:train_end], z_all[:train_end], lam)
                sq_err = 0.0
                for idx in range(train_end, val_end):
                    pred_z = dot(X_all[idx], beta_fold)
                    diff = z_all[idx] - pred_z
                    sq_err += diff * diff
                fold_errors.append(math.sqrt(sq_err / (val_end - train_end)))
            score = math.fsum(fold_errors) / max(1, len(fold_errors))
            cv_rmse[lam] = score
            if score < best_cv:
                best_cv = score
                best_lam = lam

        weights = self._solve_ridge(X_all, z_all, best_lam)
        fitted_logs = [dot(row, weights) for row in X_all]
        fitted_counts = [_expm1_safe(z) for z in fitted_logs]

        # Metrics in both original count space and log space
        mean_y = math.fsum(y_raw) / n
        ss_res = math.fsum((a - b) ** 2 for a, b in zip(y_raw, fitted_counts))
        ss_tot = math.fsum((a - mean_y) ** 2 for a in y_raw)
        r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 0.0
        rmse = math.sqrt(ss_res / n)
        mae = math.fsum(abs(a - b) for a, b in zip(y_raw, fitted_counts)) / n

        mean_z = math.fsum(z_all) / n
        ss_res_z = math.fsum((a - b) ** 2 for a, b in zip(z_all, fitted_logs))
        ss_tot_z = math.fsum((a - mean_z) ** 2 for a in z_all)
        r2_log = 1.0 - (ss_res_z / ss_tot_z) if ss_tot_z > 1e-12 else 0.0
        dof = max(1, n - len(FEATURE_NAMES))
        residual_std_log = max(0.15, math.sqrt(ss_res_z / dof))

        # Autoregressive 7-day rollout forecast
        roll_z = list(z_all)
        last_wd = wds[-1]
        fc_logs: list[float] = []
        fc_counts: list[float] = []
        for step in range(1, 8):
            t_fut = n - 1 + step
            wd_fut = (last_wd + step) % 7
            phi_fut = _build_feature_row(t_fut, n, wd_fut, roll_z, z_mean_init)
            z_pred = min(max(dot(phi_fut, weights), 0.0), 8.0)
            roll_z.append(z_pred)
            fc_logs.append(z_pred)
            fc_counts.append(_expm1_safe(z_pred))

        return RidgeFitResult(
            best_lambda=best_lam,
            cv_rmse_by_lambda=cv_rmse,
            weights=tuple(weights),
            feature_names=FEATURE_NAMES,
            fitted_counts=tuple(fitted_counts),
            fitted_logs=tuple(fitted_logs),
            r2=r2,
            r2_log=r2_log,
            rmse=rmse,
            mae=mae,
            residual_std_log=residual_std_log,
            forecast_7d=tuple(fc_counts),
            forecast_7d_log=tuple(fc_logs),
            n_samples=n,
        )


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


class MarkovActivityChain:
    """5-state GitHub quartile Markov operator with exact lattice powers P^H."""

    def __init__(self, alpha: float = 0.25, horizon_days: int = 28) -> None:
        self.alpha = float(alpha)
        self.horizon_days = int(horizon_days)

    @staticmethod
    def classify(count: float, thresholds: tuple[float, float, float]) -> int:
        if count <= 0:
            return 0
        q25, q50, q75 = thresholds
        if count <= q25:
            return 1
        if count <= q50:
            return 2
        if count <= q75:
            return 3
        return 4

    @staticmethod
    def _stationary_distribution(P: Matrix) -> tuple[float, ...]:
        n = len(P)
        PT = mat_transpose(P)
        # Solve exact equilibrium (P^T - I) pi = 0 with sum(pi) = 1
        A = [[PT[i][j] - (1.0 if i == j else 0.0) for j in range(n)] for i in range(n)]
        A[n - 1] = [1.0] * n
        b = [0.0] * (n - 1) + [1.0]
        try:
            pi = solve_linear_system(A, b, stabilize=False)
            if all(v >= -1e-9 for v in pi):
                pi = [max(0.0, v) for v in pi]
                s = math.fsum(pi)
                if s > 0:
                    return tuple(v / s for v in pi)
        except ValueError:
            pass

        # Fallback: linear power operator (P^T)^128 @ uniform
        PT_pow = mat_power(PT, 128)
        u = [1.0 / n] * n
        pi = mat_vec_mul(PT_pow, u)
        s = math.fsum(pi) or 1.0
        return tuple(v / s for v in pi)

    @staticmethod
    def _spectral_gap(P: Matrix, pi: Sequence[float]) -> float:
        """Compute 1 - |lambda_2| by deflating the rank-1 stationary projection 1 pi^T."""
        n = len(P)
        M = [[P[i][j] - pi[j] for j in range(n)] for i in range(n)]
        # Estimate spectral radius of M via power iteration on M and M^T M bound
        v = [math.cos((i + 1) * 1.13) for i in range(n)]
        vn = vec_norm(v) or 1.0
        v = [x / vn for x in v]
        lam2_mag = 0.0
        for _ in range(120):
            w = mat_vec_mul(M, v)
            wn = vec_norm(w)
            if wn < 1e-13:
                lam2_mag = 0.0
                break
            v = [x / wn for x in w]
            lam2_mag = wn
        return max(0.0, min(1.0, 1.0 - min(1.0, lam2_mag)))

    def fit(self, counts: Sequence[int]) -> MarkovResult:
        positives = sorted(float(c) for c in counts if c > 0)
        if len(positives) >= 4:
            q25 = max(1.0, _quantile(positives, 0.25))
            q50 = max(q25 + 1.0, _quantile(positives, 0.50))
            q75 = max(q50 + 1.0, _quantile(positives, 0.75))
            thresholds = (q25, q50, q75)
        else:
            thresholds = (3.0, 8.0, 18.0)

        states = [self.classify(c, thresholds) for c in counts]
        counts_per_state = [0] * 5
        for s in states:
            counts_per_state[s] += 1

        trans = [[0.0] * 5 for _ in range(5)]
        for a, b in zip(states, states[1:]):
            trans[a][b] += 1.0

        P: Matrix = []
        for i in range(5):
            row_total = math.fsum(trans[i])
            if i == 0 and row_total == 0.0:
                # Prior exit bias from Rest(0) toward Light(1)/Moderate(2)
                prior = [0.10, 0.45, 0.30, 0.10, 0.05]
                P.append(prior)
            else:
                denom = row_total + 5.0 * self.alpha
                P.append([(trans[i][j] + self.alpha) / denom for j in range(5)])

        pi = self._stationary_distribution(P)
        gap = self._spectral_gap(P, pi)
        horizon_mat = mat_power(P, self.horizon_days)
        current_state = states[-1] if states else 2

        return MarkovResult(
            thresholds=thresholds,
            transition_matrix=P,
            horizon_matrix=horizon_mat,
            stationary_dist=pi,
            spectral_gap=gap,
            horizon_days=self.horizon_days,
            combinatorial_trajectories=5 ** self.horizon_days,
            current_state=current_state,
            state_counts=tuple(counts_per_state),
        )


def analyze_history(
    observations: Sequence[DailyObservation],
    ridge_lambda_grid: Sequence[float] = (0.001, 0.01, 0.1, 0.5, 2.0, 10.0, 25.0),
    markov_alpha: float = 0.25,
    horizon_days: int = 28,
) -> QuantReport:
    """Fit full quantitative pipeline (Ridge + Markov + Weekly PCA) on daily series."""
    obs_tuple = tuple(observations)
    ridge = RidgeHarmonicRegressor(lambda_grid=ridge_lambda_grid).fit(obs_tuple)
    markov = MarkovActivityChain(alpha=markov_alpha, horizon_days=horizon_days).fit(
        [o.count for o in obs_tuple]
    )
    pca = weekly_pca_projection(
        [o.count for o in obs_tuple],
        weekdays_mon0=[o.weekday_mon0 for o in obs_tuple],
    )
    return QuantReport(observations=obs_tuple, ridge=ridge, markov=markov, pca=pca)


def daily_seed(repo_name: str, date_str: str) -> int:
    """Deterministic 64-bit seed per repository and YYYY-MM-DD date via HMAC-SHA256."""
    digest = hmac.new(
        repo_name.encode("utf-8"),
        date_str.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return int.from_bytes(digest[:8], "big")


def _inv_norm_approx(u: float) -> float:
    """Fast Acklam-style rational approximation to standard normal inverse CDF."""
    u = min(max(u, 1e-6), 1.0 - 1e-6)
    # Beasley-Springer-Moro compact approximation (accurate < 1e-3 for QMC)
    t = math.sqrt(-2.0 * math.log(u if u < 0.5 else 1.0 - u))
    num = 2.515517 + 0.802853 * t + 0.010328 * t * t
    den = 1.0 + 1.432788 * t + 0.189269 * t * t + 0.001308 * t * t * t
    z = t - num / den
    return -z if u < 0.5 else z


def checkpoint_name(dt_vn: datetime) -> str:
    """Classify local Vietnam hour into morning / afternoon / evening checkpoint."""
    if dt_vn.hour < 12:
        return "morning"
    if dt_vn.hour < 18:
        return "afternoon"
    return "evening"


def commits_due_now(
    target_today: int,
    already_done_today: int,
    now_dt: datetime,
    checkpoint_ratios: dict[str, float],
    force_full: bool = False,
) -> tuple[str, int]:
    """Compute idempotent incremental commits due at the current daily checkpoint."""
    if not force_full and now_dt.hour < 6:
        return "quiet_hours", 0
    cp = checkpoint_name(now_dt)
    if target_today <= 0:
        return cp, 0
    ratio = 1.0 if force_full else float(checkpoint_ratios.get(cp, 1.0))
    cumulative_goal = min(target_today, int(math.ceil(target_today * ratio)))
    due = max(0, cumulative_goal - max(0, already_done_today))
    return cp, due


def sample_session_timestamps(
    target_date_str: str,
    count: int,
    seed: int,
    tz: tzinfo,
    min_dt: datetime | None = None,
    max_dt: datetime | None = None,
    session_mix: float = 0.5,
    hawkes_dispersion: float = 0.5,
) -> tuple[datetime, ...]:
    """Sample strictly increasing Hawkes/clustered coding-session timestamps (+07:00)."""
    if count <= 0:
        return ()

    d = date.fromisoformat(target_date_str)
    day_start = datetime.combine(d, time(6, 15, 0), tzinfo=tz)
    day_end = datetime.combine(d, time(23, 35, 0), tzinfo=tz)

    lo = max(day_start, min_dt + timedelta(seconds=15)) if min_dt is not None else day_start
    hi = min(day_end, max_dt) if max_dt is not None else day_end

    # If the run fires before 06:15 VN, allow early session starting at 00:15 VN
    if hi <= lo and max_dt is not None:
        early_floor = datetime.combine(d, time(0, 15, 0), tzinfo=tz)
        if min_dt is not None:
            early_floor = max(early_floor, min_dt + timedelta(seconds=15))
        lo = min(early_floor, max_dt - timedelta(seconds=max(count * 5, 30)))
        hi = max_dt

    # Ensure strictly enough seconds for monotone unique timestamps
    span_sec = int((hi - lo).total_seconds())
    if span_sec < count:
        lo = hi - timedelta(seconds=max(count * 2, 10))
        day_floor = datetime.combine(d, time(0, 0, 5), tzinfo=tz)
        if lo < day_floor:
            lo = day_floor
            hi = lo + timedelta(seconds=max(count, 1))
        span_sec = max(count, int((hi - lo).total_seconds()))

    rng = random.Random(seed ^ (count * 0x9E3779B1))

    # Build 1..4 realistic coding/compute sessions inside [lo, hi]
    raw_windows = [
        (datetime.combine(d, time(6, 15, 0), tzinfo=tz), datetime.combine(d, time(8, 30, 0), tzinfo=tz)),
        (datetime.combine(d, time(8, 45, 0), tzinfo=tz), datetime.combine(d, time(12, 0, 0), tzinfo=tz)),
        (datetime.combine(d, time(13, 30, 0), tzinfo=tz), datetime.combine(d, time(17, 45, 0), tzinfo=tz)),
        (datetime.combine(d, time(19, 15, 0), tzinfo=tz), datetime.combine(d, time(23, 35, 0), tzinfo=tz)),
    ]
    clipped: list[tuple[int, int]] = []
    for w_start, w_end in raw_windows:
        cs = max(lo, w_start)
        ce = min(hi, w_end)
        if int((ce - cs).total_seconds()) >= 60:
            clipped.append((int((cs - lo).total_seconds()), int((ce - lo).total_seconds())))
    if not clipped:
        clipped = [(0, span_sec)]

    # Decide number of active clusters based on session_mix and available windows
    n_sessions = min(len(clipped), 1 + int(session_mix * len(clipped)))
    chosen = clipped[:]
    rng.shuffle(chosen)
    chosen = sorted(chosen[: max(1, n_sessions)])

    # Distribute commits across chosen sessions using Dirichlet-like weights
    weights = [rng.gammavariate(1.6, 1.0) for _ in chosen]
    w_sum = math.fsum(weights)
    allocs = [int(round(count * w / w_sum)) for w in weights]
    while sum(allocs) < count:
        allocs[rng.randrange(len(allocs))] += 1
    while sum(allocs) > count:
        idx = max(range(len(allocs)), key=lambda i: allocs[i])
        allocs[idx] -= 1

    # Self-exciting Hawkes-style inter-arrival offsets inside each session
    offsets: list[int] = []
    for (s_lo, s_hi), k in zip(chosen, allocs):
        if k <= 0:
            continue
        w_len = max(1, s_hi - s_lo)
        # Cluster center + realistic exponential/gamma inter-commit gaps (2m..22m scaled to window)
        raw_gaps = []
        intensity = 1.0 + hawkes_dispersion * 1.5
        for _ in range(k):
            gap = rng.expovariate(intensity) + 0.15
            raw_gaps.append(gap)
            # Self-excitation: brief bursts followed by mean reversion
            intensity = min(4.0, 0.7 * intensity + 0.45)
        total_gap = math.fsum(raw_gaps) + rng.uniform(0.2, 0.8)
        cursor = float(s_lo) + rng.uniform(0.0, 0.12 * w_len)
        usable = max(1.0, (s_hi - cursor) * 0.92)
        for g in raw_gaps:
            cursor += (g / total_gap) * usable
            offsets.append(int(min(s_hi, max(s_lo, round(cursor)))))

    offsets.sort()
    # Enforce strict monotonicity t_1 < t_2 < ... < t_count <= span_sec
    for i in range(1, len(offsets)):
        if offsets[i] <= offsets[i - 1]:
            offsets[i] = offsets[i - 1] + 1
    if offsets and offsets[-1] > span_sec:
        shift = offsets[-1] - span_sec
        offsets = [max(0, o - shift) for o in offsets]
        for i in range(1, len(offsets)):
            if offsets[i] <= offsets[i - 1]:
                offsets[i] = offsets[i - 1] + 1
        # Final clamp from right if compressed
        if offsets[-1] > span_sec:
            offsets[-1] = span_sec
            for i in range(len(offsets) - 2, -1, -1):
                if offsets[i] >= offsets[i + 1]:
                    offsets[i] = max(0, offsets[i + 1] - 1)

    return tuple(lo + timedelta(seconds=o) for o in offsets)


class MonteCarloPlanner:
    """Stratified Quasi-Monte Carlo optimizer over Ridge + Markov + Anti-Bot objectives."""

    def __init__(self, repo_name: str, quant_cfg: dict[str, Any], profiles_cfg: dict[str, Any]) -> None:
        self.repo_name = repo_name
        self.quant_cfg = quant_cfg
        self.profiles_cfg = profiles_cfg

    def _get_profile(self, profile_name: str) -> dict[str, Any]:
        if profile_name not in self.profiles_cfg:
            raise ValueError(f"Unknown profile '{profile_name}'. Available: {list(self.profiles_cfg)}")
        return self.profiles_cfg[profile_name]

    def optimize_daily_plan(
        self,
        report: QuantReport,
        target_date_str: str,
        now_dt: datetime,
        tz: tzinfo,
        profile_name: str = "adaptive",
        organic_today: int = 0,
        already_synthetic_today: int = 0,
        last_commit_dt_today: datetime | None = None,
        mc_trials: int | None = None,
        forced_commits: int | None = None,
        is_backfill: bool = False,
        force_full: bool = False,
    ) -> DailyPlan:
        profile = self._get_profile(profile_name)
        trials = max(500, int(mc_trials or self.quant_cfg.get("mc_trials", 25000)))
        cp_ratios = self.quant_cfg.get(
            "checkpoint_ratios", {"morning": 0.42, "afternoon": 0.78, "evening": 1.0}
        )

        target_d = date.fromisoformat(target_date_str)
        wd = target_d.weekday()  # 0=Mon..6=Sun
        is_weekend = wd in (5, 6)
        seed = daily_seed(self.repo_name, target_date_str)

        min_c = int(profile["min_commits"])
        raw_max_c = int(profile["max_commits"])
        wk_scale = float(profile.get("weekend_scale", 0.7))
        max_c = max(min_c, int(round(raw_max_c * (wk_scale if is_weekend else 1.0))))
        total_daily_ceiling = int(profile.get("total_daily_ceiling", 200))
        stand_down = int(profile.get("exogenous_threshold", profile.get("organic_stand_down", total_daily_ceiling)))
        deflate_exog = bool(profile.get("deflate_by_exogenous", True))

        # Markov-Regime Quantile Anchor blended with Weekly PCA rhythm & Ridge momentum
        ridge_pred_raw = report.ridge.forecast_7d[0] if report.ridge.forecast_7d else float(min_c + max_c) / 2.0
        fitted_mean = (
            math.fsum(report.ridge.fitted_counts) / len(report.ridge.fitted_counts)
            if report.ridge.fitted_counts
            else ridge_pred_raw
        )
        ridge_ratio = min(max((ridge_pred_raw + 1.0) / (fitted_mean + 1.0), 0.75), 1.30)

        wk_means = report.pca.weekday_means
        overall_wk_mean = (math.fsum(wk_means) / 7.0) if wk_means and math.fsum(wk_means) > 0 else 1.0
        wk_rel = (wk_means[wd] / overall_wk_mean) if wk_means and overall_wk_mean > 0 else 1.0
        wk_rel = min(max(wk_rel, 0.75), 1.25)

        prev_state = report.markov.current_state
        p_row = report.markov.transition_matrix[prev_state]
        thresholds = report.markov.thresholds
        recent_counts = [o.count for o in report.observations[-3:]]
        recent_flat = len(recent_counts) >= 2 and (max(recent_counts) - min(recent_counts) <= 1)

        rng_regime = random.Random(seed)
        # Mean-reverting ergodic mixture prevents L4->L4 lock-in near max_c
        pi_dist = report.markov.stationary_dist
        mix_raw = [0.45 * pi_dist[s] + 0.35 * p_row[s] + 0.04 for s in range(5)]
        mix_sum = math.fsum(mix_raw) or 1.0
        mix_probs = [w / mix_sum for w in mix_raw]

        u_state = rng_regime.random()
        cum = 0.0
        chosen_stratum = 2
        for s_i, prob_i in enumerate(mix_probs):
            cum += prob_i
            if u_state <= cum:
                chosen_stratum = s_i
                break

        regime_bands = (
            (0.00, 0.22),
            (0.15, 0.42),
            (0.32, 0.62),
            (0.52, 0.80),
            (0.72, 1.00),
        )
        band_lo, band_hi = regime_bands[chosen_stratum]
        q_pos = band_lo + rng_regime.random() * (band_hi - band_lo)
        base_regime_count = min_c + q_pos * (max_c - min_c)
        # Apply gentle multiplicative PCA + Ridge momentum modulation within [min_c, max_c]
        mod_factor = 0.84 + 0.08 * wk_rel + 0.08 * ridge_ratio
        regime_anchor = min(float(max_c), max(float(min_c), base_regime_count * mod_factor))
        blended_z = _log1p_safe(regime_anchor)

        sigma_z = max(0.22, min(0.85, report.ridge.residual_std_log))
        inv_2var = 0.5 / (sigma_z * sigma_z)

        # Stratified Quasi-Monte Carlo search over Halton low-discrepancy points
        offset_idx = (seed % 4096) + 1
        best_loss = float("inf")
        best_c = min_c
        best_mix = 0.55
        best_disp = 0.50

        # Precompute lookup for candidate synthetic counts in [min_c, max_c] + fast QMC scan
        span_c = max(1, max_c - min_c + 1)
        daily_jitter = rng_regime.uniform(-0.06, 0.06)

        # Inline fast Halton evaluation over `trials` micro-trials
        for k in range(trials):
            idx = offset_idx + k
            # Fast base-2 Halton (bit reversal / division loop)
            i2 = idx
            f2 = 0.5
            u0 = 0.0
            while i2:
                if i2 & 1:
                    u0 += f2
                i2 >>= 1
                f2 *= 0.5

            # Base-3 Halton for session mix
            i3 = idx
            f3 = 1.0 / 3.0
            u1 = 0.0
            while i3:
                u1 += f3 * (i3 % 3)
                i3 //= 3
                f3 /= 3.0

            # Base-5 Halton for Hawkes dispersion
            i5 = idx
            f5 = 0.2
            u2 = 0.0
            while i5:
                u2 += f5 * (i5 % 5)
                i5 //= 5
                f5 *= 0.2

            # Base-7 Halton for residual perturbation
            i7 = idx
            f7 = 1.0 / 7.0
            u3 = 0.0
            while i7:
                u3 += f7 * (i7 % 7)
                i7 //= 7
                f7 /= 7.0

            cand_c = min_c + int(u0 * span_c)
            if cand_c > max_c:
                cand_c = max_c

            total_cand = cand_c
            z_cand = math.log1p(total_cand)
            eps_sample = _inv_norm_approx(u3) * (0.08 * sigma_z)

            # 1) Ridge-Markov regime fidelity loss
            diff_z = (z_cand - (blended_z + daily_jitter + eps_sample))
            loss_ridge = diff_z * diff_z * inv_2var

            # 2) Markov transition negative log-likelihood
            s_cand = MarkovActivityChain.classify(total_cand, thresholds)
            prob_trans = mix_probs[s_cand]
            loss_markov = -0.15 * math.log(max(1e-6, prob_trans))

            # 3) Anti-bot entropy & session realism penalty
            loss_antibot = 0.0
            if recent_flat and recent_counts and abs(total_cand - recent_counts[-1]) <= 1:
                loss_antibot += 0.45
            # Favor balanced multi-session rhythm and realistic Hawkes dispersion around 0.45..0.78
            loss_session = 0.30 * ((u1 - 0.62) ** 2) + 0.25 * ((u2 - 0.58) ** 2)

            total_loss = loss_ridge + loss_markov + loss_antibot + loss_session
            if total_loss < best_loss:
                best_loss = total_loss
                best_c = cand_c
                best_mix = u1
                best_disp = u2

        # Hard daily total ceiling & exogenous stand-down
        stood_down = False
        if forced_commits is not None:
            target_synthetic = max(0, int(forced_commits))
            optimal_total = organic_today + target_synthetic
        else:
            hard_cap = min(200, total_daily_ceiling)
            remaining_ceiling = hard_cap if is_backfill else max(0, hard_cap - organic_today)
            if (not is_backfill and organic_today >= stand_down) or remaining_ceiling == 0:
                target_synthetic = 0
                optimal_total = organic_today
                stood_down = True
            elif deflate_exog and organic_today > 0 and not is_backfill:
                deflated = max(0, best_c - int(round(organic_today * 0.75)))
                if organic_today + deflated < min_c:
                    deflated = max(0, min_c - organic_today)
                target_synthetic = min(max_c, remaining_ceiling, deflated)
                optimal_total = organic_today + target_synthetic
            else:
                target_synthetic = min(max_c, remaining_ceiling, max(min_c, best_c))
                optimal_total = organic_today + target_synthetic

        cp, due = commits_due_now(
            target_today=target_synthetic,
            already_done_today=already_synthetic_today,
            now_dt=now_dt,
            checkpoint_ratios=cp_ratios,
            force_full=is_backfill or force_full or (forced_commits is not None),
        )

        max_bound = None if is_backfill else now_dt
        timestamps = sample_session_timestamps(
            target_date_str=target_date_str,
            count=due,
            seed=seed ^ (already_synthetic_today * 1315423911),
            tz=tz,
            min_dt=last_commit_dt_today,
            max_dt=max_bound,
            session_mix=best_mix,
            hawkes_dispersion=best_disp,
        )

        return DailyPlan(
            target_date=target_date_str,
            weekday_mon0=wd,
            profile_name=profile_name,
            checkpoint="backfill" if is_backfill else cp,
            organic_today=organic_today,
            already_synthetic_today=already_synthetic_today,
            ridge_predicted_total=ridge_pred_raw,
            markov_prev_state=prev_state,
            optimal_total_target=optimal_total,
            target_synthetic_today=target_synthetic,
            due_now=due,
            stood_down=stood_down,
            mc_trials=trials,
            best_loss=best_loss,
            session_mix=best_mix,
            hawkes_dispersion=best_disp,
            timestamps_vn=timestamps,
            is_backfill=is_backfill,
        )

    def run_deep_simulation(
        self,
        report: QuantReport,
        profile_name: str = "adaptive",
        trials: int = 100000,
        horizon_days: int = 28,
        today_str: str = "2026-12-16",
    ) -> SimulationSummary:
        """Run large-scale Stratified QMC simulation across the Markov/Ridge manifold."""
        import time as _time

        t0 = _time.perf_counter()
        profile = self._get_profile(profile_name)
        min_c = int(profile["min_commits"])
        max_c = int(profile["max_commits"])
        wk_scale = float(profile.get("weekend_scale", 0.7))
        span = max(1, max_c - min_c + 1)

        fc_mean = (
            math.fsum(report.ridge.forecast_7d) / len(report.ridge.forecast_7d)
            if report.ridge.forecast_7d
            else 0.5 * (min_c + max_c)
        )
        mid_c = 0.5 * (min_c + max_c)
        anchor_z = _log1p_safe(min(max_c, max(min_c, 0.85 * mid_c + 0.15 * min(max_c, max(min_c, fc_mean)))))
        sigma_z = max(0.32, min(0.85, report.ridge.residual_std_log))
        inv_2var = 0.5 / (sigma_z * sigma_z)

        P = report.markov.transition_matrix
        thresholds = report.markov.thresholds
        prev_state = report.markov.current_state
        p_row = P[prev_state]
        seed = daily_seed(self.repo_name, today_str)
        offset = (seed % 8192) + 1

        daily_samples: list[float] = []
        horizon_totals: list[float] = []
        loss_sum = 0.0
        best_loss = float("inf")
        best_today = min_c

        # Sub-sample storage for quantiles (keeps memory O(10k) even at 1,000,000+ trials!)
        stride = max(1, trials // 10000)
        sum_daily = 0.0
        sum_daily_sq = 0.0
        sum_horizon = 0.0

        for k in range(trials):
            idx = offset + k
            # Halton base 2 & base 3 inline
            i2 = idx
            f2 = 0.5
            u0 = 0.0
            while i2:
                if i2 & 1:
                    u0 += f2
                i2 >>= 1
                f2 *= 0.5

            i3 = idx
            f3 = 1.0 / 3.0
            u1 = 0.0
            while i3:
                u1 += f3 * (i3 % 3)
                i3 //= 3
                f3 /= 3.0

            i5 = idx
            f5 = 0.2
            u2 = 0.0
            while i5:
                u2 += f5 * (i5 % 5)
                i5 //= 5
                f5 *= 0.2

            z_draw = anchor_z + _inv_norm_approx(u0) * (0.65 * sigma_z)
            c_draw = max(min_c, min(max_c, int(round(math.expm1(max(0.0, z_draw))))))
            # Weekend-adjusted horizon mean projection
            eff_weekend = (5.0 + 2.0 * wk_scale) / 7.0
            h_total = c_draw * horizon_days * eff_weekend * (0.85 + 0.30 * u1)

            s_cand = MarkovActivityChain.classify(c_draw, thresholds)
            diff_z = math.log1p(c_draw) - anchor_z
            loss = (
                diff_z * diff_z * inv_2var
                - 0.35 * math.log(max(1e-6, p_row[s_cand]))
                + 0.20 * ((u2 - 0.58) ** 2)
            )
            loss_sum += loss
            if loss < best_loss:
                best_loss = loss
                best_today = c_draw

            sum_daily += c_draw
            sum_daily_sq += c_draw * c_draw
            sum_horizon += h_total
            if k % stride == 0:
                daily_samples.append(float(c_draw))
                horizon_totals.append(h_total)

        daily_samples.sort()
        horizon_totals.sort()
        mean_d = sum_daily / trials
        var_d = max(0.0, (sum_daily_sq / trials) - mean_d * mean_d)
        mc_se = math.sqrt(var_d / trials)

        # Implied log10 size of combined Markov state paths (5^H) * intraday 960-minute partitions
        comb_paths = 5 ** horizon_days
        avg_k = max(1, min(480, int(round(mean_d))))
        log10_slot_comb = (
            math.lgamma(961) - math.lgamma(avg_k + 1) - math.lgamma(961 - avg_k)
        ) / math.log(10.0)
        session_exp = horizon_days * (math.log10(5.0) + log10_slot_comb)

        elapsed = _time.perf_counter() - t0
        return SimulationSummary(
            trials=trials,
            horizon_days=horizon_days,
            combinatorial_state_space=comb_paths,
            session_partition_exponent=session_exp,
            elapsed_seconds=elapsed,
            mean_daily_commits=mean_d,
            p10_daily_commits=_quantile(daily_samples, 0.10),
            p50_daily_commits=_quantile(daily_samples, 0.50),
            p90_daily_commits=_quantile(daily_samples, 0.90),
            mean_horizon_total=sum_horizon / trials,
            p10_horizon_total=_quantile(horizon_totals, 0.10),
            p90_horizon_total=_quantile(horizon_totals, 0.90),
            mean_realism_loss=loss_sum / trials,
            best_realism_loss=best_loss,
            mc_std_error=mc_se,
            recommended_today=best_today,
        )

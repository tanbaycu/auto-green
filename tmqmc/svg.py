"""Pure-Python SVG renderer for the 4-panel Tikhonov-Markov-QMC spectral observatory."""

from __future__ import annotations

from datetime import datetime
import math
from typing import Sequence
from xml.sax.saxutils import escape

from .quant import QuantReport, SimulationSummary

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
STATE_SHORT = ("L0", "L1", "L2", "L3", "L4")


def _fmt_sci(n: int | float) -> str:
    if n >= 1e12:
        exp = int(math.floor(math.log10(float(n))))
        mant = float(n) / (10.0 ** exp)
        return f"{mant:.2f}e+{exp}"
    return f"{int(round(n)):,}"


def _esc(text: object) -> str:
    return escape(str(text), {'"': "&quot;", "'": "&apos;"})


def render_telemetry_svg(
    report: QuantReport,
    user: str,
    updated_vn: datetime,
    audit_14d: Sequence[tuple[str, int]],
    mc_trials: int = 25000,
    organic_today: int = 0,
    sim_summary: SimulationSummary | None = None,
) -> str:
    """Render valid XML SVG dashboard (960x560) with Ridge, Weekly PCA, Markov, and Audit panels."""
    obs = report.observations
    ridge = report.ridge
    markov = report.markov
    pca = report.pca

    # Compute current active streak in observations
    streak = 0
    for item in reversed(obs):
        if item.count > 0:
            streak += 1
        elif streak > 0:
            break

    trials_display = sim_summary.trials if sim_summary is not None else mc_trials
    lattice_str = f"5^{markov.horizon_days} = {_fmt_sci(markov.combinatorial_trajectories)}"
    updated_str = updated_vn.strftime("%Y-%m-%d %H:%M +07:00")

    parts: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 560" width="960" height="560" role="img" aria-label="Tikhonov-Markov-QMC Longitudinal Spectral Observatory">',
        "<defs>",
        '  <linearGradient id="bgGrad" x1="0" y1="0" x2="1" y2="1">',
        '    <stop offset="0%" stop-color="#0d1117"/>',
        '    <stop offset="100%" stop-color="#111827"/>',
        "  </linearGradient>",
        '  <linearGradient id="accentBar" x1="0" y1="0" x2="1" y2="0">',
        '    <stop offset="0%" stop-color="#2ea043"/>',
        '    <stop offset="50%" stop-color="#58a6ff"/>',
        '    <stop offset="100%" stop-color="#f0883e"/>',
        "  </linearGradient>",
        "  <style>",
        "    .title { font: 700 18px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; fill: #f0f6fc; }",
        "    .sub { font: 400 11px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; fill: #8b949e; }",
        "    .panel-title { font: 600 12px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; fill: #e6edf3; }",
        "    .kpi-lbl { font: 600 10px 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; fill: #8b949e; letter-spacing: 0.4px; }",
        "    .kpi-val { font: 700 14px 'Cascadia Code', Consolas, monospace; fill: #f0f6fc; }",
        "    .mono { font: 400 10px 'Cascadia Code', Consolas, monospace; fill: #8b949e; }",
        "    .mono-bright { font: 600 10px 'Cascadia Code', Consolas, monospace; fill: #e6edf3; }",
        "    .cell-txt { font: 600 9.5px 'Cascadia Code', Consolas, monospace; fill: #f0f6fc; }",
        "  </style>",
        "</defs>",
        # Canvas background
        '<rect x="0" y="0" width="960" height="560" rx="14" fill="url(#bgGrad)" stroke="#30363d" stroke-width="1"/>',
        '<rect x="0" y="0" width="960" height="3" rx="1.5" fill="url(#accentBar)"/>',
        # Header title & subtitle
        f'<text x="24" y="34" class="title">Tikhonov–Markov–QMC — Spectral &amp; Stochastic Longitudinal Observatory</text>',
        f'<text x="24" y="53" class="sub">Corpus: @{_esc(user)}  |  Frame: Asia/Ho_Chi_Minh (UTC+7)  |  Exogenous Events: {organic_today}  |  Calibrated: {_esc(updated_str)}</text>',
    ]

    # Top-right 4 KPI cards
    kpis = [
        ("RIDGE R² / λ*", f"{ridge.r2:.3f} (λ={ridge.best_lambda:g})", "#58a6ff"),
        ("MARKOV LATTICE", lattice_str, "#a371f7"),
        ("QMC TRIALS", f"{trials_display:,}", "#f0883e"),
        ("ACTIVE STREAK", f"{streak}d (gap={markov.spectral_gap:.2f})", "#39d353"),
    ]
    kpi_x = 24
    kpi_w = 220
    kpi_gap = 10
    for idx, (lbl, val, color) in enumerate(kpis):
        x = kpi_x + idx * (kpi_w + kpi_gap)
        parts.append(
            f'<rect x="{x}" y="66" width="{kpi_w}" height="44" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        )
        parts.append(f'<rect x="{x}" y="66" width="4" height="44" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{x + 12}" y="82" class="kpi-lbl">{_esc(lbl)}</text>')
        parts.append(f'<text x="{x + 12}" y="101" class="kpi-val">{_esc(val)}</text>')

    # ------------------------------------------------------------------
    # PANEL 1: 90-Day Empirical Activity vs Harmonic Ridge Fit + 7d Forecast
    # ------------------------------------------------------------------
    p1x, p1y, p1w, p1h = 24, 124, 540, 200
    parts.append(
        f'<rect x="{p1x}" y="{p1y}" width="{p1w}" height="{p1h}" rx="10" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
    )
    parts.append(
        f'<text x="{p1x + 14}" y="{p1y + 22}" class="panel-title">90-Day Empirical Series vs Harmonic Ridge Fit &amp; 7-Day Forecast</text>'
    )
    # Legend
    parts.append(f'<rect x="{p1x + 336}" y="{p1y + 13}" width="8" height="8" rx="1.5" fill="#26a641" opacity="0.75"/>')
    parts.append(f'<text x="{p1x + 348}" y="{p1y + 21}" class="mono">Actual</text>')
    parts.append(f'<line x1="{p1x + 394}" y1="{p1y + 17}" x2="{p1x + 408}" y2="{p1y + 17}" stroke="#58a6ff" stroke-width="2"/>')
    parts.append(f'<text x="{p1x + 412}" y="{p1y + 21}" class="mono">Ridge</text>')
    parts.append(f'<line x1="{p1x + 452}" y1="{p1y + 17}" x2="{p1x + 466}" y2="{p1y + 17}" stroke="#f0883e" stroke-width="2" stroke-dasharray="3,2"/>')
    parts.append(f'<text x="{p1x + 470}" y="{p1y + 21}" class="mono">+7d FC</text>')

    tail_n = min(90, len(obs))
    tail_obs = obs[-tail_n:]
    tail_fit = ridge.fitted_counts[-tail_n:]
    fc7 = ridge.forecast_7d[:7]

    gx, gy, gw, gh = p1x + 38, p1y + 38, p1w - 54, p1h - 62
    all_vals = [o.count for o in tail_obs] + list(tail_fit) + list(fc7)
    y_max = max(10.0, max(all_vals, default=10.0) * 1.12)

    # Horizontal gridlines
    for frac in (0.0, 0.5, 1.0):
        yy = gy + gh * (1.0 - frac)
        val_lbl = int(round(y_max * frac))
        parts.append(f'<line x1="{gx}" y1="{yy:.1f}" x2="{gx + gw}" y2="{yy:.1f}" stroke="#21262d" stroke-width="1"/>')
        parts.append(f'<text x="{gx - 6}" y="{yy + 3:.1f}" text-anchor="end" class="mono">{val_lbl}</text>')

    total_slots = max(1, tail_n + len(fc7))
    step_x = gw / float(total_slots)

    # Actual bars
    bar_w = max(1.5, step_x * 0.68)
    for i, item in enumerate(tail_obs):
        bx = gx + i * step_x
        bh = (item.count / y_max) * gh
        by = gy + gh - bh
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(0.8, bh):.1f}" rx="1" fill="#26a641" opacity="0.52"/>'
        )

    # Ridge fitted curve
    if tail_fit:
        fit_pts = " ".join(
            f"{gx + i * step_x + bar_w * 0.5:.1f},{gy + gh - (val / y_max) * gh:.1f}"
            for i, val in enumerate(tail_fit)
        )
        parts.append(f'<polyline fill="none" stroke="#58a6ff" stroke-width="2" points="{fit_pts}"/>')

    # Separator between Today and Forecast
    sep_x = gx + tail_n * step_x
    parts.append(
        f'<line x1="{sep_x:.1f}" y1="{gy}" x2="{sep_x:.1f}" y2="{gy + gh}" stroke="#8b949e" stroke-width="1" stroke-dasharray="2,3"/>'
    )

    # 7-day forecast curve
    if fc7:
        fc_pts_list = []
        if tail_fit:
            fc_pts_list.append(
                f"{gx + (tail_n - 1) * step_x + bar_w * 0.5:.1f},{gy + gh - (tail_fit[-1] / y_max) * gh:.1f}"
            )
        for j, val in enumerate(fc7):
            fx = gx + (tail_n + j) * step_x + bar_w * 0.5
            fy = gy + gh - (val / y_max) * gh
            fc_pts_list.append(f"{fx:.1f},{fy:.1f}")
        parts.append(
            f'<polyline fill="none" stroke="#f0883e" stroke-width="2" stroke-dasharray="4,3" points="{" ".join(fc_pts_list)}"/>'
        )

    if tail_obs:
        parts.append(f'<text x="{gx}" y="{p1y + p1h - 8}" class="mono">{_esc(tail_obs[0].day)}</text>')
        parts.append(f'<text x="{sep_x:.1f}" y="{p1y + p1h - 8}" text-anchor="middle" class="mono-bright">{_esc(tail_obs[-1].day)}</text>')
        parts.append(f'<text x="{gx + gw}" y="{p1y + p1h - 8}" text-anchor="end" class="mono">+7d</text>')

    # ------------------------------------------------------------------
    # PANEL 2: 7-Day Biological Rhythm (Mon-Sun) & PCA PC1 Loadings
    # ------------------------------------------------------------------
    p2x, p2y, p2w, p2h = 578, 124, 358, 200
    parts.append(
        f'<rect x="{p2x}" y="{p2y}" width="{p2w}" height="{p2h}" rx="10" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
    )
    ev_pct = (pca.explained_variance_ratio[0] + pca.explained_variance_ratio[1]) * 100.0
    parts.append(
        f'<text x="{p2x + 14}" y="{p2y + 22}" class="panel-title">Weekly Rhythm (Mon-Sun) &amp; PC1 Weights</text>'
    )
    parts.append(
        f'<text x="{p2x + p2w - 14}" y="{p2y + 22}" text-anchor="end" class="mono">PCA 2D: {ev_pct:.1f}% var</text>'
    )

    wk_means = pca.weekday_means
    wk_stds = pca.weekday_stds
    wk_max = max(1.0, max((m + s * 0.5 for m, s in zip(wk_means, wk_stds)), default=1.0) * 1.15)
    b2x, b2y, b2w, b2h = p2x + 22, p2y + 42, p2w - 44, p2h - 72
    col_step = b2w / 7.0

    for d_idx in range(7):
        mean_v = wk_means[d_idx]
        std_v = wk_stds[d_idx]
        pc1_w = pca.pc1_loadings[d_idx]
        cx = b2x + d_idx * col_step + col_step * 0.5
        bh = (mean_v / wk_max) * b2h
        by = b2y + b2h - bh
        color = "#2ea043" if d_idx < 5 else "#58a6ff"
        parts.append(
            f'<rect x="{cx - 13:.1f}" y="{by:.1f}" width="26" height="{max(2.0, bh):.1f}" rx="4" fill="{color}" opacity="0.80"/>'
        )
        # Error whisker (+0.5 std)
        err_top = max(b2y, b2y + b2h - ((mean_v + std_v * 0.5) / wk_max) * b2h)
        parts.append(f'<line x1="{cx:.1f}" y1="{err_top:.1f}" x2="{cx:.1f}" y2="{by:.1f}" stroke="#e6edf3" stroke-width="1.2" opacity="0.7"/>')
        parts.append(f'<text x="{cx:.1f}" y="{by - 4:.1f}" text-anchor="middle" class="mono">{mean_v:.0f}</text>')
        parts.append(f'<text x="{cx:.1f}" y="{b2y + b2h + 13:.1f}" text-anchor="middle" class="mono-bright">{DAY_NAMES[d_idx]}</text>')
        parts.append(f'<text x="{cx:.1f}" y="{b2y + b2h + 25:.1f}" text-anchor="middle" class="mono">{pc1_w:+.2f}</text>')

    # ------------------------------------------------------------------
    # PANEL 3: 5x5 Markov Transition Matrix P & Stationary Distribution pi
    # ------------------------------------------------------------------
    p3x, p3y, p3w, p3h = 24, 338, 456, 202
    parts.append(
        f'<rect x="{p3x}" y="{p3y}" width="{p3w}" height="{p3h}" rx="10" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
    )
    parts.append(
        f'<text x="{p3x + 14}" y="{p3y + 22}" class="panel-title">5×5 Markov Operator P (α-smoothed) &amp; Stationary π</text>'
    )

    mx, my, cell_w, cell_h = p3x + 42, p3y + 42, 46, 28
    for j, lbl in enumerate(STATE_SHORT):
        parts.append(f'<text x="{mx + j * cell_w + cell_w * 0.5:.1f}" y="{my - 6}" text-anchor="middle" class="mono">{lbl}</text>')
    for i, row in enumerate(markov.transition_matrix):
        parts.append(f'<text x="{mx - 8}" y="{my + i * cell_h + 18}" text-anchor="end" class="mono">{STATE_SHORT[i]}</text>')
        for j, prob in enumerate(row):
            op = 0.14 + 0.84 * min(1.0, max(0.0, prob))
            parts.append(
                f'<rect x="{mx + j * cell_w + 1}" y="{my + i * cell_h + 1}" width="{cell_w - 2}" height="{cell_h - 2}" rx="4" fill="#2ea043" opacity="{op:.2f}"/>'
            )
            parts.append(
                f'<text x="{mx + j * cell_w + cell_w * 0.5:.1f}" y="{my + i * cell_h + 18}" text-anchor="middle" class="cell-txt">{prob:.2f}</text>'
            )

    # Stationary distribution bars on right side of Panel 3
    sx = mx + 5 * cell_w + 22
    sw_max = 115
    parts.append(f'<text x="{sx}" y="{my - 6}" class="mono-bright">Stationary π</text>')
    for i, pi_v in enumerate(markov.stationary_dist):
        yy = my + i * cell_h + 7
        bw = max(2.0, pi_v * sw_max)
        parts.append(f'<rect x="{sx}" y="{yy}" width="{sw_max}" height="14" rx="3" fill="#21262d"/>')
        parts.append(f'<rect x="{sx}" y="{yy}" width="{bw:.1f}" height="14" rx="3" fill="#a371f7" opacity="0.88"/>')
        parts.append(f'<text x="{sx + sw_max + 6}" y="{yy + 11}" class="mono">{pi_v * 100:.1f}%</text>')

    parts.append(
        f'<text x="{p3x + 14}" y="{p3y + p3h - 8}" class="mono">Current state: {STATE_SHORT[markov.current_state]}  |  Spectral gap (1-|λ₂|): {markov.spectral_gap:.3f}  |  RMSE: {ridge.rmse:.2f}</text>'
    )

    # ------------------------------------------------------------------
    # PANEL 4: 2D Weekly PCA Linear Projection + 14-Day UTC+7 Audit Strip
    # ------------------------------------------------------------------
    p4x, p4y, p4w, p4h = 494, 338, 442, 202
    parts.append(
        f'<rect x="{p4x}" y="{p4y}" width="{p4w}" height="{p4h}" rx="10" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
    )
    parts.append(
        f'<text x="{p4x + 14}" y="{p4y + 22}" class="panel-title">2D Weekly PCA Projection (Z = X̃[v₁, v₂]) &amp; 14d UTC+7 Audit</text>'
    )

    # Scatter plot box
    scx, scy, scw, sch = p4x + 24, p4y + 34, p4w - 48, 102
    parts.append(f'<rect x="{scx}" y="{scy}" width="{scw}" height="{sch}" rx="6" fill="#0d1117" stroke="#21262d"/>')
    parts.append(f'<line x1="{scx}" y1="{scy + sch * 0.5:.1f}" x2="{scx + scw}" y2="{scy + sch * 0.5:.1f}" stroke="#21262d" stroke-dasharray="2,3"/>')
    parts.append(f'<line x1="{scx + scw * 0.5:.1f}" y1="{scy}" x2="{scx + scw * 0.5:.1f}" y2="{scy + sch}" stroke="#21262d" stroke-dasharray="2,3"/>')

    pts = pca.projected_weeks
    if pts:
        max_abs_x = max(1.0, max(abs(px) for px, _ in pts)) * 1.15
        max_abs_y = max(1.0, max(abs(py) for _, py in pts)) * 1.15
        n_pts = len(pts)
        for idx, (px, py) in enumerate(pts):
            x_pos = scx + scw * 0.5 + (px / max_abs_x) * (scw * 0.44)
            y_pos = scy + sch * 0.5 - (py / max_abs_y) * (sch * 0.42)
            age_ratio = (idx + 1) / float(n_pts)
            if idx == n_pts - 1:
                parts.append(f'<circle cx="{x_pos:.1f}" cy="{y_pos:.1f}" r="5" fill="#39d353" stroke="#f0f6fc" stroke-width="1.4"/>')
            else:
                op = 0.25 + 0.65 * age_ratio
                parts.append(f'<circle cx="{x_pos:.1f}" cy="{y_pos:.1f}" r="3" fill="#58a6ff" opacity="{op:.2f}"/>')

    parts.append(
        f'<text x="{scx + 6}" y="{scy + 12}" class="mono">λ₁={pca.eigenvalues[0]:.1f} ({pca.explained_variance_ratio[0]*100:.1f}%)  λ₂={pca.eigenvalues[1]:.1f} ({pca.explained_variance_ratio[1]*100:.1f}%)</text>'
    )

    # 14-day UTC+7 integrity audit strip
    ax, ay = p4x + 24, p4y + 150
    audit_items = list(audit_14d)[-14:]
    gaps_14 = sum(1 for _, c in audit_items if c <= 0)
    status_color = "#39d353" if gaps_14 == 0 else "#f0883e"
    status_txt = "14/14 CONTINUOUS" if gaps_14 == 0 else f"{gaps_14} DISCONTINUITY(IES)"
    parts.append(f'<text x="{ax}" y="{ay}" class="mono-bright">UTC+7 14d Continuity:</text>')
    parts.append(f'<text x="{p4x + p4w - 24}" y="{ay}" text-anchor="end" font-family="Cascadia Code, Consolas, monospace" font-size="10" font-weight="700" fill="{status_color}">{_esc(status_txt)}</text>')

    cell_gap = 4
    n_audit = max(1, len(audit_items))
    cell_sz = min(24.0, (p4w - 48 - (n_audit - 1) * cell_gap) / float(n_audit))
    for idx, (d_str, cnt) in enumerate(audit_items):
        cx = ax + idx * (cell_sz + cell_gap)
        if cnt <= 0:
            fill = "#da3633"
        elif cnt <= 4:
            fill = "#0e4429"
        elif cnt <= 12:
            fill = "#006d32"
        elif cnt <= 24:
            fill = "#26a641"
        else:
            fill = "#39d353"
        parts.append(f'<rect x="{cx:.1f}" y="{ay + 8}" width="{cell_sz:.1f}" height="18" rx="3" fill="{fill}"/>')
        parts.append(f'<text x="{cx + cell_sz * 0.5:.1f}" y="{ay + 37}" text-anchor="middle" class="mono">{_esc(d_str[-2:])}</text>')

    parts.append("</svg>")
    return "\n".join(parts) + "\n"

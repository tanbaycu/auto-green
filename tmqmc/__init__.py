"""tmqmc — Tikhonov–Markov–QMC Longitudinal Spectral & Stochastic Observatory."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
import json
from pathlib import Path
from typing import Any

__version__ = "2.0.0"

DEFAULT_TIMEZONE = "Asia/Ho_Chi_Minh"
VN_FIXED_TZ = timezone(timedelta(hours=7), name="Asia/Ho_Chi_Minh")


def get_vn_tz(tz_name: str = DEFAULT_TIMEZONE) -> tzinfo:
    """Return Asia/Ho_Chi_Minh tzinfo safely even on Windows without tzdata."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz_name)
    except Exception:
        if tz_name in ("Asia/Ho_Chi_Minh", "Asia/Saigon", "UTC+7", "+07:00"):
            return VN_FIXED_TZ
        return timezone.utc


def now_vn(tz_name: str = DEFAULT_TIMEZONE) -> datetime:
    """Return current timezone-aware datetime in Vietnam timezone."""
    return datetime.now(get_vn_tz(tz_name))


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load configuration JSON with sensible built-in defaults."""
    defaults: dict[str, Any] = {
        "github_user": "tanbaycu",
        "git_author_name": "tanbaycu",
        "git_author_email": "166855109+tanbaycu@users.noreply.github.com",
        "repo_full_name": "tanbaycu/tikhonov-markov-qmc",
        "timezone": DEFAULT_TIMEZONE,
        "default_profile": "adaptive",
        "backfill_lookback_days": 14,
        "retire_legacy_log": True,
        "quant": {
            "ridge_lambda_grid": [0.001, 0.01, 0.1, 0.5, 2.0, 10.0, 25.0],
            "markov_alpha": 0.25,
            "horizon_days": 28,
            "mc_trials": 25000,
            "checkpoint_ratios": {
                "morning": 0.42,
                "afternoon": 0.78,
                "evening": 1.0,
            },
        },
        "profiles": {
            "adaptive": {
                "min_commits": 25,
                "max_commits": 165,
                "total_daily_ceiling": 200,
                "exogenous_threshold": 200,
                "deflate_by_exogenous": True,
                "weekend_scale": 0.78,
                "rest_day_prob": 0.0,
            },
            "stealth_light": {
                "min_commits": 1,
                "max_commits": 6,
                "total_daily_ceiling": 20,
                "exogenous_threshold": 5,
                "deflate_by_exogenous": True,
                "weekend_scale": 0.55,
                "rest_day_prob": 0.0,
            },
            "sprint": {
                "min_commits": 80,
                "max_commits": 195,
                "total_daily_ceiling": 200,
                "exogenous_threshold": 200,
                "deflate_by_exogenous": True,
                "weekend_scale": 0.85,
                "rest_day_prob": 0.0,
            },
            "fortress": {
                "min_commits": 35,
                "max_commits": 150,
                "total_daily_ceiling": 200,
                "exogenous_threshold": 200,
                "deflate_by_exogenous": True,
                "weekend_scale": 0.8,
                "rest_day_prob": 0.0,
            },
        },
        "digest_topics": ["python", "typescript", "machine-learning", "rust"],
    }

    if config_path is None:
        candidate = Path.cwd() / "config.json"
        if not candidate.exists():
            candidate = Path(__file__).resolve().parent.parent / "config.json"
    else:
        candidate = Path(config_path)

    if not candidate.exists():
        return defaults

    with candidate.open("r", encoding="utf-8") as fh:
        loaded = json.load(fh)

    merged = dict(defaults)
    for key, val in loaded.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            nested = dict(merged[key])
            nested.update(val)
            merged[key] = nested
        else:
            merged[key] = val
    return merged


__all__ = [
    "__version__",
    "DEFAULT_TIMEZONE",
    "VN_FIXED_TZ",
    "get_vn_tz",
    "now_vn",
    "load_config",
]

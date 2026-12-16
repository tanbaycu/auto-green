"""Longitudinal corpus & open-source ecosystem telemetry adapters with offline seam."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
import json
import math
import os
import re
import subprocess
from typing import Any, Protocol, Sequence
import urllib.error
import urllib.parse
import urllib.request

from .quant import DailyObservation


@dataclass(frozen=True)
class RepoSignal:
    """Curated open-source repository highlight."""

    topic: str
    full_name: str
    stars: int
    language: str
    description: str
    url: str
    pushed_at: str


@dataclass(frozen=True)
class StorySignal:
    """Curated Hacker News engineering story."""

    story_id: int
    title: str
    score: int
    comments: int
    url: str


@dataclass(frozen=True)
class TechDigestPayload:
    """Collected daily open-source intelligence snapshot."""

    date_vn: str
    repos_by_topic: dict[str, tuple[RepoSignal, ...]] = field(default_factory=dict)
    hn_stories: tuple[StorySignal, ...] = ()
    source_mode: str = "live"

    def all_repos(self) -> list[RepoSignal]:
        out: list[RepoSignal] = []
        for items in self.repos_by_topic.values():
            out.extend(items)
        return out


class DataSourceAdapter(Protocol):
    """Seam for contribution history, organic event detection, and daily tech feeds."""

    def fetch_contribution_calendar(self, user: str) -> tuple[list[DailyObservation], str]:
        """Return (sorted DailyObservation list, source_name)."""
        ...

    def fetch_organic_events_today(
        self,
        user: str,
        repo_full_name: str,
        today_vn_str: str,
        tz: tzinfo,
    ) -> int:
        """Return count of organic events in repositories other than repo_full_name today."""
        ...

    def fetch_tech_digest(
        self,
        topics: Sequence[str],
        today_vn_str: str,
    ) -> TechDigestPayload:
        """Fetch daily open-source radar and Hacker News highlights."""
        ...


GRAPHQL_CALENDAR_QUERY = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
"""


def _http_json(
    url: str,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> Any:
    hdrs = {"User-Agent": "tmqmc-observatory/2.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _http_text(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 6.0,
) -> str:
    hdrs = {"User-Agent": "tmqmc-observatory/2.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_public_contributions_html(html: str) -> list[DailyObservation]:
    """Parse GitHub's public /users/<login>/contributions HTML into DailyObservations."""
    # Map td id -> (date_str, level)
    id_to_meta: dict[str, tuple[str, int]] = {}
    date_to_level: dict[str, int] = {}

    td_pattern = re.compile(r"<td\b[^>]*data-date=\"(\d{4}-\d{2}-\d{2})\"[^>]*>", re.IGNORECASE)
    id_re = re.compile(r'id="([^"]+)"')
    lvl_re = re.compile(r'data-level="(\d+)"')

    for m in td_pattern.finditer(html):
        tag = m.group(0)
        d_str = m.group(1)
        lvl_m = lvl_re.search(tag)
        lvl = int(lvl_m.group(1)) if lvl_m else 0
        date_to_level[d_str] = lvl
        id_m = id_re.search(tag)
        if id_m:
            id_to_meta[id_m.group(1)] = (d_str, lvl)

    # Map tooltip for="<id>" -> exact contribution count
    date_to_count: dict[str, int] = {}
    tip_pattern = re.compile(
        r'<tool-tip\b[^>]*for="([^"]+)"[^>]*>\s*(No|\d+)\s+contributions?\b',
        re.IGNORECASE,
    )
    for m in tip_pattern.finditer(html):
        comp_id, raw_cnt = m.group(1), m.group(2)
        if comp_id in id_to_meta:
            d_str, _ = id_to_meta[comp_id]
            date_to_count[d_str] = 0 if raw_cnt.lower() == "no" else int(raw_cnt)

    level_fallback = (0, 3, 9, 18, 30)
    obs: list[DailyObservation] = []
    for d_str in sorted(date_to_level.keys()):
        if d_str in date_to_count:
            cnt = date_to_count[d_str]
        else:
            lvl = min(4, max(0, date_to_level[d_str]))
            cnt = level_fallback[lvl]
        wd = date.fromisoformat(d_str).weekday()
        obs.append(DailyObservation(day=d_str, count=cnt, weekday_mon0=wd))
    return obs


class LiveGitHubAdapter:
    """Production adapter querying GitHub GraphQL/REST/Public + Hacker News."""

    def __init__(self, token: str | None = None, timeout: float = 5.0) -> None:
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN", "").strip()
        self.timeout = timeout

    def _auth_headers(self) -> dict[str, str]:
        if self.token:
            return {
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
        return {"Accept": "application/vnd.github+json"}

    def _parse_graphql_calendar(self, data: dict[str, Any]) -> list[DailyObservation]:
        weeks = (
            data.get("data", {})
            .get("user", {})
            .get("contributionsCollection", {})
            .get("contributionCalendar", {})
            .get("weeks", [])
        )
        obs: list[DailyObservation] = []
        for week in weeks:
            for item in week.get("contributionDays", []):
                d_str = item["date"]
                cnt = int(item["contributionCount"])
                obs.append(
                    DailyObservation(
                        day=d_str,
                        count=cnt,
                        weekday_mon0=date.fromisoformat(d_str).weekday(),
                    )
                )
        obs.sort(key=lambda o: o.day)
        return obs

    def fetch_contribution_calendar(self, user: str) -> tuple[list[DailyObservation], str]:
        # 1) Direct GraphQL with GITHUB_TOKEN
        if self.token:
            try:
                data = _http_json(
                    "https://api.github.com/graphql",
                    headers=self._auth_headers(),
                    payload={"query": GRAPHQL_CALENDAR_QUERY, "variables": {"login": user}},
                    timeout=self.timeout + 2.0,
                )
                obs = self._parse_graphql_calendar(data)
                if obs:
                    return obs, "github-graphql"
            except Exception:
                pass

        # 2) Local gh CLI GraphQL if available & logged in
        try:
            proc = subprocess.run(
                [
                    "gh",
                    "api",
                    "graphql",
                    "-f",
                    f"query={GRAPHQL_CALENDAR_QUERY}",
                    "-f",
                    f"login={user}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                obs = self._parse_graphql_calendar(json.loads(proc.stdout))
                if obs:
                    return obs, "gh-cli-graphql"
        except Exception:
            pass

        # 3) Zero-token public contribution HTML calendar
        try:
            html = _http_text(
                f"https://github.com/users/{urllib.parse.quote(user)}/contributions",
                headers={"X-Requested-With": "XMLHttpRequest"},
                timeout=self.timeout + 3.0,
            )
            obs = parse_public_contributions_html(html)
            if obs:
                return obs, "github-public-html"
        except Exception:
            pass

        # 4) Offline synthetic fallback so CI never crashes
        return OfflineSyntheticAdapter().fetch_contribution_calendar(user)

    def fetch_organic_events_today(
        self,
        user: str,
        repo_full_name: str,
        today_vn_str: str,
        tz: tzinfo,
    ) -> int:
        tracked_types = {
            "PushEvent",
            "PullRequestEvent",
            "IssuesEvent",
            "IssueCommentEvent",
            "CreateEvent",
            "ReleaseEvent",
        }
        try:
            events = _http_json(
                f"https://api.github.com/users/{urllib.parse.quote(user)}/events/public?per_page=100",
                headers=self._auth_headers(),
                timeout=self.timeout,
            )
        except Exception:
            return 0

        if not isinstance(events, list):
            return 0

        organic = 0
        target_repo_low = repo_full_name.lower()
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_type = ev.get("type", "")
            if ev_type not in tracked_types:
                continue
            ev_repo = (ev.get("repo", {}) or {}).get("name", "").lower()
            if ev_repo == target_repo_low:
                continue
            created = ev.get("created_at", "")
            if not created:
                continue
            try:
                dt_vn = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(tz)
            except Exception:
                continue
            if dt_vn.date().isoformat() != today_vn_str:
                continue
            if ev_type == "PushEvent":
                payload = ev.get("payload", {}) or {}
                commits = payload.get("commits")
                size = payload.get("size")
                if isinstance(size, int) and size > 0:
                    organic += size
                elif isinstance(commits, list) and commits:
                    organic += len(commits)
                else:
                    organic += 1
            else:
                organic += 1
        return organic

    def fetch_tech_digest(
        self,
        topics: Sequence[str],
        today_vn_str: str,
    ) -> TechDigestPayload:
        d_today = date.fromisoformat(today_vn_str)
        since_str = (d_today - timedelta(days=7)).isoformat()
        repos_by_topic: dict[str, tuple[RepoSignal, ...]] = {}
        live_hits = 0

        for topic in topics:
            q = urllib.parse.quote(f"topic:{topic} pushed:>={since_str} stars:>50")
            url = (
                f"https://api.github.com/search/repositories"
                f"?q={q}&sort=stars&order=desc&per_page=4"
            )
            try:
                data = _http_json(url, headers=self._auth_headers(), timeout=self.timeout)
                items = data.get("items", []) if isinstance(data, dict) else []
                parsed: list[RepoSignal] = []
                for it in items[:4]:
                    desc = (it.get("description") or "").strip().replace("\n", " ")
                    if len(desc) > 120:
                        desc = desc[:117] + "..."
                    parsed.append(
                        RepoSignal(
                            topic=topic,
                            full_name=it.get("full_name", "unknown/repo"),
                            stars=int(it.get("stargazers_count", 0)),
                            language=str(it.get("language") or topic),
                            description=desc or "Active open-source project",
                            url=str(it.get("html_url") or ""),
                            pushed_at=str(it.get("pushed_at") or today_vn_str),
                        )
                    )
                if parsed:
                    repos_by_topic[topic] = tuple(parsed)
                    live_hits += 1
            except Exception:
                continue

        hn_stories: list[StorySignal] = []
        try:
            ids = _http_json(
                "https://hacker-news.firebaseio.com/v0/topstories.json",
                timeout=self.timeout,
            )
            if isinstance(ids, list):
                for sid in ids[:6]:
                    try:
                        item = _http_json(
                            f"https://hacker-news.firebaseio.com/v0/item/{int(sid)}.json",
                            timeout=3.0,
                        )
                        if isinstance(item, dict) and item.get("title"):
                            hn_stories.append(
                                StorySignal(
                                    story_id=int(sid),
                                    title=str(item["title"]).strip()[:130],
                                    score=int(item.get("score", 0)),
                                    comments=int(item.get("descendants", 0)),
                                    url=str(
                                        item.get("url")
                                        or f"https://news.ycombinator.com/item?id={int(sid)}"
                                    ),
                                )
                            )
                    except Exception:
                        continue
        except Exception:
            pass

        if live_hits == 0 and not hn_stories:
            return OfflineSyntheticAdapter().fetch_tech_digest(topics, today_vn_str)

        mode = "live" if (live_hits > 0 and hn_stories) else "partial"
        return TechDigestPayload(
            date_vn=today_vn_str,
            repos_by_topic=repos_by_topic,
            hn_stories=tuple(hn_stories),
            source_mode=mode,
        )


class OfflineSyntheticAdapter:
    """Deterministic offline data adapter for unit tests and network-isolated runs."""

    def __init__(
        self,
        end_date_str: str = "2026-12-16",
        days: int = 120,
        organic_today: int = 0,
        zero_dates: Sequence[str] = (),
    ) -> None:
        self.end_date_str = end_date_str
        self.days = days
        self.organic_today = organic_today
        self.zero_dates = set(zero_dates)

    def fetch_contribution_calendar(self, user: str) -> tuple[list[DailyObservation], str]:
        end_d = date.fromisoformat(self.end_date_str)
        start_d = end_d - timedelta(days=self.days - 1)
        obs: list[DailyObservation] = []
        for idx in range(self.days):
            cur = start_d + timedelta(days=idx)
            d_str = cur.isoformat()
            wd = cur.weekday()
            if d_str in self.zero_dates:
                cnt = 0
            elif d_str == self.end_date_str:
                cnt = int(self.organic_today)
            else:
                # Realistic periodic weekly + monthly trend signal
                base = 10.0 + 4.5 * math.sin(2.0 * math.pi * idx / 7.0) + 2.0 * math.cos(2.0 * math.pi * idx / 30.0)
                if wd in (5, 6):
                    base *= 0.65
                trend = 0.03 * idx
                cnt = max(1, int(round(base + trend)))
            obs.append(DailyObservation(day=d_str, count=cnt, weekday_mon0=wd))
        return obs, "offline-synthetic"

    def fetch_organic_events_today(
        self,
        user: str,
        repo_full_name: str,
        today_vn_str: str,
        tz: tzinfo,
    ) -> int:
        return self.organic_today

    def fetch_tech_digest(
        self,
        topics: Sequence[str],
        today_vn_str: str,
    ) -> TechDigestPayload:
        repos: dict[str, tuple[RepoSignal, ...]] = {}
        for i, topic in enumerate(topics):
            repos[topic] = (
                RepoSignal(
                    topic=topic,
                    full_name=f"oss-lab/{topic}-core",
                    stars=4200 + i * 750,
                    language=topic.title(),
                    description=f"Curated offline telemetry placeholder for {topic} ecosystem ({today_vn_str})",
                    url=f"https://github.com/topics/{topic}",
                    pushed_at=today_vn_str,
                ),
                RepoSignal(
                    topic=topic,
                    full_name=f"oss-lab/{topic}-bench",
                    stars=1850 + i * 320,
                    language=topic.title(),
                    description=f"Deterministic benchmark suite snapshot for {topic}",
                    url=f"https://github.com/topics/{topic}",
                    pushed_at=today_vn_str,
                ),
            )
        stories = (
            StorySignal(
                story_id=1001,
                title="Linear algebra & low-discrepancy Quasi-Monte Carlo scheduling in pure Python",
                score=284,
                comments=91,
                url="https://news.ycombinator.com",
            ),
            StorySignal(
                story_id=1002,
                title="Designing idempotent timezone-safe GitHub Actions workflows",
                score=195,
                comments=47,
                url="https://news.ycombinator.com",
            ),
        )
        return TechDigestPayload(
            date_vn=today_vn_str,
            repos_by_topic=repos,
            hn_stories=stories,
            source_mode="offline",
        )

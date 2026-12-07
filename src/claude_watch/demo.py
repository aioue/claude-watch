"""Built-in fake data for `claude-watch --demo`.

Used for screenshots and for trying the interface without a Claude install. Nothing here touches
~/.claude, the Keychain, a T3 database, the network or `claude auth`: every value is made up and
placed relative to one start time, so countdowns tick the way real ones do.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from . import auth as claude_auth
from . import estimate
from . import usage as plan_usage

API_1 = "7c1e4a90-3b52-4d8e-9a17-5e2f0c6b8d31"
DOCS_1 = "b24f8d17-6a90-4c3e-8e51-1d7a9f2c4b06"
INFRA_1 = "e90a3c5d-17f4-4b28-a6d3-84c1b7e52f90"
API_2 = "1d6b9e03-c8a5-47f2-b190-3e5a7d84c2f6"
DOCS_2 = "58c2f7a1-0e9d-4b36-8f4a-d1c63b9e7a20"
# The row shown highlighted, as if the user had pressed j/k to it.
SELECTED = INFRA_1
# One percent of the session costs this much (USD-equivalent). Chosen so the WARM-UP column
# reads a few tenths of a percent to a few percent.
COST_PER_PERCENT = 0.8


def usage_view(now: datetime) -> plan_usage.UsageView:
    """Session about 45% used (pace 78%), Fable 20%, Week 60%."""
    windows = (
        plan_usage.Window("Session", 45.0, now + timedelta(hours=2, minutes=7)),
        plan_usage.Window("Fable", 20.0, now + timedelta(days=4, hours=1)),
        plan_usage.Window("Week", 60.0, now + timedelta(days=2, hours=6)),
    )
    return plan_usage.UsageView(windows, now)


def other_accounts(now: datetime) -> list[plan_usage.AccountUsage]:
    """The work account's Session and Week, as a status-line capture would give them."""
    windows = (
        plan_usage.Window("Session", 12.0, now + timedelta(hours=3, minutes=40)),
        plan_usage.Window("Week", 22.0, now + timedelta(days=5, hours=2)),
    )
    view = plan_usage.UsageView(windows, now - timedelta(minutes=2), source=plan_usage.STATUSLINE_SOURCE)
    return [plan_usage.AccountUsage(Path.home() / ".claude-work", view)]


def logins(now: datetime) -> list[claude_auth.Login]:
    """Two homes signed in (~/.claude for 29 more days), one whose sign-in has expired."""
    home = Path.home()
    return [
        claude_auth.Login(
            home / ".claude", True, email="me@example.com", plan="Max 5x", expires_at=now + timedelta(days=29)
        ),
        claude_auth.Login(
            home / ".claude-work", True, email="work@example.org", plan="Team", expires_at=now + timedelta(days=12)
        ),
        claude_auth.Login(home / ".claude-lab", False, email="lab@example.org", expired=True),
    ]


def calibration() -> estimate.Calibration:
    return estimate.Calibration(COST_PER_PERCENT, 36.0, 45.0, 212, ())


def _state(now: datetime, remaining: int, ttl: int, tokens: int, previous_ttl: int | None = None):
    from .cli import CacheState

    expires = now + timedelta(seconds=remaining)
    return CacheState(
        anchor=(expires - timedelta(seconds=ttl)).isoformat(),
        ttl_seconds=ttl,
        ttl_source="1h" if ttl == 3600 else "5m",
        expires_at=expires.isoformat(),
        remaining_seconds=remaining,
        warm=remaining > 0,
        recache_tokens=tokens,
        previous_ttl_seconds=previous_ttl,
    )


def tree(now: datetime) -> list:
    """Five sessions: warm and cold, three with subagents, one whose TTL dropped from 1h to 5m."""
    from .cli import SessionRow, TreeNode, _retick_roots

    def session(sid, project, title, remaining, ttl, tokens, model, previous_ttl=None, **kw):
        return SessionRow(
            session_id=sid,
            project=project,
            title=title,
            path=f"/demo/projects/{sid}.jsonl",
            state=_state(now, remaining, ttl, tokens, previous_ttl),
            model=model,
            cwd=f"/home/demo/src/{project}",
            **kw,
        )

    def agent(parent, sid, kind, title, remaining, tokens, running, model="claude-sonnet-5-5"):
        return TreeNode(
            session(
                sid,
                parent.project,
                title,
                remaining,
                3600,
                tokens,
                model,
                parent_id=parent.session_id,
                agent_type=kind,
                running=running,
            )
        )

    opus, sonnet = "claude-opus-5-5", "claude-sonnet-5-5"
    api = session(
        API_1,
        "api-server",
        "Fix flaky token refresh test",
        47 * 60,
        3600,
        310_000,
        opus,
    )
    docs = session(
        DOCS_1,
        "docs-site",
        "Rewrite the install guide",
        3 * 60 + 40,
        300,
        95_000,
        sonnet,
        3600,
    )
    infra = session(
        INFRA_1,
        "infra",
        "Plan the staging database migration",
        21 * 60,
        3600,
        180_000,
        opus,
    )
    old_api = session(
        API_2,
        "api-server",
        "Add pagination to the orders endpoint",
        -18 * 60,
        3600,
        240_000,
        opus,
    )
    old_docs = session(
        DOCS_2,
        "docs-site",
        "Check links in the changelog",
        -40 * 60,
        300,
        60_000,
        sonnet,
    )
    roots = [
        TreeNode(
            api,
            [
                agent(api, "agent-a1f3", "Explore", "Find token refresh call sites", 41 * 60, 120_000, False),
                agent(api, "agent-b72c", "general-purpose", "Write regression test", 52 * 60, 90_000, True),
            ],
        ),
        TreeNode(docs),
        TreeNode(infra, [agent(infra, "agent-c90d", "Explore", "List tables touched", 17 * 60, 70_000, True)]),
        TreeNode(old_api),
        TreeNode(old_docs, [agent(old_docs, "agent-d45e", "Explore", "Find dead links", -42 * 60, 30_000, False)]),
    ]
    return _retick_roots(roots, now)

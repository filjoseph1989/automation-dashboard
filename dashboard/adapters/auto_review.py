"""Adapter for ~/.auto-review, the GitHub PR review automation.

Reads ``config.toml``, ``state.json``, ``drafts/``, ``logs/``, ``PAUSE`` and
``lock/`` from the automation's home without calling GitHub or Claude. It never
reads ``env`` (which holds secrets).

Each PR is grouped the way ``auto-review.py status`` groups it (see
``classify`` in ``autoreview/report.py``), from its state entry, its newest
draft and today's errors. That report also asks GitHub which PRs are still
open; this adapter doesn't. Instead it reads ``not_waiting_since``, which every
auto-review cycle sets in state.json on PRs that are merged, closed or no longer
waiting on me. Those PRs get the ``closed`` status and don't count as current.

Actions: ``pause``, ``resume`` and ``run`` come from ``ScriptAdapter``.
``review`` processes one PR now (``run.sh --pr OWNER/REPO#N --force``) in the
background. In live mode that posts to GitHub, like a scheduled run would.
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

from dashboard.adapters.base import (
    JSON,
    InvalidRequestError,
    NotFoundError,
    resolve_within,
)
from dashboard.adapters.script import ScriptAdapter, read_json

# Same groups and order as GROUPS in ~/.auto-review/autoreview/report.py,
# without "queued", which needs a GitHub search.
STATUSES = ("needs_you", "error", "approved", "ready", "waiting_author", "waiting_checks", "seen", "closed")
ATTENTION_STATUSES = frozenset({"needs_you", "error", "ready"})

# Thread verdicts that count as handled (SETTLED in autoreview/config.py).
SETTLED = frozenset({"addressed", "pushback_accepted"})

# Used only if config.toml doesn't set max_rounds.
DEFAULT_MAX_ROUNDS = 3

CLOSED_NOTE = "merged, closed or no longer waiting on you"
NOTE_LENGTH = 160

# Drafts are named <owner>-<repo>-<number>-<sha8>-<unix time>.json.
_DRAFT_NAME = re.compile(
    r"^(?P<pr>[A-Za-z0-9._-]+-\d+)-(?P<sha>[0-9a-f]{8})-(?P<ts>\d+)\.json$"
)
# A PR's id in URLs, in the same form: <owner>-<repo>-<number>.
_PR_ID = re.compile(r"^(?P<slug>[A-Za-z0-9._-]+)-(?P<number>\d+)$")
# Logged by notify(): "2026-12-18T02:44:36 NOTIFY error: owner/repo#177: message"
_ERROR_LINE = re.compile(r"^(?P<ts>\S+) NOTIFY error: (?P<key>\S+#\d+): (?P<message>.*)$")
_CYCLE_LINE = re.compile(r"^(?P<ts>\S+) cycle done: ")


class AutoReviewAdapter(ScriptAdapter):
    CONFIG_WHITELIST = (
        "mode",
        "github_account",
        "repos",
        "model",
        "max_budget_usd",
        "claude_timeout_s",
        "max_prs_per_run",
        "max_rounds",
        "max_changed_lines",
        "wait_for_checks",
        "retention_days",
        "review_label",
    )
    ACTIONS = ScriptAdapter.ACTIONS + ("review",)

    @property
    def drafts_dir(self) -> Path:
        return self.home / "drafts"

    # ----- AutomationAdapter contract -------------------------------------

    def summary(self) -> JSON:
        config = self._load_config()
        launchd = self._launchd()
        current = [item for item in self._items(config) if item["current"]]
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": config.get("mode"),
            "launchd": launchd,
            "last_run": self._last_cycle(),
            "counts": _count_by_status(current),
            "attention_needed": sum(1 for i in current if i["status"] in ATTENTION_STATUSES),
            "today_cost_usd": self._today_stats()["cost_usd"],
        }

    def overview(self) -> JSON:
        config = self._load_config()
        launchd = self._launchd()
        items = self._items(config)
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": config.get("mode"),
            "launchd": launchd,
            "last_run": self._last_cycle(),
            "config": self._whitelisted_config(config),
            "counts": _count_by_status([i for i in items if i["current"]]),
            "today": self._today_stats(),
            "items": items,
            "actions": list(self.ACTIONS),
        }

    def get_item(self, item_id: str, revision: str | None = None) -> JSON:
        config = self._load_config()
        key = self._pr_key(config, item_id)
        entry = self._load_state().get(key)
        revisions = self._draft_revisions(item_id)
        if entry is None and not revisions:
            raise NotFoundError(f"No state or drafts for {key}.")

        detail: JSON = {
            "id": item_id,
            "key": key,
            "url": _pr_url(key),
            "entry": entry or {},
            "revisions": revisions,
            "draft": None,
            "revision": None,
        }
        if not revisions:
            return detail

        selected = revision or revisions[0]
        if selected not in revisions:
            raise NotFoundError(f"Unknown draft revision for {key}: {selected!r}")
        detail["revision"] = selected
        detail["draft"] = read_json(resolve_within(self.drafts_dir, selected))
        return detail

    # ----- Actions ---------------------------------------------------------

    def _extra_action(self, action: str, payload: JSON) -> JSON:
        if action == "review":
            return self._review(payload)
        return super()._extra_action(action, payload)

    def _review(self, payload: JSON) -> JSON:
        """Process one PR now: ``run.sh --pr OWNER/REPO#N --force``.

        ``--force`` ignores the saved signature, so the PR is looked at even
        if nothing changed. auto-review still applies its own rules (drafts,
        my own PRs and max_rounds are skipped) and its mode.
        """
        key = self._pr_key(self._load_config(), str(payload.get("id", "")))
        process = self._start_exclusive([str(self.config.entrypoint), "--pr", key, "--force"])
        return self._action_result(
            "review",
            f"Reviewing {key} (pid {process.pid}). Its status updates when the run finishes; "
            "output goes to the daily log.",
        )

    # ----- Reading auto-review's files ------------------------------------

    def _load_state(self) -> dict[str, Any]:
        """state.json maps "owner/repo#N" to that PR's entry."""
        return read_json(self.state_file) if self.state_file.is_file() else {}

    def _items(self, config: dict[str, Any]) -> list[JSON]:
        """One row per PR in a configured repo that has state or a draft."""
        repos = _repo_slugs(config)
        state = self._load_state()
        drafts = self._latest_drafts(repos)
        errors = self._todays_errors()
        max_rounds = config.get("max_rounds", DEFAULT_MAX_ROUNDS)

        items: list[JSON] = []
        for key in set(state) | set(drafts):
            repo, _, number = key.partition("#")
            if repo not in repos.values():
                continue
            entry = state.get(key) or {}
            draft = drafts.get(key)
            waiting = not entry.get("not_waiting_since")
            if waiting:
                status, note = _classify(entry, draft, errors.get(key), max_rounds)
            else:
                status, note = "closed", CLOSED_NOTE
            draft_time = draft[0] if draft else None
            last_activity = max(filter(None, (draft_time, _parse_utc(entry.get("last_run")))),
                                default=None)
            items.append({
                "id": _pr_id(key),
                "key": key,
                "repo": repo,
                "number": int(number),
                "url": _pr_url(key),
                "status": status,
                "note": note[:NOTE_LENGTH],
                "round": entry.get("round"),
                "mode": draft[1].get("mode") if draft else None,
                "has_draft": draft is not None,
                "last_run": last_activity.isoformat(timespec="seconds") if last_activity else None,
                "current": waiting,
            })
        items.sort(key=lambda i: (STATUSES.index(i["status"]), i["repo"], -i["number"]))
        return items

    def _latest_drafts(self, repos: dict[str, str]) -> dict[str, tuple[dt.datetime, JSON]]:
        """Newest draft per PR key, like ``latest_drafts()`` in report.py."""
        newest: dict[str, tuple[int, Path]] = {}
        if self.drafts_dir.is_dir():
            for path in self.drafts_dir.glob("*.json"):
                match = _DRAFT_NAME.match(path.name)
                key = match and _key_for(repos, match["pr"])
                if not key:
                    continue
                ts = int(match["ts"])
                if key not in newest or ts > newest[key][0]:
                    newest[key] = (ts, path)

        out: dict[str, tuple[dt.datetime, JSON]] = {}
        for key, (ts, path) in newest.items():
            try:
                draft = read_json(path)
            except Exception:  # a half-written draft must not hide the other PRs
                continue
            out[key] = (dt.datetime.fromtimestamp(ts, dt.timezone.utc), draft)
        return out

    def _draft_revisions(self, item_id: str) -> list[str]:
        """Draft filenames for one PR, newest first."""
        if not self.drafts_dir.is_dir():
            return []
        found = []
        for path in self.drafts_dir.glob("*.json"):
            match = _DRAFT_NAME.match(path.name)
            if match and match["pr"] == item_id:
                found.append((int(match["ts"]), path.name))
        return [name for _, name in sorted(found, reverse=True)]

    def _todays_errors(self) -> dict[str, tuple[dt.datetime, str]]:
        """Last error per PR from today's log, like ``last_errors()`` in report.py."""
        errors: dict[str, tuple[dt.datetime, str]] = {}
        for line in self._read_daily_log(dt.date.today()):
            match = _ERROR_LINE.match(line)
            when = match and _parse_local(match["ts"])
            if when:
                errors[match["key"]] = (when, match["message"])
        return errors

    def _last_cycle(self) -> str | None:
        """When the last cycle finished, from the newest daily logs.

        auto-review keeps no "last cycle" in state.json; every cycle logs
        "cycle done", so look at today's log, then yesterday's.
        """
        today = dt.date.today()
        for day in (today, today - dt.timedelta(days=1)):
            for line in reversed(self._read_daily_log(day)):
                match = _CYCLE_LINE.match(line)
                when = match and _parse_local(match["ts"])
                if when:
                    return when.isoformat(timespec="seconds")
        return None

    def _read_daily_log(self, day: dt.date) -> list[str]:
        path = self.logs_dir / f"{day.isoformat()}.log"
        if not path.is_file():
            return []
        return path.read_text(encoding="utf-8", errors="replace").splitlines()

    def _pr_key(self, config: dict[str, Any], item_id: str) -> str:
        """Turn a PR id (``owner-repo-177``) into ``owner/repo#177``.

        Only PRs in the configured repos are accepted, so the key passed to
        run.sh is always one auto-review itself would process.
        """
        if not _PR_ID.fullmatch(item_id):
            raise InvalidRequestError(f"Invalid PR id: {item_id!r}")
        key = _key_for(_repo_slugs(config), item_id)
        if key is None:
            raise NotFoundError(f"{item_id!r} is not a PR in a repo auto-review watches.")
        return key


def _classify(
    entry: dict[str, Any],
    draft: tuple[dt.datetime, JSON] | None,
    error: tuple[dt.datetime, str] | None,
    max_rounds: int,
) -> tuple[str, str]:
    """(status, note) for one PR; a copy of ``classify()`` in report.py."""
    draft_time, d = draft or (None, {})
    if error and (draft_time is None or error[0] > draft_time):
        return "error", error[1]
    if entry.get("round", 0) > max_rounds:
        return "needs_you", f"stopped after {max_rounds} rounds"
    if not d:
        return "seen", "no review posted by this job"
    if d.get("approve"):
        posted = d.get("mode") == "live"
        return ("approved", "approved") if posted else ("ready", f"draft only ({d.get('mode')} mode)")
    if d.get("action") == "review":
        findings = d.get("findings") or []
        if not findings:
            return "waiting_checks", "no problems found, approval held back"
        must = sum(f.get("severity") == "must-fix" for f in findings)
        return "waiting_author", f"{len(findings)} comment(s) posted" + (f", {must} must fix" if must else "")
    verdicts = d.get("verdicts") or []
    human = sum(v.get("verdict") == "needs_human" for v in verdicts)
    still = sum(v.get("verdict") not in SETTLED for v in verdicts)
    if human:
        return "needs_you", f"{human} comment(s) need your decision"
    if still:
        return "waiting_author", f"{still} comment(s) not fixed yet"
    if d.get("review"):
        return "waiting_author", "new comments on the latest changes"
    return "waiting_checks", "every comment handled, approval held back"


def _repo_slugs(config: dict[str, Any]) -> dict[str, str]:
    """{"owner-repo": "owner/repo"} for the configured repos."""
    repos = config.get("repos") or []
    return {repo.replace("/", "-"): repo for repo in repos if isinstance(repo, str)}


def _key_for(repos: dict[str, str], pr_id: str) -> str | None:
    slug, _, number = pr_id.rpartition("-")
    repo = repos.get(slug)
    return f"{repo}#{number}" if repo and number.isdigit() else None


def _pr_id(key: str) -> str:
    repo, _, number = key.partition("#")
    return f"{repo.replace('/', '-')}-{number}"


def _pr_url(key: str) -> str:
    repo, _, number = key.partition("#")
    return f"https://github.com/{repo}/pull/{number}"


def _parse_utc(value: Any) -> dt.datetime | None:
    """state.json's last_run is an ISO time with an offset."""
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _parse_local(value: str) -> dt.datetime | None:
    """Log lines start with a local time without an offset."""
    try:
        return dt.datetime.fromisoformat(value).astimezone()
    except ValueError:
        return None


def _count_by_status(items: list[JSON]) -> dict[str, int]:
    counts = dict.fromkeys(STATUSES, 0)
    for item in items:
        counts[item["status"]] += 1
    return counts

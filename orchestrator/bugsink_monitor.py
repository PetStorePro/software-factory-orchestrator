"""Poll Bugsink for new issues and create GitHub tickets with safe, limited details."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path

from .audit_logger import AuditLogger
from .bugsink import BugsinkClient, BugsinkError, normalize
from .config import FactoryConfig
from .github_client import GitHubClient, GitHubError
from .process import FactoryError, Stopped
from .state_manager import atomic_json

AUTO_READY_ROUTE_PREFIXES = (
    "/api/alerts",
    "/api/dashboard",
    "/api/inventory",
    "/api/products",
    "/api/sales",
)


def utcnow():
    return datetime.now(timezone.utc).isoformat()


@dataclass
class BugsinkState:
    """Hold the Bugsink-to-GitHub mapping and daily count."""

    baseline_complete: bool = False
    baseline_ids: list[str] = field(default_factory=list)
    created: dict[str, int] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)
    day: str = ""
    count: int = 0


class BugsinkMonitor:
    """Poll Bugsink, apply caps, and create GitHub issues with dedup via HTML markers."""

    def __init__(self, config: FactoryConfig, runtime: Path, github: GitHubClient, audit: AuditLogger, stop=lambda: False):
        self.config = config
        self.runtime = runtime
        self.github = github
        self.audit = audit
        self.stop = stop
        self.state_file = runtime / "bugsink-state.json"

    def _load_state(self) -> BugsinkState:
        if not self.state_file.exists():
            return BugsinkState()
        try:
            data = json.loads(self.state_file.read_text())
            return BugsinkState(
                baseline_complete=data.get(
                    "baseline_complete", "baseline_ids" in data
                ),
                baseline_ids=data.get("baseline_ids", []),
                created=data.get("created", {}),
                seen=set(data.get("seen", [])),
                day=data.get("day", ""),
                count=data.get("count", 0),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return BugsinkState()

    def _save_state(self, state: BugsinkState):
        atomic_json(
            self.state_file,
            {
                "baseline_complete": state.baseline_complete,
                "baseline_ids": state.baseline_ids,
                "created": state.created,
                "seen": list(state.seen),
                "day": state.day,
                "count": state.count,
            },
        )

    def _reset_daily_if_needed(self, state: BugsinkState):
        today = datetime.now(timezone.utc).date().isoformat()
        if state.day != today:
            state.day = today
            state.count = 0

    def poll(self):
        """One polling cycle: fetch issues, apply caps, create GitHub tickets with markers."""

        if not self.config.bugsink_url or not self.config.bugsink_project_id:
            return

        if self.stop():
            return

        state = self._load_state()

        if not state.baseline_complete:
            issues = self._fetch_issues()
            state.baseline_ids = [issue.get("friendly_id") or issue.get("id", "") for issue in issues if isinstance(issue, dict)]
            state.seen.update(state.baseline_ids)
            state.baseline_complete = True
            self._save_state(state)
            self.audit.write(
                actor="orchestrator",
                action="bugsink_baseline_recorded",
                status="success",
                count=len(state.baseline_ids),
            )
            return

        self._reset_daily_if_needed(state)

        issues = self._fetch_issues()
        candidates = []
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            bugsink_id = issue.get("friendly_id") or issue.get("id", "")
            if not bugsink_id or bugsink_id in state.seen or bugsink_id in state.created:
                continue
            try:
                report = normalize(self.config.bugsink_url, issue)
                candidates.append((report, bugsink_id))
            except BugsinkError:
                continue

        candidates.sort(key=lambda x: x[0].first_seen)

        remaining = min(
            self.config.bugsink_per_cycle,
            self.config.bugsink_per_day - state.count,
        )

        to_create = candidates[:remaining]
        for report, bugsink_id in to_create:
            self._create_ticket(report, bugsink_id, state)

        for _, bugsink_id in candidates[remaining:]:
            pass

        self._save_state(state)

    def _fetch_issues(self):
        client = BugsinkClient(
            self.config.bugsink_url,
            self.config.bugsink_project_id,
            self.audit,
            self.stop,
        )
        return client.issues()

    def _create_ticket(self, report, bugsink_id, state):
        marker = f"<!-- bugsink:{bugsink_id} -->"
        try:
            existing = self.github.find_issue_by_marker(marker)
            if existing:
                issue_number = existing["number"]
            else:
                title = f"Bugsink: {report.exception_type} at {report.route}"
                body = f"""Bugsink report: {report.report_url}

- Exception: {report.exception_type}
- Route: {report.route}
- First seen: {report.first_seen} · Last seen: {report.last_seen}

{marker}
"""
                labels = self._ticket_labels(report)
                issue = self.github.create_issue(title, body, labels)
                issue_number = issue["number"]
        except Stopped:
            raise
        except (FactoryError, OSError, ValueError, KeyError, TypeError) as error:
            failure = {
                "actor": "orchestrator",
                "action": "bugsink_ticket_creation_failed",
                "bugsink_id": bugsink_id,
                "error_code": self._ticket_error_code(error),
                "status": "failed",
            }
            http_status = getattr(error, "http_status", None)
            if isinstance(http_status, int) and 100 <= http_status <= 599:
                failure["http_status"] = http_status
            self.audit.write(**failure)
            return

        state.created[bugsink_id] = issue_number
        state.seen.add(bugsink_id)
        if not existing:
            state.count += 1
            action = "bugsink_ticket_created"
            status = "success"
        else:
            action = "bugsink_ticket_existing"
            status = "recovered"
        self.audit.write(
            actor="orchestrator",
            action=action,
            bugsink_id=bugsink_id,
            issue=issue_number,
            status=status,
            **(
                {
                    "report_url": report.report_url,
                    "auto_ready": self.config.issue_label in labels,
                }
                if not existing
                else {}
            ),
        )

    @staticmethod
    def _ticket_error_code(error):
        if isinstance(error, GitHubError):
            return "github_request_failed"
        if isinstance(error, OSError):
            return "io_error"
        if isinstance(error, (ValueError, KeyError, TypeError)):
            return "invalid_github_response"
        return "factory_error"

    def _ticket_labels(self, report):
        labels = ["bug"]
        route = report.route
        is_known_business_route = any(
            route == prefix or route.startswith(f"{prefix}/")
            for prefix in AUTO_READY_ROUTE_PREFIXES
        )
        if is_known_business_route and self.config.issue_label not in labels:
            labels.append(self.config.issue_label)
        return labels

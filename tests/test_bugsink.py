"""Test Bugsink client and monitor with fakes, no real network or GitHub calls."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from orchestrator.audit_logger import AuditLogger
from orchestrator.bugsink import (
    BugsinkClient,
    BugsinkError,
    _NoRedirectHandler,
    normalize,
)
from orchestrator.bugsink_monitor import BugsinkMonitor, BugsinkState
from orchestrator.config import FactoryConfig
from orchestrator.github_client import GitHubError
from orchestrator.process import FactoryError


class FakeGitHub:
    """Keep GitHub data in memory so monitor tests do not contact GitHub."""

    def __init__(self):
        self.issues = {}

    def find_issue_by_marker(self, marker):
        for issue in self.issues.values():
            if marker in issue.get("body", ""):
                return issue
        return None

    def create_issue(self, title, body, labels):
        number = len(self.issues) + 1
        self.issues[number] = {
            "number": number,
            "title": title,
            "body": body,
            "labels": labels,
        }
        return self.issues[number]


class FakeAudit:
    def __init__(self):
        self.events = []

    def write(self, **event):
        self.events.append(event)


class FakeTransport:
    """Simulate HTTP responses for Bugsink API calls."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def open(self, request, timeout):
        self.calls.append(
            (request.full_url, dict(request.header_items()), timeout)
        )
        if not self.responses:
            raise OSError("No responses configured")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return FakeResponse(response)


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def read(self):
        return self.body


class TestBugsinkClient(unittest.TestCase):
    def _audit_logger(self):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        return AuditLogger(Path(temporary_directory.name) / "audit.jsonl")

    def test_issues_success(self):
        transport = FakeTransport(
            [
                json.dumps(
                    {
                        "results": [
                            {
                                "id": "abc",
                                "friendly_id": "ISSUE-1",
                                "first_seen": "2026-12-15T10:00:00Z",
                                "last_seen": "2026-12-15T10:00:00Z",
                                "calculated_type": "RuntimeException",
                                "transaction": "GET /api/products",
                            }
                        ],
                        "next": None,
                    }
                ).encode()
            ]
        )
        with patch("orchestrator.bugsink.build_opener", return_value=transport):
            with patch.dict(os.environ, {"BUGSINK_TOKEN": "test-token"}):
                audit = self._audit_logger()
                client = BugsinkClient("https://bugsink.example.com", 1, audit)
                issues = client.issues()
                self.assertEqual(len(issues), 1)
                self.assertEqual(issues[0]["friendly_id"], "ISSUE-1")

    def test_issues_pagination(self):
        transport = FakeTransport(
            [
                json.dumps(
                    {
                        "results": [{"id": "a", "friendly_id": "A"}],
                        "next": "https://bugsink.example.com/api/canonical/0/issues/?cursor=xyz",
                    }
                ).encode(),
                json.dumps(
                    {"results": [{"id": "b", "friendly_id": "B"}], "next": None}
                ).encode(),
            ]
        )
        with patch("orchestrator.bugsink.build_opener", return_value=transport):
            with patch.dict(os.environ, {"BUGSINK_TOKEN": "test-token"}):
                audit = self._audit_logger()
                client = BugsinkClient("https://bugsink.example.com", 1, audit)
                issues = client.issues()
                self.assertEqual(len(issues), 2)

    def test_off_origin_pagination_url_is_rejected_before_credentials_are_sent(self):
        transport = FakeTransport(
            [
                json.dumps(
                    {
                        "results": [{"id": "a", "friendly_id": "A"}],
                        "next": "https://attacker.example/api/canonical/0/issues/?cursor=xyz",
                    }
                ).encode()
            ]
        )
        with patch("orchestrator.bugsink.build_opener", return_value=transport):
            with patch.dict(os.environ, {"BUGSINK_TOKEN": "test-token"}):
                audit = self._audit_logger()
                client = BugsinkClient("https://bugsink.example.com", 1, audit)
                with self.assertRaises(BugsinkError):
                    client.issues()

        self.assertEqual(len(transport.calls), 1)
        requested_url, headers, _ = transport.calls[0]
        self.assertTrue(requested_url.startswith("https://bugsink.example.com/"))
        self.assertEqual(headers["Authorization"], "Bearer test-token")

    def test_redirects_are_not_followed(self):
        handler = _NoRedirectHandler()

        self.assertIsNone(
            handler.redirect_request(
                None,
                None,
                302,
                "Found",
                {},
                "https://attacker.example/collect",
            )
        )

    def test_issues_malformed_json(self):
        transport = FakeTransport([b"not json"])
        with patch("orchestrator.bugsink.build_opener", return_value=transport):
            with patch.dict(os.environ, {"BUGSINK_TOKEN": "test-token"}):
                audit = self._audit_logger()
                client = BugsinkClient("https://bugsink.example.com", 1, audit)
                with self.assertRaises(BugsinkError):
                    client.issues()

    def test_issues_missing_token(self):
        with patch.dict(os.environ):
            os.environ.pop("BUGSINK_TOKEN", None)
            audit = self._audit_logger()
            client = BugsinkClient("https://bugsink.example.com", 1, audit)
            with self.assertRaises(FactoryError):
                client.issues()


class TestNormalize(unittest.TestCase):
    def test_normalize_success(self):
        issue = {
            "id": "abc",
            "friendly_id": "ISSUE-1",
            "first_seen": "2026-12-15T10:00:00Z",
            "last_seen": "2026-12-15T10:00:00Z",
            "calculated_type": "RuntimeException",
            "transaction": "GET /api/products",
        }
        report = normalize("https://bugsink.example.com", issue)
        self.assertEqual(report.bugsink_id, "ISSUE-1")
        self.assertEqual(report.exception_type, "RuntimeException")
        self.assertEqual(report.route, "/api/products")
        self.assertEqual(report.report_url, "https://bugsink.example.com/issues/ISSUE-1/")

    def test_normalize_unsafe_routes_to_triage_placeholder(self):
        for route in (
            "/etc/passwd",
            "/api/products/../auth",
            "/api/products/%2e%2e/auth",
            r"/api/products\..\auth",
            "GET /api/products/../auth",
        ):
            with self.subTest(route=route):
                issue = {
                    "id": "abc",
                    "friendly_id": "ISSUE-1",
                    "first_seen": "2026-12-15T10:00:00Z",
                    "last_seen": "2026-12-15T10:00:00Z",
                    "calculated_type": "RuntimeException",
                    "transaction": route,
                }
                report = normalize("https://bugsink.example.com", issue)
                self.assertEqual(report.route, "unsafe-path")

    def test_normalize_missing_fields(self):
        issue = {}
        with self.assertRaises(BugsinkError):
            normalize("https://bugsink.example.com", issue)


class TestBugsinkMonitor(unittest.TestCase):
    def test_baseline_records_no_tickets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=1,
                bugsink_per_day=3,
            )
            github = FakeGitHub()
            audit = AuditLogger(runtime / "audit.jsonl")

            issues = [
                {
                    "id": "a",
                    "friendly_id": "A",
                    "first_seen": "2026-12-15T10:00:00Z",
                    "last_seen": "2026-12-15T10:00:00Z",
                    "calculated_type": "Error",
                    "transaction": "/api/test",
                }
            ]

            with patch.object(BugsinkMonitor, "_fetch_issues", return_value=issues):
                monitor = BugsinkMonitor(config, runtime, github, audit)
                monitor.poll()

            state_file = runtime / "bugsink-state.json"
            self.assertTrue(state_file.exists())
            state = json.loads(state_file.read_text())
            self.assertTrue(state["baseline_complete"])
            self.assertEqual(state["baseline_ids"], ["A"])
            self.assertEqual(len(github.issues), 0)

    def test_empty_baseline_does_not_block_later_new_issue(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=1,
                bugsink_per_day=3,
            )
            github = FakeGitHub()
            audit = AuditLogger(runtime / "audit.jsonl")
            new_issue = {
                "id": "b",
                "friendly_id": "B",
                "first_seen": "2026-12-15T11:00:00Z",
                "last_seen": "2026-12-15T11:00:00Z",
                "calculated_type": "NullPointerException",
                "transaction": "/api/products",
            }

            with patch.object(
                BugsinkMonitor,
                "_fetch_issues",
                side_effect=[[], [new_issue]],
            ):
                monitor = BugsinkMonitor(config, runtime, github, audit)
                monitor.poll()

                state_file = runtime / "bugsink-state.json"
                state = json.loads(state_file.read_text())
                self.assertTrue(state["baseline_complete"])
                self.assertEqual(state["baseline_ids"], [])
                self.assertEqual(github.issues, {})

                monitor.poll()

            self.assertEqual(len(github.issues), 1)
            self.assertEqual(
                list(github.issues.values())[0]["title"],
                "Bugsink: NullPointerException at /api/products",
            )

    def test_legacy_empty_baseline_state_is_treated_as_complete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
            )
            state_file = runtime / "bugsink-state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "baseline_ids": [],
                        "created": {},
                        "seen": [],
                        "day": "2026-12-15",
                        "count": 0,
                    }
                )
            )
            monitor = BugsinkMonitor(
                config,
                runtime,
                FakeGitHub(),
                AuditLogger(runtime / "audit.jsonl"),
            )

            self.assertTrue(monitor._load_state().baseline_complete)

    def test_new_issue_creates_ticket(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=1,
                bugsink_per_day=3,
            )
            github = FakeGitHub()
            audit = AuditLogger(runtime / "audit.jsonl")

            state_file = runtime / "bugsink-state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "baseline_ids": ["A"],
                        "created": {},
                        "seen": ["A"],
                        "day": "2026-12-15",
                        "count": 0,
                    }
                )
            )

            new_issue = {
                "id": "b",
                "friendly_id": "B",
                "first_seen": "2026-12-15T11:00:00Z",
                "last_seen": "2026-12-15T11:00:00Z",
                "calculated_type": "NullPointerException",
                "transaction": "/api/products",
            }

            with patch.object(BugsinkMonitor, "_fetch_issues", return_value=[new_issue]):
                monitor = BugsinkMonitor(config, runtime, github, audit)
                monitor.poll()

            self.assertEqual(len(github.issues), 1)
            issue = list(github.issues.values())[0]
            self.assertIn("NullPointerException", issue["title"])
            self.assertIn("<!-- bugsink:B -->", issue["body"])
            self.assertEqual(issue["labels"], ["bug", "ai-ready"])

    def test_ticket_creation_failure_is_audited_and_retried(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=1,
                bugsink_per_day=3,
            )

            class FailOnceGitHub(FakeGitHub):
                attempts = 0

                def create_issue(self, title, body, labels):
                    self.attempts += 1
                    if self.attempts == 1:
                        raise OSError("token=must-not-be-recorded")
                    return super().create_issue(title, body, labels)

            github = FailOnceGitHub()
            audit = FakeAudit()
            state_file = runtime / "bugsink-state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "baseline_complete": True,
                        "baseline_ids": [],
                        "created": {},
                        "seen": [],
                        "day": "2026-12-21",
                        "count": 0,
                    }
                )
            )
            issue = {
                "id": "b",
                "friendly_id": "B",
                "first_seen": "2026-12-21T11:00:00Z",
                "last_seen": "2026-12-21T11:00:00Z",
                "calculated_type": "NullPointerException",
                "transaction": "/api/products",
            }
            monitor = BugsinkMonitor(config, runtime, github, audit)
            saved_states = []
            with (
                patch.object(monitor, "_fetch_issues", return_value=[issue]),
                patch.object(
                    monitor,
                    "_save_state",
                    side_effect=lambda state: saved_states.append(
                        (dict(state.created), set(state.seen))
                    ),
                ),
            ):
                monitor.poll()
                monitor.poll()

            failure = audit.events[0]
            self.assertEqual(failure["action"], "bugsink_ticket_creation_failed")
            self.assertEqual(failure["error_code"], "io_error")
            self.assertEqual(failure["status"], "failed")
            self.assertNotIn("must-not-be-recorded", json.dumps(failure))
            self.assertEqual(saved_states[0], ({}, set()))
            self.assertEqual(saved_states[1], ({"B": 1}, {"B"}))
            self.assertEqual(len(github.issues), 1)

    def test_ticket_creation_failure_records_safe_github_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=1,
                bugsink_per_day=3,
            )
            github = FakeGitHub()
            audit = FakeAudit()
            state_file = runtime / "bugsink-state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "baseline_complete": True,
                        "baseline_ids": [],
                        "created": {},
                        "seen": [],
                        "day": "2026-12-21",
                        "count": 0,
                    }
                )
            )
            issue = {
                "id": "b",
                "friendly_id": "B",
                "first_seen": "2026-12-21T11:00:00Z",
                "last_seen": "2026-12-21T11:00:00Z",
                "calculated_type": "NullPointerException",
                "transaction": "/api/products",
            }
            monitor = BugsinkMonitor(config, runtime, github, audit)
            with (
                patch.object(monitor, "_fetch_issues", return_value=[issue]),
                patch.object(
                    github,
                    "create_issue",
                    side_effect=GitHubError(503),
                ),
                patch.object(monitor, "_save_state"),
            ):
                monitor.poll()

            self.assertEqual(audit.events[0]["error_code"], "github_request_failed")
            self.assertEqual(audit.events[0]["http_status"], 503)
            self.assertEqual(audit.events[0]["status"], "failed")
            self.assertNotIn("created", monitor._load_state().created)

    def test_only_known_business_routes_are_marked_ai_ready(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=10,
                bugsink_per_day=10,
            )
            github = FakeGitHub()
            audit = AuditLogger(runtime / "audit.jsonl")
            state_file = runtime / "bugsink-state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "baseline_complete": True,
                        "baseline_ids": [],
                        "created": {},
                        "seen": [],
                        "day": "2026-12-15",
                        "count": 0,
                    }
                )
            )
            routes = {
                "GET /api/products/{id}": ["bug", "ai-ready"],
                "POST /api/inventory/adjustments": ["bug", "ai-ready"],
                "POST /api/sales": ["bug", "ai-ready"],
                "/api/auth/login": ["bug"],
                "/api/audit-logs": ["bug"],
                "/api/admin/users": ["bug"],
                "GET /api/demo/bugsink/error": ["bug"],
                "/api/products-not-real": ["bug"],
                "unknown": ["bug"],
                "unsafe-path": ["bug"],
            }
            issues = [
                {
                    "id": f"id-{index}",
                    "friendly_id": f"BUG-{index}",
                    "first_seen": f"2026-12-15T11:{index:02}:00Z",
                    "last_seen": f"2026-12-15T11:{index:02}:00Z",
                    "calculated_type": "IllegalStateException",
                    "transaction": route,
                }
                for index, route in enumerate(routes)
            ]

            with patch.object(BugsinkMonitor, "_fetch_issues", return_value=issues):
                monitor = BugsinkMonitor(config, runtime, github, audit)
                monitor.poll()

            actual_labels = {
                issue["body"].split("<!-- bugsink:")[1].split(" -->")[0]:
                issue["labels"]
                for issue in github.issues.values()
            }
            self.assertEqual(actual_labels, {
                f"BUG-{index}": labels
                for index, labels in enumerate(routes.values())
            })

    def test_marker_recovery_prevents_duplicate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=1,
                bugsink_per_day=3,
            )
            github = FakeGitHub()
            github.issues[10] = {
                "number": 10,
                "title": "Existing",
                "body": "Content\n<!-- bugsink:C -->",
                "labels": [],
            }
            audit = AuditLogger(runtime / "audit.jsonl")

            state_file = runtime / "bugsink-state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "baseline_ids": ["A"],
                        "created": {},
                        "seen": ["A"],
                        "day": "2026-12-15",
                        "count": 0,
                    }
                )
            )

            issue = {
                "id": "c",
                "friendly_id": "C",
                "first_seen": "2026-12-15T11:00:00Z",
                "last_seen": "2026-12-15T11:00:00Z",
                "calculated_type": "Error",
                "transaction": "/api/test",
            }

            with patch.object(BugsinkMonitor, "_fetch_issues", return_value=[issue]):
                monitor = BugsinkMonitor(config, runtime, github, audit)
                monitor.poll()

            self.assertEqual(len(github.issues), 1)
            state = json.loads(state_file.read_text())
            self.assertEqual(state["created"], {"C": 10})

    def test_per_cycle_cap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="https://bugsink.example.com",
                bugsink_project_id=1,
                bugsink_per_cycle=1,
                bugsink_per_day=3,
            )
            github = FakeGitHub()
            audit = AuditLogger(runtime / "audit.jsonl")

            state_file = runtime / "bugsink-state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "baseline_ids": ["A"],
                        "created": {},
                        "seen": ["A"],
                        "day": "2026-12-15",
                        "count": 0,
                    }
                )
            )

            issues = [
                {
                    "id": "b",
                    "friendly_id": "B",
                    "first_seen": "2026-12-15T11:00:00Z",
                    "last_seen": "2026-12-15T11:00:00Z",
                    "calculated_type": "Error",
                    "transaction": "/api/test",
                },
                {
                    "id": "c",
                    "friendly_id": "C",
                    "first_seen": "2026-12-15T12:00:00Z",
                    "last_seen": "2026-12-15T12:00:00Z",
                    "calculated_type": "Error",
                    "transaction": "/api/test",
                },
            ]

            with patch.object(BugsinkMonitor, "_fetch_issues", return_value=issues):
                monitor = BugsinkMonitor(config, runtime, github, audit)
                monitor.poll()

            self.assertEqual(len(github.issues), 1)
            state = json.loads(state_file.read_text())
            self.assertEqual(state["count"], 1)

    def test_not_configured_noops(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir)
            config = FactoryConfig(
                repository="test/app",
                bugsink_url="",
                bugsink_project_id=0,
            )
            github = FakeGitHub()
            audit = AuditLogger(runtime / "audit.jsonl")
            monitor = BugsinkMonitor(config, runtime, github, audit)
            monitor.poll()
            self.assertEqual(len(github.issues), 0)


if __name__ == "__main__":
    unittest.main()

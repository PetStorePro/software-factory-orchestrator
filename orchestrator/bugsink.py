"""Read Bugsink issues and normalize them into safe, minimal data for GitHub tickets."""

from dataclasses import dataclass
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .audit_logger import AuditLogger
from .process import FactoryError
from .security import scan_secret


@dataclass(frozen=True)
class BugReport:
    """Hold only the safe fields needed to create a GitHub issue."""

    bugsink_id: str
    exception_type: str
    route: str
    report_url: str
    first_seen: str
    last_seen: str


class BugsinkError(FactoryError):
    """Report a Bugsink request failure with its HTTP status when available."""

    def __init__(self, http_status=None):
        super().__init__("bugsink_request_failed")
        self.http_status = http_status


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def _safe_transaction_route(route):
    if " " in route:
        method, route = route.split(" ", 1)
        if method not in HTTP_METHODS:
            raise FactoryError("unsafe_transaction_route")
    decoded_route = unquote(route)
    if (
        not decoded_route.startswith("/api/")
        or decoded_route.startswith("//")
        or "\\" in decoded_route
        or any(part in (".", "..") for part in decoded_route.split("/"))
        or any(ord(char) < 32 for char in decoded_route)
    ):
        raise FactoryError("unsafe_transaction_route")
    return route


def _origin(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise BugsinkError()
    try:
        port = parsed.port
    except ValueError:
        raise BugsinkError() from None
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme.lower(), parsed.hostname.lower(), port


class BugsinkClient:
    """Read Bugsink issues for a single project using a read-only project token."""

    def __init__(self, base_url, project_id, audit, stop=lambda: False):
        try:
            parsed_base_url = urlsplit(base_url)
            self.origin = _origin(base_url)
        except (TypeError, ValueError):
            raise BugsinkError() from None
        if (
            parsed_base_url.path not in ("", "/")
            or parsed_base_url.query
            or parsed_base_url.fragment
        ):
            raise BugsinkError()
        self.base_url = base_url.rstrip("/")
        self.project_id = project_id
        self.audit = audit
        self.stop = stop
        self.api_path = "/api/canonical/0/issues/"
        self.opener = build_opener(_NoRedirectHandler())

    def _validated_api_url(self, url):
        if not isinstance(url, str):
            raise BugsinkError()
        resolved = urljoin(f"{self.base_url}{self.api_path}", url)
        try:
            parsed = urlsplit(resolved)
            if (
                _origin(resolved) != self.origin
                or parsed.path != self.api_path
                or parsed.fragment
            ):
                raise BugsinkError()
        except (TypeError, ValueError):
            raise BugsinkError() from None
        return resolved

    def issues(self):
        """Fetch all unresolved issues for the configured project, following pagination."""

        results = []
        url = f"{self.base_url}{self.api_path}?project={self.project_id}&state=unresolved&sort=digest_order&order=asc"
        seen_urls = set()
        max_pages = 50

        while url and url not in seen_urls and len(seen_urls) < max_pages:
            url = self._validated_api_url(url)
            seen_urls.add(url)
            self.audit.write(
                actor="orchestrator",
                action="bugsink_request",
                method="GET",
                endpoint=self.api_path,
                status="started",
            )
            try:
                response = self._fetch(url)
                if not isinstance(response, dict):
                    raise BugsinkError()
                issues = response.get("results", [])
                if not isinstance(issues, list):
                    raise BugsinkError()
                results.extend(issues)
                url = response.get("next")
                self.audit.write(
                    actor="orchestrator",
                    action="bugsink_request",
                    method="GET",
                    endpoint=self.api_path,
                    status="success",
                )
            except (
                BugsinkError,
                HTTPError,
                URLError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ) as error:
                self.audit.write(
                    actor="orchestrator",
                    action="bugsink_request",
                    method="GET",
                    endpoint=self.api_path,
                    status="failed",
                )
                status = getattr(error, "code", None) if isinstance(error, HTTPError) else None
                raise BugsinkError(status) from None
        return results

    def _fetch(self, url, timeout=15):
        """Perform a single HTTP GET request with bearer authentication."""

        if self.stop():
            raise FactoryError("shutdown_requested")
        url = self._validated_api_url(url)
        token = os.environ.get("BUGSINK_TOKEN", "")
        if not token:
            raise FactoryError("bugsink_token_missing")
        request = Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
        )
        try:
            with self.opener.open(request, timeout=timeout) as response:
                data = response.read()
                return json.loads(data.decode("utf-8"))
        except HTTPError as error:
            raise error
        except URLError as error:
            raise error
        except (OSError, ValueError) as error:
            raise error


def normalize(base_url, issue):
    """Convert a Bugsink issue response into a safe BugReport, rejecting unsafe content."""

    if not isinstance(issue, dict):
        raise BugsinkError()

    bugsink_id = issue.get("friendly_id") or issue.get("id")
    if not bugsink_id or not isinstance(bugsink_id, str):
        raise BugsinkError()

    exception_type = issue.get("calculated_type") or issue.get("calculated_value") or "Unknown"
    if not isinstance(exception_type, str):
        raise BugsinkError()
    exception_type = exception_type[:120]

    route = issue.get("transaction") or "unknown"
    if not isinstance(route, str):
        raise BugsinkError()
    if route != "unknown":
        try:
            route = _safe_transaction_route(route)
        except FactoryError:
            route = "unsafe-path"
    route = route[:100]

    report_url = f"{base_url.rstrip('/')}/issues/{bugsink_id}/"

    first_seen = issue.get("first_seen") or ""
    last_seen = issue.get("last_seen") or ""
    if not isinstance(first_seen, str) or not isinstance(last_seen, str):
        raise BugsinkError()

    for field in (bugsink_id, exception_type, route, report_url, first_seen, last_seen):
        try:
            scan_secret(field.encode("utf-8"))
        except FactoryError:
            raise BugsinkError()

    return BugReport(
        bugsink_id=bugsink_id,
        exception_type=exception_type,
        route=route,
        report_url=report_url,
        first_seen=first_seen,
        last_seen=last_seen,
    )

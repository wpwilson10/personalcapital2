"""Client for Empower's (Personal Capital) internal API.

Vendored and rewritten from community libraries:
- haochi/personalcapital (MIT) — original reverse-engineering
- traviscook21/personalcapital (MIT) — URL migration fix (Dec 2025)

Changes from upstream:
- Type hints throughout, pyright strict compatible
- JSON session persistence instead of pickle (no arbitrary code execution risk)
- Fixed silent exception bugs (LoginFailedException created but never raised)
- Request timeouts to prevent hangs
- File permissions on session data (chmod 600)
- Cleaned up public API surface
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeGuard, cast

import requests
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar
from urllib3.util.retry import Retry

from personalcapital2.exceptions import (
    EmpowerAPIError,
    EmpowerAuthError,
    EmpowerNetworkError,
    LoginRejectedError,
    TwoFactorRequiredError,
)
from personalcapital2.models import (
    AccountBalance,
    AccountBalancesResult,
    AccountBalancesSummary,
    AccountsResult,
    HoldingsResult,
    NetWorthResult,
    PerformanceResult,
    PortfolioSnapshot,
    QuotesResult,
    SpendingResult,
    TransactionsResult,
    account_balance_from_dict,
    account_from_dict,
    account_performance_summary_from_dict,
    accounts_summary_from_dict,
    benchmark_performance_from_dict,
    category_from_dict,
    holding_from_dict,
    investment_performance_from_dict,
    market_quote_from_dict,
    net_worth_entry_from_dict,
    net_worth_summary_from_dict,
    portfolio_snapshot_from_dict,
    portfolio_vs_benchmark_from_dict,
    spending_summary_from_dict,
    transaction_from_dict,
    transactions_summary_from_dict,
)
from personalcapital2.parsers import (
    extract_categories,
    parse_account_balances,
    parse_account_summaries,
    parse_accounts,
    parse_accounts_summary,
    parse_benchmark_performance,
    parse_holdings,
    parse_holdings_total,
    parse_investment_performance,
    parse_market_quotes,
    parse_net_worth,
    parse_net_worth_summary,
    parse_portfolio_snapshot,
    parse_portfolio_vs_benchmark,
    parse_spending,
    parse_transactions,
    parse_transactions_summary,
)
from personalcapital2.types import TwoFactorMode

log = logging.getLogger(__name__)

BASE_URL = "https://pc-api.empower-retirement.com"
FRONTEND_URL = "https://participant.empower-retirement.com"
API_URL = f"{BASE_URL}/api"
LOGIN_PAGE = f"{BASE_URL}/page/login/goHome"

CSRF_PATTERN = re.compile(r"window\.csrf\s*=\s*'([a-f0-9-]+)'")

DEFAULT_SESSION_DIR = Path("~/.config/personalcapital2").expanduser()
_env_session = os.environ.get("PC2_SESSION_PATH")
DEFAULT_SESSION_PATH = (
    Path(_env_session).expanduser() if _env_session else DEFAULT_SESSION_DIR / "session.json"
)

_AUTH_ERROR_PATTERNS: tuple[str, ...] = (
    "session not authenticated",
    "session expired",
    # Matches both "Session no longer valid" and the real wording, "Session is
    # no longer valid. Please return to the login screen." (issue #4).
    "no longer valid",
)

_AUTH_FAILURE_LEVELS: frozenset[str] = frozenset({"NONE", "MFA_REQUIRED"})


def _is_auth_error(sp_header: dict[str, Any], error_message: str) -> bool:
    """Detect whether an API error indicates an authentication failure.

    Checks the structured ``authLevel`` field first (most reliable), then
    falls back to substring matching against known error message patterns.
    Uses substring matching because the API appends trailing punctuation
    inconsistently (e.g. "Session not authenticated." vs "Session not authenticated").
    """
    auth_level = sp_header.get("authLevel")
    if isinstance(auth_level, str) and auth_level in _AUTH_FAILURE_LEVELS:
        return True
    msg = error_message.lower()
    return any(pattern in msg for pattern in _AUTH_ERROR_PATTERNS)


# This login flow identifies accounts by email address only. Accounts that sign
# in with a username get one of these identifyUser codes. 113 says so outright;
# 207 can also mean the email isn't recognised, so its hint is conditional.
_ISSUE_9 = "https://github.com/wpwilson10/personalcapital2/issues/9"
_USERNAME_ACCOUNT_HINTS: dict[str, str] = {
    "113": (
        "Accounts that sign in with a username instead of an email address "
        f"aren't supported yet: {_ISSUE_9}"
    ),
    "207": (
        "If this account signs in with a username instead of an email address, "
        f"it isn't supported yet: {_ISSUE_9}"
    ),
}

# "Session not authenticated." A stale cached session, which the stale-session
# retry in auth.authenticate() handles, so it is never a LoginRejectedError.
_SESSION_ERROR_CODE = "201"

# Windows controls access with ACLs. Its st_mode always looks world-readable and
# chmod() can't change that, so the session file's mode means nothing there.
_HAS_POSIX_MODES = os.name == "posix"


def _is_json_list(value: object) -> TypeGuard[list[Any]]:
    """Narrow a decoded JSON value to an array."""
    return isinstance(value, list)


def _is_json_object(value: object) -> TypeGuard[dict[str, Any]]:
    """Narrow a decoded JSON value to an object (JSON object keys are always str)."""
    return isinstance(value, dict)


def _nonempty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _header_errors(header: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """``spHeader.errors`` entries that carry a code or a message, as sent."""
    raw = header.get("errors")
    if not _is_json_list(raw):
        return ()
    return tuple(
        e
        for e in raw
        if _is_json_object(e) and (e.get("code") is not None or _nonempty_str(e.get("message")))
    )


def _describe_error(error: dict[str, Any]) -> str:
    code = error.get("code")
    message = _nonempty_str(error.get("message"))
    if code is not None and message:
        return f"{code}: {message}"
    return message or f"code {code}"


def _describe_header(header: dict[str, Any]) -> str:
    """What the server said (errors, redirect URLs) as one line, or "" if nothing."""
    parts = [_describe_error(e) for e in _header_errors(header)]
    for label, key in (("login page", "loginURL"), ("destination", "destinationURL")):
        url = _nonempty_str(header.get(key))
        if url:
            parts.append(f"{label} {url}")
    return "; ".join(parts)


def _is_session_error(error: dict[str, Any]) -> bool:
    message = str(error.get("message") or "").lower()
    return str(error.get("code")) == _SESSION_ERROR_CODE or any(
        p in message for p in _AUTH_ERROR_PATTERNS
    )


def _login_rejection(header: dict[str, Any]) -> LoginRejectedError | None:
    """Build a LoginRejectedError from an identifyUser ``spHeader``, or return None.

    A rejection needs at least one error with a code or message, none of them a
    session error (stale cookies). Otherwise return None: the caller raises a
    plain EmpowerAuthError, so the stale-session retry still applies.
    """
    errors = _header_errors(header)
    if not errors or any(_is_session_error(e) for e in errors):
        return None
    codes = {str(e.get("code")) for e in errors}
    hints = [hint for code, hint in _USERNAME_ACCOUNT_HINTS.items() if code in codes]
    return LoginRejectedError(
        " ".join([f"Empower rejected the sign-in ({_describe_header(header)}).", *hints]),
        errors=errors,
        login_url=_nonempty_str(header.get("loginURL")),
        destination_url=_nonempty_str(header.get("destinationURL")),
    )


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _compute_balances_summary(
    balances: tuple[AccountBalance, ...],
) -> AccountBalancesSummary:
    """Compute a summary from parsed balance data.

    Count of unique accounts, the latest date, and the sum of each account's
    balance on that date, which equals the API's ``aggregateBalance``. Amounts
    owed (credit cards, loans) are positive, so the sum is not net worth.
    """
    if not balances:
        return AccountBalancesSummary(account_count=0, latest_date=None, latest_total=Decimal(0))
    account_ids = {b.user_account_id for b in balances}
    latest_date = max(b.date for b in balances)
    latest_total = sum(
        (b.balance for b in balances if b.date == latest_date),
        Decimal(0),
    )
    return AccountBalancesSummary(
        account_count=len(account_ids),
        latest_date=latest_date,
        latest_total=latest_total,
    )


class EmpowerClient:
    """Client for Empower's internal REST API.

    Usage:
        client = EmpowerClient()
        client.login("email", "password")  # may raise TwoFactorRequired
        data = client.fetch("/newaccount/getAccounts2")
    """

    def __init__(
        self,
        session_path: Path | None = None,
        *,
        timeout: int = 30,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._session = requests.Session()
        self._timeout = timeout

        # Retry transient HTTP errors with exponential backoff.
        # POST is included because Empower uses POST for all endpoints,
        # including read-only data queries. The only non-idempotent POSTs
        # are 2FA challenge endpoints (SMS), but retries are limited
        # to server errors (5xx/429) where the original request likely
        # failed before any side effects.
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "POST"],
        )
        self._session.mount("https://", HTTPAdapter(max_retries=retry))

        # The frontend lives on participant.empower-retirement.com and makes
        # cross-origin requests to pc-api.empower-retirement.com. The API
        # checks Origin/Referer and returns HTML instead of JSON if they
        # don't match the expected frontend domain.
        self._session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Origin": FRONTEND_URL,
                "Referer": f"{FRONTEND_URL}/",
            }
        )
        self._csrf = ""
        self._loaded_from_disk = False
        self._session_path = session_path
        if session_path is not None:
            self.load_session()

    @property
    def has_loaded_session(self) -> bool:
        """True if this client was constructed with usable cached session state.

        Snapshot taken in ``load_session`` — does NOT reflect cookies the
        server set during a later request. ``run_authenticated`` uses this
        to distinguish "session went stale on the server" (cookies/CSRF
        were loaded from disk, server rejected them) from "session file was
        empty/malformed" (nothing ever loaded, request was unauthenticated
        from the start) for accurate recovery logging.
        """
        return self._loaded_from_disk

    # --- Authentication ---

    def login(self, username: str, password: str) -> None:
        """Authenticate with Empower.

        Raises:
            TwoFactorRequired: if 2FA is needed before password auth.
            LoginRejectedError: if Empower rejects the username or password and says why.
            EmpowerAuthError: if login fails for any other reason.
        """
        if self._session_path:
            self.load_session()

        csrf = self._extract_csrf()
        if csrf is None:
            raise EmpowerAuthError("Failed to extract CSRF token from login page")

        header = self._identify_user(username, csrf)
        new_csrf = _nonempty_str(header.get("csrf"))
        auth_level = _nonempty_str(header.get("authLevel"))
        if new_csrf is None or auth_level is None or auth_level == "NONE":
            rejection = _login_rejection(header)
            if rejection is not None:
                raise rejection
            details = _describe_header(header)
            said = f" Empower said: {details}." if details else ""
            if auth_level == "NONE":
                raise EmpowerAuthError(
                    "identifyUser returned authLevel=NONE — account may be rate-limited "
                    f"or credentials are invalid. Wait a few minutes and retry.{said}"
                )
            raise EmpowerAuthError(
                f"Failed to identify user — no CSRF or auth level returned.{said}"
            )

        self._csrf = new_csrf

        if auth_level not in ("USER_REMEMBERED", "SESSION_AUTHENTICATED"):
            raise TwoFactorRequiredError()

        self._authenticate_password(password)

    def send_2fa_challenge(self, mode: TwoFactorMode) -> None:
        """Send a 2FA challenge (SMS) without completing the flow."""
        self._send_2fa_challenge(mode)

    def verify_2fa_and_login(self, mode: TwoFactorMode, code: str, password: str) -> None:
        """Verify 2FA code and authenticate with password."""
        self._verify_2fa_code(mode, code)
        self._authenticate_password(password)

    # --- Convenience Methods ---

    def get_accounts(self) -> AccountsResult:
        """Fetch all linked accounts with aggregate summary."""
        response = self.fetch("/newaccount/getAccounts2")
        rows = parse_accounts(response)
        summary_dict = parse_accounts_summary(response)
        return AccountsResult(
            accounts=tuple(account_from_dict(r) for r in rows),
            summary=accounts_summary_from_dict(summary_dict),
        )

    def get_transactions(self, start: date, end: date) -> TransactionsResult:
        """Fetch transactions within a date range with categories and summary."""
        response = self.fetch(
            "/transaction/getUserTransactions",
            {
                "sort_cols": "transactionTime",
                "sort_rev": "true",
                "page": "0",
                "rows_per_page": "-1",
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "component": "DATAGRID",
            },
        )
        txn_rows = parse_transactions(response)
        cat_rows = extract_categories(response)
        summary_dict = parse_transactions_summary(response)
        return TransactionsResult(
            transactions=tuple(transaction_from_dict(r) for r in txn_rows),
            categories=tuple(category_from_dict(r) for r in cat_rows),
            summary=transactions_summary_from_dict(summary_dict),
        )

    def get_holdings(self) -> HoldingsResult:
        """Fetch current investment holdings with total value."""
        response = self.fetch(
            "/invest/getHoldings",
            {
                "userAccountIds": "[]",
                "classificationStyles": '["none"]',
                "consolidateMultipleAccounts": "false",
            },
        )
        today = date.today().isoformat()
        rows = parse_holdings(response, snapshot_date=today)
        total = parse_holdings_total(response)
        return HoldingsResult(
            holdings=tuple(holding_from_dict(r) for r in rows),
            total_value=total,
        )

    def get_net_worth(self, start: date, end: date) -> NetWorthResult:
        """Fetch daily net worth history with change summary."""
        response = self.fetch(
            "/account/getHistories",
            {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "interval": "DAY",
                "types": '["networth"]',
                "includeNetworthCategoryDetails": "true",
            },
        )
        rows = parse_net_worth(response)
        summary_dict = parse_net_worth_summary(response)
        return NetWorthResult(
            entries=tuple(net_worth_entry_from_dict(r) for r in rows),
            summary=net_worth_summary_from_dict(summary_dict),
        )

    def get_account_balances(self, start: date, end: date) -> AccountBalancesResult:
        """Fetch daily account balance history for a date range."""
        response = self.fetch(
            "/account/getHistories",
            {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "interval": "DAY",
                # "balances" alone returns only investment accounts; with
                # "networth" Empower includes bank and credit-card accounts too.
                "types": '["balances","networth"]',
                "includeNetworthCategoryDetails": "true",
            },
        )
        rows = parse_account_balances(response)
        balances = tuple(account_balance_from_dict(r) for r in rows)
        summary = _compute_balances_summary(balances)
        return AccountBalancesResult(
            balances=balances,
            summary=summary,
        )

    def get_performance(self, start: date, end: date, account_ids: list[int]) -> PerformanceResult:
        """Fetch investment performance, benchmarks, and account summaries.

        Args:
            start: Start date for the performance window.
            end: End date for the performance window.
            account_ids: List of investment account userAccountIds. Use
                get_holdings() to discover these — get_accounts() may not
                list all accounts that have holdings.
        """
        response = self.fetch(
            "/account/getPerformanceHistories",
            {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "interval": "DAY",
                "requireBenchmark": "true",
                "userAccountIds": json.dumps(account_ids),
            },
        )
        inv_rows = parse_investment_performance(response)
        bench_rows = parse_benchmark_performance(response)
        summary_rows = parse_account_summaries(response)
        return PerformanceResult(
            investments=tuple(investment_performance_from_dict(r) for r in inv_rows),
            benchmarks=tuple(benchmark_performance_from_dict(r) for r in bench_rows),
            account_summaries=tuple(account_performance_summary_from_dict(r) for r in summary_rows),
        )

    def get_quotes(self, start: date, end: date) -> QuotesResult:
        """Fetch portfolio vs benchmark history, snapshot, and market quotes."""
        response = self.fetch(
            "/invest/getQuotes",
            {
                "userAccountIds": "[]",
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "intervalType": "DAY",
                "includeHistory": "true",
                "includeYOUHistory": "true",
            },
        )
        pvb_rows = parse_portfolio_vs_benchmark(response)
        snapshot_dict = parse_portfolio_snapshot(response)
        quote_rows = parse_market_quotes(response)
        snapshot = (
            portfolio_snapshot_from_dict(snapshot_dict)
            if snapshot_dict
            else PortfolioSnapshot(last=Decimal(0), change=Decimal(0), percent_change=Decimal(0))
        )
        return QuotesResult(
            portfolio_vs_benchmark=tuple(portfolio_vs_benchmark_from_dict(r) for r in pvb_rows),
            snapshot=snapshot,
            market_quotes=tuple(market_quote_from_dict(r) for r in quote_rows),
        )

    _VALID_SPENDING_INTERVALS = frozenset({"MONTH", "WEEK", "YEAR"})

    def get_spending(self, start: date, end: date, interval: str = "MONTH") -> SpendingResult:
        """Fetch current spending summary.

        Note: the Empower API ignores the date range and interval parameters,
        always returning current-period spending for all three interval types
        (MONTH, WEEK, YEAR).

        Args:
            start: Start date (sent to API but not observed to filter results).
            end: End date (sent to API but not observed to filter results).
            interval: Interval type — MONTH, WEEK, or YEAR (sent to API but
                all three intervals are always returned).

        Raises:
            ValueError: If interval is not MONTH, WEEK, or YEAR.
        """
        if interval not in self._VALID_SPENDING_INTERVALS:
            raise ValueError(f"Invalid interval {interval!r} — must be one of: MONTH, WEEK, YEAR")
        response = self.fetch(
            "/account/getUserSpending",
            {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "intervalType": interval,
            },
        )
        rows = parse_spending(response)
        return SpendingResult(
            intervals=tuple(spending_summary_from_dict(r) for r in rows),
        )

    # --- Data Fetching ---

    def fetch(self, endpoint: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Fetch data from an API endpoint. Returns the parsed JSON response."""
        payload: dict[str, Any] = {
            "lastServerChangeId": "-1",
            "csrf": self._csrf,
            "apiClient": "WEB",
        }
        if data is not None:
            payload.update(data)

        response = self._request(
            "POST",
            f"{API_URL}{endpoint}",
            data=payload,
        )
        response.raise_for_status()

        result = self._parse_json(response, endpoint)

        # Validate API-level success (HTTP 200 doesn't guarantee success)
        sp_header = result.get("spHeader", {})
        if sp_header.get("success") is False:
            errors = sp_header.get("errors", [])
            msg = errors[0].get("message", "Unknown API error") if errors else "Unknown API error"
            if _is_auth_error(sp_header, msg):
                raise EmpowerAuthError(f"{endpoint}: {msg}")
            raise EmpowerAPIError(f"{endpoint}: {msg}")

        # Update CSRF if rotated
        if "csrf" in sp_header:
            self._csrf = sp_header["csrf"]

        return result

    # --- Session Persistence ---

    def save_session(self, path: Path | None = None) -> None:
        """Save session cookies and CSRF token to a JSON file.

        On POSIX the file is readable only by its owner (mode 600). On Windows
        it gets the permissions of the folder it is in.

        Persists each cookie's ``domain``/``path``/``expires`` (not just
        name=value). Dropping the domain — as a plain ``{name: value}`` dump
        does — makes a reloaded cookie domain-less, so it no longer collides
        with the fresh cookie the server sets on the next login: both end up in
        the jar and the stale one shadows the fresh one, which the server
        rejects ("Session not authenticated"). Preserving the domain lets the
        next login's Set-Cookie overwrite the stale cookie by key.

        Uses atomic write (write to an owner-only temp file, then replace) to
        prevent corrupt or world-readable session files on crash.
        """
        target = path or self._session_path
        if target is None:
            raise ValueError("No session path configured")

        target.parent.mkdir(parents=True, exist_ok=True)

        cookies: list[dict[str, Any]] = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "expires": c.expires,
                "secure": c.secure,
            }
            for c in self._session.cookies
        ]
        session_data: dict[str, Any] = {
            "version": 2,
            "csrf": self._csrf,
            "cookies": cookies,
        }

        # Atomic write: temp file, then replace. The temp file is created with mode
        # 600, so its contents are never readable by others, even briefly.
        tmp = target.with_suffix(".tmp")
        try:
            tmp.unlink(missing_ok=True)  # a leftover file would keep its old mode
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(session_data))
            tmp.replace(target)  # unlike rename(), also overwrites on Windows
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        log.info("Session saved to %s", target)

    def load_session(self) -> None:
        """Reload session (CSRF token + cookies) from disk.

        No-op if no session path is configured or the file doesn't exist.
        On POSIX, rejects files with insecure permissions (group/world-readable).

        Useful for long-running processes (e.g. MCP servers) that need to
        pick up a fresh session after the user re-authenticates.
        """
        if self._session_path is None or not self._session_path.exists():
            return

        # Verify permissions before loading — reject world/group-readable session files
        file_mode = self._session_path.stat().st_mode
        if _HAS_POSIX_MODES and file_mode & 0o077:
            log.warning(
                "Session file %s has insecure permissions (%o) — skipping load. Run: chmod 600 %s",
                self._session_path,
                file_mode & 0o777,
                self._session_path,
            )
            return

        try:
            data = json.loads(self._session_path.read_text())
            csrf = data.get("csrf", "")
            cookies = data.get("cookies")
            if not csrf and not cookies:
                # An empty/malformed session file silently produced an unauthenticated
                # client that later failed with a confusing "Session is no longer valid".
                # Surface the real cause now and skip populating in-memory state — the
                # next save_session() will overwrite the file.
                log.warning(
                    "Session file %s is empty or malformed; ignoring (run `pc2 login` to refresh)",
                    self._session_path,
                )
                return
            if not isinstance(cookies, list):
                # Pre-0.4.0 format stored cookies as a domain-less {name: value}
                # dict. Reloading those caused stale cookies to shadow fresh ones
                # ("Session not authenticated"). The session file is a disposable
                # cache, so don't resurrect them — ignore and re-authenticate. The
                # next save_session() rewrites the file in the current format.
                log.info(
                    "Session file %s uses an old format; re-authenticating",
                    self._session_path,
                )
                return
            jar = RequestsCookieJar()
            # json.loads returns Any; isinstance() above narrows it to a list
            # with Unknown elements, so name the entry type explicitly. The
            # individual reads below are validated at runtime by the except clause.
            for c in cast("list[dict[str, Any]]", cookies):
                # requests' RequestsCookieJar.set stub types **kwargs as Unknown.
                jar.set(  # type: ignore[reportUnknownMemberType]
                    c["name"],
                    c["value"],
                    domain=c.get("domain", ""),
                    path=c.get("path", "/"),
                    expires=c.get("expires"),
                    secure=c.get("secure", False),
                )
            self._csrf = csrf
            # Assign (replace) rather than merge: mcp_server._get_client reloads on
            # every call and relies on a stale-cookie-free jar after re-auth.
            self._session.cookies = jar
            self._loaded_from_disk = True
            log.info("Loaded session from %s", self._session_path)
        except (json.JSONDecodeError, KeyError, ValueError, AttributeError, TypeError) as err:
            log.warning("Could not load session: %s", err)

    # --- Private Methods ---

    def _parse_json(self, response: requests.Response, context: str) -> dict[str, Any]:
        """Parse JSON from a response, raising a clear error on non-JSON (e.g. HTML)."""
        try:
            raw: object = response.json()
        except json.JSONDecodeError as exc:
            body_preview = response.text[:200]
            raise EmpowerAPIError(
                f"{context}: expected JSON response, got: {body_preview}"
            ) from exc
        if not isinstance(raw, dict):
            raise EmpowerAPIError(f"{context}: expected JSON object, got {type(raw).__name__}")
        # response.json() returns Any; isinstance narrows to dict[Unknown, Unknown]
        # which pyright strict can't assign to dict[str, Any] without a cast
        result: dict[str, Any] = raw  # type: ignore[reportUnknownVariableType] — validated by isinstance above
        return result

    def _request(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> requests.Response:
        """Send an HTTP request, wrapping transport errors as EmpowerNetworkError.

        Catches connection/timeout/DNS failures (RequestException) but lets
        HTTPError propagate untouched. HTTPError is only raised by
        raise_for_status(), never by .request() itself, so the explicit carve-out
        is defensive — callers that need raise_for_status() or custom
        status-code handling stay in control.
        """
        try:
            return self._session.request(method, url, timeout=self._timeout, **kwargs)
        except requests.HTTPError:
            raise
        except requests.RequestException as exc:
            raise EmpowerNetworkError(f"Request to {url} failed: {exc}") from exc

    def _extract_csrf(self) -> str | None:
        """Fetch the login page and extract the CSRF token."""
        response = self._request("GET", LOGIN_PAGE)
        match = CSRF_PATTERN.search(response.text)
        if match:
            return match.group(1)
        log.warning("CSRF pattern not found in login page response")
        return None

    def _identify_user(self, username: str, csrf: str) -> dict[str, Any]:
        """Send the username; return the response's ``spHeader`` ({} if absent)."""
        data = {
            "username": username,
            "csrf": csrf,
            "apiClient": "WEB",
            "bindDevice": "false",
            "skipLinkAccount": "false",
            "redirectTo": "",
            "skipFirstUse": "",
            "referrerId": "",
        }

        response = self._request(
            "POST",
            f"{API_URL}/login/identifyUser",
            data=data,
        )
        if response.status_code >= 400:
            log.error("identifyUser returned HTTP %d", response.status_code)
            raise EmpowerAuthError(f"identifyUser failed with HTTP {response.status_code}")
        if response.status_code != 200:
            log.warning("identifyUser returned unexpected HTTP %d", response.status_code)
            return {}

        result = self._parse_json(response, "identifyUser")
        raw_header = result.get("spHeader")
        header: dict[str, Any] = raw_header if _is_json_object(raw_header) else {}
        log.info(
            "identifyUser: authLevel=%s, success=%s, errors=%s, loginURL=%s, destinationURL=%s",
            header.get("authLevel"),
            header.get("success"),
            header.get("errors"),
            header.get("loginURL"),
            header.get("destinationURL"),
        )
        return header

    def _authenticate_password(self, password: str) -> None:
        """Submit password. Raises on failure or if MFA is still required."""
        data = {
            "bindDevice": "true",
            "deviceName": "",
            "redirectTo": "",
            "skipFirstUse": "",
            "skipLinkAccount": "false",
            "referrerId": "",
            "passwd": password,
            "apiClient": "WEB",
            "csrf": self._csrf,
        }

        try:
            response = self._request(
                "POST",
                f"{API_URL}/credential/authenticatePassword",
                data=data,
            )
        finally:
            # Clear password from the dict so it doesn't appear in tracebacks
            data.pop("passwd", None)
        response.raise_for_status()

        result = self._parse_json(response, "authenticatePassword")
        header = result.get("spHeader", {})

        if header.get("success") is False:
            # A wrong password ("Incorrect password entered.") is a rejection:
            # retrying can't help. Session errors here (stale cookies, issue #4)
            # stay plain EmpowerAuthError so the stale-session retry applies.
            rejection = _login_rejection(header)
            if rejection is not None:
                raise rejection
            errors = header.get("errors", [])
            msg = errors[0].get("message", "Unknown error") if errors else "Unknown error"
            raise EmpowerAuthError(f"Password auth failed: {msg}")

        auth_level = header.get("authLevel")
        log.info(
            "authenticatePassword: authLevel=%s, success=%s",
            auth_level,
            header.get("success"),
        )

        if auth_level != "SESSION_AUTHENTICATED":
            raise TwoFactorRequiredError()

        # Update CSRF if the server rotated it
        if "csrf" in header:
            self._csrf = header["csrf"]

    def _send_2fa_challenge(self, mode: TwoFactorMode) -> None:
        """Request a 2FA code via SMS."""
        endpoints = {
            TwoFactorMode.SMS: "/credential/challengeSms",
        }
        challenge_types = {
            TwoFactorMode.SMS: "challengeSMS",
        }
        data = {
            "challengeReason": "DEVICE_AUTH",
            "challengeMethod": "OP",
            "challengeType": challenge_types[mode],
            "apiClient": "WEB",
            "bindDevice": "false",
            "csrf": self._csrf,
        }
        response = self._request(
            "POST",
            f"{API_URL}{endpoints[mode]}",
            data=data,
        )
        response.raise_for_status()

        result = self._parse_json(response, f"2FA challenge ({mode.value})")
        header = result.get("spHeader", {})
        if header.get("success") is False:
            errors = header.get("errors", [])
            log.warning(
                "2FA challenge response: authLevel=%s, errors=%s", header.get("authLevel"), errors
            )
            msg = (
                errors[0].get("message", "2FA challenge failed")
                if errors
                else "2FA challenge failed"
            )
            raise EmpowerAuthError(f"2FA challenge failed: {msg}")

        # Update CSRF if rotated during 2FA flow
        if "csrf" in header:
            self._csrf = header["csrf"]

    def _verify_2fa_code(self, mode: TwoFactorMode, code: str) -> None:
        """Submit the 2FA verification code."""
        endpoints = {
            TwoFactorMode.SMS: "/credential/authenticateSms",
        }
        data = {
            "challengeReason": "DEVICE_AUTH",
            "challengeMethod": "OP",
            "apiClient": "WEB",
            "bindDevice": "false",
            "code": code,
            "csrf": self._csrf,
        }
        response = self._request(
            "POST",
            f"{API_URL}{endpoints[mode]}",
            data=data,
        )
        response.raise_for_status()

        result = self._parse_json(response, f"2FA verify ({mode.value})")
        header = result.get("spHeader", {})
        if header.get("success") is False:
            errors = header.get("errors", [])
            msg = (
                errors[0].get("message", "2FA verification failed")
                if errors
                else "2FA verification failed"
            )
            raise EmpowerAuthError(f"2FA verification failed: {msg}")

        # Update CSRF if rotated during 2FA flow
        if "csrf" in header:
            self._csrf = header["csrf"]

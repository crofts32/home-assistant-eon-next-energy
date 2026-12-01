"""Minimal read-only client for the private E.ON Next Kraken API."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
from zoneinfo import ZoneInfo
import json
from typing import Any

from aiohttp import (
    ClientError,
    ClientResponseError,
    ClientSession,
    ClientTimeout,
    ContentTypeError,
)

from .const import API_URL, AUTH_AUTH0, AUTH_KRAKEN, AUTH0_CLIENT_ID, AUTH0_TOKEN_URL

_LOGGER = logging.getLogger(__name__)

# E.ON returns consumption in no stable order, so paging through half-hours
# serves some readings twice and skips others. Extra passes recover most of
# them; daily totals (one page, so complete) fill whatever is still missing.
HALF_HOUR_PASSES = 3
# Daily totals exceed one 100-row page beyond ~100 days of history, and are
# paged in the same unstable order, so they get extra passes too.
DAILY_PASSES = 5


class EonNextError(Exception):
    """Base E.ON Next client error."""


class EonNextAuthenticationError(EonNextError):
    """Authentication or token refresh failed."""


class EonNextConnectionError(EonNextError):
    """The service could not be reached."""


class EonNextAccountMismatchError(EonNextAuthenticationError):
    """The imported browser credential belongs to another account user."""


class EonNextApiError(EonNextError):
    """The API returned an unexpected response."""


@dataclass(frozen=True, slots=True)
class EonTokens:
    """Short-lived access token and rotating refresh token."""

    access_token: str
    refresh_token: str
    access_expires_at: int | None
    refresh_expires_at: int | None


@dataclass(frozen=True, slots=True)
class EonMeter:
    """A meter required for consumption queries."""

    account_number: str
    meter_id: str
    fuel: str
    unit: str


@dataclass(frozen=True, slots=True)
class EonInterval:
    """A consumption interval returned by E.ON."""

    start: datetime
    end: datetime
    value: Decimal


LOGIN_MUTATION = """
mutation Login($input: ObtainJSONWebTokenInput!) {
  obtainKrakenToken(input: $input) {
    payload
    refreshExpiresIn
    refreshToken
    token
  }
}
"""

ACCOUNTS_QUERY = """
query Accounts {
  viewer { accounts { ... on AccountType { number } } }
}
"""

METERS_QUERY = """
query Meters($accountNumber: String!) {
  properties(accountNumber: $accountNumber) {
    electricityMeterPoints {
      direction
      meters(includeInactive: false) { id consumptionUnits }
    }
    gasMeterPoints {
      meters(includeInactive: false) { id consumptionUnits }
    }
  }
}
"""


def _consumption_query(fuel: str, grouping: str = "HALF_HOUR") -> str:
    agreements = (
        "electricityAgreements" if fuel == "electricity" else "gasAgreements"
    )
    return f"""
query Consumption($accountNumber: String!, $startAt: DateTime!, $after: String) {{
  account(accountNumber: $accountNumber) {{
    {agreements}(active: true) {{
      meterPoint {{
        meters(includeInactive: false) {{
          id
          consumptionUnits
          consumption(
            startAt: $startAt
            grouping: {grouping}
            timezone: "Europe/London"
            first: 100
            after: $after
          ) {{
            edges {{ node {{ startAt endAt value }} }}
            pageInfo {{ hasNextPage endCursor }}
          }}
        }}
      }}
    }}
  }}
}}
"""

_AUTH_ERROR_CODES = {
    "KT-CT-1120",  # Token expired.
    "KT-CT-1121",  # Invalid token type.
    "KT-CT-1134",  # Invalid authentication input.
    "KT-CT-1135",  # Invalid authentication input.
    "KT-CT-1138",  # Credentials rejected.
}


def _graphql_error_codes(errors: Any) -> set[str]:
    """Extract non-sensitive Kraken error codes without retaining messages."""
    codes: set[str] = set()
    if not isinstance(errors, list):
        return codes
    for error in errors:
        if not isinstance(error, dict):
            continue
        extensions = error.get("extensions")
        if not isinstance(extensions, dict):
            continue
        for key in ("errorCode", "error_code", "code"):
            value = extensions.get(key)
            if isinstance(value, str):
                codes.add(value)
    return codes


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise EonNextApiError("E.ON returned a timestamp without a timezone")
    return parsed


HALF_HOUR = timedelta(minutes=30)


def _floor_half_hour(value: datetime) -> datetime:
    value = value.astimezone(UTC)
    return value.replace(minute=0 if value.minute < 30 else 30, second=0, microsecond=0)


def covered_half_hours(intervals: list["EonInterval"]) -> set[datetime]:
    """Half-hour slots touched by any reading, using each reading's full span."""
    covered: set[datetime] = set()
    for item in intervals:
        end = item.end.astimezone(UTC)
        slot = _floor_half_hour(item.start)
        while slot < end:
            covered.add(slot)
            slot += HALF_HOUR
    return covered


def missing_half_hours(intervals: list["EonInterval"], start: datetime) -> list[datetime]:
    """Half-hour slots between start and the end of the newest reading that no reading covers."""
    if not intervals:
        return []
    covered = covered_half_hours(intervals)
    slot = _floor_half_hour(start)
    end = max(item.end for item in intervals).astimezone(UTC)
    missing: list[datetime] = []
    while slot < end:
        if slot not in covered:
            missing.append(slot)
        slot += HALF_HOUR
    return missing


def _value_within(item: "EonInterval", start: datetime, end: datetime) -> Decimal:
    """Portion of a reading that falls inside [start, end), by time overlap."""
    total = (item.end - item.start).total_seconds()
    overlap = (min(item.end, end) - max(item.start, start)).total_seconds()
    if total <= 0 or overlap <= 0:
        return Decimal("0")
    return item.value * Decimal(str(overlap)) / Decimal(str(total))


def fill_from_daily_totals(
    intervals: list["EonInterval"],
    daily: list["EonInterval"],
    start: datetime,
) -> tuple[list["EonInterval"], Decimal]:
    """Spread each day's unserved usage evenly over its uncovered half-hours.

    A day is treated as complete when a later daily bucket exists, so gaps at
    the end of a finished day (or a finished day with no half-hours at all)
    are filled. The newest day may still be accumulating, so it is only filled
    up to the end of the newest half-hour reading. Received readings are
    apportioned to days by time overlap, so a reading crossing midnight is
    never counted twice, and slots inside a received reading's span are never
    treated as missing. Days that begin before ``start`` are skipped.
    """
    if not intervals or not daily:
        return [], Decimal("0")
    covered = covered_half_hours(intervals)
    latest_end = max(item.end for item in intervals).astimezone(UTC)
    window_start = start.astimezone(UTC)
    ordered = sorted(daily, key=lambda item: item.start)
    filled: list[EonInterval] = []
    added = Decimal("0")
    for index, day in enumerate(ordered):
        day_start = day.start.astimezone(UTC)
        day_end = day.end.astimezone(UTC)
        if day_start < window_start or day_end <= day_start:
            continue
        horizon = day_end if index < len(ordered) - 1 else min(day_end, latest_end)
        slots: list[datetime] = []
        slot = day_start
        while slot < horizon:
            if slot not in covered:
                slots.append(slot)
            slot += HALF_HOUR
        if not slots:
            continue
        received = sum(
            (_value_within(item, day_start, day_end) for item in intervals),
            Decimal("0"),
        )
        shortfall = day.value - received
        if shortfall <= 0:
            continue
        share = shortfall / len(slots)
        for slot in slots:
            filled.append(EonInterval(slot, slot + HALF_HOUR, share))
        added += shortfall
    return filled, added


def missing_days(daily: list["EonInterval"], start: datetime) -> list[datetime]:
    """Local days between start and the newest daily bucket with no bucket."""
    if not daily:
        return []
    london = ZoneInfo("Europe/London")
    have = {item.start.astimezone(london).date() for item in daily}
    day = start.astimezone(london).date()
    last = max(item.start for item in daily).astimezone(london).date()
    missing: list[datetime] = []
    while day <= last:
        if day not in have:
            missing.append(datetime(day.year, day.month, day.day, tzinfo=london))
        day += timedelta(days=1)
    return missing


def summarise_coverage(
    intervals: list["EonInterval"], start: datetime
) -> dict[str, Any]:
    """Describe how completely a download covers the requested period.

    Returns only counts and timestamps, never account or meter identifiers.
    """
    if not intervals:
        return {"readings": 0}
    ordered = sorted(intervals, key=lambda item: item.start)
    durations = Counter(
        int((item.end - item.start).total_seconds() // 60) for item in ordered
    )
    starts = {item.start for item in ordered}
    first = min(start, ordered[0].start)
    last = ordered[-1].start
    expected = 0
    missing: list[datetime] = []
    slot = first
    while slot <= last:
        expected += 1
        if slot not in starts:
            missing.append(slot)
        slot += timedelta(minutes=30)
    # Collapse missing slots into ranges for a compact log line.
    ranges: list[str] = []
    run_start = run_end = None
    for slot in missing:
        if run_end is not None and slot - run_end == timedelta(minutes=30):
            run_end = slot
            continue
        if run_start is not None:
            ranges.append(f"{run_start:%d %b %H:%M}-{run_end + timedelta(minutes=30):%H:%M}")
        run_start = run_end = slot
    if run_start is not None:
        ranges.append(f"{run_start:%d %b %H:%M}-{run_end + timedelta(minutes=30):%H:%M}")
    return {
        "readings": len(ordered),
        "expected_slots": expected,
        "missing_slots": len(missing),
        "durations_min": dict(durations),
        "first": ordered[0].start.isoformat(),
        "last": ordered[-1].end.isoformat(),
        "zero_readings": sum(1 for item in ordered if not item.value),
        "missing_ranges": ranges,
    }


class EonNextClient:
    """Read-only E.ON client. It intentionally exposes no mutation except login."""

    def __init__(
        self, session: ClientSession, refresh_token: str | None = None, *,
        auth_provider: str = AUTH_KRAKEN, expected_email: str | None = None,
    ) -> None:
        if auth_provider not in (AUTH_KRAKEN, AUTH_AUTH0):
            raise EonNextApiError("Unknown E.ON authentication provider")
        self._session = session
        self._refresh_token = refresh_token
        self._access_token: str | None = None
        self._auth_provider = auth_provider
        self._expected_email = expected_email

    @property
    def refresh_token(self) -> str | None:
        """Return the most recently issued refresh token."""
        return self._refresh_token

    async def _request(
        self,
        operation: str,
        query: str,
        variables: dict[str, Any],
        *,
        authenticated: bool = True,
        authentication_request: bool = False,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if authenticated:
            if not self._access_token:
                raise EonNextAuthenticationError("No E.ON access token is available")
            headers["Authorization"] = (
                self._access_token if self._auth_provider == AUTH_AUTH0
                else f"JWT {self._access_token}"
            )

        try:
            async with self._session.post(
                API_URL,
                json={
                    "operationName": operation,
                    "query": query,
                    "variables": variables,
                },
                headers=headers,
                timeout=ClientTimeout(total=30),
            ) as response:
                if response.status == 400:
                    # Log only Kraken error codes: validation messages can echo
                    # submitted values such as tokens or account numbers.
                    try:
                        detail = await response.json()
                    except Exception:  # noqa: BLE001 - diagnostics only
                        detail = None
                    codes = _graphql_error_codes(
                        detail.get("errors") if isinstance(detail, dict) else None
                    )
                    _LOGGER.warning(
                        "E.ON %s returned HTTP 400 (error codes: %s)",
                        operation,
                        ", ".join(sorted(codes)) or "none",
                    )
                response.raise_for_status()
                body = await response.json()
        except ContentTypeError as err:
            raise EonNextApiError("E.ON returned an invalid response") from err
        except ClientResponseError as err:
            if err.status in (401, 403):
                raise EonNextAuthenticationError("E.ON authentication failed") from err
            if err.status == 429 or 500 <= err.status < 600:
                raise EonNextConnectionError("E.ON is temporarily unavailable") from err
            raise EonNextApiError(f"E.ON returned HTTP {err.status}") from err
        except (ClientError, TimeoutError) as err:
            raise EonNextConnectionError("Could not connect to E.ON") from err
        except (TypeError, ValueError) as err:
            raise EonNextApiError("E.ON returned an invalid response") from err

        if not isinstance(body, dict):
            raise EonNextApiError("E.ON returned an invalid response")
        errors = body.get("errors")
        if errors:
            error_codes = _graphql_error_codes(errors)
            if authentication_request and (error_codes & _AUTH_ERROR_CODES):
                raise EonNextAuthenticationError("E.ON authentication failed")
            _LOGGER.warning(
                "E.ON GraphQL operation %s failed with error codes: %s",
                operation,
                ", ".join(sorted(error_codes)) or "unclassified",
            )
            raise EonNextApiError("E.ON rejected a read-only data request")
        data = body.get("data")
        if not isinstance(data, dict):
            raise EonNextApiError("E.ON returned no data")
        return data

    async def async_login(self, email: str, password: str) -> EonTokens:
        """Exchange credentials for tokens. The caller must discard the password."""
        return await self._async_obtain_token({"email": email, "password": password})

    async def async_refresh_access_token(self) -> EonTokens:
        """Use the stored refresh token to obtain a new access token."""
        if not self._refresh_token:
            raise EonNextAuthenticationError("No E.ON refresh token is available")
        if self._auth_provider == AUTH_AUTH0:
            return await self._async_refresh_auth0()
        return await self._async_obtain_token({"refreshToken": self._refresh_token})

    async def _async_refresh_auth0(self) -> EonTokens:
        """Renew a dedicated browser login without storing a password.

        E.ON's web client uses the returned ID token, not the OAuth access token,
        for Kraken queries. Never log response bodies or credential values.
        """
        try:
            async with self._session.post(
                AUTH0_TOKEN_URL,
                json={
                    "grant_type": "refresh_token", "client_id": AUTH0_CLIENT_ID,
                    "refresh_token": self._refresh_token,
                },
                timeout=ClientTimeout(total=30),
            ) as response:
                if response.status == 429 or response.status >= 500:
                    raise EonNextConnectionError("E.ON sign-in is temporarily unavailable")
                if response.status in (400, 401, 403):
                    raise EonNextAuthenticationError("E.ON browser sign-in must be renewed")
                response.raise_for_status()
                body = await response.json()
        except ContentTypeError as err:
            raise EonNextApiError("E.ON sign-in returned an invalid response") from err
        except ClientResponseError as err:
            raise EonNextApiError("E.ON sign-in returned an unexpected HTTP status") from err
        except (ClientError, TimeoutError) as err:
            raise EonNextConnectionError("Could not connect to E.ON sign-in") from err
        except (TypeError, ValueError) as err:
            raise EonNextApiError("E.ON sign-in returned an invalid response") from err
        if not isinstance(body, dict) or not isinstance(body.get("id_token"), str):
            raise EonNextApiError("E.ON sign-in did not return an ID token")
        id_token = body["id_token"]
        try:
            segment = id_token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
            audiences = claims.get("aud", [])
            audiences = [audiences] if isinstance(audiences, str) else audiences
            if claims.get("iss") != "https://auth.eonnext.com/" or AUTH0_CLIENT_ID not in audiences:
                raise ValueError("Unexpected issuer or audience")
        except (IndexError, TypeError, ValueError, AttributeError) as err:
            raise EonNextApiError("E.ON sign-in returned malformed ID-token claims") from err
        # The credential is returned directly by the fixed HTTPS Auth0 endpoint.
        # These claims bind the account identity; Kraken verifies the token on use.
        if self._expected_email and (
            str(claims.get("email", "")).strip().casefold()
            != self._expected_email.strip().casefold()
        ):
            raise EonNextAccountMismatchError("E.ON browser sign-in belongs to another user")
        refresh = body.get("refresh_token", self._refresh_token)
        if not isinstance(refresh, str) or not refresh:
            raise EonNextApiError("E.ON sign-in did not return a valid refresh token")
        tokens = EonTokens(id_token, refresh, claims.get("exp"), None)
        self._access_token = tokens.access_token
        self._refresh_token = tokens.refresh_token
        return tokens

    async def _async_obtain_token(self, token_input: dict[str, str]) -> EonTokens:
        data = await self._request(
            "Login",
            LOGIN_MUTATION,
            {"input": token_input},
            authenticated=False,
            authentication_request=True,
        )
        result = data.get("obtainKrakenToken")
        if not isinstance(result, dict) or not result.get("token"):
            raise EonNextAuthenticationError("E.ON did not issue an access token")
        refresh_token = result.get("refreshToken") or self._refresh_token
        if not refresh_token:
            raise EonNextAuthenticationError("E.ON did not issue a refresh token")
        payload = result.get("payload") or {}
        tokens = EonTokens(
            access_token=result["token"],
            refresh_token=refresh_token,
            access_expires_at=payload.get("exp") if isinstance(payload, dict) else None,
            refresh_expires_at=result.get("refreshExpiresIn"),
        )
        self._access_token = tokens.access_token
        self._refresh_token = tokens.refresh_token
        return tokens

    async def async_get_meters(self) -> list[EonMeter]:
        """Discover active electricity and gas meters without retaining identifiers."""
        accounts_data = await self._request("Accounts", ACCOUNTS_QUERY, {})
        viewer = accounts_data.get("viewer") or {}
        if not isinstance(viewer, dict):
            raise EonNextApiError("E.ON returned invalid account data")
        accounts = [
            item.get("number")
            for item in (viewer.get("accounts") or [])
            if isinstance(item, dict) and item.get("number")
        ]
        meters: list[EonMeter] = []
        for account_number in accounts:
            data = await self._request(
                "Meters", METERS_QUERY, {"accountNumber": account_number}
            )
            for property_data in (data.get("properties") or []):
                if not isinstance(property_data, dict):
                    continue
                for fuel, key in (
                    ("electricity", "electricityMeterPoints"),
                    ("gas", "gasMeterPoints"),
                ):
                    for point in (property_data.get(key) or []):
                        if not isinstance(point, dict):
                            continue
                        if fuel == "electricity" and point.get("direction") == "EXPORT":
                            continue
                        for meter in (point.get("meters") or []):
                            if isinstance(meter, dict) and meter.get("id"):
                                unit = meter.get("consumptionUnits")
                                if not isinstance(unit, str) or not (unit.lower() == "kwh" or (fuel == "gas" and unit in {"m3", "m³"})):
                                    _LOGGER.warning(
                                        "Skipping E.ON %s meter with unsupported "
                                        "consumption unit: %s",
                                        fuel,
                                        unit if isinstance(unit, str) else "missing",
                                    )
                                    continue
                                meters.append(
                                    EonMeter(account_number, meter["id"], fuel, unit)
                                )
        return meters

    async def async_get_consumption(
        self, meter: EonMeter, start: datetime
    ) -> list[EonInterval]:
        """Return half-hour readings from start, with bounded pagination."""
        if start.tzinfo is None:
            raise ValueError("start must be timezone-aware")
        try:
            async with asyncio.timeout(300):
                return await self._async_get_consumption_pages(meter, start)
        except TimeoutError as err:
            raise EonNextConnectionError("E.ON data download timed out") from err

    async def _async_get_consumption_pages(
        self, meter: EonMeter, start: datetime
    ) -> list[EonInterval]:
        """Fetch half-hour readings, then reconcile them with daily totals.

        E.ON's consumption connection has no stable ordering, so cursor
        pagination serves some half-hours twice and never serves others, and
        the API offers no end-time argument or page size above 100 to avoid it.
        A few passes recover most readings. Daily totals fit on a single page
        and are therefore complete, so any shortfall per day is spread evenly
        over that day's missing half-hours. Daily totals then match E.ON.
        """
        stats = {"pages": 0, "duplicates": 0}
        seen: set[tuple[datetime, datetime]] = set()
        intervals: list[EonInterval] = []
        passes = 0
        for passes in range(1, HALF_HOUR_PASSES + 1):
            before = len(intervals)
            intervals.extend(await self._fetch_window(meter, start, None, seen, stats))
            added = len(intervals) - before
            if passes > 1 and added < max(1, before // 100):
                break
            if not missing_half_hours(intervals, start):
                break
        intervals = [item for item in intervals if item.end > item.start]

        daily: list[EonInterval] = []
        day_stats = {"pages": 0, "duplicates": 0}
        try:
            day_seen: set[tuple[datetime, datetime]] = set()
            for _ in range(DAILY_PASSES):
                daily.extend(
                    await self._fetch_window(meter, start, None, day_seen, day_stats, grouping="DAY")
                )
                if not missing_days(daily, start):
                    break
            if missing_days(daily, start):
                _LOGGER.debug(
                    "E.ON %s: %d days still without a daily total after %d passes",
                    meter.fuel, len(missing_days(daily, start)), DAILY_PASSES,
                )
        except EonNextApiError as err:
            _LOGGER.warning(
                "E.ON %s: daily totals unavailable (%s); missing half-hours stay empty",
                meter.fuel, err,
            )
        filled, added_value = fill_from_daily_totals(intervals, daily, start)

        result = sorted([*intervals, *filled], key=lambda item: item.start)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            coverage = summarise_coverage(intervals, start)
            ranges = coverage.pop("missing_ranges", [])
            _LOGGER.debug(
                "E.ON %s download: %d passes, %d pages, %d duplicates, received %s",
                meter.fuel, passes, stats["pages"], stats["duplicates"], coverage,
            )
            if ranges:
                _LOGGER.debug(
                    "E.ON %s half-hours not served (%d ranges, first 40): %s",
                    meter.fuel, len(ranges), "; ".join(ranges[:40]),
                )
            _LOGGER.debug(
                "E.ON %s: %d daily totals; filled %d missing half-hours with %s %s",
                meter.fuel, len(daily), len(filled), round(added_value, 3), meter.unit,
            )
        return result

    async def _fetch_window(
        self,
        meter: EonMeter,
        start: datetime,
        end: datetime | None,
        seen: set[tuple[datetime, datetime]],
        stats: dict[str, int],
        grouping: str = "HALF_HOUR",
    ) -> list[EonInterval]:
        """Fetch all pages for one window, skipping readings already seen."""
        agreements = (
            "electricityAgreements"
            if meter.fuel == "electricity"
            else "gasAgreements"
        )
        cursor: str | None = None
        intervals: list[EonInterval] = []
        for page_number in range(500):
            variables: dict[str, Any] = {
                "accountNumber": meter.account_number,
                "startAt": start.isoformat(),
            }
            if cursor:
                variables["after"] = cursor
            data = await self._request(
                "Consumption",
                _consumption_query(meter.fuel, grouping),
                variables,
            )
            connection: dict[str, Any] | None = None
            account = data.get("account") or {}
            if not isinstance(account, dict):
                raise EonNextApiError("E.ON returned invalid consumption data")
            for agreement in (account.get(agreements) or []):
                if not isinstance(agreement, dict):
                    continue
                point = agreement.get("meterPoint") or {}
                if not isinstance(point, dict):
                    continue
                for candidate in (point.get("meters") or []):
                    if (
                        isinstance(candidate, dict)
                        and candidate.get("id") == meter.meter_id
                    ):
                        if candidate.get("consumptionUnits") != meter.unit:
                            raise EonNextApiError(
                                "E.ON changed a meter's consumption unit"
                            )
                        candidate_connection = candidate.get("consumption")
                        if isinstance(candidate_connection, dict):
                            connection = candidate_connection
                        break
                if connection:
                    break
            if not connection:
                return intervals
            stats["pages"] += 1
            page_new = 0
            page_starts: list[datetime] = []

            for edge in (connection.get("edges") or []):
                if not isinstance(edge, dict):
                    continue
                node = edge.get("node")
                if not isinstance(node, dict):
                    continue
                try:
                    interval_start = _parse_datetime(node["startAt"])
                    interval_end = _parse_datetime(node["endAt"])
                    value = Decimal(str(node["value"]))
                except (KeyError, InvalidOperation, TypeError) as err:
                    raise EonNextApiError("E.ON returned an invalid interval") from err
                key = (interval_start, interval_end)
                page_starts.append(interval_start)
                if key not in seen:
                    seen.add(key)
                    page_new += 1
                    intervals.append(EonInterval(interval_start, interval_end, value))
                else:
                    stats["duplicates"] += 1

            page_info = connection.get("pageInfo") or {}
            if not isinstance(page_info, dict):
                raise EonNextApiError("E.ON returned invalid pagination data")
            cursor = page_info.get("endCursor")
            if grouping == "HALF_HOUR":
                _LOGGER.debug(
                    "E.ON %s page %d: %d readings (%d new), %s to %s, order=%s, hasNextPage=%s",
                    meter.fuel,
                    page_number + 1,
                    len(page_starts),
                    page_new,
                    min(page_starts).isoformat() if page_starts else "-",
                    max(page_starts).isoformat() if page_starts else "-",
                    (
                        "asc" if page_starts == sorted(page_starts)
                        else "desc" if page_starts == sorted(page_starts, reverse=True)
                        else "mixed"
                    ),
                    page_info.get("hasNextPage"),
                )
            if not page_info.get("hasNextPage") or not cursor:
                return intervals
            await asyncio.sleep(0.2)
        raise EonNextApiError("E.ON pagination exceeded the safety limit")

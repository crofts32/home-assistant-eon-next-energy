"""Focused tests for E.ON API error handling and meter discovery."""

import importlib.util
import base64
import json
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).parents[1]
PACKAGE = ROOT / "custom_components" / "eon_next_energy"


class ClientError(Exception):
    pass


class ClientResponseError(ClientError):
    def __init__(self, *_args, status=0, **_kwargs):
        super().__init__()
        self.status = status


class ContentTypeError(ClientResponseError):
    pass


class ClientTimeout:
    def __init__(self, **_kwargs):
        pass


aiohttp = types.ModuleType("aiohttp")
aiohttp.ClientError = ClientError
aiohttp.ClientResponseError = ClientResponseError
aiohttp.ClientSession = object
aiohttp.ClientTimeout = ClientTimeout
aiohttp.ContentTypeError = ContentTypeError
sys.modules.setdefault("aiohttp", aiohttp)

package = types.ModuleType("eon_next_energy")
package.__path__ = [str(PACKAGE)]
sys.modules.setdefault("eon_next_energy", package)
for name in ("const", "api"):
    spec = importlib.util.spec_from_file_location(
        f"eon_next_energy.{name}", PACKAGE / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

api = sys.modules["eon_next_energy.api"]


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def raise_for_status(self):
        if self.status >= 400:
            raise ClientResponseError(None, (), status=self.status)

    async def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return next(self.responses)


def auth0_id_token(email="user@example.invalid", **overrides):
    claims = {"iss": "https://auth.eonnext.com/", "aud": api.AUTH0_CLIENT_ID,
              "email": email, "exp": 9999999999, **overrides}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth0_rotation_uses_id_token_for_meter_requests(self):
        identity = auth0_id_token()
        session = FakeSession([
            FakeResponse(200, {"id_token": identity, "access_token": "do-not-use-oauth-access",
                               "refresh_token": "rotated-browser-token"}),
            FakeResponse(200, {"data": {"viewer": {"accounts": []}}}),
        ])
        client = api.EonNextClient(session, "original-browser-token",
                                   auth_provider="auth0", expected_email="USER@example.invalid")
        tokens = await client.async_refresh_access_token()
        self.assertEqual(tokens.refresh_token, "rotated-browser-token")
        self.assertEqual(client.refresh_token, "rotated-browser-token")
        await client.async_get_meters()
        self.assertEqual(session.calls[0][0], (api.AUTH0_TOKEN_URL,))
        self.assertEqual(session.calls[0][1]["json"], {
            "grant_type": "refresh_token", "client_id": api.AUTH0_CLIENT_ID,
            "refresh_token": "original-browser-token",
        })
        self.assertEqual(session.calls[1][1]["headers"]["Authorization"], identity)

    async def test_auth0_without_rotation_keeps_existing_refresh_token(self):
        client = api.EonNextClient(FakeSession([
            FakeResponse(200, {"id_token": auth0_id_token()})]),
            "existing-browser-token", auth_provider="auth0")
        self.assertEqual((await client.async_refresh_access_token()).refresh_token,
                         "existing-browser-token")

    async def test_auth0_wrong_user_does_not_replace_saved_credentials(self):
        client = api.EonNextClient(FakeSession([
            FakeResponse(200, {"id_token": auth0_id_token("other@example.invalid"),
                               "refresh_token": "other-users-new-token"})]),
            "existing-token", auth_provider="auth0", expected_email="user@example.invalid")
        with self.assertRaises(api.EonNextAccountMismatchError) as raised:
            await client.async_refresh_access_token()
        self.assertEqual(client.refresh_token, "existing-token")
        self.assertNotIn("other@example", str(raised.exception))
        self.assertNotIn("other-users-new-token", str(raised.exception))

    async def test_auth0_http_failures_are_classified_without_secret_output(self):
        for status, error in [(400, api.EonNextAuthenticationError),
                              (401, api.EonNextAuthenticationError),
                              (403, api.EonNextAuthenticationError),
                              (429, api.EonNextConnectionError),
                              (502, api.EonNextConnectionError)]:
            with self.subTest(status=status):
                client = api.EonNextClient(FakeSession([
                    FakeResponse(status, {"error_description": "secret-provider-detail"})]),
                    "secret-refresh-value", auth_provider="auth0")
                with self.assertRaises(error) as raised:
                    await client.async_refresh_access_token()
                self.assertNotIn("secret", str(raised.exception))

    async def test_auth0_rejects_bad_identity_response(self):
        for body in [{}, {"access_token": "access-without-id"}, {"id_token": "bad"},
                     {"id_token": auth0_id_token(iss="https://unexpected.invalid/")},
                     {"id_token": auth0_id_token(aud="different-client")}]:
            with self.subTest(body=body):
                client = api.EonNextClient(FakeSession([FakeResponse(200, body)]),
                                           "refresh", auth_provider="auth0")
                with self.assertRaises(api.EonNextApiError):
                    await client.async_refresh_access_token()

    async def test_refresh_502_is_connection_error(self):
        client = api.EonNextClient(FakeSession([FakeResponse(502, {})]), "refresh")
        with self.assertRaises(api.EonNextConnectionError):
            await client.async_refresh_access_token()

    async def test_refresh_401_is_authentication_error(self):
        client = api.EonNextClient(FakeSession([FakeResponse(401, {})]), "refresh")
        with self.assertRaises(api.EonNextAuthenticationError):
            await client.async_refresh_access_token()

    async def test_unknown_graphql_error_is_not_authentication_error(self):
        response = FakeResponse(200, {"errors": [{"extensions": {"code": "OTHER"}}]})
        client = api.EonNextClient(FakeSession([response]), "refresh")
        with self.assertLogs("eon_next_energy.api", level="WARNING") as logs:
            with self.assertRaises(api.EonNextApiError):
                await client.async_refresh_access_token()
        self.assertIn("Login", logs.output[0])
        self.assertIn("OTHER", logs.output[0])

    async def test_rejected_credentials_are_an_authentication_error(self):
        response = FakeResponse(
            200,
            {"errors": [{"extensions": {"errorCode": "KT-CT-1138"}}]},
        )
        client = api.EonNextClient(FakeSession([response]))
        with self.assertRaises(api.EonNextAuthenticationError):
            await client.async_login("user@example.invalid", "wrong-password")

    async def test_null_points_and_export_meter_are_skipped(self):
        responses = [
            FakeResponse(200, {"data": {"viewer": {"accounts": [{"number": "A"}]}}}),
            FakeResponse(
                200,
                {
                    "data": {
                        "properties": [
                            {
                                "electricityMeterPoints": [
                                    {"direction": "EXPORT", "meters": [{"id": "X", "consumptionUnits": "kWh"}]}
                                ],
                                "gasMeterPoints": None,
                            }
                        ]
                    }
                },
            ),
        ]
        client = api.EonNextClient(FakeSession(responses), "refresh")
        client._access_token = "access"
        self.assertEqual(await client.async_get_meters(), [])

    async def test_unknown_meter_unit_is_skipped(self):
        responses = [
            FakeResponse(200, {"data": {"viewer": {"accounts": [{"number": "A"}]}}}),
            FakeResponse(200, {"data": {"properties": [{"gasMeterPoints": [{"meters": [{"id": "G", "consumptionUnits": "unknown"}]}]}]}}),
        ]
        client = api.EonNextClient(FakeSession(responses), "refresh")
        client._access_token = "access"
        with self.assertLogs("eon_next_energy.api", level="WARNING") as logs:
            self.assertEqual(await client.async_get_meters(), [])
        self.assertIn("gas", logs.output[0])
        self.assertIn("unknown", logs.output[0])

    async def test_gas_volume_is_supported(self):
        for unit in ("m3", "m³"):
            responses = [
                FakeResponse(200, {"data": {"viewer": {"accounts": [{"number": "A"}]}}}),
                FakeResponse(200, {"data": {"properties": [{"gasMeterPoints": [{"meters": [{"id": "G", "consumptionUnits": unit}]}]}]}}),
            ]
            client = api.EonNextClient(FakeSession(responses), "refresh")
            client._access_token = "access"
            self.assertEqual(await client.async_get_meters(), [api.EonMeter("A", "G", "gas", unit)])

    async def test_supported_meter_survives_unsupported_meter(self):
        responses = [
            FakeResponse(200, {"data": {"viewer": {"accounts": [{"number": "A"}]}}}),
            FakeResponse(
                200,
                {
                    "data": {
                        "properties": [
                            {
                                "electricityMeterPoints": [
                                    {
                                        "direction": "IMPORT",
                                        "meters": [
                                            {"id": "E", "consumptionUnits": "kWh"}
                                        ],
                                    }
                                ],
                                "gasMeterPoints": [
                                    {
                                        "meters": [
                                            {"id": "G", "consumptionUnits": "unknown"}
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                },
            ),
        ]
        client = api.EonNextClient(FakeSession(responses), "refresh")
        client._access_token = "access"
        with self.assertLogs("eon_next_energy.api", level="WARNING"):
            meters = await client.async_get_meters()
        self.assertEqual(meters, [api.EonMeter("A", "E", "electricity", "kWh")])


if __name__ == "__main__":
    unittest.main()




class FakeKraken:
    """Simulates E.ON's consumption API as observed: 100-row pages served in
    an unstable order (so pages overlap), no endAt, and DAY grouping."""

    def __init__(self, slots, values=None, seed=7, day_error=False):
        import random
        from decimal import Decimal
        self.slots = slots
        self.values = values or {x: Decimal("0.5") for x in slots}
        self.random = random.Random(seed)
        self.queries = []
        self.day_error = day_error

    def post(self, *_args, json=None, **_kwargs):
        import re
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        variables = json["variables"]
        query = json["query"]
        self.queries.append(json)
        assert "$endAt" not in query and "endAt:" not in query
        size = int(re.search(r"first: (\d+)", query).group(1))
        assert size <= 100
        start = datetime.fromisoformat(variables["startAt"])
        matching = [x for x in self.slots if x >= start]
        if "grouping: DAY" in query:
            if self.day_error:
                return FakeResponse(200, {"errors": [{"message": "nope", "extensions": {"errorCode": "KT-CT-9999"}}]})
            london = ZoneInfo("Europe/London")
            days = {}
            for x in matching:
                d = x.astimezone(london).date()
                days.setdefault(d, 0)
                days[d] += self.values[x]
            rows = []
            for d, v in sorted(days.items()):
                ds = datetime(d.year, d.month, d.day, tzinfo=london)
                rows.append((ds, ds + timedelta(days=1), v))
        else:
            rows = [(x, x + timedelta(minutes=30), self.values[x]) for x in matching]
        offset = int(variables.get("after") or 0)
        order = rows[:]
        self.random.shuffle(order)          # unstable order on every request
        page = order[offset:offset + size]
        has_next = offset + size < len(rows)
        edges = [{"node": {"startAt": a.isoformat(), "endAt": b.isoformat(), "value": str(v)}} for a, b, v in page]
        return FakeResponse(200, {"data": {"account": {"electricityAgreements": [{"meterPoint": {"meters": [
            {"id": "M", "consumptionUnits": "kWh",
             "consumption": {"edges": edges, "pageInfo": {"hasNextPage": has_next, "endCursor": str(offset + size)}}}
        ]}}]}}})


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from unittest.mock import patch, AsyncMock
        patcher = patch.object(api.asyncio, "sleep", AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def setup(self, **kwargs):
        from datetime import UTC, datetime, timedelta
        from decimal import Decimal
        start = datetime(2026, 11, 1, tzinfo=UTC)
        slots = [start + timedelta(minutes=30 * i) for i in range(29 * 48)]
        # varied usage so the totals are meaningful
        values = {x: Decimal(str(round(0.1 + (i % 7) * 0.05, 2))) for i, x in enumerate(slots)}
        fake = FakeKraken(slots, values, **kwargs)
        client = api.EonNextClient(fake, "refresh")
        client._access_token = "access"
        return client, fake, start, slots, values

    async def test_single_unordered_pass_loses_readings(self):
        client, fake, start, slots, values = self.setup()
        meter = api.EonMeter("A", "M", "electricity", "kWh")
        stats = {"pages": 0, "duplicates": 0}
        result = await client._fetch_window(meter, start, None, set(), stats)
        self.assertLess(len(result), len(slots) * 0.8)
        self.assertGreater(stats["duplicates"], 0)

    async def test_every_slot_present_and_daily_totals_match_eon(self):
        from collections import defaultdict
        from zoneinfo import ZoneInfo
        client, fake, start, slots, values = self.setup()
        meter = api.EonMeter("A", "M", "electricity", "kWh")
        with self.assertLogs(api._LOGGER, level="DEBUG") as logs:
            result = await client.async_get_consumption(meter, start)
        self.assertEqual(sorted(r.start for r in result), slots)
        self.assertEqual(len({r.start for r in result}), len(result))
        london = ZoneInfo("Europe/London")
        got, truth = defaultdict(float), defaultdict(float)
        for r in result:
            got[r.start.astimezone(london).date()] += float(r.value)
        for x, v in values.items():
            truth[x.astimezone(london).date()] += float(v)
        for d in truth:
            self.assertAlmostEqual(got[d], truth[d], places=6)
        text = "\n".join(logs.output)
        self.assertIn("daily totals; filled", text)
        # 3 half-hour passes + one daily request (single page)
        day_queries = [q for q in fake.queries if "grouping: DAY" in q["query"]]
        self.assertEqual(len(day_queries), 1)

    async def test_daily_totals_failure_keeps_received_readings(self):
        client, fake, start, slots, values = self.setup(day_error=True)
        meter = api.EonMeter("A", "M", "electricity", "kWh")
        with self.assertLogs(api._LOGGER, level="WARNING") as logs:
            result = await client.async_get_consumption(meter, start)
        self.assertIn("daily totals unavailable", "\n".join(logs.output))
        self.assertTrue(result)
        self.assertTrue(all(r.value == values[r.start] for r in result))

    def test_fill_only_adds_when_daily_total_exceeds_received(self):
        from datetime import UTC, datetime, timedelta
        from decimal import Decimal
        t0 = datetime(2026, 11, 10, tzinfo=UTC)
        half = lambda i, v: api.EonInterval(t0 + timedelta(minutes=30*i), t0 + timedelta(minutes=30*i+30), Decimal(v))
        received = [half(0, "1"), half(3, "1")]           # slots 1 and 2 missing
        day = [api.EonInterval(t0, t0 + timedelta(days=1), Decimal("3"))]
        filled, added = api.fill_from_daily_totals(received, day, t0)
        self.assertEqual([f.start for f in filled], [t0 + timedelta(minutes=30), t0 + timedelta(minutes=60)])
        self.assertEqual(added, Decimal("1"))
        self.assertEqual(sum(f.value for f in filled), Decimal("1"))
        # no shortfall -> nothing added
        filled, added = api.fill_from_daily_totals(received, [api.EonInterval(t0, t0 + timedelta(days=1), Decimal("2"))], t0)
        self.assertEqual(filled, [])

    def test_summary_of_empty_download(self):
        from datetime import UTC, datetime
        self.assertEqual(api.summarise_coverage([], datetime(2026, 11, 1, tzinfo=UTC)), {"readings": 0})

    def test_summary_reports_missing_ranges(self):
        from datetime import UTC, datetime, timedelta
        t0 = datetime(2026, 11, 1, tzinfo=UTC)
        items = [api.EonInterval(t0 + timedelta(minutes=30 * i), t0 + timedelta(minutes=30 * i + 30), 1) for i in (0, 1, 4)]
        summary = api.summarise_coverage(items, t0)
        self.assertEqual(summary["missing_slots"], 2)
        self.assertEqual(summary["missing_ranges"], ["01 Nov 01:00-02:00"])



class ReviewFixTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for the Copilot review on PR #2."""

    def half(self, t0, i, v="1", minutes=30):
        from datetime import timedelta
        from decimal import Decimal
        return api.EonInterval(t0 + timedelta(minutes=30 * i), t0 + timedelta(minutes=30 * i + minutes), Decimal(v))

    def day(self, t0, n, v):
        from datetime import timedelta
        from decimal import Decimal
        return api.EonInterval(t0 + timedelta(days=n), t0 + timedelta(days=n + 1), Decimal(v))

    async def test_http_400_logs_error_codes_not_messages(self):
        secret = "refresh-token-SECRET-123"
        body = {"errors": [{"message": f"Variable '$refreshToken' got invalid value '{secret}'",
                            "extensions": {"errorCode": "KT-CT-1139"}}]}
        client = api.EonNextClient(FakeSession([FakeResponse(400, body)]), "refresh")
        client._access_token = "access"
        with self.assertLogs(api._LOGGER, level="WARNING") as logs:
            with self.assertRaises(api.EonNextApiError):
                await client._request("Consumption", "query {}", {"accountNumber": "A-123"})
        text = "\n".join(logs.output)
        self.assertIn("KT-CT-1139", text)
        self.assertNotIn(secret, text)
        self.assertNotIn("A-123", text)

    def test_trailing_gap_in_completed_day_is_filled(self):
        from datetime import UTC, datetime
        t0 = datetime(2026, 11, 10, tzinfo=UTC)          # GMT, so UTC days == local days
        received = [self.half(t0, i) for i in range(47)]  # 23:30 missing
        received += [self.half(t0, 48 + i) for i in range(10)]
        daily = [self.day(t0, 0, "48"), self.day(t0, 1, "10")]
        filled, added = api.fill_from_daily_totals(received, daily, t0)
        self.assertEqual([f.start for f in filled], [self.half(t0, 47).start])
        self.assertEqual(added, 1)

    def test_whole_completed_day_without_half_hours_is_filled(self):
        from datetime import UTC, datetime
        t0 = datetime(2026, 11, 10, tzinfo=UTC)
        received = [self.half(t0, i) for i in range(48)] + [self.half(t0, 96 + i) for i in range(4)]
        daily = [self.day(t0, 0, "48"), self.day(t0, 1, "24"), self.day(t0, 2, "4")]
        filled, added = api.fill_from_daily_totals(received, daily, t0)
        self.assertEqual(len(filled), 48)
        self.assertEqual(added, 24)

    def test_newest_day_is_not_filled_past_the_newest_reading(self):
        from datetime import UTC, datetime
        t0 = datetime(2026, 11, 10, tzinfo=UTC)
        received = [self.half(t0, 0), self.half(t0, 3)]   # slots 1,2 missing; day still open
        filled, added = api.fill_from_daily_totals(received, [self.day(t0, 0, "5")], t0)
        self.assertEqual(len(filled), 2)
        self.assertTrue(all(f.end <= received[-1].end for f in filled))

    def test_reading_spanning_midnight_is_not_double_counted(self):
        from datetime import UTC, datetime
        t0 = datetime(2026, 11, 10, tzinfo=UTC)
        received = [self.half(t0, i, "1") for i in range(47)]
        received.append(self.half(t0, 47, "2", minutes=60))   # 23:30-00:30, 1 per half-hour
        received += [self.half(t0, 49 + i, "1") for i in range(10)]
        daily = [self.day(t0, 0, "48"), self.day(t0, 1, "11")]
        filled, added = api.fill_from_daily_totals(received, daily, t0)
        self.assertEqual(filled, [])     # 00:00 is covered by the spanning reading
        self.assertEqual(added, 0)

    async def test_daily_totals_beyond_one_page_are_all_recovered(self):
        from datetime import UTC, datetime, timedelta
        from unittest.mock import patch, AsyncMock
        from zoneinfo import ZoneInfo
        london = ZoneInfo("Europe/London")
        start = datetime(2026, 6, 1, tzinfo=london).astimezone(UTC)   # local midnight, as the integration uses
        slots = [start + timedelta(minutes=30 * i) for i in range(150 * 48)]
        fake = FakeKraken(slots)
        client = api.EonNextClient(fake, "refresh")
        client._access_token = "access"
        meter = api.EonMeter("A", "M", "electricity", "kWh")
        with patch.object(api.asyncio, "sleep", AsyncMock()):
            result = await client.async_get_consumption(meter, start)
        day_queries = [q for q in fake.queries if "grouping: DAY" in q["query"]]
        self.assertGreater(len(day_queries), 2)   # more than one page, more than one pass
        got = sorted(r.start for r in result)
        self.assertEqual(len(got), len(set(got)))
        # Every completed day is whole; only the newest (still open) day may
        # lack half-hours after the newest reading received.
        last_local_day = slots[-1].astimezone(london).date()
        complete = [x for x in slots if x.astimezone(london).date() < last_local_day]
        self.assertTrue(set(complete) <= set(got))
        self.assertEqual(sum(1 for x in got if x not in set(slots)), 0)

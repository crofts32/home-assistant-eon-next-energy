"""Exercise the actual importer methods with an in-memory recorder boundary."""
import ast
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from test_api import api
from test_calculations import calculations

source = ast.parse((Path(__file__).parents[1] / 'custom_components/eon_next_energy/coordinator.py').read_text())
methods = []
for node in source.body:
    if isinstance(node, ast.FunctionDef) and node.name in {'_meter_key', '_statistic_ids'}:
        methods.append(node)
    if isinstance(node, ast.ClassDef) and node.name == 'EonNextCoordinator':
        methods.extend(n for n in node.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_import_meter')
module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), *methods], type_ignores=[])
namespace = dict(Decimal=Decimal, datetime=datetime, time=__import__('datetime').time, timedelta=timedelta, UTC=UTC,
    LONDON=calculations.LONDON, sha256=sha256, DOMAIN='eon_next_energy', CONF_HISTORY_DAYS='history_days',
    DEFAULT_HISTORY_DAYS=30, CONF_GAS_CALORIFIC_VALUE='gas_calorific_value', DEFAULT_GAS_CALORIFIC_VALUE=0, replace=__import__('dataclasses').replace, gas_kwh_from_volume=calculations.gas_kwh_from_volume, CORRECTION_LOOKBACK_DAYS=14, aggregate_complete_hours=calculations.aggregate_complete_hours, aggregate_hours=calculations.aggregate_hours, floor_hour=calculations.floor_hour, _LOGGER=__import__('logging').getLogger('test'),
    StatisticData=dict, StatisticMetaData=dict, StatisticMeanType=SimpleNamespace(NONE=0),
    UnitOfEnergy=SimpleNamespace(KILO_WATT_HOUR='kWh'), UnitOfVolume=SimpleNamespace(CUBIC_METERS='m³'),
    EnergyConverter=SimpleNamespace(UNIT_CLASS='energy'), VolumeConverter=SimpleNamespace(UNIT_CLASS='volume'),
    MeterImportResult=SimpleNamespace)
exec(compile(ast.fix_missing_locations(module), '<importer>', 'exec'), namespace)

class ImportTests(IsolatedAsyncioTestCase):
    async def check_import(self, unit, fuel, prior=None, cv=0):
        writes=[]
        namespace['async_add_external_statistics']=lambda hass, metadata, data: writes.append((metadata, data))
        start=datetime(2026, 9, 19, 12, tzinfo=UTC)
        readings=[api.EonInterval(start, start+timedelta(minutes=30), Decimal('0.5')),
            api.EonInterval(start+timedelta(minutes=30), start+timedelta(hours=1), Decimal('0.25'))]
        owner=SimpleNamespace(hass=None, _last_statistic=AsyncMock(return_value=(prior, 10.0 if prior else 0.0)),
            _sum_before=AsyncMock(return_value=10.0 if prior else 0.0), _setting=lambda k, d:cv if k == 'gas_calorific_value' else d,
            client=SimpleNamespace(async_get_consumption=AsyncMock(return_value=readings)))
        tariff=calculations.Tariff(*map(Decimal, ['0.069','0.3367','0.60','0.0812','0.2916']))
        result=await namespace['_import_meter'](owner, api.EonMeter('A','M',fuel,unit),1,tariff)
        return owner,result,writes

    async def test_volume_metadata_and_no_cost(self):
        owner,result,writes=await self.check_import('m3','gas')
        self.assertEqual(len(writes),1)
        meta,rows=writes[0]
        self.assertEqual((meta['unit_class'],meta['unit_of_measurement']),('volume','m³'))
        self.assertTrue(meta['statistic_id'].endswith('_volume'))
        self.assertEqual(rows[0]['sum'],0.75)
        self.assertIsNone(result.cost_statistic_id)
        self.assertEqual(owner._last_statistic.await_count,1)

    async def test_volume_resume_uses_rolling_window_without_cost_series(self):
        prior=datetime(2026,9,18,12,tzinfo=UTC)
        owner,result,writes=await self.check_import('m³','gas',prior)
        requested=owner.client.async_get_consumption.call_args.args[1]
        self.assertEqual(requested.astimezone(calculations.LONDON).date(), (prior-timedelta(days=14)).date())
        rows=writes[0][1]
        # The whole 14-day window is rewritten: gap hours become zero rows that
        # continue from the prior sum, and the real reading lands on top.
        self.assertEqual(rows[0]['start'], requested.astimezone(UTC))
        self.assertEqual(rows[0]['sum'],10.0)
        self.assertEqual(rows[-1]['sum'],10.75)
        self.assertTrue(all(b['sum']>=a['sum'] for a,b in zip(rows,rows[1:])))

    async def test_electricity_retains_cost_and_statistic_id(self):
        owner,result,writes=await self.check_import('kWh','electricity')
        self.assertEqual(len(writes),2)
        self.assertEqual(writes[0][0]['unit_of_measurement'],'kWh')
        self.assertTrue(writes[0][0]['statistic_id'].endswith('_consumption'))
        self.assertEqual(writes[1][0]['unit_of_measurement'],'GBP')
        self.assertAlmostEqual(writes[1][1][0]['sum'],0.852525)

    async def test_estimated_gas_uses_separate_kwh_and_cost_series(self):
        owner,result,writes=await self.check_import('m3','gas',cv=39.5)
        self.assertEqual(len(writes),2)
        self.assertEqual(writes[0][0]['unit_of_measurement'],'kWh')
        self.assertIn('_estimated_consumption',writes[0][0]['statistic_id'])
        self.assertAlmostEqual(writes[0][1][0]['sum'],8.415475)
        self.assertAlmostEqual(writes[1][1][0]['sum'],8.415475*0.0812+0.2916)


class RewriteWindowTests(IsolatedAsyncioTestCase):
    """Regression tests for sums going backwards after the 14-day rewrite."""

    async def run_import(self, readings, prior, prior_sum, fuel='electricity', unit='kWh'):
        writes=[]
        namespace['async_add_external_statistics']=lambda hass, metadata, data: writes.append((metadata, data))
        owner=SimpleNamespace(hass=None, _last_statistic=AsyncMock(return_value=(prior, prior_sum)),
            _sum_before=AsyncMock(return_value=prior_sum), _setting=lambda k, d: d,
            client=SimpleNamespace(async_get_consumption=AsyncMock(return_value=readings)))
        tariff=calculations.Tariff(*map(Decimal, ['0.25551','0.25551','0.4781','0.0811','0.2853']))
        await namespace['_import_meter'](owner, api.EonMeter('A','M',fuel,unit),1,tariff)
        return owner, writes

    def half_hours(self, start, hours, value='0.5', skip=()):
        out=[]
        for i in range(hours*2):
            s=start+timedelta(minutes=30*i)
            if i in skip:
                continue
            out.append(api.EonInterval(s, s+timedelta(minutes=30), Decimal(value)))
        return out

    async def test_gap_hours_are_written_so_sums_never_decrease(self):
        prior=datetime(2026,11,20,12,tzinfo=UTC)
        window=datetime(2026,11,6,0,tzinfo=UTC)
        # 3 days of data with whole hours and single half-hours missing.
        readings=self.half_hours(window, 72, skip={4,5,9,30,31,32,33,77})
        owner, writes = await self.run_import(readings, prior, 100.0)
        for meta, rows in writes:
            starts=[r['start'] for r in rows]
            self.assertEqual(starts, sorted(set(starts)))
            self.assertTrue(all(b-a==timedelta(hours=1) for a,b in zip(starts,starts[1:])), meta['statistic_id'])
            self.assertTrue(all(b['sum']>=a['sum'] for a,b in zip(rows,rows[1:])), meta['statistic_id'])
        consumption=writes[0][1]
        # Every hour up to the previously stored newest hour is rewritten.
        self.assertEqual(consumption[0]['start'], window)
        self.assertEqual(consumption[-1]['start'], prior)
        # Partial hours keep the half-hour that did arrive.
        self.assertAlmostEqual(consumption[4]['state'], 0.5)
        self.assertAlmostEqual(consumption[-1]['sum'], 100.0 + 0.5*len(readings))

    async def test_standing_charge_is_charged_at_local_midnight_each_day(self):
        prior=datetime(2026,11,20,12,tzinfo=UTC)
        window=datetime(2026,11,6,0,tzinfo=UTC)
        readings=self.half_hours(window+timedelta(hours=2), 46)
        owner, writes = await self.run_import(readings, prior, 0.0)
        cost=writes[1][1]
        charged=[r for r in cost if r['state'] >= 0.4781]
        self.assertTrue(charged)
        for r in charged:
            self.assertEqual(r['start'].astimezone(calculations.LONDON).hour, 0)



class ClosedHourTests(IsolatedAsyncioTestCase):
    async def test_current_hour_is_not_written(self):
        from datetime import datetime as real_datetime
        now = real_datetime.now(UTC)
        hour = now.replace(minute=0, second=0, microsecond=0)
        readings = [
            api.EonInterval(hour - timedelta(minutes=60), hour - timedelta(minutes=30), Decimal("1")),
            api.EonInterval(hour - timedelta(minutes=30), hour, Decimal("1")),
            api.EonInterval(hour, hour + timedelta(minutes=30), Decimal("1")),   # current hour
        ]
        writes=[]
        namespace['async_add_external_statistics']=lambda hass, metadata, data: writes.append((metadata, data))
        owner=SimpleNamespace(hass=None, _last_statistic=AsyncMock(return_value=(None, None)),
            _sum_before=AsyncMock(return_value=0.0), _setting=lambda k, d: d,
            client=SimpleNamespace(async_get_consumption=AsyncMock(return_value=readings)))
        tariff=calculations.Tariff(*map(Decimal, ['0.25','0.25','0.47','0.08','0.28']))
        await namespace['_import_meter'](owner, api.EonMeter('A','M','electricity','kWh'),1,tariff)
        starts = [row['start'] for row in writes[0][1]]
        self.assertNotIn(hour, starts)
        self.assertIn(hour - timedelta(hours=1), starts)

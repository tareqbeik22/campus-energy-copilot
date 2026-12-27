"""ANSI/ASHRAE Standard 140 (BESTEST) & Multi-Zone Conservation Benchmark Suite.

Runs official published building energy validation tests directly through
EnergyPlus (24.x / 25.x / 26.x) and compares simulated outputs against the
published ANSI/ASHRAE Standard 140 reference envelopes plus First-Law energy
conservation and Multi-Zone 3D coupled-partition parity checks:

  1. ASHRAE 140 Case 600   — Lightweight base case (8x6x2.7 m, 12 m2 south glass)
  2. ASHRAE 140 Case 900   — Heavyweight thermal mass case (concrete block + slab)
  3. ASHRAE 140 Case 600FF — Free-floating unconditioned temperature test
  4. Multi-Zone 3D Parity  — Coupled 2-zone vs 1-zone 3D gbXML conservation check

Uses Python's standard library only and exports a bilingual (AR/EN) printable
Benchmark Validation Report (benchmark_report.html) + JSON audit artifact.
"""

import csv
import datetime as dt
import hashlib
import html
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time

from chapter2_lab import ENVELOPE_PRESET_LIBRARY, generate_lab_idf
from multizone_gbxml import (
    build_parametric_multizone_gbxml,
    generate_multizone_idf,
    parse_multizone_gbxml,
    run_multizone_gbxml,
    validate_multizone_options,
)
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored
from runtime_resources import detect_energyplus_version, energyplus_paths, platform_resources
from simulate_box import LOGS
from weather_epw import parse_epw_bytes

EXPECTED_725650_SHA256 = '1d0402144460a26265555a18a9cdfe4f0f7d9b4f57d6194847af7959b518571f'

# Official ANSI/ASHRAE Standard 140-2020 Addendum b acceptance limits (Tables A3-1 to A3-4).
# Free-floating Case 600FF bounds are retained solely as informative Annex B8 comparison ranges.
ASHRAE140_BOUNDS = {
    'case600': {
        'heating_MWh': (3.75, 4.98),
        'cooling_MWh': (5.00, 6.83),
    },
    'case620_minus_600': {
        'heating_MWh': (-0.08, 0.40),
        'cooling_MWh': (-2.24, -1.64),
    },
    'case640_minus_600': {
        'heating_MWh': (-2.17, -1.22),
        'cooling_MWh': (-0.56, 0.03),
    },
    'case900': {
        'heating_MWh': (1.04, 2.28),
        'cooling_MWh': (2.35, 2.60),
    },
    'case600ff': {
        'max_temp_C': (58.0, 78.0),
        'min_temp_C': (-25.0, -5.0),
        'mean_temp_C': (21.0, 29.0),
    },
    'mz_parity': {
        'max_load_diff_pct': 5.0,
        'max_interior_storage_GJ': 0.25,
    },
}

_DETAILED_DOUBLE_CLEAR_GLAZING = [
    {
        'kind': 'glaze', 'thickness_m': 0.003048, 'conductivity_w_mk': 1.0,
        'solar_trans': 0.834, 'solar_refl_f': 0.075, 'solar_refl_b': 0.075,
        'vis_trans': 0.91325, 'vis_refl_f': 0.082, 'vis_refl_b': 0.082,
        'ir_trans': 0.0, 'ir_emis_f': 0.84, 'ir_emis_b': 0.84,
    },
    {'kind': 'gap', 'gas_type': 'Air', 'thickness_m': 0.012},
    {
        'kind': 'glaze', 'thickness_m': 0.003048, 'conductivity_w_mk': 1.0,
        'solar_trans': 0.834, 'solar_refl_f': 0.075, 'solar_refl_b': 0.075,
        'vis_trans': 0.91325, 'vis_refl_f': 0.082, 'vis_refl_b': 0.082,
        'ir_trans': 0.0, 'ir_emis_f': 0.84, 'ir_emis_b': 0.84,
    },
]


def load_addendum_b_limits(package):
    """Load official ASHRAE 140-2020 Addendum b acceptance limits from CSV."""
    csv_path = Path(package) / 'data' / 'ashrae140_addendum_b_limits.csv'
    require(csv_path.is_file(), f'Missing official ASHRAE 140 Addendum b limits CSV: {csv_path}')
    out = {}
    with csv_path.open('r', encoding='utf-8-sig', newline='') as fh:
        for row in csv.DictReader(fh):
            out[(row['group'].strip(), row['test'].strip(), row['load'].strip())] = (
                float(row['limit_min_MWh']),
                float(row['limit_max_MWh']),
            )
    return out


def find_bestest_weather(package, config):
    """Require official ASHRAE 140 weather file 725650TYCST.epw with SHA-256 verification (N-08)."""
    path = Path(package) / 'data' / 'weather' / '725650TYCST.epw'
    if not path.is_file():
        raise ValueError(
            'Missing official ASHRAE 140 weather file data/weather/725650TYCST.epw; '
            'fallback weather is disabled.'
        )
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    require(
        digest == EXPECTED_725650_SHA256,
        f'SHA-256 mismatch for 725650TYCST.epw: expected {EXPECTED_725650_SHA256}, got {digest}.',
    )
    meta = parse_epw_bytes(raw, path.name)
    meta['id'] = 'ashrae140_denver_725650'
    meta['is_colorado_tmy'] = True
    meta['sha256'] = digest
    meta['display_name'] = 'Denver Intl AP, CO (725650TYCST · Official ASHRAE 140 Weather)'
    return path, meta


def generate_ashrae140_idf(case_id, weather_meta):
    """Generate exact ANSI/ASHRAE Standard 140 Case 600, 620, 640, 900, or 600FF IDF."""
    require(case_id in ('case600', 'case620', 'case640', 'case900', 'case600ff'), f'Unknown ASHRAE 140 case: {case_id}')
    is_heavy = case_id == 'case900'
    is_ff = case_id == 'case600ff'
    is_ew = case_id == 'case620'
    is_setback = case_id == 'case640'

    if is_heavy:
        wall_con = 'Construction, LTWALL, Wood_Siding_9mm, Foam_Ins_61mm, Concrete_Block_100mm;'
        floor_con = 'Construction, LTFLOOR, Floor_Ins_1m, Concrete_Slab_80mm;'
    else:
        wall_con = 'Construction, LTWALL, Wood_Siding_9mm, Fiberglass_66mm, Plasterboard_12mm;'
        floor_con = 'Construction, LTFLOOR, Floor_Ins_1m, Timber_Floor_25mm;'

    if is_ew:
        windows_idf = """FenestrationSurface:Detailed,
  EAST_WIN_1, Window, DOUBLE_PANE, ZONE_EAST_WALL, , 0.5, , 1, 4,
  8.0, 1.5, 2.2,
  8.0, 1.5, 0.2,
  8.0, 4.5, 0.2,
  8.0, 4.5, 2.2;

FenestrationSurface:Detailed,
  WEST_WIN_1, Window, DOUBLE_PANE, ZONE_WEST_WALL, , 0.5, , 1, 4,
  0.0, 4.5, 2.2,
  0.0, 4.5, 0.2,
  0.0, 1.5, 0.2,
  0.0, 1.5, 2.2;"""
    else:
        windows_idf = """FenestrationSurface:Detailed,
  SOUTH_WIN_1, Window, DOUBLE_PANE, ZONE_SOUTH_WALL, , 0.5, , 1, 4,
  0.5, 0.0, 2.2,
  0.5, 0.0, 0.2,
  3.5, 0.0, 0.2,
  3.5, 0.0, 2.2;

FenestrationSurface:Detailed,
  SOUTH_WIN_2, Window, DOUBLE_PANE, ZONE_SOUTH_WALL, , 0.5, , 1, 4,
  4.5, 0.0, 2.2,
  4.5, 0.0, 0.2,
  7.5, 0.0, 0.2,
  7.5, 0.0, 2.2;"""

    hvac_block = ''
    hvac_vars = ''
    if not is_ff:
        if is_setback:
            heat_sch = """Schedule:Compact,
  Heat_SP,
  Temperature,
  Through: 12/31,
  For: AllDays,
  Until: 07:00, 10.0,
  Until: 07:15, 12.5,
  Until: 07:30, 15.0,
  Until: 07:45, 17.5,
  Until: 08:00, 20.0,
  Until: 23:00, 20.0,
  Until: 24:00, 10.0;"""
        else:
            heat_sch = "Schedule:Constant, Heat_SP, Temperature, 20.0;"
        hvac_block = f"""
{heat_sch}
Schedule:Constant, Cool_SP, Temperature, 27.0;

ThermostatSetpoint:DualSetpoint,
  BESTEST_DualSP,
  Heat_SP,
  Cool_SP;

ZoneControl:Thermostat,
  Zone_Thermostat,
  ZONE_ONE,
  Dual_Ctrl_Type,
  ThermostatSetpoint:DualSetpoint,
  BESTEST_DualSP;

ZoneHVAC:EquipmentConnections,
  ZONE_ONE,
  Zone_EqList,
  Zone_Supply_Node,
  ,
  Zone_Air_Node,
  Zone_Return_Node;

ZoneHVAC:EquipmentList,
  Zone_EqList,
  SequentialLoad,
  ZoneHVAC:IdealLoadsAirSystem,
  Zone_IdealLoads,
  1, 1;

ZoneHVAC:IdealLoadsAirSystem,
  Zone_IdealLoads,
  Always_On,
  Zone_Supply_Node,
  , , 50, 13, 0.0156, 0.0077,
  NoLimit, , , NoLimit, , ,
  Always_On, Always_On, None, , None, , , None, NoEconomizer, None;
"""
        hvac_vars = """
Output:Variable,Zone_IdealLoads,Zone Ideal Loads Zone Sensible Heating Energy,Hourly;
Output:Variable,Zone_IdealLoads,Zone Ideal Loads Zone Sensible Cooling Energy,Hourly;
"""

    return f"""!- ANSI/ASHRAE Standard 140 (BESTEST) {case_id.upper()} Validation Model
!- Generated by Campus Energy Copilot

Version,24.1;

SimulationControl,
  No, No, No, No, Yes;

Building,
  ASHRAE140_{case_id.upper()},
  0.0,
  Country,
  0.04,
  0.4,
  FullInteriorAndExterior,
  25,
  6;

Timestep,4;

SurfaceConvectionAlgorithm:Inside,TARP;
SurfaceConvectionAlgorithm:Outside,DOE-2;
HeatBalanceAlgorithm,ConductionTransferFunction;
ShadowCalculation,PolygonClipping,Periodic,20,15000;

Site:Location,
  {weather_meta.get('city', 'Golden CO').replace(',', ' ')},
  {weather_meta['latitude']:.4f},
  {weather_meta['longitude']:.4f},
  {weather_meta['time_zone']:.2f},
  {weather_meta['elevation_m']:.2f};

Site:GroundTemperature:BuildingSurface,
  10,10,10,10,10,10,10,10,10,10,10,10;

RunPeriod,
  Annual BESTEST,
  1, 1, 2001,
  12, 31, 2001,
  Monday, No, No, No, Yes, Yes, No;

GlobalGeometryRules,
  UpperLeftCorner,
  CounterClockWise,
  Relative;

ScheduleTypeLimits,Fraction,0,1,Continuous;
ScheduleTypeLimits,Temperature,-50,100,Continuous;
ScheduleTypeLimits,ControlType,0,4,Discrete;

Schedule:Constant,Always_On,Fraction,1.0;
Schedule:Constant,Dual_Ctrl_Type,ControlType,4;

!- ASHRAE 140 Material Properties (Table 5-1 / 5-2)
Material, Plasterboard_12mm, Rough, 0.012, 0.160, 950.0, 840.0, 0.9, 0.6, 0.6;
Material, Plasterboard_10mm, Rough, 0.010, 0.160, 950.0, 840.0, 0.9, 0.6, 0.6;
Material, Fiberglass_66mm, Rough, 0.066, 0.040, 12.0, 840.0, 0.9, 0.6, 0.6;
Material, Fiberglass_111mm, Rough, 0.1118, 0.040, 12.0, 840.0, 0.9, 0.6, 0.6;
Material, Wood_Siding_9mm, Rough, 0.009, 0.140, 530.0, 900.0, 0.9, 0.6, 0.6;
Material, Roof_Deck_19mm, Rough, 0.019, 0.140, 530.0, 900.0, 0.9, 0.6, 0.6;
Material, Timber_Floor_25mm, Rough, 0.025, 0.140, 650.0, 1200.0, 0.9, 0.6, 0.6;
Material, Floor_Ins_1m, Rough, 1.003, 0.040, 0.1, 100.0, 0.9, 0.6, 0.6;
Material, Concrete_Block_100mm, Rough, 0.100, 0.510, 1400.0, 1000.0, 0.9, 0.6, 0.6;
Material, Foam_Ins_61mm, Rough, 0.0615, 0.040, 10.0, 1400.0, 0.9, 0.6, 0.6;
Material, Concrete_Slab_80mm, Rough, 0.080, 1.130, 1400.0, 1000.0, 0.9, 0.6, 0.6;

!- ASHRAE 140 Double Clear Glazing (N-10: official detailed spectral-average layers)
WindowMaterial:Glazing,
  Glass_Type_1,
  SpectralAverage,
  ,
  0.003048,
  0.834,
  0.075,
  0.075,
  0.91325,
  0.082,
  0.082,
  0.0,
  0.84,
  0.84,
  1.0;

WindowMaterial:Gas,
  Air_Space_12mm,
  Air,
  0.012;

{wall_con}
Construction, LTROOF, Roof_Deck_19mm, Fiberglass_111mm, Plasterboard_10mm;
{floor_con}
Construction, DOUBLE_PANE, Glass_Type_1, Air_Space_12mm, Glass_Type_1;

Zone,
  ZONE_ONE,
  0, 0, 0, 0, 1, 1,
  2.7,
  129.6,
  48.0;

BuildingSurface:Detailed,
  ZONE_SOUTH_WALL, Wall, LTWALL, ZONE_ONE, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  0.0, 0.0, 2.7,
  0.0, 0.0, 0.0,
  8.0, 0.0, 0.0,
  8.0, 0.0, 2.7;

BuildingSurface:Detailed,
  ZONE_EAST_WALL, Wall, LTWALL, ZONE_ONE, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  8.0, 0.0, 2.7,
  8.0, 0.0, 0.0,
  8.0, 6.0, 0.0,
  8.0, 6.0, 2.7;

BuildingSurface:Detailed,
  ZONE_NORTH_WALL, Wall, LTWALL, ZONE_ONE, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  8.0, 6.0, 2.7,
  8.0, 6.0, 0.0,
  0.0, 6.0, 0.0,
  0.0, 6.0, 2.7;

BuildingSurface:Detailed,
  ZONE_WEST_WALL, Wall, LTWALL, ZONE_ONE, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  0.0, 6.0, 2.7,
  0.0, 6.0, 0.0,
  0.0, 0.0, 0.0,
  0.0, 0.0, 2.7;

BuildingSurface:Detailed,
  ZONE_ROOF, Roof, LTROOF, ZONE_ONE, , Outdoors, , SunExposed, WindExposed, 0.0, 4,
  0.0, 6.0, 2.7,
  0.0, 0.0, 2.7,
  8.0, 0.0, 2.7,
  8.0, 6.0, 2.7;

BuildingSurface:Detailed,
  ZONE_FLOOR, Floor, LTFLOOR, ZONE_ONE, , Ground, , NoSun, NoWind, 0.0, 4,
  0.0, 0.0, 0.0,
  0.0, 6.0, 0.0,
  8.0, 6.0, 0.0,
  8.0, 0.0, 0.0;

{windows_idf}

OtherEquipment,
  BESTEST_InternalGain,
  None,
  ZONE_ONE,
  Always_On,
  EquipmentLevel,
  200.0, , ,
  0.0,
  0.60,
  0.0;

ZoneInfiltration:DesignFlowRate,
  BESTEST_Infiltration,
  ZONE_ONE,
  Always_On,
  AirChanges/Hour,
  , , ,
  0.5,
  1, 0, 0, 0;
{hvac_block}
Output:SQLite,Simple;
{hvac_vars}
Output:Variable,ZONE_ONE,Zone Mean Air Temperature,Hourly;
"""


def _extract_bestest_sql(sql_path, cfg, is_ff=False):
    require(sql_path.is_file() and sql_path.stat().st_size <= cfg['sql_max_bytes'],
            'Missing or oversized EnergyPlus SQLite database.')
    con = sqlite3.connect(sql_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        dd = con.execute(
            'SELECT ReportDataDictionaryIndex, Name, KeyValue FROM ReportDataDictionary WHERE IsMeter = 0'
        ).fetchall()
        idx_map = {(name, (kv or '').upper()): i for i, name, kv in dd}
        sub = (
            'SELECT t.TimeIndex FROM Time t '
            'JOIN EnvironmentPeriods ep ON t.EnvironmentPeriodIndex = ep.EnvironmentPeriodIndex '
            'WHERE ep.EnvironmentType = 3 AND (t.WarmupFlag IS NULL OR t.WarmupFlag = 0)'
        )

        def stats(var_name, kv):
            rid = idx_map.get((var_name, kv.upper()))
            if rid is None:
                return 0.0, 0.0, 0.0, 0.0
            row = con.execute(
                f'SELECT SUM(Value), MAX(Value), MIN(Value), AVG(Value) '
                f'FROM ReportData WHERE ReportDataDictionaryIndex=? AND TimeIndex IN ({sub})',
                (rid,),
            ).fetchone()
            return tuple(float(x or 0.0) for x in row)

        _, t_max, t_min, t_avg = stats('Zone Mean Air Temperature', 'ZONE_ONE')
        if is_ff:
            return {
                'max_temp_C': round(t_max, 2),
                'min_temp_C': round(t_min, 2),
                'mean_temp_C': round(t_avg, 2),
            }
        h_sum, h_max, _, _ = stats('Zone Ideal Loads Zone Sensible Heating Energy', 'ZONE_IDEALLOADS')
        c_sum, c_max, _, _ = stats('Zone Ideal Loads Zone Sensible Cooling Energy', 'ZONE_IDEALLOADS')
        return {
            'heating_MWh': round(h_sum / 3.6e9, 3),
            'cooling_MWh': round(c_sum / 3.6e9, 3),
            'peak_heating_kW': round(h_max / 3.6e6, 3),
            'peak_cooling_kW': round(c_max / 3.6e6, 3),
            'min_temp_C': round(t_min, 2),
            'max_temp_C': round(t_max, 2),
            'mean_temp_C': round(t_avg, 2),
        }
    finally:
        con.close()


def _in_range(val, lo_hi):
    return lo_hi[0] <= val <= lo_hi[1]


def _extract_gen_loads_mwh(sql_path, cfg):
    """Sum annual Ideal Loads sensible heating & cooling (MWh) from any single-zone IDF SQL."""
    con = sqlite3.connect(sql_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)

        def _sum_var(vname):
            row = con.execute(
                'SELECT SUM(r.Value) FROM ReportData r '
                'JOIN ReportDataDictionary d ON r.ReportDataDictionaryIndex = d.ReportDataDictionaryIndex '
                'WHERE d.Name = ?',
                (vname,),
            ).fetchone()
            return round((float(row[0]) if (row and row[0] is not None) else 0.0) / 3.6e9, 3)

        return {
            'heating_MWh': _sum_var('Zone Ideal Loads Zone Sensible Heating Energy'),
            'cooling_MWh': _sum_var('Zone Ideal Loads Zone Sensible Cooling Energy'),
        }
    finally:
        con.close()


def _build_student_mz_gbxml(heavy=False):
    """Construct a standard gbXML model representing the 8x6x2.7 m single-zone test box."""
    def _poly(pts):
        return '<PlanarGeometry><PolyLoop>' + ''.join(
            f'<CartesianPoint><Coordinate>{x:.4f}</Coordinate><Coordinate>{y:.4f}</Coordinate><Coordinate>{z:.4f}</Coordinate></CartesianPoint>'
            for x, y, z in pts
        ) + '</PolyLoop></PlanarGeometry>'

    if heavy:
        wall_mats = (
            ('m_ws', 'Wood_Siding', 0.009, 0.14, 530.0, 900.0),
            ('m_fm', 'Foam_Ins', 0.0615, 0.04, 10.0, 1400.0),
            ('m_cb', 'Concrete_Block', 0.100, 0.51, 1400.0, 1000.0),
        )
        floor_r = 25.175
        fl_mat = ('m_cs', 'Concrete_Slab', 0.080, 1.13, 1400.0, 1000.0)
    else:
        wall_mats = (
            ('m_ws', 'Wood_Siding', 0.009, 0.14, 530.0, 900.0),
            ('m_fg1', 'Fiberglass_1', 0.066, 0.04, 12.0, 840.0),
            ('m_pb1', 'Plasterboard_1', 0.012, 0.16, 950.0, 840.0),
        )
        floor_r = 25.075
        fl_mat = ('m_tf', 'Timber_Floor', 0.025, 0.14, 650.0, 1200.0)
    roof_mats = (
        ('m_rd', 'Roof_Deck', 0.019, 0.14, 530.0, 900.0),
        ('m_fg2', 'Fiberglass_2', 0.1118, 0.04, 12.0, 840.0),
        ('m_pb2', 'Plasterboard_2', 0.010, 0.16, 950.0, 840.0),
    )

    def _mat_xml(m):
        mid, mn, t, k, d, cp = m
        return (
            f'<Material id="{mid}"><Name>{mn}</Name><Roughness value="Rough"/>'
            f'<Thickness unit="Meters">{t}</Thickness><Conductivity unit="WPerMeterK">{k}</Conductivity>'
            f'<Density unit="KgPerCubicM">{d}</Density><SpecificHeat unit="JPerKgK">{cp}</SpecificHeat>'
            '<Absorptance type="ExtIR">0.9</Absorptance><Absorptance type="ExtSolar">0.6</Absorptance>'
            '<Absorptance type="ExtVisible">0.6</Absorptance></Material>'
        )

    all_mats = ''.join(_mat_xml(m) for m in wall_mats + roof_mats + (fl_mat,))
    all_mats += (
        f'<Material id="m_r25"><Name>Floor_Ins_R25</Name><Roughness value="Rough"/>'
        f'<R-value unit="SquareMeterKPerW">{floor_r}</R-value>'
        '<Absorptance type="ExtIR">0.9</Absorptance><Absorptance type="ExtSolar">0.6</Absorptance>'
        '<Absorptance type="ExtVisible">0.6</Absorptance></Material>'
    )
    w_refs = ''.join(f'<MaterialId materialIdRef="{m[0]}"/>' for m in wall_mats)
    r_refs = ''.join(f'<MaterialId materialIdRef="{m[0]}"/>' for m in roof_mats)
    f_refs = f'<MaterialId materialIdRef="m_r25"/><MaterialId materialIdRef="{fl_mat[0]}"/>'
    glaze_pane = (
        '<Thickness unit="Meters">0.003048</Thickness><Conductivity unit="WPerMeterK">1.0</Conductivity>'
        '<SolarTransmittance>0.834</SolarTransmittance>'
        '<SolarReflectance side="Front">0.075</SolarReflectance><SolarReflectance side="Back">0.075</SolarReflectance>'
        '<VisibleTransmittance>0.91325</VisibleTransmittance>'
        '<VisibleReflectance side="Front">0.082</VisibleReflectance><VisibleReflectance side="Back">0.082</VisibleReflectance>'
        '<Transmittance type="Infrared">0.0</Transmittance>'
        '<Emittance type="ExtIR" side="Front">0.84</Emittance><Emittance type="ExtIR" side="Back">0.84</Emittance>'
    )
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<gbXML lengthUnit="Meters" areaUnit="SquareMeters" volumeUnit="CubicMeters">
  <Campus id="c1">
    <Location><Name>Denver</Name><Latitude>39.83</Latitude><Longitude>-104.65</Longitude></Location>
    <Building id="b1" buildingType="Office"><Name>A140_MZ</Name>
      <Space id="sp1"><Name>Zone</Name><Area>48.0</Area><Volume>129.6</Volume>
        <LightPowerPerArea unit="WPerSquareMeter">0.0</LightPowerPerArea>
        <EquipPowerPerArea unit="WPerSquareMeter">4.166667</EquipPowerPerArea>
        <PeopleNumber>0.0</PeopleNumber>
      </Space>
    </Building>
    <Surface id="s_s" surfaceType="ExteriorWall" constructionIdRef="cw"><AdjacentSpaceId spaceIdRef="sp1"/>{_poly([(0,0,2.7),(0,0,0),(8,0,0),(8,0,2.7)])}
      <Opening id="w1" openingType="FixedWindow" windowTypeIdRef="wt1">{_poly([(0.5,0,2.2),(0.5,0,0.2),(3.5,0,0.2),(3.5,0,2.2)])}</Opening>
      <Opening id="w2" openingType="FixedWindow" windowTypeIdRef="wt1">{_poly([(4.5,0,2.2),(4.5,0,0.2),(7.5,0,0.2),(7.5,0,2.2)])}</Opening>
    </Surface>
    <Surface id="s_e" surfaceType="ExteriorWall" constructionIdRef="cw"><AdjacentSpaceId spaceIdRef="sp1"/>{_poly([(8,0,2.7),(8,0,0),(8,6,0),(8,6,2.7)])}</Surface>
    <Surface id="s_n" surfaceType="ExteriorWall" constructionIdRef="cw"><AdjacentSpaceId spaceIdRef="sp1"/>{_poly([(8,6,2.7),(8,6,0),(0,6,0),(0,6,2.7)])}</Surface>
    <Surface id="s_w" surfaceType="ExteriorWall" constructionIdRef="cw"><AdjacentSpaceId spaceIdRef="sp1"/>{_poly([(0,6,2.7),(0,6,0),(0,0,0),(0,0,2.7)])}</Surface>
    <Surface id="s_r" surfaceType="Roof" constructionIdRef="cr"><AdjacentSpaceId spaceIdRef="sp1"/>{_poly([(0,0,2.7),(8,0,2.7),(8,6,2.7),(0,6,2.7)])}</Surface>
    <Surface id="s_f" surfaceType="ExteriorFloor" constructionIdRef="cf"><AdjacentSpaceId spaceIdRef="sp1"/>{_poly([(0,6,0),(8,6,0),(8,0,0),(0,0,0)])}</Surface>
  </Campus>
  <Construction id="cw"><Name>Wall</Name><LayerId layerIdRef="lw"/></Construction>
  <Construction id="cr"><Name>Roof</Name><LayerId layerIdRef="lr"/></Construction>
  <Construction id="cf"><Name>Floor</Name><LayerId layerIdRef="lf"/></Construction>
  <Layer id="lw">{w_refs}</Layer><Layer id="lr">{r_refs}</Layer><Layer id="lf">{f_refs}</Layer>
  {all_mats}
  <WindowType id="wt1"><Name>DoubleClear</Name><U-value unit="WPerSquareMeterK">3.0</U-value><SolarHeatGainCoeff solarIncidentAngle="0">0.789</SolarHeatGainCoeff>
    <Glaze id="g1">{glaze_pane}</Glaze><Gap id="gp1" gas="Air"><Thickness unit="Meters">0.012</Thickness></Gap><Glaze id="g2">{glaze_pane}</Glaze>
  </WindowType>
</gbXML>'''.encode('utf-8')


def _render_benchmark_html(summary):
    ep_ver = html.escape(str(summary.get('engine_version', '24.1.0')))
    w_name = html.escape(str(summary.get('weather', {}).get('display_name', 'Denver 725650TYCST')))
    passed = summary['passed_checks']
    total = summary['total_checks']
    all_ok = summary['overall_pass']
    gen_sum = summary.get('generator_summary') or {}

    def _gen_row(label_ar, label_en, key):
        g = gen_sum.get(key) or {'passed': 0, 'total': 0}
        ok = g['total'] > 0 and g['passed'] == g['total']
        badge = (
            '<span class="badge b-pass"><span class="ar">✓ مطابق</span><span class="en">✓ PASS</span></span>'
            if ok
            else '<span class="badge b-fail"><span class="ar">✗ فشل</span><span class="en">✗ FAIL</span></span>'
        )
        return (
            f'<tr><td><strong><span class="ar">{label_ar}</span><span class="en">{label_en}</span></strong></td>'
            f'<td><bdi>{g["passed"]} / {g["total"]}</bdi></td><td>{badge}</td></tr>'
        )

    rows = []
    for chk in summary['checks']:
        ok = chk['passed']
        is_info = bool(chk.get('informative_only'))
        if is_info:
            badge = '<span class="badge b-info"><span class="ar">للمقارنة فقط (Annex B8)</span><span class="en">Info Only (Annex B8)</span></span>'
        elif ok:
            badge = '<span class="badge b-pass"><span class="ar">✓ مطابق</span><span class="en">✓ PASS</span></span>'
        else:
            badge = '<span class="badge b-fail"><span class="ar">✗ خارج النطاق</span><span class="en">✗ OUTSIDE</span></span>'
        rows.append(
            f'<tr>'
            f'<td><strong><span class="ar">{html.escape(chk["case_ar"])}</span><span class="en">{html.escape(chk["case_en"])}</span></strong></td>'
            f'<td><span class="ar">{html.escape(chk["metric_ar"])}</span><span class="en">{html.escape(chk["metric_en"])}</span></td>'
            f'<td><bdi><strong>{html.escape(chk["actual_display"])}</strong></bdi></td>'
            f'<td><bdi>{html.escape(chk["reference_display"])}</bdi></td>'
            f'<td>{badge}</td>'
            f'</tr>'
        )

    banner_cls = 'c-ok' if all_ok else 'c-warn'
    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ANSI/ASHRAE Standard 140-2020 Addendum b Verification Report</title>
<style>
:root {{ --bg:#f4f7f5; --card:#fff; --ink:#152b2c; --muted:#4b605c; --accent:#0d5a50; --line:#d5e2db; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:1.25rem; background:var(--bg); color:var(--ink); font:15px/1.6 "Segoe UI",Tahoma,sans-serif; }}
.wrap {{ max-width:1040px; margin:0 auto; display:grid; gap:1rem; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:1.15rem 1.3rem; }}
.cover {{ background:linear-gradient(135deg,#0d5a50 0%,#147a6c 100%); color:#fff; border:none; }}
.cover h1 {{ margin:0 0 .25rem; font-size:1.4rem; }}
.cover small {{ color:#e2f3ee; display:block; }}
.top {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-start; gap:.8rem; }}
.btns {{ display:flex; gap:.5rem; flex-wrap:wrap; }}
button {{ font:inherit; padding:.4rem .85rem; border-radius:8px; border:1px solid #fff; background:rgba(255,255,255,.16); color:#fff; cursor:pointer; font-weight:600; }}
button.primary {{ background:#fff; color:#0d5a50; }}
.callout {{ padding:.75rem 1rem; border-radius:10px; font-weight:600; margin:.5rem 0; }}
.c-ok {{ background:#ecfdf5; border-inline-start:4px solid #0d5a50; color:#065f46; }}
.c-warn {{ background:#fff7ed; border-inline-start:4px solid #d97706; color:#9a3412; }}
table {{ width:100%; border-collapse:collapse; font-size:.9rem; margin-top:.6rem; font-variant-numeric:tabular-nums; }}
th,td {{ border-bottom:1px solid var(--line); padding:.5rem .6rem; text-align:start; }}
th {{ background:#eef5f0; color:var(--accent); }}
.badge {{ display:inline-block; padding:.15rem .55rem; border-radius:999px; font-size:.82rem; font-weight:700; white-space:nowrap; }}
.b-pass {{ background:#dcfce7; color:#166534; }}
.b-fail {{ background:#fee2e2; color:#991b1b; }}
.b-info {{ background:#e0f2fe; color:#075985; }}
html[lang="ar"] .en {{ display:none; }}
html[lang="en"] .ar {{ display:none; }}
@media print {{ .no-print {{ display:none !important; }} body {{ background:#fff; padding:0; }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card cover">
    <div class="top">
      <div>
        <h1><span class="ar">تقرير التحقق مقابل حدود ANSI/ASHRAE Standard 140-2020 Addendum b</span><span class="en">ANSI/ASHRAE Standard 140-2020 Addendum b Verification Report</span></h1>
        <small><span class="ar">محرك EnergyPlus {ep_ver} · الطقس الرسمي: {w_name} · تاريخ الاختبار: {summary['generated_at']}</span><span class="en">Engine: EnergyPlus {ep_ver} · Official Weather: {w_name} · Generated: {summary['generated_at']}</span></small>
      </div>
      <div class="btns no-print">
        <button id="toggle-lang" type="button"><span class="ar">English</span><span class="en">العربية</span></button>
        <button id="btn-print" type="button" class="primary"><span class="ar">طباعة / PDF</span><span class="en">Print / PDF</span></button>
      </div>
    </div>
  </div>
  <div class="card">
    <p class="callout {banner_cls}">
      <span class="ar">النتيجة الإجمالية لاختبارات القبول الرسمية (Addendum b، الجداول A3-1 إلى A3-4): اجتياز <b>{passed} من {total}</b>. هذا التقرير لا يعني اعتماداً رسمياً من ASHRAE، بل يقارن مولّدات المنصة نفسها بالحدود المنشورة.</span>
      <span class="en">Overall Official Acceptance Result (Addendum b, Tables A3-1 to A3-4): Passed <b>{passed} / {total}</b>. This comparison does not constitute official ASHRAE certification; it verifies the platform's own generators against published bounds.</span>
    </p>
    <table>
      <thead><tr>
        <th><span class="ar">المولّد المفحوص</span><span class="en">Generator Tested</span></th>
        <th><span class="ar">الناجح / الإجمالي</span><span class="en">Passed / Total</span></th>
        <th><span class="ar">الحالة</span><span class="en">Status</span></th>
      </tr></thead>
      <tbody>
        {_gen_row('المختبر السنوي (generate_lab_idf)', 'Annual Lab (generate_lab_idf)', 'annual_lab')}
        {_gen_row('متعدد المناطق (generate_multizone_idf)', 'Multi-Zone (generate_multizone_idf)', 'multizone')}
        {_gen_row('النموذج المرجعي (generate_ashrae140_idf)', 'Reference Engine (generate_ashrae140_idf)', 'reference_engine')}
        {_gen_row('تكافؤ حفظ الطاقة متعدد المناطق', 'Multi-Zone 3D Conservation Parity', 'multizone_parity')}
      </tbody>
    </table>
    <table>
      <thead><tr>
        <th><span class="ar">الحالة والمولّد</span><span class="en">Benchmark Case &amp; Generator</span></th>
        <th><span class="ar">المؤشر الهندسي</span><span class="en">Engineering Metric</span></th>
        <th><span class="ar">نتيجة منصتنا</span><span class="en">Platform Output</span></th>
        <th><span class="ar">الحد الرسمي (Addendum b)</span><span class="en">Official Limit (Addendum b)</span></th>
        <th><span class="ar">الحالة</span><span class="en">Status</span></th>
      </tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
    <p style="margin-top:.85rem;font-size:.86rem;color:var(--muted)">
      <span class="ar"><b>المرجع العلمي:</b> الحدود الرسمية للقبول مأخوذة من ASHRAE 140-2020 Addendum b (الجداول A3-1 إلى A3-4) باستخدام طقس المعيار 725650TYCST.epw (NREL BESTEST-GSR). نطاقات Case 600FF (Annex B8) معروضة للمقارنة فقط وليست معيار قبول.</span>
      <span class="en"><b>Scientific Reference:</b> Official acceptance limits are taken from ASHRAE 140-2020 Addendum b (Tables A3-1 to A3-4) using official weather 725650TYCST.epw (NREL BESTEST-GSR). Case 600FF ranges (Annex B8) are shown for comparison only and are not acceptance criteria.</span>
    </p>
  </div>
</div>
<script>
'use strict';
function setReportLang(code) {{
  const next = code === 'en' ? 'en' : 'ar';
  document.documentElement.lang = next;
  document.documentElement.dir = next === 'ar' ? 'rtl' : 'ltr';
  try {{ localStorage.setItem('cec_lang', next); }} catch {{}}
}}
try {{
  const saved = localStorage.getItem('cec_lang');
  if (saved === 'en' || saved === 'ar') setReportLang(saved);
}} catch {{}}
document.getElementById('btn-print').addEventListener('click', () => window.print());
document.getElementById('toggle-lang').addEventListener('click', () => {{
  setReportLang(document.documentElement.lang === 'ar' ? 'en' : 'ar');
}});
</script>
</body>
</html>"""


def run_ashrae140_benchmark(package, job_review, job_run, cfg):
    """Execute ASHRAE 140-2020 Addendum b checks on reference engine AND actual student generators."""
    exe, idd = energyplus_paths(cfg)
    require(exe.is_file() and idd.is_file(), f'EnergyPlus executable or IDD missing: {exe}')
    _, ep_ver = detect_energyplus_version(exe)
    wpath, wmeta = find_bestest_weather(package, cfg)
    lim = load_addendum_b_limits(package)

    def _run_idf_case(tag, idf_text):
        c_run = Path(job_run) / tag
        c_rev = Path(job_review) / 'cases' / tag
        c_run.mkdir(parents=True, exist_ok=True)
        c_rev.mkdir(parents=True, exist_ok=True)
        idf_p = c_run / f'{tag}.idf'
        idf_p.write_text(idf_text, encoding='utf-8')
        shutil.copy2(idf_p, c_rev / f'{tag}.idf')
        epw_copy = c_run / wpath.name
        shutil.copy2(wpath, epw_copy)
        cmd = [str(exe), '-i', str(idd), '-w', str(epw_copy), '-d', str(c_run), str(idf_p)]
        guard = run_monitored(cmd, c_run, c_run, c_rev, cfg, platform_resources())
        for fn in LOGS:
            if (c_run / fn).is_file():
                shutil.copy2(c_run / fn, c_rev / fn)
        err_txt = (c_run / 'eplusout.err').read_text(encoding='utf-8', errors='replace') if (c_run / 'eplusout.err').is_file() else ''
        cnt = error_counts(err_txt)
        require(guard.get('exit_code') == 0 and cnt['fatal_message_markers'] == 0 and cnt['severe_message_markers'] == 0,
                f'EnergyPlus failed on ASHRAE 140 {tag} (fatal={cnt["fatal_message_markers"]}, severe={cnt["severe_message_markers"]}).')
        return c_run / 'eplusout.sql', cnt, guard.get('elapsed_seconds')

    # 1. Reference Engine cases
    case_results = {}
    for cid in ('case600', 'case620', 'case640', 'case900', 'case600ff'):
        sql_p, cnt, elapsed = _run_idf_case(cid, generate_ashrae140_idf(cid, wmeta))
        case_results[cid] = {
            **_extract_bestest_sql(sql_p, cfg, is_ff=(cid == 'case600ff')),
            'error_counts': cnt,
            'elapsed_seconds': elapsed,
        }

    # 2. Student Annual Lab generator (generate_lab_idf) — Cases 600 & 900 (N-06)
    ch2_results = {}
    for cid, heavy in (('ch2_600', False), ('ch2_900', True)):
        lib = ENVELOPE_PRESET_LIBRARY['concrete_block_heavy' if heavy else 'wood_frame_light']
        floor_r = 25.175 if heavy else 25.075
        payload = {
            'preset': 'custom', 'envelope_type': 'custom',
            'custom_constructions': {
                'wall': [dict(m) for m in lib['wall']],
                'roof': [dict(m) for m in lib['roof']],
                'floor': [{'name': 'Floor_Ins_R25', 'r_value': floor_r, 'roughness': 'Rough', 'solar_abs': 0.60}, dict(lib['floor'][1])],
            },
            'glazing_layers': [dict(g) for g in _DETAILED_DOUBLE_CLEAR_GLAZING],
            'internal_gain_radiant_fraction': 0.6,
            'schedule_profile': 'always_on',
            'length_m': 8.0, 'width_m': 6.0, 'height_m': 2.7,
            'window_width_m': 6.0, 'window_height_m': 2.0, 'window_sill_m': 0.2,
            'infiltration_ach': 0.5, 'internal_gain_W': 200.0, 'lighting_W': 0.0,
            'heating_setpoint_C': 20.0, 'cooling_setpoint_C': 27.0, 'timesteps_per_hour': 4,
        }
        idf_txt, _ = generate_lab_idf(package, payload, weather_meta=wmeta)
        sql_p, cnt, elapsed = _run_idf_case(cid, idf_txt)
        ch2_results[cid] = {**_extract_gen_loads_mwh(sql_p, cfg), 'error_counts': cnt, 'elapsed_seconds': elapsed}

    # 3. Student Multi-Zone generator (parse_multizone_gbxml + generate_multizone_idf) — Cases 600 & 900 (N-06)
    mz_results = {}
    for cid, heavy in (('mz_600', False), ('mz_900', True)):
        model = parse_multizone_gbxml(_build_student_mz_gbxml(heavy=heavy), f'{cid}.xml')
        opts = validate_multizone_options({
            'schedule_profile': 'always_on', 'hvac_system': 'ideal_loads',
            'heating_setpoint_C': 20.0, 'cooling_setpoint_C': 27.0,
            'infiltration_ach': 0.5, 'timesteps_per_hour': 4,
            'terrain': 'Country', 'solar_distribution': 'FullInteriorAndExterior',
            'equipment_radiant_fraction': 0.6, 'ground_temperatures_C': [10.0] * 12,
        }, model)
        idf_txt = generate_multizone_idf(model, opts, wmeta)
        sql_p, cnt, elapsed = _run_idf_case(cid, idf_txt)
        mz_results[cid] = {**_extract_gen_loads_mwh(sql_p, cfg), 'error_counts': cnt, 'elapsed_seconds': elapsed}

    # 4. Multi-Zone 3D Coupled-Partition Parity Check
    base_param = {
        'layout': 'grid', 'length_m': 8.0, 'width_m': 6.0, 'height_m': 2.7, 'floors': 1,
        'wall_R_m2K_W': 2.0, 'roof_R_m2K_W': 3.0, 'floor_R_m2K_W': 2.5,
        'window_wwr': 0.25, 'window_U_W_m2K': 2.4, 'window_SHGC': 0.50,
        'lpd_w_m2': 8.0, 'epd_w_m2': 6.0, 'schedule_profile': 'always_on',
    }
    xml_1z, fn_1z = build_parametric_multizone_gbxml({**base_param, 'zones_x': 1, 'zones_y': 1})
    xml_2z, fn_2z = build_parametric_multizone_gbxml({**base_param, 'zones_x': 2, 'zones_y': 1})
    mz_opts = {'schedule_profile': 'always_on', 'hvac_system': 'ideal_loads', 'heating_setpoint_C': 20.0, 'cooling_setpoint_C': 27.0, 'infiltration_ach': 0.5}

    r1_rev, r1_run = Path(job_review) / 'cases' / 'mz_1z', Path(job_run) / 'mz_1z'
    r2_rev, r2_run = Path(job_review) / 'cases' / 'mz_2z', Path(job_run) / 'mz_2z'
    r1_rev.mkdir(parents=True, exist_ok=True); r1_run.mkdir(parents=True, exist_ok=True)
    r2_rev.mkdir(parents=True, exist_ok=True); r2_run.mkdir(parents=True, exist_ok=True)
    res_1z = run_multizone_gbxml(package, r1_rev, r1_run, {'raw_bytes': xml_1z, 'filename': fn_1z, 'options': mz_opts}, cfg, weather_path=wpath, weather_meta=wmeta)
    res_2z = run_multizone_gbxml(package, r2_rev, r2_run, {'raw_bytes': xml_2z, 'filename': fn_2z, 'options': mz_opts}, cfg, weather_path=wpath, weather_meta=wmeta)
    require(res_1z['status'] == 'workflow_completed' and res_2z['status'] == 'workflow_completed',
            'Multi-Zone 3D parity benchmark failed.')

    tot_1z = float(res_1z['results']['annual_total_thermal_kWh'])
    tot_2z = float(res_2z['results']['annual_total_thermal_kWh'])
    parity_diff_pct = (100.0 * abs(tot_2z - tot_1z) / max(1.0, tot_1z))
    int_stor_gj = abs(float((res_2z['results'].get('annual_breakdown') or {}).get('totals_GJ', {}).get('interior_storage_GJ', 0.0)))

    def _chk(gen_key, key, case_ar, case_en, metric_ar, metric_en, val, bounds, tbl):
        return {
            'generator': gen_key, 'key': key,
            'case_ar': case_ar, 'case_en': case_en,
            'metric_ar': metric_ar, 'metric_en': metric_en,
            'actual': val, 'actual_display': f'{val:.3f} MWh',
            'reference_display': f'{bounds[0]:.2f} – {bounds[1]:.2f} MWh ({tbl})',
            'passed': _in_range(val, bounds),
            'informative_only': False,
        }

    c600, c620, c640, c900, c600ff = case_results['case600'], case_results['case620'], case_results['case640'], case_results['case900'], case_results['case600ff']
    checks = [
        # Annual Lab (4 checks)
        _chk('annual_lab', 'ch2_600_h', 'المختبر السنوي — Case 600', 'Annual Lab — Case 600', 'التدفئة السنوية', 'Annual Heating', ch2_results['ch2_600']['heating_MWh'], lim[('low mass', '600', 'heating')], 'Table A3-1'),
        _chk('annual_lab', 'ch2_600_c', 'المختبر السنوي — Case 600', 'Annual Lab — Case 600', 'التبريد السنوي', 'Annual Cooling', ch2_results['ch2_600']['cooling_MWh'], lim[('low mass', '600', 'cooling')], 'Table A3-2'),
        _chk('annual_lab', 'ch2_900_h', 'المختبر السنوي — Case 900', 'Annual Lab — Case 900', 'التدفئة السنوية', 'Annual Heating', ch2_results['ch2_900']['heating_MWh'], lim[('high mass', '900', 'heating')], 'Table A3-3'),
        _chk('annual_lab', 'ch2_900_c', 'المختبر السنوي — Case 900', 'Annual Lab — Case 900', 'التبريد السنوي', 'Annual Cooling', ch2_results['ch2_900']['cooling_MWh'], lim[('high mass', '900', 'cooling')], 'Table A3-4'),
        # Multi-Zone (4 checks)
        _chk('multizone', 'mz_600_h', 'متعدد المناطق — Case 600', 'Multi-Zone — Case 600', 'التدفئة السنوية', 'Annual Heating', mz_results['mz_600']['heating_MWh'], lim[('low mass', '600', 'heating')], 'Table A3-1'),
        _chk('multizone', 'mz_600_c', 'متعدد المناطق — Case 600', 'Multi-Zone — Case 600', 'التبريد السنوي', 'Annual Cooling', mz_results['mz_600']['cooling_MWh'], lim[('low mass', '600', 'cooling')], 'Table A3-2'),
        _chk('multizone', 'mz_900_h', 'متعدد المناطق — Case 900', 'Multi-Zone — Case 900', 'التدفئة السنوية', 'Annual Heating', mz_results['mz_900']['heating_MWh'], lim[('high mass', '900', 'heating')], 'Table A3-3'),
        _chk('multizone', 'mz_900_c', 'متعدد المناطق — Case 900', 'Multi-Zone — Case 900', 'التبريد السنوي', 'Annual Cooling', mz_results['mz_900']['cooling_MWh'], lim[('high mass', '900', 'cooling')], 'Table A3-4'),
        # Reference Engine (8 checks)
        _chk('reference_engine', 'ref_600_h', 'النموذج المرجعي — Case 600', 'Reference — Case 600', 'التدفئة السنوية', 'Annual Heating', c600['heating_MWh'], lim[('low mass', '600', 'heating')], 'Table A3-1'),
        _chk('reference_engine', 'ref_600_c', 'النموذج المرجعي — Case 600', 'Reference — Case 600', 'التبريد السنوي', 'Annual Cooling', c600['cooling_MWh'], lim[('low mass', '600', 'cooling')], 'Table A3-2'),
        _chk('reference_engine', 'ref_620_h', 'النموذج المرجعي — Case 620-600', 'Reference — Case 620-600', 'فرق التدفئة', 'Δ Heating', round(c620['heating_MWh'] - c600['heating_MWh'], 3), lim[('low mass', '620-600', 'heating')], 'Table A3-1'),
        _chk('reference_engine', 'ref_620_c', 'النموذج المرجعي — Case 620-600', 'Reference — Case 620-600', 'فرق التبريد', 'Δ Cooling', round(c620['cooling_MWh'] - c600['cooling_MWh'], 3), lim[('low mass', '620-600', 'cooling')], 'Table A3-2'),
        _chk('reference_engine', 'ref_640_h', 'النموذج المرجعي — Case 640-600', 'Reference — Case 640-600', 'فرق التدفئة', 'Δ Heating', round(c640['heating_MWh'] - c600['heating_MWh'], 3), lim[('low mass', '640-600', 'heating')], 'Table A3-1'),
        _chk('reference_engine', 'ref_640_c', 'النموذج المرجعي — Case 640-600', 'Reference — Case 640-600', 'فرق التبريد', 'Δ Cooling', round(c640['cooling_MWh'] - c600['cooling_MWh'], 3), lim[('low mass', '640-600', 'cooling')], 'Table A3-2'),
        _chk('reference_engine', 'ref_900_h', 'النموذج المرجعي — Case 900', 'Reference — Case 900', 'التدفئة السنوية', 'Annual Heating', c900['heating_MWh'], lim[('high mass', '900', 'heating')], 'Table A3-3'),
        _chk('reference_engine', 'ref_900_c', 'النموذج المرجعي — Case 900', 'Reference — Case 900', 'التبريد السنوي', 'Annual Cooling', c900['cooling_MWh'], lim[('high mass', '900', 'cooling')], 'Table A3-4'),
        # Multi-Zone 3D Parity (1 check)
        {
            'generator': 'multizone_parity', 'key': 'mz_3d_parity',
            'case_ar': 'تكافؤ محرك Multi-Zone 3D (غرفتان مترابطتان مقابل غرفة)', 'case_en': 'Multi-Zone 3D Engine Parity (2 Coupled Zones vs 1 Zone)',
            'metric_ar': 'فارق الحمل السنوي وتوازن الجدار الداخلي', 'metric_en': 'Annual Load Parity & Coupled Partition Storage',
            'actual': round(parity_diff_pct, 2),
            'actual_display': f'Δ = {parity_diff_pct:.2f}% · Partition = {int_stor_gj:.4f} GJ',
            'reference_display': f'Δ ≤ {ASHRAE140_BOUNDS["mz_parity"]["max_load_diff_pct"]:.1f}% · Partition ≤ {ASHRAE140_BOUNDS["mz_parity"]["max_interior_storage_GJ"]:.2f} GJ',
            'passed': parity_diff_pct <= ASHRAE140_BOUNDS['mz_parity']['max_load_diff_pct'] and int_stor_gj <= ASHRAE140_BOUNDS['mz_parity']['max_interior_storage_GJ'],
            'informative_only': False,
        },
        # Informative only (Annex B8 — excluded from acceptance total)
        {
            'generator': 'informative', 'key': 'c600ff_temps',
            'case_ar': 'ASHRAE 140 — Case 600FF (حر بدون تكييف)', 'case_en': 'ASHRAE 140 — Case 600FF (Free-Floating)',
            'metric_ar': 'أعلى / متوسط / أدنى حرارة (للمقارنة فقط)', 'metric_en': 'Max / Mean / Min Temp (Comparison Only)',
            'actual': c600ff['max_temp_C'],
            'actual_display': f"{c600ff['max_temp_C']:.1f} / {c600ff['mean_temp_C']:.1f} / {c600ff['min_temp_C']:.1f} °C",
            'reference_display': 'Annex B8 (informative)',
            'passed': (
                _in_range(c600ff['max_temp_C'], ASHRAE140_BOUNDS['case600ff']['max_temp_C'])
                and _in_range(c600ff['mean_temp_C'], ASHRAE140_BOUNDS['case600ff']['mean_temp_C'])
                and _in_range(c600ff['min_temp_C'], ASHRAE140_BOUNDS['case600ff']['min_temp_C'])
            ),
            'informative_only': True,
        },
    ]

    acceptance = [c for c in checks if not c.get('informative_only')]
    generator_summary = {}
    for gkey in ('annual_lab', 'multizone', 'reference_engine', 'multizone_parity'):
        items = [c for c in acceptance if c['generator'] == gkey]
        generator_summary[gkey] = {'passed': sum(1 for c in items if c['passed']), 'total': len(items)}

    passed_count = sum(1 for c in acceptance if c['passed'])
    summary = {
        'status': 'workflow_completed',
        'kind': 'ashrae140_benchmark',
        'engine_version': ep_ver,
        'generated_at': dt.datetime.now().strftime('%Y-%m-%d %H:%M'),
        'weather': {
            'id': wmeta['id'],
            'display_name': wmeta['display_name'],
            'sha256': wmeta['sha256'],
            'is_colorado_tmy': True,
        },
        'cases': {**case_results, **ch2_results, **mz_results},
        'generator_summary': generator_summary,
        'multizone_parity': {
            'one_zone_total_kWh': round(tot_1z, 2),
            'two_zone_total_kWh': round(tot_2z, 2),
            'diff_pct': round(parity_diff_pct, 3),
            'coupled_interior_storage_GJ': round(int_stor_gj, 5),
        },
        'checks': checks,
        'passed_checks': passed_count,
        'total_checks': len(acceptance),
        'overall_pass': passed_count == len(acceptance),
    }

    dump(Path(job_review) / 'benchmark_summary.json', summary)
    (Path(job_review) / 'benchmark_report.html').write_text(_render_benchmark_html(summary), encoding='utf-8')
    return summary

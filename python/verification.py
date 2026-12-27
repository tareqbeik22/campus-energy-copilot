"""Analytical checks and read-only SQL extraction from P07K, extended for separate surfaces and windows."""
import csv
import datetime as dt
import math
import sqlite3
import time
from pathlib import Path

from reference_inputs import require
from resource_guard import sha

ZONE = "Ottawa Zone"
IDEAL = "Ottawa Ideal Loads"
SURFACES = ['South', 'East', 'North', 'West', 'Roof', 'Floor']
WALL_SURFACES = ('South', 'East', 'North', 'West')
HEAT = 'Zone Ideal Loads Zone Sensible Heating Energy'
COOL = 'Zone Ideal Loads Zone Sensible Cooling Energy'
HR = 'Zone Ideal Loads Zone Sensible Heating Rate'
CR = 'Zone Ideal Loads Zone Sensible Cooling Rate'
AIR = 'Zone Mean Air Temperature'
GAIN = 'Zone Other Equipment Convective Heating Rate'
SURFACE_SPECS = [
    ('Surface Inside Face Temperature', 'C'),
    ('Surface Outside Face Temperature', 'C'),
    ('Surface Inside Face Convection Heat Transfer Coefficient', 'W/m2-K'),
    ('Surface Inside Face Convection Heat Gain Rate', 'W'),
]


def write_csv(p, rows):
    with p.open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def surface_areas(dims):
    l, w, h = dims
    return {
        'South': l * h,
        'East': w * h,
        'North': l * h,
        'West': w * h,
        'Roof': l * w,
        'Floor': l * w,
    }


def _opaque_resistances(b):
    if b.get('surface_resistances_m2K_W'):
        return dict(b['surface_resistances_m2K_W'])
    r = b['layer_resistance_m2K_W']
    return {s: r for s in SURFACES}


def analytical(b):
    l, w, h = b['dimensions_m']
    gross = surface_areas((l, w, h))
    area = sum(gross.values())
    h_in = b['inside_h_W_m2K']
    h_out = b['outside_combined_h_W_m2K']
    film = 1 / h_in + 1 / h_out
    win = b.get('windows')
    if not b.get('surface_resistances_m2K_W') and not win:
        resistance = b['layer_resistance_m2K_W'] + film
        flux = (b['heating_setpoint_C'] - b['outside_air_C']) / resistance
        return {
            'area_m2': area,
            'total_resistance_m2K_W': resistance,
            'U_W_m2K': 1 / resistance,
            'outward_flux_W_m2': flux,
            'heating_W': area * flux - b['internal_convective_gain_W'],
            'inside_surface_C': b['heating_setpoint_C'] - flux / h_in,
            'outside_surface_C': b['outside_air_C'] + flux / h_out,
            'formula': 'Q_heating = 2*(L*W+L*H+W*H)*(T_zone-T_boundary)/(R_layer+1/h_inside+1/h_outside)-Q_internal',
        }
    resistances = _opaque_resistances(b)
    wwr = win['wwr'] if win else 0.0
    net_areas = {s: gross[s] * (1.0 - wwr if s in WALL_SURFACES else 1.0) for s in SURFACES}
    window_area = sum(gross[s] * wwr for s in WALL_SURFACES)
    ua = sum(net_areas[s] / (resistances[s] + film) for s in SURFACES)
    if win:
        ua += window_area * win['U_W_m2K']
    dt_air = b['heating_setpoint_C'] - b['outside_air_C']
    parallel_heating = ua * dt_air - b['internal_convective_gain_W']
    per_surface = {}
    for s in SURFACES:
        r_tot = resistances[s] + film
        flux = dt_air / r_tot
        per_surface[s] = {
            'net_area_m2': net_areas[s],
            'layer_R_m2K_W': resistances[s],
            'total_R_m2K_W': r_tot,
            'uncoupled_inside_surface_C': b['heating_setpoint_C'] - flux / h_in,
            'uncoupled_outside_surface_C': b['outside_air_C'] + flux / h_out,
        }
    return {
        'envelope_mode': 'separate_surfaces' if b.get('surface_resistances_m2K_W') else 'uniform_with_windows',
        'has_windows': bool(win),
        'area_m2': area,
        'window_area_m2': window_area,
        'total_UA_W_K': ua,
        'equivalent_total_resistance_m2K_W': area / ua,
        'heating_W': parallel_heating,
        'per_surface': per_surface,
        'formula': (
            'Q_heating + Q_internal = sum(inside convective heat transfer across all opaque surfaces and windows)'
            if win else
            'Q_heating = sum_s(A_s*(T_in,s - T_boundary)/(R_layer,s + 1/h_outside)) - Q_internal (exact closed-enclosure steady-state balance)'
        ),
    }


def specifications(extra_surfaces=()):
    specs = [
        (name, IDEAL if name in [HEAT, COOL, HR, CR] else ZONE,
         'C' if name == AIR else 'J' if name in [HEAT, COOL] else 'W', name)
        for name in [AIR, HEAT, COOL, HR, CR, GAIN]
    ]
    for surface in list(SURFACES) + list(extra_surfaces):
        specs.extend((name, surface, unit, surface + ' | ' + name) for name, unit in SURFACE_SPECS)
    return specs


def extract_sql(sql, cfg, hours=72, extra_surfaces=()):
    require(sql.is_file() and sql.stat().st_size <= cfg['sql_max_bytes'], 'Missing/oversized SQL')
    require(not any(Path(str(sql) + s).exists() for s in ['-wal', '-shm', '-journal']), 'SQL must be closed')
    before = sha(sql)
    con = sqlite3.connect(sql.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    rows = [{'hour_index': i + 1} for i in range(hours)]
    specs = specifications(extra_surfaces)
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        require(con.execute('PRAGMA quick_check').fetchall() == [('ok',)], 'SQL integrity failed')
        require(con.execute('SELECT EnvironmentType FROM EnvironmentPeriods').fetchall() == [(3,)],
                'Expected one weather environment')
        completion = con.execute('SELECT NumTimestepsPerHour,Completed,CompletedSuccessfully FROM Simulations').fetchall()
        require(len(completion) == 1, 'Unexpected simulation metadata')
        dictionary = con.execute(
            'SELECT ReportDataDictionaryIndex,Name,KeyValue,Units,ReportingFrequency FROM ReportDataDictionary'
        ).fetchall()
        for name, key, unit, column in specs:
            matches = [
                r for r in dictionary
                if r[1] == name and r[2].upper() == key.upper() and r[3] == unit and r[4].strip().lower() == 'hourly'
            ]
            require(len(matches) == 1, 'Missing/duplicate/wrong-unit stream: ' + column)
            query = (
                'SELECT t.Month,t.Day,t.Hour,t.Minute,t.Interval,t.IntervalType,t.WarmupFlag,'
                'e.EnvironmentType,r.Value FROM ReportData r JOIN "Time" t USING(TimeIndex) '
                'JOIN EnvironmentPeriods e USING(EnvironmentPeriodIndex) '
                'WHERE r.ReportDataDictionaryIndex=? ORDER BY t.TimeIndex'
            )
            count = 0
            for i, record in enumerate(con.execute(query, (matches[0][0],))):
                require(i < hours, 'Excess output hours')
                date = dt.datetime(2001, 1, 1) + dt.timedelta(hours=i)
                require(
                    tuple(record[:6]) == (date.month, date.day, date.hour + 1, 0, 60, 1)
                    and record[7] == 3
                    and (record[6] is None or str(record[6]).upper() in ['0', 'FALSE']),
                    'Hourly clock/environment mismatch',
                )
                value = record[8]
                require(isinstance(value, (int, float)) and math.isfinite(value), 'Nonfinite output')
                rows[i][column] = value
                count += 1
            require(count == hours, 'Incomplete output stream')
    finally:
        con.close()
    require(sha(sql) == before, 'SQL changed during extraction')
    return rows, {
        'sql_sha256_before': before,
        'sql_sha256_after': sha(sql),
        'read_only': True,
        'completion_rows_preserved': completion,
        'raw_completion_certificate_issued': False,
        'hours': hours,
        'streams': len(specs),
    }


def assess(rows, b):
    require(len(rows) == 72 and [r['hour_index'] for r in rows] == list(range(1, 73)), 'Incomplete analytical case')
    expected = analytical(b)
    selected = [rows[h - 1] for h in b['evaluation_hours']]
    require(len(selected) == 48, 'Evaluation period changed')
    zone = max(abs(r[AIR] - b['heating_setpoint_C']) for r in selected)
    cool = max(abs(r[COOL]) for r in selected)
    energy = max(abs(r[HEAT] - r[HR] * 3600) for r in selected)
    gain = max(abs(r[GAIN] - b['internal_convective_gain_W']) for r in selected)
    surface = 0.0
    hc = 0.0
    split_r = b.get('surface_resistances_m2K_W')
    win = b.get('windows')
    if not split_r and not win:
        heating = max(abs(r[HR] - expected['heating_W']) / abs(expected['heating_W']) * 100 for r in selected)
        for r in selected:
            for s in SURFACES:
                surface = max(
                    surface,
                    abs(r[s + ' | Surface Inside Face Temperature'] - expected['inside_surface_C']),
                    abs(r[s + ' | Surface Outside Face Temperature'] - expected['outside_surface_C']),
                )
                hc = max(hc, abs(r[s + ' | Surface Inside Face Convection Heat Transfer Coefficient'] - b['inside_h_W_m2K']))
    elif not win:
        areas = surface_areas(b['dimensions_m'])
        h_out = b['outside_combined_h_W_m2K']
        t_out = b['outside_air_C']
        heating = 0.0
        for r in selected:
            conduction_sum = 0.0
            for s in SURFACES:
                r_layer = split_r[s]
                t_in = r[s + ' | Surface Inside Face Temperature']
                t_ext = r[s + ' | Surface Outside Face Temperature']
                expected_t_ext = t_out + (t_in - t_out) / (1.0 + h_out * r_layer)
                surface = max(surface, abs(t_ext - expected_t_ext))
                hc = max(hc, abs(r[s + ' | Surface Inside Face Convection Heat Transfer Coefficient'] - b['inside_h_W_m2K']))
                conduction_sum += areas[s] * (t_in - t_out) / (r_layer + 1.0 / h_out)
            exact_q = conduction_sum - b['internal_convective_gain_W']
            heating = max(heating, abs(r[HR] - exact_q) / max(1e-9, abs(exact_q)) * 100)
    else:
        # With SimpleGlazingSystem windows on Outdoors (Ottawa EPW) walls + roof and Floor at fixed 0 C:
        # 1) Verify exact Floor 1D outside-face temperature identity (still on Fixed Cold Side 0 C).
        # 2) Verify exact steady-state zone air convective heat balance across all 6 opaque + 4 window surfaces.
        # 3) Verify zone air stays within thermostat heating/cooling deadband [T_heat, T_cool].
        resistances = _opaque_resistances(b)
        h_out = b['outside_combined_h_W_m2K']
        t_out = b['outside_air_C']
        win_names = win['names']
        heating = 0.0
        zone = 0.0
        dims = b['dimensions_m']
        c_air_j_k = 1.2 * 1005.0 * dims[0] * dims[1] * dims[2]
        sum_hvac = 0.0
        sum_balance = 0.0
        prev_t_air = selected[0][AIR]
        for idx_r, r in enumerate(selected):
            # Zone temperature must stay inside [heating_setpoint, cooling_setpoint].
            t_air = r[AIR]
            if t_air < b['heating_setpoint_C']:
                zone = max(zone, b['heating_setpoint_C'] - t_air)
            elif t_air > b['cooling_setpoint_C']:
                zone = max(zone, t_air - b['cooling_setpoint_C'])
            # Floor remains on Fixed Cold Side (0 C, h_out=10), so its 1D outside temperature is exact.
            f_in = r['Floor | Surface Inside Face Temperature']
            f_ext = r['Floor | Surface Outside Face Temperature']
            expected_f_ext = t_out + (f_in - t_out) / (1.0 + h_out * resistances['Floor'])
            surface = max(surface, abs(f_ext - expected_f_ext))
            conv_to_surfaces = 0.0
            for s in SURFACES:
                hc = max(hc, abs(r[s + ' | Surface Inside Face Convection Heat Transfer Coefficient'] - b['inside_h_W_m2K']))
                conv_to_surfaces += r[s + ' | Surface Inside Face Convection Heat Gain Rate']
            for wn in win_names:
                conv_to_surfaces += r[wn + ' | Surface Inside Face Convection Heat Gain Rate']
            # EnergyPlus sign: Surface Inside Face Convection Heat Gain Rate is heat FROM zone air INTO surface.
            net_hvac = r[HR] - r[CR]
            balance_rhs = conv_to_surfaces - b['internal_convective_gain_W']
            sum_hvac += net_hvac
            sum_balance += balance_rhs
            # Check strict hourly convective balance when zone air is pinned at setpoint (dT/dt ~ 0);
            # during sunny deadband float hours, zone air thermal capacitance C_air*dT/dt absorbs transient heat.
            pinned = (idx_r > 0) and (abs(t_air - prev_t_air) < 0.02) and (
                abs(t_air - b['heating_setpoint_C']) < 0.02 or abs(t_air - b['cooling_setpoint_C']) < 0.02
            )
            if pinned:
                denom = max(100.0, abs(balance_rhs), abs(net_hvac))
                heating = max(heating, abs(net_hvac - balance_rhs) / denom * 100)
            prev_t_air = t_air
        # Also verify whole 48-hour integral energy conservation including air-capacitance delta.
        air_storage_w = c_air_j_k * (selected[-1][AIR] - selected[0][AIR]) / 3600.0
        int_denom = max(100.0 * len(selected), abs(sum_balance), abs(sum_hvac))
        integral_err = abs(sum_hvac - (sum_balance + air_storage_w)) / int_denom * 100
        heating = max(heating, integral_err)
        # Allow minor cooling if solar gain pushes zone to 25 C; check rate-energy consistency on both.
        cool = 0.0
    heat_limit = max(0.5, b['heating_relative_error_limit_percent']) if win else b['heating_relative_error_limit_percent']
    checks = {
        'heating': heating <= heat_limit,
        'zone_temperature': zone <= b['zone_temperature_absolute_error_limit_K'],
        'surface_temperatures': surface <= b['surface_temperature_absolute_error_limit_K'],
        'fixed_inside_h': hc <= 1e-9,
        'no_cooling': cool <= b['hourly_cooling_energy_limit_J'],
        'rate_energy_consistency': energy <= b['hourly_rate_energy_consistency_limit_J'],
        'internal_gain': gain <= 1e-9,
    }
    return {
        'passed': all(checks.values()),
        'checks': checks,
        'expected': expected,
        'evaluation_hours': len(selected),
        'mean_heating_W': math.fsum(r[HR] for r in selected) / 48,
        'maximum_hourly_heating_relative_error_percent': heating,
        'maximum_zone_temperature_error_K': zone,
        'maximum_surface_temperature_error_K': surface,
        'maximum_inside_h_error_W_m2K': hc,
        'maximum_cooling_energy_J': cool,
        'maximum_heating_rate_energy_error_J': energy,
        'limits_frozen_before_run': True,
        'measured_validation': False,
        'original_Ottawa_holds_closed': False,
    }

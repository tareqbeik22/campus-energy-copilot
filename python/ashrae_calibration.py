"""General Single-CSV EnergyPlus Calibration Engine (ASHRAE Guideline 14).

Supports uploading a single hourly observed CSV (such as winter + summer weeks
with an internal calibration/validation split and optional setpoint schedules),
running real EnergyPlus 24.1.0 physical parameter sweeps on the student's active
building and active weather file, computing official ASHRAE Guideline 14 hourly
metrics (NMBE % <= 10%, CV(RMSE) % <= 30%), checking outdoor weather alignment,
and exporting a bilingual interactive HTML report, comparison CSV, and JSON.
"""

import base64
import binascii
import csv
import datetime as dt
import html
import io
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import time

from building_profiles import overhang_idf
from chapter2_lab import LAB_LIMITS, validate_lab_spec
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from simulate_box import LOGS
from weather_epw import default_ottawa_weather
from runtime_resources import energyplus_paths, platform_resources

ASHRAE_MAX_BYTES = 5 * 1024 * 1024
ASHRAE_REQUEST_LIMIT = (4 * ((ASHRAE_MAX_BYTES + 2) // 3)) + 32768
ASHRAE_NMBE_LIMIT_PCT = 10.0
ASHRAE_CVRMSE_LIMIT_PCT = 30.0

ZONE = 'Calibrated Zone'
IDEAL = 'Calibrated Ideal Loads'

TIMESTAMP_CANDIDATES = (
    'interval_end_local_standard_time',
    'date/time',
    'datetime',
    'timestamp',
    'interval_start_utc',
    'time',
)

TARGET_PRIORITY = (
    ('target_hvac_electricity_kwh', 'electric_hvac_kwh', 'kWh'),
    ('hvac_electricity_kwh', 'electric_hvac_kwh', 'kWh'),
    ('total_hvac_kwh', 'electric_hvac_kwh', 'kWh'),
    ('hvac_kwh', 'electric_hvac_kwh', 'kWh'),
    ('electricity_kwh', 'electric_hvac_kwh', 'kWh'),
    ('target_kwh', 'electric_hvac_kwh', 'kWh'),
    ('target_heating_electricity_kwh', 'heating_only_kwh', 'kWh'),
    ('heating_electricity_kwh', 'heating_only_kwh', 'kWh'),
    ('heating_kwh', 'heating_only_kwh', 'kWh'),
    ('target_cooling_electricity_kwh', 'cooling_only_kwh', 'kWh'),
    ('cooling_electricity_kwh', 'cooling_only_kwh', 'kWh'),
    ('cooling_kwh', 'cooling_only_kwh', 'kWh'),
    ('sensible_heating_w', 'thermal_heating_w', 'W'),
    ('heating_w', 'thermal_heating_w', 'W'),
    ('cooling_w', 'thermal_cooling_w', 'W'),
    ('hvac_w', 'thermal_total_w', 'W'),
    ('load_w', 'thermal_total_w', 'W'),
)

CALIBRATION_MODES = ('envelope_infiltration', 'envelope_r', 'infiltration', 'thermal_mass')

_MDH_RE = re.compile(r'^\s*(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$')
_ISO_RE = re.compile(
    r'^\s*(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?(?:Z|[+-]\d{2}:?\d{2})?\s*$'
)


def sanitize_csv_filename(name):
    raw = Path(str(name or 'calibration.csv')).name
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '_', raw).strip('._')
    if not cleaned:
        cleaned = 'calibration.csv'
    if not cleaned.lower().endswith('.csv'):
        cleaned += '.csv'
    return cleaned[:96]


def decode_ashrae_csv_base64(encoded):
    require(isinstance(encoded, str) and bool(encoded), 'Provide a CSV file payload.')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('Invalid CSV base64 payload.') from exc
    require(0 < len(data) <= ASHRAE_MAX_BYTES,
            f'CSV file must contain between 1 byte and {ASHRAE_MAX_BYTES // (1024 * 1024)} MB.')
    return data


def _parse_float(value):
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _parse_timestamp_key(raw_ts, is_interval_start=False):
    """Parse an hourly timestamp into (month, day, hour) with hour in 1..24."""
    text = str(raw_ts or '').strip()
    m = _MDH_RE.match(text)
    if m:
        month, day, hour, minute = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        if minute != 0:
            return None
        try:
            dt.date(2001, month, day)
        except ValueError:
            return None
        if is_interval_start:
            if not (0 <= hour <= 23):
                return None
            return (month, day, hour + 1)
        if not (1 <= hour <= 24):
            return None
        return (month, day, hour)

    m = _ISO_RE.match(text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hour, minute = int(m.group(4)), int(m.group(5))
        if minute != 0:
            return None
        try:
            d = dt.date(year, month, day)
        except ValueError:
            return None
        # Normalize Feb 29 to Feb 28 for EnergyPlus standard 365-day year.
        if month == 2 and day == 29:
            d = dt.date(2001, 2, 28)
            month, day = 2, 28
        if is_interval_start:
            if not (0 <= hour <= 23):
                return None
            return (month, day, hour + 1)
        if hour == 0:
            prev = d - dt.timedelta(days=1)
            return (prev.month, prev.day, 24)
        if 1 <= hour <= 24:
            return (month, day, hour)
    return None


def _hour_of_year_index(month, day, hour):
    """Return 0-based hour index (0..8759) in standard non-leap year 2001."""
    doy = (dt.date(2001, month, day) - dt.date(2001, 1, 1)).days
    return doy * 24 + (hour - 1)


def _infer_target_mode(col_name):
    low = col_name.strip().lower()
    for candidate, mode, unit in TARGET_PRIORITY:
        if low == candidate:
            return mode, unit
    if low.endswith('_w') or low.endswith('(w)') or 'watt' in low:
        if 'cool' in low and 'heat' not in low:
            return 'thermal_cooling_w', 'W'
        if 'heat' in low and 'cool' not in low:
            return 'thermal_heating_w', 'W'
        return 'thermal_total_w', 'W'
    if 'cool' in low and 'heat' not in low and 'hvac' not in low:
        return 'cooling_only_kwh', 'kWh'
    if 'heat' in low and 'cool' not in low and 'hvac' not in low:
        return 'heating_only_kwh', 'kWh'
    return 'electric_hvac_kwh', 'kWh'


def _normalize_split(raw):
    low = str(raw or '').strip().lower()
    if low in ('calibration', 'cal', 'train', 'training', 'fit'):
        return 'calibration'
    if low in ('validation', 'val', 'holdout', 'test', 'verify', 'verification'):
        return 'validation'
    return None


def _compute_date_windows(keys):
    """Group sorted (month, day, hour) keys into contiguous calendar date windows."""
    unique_days = sorted({(m, d) for m, d, _ in keys})
    if not unique_days:
        return []
    windows = []
    start = prev = dt.date(2001, unique_days[0][0], unique_days[0][1])
    for m, d in unique_days[1:]:
        cur = dt.date(2001, m, d)
        # Merge windows that are within 2 days of each other to minimize warmup overhead.
        if (cur - prev).days <= 2:
            prev = cur
        else:
            windows.append((start, prev))
            start = prev = cur
    windows.append((start, prev))
    out = []
    for s, e in windows:
        day_count = (e - s).days + 1
        hours_in = sum(
            1 for m, d, _ in keys
            if s <= dt.date(2001, m, d) <= e
        )
        out.append({
            'start_month': s.month,
            'start_day': s.day,
            'end_month': e.month,
            'end_day': e.day,
            'start_label': f'{s.month:02d}/{s.day:02d}',
            'end_label': f'{e.month:02d}/{e.day:02d}',
            'days': day_count,
            'observed_hours': hours_in,
        })
    return out


def parse_ashrae_csv(raw_bytes, target_column=None):
    """Parse a single hourly calibration CSV with auto-detected schema and splits."""
    require(isinstance(raw_bytes, (bytes, bytearray)) and 0 < len(raw_bytes) <= ASHRAE_MAX_BYTES,
            'CSV payload is empty or exceeds size limit.')
    try:
        text = raw_bytes.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValueError('CSV file must be UTF-8 encoded.') from exc

    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip() for h in (reader.fieldnames or []) if h and h.strip()]
    require(len(headers) >= 2, 'CSV must contain a header row with at least 2 columns (timestamp and target).')
    header_map = {h.lower(): h for h in headers}

    ts_col = None
    for cand in TIMESTAMP_CANDIDATES:
        if cand in header_map:
            ts_col = header_map[cand]
            break
    if ts_col is None:
        # Fallback: check if first column contains recognizable timestamps.
        ts_col = headers[0]
    is_interval_start = 'start' in ts_col.lower()

    raw_rows = list(reader)
    require(len(raw_rows) >= 4, 'CSV must contain at least 4 hourly data rows.')

    # Identify all numeric columns for dropdown selection.
    numeric_cols = []
    sample_check = raw_rows[:min(40, len(raw_rows))]
    for col in headers:
        if col == ts_col:
            continue
        vals = [_parse_float(r.get(col)) for r in sample_check]
        if sum(v is not None for v in vals) >= max(1, len(sample_check) // 2):
            numeric_cols.append(col)
    require(bool(numeric_cols), 'No numeric target column found in the CSV.')

    if target_column:
        if target_column in headers:
            chosen_target = target_column
        elif target_column.lower() in header_map:
            chosen_target = header_map[target_column.lower()]
        else:
            raise ValueError(f'Requested target column not found: {target_column}')
    else:
        chosen_target = None
        for cand, _, _ in TARGET_PRIORITY:
            if cand in header_map and header_map[cand] in numeric_cols:
                chosen_target = header_map[cand]
                break
        if chosen_target is None:
            # Avoid picking outdoor temp / setpoint columns as target if another numeric column exists.
            skip_hints = ('outdoor', 'setpoint', 'temp', 'inlet', 'outlet', 'flow')
            non_temp = [c for c in numeric_cols if not any(h in c.lower() for h in skip_hints)]
            chosen_target = non_temp[0] if non_temp else numeric_cols[0]

    target_mode, target_unit = _infer_target_mode(chosen_target)
    split_col = header_map.get('split') or header_map.get('dataset') or header_map.get('subset')
    season_col = header_map.get('season')
    heat_sp_col = header_map.get('heating_setpoint_c')
    cool_sp_col = header_map.get('cooling_setpoint_c')
    outdoor_col = header_map.get('outdoor_air_temperature_c') or header_map.get('outdoor_temp_c')
    zone_t_col = header_map.get('target_zone_air_temperature_c') or header_map.get('zone_air_temperature_c')

    rows = []
    seen_keys = set()
    invalid_samples = []
    duplicate_count = 0

    for line_no, raw in enumerate(raw_rows, start=2):
        ts_val = raw.get(ts_col, '')
        key = _parse_timestamp_key(ts_val, is_interval_start=is_interval_start)
        if key is None:
            if len(invalid_samples) < 8:
                invalid_samples.append(f'Line {line_no}: unparseable timestamp "{ts_val}"')
            continue
        if key in seen_keys:
            duplicate_count += 1
            if len(invalid_samples) < 8:
                invalid_samples.append(f'Line {line_no}: duplicate timestamp {key[0]:02d}/{key[1]:02d} {key[2]:02d}:00:00')
            continue
        obs = _parse_float(raw.get(chosen_target))
        if obs is None:
            if len(invalid_samples) < 8:
                invalid_samples.append(f'Line {line_no}: non-numeric value in "{chosen_target}"')
            continue
        seen_keys.add(key)
        split_val = _normalize_split(raw.get(split_col)) if split_col else None
        season_val = str(raw.get(season_col) or '').strip().lower() if season_col else ''
        rows.append({
            'key': key,
            'hoy': _hour_of_year_index(*key),
            'timestamp': f'{key[0]:02d}/{key[1]:02d} {key[2]:02d}:00:00',
            'observed': obs,
            'split': split_val,
            'season': season_val or ('winter' if key[0] in (11, 12, 1, 2, 3) else 'summer' if key[0] in (5, 6, 7, 8, 9) else 'shoulder'),
            'heating_setpoint_c': _parse_float(raw.get(heat_sp_col)) if heat_sp_col else None,
            'cooling_setpoint_c': _parse_float(raw.get(cool_sp_col)) if cool_sp_col else None,
            'outdoor_temp_c': _parse_float(raw.get(outdoor_col)) if outdoor_col else None,
            'zone_temp_c': _parse_float(raw.get(zone_t_col)) if zone_t_col else None,
        })

    require(len(rows) >= 4, 'Fewer than 4 valid timestamped rows could be parsed from the CSV.')
    rows.sort(key=lambda r: r['hoy'])

    has_explicit_cal = any(r['split'] == 'calibration' for r in rows)
    has_explicit_val = any(r['split'] == 'validation' for r in rows)
    if split_col and has_explicit_cal and has_explicit_val:
        split_source = 'csv_column'
        for r in rows:
            if r['split'] is None:
                r['split'] = 'calibration'
    else:
        split_source = 'auto_70_30'
        # Split chronologically 70/30 inside each contiguous window so multi-season CSVs validate every season.
        windows = _compute_date_windows([r['key'] for r in rows])
        for win in windows:
            s_date = dt.date(2001, win['start_month'], win['start_day'])
            e_date = dt.date(2001, win['end_month'], win['end_day'])
            subset = [r for r in rows if s_date <= dt.date(2001, r['key'][0], r['key'][1]) <= e_date]
            cut = max(1, min(len(subset) - 1, int(round(len(subset) * 0.70)))) if len(subset) >= 2 else len(subset)
            for idx, r in enumerate(subset):
                r['split'] = 'calibration' if idx < cut else 'validation'

    windows = _compute_date_windows([r['key'] for r in rows])
    cal_count = sum(1 for r in rows if r['split'] == 'calibration')
    val_count = sum(1 for r in rows if r['split'] == 'validation')
    require(cal_count >= 2, 'Calibration split must contain at least 2 hourly rows.')

    seasons = sorted({r['season'] for r in rows})
    has_setpoints = (
        heat_sp_col is not None and cool_sp_col is not None
        and sum(1 for r in rows if r['heating_setpoint_c'] is not None and r['cooling_setpoint_c'] is not None) >= len(rows) // 2
    )
    has_outdoor = outdoor_col is not None and sum(1 for r in rows if r['outdoor_temp_c'] is not None) >= len(rows) // 2
    obs_vals = [r['observed'] for r in rows]

    return {
        'rows': rows,
        'meta': {
            'timestamp_column': ts_col,
            'target_column': chosen_target,
            'target_mode': target_mode,
            'target_unit': target_unit,
            'numeric_columns': numeric_cols,
            'split_source': split_source,
            'split_column': split_col,
            'total_csv_rows': len(raw_rows),
            'valid_rows': len(rows),
            'invalid_rows': len(raw_rows) - len(rows),
            'duplicate_timestamps': duplicate_count,
            'invalid_samples': invalid_samples,
            'calibration_rows': cal_count,
            'validation_rows': val_count,
            'date_windows': windows,
            'seasons': seasons,
            'has_setpoint_schedules': has_setpoints,
            'has_outdoor_temp': has_outdoor,
            'has_zone_temp': zone_t_col is not None,
            'observed_mean': round(sum(obs_vals) / len(obs_vals), 4),
            'observed_min': round(min(obs_vals), 4),
            'observed_max': round(max(obs_vals), 4),
        },
    }


def preview_ashrae_csv(raw_bytes, filename='calibration.csv', target_column=None):
    """Validate and summarize a single uploaded CSV without running EnergyPlus."""
    parsed = parse_ashrae_csv(raw_bytes, target_column=target_column)
    return {
        'status': 'ready',
        'filename': sanitize_csv_filename(filename),
        'sha256': sha_bytes(raw_bytes),
        **parsed['meta'],
    }


def sha_bytes(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def ashrae_metrics(observed, simulated):
    """Compute official ASHRAE Guideline 14 hourly metrics (NMBE % & CV(RMSE) %)."""
    n = len(observed)
    if n == 0 or len(simulated) != n:
        return {
            'n': 0,
            'observed_mean': 0.0,
            'simulated_mean': 0.0,
            'bias': 0.0,
            'mae': 0.0,
            'rmse': 0.0,
            'nmbe_pct': None,
            'cv_rmse_pct': None,
            'nmbe_pass': False,
            'cv_rmse_pass': False,
            'ashrae_pass': False,
        }
    obs_mean = sum(observed) / n
    sim_mean = sum(simulated) / n
    diffs_obs_minus_sim = [y - yhat for y, yhat in zip(observed, simulated)]
    bias = sum(yhat - y for y, yhat in zip(observed, simulated)) / n
    mae = sum(abs(d) for d in diffs_obs_minus_sim) / n
    sq_sum = sum(d * d for d in diffs_obs_minus_sim)
    rmse = math.sqrt(sq_sum / n)

    if n > 1 and abs(obs_mean) > 1e-9:
        # ASHRAE Guideline 14 hourly formulas with p = 1 (n - 1 denominator).
        nmbe_pct = (sum(diffs_obs_minus_sim) / ((n - 1) * obs_mean)) * 100.0
        cv_rmse_pct = (math.sqrt(sq_sum / (n - 1)) / abs(obs_mean)) * 100.0
        nmbe_pass = abs(nmbe_pct) <= ASHRAE_NMBE_LIMIT_PCT
        cv_rmse_pass = cv_rmse_pct <= ASHRAE_CVRMSE_LIMIT_PCT
        ashrae_pass = nmbe_pass and cv_rmse_pass
    else:
        nmbe_pct = None
        cv_rmse_pct = None
        nmbe_pass = False
        cv_rmse_pass = False
        ashrae_pass = False

    return {
        'n': n,
        'observed_mean': round(obs_mean, 4),
        'simulated_mean': round(sim_mean, 4),
        'bias': round(bias, 4),
        'mae': round(mae, 4),
        'rmse': round(rmse, 4),
        'nmbe_pct': round(nmbe_pct, 2) if nmbe_pct is not None else None,
        'cv_rmse_pct': round(cv_rmse_pct, 2) if cv_rmse_pct is not None else None,
        'nmbe_pass': nmbe_pass,
        'cv_rmse_pass': cv_rmse_pass,
        'ashrae_pass': ashrae_pass,
    }


def _build_candidates(base_spec, mode):
    """Build discrete physical EnergyPlus calibration candidates around the student's building."""
    w_r = base_spec['wall_R_m2K_W']
    r_r = base_spec['roof_R_m2K_W']
    f_r = base_spec['floor_R_m2K_W']
    inf0 = base_spec['infiltration_ach']
    shgc0 = base_spec['window_SHGC']

    def clamp(val, key):
        lo, hi = LAB_LIMITS[key]
        return round(min(hi, max(lo, val)), 4)

    candidates = []
    if mode == 'envelope_r':
        for idx, mult in enumerate((0.40, 0.60, 0.80, 1.00, 1.25, 1.60, 2.00), start=1):
            sp = {
                **base_spec,
                'envelope_type': 'custom',
                'wall_R_m2K_W': clamp(w_r * mult, 'wall_R_m2K_W'),
                'roof_R_m2K_W': clamp(r_r * mult, 'roof_R_m2K_W'),
                'floor_R_m2K_W': clamp(f_r * mult, 'floor_R_m2K_W'),
            }
            candidates.append({
                'id': f'cand_{idx:02d}',
                'label_en': f'Envelope R x{mult:.2f} (Wall {sp["wall_R_m2K_W"]:.2f}, Roof {sp["roof_R_m2K_W"]:.2f})',
                'label_ar': f'عزل الغلاف ×{mult:.2f} (جدار {sp["wall_R_m2K_W"]:.2f}، سقف {sp["roof_R_m2K_W"]:.2f})',
                'r_multiplier': mult,
                'infiltration_ach': sp['infiltration_ach'],
                'thermal_mass': sp['thermal_mass'],
                'window_SHGC': sp['window_SHGC'],
                'spec': sp,
            })
    elif mode == 'infiltration':
        levels = sorted({round(clamp(v, 'infiltration_ach'), 3) for v in (0.05, 0.10, 0.20, 0.35, 0.55, 0.85, 1.25, inf0)})
        for idx, ach in enumerate(levels[:7], start=1):
            sp = {**base_spec, 'infiltration_ach': ach}
            candidates.append({
                'id': f'cand_{idx:02d}',
                'label_en': f'Infiltration {ach:.2f} ach',
                'label_ar': f'تسرب هوائي {ach:.2f} مرة/ساعة',
                'r_multiplier': 1.0,
                'infiltration_ach': ach,
                'thermal_mass': sp['thermal_mass'],
                'window_SHGC': sp['window_SHGC'],
                'spec': sp,
            })
    elif mode == 'thermal_mass':
        idx = 0
        for mass, mass_ar in (('light', 'خفيفة'), ('medium', 'متوسطة'), ('heavy', 'ثقيلة')):
            for shgc_mult in (0.75, 1.00):
                idx += 1
                shgc_val = clamp(shgc0 * shgc_mult, 'window_SHGC')
                sp = {
                    **base_spec,
                    'envelope_type': 'custom',
                    'thermal_mass': mass,
                    'window_SHGC': shgc_val,
                }
                candidates.append({
                    'id': f'cand_{idx:02d}',
                    'label_en': f'Mass={mass}, SHGC={shgc_val:.2f}',
                    'label_ar': f'كتلة {mass_ar} · SHGC={shgc_val:.2f}',
                    'r_multiplier': 1.0,
                    'infiltration_ach': sp['infiltration_ach'],
                    'thermal_mass': mass,
                    'window_SHGC': shgc_val,
                    'spec': sp,
                })
    else:
        # Default 'envelope_infiltration': 3 R multipliers x 3 infiltration levels = 9 real EnergyPlus runs.
        inf_grid = sorted({round(clamp(v, 'infiltration_ach'), 3) for v in (max(0.05, inf0 * 0.5), max(0.15, inf0), min(1.5, max(0.45, inf0 * 2.5)))})
        if len(inf_grid) < 3:
            inf_grid = [0.08, 0.25, 0.60]
        idx = 0
        for mult in (0.55, 1.00, 1.55):
            for ach in inf_grid[:3]:
                idx += 1
                sp = {
                    **base_spec,
                    'envelope_type': 'custom',
                    'wall_R_m2K_W': clamp(w_r * mult, 'wall_R_m2K_W'),
                    'roof_R_m2K_W': clamp(r_r * mult, 'roof_R_m2K_W'),
                    'floor_R_m2K_W': clamp(f_r * mult, 'floor_R_m2K_W'),
                    'infiltration_ach': ach,
                }
                candidates.append({
                    'id': f'cand_{idx:02d}',
                    'label_en': f'R x{mult:.2f}, Infil {ach:.2f} ach',
                    'label_ar': f'عزل ×{mult:.2f} · تسرب {ach:.2f} ach',
                    'r_multiplier': mult,
                    'infiltration_ach': ach,
                    'thermal_mass': sp['thermal_mass'],
                    'window_SHGC': sp['window_SHGC'],
                    'spec': sp,
                })
    return candidates


def _write_setpoint_schedule_csv(path, rows, default_heat, default_cool):
    """Write an 8760-hour CSV for EnergyPlus Schedule:File (col 1 = heating, col 2 = cooling)."""
    heat_arr = [default_heat] * 8760
    cool_arr = [default_cool] * 8760
    for r in rows:
        idx = r['hoy']
        if 0 <= idx < 8760:
            hsp = r['heating_setpoint_c']
            csp = r['cooling_setpoint_c']
            if hsp is not None and csp is not None:
                # Ensure EnergyPlus dual-setpoint validity (cooling >= heating + 0.5 C).
                if csp <= hsp:
                    csp = hsp + 0.5
                heat_arr[idx] = hsp
                cool_arr[idx] = csp
    with path.open('w', newline='', encoding='ascii') as handle:
        writer = csv.writer(handle)
        writer.writerow(['heating_setpoint_C', 'cooling_setpoint_C'])
        for h, c in zip(heat_arr, cool_arr):
            writer.writerow([f'{h:.3f}', f'{c:.3f}'])


def _generate_calibration_idf(spec, weather_meta, date_windows, schedule_csv_name=None):
    """Generate a fast single-zone EnergyPlus 24.1.0 IDF covering the CSV date windows."""
    l, w, h = spec['length_m'], spec['width_m'], spec['height_m']
    floors = int(spec.get('floors', 1))
    north_axis = float(spec.get('north_axis_deg', 0.0))
    win_w, win_h, sill = spec['window_width_m'], spec['window_height_m'], spec['window_sill_m']
    east_w = float(spec.get('east_window_width_m', 0.0))
    west_w = float(spec.get('west_window_width_m', 0.0))
    north_w = float(spec.get('north_window_width_m', 0.0))
    overhang_d = float(spec.get('overhang_depth_m', 0.0))
    x0 = round((l - win_w) / 2.0, 6)
    x1 = round(x0 + win_w, 6)
    z0, z1 = round(sill, 6), round(sill + win_h, 6)
    site_name = f"{weather_meta.get('city', 'Custom')} {weather_meta.get('country', '')}".replace(',', ' ').strip() or 'Custom Site'

    # Build optional East, West, and North glazing surfaces plus exterior overhangs.
    win_names = ['South Window']
    extra_windows = []
    if east_w > 0:
        ey0 = round((w - east_w) / 2.0, 6)
        ey1 = round(ey0 + east_w, 6)
        extra_windows.append(
            f'FenestrationSurface:Detailed,\n  East Window,Window,Window Assembly,East,,,,1,4,\n'
            f'  {l:.6f},{ey0},{z0}, {l:.6f},{ey1},{z0}, {l:.6f},{ey1},{z1}, {l:.6f},{ey0},{z1};'
        )
        win_names.append('East Window')
    if north_w > 0:
        nx0 = round((l - north_w) / 2.0, 6)
        nx1 = round(nx0 + north_w, 6)
        extra_windows.append(
            f'FenestrationSurface:Detailed,\n  North Window,Window,Window Assembly,North,,,,1,4,\n'
            f'  {nx1},{w:.6f},{z0}, {nx0},{w:.6f},{z0}, {nx0},{w:.6f},{z1}, {nx1},{w:.6f},{z1};'
        )
        win_names.append('North Window')
    if west_w > 0:
        wy0 = round((w - west_w) / 2.0, 6)
        wy1 = round(wy0 + west_w, 6)
        extra_windows.append(
            f'FenestrationSurface:Detailed,\n  West Window,Window,Window Assembly,West,,,,1,4,\n'
            f'  0,{wy1},{z0}, 0,{wy0},{z0}, 0,{wy0},{z1}, 0,{wy1},{z1};'
        )
        win_names.append('West Window')
    extra_windows_block = ('\n' + '\n'.join(extra_windows)) if extra_windows else ''
    overhang_block = overhang_idf(win_names, overhang_d)

    gypsum_r = 0.013 / 0.16
    slab100_r = 0.100 / 1.90
    slab150_r = 0.150 / 1.90
    mass_map = {
        'light': (('Gypsum Board', gypsum_r), ('Gypsum Board', gypsum_r), ('Gypsum Board', gypsum_r)),
        'medium': (('Gypsum Board', gypsum_r), ('Gypsum Board', gypsum_r), ('Cast Concrete', slab100_r)),
        'heavy': (('Heavy Concrete', slab150_r), ('Cast Concrete', slab100_r), ('Heavy Concrete', slab150_r)),
    }
    (w_mat, w_rm), (r_mat, r_rm), (f_mat, f_rm) = mass_map[spec['thermal_mass']]
    wall_ins = round(max(0.05, spec['wall_R_m2K_W'] - w_rm), 6)
    roof_ins = round(max(0.05, spec['roof_R_m2K_W'] - r_rm), 6)
    floor_ins = round(max(0.05, spec['floor_R_m2K_W'] - f_rm), 6)

    run_periods = []
    for idx, win in enumerate(date_windows, start=1):
        run_periods.append(f"""
RunPeriod,
  CalWindow_{idx},          !- Name
  {win['start_month']},     !- Begin Month
  {win['start_day']},       !- Begin Day of Month
  2001,                     !- Begin Year
  {win['end_month']},       !- End Month
  {win['end_day']},         !- End Day of Month
  2001,                     !- End Year
  ,                         !- Day of Week for Start Day
  No,                       !- Use Weather File Holidays and Special Days
  No,                       !- Use Weather File Daylight Saving Period
  No,                       !- Apply Weekend Holiday Rule
  Yes,                      !- Use Weather File Rain Indicators
  Yes,                      !- Use Weather File Snow Indicators
  No;                       !- Treat Weather as Actual
""")

    if schedule_csv_name:
        setpoint_block = f"""
Schedule:File,
  Heating Setpoint,         !- Name
  Temperature,              !- Schedule Type Limits Name
  {schedule_csv_name},      !- File Name
  1,                        !- Column Number
  1,                        !- Rows to Skip at Top
  8760,                     !- Number of Hours of Data
  Comma,                    !- Column Separator
  No,                       !- Interpolate to Timestep
  60;                       !- Minutes per Item

Schedule:File,
  Cooling Setpoint,         !- Name
  Temperature,              !- Schedule Type Limits Name
  {schedule_csv_name},      !- File Name
  2,                        !- Column Number
  1,                        !- Rows to Skip at Top
  8760,                     !- Number of Hours of Data
  Comma,                    !- Column Separator
  No,                       !- Interpolate to Timestep
  60;                       !- Minutes per Item
"""
    else:
        setpoint_block = f"""
Schedule:Constant,
  Heating Setpoint,         !- Name
  Temperature,              !- Schedule Type Limits Name
  {spec['heating_setpoint_C']:.3f}; !- Hourly Value

Schedule:Constant,
  Cooling Setpoint,         !- Name
  Temperature,              !- Schedule Type Limits Name
  {spec['cooling_setpoint_C']:.3f}; !- Hourly Value
"""

    lights_block = ''
    if spec['lighting_W'] > 0:
        lights_block = f"""
Lights,
  Interior Lighting,        !- Name
  {ZONE},                   !- Zone or ZoneList or Space or SpaceList Name
  Always On,                !- Schedule Name
  LightingLevel,            !- Design Level Calculation Method
  {spec['lighting_W']:.3f}, !- Lighting Level {{W}}
  ,                         !- Watts per Floor Area
  ,                         !- Watts per Person
  0,                        !- Return Air Fraction
  0,                        !- Fraction Radiant
  0;                        !- Fraction Visible
"""

    return f"""Version,24.1;

SimulationControl,
  No,                       !- Do Zone Sizing Calculation
  No,                       !- Do System Sizing Calculation
  No,                       !- Do Plant Sizing Calculation
  No,                       !- Run Simulation for Sizing Periods
  Yes;                      !- Run Simulation for Weather File Run Periods

Building,
  CEC ASHRAE 14 Calibration,!- Name
  {north_axis:.2f},         !- North Axis {{deg}}
  Country,                  !- Terrain
  0.001,                    !- Loads Convergence Tolerance Value
  0.001,                    !- Temperature Convergence Tolerance Value
  FullInteriorAndExterior,  !- Solar Distribution
  50,                       !- Maximum Number of Warmup Days
  6;                        !- Minimum Number of Warmup Days

Timestep,{spec['timesteps_per_hour']};

SurfaceConvectionAlgorithm:Inside,TARP;
SurfaceConvectionAlgorithm:Outside,DOE-2;
HeatBalanceAlgorithm,ConductionTransferFunction;

Site:Location,
  {site_name},              !- Name
  {weather_meta['latitude']:.4f},   !- Latitude {{deg}}
  {weather_meta['longitude']:.4f},  !- Longitude {{deg}}
  {weather_meta['time_zone']:.2f},  !- Time Zone {{hr}}
  {weather_meta['elevation_m']:.2f};!- Elevation {{m}}
{''.join(run_periods)}
GlobalGeometryRules,
  LowerLeftCorner,          !- Starting Vertex Position
  CounterClockWise,         !- Vertex Entry Direction
  Relative;                 !- Coordinate System

Material,
  Gypsum Board,MediumRough,0.013,0.16,640.0,1150.0,0.9,0.6,0.6;
Material,
  Cast Concrete,MediumRough,0.100,1.90,2300.0,840.0,0.9,0.6,0.6;
Material,
  Heavy Concrete,MediumRough,0.150,1.90,2300.0,840.0,0.9,0.6,0.6;

Material:NoMass,
  Cal Wall Insulation,MediumRough,{wall_ins},0.9,0.70,0.70;
Material:NoMass,
  Cal Roof Insulation,MediumRough,{roof_ins},0.9,0.80,0.80;
Material:NoMass,
  Cal Floor Insulation,MediumRough,{floor_ins},0.9,0.60,0.60;

WindowMaterial:SimpleGlazingSystem,
  Cal Glazing,
  {spec['window_U_W_m2K']:.4f},
  {spec['window_SHGC']:.4f};

Construction,Wall Assembly,Cal Wall Insulation,{w_mat};
Construction,Roof Assembly,Cal Roof Insulation,{r_mat};
Construction,Floor Assembly,Cal Floor Insulation,{f_mat};
Construction,Window Assembly,Cal Glazing;

Zone,
  {ZONE},                   !- Name
  0,0,0,0,1,{floors},
  {h:.4f},                  !- Ceiling Height {{m}}
  {l * w * h:.4f},          !- Volume {{m3}}
  {l * w:.4f};              !- Floor Area {{m2}}

BuildingSurface:Detailed,
  South,Wall,Wall Assembly,{ZONE},,Outdoors,,SunExposed,WindExposed,0.5,4,
  0,0,0, {l:.6f},0,0, {l:.6f},0,{h:.6f}, 0,0,{h:.6f};
BuildingSurface:Detailed,
  East,Wall,Wall Assembly,{ZONE},,Outdoors,,SunExposed,WindExposed,0.5,4,
  {l:.6f},0,0, {l:.6f},{w:.6f},0, {l:.6f},{w:.6f},{h:.6f}, {l:.6f},0,{h:.6f};
BuildingSurface:Detailed,
  North,Wall,Wall Assembly,{ZONE},,Outdoors,,SunExposed,WindExposed,0.5,4,
  {l:.6f},{w:.6f},0, 0,{w:.6f},0, 0,{w:.6f},{h:.6f}, {l:.6f},{w:.6f},{h:.6f};
BuildingSurface:Detailed,
  West,Wall,Wall Assembly,{ZONE},,Outdoors,,SunExposed,WindExposed,0.5,4,
  0,{w:.6f},0, 0,0,0, 0,0,{h:.6f}, 0,{w:.6f},{h:.6f};
BuildingSurface:Detailed,
  Roof,Roof,Roof Assembly,{ZONE},,Outdoors,,SunExposed,WindExposed,0.0,4,
  0,0,{h:.6f}, {l:.6f},0,{h:.6f}, {l:.6f},{w:.6f},{h:.6f}, 0,{w:.6f},{h:.6f};
BuildingSurface:Detailed,
  Floor,Floor,Floor Assembly,{ZONE},,Outdoors,,NoSun,WindExposed,1.0,4,
  0,{w:.6f},0, {l:.6f},{w:.6f},0, {l:.6f},0,0, 0,0,0;

FenestrationSurface:Detailed,
  South Window,Window,Window Assembly,South,,,,1,4,
  {x0},0,{z0}, {x1},0,{z0}, {x1},0,{z1}, {x0},0,{z1};{extra_windows_block}
{overhang_block}

OtherEquipment,
  Constant Sensible Gain,None,{ZONE},Always On,EquipmentLevel,{spec['internal_gain_W']:.3f},,,0,0,0;
{lights_block}
ZoneInfiltration:DesignFlowRate,
  Zone Infiltration,{ZONE},Always On,AirChanges/Hour,,,,{spec['infiltration_ach']:.4f},1,0,0,0;

ScheduleTypeLimits,Fraction,0,1,Continuous;
ScheduleTypeLimits,Temperature,-50,100,Continuous;
ScheduleTypeLimits,ControlType,0,4,Discrete;

Schedule:Constant,Always On,Fraction,1;
Schedule:Constant,Dual Control,ControlType,4;
{setpoint_block}
ThermostatSetpoint:DualSetpoint,
  Dual Setpoint,Heating Setpoint,Cooling Setpoint;

ZoneControl:Thermostat,
  Zone Thermostat,{ZONE},Dual Control,ThermostatSetpoint:DualSetpoint,Dual Setpoint;

ZoneHVAC:EquipmentConnections,
  {ZONE},Zone Equipment,Zone Supply Node,,Zone Air Node,Zone Return Node;

ZoneHVAC:EquipmentList,
  Zone Equipment,SequentialLoad,ZoneHVAC:IdealLoadsAirSystem,{IDEAL},1,1;

ZoneHVAC:IdealLoadsAirSystem,
  {IDEAL},Always On,Zone Supply Node,,,50,13,,,NoLimit,,,NoLimit,,,Always On,Always On,None,,None,,,None,NoEconomizer,None;

Output:SQLite,Simple;
Output:Variable,Environment,Site Outdoor Air Drybulb Temperature,Hourly;
Output:Variable,{ZONE},Zone Mean Air Temperature,Hourly;
Output:Variable,{IDEAL},Zone Ideal Loads Zone Sensible Heating Energy,Hourly;
Output:Variable,{IDEAL},Zone Ideal Loads Zone Sensible Cooling Energy,Hourly;
"""


def _extract_candidate_hourly(sql_path, cfg):
    """Read hourly heating J, cooling J, zone T, and outdoor T keyed by (Month, Day, Hour)."""
    require(sql_path.is_file() and sql_path.stat().st_size <= cfg['sql_max_bytes'], 'Missing or oversized SQL.')
    con = sqlite3.connect(sql_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        dictionary = con.execute(
            'SELECT ReportDataDictionaryIndex, Name, KeyValue, Units, ReportingFrequency FROM ReportDataDictionary'
        ).fetchall()

        def load_stream(var_name, key_value):
            matches = [
                r for r in dictionary
                if r[1] == var_name and r[2].upper() == key_value.upper()
                and r[4].strip().lower() == 'hourly'
            ]
            require(len(matches) == 1, f'Missing SQL stream: {key_value} | {var_name}')
            rows = con.execute(
                'SELECT t.Month, t.Day, t.Hour, r.Value FROM ReportData r '
                'JOIN "Time" t USING(TimeIndex) JOIN EnvironmentPeriods e USING(EnvironmentPeriodIndex) '
                'WHERE r.ReportDataDictionaryIndex=? AND e.EnvironmentType=3 '
                'AND (t.WarmupFlag IS NULL OR t.WarmupFlag=0) ORDER BY t.TimeIndex',
                (matches[0][0],),
            ).fetchall()
            return {(int(m), int(d), int(h)): float(v) for m, d, h, v in rows}

        heat_j = load_stream('Zone Ideal Loads Zone Sensible Heating Energy', IDEAL)
        cool_j = load_stream('Zone Ideal Loads Zone Sensible Cooling Energy', IDEAL)
        zone_t = load_stream('Zone Mean Air Temperature', ZONE)
        out_t = load_stream('Site Outdoor Air Drybulb Temperature', 'Environment')
        return heat_j, cool_j, zone_t, out_t
    finally:
        con.close()


def _simulate_target_value(heat_j, cool_j, target_mode, heating_eff, cooling_cop):
    heat_kwh = max(0.0, heat_j) / 3_600_000.0
    cool_kwh = max(0.0, cool_j) / 3_600_000.0
    if target_mode == 'electric_hvac_kwh':
        return (heat_kwh / heating_eff) + (cool_kwh / cooling_cop)
    if target_mode == 'heating_only_kwh':
        return heat_kwh / heating_eff
    if target_mode == 'cooling_only_kwh':
        return cool_kwh / cooling_cop
    if target_mode == 'thermal_heating_w':
        return heat_kwh * 1000.0
    if target_mode == 'thermal_cooling_w':
        return cool_kwh * 1000.0
    return (heat_kwh + cool_kwh) * 1000.0


def validate_ashrae_request(payload):
    require(isinstance(payload, dict), 'Provide an ASHRAE calibration request payload.')
    allowed = {
        'csv_base64', 'filename', 'base_spec', 'calibration_mode',
        'target_column', 'heating_efficiency', 'cooling_cop', 'use_csv_setpoints',
    }
    extra = set(payload) - allowed
    require(not extra, f'Unsupported fields: {", ".join(sorted(extra))}.')

    raw_bytes = decode_ashrae_csv_base64(payload.get('csv_base64'))
    filename = sanitize_csv_filename(payload.get('filename'))
    mode = payload.get('calibration_mode', 'envelope_infiltration')
    require(isinstance(mode, str) and mode in CALIBRATION_MODES,
            f'calibration_mode must be one of {list(CALIBRATION_MODES)}.')

    base_in = payload.get('base_spec') or {}
    require(isinstance(base_in, dict), 'base_spec must be an object.')
    base_clean = {**base_in, 'zones': 1}
    base_clean['timesteps_per_hour'] = min(4, int(base_clean.get('timesteps_per_hour', 4)))
    base_spec = validate_lab_spec(base_clean)

    heating_eff = payload.get('heating_efficiency', 0.96)
    cooling_cop = payload.get('cooling_cop', 3.0)
    require(type(heating_eff) in (int, float) and math.isfinite(heating_eff) and 0.5 <= heating_eff <= 5.0,
            'heating_efficiency must be in [0.5, 5.0].')
    require(type(cooling_cop) in (int, float) and math.isfinite(cooling_cop) and 1.5 <= cooling_cop <= 6.5,
            'cooling_cop must be in [1.5, 6.5].')

    use_csv_sp = bool(payload.get('use_csv_setpoints', True))
    target_col = payload.get('target_column')
    if target_col is not None:
        require(isinstance(target_col, str) and len(target_col) <= 128, 'Invalid target_column.')
        target_col = target_col.strip() or None

    parsed = parse_ashrae_csv(raw_bytes, target_column=target_col)
    return {
        'raw_bytes': raw_bytes,
        'filename': filename,
        'calibration_mode': mode,
        'base_spec': base_spec,
        'heating_efficiency': float(heating_eff),
        'cooling_cop': float(cooling_cop),
        'use_csv_setpoints': use_csv_sp,
        'parsed': parsed,
    }


def _weather_alignment_check(rows, out_t_map, weather_name):
    diffs = []
    abs_diffs = []
    csv_temps = []
    epw_temps = []
    for r in rows:
        ct = r['outdoor_temp_c']
        et = out_t_map.get(r['key'])
        if ct is not None and et is not None:
            diffs.append(et - ct)
            abs_diffs.append(abs(et - ct))
            csv_temps.append(ct)
            epw_temps.append(et)
    if not diffs:
        return {'checked': False}
    mad = sum(abs_diffs) / len(abs_diffs)
    bias = sum(diffs) / len(diffs)
    mismatch = mad > 3.0
    return {
        'checked': True,
        'aligned_hours': len(diffs),
        'csv_outdoor_min_C': round(min(csv_temps), 2),
        'csv_outdoor_max_C': round(max(csv_temps), 2),
        'epw_outdoor_min_C': round(min(epw_temps), 2),
        'epw_outdoor_max_C': round(max(epw_temps), 2),
        'mean_abs_diff_C': round(mad, 2),
        'mean_bias_C': round(bias, 2),
        'mismatch_warning': mismatch,
        'message_ar': (
            f'تحذير تطابق الطقس: متوسط فرق درجة الحرارة الخارجية بين ملف CSV ({min(csv_temps):.1f}..{max(csv_temps):.1f} °م) '
            f'وملف الطقس النشط «{weather_name}» ({min(epw_temps):.1f}..{max(epw_temps):.1f} °م) يبلغ {mad:.1f} °م. '
            'ارفع ملف الطقس (.epw) المطابق لموقع البيانات في شريط الطقس العلوي لتحقيق تطابق ضمن حدود ASHRAE Guideline 14.'
            if mismatch else
            f'درجات الحرارة الخارجية متطابقة جيداً بين ملف CSV وملف الطقس «{weather_name}» (متوسط فرق {mad:.2f} °م).'
        ),
        'message_en': (
            f'Weather mismatch warning: CSV outdoor temperature ({min(csv_temps):.1f}..{max(csv_temps):.1f} °C) '
            f'differs from active weather "{weather_name}" ({min(epw_temps):.1f}..{max(epw_temps):.1f} °C) by {mad:.1f} °C MAE. '
            'Upload the matching .epw weather file in the top weather bar to align climate conditions for ASHRAE Guideline 14.'
            if mismatch else
            f'Outdoor dry-bulb temperatures align well between the CSV and "{weather_name}" ({mad:.2f} °C MAE).'
        ),
    }


def _render_ashrae_report_html(summary, aligned_rows):
    """Build a self-contained bilingual interactive HTML report for ASHRAE 14 calibration."""
    unit = summary['csv_meta']['target_unit']
    cal_m = summary['calibration_metrics']
    val_m = summary['validation_metrics']
    w_check = summary['weather_alignment']
    win_cand = summary['selected_candidate']

    # Compact chart data embedded safely in JSON.
    chart_payload = {
        'unit': unit,
        'rows': [
            {
                'ts': r['timestamp'],
                'split': r['split'],
                'season': r['season'],
                'obs': round(r['observed'], 4),
                'sim': round(r['simulated'], 4),
            }
            for r in aligned_rows
        ],
        'candidates': [
            {
                'id': c['id'],
                'label_ar': c['label_ar'],
                'label_en': c['label_en'],
                'cal_rmse': c['calibration']['rmse'],
                'cal_cv': c['calibration']['cv_rmse_pct'],
                'cal_nmbe': c['calibration']['nmbe_pct'],
                'val_rmse': c['validation']['rmse'],
                'val_cv': c['validation']['cv_rmse_pct'],
                'val_nmbe': c['validation']['nmbe_pct'],
                'selected': c['id'] == win_cand['id'],
            }
            for c in summary['candidates']
        ],
    }

    def fmt_pct(v):
        return 'N/A' if v is None else f'{v:+.2f}%' if v < 0 else f'{v:.2f}%'

    def badge_html(passed, label_ar, label_en):
        cls = 'badge-pass' if passed else 'badge-fail'
        sym = '✓' if passed else '✗'
        return f'<span class="badge {cls}"><span class="ar">{sym} {label_ar}</span><span class="en">{sym} {label_en}</span></span>'

    season_rows_html = []
    for s_name, s_met in summary.get('season_metrics', {}).items():
        season_rows_html.append(
            f'<tr><td>{html.escape(s_name)}</td><td>{s_met["n"]}</td>'
            f'<td>{s_met["observed_mean"]:.3f}</td><td>{s_met["simulated_mean"]:.3f}</td>'
            f'<td>{s_met["rmse"]:.3f}</td><td>{fmt_pct(s_met["nmbe_pct"])}</td>'
            f'<td>{fmt_pct(s_met["cv_rmse_pct"])}</td>'
            f'<td>{badge_html(s_met["ashrae_pass"], "ضمن ASHRAE 14", "ASHRAE 14 Pass") if s_met["ashrae_pass"] else badge_html(False, "خارج الحد", "Outside Limit")}</td></tr>'
        )

    cand_rows_html = []
    for c in summary['candidates']:
        sel = ' class="sel-row"' if c['id'] == win_cand['id'] else ''
        cand_rows_html.append(
            f'<tr{sel}>'
            f'<td><span class="ar">{html.escape(c["label_ar"])}</span><span class="en">{html.escape(c["label_en"])}</span></td>'
            f'<td>{c["calibration"]["rmse"]:.4f}</td>'
            f'<td>{fmt_pct(c["calibration"]["nmbe_pct"])}</td>'
            f'<td>{fmt_pct(c["calibration"]["cv_rmse_pct"])}</td>'
            f'<td>{c["validation"]["rmse"]:.4f}</td>'
            f'<td>{fmt_pct(c["validation"]["nmbe_pct"])}</td>'
            f'<td>{fmt_pct(c["validation"]["cv_rmse_pct"])}</td>'
            f'</tr>'
        )

    warn_block = ''
    if w_check.get('checked'):
        w_cls = 'alert-warn' if w_check.get('mismatch_warning') else 'alert-ok'
        warn_block = (
            f'<div class="alert {w_cls}">'
            f'<div class="ar">{html.escape(w_check["message_ar"])}</div>'
            f'<div class="en">{html.escape(w_check["message_en"])}</div>'
            f'</div>'
        )

    safe_json = json.dumps(chart_payload, ensure_ascii=True).replace('</', '<\\/')
    weather_name = html.escape(summary['weather']['display_name'])
    csv_name = html.escape(summary['filename'])
    target_col = html.escape(summary['csv_meta']['target_column'])

    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ASHRAE Guideline 14 Calibration Report</title>
<style>
:root {{ --bg:#f5f8f6; --card:#fff; --ink:#152b2c; --muted:#4b605c; --accent:#0d5a50; --line:#d5e2db; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:1.25rem; background:var(--bg); color:var(--ink); font:15px/1.55 "Segoe UI",Tahoma,sans-serif; }}
.wrap {{ max-width:1080px; margin:0 auto; display:grid; gap:1rem; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:1.1rem 1.25rem; }}
.top {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:.8rem; }}
h1,h2,h3 {{ margin:0 0 .45rem; color:var(--accent); }}
h1 {{ font-size:1.35rem; }} h2 {{ font-size:1.08rem; }}
.btns {{ display:flex; gap:.5rem; flex-wrap:wrap; }}
button {{ font:inherit; padding:.4rem .8rem; border-radius:8px; border:1px solid var(--accent); background:#fff; color:var(--accent); cursor:pointer; font-weight:600; }}
button.primary {{ background:var(--accent); color:#fff; }}
.kpi-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:.75rem; margin-top:.6rem; }}
.kpi {{ background:#f1f7f4; border:1px solid var(--line); border-radius:10px; padding:.75rem .9rem; }}
.kpi small {{ display:block; color:var(--muted); }}
.kpi strong {{ display:block; font-size:1.25rem; margin:.15rem 0; }}
.badge {{ display:inline-block; padding:.15rem .55rem; border-radius:999px; font-size:.82rem; font-weight:700; }}
.badge-pass {{ background:#dcfce7; color:#166534; }}
.badge-fail {{ background:#fee2e2; color:#991b1b; }}
.alert {{ padding:.8rem 1rem; border-radius:10px; font-weight:600; }}
.alert-warn {{ background:#fff7ed; border:1px solid #f59e0b; color:#9a3412; }}
.alert-ok {{ background:#ecfdf5; border:1px solid #10b981; color:#065f46; }}
table {{ width:100%; border-collapse:collapse; font-size:.9rem; margin-top:.5rem; }}
th,td {{ border-bottom:1px solid var(--line); padding:.45rem .55rem; text-align:start; }}
th {{ background:#eef5f0; color:var(--accent); }}
tr.sel-row {{ background:#e6f4ee; font-weight:700; }}
.chart-box {{ width:100%; overflow-x:auto; margin-top:.5rem; }}
svg {{ max-width:100%; height:auto; display:block; }}
html[lang="ar"] .en {{ display:none; }}
html[lang="en"] .ar {{ display:none; }}
@media print {{ .no-print {{ display:none; }} body {{ background:#fff; padding:0; }} .card {{ break-inside:avoid; }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="top">
      <div>
        <h1><span class="ar">تقرير المعايرة الهندسية — معيار ASHRAE Guideline 14</span><span class="en">EnergyPlus Calibration Report — ASHRAE Guideline 14</span></h1>
        <small style="color:var(--muted)">
          <span class="ar">ملف القياس: <b>{csv_name}</b> · العمود الهدف: <b>{target_col}</b> ({unit}) · الطقس: <b>{weather_name}</b></span>
          <span class="en">Observed CSV: <b>{csv_name}</b> · Target: <b>{target_col}</b> ({unit}) · Weather: <b>{weather_name}</b></span>
        </small>
      </div>
      <div class="btns no-print">
        <button id="toggle-lang" type="button">English / العربية</button>
        <button id="btn-print" type="button" class="primary"><span class="ar">طباعة / PDF</span><span class="en">Print / PDF</span></button>
      </div>
    </div>
    <div class="kpi-grid">
      <div class="kpi">
        <small><span class="ar">النموذج المختار (أقل خطأ تدريب)</span><span class="en">Selected EnergyPlus Candidate</span></small>
        <strong style="font-size:1rem"><span class="ar">{html.escape(win_cand['label_ar'])}</span><span class="en">{html.escape(win_cand['label_en'])}</span></strong>
        <small><span class="ar">ساعات التدريب: {cal_m['n']} · التحقق: {val_m['n']}</span><span class="en">Cal hours: {cal_m['n']} · Val hours: {val_m['n']}</span></small>
      </div>
      <div class="kpi">
        <small><span class="ar">معايرة (Calibration) — NMBE</span><span class="en">Calibration NMBE (Limit ±10%)</span></small>
        <strong>{fmt_pct(cal_m['nmbe_pct'])}</strong>
        {badge_html(cal_m['nmbe_pass'], 'مطابق (±10%)', 'Pass (±10%)') if cal_m['nmbe_pass'] else badge_html(False, 'خارج حد ±10%', 'Exceeds ±10%')}
      </div>
      <div class="kpi">
        <small><span class="ar">معايرة (Calibration) — CV(RMSE)</span><span class="en">Calibration CV(RMSE) (Limit 30%)</span></small>
        <strong>{fmt_pct(cal_m['cv_rmse_pct'])}</strong>
        {badge_html(cal_m['cv_rmse_pass'], 'مطابق (≤30%)', 'Pass (≤30%)') if cal_m['cv_rmse_pass'] else badge_html(False, 'خارج حد 30%', 'Exceeds 30%')}
      </div>
      <div class="kpi">
        <small><span class="ar">تحقق (Validation) — NMBE / CV(RMSE)</span><span class="en">Frozen Validation — NMBE / CV(RMSE)</span></small>
        <strong>{fmt_pct(val_m['nmbe_pct'])} / {fmt_pct(val_m['cv_rmse_pct'])}</strong>
        {badge_html(val_m['ashrae_pass'], 'مطابق ASHRAE 14', 'ASHRAE 14 Pass') if val_m['ashrae_pass'] else badge_html(False, 'غير مطابق للحدود', 'Outside ASHRAE 14')}
      </div>
    </div>
  </div>

  {warn_block}

  <div class="card">
    <h2><span class="ar">1) المقارنة الساعية: القياس الفعلي (Observed) مقابل محاكاة EnergyPlus (Simulated)</span><span class="en">1) Hourly Comparison: Observed vs EnergyPlus Simulated</span></h2>
    <div id="ts-charts" class="chart-box"></div>
  </div>

  <div class="card">
    <h2><span class="ar">2) ترتيب مرشحي EnergyPlus (الاختيار على التدريب والتقييم المجمّد على التحقق)</span><span class="en">2) EnergyPlus Candidate Ranking (Fit on Calibration, Frozen on Validation)</span></h2>
    <table>
      <thead>
        <tr>
          <th><span class="ar">المرشح الفيزيائي</span><span class="en">Physical Candidate</span></th>
          <th>Cal RMSE ({unit})</th>
          <th>Cal NMBE</th>
          <th>Cal CV(RMSE)</th>
          <th>Val RMSE ({unit})</th>
          <th>Val NMBE</th>
          <th>Val CV(RMSE)</th>
        </tr>
      </thead>
      <tbody>{''.join(cand_rows_html)}</tbody>
    </table>
    <small style="color:var(--muted);display:block;margin-top:.5rem">
      <span class="ar">معاملات التحويل الكهربائية المستخدمة: كفاءة التدفئة = {summary['heating_efficiency']:.2f} · معامل أداء التبريد COP = {summary['cooling_cop']:.2f} · استخدام جداول الثرموستات من CSV: {'نعم' if summary['used_csv_setpoints'] else 'لا'}.</span>
      <span class="en">HVAC conversion assumptions: heating_efficiency = {summary['heating_efficiency']:.2f}, cooling_cop = {summary['cooling_cop']:.2f}, used CSV hourly setpoints: {'Yes' if summary['used_csv_setpoints'] else 'No'}.</span>
    </small>
  </div>

  <div class="card">
    <h2><span class="ar">3) تفصيل الأداء حسب الموسم (ASHRAE 14)</span><span class="en">3) Seasonal Performance Breakdown (ASHRAE 14)</span></h2>
    <table>
      <thead>
        <tr>
          <th><span class="ar">الموسم</span><span class="en">Season</span></th>
          <th>n</th>
          <th>Obs Mean ({unit})</th>
          <th>Sim Mean ({unit})</th>
          <th>RMSE ({unit})</th>
          <th>NMBE</th>
          <th>CV(RMSE)</th>
          <th><span class="ar">الحالة</span><span class="en">Status</span></th>
        </tr>
      </thead>
      <tbody>{''.join(season_rows_html)}</tbody>
    </table>
  </div>
</div>
<script>
'use strict';
const DATA = {safe_json};
function setReportLang(code) {{
  const next = code === 'en' ? 'en' : 'ar';
  document.documentElement.lang = next;
  document.documentElement.dir = next === 'ar' ? 'rtl' : 'ltr';
  try {{ localStorage.setItem('cec_lang', next); }} catch {{}}
  renderCharts();
}}
document.getElementById('btn-print').addEventListener('click', () => window.print());
document.getElementById('toggle-lang').addEventListener('click', () => {{
  setReportLang(document.documentElement.lang === 'ar' ? 'en' : 'ar');
}});

function drawSeriesSvg(title, rows, unit) {{
  const W = 980, H = 260, padL = 56, padR = 20, padT = 34, padB = 42;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const maxVal = Math.max(0.1, ...rows.map(r => Math.max(r.obs, r.sim))) * 1.12;
  const n = rows.length;
  const xAt = i => padL + (n <= 1 ? plotW / 2 : (i / (n - 1)) * plotW);
  const yAt = v => padT + plotH - (Math.max(0, v) / maxVal) * plotH;

  let shade = '';
  for (let i = 0; i < n; i++) {{
    if (rows[i].split === 'validation') {{
      const x0 = xAt(i) - (n > 1 ? plotW / (2 * (n - 1)) : 4);
      const bw = n > 1 ? plotW / (n - 1) : 8;
      shade += `<rect x="${{x0.toFixed(1)}}" y="${{padT}}" width="${{(bw + 0.6).toFixed(1)}}" height="${{plotH}}" fill="#fef3c7" opacity="0.65"/>`;
    }}
  }}
  const obsPts = rows.map((r, i) => `${{xAt(i).toFixed(1)}},${{yAt(r.obs).toFixed(1)}}`).join(' ');
  const simPts = rows.map((r, i) => `${{xAt(i).toFixed(1)}},${{yAt(r.sim).toFixed(1)}}`).join(' ');
  let grid = '';
  for (let g = 0; g <= 4; g++) {{
    const val = (maxVal * g) / 4;
    const y = yAt(val);
    grid += `<line x1="${{padL}}" y1="${{y.toFixed(1)}}" x2="${{W - padR}}" y2="${{y.toFixed(1)}}" stroke="#e2ebe6" stroke-width="1"/>`;
    grid += `<text x="${{padL - 8}}" y="${{(y + 4).toFixed(1)}}" text-anchor="end" font-size="11" fill="#4b605c">${{val.toFixed(2)}}</text>`;
  }}
  let xticks = '';
  const step = Math.max(1, Math.floor(n / 7));
  for (let i = 0; i < n; i += step) {{
    const x = xAt(i);
    xticks += `<text x="${{x.toFixed(1)}}" y="${{H - 12}}" text-anchor="middle" font-size="10.5" fill="#4b605c">${{rows[i].ts.slice(0, 11)}}</text>`;
  }}
  return `<svg viewBox="0 0 ${{W}} ${{H}}" dir="ltr" role="img" aria-label="${{title}}" style="margin-bottom:14px">
    <rect x="0" y="0" width="${{W}}" height="${{H}}" rx="8" fill="#fbfdfc" stroke="#d5e2db"/>
    <text x="${{padL}}" y="21" font-size="13" font-weight="700" fill="#0d5a50">${{title}} (${{unit}})</text>
    <rect x="${{W - 310}}" y="9" width="12" height="12" fill="#0d5a50"/><text x="${{W - 294}}" y="19" font-size="11" fill="#152b2c">Observed</text>
    <rect x="${{W - 220}}" y="9" width="12" height="12" fill="#c05621"/><text x="${{W - 204}}" y="19" font-size="11" fill="#152b2c">EnergyPlus</text>
    <rect x="${{W - 115}}" y="9" width="12" height="12" fill="#fef3c7" stroke="#d97706"/><text x="${{W - 99}}" y="19" font-size="11" fill="#152b2c">Validation</text>
    ${{shade}}${{grid}}
    <polyline fill="none" stroke="#0d5a50" stroke-width="2" points="${{obsPts}}"/>
    <polyline fill="none" stroke="#c05621" stroke-width="2" stroke-dasharray="5,3" points="${{simPts}}"/>
    ${{xticks}}
  </svg>`;
}}

function renderCharts() {{
  const box = document.getElementById('ts-charts');
  const ar = document.documentElement.lang === 'ar';
  const groups = {{}};
  for (const r of DATA.rows) {{
    const k = r.season || 'all';
    if (!groups[k]) groups[k] = [];
    groups[k].push(r);
  }}
  const keys = Object.keys(groups);
  if (keys.length <= 1) {{
    box.innerHTML = drawSeriesSvg(ar ? 'السلسلة الساعية الكاملة' : 'Full Hourly Series', DATA.rows, DATA.unit);
  }} else {{
    box.innerHTML = keys.map(k => drawSeriesSvg((ar ? 'موسم: ' : 'Season: ') + k, groups[k], DATA.unit)).join('');
  }}
}}
try {{
  const saved = localStorage.getItem('cec_lang');
  if (saved === 'en' || saved === 'ar') {{
    document.documentElement.lang = saved;
    document.documentElement.dir = saved === 'ar' ? 'rtl' : 'ltr';
  }}
}} catch {{}}
renderCharts();
</script>
</body>
</html>
"""


def run_ashrae_calibration(package, job_review, job_run, payload, cfg, weather_path=None, weather_meta=None):
    """Run real EnergyPlus 24.1.0 candidates against a single uploaded calibration CSV."""
    req = validate_ashrae_request(payload)
    parsed = req['parsed']
    rows = parsed['rows']
    meta = parsed['meta']
    base_spec = req['base_spec']
    mode = req['calibration_mode']
    heating_eff = req['heating_efficiency']
    cooling_cop = req['cooling_cop']
    use_csv_sp = req['use_csv_setpoints'] and meta['has_setpoint_schedules']

    wmeta = weather_meta or default_ottawa_weather(package)
    wpath = Path(weather_path) if weather_path else (package / 'data/Ottawa_CWEC_2016.epw')
    require(wpath.is_file(), f'Weather file not found: {wpath}')

    # Save uploaded CSV to run folder for auditability.
    (job_run / req['filename']).write_bytes(req['raw_bytes'])

    candidates = _build_candidates(base_spec, mode)
    evaluated = []
    best_entry = None
    best_hourly = None

    for cand in candidates:
        case_review = job_review / 'cases' / cand['id']
        case_run = job_run / cand['id']
        case_review.mkdir(parents=True, exist_ok=True)
        case_run.mkdir(parents=True, exist_ok=True)

        sched_name = None
        if use_csv_sp:
            sched_name = 'setpoints_schedule.csv'
            _write_setpoint_schedule_csv(
                case_run / sched_name,
                rows,
                cand['spec']['heating_setpoint_C'],
                cand['spec']['cooling_setpoint_C'],
            )

        idf_text = _generate_calibration_idf(cand['spec'], wmeta, meta['date_windows'], schedule_csv_name=sched_name)
        idf_path = case_run / 'model.idf'
        idf_path.write_text(idf_text, encoding='utf-8')
        (case_review / 'model.idf').write_text(idf_text, encoding='utf-8')

        ep_exe, ep_idd = energyplus_paths(cfg)
        command = [
            str(ep_exe),
            '-i', str(ep_idd),
            '-w', str(wpath),
            '-d', str(case_run),
            str(idf_path),
        ]
        started_meta = run_monitored(
            command,
            case_run,
            case_run,
            case_review,
            cfg,
            platform_resources(),
        )
        for log_name in LOGS:
            src = case_run / log_name
            if src.is_file():
                shutil.copy2(src, case_review / log_name)
        err_path = case_review / 'eplusout.err'
        counts = error_counts(err_path.read_text(encoding='utf-8', errors='replace') if err_path.is_file() else '')
        require(
            started_meta['exit_code'] == 0
            and counts['fatal_message_markers'] == 0
            and counts['severe_message_markers'] == 0,
            f'EnergyPlus failed for {cand["id"]} (exit={started_meta["exit_code"]}, '
            f'fatal={counts["fatal_message_markers"]}, severe={counts["severe_message_markers"]}).',
        )

        heat_j, cool_j, zone_t, out_t = _extract_candidate_hourly(case_run / 'eplusout.sql', cfg)
        sim_map = {}
        for r in rows:
            k = r['key']
            require(k in heat_j and k in cool_j, f'EnergyPlus output missing timestamp {r["timestamp"]}.')
            sim_map[k] = _simulate_target_value(heat_j[k], cool_j[k], meta['target_mode'], heating_eff, cooling_cop)

        cal_obs = [r['observed'] for r in rows if r['split'] == 'calibration']
        cal_sim = [sim_map[r['key']] for r in rows if r['split'] == 'calibration']
        val_obs = [r['observed'] for r in rows if r['split'] == 'validation']
        val_sim = [sim_map[r['key']] for r in rows if r['split'] == 'validation']
        all_obs = [r['observed'] for r in rows]
        all_sim = [sim_map[r['key']] for r in rows]

        cal_met = ashrae_metrics(cal_obs, cal_sim)
        val_met = ashrae_metrics(val_obs, val_sim)
        all_met = ashrae_metrics(all_obs, all_sim)

        entry = {
            'id': cand['id'],
            'label_en': cand['label_en'],
            'label_ar': cand['label_ar'],
            'r_multiplier': cand['r_multiplier'],
            'wall_R_m2K_W': cand['spec']['wall_R_m2K_W'],
            'roof_R_m2K_W': cand['spec']['roof_R_m2K_W'],
            'floor_R_m2K_W': cand['spec']['floor_R_m2K_W'],
            'infiltration_ach': cand['spec']['infiltration_ach'],
            'thermal_mass': cand['spec']['thermal_mass'],
            'window_SHGC': cand['spec']['window_SHGC'],
            'calibration': cal_met,
            'validation': val_met,
            'overall': all_met,
        }
        evaluated.append(entry)
        if best_entry is None or cal_met['rmse'] < best_entry['calibration']['rmse']:
            best_entry = entry
            best_hourly = (sim_map, zone_t, out_t)

    evaluated.sort(key=lambda e: e['calibration']['rmse'])
    sim_map, zone_t_map, out_t_map = best_hourly

    # Build aligned comparison rows for the frozen winning candidate.
    aligned_rows = []
    for r in rows:
        k = r['key']
        sim_val = sim_map[k]
        aligned_rows.append({
            'timestamp': r['timestamp'],
            'season': r['season'],
            'split': r['split'],
            'observed': r['observed'],
            'simulated': sim_val,
            'residual_obs_minus_sim': r['observed'] - sim_val,
            'csv_outdoor_temp_c': r['outdoor_temp_c'],
            'epw_outdoor_temp_c': out_t_map.get(k),
            'sim_zone_temp_c': zone_t_map.get(k),
        })

    season_metrics = {}
    for s_name in meta['seasons']:
        sub = [x for x in aligned_rows if x['season'] == s_name]
        season_metrics[s_name] = ashrae_metrics([x['observed'] for x in sub], [x['simulated'] for x in sub])

    weather_alignment = _weather_alignment_check(rows, out_t_map, wmeta.get('display_name', 'Weather'))

    # Export comparison CSV.
    csv_path = job_review / 'ashrae_calibration_comparison.csv'
    with csv_path.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle)
        writer.writerow([
            'timestamp', 'season', 'split', f'observed_{meta["target_unit"]}',
            f'simulated_{meta["target_unit"]}', 'residual_obs_minus_sim',
            'csv_outdoor_temp_c', 'epw_outdoor_temp_c', 'sim_zone_temp_c',
        ])
        for x in aligned_rows:
            writer.writerow([
                x['timestamp'], x['season'], x['split'],
                f'{x["observed"]:.6f}', f'{x["simulated"]:.6f}', f'{x["residual_obs_minus_sim"]:.6f}',
                '' if x['csv_outdoor_temp_c'] is None else f'{x["csv_outdoor_temp_c"]:.3f}',
                '' if x['epw_outdoor_temp_c'] is None else f'{x["epw_outdoor_temp_c"]:.3f}',
                '' if x['sim_zone_temp_c'] is None else f'{x["sim_zone_temp_c"]:.3f}',
            ])

    summary = {
        'status': 'workflow_completed',
        'workflow': 'ashrae_single_csv_calibration',
        'filename': req['filename'],
        'calibration_mode': mode,
        'heating_efficiency': heating_eff,
        'cooling_cop': cooling_cop,
        'used_csv_setpoints': use_csv_sp,
        'weather': {
            'id': wmeta.get('id', 'default'),
            'display_name': wmeta.get('display_name', 'Weather'),
        },
        'csv_meta': meta,
        'base_spec': base_spec,
        'selected_candidate': best_entry,
        'calibration_metrics': best_entry['calibration'],
        'validation_metrics': best_entry['validation'],
        'overall_metrics': best_entry['overall'],
        'season_metrics': season_metrics,
        'weather_alignment': weather_alignment,
        'candidates': evaluated,
        'ashrae_limits': {
            'hourly_nmbe_pct': ASHRAE_NMBE_LIMIT_PCT,
            'hourly_cv_rmse_pct': ASHRAE_CVRMSE_LIMIT_PCT,
        },
    }

    dump(job_review / 'ashrae_calibration_summary.json', summary)
    report_html = _render_ashrae_report_html(summary, aligned_rows)
    (job_review / 'ashrae_calibration_report.html').write_text(report_html, encoding='utf-8')
    return summary

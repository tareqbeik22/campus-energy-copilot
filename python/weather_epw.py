"""Validate and parse EnergyPlus Weather (.epw) files for any city worldwide.

Extracts Site:Location metadata and summer/winter sizing design-day conditions
directly from standard EnergyPlus EPW files using Python standard library only.
"""

import hashlib
import math
from pathlib import Path
import re

from reference_inputs import require

MAX_EPW_BYTES = 10 * 1024 * 1024
EPW_REQUEST_LIMIT = 4 * ((MAX_EPW_BYTES + 2) // 3) + 4096


def sanitize_epw_filename(name):
    raw = Path(str(name or 'custom_weather.epw')).name
    clean = re.sub(r'[^A-Za-z0-9._-]+', '_', raw).strip('._') or 'custom_weather.epw'
    if not clean.lower().endswith('.epw'):
        clean += '.epw'
    return clean[:96]


def _stull_wetbulb(t_db_c, rh_pct):
    """Compute wet-bulb temperature (C) from dry-bulb (C) and relative humidity (%) via Stull (2011)."""
    rh = max(5.0, min(100.0, float(rh_pct)))
    t = float(t_db_c)
    tw = (
        t * math.atan(0.151977 * math.sqrt(rh + 8.313659))
        + math.atan(t + rh)
        - math.atan(rh - 1.676331)
        + 0.00391838 * (rh ** 1.5) * math.atan(0.023101 * rh)
        - 4.686035
    )
    return min(tw, t - 0.5)


def _std_pressure_pa(elevation_m):
    return 101325.0 * ((1.0 - 2.25577e-5 * elevation_m) ** 5.25588)


def parse_epw_bytes(data, filename='custom_weather.epw'):
    """Validate an EnergyPlus .epw payload and extract Site:Location + design-day parameters."""
    require(isinstance(data, (bytes, bytearray)), 'Invalid EPW payload.')
    require(1024 <= len(data) <= MAX_EPW_BYTES,
            f'EPW file must be between 1 KB and {MAX_EPW_BYTES // (1024 * 1024)} MB.')
    text = bytes(data).decode('utf-8-sig', errors='replace')
    lines = text.splitlines()
    require(len(lines) >= 8768, 'EPW file must contain 8 header lines and at least 8760 hourly rows.')
    header = [part.strip() for part in lines[0].split(',')]
    require(len(header) >= 10 and header[0].upper() == 'LOCATION',
            'Invalid EPW header: first line must start with LOCATION and contain 10 fields.')

    city = header[1] or 'Custom City'
    state = header[2]
    country = header[3]
    try:
        lat = float(header[6])
        lon = float(header[7])
        tz = float(header[8])
        elev = float(header[9])
    except ValueError as exc:
        raise ValueError('Invalid latitude, longitude, timezone, or elevation in EPW LOCATION header.') from exc
    require(-90.0 <= lat <= 90.0 and math.isfinite(lat), 'EPW latitude out of range [-90, 90].')
    require(-180.0 <= lon <= 180.0 and math.isfinite(lon), 'EPW longitude out of range [-180, 180].')
    require(-12.0 <= tz <= 14.0 and math.isfinite(tz), 'EPW time zone out of range [-12, 14].')
    require(-500.0 <= elev <= 6000.0 and math.isfinite(elev), 'EPW elevation out of range [-500, 6000] m.')

    temps = []
    rhs = []
    pressures = []
    daily = {}
    for line in lines[8:]:
        if not line.strip():
            continue
        parts = line.split(',')
        if len(parts) < 10:
            continue
        try:
            month = int(parts[1])
            day = int(parts[2])
            t_db = float(parts[6])
            rh = float(parts[8])
            pres = float(parts[9])
        except ValueError:
            continue
        if not (-90.0 <= t_db <= 65.0):
            continue
        temps.append(t_db)
        rhs.append(rh if 0.0 <= rh <= 100.0 else 50.0)
        if 50000.0 <= pres <= 110000.0:
            pressures.append(pres)
        bucket = daily.setdefault((month, day), [t_db, t_db])
        if t_db < bucket[0]:
            bucket[0] = t_db
        if t_db > bucket[1]:
            bucket[1] = t_db

    require(len(temps) >= 8760, f'EPW file contains only {len(temps)} valid hourly rows (need 8760).')
    indexed = sorted(enumerate(temps), key=lambda pair: pair[1])
    n = len(indexed)
    # 0.4% coldest hour (winter 99.6% design) and 99.6% hottest hour (summer 0.4% design).
    winter_idx, winter_db = indexed[max(0, int(0.004 * n))]
    summer_idx, summer_db = indexed[min(n - 1, int(0.996 * n))]
    summer_wb = _stull_wetbulb(summer_db, rhs[summer_idx])

    hottest_days = sorted(daily.values(), key=lambda pair: pair[1], reverse=True)[:5]
    avg_range = sum(hi - lo for lo, hi in hottest_days) / max(1, len(hottest_days))
    summer_range = round(max(4.0, min(22.0, avg_range)), 2)
    pressure_pa = round(sum(pressures) / len(pressures), 1) if pressures else round(_std_pressure_pa(elev), 1)

    label_parts = [p for p in (city, state, country) if p]
    display_name = ', '.join(label_parts) if label_parts else sanitize_epw_filename(filename)
    return {
        'filename': sanitize_epw_filename(filename),
        'display_name': display_name,
        'city': city,
        'state': state,
        'country': country,
        'latitude': round(lat, 4),
        'longitude': round(lon, 4),
        'time_zone': round(tz, 2),
        'elevation_m': round(elev, 1),
        'annual_mean_C': round(sum(temps) / n, 2),
        'winter_design_C': round(winter_db, 2),
        'summer_design_C': round(summer_db, 2),
        'summer_wetbulb_C': round(summer_wb, 2),
        'summer_range_C': summer_range,
        'winter_month': 1 if lat >= 0 else 7,
        'summer_month': 7 if lat >= 0 else 1,
        'pressure_Pa': pressure_pa,
        'hours': n,
        'bytes': len(data),
        'sha256': hashlib.sha256(data).hexdigest(),
        'is_default': False,
    }


BUNDLED_SAUDI_WEATHERS = (
    ('sau_riyadh', 'data/weather/SAU_Riyadh_TMYx.epw', 'الرياض — الرياض (Riyadh, SAU · TMYx)'),
    ('sau_dhahran', 'data/weather/SAU_Dhahran_TMYx.epw', 'الظهران — الشرقية (Dhahran, SAU · TMYx)'),
    ('sau_madinah', 'data/weather/SAU_Madinah_TMYx.epw', 'المدينة المنورة (Madinah, SAU · TMYx)'),
    ('sau_abha', 'data/weather/SAU_Abha_TMYx.epw', 'أبها — عسير (Abha, SAU · TMYx)'),
)


def default_ottawa_weather(package):
    """Return pinned metadata for the bundled Ottawa CWEC 2016 weather file."""
    path = Path(package) / 'data/Ottawa_CWEC_2016.epw'
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        'id': 'default_ottawa',
        'filename': 'Ottawa_CWEC_2016.epw',
        'display_name': 'Ottawa CWEC 2016 (Reference)',
        'city': 'Ottawa',
        'state': 'ON',
        'country': 'CAN',
        'latitude': 45.317,
        'longitude': -75.667,
        'time_zone': -5.0,
        'elevation_m': 114.9,
        'annual_mean_C': 6.34,
        'winter_design_C': -25.1,
        'summer_design_C': 30.6,
        'summer_wetbulb_C': 22.1,
        'summer_range_C': 10.6,
        'winter_month': 1,
        'summer_month': 7,
        'pressure_Pa': 99950.0,
        'hours': 8760,
        'bytes': path.stat().st_size,
        'sha256': digest,
        'is_default': True,
    }


def bundled_weather_catalog(package):
    """Build ordered (weather_id -> (path_or_None, meta)) registry with Saudi cities first and Riyadh default."""
    pkg = Path(package)
    registry = {}
    default_id = None
    for wid, rel_path, label in BUNDLED_SAUDI_WEATHERS:
        epw_path = pkg / rel_path
        if epw_path.is_file():
            meta = parse_epw_bytes(epw_path.read_bytes(), epw_path.name)
            meta['id'] = wid
            meta['display_name'] = label
            meta['is_default'] = (wid == 'sau_riyadh')
            registry[wid] = (epw_path, meta)
            if default_id is None:
                default_id = wid
    ottawa_path = pkg / 'data/Ottawa_CWEC_2016.epw'
    if ottawa_path.is_file():
        ott = default_ottawa_weather(pkg)
        ott['is_default'] = (default_id is None)
        registry['default_ottawa'] = (None, ott)
        if default_id is None:
            default_id = 'default_ottawa'
    return registry, (default_id or 'default_ottawa')

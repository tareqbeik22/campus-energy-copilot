"""Convert traditional end-of-hour EnergyPlus CSV and compare to supplied observations."""

import argparse
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import re
import sys

from align_hourly import HEADER, ONE_HOUR, evaluate, label, timestamp

STAMP = re.compile(r'([0-9]{2})/([0-9]{2})\s+([0-9]{2}):00:00')
LOCAL_START = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00')
STREAM = re.compile(r'.+:Zone Ideal Loads Zone Sensible Heating Rate\s*\[W\]\(Hourly\)', re.I)
MAX_CSV_BYTES = 32_000_000


def convert(path, column, local_start, hours, offset_minutes):
    if not LOCAL_START.fullmatch(local_start):
        raise ValueError('Local start must be YYYY-MM-DDThh:00:00 without a UTC suffix.')
    if not STREAM.fullmatch(column):
        raise ValueError('Select one named hourly ideal-loads sensible heating rate column in W.')
    if not 2 <= hours <= 8784:
        raise ValueError('Expected 2–8784 hours.')
    if not -720 <= offset_minutes <= 840 or offset_minutes % 60:
        raise ValueError('This release requires a fixed whole-hour offset from -720 to +840 minutes.')
    start = datetime.fromisoformat(local_start)
    offset = timezone(timedelta(minutes=offset_minutes))
    with path.open('rb') as handle:
        raw = handle.read(MAX_CSV_BYTES + 1)
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError('Source CSV exceeds 32 MB.')
    reader = csv.reader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    headers = [value.strip() for value in next(reader, [])]
    if headers.count('Date/Time') != 1 or headers.count(column) != 1:
        raise ValueError('Expected exactly one Date/Time column and one selected heating column.')
    time_idx, value_idx = headers.index('Date/Time'), headers.index(column)
    rows = []
    for i, row in enumerate(reader):
        if len(row) != len(headers) or i >= hours:
            raise ValueError(f'Unexpected row width or extra hour at CSV line {reader.line_num}.')
        interval_start = start + i * ONE_HOUR
        match = STAMP.fullmatch(row[time_idx].strip())
        expected = (interval_start.month, interval_start.day, interval_start.hour + 1)
        if not match or tuple(map(int, match.groups())) != expected:
            raise ValueError(f'Invalid or out-of-sequence timestamp at CSV line {reader.line_num}; '
                             f'expected {expected[0]:02d}/{expected[1]:02d} {expected[2]:02d}:00:00.')
        value = float(row[value_idx])
        if not math.isfinite(value) or not 0 <= value <= 1e12:
            raise ValueError(f'Invalid heating power at CSV line {reader.line_num}.')
        rows.append((label(interval_start.replace(tzinfo=offset).astimezone(timezone.utc)), value))
    if len(rows) != hours:
        raise ValueError(f'Expected {hours} hourly rows; found {len(rows)}.')
    return rows, hashlib.sha256(raw).hexdigest()


def write_csv(path, headers, rows):
    with path.open('x', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('energyplus-csv', 'observed', 'output'):
        parser.add_argument('--' + key, type=Path, required=True)
    for key in ('local-start', 'column', 'holdout-start'):
        parser.add_argument('--' + key, required=True)
    parser.add_argument('--hours', type=int, required=True)
    parser.add_argument('--utc-offset-minutes', type=int, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for name in ('energyplus_utc.csv', 'aligned_hourly.csv', 'summary.json'):
        if (args.output / name).exists():
            parser.error('Use a fresh output directory.')
    summary = {
        'status': 'input_rejected', 'stage': 'conversion',
        'declared_source': {
            'local_standard_start': args.local_start, 'utc_offset_minutes': args.utc_offset_minutes,
            'rows_expected': args.hours, 'column': args.column,
            'time_basis': 'Traditional EnergyPlus local-standard interval end; no DST; caller-declared year',
        },
        'energyplus_processes_started': 0, 'parameter_fit_performed': False,
    }
    try:
        series, fingerprint = convert(args.energyplus_csv, args.column, args.local_start,
                                      args.hours, args.utc_offset_minutes)
        simulated = args.output / 'energyplus_utc.csv'
        write_csv(simulated, HEADER, series)
        summary.update(stage='alignment', source_sha256=fingerprint,
                       converted_hours=len(series), first_utc=series[0][0], last_utc=series[-1][0],
                       converted_sha256=hashlib.sha256(simulated.read_bytes()).hexdigest())
        report, rows = evaluate(args.observed, simulated, timestamp(series[0][0]),
                                timestamp(args.holdout_start), timestamp(series[-1][0]) + ONE_HOUR)
        summary['alignment'] = report
        if rows:
            aligned = args.output / 'aligned_hourly.csv'
            write_csv(aligned, rows[0].keys(), [row.values() for row in rows])
            summary.update(status='conversion_and_alignment_completed',
                           aligned_sha256=hashlib.sha256(aligned.read_bytes()).hexdigest())
    except (OSError, ValueError, OverflowError, csv.Error) as exc:
        summary['error'] = str(exc)
    summary['python_version'] = sys.version.split()[0]
    (args.output / 'summary.json').write_text(json.dumps(summary, indent=2, allow_nan=False) + '\n')
    print(summary['status'], flush=True)
    return 0 if summary['status'] == 'conversion_and_alignment_completed' else 2


if __name__ == '__main__':
    sys.exit(main())

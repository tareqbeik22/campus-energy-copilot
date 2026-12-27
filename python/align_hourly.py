"""Compare hourly sensible heating power by exact UTC interval start."""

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

HEADER = ('interval_start_utc', 'sensible_heating_W')
ONE_HOUR = timedelta(hours=1)
MAX_BYTES = 2_000_000
UTC_HOUR = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00Z')


def timestamp(value):
    if not UTC_HOUR.fullmatch(value):
        raise ValueError('Expected a UTC hour start like 2026-01-01T00:00:00Z.')
    return datetime.fromisoformat(value)


def label(stamp):
    return stamp.isoformat().replace('+00:00', 'Z')


def read_series(path):
    with path.open('rb') as handle:
        return parse_series(handle.read(MAX_BYTES + 1))


def parse_series(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError('CSV exceeds 2 MB.')
    reader = csv.reader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    if next(reader, None) != list(HEADER):
        raise ValueError('Expected columns: ' + ','.join(HEADER))
    values = {}
    for row in reader:
        if len(row) != len(HEADER):
            raise ValueError(f'CSV line {reader.line_num} must have two columns.')
        key = timestamp(row[0])
        if key in values:
            raise ValueError(f'Duplicate hour {label(key)} at CSV line {reader.line_num}.')
        power = float(row[1])
        if not math.isfinite(power) or not 0 <= power <= 1e12:
            raise ValueError(f'Invalid sensible heating power at CSV line {reader.line_num}.')
        values[key] = power
    return values, hashlib.sha256(raw).hexdigest()


def coverage(values, expected):
    missing = sorted(expected - values.keys())
    outside = sorted(values.keys() - expected)
    return {
        'missing_hours': len(missing), 'outside_window_hours': len(outside),
        'first_missing_utc': [label(x) for x in missing[:5]],
        'first_outside_utc': [label(x) for x in outside[:5]],
    }


def metrics(rows):
    count = len(rows)
    observed = math.fsum(row['observed_W'] for row in rows) / count
    simulated = math.fsum(row['simulated_W'] for row in rows) / count
    errors = [row['residual_W'] for row in rows]
    bias = math.fsum(errors) / count
    rmse = math.sqrt(math.fsum(err * err for err in errors) / count)
    return {
        'hours': count, 'mean_observed_W': observed, 'mean_simulated_W': simulated,
        'mean_bias_W': bias, 'mae_W': math.fsum(map(abs, errors)) / count,
        'rmse_W': rmse, 'nrmse_percent_of_observed_mean': 100 * rmse / observed if observed else None,
        'bias_percent_of_observed_mean': 100 * bias / observed if observed else None,
    }


def evaluate(observed_file, simulated_file, start, split, end):
    if not start < split < end or (end - start) // ONE_HOUR > 8784:
        raise ValueError('Require start < holdout start < end and a maximum window of 8784 hours.')
    times = [start + i * ONE_HOUR for i in range((end - start) // ONE_HOUR)]
    expected = set(times)
    report = {
        'status': 'input_rejected',
        'start_utc': label(start), 'holdout_start_utc': label(split), 'end_exclusive_utc': label(end),
        'quantity': 'Mean sensible heating power in W over the hour beginning at interval_start_utc',
        'join': 'Exact UTC key; no resampling or missing-value imputation',
        'residual': 'simulated minus observed', 'parameter_fit_performed': False,
        'data_origin_verified': False, 'acceptance_threshold_applied': False,
        'inputs': {},
    }
    series = {}
    for kind, file in [('observed', observed_file), ('simulated', simulated_file)]:
        try:
            values, fingerprint = read_series(file)
        except (OSError, ValueError, csv.Error) as exc:
            report['inputs'][kind] = {'error': str(exc)}
            continue
        series[kind] = values
        report['inputs'][kind] = {'sha256': fingerprint, 'rows': len(values), **coverage(values, expected)}
    if len(series) != 2 or any(item['missing_hours'] or item['outside_window_hours']
                               for item in report['inputs'].values()):
        return report, []
    rows = []
    for key in times:
        observed = series['observed'][key]
        simulated = series['simulated'][key]
        rows.append({
            'interval_start_utc': label(key), 'partition': 'training' if key < split else 'holdout',
            'observed_W': observed, 'simulated_W': simulated, 'residual_W': simulated - observed,
        })
    report['status'] = 'aligned_comparison_completed'
    report['metrics'] = {part: metrics([r for r in rows if r['partition'] == part])
                         for part in ('training', 'holdout')}
    return report, rows


def main():
    parser = argparse.ArgumentParser()
    for flag in ('observed', 'simulated', 'output'):
        parser.add_argument('--' + flag, type=Path, required=True)
    for flag in ('start', 'holdout-start', 'end'):
        parser.add_argument('--' + flag, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if any((args.output / name).exists() for name in ('summary.json', 'aligned_hourly.csv')):
        parser.error('Use a fresh output directory.')
    try:
        report, rows = evaluate(args.observed, args.simulated, timestamp(args.start),
                                timestamp(args.holdout_start), timestamp(args.end))
    except (ValueError, OverflowError) as exc:
        report, rows = {'status': 'input_rejected', 'error': str(exc)}, []
    report['execution'] = {
        'python_version': sys.version.split()[0], 'energyplus_processes_started': 0,
        'utc_finished': datetime.now(timezone.utc).isoformat(),
    }
    if rows:
        output = args.output / 'aligned_hourly.csv'
        with output.open('w', encoding='utf-8', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        report['aligned_hourly_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
    (args.output / 'summary.json').write_text(
        json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False) + '\n', encoding='utf-8')
    print(report['status'], flush=True)
    return 0 if rows else 2


if __name__ == '__main__':
    sys.exit(main())

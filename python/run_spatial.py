"""Shared comparison and CondFD reporting helpers from P09O."""

import csv

from align_hourly import metrics, read_series
from reference_inputs import require

ALGORITHM = 'ConductionFiniteDifference'
SCHEME = 'FullyImplicitFirstOrder'
DAYS = 30
STEPS_PER_HOUR = 30
EVAL_HOURS = 120
SETTINGS_LABEL = 'ConductionFiniteDifference HeatBalanceSettings'
REPEAT_LIMIT_W = 0.1
REPEAT_DAY_PAIRS = 7


def verify_settings(path, constant, tolerance_K=0.002):
    rows = list(csv.reader(path.read_text(encoding='utf-8-sig').splitlines()))
    fields = [row for row in rows
              if row and row[0].strip() == SETTINGS_LABEL]
    require(len(fields) == 1 and len(fields[0]) == 5,
            f'Missing or ambiguous CondFD settings in {path.name}.')
    _, scheme, reported, relaxation, tolerance = (field.strip() for field in fields[0])
    settings = {
        'scheme': scheme, 'space_discretization_constant': float(reported),
        'starting_relaxation_factor': float(relaxation), 'inside_face_temperature_tolerance_K': float(tolerance),
    }
    require(scheme == SCHEME and (float(reported), float(relaxation), float(tolerance)) == (constant, 1.0, tolerance_K),
            f'Unexpected effective CondFD settings for constant {constant} and tolerance {tolerance_K} K.')
    numerical = [row for row in rows
                 if row and row[0].strip() == 'ConductionFiniteDifference Numerical Parameters']
    require(len(numerical) == 1 and len(numerical[0]) == 3,
            f'Missing or ambiguous CondFD relaxation results in {path.name}.')
    start, final = map(float, numerical[0][1:])
    require(start == 1.0 and 0 < final <= start, f'Unexpected relaxation results in {path.name}.')
    settings['reported_final_relaxation_factor'] = final
    return settings


def ordered_trace(path, times):
    values, digest = read_series(path)
    require(set(values) == set(times), f'Unexpected UTC coverage in {path.name}.')
    return [values[stamp] for stamp in times], digest


def comparison(reference, values):
    return metrics([
        {'observed_W': target, 'simulated_W': value, 'residual_W': value - target}
        for target, value in zip(reference, values, strict=True)
    ])

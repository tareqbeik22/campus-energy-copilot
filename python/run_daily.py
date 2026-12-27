"""Evaluate frozen resistance models against a daily exterior schedule."""
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import platform
import struct
import sys
import traceback

from align_hourly import HEADER, label, metrics, read_series
from convert_energyplus import write_csv
from daily_profile import PROFILE, is_transition, temperature_at
from reference_inputs import require
from resource_guard import dump, project_lock, sha
from run_native_csv import read, run_case
from verification import analytical

START = datetime(2001, 1, 1, 5, tzinfo=timezone.utc)


def workflow(package, review, simulate):
    frozen = read(package / 'data/frozen_calibration.json')
    base = read(package / 'data/analytical_contract.json')
    res = {'grid': frozen['grid_layer_R_m2K_W'], 'fitted': frozen['fitted_layer_R_m2K_W']}
    hours = [START + timedelta(hours=i) for i in range(72)]
    dump(review / 'daily_plan.json', {'source': frozen, 'profile': PROFILE, 'heating_setpoint_C': 20,
                                     'refit_allowed': False, 'evaluation_hours': [25, 72]})
    observations = []
    for hour_index, hour in enumerate(hours[24:], 25):
        boundary = temperature_at(hour_index)
        power = analytical({**base, 'layer_resistance_m2K_W': frozen['synthetic_truth_layer_R'],
                            'outside_air_C': boundary})['heating_W']
        observed = round(power + (0.4 if hour_index % 2 else -0.4), 3)
        observations.append((hour_index, hour, boundary, observed))
    write_csv(review / 'synthetic_observed.csv', HEADER,
              [(label(hour), value) for _, hour, _, value in observations])
    result = {}
    for name, resistance in res.items():
        simulated, fingerprint = read_series(simulate(name, resistance))
        require(set(simulated) == set(hours), 'Unexpected UTC coverage for ' + name)
        paired = [{
            'interval_start_utc': label(hour), 'ordinal_hour': i, 'boundary_C': boundary,
            'first_hour_after_switch': is_transition(i), 'observed_W': power,
            'simulated_W': simulated[hour], 'residual_W': simulated[hour] - power,
        } for i, hour, boundary, power in observations]
        write_csv(review / f'residuals_{name}.csv', paired[0].keys(), [r.values() for r in paired])
        result[name] = {
            'resistance_m2K_W': resistance, 'simulation_sha256': fingerprint,
            'all_48_hours': metrics(paired),
            'plateau_40_hours': metrics([r for r in paired if not r['first_hour_after_switch']]),
            'transition_8_hours': metrics([r for r in paired if r['first_hour_after_switch']]),
        }
    return {
        'status': 'workflow_completed', 'cases': result, 'refit_performed': False,
        'measured_data_used': False,
        'scope': 'Massless fixed-boundary box with a daily step schedule; no field or dynamic weather validation',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('package', 'run', 'review'):
        parser.add_argument('--' + flag, type=Path, required=True)
    args = parser.parse_args()
    package, run, review = (path.resolve() for path in (args.package, args.run, args.review))
    report = {'status': 'blocked_or_failed'}
    try:
        for name, digest in read(package / 'package_manifest.json')['files'].items():
            require(sha(package / name) == digest, f'Package file changed: {name}')
        config = read(package / 'data/settings.json')
        root = Path(config['project_root']).resolve()
        require(platform.system() == 'Windows' and platform.python_version() == config['expected_python']
                and struct.calcsize('P') == 8 and Path(sys.executable).resolve()
                == Path(config['python_executable']).resolve(), 'Use the project Windows Python 3.12.3 x64.')
        require(run.parent == root / 'runs' and review.parent == root / 'workspaces'
                and run.name == review.name and run.name.startswith('P09H_'), 'Unexpected output paths.')
        run.parent.mkdir(exist_ok=True)
        run.mkdir(exist_ok=False)
        cases = review / 'cases'
        cases.mkdir()

        def simulate(name, resistance):
            case = cases / name
            case.mkdir()
            result = run_case(package, run / name, case, config, resistance)
            dump(case / 'native_csv_checks.json', result)
            require(result['csv_sql_passed'] and result['plateau_physics']['passed'],
                    'Native CSV or analytical verification failed for ' + name)
            return case / 'energyplus_utc.csv'

        with project_lock(root, run):
            report = workflow(package, review, simulate)
    except Exception as exc:
        report['error'] = str(exc)
        (review / 'error.log').write_text(traceback.format_exc(), encoding='utf-8')
    report['engine_processes_started'] = len(list(review.glob('cases/*/engine_started.json')))
    dump(review / 'summary.json', report)
    print(report['status'], flush=True)
    return 0 if report['status'] == 'workflow_completed' else 2


if __name__ == '__main__':
    sys.exit(main())

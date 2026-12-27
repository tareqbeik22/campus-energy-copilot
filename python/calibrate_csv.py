"""Fit a controlled-box density grid from CSV and verify a frozen holdout."""

import csv
from datetime import timedelta
import hashlib

from align_hourly import coverage, label, parse_series, read_series
from benchmark import START
from calibration_report import write_report
from convert_energyplus import write_csv
from daily_profile import PROFILE
from reference_inputs import require
from resource_guard import dump, sha
from run_calibration import errors, verified_loads
from run_native_csv import build_boundary_model, read
from run_spatial import ALGORITHM, DAYS, STEPS_PER_HOUR
from thermal_mass import SPECIFIC_HEAT_J_KG_K, THICKNESS_M


def calibration_times():
    return [START + timedelta(hours=i) for i in range(DAYS * 24)]


def inspect_targets(readers, times, mode):
    targets, diagnostics = {}, {}
    for name, reader in readers.items():
        try:
            values, digest = reader()
            details = coverage(values, set(times))
            diagnostics[name] = {'sha256': digest, 'rows': len(values), **details}
            if details['missing_hours'] == details['outside_window_hours'] == 0:
                targets[name] = [values[stamp] for stamp in times]
        except (OSError, ValueError, csv.Error) as exc:
            diagnostics[name] = {'parse_error': str(exc)}
    report = {'mode': mode, 'expected_rows_per_scenario': len(times), 'first_utc': label(times[0]),
              'last_utc': label(times[-1]), 'scenarios': diagnostics}
    return targets, report


def preview_targets(inputs, window):
    readers = {name: lambda raw=raw: parse_series(raw) for name, raw in inputs.items()}
    targets, report = inspect_targets(readers, calibration_times()[-window:], 'user_supplied')
    return {**report, 'valid': len(targets) == 2}


def load_targets(data, training_csv, holdout_csv, times, review):
    require((training_csv is None) == (holdout_csv is None), 'Supply both observation CSV paths or neither.')
    mode = 'bundled_synthetic_demo' if training_csv is None else 'user_supplied'
    sources = {'training': training_csv, 'holdout': holdout_csv}
    readers = {name: lambda source=path or data / f'demo_{name}_loads.csv': read_series(source)
               for name, path in sources.items()}
    targets, report = inspect_targets(readers, times, mode)
    dump(review / 'input_validation.json', report)
    require(len(targets) == 2, 'Observation CSV validation failed. See input_validation.json.')
    return mode, targets, report['scenarios']


def workflow(package, review, simulate, training_csv=None, holdout_csv=None):
    data = package / 'data'
    plan = read(data / 'dynamic_calibration.json')
    material = read(data / 'spatial_reference.json')
    constant = plan['space_discretization_constant']
    tolerance = plan['inside_face_temperature_tolerance_K']
    window = plan['comparison_window_hours']
    candidates = plan['training_density_candidates_kg_m3']
    holdout_profile = tuple(tuple(pair) for pair in plan['holdout_profile'])
    resistance = material['resistance_m2K_W']
    library = plan['audited_native_training_library']
    times = calibration_times()
    comparison_times = times[-window:]
    labels = [label(stamp) for stamp in comparison_times]
    mode, targets, inputs = load_targets(data, training_csv, holdout_csv, comparison_times, review)
    dump(review / 'calibration_contract.json', {
        'input_mode': mode, 'input_diagnostics': inputs, 'training_library': library,
        'training_profile_local_standard_time': PROFILE, 'holdout_profile_local_standard_time': holdout_profile,
        'fixed_layer_resistance_m2K_W': resistance, 'fixed_thickness_m': THICKNESS_M,
        'fixed_specific_heat_J_kgK': SPECIFIC_HEAT_J_KG_K,
        'timesteps_per_hour': STEPS_PER_HOUR, 'run_days': DAYS,
        'space_discretization_constant': constant, 'inside_face_temperature_tolerance_K': tolerance,
        'split': 'Different exterior forcing schedules, with exact UTC alignment within each scenario.',
        'objective': 'Minimum training hourly RMSE, lower density first on an exact tie.',
    })

    training = targets['training']
    records, series, models = {}, {}, {}
    for density in candidates:
        record = library['candidates'][str(density)]
        _, model = build_boundary_model(package, resistance, density, DAYS, STEPS_PER_HOUR, ALGORITHM,
                                        space_constant=constant, inside_face_tolerance=tolerance)
        require(hashlib.sha256(model.encode()).hexdigest() == record['idf_sha256'],
                f'Archived training IDF fingerprint differs for density {density}.')
        path = data / f'training_density_{density}.csv'
        values, evidence = verified_loads(path, path.with_suffix('.eio'), times, constant, tolerance, window)
        require(evidence['trace_sha256'] == record['trace_sha256'],
                f'Archived training trace fingerprint differs for density {density}.')
        models[density], series[density] = model, values
        records[density] = {**evidence, **errors(training, values)}
    ranking = sorted(candidates, key=lambda density: (records[density]['rmse_W'], density))
    selected = ranking[0]
    fit = {
        'selected_density_kg_m3': selected,
        'selected_areal_heat_capacity_kJ_m2K': selected * THICKNESS_M * SPECIFIC_HEAT_J_KG_K / 1000,
        'training_ranked_densities_kg_m3': ranking,
        'training_rmse_margin_vs_runner_up_W': records[ranking[1]]['rmse_W'] - records[selected]['rmse_W'],
        'candidate_metrics': records,
    }
    dump(review / 'frozen_training_fit.json', fit)
    (review / 'training_model.idf').write_bytes(models[selected].encode())
    write_csv(review / 'training_comparison.csv',
              ['interval_start_utc', 'target_W', *(f'density_{d}_W' for d in candidates)],
              [(stamp, expected, *(series[d][i] for d in candidates))
               for i, (stamp, expected) in enumerate(zip(labels, training, strict=True))])

    path, eio = simulate('holdout_frozen_density', resistance, selected, holdout_profile, constant, tolerance)
    values, evidence = verified_loads(path, eio, times, constant, tolerance, window)
    target = targets['holdout']
    rows = [(stamp, expected, actual, actual - expected)
            for stamp, expected, actual in zip(labels, target, values, strict=True)]
    write_csv(review / 'holdout_comparison.csv',
              ['interval_start_utc', 'target_W', 'frozen_simulation_W', 'residual_W'], rows)
    holdout = {**evidence, **errors(target, values)}
    write_report(review, mode, fit, holdout, rows)
    return {
        'status': 'workflow_completed', 'input_mode': mode, 'input_diagnostics': inputs,
        'fit': fit, 'holdout': holdout, 'hours_per_scenario_compared': window,
        'holdout_eligible_for_parameter_selection': False,
        'output_report': 'calibration_report.html',
    }

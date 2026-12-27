"""Verify the native EnergyPlus CSV against SQLite for the existing reference box."""

import csv
from datetime import datetime, timedelta, timezone
import json
import hashlib
from pathlib import Path
import shutil

from align_hourly import HEADER, evaluate, label
from convert_energyplus import STREAM, convert, write_csv
from intake import DEFAULTS, generate, serialize
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from verification import HR, IDEAL, extract_sql
from daily_profile import PROFILE, SCHEDULE_NAME, schedule_object
from thermal_mass import add_material_mass, run_checks
from runtime_resources import platform_resources, verify_engine_paths

LOCAL_START = '2001-01-01T00:00:00'
OFFSET_MINUTES = -300
HOURS = 72
CSV_SQL_LIMIT_W = 0.01
# Request native CSV and retain EIO, END and SQL diagnostics.
REPORTING_OBJECTS = '\nOutputControl:Files, Yes, Yes, Yes, Yes, Yes, Yes;\nOutputControl:Timestamp, No, No;\n'


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def check_native_csv(source, sql_rows, review, hours=HOURS):
    with source.open(encoding='utf-8-sig', newline='') as handle:
        headers = [h.strip() for h in next(csv.reader(handle), [])]
    columns = [h for h in headers if STREAM.fullmatch(h) and h.split(':', 1)[0].upper() == IDEAL.upper()]
    require(len(columns) == 1, 'Expected exactly one ideal-loads sensible heating rate for the box.')
    values, digest = convert(source, columns[0], LOCAL_START, hours, OFFSET_MINUTES)
    require([row['hour_index'] for row in sql_rows] == list(range(1, hours + 1)),
            'Unexpected SQL hourly sequence.')
    start = datetime(2001, 1, 1, 5, tzinfo=timezone.utc)
    end = start + timedelta(hours=hours)
    split = start + timedelta(hours=24)
    sql_series = [(label(start + timedelta(hours=r['hour_index'] - 1)), r[HR]) for r in sql_rows]
    simulated = review / 'energyplus_utc.csv'
    sql_ref = review / 'sql_reference_utc.csv'
    write_csv(simulated, HEADER, values)
    write_csv(sql_ref, HEADER, sql_series)
    report, rows = evaluate(sql_ref, simulated, start, split, end)
    require(len(rows) == hours, 'UTC alignment between native CSV and SQLite failed.')
    write_csv(review / 'aligned_hourly.csv', rows[0].keys(), [r.values() for r in rows])
    max_difference = max(abs(r['residual_W']) for r in rows)
    return {
        'native_csv_sha256': digest, 'hourly_column': columns[0], 'converted_hours': len(rows),
        'declared_local_start': LOCAL_START, 'local_standard_offset_minutes': OFFSET_MINUTES,
        'first_interval_start_utc': values[0][0], 'last_interval_start_utc': values[-1][0],
        'maximum_csv_sql_difference_W': max_difference, 'csv_sql_limit_W': CSV_SQL_LIMIT_W,
        'csv_sql_passed': max_difference <= CSV_SQL_LIMIT_W, 'alignment': report,
        'aligned_hourly_sha256': sha(review / 'aligned_hourly.csv'),
    }


def build_boundary_model(package, resistance, density=None, days=3, steps_per_hour=12,
                         algorithm="ConductionTransferFunction", space_constant=None, inside_face_tolerance=None, profile=PROFILE):
    original, objects, _, _ = generate(package, {**DEFAULTS, 'layer_R_m2K_W': resistance})
    targets = [o for o in objects if o['type'] == 'SurfaceProperty:OtherSideCoefficients']
    require(len(targets) == 1 and targets[0]['fields']['Constant Temperature'] == 0.0,
            'Unexpected exterior boundary definition.')
    targets[0]['fields']['Constant Temperature Schedule Name'] = SCHEDULE_NAME
    if density is not None:
        add_material_mass(objects, resistance, density)
    if days != 3 or steps_per_hour != 12:
        run_period, = [o for o in objects if o['type'] == 'RunPeriod']
        step, = [o for o in objects if o['type'] == 'Timestep']
        run_period['fields']['End Day of Month'] = days
        step['fields']['Number of Timesteps per Hour'] = steps_per_hour
    require(algorithm in ('ConductionTransferFunction', 'ConductionFiniteDifference'),
            'Unsupported conduction method.')
    method, = [o for o in objects if o['type'] == 'HeatBalanceAlgorithm']
    method['fields']['Algorithm'] = algorithm
    controlled = serialize(objects, read(package / 'data/idd_fields_24_1.json'))
    controlled += schedule_object(profile) + REPORTING_OBJECTS
    if inside_face_tolerance is not None:
        require(space_constant is not None and inside_face_tolerance > 0,
                'A positive convergence tolerance requires an explicit CondFD spatial constant.')
    if space_constant is not None:
        require(algorithm == 'ConductionFiniteDifference' and space_constant > 0,
                'A positive spatial constant requires the CondFD algorithm.')
        settings = f'\nHeatBalanceSettings:ConductionFiniteDifference,\n  FullyImplicitFirstOrder,\n  {space_constant}'
        if inside_face_tolerance is not None:
            settings += f',\n  1.0,\n  {inside_face_tolerance}'
        controlled += settings + ';\n'
    return original, controlled


def run_case(package, run, review, config, resistance, density, days, steps_per_hour, algorithm,
             space_constant=None, inside_face_tolerance=None, profile=PROFILE):
    weather = package / 'data/Ottawa_CWEC_2016.epw'
    identity = read(package / 'data/engine_identity.json')
    engine, idd = verify_engine_paths(config, identity)
    require(sha(weather) == identity['weather_sha256'], 'Installed weather identity changed.')
    run.mkdir(exist_ok=False)
    inp, out = run / 'input', run / 'output'
    inp.mkdir()
    out.mkdir()
    model = inp / 'model.idf'
    original, controlled = build_boundary_model(
        package, resistance, density, days, steps_per_hour, algorithm, space_constant, inside_face_tolerance, profile)
    model.write_bytes(controlled.encode())
    shutil.copyfile(model, review / model.name)
    command = [str(engine), '-i', str(idd), '-w', str(weather), '-d', str(out), str(model)]
    dump(review / 'run_manifest.json', {
        **identity, 'command': command, 'idf_sha256': sha(model),
        'baseline_idf_sha256': hashlib.sha256(original.encode()).hexdigest(),
        'raw_sql_local': str(out / 'eplusout.sql'), 'reporting_objects_added': 2,
        'requested_space_discretization_constant': space_constant,
        'requested_inside_face_temperature_tolerance_K': inside_face_tolerance,
        'conduction_algorithm': algorithm, 'days': days, 'timesteps_per_hour': steps_per_hour, 'layer_R_m2K_W': resistance, 'boundary_profile': profile, 'material_density_kg_m3': density, 'heating_setpoint_C': 20,
    })
    try:
        run_monitored(command, inp, out, review, config, platform_resources())
        counts = error_counts((out / 'eplusout.err').read_text(errors='replace'))
        require(counts['severe_message_markers'] == counts['fatal_message_markers'] == 0,
                'Severe or fatal EnergyPlus diagnostics.')
        require('Completed Successfully' in (out / 'eplusout.end').read_text(errors='replace'),
                'Normal engine completion message missing.')
        sql, audit = extract_sql(out / 'eplusout.sql', config, hours=days * 24)
        require(audit['completion_rows_preserved'][0][0] == steps_per_hour, 'Unexpected SQL timestep.')
        dump(review / 'sql_audit.json', audit)
        contract = read(package / 'data/analytical_contract.json')
        contract.update(layer_resistance_m2K_W=resistance)
        physical = run_checks(sql, contract)
        result = check_native_csv(out / 'eplusout.csv', sql, review, hours=days * 24)
        result.update(transient_run_checks=physical, engine_message_counts=counts)
        return result
    finally:
        for name in ('eplusout.csv','eplusout.err','eplusout.end','eplusout.eio',
                     'eplusout.rdd','engine_stdout.log','engine_stderr.log'):
            if (out / name).is_file():
                shutil.copyfile(out / name, review / name)


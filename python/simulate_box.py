"""EnergyPlus execution and analytical checks carried forward from P08D."""
import json
import shutil

from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from verification import assess, extract_sql, write_csv
from runtime_resources import platform_resources

LOGS = (
    'eplusout.err', 'eplusout.end', 'eplusout.eio', 'eplusout.rdd',
    'sqlite.err', 'engine_stdout.log', 'engine_stderr.log',
)


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def contract_for(entry, base):
    values = entry['inputs']
    contract = {
        **base,
        'dimensions_m': [values[key] for key in ('length_m', 'width_m', 'height_m')],
        'internal_convective_gain_W': values['internal_gain_W'],
        'heating_setpoint_C': values['heating_setpoint_C'],
    }
    if 'wall_R_m2K_W' in values:
        contract['surface_resistances_m2K_W'] = {
            'South': values['wall_R_m2K_W'],
            'East': values['wall_R_m2K_W'],
            'North': values['wall_R_m2K_W'],
            'West': values['wall_R_m2K_W'],
            'Roof': values['roof_R_m2K_W'],
            'Floor': values['floor_R_m2K_W'],
        }
        contract['layer_resistance_m2K_W'] = None
    else:
        contract['layer_resistance_m2K_W'] = values['layer_R_m2K_W']
    if 'window_wwr' in values:
        contract['windows'] = {
            'wwr': values['window_wwr'],
            'U_W_m2K': values['window_U_W_m2K'],
            'SHGC': values['window_SHGC'],
            'names': ['South Window', 'East Window', 'North Window', 'West Window'],
        }
    return contract


def run_case(entry, contract, engine, idd, weather, identity, source_model, run, review, cfg):
    name = entry['case']
    work = run / name
    inp, out = work / 'input', work / 'output'
    inp.mkdir(parents=True)
    out.mkdir()
    diag = review / name
    diag.mkdir()
    model = inp / 'model.idf'
    local_weather = inp / weather.name
    shutil.copyfile(source_model, model)
    shutil.copyfile(model, diag / model.name)
    shutil.copyfile(weather, local_weather)
    require(sha(model) == entry['idf_sha256'], 'Staged model differs from the reviewed draft')
    require(sha(local_weather) == identity['weather_sha256'], 'Weather copy differs')
    command = [str(engine), '-i', str(idd), '-w', str(local_weather), '-d', str(out), str(model)]
    dump(diag / 'run_manifest.json', {
        **entry, 'command': command, 'timesteps_per_hour': 12,
        'engine_sha256': identity['engine_sha256'], 'idd_sha256': identity['idd_sha256'],
        'weather_sha256': identity['weather_sha256'], 'raw_sql_local': str(out / 'eplusout.sql'),
    })
    try:
        run_monitored(command, inp, out, diag, cfg, platform_resources())
        return collect_case(name, contract, out, diag, cfg)
    finally:
        for filename in LOGS:
            if (out / filename).is_file():
                shutil.copyfile(out / filename, diag / filename)


def collect_case(name, contract, out, diag, cfg):
    errors = (out / 'eplusout.err').read_text(encoding='utf-8', errors='replace')
    counts = error_counts(errors)
    require(not (counts['severe_message_markers'] or counts['fatal_message_markers']),
            'Severe or fatal EnergyPlus diagnostics')
    require('Completed Successfully' in (out / 'eplusout.end').read_text(
        encoding='utf-8', errors='replace'), 'Normal EnergyPlus end marker missing')
    window_names = contract.get('windows', {}).get('names', ())
    rows, audit = extract_sql(out / 'eplusout.sql', cfg, extra_surfaces=window_names)
    require(audit['completion_rows_preserved'][0][0] == 12, 'Unexpected timestep in SQL')
    write_csv(diag / 'hourly_results.csv', rows)
    dump(diag / 'sql_audit.json', audit)
    result = assess(rows, contract)
    psy_warning = any(marker in errors for marker in ('PsyPsatFnTemp', 'PsyTwbFnTdbWPb'))
    result['checks']['no_known_psychrometric_warning_pattern'] = not psy_warning
    result['passed'] = all(result['checks'].values())
    result.update(case=name, engine_message_counts=counts)
    dump(diag / 'analytical_comparison.json', result)
    return result

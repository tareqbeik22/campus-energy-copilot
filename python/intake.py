"""Strict parametric constant-boundary box drafts; no simulation or AI inference.

Supports:
- Original 6-field uniform envelope mode (byte-identical to P10A)
- Separate wall/roof/floor envelope resistances (Stage 2)
- Optional SimpleGlazingSystem windows on all four walls (Stage 3)
"""
import csv
import hashlib
import html
import io
import json
import math
from pathlib import Path

R_LIMIT = (0.2, 10)
LIMITS = {
    'length_m': (2, 100),
    'width_m': (2, 100),
    'height_m': (2, 6),
    'layer_R_m2K_W': R_LIMIT,
    'internal_gain_W': (0, 50000),
    'heating_setpoint_C': (15, 24),
}
SPLIT_LIMITS = {
    'length_m': (2, 100),
    'width_m': (2, 100),
    'height_m': (2, 6),
    'wall_R_m2K_W': R_LIMIT,
    'roof_R_m2K_W': R_LIMIT,
    'floor_R_m2K_W': R_LIMIT,
    'internal_gain_W': (0, 50000),
    'heating_setpoint_C': (15, 24),
}
WINDOW_LIMITS = {
    'window_wwr': (0.05, 0.6),
    'window_U_W_m2K': (0.5, 6.0),
    'window_SHGC': (0.1, 0.9),
}
WINDOW_NAMES = ('South Window', 'East Window', 'North Window', 'West Window')
DEFAULTS = dict(zip(LIMITS, [12.2, 6.1, 2.7, 2, 200, 20]))
ASSUMPTIONS = [
    'Single rectangular zone; six opaque surfaces; no windows, infiltration, ventilation, solar, wind or thermal mass.',
    'Uniform layer resistance for all six faces, including the floor. The floor is not ground coupled.',
    'All six outside boundaries are fixed at 0 C with combined outside film coefficient 10 W/m2-K; fixed inside convection 3 W/m2-K.',
    'Constant purely convective internal gain; constant heating setpoint; cooling setpoint 25 C; unlimited ideal loads, not electricity.',
    'Three-day January run, 12 timesteps per hour; evaluate the final 48 hours.',
    'The bundled Ottawa EPW supplies the run-period weather input. Fixed boundary conditions govern the envelope.',
    'The draft records an analytical prediction. See the separate simulation verification result after running EnergyPlus.',
    'TIME-001, PSY-001, SQL-001 and VALID-001 remain open for the original Ottawa case. No calibration, savings or launch claim is authorized.',
]
WINDOW_ASSUMPTION_1 = (
    'Single rectangular zone with centered SimpleGlazingSystem windows on all four walls; '
    'walls, windows, and roof use bundled Ottawa EPW Outdoors boundary (SunExposed, WindExposed); floor stays at 0 C fixed boundary.'
)
SPLIT_ASSUMPTION_2 = (
    'Separate opaque layer resistances for walls, roof, and floor (not ground coupled); '
    'interior longwave radiation exchange is active between surfaces.'
)


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')


def is_split_envelope(values):
    return 'wall_R_m2K_W' in values


def has_windows(values):
    return 'window_wwr' in values


def validate(payload):
    if not isinstance(payload, dict):
        raise ValueError('Provide the supported building input fields.')
    keys = set(payload)
    win_keys = set(WINDOW_LIMITS)
    with_windows = bool(keys & win_keys)
    if with_windows and not win_keys <= keys:
        raise ValueError('Provide all three window fields: window_wwr, window_U_W_m2K, and window_SHGC.')
    base_keys = keys - win_keys if with_windows else keys
    if base_keys == set(LIMITS):
        active_limits = {**LIMITS, **(WINDOW_LIMITS if with_windows else {})}
        split = False
    elif base_keys == set(SPLIT_LIMITS):
        active_limits = {**SPLIT_LIMITS, **(WINDOW_LIMITS if with_windows else {})}
        split = True
    else:
        raise ValueError(
            'Provide either the 6 uniform fields (with layer_R_m2K_W) or '
            'the 8 separate-surface fields (with wall_R_m2K_W, roof_R_m2K_W, floor_R_m2K_W), '
            'optionally plus the 3 window fields.'
        )
    values = {}
    for key, (low, high) in active_limits.items():
        v = payload[key]
        if type(v) not in (int, float) or not math.isfinite(v) or not low <= v <= high:
            raise ValueError(key + ' must be a finite number in [' + str(low) + ', ' + str(high) + '].')
        values[key] = float(v)
    l, w, h = [values[k] for k in ('length_m', 'width_m', 'height_m')]
    wall_gross = 2 * (l + w) * h
    roof_area = l * w
    floor_area = l * w
    area = wall_gross + roof_area + floor_area
    film = 1 / 3 + 1 / 10
    if not split and not with_windows:
        r = values['layer_R_m2K_W'] + film
        heating = area * values['heating_setpoint_C'] / r - values['internal_gain_W']
        if heating <= 0:
            raise ValueError('Inputs must require positive heating at the fixed 0 C boundary; reduce gain or layer resistance.')
        prediction = {
            'envelope_area_m2': area,
            'floor_area_m2': floor_area,
            'volume_m3': l * w * h,
            'total_R_m2K_W': r,
            'analytical_heating_W': heating,
            'is_simulated_result': False,
            'formula': 'Q = 2*(L*W+L*H+W*H)*T_heating/(R_layer + 1/3 + 1/10) - Q_internal',
        }
        return values, prediction

    r_wall = (values['wall_R_m2K_W'] if split else values['layer_R_m2K_W']) + film
    r_roof = (values['roof_R_m2K_W'] if split else values['layer_R_m2K_W']) + film
    r_floor = (values['floor_R_m2K_W'] if split else values['layer_R_m2K_W']) + film
    window_area = values['window_wwr'] * wall_gross if with_windows else 0.0
    wall_net = wall_gross - window_area
    ua = wall_net / r_wall + roof_area / r_roof + floor_area / r_floor
    if with_windows:
        ua += window_area * values['window_U_W_m2K']
    heating = ua * values['heating_setpoint_C'] - values['internal_gain_W']
    if heating <= 0:
        raise ValueError('Inputs must require positive heating at the fixed 0 C boundary; reduce gain or envelope resistances.')
    mode = 'separate_surfaces' if split else 'uniform_with_windows'
    prediction = {
        'envelope_mode': mode,
        'has_windows': with_windows,
        'envelope_area_m2': area,
        'wall_net_area_m2': wall_net,
        'window_area_m2': window_area,
        'roof_area_m2': roof_area,
        'floor_area_m2': floor_area,
        'volume_m3': l * w * h,
        'total_UA_W_K': ua,
        'equivalent_total_R_m2K_W': area / ua,
        'analytical_heating_W': heating,
        'is_simulated_result': False,
        'formula': (
            'Q = (A_wall_net/(R_wall+R_film) + A_roof/(R_roof+R_film) + A_floor/(R_floor+R_film) '
            '+ A_win*U_win)*T_heating - Q_internal'
            if with_windows else
            'Q = (A_wall/(R_wall+R_film) + A_roof/(R_roof+R_film) + A_floor/(R_floor+R_film))*T_heating - Q_internal'
        ),
    }
    return values, prediction


def serialize(objects, fields):
    parts = ['! CEC P08E PARAMETRIC DRAFT. Not simulated, calibrated or a validated building model.']
    for o in objects:
        names = fields[o['type']]
        v = o['fields']
        if set(v) - set(names):
            raise ValueError('Unknown IDD field')
        last = max(names.index(key) for key in v)
        lines = [o['type'] + ',']
        for i, key in enumerate(names[:last + 1]):
            value = str(v.get(key, ''))
            if any(c in value for c in '!;,\r\n'):
                raise ValueError('Unsafe field value')
            lines.append('  ' + value + (';' if i == last else ',') + '  !- ' + key)
        parts.append('\n'.join(lines))
    return '\n\n'.join(parts) + '\n'


def _window_vertices(l, w, h, wwr):
    scale = math.sqrt(wwr)
    m = (1.0 - scale) / 2.0
    a, b = m, 1.0 - m
    return {
        'South': ('South Window', [[a * l, 0, a * h], [b * l, 0, a * h], [b * l, 0, b * h], [a * l, 0, b * h]]),
        'East': ('East Window', [[l, a * w, a * h], [l, b * w, a * h], [l, b * w, b * h], [l, a * w, b * h]]),
        'North': ('North Window', [[b * l, w, a * h], [a * l, w, a * h], [a * l, w, b * h], [b * l, w, b * h]]),
        'West': ('West Window', [[0, b * w, a * h], [0, a * w, a * h], [0, a * w, b * h], [0, b * w, b * h]]),
    }


def generate(package, payload):
    values, prediction = validate(payload)
    split = is_split_envelope(values)
    windows_on = has_windows(values)
    objects = json.loads((package / 'data/template_objects.json').read_text())
    l, w, h = [values[k] for k in ('length_m', 'width_m', 'height_m')]
    vertices = {
        'South': [[0, 0, 0], [l, 0, 0], [l, 0, h], [0, 0, h]],
        'East': [[l, 0, 0], [l, w, 0], [l, w, h], [l, 0, h]],
        'North': [[l, w, 0], [0, w, 0], [0, w, h], [l, w, h]],
        'West': [[0, w, 0], [0, 0, 0], [0, 0, h], [0, w, h]],
        'Roof': [[0, 0, h], [l, 0, h], [l, w, h], [0, w, h]],
        'Floor': [[0, w, 0], [l, w, 0], [l, 0, 0], [0, 0, 0]],
    }
    surface_constructions = {
        'South': 'Wall Assembly',
        'East': 'Wall Assembly',
        'North': 'Wall Assembly',
        'West': 'Wall Assembly',
        'Roof': 'Roof Assembly',
        'Floor': 'Floor Assembly',
    }
    updated = []
    for o in objects:
        kind = o['type']
        v = o['fields']
        if kind == 'Building':
            v['Name'] = 'CEC P08E Parametric Draft'
        if kind == 'Zone':
            v.update({'Ceiling Height': h, 'Volume': l * w * h, 'Floor Area': l * w})
        if kind == 'BuildingSurface:Detailed':
            for i, point in enumerate(vertices[v['Name']], 1):
                for j, axis in enumerate('XYZ'):
                    v['Vertex ' + str(i) + ' ' + axis + '-coordinate'] = point[j]
            if split:
                v['Construction Name'] = surface_constructions[v['Name']]
            # EnergyPlus forbids OtherSideCoefficients on walls hosting windows; use Outdoors with bundled EPW.
            if windows_on and v['Name'] != 'Floor':
                v['Outside Boundary Condition'] = 'Outdoors'
                v.pop('Outside Boundary Condition Object', None)
                v['Sun Exposure'] = 'SunExposed'
                v['Wind Exposure'] = 'WindExposed'
        if kind == 'Material:NoMass':
            if not split:
                v['Thermal Resistance'] = values['layer_R_m2K_W']
                updated.append(o)
            else:
                for label, key in (('Wall', 'wall_R_m2K_W'), ('Roof', 'roof_R_m2K_W'), ('Floor', 'floor_R_m2K_W')):
                    mat = dict(v)
                    mat['Name'] = f'{label} Resistance'
                    mat['Thermal Resistance'] = values[key]
                    updated.append({'type': 'Material:NoMass', 'fields': mat})
            if windows_on:
                updated.append({
                    'type': 'WindowMaterial:SimpleGlazingSystem',
                    'fields': {
                        'Name': 'Simple Window Glazing',
                        'U-Factor': values['window_U_W_m2K'],
                        'Solar Heat Gain Coefficient': values['window_SHGC'],
                    },
                })
            continue
        if kind == 'Construction':
            if not split:
                updated.append(o)
            else:
                for label in ('Wall', 'Roof', 'Floor'):
                    updated.append({
                        'type': 'Construction',
                        'fields': {'Name': f'{label} Assembly', 'Outside Layer': f'{label} Resistance'},
                    })
            if windows_on:
                updated.append({
                    'type': 'Construction',
                    'fields': {'Name': 'Simple Window Assembly', 'Outside Layer': 'Simple Window Glazing'},
                })
            continue
        if kind == 'OtherEquipment':
            v['Design Level'] = values['internal_gain_W']
        if kind == 'Schedule:Constant' and v['Name'] == 'Heating Setpoint':
            v['Hourly Value'] = values['heating_setpoint_C']
        updated.append(o)

    if windows_on:
        for host_wall, (win_name, pts) in _window_vertices(l, w, h, values['window_wwr']).items():
            fen = {
                'Name': win_name,
                'Surface Type': 'Window',
                'Construction Name': 'Simple Window Assembly',
                'Building Surface Name': host_wall,
                'View Factor to Ground': 0.5,
                'Multiplier': 1,
                'Number of Vertices': 4,
            }
            for i, point in enumerate(pts, 1):
                for j, axis in enumerate('XYZ'):
                    fen[f'Vertex {i} {axis}-coordinate'] = round(point[j], 6)
            updated.append({'type': 'FenestrationSurface:Detailed', 'fields': fen})
            for var_name in (
                'Surface Inside Face Temperature',
                'Surface Outside Face Temperature',
                'Surface Inside Face Convection Heat Transfer Coefficient',
                'Surface Inside Face Convection Heat Gain Rate',
            ):
                updated.append({
                    'type': 'Output:Variable',
                    'fields': {'Key Value': win_name, 'Variable Name': var_name, 'Reporting Frequency': 'Hourly'},
                })

    fields = json.loads((package / 'data/idd_fields_24_1.json').read_text())
    return serialize(updated, fields), updated, values, prediction


def write_draft(package, directory, payload):
    model, objects, values, prediction = generate(package, payload)
    assumptions = list(ASSUMPTIONS)
    if has_windows(values):
        assumptions[0] = WINDOW_ASSUMPTION_1
    if is_split_envelope(values):
        assumptions[1] = SPLIT_ASSUMPTION_2
    directory.mkdir(parents=True, exist_ok=False)
    (directory / 'model.idf').write_text(model, encoding='utf-8', newline='\n')
    dump(directory / 'input.json', values)
    dump(directory / 'objects.json', objects)
    dump(directory / 'analytical_prediction.json', prediction)
    dump(directory / 'assumptions.json', assumptions)
    rows = [{'field': k, 'value': v, 'origin': 'user_submitted'} for k, v in values.items()]
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=['field', 'value', 'origin'])
    writer.writeheader()
    writer.writerows(rows)
    (directory / 'inputs.csv').write_text(stream.getvalue(), encoding='utf-8', newline='')
    manifest = {
        'status': 'draft_generated_not_simulated',
        'files': {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(directory.iterdir())},
        'energyplus_runs': 0,
        'model_processes_started': 0,
        'SQL_opened': 0,
        'calibrated': False,
        'savings_claim_allowed': False,
        'public_platform_launch_ready': False,
    }
    page = (
        '<html lang="en"><meta charset="utf-8"><title>CEC draft review</title>'
        '<h1>Draft model: not simulated</h1><h2>Submitted inputs</h2><pre>'
        + html.escape(json.dumps(values, indent=2))
        + '</pre><h2>Analytical prediction, not simulation</h2><pre>'
        + html.escape(json.dumps(prediction, indent=2))
        + '</pre><h2>Explicit assumptions</h2><ul>'
        + ''.join('<li>' + html.escape(a) + '</li>' for a in assumptions)
        + '</ul><p>Review model.idf and manifest.json. No executable launch is included.</p></html>'
    )
    (directory / 'report.html').write_text(page, encoding='utf-8')
    manifest['files']['report.html'] = hashlib.sha256((directory / 'report.html').read_bytes()).hexdigest()
    dump(directory / 'manifest.json', manifest)
    return {
        'status': manifest['status'],
        'inputs': values,
        'prediction': prediction,
        'assumptions': assumptions,
        'model_sha256': manifest['files']['model.idf'],
        'files': sorted(f.name for f in directory.iterdir()),
    }

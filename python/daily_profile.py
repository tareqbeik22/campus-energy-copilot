"""Controlled local-standard boundary schedule and plateau verification."""

from verification import AIR, COOL, GAIN, HEAT, HR, SURFACES, analytical

PROFILE = ((6, -5), (12, -1), (18, 5), (24, 2))
SCHEDULE_NAME = 'CEC Daily Exterior Boundary'


def schedule_object(profile=PROFILE):
    tokens = ['Schedule:Compact', SCHEDULE_NAME, 'Temperature', 'Through: 12/31',
              'For: AllDays', 'Interpolate: No']
    for limit, temperature in profile:
        tokens.extend((f'Until: {limit:02}:00', str(temperature)))
    return '\n' + ',\n  '.join(tokens) + ';\n'


def temperature_at(hour_index):
    local_start_hour = (hour_index - 1) % 24
    return next(temperature for end, temperature in PROFILE if local_start_hour < end)


def is_transition(hour_index):
    return (hour_index - 1) % 6 == 0


def plateau_checks(rows, contract):
    evaluation = rows[24:]
    plateau = [r for r in evaluation if not is_transition(r['hour_index'])]
    heat_error_percent = []
    outside_face_errors = []
    for r in plateau:
        ref = analytical({**contract, 'outside_air_C': temperature_at(r['hour_index'])})
        heat_error_percent.append(100 * abs(r[HR] - ref['heating_W']) / ref['heating_W'])
        outside_face_errors.extend(abs(r[s + ' | Surface Outside Face Temperature'] -
                                       ref['outside_surface_C']) for s in SURFACES)
    limits = {
        'max_plateau_heat_relative_error_percent': 0.1,
        'max_plateau_outside_face_error_K': 0.05,
        'max_zone_error_K': 0.05,
        'max_cooling_J': 1.0,
        'max_gain_error_W': 1e-6,
        'max_heating_rate_energy_error_J': 1.0,
    }
    values = {
        'max_plateau_heat_relative_error_percent': max(heat_error_percent),
        'max_plateau_outside_face_error_K': max(outside_face_errors),
        'max_zone_error_K': max(abs(r[AIR] - contract['heating_setpoint_C']) for r in evaluation),
        'max_cooling_J': max(abs(r[COOL]) for r in evaluation),
        'max_gain_error_W': max(abs(r[GAIN] - contract['internal_convective_gain_W']) for r in evaluation),
        'max_heating_rate_energy_error_J': max(abs(r[HEAT] - 3600 * r[HR]) for r in evaluation),
    }
    checks = {key: value <= limits[key] for key, value in values.items()}
    return {'passed': len(plateau) == 40 and all(checks.values()), 'plateau_hours': len(plateau),
            'evaluation_hours': len(evaluation), 'limits': limits, 'values': values, 'checks': checks}

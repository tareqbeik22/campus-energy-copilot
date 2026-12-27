"""Keep layer resistance fixed while changing volumetric heat storage."""

import cmath
import math

from reference_inputs import require
from verification import AIR, COOL, GAIN, HEAT, HR

THICKNESS_M = 0.2
SPECIFIC_HEAT_J_KG_K = 1000
DENSITIES = {'light': 100, 'heavy': 800}


def add_material_mass(objects, resistance, density):
    materials = [o for o in objects if o['type'] == 'Material:NoMass']
    require(len(materials) == 1, 'Expected one shared resistance layer.')
    material = materials[0]
    fields = material['fields']
    require(fields.pop('Thermal Resistance') == resistance, 'Layer resistance changed.')
    material['type'] = 'Material'
    fields.update({
        'Thickness': THICKNESS_M, 'Conductivity': THICKNESS_M / resistance,
        'Density': density, 'Specific Heat': SPECIFIC_HEAT_J_KG_K,
    })


def run_checks(rows, contract):
    evaluation = rows[-48:]
    values = {
        'max_zone_error_K': max(abs(r[AIR] - contract['heating_setpoint_C']) for r in evaluation),
        'min_heating_W': min(r[HR] for r in evaluation),
        'max_cooling_J': max(abs(r[COOL]) for r in evaluation),
        'max_gain_error_W': max(abs(r[GAIN] - contract['internal_convective_gain_W']) for r in evaluation),
        'max_heating_rate_energy_error_J': max(abs(r[HEAT] - 3600 * r[HR]) for r in evaluation),
    }
    checks = {
        'zone_control': values['max_zone_error_K'] <= 0.05,
        'positive_heating': values['min_heating_W'] > 0,
        'no_cooling': values['max_cooling_J'] <= 1.0,
        'internal_gain': values['max_gain_error_W'] <= 1e-6,
        'rate_energy': values['max_heating_rate_energy_error_J'] <= 1.0,
    }
    return {'passed': len(evaluation) == 48 and all(checks.values()),
            'values': values, 'checks': checks, 'evaluation_hours': len(evaluation)}


def first_harmonic(power):
    require(len(power) == 24, 'Expected 24 hourly means.')
    mean = math.fsum(power) / 24
    return sum((value - mean) * cmath.exp(-2j * math.pi * i / 24)
               for i, value in enumerate(power)) / 12


def compare_loads(series, baseline):
    require(len(series) >= 48 and len(baseline) >= 48, 'Expected at least two daily cycles.')
    final = series[-24:]
    previous = series[-48:-24]
    reference = first_harmonic(baseline[-24:])
    response = first_harmonic(final)
    amplitude = abs(response)
    ref_amplitude = abs(reference)
    lag = (-24 * cmath.phase(response / reference) / (2 * math.pi)
           if min(amplitude, ref_amplitude) >= 1e-6 else None)
    return {
        'final_day_mean_W': math.fsum(final) / 24,
        'final_day_peak_to_peak_W': max(final) - min(final),
        'final_day_first_harmonic_amplitude_W': amplitude,
        'amplitude_ratio_to_massless': amplitude / ref_amplitude if ref_amplitude >= 1e-6 else None,
        'first_harmonic_lag_relative_to_massless_hours': lag,
        'max_same_hour_last_two_days_difference_W': max(abs(a - b) for a, b in zip(previous, final)),
    }

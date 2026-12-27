"""Independent periodic one-dimensional slab reference from P09N."""

import cmath
from datetime import datetime, timezone
import math

from reference_inputs import require

DAY_S = 86400
START = datetime(2001, 1, 1, 5, tzinfo=timezone.utc)


def thermal_admittance(n, thickness, conductivity, volumetric_capacity, hi, ho):
    """Inward interior heat flux per kelvin of exterior driving temperature."""
    if n == 0:
        return 1 / (thickness / conductivity + 1 / hi + 1 / ho)
    omega = 2 * math.pi * n / DAY_S
    gamma = cmath.sqrt(1j * omega * volumetric_capacity / conductivity)
    conductance = conductivity * gamma
    denominator = (cmath.cosh(gamma * thickness) * (1 / hi + 1 / ho)
                   + cmath.sinh(gamma * thickness) * (1 / conductance + conductance / (hi * ho)))
    return 1 / denominator


def periodic_heating(base, evidence, harmonics):
    length, width, height = base['dimensions_m']
    area = 2 * (length * width + length * height + width * height)
    thickness = evidence['thickness_m']
    k = thickness / evidence['resistance_m2K_W']
    capacity = evidence['density_kg_m3'] * evidence['specific_heat_J_kgK']
    hi, ho = base['inside_h_W_m2K'], base['outside_combined_h_W_m2K']
    ends = [end for end, _ in evidence['boundary_profile']]
    require(ends == sorted(set(ends)) and ends[0] > 0 and ends[-1] == 24, 'Unexpected daily schedule.')
    boundaries = list(zip([0, *ends[:-1]], ends,
                          [v for _, v in evidence['boundary_profile']], strict=True))
    exterior_mean = math.fsum((right - left) * t for left, right, t in boundaries) / 24
    mean = area * thermal_admittance(0, thickness, k, capacity, hi, ho) * (
        base['heating_setpoint_C'] - exterior_mean) - base['internal_convective_gain_W']
    terms = []
    for n in range(1, harmonics + 1):
        omega_hour = 2 * math.pi * n / 24
        exterior_coefficient = sum(
            t * (cmath.exp(-1j * omega_hour * left) - cmath.exp(-1j * omega_hour * right))
            / (1j * omega_hour * 24) for left, right, t in boundaries)
        flux = thermal_admittance(n, thickness, k, capacity, hi, ho)
        # Exact integration over each hour gives the sinc factor at its midpoint.
        average_factor = math.sin(omega_hour / 2) / (omega_hour / 2)
        terms.append((omega_hour, -2 * area * flux * exterior_coefficient * average_factor))
    return [mean + math.fsum((v * cmath.exp(1j * omega * (i + 0.5))).real for omega, v in terms)
            for i in range(24)]

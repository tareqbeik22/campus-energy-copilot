"""Annual thermal-mass EnergyPlus lab for Chapter 1 & 2 exercises (1-A, 2-A..2-E).

Implements Beausoleil-Morrison (2020) Base Case constructions (Tables 1.3-1.5),
south-facing window geometry, infiltration, full-year Ottawa CWEC 2016 simulation,
annual heating/cooling KPIs, March 6 zone & surface energy balances, and
two-zone subdivision with a 25 mm gypsum internal partition wall (Exercise 2-E).
"""

import csv
import datetime as dt
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time

from building_profiles import (
    VALID_SCHEDULE_PROFILES,
    evaluate_sbc_compliance,
    overhang_idf,
    schedule_compact_idf,
)
from intake import serialize
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from simulate_box import LOGS, read
from weather_epw import default_ottawa_weather
from runtime_resources import platform_resources, verify_engine_paths

ZONE = 'Ottawa Zone'
IDEAL = 'Ottawa Ideal Loads'
SOUTH_ZONE = 'South Zone'
NORTH_ZONE = 'North Hallway'
SOUTH_IDEAL = 'South Ideal Loads'
NORTH_IDEAL = 'North Ideal Loads'
OPAQUE_SURFACES = ('South', 'East', 'North', 'West', 'Roof', 'Floor')
ALL_SURFACES = OPAQUE_SURFACES + ('South Window',)
SINGLE_ZONE_ENVELOPE = {
    'walls': ('South', 'East', 'North', 'West'),
    'roof': ('Roof',),
    'floor': ('Floor',),
}
TWO_ZONE_ENVELOPE = {
    'walls': ('South', 'South Zone East', 'South Zone West', 'North', 'North Hallway East', 'North Hallway West'),
    'roof': ('South Zone Roof', 'North Hallway Roof'),
    'floor': ('South Zone Floor', 'North Hallway Floor'),
}
VALID_TIMESTEPS = (1, 2, 4, 6, 10, 12, 15, 20, 30, 60)

LAB_DEFAULTS = {
    'preset': 'base_case',
    'envelope_type': 'reference',
    'wall_R_m2K_W': 5.0,
    'roof_R_m2K_W': 9.0,
    'floor_R_m2K_W': 2.64,
    'thermal_mass': 'medium',
    'custom_constructions': None,
    'glazing_layers': None,
    'wall_solar_absorptance': 0.70,
    'roof_solar_absorptance': 0.80,
    'floor_solar_absorptance': 0.60,
    'internal_gain_radiant_fraction': 0.0,
    'schedule_profile': 'always_on',
    'heating_night_setback_C': None,
    'floor_wind_exposure': 'WindExposed',
    'north_axis_deg': 0.0,
    'overhang_depth_m': 0.0,
    'overhang_height_above_m': 0.0,
    'overhang_left_ext_m': 0.15,
    'overhang_right_ext_m': 0.15,
    'floors': 1,
    'zones': 1,
    'length_m': 12.2,
    'width_m': 6.1,
    'height_m': 2.7,
    'hallway_depth_m': 2.0,
    'partition_thickness_mm': 25.0,
    'window_width_m': 3.0,
    'east_window_width_m': 0.0,
    'west_window_width_m': 0.0,
    'north_window_width_m': 0.0,
    'window_height_m': 1.75,
    'window_sill_m': 0.6,
    'window_U_W_m2K': 0.776,
    'window_SHGC': 0.585,
    'infiltration_ach': 0.1,
    'internal_gain_W': 200.0,
    'lighting_W': 0.0,
    'heating_setpoint_C': 20.0,
    'cooling_setpoint_C': 25.0,
    'timesteps_per_hour': 6,
    'focus_month': 3,
    'focus_day': 6,
}

# Standard documented multi-layer assembly library for N-03 (outside -> inside).
ENVELOPE_PRESET_LIBRARY = {
    'wood_frame_light': {
        'label_ar': 'إطار خشبي خفيف معزول',
        'label_en': 'Insulated Lightweight Wood Frame',
        'wall': [
            {'name': 'Wood_Siding', 'thickness_m': 0.009, 'conductivity_w_mk': 0.14, 'density_kg_m3': 530.0, 'specific_heat_j_kgk': 900.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Fiberglass_Wall', 'thickness_m': 0.066, 'conductivity_w_mk': 0.04, 'density_kg_m3': 12.0, 'specific_heat_j_kgk': 840.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Plasterboard_12', 'thickness_m': 0.012, 'conductivity_w_mk': 0.16, 'density_kg_m3': 950.0, 'specific_heat_j_kgk': 840.0, 'roughness': 'Rough', 'solar_abs': 0.60},
        ],
        'roof': [
            {'name': 'Roof_Deck', 'thickness_m': 0.019, 'conductivity_w_mk': 0.14, 'density_kg_m3': 530.0, 'specific_heat_j_kgk': 900.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Fiberglass_Roof', 'thickness_m': 0.1118, 'conductivity_w_mk': 0.04, 'density_kg_m3': 12.0, 'specific_heat_j_kgk': 840.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Plasterboard_10', 'thickness_m': 0.010, 'conductivity_w_mk': 0.16, 'density_kg_m3': 950.0, 'specific_heat_j_kgk': 840.0, 'roughness': 'Rough', 'solar_abs': 0.60},
        ],
        'floor': [
            {'name': 'Floor_Ins_Light', 'r_value': 2.5, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Timber_Floor', 'thickness_m': 0.025, 'conductivity_w_mk': 0.14, 'density_kg_m3': 650.0, 'specific_heat_j_kgk': 1200.0, 'roughness': 'Rough', 'solar_abs': 0.60},
        ],
    },
    'concrete_block_heavy': {
        'label_ar': 'بلوك خرساني ثقيل مع عزل خارجي',
        'label_en': 'Heavyweight Concrete Block with Exterior Insulation',
        'wall': [
            {'name': 'Wood_Siding', 'thickness_m': 0.009, 'conductivity_w_mk': 0.14, 'density_kg_m3': 530.0, 'specific_heat_j_kgk': 900.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Foam_Ins', 'thickness_m': 0.0615, 'conductivity_w_mk': 0.04, 'density_kg_m3': 10.0, 'specific_heat_j_kgk': 1400.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Concrete_Block', 'thickness_m': 0.100, 'conductivity_w_mk': 0.51, 'density_kg_m3': 1400.0, 'specific_heat_j_kgk': 1000.0, 'roughness': 'Rough', 'solar_abs': 0.60},
        ],
        'roof': [
            {'name': 'Roof_Deck', 'thickness_m': 0.019, 'conductivity_w_mk': 0.14, 'density_kg_m3': 530.0, 'specific_heat_j_kgk': 900.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Fiberglass_Roof', 'thickness_m': 0.1118, 'conductivity_w_mk': 0.04, 'density_kg_m3': 12.0, 'specific_heat_j_kgk': 840.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Plasterboard_10', 'thickness_m': 0.010, 'conductivity_w_mk': 0.16, 'density_kg_m3': 950.0, 'specific_heat_j_kgk': 840.0, 'roughness': 'Rough', 'solar_abs': 0.60},
        ],
        'floor': [
            {'name': 'Floor_Ins_Heavy', 'r_value': 2.5, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Concrete_Slab', 'thickness_m': 0.080, 'conductivity_w_mk': 1.13, 'density_kg_m3': 1400.0, 'specific_heat_j_kgk': 1000.0, 'roughness': 'Rough', 'solar_abs': 0.60},
        ],
    },
    'sbc601_zone1_insulated': {
        'label_ar': 'كود البناء السعودي SBC 601 — المنطقة 1',
        'label_en': 'SBC 601 Zone 1 Insulated Masonry',
        'wall': [
            {'name': 'Stucco_Ext', 'thickness_m': 0.020, 'conductivity_w_mk': 0.72, 'density_kg_m3': 1850.0, 'specific_heat_j_kgk': 840.0, 'roughness': 'Rough', 'solar_abs': 0.45},
            {'name': 'XPS_Wall', 'thickness_m': 0.080, 'conductivity_w_mk': 0.029, 'density_kg_m3': 35.0, 'specific_heat_j_kgk': 1500.0, 'roughness': 'MediumRough', 'solar_abs': 0.60},
            {'name': 'CMU_200mm', 'thickness_m': 0.200, 'conductivity_w_mk': 0.85, 'density_kg_m3': 1600.0, 'specific_heat_j_kgk': 880.0, 'roughness': 'Rough', 'solar_abs': 0.60},
            {'name': 'Plaster_Int', 'thickness_m': 0.015, 'conductivity_w_mk': 0.40, 'density_kg_m3': 1100.0, 'specific_heat_j_kgk': 1000.0, 'roughness': 'MediumSmooth', 'solar_abs': 0.60},
        ],
        'roof': [
            {'name': 'Reflective_Roof', 'thickness_m': 0.020, 'conductivity_w_mk': 0.80, 'density_kg_m3': 2000.0, 'specific_heat_j_kgk': 900.0, 'roughness': 'MediumRough', 'solar_abs': 0.30},
            {'name': 'XPS_Roof', 'thickness_m': 0.140, 'conductivity_w_mk': 0.029, 'density_kg_m3': 35.0, 'specific_heat_j_kgk': 1500.0, 'roughness': 'MediumRough', 'solar_abs': 0.60},
            {'name': 'RC_Slab_200', 'thickness_m': 0.200, 'conductivity_w_mk': 1.75, 'density_kg_m3': 2300.0, 'specific_heat_j_kgk': 880.0, 'roughness': 'MediumRough', 'solar_abs': 0.60},
        ],
        'floor': [
            {'name': 'XPS_Floor', 'thickness_m': 0.050, 'conductivity_w_mk': 0.029, 'density_kg_m3': 35.0, 'specific_heat_j_kgk': 1500.0, 'roughness': 'MediumRough', 'solar_abs': 0.60},
            {'name': 'Slab_On_Grade_150', 'thickness_m': 0.150, 'conductivity_w_mk': 1.75, 'density_kg_m3': 2300.0, 'specific_heat_j_kgk': 880.0, 'roughness': 'MediumRough', 'solar_abs': 0.60},
        ],
    },
}

LAB_LIMITS = {
    'length_m': (2.0, 100.0),
    'width_m': (2.0, 100.0),
    'height_m': (2.0, 6.0),
    'wall_R_m2K_W': (0.2, 30.0),
    'roof_R_m2K_W': (0.2, 30.0),
    'floor_R_m2K_W': (0.2, 30.0),
    'wall_solar_absorptance': (0.05, 0.98),
    'roof_solar_absorptance': (0.05, 0.98),
    'floor_solar_absorptance': (0.05, 0.98),
    'internal_gain_radiant_fraction': (0.0, 0.9),
    'north_axis_deg': (0.0, 360.0),
    'overhang_depth_m': (0.0, 3.0),
    'overhang_height_above_m': (0.0, 5.0),
    'overhang_left_ext_m': (0.0, 5.0),
    'overhang_right_ext_m': (0.0, 5.0),
    'hallway_depth_m': (0.5, 50.0),
    'partition_thickness_mm': (5.0, 200.0),
    'window_width_m': (0.0, 80.0),
    'east_window_width_m': (0.0, 80.0),
    'west_window_width_m': (0.0, 80.0),
    'north_window_width_m': (0.0, 80.0),
    'window_height_m': (0.5, 5.0),
    'window_sill_m': (0.1, 2.0),
    'window_U_W_m2K': (0.5, 6.0),
    'window_SHGC': (0.1, 0.9),
    'infiltration_ach': (0.0, 3.0),
    'internal_gain_W': (0.0, 50000.0),
    'lighting_W': (0.0, 50000.0),
    'heating_setpoint_C': (10.0, 24.0),
    'cooling_setpoint_C': (20.0, 30.0),
}


def _validate_layer_list(layers, label):
    require(isinstance(layers, list) and len(layers) >= 1, f'{label} must be a non-empty list of layers.')
    out = []
    for idx, lay in enumerate(layers, 1):
        require(isinstance(lay, dict), f'{label}[{idx}] must be an object.')
        name = str(lay.get('name') or f'{label}_L{idx}').replace(',', '_').replace(';', '_').strip()
        rough = str(lay.get('roughness') or 'MediumRough').strip()
        t_abs = float(lay.get('thermal_abs', 0.9))
        s_abs = float(lay.get('solar_abs', 0.6))
        v_abs = float(lay.get('visible_abs', s_abs))
        if 'r_value' in lay and lay['r_value'] is not None and not lay.get('density_kg_m3'):
            rv = float(lay['r_value'])
            require(0.01 <= rv <= 50.0, f'{label}[{idx}].r_value must be in [0.01, 50].')
            out.append({
                'name': name, 'is_nomass': True, 'roughness': rough,
                'r_value': rv, 'thermal_abs': t_abs, 'solar_abs': s_abs, 'visible_abs': v_abs,
            })
        else:
            t_m = float(lay['thickness_m'])
            k = float(lay['conductivity_w_mk'])
            d = float(lay['density_kg_m3'])
            cp = float(lay['specific_heat_j_kgk'])
            require(0.0005 <= t_m <= 2.0, f'{label}[{idx}].thickness_m out of range.')
            require(0.01 <= k <= 50.0, f'{label}[{idx}].conductivity_w_mk out of range.')
            require(1.0 <= d <= 10000.0, f'{label}[{idx}].density_kg_m3 out of range.')
            require(100.0 <= cp <= 5000.0, f'{label}[{idx}].specific_heat_j_kgk out of range.')
            out.append({
                'name': name, 'is_nomass': False, 'roughness': rough,
                'thickness_m': t_m, 'conductivity_w_mk': k, 'density_kg_m3': d,
                'specific_heat_j_kgk': cp, 'thermal_abs': t_abs, 'solar_abs': s_abs, 'visible_abs': v_abs,
            })
    return out


def _validate_glazing_layers(layers):
    require(isinstance(layers, list) and len(layers) >= 1, 'glazing_layers must be a non-empty list.')
    out = []
    has_glaze = False
    for idx, gl in enumerate(layers, 1):
        require(isinstance(gl, dict), f'glazing_layers[{idx}] must be an object.')
        kind = str(gl.get('kind') or '').strip().lower()
        if kind == 'glaze':
            has_glaze = True
            out.append({
                'kind': 'glaze',
                'thickness_m': float(gl['thickness_m']),
                'conductivity_w_mk': float(gl.get('conductivity_w_mk', 1.0)),
                'solar_trans': float(gl['solar_trans']),
                'solar_refl_f': float(gl.get('solar_refl_f', 0.075)),
                'solar_refl_b': float(gl.get('solar_refl_b', 0.075)),
                'vis_trans': float(gl['vis_trans']),
                'vis_refl_f': float(gl.get('vis_refl_f', 0.08)),
                'vis_refl_b': float(gl.get('vis_refl_b', 0.08)),
                'ir_trans': float(gl.get('ir_trans', 0.0)),
                'ir_emis_f': float(gl.get('ir_emis_f', 0.84)),
                'ir_emis_b': float(gl.get('ir_emis_b', 0.84)),
            })
        elif kind == 'gap':
            gas = str(gl.get('gas_type') or 'Air').strip().title()
            require(gas in ('Air', 'Argon', 'Krypton', 'Xenon'), f'Invalid gas_type: {gas}')
            out.append({
                'kind': 'gap',
                'gas_type': gas,
                'thickness_m': float(gl['thickness_m']),
            })
        else:
            raise ValueError(f'glazing_layers[{idx}].kind must be glaze or gap.')
    require(has_glaze, 'glazing_layers must contain at least one glaze layer.')
    return out


def _render_detailed_glazing_idf(glazing_layers):
    blocks = []
    names = []
    for idx, gl in enumerate(glazing_layers, 1):
        nm = f'Detailed_Glaze_L{idx}'
        if gl['kind'] == 'glaze':
            blocks.append(
                f"WindowMaterial:Glazing, {nm}, SpectralAverage, , "
                f"{gl['thickness_m']:.6f}, {gl['solar_trans']:.5f}, "
                f"{gl['solar_refl_f']:.5f}, {gl['solar_refl_b']:.5f}, "
                f"{gl['vis_trans']:.5f}, {gl['vis_refl_f']:.5f}, "
                f"{gl['vis_refl_b']:.5f}, {gl['ir_trans']:.5f}, "
                f"{gl['ir_emis_f']:.5f}, {gl['ir_emis_b']:.5f}, "
                f"{gl['conductivity_w_mk']:.5f};"
            )
        else:
            blocks.append(f"WindowMaterial:Gas, {nm}, {gl['gas_type']}, {gl['thickness_m']:.6f};")
        names.append(nm)
    blocks.append(f"Construction, Window Assembly, {', '.join(names)};")
    return '\n'.join(blocks) + '\n'


def validate_lab_spec(payload):
    require(isinstance(payload, dict), 'Provide a Chapter 2 lab specification object.')
    allowed = set(LAB_DEFAULTS)
    extra = set(payload) - allowed
    require(not extra, f'Unsupported fields: {", ".join(sorted(extra))}.')
    merged = {**LAB_DEFAULTS, **payload}
    spec = {}
    preset = merged['preset']
    require(isinstance(preset, str) and preset in ('base_case', 'exercise_2d', 'exercise_2e', 'custom'),
            'Invalid preset.')
    spec['preset'] = preset
    env_type = merged['envelope_type']
    require(isinstance(env_type, str) and env_type in ('reference', 'custom'),
            'envelope_type must be reference or custom.')
    spec['envelope_type'] = env_type
    tmass = merged['thermal_mass']
    require(isinstance(tmass, str) and tmass in ('light', 'medium', 'heavy'),
            'thermal_mass must be light, medium, or heavy.')
    spec['thermal_mass'] = tmass
    sched = merged['schedule_profile']
    require(isinstance(sched, str) and sched in VALID_SCHEDULE_PROFILES,
            f'schedule_profile must be one of {list(VALID_SCHEDULE_PROFILES)}.')
    spec['schedule_profile'] = sched
    floors = merged['floors']
    require(type(floors) is int and 1 <= floors <= 10, 'floors must be an integer in [1, 10].')
    spec['floors'] = floors
    zones = merged['zones']
    require(type(zones) is int and zones in (1, 2), 'zones must be 1 or 2.')
    spec['zones'] = zones
    for key, (low, high) in LAB_LIMITS.items():
        v = merged[key]
        require(type(v) in (int, float) and math.isfinite(v) and low <= v <= high,
                f'{key} must be a finite number in [{low}, {high}].')
        spec[key] = float(v)
    tph = merged['timesteps_per_hour']
    require(type(tph) is int and tph in VALID_TIMESTEPS,
            f'timesteps_per_hour must be one of {list(VALID_TIMESTEPS)}.')
    spec['timesteps_per_hour'] = tph
    month, day = merged['focus_month'], merged['focus_day']
    require(type(month) is int and type(day) is int, 'focus_month and focus_day must be integers.')
    try:
        dt.date(2001, month, day)
    except ValueError as exc:
        raise ValueError(f'Invalid focus date in non-leap year 2001: {month:02d}-{day:02d}.') from exc
    spec['focus_month'] = month
    spec['focus_day'] = day
    cc = merged.get('custom_constructions')
    if cc is not None:
        require(isinstance(cc, dict), 'custom_constructions must be an object.')
        clean_cc = {}
        for role in ('wall', 'roof', 'floor'):
            if role in cc and cc[role] is not None:
                clean_cc[role] = _validate_layer_list(cc[role], f'custom_constructions.{role}')
        spec['custom_constructions'] = clean_cc or None
    else:
        spec['custom_constructions'] = None
    gl = merged.get('glazing_layers')
    spec['glazing_layers'] = _validate_glazing_layers(gl) if gl is not None else None
    sb = merged.get('heating_night_setback_C')
    if sb is not None:
        require(type(sb) in (int, float) and math.isfinite(sb) and 5.0 <= sb <= 24.0,
                'heating_night_setback_C must be in [5.0, 24.0].')
        spec['heating_night_setback_C'] = float(sb)
    else:
        spec['heating_night_setback_C'] = None
    fwe = str(merged.get('floor_wind_exposure') or 'WindExposed').strip()
    require(fwe in ('WindExposed', 'NoWind'), 'floor_wind_exposure must be WindExposed or NoWind.')
    spec['floor_wind_exposure'] = fwe
    if spec['zones'] == 2:
        require(spec['hallway_depth_m'] <= spec['width_m'] - 0.5,
                'North hallway depth must leave at least 0.5 m depth for the South zone.')
    if spec['window_width_m'] > 0:
        require(0.3 <= spec['window_width_m'] <= spec['length_m'] - 0.2,
                'Window width must be 0 or between 0.3 m and room length - 0.2 m.')
    side_span = (spec['width_m'] - spec['hallway_depth_m']) if spec['zones'] == 2 else spec['width_m']
    for side_key in ('east_window_width_m', 'west_window_width_m'):
        if spec[side_key] > 0:
            require(0.3 <= spec[side_key] <= side_span - 0.2,
                    f'{side_key} must be 0 or between 0.3 m and {side_span - 0.2:.2f} m.')
    if spec['north_window_width_m'] > 0:
        require(0.3 <= spec['north_window_width_m'] <= spec['length_m'] - 0.2,
                f'north_window_width_m must be 0 or between 0.3 m and {spec["length_m"] - 0.2:.2f} m.')
    require(spec['window_sill_m'] + spec['window_height_m'] <= spec['height_m'] - 0.1,
            'Window sill + height must fit at least 0.1 m below ceiling height.')
    require(spec['cooling_setpoint_C'] >= spec['heating_setpoint_C'],
            'Cooling setpoint must be greater than or equal to heating setpoint.')
    return spec


def _active_windows(spec):
    """Return list of active exterior window names in deterministic order."""
    wins = []
    if spec.get('window_width_m', 0.0) > 0:
        wins.append('South Window')
    if spec.get('east_window_width_m', 0.0) > 0:
        wins.append('East Window')
    if spec.get('west_window_width_m', 0.0) > 0:
        wins.append('West Window')
    if spec.get('north_window_width_m', 0.0) > 0:
        wins.append('North Window')
    return wins


def _material(name, thickness_m, k, density, cp, solar_abs=0.6):
    return {
        'type': 'Material',
        'fields': {
            'Name': name,
            'Roughness': 'MediumRough',
            'Thickness': thickness_m,
            'Conductivity': k,
            'Density': density,
            'Specific Heat': cp,
            'Thermal Absorptance': 0.9,
            'Solar Absorptance': solar_abs,
            'Visible Absorptance': solar_abs,
        },
    }


def _surface(name, surface_type, construction, zone, vertices, view_factor,
             outside='Outdoors', outside_obj=None, sun='SunExposed', wind='WindExposed'):
    fields = {
        'Name': name,
        'Surface Type': surface_type,
        'Construction Name': construction,
        'Zone Name': zone,
        'Outside Boundary Condition': outside,
        'Sun Exposure': sun,
        'Wind Exposure': wind,
        'View Factor to Ground': view_factor,
        'Number of Vertices': 4,
    }
    if outside_obj:
        fields['Outside Boundary Condition Object'] = outside_obj
    for i, pt in enumerate(vertices, 1):
        for j, axis in enumerate('XYZ'):
            fields[f'Vertex {i} {axis}-coordinate'] = round(pt[j], 6)
    return {'type': 'BuildingSurface:Detailed', 'fields': fields}


def _zone_hvac_objects(zone_name, ideal_name, prefix, infiltration_ach):
    return [
        {'type': 'ZoneInfiltration:DesignFlowRate', 'fields': {
            'Name': f'{prefix} Infiltration',
            'Zone or ZoneList or Space or SpaceList Name': zone_name,
            'Schedule Name': 'Always On',
            'Design Flow Rate Calculation Method': 'AirChanges/Hour',
            'Air Changes per Hour': infiltration_ach,
            'Constant Term Coefficient': 1.0,
            'Temperature Term Coefficient': 0.0,
            'Velocity Term Coefficient': 0.0,
            'Velocity Squared Term Coefficient': 0.0,
        }},
        {'type': 'ZoneControl:Thermostat', 'fields': {
            'Name': f'{prefix} Thermostat',
            'Zone or ZoneList Name': zone_name,
            'Control Type Schedule Name': 'Dual Control',
            'Control 1 Object Type': 'ThermostatSetpoint:DualSetpoint',
            'Control 1 Name': 'Dual Setpoint',
        }},
        {'type': 'ZoneHVAC:EquipmentConnections', 'fields': {
            'Zone Name': zone_name,
            'Zone Conditioning Equipment List Name': f'{prefix} Equipment',
            'Zone Air Inlet Node or NodeList Name': f'{prefix} Supply Node',
            'Zone Air Node Name': f'{prefix} Air Node',
            'Zone Return Air Node or NodeList Name': f'{prefix} Return Node',
        }},
        {'type': 'ZoneHVAC:EquipmentList', 'fields': {
            'Name': f'{prefix} Equipment',
            'Load Distribution Scheme': 'SequentialLoad',
            'Zone Equipment 1 Object Type': 'ZoneHVAC:IdealLoadsAirSystem',
            'Zone Equipment 1 Name': ideal_name,
            'Zone Equipment 1 Cooling Sequence': 1,
            'Zone Equipment 1 Heating or No-Load Sequence': 1,
        }},
        {'type': 'ZoneHVAC:IdealLoadsAirSystem', 'fields': {
            'Name': ideal_name,
            'Availability Schedule Name': 'Always On',
            'Zone Supply Air Node Name': f'{prefix} Supply Node',
            'Maximum Heating Supply Air Temperature': 50,
            'Minimum Cooling Supply Air Temperature': 13,
            'Heating Limit': 'NoLimit',
            'Cooling Limit': 'NoLimit',
            'Heating Availability Schedule Name': 'Always On',
            'Cooling Availability Schedule Name': 'Always On',
            'Dehumidification Control Type': 'None',
            'Humidification Control Type': 'None',
            'Demand Controlled Ventilation Type': 'None',
            'Outdoor Air Economizer Type': 'NoEconomizer',
            'Heat Recovery Type': 'None',
        }},
    ]


def generate_lab_idf(package, payload, weather_meta=None):
    spec = validate_lab_spec(payload)
    wmeta = weather_meta or default_ottawa_weather(package)
    l, w, h = spec['length_m'], spec['width_m'], spec['height_m']
    win_w, win_h, sill = spec['window_width_m'], spec['window_height_m'], spec['window_sill_m']
    x0 = (l - win_w) / 2.0
    x1 = x0 + win_w
    z0, z1 = sill, sill + win_h
    two_zones = spec['zones'] == 2

    objects = [
        {'type': 'Version', 'fields': {'Version Identifier': '24.1'}},
        {'type': 'SimulationControl', 'fields': {
            'Do Zone Sizing Calculation': 'No',
            'Do System Sizing Calculation': 'No',
            'Do Plant Sizing Calculation': 'No',
            'Run Simulation for Sizing Periods': 'No',
            'Run Simulation for Weather File Run Periods': 'Yes',
        }},
        {'type': 'Building', 'fields': {
            'Name': f'Campus Energy Copilot Annual Model ({spec["preset"]})',
            'North Axis': spec['north_axis_deg'],
            'Terrain': 'Country',
            'Loads Convergence Tolerance Value': 0.001,
            'Temperature Convergence Tolerance Value': 0.001,
            'Solar Distribution': 'FullInteriorAndExterior',
            'Maximum Number of Warmup Days': 50,
            'Minimum Number of Warmup Days': 6,
        }},
        {'type': 'Timestep', 'fields': {'Number of Timesteps per Hour': spec['timesteps_per_hour']}},
        {'type': 'SurfaceConvectionAlgorithm:Inside', 'fields': {'Algorithm': 'TARP'}},
        {'type': 'SurfaceConvectionAlgorithm:Outside', 'fields': {'Algorithm': 'DOE-2'}},
        {'type': 'HeatBalanceAlgorithm', 'fields': {'Algorithm': 'ConductionTransferFunction'}},
        {'type': 'Site:Location', 'fields': {
            'Name': f"{wmeta.get('city', 'Custom')} {wmeta.get('country', '')}".replace(',', ' ').strip() or 'Custom Site',
            'Latitude': wmeta['latitude'],
            'Longitude': wmeta['longitude'],
            'Time Zone': wmeta['time_zone'],
            'Elevation': wmeta['elevation_m'],
        }},
        {'type': 'RunPeriod', 'fields': {
            'Name': 'Annual Simulation',
            'Begin Month': 1, 'Begin Day of Month': 1, 'Begin Year': 2001,
            'End Month': 12, 'End Day of Month': 31, 'End Year': 2001,
            'Day of Week for Start Day': 'Monday',
            'Use Weather File Holidays and Special Days': 'No',
            'Use Weather File Daylight Saving Period': 'No',
            'Apply Weekend Holiday Rule': 'No',
            'Use Weather File Rain Indicators': 'Yes',
            'Use Weather File Snow Indicators': 'Yes',
            'Treat Weather as Actual': 'No',
        }},
        {'type': 'GlobalGeometryRules', 'fields': {
            'Starting Vertex Position': 'LowerLeftCorner',
            'Vertex Entry Direction': 'CounterClockWise',
            'Coordinate System': 'Relative',
        }},
    ]
    if spec['envelope_type'] == 'custom':
        # Student-defined envelope: explicit multi-layer custom_constructions (N-03) or R-value + thermal mass.
        cc = spec.get('custom_constructions') or {}
        if cc:
            role_to_con = {'wall': 'Wall Assembly', 'roof': 'Roof Assembly', 'floor': 'Floor Assembly'}
            seen_mats = set()
            for role, con_name in role_to_con.items():
                layers = cc.get(role)
                if not layers:
                    continue
                layer_names = []
                for idx, m in enumerate(layers, 1):
                    mname = m['name']
                    if mname.lower() in seen_mats:
                        mname = f"{mname}_{role}_{idx}"
                    seen_mats.add(mname.lower())
                    if m.get('is_nomass'):
                        objects.append({'type': 'Material:NoMass', 'fields': {
                            'Name': mname, 'Roughness': m['roughness'],
                            'Thermal Resistance': round(m['r_value'], 6),
                            'Thermal Absorptance': m['thermal_abs'],
                            'Solar Absorptance': m['solar_abs'],
                            'Visible Absorptance': m['visible_abs'],
                        }})
                    else:
                        objects.append({'type': 'Material', 'fields': {
                            'Name': mname, 'Roughness': m['roughness'],
                            'Thickness': round(m['thickness_m'], 6),
                            'Conductivity': round(m['conductivity_w_mk'], 6),
                            'Density': round(m['density_kg_m3'], 3),
                            'Specific Heat': round(m['specific_heat_j_kgk'], 3),
                            'Thermal Absorptance': m['thermal_abs'],
                            'Solar Absorptance': m['solar_abs'],
                            'Visible Absorptance': m['visible_abs'],
                        }})
                    layer_names.append(mname)
                con_fields = {'Name': con_name, 'Outside Layer': layer_names[0]}
                for li, ln in enumerate(layer_names[1:], 2):
                    con_fields[f'Layer {li}'] = ln
                objects.append({'type': 'Construction', 'fields': con_fields})
        # Fill any roles not specified in custom_constructions with R-value + selectable mass.
        missing_roles = [r for r in ('wall', 'roof', 'floor') if r not in cc]
        if missing_roles:
            gypsum_r = 0.013 / 0.16
            slab100_r = 0.100 / 1.90
            slab150_r = 0.150 / 1.90
            mass_map = {
                'light': {'wall': ('Gypsum Board', gypsum_r), 'roof': ('Gypsum Board', gypsum_r), 'floor': ('Gypsum Board', gypsum_r)},
                'medium': {'wall': ('Gypsum Board', gypsum_r), 'roof': ('Gypsum Board', gypsum_r), 'floor': ('Cast Concrete', slab100_r)},
                'heavy': {'wall': ('Heavy Concrete', slab150_r), 'roof': ('Cast Concrete', slab100_r), 'floor': ('Heavy Concrete', slab150_r)},
            }
            role_abs = {
                'wall': spec['wall_solar_absorptance'],
                'roof': spec['roof_solar_absorptance'],
                'floor': spec['floor_solar_absorptance'],
            }
            objects.extend([
                _material('Gypsum Board', 0.013, 0.16, 640.0, 1150.0, solar_abs=0.60),
                _material('Cast Concrete', 0.100, 1.90, 2300.0, 840.0, solar_abs=0.60),
                _material('Heavy Concrete', 0.150, 1.90, 2300.0, 840.0, solar_abs=0.60),
            ])
            for role in missing_roles:
                mat_in, r_in = mass_map[spec['thermal_mass']][role]
                r_key = f'{role}_R_m2K_W'
                ins_name = f'Custom {role.title()} Insulation'
                con_name = f'{role.title()} Assembly'
                sa = role_abs[role]
                objects.append({'type': 'Material:NoMass', 'fields': {
                    'Name': ins_name, 'Roughness': 'MediumRough',
                    'Thermal Resistance': round(max(0.05, spec[r_key] - r_in), 6),
                    'Thermal Absorptance': 0.9, 'Solar Absorptance': sa, 'Visible Absorptance': sa,
                }})
                objects.append({'type': 'Construction', 'fields': {
                    'Name': con_name, 'Outside Layer': ins_name, 'Layer 2': mat_in,
                }})
        if not spec.get('glazing_layers'):
            objects.extend([
                {'type': 'WindowMaterial:SimpleGlazingSystem', 'fields': {
                    'Name': 'Base Case Glazing',
                    'U-Factor': spec['window_U_W_m2K'],
                    'Solar Heat Gain Coefficient': spec['window_SHGC'],
                }},
                {'type': 'Construction', 'fields': {'Name': 'Window Assembly', 'Outside Layer': 'Base Case Glazing'}},
            ])
    else:
        objects.extend([
            # Exact Beausoleil-Morrison (2020) Tables 1.3, 1.4, and 1.5 materials.
            _material('Cedar', 0.020, 0.10, 360.0, 1630.0, solar_abs=0.78),
            {'type': 'Material:AirGap', 'fields': {'Name': 'Wall Air Gap', 'Thermal Resistance': 0.18}},
            _material('OSB', 0.013, 0.10, 800.0, 1880.0, solar_abs=0.60),
            _material('EPS', 0.030, 0.033, 29.0, 1500.0, solar_abs=0.60),
            _material('Wall Glass Fibre', 0.140, 0.04, 12.0, 800.0, solar_abs=0.60),
            _material('Gypsum Board', 0.013, 0.16, 640.0, 1150.0, solar_abs=0.60),
            _material('XPS', 0.075, 0.029, 35.0, 1500.0, solar_abs=0.60),
            _material('Cast Concrete', 0.100, 1.90, 2300.0, 840.0, solar_abs=0.60),
            _material('Asphalt Shingles', 0.005, 1.00, 920.0, 1260.0, solar_abs=0.85),
            {'type': 'Material:AirGap', 'fields': {'Name': 'Roof Air Gap', 'Thermal Resistance': 0.18}},
            _material('Roof Glass Fibre', 0.350, 0.04, 12.0, 800.0, solar_abs=0.60),
            # EnergyPlus Construction layers are ordered Outside -> Inside (reverse of Tables 1.3-1.5).
            {'type': 'Construction', 'fields': {
                'Name': 'Wall Assembly',
                'Outside Layer': 'Cedar',
                'Layer 2': 'Wall Air Gap',
                'Layer 3': 'OSB',
                'Layer 4': 'EPS',
                'Layer 5': 'Wall Glass Fibre',
                'Layer 6': 'Gypsum Board',
            }},
            {'type': 'Construction', 'fields': {
                'Name': 'Floor Assembly',
                'Outside Layer': 'XPS',
                'Layer 2': 'Cast Concrete',
            }},
            {'type': 'Construction', 'fields': {
                'Name': 'Roof Assembly',
                'Outside Layer': 'Asphalt Shingles',
                'Layer 2': 'Roof Air Gap',
                'Layer 3': 'Roof Glass Fibre',
                'Layer 4': 'Gypsum Board',
            }},
        ])
        if not spec.get('glazing_layers'):
            objects.extend([
                {'type': 'WindowMaterial:SimpleGlazingSystem', 'fields': {
                    'Name': 'Base Case Glazing',
                    'U-Factor': spec['window_U_W_m2K'],
                    'Solar Heat Gain Coefficient': spec['window_SHGC'],
                }},
                {'type': 'Construction', 'fields': {
                    'Name': 'Window Assembly',
                    'Outside Layer': 'Base Case Glazing',
                }},
            ])

    if two_zones:
        # Exercise 2-E: internal gypsum partition wall (25 mm default, Table 1.3 gypsum properties).
        objects.extend([
            _material('Partition Gypsum', spec['partition_thickness_mm'] / 1000.0, 0.16, 640.0, 1150.0, solar_abs=0.60),
            {'type': 'Construction', 'fields': {'Name': 'Partition Assembly', 'Outside Layer': 'Partition Gypsum'}},
        ])

    use_compact_sched = spec['schedule_profile'] != 'always_on'
    occ_sched = 'OccLights Schedule' if use_compact_sched else 'Always On'
    objects.extend([
        {'type': 'ScheduleTypeLimits', 'fields': {
            'Name': 'Fraction', 'Lower Limit Value': 0, 'Upper Limit Value': 1,
            'Numeric Type': 'Continuous', 'Unit Type': 'Dimensionless',
        }},
        {'type': 'ScheduleTypeLimits', 'fields': {
            'Name': 'Temperature', 'Lower Limit Value': -60, 'Upper Limit Value': 100,
            'Numeric Type': 'Continuous', 'Unit Type': 'Temperature',
        }},
        {'type': 'ScheduleTypeLimits', 'fields': {
            'Name': 'Control', 'Lower Limit Value': 0, 'Upper Limit Value': 4,
            'Numeric Type': 'Discrete', 'Unit Type': 'Control',
        }},
        {'type': 'Schedule:Constant', 'fields': {'Name': 'Always On', 'Schedule Type Limits Name': 'Fraction', 'Hourly Value': 1}},
        {'type': 'Schedule:Constant', 'fields': {'Name': 'Dual Control', 'Schedule Type Limits Name': 'Control', 'Hourly Value': 4}},
        {'type': 'ThermostatSetpoint:DualSetpoint', 'fields': {
            'Name': 'Dual Setpoint',
            'Heating Setpoint Temperature Schedule Name': 'Heating Setpoint',
            'Cooling Setpoint Temperature Schedule Name': 'Cooling Setpoint',
        }},
    ])
    use_night_setback = (not use_compact_sched) and (spec.get('heating_night_setback_C') is not None)
    if not use_compact_sched:
        if not use_night_setback:
            objects.append({'type': 'Schedule:Constant', 'fields': {
                'Name': 'Heating Setpoint', 'Schedule Type Limits Name': 'Temperature', 'Hourly Value': spec['heating_setpoint_C'],
            }})
        objects.append({'type': 'Schedule:Constant', 'fields': {
            'Name': 'Cooling Setpoint', 'Schedule Type Limits Name': 'Temperature', 'Hourly Value': spec['cooling_setpoint_C'],
        }})

    floor_wind = spec.get('floor_wind_exposure', 'WindExposed')
    rad_frac = float(spec.get('internal_gain_radiant_fraction', 0.0) or 0.0)
    multistory = (not two_zones) and spec['floors'] >= 2
    if not two_zones and not multistory:
        objects.extend([
            {'type': 'Zone', 'fields': {
                'Name': ZONE,
                'Direction of Relative North': 0,
                'X Origin': 0, 'Y Origin': 0, 'Z Origin': 0,
                'Type': 1, 'Multiplier': 1,
                'Ceiling Height': h, 'Volume': l * w * h, 'Floor Area': l * w,
            }},
            _surface('South', 'Wall', 'Wall Assembly', ZONE, [[0, 0, 0], [l, 0, 0], [l, 0, h], [0, 0, h]], 0.5),
            _surface('East', 'Wall', 'Wall Assembly', ZONE, [[l, 0, 0], [l, w, 0], [l, w, h], [l, 0, h]], 0.5),
            _surface('North', 'Wall', 'Wall Assembly', ZONE, [[l, w, 0], [0, w, 0], [0, w, h], [l, w, h]], 0.5),
            _surface('West', 'Wall', 'Wall Assembly', ZONE, [[0, w, 0], [0, 0, 0], [0, 0, h], [0, w, h]], 0.5),
            _surface('Roof', 'Roof', 'Roof Assembly', ZONE, [[0, 0, h], [l, 0, h], [l, w, h], [0, w, h]], 0.0),
            _surface('Floor', 'Floor', 'Floor Assembly', ZONE, [[0, w, 0], [l, w, 0], [l, 0, 0], [0, 0, 0]], 1.0,
                     sun='NoSun', wind=floor_wind),
            {'type': 'OtherEquipment', 'fields': {
                'Name': 'Constant Sensible Gain',
                'Fuel Type': 'None',
                'Zone or ZoneList or Space or SpaceList Name': ZONE,
                'Schedule Name': occ_sched,
                'Design Level Calculation Method': 'EquipmentLevel',
                'Design Level': spec['internal_gain_W'],
                'Fraction Latent': 0, 'Fraction Radiant': rad_frac, 'Fraction Lost': 0,
            }},
        ])
        if spec['lighting_W'] > 0:
            objects.append({'type': 'Lights', 'fields': {
                'Name': 'Interior Lighting',
                'Zone or ZoneList or Space or SpaceList Name': ZONE,
                'Schedule Name': occ_sched,
                'Design Level Calculation Method': 'LightingLevel',
                'Lighting Level': spec['lighting_W'],
                'Return Air Fraction': 0, 'Fraction Radiant': 0, 'Fraction Visible': 0,
            }})
        objects.extend(_zone_hvac_objects(ZONE, IDEAL, 'Zone', spec['infiltration_ach']))
    elif multistory:
        # N-09 (A-05): Split multi-story building into Ground, optional Middle (Multiplier=floors-2), and Top floors
        # so only the top roof and ground floor are exposed to Outdoors; interior slabs are Adiabatic.
        floor_specs = [
            (ZONE, IDEAL, 'Zone', '', 0.0, 1, True, False),
            (f'{ZONE} Top', 'Ottawa Top Ideal Loads', 'Top', 'Top ', (spec['floors'] - 1) * h, 1, False, True),
        ]
        if spec['floors'] >= 3:
            floor_specs.insert(1, (f'{ZONE} Mid', 'Ottawa Mid Ideal Loads', 'Mid', 'Mid ', h, spec['floors'] - 2, True, True))
        extra_win_objs = []
        for zn, idn, pfx, spfx, zb, mult, roof_ad, floor_ad in floor_specs:
            objects.extend([
                {'type': 'Zone', 'fields': {
                    'Name': zn,
                    'Direction of Relative North': 0,
                    'X Origin': 0, 'Y Origin': 0, 'Z Origin': round(zb, 6),
                    'Type': 1, 'Multiplier': mult,
                    'Ceiling Height': h, 'Volume': l * w * h, 'Floor Area': l * w,
                }},
                _surface(f'{spfx}South', 'Wall', 'Wall Assembly', zn, [[0, 0, 0], [l, 0, 0], [l, 0, h], [0, 0, h]], 0.5),
                _surface(f'{spfx}East', 'Wall', 'Wall Assembly', zn, [[l, 0, 0], [l, w, 0], [l, w, h], [l, 0, h]], 0.5),
                _surface(f'{spfx}North', 'Wall', 'Wall Assembly', zn, [[l, w, 0], [0, w, 0], [0, w, h], [l, w, h]], 0.5),
                _surface(f'{spfx}West', 'Wall', 'Wall Assembly', zn, [[0, w, 0], [0, 0, 0], [0, 0, h], [0, w, h]], 0.5),
                _surface(
                    f'{spfx}Roof', 'Roof' if not roof_ad else 'Ceiling', 'Roof Assembly', zn,
                    [[0, 0, h], [l, 0, h], [l, w, h], [0, w, h]], 0.0,
                    outside='Adiabatic' if roof_ad else 'Outdoors',
                    sun='NoSun' if roof_ad else 'SunExposed',
                    wind='NoWind' if roof_ad else 'WindExposed',
                ),
                _surface(
                    f'{spfx}Floor', 'Floor', 'Floor Assembly', zn,
                    [[0, w, 0], [l, w, 0], [l, 0, 0], [0, 0, 0]], 0.0 if floor_ad else 1.0,
                    outside='Adiabatic' if floor_ad else 'Outdoors',
                    sun='NoSun',
                    wind='NoWind' if floor_ad else floor_wind,
                ),
                {'type': 'OtherEquipment', 'fields': {
                    'Name': f'{pfx} Constant Sensible Gain',
                    'Fuel Type': 'None',
                    'Zone or ZoneList or Space or SpaceList Name': zn,
                    'Schedule Name': occ_sched,
                    'Design Level Calculation Method': 'EquipmentLevel',
                    'Design Level': spec['internal_gain_W'],
                    'Fraction Latent': 0, 'Fraction Radiant': rad_frac, 'Fraction Lost': 0,
                }},
            ])
            if spec['lighting_W'] > 0:
                objects.append({'type': 'Lights', 'fields': {
                    'Name': f'{pfx} Interior Lighting',
                    'Zone or ZoneList or Space or SpaceList Name': zn,
                    'Schedule Name': occ_sched,
                    'Design Level Calculation Method': 'LightingLevel',
                    'Lighting Level': spec['lighting_W'],
                    'Return Air Fraction': 0, 'Fraction Radiant': 0, 'Fraction Visible': 0,
                }})
            objects.extend(_zone_hvac_objects(zn, idn, pfx, spec['infiltration_ach']))
            if spfx:
                if spec['window_width_m'] > 0:
                    extra_win_objs.append({'type': 'FenestrationSurface:Detailed', 'fields': {
                        'Name': f'{spfx}South Window', 'Surface Type': 'Window', 'Construction Name': 'Window Assembly',
                        'Building Surface Name': f'{spfx}South', 'View Factor to Ground': 0.5, 'Multiplier': 1, 'Number of Vertices': 4,
                        'Vertex 1 X-coordinate': round(x0, 6), 'Vertex 1 Y-coordinate': 0, 'Vertex 1 Z-coordinate': round(z0, 6),
                        'Vertex 2 X-coordinate': round(x1, 6), 'Vertex 2 Y-coordinate': 0, 'Vertex 2 Z-coordinate': round(z0, 6),
                        'Vertex 3 X-coordinate': round(x1, 6), 'Vertex 3 Y-coordinate': 0, 'Vertex 3 Z-coordinate': round(z1, 6),
                        'Vertex 4 X-coordinate': round(x0, 6), 'Vertex 4 Y-coordinate': 0, 'Vertex 4 Z-coordinate': round(z1, 6),
                    }})
                if spec['east_window_width_m'] > 0:
                    ey0 = (w - spec['east_window_width_m']) / 2.0
                    ey1 = ey0 + spec['east_window_width_m']
                    extra_win_objs.append({'type': 'FenestrationSurface:Detailed', 'fields': {
                        'Name': f'{spfx}East Window', 'Surface Type': 'Window', 'Construction Name': 'Window Assembly',
                        'Building Surface Name': f'{spfx}East', 'View Factor to Ground': 0.5, 'Multiplier': 1, 'Number of Vertices': 4,
                        'Vertex 1 X-coordinate': round(l, 6), 'Vertex 1 Y-coordinate': round(ey0, 6), 'Vertex 1 Z-coordinate': round(z0, 6),
                        'Vertex 2 X-coordinate': round(l, 6), 'Vertex 2 Y-coordinate': round(ey1, 6), 'Vertex 2 Z-coordinate': round(z0, 6),
                        'Vertex 3 X-coordinate': round(l, 6), 'Vertex 3 Y-coordinate': round(ey1, 6), 'Vertex 3 Z-coordinate': round(z1, 6),
                        'Vertex 4 X-coordinate': round(l, 6), 'Vertex 4 Y-coordinate': round(ey0, 6), 'Vertex 4 Z-coordinate': round(z1, 6),
                    }})
                if spec['west_window_width_m'] > 0:
                    wy0 = (w - spec['west_window_width_m']) / 2.0
                    wy1 = wy0 + spec['west_window_width_m']
                    extra_win_objs.append({'type': 'FenestrationSurface:Detailed', 'fields': {
                        'Name': f'{spfx}West Window', 'Surface Type': 'Window', 'Construction Name': 'Window Assembly',
                        'Building Surface Name': f'{spfx}West', 'View Factor to Ground': 0.5, 'Multiplier': 1, 'Number of Vertices': 4,
                        'Vertex 1 X-coordinate': 0, 'Vertex 1 Y-coordinate': round(wy1, 6), 'Vertex 1 Z-coordinate': round(z0, 6),
                        'Vertex 2 X-coordinate': 0, 'Vertex 2 Y-coordinate': round(wy0, 6), 'Vertex 2 Z-coordinate': round(z0, 6),
                        'Vertex 3 X-coordinate': 0, 'Vertex 3 Y-coordinate': round(wy0, 6), 'Vertex 3 Z-coordinate': round(z1, 6),
                        'Vertex 4 X-coordinate': 0, 'Vertex 4 Y-coordinate': round(wy1, 6), 'Vertex 4 Z-coordinate': round(z1, 6),
                    }})
                if spec['north_window_width_m'] > 0:
                    nx0 = (l - spec['north_window_width_m']) / 2.0
                    nx1 = nx0 + spec['north_window_width_m']
                    extra_win_objs.append({'type': 'FenestrationSurface:Detailed', 'fields': {
                        'Name': f'{spfx}North Window', 'Surface Type': 'Window', 'Construction Name': 'Window Assembly',
                        'Building Surface Name': f'{spfx}North', 'View Factor to Ground': 0.5, 'Multiplier': 1, 'Number of Vertices': 4,
                        'Vertex 1 X-coordinate': round(nx1, 6), 'Vertex 1 Y-coordinate': round(w, 6), 'Vertex 1 Z-coordinate': round(z0, 6),
                        'Vertex 2 X-coordinate': round(nx0, 6), 'Vertex 2 Y-coordinate': round(w, 6), 'Vertex 2 Z-coordinate': round(z0, 6),
                        'Vertex 3 X-coordinate': round(nx0, 6), 'Vertex 3 Y-coordinate': round(w, 6), 'Vertex 3 Z-coordinate': round(z1, 6),
                        'Vertex 4 X-coordinate': round(nx1, 6), 'Vertex 4 Y-coordinate': round(w, 6), 'Vertex 4 Z-coordinate': round(z1, 6),
                    }})
        objects.extend(extra_win_objs)
    else:
        ys = round(w - spec['hallway_depth_m'], 6)
        hall_d = round(spec['hallway_depth_m'], 6)
        objects.extend([
            {'type': 'Zone', 'fields': {
                'Name': SOUTH_ZONE,
                'Direction of Relative North': 0,
                'X Origin': 0, 'Y Origin': 0, 'Z Origin': 0,
                'Type': 1, 'Multiplier': spec['floors'],
                'Ceiling Height': h, 'Volume': l * ys * h, 'Floor Area': l * ys,
            }},
            {'type': 'Zone', 'fields': {
                'Name': NORTH_ZONE,
                'Direction of Relative North': 0,
                'X Origin': 0, 'Y Origin': 0, 'Z Origin': 0,
                'Type': 1, 'Multiplier': spec['floors'],
                'Ceiling Height': h, 'Volume': l * hall_d * h, 'Floor Area': l * hall_d,
            }},
            # South Zone surfaces
            _surface('South', 'Wall', 'Wall Assembly', SOUTH_ZONE, [[0, 0, 0], [l, 0, 0], [l, 0, h], [0, 0, h]], 0.5),
            _surface('South Zone East', 'Wall', 'Wall Assembly', SOUTH_ZONE, [[l, 0, 0], [l, ys, 0], [l, ys, h], [l, 0, h]], 0.5),
            _surface('South Zone West', 'Wall', 'Wall Assembly', SOUTH_ZONE, [[0, ys, 0], [0, 0, 0], [0, 0, h], [0, ys, h]], 0.5),
            _surface('South Zone Roof', 'Roof', 'Roof Assembly', SOUTH_ZONE, [[0, 0, h], [l, 0, h], [l, ys, h], [0, ys, h]], 0.0),
            _surface('South Zone Floor', 'Floor', 'Floor Assembly', SOUTH_ZONE, [[0, ys, 0], [l, ys, 0], [l, 0, 0], [0, 0, 0]], 1.0,
                     sun='NoSun', wind='WindExposed'),
            _surface('South Partition', 'Wall', 'Partition Assembly', SOUTH_ZONE,
                     [[l, ys, 0], [0, ys, 0], [0, ys, h], [l, ys, h]], 0.0,
                     outside='Surface', outside_obj='North Partition', sun='NoSun', wind='NoWind'),
            # North Hallway surfaces
            _surface('North', 'Wall', 'Wall Assembly', NORTH_ZONE, [[l, w, 0], [0, w, 0], [0, w, h], [l, w, h]], 0.5),
            _surface('North Hallway East', 'Wall', 'Wall Assembly', NORTH_ZONE, [[l, ys, 0], [l, w, 0], [l, w, h], [l, ys, h]], 0.5),
            _surface('North Hallway West', 'Wall', 'Wall Assembly', NORTH_ZONE, [[0, w, 0], [0, ys, 0], [0, ys, h], [0, w, h]], 0.5),
            _surface('North Hallway Roof', 'Roof', 'Roof Assembly', NORTH_ZONE, [[0, ys, h], [l, ys, h], [l, w, h], [0, w, h]], 0.0),
            _surface('North Hallway Floor', 'Floor', 'Floor Assembly', NORTH_ZONE, [[0, w, 0], [l, w, 0], [l, ys, 0], [0, ys, 0]], 1.0,
                     sun='NoSun', wind='WindExposed'),
            _surface('North Partition', 'Wall', 'Partition Assembly', NORTH_ZONE,
                     [[0, ys, 0], [l, ys, 0], [l, ys, h], [0, ys, h]], 0.0,
                     outside='Surface', outside_obj='South Partition', sun='NoSun', wind='NoWind'),
            # All internal gains placed in South Zone containing the window per Exercise 2-E.
            {'type': 'OtherEquipment', 'fields': {
                'Name': 'Constant Sensible Gain',
                'Fuel Type': 'None',
                'Zone or ZoneList or Space or SpaceList Name': SOUTH_ZONE,
                'Schedule Name': occ_sched,
                'Design Level Calculation Method': 'EquipmentLevel',
                'Design Level': spec['internal_gain_W'],
                'Fraction Latent': 0, 'Fraction Radiant': 0, 'Fraction Lost': 0,
            }},
        ])
        if spec['lighting_W'] > 0:
            objects.append({'type': 'Lights', 'fields': {
                'Name': 'Interior Lighting',
                'Zone or ZoneList or Space or SpaceList Name': SOUTH_ZONE,
                'Schedule Name': occ_sched,
                'Design Level Calculation Method': 'LightingLevel',
                'Lighting Level': spec['lighting_W'],
                'Return Air Fraction': 0, 'Fraction Radiant': 0, 'Fraction Visible': 0,
            }})
        objects.extend(_zone_hvac_objects(SOUTH_ZONE, SOUTH_IDEAL, 'South', spec['infiltration_ach']))
        objects.extend(_zone_hvac_objects(NORTH_ZONE, NORTH_IDEAL, 'North', spec['infiltration_ach']))

    # South window belongs to surface 'South' in both 1-zone and 2-zone models.
    active_wins = _active_windows(spec)
    side_span = (w - spec['hallway_depth_m']) if two_zones else w
    east_wall = 'South Zone East' if two_zones else 'East'
    west_wall = 'South Zone West' if two_zones else 'West'

    if spec['window_width_m'] > 0:
        objects.append({
            'type': 'FenestrationSurface:Detailed', 'fields': {
                'Name': 'South Window',
                'Surface Type': 'Window',
                'Construction Name': 'Window Assembly',
                'Building Surface Name': 'South',
                'View Factor to Ground': 0.5,
                'Multiplier': 1,
                'Number of Vertices': 4,
                'Vertex 1 X-coordinate': round(x0, 6), 'Vertex 1 Y-coordinate': 0, 'Vertex 1 Z-coordinate': round(z0, 6),
                'Vertex 2 X-coordinate': round(x1, 6), 'Vertex 2 Y-coordinate': 0, 'Vertex 2 Z-coordinate': round(z0, 6),
                'Vertex 3 X-coordinate': round(x1, 6), 'Vertex 3 Y-coordinate': 0, 'Vertex 3 Z-coordinate': round(z1, 6),
                'Vertex 4 X-coordinate': round(x0, 6), 'Vertex 4 Y-coordinate': 0, 'Vertex 4 Z-coordinate': round(z1, 6),
            },
        })
    if spec['east_window_width_m'] > 0:
        ey0 = (side_span - spec['east_window_width_m']) / 2.0
        ey1 = ey0 + spec['east_window_width_m']
        objects.append({
            'type': 'FenestrationSurface:Detailed', 'fields': {
                'Name': 'East Window',
                'Surface Type': 'Window',
                'Construction Name': 'Window Assembly',
                'Building Surface Name': east_wall,
                'View Factor to Ground': 0.5,
                'Multiplier': 1,
                'Number of Vertices': 4,
                'Vertex 1 X-coordinate': round(l, 6), 'Vertex 1 Y-coordinate': round(ey0, 6), 'Vertex 1 Z-coordinate': round(z0, 6),
                'Vertex 2 X-coordinate': round(l, 6), 'Vertex 2 Y-coordinate': round(ey1, 6), 'Vertex 2 Z-coordinate': round(z0, 6),
                'Vertex 3 X-coordinate': round(l, 6), 'Vertex 3 Y-coordinate': round(ey1, 6), 'Vertex 3 Z-coordinate': round(z1, 6),
                'Vertex 4 X-coordinate': round(l, 6), 'Vertex 4 Y-coordinate': round(ey0, 6), 'Vertex 4 Z-coordinate': round(z1, 6),
            },
        })
    if spec['west_window_width_m'] > 0:
        wy0 = (side_span - spec['west_window_width_m']) / 2.0
        wy1 = wy0 + spec['west_window_width_m']
        objects.append({
            'type': 'FenestrationSurface:Detailed', 'fields': {
                'Name': 'West Window',
                'Surface Type': 'Window',
                'Construction Name': 'Window Assembly',
                'Building Surface Name': west_wall,
                'View Factor to Ground': 0.5,
                'Multiplier': 1,
                'Number of Vertices': 4,
                'Vertex 1 X-coordinate': 0, 'Vertex 1 Y-coordinate': round(wy1, 6), 'Vertex 1 Z-coordinate': round(z0, 6),
                'Vertex 2 X-coordinate': 0, 'Vertex 2 Y-coordinate': round(wy0, 6), 'Vertex 2 Z-coordinate': round(z0, 6),
                'Vertex 3 X-coordinate': 0, 'Vertex 3 Y-coordinate': round(wy0, 6), 'Vertex 3 Z-coordinate': round(z1, 6),
                'Vertex 4 X-coordinate': 0, 'Vertex 4 Y-coordinate': round(wy1, 6), 'Vertex 4 Z-coordinate': round(z1, 6),
            },
        })
    if spec['north_window_width_m'] > 0:
        nx0 = (l - spec['north_window_width_m']) / 2.0
        nx1 = nx0 + spec['north_window_width_m']
        objects.append({
            'type': 'FenestrationSurface:Detailed', 'fields': {
                'Name': 'North Window',
                'Surface Type': 'Window',
                'Construction Name': 'Window Assembly',
                'Building Surface Name': 'North',
                'View Factor to Ground': 0.5,
                'Multiplier': 1,
                'Number of Vertices': 4,
                'Vertex 1 X-coordinate': round(nx1, 6), 'Vertex 1 Y-coordinate': round(w, 6), 'Vertex 1 Z-coordinate': round(z0, 6),
                'Vertex 2 X-coordinate': round(nx0, 6), 'Vertex 2 Y-coordinate': round(w, 6), 'Vertex 2 Z-coordinate': round(z0, 6),
                'Vertex 3 X-coordinate': round(nx0, 6), 'Vertex 3 Y-coordinate': round(w, 6), 'Vertex 3 Z-coordinate': round(z1, 6),
                'Vertex 4 X-coordinate': round(nx1, 6), 'Vertex 4 Y-coordinate': round(w, 6), 'Vertex 4 Z-coordinate': round(z1, 6),
            },
        })

    objects.extend([
        {'type': 'Output:SQLite', 'fields': {'Option Type': 'SimpleAndTabular'}},
        {'type': 'Output:VariableDictionary', 'fields': {'Key Field': 'IDF'}},
    ])

    if not two_zones:
        outputs = [
            (ZONE, 'Zone Mean Air Temperature'),
            (ZONE, 'Zone Other Equipment Convective Heating Rate'),
            (ZONE, 'Zone Other Equipment Convective Heating Energy'),
            (ZONE, 'Zone Infiltration Sensible Heat Gain Energy'),
            (ZONE, 'Zone Infiltration Sensible Heat Loss Energy'),
            (IDEAL, 'Zone Ideal Loads Zone Sensible Heating Energy'),
            (IDEAL, 'Zone Ideal Loads Zone Sensible Cooling Energy'),
            (IDEAL, 'Zone Ideal Loads Zone Sensible Heating Rate'),
            (IDEAL, 'Zone Ideal Loads Zone Sensible Cooling Rate'),
            ('North', 'Surface Inside Face Temperature'),
            ('Floor', 'Surface Inside Face Temperature'),
            ('North', 'Surface Inside Face Solar Radiation Heat Gain Rate'),
            ('North', 'Surface Inside Face Net Surface Thermal Radiation Heat Gain Rate'),
            ('North', 'Surface Inside Face Conduction Heat Transfer Rate'),
        ]
        if multistory:
            extra_ideals = ['Ottawa Top Ideal Loads']
            if spec['floors'] >= 3:
                extra_ideals.append('Ottawa Mid Ideal Loads')
            for eid in extra_ideals:
                outputs.extend([
                    (eid, 'Zone Ideal Loads Zone Sensible Heating Energy'),
                    (eid, 'Zone Ideal Loads Zone Sensible Cooling Energy'),
                    (eid, 'Zone Ideal Loads Zone Sensible Heating Rate'),
                    (eid, 'Zone Ideal Loads Zone Sensible Cooling Rate'),
                ])
        for wname in active_wins:
            outputs.extend([
                (wname, 'Surface Window Heat Gain Energy'),
                (wname, 'Surface Window Heat Loss Energy'),
                (wname, 'Surface Window Transmitted Solar Radiation Energy'),
            ])
        for surf in OPAQUE_SURFACES + tuple(active_wins):
            outputs.append((surf, 'Surface Inside Face Convection Heat Gain Rate'))
        for surf in OPAQUE_SURFACES:
            outputs.append((surf, 'Surface Inside Face Conduction Heat Transfer Energy'))
        if spec['lighting_W'] > 0:
            outputs.append((ZONE, 'Zone Lights Convective Heating Rate'))
            outputs.append((ZONE, 'Zone Lights Total Heating Energy'))
    else:
        outputs = [
            (SOUTH_ZONE, 'Zone Mean Air Temperature'),
            (NORTH_ZONE, 'Zone Mean Air Temperature'),
            (SOUTH_ZONE, 'Zone Other Equipment Convective Heating Energy'),
            (SOUTH_ZONE, 'Zone Infiltration Sensible Heat Gain Energy'),
            (SOUTH_ZONE, 'Zone Infiltration Sensible Heat Loss Energy'),
            (NORTH_ZONE, 'Zone Infiltration Sensible Heat Gain Energy'),
            (NORTH_ZONE, 'Zone Infiltration Sensible Heat Loss Energy'),
            (SOUTH_IDEAL, 'Zone Ideal Loads Zone Sensible Heating Energy'),
            (SOUTH_IDEAL, 'Zone Ideal Loads Zone Sensible Cooling Energy'),
            (SOUTH_IDEAL, 'Zone Ideal Loads Zone Sensible Heating Rate'),
            (SOUTH_IDEAL, 'Zone Ideal Loads Zone Sensible Cooling Rate'),
            (NORTH_IDEAL, 'Zone Ideal Loads Zone Sensible Heating Energy'),
            (NORTH_IDEAL, 'Zone Ideal Loads Zone Sensible Cooling Energy'),
            (NORTH_IDEAL, 'Zone Ideal Loads Zone Sensible Heating Rate'),
            (NORTH_IDEAL, 'Zone Ideal Loads Zone Sensible Cooling Rate'),
            ('South Partition', 'Surface Inside Face Temperature'),
            ('North Partition', 'Surface Inside Face Temperature'),
            ('South Partition', 'Surface Inside Face Conduction Heat Transfer Rate'),
            ('North', 'Surface Inside Face Temperature'),
            ('South Zone Floor', 'Surface Inside Face Temperature'),
        ]
        for wname in active_wins:
            outputs.extend([
                (wname, 'Surface Window Heat Gain Energy'),
                (wname, 'Surface Window Heat Loss Energy'),
                (wname, 'Surface Window Transmitted Solar Radiation Energy'),
            ])
        for group_surfaces in TWO_ZONE_ENVELOPE.values():
            for surf in group_surfaces:
                outputs.append((surf, 'Surface Inside Face Conduction Heat Transfer Energy'))
        if spec['lighting_W'] > 0:
            outputs.append((SOUTH_ZONE, 'Zone Lights Total Heating Energy'))
    for key_val, var_name in outputs:
        objects.append({
            'type': 'Output:Variable',
            'fields': {'Key Value': key_val, 'Variable Name': var_name, 'Reporting Frequency': 'Hourly'},
        })

    fields = json.loads((package / 'data/idd_fields_24_1.json').read_text(encoding='utf-8'))
    idf_text = serialize(objects, fields)
    all_oh_wins = list(active_wins)
    if multistory:
        pfx_list = ['Top '] + (['Mid '] if spec['floors'] >= 3 else [])
        for spfx in pfx_list:
            all_oh_wins.extend([f'{spfx}{w}' for w in active_wins])
    extra_blocks = (
        (_render_detailed_glazing_idf(spec['glazing_layers']) if spec.get('glazing_layers') else '')
        + (
            f"\nSchedule:Compact,\n  Heating Setpoint,\n  Temperature,\n  Through: 12/31,\n  For: AllDays,\n"
            f"  Until: 07:00, {spec['heating_night_setback_C']:.2f},\n"
            f"  Until: 23:00, {spec['heating_setpoint_C']:.2f},\n"
            f"  Until: 24:00, {spec['heating_night_setback_C']:.2f};\n"
            if use_night_setback else ''
        )
        + schedule_compact_idf(spec['schedule_profile'], spec['heating_setpoint_C'], spec['cooling_setpoint_C'])
        + overhang_idf(
            all_oh_wins,
            spec['overhang_depth_m'],
            height_above_m=spec.get('overhang_height_above_m', 0.0),
            left_ext_m=spec.get('overhang_left_ext_m', 0.15),
            right_ext_m=spec.get('overhang_right_ext_m', 0.15),
        )
    )
    if extra_blocks:
        idf_text = idf_text + '\n' + extra_blocks
    return idf_text, spec


def _query_stream(con, dictionary, var_name, key_value, unit):
    matches = [
        r for r in dictionary
        if r[1] == var_name and r[2].upper() == key_value.upper()
        and r[3] == unit and r[4].strip().lower() == 'hourly'
    ]
    require(len(matches) == 1, f'Missing or duplicate SQL stream: {key_value} | {var_name} [{unit}]')
    rows = con.execute(
        'SELECT t.Month, t.Day, t.Hour, r.Value FROM ReportData r '
        'JOIN "Time" t USING(TimeIndex) JOIN EnvironmentPeriods e USING(EnvironmentPeriodIndex) '
        'WHERE r.ReportDataDictionaryIndex=? AND e.EnvironmentType=3 AND (t.WarmupFlag IS NULL OR t.WarmupFlag=0) '
        'ORDER BY t.TimeIndex',
        (matches[0][0],),
    ).fetchall()
    require(len(rows) == 8760, f'Expected 8760 annual hours for {key_value} | {var_name}, got {len(rows)}.')
    return rows


def extract_lab_sql(sql_path, cfg, spec):
    require(sql_path.is_file() and sql_path.stat().st_size <= cfg['sql_max_bytes'], 'Missing or oversized SQL.')
    before = sha(sql_path)
    con = sqlite3.connect(sql_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        dictionary = con.execute(
            'SELECT ReportDataDictionaryIndex, Name, KeyValue, Units, ReportingFrequency FROM ReportDataDictionary'
        ).fetchall()
        if spec['zones'] == 1:
            result = _extract_single_zone(con, dictionary, spec)
        else:
            result = _extract_two_zone(con, dictionary, spec)
    finally:
        con.close()
    require(sha(sql_path) == before, 'SQL changed during read-only extraction.')
    return {'sql_sha256': before, **result}


def _sum_stream(con, dictionary, var_name, key_value, unit):
    rows = _query_stream(con, dictionary, var_name, key_value, unit)
    return math.fsum(r[3] for r in rows)


def _extract_annual_breakdown(con, dictionary, envelope_groups, inf_zones, gain_zone, annual_heat_J, annual_cool_J,
                              has_lights=False, active_windows=('South Window',), floors=1):
    """Aggregate annual whole-building heat-transfer pathways directly from EnergyPlus SQL."""
    # EnergyPlus multiplies Zone Ideal Loads by Zone Multiplier, while Surface/Infiltration/Gain
    # zone variables remain per-zone; scale them by floors for exact whole-building conservation.
    mult = float(floors)
    group_J = {}
    for group_key, surfaces in envelope_groups.items():
        group_J[group_key] = mult * math.fsum(
            _sum_stream(con, dictionary, 'Surface Inside Face Conduction Heat Transfer Energy', surf, 'J')
            for surf in surfaces
        )
    if not active_windows:
        win_gain_J = win_loss_J = win_solar_J = 0.0
    else:
        win_gain_J = mult * math.fsum(
            _sum_stream(con, dictionary, 'Surface Window Heat Gain Energy', wname, 'J') for wname in active_windows
        )
        win_loss_J = mult * math.fsum(
            _sum_stream(con, dictionary, 'Surface Window Heat Loss Energy', wname, 'J') for wname in active_windows
        )
        win_solar_J = mult * math.fsum(
            _sum_stream(con, dictionary, 'Surface Window Transmitted Solar Radiation Energy', wname, 'J') for wname in active_windows
        )
    win_net_J = win_gain_J - win_loss_J
    # Thermal conduction/convection/IR component of window exchange excluding transmitted solar.
    win_thermal_J = win_net_J - win_solar_J

    inf_net_J = mult * math.fsum(
        _sum_stream(con, dictionary, 'Zone Infiltration Sensible Heat Gain Energy', z, 'J')
        - _sum_stream(con, dictionary, 'Zone Infiltration Sensible Heat Loss Energy', z, 'J')
        for z in inf_zones
    )
    internal_J = mult * _sum_stream(con, dictionary, 'Zone Other Equipment Convective Heating Energy', gain_zone, 'J')
    if has_lights:
        internal_J += mult * _sum_stream(con, dictionary, 'Zone Lights Total Heating Energy', gain_zone, 'J')

    cooling_dominated = annual_cool_J > annual_heat_J
    if cooling_dominated:
        # In cooling-dominated climates (e.g. Riyadh, Dhahran, Madinah), rank annual heat-gain drivers.
        pathways_J = {
            'window_solar': win_solar_J,
            'internal_gain': internal_J,
            'walls': group_J['walls'],
            'roof': group_J['roof'],
            'floor': group_J['floor'],
            'infiltration': inf_net_J,
            'window_thermal': win_thermal_J,
        }
        total_driver_J = math.fsum(max(0.0, val) for val in pathways_J.values())
        loss_components = []
        for key, net_J in pathways_J.items():
            mag_J = max(0.0, net_J)
            if mag_J <= 1e5 and key not in ('window_solar', 'internal_gain', 'walls', 'roof'):
                continue
            loss_components.append({
                'key': key,
                'net_GJ': net_J / 1e9,
                'loss_GJ': mag_J / 1e9,
                'loss_kWh': mag_J / 3.6e6,
                'share_pct': (100.0 * mag_J / total_driver_J) if total_driver_J > 0 else 0.0,
            })
        total_loss_J = total_driver_J
    else:
        pathways_J = {
            'walls': group_J['walls'],
            'roof': group_J['roof'],
            'floor': group_J['floor'],
            'window_thermal': win_thermal_J,
            'infiltration': inf_net_J,
        }
        total_loss_J = math.fsum(max(0.0, -val) for val in pathways_J.values())
        loss_components = []
        for key, net_J in pathways_J.items():
            loss_J = max(0.0, -net_J)
            loss_components.append({
                'key': key,
                'net_GJ': net_J / 1e9,
                'loss_GJ': loss_J / 1e9,
                'loss_kWh': loss_J / 3.6e6,
                'share_pct': (100.0 * loss_J / total_loss_J) if total_loss_J > 0 else 0.0,
            })
    loss_components.sort(key=lambda item: item['loss_GJ'], reverse=True)
    top = loss_components[0]

    # Whole-building annual energy conservation residual (should be near zero over 8760 hours).
    balance_J = (
        group_J['walls'] + group_J['roof'] + group_J['floor']
        + win_net_J + inf_net_J + internal_J + annual_heat_J - annual_cool_J
    )
    return {
        'dominant_mode': 'cooling' if cooling_dominated else 'heating',
        'loss_components': loss_components,
        'top_loss_key': top['key'],
        'top_loss_GJ': top['loss_GJ'],
        'top_loss_share_pct': top['share_pct'],
        'totals_GJ': {
            'walls_net_GJ': group_J['walls'] / 1e9,
            'roof_net_GJ': group_J['roof'] / 1e9,
            'floor_net_GJ': group_J['floor'] / 1e9,
            'window_solar_GJ': win_solar_J / 1e9,
            'window_thermal_GJ': win_thermal_J / 1e9,
            'window_net_GJ': win_net_J / 1e9,
            'infiltration_net_GJ': inf_net_J / 1e9,
            'internal_gain_GJ': internal_J / 1e9,
            'hvac_heating_GJ': annual_heat_J / 1e9,
            'hvac_cooling_GJ': annual_cool_J / 1e9,
            'total_envelope_infiltration_loss_GJ': total_loss_J / 1e9,
            'balance_residual_GJ': balance_J / 1e9,
        },
    }


def _extract_single_zone(con, dictionary, spec):
    heat_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Energy', IDEAL, 'J')
    cool_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Energy', IDEAL, 'J')
    heat_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Rate', IDEAL, 'W')
    cool_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Rate', IDEAL, 'W')
    t_air = _query_stream(con, dictionary, 'Zone Mean Air Temperature', ZONE, 'C')
    gain_r = _query_stream(con, dictionary, 'Zone Other Equipment Convective Heating Rate', ZONE, 'W')
    has_lights = spec.get('lighting_W', 0.0) > 0
    lights_r = _query_stream(con, dictionary, 'Zone Lights Convective Heating Rate', ZONE, 'W') if has_lights else None
    inf_gain = _query_stream(con, dictionary, 'Zone Infiltration Sensible Heat Gain Energy', ZONE, 'J')
    inf_loss = _query_stream(con, dictionary, 'Zone Infiltration Sensible Heat Loss Energy', ZONE, 'J')
    t_north = _query_stream(con, dictionary, 'Surface Inside Face Temperature', 'North', 'C')
    t_floor = _query_stream(con, dictionary, 'Surface Inside Face Temperature', 'Floor', 'C')
    n_solar = _query_stream(con, dictionary, 'Surface Inside Face Solar Radiation Heat Gain Rate', 'North', 'W')
    n_lw = _query_stream(con, dictionary, 'Surface Inside Face Net Surface Thermal Radiation Heat Gain Rate', 'North', 'W')
    n_cond = _query_stream(con, dictionary, 'Surface Inside Face Conduction Heat Transfer Rate', 'North', 'W')
    active_wins = tuple(_active_windows(spec))
    all_surfs = OPAQUE_SURFACES + active_wins
    surf_conv = {
        s: _query_stream(con, dictionary, 'Surface Inside Face Convection Heat Gain Rate', s, 'W')
        for s in all_surfs
    }

    annual_heat_J = math.fsum(r[3] for r in heat_e)
    annual_cool_J = math.fsum(r[3] for r in cool_e)
    heat_rate_total = [r[3] for r in heat_r]
    cool_rate_total = [r[3] for r in cool_r]
    floors = int(spec.get('floors', 1) or 1)
    if floors >= 2:
        extra_ideals = ['Ottawa Top Ideal Loads']
        if floors >= 3:
            extra_ideals.append('Ottawa Mid Ideal Loads')
        for eid in extra_ideals:
            eh_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Energy', eid, 'J')
            ec_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Energy', eid, 'J')
            eh_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Rate', eid, 'W')
            ec_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Rate', eid, 'W')
            annual_heat_J += math.fsum(r[3] for r in eh_e)
            annual_cool_J += math.fsum(r[3] for r in ec_e)
            heat_rate_total = [heat_rate_total[i] + eh_r[i][3] for i in range(8760)]
            cool_rate_total = [cool_rate_total[i] + ec_r[i][3] for i in range(8760)]
    peak_h_idx = max(range(8760), key=lambda i: heat_rate_total[i])
    peak_c_idx = max(range(8760), key=lambda i: cool_rate_total[i])
    annual = {
        'heating_GJ': annual_heat_J / 1e9,
        'heating_kWh': annual_heat_J / 3.6e6,
        'cooling_GJ': annual_cool_J / 1e9,
        'cooling_kWh': annual_cool_J / 3.6e6,
        'peak_heating_kW': heat_rate_total[peak_h_idx] / 1000.0,
        'peak_heating_time': f'2001-{heat_r[peak_h_idx][0]:02d}-{heat_r[peak_h_idx][1]:02d} {heat_r[peak_h_idx][2]:02d}:00',
        'peak_cooling_kW': cool_rate_total[peak_c_idx] / 1000.0,
        'peak_cooling_time': f'2001-{cool_r[peak_c_idx][0]:02d}-{cool_r[peak_c_idx][1]:02d} {cool_r[peak_c_idx][2]:02d}:00',
    }

    fm, fd = spec['focus_month'], spec['focus_day']
    mult = float(spec.get('floors', 1))
    focus_rows = []
    for idx in range(8760):
        m, d, hr, air_val = t_air[idx]
        if m != fm or d != fd:
            continue
        conv_to_zone = -mult * math.fsum(surf_conv[s][idx][3] for s in all_surfs)
        gain_val = mult * (gain_r[idx][3] + (lights_r[idx][3] if has_lights else 0.0))
        infil_to_zone = mult * (inf_gain[idx][3] - inf_loss[idx][3]) / 3600.0
        hvac_to_zone = heat_r[idx][3] - cool_r[idx][3]
        solar_in = n_solar[idx][3]
        lw_in = n_lw[idx][3]
        conv_to_air = -surf_conv['North'][idx][3]
        cond_into_mass = -n_cond[idx][3]
        north_residual = (solar_in + lw_in) - (conv_to_air + cond_into_mass)
        focus_rows.append({
            'hour': hr,
            'timestamp': f'2001-{m:02d}-{d:02d} {hr:02d}:00',
            'zone_air_C': air_val,
            'north_inside_C': t_north[idx][3],
            'floor_inside_C': t_floor[idx][3],
            'conv_to_zone_W': conv_to_zone,
            'internal_gain_W': gain_val,
            'infiltration_to_zone_W': infil_to_zone,
            'hvac_to_zone_W': hvac_to_zone,
            'zone_balance_sum_W': conv_to_zone + gain_val + infil_to_zone + hvac_to_zone,
            'north_solar_W': solar_in,
            'north_longwave_W': lw_in,
            'north_conv_to_air_W': conv_to_air,
            'north_cond_into_mass_W': cond_into_mass,
            'north_surface_residual_W': north_residual,
        })
    require(len(focus_rows) == 24, f'Expected 24 focus-day hours, got {len(focus_rows)}.')
    daily_MJ = {
        'conv_to_zone_MJ': math.fsum(r['conv_to_zone_W'] for r in focus_rows) * 0.0036,
        'internal_gain_MJ': math.fsum(r['internal_gain_W'] for r in focus_rows) * 0.0036,
        'infiltration_to_zone_MJ': math.fsum(r['infiltration_to_zone_W'] for r in focus_rows) * 0.0036,
        'hvac_to_zone_MJ': math.fsum(r['hvac_to_zone_W'] for r in focus_rows) * 0.0036,
    }
    daily_MJ['balance_sum_MJ'] = math.fsum(daily_MJ.values())
    breakdown = _extract_annual_breakdown(
        con, dictionary, SINGLE_ZONE_ENVELOPE, (ZONE,), ZONE, annual_heat_J, annual_cool_J,
        has_lights=has_lights, active_windows=active_wins, floors=spec.get('floors', 1),
    )
    return {
        'zones': 1,
        'annual': annual,
        'annual_breakdown': breakdown,
        'focus_date': f'2001-{fm:02d}-{fd:02d}',
        'focus_day_hourly': focus_rows,
        'focus_day_integrals_MJ': daily_MJ,
        'max_north_surface_balance_residual_W': max(abs(r['north_surface_residual_W']) for r in focus_rows),
    }


def _extract_two_zone(con, dictionary, spec):
    t_south = _query_stream(con, dictionary, 'Zone Mean Air Temperature', SOUTH_ZONE, 'C')
    t_north = _query_stream(con, dictionary, 'Zone Mean Air Temperature', NORTH_ZONE, 'C')
    s_heat_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Energy', SOUTH_IDEAL, 'J')
    s_cool_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Energy', SOUTH_IDEAL, 'J')
    s_heat_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Rate', SOUTH_IDEAL, 'W')
    s_cool_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Rate', SOUTH_IDEAL, 'W')
    n_heat_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Energy', NORTH_IDEAL, 'J')
    n_cool_e = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Energy', NORTH_IDEAL, 'J')
    n_heat_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Heating Rate', NORTH_IDEAL, 'W')
    n_cool_r = _query_stream(con, dictionary, 'Zone Ideal Loads Zone Sensible Cooling Rate', NORTH_IDEAL, 'W')
    t_part_s = _query_stream(con, dictionary, 'Surface Inside Face Temperature', 'South Partition', 'C')
    t_part_n = _query_stream(con, dictionary, 'Surface Inside Face Temperature', 'North Partition', 'C')
    part_cond = _query_stream(con, dictionary, 'Surface Inside Face Conduction Heat Transfer Rate', 'South Partition', 'W')

    s_heat_J = math.fsum(r[3] for r in s_heat_e)
    s_cool_J = math.fsum(r[3] for r in s_cool_e)
    n_heat_J = math.fsum(r[3] for r in n_heat_e)
    n_cool_J = math.fsum(r[3] for r in n_cool_e)
    tot_heat_J = s_heat_J + n_heat_J
    tot_cool_J = s_cool_J + n_cool_J
    tot_heat_series = [(s_heat_r[i][0], s_heat_r[i][1], s_heat_r[i][2], s_heat_r[i][3] + n_heat_r[i][3]) for i in range(8760)]
    tot_cool_series = [(s_cool_r[i][0], s_cool_r[i][1], s_cool_r[i][2], s_cool_r[i][3] + n_cool_r[i][3]) for i in range(8760)]
    peak_heat = max(tot_heat_series, key=lambda r: r[3])
    peak_cool = max(tot_cool_series, key=lambda r: r[3])

    annual = {
        'heating_GJ': tot_heat_J / 1e9,
        'heating_kWh': tot_heat_J / 3.6e6,
        'cooling_GJ': tot_cool_J / 1e9,
        'cooling_kWh': tot_cool_J / 3.6e6,
        'peak_heating_kW': peak_heat[3] / 1000.0,
        'peak_heating_time': f'2001-{peak_heat[0]:02d}-{peak_heat[1]:02d} {peak_heat[2]:02d}:00',
        'peak_cooling_kW': peak_cool[3] / 1000.0,
        'peak_cooling_time': f'2001-{peak_cool[0]:02d}-{peak_cool[1]:02d} {peak_cool[2]:02d}:00',
        'south_zone': {
            'heating_GJ': s_heat_J / 1e9, 'heating_kWh': s_heat_J / 3.6e6,
            'cooling_GJ': s_cool_J / 1e9, 'cooling_kWh': s_cool_J / 3.6e6,
        },
        'north_hallway': {
            'heating_GJ': n_heat_J / 1e9, 'heating_kWh': n_heat_J / 3.6e6,
            'cooling_GJ': n_cool_J / 1e9, 'cooling_kWh': n_cool_J / 3.6e6,
        },
    }

    fm, fd = spec['focus_month'], spec['focus_day']
    focus_rows = []
    for idx in range(8760):
        m, d, hr, ts = t_south[idx]
        if m != fm or d != fd:
            continue
        tn = t_north[idx][3]
        focus_rows.append({
            'hour': hr,
            'timestamp': f'2001-{m:02d}-{d:02d} {hr:02d}:00',
            'south_zone_C': ts,
            'north_hallway_C': tn,
            'zone_temp_diff_C': ts - tn,
            'south_partition_C': t_part_s[idx][3],
            'north_partition_C': t_part_n[idx][3],
            # Negative of South Partition inside conduction is heat flowing from South Zone into North Hallway.
            'partition_south_to_north_W': -part_cond[idx][3],
            'south_hvac_W': s_heat_r[idx][3] - s_cool_r[idx][3],
            'north_hvac_W': n_heat_r[idx][3] - n_cool_r[idx][3],
        })
    require(len(focus_rows) == 24, f'Expected 24 focus-day hours, got {len(focus_rows)}.')
    max_dt = max(abs(r['zone_temp_diff_C']) for r in focus_rows)
    breakdown = _extract_annual_breakdown(
        con, dictionary, TWO_ZONE_ENVELOPE, (SOUTH_ZONE, NORTH_ZONE), SOUTH_ZONE, tot_heat_J, tot_cool_J,
        has_lights=(spec.get('lighting_W', 0.0) > 0), active_windows=tuple(_active_windows(spec)),
        floors=spec.get('floors', 1),
    )
    return {
        'zones': 2,
        'annual': annual,
        'annual_breakdown': breakdown,
        'focus_date': f'2001-{fm:02d}-{fd:02d}',
        'focus_day_hourly': focus_rows,
        'max_zone_temp_diff_C': max_dt,
    }


def _safe_json(value):
    return json.dumps(value, ensure_ascii=False).replace('</', '<\\/')


def _write_lab_report(review, spec, data):
    payload = _safe_json({'spec': spec, **data})
    html_text = f'''<!doctype html>
<html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>تقرير التحليل السنوي وتفصيل الطاقة — EnergyPlus</title>
<style>
body{{margin:auto;max-width:64rem;padding:2rem 1rem 3rem;background:#f4f6f1;color:#152b2c;font:1rem/1.6 system-ui,sans-serif}}
.header-top{{display:flex;align-items:flex-start;justify-content:space-between;gap:1rem;flex-wrap:wrap}}
.lang-switch{{display:inline-flex;gap:.35rem;flex-shrink:0}}
.lang-switch button{{padding:.38rem .75rem;border:1px solid #0d5a50;border-radius:.4rem;background:#fff;color:#0d5a50;font:inherit;font-weight:600;cursor:pointer}}
.lang-switch button[aria-pressed="true"]{{background:#0d5a50;color:#fff}}
@media print{{.no-print{{display:none !important}} body{{background:#fff;padding:0;max-width:none}} section{{break-inside:avoid}}}}
section{{background:#fff;border:1px solid #cbd9cf;border-radius:.8rem;padding:1.2rem;margin-top:1.1rem}}
.metrics{{display:grid;gap:.85rem;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));margin:.8rem 0}}
.metric{{padding:.65rem .8rem;background:#ecf4ef;border-radius:.5rem}}
.metric strong{{display:block;font-size:1.15rem}}
canvas{{display:block;width:100%;height:auto;background:#fbfdfb;border:1px solid #dce4de;border-radius:.5rem;margin-top:.6rem}}
.legend{{display:flex;flex-wrap:wrap;gap:.9rem;margin:.5rem 0;font-size:.92rem}}
.legend span{{display:inline-flex;align-items:center;gap:.35rem}}
.swatch{{width:14px;height:4px;display:inline-block;border-radius:2px}}
table{{border-collapse:collapse;width:100%;margin:.7rem 0;font-variant-numeric:tabular-nums}}
th,td{{padding:.45rem .6rem;border-bottom:1px solid #dce4de;text-align:start}}
.insight{{padding:.7rem .9rem;background:#eef5f0;border-inline-start:4px solid #0d5a50;border-radius:.4rem;margin:.6rem 0}}
.gain-val{{color:#0d5a50;font-weight:600}}
.loss-val{{color:#b4411b;font-weight:600}}
a{{color:#0d5a50}}
</style>
<div class="header-top">
<div>
<h1 id="heading">تقرير التحليل السنوي وتفصيل الطاقة (8,760 ساعة)</h1>
<p id="sub"></p>
</div>
<div class="lang-switch no-print" role="group" aria-label="Language / اللغة">
<button id="print-btn" type="button">طباعة / PDF</button>
<button id="lang-ar" type="button" aria-pressed="true">العربية</button>
<button id="lang-en" type="button" aria-pressed="false">English</button>
</div>
</div>
<section>
<h2 id="annual-h">ملخص الأحمال السنوية</h2>
<div id="annual-metrics" class="metrics"></div>
<table id="zone-breakdown" hidden></table>
</section>
<section id="breakdown-sec" hidden>
<h2 id="bd-h">أين تذهب الطاقة؟ — تفصيل الفقد الحراري السنوي</h2>
<p id="bd-insight" class="insight"></p>
<canvas id="chart-breakdown" width="880" height="245"></canvas>
<table id="table-breakdown"></table>
<p id="bd-note"></p>
</section>
<section id="sbc-sec" hidden>
<h2 id="sbc-h">فحص كود البناء السعودي (SBC 601 / 602)</h2>
<p id="sbc-summary" class="insight"></p>
<table id="table-sbc"></table>
</section>
<section>
<h2 id="sec1-h"></h2>
<div id="legend-1" class="legend"></div>
<canvas id="chart-1" width="880" height="270"></canvas>
<p id="note-1"></p>
</section>
<section>
<h2 id="sec2-h"></h2>
<div id="legend-2" class="legend"></div>
<canvas id="chart-2" width="880" height="290"></canvas>
<table id="table-2"></table>
</section>
<section>
<h2 id="sec3-h"></h2>
<div id="legend-3" class="legend"></div>
<canvas id="chart-3" width="880" height="290"></canvas>
<p id="note-3"></p>
</section>
<section>
<h2 id="files-h">الملفات المرفقة</h2>
<p><a id="l-idf" href="cases/chapter2/model.idf">نموذج IDF</a> · <a id="l-csv" href="focus_day_hourly.csv">بيانات يوم المعاينة CSV</a> · <a id="l-json" href="annual_summary.json">الملخص السنوي JSON</a></p>
</section>
<script>
'use strict';
const D = {payload};
const STORAGE_KEY = 'cec_lang';
const COLORS = ['#0d5a50', '#c05621', '#2563eb', '#9333ea'];
const COPY = {{
  ar: {{
    dir: 'rtl', title: 'تقرير التحليل السنوي وتفصيل الطاقة — EnergyPlus',
    heading1: 'تقرير التحليل السنوي وتفصيل الطاقة (نموذج مكافئ — منطقة واحدة)',
    heading2: 'تقرير التحليل السنوي وتفصيل الطاقة (نمط منطقتين حراريتين + جدار فاصل)',
    sub1: (s, d) => 'الأبعاد ' + s.length_m + '×' + s.width_m + '×' + s.height_m + ' م (' + (s.floors || 1) + ' طابق) · نافذة جنوبية ' + s.window_width_m + '×' + s.window_height_m + ' م · تسرب ' + s.infiltration_ach + ' ac/h · الطقس: ' + (D.weather?.display_name || '') + ' · يوم المعاينة: ' + d,
    sub2: (s, d) => 'منطقة جنوبية (' + (s.width_m - s.hallway_depth_m).toFixed(2) + ' م) + ممر شمالي (' + s.hallway_depth_m + ' م) · جدار فاصل ' + s.partition_thickness_mm + ' مم · الطقس: ' + (D.weather?.display_name || '') + ' · يوم المعاينة: ' + d,
    annualH1: 'ملخص الأحمال الحرارية السنوية (8,760 ساعة)',
    annualH2: 'ملخص الأحمال الحرارية السنوية وتوزيع المنطقتين',
    heatAnnual: 'حمل التدفئة السنوي', coolAnnual: 'حمل التبريد السنوي',
    peakHeat: 'ذروة التدفئة', peakCool: 'ذروة التبريد',
    zoneCol: 'المنطقة الحرارية', southName: 'المنطقة الجنوبية (النوافذ والأحمال الداخلية)', northName: 'الممر الشمالي',
    ex2aH: 'درجات حرارة الهواء والأسطح الداخلية خلال يوم المعاينة (°م)',
    s2a: ['هواء المنطقة (T_zone)', 'السطح الداخلي للجدار الشمالي', 'السطح الداخلي للأرضية'],
    ex2bH: 'معدلات انتقال الحرارة لهواء المنطقة (واط) والتكامل اليومي (MJ)',
    s2b: ['الحمل من الأسطح الداخلية', 'الكسب الحراري الداخلي', 'التسرب الهوائي', 'نظام التكييف HVAC'],
    colTerm: 'مركّبة انتقال الحرارة', colMJ: 'التكامل اليومي (MJ)',
    sumRow: 'مجموع التوازن الحراري اليومي (حفظ الطاقة)',
    ex2cH: 'ميزان الطاقة على السطح الداخلي للجدار الشمالي (واط)',
    s2c: ['الإشعاع الشمسي الممتص', 'صافي الإشعاع طويل الموجة', 'الحمل إلى هواء المنطقة', 'التوصيل داخل كتلة الجدار'],
    res2c: v => 'أكبر فرق في توازن سطح الجدار الشمالي خلال اليوم: ' + v.toFixed(4) + ' واط.',
    ex2e1H: 'مقارنة درجة حرارة هواء المنطقتين خلال يوم المعاينة (°م)',
    s2e1: ['هواء المنطقة الجنوبية', 'هواء الممر الشمالي'],
    note2e1: v => 'أكبر فرق درجة حرارة بين المنطقتين خلال اليوم: ' + v.toFixed(3) + ' °م.',
    ex2e2H: 'معدلات التكييف HVAC لكل منطقة خلال يوم المعاينة (واط)',
    s2e2: ['HVAC المنطقة الجنوبية (+ تدفئة / - تبريد)', 'HVAC الممر الشمالي (+ تدفئة / - تبريد)'],
    ex2e3H: 'حرارة وجهَي الجدار الفاصل الجبسي وانتقال الحرارة عبره',
    s2e3: ['وجه الجدار الفاصل (الجنوبي) °م', 'وجه الجدار الفاصل (الشمالي) °م'],
    note2e3: v => 'أقصى انتقال حرارة بالتوصيل عبر الجدار الفاصل من الجنوب إلى الشمال: ' + v.toFixed(2) + ' واط.',
    bdH: 'أين تذهب الطاقة؟ — تفصيل الفقد والكسب الحراري السنوي (GJ)',
    bdHCool: 'من أين يأتي حمل التبريد؟ — تفصيل مصادر الكسب الحراري السنوي (GJ)',
    bdLabels: {{
      floor: 'الأرضية (توصيل عبر الغلاف)',
      walls: 'الجدران الخارجية (توصيل)',
      infiltration: 'تسرب الهواء الخارجي',
      roof: 'السقف (توصيل)',
      window_thermal: 'النافذة (التوصيل والإشعاع الحراري)',
      window_solar: 'الإشعاع الشمسي عبر النافذة',
      internal_gain: 'الأحمال الداخلية (أجهزة وإضاءة)'
    }},
    bdInsight: (name, pct, gj, winNet) => 'أكبر مسار للفقد الحراري هو «' + name + '» بنسبة ' + pct.toFixed(1) + '% (' + gj.toFixed(3) + ' GJ/سنة). صافي أثر النافذة الجنوبية بعد احتساب الكسب الشمسي: ' + (winNet >= 0 ? '+' : '') + winNet.toFixed(3) + ' GJ/سنة.',
    bdInsightCool: (name, pct, gj, winNet) => 'المناخ يغلب عليه التبريد — أكبر مصدر لحمل التبريد السنوي هو «' + name + '» بنسبة ' + pct.toFixed(1) + '% (' + gj.toFixed(3) + ' GJ/سنة). صافي أثر النافذة الجنوبية: +' + winNet.toFixed(3) + ' GJ/سنة.',
    bdCols: ['المسار الحراري', 'صافي الطاقة السنوية (GJ)', 'المكافئ (kWh)', 'التصنيف'],
    bdGain: 'كسب حراري (+)', bdLoss: 'فقد / إزالة حرارية (-)',
    bdRows: {{
      hvac_heating: 'تدفئة نظام التكييف (HVAC Heating)',
      window_solar: 'الكسب الشمسي النافذ عبر الزجاج',
      internal_gain: 'الكسب الحراري الداخلي (الأجهزة/الإشغال)',
      floor: 'الفقد عبر الأرضية',
      walls: 'الفقد عبر الجدران الخارجية',
      infiltration: 'الفقد عبر تسرب الهواء',
      roof: 'الفقد عبر السقف',
      window_thermal: 'الفقد الحراري للنافذة (بدون الشمس النافذ)',
      hvac_cooling: 'التبريد المزال بواسطة التكييف (HVAC Cooling)'
    }},
    bdNote: (tot, res) => 'إجمالي فقد الغلاف وتسرب الهواء السنوي: ' + tot.toFixed(3) + ' GJ · فحص حفظ الطاقة السنوي (Σ كسب − Σ فقد على 8,760 ساعة): ' + res.toFixed(4) + ' GJ.',
    filesH: 'الملفات المرفقة', links: ['نموذج IDF', 'بيانات يوم المعاينة CSV', 'الملخص السنوي JSON']
  }},
  en: {{
    dir: 'ltr', title: 'Annual Energy & Thermal Breakdown Report — EnergyPlus',
    heading1: 'Annual Energy & Thermal Breakdown Report (Equivalent Single-Zone Model)',
    heading2: 'Annual Energy & Thermal Breakdown Report (Two-Zone Partition Mode)',
    sub1: (s, d) => 'Dimensions ' + s.length_m + '×' + s.width_m + '×' + s.height_m + ' m (' + (s.floors || 1) + 'F) · South window ' + s.window_width_m + '×' + s.window_height_m + ' m · Infiltration ' + s.infiltration_ach + ' ac/h · Weather: ' + (D.weather?.display_name || '') + ' · Focus day: ' + d,
    sub2: (s, d) => 'South Zone (' + (s.width_m - s.hallway_depth_m).toFixed(2) + ' m) + North Hallway (' + s.hallway_depth_m + ' m) · ' + s.partition_thickness_mm + ' mm partition · Weather: ' + (D.weather?.display_name || '') + ' · Focus day: ' + d,
    annualH1: 'Annual Thermal Heating & Cooling Summary (8,760 hrs)',
    annualH2: 'Annual Total & Per-Zone Heating/Cooling Summary (Two-Zone Mode)',
    heatAnnual: 'Annual Heating Load', coolAnnual: 'Annual Cooling Load',
    peakHeat: 'Peak Heating Load', peakCool: 'Peak Cooling Load',
    zoneCol: 'Thermal Zone', southName: 'South Zone (glazing + internal gains)', northName: 'North Hallway',
    ex2aH: 'Zone Air & Interior Surface Temperatures on Focus Day (°C)',
    s2a: ['Zone Air Temperature', 'North Wall Inside Surface', 'Floor Inside Surface'],
    ex2bH: 'Zone Air Heat Transfer Rates (W) & Daily Integrals (MJ)',
    s2b: ['Convection from internal surfaces', 'Internal heat sources', 'Air infiltration', 'HVAC system'],
    colTerm: 'Energy Transfer Term', colMJ: 'Daily Integral (MJ)',
    sumRow: 'Sum of Daily Zone Air Transfers (Energy Conservation)',
    ex2cH: 'North Wall Internal Surface Energy Balance (W)',
    s2c: ['Absorbed solar radiation', 'Net longwave radiation', 'Convection to zone air', 'Conduction into wall mass'],
    res2c: v => 'Max hourly North wall surface balance residual: ' + v.toFixed(4) + ' W.',
    ex2e1H: 'Two-Zone Air Temperature Comparison on Focus Day (°C)',
    s2e1: ['South Zone Air Temperature', 'North Hallway Air Temperature'],
    note2e1: v => 'Maximum air temperature difference between the two zones on focus day: ' + v.toFixed(3) + ' °C.',
    ex2e2H: 'Per-Zone HVAC Heat Transfer Rates on Focus Day (W)',
    s2e2: ['South Zone HVAC (+heating / -cooling)', 'North Hallway HVAC (+heating / -cooling)'],
    ex2e3H: 'Internal Gypsum Partition Wall Surface Temperatures (°C)',
    s2e3: ['South Partition Face (°C)', 'North Partition Face (°C)'],
    note2e3: v => 'Peak conductive heat flow across gypsum partition (South -> North): ' + v.toFixed(2) + ' W.',
    bdH: 'Where Does the Energy Go? — Annual Heat-Loss & Balance Breakdown (GJ)',
    bdHCool: 'Where Does the Cooling Load Come From? — Annual Heat-Gain Drivers (GJ)',
    bdLabels: {{
      floor: 'Floor (Envelope Conduction)',
      walls: 'Exterior Walls (Conduction)',
      infiltration: 'Outdoor Air Infiltration',
      roof: 'Roof (Conduction)',
      window_thermal: 'Window Thermal (Conduction & IR)',
      window_solar: 'Window Transmitted Solar Gain',
      internal_gain: 'Internal Gains (Equip & Lights)'
    }},
    bdInsight: (name, pct, gj, winNet) => 'Largest heat-loss pathway: ' + name + ' at ' + pct.toFixed(1) + '% (' + gj.toFixed(3) + ' GJ/yr). Net annual South window contribution including solar gain: ' + (winNet >= 0 ? '+' : '') + winNet.toFixed(3) + ' GJ/yr.',
    bdInsightCool: (name, pct, gj, winNet) => 'Cooling-dominated climate — largest annual heat-gain driver: ' + name + ' at ' + pct.toFixed(1) + '% (' + gj.toFixed(3) + ' GJ/yr). Net annual South window gain: +' + winNet.toFixed(3) + ' GJ/yr.',
    bdCols: ['Energy Pathway', 'Annual Net Energy (GJ)', 'Equivalent (kWh)', 'Role'],
    bdGain: 'Heat Gain (+)', bdLoss: 'Heat Loss / Removal (-)',
    bdRows: {{
      hvac_heating: 'HVAC Heating Delivered',
      window_solar: 'Transmitted Solar Gain (South Window)',
      internal_gain: 'Internal Sensible Heat Gain',
      floor: 'Floor Conduction Loss',
      walls: 'Exterior Walls Conduction Loss',
      infiltration: 'Air Infiltration Loss',
      roof: 'Roof Conduction Loss',
      window_thermal: 'Window Thermal Exchange (excl. transmitted solar)',
      hvac_cooling: 'HVAC Cooling Removed'
    }},
    bdNote: (tot, res) => 'Total envelope + infiltration annual loss: ' + tot.toFixed(3) + ' GJ · Whole-building annual conservation residual (8,760 h): ' + res.toFixed(4) + ' GJ.',
    filesH: 'Files', links: ['Model IDF', 'Focus Day Hourly CSV', 'Annual Summary JSON']
  }}
}};

const BD_COLORS = {{floor: '#c05621', walls: '#0d5a50', infiltration: '#2563eb', roof: '#7c3aed', window_thermal: '#d97706', window_solar: '#e11d48', internal_gain: '#0891b2'}};

function plotBreakdown(canvasId, items, labels) {{
  const canvas = document.getElementById(canvasId);
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const maxVal = Math.max(0.01, ...items.map(x => x.loss_GJ));
  const L = 240, R = 175, T = 18, rowH = 42;
  const W = canvas.width - L - R;
  ctx.font = '13px system-ui';
  items.forEach((item, idx) => {{
    const y = T + idx * rowH;
    const barW = Math.max(4, W * (item.loss_GJ / maxVal));
    ctx.fillStyle = '#152b2c';
    ctx.textAlign = 'right';
    ctx.fillText(labels[item.key] || item.key, L - 12, y + 20);
    ctx.fillStyle = '#edf3ef';
    ctx.fillRect(L, y + 4, W, 24);
    ctx.fillStyle = BD_COLORS[item.key] || '#0d5a50';
    ctx.fillRect(L, y + 4, barW, 24);
    ctx.fillStyle = '#152b2c';
    ctx.textAlign = 'left';
    ctx.fillText(item.loss_GJ.toFixed(3) + ' GJ (' + item.share_pct.toFixed(1) + '%)', L + W + 10, y + 20);
  }});
}}

function plot(canvasId, legendId, series, unit) {{
  const legend = document.getElementById(legendId);
  legend.replaceChildren();
  series.forEach((s, idx) => {{
    const item = document.createElement('span');
    const sw = document.createElement('i');
    sw.className = 'swatch';
    sw.style.background = COLORS[idx % COLORS.length];
    item.append(sw, s.label);
    legend.append(item);
  }});
  const canvas = document.getElementById(canvasId);
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const allVals = series.flatMap(s => s.values);
  let ymin = Math.min(...allVals), ymax = Math.max(...allVals);
  if (Math.abs(ymax - ymin) < 1e-6) {{ ymin -= 1; ymax += 1; }}
  const pad = (ymax - ymin) * 0.1;
  ymin -= pad; ymax += pad;
  const L = 74, R = 24, T = 20, B = 36;
  const W = canvas.width - L - R, H = canvas.height - T - B;
  const xOf = i => L + W * i / 23;
  const yOf = v => T + H * (ymax - v) / (ymax - ymin);
  ctx.font = '13px system-ui';
  ctx.strokeStyle = '#dce4de';
  ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {{
    const val = ymin + (ymax - ymin) * k / 4;
    const y = yOf(val);
    ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(L + W, y); ctx.stroke();
    ctx.fillStyle = '#475b56';
    ctx.textAlign = 'right';
    ctx.fillText(val.toFixed(1) + ' ' + unit, L - 8, y + 4);
  }}
  if (ymin < 0 && ymax > 0) {{
    const y0 = yOf(0);
    ctx.strokeStyle = '#6c807a';
    ctx.beginPath(); ctx.moveTo(L, y0); ctx.lineTo(L + W, y0); ctx.stroke();
  }}
  ctx.fillStyle = '#475b56';
  ctx.textAlign = 'center';
  for (let h = 1; h <= 24; h += 3) {{
    ctx.fillText(h + ':00', xOf(h - 1), canvas.height - 12);
  }}
  series.forEach((s, idx) => {{
    ctx.strokeStyle = COLORS[idx % COLORS.length];
    ctx.lineWidth = 2.2;
    ctx.beginPath();
    s.values.forEach((v, i) => {{
      const x = xOf(i), y = yOf(v);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }});
    ctx.stroke();
  }});
}}

function applyLang(lang) {{
  const code = lang === 'en' ? 'en' : 'ar';
  try {{ localStorage.setItem(STORAGE_KEY, code); }} catch {{}}
  const c = COPY[code];
  const two = D.zones === 2;
  document.documentElement.lang = code;
  document.documentElement.dir = c.dir;
  document.title = c.title;
  document.getElementById('lang-ar').setAttribute('aria-pressed', String(code === 'ar'));
  document.getElementById('lang-en').setAttribute('aria-pressed', String(code === 'en'));
  document.getElementById('print-btn').textContent = code === 'ar' ? 'طباعة / حفظ PDF' : 'Print / Save PDF';
  document.getElementById('heading').textContent = two ? c.heading2 : c.heading1;
  const wCity = D.weather ? ' · ' + D.weather.display_name : '';
  document.getElementById('sub').textContent = (two ? c.sub2(D.spec, D.focus_date) : c.sub1(D.spec, D.focus_date)) + wCity;
  document.getElementById('annual-h').textContent = two ? c.annualH2 : c.annualH1;
  const a = D.annual;
  const cards = document.getElementById('annual-metrics');
  cards.replaceChildren();
  for (const [label, val] of [
    [c.heatAnnual, a.heating_GJ.toFixed(3) + ' GJ (' + a.heating_kWh.toFixed(1) + ' kWh)'],
    [c.coolAnnual, a.cooling_GJ.toFixed(3) + ' GJ (' + a.cooling_kWh.toFixed(1) + ' kWh)'],
    [c.peakHeat, a.peak_heating_kW.toFixed(3) + ' kW @ ' + a.peak_heating_time],
    [c.peakCool, a.peak_cooling_kW.toFixed(3) + ' kW @ ' + a.peak_cooling_time]
  ]) {{
    const div = document.createElement('div');
    div.className = 'metric';
    div.textContent = label;
    const st = document.createElement('strong');
    st.textContent = val;
    div.append(st);
    cards.append(div);
  }}
  const zb = document.getElementById('zone-breakdown');
  zb.replaceChildren();
  zb.hidden = !two;
  if (two) {{
    const trH = document.createElement('tr');
    for (const h of [c.zoneCol, c.heatAnnual, c.coolAnnual]) {{ const th = document.createElement('th'); th.textContent = h; trH.append(th); }}
    zb.append(trH);
    for (const [label, zdata] of [[c.southName, a.south_zone], [c.northName, a.north_hallway]]) {{
      const tr = document.createElement('tr');
      for (const txt of [
        label,
        zdata.heating_GJ.toFixed(3) + ' GJ (' + zdata.heating_kWh.toFixed(1) + ' kWh)',
        zdata.cooling_GJ.toFixed(3) + ' GJ (' + zdata.cooling_kWh.toFixed(1) + ' kWh)'
      ]) {{ const td = document.createElement('td'); td.textContent = txt; tr.append(td); }}
      zb.append(tr);
    }}
  }}
  const bdSec = document.getElementById('breakdown-sec');
  const bd = D.annual_breakdown;
  bdSec.hidden = !bd;
  if (bd) {{
    const isCoolDom = bd.dominant_mode === 'cooling';
    document.getElementById('bd-h').textContent = isCoolDom ? c.bdHCool : c.bdH;
    const topName = c.bdLabels[bd.top_loss_key] || bd.top_loss_key;
    document.getElementById('bd-insight').textContent = (isCoolDom ? c.bdInsightCool : c.bdInsight)(topName, bd.top_loss_share_pct, bd.top_loss_GJ, bd.totals_GJ.window_net_GJ);
    const chBd = document.getElementById('chart-breakdown');
    chBd.height = Math.max(245, 36 + bd.loss_components.length * 42);
    plotBreakdown('chart-breakdown', bd.loss_components, c.bdLabels);
    const tblBd = document.getElementById('table-breakdown');
    tblBd.replaceChildren();
    const trH = document.createElement('tr');
    for (const h of c.bdCols) {{ const th = document.createElement('th'); th.textContent = h; trH.append(th); }}
    tblBd.append(trH);
    const tGJ = bd.totals_GJ;
    const rowsData = [
      [c.bdRows.hvac_heating, tGJ.hvac_heating_GJ],
      [c.bdRows.window_solar, tGJ.window_solar_GJ],
      [c.bdRows.internal_gain, tGJ.internal_gain_GJ],
      [c.bdRows.floor, tGJ.floor_net_GJ],
      [c.bdRows.walls, tGJ.walls_net_GJ],
      [c.bdRows.infiltration, tGJ.infiltration_net_GJ],
      [c.bdRows.roof, tGJ.roof_net_GJ],
      [c.bdRows.window_thermal, tGJ.window_thermal_GJ],
      [c.bdRows.hvac_cooling, -tGJ.hvac_cooling_GJ]
    ];
    for (const [label, gj] of rowsData) {{
      const tr = document.createElement('tr');
      const kwh = gj * 1000.0 / 3.6;
      const isGain = gj >= 0;
      const td1 = document.createElement('td'); td1.textContent = label;
      const td2 = document.createElement('td'); td2.className = isGain ? 'gain-val' : 'loss-val'; td2.textContent = (gj >= 0 ? '+' : '') + gj.toFixed(3) + ' GJ';
      const td3 = document.createElement('td'); td3.textContent = (kwh >= 0 ? '+' : '') + kwh.toFixed(1) + ' kWh';
      const td4 = document.createElement('td'); td4.textContent = isGain ? c.bdGain : c.bdLoss;
      tr.append(td1, td2, td3, td4);
      tblBd.append(tr);
    }}
    document.getElementById('bd-note').textContent = c.bdNote(tGJ.total_envelope_infiltration_loss_GJ, tGJ.balance_residual_GJ);
  }}
  const rows = D.focus_day_hourly;
  const tbl2 = document.getElementById('table-2');
  tbl2.replaceChildren();
  if (!two) {{
    document.getElementById('sec1-h').textContent = c.ex2aH;
    plot('chart-1', 'legend-1', [
      {{label: c.s2a[0], values: rows.map(r => r.zone_air_C)}},
      {{label: c.s2a[1], values: rows.map(r => r.north_inside_C)}},
      {{label: c.s2a[2], values: rows.map(r => r.floor_inside_C)}}
    ], '°C');
    document.getElementById('note-1').textContent = '';
    document.getElementById('sec2-h').textContent = c.ex2bH;
    plot('chart-2', 'legend-2', [
      {{label: c.s2b[0], values: rows.map(r => r.conv_to_zone_W)}},
      {{label: c.s2b[1], values: rows.map(r => r.internal_gain_W)}},
      {{label: c.s2b[2], values: rows.map(r => r.infiltration_to_zone_W)}},
      {{label: c.s2b[3], values: rows.map(r => r.hvac_to_zone_W)}}
    ], 'W');
    const m = D.focus_day_integrals_MJ;
    const trH = document.createElement('tr');
    for (const h of [c.colTerm, c.colMJ]) {{ const th = document.createElement('th'); th.textContent = h; trH.append(th); }}
    tbl2.append(trH);
    for (const [name, val] of [
      [c.s2b[0], m.conv_to_zone_MJ],
      [c.s2b[1], m.internal_gain_MJ],
      [c.s2b[2], m.infiltration_to_zone_MJ],
      [c.s2b[3], m.hvac_to_zone_MJ],
      [c.sumRow, m.balance_sum_MJ]
    ]) {{
      const tr = document.createElement('tr');
      const td1 = document.createElement('td'); td1.textContent = name;
      const td2 = document.createElement('td'); td2.textContent = val.toFixed(4) + ' MJ';
      tr.append(td1, td2);
      tbl2.append(tr);
    }}
    document.getElementById('sec3-h').textContent = c.ex2cH;
    plot('chart-3', 'legend-3', [
      {{label: c.s2c[0], values: rows.map(r => r.north_solar_W)}},
      {{label: c.s2c[1], values: rows.map(r => r.north_longwave_W)}},
      {{label: c.s2c[2], values: rows.map(r => r.north_conv_to_air_W)}},
      {{label: c.s2c[3], values: rows.map(r => r.north_cond_into_mass_W)}}
    ], 'W');
    document.getElementById('note-3').textContent = c.res2c(D.max_north_surface_balance_residual_W);
  }} else {{
    document.getElementById('sec1-h').textContent = c.ex2e1H;
    plot('chart-1', 'legend-1', [
      {{label: c.s2e1[0], values: rows.map(r => r.south_zone_C)}},
      {{label: c.s2e1[1], values: rows.map(r => r.north_hallway_C)}}
    ], '°C');
    document.getElementById('note-1').textContent = c.note2e1(D.max_zone_temp_diff_C);
    document.getElementById('sec2-h').textContent = c.ex2e2H;
    plot('chart-2', 'legend-2', [
      {{label: c.s2e2[0], values: rows.map(r => r.south_hvac_W)}},
      {{label: c.s2e2[1], values: rows.map(r => r.north_hvac_W)}}
    ], 'W');
    document.getElementById('sec3-h').textContent = c.ex2e3H;
    plot('chart-3', 'legend-3', [
      {{label: c.s2e3[0], values: rows.map(r => r.south_partition_C)}},
      {{label: c.s2e3[1], values: rows.map(r => r.north_partition_C)}}
    ], '°C');
    const peakFlow = Math.max(...rows.map(r => Math.abs(r.partition_south_to_north_W)));
    document.getElementById('note-3').textContent = c.note2e3(peakFlow);
  }}
  document.getElementById('files-h').textContent = c.filesH;
  const sbcSec = document.getElementById('sbc-sec');
  if (D.sbc_compliance && sbcSec) {{
    sbcSec.hidden = false;
    const s = D.sbc_compliance;
    const isAr = lang === 'ar';
    document.getElementById('sbc-h').textContent = (isAr ? s.title_ar : s.title_en) + ' — ' + (isAr ? s.climate_zone_ar : s.climate_zone_en);
    const sumEl = document.getElementById('sbc-summary');
    sumEl.textContent = isAr ? s.summary_ar : s.summary_en;
    sumEl.style.borderInlineStartColor = s.overall_pass ? '#0d5a50' : '#b4411b';
    const tblS = document.getElementById('table-sbc');
    tblS.replaceChildren();
    const trS = document.createElement('tr');
    for (const h of (isAr ? ['العنصر', 'قيمة مبناك', 'الحد الأقصى في الكود', 'الحالة'] : ['Component', 'Your Building', 'SBC Max Limit', 'Status'])) {{
      const th = document.createElement('th'); th.textContent = h; trS.append(th);
    }}
    tblS.append(trS);
    for (const chk of s.checks || []) {{
      const tr = document.createElement('tr');
      const u = chk.unit ? ' ' + chk.unit : '';
      const vals = [isAr ? chk.label_ar : chk.label_en, chk.actual + u, '≤ ' + chk.limit + u, chk.passed ? (isAr ? 'مطابق ✓' : 'Pass ✓') : (isAr ? 'تجاوز ✗' : 'Exceeds ✗')];
      vals.forEach((v, idx) => {{
        const td = document.createElement('td');
        td.textContent = v;
        if (idx === 3) td.className = chk.passed ? 'gain-val' : 'loss-val';
        tr.append(td);
      }});
      tblS.append(tr);
    }}
  }}
  document.getElementById('l-idf').textContent = c.links[0];
  document.getElementById('l-csv').textContent = c.links[1];
  document.getElementById('l-json').textContent = c.links[2];
}}

let saved = 'ar';
try {{ const v = localStorage.getItem(STORAGE_KEY); if (v === 'en' || v === 'ar') saved = v; }} catch {{}}
document.getElementById('print-btn').addEventListener('click', () => window.print());
document.getElementById('lang-ar').addEventListener('click', () => applyLang('ar'));
document.getElementById('lang-en').addEventListener('click', () => applyLang('en'));
applyLang(saved);
</script>
</html>'''
    (review / 'chapter2_report.html').write_text(html_text, encoding='utf-8')


def run_chapter2_lab(package, review, run, payload, config, weather_path=None, weather_meta=None):
    wmeta = weather_meta or default_ottawa_weather(package)
    idf_text, spec = generate_lab_idf(package, payload, weather_meta=wmeta)
    identity = read(package / 'data/engine_identity.json')
    engine, idd = verify_engine_paths(config, identity)
    if weather_path is None:
        weather = package / 'data/Ottawa_CWEC_2016.epw'
        require(sha(weather) == identity['weather_sha256'], 'Installed weather identity changed.')
    else:
        weather = Path(weather_path)
        require(weather.is_file() and sha(weather) == wmeta['sha256'], 'Uploaded weather file changed or missing.')
    work = run / 'chapter2'
    inp, out = work / 'input', work / 'output'
    inp.mkdir(parents=True)
    out.mkdir()
    diag = review / 'cases' / 'chapter2'
    diag.mkdir(parents=True)
    model = inp / 'model.idf'
    model.write_text(idf_text, encoding='utf-8', newline='\n')
    shutil.copyfile(model, diag / 'model.idf')
    local_weather = inp / weather.name
    shutil.copyfile(weather, local_weather)
    command = [str(engine), '-i', str(idd), '-w', str(local_weather), '-d', str(out), str(model)]
    try:
        run_monitored(command, inp, out, diag, config, platform_resources())
    finally:
        for filename in LOGS:
            if (out / filename).is_file():
                shutil.copyfile(out / filename, diag / filename)
    errors = (diag / 'eplusout.err').read_text(encoding='utf-8', errors='replace')
    counts = error_counts(errors)
    require(not (counts['severe_message_markers'] or counts['fatal_message_markers']),
            'Severe or fatal EnergyPlus diagnostics in Chapter 2 simulation.')
    require('Completed Successfully' in (diag / 'eplusout.end').read_text(encoding='utf-8', errors='replace'),
            'Normal EnergyPlus end marker missing.')
    extracted = extract_lab_sql(out / 'eplusout.sql', config, spec)
    extracted['weather'] = wmeta
    extracted['sbc_compliance'] = evaluate_sbc_compliance(spec, weather_meta=wmeta)
    with (review / 'focus_day_hourly.csv').open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(extracted['focus_day_hourly'][0]))
        writer.writeheader()
        writer.writerows(extracted['focus_day_hourly'])
    summary = {
        'status': 'workflow_completed',
        'spec': spec,
        'weather': wmeta,
        'engine_message_counts': counts,
        **extracted,
    }
    dump(review / 'annual_summary.json', summary)
    _write_lab_report(review, spec, extracted)
    return summary

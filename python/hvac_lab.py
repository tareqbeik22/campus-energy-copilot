"""HVAC Systems Comparison Lab (In Class Assignment 3) on the Exercise 1 Base Case.

Builds and simulates three EnergyPlus 24.1.0 HVAC configurations on the Exercise 1
thermal-mass building (Beausoleil-Morrison Tables 1.3-1.5, Ottawa CWEC 2016):
  1. Ideal Loads (ZoneHVAC:IdealLoadsAirSystem)
  2. Packaged Rooftop VAV with Reheat (AirLoopHVAC + 2-Speed DX + Gas Heating/Reheat + VAV Fan)
  3. 1-Speed DX Cooling Coil with Diffuser (AirLoopHVAC + 1-Speed DX + CV Fan + Direct Air Diffuser)

Extracts the 14x4 End Uses table from eplustbl.htm / SQL TabularDataWithStrings,
exports hourly cooling-coil inlet/outlet and zone air node temperatures for
June 21-27 and December 21-27, and evaluates thermostat setpoint compliance.
"""

import csv
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time

from chapter2_lab import (
    IDEAL,
    ZONE,
    _render_detailed_glazing_idf,
    _validate_glazing_layers,
    _validate_layer_list,
)
from building_profiles import (
    VALID_SCHEDULE_PROFILES,
    evaluate_sbc_compliance,
    overhang_idf,
    schedule_compact_idf,
)
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from simulate_box import LOGS, read
from weather_epw import default_ottawa_weather
from runtime_resources import platform_resources, verify_engine_paths

HVAC_SYSTEMS = ('ideal', 'packaged_vav', 'single_speed_dx')

END_USE_ROWS = (
    'Heating',
    'Cooling',
    'Interior Lighting',
    'Exterior Lighting',
    'Interior Equipment',
    'Exterior Equipment',
    'Fans',
    'Pumps',
    'Heat Rejection',
    'Humidification',
    'Heat Recovery',
    'Water Systems',
    'Refrigeration',
    'Generators',
)

END_USE_COLS = (
    'Electricity',
    'Natural Gas',
    'District Cooling',
    'District Heating',
)

HVAC_DEFAULTS = {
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
    'north_axis_deg': 0.0,
    'overhang_depth_m': 0.0,
    'overhang_height_above_m': 0.0,
    'overhang_left_ext_m': 0.15,
    'overhang_right_ext_m': 0.15,
    'floors': 1,
    'length_m': 12.2,
    'width_m': 6.1,
    'height_m': 2.7,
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
    'timesteps_per_hour': 4,
}

HVAC_LIMITS = {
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

VALID_TIMESTEPS = (1, 2, 4, 6, 10, 12)


def validate_hvac_spec(payload):
    require(isinstance(payload, dict), 'Provide an HVAC comparison specification object.')
    extra = set(payload) - set(HVAC_DEFAULTS)
    require(not extra, f'Unsupported fields: {", ".join(sorted(extra))}.')
    merged = {**HVAC_DEFAULTS, **payload}
    spec = {}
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
    for key, (low, high) in HVAC_LIMITS.items():
        v = merged[key]
        require(type(v) in (int, float) and math.isfinite(v) and low <= v <= high,
                f'{key} must be a finite number in [{low}, {high}].')
        spec[key] = float(v)
    tph = merged['timesteps_per_hour']
    require(type(tph) is int and tph in VALID_TIMESTEPS,
            f'timesteps_per_hour must be one of {list(VALID_TIMESTEPS)}.')
    spec['timesteps_per_hour'] = tph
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
    if spec['window_width_m'] > 0:
        require(0.3 <= spec['window_width_m'] <= spec['length_m'] - 0.2,
                'Window width must be 0 or between 0.3 m and room length - 0.2 m.')
    for side_key in ('east_window_width_m', 'west_window_width_m'):
        if spec[side_key] > 0:
            require(0.3 <= spec[side_key] <= spec['width_m'] - 0.2,
                    f'{side_key} must be 0 or between 0.3 m and {spec["width_m"] - 0.2:.2f} m.')
    if spec['north_window_width_m'] > 0:
        require(0.3 <= spec['north_window_width_m'] <= spec['length_m'] - 0.2,
                f'north_window_width_m must be 0 or between 0.3 m and {spec["length_m"] - 0.2:.2f} m.')
    require(spec['window_sill_m'] + spec['window_height_m'] <= spec['height_m'] - 0.1,
            'Window sill + height must fit at least 0.1 m below ceiling height.')
    require(spec['cooling_setpoint_C'] >= spec['heating_setpoint_C'],
            'Cooling setpoint must be greater than or equal to heating setpoint.')
    return spec


def _envelope_materials_idf(spec):
    glazing_block = (
        _render_detailed_glazing_idf(spec['glazing_layers'])
        if spec.get('glazing_layers') else
        f"WindowMaterial:SimpleGlazingSystem,\n  Base Case Glazing,\n  {spec['window_U_W_m2K']},\n  {spec['window_SHGC']};\n\nConstruction, Window Assembly, Base Case Glazing;"
    )
    if spec['envelope_type'] == 'custom':
        cc = spec.get('custom_constructions') or {}
        if cc:
            lines = []
            seen_mats = set()
            role_to_con = {'wall': 'Wall Assembly', 'roof': 'Roof Assembly', 'floor': 'Floor Assembly'}
            for role, con_name in role_to_con.items():
                layers = cc.get(role)
                if not layers:
                    continue
                lnames = []
                for idx, m in enumerate(layers, 1):
                    mname = m['name']
                    if mname.lower() in seen_mats:
                        mname = f'{mname}_{role}_{idx}'
                    seen_mats.add(mname.lower())
                    if m.get('is_nomass'):
                        lines.append(
                            f"Material:NoMass, {mname}, {m['roughness']}, {m['r_value']:.6f}, "
                            f"{m['thermal_abs']:.3f}, {m['solar_abs']:.3f}, {m['visible_abs']:.3f};"
                        )
                    else:
                        lines.append(
                            f"Material, {mname}, {m['roughness']}, {m['thickness_m']:.6f}, "
                            f"{m['conductivity_w_mk']:.6f}, {m['density_kg_m3']:.3f}, "
                            f"{m['specific_heat_j_kgk']:.3f}, {m['thermal_abs']:.3f}, "
                            f"{m['solar_abs']:.3f}, {m['visible_abs']:.3f};"
                        )
                    lnames.append(mname)
                lines.append(f"Construction, {con_name}, {', '.join(lnames)};")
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
                lines.extend([
                    'Material, Gypsum Board, MediumRough, 0.013, 0.16, 640.0, 1150.0, 0.9, 0.60, 0.60;',
                    'Material, Cast Concrete, MediumRough, 0.100, 1.90, 2300.0, 840.0, 0.9, 0.60, 0.60;',
                    'Material, Heavy Concrete, MediumRough, 0.150, 1.90, 2300.0, 840.0, 0.9, 0.60, 0.60;',
                ])
                for role in missing_roles:
                    mat_in, r_in = mass_map[spec['thermal_mass']][role]
                    r_val = round(max(0.05, spec[f'{role}_R_m2K_W'] - r_in), 6)
                    sa = role_abs[role]
                    ins_name = f'Custom {role.title()} Insulation'
                    lines.append(f'Material:NoMass, {ins_name}, MediumRough, {r_val}, 0.9, {sa:.3f}, {sa:.3f};')
                    lines.append(f'Construction, {role.title()} Assembly, {ins_name}, {mat_in};')
            lines.append(glazing_block)
            return '\n'.join(lines)
        gypsum_r = 0.013 / 0.16
        slab100_r = 0.100 / 1.90
        slab150_r = 0.150 / 1.90
        mass_map = {
            'light': (('Gypsum Board', gypsum_r), ('Gypsum Board', gypsum_r), ('Gypsum Board', gypsum_r)),
            'medium': (('Gypsum Board', gypsum_r), ('Gypsum Board', gypsum_r), ('Cast Concrete', slab100_r)),
            'heavy': (('Heavy Concrete', slab150_r), ('Cast Concrete', slab100_r), ('Heavy Concrete', slab150_r)),
        }
        (w_mat, w_rm), (r_mat, r_rm), (f_mat, f_rm) = mass_map[spec['thermal_mass']]
        r_w = round(max(0.05, spec['wall_R_m2K_W'] - w_rm), 6)
        r_r = round(max(0.05, spec['roof_R_m2K_W'] - r_rm), 6)
        r_f = round(max(0.05, spec['floor_R_m2K_W'] - f_rm), 6)
        wa, ra, fa = spec['wall_solar_absorptance'], spec['roof_solar_absorptance'], spec['floor_solar_absorptance']
        return f'''Material, Gypsum Board, MediumRough, 0.013, 0.16, 640.0, 1150.0, 0.9, 0.60, 0.60;
Material, Cast Concrete, MediumRough, 0.100, 1.90, 2300.0, 840.0, 0.9, 0.60, 0.60;
Material, Heavy Concrete, MediumRough, 0.150, 1.90, 2300.0, 840.0, 0.9, 0.60, 0.60;
Material:NoMass, Custom Wall Insulation, MediumRough, {r_w}, 0.9, {wa:.3f}, {wa:.3f};
Material:NoMass, Custom Roof Insulation, MediumRough, {r_r}, 0.9, {ra:.3f}, {ra:.3f};
Material:NoMass, Custom Floor Insulation, MediumRough, {r_f}, 0.9, {fa:.3f}, {fa:.3f};

{glazing_block}

Construction, Wall Assembly, Custom Wall Insulation, {w_mat};
Construction, Floor Assembly, Custom Floor Insulation, {f_mat};
Construction, Roof Assembly, Custom Roof Insulation, {r_mat};'''
    return f'''Material, Cedar, MediumRough, 0.020, 0.10, 360.0, 1630.0, 0.9, 0.78, 0.78;
Material:AirGap, Wall Air Gap, 0.18;
Material, OSB, MediumRough, 0.013, 0.10, 800.0, 1880.0, 0.9, 0.60, 0.60;
Material, EPS, MediumRough, 0.030, 0.033, 29.0, 1500.0, 0.9, 0.60, 0.60;
Material, Wall Glass Fibre, MediumRough, 0.140, 0.04, 12.0, 800.0, 0.9, 0.60, 0.60;
Material, Gypsum Board, MediumRough, 0.013, 0.16, 640.0, 1150.0, 0.9, 0.60, 0.60;
Material, XPS, MediumRough, 0.075, 0.029, 35.0, 1500.0, 0.9, 0.60, 0.60;
Material, Cast Concrete, MediumRough, 0.100, 1.90, 2300.0, 840.0, 0.9, 0.60, 0.60;
Material, Asphalt Shingles, MediumRough, 0.005, 1.00, 920.0, 1260.0, 0.9, 0.85, 0.85;
Material:AirGap, Roof Air Gap, 0.18;
Material, Roof Glass Fibre, MediumRough, 0.350, 0.04, 12.0, 800.0, 0.9, 0.60, 0.60;

{glazing_block}

Construction, Wall Assembly, Cedar, Wall Air Gap, OSB, EPS, Wall Glass Fibre, Gypsum Board;
Construction, Floor Assembly, XPS, Cast Concrete;
Construction, Roof Assembly, Asphalt Shingles, Roof Air Gap, Roof Glass Fibre, Gypsum Board;'''


_DEFAULT_OTTAWA_META = {
    'display_name': 'Ottawa CWEC2016',
    'latitude': 45.317,
    'longitude': -75.667,
    'time_zone': -5.0,
    'elevation_m': 114.9,
    'winter_design_C': -25.1,
    'summer_design_C': 30.6,
    'summer_wetbulb_C': 22.1,
    'summer_range_C': 10.6,
    'winter_month': 1,
    'summer_month': 7,
    'pressure_Pa': 99950.0,
}


def _base_building_idf(spec, do_sizing, weather_meta=None):
    """Build the student or reference building envelope, schedules, design days, and reporting."""
    wmeta = weather_meta or _DEFAULT_OTTAWA_META
    loc_raw = f"{wmeta.get('city', 'Custom')} {wmeta.get('country', '')}"
    loc_name = ''.join(ch if 32 <= ord(ch) < 127 and ch not in ',;' else ' ' for ch in loc_raw).strip() or 'Custom Site'
    l, w, h = spec['length_m'], spec['width_m'], spec['height_m']
    win_w, win_h, sill = spec['window_width_m'], spec['window_height_m'], spec['window_sill_m']
    x0 = round((l - win_w) / 2.0, 6)
    x1 = round(x0 + win_w, 6)
    z0, z1 = round(sill, 6), round(sill + win_h, 6)
    sz = 'Yes' if do_sizing else 'No'
    envelope_block = _envelope_materials_idf(spec)
    use_compact_sched = spec['schedule_profile'] != 'always_on'
    occ_sched = 'OccLights Schedule' if use_compact_sched else 'Always On'
    sched_block = (
        schedule_compact_idf(spec['schedule_profile'], spec['heating_setpoint_C'], spec['cooling_setpoint_C'])
        if use_compact_sched else
        f"Schedule:Constant, Heating Setpoint, Temperature, {spec['heating_setpoint_C']};\n"
        f"Schedule:Constant, Cooling Setpoint, Temperature, {spec['cooling_setpoint_C']};"
    )
    active_wins = []
    extra_wins = []
    if spec['window_width_m'] > 0:
        active_wins.append('South Window')
        extra_wins.append(
            f"FenestrationSurface:Detailed,\n  South Window, Window, Window Assembly, South, , 0.5, , 1, 4,\n"
            f"  {x0}, 0, {z0},  {x1}, 0, {z0},  {x1}, 0, {z1},  {x0}, 0, {z1};"
        )
    if spec['east_window_width_m'] > 0:
        ey0 = round((w - spec['east_window_width_m']) / 2.0, 6)
        ey1 = round(ey0 + spec['east_window_width_m'], 6)
        active_wins.append('East Window')
        extra_wins.append(
            f"FenestrationSurface:Detailed,\n  East Window, Window, Window Assembly, East, , 0.5, , 1, 4,\n"
            f"  {l}, {ey0}, {z0},  {l}, {ey1}, {z0},  {l}, {ey1}, {z1},  {l}, {ey0}, {z1};"
        )
    if spec['west_window_width_m'] > 0:
        wy0 = round((w - spec['west_window_width_m']) / 2.0, 6)
        wy1 = round(wy0 + spec['west_window_width_m'], 6)
        active_wins.append('West Window')
        extra_wins.append(
            f"FenestrationSurface:Detailed,\n  West Window, Window, Window Assembly, West, , 0.5, , 1, 4,\n"
            f"  0, {wy1}, {z0},  0, {wy0}, {z0},  0, {wy0}, {z1},  0, {wy1}, {z1};"
        )
    if spec['north_window_width_m'] > 0:
        nx0 = round((l - spec['north_window_width_m']) / 2.0, 6)
        nx1 = round(nx0 + spec['north_window_width_m'], 6)
        active_wins.append('North Window')
        extra_wins.append(
            f"FenestrationSurface:Detailed,\n  North Window, Window, Window Assembly, North, , 0.5, , 1, 4,\n"
            f"  {nx1}, {w}, {z0},  {nx0}, {w}, {z0},  {nx0}, {w}, {z1},  {nx1}, {w}, {z1};"
        )
    extra_win_block = '\n\n'.join(extra_wins)
    shading_block = overhang_idf(
        active_wins,
        spec['overhang_depth_m'],
        height_above_m=spec.get('overhang_height_above_m', 0.0),
        left_ext_m=spec.get('overhang_left_ext_m', 0.15),
        right_ext_m=spec.get('overhang_right_ext_m', 0.15),
    )
    lights_block = ''
    if spec['lighting_W'] > 0:
        lights_block = f'''
Lights,
  Interior Lighting,
  {ZONE},
  {occ_sched},
  LightingLevel,
  {spec['lighting_W']},
  , , 0, 0.3, 0.2, 0;
'''
    return f'''Version,
  24.1;

SimulationControl,
  {sz},                    !- Do Zone Sizing Calculation
  {sz},                    !- Do System Sizing Calculation
  No,                      !- Do Plant Sizing Calculation
  No,                      !- Run Simulation for Sizing Periods
  Yes;                     !- Run Simulation for Weather File Run Periods

Building,
  Campus Energy Copilot HVAC Study,  !- Name
  {spec['north_axis_deg']}, !- North Axis {{deg}}
  Country,                 !- Terrain
  0.004,                   !- Loads Convergence Tolerance Value
  0.04,                    !- Temperature Convergence Tolerance Value {{deltaC}}
  FullInteriorAndExterior, !- Solar Distribution
  50,                      !- Maximum Number of Warmup Days
  6;                       !- Minimum Number of Warmup Days

Timestep,
  {spec['timesteps_per_hour']};

SurfaceConvectionAlgorithm:Inside,
  TARP;

SurfaceConvectionAlgorithm:Outside,
  DOE-2;

HeatBalanceAlgorithm,
  ConductionTransferFunction;

Site:Location,
  {loc_name},              !- Name
  {wmeta['latitude']},     !- Latitude {{deg}}
  {wmeta['longitude']},    !- Longitude {{deg}}
  {wmeta['time_zone']},    !- Time Zone {{hr}}
  {wmeta['elevation_m']};  !- Elevation {{m}}

SizingPeriod:DesignDay,
  Site Ann Htg 99.6% Condns DB,  !- Name
  {wmeta['winter_month']}, !- Month
  21,                      !- Day of Month
  WinterDesignDay,         !- Day Type
  {wmeta['winter_design_C']}, !- Maximum Dry-Bulb Temperature {{C}}
  0.0,                     !- Daily Dry-Bulb Temperature Range {{deltaC}}
  DefaultMultipliers,      !- Dry-Bulb Temperature Range Modifier Type
  ,                        !- Dry-Bulb Temperature Range Modifier Day Schedule Name
  Wetbulb,                 !- Humidity Condition Type
  {wmeta['winter_design_C']}, !- Wetbulb or DewPoint at Maximum Dry-Bulb {{C}}
  ,                        !- Humidity Condition Day Schedule Name
  ,                        !- Humidity Ratio at Maximum Dry-Bulb {{kgWater/kgDryAir}}
  ,                        !- Enthalpy at Maximum Dry-Bulb {{J/kg}}
  ,                        !- Daily Wet-Bulb Temperature Range {{deltaC}}
  {wmeta['pressure_Pa']},  !- Barometric Pressure {{Pa}}
  4.9,                     !- Wind Speed {{m/s}}
  270,                     !- Wind Direction {{deg}}
  No,                      !- Rain Indicator
  No,                      !- Snow Indicator
  No,                      !- Daylight Saving Time Indicator
  ASHRAEClearSky,          !- Solar Model Indicator
  ,                        !- Beam Solar Day Schedule Name
  ,                        !- Diffuse Solar Day Schedule Name
  ,                        !- ASHRAE Clear Sky Optical Depth for Beam Irradiance (taub)
  ,                        !- ASHRAE Clear Sky Optical Depth for Diffuse Irradiance (taud)
  0.0;                     !- Sky Clearness

SizingPeriod:DesignDay,
  Site Ann Clg 0.4% Condns DB=>MWB,  !- Name
  {wmeta['summer_month']}, !- Month
  21,                      !- Day of Month
  SummerDesignDay,         !- Day Type
  {wmeta['summer_design_C']}, !- Maximum Dry-Bulb Temperature {{C}}
  {wmeta['summer_range_C']}, !- Daily Dry-Bulb Temperature Range {{deltaC}}
  DefaultMultipliers,      !- Dry-Bulb Temperature Range Modifier Type
  ,                        !- Dry-Bulb Temperature Range Modifier Day Schedule Name
  Wetbulb,                 !- Humidity Condition Type
  {wmeta['summer_wetbulb_C']}, !- Wetbulb or DewPoint at Maximum Dry-Bulb {{C}}
  ,                        !- Humidity Condition Day Schedule Name
  ,                        !- Humidity Ratio at Maximum Dry-Bulb {{kgWater/kgDryAir}}
  ,                        !- Enthalpy at Maximum Dry-Bulb {{J/kg}}
  ,                        !- Daily Wet-Bulb Temperature Range {{deltaC}}
  {wmeta['pressure_Pa']},  !- Barometric Pressure {{Pa}}
  4.0,                     !- Wind Speed {{m/s}}
  230,                     !- Wind Direction {{deg}}
  No,                      !- Rain Indicator
  No,                      !- Snow Indicator
  No,                      !- Daylight Saving Time Indicator
  ASHRAEClearSky,          !- Solar Model Indicator
  ,                        !- Beam Solar Day Schedule Name
  ,                        !- Diffuse Solar Day Schedule Name
  ,                        !- ASHRAE Clear Sky Optical Depth for Beam Irradiance (taub)
  ,                        !- ASHRAE Clear Sky Optical Depth for Diffuse Irradiance (taud)
  1.0;                     !- Sky Clearness

RunPeriod,
  Annual Simulation,       !- Name
  1,                       !- Begin Month
  1,                       !- Begin Day of Month
  2001,                    !- Begin Year
  12,                      !- End Month
  31,                      !- End Day of Month
  2001,                    !- End Year
  Monday,                  !- Day of Week for Start Day
  No,                      !- Use Weather File Holidays and Special Days
  No,                      !- Use Weather File Daylight Saving Period
  No,                      !- Apply Weekend Holiday Rule
  Yes,                     !- Use Weather File Rain Indicators
  Yes,                     !- Use Weather File Snow Indicators
  No;                      !- Treat Weather as Actual

GlobalGeometryRules,
  LowerLeftCorner,         !- Starting Vertex Position
  CounterClockWise,        !- Vertex Entry Direction
  Relative;                !- Coordinate System

{envelope_block}

ScheduleTypeLimits, Fraction, 0, 1, Continuous, Dimensionless;
ScheduleTypeLimits, Temperature, -60, 100, Continuous, Temperature;
ScheduleTypeLimits, Control, 0, 4, Discrete, Control;
ScheduleTypeLimits, OnOff, 0, 1, Discrete, Availability;

Schedule:Constant, Always On, Fraction, 1;
Schedule:Constant, Always On Discrete, OnOff, 1;
{sched_block}
Schedule:Constant, Dual Control, Control, 4;
Schedule:Constant, Supply Air Temp Sch, Temperature, 13.5;

ThermostatSetpoint:DualSetpoint,
  Dual Setpoint,
  Heating Setpoint,
  Cooling Setpoint;

Zone,
  {ZONE},
  0, 0, 0, 0, 1, {spec['floors']},
  {h},
  {l * w * h},
  {l * w};

BuildingSurface:Detailed,
  South, Wall, Wall Assembly, {ZONE}, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  0, 0, 0,  {l}, 0, 0,  {l}, 0, {h},  0, 0, {h};

BuildingSurface:Detailed,
  East, Wall, Wall Assembly, {ZONE}, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  {l}, 0, 0,  {l}, {w}, 0,  {l}, {w}, {h},  {l}, 0, {h};

BuildingSurface:Detailed,
  North, Wall, Wall Assembly, {ZONE}, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  {l}, {w}, 0,  0, {w}, 0,  0, {w}, {h},  {l}, {w}, {h};

BuildingSurface:Detailed,
  West, Wall, Wall Assembly, {ZONE}, , Outdoors, , SunExposed, WindExposed, 0.5, 4,
  0, {w}, 0,  0, 0, 0,  0, 0, {h},  0, {w}, {h};

BuildingSurface:Detailed,
  Roof, Roof, Roof Assembly, {ZONE}, , Outdoors, , SunExposed, WindExposed, 0.0, 4,
  0, 0, {h},  {l}, 0, {h},  {l}, {w}, {h},  0, {w}, {h};

BuildingSurface:Detailed,
  Floor, Floor, Floor Assembly, {ZONE}, , Outdoors, , NoSun, WindExposed, 1.0, 4,
  0, {w}, 0,  {l}, {w}, 0,  {l}, 0, 0,  0, 0, 0;

{extra_win_block}
{shading_block}

ElectricEquipment,
  Constant Sensible Gain,
  {ZONE},
  {occ_sched},
  EquipmentLevel,
  {spec['internal_gain_W']},
  , , 0, {float(spec.get('internal_gain_radiant_fraction', 0.0)):.3f}, 0;
{lights_block}
ZoneInfiltration:DesignFlowRate,
  Zone Infiltration,
  {ZONE},
  Always On,
  AirChanges/Hour,
  , , , {spec['infiltration_ach']},
  1.0, 0.0, 0.0, 0.0;

ZoneControl:Thermostat,
  Zone Thermostat,
  {ZONE},
  Dual Control,
  ThermostatSetpoint:DualSetpoint,
  Dual Setpoint;

OutputControl:Table:Style,
  HTML;

Output:Table:SummaryReports,
  AllSummary;

Output:SQLite,
  SimpleAndTabular;

Output:VariableDictionary,
  IDF;

Output:Variable, *, Site Outdoor Air Drybulb Temperature, Hourly;
Output:Variable, {ZONE}, Zone Mean Air Temperature, Hourly;
Output:Variable, {ZONE}, Zone Thermostat Heating Setpoint Temperature, Hourly;
Output:Variable, {ZONE}, Zone Thermostat Cooling Setpoint Temperature, Hourly;
'''


def _dx_curves_idf():
    """Standard EnergyPlus 24.1.0 DX coil performance curves (from 5ZoneAutoDXVAV.idf)."""
    return '''
Curve:Biquadratic,
  DXCoolCapFT,
  0.476428, 0.0401147, 0.000226411, -0.000827136, -0.0000073224, -0.000446278,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Biquadratic,
  DXCoolCapLSFT,
  0.476428, 0.0401147, 0.000226411, -0.000827136, -0.0000073224, -0.000446278,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Biquadratic,
  DXCoolEIRFT,
  0.632475, -0.0121321, 0.000507773, 0.0155377, 0.00027284, -0.000679201,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Biquadratic,
  DXCoolEIRLSFT,
  0.632475, -0.0121321, 0.000507773, 0.0155377, 0.00027284, -0.000679201,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Quadratic,
  DXCoolCapFFlow,
  0.8, 0.2, 0.0, 0.5, 1.5;

Curve:Quadratic,
  DXCoolEIRFFlow,
  1.1552, -0.1808, 0.0256, 0.5, 1.5;

Curve:Quadratic,
  DXCoolPLFFPLR,
  0.85, 0.15, 0.0, 0.0, 1.0;
'''


def _ideal_hvac_idf():
    return f'''
ZoneHVAC:EquipmentConnections,
  {ZONE},
  Zone Equipment,
  Zone Supply Node,
  ,
  Zone Air Node,
  Zone Return Node;

ZoneHVAC:EquipmentList,
  Zone Equipment,
  SequentialLoad,
  ZoneHVAC:IdealLoadsAirSystem,
  {IDEAL},
  1, 1;

ZoneHVAC:IdealLoadsAirSystem,
  {IDEAL},
  Always On,
  Zone Supply Node,
  , , 50, 13, 0.0156, 0.0077,
  NoLimit, , , NoLimit, , ,
  Always On, Always On, None, , None, , None, , NoEconomizer, None;
'''


def _packaged_vav_idf():
    """Packaged Rooftop VAV with Reheat (2-Speed DX Cooling + Natural Gas Main Heating & VAV Reheat)."""
    return _dx_curves_idf() + f'''
DesignSpecification:OutdoorAir,
  Zone DSOA,
  Flow/Area,
  ,
  0.0003;

Sizing:Parameters,
  1.25,
  1.15;

Sizing:Zone,
  {ZONE},
  SupplyAirTemperature,
  13.5,
  ,
  SupplyAirTemperature,
  40.0,
  ,
  0.009,
  0.004,
  Zone DSOA,
  0.0,
  0.0,
  DesignDay,
  0, , , ,
  DesignDay,
  0;

Sizing:System,
  Packaged VAV Loop,
  Sensible,
  autosize,
  0.3,
  7.0,
  0.008,
  11.0,
  0.008,
  13.5,
  16.7,
  NonCoincident,
  No,
  No,
  0.009,
  0.009,
  DesignDay,
  0, , , ,
  DesignDay,
  0;

AirLoopHVAC,
  Packaged VAV Loop,
  ,
  VAV Avail List,
  autosize,
  VAV Supply Branches,
  ,
  VAV Supply Inlet Node,
  VAV Return Outlet Node,
  VAV Demand Inlet Node,
  VAV Supply Outlet Node;

AvailabilityManagerAssignmentList,
  VAV Avail List,
  AvailabilityManager:Scheduled,
  VAV Avail Mgr;

AvailabilityManager:Scheduled,
  VAV Avail Mgr,
  Always On Discrete;

BranchList,
  VAV Supply Branches,
  VAV Main Branch;

Branch,
  VAV Main Branch,
  ,
  AirLoopHVAC:OutdoorAirSystem,
  VAV OA System,
  VAV Supply Inlet Node,
  Cooling Coil Inlet Node,
  CoilSystem:Cooling:DX,
  VAV DX Cooling System,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node,
  Coil:Heating:Fuel,
  VAV Main Heating Coil,
  Cooling Coil Outlet Node,
  Main Heating Coil Outlet Node,
  Fan:VariableVolume,
  VAV Supply Fan,
  Main Heating Coil Outlet Node,
  VAV Supply Outlet Node;

AirLoopHVAC:OutdoorAirSystem,
  VAV OA System,
  VAV OA Controllers,
  VAV OA Equipment;

AirLoopHVAC:ControllerList,
  VAV OA Controllers,
  Controller:OutdoorAir,
  VAV OA Controller;

AirLoopHVAC:OutdoorAirSystem:EquipmentList,
  VAV OA Equipment,
  OutdoorAir:Mixer,
  VAV OA Mixer;

OutdoorAir:NodeList,
  VAV OA Inlet Node;

OutdoorAir:Mixer,
  VAV OA Mixer,
  Cooling Coil Inlet Node,
  VAV OA Inlet Node,
  VAV Relief Node,
  VAV Supply Inlet Node;

Controller:OutdoorAir,
  VAV OA Controller,
  VAV Relief Node,
  VAV Supply Inlet Node,
  Cooling Coil Inlet Node,
  VAV OA Inlet Node,
  autosize,
  autosize,
  NoEconomizer,
  ModulateFlow,
  , , , , ,
  NoLockout,
  FixedMinimum;

CoilSystem:Cooling:DX,
  VAV DX Cooling System,
  Always On Discrete,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node,
  Cooling Coil Outlet Node,
  Coil:Cooling:DX:TwoSpeed,
  VAV TwoSpeed DX Coil;

Coil:Cooling:DX:TwoSpeed,
  VAV TwoSpeed DX Coil,
  Always On Discrete,
  autosize,
  autosize,
  3.0,
  autosize,
  , , ,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node,
  DXCoolCapFT,
  DXCoolCapFFlow,
  DXCoolEIRFT,
  DXCoolEIRFFlow,
  DXCoolPLFFPLR,
  autosize,
  autosize,
  4.2,
  autosize,
  , ,
  DXCoolCapLSFT,
  DXCoolEIRLSFT,
  ,
  AirCooled;

Coil:Heating:Fuel,
  VAV Main Heating Coil,
  Always On Discrete,
  NaturalGas,
  0.80,
  autosize,
  Cooling Coil Outlet Node,
  Main Heating Coil Outlet Node,
  Main Heating Coil Outlet Node;

Fan:VariableVolume,
  VAV Supply Fan,
  Always On Discrete,
  0.70,
  600.0,
  autosize,
  Fraction,
  0.25,
  ,
  0.90,
  1.0,
  0.0015302446,
  0.0052080574,
  1.1086242,
  -0.11635563,
  0.0,
  Main Heating Coil Outlet Node,
  VAV Supply Outlet Node;

AirLoopHVAC:SupplyPath,
  VAV Supply Path,
  VAV Demand Inlet Node,
  AirLoopHVAC:ZoneSplitter,
  VAV Zone Splitter;

AirLoopHVAC:ZoneSplitter,
  VAV Zone Splitter,
  VAV Demand Inlet Node,
  VAV Terminal Inlet Node;

AirLoopHVAC:ReturnPath,
  VAV Return Path,
  VAV Return Outlet Node,
  AirLoopHVAC:ZoneMixer,
  VAV Zone Mixer;

AirLoopHVAC:ZoneMixer,
  VAV Zone Mixer,
  VAV Return Outlet Node,
  Zone Return Node;

Coil:Heating:Fuel,
  VAV Zone Reheat Coil,
  Always On Discrete,
  NaturalGas,
  0.80,
  autosize,
  VAV Damper Outlet Node,
  Zone Inlet Node;

AirTerminal:SingleDuct:VAV:Reheat,
  VAV Reheat Terminal,
  Always On Discrete,
  VAV Damper Outlet Node,
  VAV Terminal Inlet Node,
  autosize,
  Constant,
  0.30,
  , ,
  Coil:Heating:Fuel,
  VAV Zone Reheat Coil,
  , ,
  Zone Inlet Node,
  0.001,
  Normal;

ZoneHVAC:AirDistributionUnit,
  Zone ADU,
  Zone Inlet Node,
  AirTerminal:SingleDuct:VAV:Reheat,
  VAV Reheat Terminal;

ZoneHVAC:EquipmentConnections,
  {ZONE},
  Zone Equipment,
  Zone Inlet Node,
  ,
  Zone Air Node,
  Zone Return Node;

ZoneHVAC:EquipmentList,
  Zone Equipment,
  SequentialLoad,
  ZoneHVAC:AirDistributionUnit,
  Zone ADU,
  1, 1;

SetpointManager:Scheduled,
  VAV Supply Setpoint Mgr,
  Temperature,
  Supply Air Temp Sch,
  VAV Supply Outlet Node;

NodeList,
  VAV Upstream Nodes,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node,
  Main Heating Coil Outlet Node;

SetpointManager:MixedAir,
  VAV Mixed Air Mgr,
  Temperature,
  VAV Supply Outlet Node,
  Main Heating Coil Outlet Node,
  VAV Supply Outlet Node,
  VAV Upstream Nodes;

Output:Variable, Cooling Coil Inlet Node, System Node Temperature, Hourly;
Output:Variable, Cooling Coil Outlet Node, System Node Temperature, Hourly;
'''


def _single_speed_dx_idf():
    """1-Speed DX Cooling Coil with Direct Air Diffuser (cooling-only constant-volume AirLoopHVAC)."""
    return _dx_curves_idf() + f'''
DesignSpecification:OutdoorAir,
  Zone DSOA,
  Flow/Area,
  ,
  0.0003;

Sizing:Parameters,
  1.25,
  1.15;

Sizing:Zone,
  {ZONE},
  SupplyAirTemperature,
  13.5,
  ,
  SupplyAirTemperature,
  40.0,
  ,
  0.009,
  0.004,
  Zone DSOA,
  0.0,
  0.0,
  DesignDay,
  0, , , ,
  DesignDay,
  0;

Sizing:System,
  DX1 Air Loop,
  Sensible,
  autosize,
  1.0,
  7.0,
  0.008,
  11.0,
  0.008,
  13.5,
  16.7,
  NonCoincident,
  No,
  No,
  0.009,
  0.009,
  DesignDay,
  0, , , ,
  DesignDay,
  0;

AirLoopHVAC,
  DX1 Air Loop,
  ,
  DX1 Avail List,
  autosize,
  DX1 Supply Branches,
  ,
  DX1 Supply Inlet Node,
  DX1 Return Outlet Node,
  DX1 Demand Inlet Node,
  DX1 Supply Outlet Node;

AvailabilityManagerAssignmentList,
  DX1 Avail List,
  AvailabilityManager:Scheduled,
  DX1 Avail Mgr;

AvailabilityManager:Scheduled,
  DX1 Avail Mgr,
  Always On Discrete;

BranchList,
  DX1 Supply Branches,
  DX1 Main Branch;

Branch,
  DX1 Main Branch,
  ,
  AirLoopHVAC:OutdoorAirSystem,
  DX1 OA System,
  DX1 Supply Inlet Node,
  Cooling Coil Inlet Node,
  CoilSystem:Cooling:DX,
  DX1 Cooling System,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node,
  Fan:ConstantVolume,
  DX1 Supply Fan,
  Cooling Coil Outlet Node,
  DX1 Supply Outlet Node;

AirLoopHVAC:OutdoorAirSystem,
  DX1 OA System,
  DX1 OA Controllers,
  DX1 OA Equipment;

AirLoopHVAC:ControllerList,
  DX1 OA Controllers,
  Controller:OutdoorAir,
  DX1 OA Controller;

AirLoopHVAC:OutdoorAirSystem:EquipmentList,
  DX1 OA Equipment,
  OutdoorAir:Mixer,
  DX1 OA Mixer;

OutdoorAir:NodeList,
  DX1 OA Inlet Node;

OutdoorAir:Mixer,
  DX1 OA Mixer,
  Cooling Coil Inlet Node,
  DX1 OA Inlet Node,
  DX1 Relief Node,
  DX1 Supply Inlet Node;

Controller:OutdoorAir,
  DX1 OA Controller,
  DX1 Relief Node,
  DX1 Supply Inlet Node,
  Cooling Coil Inlet Node,
  DX1 OA Inlet Node,
  autosize,
  autosize,
  NoEconomizer,
  ModulateFlow,
  , , , , ,
  NoLockout,
  FixedMinimum;

CoilSystem:Cooling:DX,
  DX1 Cooling System,
  Always On Discrete,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node,
  Cooling Coil Outlet Node,
  Coil:Cooling:DX:SingleSpeed,
  DX1 SingleSpeed Coil;

Coil:Cooling:DX:SingleSpeed,
  DX1 SingleSpeed Coil,
  Always On Discrete,
  autosize,
  autosize,
  3.0,
  autosize,
  , ,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node,
  DXCoolCapFT,
  DXCoolCapFFlow,
  DXCoolEIRFT,
  DXCoolEIRFFlow,
  DXCoolPLFFPLR;

Fan:ConstantVolume,
  DX1 Supply Fan,
  Always On Discrete,
  0.70,
  400.0,
  autosize,
  0.90,
  1.0,
  Cooling Coil Outlet Node,
  DX1 Supply Outlet Node;

AirLoopHVAC:SupplyPath,
  DX1 Supply Path,
  DX1 Demand Inlet Node,
  AirLoopHVAC:ZoneSplitter,
  DX1 Zone Splitter;

AirLoopHVAC:ZoneSplitter,
  DX1 Zone Splitter,
  DX1 Demand Inlet Node,
  DX1 Diffuser Inlet Node;

AirLoopHVAC:ReturnPath,
  DX1 Return Path,
  DX1 Return Outlet Node,
  AirLoopHVAC:ZoneMixer,
  DX1 Zone Mixer;

AirLoopHVAC:ZoneMixer,
  DX1 Zone Mixer,
  DX1 Return Outlet Node,
  Zone Return Node;

AirTerminal:SingleDuct:ConstantVolume:NoReheat,
  DX1 Direct Air Diffuser,
  Always On Discrete,
  DX1 Diffuser Inlet Node,
  Zone Inlet Node,
  autosize;

ZoneHVAC:AirDistributionUnit,
  Zone ADU,
  Zone Inlet Node,
  AirTerminal:SingleDuct:ConstantVolume:NoReheat,
  DX1 Direct Air Diffuser;

ZoneHVAC:EquipmentConnections,
  {ZONE},
  Zone Equipment,
  Zone Inlet Node,
  ,
  Zone Air Node,
  Zone Return Node;

ZoneHVAC:EquipmentList,
  Zone Equipment,
  SequentialLoad,
  ZoneHVAC:AirDistributionUnit,
  Zone ADU,
  1, 1;

SetpointManager:SingleZone:Cooling,
  DX1 Cooling Setpoint Mgr,
  Temperature,
  13.0,
  25.0,
  {ZONE},
  Zone Air Node,
  Zone Inlet Node,
  DX1 Supply Outlet Node;

NodeList,
  DX1 Upstream Nodes,
  Cooling Coil Inlet Node,
  Cooling Coil Outlet Node;

SetpointManager:MixedAir,
  DX1 Mixed Air Mgr,
  Temperature,
  DX1 Supply Outlet Node,
  Cooling Coil Outlet Node,
  DX1 Supply Outlet Node,
  DX1 Upstream Nodes;

Output:Variable, Cooling Coil Inlet Node, System Node Temperature, Hourly;
Output:Variable, Cooling Coil Outlet Node, System Node Temperature, Hourly;
'''


def generate_hvac_idf(system_key, payload, weather_meta=None):
    require(system_key in HVAC_SYSTEMS, f'Unsupported HVAC system: {system_key}.')
    spec = validate_hvac_spec(payload)
    base = _base_building_idf(spec, do_sizing=(system_key != 'ideal'), weather_meta=weather_meta)
    if system_key == 'ideal':
        return base + _ideal_hvac_idf(), spec
    if system_key == 'packaged_vav':
        return base + _packaged_vav_idf(), spec
    return base + _single_speed_dx_idf(), spec


def _query_hourly(con, dictionary, var_name, key_value, unit='C'):
    matches = [
        r for r in dictionary
        if r[1] == var_name and (key_value == '*' or r[2].upper() == key_value.upper())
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


def _extract_end_uses(con):
    """Read the exact 14x4 End Uses table (GJ) from EnergyPlus TabularDataWithStrings."""
    table = {row: {col: 0.0 for col in END_USE_COLS} for row in END_USE_ROWS}
    totals = {col: 0.0 for col in END_USE_COLS}
    col_map = {
        'Electricity': 'Electricity',
        'Natural Gas': 'Natural Gas',
        'District Cooling': 'District Cooling',
        'District Heating': 'District Heating',
        'District Heating Water': 'District Heating',
        'District Heating Steam': 'District Heating',
    }
    rows = con.execute(
        "SELECT RowName, ColumnName, Value FROM TabularDataWithStrings "
        "WHERE ReportName='AnnualBuildingUtilityPerformanceSummary' AND TableName='End Uses'"
    ).fetchall()
    require(bool(rows), 'End Uses summary table missing from EnergyPlus SQL.')
    for rname, cname, val in rows:
        r = (rname or '').strip()
        c = col_map.get((cname or '').strip())
        if not c:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            num = 0.0
        if r in table:
            table[r][c] += num
        elif r == 'Total End Uses':
            totals[c] += num
    return {'rows': table, 'totals': totals, 'units': 'GJ'}


def _extract_system_sql(sql_path, cfg, spec, system_key):
    require(sql_path.is_file() and sql_path.stat().st_size <= cfg['sql_max_bytes'], 'Missing or oversized SQL.')
    before = sha(sql_path)
    con = sqlite3.connect(sql_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        end_uses = _extract_end_uses(con)
        dictionary = con.execute(
            'SELECT ReportDataDictionaryIndex, Name, KeyValue, Units, ReportingFrequency FROM ReportDataDictionary'
        ).fetchall()
        t_out = _query_hourly(con, dictionary, 'Site Outdoor Air Drybulb Temperature', '*')
        t_zone = _query_hourly(con, dictionary, 'Zone Mean Air Temperature', ZONE)
        try:
            sp_heat_hr = _query_hourly(con, dictionary, 'Zone Thermostat Heating Setpoint Temperature', ZONE)
            sp_cool_hr = _query_hourly(con, dictionary, 'Zone Thermostat Cooling Setpoint Temperature', ZONE)
        except ValueError:
            sp_heat_hr = None
            sp_cool_hr = None
        has_coil = system_key != 'ideal'
        t_inlet = _query_hourly(con, dictionary, 'System Node Temperature', 'Cooling Coil Inlet Node') if has_coil else None
        t_outlet = _query_hourly(con, dictionary, 'System Node Temperature', 'Cooling Coil Outlet Node') if has_coil else None
    finally:
        con.close()
    require(sha(sql_path) == before, 'SQL changed during read-only extraction.')

    t_heat_sp = spec['heating_setpoint_C']
    t_cool_sp = spec['cooling_setpoint_C']
    tol = 0.25
    # Compare zone air temperature against the ACTUAL hourly scheduled thermostat setpoint
    # so intentional night/weekend setbacks (e.g. 28 C in saudi_classroom) are NOT counted as unmet!
    annual_unmet_heat = sum(
        1 for idx, r in enumerate(t_zone)
        if r[3] < (sp_heat_hr[idx][3] if sp_heat_hr else t_heat_sp) - tol
    )
    annual_unmet_cool = sum(
        1 for idx, r in enumerate(t_zone)
        if r[3] > (sp_cool_hr[idx][3] if sp_cool_hr else t_cool_sp) + tol
    )

    def slice_week(month):
        week = []
        for idx in range(8760):
            m, d, hr, tz = t_zone[idx]
            if m == month and 21 <= d <= 27:
                cin = t_inlet[idx][3] if has_coil else None
                cout = t_outlet[idx][3] if has_coil else None
                week.append({
                    'timestamp': f'2001-{m:02d}-{d:02d} {hr:02d}:00',
                    'outdoor_air_C': round(t_out[idx][3], 3),
                    'zone_air_C': round(tz, 3),
                    'heat_sp_C': round(sp_heat_hr[idx][3], 2) if sp_heat_hr else t_heat_sp,
                    'cool_sp_C': round(sp_cool_hr[idx][3], 2) if sp_cool_hr else t_cool_sp,
                    'coil_inlet_C': round(cin, 3) if cin is not None else None,
                    'coil_outlet_C': round(cout, 3) if cout is not None else None,
                })
        require(len(week) == 168, f'Expected 168 hourly rows for month {month} week, got {len(week)}.')
        return week

    june = slice_week(6)
    dec = slice_week(12)
    june_temps = [r['zone_air_C'] for r in june]
    dec_temps = [r['zone_air_C'] for r in dec]
    june_unmet_cool = sum(1 for r in june if r['zone_air_C'] > r['cool_sp_C'] + tol)
    dec_unmet_heat = sum(1 for r in dec if r['zone_air_C'] < r['heat_sp_C'] - tol)
    max_coil_drop_june = (
        max(r['coil_inlet_C'] - r['coil_outlet_C'] for r in june) if has_coil else None
    )

    compliance = {
        'annual_unmet_heating_hours': annual_unmet_heat,
        'annual_unmet_cooling_hours': annual_unmet_cool,
        'june_min_C': min(june_temps),
        'june_max_C': max(june_temps),
        'june_unmet_cooling_hours': june_unmet_cool,
        'june_max_coil_delta_C': round(max_coil_drop_june, 3) if max_coil_drop_june is not None else None,
        'dec_min_C': min(dec_temps),
        'dec_max_C': max(dec_temps),
        'dec_unmet_heating_hours': dec_unmet_heat,
        'meets_heating': annual_unmet_heat <= 50 and dec_unmet_heat == 0,
        'meets_cooling': annual_unmet_cool <= 50 and june_unmet_cool == 0,
    }
    compliance['meets_both'] = compliance['meets_heating'] and compliance['meets_cooling']
    return {
        'sql_sha256': before,
        'has_cooling_coil': has_coil,
        'end_uses': end_uses,
        'compliance': compliance,
        'june21_week': june,
        'dec21_week': dec,
    }


def _safe_json(value):
    return json.dumps(value, ensure_ascii=False).replace('</', '<\\/')


def _write_csv_exports(review, results):
    # Combined 3-system End Uses CSV matching the exact Assignment 3 tables.
    with (review / 'hvac_end_uses.csv').open('w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['System', 'End Use', 'Electricity [GJ]', 'Natural Gas [GJ]',
                         'District Cooling [GJ]', 'District Heating [GJ]'])
        labels = {
            'packaged_vav': 'Packaged VAV',
            'ideal': 'Ideal',
            'single_speed_dx': 'Single Speed',
        }
        for key in ('packaged_vav', 'ideal', 'single_speed_dx'):
            eu = results[key]['end_uses']
            for row_name in END_USE_ROWS:
                vals = eu['rows'][row_name]
                writer.writerow([labels[key], row_name] + [f"{vals[c]:.4f}" for c in END_USE_COLS])
            writer.writerow([labels[key], 'Total End Uses'] + [f"{eu['totals'][c]:.4f}" for c in END_USE_COLS])

    # Hourly node & zone air temperature CSVs for June 21-27 and December 21-27.
    for week_key, filename in (('june21_week', 'hvac_nodes_june21.csv'), ('dec21_week', 'hvac_nodes_dec21.csv')):
        with (review / filename).open('w', encoding='utf-8', newline='') as f:
            writer = csv.writer(f)
            writer.writerow([
                'timestamp', 'outdoor_air_C',
                'ideal_zone_air_C',
                'vav_coil_inlet_C', 'vav_coil_outlet_C', 'vav_zone_air_C',
                'dx1_coil_inlet_C', 'dx1_coil_outlet_C', 'dx1_zone_air_C',
            ])
            ideal_w = results['ideal'][week_key]
            vav_w = results['packaged_vav'][week_key]
            dx1_w = results['single_speed_dx'][week_key]
            for i in range(len(ideal_w)):
                writer.writerow([
                    ideal_w[i]['timestamp'], ideal_w[i]['outdoor_air_C'],
                    ideal_w[i]['zone_air_C'],
                    vav_w[i]['coil_inlet_C'], vav_w[i]['coil_outlet_C'], vav_w[i]['zone_air_C'],
                    dx1_w[i]['coil_inlet_C'], dx1_w[i]['coil_outlet_C'], dx1_w[i]['zone_air_C'],
                ])


def _write_hvac_report(review, spec, results, weather_meta=None):
    payload = _safe_json({
        'spec': spec,
        'weather': weather_meta or _DEFAULT_OTTAWA_META,
        'rows': list(END_USE_ROWS),
        'cols': list(END_USE_COLS),
        'systems': results,
    })
    html_text = f'''<!doctype html>
<html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>تقرير مقارنة أنظمة التكييف (HVAC) — EnergyPlus</title>
<style>
body{{margin:auto;max-width:66rem;padding:1.8rem 1rem 3rem;background:#f4f6f1;color:#152b2c;font:1rem/1.6 system-ui,sans-serif}}
.header-top{{display:flex;align-items:flex-start;justify-content:space-between;gap:1rem;flex-wrap:wrap}}
.lang-switch{{display:inline-flex;gap:.35rem;flex-shrink:0}}
.lang-switch button{{padding:.38rem .75rem;border:1px solid #0d5a50;border-radius:.4rem;background:#fff;color:#0d5a50;font:inherit;font-weight:600;cursor:pointer}}
.lang-switch button[aria-pressed="true"]{{background:#0d5a50;color:#fff}}
@media print{{.no-print{{display:none !important}} body{{background:#fff;padding:0;max-width:none}} section{{break-inside:avoid}}}}
section{{background:#fff;border:1px solid #cbd9cf;border-radius:.8rem;padding:1.2rem;margin-top:1.1rem}}
.badge-ok{{display:inline-block;padding:.15rem .5rem;border-radius:.35rem;background:#ddf3e4;color:#0d5a50;font-weight:700}}
.badge-no{{display:inline-block;padding:.15rem .5rem;border-radius:.35rem;background:#fde8e4;color:#9d241b;font-weight:700}}
table{{border-collapse:collapse;width:100%;margin:.65rem 0;font-size:.93rem;font-variant-numeric:tabular-nums}}
th,td{{padding:.42rem .55rem;border-bottom:1px solid #dce4de;text-align:start}}
tfoot td,tfoot th{{font-weight:700;background:#eef5f0}}
canvas{{display:block;width:100%;height:auto;background:#fbfdfb;border:1px solid #dce4de;border-radius:.5rem;margin-top:.55rem}}
.legend{{display:flex;flex-wrap:wrap;gap:.9rem;margin:.45rem 0;font-size:.9rem}}
.legend span{{display:inline-flex;align-items:center;gap:.35rem}}
.swatch{{width:14px;height:4px;display:inline-block;border-radius:2px}}
.insight{{padding:.7rem .9rem;background:#eef5f0;border-inline-start:4px solid #0d5a50;border-radius:.4rem;margin:.6rem 0}}
a{{color:#0d5a50}}
</style>
<div class="header-top">
<div>
<h1 id="heading">تقرير مقارنة أنظمة التكييف (HVAC Systems Comparison)</h1>
<p id="sub"></p>
</div>
<div class="lang-switch no-print" role="group" aria-label="Language / اللغة">
<button id="print-btn" type="button">طباعة / PDF</button>
<button id="lang-ar" type="button" aria-pressed="true">العربية</button>
<button id="lang-en" type="button" aria-pressed="false">English</button>
</div>
</div>

<section>
<h2 id="verdict-h">هل تستطيع أنظمة الـ HVAC تحقيق درجة ضبط الثرموستات؟</h2>
<table id="verdict-table"></table>
<p id="verdict-note" class="insight"></p>
</section>

<section>
<h2 id="eu-h">جداول استهلاك الطاقة حسب الاستخدام (End Uses — GJ) من EnergyPlus Table.html</h2>
<h3 id="eu-vav-h">Packaged VAV (Packaged Rooftop VAV with Reheat)</h3>
<table id="tbl-vav"></table>
<h3 id="eu-ideal-h">Ideal (Ideal Loads Air System)</h3>
<table id="tbl-ideal"></table>
<h3 id="eu-dx1-h">Single Speed (1 Spd DX Clg Coil with Diffuser)</h3>
<table id="tbl-dx1"></table>
</section>

<section>
<h2 id="june-zone-h">أسبوع الصيف (21–27 يونيو): مقارنة درجة حرارة هواء المنطقة (°م)</h2>
<div id="leg-june-zone" class="legend"></div>
<canvas id="ch-june-zone" width="900" height="270"></canvas>
<h3 id="june-vav-h">Packaged VAV — عقد الهواء قبل وبعد ملف التبريد (21–27 يونيو)</h3>
<div id="leg-june-vav" class="legend"></div>
<canvas id="ch-june-vav" width="900" height="250"></canvas>
<h3 id="june-dx1-h">1-Speed DX — عقد الهواء قبل وبعد ملف التبريد (21–27 يونيو)</h3>
<div id="leg-june-dx1" class="legend"></div>
<canvas id="ch-june-dx1" width="900" height="250"></canvas>
</section>

<section>
<h2 id="dec-zone-h">أسبوع الشتاء (21–27 ديسمبر): مقارنة درجة حرارة هواء المنطقة (°م)</h2>
<div id="leg-dec-zone" class="legend"></div>
<canvas id="ch-dec-zone" width="900" height="270"></canvas>
<h3 id="dec-vav-h">Packaged VAV — عقد الهواء قبل وبعد ملف التبريد (21–27 ديسمبر)</h3>
<div id="leg-dec-vav" class="legend"></div>
<canvas id="ch-dec-vav" width="900" height="250"></canvas>
<h3 id="dec-dx1-h">1-Speed DX — عقد الهواء قبل وبعد ملف التبريد (21–27 ديسمبر)</h3>
<div id="leg-dec-dx1" class="legend"></div>
<canvas id="ch-dec-dx1" width="900" height="250"></canvas>
</section>

<section>
<h2 id="files-h">الملفات المرفقة (جداول EnergyPlus وملفات CSV)</h2>
<p>
<a id="l-eu" href="hvac_end_uses.csv">جداول End Uses (CSV)</a> ·
<a id="l-june" href="hvac_nodes_june21.csv">عقد 21–27 يونيو (CSV)</a> ·
<a id="l-dec" href="hvac_nodes_dec21.csv">عقد 21–27 ديسمبر (CSV)</a> ·
<a id="l-tbl-vav" href="cases/packaged_vav/eplustbl.htm">VAV Table.html</a> ·
<a id="l-tbl-ideal" href="cases/ideal/eplustbl.htm">Ideal Table.html</a> ·
<a id="l-tbl-dx1" href="cases/single_speed_dx/eplustbl.htm">Single Speed Table.html</a>
</p>
</section>
<script>
'use strict';
const D = {payload};
const STORAGE_KEY = 'cec_lang';
const COLORS = ['#0d5a50', '#c05621', '#2563eb', '#9333ea'];
const COPY = {{
  ar: {{
    dir: 'rtl', title: 'تقرير مقارنة أنظمة التكييف (HVAC) — EnergyPlus',
    heading: 'تقرير مقارنة أنظمة التكييف (HVAC Systems Comparison)',
    sub: s => 'مبناك (' + s.length_m + '×' + s.width_m + '×' + s.height_m + ' م، ' + (s.floors || 1) + ' طابق، نافذة جنوبية ' + s.window_width_m + '×' + s.window_height_m + ' م، أجهزة ' + s.internal_gain_W + ' واط، إضاءة ' + (s.lighting_W || 0) + ' واط، ثرموستات ' + s.heating_setpoint_C + '–' + s.cooling_setpoint_C + ' °م) · الطقس: ' + (D.weather?.display_name || ''),
    verdictH: 'هل تستطيع أنظمة الـ HVAC تحقيق درجة ضبط الثرموستات؟',
    verdictCols: ['نظام التكييف', 'التدفئة (شتاءً)', 'التبريد (صيفاً)', 'ساعات عدم تحقق التدفئة (سنوياً)', 'ساعات عدم تحقق التبريد (سنوياً)', 'نطاق حرارة يونيو (°م)', 'نطاق حرارة ديسمبر (°م)'],
    sysNames: {{packaged_vav: 'Packaged Rooftop VAV with Reheat', ideal: 'Ideal Loads Air System', single_speed_dx: '1 Spd DX Clg Coil with Diffuser'}},
    yes: 'نعم — يحقق الضبط', no: 'لا — غير قادر',
    verdictNote: (s, vav, dx1) => dx1.meets_heating
      ? 'الخلاصة الهندسية: في هذا المناخ المعتدل شتاءً نجحت الأنظمة الثلاثة في تحقيق ضبط الثرموستات (' + s.heating_setpoint_C + '–' + s.cooling_setpoint_C + ' °م) صيفاً وشتاءً (أدنى حرارة في ديسمبر لنظام 1-Spd DX هي ' + dx1.dec_min_C.toFixed(1) + ' °م مع ' + dx1.annual_unmet_heating_hours + ' ساعة تدفئة غير محققة).'
      : 'الخلاصة الهندسية: نظام Ideal Loads ونظام Packaged Rooftop VAV with Reheat يحققان ضبط الثرموستات (' + s.heating_setpoint_C + '–' + s.cooling_setpoint_C + ' °م) صيفاً وشتاءً. أما نظام 1 Spd DX Clg Coil with Diffuser فيحقق التبريد صيفاً فقط، لكنه يفشل شتاءً في ديسمبر (تنخفض حرارة المنطقة إلى ' + dx1.dec_min_C.toFixed(1) + ' °م مع ' + dx1.annual_unmet_heating_hours + ' ساعة تدفئة غير محققة سنوياً) لأنه يحتوي ملف تبريد فقط بدون ملف تدفئة.',
    euH: 'جداول End Uses المستخرجة من EnergyPlus Table.html (بوحدة GJ)',
    euCol0: 'الاستخدام النهائي (End Use)', euTotal: 'الإجمالي (Total End Uses)',
    juneZoneH: 'أسبوع الصيف (21–27 يونيو): حرارة هواء المنطقة مقارنةً بحد التبريد (°م)',
    juneVavH: 'Packaged VAV — حرارة الهواء قبل ملف التبريد وبعده وهواء المنطقة (21–27 يونيو)',
    juneDx1H: '1-Speed DX — حرارة الهواء قبل ملف التبريد وبعده وهواء المنطقة (21–27 يونيو)',
    decZoneH: 'أسبوع الشتاء (21–27 ديسمبر): حرارة هواء المنطقة مقارنةً بحد التدفئة (°م)',
    decVavH: 'Packaged VAV — حرارة الهواء قبل ملف التبريد وبعده وهواء المنطقة (21–27 ديسمبر)',
    decDx1H: '1-Speed DX — حرارة الهواء قبل ملف التبريد وبعده وهواء المنطقة (21–27 ديسمبر)',
    legIn: 'قبل ملف التبريد (Inlet)', legOut: 'بعد ملف التبريد (Outlet)', legZone: 'هواء المنطقة (Zone Air)', legOutAir: 'الهواء الخارجي',
    filesH: 'الملفات المرفقة (CSV و EnergyPlus Table.html)'
  }},
  en: {{
    dir: 'ltr', title: 'HVAC Systems Comparison Report — EnergyPlus',
    heading: 'HVAC Systems Comparison Report (Annual Energy & Thermal Comfort)',
    sub: s => 'Building (' + s.length_m + '×' + s.width_m + '×' + s.height_m + ' m, ' + (s.floors || 1) + 'F, South window ' + s.window_width_m + '×' + s.window_height_m + ' m, ' + s.internal_gain_W + ' W equip, ' + (s.lighting_W || 0) + ' W lights, thermostat ' + s.heating_setpoint_C + '–' + s.cooling_setpoint_C + ' °C) · Weather: ' + (D.weather?.display_name || ''),
    verdictH: 'Are These HVAC Systems Able to Meet the Zone Thermostat Setting?',
    verdictCols: ['HVAC System', 'Heating (Winter)', 'Cooling (Summer)', 'Annual Unmet Heating (h)', 'Annual Unmet Cooling (h)', 'June 21 Week T (°C)', 'Dec 21 Week T (°C)'],
    sysNames: {{packaged_vav: 'Packaged Rooftop VAV with Reheat', ideal: 'Ideal Loads Air System', single_speed_dx: '1 Spd DX Clg Coil with Diffuser'}},
    yes: 'Yes — Met', no: 'No — Unmet',
    verdictNote: (s, vav, dx1) => dx1.meets_heating
      ? 'Engineering conclusion: Under this mild winter climate, all three HVAC systems meet both heating (' + s.heating_setpoint_C + ' °C) and cooling (' + s.cooling_setpoint_C + ' °C) setpoints year-round (1-Spd DX Dec min ' + dx1.dec_min_C.toFixed(1) + ' °C, ' + dx1.annual_unmet_heating_hours + ' annual unmet heating hours).'
      : 'Engineering conclusion: Ideal Loads and Packaged Rooftop VAV with Reheat meet both heating (' + s.heating_setpoint_C + ' °C) and cooling (' + s.cooling_setpoint_C + ' °C) setpoints year-round. In contrast, 1 Spd DX Clg Coil with Diffuser meets cooling in summer only, and FAILS winter heating in December (zone drops to ' + dx1.dec_min_C.toFixed(1) + ' °C with ' + dx1.annual_unmet_heating_hours + ' annual unmet heating hours) because it has a DX cooling coil and diffuser with no heating coil.',
    euH: 'End Uses Tables Extracted from EnergyPlus Table.html (GJ)',
    euCol0: 'End Use', euTotal: 'Total End Uses',
    juneZoneH: 'Summer Week (June 21–27): Thermal Zone Air Temperature (°C)',
    juneVavH: 'Packaged VAV — Before & After Cooling Coil + Zone Air Temperature (June 21–27)',
    juneDx1H: '1-Speed DX — Before & After Cooling Coil + Zone Air Temperature (June 21–27)',
    decZoneH: 'Winter Week (December 21–27): Thermal Zone Air Temperature (°C)',
    decVavH: 'Packaged VAV — Before & After Cooling Coil + Zone Air Temperature (December 21–27)',
    decDx1H: '1-Speed DX — Before & After Cooling Coil + Zone Air Temperature (December 21–27)',
    legIn: 'Before Cooling Coil (Inlet)', legOut: 'After Cooling Coil (Outlet)', legZone: 'Zone Air Temperature', legOutAir: 'Outdoor Air',
    filesH: 'Deliverable Files (CSV & Native EnergyPlus Table.html)'
  }}
}};

function plotWeek(canvasId, legendId, timestamps, series, refLines) {{
  const leg = document.getElementById(legendId);
  leg.replaceChildren();
  series.forEach((s, idx) => {{
    const sp = document.createElement('span');
    const sw = document.createElement('i'); sw.className = 'swatch'; sw.style.background = COLORS[idx % COLORS.length];
    sp.append(sw, s.label); leg.append(sp);
  }});
  const canvas = document.getElementById(canvasId);
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const allVals = series.flatMap(s => s.values).concat(refLines || []);
  let ymin = Math.min(...allVals), ymax = Math.max(...allVals);
  if (Math.abs(ymax - ymin) < 1) {{ ymin -= 1; ymax += 1; }}
  const pad = (ymax - ymin) * 0.1; ymin -= pad; ymax += pad;
  const L = 66, R = 20, T = 18, B = 34;
  const W = canvas.width - L - R, H = canvas.height - T - B;
  const n = timestamps.length;
  const xOf = i => L + W * i / Math.max(1, n - 1);
  const yOf = v => T + H * (ymax - v) / (ymax - ymin);
  ctx.font = '12px system-ui'; ctx.strokeStyle = '#dce4de'; ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {{
    const v = ymin + (ymax - ymin) * k / 4, y = yOf(v);
    ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(L + W, y); ctx.stroke();
    ctx.fillStyle = '#475b56'; ctx.textAlign = 'right';
    ctx.fillText(v.toFixed(1) + ' °C', L - 6, y + 4);
  }}
  ctx.fillStyle = '#475b56'; ctx.textAlign = 'center';
  for (let i = 0; i < n; i += 24) {{
    ctx.fillText(timestamps[i].slice(5, 10), xOf(i), canvas.height - 10);
  }}
  for (const rv of (refLines || [])) {{
    const yr = yOf(rv);
    ctx.save(); ctx.setLineDash([6, 4]); ctx.strokeStyle = '#6c807a'; ctx.lineWidth = 1.4;
    ctx.beginPath(); ctx.moveTo(L, yr); ctx.lineTo(L + W, yr); ctx.stroke(); ctx.restore();
  }}
  series.forEach((s, idx) => {{
    ctx.strokeStyle = COLORS[idx % COLORS.length]; ctx.lineWidth = 2;
    ctx.beginPath();
    s.values.forEach((v, i) => {{ const x = xOf(i), y = yOf(v); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); }});
    ctx.stroke();
  }});
}}

function fillEndUseTable(tableId, sysKey, c) {{
  const tbl = document.getElementById(tableId);
  tbl.replaceChildren();
  const eu = D.systems[sysKey].end_uses;
  const thead = document.createElement('thead');
  const trH = document.createElement('tr');
  for (const h of [c.euCol0, ...D.cols.map(x => x + ' [GJ]')]) {{
    const th = document.createElement('th'); th.textContent = h; trH.append(th);
  }}
  thead.append(trH); tbl.append(thead);
  const tbody = document.createElement('tbody');
  for (const rowName of D.rows) {{
    const tr = document.createElement('tr');
    const td0 = document.createElement('td'); td0.textContent = rowName; tr.append(td0);
    for (const col of D.cols) {{
      const td = document.createElement('td'); td.textContent = eu.rows[rowName][col].toFixed(2); tr.append(td);
    }}
    tbody.append(tr);
  }}
  tbl.append(tbody);
  const tfoot = document.createElement('tfoot');
  const trF = document.createElement('tr');
  const thF = document.createElement('th'); thF.textContent = c.euTotal; trF.append(thF);
  for (const col of D.cols) {{
    const td = document.createElement('td'); td.textContent = eu.totals[col].toFixed(2); trF.append(td);
  }}
  tfoot.append(trF); tbl.append(tfoot);
}}

function applyLang(lang) {{
  const code = lang === 'en' ? 'en' : 'ar';
  try {{ localStorage.setItem(STORAGE_KEY, code); }} catch {{}}
  const c = COPY[code];
  document.documentElement.lang = code; document.documentElement.dir = c.dir; document.title = c.title;
  document.getElementById('lang-ar').setAttribute('aria-pressed', String(code === 'ar'));
  document.getElementById('lang-en').setAttribute('aria-pressed', String(code === 'en'));
  document.getElementById('print-btn').textContent = code === 'ar' ? 'طباعة / حفظ PDF' : 'Print / Save PDF';
  document.getElementById('heading').textContent = c.heading;
  document.getElementById('sub').textContent = c.sub(D.spec);
  document.getElementById('verdict-h').textContent = c.verdictH;
  const vt = document.getElementById('verdict-table');
  vt.replaceChildren();
  const trH = document.createElement('tr');
  for (const h of c.verdictCols) {{ const th = document.createElement('th'); th.textContent = h; trH.append(th); }}
  vt.append(trH);
  for (const k of ['packaged_vav', 'ideal', 'single_speed_dx']) {{
    const cp = D.systems[k].compliance;
    const tr = document.createElement('tr');
    const tdName = document.createElement('td'); tdName.textContent = c.sysNames[k]; tr.append(tdName);
    for (const ok of [cp.meets_heating, cp.meets_cooling]) {{
      const td = document.createElement('td');
      const sp = document.createElement('span'); sp.className = ok ? 'badge-ok' : 'badge-no'; sp.textContent = ok ? c.yes : c.no;
      td.append(sp); tr.append(td);
    }}
    for (const txt of [
      String(cp.annual_unmet_heating_hours),
      String(cp.annual_unmet_cooling_hours),
      cp.june_min_C.toFixed(1) + ' .. ' + cp.june_max_C.toFixed(1),
      cp.dec_min_C.toFixed(1) + ' .. ' + cp.dec_max_C.toFixed(1)
    ]) {{ const td = document.createElement('td'); td.textContent = txt; tr.append(td); }}
    vt.append(tr);
  }}
  document.getElementById('verdict-note').textContent = c.verdictNote(D.spec, D.systems.packaged_vav.compliance, D.systems.single_speed_dx.compliance);
  document.getElementById('eu-h').textContent = c.euH;
  fillEndUseTable('tbl-vav', 'packaged_vav', c);
  fillEndUseTable('tbl-ideal', 'ideal', c);
  fillEndUseTable('tbl-dx1', 'single_speed_dx', c);
  const tsJune = D.systems.ideal.june21_week.map(r => r.timestamp);
  const tsDec = D.systems.ideal.dec21_week.map(r => r.timestamp);
  document.getElementById('june-zone-h').textContent = c.juneZoneH;
  document.getElementById('june-vav-h').textContent = c.juneVavH;
  document.getElementById('june-dx1-h').textContent = c.juneDx1H;
  document.getElementById('dec-zone-h').textContent = c.decZoneH;
  document.getElementById('dec-vav-h').textContent = c.decVavH;
  document.getElementById('dec-dx1-h').textContent = c.decDx1H;
  const spLines = [D.spec.heating_setpoint_C, D.spec.cooling_setpoint_C];
  plotWeek('ch-june-zone', 'leg-june-zone', tsJune, [
    {{label: 'Ideal', values: D.systems.ideal.june21_week.map(r => r.zone_air_C)}},
    {{label: 'Packaged VAV', values: D.systems.packaged_vav.june21_week.map(r => r.zone_air_C)}},
    {{label: '1-Speed DX', values: D.systems.single_speed_dx.june21_week.map(r => r.zone_air_C)}}
  ], spLines);
  plotWeek('ch-june-vav', 'leg-june-vav', tsJune, [
    {{label: c.legIn, values: D.systems.packaged_vav.june21_week.map(r => r.coil_inlet_C)}},
    {{label: c.legOut, values: D.systems.packaged_vav.june21_week.map(r => r.coil_outlet_C)}},
    {{label: c.legZone, values: D.systems.packaged_vav.june21_week.map(r => r.zone_air_C)}}
  ], spLines);
  plotWeek('ch-june-dx1', 'leg-june-dx1', tsJune, [
    {{label: c.legIn, values: D.systems.single_speed_dx.june21_week.map(r => r.coil_inlet_C)}},
    {{label: c.legOut, values: D.systems.single_speed_dx.june21_week.map(r => r.coil_outlet_C)}},
    {{label: c.legZone, values: D.systems.single_speed_dx.june21_week.map(r => r.zone_air_C)}}
  ], spLines);
  plotWeek('ch-dec-zone', 'leg-dec-zone', tsDec, [
    {{label: 'Ideal', values: D.systems.ideal.dec21_week.map(r => r.zone_air_C)}},
    {{label: 'Packaged VAV', values: D.systems.packaged_vav.dec21_week.map(r => r.zone_air_C)}},
    {{label: '1-Speed DX', values: D.systems.single_speed_dx.dec21_week.map(r => r.zone_air_C)}},
    {{label: c.legOutAir, values: D.systems.ideal.dec21_week.map(r => r.outdoor_air_C)}}
  ], spLines);
  plotWeek('ch-dec-vav', 'leg-dec-vav', tsDec, [
    {{label: c.legIn, values: D.systems.packaged_vav.dec21_week.map(r => r.coil_inlet_C)}},
    {{label: c.legOut, values: D.systems.packaged_vav.dec21_week.map(r => r.coil_outlet_C)}},
    {{label: c.legZone, values: D.systems.packaged_vav.dec21_week.map(r => r.zone_air_C)}}
  ], spLines);
  plotWeek('ch-dec-dx1', 'leg-dec-dx1', tsDec, [
    {{label: c.legIn, values: D.systems.single_speed_dx.dec21_week.map(r => r.coil_inlet_C)}},
    {{label: c.legOut, values: D.systems.single_speed_dx.dec21_week.map(r => r.coil_outlet_C)}},
    {{label: c.legZone, values: D.systems.single_speed_dx.dec21_week.map(r => r.zone_air_C)}}
  ], spLines);
  document.getElementById('files-h').textContent = c.filesH;
}}

let saved = 'ar';
try {{ const v = localStorage.getItem(STORAGE_KEY); if (v === 'en' || v === 'ar') saved = v; }} catch {{}}
document.getElementById('print-btn').addEventListener('click', () => window.print());
document.getElementById('lang-ar').addEventListener('click', () => applyLang('ar'));
document.getElementById('lang-en').addEventListener('click', () => applyLang('en'));
applyLang(saved);
</script>
</html>'''
    (review / 'hvac_report.html').write_text(html_text, encoding='utf-8')


def run_hvac_comparison(package, review, run, payload, config, weather_path=None, weather_meta=None):
    spec = validate_hvac_spec(payload)
    wmeta = weather_meta or default_ottawa_weather(package)
    identity = read(package / 'data/engine_identity.json')
    engine, idd = verify_engine_paths(config, identity)
    if weather_path is None:
        weather = package / 'data/Ottawa_CWEC_2016.epw'
        require(sha(weather) == identity['weather_sha256'], 'Installed weather identity changed.')
    else:
        weather = Path(weather_path)
        require(weather.is_file() and sha(weather) == wmeta['sha256'], 'Uploaded weather file changed or missing.')

    results = {}
    counts_by_sys = {}
    for sys_key in HVAC_SYSTEMS:
        idf_text, _ = generate_hvac_idf(sys_key, spec, weather_meta=wmeta)
        work = run / sys_key
        inp, out = work / 'input', work / 'output'
        inp.mkdir(parents=True)
        out.mkdir()
        diag = review / 'cases' / sys_key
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
            for filename in LOGS + ('eplustbl.htm',):
                if (out / filename).is_file():
                    shutil.copyfile(out / filename, diag / filename)
        errors = (diag / 'eplusout.err').read_text(encoding='utf-8', errors='replace')
        counts = error_counts(errors)
        require(not (counts['severe_message_markers'] or counts['fatal_message_markers']),
                f'Severe or fatal EnergyPlus diagnostics in HVAC system {sys_key}.')
        require('Completed Successfully' in (diag / 'eplusout.end').read_text(encoding='utf-8', errors='replace'),
                f'Normal EnergyPlus end marker missing for HVAC system {sys_key}.')
        counts_by_sys[sys_key] = counts
        results[sys_key] = _extract_system_sql(out / 'eplusout.sql', config, spec, sys_key)

    _write_csv_exports(review, results)
    _write_hvac_report(review, spec, results, weather_meta=wmeta)
    summary = {
        'status': 'workflow_completed',
        'spec': spec,
        'weather': wmeta,
        'sbc_compliance': evaluate_sbc_compliance(spec, weather_meta=wmeta),
        'engine_message_counts': counts_by_sys,
        'systems': results,
    }
    dump(review / 'hvac_summary.json', summary)
    return summary

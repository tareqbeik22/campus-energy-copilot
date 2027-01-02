"""Native Multi-Zone 3D gbXML -> EnergyPlus 24.1.0 IDF Translator & Runner.

Translates Autodesk Revit gbXML (.xml) exports with multiple rooms/spaces
(2 to 120+ zones) directly into a complete EnergyPlus 24.1.0 IDF using only
Python's standard library (zero external dependencies):
  - True 3D PlanarGeometry/PolyLoop surface geometry with Revit sliver &
    duplicate-vertex sanitization and right-hand outward normal verification.
  - Inter-zone thermal coupling via AdjacentSpaceId: shared interior walls,
    interior floors, and ceilings generate mirrored paired EnergyPlus Surface
    objects with reversed vertex winding.
  - Subsurface (window/door/skylight) coplanarity projection onto parent wall
    plane plus automatic 1.5 cm perimeter inset when Revit exports curtain
    walls flush with parent wall edges.
  - Exterior shading surfaces (surfaceType="Shade") -> Shading:Building:Detailed.
  - Multi-layer gbXML Constructions/Layers/Materials and WindowTypes mapped
    to EnergyPlus Material / Material:NoMass / WindowMaterial:SimpleGlazingSystem.
  - Per-zone internal gains (Lights, ElectricEquipment, People, Infiltration),
    Saudi/Campus operating schedules, independent ZoneControl:Thermostat, and
    ZoneHVAC:IdealLoadsAirSystem per zone (Phase 1).
  - Runs real EnergyPlus 24.1.0 on the active EPW weather file and produces
    per-zone annual heating/cooling loads, EUI (kWh/m2-yr), peak kW, monthly
    totals, zone air temperature bounds, CSV export, and bilingual HTML report.
"""

import csv
import html
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import time
import xml.etree.ElementTree as ET

from building_profiles import (
    VALID_SCHEDULE_PROFILES,
    evaluate_sbc_compliance,
    schedule_compact_idf,
)
from gbxml_importer import (
    GBXML_MAX_BYTES,
    _AREA_TO_M2,
    _LENGTH_TO_M,
    _VOL_TO_M3,
    _find_child,
    _iter_children,
    _k_to_si,
    _local,
    _power_density_to_w_m2,
    _r_to_si,
    _suggest_schedule,
    _suggest_weather,
    _text_float,
    _u_to_si,
    sanitize_gbxml_filename,
)
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from runtime_resources import energyplus_paths, platform_resources
from simulate_box import LOGS
from weather_epw import default_ottawa_weather

MAX_MULTIZONE_SPACES = 120
VALID_MZ_TIMESTEPS = (1, 2, 4, 6)
MIN_SURFACE_AREA_M2 = 0.01
MIN_OPENING_AREA_M2 = 0.02

VALID_MZ_HVAC_SYSTEMS = ('ideal_loads', 'packaged_vav', 'ptac_split')

MULTIZONE_DEFAULTS = {
    'schedule_profile': 'auto',
    'hvac_system': 'ideal_loads',
    'heating_setpoint_C': 20.0,
    'cooling_setpoint_C': 24.0,
    'infiltration_ach': 0.35,
    'north_axis_deg': 0.0,
    'overhang_depth_m': 0.0,
    'overhang_height_above_m': 0.0,
    'overhang_left_ext_m': 0.0,
    'overhang_right_ext_m': 0.0,
    'timesteps_per_hour': 2,
    'cop': 3.0,
    'tariff_sar_kwh': 0.18,
    'fallback_thermal_mass': 'medium',
    'terrain': 'Suburbs',
    'solar_distribution': 'auto',
    'ground_temperatures_C': None,
    'equipment_radiant_fraction': 0.30,
}

VALID_MZ_FALLBACK_MASS = ('light', 'medium', 'heavy')
VALID_MZ_TERRAINS = ('Country', 'Suburbs', 'City', 'Ocean', 'Urban')
VALID_MZ_SOLAR_DIST = ('auto', 'FullExterior', 'FullInteriorAndExterior')
DEFAULT_MZ_GROUND_TEMPS_C = (20.0, 20.0, 20.0, 21.0, 22.0, 23.0, 24.0, 24.0, 23.0, 22.0, 21.0, 20.0)


def _density_to_si(val, unit_str):
    low = (unit_str or '').strip().lower()
    if 'lb' in low or 'ft' in low:
        return val * 16.01846337
    return val


def _cp_to_si(val, unit_str):
    low = (unit_str or '').strip().lower()
    if 'btu' in low or 'lb' in low:
        return val * 4186.8
    if 'kj' in low:
        return val * 1000.0
    return val


def _roughness_to_ep(val):
    raw = str(val or '').strip().lower().replace(' ', '').replace('-', '').replace('_', '')
    mapping = {
        'veryrough': 'VeryRough',
        'rough': 'Rough',
        'mediumrough': 'MediumRough',
        'mediumsmooth': 'MediumSmooth',
        'smooth': 'Smooth',
        'verysmooth': 'VerySmooth',
    }
    return mapping.get(raw, 'MediumRough')


def _gas_type_to_ep(val):
    raw = str(val or 'Air').strip().lower()
    if 'argon' in raw:
        return 'Argon'
    if 'krypton' in raw:
        return 'Krypton'
    if 'xenon' in raw:
        return 'Xenon'
    return 'Air'


# ---------------------------------------------------------------------------
# 3D Vector & Polygon Geometry Helpers
# ---------------------------------------------------------------------------

def _vsub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vadd(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _vscale(v, s):
    return (v[0] * s, v[1] * s, v[2] * s)


def _vdot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vcross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vnorm(v):
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _vunit(v):
    n = _vnorm(v)
    return (v[0] / n, v[1] / n, v[2] / n) if n > 1e-12 else (0.0, 0.0, 0.0)


def _centroid(pts):
    n = len(pts)
    if n == 0:
        return (0.0, 0.0, 0.0)
    return (
        sum(p[0] for p in pts) / n,
        sum(p[1] for p in pts) / n,
        sum(p[2] for p in pts) / n,
    )


def _newell_normal_and_area(pts):
    """Compute polygon outward normal (unit vector) and area via Newell's method."""
    if len(pts) < 3:
        return (0.0, 0.0, 0.0), 0.0
    nx = ny = nz = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1, z1 = pts[i]
        x2, y2, z2 = pts[(i + 1) % n]
        nx += (y1 - y2) * (z1 + z2)
        ny += (z1 - z2) * (x1 + x2)
        nz += (x1 - x2) * (y1 + y2)
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag < 1e-12:
        return (0.0, 0.0, 0.0), 0.0
    return (nx / mag, ny / mag, nz / mag), 0.5 * mag


def _clean_polyloop(raw_pts, tol=1e-4):
    """Remove duplicate consecutive vertices and colinear intermediate points."""
    dedup = []
    for p in raw_pts:
        if not dedup or _vnorm(_vsub(p, dedup[-1])) > tol:
            dedup.append(p)
    if len(dedup) > 1 and _vnorm(_vsub(dedup[0], dedup[-1])) <= tol:
        dedup.pop()
    if len(dedup) < 3:
        return []
    cleaned = []
    n = len(dedup)
    for i in range(n):
        prev_p = dedup[(i - 1) % n]
        curr_p = dedup[i]
        next_p = dedup[(i + 1) % n]
        v1 = _vsub(curr_p, prev_p)
        v2 = _vsub(next_p, curr_p)
        if _vnorm(_vcross(v1, v2)) > 1e-6:
            cleaned.append(curr_p)
    return cleaned if len(cleaned) >= 3 else dedup


def _extract_polyloop_pts(elem, len_scale):
    """Read 3D coordinates from <PlanarGeometry><PolyLoop> scaled to meters."""
    pg = _find_child(elem, 'PlanarGeometry')
    if pg is None:
        return []
    loop = _find_child(pg, 'PolyLoop')
    if loop is None:
        return []
    pts = []
    for cp in _iter_children(loop, 'CartesianPoint'):
        coords = [_text_float(c) for c in _iter_children(cp, 'Coordinate')]
        if len(coords) >= 3 and all(v is not None for v in coords[:3]):
            pts.append((coords[0] * len_scale, coords[1] * len_scale, coords[2] * len_scale))
    return _clean_polyloop(pts)


def _project_and_inset_opening(op_pts, parent_pts, parent_normal, parent_area):
    """Project opening vertices onto parent wall plane and inset slightly if flush."""
    p0 = parent_pts[0]
    projected = []
    for pt in op_pts:
        d = _vdot(_vsub(pt, p0), parent_normal)
        projected.append(_vsub(pt, _vscale(parent_normal, d)))
    op_n, op_area = _newell_normal_and_area(projected)
    if op_area < MIN_OPENING_AREA_M2:
        return None, 0.0
    if _vdot(op_n, parent_normal) < 0:
        projected = list(reversed(projected))
    # EnergyPlus requires subsurfaces to sit strictly inside parent surfaces.
    if op_area >= 0.94 * parent_area:
        c = _centroid(projected)
        shrink = math.sqrt((0.90 * parent_area) / op_area)
        projected = [_vadd(c, _vscale(_vsub(pt, c), shrink)) for pt in projected]
        _, op_area = _newell_normal_and_area(projected)
    else:
        # Subtle 1 cm inward inset when vertices sit exactly on parent boundary.
        c = _centroid(projected)
        span = max((_vnorm(_vsub(pt, c)) for pt in projected), default=1.0)
        if span > 0.25:
            scale = max(0.96, (span - 0.015) / span)
            if scale < 0.999 and op_area > 0.80 * parent_area:
                projected = [_vadd(c, _vscale(_vsub(pt, c), scale)) for pt in projected]
                _, op_area = _newell_normal_and_area(projected)
    return projected, op_area


def _synthesize_opening_on_parent(parent_pts, parent_normal, op_w, op_h, slot_idx=0, slot_count=1):
    """Project a RectangularGeometry opening neatly onto a parent 3D wall polygon."""
    c = _centroid(parent_pts)
    # Build orthonormal (u, v) axes in the parent wall plane.
    up_ref = (0.0, 0.0, 1.0) if abs(parent_normal[2]) < 0.9 else (0.0, 1.0, 0.0)
    u = _vunit(_vcross(up_ref, parent_normal))
    v = _vunit(_vcross(parent_normal, u))
    us = [_vdot(_vsub(pt, c), u) for pt in parent_pts]
    vs = [_vdot(_vsub(pt, c), v) for pt in parent_pts]
    u_min, u_max = min(us), max(us)
    v_min, v_max = min(vs), max(vs)
    wall_w = u_max - u_min
    wall_h = v_max - v_min
    if wall_w < 0.3 or wall_h < 0.3:
        return None, 0.0
    slot_w = (wall_w - 0.16) / max(1, slot_count)
    w_eff = min(op_w, max(0.2, slot_w - 0.08))
    h_eff = min(op_h, max(0.2, wall_h - 0.16))
    u_center = u_min + 0.08 + slot_w * (slot_idx + 0.5)
    v_center = 0.5 * (v_min + v_max)
    hw, hh = 0.5 * w_eff, 0.5 * h_eff
    quad = [
        _vadd(c, _vadd(_vscale(u, u_center - hw), _vscale(v, v_center - hh))),
        _vadd(c, _vadd(_vscale(u, u_center + hw), _vscale(v, v_center - hh))),
        _vadd(c, _vadd(_vscale(u, u_center + hw), _vscale(v, v_center + hh))),
        _vadd(c, _vadd(_vscale(u, u_center - hw), _vscale(v, v_center + hh))),
    ]
    qn, qa = _newell_normal_and_area(quad)
    if _vdot(qn, parent_normal) < 0:
        quad = list(reversed(quad))
    return quad, qa


def _ep_name(raw, fallback, used):
    """Sanitize a string into a unique ASCII EnergyPlus object name."""
    cleaned = re.sub(r'[^A-Za-z0-9 _\-]+', '_', str(raw or '')).strip(' _-')
    cleaned = re.sub(r'\s+', ' ', cleaned)
    if not cleaned:
        cleaned = fallback
    base = cleaned[:52]
    cand = base
    idx = 2
    while cand.lower() in used:
        cand = f'{base[:46]}_{idx}'
        idx += 1
    used.add(cand.lower())
    return cand


def _fmt_vertices(pts):
    """Format 3D polygon vertices with 6 decimal places to prevent vertex loss at oblique angles (G-02)."""
    lines = []
    for i, (x, y, z) in enumerate(pts):
        sep = ';' if i == len(pts) - 1 else ','
        lines.append(f'  {x:.6f}, {y:.6f}, {z:.6f}{sep}')
    return '\n'.join(lines)


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ---------------------------------------------------------------------------
# gbXML Full 3D Parser & Multi-Zone Model Extractor
# ---------------------------------------------------------------------------

def parse_multizone_gbxml(raw_bytes, filename='revit_multizone.xml'):
    """Parse a multi-zone gbXML file into full 3D spaces, surfaces, couplings, and constructions."""
    require(isinstance(raw_bytes, (bytes, bytearray)) and 0 < len(raw_bytes) <= GBXML_MAX_BYTES,
            'Provide a non-empty gbXML (.xml) file up to 15 MB.')
    head = bytes(raw_bytes[:4096]).decode('utf-8', errors='ignore').lower()
    require('<!doctype' not in head and '<!entity' not in head,
            'Rejected gbXML containing DOCTYPE/ENTITY declarations.')
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise ValueError(f'Invalid XML syntax in gbXML file: {exc}') from exc
    require(_local(root.tag).lower() == 'gbxml',
            'Root XML element must be <gbXML> exported from Autodesk Revit or compatible BIM software.')

    len_scale = _LENGTH_TO_M.get((root.attrib.get('lengthUnit') or 'meters').strip().lower(), 1.0)
    area_scale = _AREA_TO_M2.get((root.attrib.get('areaUnit') or 'squaremeters').strip().lower(), len_scale ** 2)
    vol_scale = _VOL_TO_M3.get((root.attrib.get('volumeUnit') or 'cubicmeters').strip().lower(), len_scale ** 3)

    # 1. Materials, Layers, Constructions, WindowTypes (N-02: full thermal mass & ordered layers)
    materials_by_id = {}
    for mat in _iter_children(root, 'Material'):
        mid = mat.attrib.get('id')
        if not mid:
            continue
        mname_el = _find_child(mat, 'Name')
        mname = mname_el.text.strip() if (mname_el is not None and mname_el.text) else mid
        rough_el = _find_child(mat, 'Roughness')
        rough_val = rough_el.attrib.get('value') if rough_el is not None else None
        if not rough_val and rough_el is not None and rough_el.text:
            rough_val = rough_el.text.strip()
        roughness = _roughness_to_ep(rough_val)

        r_node = _find_child(mat, 'R-value')
        r_explicit = (
            _r_to_si(_text_float(r_node), r_node.attrib.get('unit'))
            if (r_node is not None and (_text_float(r_node) or 0) > 0)
            else None
        )
        t_node = _find_child(mat, 'Thickness')
        k_node = _find_child(mat, 'Conductivity')
        d_node = _find_child(mat, 'Density')
        cp_node = _find_child(mat, 'SpecificHeat')

        t_m = (
            _text_float(t_node) * _LENGTH_TO_M.get((t_node.attrib.get('unit') or 'meters').strip().lower(), len_scale)
            if (t_node is not None and (_text_float(t_node) or 0) > 0)
            else None
        )
        k_si = (
            _k_to_si(_text_float(k_node), k_node.attrib.get('unit'))
            if (k_node is not None and (_text_float(k_node) or 0) > 0)
            else None
        )
        d_si = (
            _density_to_si(_text_float(d_node), d_node.attrib.get('unit'))
            if (d_node is not None and (_text_float(d_node) or 0) > 0)
            else None
        )
        cp_si = (
            _cp_to_si(_text_float(cp_node), cp_node.attrib.get('unit'))
            if (cp_node is not None and (_text_float(cp_node) or 0) > 0)
            else None
        )

        # Absorptance (optional gbXML tags; defaults match EnergyPlus Material defaults).
        thermal_abs, solar_abs, visible_abs = 0.9, 0.6, 0.6
        for abs_el in _iter_children(mat, 'Absorptance'):
            av = _text_float(abs_el)
            if av is None or not (0.0 <= av <= 1.0):
                continue
            atype = (abs_el.attrib.get('type') or '').strip().lower()
            if 'ir' in atype or 'therm' in atype:
                thermal_abs = av
            elif 'vis' in atype:
                visible_abs = av
            elif 'solar' in atype:
                solar_abs = av
            else:
                solar_abs = av
                visible_abs = av
        for tag_name, attr_key in (
            ('ThermalAbsorptance', 'thermal'),
            ('SolarAbsorptance', 'solar'),
            ('VisibleAbsorptance', 'visible'),
        ):
            el = _find_child(mat, tag_name)
            av = _text_float(el) if el is not None else None
            if av is not None and 0.0 <= av <= 1.0:
                if attr_key == 'thermal':
                    thermal_abs = av
                elif attr_key == 'solar':
                    solar_abs = av
                else:
                    visible_abs = av

        if t_m and k_si and d_si and cp_si:
            materials_by_id[mid] = {
                'id': mid,
                'name': mname,
                'is_nomass': False,
                'roughness': roughness,
                'thickness_m': t_m,
                'conductivity_w_mk': k_si,
                'density_kg_m3': d_si,
                'specific_heat_j_kgk': cp_si,
                'r_value': t_m / k_si,
                'thermal_abs': thermal_abs,
                'solar_abs': solar_abs,
                'visible_abs': visible_abs,
            }
        elif r_explicit and r_explicit > 0:
            materials_by_id[mid] = {
                'id': mid,
                'name': mname,
                'is_nomass': True,
                'roughness': roughness,
                'r_value': r_explicit,
                'thermal_abs': thermal_abs,
                'solar_abs': solar_abs,
                'visible_abs': visible_abs,
            }
        elif t_m and k_si:
            materials_by_id[mid] = {
                'id': mid,
                'name': mname,
                'is_nomass': True,
                'roughness': roughness,
                'r_value': t_m / k_si,
                'thermal_abs': thermal_abs,
                'solar_abs': solar_abs,
                'visible_abs': visible_abs,
            }

    layers_mats = {}
    for lay in _iter_children(root, 'Layer'):
        lid = lay.attrib.get('id')
        if not lid:
            continue
        mlist = [
            materials_by_id[mref.attrib.get('materialIdRef')]
            for mref in _iter_children(lay, 'MaterialId')
            if mref.attrib.get('materialIdRef') in materials_by_id
        ]
        if mlist:
            layers_mats[lid] = mlist

    constructions = {}
    for con in _iter_children(root, 'Construction'):
        cid = con.attrib.get('id')
        if not cid:
            continue
        cname_el = _find_child(con, 'Name')
        cname = cname_el.text.strip() if (cname_el is not None and cname_el.text) else cid
        r_node = _find_child(con, 'R-value')
        u_node = _find_child(con, 'U-value')
        con_layers = []
        for lref in _iter_children(con, 'LayerId'):
            lid = lref.attrib.get('layerIdRef')
            if lid in layers_mats:
                con_layers.extend(layers_mats[lid])
        r_val = None
        if con_layers:
            r_val = sum(m['r_value'] for m in con_layers)
        elif r_node is not None and (_text_float(r_node) or 0) > 0:
            r_val = _r_to_si(_text_float(r_node), r_node.attrib.get('unit'))
        elif u_node is not None and (_text_float(u_node) or 0) > 0:
            u_si = _u_to_si(_text_float(u_node), u_node.attrib.get('unit'))
            r_val = max(0.05, (1.0 / u_si) - 0.17)
        if r_val is not None:
            constructions[cid] = {
                'id': cid,
                'name': cname,
                'r_value': _clamp(r_val, 0.05, 50.0),
                'layers': con_layers,
            }

    window_types = {}
    for wt in _iter_children(root, 'WindowType'):
        wid = wt.attrib.get('id')
        if not wid:
            continue
        wname_el = _find_child(wt, 'Name')
        wname = wname_el.text.strip() if (wname_el is not None and wname_el.text) else wid
        u_node = _find_child(wt, 'U-value')
        u_si = _u_to_si(_text_float(u_node), u_node.attrib.get('unit')) if (u_node is not None and _text_float(u_node)) else 2.2
        shgc = 0.35
        for s_node in _iter_children(wt, 'SolarHeatGainCoeff'):
            sv = _text_float(s_node)
            if sv is not None and 0.05 <= sv <= 0.99:
                if s_node.attrib.get('solarIncidentAngle') in ('0', '0.0', None):
                    shgc = sv
                    break
                shgc = sv
        # N-04 (MZ): parse detailed <Glaze> and <Gap> optical layers when present.
        glazing_layers = []
        for ch in wt:
            ltag = _local(ch.tag)
            if ltag == 'Glaze':
                t_el = _find_child(ch, 'Thickness')
                t_m = (
                    _text_float(t_el) * _LENGTH_TO_M.get((t_el.attrib.get('unit') or 'meters').strip().lower(), len_scale)
                    if (t_el is not None and (_text_float(t_el) or 0) > 0)
                    else 0.003
                )
                k_el = _find_child(ch, 'Conductivity')
                k_si = _k_to_si(_text_float(k_el), k_el.attrib.get('unit')) if (k_el is not None and (_text_float(k_el) or 0) > 0) else 0.9
                sol_t = _text_float(ch, 'SolarTransmittance')
                vis_t = _text_float(ch, 'VisibleTransmittance')
                if sol_t is None or vis_t is None:
                    continue
                sol_rf = sol_rb = 0.075
                for rf in _iter_children(ch, 'SolarReflectance'):
                    rv = _text_float(rf)
                    if rv is not None:
                        side = (rf.attrib.get('side') or '').strip().lower()
                        if side == 'back':
                            sol_rb = rv
                        else:
                            sol_rf = rv
                            if not side:
                                sol_rb = rv
                vis_rf = vis_rb = 0.08
                for rf in _iter_children(ch, 'VisibleReflectance'):
                    rv = _text_float(rf)
                    if rv is not None:
                        side = (rf.attrib.get('side') or '').strip().lower()
                        if side == 'back':
                            vis_rb = rv
                        else:
                            vis_rf = rv
                            if not side:
                                vis_rb = rv
                ir_t = 0.0
                for tr in _iter_children(ch, 'Transmittance'):
                    if 'ir' in (tr.attrib.get('type') or '').lower() or 'infra' in (tr.attrib.get('type') or '').lower():
                        tv = _text_float(tr)
                        if tv is not None:
                            ir_t = tv
                em_f = em_b = 0.84
                for em in _iter_children(ch, 'Emittance'):
                    ev = _text_float(em)
                    if ev is not None:
                        side = (em.attrib.get('side') or '').strip().lower()
                        if side == 'back':
                            em_b = ev
                        else:
                            em_f = ev
                            if not side:
                                em_b = ev
                glazing_layers.append({
                    'kind': 'glaze',
                    'id': ch.attrib.get('id') or f'gl_{len(glazing_layers)+1}',
                    'thickness_m': t_m,
                    'conductivity_w_mk': k_si,
                    'solar_trans': _clamp(sol_t, 0.0, 1.0),
                    'solar_refl_f': _clamp(sol_rf, 0.0, 1.0),
                    'solar_refl_b': _clamp(sol_rb, 0.0, 1.0),
                    'vis_trans': _clamp(vis_t, 0.0, 1.0),
                    'vis_refl_f': _clamp(vis_rf, 0.0, 1.0),
                    'vis_refl_b': _clamp(vis_rb, 0.0, 1.0),
                    'ir_trans': _clamp(ir_t, 0.0, 1.0),
                    'ir_emis_f': _clamp(em_f, 0.0, 1.0),
                    'ir_emis_b': _clamp(em_b, 0.0, 1.0),
                })
            elif ltag == 'Gap':
                t_el = _find_child(ch, 'Thickness')
                t_m = (
                    _text_float(t_el) * _LENGTH_TO_M.get((t_el.attrib.get('unit') or 'meters').strip().lower(), len_scale)
                    if (t_el is not None and (_text_float(t_el) or 0) > 0)
                    else 0.012
                )
                glazing_layers.append({
                    'kind': 'gap',
                    'id': ch.attrib.get('id') or f'gp_{len(glazing_layers)+1}',
                    'gas_type': _gas_type_to_ep(ch.attrib.get('gas') or 'Air'),
                    'thickness_m': t_m,
                })
        window_types[wid] = {
            'id': wid,
            'name': wname,
            'u_value': _clamp(u_si, 0.5, 6.0),
            'shgc': _clamp(shgc, 0.1, 0.9),
            'glazing_layers': glazing_layers if any(g['kind'] == 'glaze' for g in glazing_layers) else [],
        }

    # 2. Campus, Location, Building, Storeys, Spaces
    campus = _find_child(root, 'Campus')
    require(campus is not None, 'gbXML file is missing <Campus> element.')
    loc_node = _find_child(campus, 'Location')
    loc_name_el = _find_child(loc_node, 'Name') if loc_node is not None else None
    loc_name = loc_name_el.text.strip() if (loc_name_el is not None and loc_name_el.text) else 'Revit Site'
    lat = _text_float(loc_node, 'Latitude') if loc_node is not None else None
    lon = _text_float(loc_node, 'Longitude') if loc_node is not None else None
    cad_az_raw = (_text_float(loc_node, 'CADModelAzimuth') if loc_node is not None else None)
    if cad_az_raw is None:
        cad_az_raw = _text_float(campus, 'CADModelAzimuth')
    cad_az_present = cad_az_raw is not None
    cad_az_deg = round(float(cad_az_raw) % 360.0, 3) if cad_az_present else 0.0

    bldg = _find_child(campus, 'Building')
    require(bldg is not None, 'gbXML file is missing <Building> element.')
    bldg_type = bldg.attrib.get('buildingType', '') or 'General'
    bldg_name_el = _find_child(bldg, 'Name')
    bldg_name = bldg_name_el.text.strip() if (bldg_name_el is not None and bldg_name_el.text) else 'Revit Multi-Zone Building'

    storeys = {}
    for st in _iter_children(bldg, 'BuildingStorey'):
        sid = st.attrib.get('id')
        if not sid:
            continue
        sn_el = _find_child(st, 'Name')
        level_raw = _text_float(st, 'Level')
        storeys[sid] = {
            'id': sid,
            'name': sn_el.text.strip() if (sn_el is not None and sn_el.text) else sid,
            'level_m': (level_raw * len_scale) if level_raw is not None else 0.0,
        }

    used_zone_names = set()
    spaces = {}
    space_order = []
    for idx, sp in enumerate(_iter_children(bldg, 'Space'), start=1):
        sp_id = sp.attrib.get('id') or f'space_{idx}'
        sn_el = _find_child(sp, 'Name')
        display_name = sn_el.text.strip() if (sn_el is not None and sn_el.text) else sp_id
        ep_zname = _ep_name(display_name, f'Zone_{idx:02d}', used_zone_names)
        a_raw = _text_float(sp, 'Area')
        v_raw = _text_float(sp, 'Volume')
        area_m2 = (a_raw * area_scale) if (a_raw and a_raw > 0) else 0.0
        vol_m3 = (v_raw * vol_scale) if (v_raw and v_raw > 0) else 0.0
        lpd_node = _find_child(sp, 'LightPowerPerArea')
        lpd = _power_density_to_w_m2(_text_float(lpd_node), lpd_node.attrib.get('unit')) if (lpd_node is not None and _text_float(lpd_node) is not None) else 8.0
        epd_node = _find_child(sp, 'EquipPowerPerArea')
        epd = _power_density_to_w_m2(_text_float(epd_node), epd_node.attrib.get('unit')) if (epd_node is not None and _text_float(epd_node) is not None) else 6.0
        ppl = _text_float(sp, 'PeopleNumber')
        people = max(0.0, ppl) if (ppl is not None and ppl >= 0) else round(area_m2 / 15.0, 2)
        st_ref = sp.attrib.get('buildingStoreyIdRef')
        storey_name = storeys[st_ref]['name'] if st_ref in storeys else 'Level 1'
        storey_z = storeys[st_ref]['level_m'] if st_ref in storeys else 0.0
        spaces[sp_id] = {
            'id': sp_id,
            'display_name': display_name,
            'zone_name': ep_zname,
            'storey_id': st_ref,
            'storey_name': storey_name,
            'storey_z_m': storey_z,
            'area_m2': area_m2,
            'volume_m3': vol_m3,
            'lpd_w_m2': _clamp(lpd, 0.0, 60.0),
            'epd_w_m2': _clamp(epd, 0.0, 100.0),
            'people': _clamp(people, 0.0, 500.0),
            'surface_pts': [],
            'floor_area_from_surfs': 0.0,
        }
        space_order.append(sp_id)

    require(len(spaces) >= 1, 'No <Space> elements found in gbXML file.')
    require(len(spaces) <= MAX_MULTIZONE_SPACES,
            f'gbXML contains {len(spaces)} spaces; maximum supported per run is {MAX_MULTIZONE_SPACES}.')

    # 3. Parse raw surfaces & associate vertices with AdjacentSpaceId
    raw_surfaces = []
    shades = []
    diag = {
        'total_raw_surfaces': 0,
        'exterior_surfaces': 0,
        'coupled_interior_pairs': 0,
        'adiabatic_surfaces': 0,
        'shading_surfaces': 0,
        'windows_translated': 0,
        'skipped_slivers': 0,
        'skipped_unlinked_surfaces': 0,
        'flipped_normals': 0,
        'skipped_invalid_openings': 0,
    }

    for s_idx, surf in enumerate(_iter_children(campus, 'Surface'), start=1):
        diag['total_raw_surfaces'] += 1
        sid = surf.attrib.get('id') or f'surf_{s_idx}'
        stype = (surf.attrib.get('surfaceType') or '').strip()
        cid = surf.attrib.get('constructionIdRef')
        pts = _extract_polyloop_pts(surf, len_scale)
        if not pts:
            diag['skipped_slivers'] += 1
            continue
        normal, area = _newell_normal_and_area(pts)
        if area < MIN_SURFACE_AREA_M2:
            diag['skipped_slivers'] += 1
            continue
        if stype == 'Shade':
            shades.append({'id': sid, 'pts': pts, 'area': area})
            continue
        adj_ids = []
        for adj in _iter_children(surf, 'AdjacentSpaceId'):
            ref = adj.attrib.get('spaceIdRef')
            if ref in spaces and ref not in adj_ids:
                adj_ids.append(ref)
        if not adj_ids:
            diag['skipped_unlinked_surfaces'] += 1
            continue
        for ref in adj_ids:
            spaces[ref]['surface_pts'].extend(pts)
            if stype in ('SlabOnGrade', 'ExteriorFloor', 'RaisedFloor', 'UndergroundSlab', 'InteriorFloor'):
                spaces[ref]['floor_area_from_surfs'] += area
        rg = _find_child(surf, 'RectangularGeometry')
        az = _text_float(rg, 'Azimuth') if rg is not None else None
        openings = []
        for o_idx, op in enumerate(_iter_children(surf, 'Opening'), start=1):
            otype = (op.attrib.get('openingType') or '').strip()
            low_t = otype.lower()
            if 'air' in low_t:
                continue
            op_pts = _extract_polyloop_pts(op, len_scale)
            op_rg = _find_child(op, 'RectangularGeometry')
            op_w = (_text_float(op_rg, 'Width') or 0.0) * len_scale if op_rg is not None else 0.0
            op_h = (_text_float(op_rg, 'Height') or 0.0) * len_scale if op_rg is not None else 0.0
            is_door = ('door' in low_t and 'glass' not in low_t)
            openings.append({
                'id': op.attrib.get('id') or f'{sid}_op_{o_idx}',
                'opening_type': otype,
                'is_door': is_door,
                'wt_id': op.attrib.get('windowTypeIdRef'),
                'pts': op_pts,
                'rect_w': op_w,
                'rect_h': op_h,
            })
        raw_surfaces.append({
            'id': sid,
            'stype': stype,
            'cid': cid,
            'pts': pts,
            'normal': normal,
            'area': area,
            'az': az,
            'adj_ids': adj_ids,
            'openings': openings,
        })

    # Compute 3D centroid per space and detect whether true 3D AdjacentSpaceId geometry exists.
    linked_space_ids = {ref for s in raw_surfaces for ref in s['adj_ids']}
    translation_mode = 'true_3d_adjacent' if len(linked_space_ids) > 0 else 'synthesized_spaces'

    for sp_id, sp in spaces.items():
        if sp['area_m2'] <= 0:
            sp['area_m2'] = max(4.0, sp['floor_area_from_surfs'] or 25.0)
        if sp['volume_m3'] <= 0:
            sp['volume_m3'] = sp['area_m2'] * 3.0
        sp['centroid'] = _centroid(sp['surface_pts']) if sp['surface_pts'] else (0.0, 0.0, sp['storey_z_m'] + 1.5)

    # 4. Build EnergyPlus Surfaces (True 3D or Synthesized fallback for spaces lacking AdjacentSpaceId)
    ep_surfaces = []
    ep_openings = []
    used_surf_names = set()
    used_op_names = set()

    if translation_mode == 'true_3d_adjacent':
        # Keep only spaces that actually own surfaces so EnergyPlus never sees an empty zone.
        active_space_ids = [sid for sid in space_order if sid in linked_space_ids]
        for s in raw_surfaces:
            stype = s['stype']
            pts = list(s['pts'])
            normal = s['normal']
            adj = s['adj_ids']

            if len(adj) >= 2:
                # Coupled inter-zone interior wall / floor / ceiling between Space A and Space B!
                sp_a, sp_b = spaces[adj[0]], spaces[adj[1]]
                sc = _centroid(pts)
                is_horizontal = abs(normal[2]) > 0.7 or stype in ('InteriorFloor', 'Ceiling')
                if is_horizontal:
                    # Determine which space is above vs below.
                    z_a, z_b = sp_a['centroid'][2], sp_b['centroid'][2]
                    if z_b >= z_a:
                        lower_sp, upper_sp = sp_a, sp_b
                    else:
                        lower_sp, upper_sp = sp_b, sp_a
                    # Ceiling of lower space points UP (+Z); floor of upper space points DOWN (-Z).
                    if normal[2] < 0:
                        pts = list(reversed(pts))
                        normal = _vscale(normal, -1.0)
                        diag['flipped_normals'] += 1
                    name_low = _ep_name(f"{s['id']}_{lower_sp['zone_name']}", f"IntCeil_{len(ep_surfaces)+1}", used_surf_names)
                    name_up = _ep_name(f"{s['id']}_{upper_sp['zone_name']}", f"IntFlr_{len(ep_surfaces)+2}", used_surf_names)
                    ep_surfaces.append({
                        'name': name_low, 'ep_type': 'Ceiling', 'zone': lower_sp['zone_name'],
                        'bc': 'Surface', 'bc_obj': name_up, 'sun': 'NoSun', 'wind': 'NoWind',
                        'construction_role': 'interior_floor', 'cid': s['cid'], 'pts': pts,
                        'reverse_construction': False,
                    })
                    ep_surfaces.append({
                        'name': name_up, 'ep_type': 'Floor', 'zone': upper_sp['zone_name'],
                        'bc': 'Surface', 'bc_obj': name_low, 'sun': 'NoSun', 'wind': 'NoWind',
                        'construction_role': 'interior_floor', 'cid': s['cid'], 'pts': list(reversed(pts)),
                        'reverse_construction': True,
                    })
                else:
                    # Interior partition wall: orient A's surface normal pointing from A toward B.
                    vec_ab = _vsub(sp_b['centroid'], sp_a['centroid'])
                    if _vnorm(vec_ab) > 1e-4 and _vdot(normal, vec_ab) < 0:
                        pts = list(reversed(pts))
                        normal = _vscale(normal, -1.0)
                        diag['flipped_normals'] += 1
                    name_a = _ep_name(f"{s['id']}_{sp_a['zone_name']}", f"IntWall_{len(ep_surfaces)+1}", used_surf_names)
                    name_b = _ep_name(f"{s['id']}_{sp_b['zone_name']}", f"IntWall_{len(ep_surfaces)+2}", used_surf_names)
                    ep_surfaces.append({
                        'name': name_a, 'ep_type': 'Wall', 'zone': sp_a['zone_name'],
                        'bc': 'Surface', 'bc_obj': name_b, 'sun': 'NoSun', 'wind': 'NoWind',
                        'construction_role': 'interior_wall', 'cid': s['cid'], 'pts': pts,
                        'reverse_construction': False,
                    })
                    ep_surfaces.append({
                        'name': name_b, 'ep_type': 'Wall', 'zone': sp_b['zone_name'],
                        'bc': 'Surface', 'bc_obj': name_a, 'sun': 'NoSun', 'wind': 'NoWind',
                        'construction_role': 'interior_wall', 'cid': s['cid'], 'pts': list(reversed(pts)),
                        'reverse_construction': True,
                    })
                diag['coupled_interior_pairs'] += 1
            else:
                # Single AdjacentSpaceId: Exterior, Ground, or Adiabatic interior surface
                sp = spaces[adj[0]]
                sc = _centroid(pts)
                if stype == 'Roof':
                    ep_type, bc, sun, wind, role = 'Roof', 'Outdoors', 'SunExposed', 'WindExposed', 'roof'
                    if normal[2] < 0:
                        pts = list(reversed(pts))
                        normal = _vscale(normal, -1.0)
                        diag['flipped_normals'] += 1
                    diag['exterior_surfaces'] += 1
                elif stype in ('SlabOnGrade', 'UndergroundSlab'):
                    ep_type, bc, sun, wind, role = 'Floor', 'Ground', 'NoSun', 'NoWind', 'floor'
                    if normal[2] > 0:
                        pts = list(reversed(pts))
                        normal = _vscale(normal, -1.0)
                        diag['flipped_normals'] += 1
                    diag['exterior_surfaces'] += 1
                elif stype in ('ExteriorFloor', 'RaisedFloor'):
                    ep_type, bc, sun, wind, role = 'Floor', 'Outdoors', 'NoSun', 'WindExposed', 'floor'
                    if normal[2] > 0:
                        pts = list(reversed(pts))
                        normal = _vscale(normal, -1.0)
                        diag['flipped_normals'] += 1
                    diag['exterior_surfaces'] += 1
                elif stype in ('ExteriorWall', 'UndergroundWall'):
                    ep_type = 'Wall'
                    bc = 'Ground' if stype == 'UndergroundWall' else 'Outdoors'
                    sun = 'NoSun' if stype == 'UndergroundWall' else 'SunExposed'
                    wind = 'NoWind' if stype == 'UndergroundWall' else 'WindExposed'
                    role = 'wall'
                    flipped = False
                    if s['az'] is not None:
                        rad = math.radians(s['az'])
                        exp_n = (math.sin(rad), math.cos(rad), 0.0)
                        if _vdot(normal, exp_n) < -0.25:
                            flipped = True
                    else:
                        out_vec = _vsub(sc, sp['centroid'])
                        if _vdot(normal, out_vec) < -1e-4:
                            flipped = True
                    if flipped:
                        pts = list(reversed(pts))
                        normal = _vscale(normal, -1.0)
                        diag['flipped_normals'] += 1
                    diag['exterior_surfaces'] += 1
                else:
                    # Single-sided InteriorWall / InteriorFloor / Ceiling / Air -> Adiabatic
                    is_horiz = abs(normal[2]) > 0.7 or stype in ('InteriorFloor', 'Ceiling')
                    if is_horiz:
                        ep_type = 'Ceiling' if sc[2] >= sp['centroid'][2] else 'Floor'
                        role = 'interior_floor'
                        if (ep_type == 'Ceiling' and normal[2] < 0) or (ep_type == 'Floor' and normal[2] > 0):
                            pts = list(reversed(pts))
                            normal = _vscale(normal, -1.0)
                            diag['flipped_normals'] += 1
                    else:
                        ep_type, role = 'Wall', 'interior_wall'
                        if _vdot(normal, _vsub(sc, sp['centroid'])) < -1e-4:
                            pts = list(reversed(pts))
                            normal = _vscale(normal, -1.0)
                            diag['flipped_normals'] += 1
                    bc, sun, wind = 'Adiabatic', 'NoSun', 'NoWind'
                    diag['adiabatic_surfaces'] += 1

                sname = _ep_name(f"{s['id']}_{sp['zone_name']}", f"Surf_{len(ep_surfaces)+1}", used_surf_names)
                ep_surfaces.append({
                    'name': sname, 'ep_type': ep_type, 'zone': sp['zone_name'],
                    'bc': bc, 'bc_obj': '', 'sun': sun, 'wind': wind,
                    'construction_role': role, 'cid': s['cid'], 'pts': pts,
                })

                # Translate openings (windows/skylights/doors) on exterior walls/roofs
                if bc == 'Outdoors' and s['openings']:
                    rect_only = [op for op in s['openings'] if not op['pts'] and op['rect_w'] > 0 and op['rect_h'] > 0]
                    r_slot = 0
                    for op in s['openings']:
                        if op['pts']:
                            op_pts, op_a = _project_and_inset_opening(op['pts'], pts, normal, s['area'])
                        elif op['rect_w'] > 0 and op['rect_h'] > 0:
                            op_pts, op_a = _synthesize_opening_on_parent(
                                pts, normal, op['rect_w'], op['rect_h'], r_slot, len(rect_only)
                            )
                            r_slot += 1
                        else:
                            op_pts, op_a = None, 0.0
                        if not op_pts or op_a < MIN_OPENING_AREA_M2:
                            diag['skipped_invalid_openings'] += 1
                            continue
                        oname = _ep_name(op['id'], f"Win_{len(ep_openings)+1}", used_op_names)
                        ep_openings.append({
                            'name': oname,
                            'ep_type': 'Door' if op['is_door'] else 'Window',
                            'parent': sname,
                            'wt_id': op['wt_id'],
                            'pts': op_pts,
                            'area': op_a,
                        })
                        diag['windows_translated'] += 1
    else:
        # Synthesize clean stacked/adjacent 3D zones for simplified gbXML files that omitted AdjacentSpaceId.
        active_space_ids = list(space_order)
        by_storey = {}
        for sid in active_space_ids:
            by_storey.setdefault(spaces[sid]['storey_z_m'], []).append(sid)
        sorted_zs = sorted(by_storey.keys())
        default_wt_id = next(iter(window_types), None)
        for z_idx, z_base in enumerate(sorted_zs):
            x_cursor = 0.0
            for i_sp, sid in enumerate(by_storey[z_base]):
                sp = spaces[sid]
                a = max(4.0, sp['area_m2'])
                h = _clamp(sp['volume_m3'] / a if sp['volume_m3'] > 0 else 3.2, 2.2, 6.0)
                w_sp = math.sqrt(a / 1.4)
                l_sp = a / w_sp
                x0, x1 = x_cursor, x_cursor + l_sp
                y0, y1 = 0.0, w_sp
                z0, z1 = z_base, z_base + h
                x_cursor = x1 + 1.0
                zname = sp['zone_name']
                box_surfs = [
                    ('South', 'Wall', 'Outdoors', 'SunExposed', 'WindExposed', 'wall',
                     [(x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)]),
                    ('East', 'Wall', 'Outdoors', 'SunExposed', 'WindExposed', 'wall',
                     [(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)]),
                    ('North', 'Wall', 'Outdoors', 'SunExposed', 'WindExposed', 'wall',
                     [(x1, y1, z0), (x0, y1, z0), (x0, y1, z1), (x1, y1, z1)]),
                    ('West', 'Wall', 'Outdoors', 'SunExposed', 'WindExposed', 'wall',
                     [(x0, y1, z0), (x0, y0, z0), (x0, y0, z1), (x0, y1, z1)]),
                    ('Roof', 'Roof', 'Outdoors' if z_idx == len(sorted_zs) - 1 else 'Adiabatic',
                     'SunExposed' if z_idx == len(sorted_zs) - 1 else 'NoSun',
                     'WindExposed' if z_idx == len(sorted_zs) - 1 else 'NoWind', 'roof',
                     [(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]),
                    ('Floor', 'Floor', 'Ground' if z_idx == 0 else 'Adiabatic',
                     'NoSun', 'NoWind', 'floor',
                     [(x0, y1, z0), (x1, y1, z0), (x1, y0, z0), (x0, y0, z0)]),
                ]
                for tag, ep_t, bc, sun, wind, role, pts in box_surfs:
                    sname = _ep_name(f'{zname}_{tag}', f'S_{len(ep_surfaces)+1}', used_surf_names)
                    ep_surfaces.append({
                        'name': sname, 'ep_type': ep_t, 'zone': zname,
                        'bc': bc, 'bc_obj': '', 'sun': sun, 'wind': wind,
                        'construction_role': role, 'cid': None, 'pts': pts,
                    })
                    if bc in ('Outdoors', 'Ground'):
                        diag['exterior_surfaces'] += 1
                    else:
                        diag['adiabatic_surfaces'] += 1
                    if tag == 'South':
                        win_w = max(0.6, l_sp * 0.4)
                        win_h = max(0.8, min(1.8, h - 1.0))
                        wx0 = x0 + (l_sp - win_w) / 2.0
                        wz0 = z0 + 0.8
                        oname = _ep_name(f'{zname}_SouthWin', f'W_{len(ep_openings)+1}', used_op_names)
                        ep_openings.append({
                            'name': oname, 'ep_type': 'Window', 'parent': sname,
                            'wt_id': default_wt_id,
                            'pts': [(wx0, y0, wz0), (wx0 + win_w, y0, wz0),
                                    (wx0 + win_w, y0, wz0 + win_h), (wx0, y0, wz0 + win_h)],
                            'area': win_w * win_h,
                        })
                        diag['windows_translated'] += 1

    diag['shading_surfaces'] = len(shades)
    active_spaces = [spaces[sid] for sid in active_space_ids]
    require(len(active_spaces) >= 1 and len(ep_surfaces) >= 4,
            'Could not extract valid 3D thermal zones from the gbXML file.')

    model_out = {
        'filename': sanitize_gbxml_filename(filename),
        'building_name': bldg_name,
        'building_type': bldg_type,
        'location_name': loc_name,
        'latitude': lat,
        'longitude': lon,
        'cad_model_azimuth_deg': cad_az_deg,
        'cad_model_azimuth_present': cad_az_present,
        'suggested_schedule': _suggest_schedule(bldg_type),
        'suggested_weather': _suggest_weather(lat, lon),
        'translation_mode': translation_mode,
        'storeys_count': max(1, len(storeys)),
        'spaces': active_spaces,
        'surfaces': ep_surfaces,
        'openings': ep_openings,
        'shades': shades,
        'constructions': constructions,
        'window_types': window_types,
        'diagnostics': diag,
        'total_floor_area_m2': round(sum(sp['area_m2'] for sp in active_spaces), 2),
        'total_volume_m3': round(sum(sp['volume_m3'] for sp in active_spaces), 2),
        'total_window_area_m2': round(sum(op['area'] for op in ep_openings if op['ep_type'] == 'Window'), 2),
    }
    model_out['geometry_validation'] = validate_gbxml_geometry(model_out)
    return model_out


def validate_gbxml_geometry(model):
    """Ladybug/Honeybee-style pre-flight BIM geometry validator for 3D gbXML models.

    Checks 7 geometry & topology rules before EnergyPlus runs:
      1. 3D Zone bounding-box overlaps (intersecting room volumes > 0.01 m3)
      2. Non-planar polygons (vertex out-of-plane deviation > 10 mm)
      3. Watertight zone enclosure (floor + ceiling/roof + >= 3 walls per zone)
      4. Subsurface window-exceeds-parent-wall overflow or flush collision
      5. Coupled interior partition reciprocity & area parity
      6. Auto-repaired Revit defects (flipped normals, slivers, invalid openings)
      7. Per-zone status map ('ok' | 'warn' | 'error') for 3D viewer coloring
    """
    spaces = model.get('spaces') or []
    surfaces = model.get('surfaces') or []
    openings = model.get('openings') or []
    diag = model.get('diagnostics') or {}

    issues = []  # {'severity': 'error'|'warning'|'info', 'code', 'ar', 'en', 'zones': [...]}
    zone_status = {sp['id']: 'ok' for sp in spaces}
    zone_notes = {sp['id']: [] for sp in spaces}
    zname_to_sid = {sp['zone_name']: sp['id'] for sp in spaces}
    zname_to_disp = {sp['zone_name']: sp['display_name'] for sp in spaces}

    def mark_zone(sid, sev, note_en):
        if sid not in zone_status:
            return
        if sev == 'error':
            zone_status[sid] = 'error'
        elif sev == 'warning' and zone_status[sid] != 'error':
            zone_status[sid] = 'warn'
        if note_en:
            zone_notes[sid].append(note_en)

    # Compute per-zone 3D bounding boxes & surface tallies
    by_zone = {sp['zone_name']: [] for sp in spaces}
    surf_by_name = {}
    for s in surfaces:
        surf_by_name[s['name']] = s
        by_zone.setdefault(s['zone'], []).append(s)

    bboxes = {}
    for sp in spaces:
        zn = sp['zone_name']
        pts = [p for s in by_zone.get(zn, []) for p in s.get('pts', [])]
        if pts:
            bboxes[sp['id']] = (
                min(p[0] for p in pts), max(p[0] for p in pts),
                min(p[1] for p in pts), max(p[1] for p in pts),
                min(p[2] for p in pts), max(p[2] for p in pts),
            )

    # 1. Check 3D zone volume overlaps
    overlap_count = 0
    for i in range(len(spaces)):
        s1 = spaces[i]
        b1 = bboxes.get(s1['id'])
        if not b1:
            continue
        for j in range(i + 1, len(spaces)):
            s2 = spaces[j]
            b2 = bboxes.get(s2['id'])
            if not b2:
                continue
            dx = min(b1[1], b2[1]) - max(b1[0], b2[0])
            dy = min(b1[3], b2[3]) - max(b1[2], b2[2])
            dz = min(b1[5], b2[5]) - max(b1[4], b2[4])
            if dx > 0.05 and dy > 0.05 and dz > 0.05 and (dx * dy * dz) > 0.01:
                vol = dx * dy * dz
                overlap_count += 1
                mark_zone(s1['id'], 'error', f'Overlaps {s2["display_name"]} ({vol:.2f} m³)')
                mark_zone(s2['id'], 'error', f'Overlaps {s1["display_name"]} ({vol:.2f} m³)')
                issues.append({
                    'severity': 'error',
                    'code': 'zone_overlap',
                    'ar': f'تداخل ثلاثي الأبعاد بين «{s1["display_name"]}» و«{s2["display_name"]}» بحجم {vol:.2f} m³ — راجع حدود الغرف في Revit.',
                    'en': f'3D volume overlap between "{s1["display_name"]}" and "{s2["display_name"]}" ({vol:.2f} m³) — check room boundaries in Revit.',
                    'zones': [s1['id'], s2['id']],
                })

    # 2. Check surface planarity (> 10 mm out-of-plane deviation) & duplicate coplanar faces
    non_planar_count = 0
    seen_centroids = {}
    dup_surf_count = 0
    for s in surfaces:
        pts = s.get('pts') or []
        sid = zname_to_sid.get(s['zone'])
        if len(pts) >= 4:
            normal, area = _newell_normal_and_area(pts)
            if area > 1e-6:
                cx = sum(p[0] for p in pts) / len(pts)
                cy = sum(p[1] for p in pts) / len(pts)
                cz = sum(p[2] for p in pts) / len(pts)
                max_dev = max(
                    abs((p[0] - cx) * normal[0] + (p[1] - cy) * normal[1] + (p[2] - cz) * normal[2])
                    for p in pts
                )
                if max_dev > 0.010:
                    non_planar_count += 1
                    mark_zone(sid, 'error', f'Non-planar {s["name"]} ({max_dev*1000:.0f} mm)')
                    issues.append({
                        'severity': 'error',
                        'code': 'non_planar_surface',
                        'ar': f'السطح «{s["name"]}» في «{zname_to_disp.get(s["zone"], s["zone"])}» غير مستوٍ (انحراف {max_dev*1000:.1f} mm > 10 mm).',
                        'en': f'Surface "{s["name"]}" in "{zname_to_disp.get(s["zone"], s["zone"])}" is non-planar ({max_dev*1000:.1f} mm > 10 mm tolerance).',
                        'zones': [sid] if sid else [],
                    })
                ckey = (s['zone'], round(cx, 2), round(cy, 2), round(cz, 2), round(area, 2))
                if ckey in seen_centroids:
                    dup_surf_count += 1
                    mark_zone(sid, 'warning', f'Duplicate surface {s["name"]}')
                    issues.append({
                        'severity': 'warning',
                        'code': 'duplicate_surface',
                        'ar': f'تكرار محتمل للسطح «{s["name"]}» مع «{seen_centroids[ckey]}» في نفس الغرفة.',
                        'en': f'Potential duplicate surface "{s["name"]}" overlapping "{seen_centroids[ckey]}" in the same zone.',
                        'zones': [sid] if sid else [],
                    })
                else:
                    seen_centroids[ckey] = s['name']

    # 3. Check watertight enclosure per zone (Floor + Roof/Ceiling + >=3 Walls)
    unclosed_count = 0
    for sp in spaces:
        zsurfs = by_zone.get(sp['zone_name'], [])
        n_wall = sum(1 for s in zsurfs if s['ep_type'] == 'Wall')
        n_floor = sum(1 for s in zsurfs if s['ep_type'] == 'Floor')
        n_ceil = sum(1 for s in zsurfs if s['ep_type'] in ('Roof', 'Ceiling'))
        missing = []
        if n_floor == 0:
            missing.append(('أرضية', 'Floor'))
        if n_ceil == 0:
            missing.append(('سقف', 'Roof/Ceiling'))
        if n_wall < 3:
            missing.append((f'جدران محيطية (موجود {n_wall})', f'Walls (only {n_wall})'))
        if missing:
            unclosed_count += 1
            m_ar = '، '.join(x[0] for x in missing)
            m_en = ', '.join(x[1] for x in missing)
            mark_zone(sp['id'], 'error', f'Open zone missing: {m_en}')
            issues.append({
                'severity': 'error',
                'code': 'unclosed_zone',
                'ar': f'الغرفة «{sp["display_name"]}» غير مغلقة حرارياً — ينقصها: {m_ar}.',
                'en': f'Zone "{sp["display_name"]}" is not watertight — missing: {m_en}.',
                'zones': [sp['id']],
            })

    # 4. Check subsurface window-exceeds-parent-surface overflow
    win_overflow_count = 0
    for op in openings:
        parent = surf_by_name.get(op['parent'])
        if not parent:
            continue
        _, p_area = _newell_normal_and_area(parent['pts'])
        p_pts = parent['pts']
        px0, px1 = min(p[0] for p in p_pts) - 0.03, max(p[0] for p in p_pts) + 0.03
        py0, py1 = min(p[1] for p in p_pts) - 0.03, max(p[1] for p in p_pts) + 0.03
        pz0, pz1 = min(p[2] for p in p_pts) - 0.03, max(p[2] for p in p_pts) + 0.03
        outside_box = any(not (px0 <= q[0] <= px1 and py0 <= q[1] <= py1 and pz0 <= q[2] <= pz1) for q in op['pts'])
        if outside_box or (p_area > 0 and op['area'] >= 0.96 * p_area):
            win_overflow_count += 1
            sid = zname_to_sid.get(parent['zone'])
            mark_zone(sid, 'warning', f'Window {op["name"]} near/outside wall edge')
            issues.append({
                'severity': 'warning',
                'code': 'window_overflow',
                'ar': f'النافذة «{op["name"]}» ملاصقة أو تتجاوز حدود الجدار الحاضن «{op["parent"]}» (تحتاج تقليص حافة في Revit أو تم تكييفها تلقائياً).',
                'en': f'Opening "{op["name"]}" is flush with or extends past parent surface "{op["parent"]}".',
                'zones': [sid] if sid else [],
            })

    # 5. Check interior adjacency reciprocity
    adj_mismatch_count = 0
    for s in surfaces:
        if s['bc'] == 'Surface':
            mate = surf_by_name.get(s['bc_obj'])
            if not mate or mate.get('bc_obj') != s['name']:
                adj_mismatch_count += 1
                sid = zname_to_sid.get(s['zone'])
                mark_zone(sid, 'error', f'Unmatched interior partition {s["name"]}')
                issues.append({
                    'severity': 'error',
                    'code': 'adjacency_mismatch',
                    'ar': f'السطح الداخلي «{s["name"]}» يشير إلى سطح مقابل غير متطابق ({s["bc_obj"]}).',
                    'en': f'Interior surface "{s["name"]}" points to non-reciprocal mate "{s["bc_obj"]}".',
                    'zones': [sid] if sid else [],
                })

    # 6. Auto-repaired Revit diagnostics summary (informational warnings)
    auto_repairs = []
    if diag.get('flipped_normals', 0) > 0:
        auto_repairs.append((
            f'تم تصحيح اتجاه {diag["flipped_normals"]} سطحاً مقلوباً تلقائياً (Flipped Normals).',
            f'Auto-fixed {diag["flipped_normals"]} inverted surface normal(s).',
        ))
    if diag.get('skipped_slivers', 0) > 0:
        auto_repairs.append((
            f'تم استبعاد {diag["skipped_slivers"]} شظية سطحية مجهرية (< 0.01 m²).',
            f'Removed {diag["skipped_slivers"]} micro-sliver surface(s) (< 0.01 m²).',
        ))
    if diag.get('skipped_invalid_openings', 0) > 0:
        auto_repairs.append((
            f'تم تجاوز/تنظيف {diag["skipped_invalid_openings"]} فتحة غير صالحة أو خارج حدود الجدار.',
            f'Sanitized/skipped {diag["skipped_invalid_openings"]} invalid/out-of-bounds opening(s).',
        ))
    for ar_txt, en_txt in auto_repairs:
        issues.append({'severity': 'info', 'code': 'auto_repaired', 'ar': ar_txt, 'en': en_txt, 'zones': []})

    err_cnt = sum(1 for i in issues if i['severity'] == 'error')
    warn_cnt = sum(1 for i in issues if i['severity'] == 'warning')
    score = max(0, 100 - err_cnt * 20 - warn_cnt * 6)
    status = 'error' if err_cnt > 0 else ('warning' if warn_cnt > 0 else 'valid')

    return {
        'status': status,
        'score': score,
        'errors_count': err_cnt,
        'warnings_count': warn_cnt,
        'auto_repairs_count': len(auto_repairs),
        'checks': {
            'zone_overlaps': overlap_count,
            'non_planar_surfaces': non_planar_count,
            'duplicate_surfaces': dup_surf_count,
            'unclosed_zones': unclosed_count,
            'window_overflows': win_overflow_count,
            'adjacency_mismatches': adj_mismatch_count,
        },
        'issues': issues[:30],
        'zone_statuses': zone_status,
        'zone_notes': zone_notes,
        'summary_ar': (
            f'فحص هندسة BIM: سليم وجاهز للمحاكاة ({score}/100 · 0 أخطاء تداخل أو ثغرات).'
            if status == 'valid'
            else f'فحص هندسة BIM ({score}/100): رُصد {err_cnt} خطأ حرج و{warn_cnt} تحذير — راجع التفاصيل أدناه.'
        ),
        'summary_en': (
            f'BIM Geometry Validator: Clean & simulation-ready ({score}/100 · 0 overlaps, gaps, or non-planar defects).'
            if status == 'valid'
            else f'BIM Geometry Validator ({score}/100): {err_cnt} critical error(s) and {warn_cnt} warning(s) detected — review below.'
        ),
    }


# ---------------------------------------------------------------------------
# Multi-Zone EnergyPlus 24.1.0 IDF Generator
# ---------------------------------------------------------------------------

def validate_multizone_options(payload, parsed_model):
    merged = {**MULTIZONE_DEFAULTS, **(payload or {})}
    sched = merged.get('schedule_profile', 'auto')
    if sched == 'auto' or not sched:
        sched = parsed_model['suggested_schedule']
    require(sched in VALID_SCHEDULE_PROFILES,
            f'schedule_profile must be one of: {", ".join(VALID_SCHEDULE_PROFILES)}.')
    hvac_sys = str(merged.get('hvac_system') or 'ideal_loads').strip().lower()
    require(hvac_sys in VALID_MZ_HVAC_SYSTEMS,
            f'hvac_system must be one of: {", ".join(VALID_MZ_HVAC_SYSTEMS)}.')
    heat_sp = float(merged['heating_setpoint_C'])
    cool_sp = float(merged['cooling_setpoint_C'])
    infil = float(merged['infiltration_ach'])
    # G-01: Default north_axis_deg to gbXML CADModelAzimuth when caller did not explicitly override it.
    explicit_north = (payload or {}).get('north_axis_deg') if isinstance(payload, dict) else None
    if explicit_north is None:
        north_deg = float((parsed_model or {}).get('cad_model_azimuth_deg', 0.0) or 0.0)
    else:
        north_deg = float(explicit_north)
    overhang_m = float(merged.get('overhang_depth_m', 0.0) or 0.0)
    overhang_h_above = float(merged.get('overhang_height_above_m', 0.0) or 0.0)
    overhang_l_ext = float(merged.get('overhang_left_ext_m', 0.0) or 0.0)
    overhang_r_ext = float(merged.get('overhang_right_ext_m', 0.0) or 0.0)
    tph = int(merged['timesteps_per_hour'])
    cop = float(merged['cop'])
    tariff = float(merged['tariff_sar_kwh'])
    fb_mass = str(merged.get('fallback_thermal_mass') or 'medium').strip().lower()
    terrain = str(merged.get('terrain') or 'Suburbs').strip()
    solar_dist = str(merged.get('solar_distribution') or 'auto').strip()
    eq_rad = float(merged.get('equipment_radiant_fraction', 0.30))
    ground_temps_raw = merged.get('ground_temperatures_C')
    ground_temps = None
    if ground_temps_raw is not None:
        require(isinstance(ground_temps_raw, (list, tuple)) and len(ground_temps_raw) == 12,
                'ground_temperatures_C must be a list of 12 monthly floats.')
        ground_temps = [round(float(v), 2) for v in ground_temps_raw]
        require(all(-30.0 <= v <= 50.0 for v in ground_temps),
                'ground_temperatures_C values must be in [-30, 50].')
    require(15.0 <= heat_sp <= 24.0, 'heating_setpoint_C must be in [15, 24].')
    require(21.0 <= cool_sp <= 30.0, 'cooling_setpoint_C must be in [21, 30].')
    require(cool_sp >= heat_sp + 1.0, 'cooling_setpoint_C must be at least 1.0 C above heating_setpoint_C.')
    require(0.0 <= infil <= 3.0, 'infiltration_ach must be in [0, 3].')
    require(0.0 <= north_deg <= 360.0, 'north_axis_deg must be in [0, 360].')
    require(0.0 <= overhang_m <= 3.0, 'overhang_depth_m must be in [0, 3.0].')
    require(0.0 <= overhang_h_above <= 5.0, 'overhang_height_above_m must be in [0, 5.0].')
    require(0.0 <= overhang_l_ext <= 5.0, 'overhang_left_ext_m must be in [0, 5.0].')
    require(0.0 <= overhang_r_ext <= 5.0, 'overhang_right_ext_m must be in [0, 5.0].')
    require(tph in VALID_MZ_TIMESTEPS, f'timesteps_per_hour must be one of {VALID_MZ_TIMESTEPS}.')
    require(1.0 <= cop <= 8.0, 'cop must be in [1.0, 8.0].')
    require(0.01 <= tariff <= 5.0, 'tariff_sar_kwh must be in [0.01, 5.0].')
    require(fb_mass in VALID_MZ_FALLBACK_MASS, f'fallback_thermal_mass must be one of {VALID_MZ_FALLBACK_MASS}.')
    require(terrain in VALID_MZ_TERRAINS, f'terrain must be one of {VALID_MZ_TERRAINS}.')
    require(solar_dist in VALID_MZ_SOLAR_DIST, f'solar_distribution must be one of {VALID_MZ_SOLAR_DIST}.')
    require(0.0 <= eq_rad <= 0.9, 'equipment_radiant_fraction must be in [0.0, 0.9].')
    raw_zo = (payload or {}).get('zone_overrides') if isinstance(payload, dict) else None
    clean_zo = {}
    if raw_zo is not None:
        require(isinstance(raw_zo, dict), 'zone_overrides must be a JSON object.')
        require(len(raw_zo) <= 200, 'zone_overrides supports at most 200 zones.')
        for zkey, zcfg in raw_zo.items():
            require(isinstance(zkey, str) and zkey.strip(), 'zone_overrides keys must be non-empty strings.')
            require(len(zkey.strip()) <= 80, 'zone_overrides key too long (max 80 chars).')
            require(isinstance(zcfg, dict), f'zone_overrides[{zkey}] must be an object.')
            entry = {}
            if zcfg.get('label') is not None:
                lbl = str(zcfg['label']).strip()
                if lbl:
                    entry['label'] = lbl[:40]
            z_heat_eff = heat_sp
            z_cool_eff = cool_sp
            if zcfg.get('heating_setpoint_C') is not None and zcfg.get('heating_setpoint_C') != '':
                zh = float(zcfg['heating_setpoint_C'])
                require(15.0 <= zh <= 24.0, f'zone_overrides[{zkey}].heating_setpoint_C must be in [15, 24].')
                entry['heating_setpoint_C'] = round(zh, 2)
                z_heat_eff = entry['heating_setpoint_C']
            if zcfg.get('cooling_setpoint_C') is not None and zcfg.get('cooling_setpoint_C') != '':
                zc = float(zcfg['cooling_setpoint_C'])
                require(21.0 <= zc <= 30.0, f'zone_overrides[{zkey}].cooling_setpoint_C must be in [21, 30].')
                entry['cooling_setpoint_C'] = round(zc, 2)
                z_cool_eff = entry['cooling_setpoint_C']
            if 'heating_setpoint_C' in entry or 'cooling_setpoint_C' in entry:
                require(
                    z_cool_eff >= z_heat_eff + 1.0,
                    f'zone_overrides[{zkey}]: cooling_setpoint_C ({z_cool_eff}) must be at least 1.0 C above heating_setpoint_C ({z_heat_eff}).',
                )
            for fld, lo, hi, nd in (
                ('lpd_w_m2', 0.0, 60.0, 3),
                ('epd_w_m2', 0.0, 100.0, 3),
                ('people', 0.0, 500.0, 2),
                ('infiltration_ach', 0.0, 3.0, 4),
            ):
                if zcfg.get(fld) is not None and zcfg.get(fld) != '':
                    val = float(zcfg[fld])
                    require(lo <= val <= hi, f'zone_overrides[{zkey}].{fld} must be in [{lo}, {hi}].')
                    entry[fld] = round(val, nd)
            if entry:
                clean_zo[zkey.strip()] = entry
    return {
        'schedule_profile': sched,
        'hvac_system': hvac_sys,
        'heating_setpoint_C': round(heat_sp, 2),
        'cooling_setpoint_C': round(cool_sp, 2),
        'infiltration_ach': round(infil, 3),
        'north_axis_deg': round(north_deg, 2),
        'overhang_depth_m': round(overhang_m, 3),
        'overhang_height_above_m': round(overhang_h_above, 3),
        'overhang_left_ext_m': round(overhang_l_ext, 3),
        'overhang_right_ext_m': round(overhang_r_ext, 3),
        'timesteps_per_hour': tph,
        'cop': round(cop, 2),
        'tariff_sar_kwh': round(tariff, 3),
        'fallback_thermal_mass': fb_mass,
        'terrain': terrain,
        'solar_distribution': solar_dist,
        'ground_temperatures_C': ground_temps,
        'equipment_radiant_fraction': round(eq_rad, 3),
        'zone_overrides': clean_zo,
    }


def generate_multizone_idf(model, options, weather_meta):
    """Build a complete multi-zone EnergyPlus 24.1.0 IDF from a parsed gbXML 3D model."""
    site_name = f"{weather_meta.get('city', 'Custom')} {weather_meta.get('country', '')}".replace(',', ' ').strip() or 'Custom Site'

    # 1. Build thermally accurate constructions from gbXML layers + explicit fallback mass (N-01, N-02)
    used_con_names = set()
    used_mat_names = {'gypsum_13mm', 'concrete_75mm', 'wood_door_40mm'}
    con_id_to_ep = {}
    con_layer_mats = {}
    con_rev_ep = {}
    mat_id_to_ep = {}
    mat_blocks = []
    con_blocks = []

    def add_nomass_construction(ep_con_name, r_total, symmetric_mass='gypsum'):
        # Symmetric 3-layer fallback construction used ONLY when gbXML lacks explicit layer properties.
        if symmetric_mass == 'concrete':
            r_layer = 0.075 / 1.40
            r_ins = max(0.05, r_total - 2.0 * r_layer)
            m_ins = f'{ep_con_name}_Ins'
            mat_blocks.append(f'Material:NoMass, {m_ins}, MediumRough, {r_ins:.5f}, 0.9, 0.7, 0.7;')
            con_blocks.append(f'Construction, {ep_con_name}, Concrete_75mm, {m_ins}, Concrete_75mm;')
        else:
            r_layer = 0.013 / 0.16
            r_ins = max(0.05, r_total - 2.0 * r_layer)
            m_ins = f'{ep_con_name}_Ins'
            mat_blocks.append(f'Material:NoMass, {m_ins}, MediumRough, {r_ins:.5f}, 0.9, 0.7, 0.7;')
            con_blocks.append(f'Construction, {ep_con_name}, Gypsum_13mm, {m_ins}, Gypsum_13mm;')

    def ensure_ep_material(mat_dict):
        mid = mat_dict['id']
        if mid in mat_id_to_ep:
            return mat_id_to_ep[mid]
        mname = _ep_name(mat_dict.get('name') or mid, f'Mat_{len(mat_id_to_ep)+1}', used_mat_names)
        mat_id_to_ep[mid] = mname
        if mat_dict.get('is_nomass'):
            mat_blocks.append(
                f"Material:NoMass, {mname}, {mat_dict['roughness']}, "
                f"{mat_dict['r_value']:.5f}, {mat_dict['thermal_abs']:.3f}, "
                f"{mat_dict['solar_abs']:.3f}, {mat_dict['visible_abs']:.3f};"
            )
        else:
            mat_blocks.append(
                f"Material, {mname}, {mat_dict['roughness']}, "
                f"{mat_dict['thickness_m']:.6f}, {mat_dict['conductivity_w_mk']:.6f}, "
                f"{mat_dict['density_kg_m3']:.3f}, {mat_dict['specific_heat_j_kgk']:.3f}, "
                f"{mat_dict['thermal_abs']:.3f}, {mat_dict['solar_abs']:.3f}, "
                f"{mat_dict['visible_abs']:.3f};"
            )
        return mname

    # Default role constructions (used only for surfaces with no constructionIdRef)
    defaults_r = {
        'wall': ('Default_Ext_Wall', 2.5, 'gypsum'),
        'roof': ('Default_Ext_Roof', 4.0, 'concrete'),
        'floor': ('Default_Slab_Floor', 2.2, 'concrete'),
        'interior_wall': ('Default_Int_Wall', 0.45, 'gypsum'),
        'interior_floor': ('Default_Int_Slab', 0.65, 'concrete'),
    }
    for role, (cname, rval, mass_kind) in defaults_r.items():
        used_con_names.add(cname.lower())
        add_nomass_construction(cname, rval, mass_kind)

    # N-01: Map constructionIdRef -> surface roles so fallback mass never depends on construction name.
    cid_roles = {}
    for s in model['surfaces']:
        scid = s.get('cid')
        if scid:
            cid_roles.setdefault(scid, set()).add(s.get('construction_role', 'wall'))
    fb_mass = options.get('fallback_thermal_mass', 'medium')

    # gbXML-defined constructions: emit real multi-layer materials whenever present (N-02).
    for cid, cinfo in model['constructions'].items():
        cname = _ep_name(f"Con_{cinfo['name']}", f"Con_{len(con_id_to_ep)+1}", used_con_names)
        con_id_to_ep[cid] = cname
        layers = cinfo.get('layers') or []
        if layers:
            ep_mats = [ensure_ep_material(m) for m in layers]
            con_layer_mats[cid] = ep_mats
            con_blocks.append(f"Construction, {cname}, {', '.join(ep_mats)};")
        else:
            if fb_mass == 'light':
                mass_k = 'gypsum'
            elif fb_mass == 'heavy':
                mass_k = 'concrete'
            else:
                roles = cid_roles.get(cid, set())
                mass_k = 'concrete' if ('floor' in roles or 'interior_floor' in roles) else 'gypsum'
            add_nomass_construction(cname, cinfo['r_value'], mass_k)

    # Door construction
    con_blocks.append('Construction, Default_Door, Wood_Door_40mm;')

    # Window glazing constructions (N-04 MZ: detailed Glazing/Gas layers when present in gbXML)
    used_wt_names = {'default_glazing'}
    wt_id_to_ep = {}
    mat_blocks.append('WindowMaterial:SimpleGlazingSystem, Default_Glazing_Mat, 2.2000, 0.3500;')
    con_blocks.append('Construction, Default_Glazing, Default_Glazing_Mat;')
    for wid, winfo in model['window_types'].items():
        wname = _ep_name(f"Win_{winfo['name']}", f"Win_{len(wt_id_to_ep)+1}", used_wt_names)
        wt_id_to_ep[wid] = wname
        glayers = winfo.get('glazing_layers') or []
        if glayers:
            g_mat_names = []
            for gi, gl in enumerate(glayers, start=1):
                gm_name = f'{wname}_L{gi}'
                if gl['kind'] == 'glaze':
                    mat_blocks.append(
                        f"WindowMaterial:Glazing, {gm_name}, SpectralAverage, , "
                        f"{gl['thickness_m']:.6f}, {gl['solar_trans']:.5f}, "
                        f"{gl['solar_refl_f']:.5f}, {gl['solar_refl_b']:.5f}, "
                        f"{gl['vis_trans']:.5f}, {gl['vis_refl_f']:.5f}, "
                        f"{gl['vis_refl_b']:.5f}, {gl['ir_trans']:.5f}, "
                        f"{gl['ir_emis_f']:.5f}, {gl['ir_emis_b']:.5f}, "
                        f"{gl['conductivity_w_mk']:.5f};"
                    )
                else:
                    mat_blocks.append(
                        f"WindowMaterial:Gas, {gm_name}, {gl['gas_type']}, {gl['thickness_m']:.6f};"
                    )
                g_mat_names.append(gm_name)
            con_blocks.append(f"Construction, {wname}, {', '.join(g_mat_names)};")
        else:
            mat_blocks.append(
                f"WindowMaterial:SimpleGlazingSystem, {wname}_Mat, {winfo['u_value']:.4f}, {winfo['shgc']:.4f};"
            )
            con_blocks.append(f'Construction, {wname}, {wname}_Mat;')

    # 2. Schedules (Saudi/Campus operating profile from building_profiles.py)
    if options['schedule_profile'] == 'always_on':
        sched_idf = (
            f"\nSchedule:Constant,Heating Setpoint,Temperature,{options['heating_setpoint_C']:.2f};\n"
            f"Schedule:Constant,Cooling Setpoint,Temperature,{options['cooling_setpoint_C']:.2f};\n"
        )
        occ_sched = 'Always_On'
    else:
        sched_idf = schedule_compact_idf(
            options['schedule_profile'],
            options['heating_setpoint_C'],
            options['cooling_setpoint_C'],
        )
        occ_sched = 'OccLights Schedule'
    sched_names = {
        'occupancy': occ_sched,
        'lighting': occ_sched,
        'equipment': occ_sched,
        'infiltration': 'Always_On',
        'heating': 'Heating Setpoint',
        'cooling': 'Cooling Setpoint',
    }

    # 3. Zones, Internal Gains, Thermostats, and HVAC (Ideal Loads, Central Packaged VAV + Reheat, OR Per-Room Split DX / PTAC)
    hvac_sys = options.get('hvac_system', 'ideal_loads')
    is_vav = hvac_sys == 'packaged_vav'
    is_ptac = hvac_sys == 'ptac_split'
    is_real_hvac = is_vav or is_ptac
    ptac_cop = float(options['cop'])
    zo_map = options.get('zone_overrides') or {}
    extra_sched_blocks = []
    zone_blocks = []
    gains_blocks = []
    hvac_blocks = []
    vav_inlet_nodes = []
    vav_return_nodes = []
    for sp in model['spaces']:
        zn = sp['zone_name']
        z_ov = zo_map.get(sp['id']) or zo_map.get(zn) or {}
        eff_people = float(z_ov.get('people', sp['people']))
        eff_lpd = float(z_ov.get('lpd_w_m2', sp['lpd_w_m2']))
        eff_epd = float(z_ov.get('epd_w_m2', sp['epd_w_m2']))
        eff_infil = float(z_ov.get('infiltration_ach', options['infiltration_ach']))
        if 'heating_setpoint_C' in z_ov or 'cooling_setpoint_C' in z_ov:
            z_heat = float(z_ov.get('heating_setpoint_C', options['heating_setpoint_C']))
            z_cool = float(z_ov.get('cooling_setpoint_C', options['cooling_setpoint_C']))
            sp_obj_name = f'{zn}_DualSP'
            extra_sched_blocks.append(
                f"Schedule:Constant,{zn}_HeatSP,Temperature,{z_heat:.2f};\n"
                f"Schedule:Constant,{zn}_CoolSP,Temperature,{z_cool:.2f};\n"
                f"ThermostatSetpoint:DualSetpoint,{sp_obj_name},{zn}_HeatSP,{zn}_CoolSP;"
            )
        else:
            sp_obj_name = 'Dual_Setpoint_Obj'
        eq_list = f'{zn}_EqList'
        ideal = f'{zn}_IdealLoads'
        sup_node = f'{zn}_SupplyNode'
        air_node = f'{zn}_AirNode'
        ret_node = f'{zn}_ReturnNode'
        zone_blocks.append(f"""Zone,
  {zn},                     !- Name
  0,0,0,0,1,1,
  autocalculate,            !- Ceiling Height {{m}}
  {sp['volume_m3']:.3f},    !- Volume {{m3}}
  {sp['area_m2']:.3f};      !- Floor Area {{m2}}""")

        gains_blocks.append(f"""People,
  {zn}_People,              !- Name
  {zn},                     !- Zone Name
  {sched_names['occupancy']}, !- Number of People Schedule Name
  People,                   !- Number of People Calculation Method
  {eff_people:.2f},         !- Number of People
  ,                         !- People per Floor Area
  ,                         !- Floor Area per Person
  0.3,                      !- Fraction Radiant
  autocalculate,            !- Sensible Heat Fraction
  Activity_120W;            !- Activity Level Schedule Name

Lights,
  {zn}_Lights,              !- Name
  {zn},                     !- Zone Name
  {sched_names['lighting']},!- Schedule Name
  Watts/Area,               !- Design Level Calculation Method
  ,                         !- Lighting Level {{W}}
  {eff_lpd:.3f},            !- Watts per Floor Area {{W/m2}}
  ,                         !- Watts per Person
  0.0, 0.42, 0.18;

ElectricEquipment,
  {zn}_Equip,               !- Name
  {zn},                     !- Zone Name
  {sched_names['equipment']}, !- Schedule Name
  Watts/Area,               !- Design Level Calculation Method
  ,                         !- Design Level {{W}}
  {eff_epd:.3f},            !- Watts per Floor Area {{W/m2}}
  ,                         !- Watts per Person
  0.0, {float(options.get('equipment_radiant_fraction', 0.30)):.3f}, 0.0;

ZoneInfiltration:DesignFlowRate,
  {zn}_Infil,               !- Name
  {zn},                     !- Zone Name
  {sched_names['infiltration']}, !- Schedule Name
  AirChanges/Hour,          !- Design Flow Rate Calculation Method
  , , ,
  {eff_infil:.4f},          !- Air Changes per Hour
  1, 0, 0, 0;""")

        if hvac_sys == 'ideal_loads':
            hvac_blocks.append(f"""ZoneControl:Thermostat,
  {zn}_Thermostat,          !- Name
  {zn},                     !- Zone Name
  Dual_Control_Type,        !- Control Type Schedule Name
  ThermostatSetpoint:DualSetpoint,
  {sp_obj_name};

ZoneHVAC:EquipmentConnections,
  {zn},                     !- Zone Name
  {eq_list},                !- Zone Conditioning Equipment List Name
  {sup_node},               !- Zone Air Inlet Node or NodeList Name
  ,                         !- Zone Air Exhaust Node or NodeList Name
  {air_node},               !- Zone Air Node Name
  {ret_node};               !- Zone Return Air Node Name

ZoneHVAC:EquipmentList,
  {eq_list},                !- Name
  SequentialLoad,           !- Load Distribution Scheme
  ZoneHVAC:IdealLoadsAirSystem,
  {ideal},                  !- Zone Equipment 1 Name
  1, 1;

ZoneHVAC:IdealLoadsAirSystem,
  {ideal},                  !- Name
  Always_On,                !- Availability Schedule Name
  {sup_node},               !- Zone Supply Air Node Name
  , , 50, 13, 0.0156, 0.0077,
  NoLimit, , , NoLimit, , ,
  Always_On, Always_On, None, , None, , , None, NoEconomizer, None;""")
        elif is_ptac:
            ptac_name = f'{zn}_PTAC'
            ptac_in = f'{zn}_PTAC_AirIn'
            ptac_oa = f'{zn}_PTAC_OAIn'
            ptac_rel = f'{zn}_PTAC_Relief'
            ptac_mix = f'{zn}_PTAC_Mixed'
            ptac_fan_out = f'{zn}_PTAC_FanOut'
            ptac_cool_out = f'{zn}_PTAC_CoolOut'
            ptac_oamix = f'{zn}_PTAC_OAMixer'
            ptac_fan = f'{zn}_PTAC_Fan'
            ptac_dx = f'{zn}_PTAC_DXCoil'
            ptac_htg = f'{zn}_PTAC_HeatCoil'
            hvac_blocks.append(f"""ZoneControl:Thermostat,
  {zn}_Thermostat,          !- Name
  {zn},                     !- Zone Name
  Dual_Control_Type,        !- Control Type Schedule Name
  ThermostatSetpoint:DualSetpoint,
  {sp_obj_name};

Sizing:Zone,
  {zn},                     !- Zone or ZoneList Name
  SupplyAirTemperature,     !- Zone Cooling Design Supply Air Temperature Input Method
  13.5,                     !- Zone Cooling Design Supply Air Temperature {{C}}
  ,
  SupplyAirTemperature,     !- Zone Heating Design Supply Air Temperature Input Method
  40.0,                     !- Zone Heating Design Supply Air Temperature {{C}}
  ,
  0.009, 0.004,
  MZ_Zone_DSOA,
  0.0, 0.0,
  DesignDay, 0, , , ,
  DesignDay, 0;

OutdoorAir:NodeList,
  {ptac_oa};

OutdoorAir:Mixer,
  {ptac_oamix},             !- Name
  {ptac_mix},               !- Mixed Air Node Name
  {ptac_oa},                !- Outdoor Air Stream Node Name
  {ptac_rel},               !- Relief Air Stream Node Name
  {ptac_in};                !- Return Air Stream Node Name

Fan:OnOff,
  {ptac_fan},               !- Name
  Always_On_Discrete,       !- Availability Schedule Name
  0.60,                     !- Fan Total Efficiency
  200.0,                    !- Pressure Rise {{Pa}}
  autosize,                 !- Maximum Flow Rate {{m3/s}}
  0.85,                     !- Motor Efficiency
  1.0,                      !- Motor In Airstream Fraction
  {ptac_mix},               !- Air Inlet Node Name
  {ptac_fan_out};           !- Air Outlet Node Name

Coil:Cooling:DX:SingleSpeed,
  {ptac_dx},                !- Name
  Always_On_Discrete,       !- Availability Schedule Name
  autosize,                 !- Gross Rated Total Cooling Capacity {{W}}
  autosize,                 !- Gross Rated Sensible Heat Ratio
  {ptac_cop:.2f},           !- Gross Rated Cooling COP {{W/W}}
  autosize,                 !- Rated Air Flow Rate {{m3/s}}
  , ,
  {ptac_fan_out},           !- Air Inlet Node Name
  {ptac_cool_out},          !- Air Outlet Node Name
  MZ_DXCoolCapFT, MZ_DXCoolCapFFlow, MZ_DXCoolEIRFT, MZ_DXCoolEIRFFlow, MZ_DXCoolPLFFPLR,
  , , , , , ,
  AirCooled;

Coil:Heating:Electric,
  {ptac_htg},               !- Name
  Always_On_Discrete,       !- Availability Schedule Name
  1.0,                      !- Efficiency
  autosize,                 !- Nominal Capacity {{W}}
  {ptac_cool_out},          !- Air Inlet Node Name
  {sup_node};               !- Air Outlet Node Name

ZoneHVAC:PackagedTerminalAirConditioner,
  {ptac_name},              !- Name
  Always_On_Discrete,       !- Availability Schedule Name
  {ptac_in},                !- Air Inlet Node Name
  {sup_node},               !- Air Outlet Node Name
  OutdoorAir:Mixer,         !- Outdoor Air Mixer Object Type
  {ptac_oamix},             !- Outdoor Air Mixer Name
  autosize,                 !- Cooling Supply Air Flow Rate {{m3/s}}
  autosize,                 !- Heating Supply Air Flow Rate {{m3/s}}
  0.0,                      !- No Load Supply Air Flow Rate {{m3/s}}
  ,
  autosize,                 !- Cooling Outdoor Air Flow Rate {{m3/s}}
  autosize,                 !- Heating Outdoor Air Flow Rate {{m3/s}}
  0.0,                      !- No Load Outdoor Air Flow Rate {{m3/s}}
  Fan:OnOff,                !- Supply Air Fan Object Type
  {ptac_fan},               !- Supply Air Fan Name
  Coil:Heating:Electric,    !- Heating Coil Object Type
  {ptac_htg},               !- Heating Coil Name
  Coil:Cooling:DX:SingleSpeed, !- Cooling Coil Object Type
  {ptac_dx},                !- Cooling Coil Name
  BlowThrough,              !- Fan Placement
  Cycling_Fan_Mode;         !- Supply Air Fan Operating Mode Schedule Name

ZoneHVAC:EquipmentConnections,
  {zn},                     !- Zone Name
  {eq_list},                !- Zone Conditioning Equipment List Name
  {sup_node},               !- Zone Air Inlet Node or NodeList Name
  {ptac_in},                !- Zone Air Exhaust Node or NodeList Name
  {air_node},               !- Zone Air Node Name
  {ret_node};               !- Zone Return Air Node Name

ZoneHVAC:EquipmentList,
  {eq_list},                !- Name
  SequentialLoad,           !- Load Distribution Scheme
  ZoneHVAC:PackagedTerminalAirConditioner,
  {ptac_name},              !- Zone Equipment 1 Name
  1, 1;""")
        else:
            term_in = f'{zn}_VAV_Inlet'
            damp_out = f'{zn}_DamperOut'
            reheat_name = f'{zn}_Reheat_Coil'
            term_name = f'{zn}_VAV_Term'
            adu_name = f'{zn}_ADU'
            vav_inlet_nodes.append(term_in)
            vav_return_nodes.append(ret_node)
            hvac_blocks.append(f"""ZoneControl:Thermostat,
  {zn}_Thermostat,          !- Name
  {zn},                     !- Zone Name
  Dual_Control_Type,        !- Control Type Schedule Name
  ThermostatSetpoint:DualSetpoint,
  {sp_obj_name};

Sizing:Zone,
  {zn},                     !- Zone or ZoneList Name
  SupplyAirTemperature,     !- Zone Cooling Design Supply Air Temperature Input Method
  13.5,                     !- Zone Cooling Design Supply Air Temperature {{C}}
  ,                         !- Zone Cooling Design Supply Air Temperature Difference {{deltaC}}
  SupplyAirTemperature,     !- Zone Heating Design Supply Air Temperature Input Method
  40.0,                     !- Zone Heating Design Supply Air Temperature {{C}}
  ,                         !- Zone Heating Design Supply Air Temperature Difference {{deltaC}}
  0.009,                    !- Zone Cooling Design Supply Air Humidity Ratio
  0.004,                    !- Zone Heating Design Supply Air Humidity Ratio
  MZ_Zone_DSOA,             !- Design Specification Outdoor Air Object Name
  0.0, 0.0,
  DesignDay, 0, , , ,
  DesignDay, 0;

Coil:Heating:Electric,
  {reheat_name},            !- Name
  Always_On_Discrete,       !- Availability Schedule Name
  1.0,                      !- Efficiency
  autosize,                 !- Nominal Capacity {{W}}
  {damp_out},               !- Air Inlet Node Name
  {sup_node};               !- Air Outlet Node Name

AirTerminal:SingleDuct:VAV:Reheat,
  {term_name},              !- Name
  Always_On_Discrete,       !- Availability Schedule Name
  {damp_out},               !- Damper Air Outlet Node Name
  {term_in},                !- Air Inlet Node Name
  autosize,                 !- Maximum Air Flow Rate {{m3/s}}
  Constant,                 !- Zone Minimum Air Flow Input Method
  0.30,                     !- Constant Minimum Air Flow Fraction
  , ,
  Coil:Heating:Electric,    !- Reheat Coil Object Type
  {reheat_name},            !- Reheat Coil Name
  , ,
  {sup_node},               !- Air Outlet Node Name
  0.001,                    !- Convergence Tolerance
  Normal;                   !- Damper Heating Action

ZoneHVAC:AirDistributionUnit,
  {adu_name},               !- Name
  {sup_node},               !- Air Distribution Unit Outlet Node Name
  AirTerminal:SingleDuct:VAV:Reheat,
  {term_name};              !- Air Terminal Name

ZoneHVAC:EquipmentConnections,
  {zn},                     !- Zone Name
  {eq_list},                !- Zone Conditioning Equipment List Name
  {sup_node},               !- Zone Air Inlet Node or NodeList Name
  ,                         !- Zone Air Exhaust Node or NodeList Name
  {air_node},               !- Zone Air Node Name
  {ret_node};               !- Zone Return Air Node Name

ZoneHVAC:EquipmentList,
  {eq_list},                !- Name
  SequentialLoad,           !- Load Distribution Scheme
  ZoneHVAC:AirDistributionUnit,
  {adu_name},               !- Zone Equipment 1 Name
  1, 1;""")

    central_vav_block = ''
    design_day_block = ''
    if is_real_hvac:
        w_mon = int(weather_meta.get('winter_month', 1))
        w_db = float(weather_meta.get('winter_design_C', 8.0))
        s_mon = int(weather_meta.get('summer_month', 7))
        s_db = float(weather_meta.get('summer_design_C', 44.0))
        s_rng = float(weather_meta.get('summer_range_C', 11.0))
        s_wb = float(weather_meta.get('summer_wetbulb_C', 26.0))
        press_pa = float(weather_meta.get('pressure_Pa', 101325.0))
        hi_cop = float(options['cop'])
        lo_cop = round(min(9.0, hi_cop * 1.35), 2)
        design_day_block = f"""
SizingPeriod:DesignDay,
  MZ_Winter_DesignDay,
  {w_mon}, 21, WinterDesignDay,
  {w_db:.2f}, 0.0, DefaultMultipliers, , Wetbulb, {w_db:.2f}, , , , ,
  {press_pa:.1f}, 4.9, 270, No, No, No, ASHRAEClearSky, , , , , 0.0;

SizingPeriod:DesignDay,
  MZ_Summer_DesignDay,
  {s_mon}, 21, SummerDesignDay,
  {s_db:.2f}, {s_rng:.2f}, DefaultMultipliers, , Wetbulb, {s_wb:.2f}, , , , ,
  {press_pa:.1f}, 4.0, 230, No, No, No, ASHRAEClearSky, , , , , 1.0;
"""
        shared_curves = """
ScheduleTypeLimits,OnOff,0,1,Discrete,Availability;
Schedule:Constant,Always_On_Discrete,OnOff,1;
Schedule:Constant,Cycling_Fan_Mode,Any Number,0;

Curve:Biquadratic,
  MZ_DXCoolCapFT,
  0.476428, 0.0401147, 0.000226411, -0.000827136, -0.0000073224, -0.000446278,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Biquadratic,
  MZ_DXCoolCapLSFT,
  0.476428, 0.0401147, 0.000226411, -0.000827136, -0.0000073224, -0.000446278,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Biquadratic,
  MZ_DXCoolEIRFT,
  0.632475, -0.0121321, 0.000507773, 0.0155377, 0.00027284, -0.000679201,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Biquadratic,
  MZ_DXCoolEIRLSFT,
  0.632475, -0.0121321, 0.000507773, 0.0155377, 0.00027284, -0.000679201,
  12.77778, 23.88889, 23.88889, 46.11111;

Curve:Quadratic, MZ_DXCoolCapFFlow, 0.8, 0.2, 0.0, 0.5, 1.5;
Curve:Quadratic, MZ_DXCoolEIRFFlow, 1.1552, -0.1808, 0.0256, 0.5, 1.5;
Curve:Quadratic, MZ_DXCoolPLFFPLR, 0.85, 0.15, 0.0, 0.0, 1.0;

DesignSpecification:OutdoorAir,
  MZ_Zone_DSOA,
  Flow/Area,
  ,
  0.0003;

Sizing:Parameters,
  1.25,
  1.15;
"""
        if is_vav:
            splitter_nodes = ',\n  '.join(vav_inlet_nodes)
            mixer_nodes = ',\n  '.join(vav_return_nodes)
            central_vav_block = shared_curves + f"""
Schedule:Constant,VAV_Supply_Temp_Sch,Temperature,13.5;

Sizing:System,
  Packaged_VAV_Loop,
  Sensible,
  autosize,
  0.3,
  7.0, 0.008,
  11.0, 0.008,
  13.5, 16.7,
  NonCoincident,
  No, No,
  0.009, 0.009,
  DesignDay, 0, , , ,
  DesignDay, 0;

AirLoopHVAC,
  Packaged_VAV_Loop,
  ,
  VAV_Avail_List,
  autosize,
  VAV_Supply_Branches,
  ,
  VAV_Supply_Inlet_Node,
  VAV_Return_Outlet_Node,
  VAV_Demand_Inlet_Node,
  VAV_Supply_Outlet_Node;

AvailabilityManagerAssignmentList,
  VAV_Avail_List,
  AvailabilityManager:Scheduled,
  VAV_Avail_Mgr;

AvailabilityManager:Scheduled,
  VAV_Avail_Mgr,
  Always_On_Discrete;

BranchList,
  VAV_Supply_Branches,
  VAV_Main_Branch;

Branch,
  VAV_Main_Branch,
  ,
  AirLoopHVAC:OutdoorAirSystem, VAV_OA_System, VAV_Supply_Inlet_Node, VAV_Cool_In_Node,
  CoilSystem:Cooling:DX, VAV_DX_Cooling_System, VAV_Cool_In_Node, VAV_Cool_Out_Node,
  Coil:Heating:Electric, VAV_Main_Heating_Coil, VAV_Cool_Out_Node, VAV_Main_Heat_Out_Node,
  Fan:VariableVolume, VAV_Supply_Fan, VAV_Main_Heat_Out_Node, VAV_Supply_Outlet_Node;

AirLoopHVAC:OutdoorAirSystem,
  VAV_OA_System,
  VAV_OA_Controllers,
  VAV_OA_Equipment;

AirLoopHVAC:ControllerList,
  VAV_OA_Controllers,
  Controller:OutdoorAir,
  VAV_OA_Controller;

AirLoopHVAC:OutdoorAirSystem:EquipmentList,
  VAV_OA_Equipment,
  OutdoorAir:Mixer,
  VAV_OA_Mixer;

OutdoorAir:NodeList,
  VAV_OA_Inlet_Node;

OutdoorAir:Mixer,
  VAV_OA_Mixer,
  VAV_Cool_In_Node,
  VAV_OA_Inlet_Node,
  VAV_Relief_Node,
  VAV_Supply_Inlet_Node;

Controller:OutdoorAir,
  VAV_OA_Controller,
  VAV_Relief_Node,
  VAV_Supply_Inlet_Node,
  VAV_Cool_In_Node,
  VAV_OA_Inlet_Node,
  autosize, autosize,
  NoEconomizer, ModulateFlow,
  , , , , ,
  NoLockout, FixedMinimum;

CoilSystem:Cooling:DX,
  VAV_DX_Cooling_System,
  Always_On_Discrete,
  VAV_Cool_In_Node,
  VAV_Cool_Out_Node,
  VAV_Cool_Out_Node,
  Coil:Cooling:DX:TwoSpeed,
  VAV_TwoSpeed_DX_Coil;

Coil:Cooling:DX:TwoSpeed,
  VAV_TwoSpeed_DX_Coil,
  Always_On_Discrete,
  autosize, autosize, {hi_cop:.2f}, autosize,
  , , ,
  VAV_Cool_In_Node, VAV_Cool_Out_Node,
  MZ_DXCoolCapFT, MZ_DXCoolCapFFlow, MZ_DXCoolEIRFT, MZ_DXCoolEIRFFlow, MZ_DXCoolPLFFPLR,
  autosize, autosize, {lo_cop:.2f}, autosize,
  , ,
  MZ_DXCoolCapLSFT, MZ_DXCoolEIRLSFT,
  ,
  AirCooled;

Coil:Heating:Electric,
  VAV_Main_Heating_Coil,
  Always_On_Discrete,
  1.0,
  autosize,
  VAV_Cool_Out_Node,
  VAV_Main_Heat_Out_Node,
  VAV_Main_Heat_Out_Node;

Fan:VariableVolume,
  VAV_Supply_Fan,
  Always_On_Discrete,
  0.70, 600.0, autosize,
  Fraction, 0.25, ,
  0.90, 1.0,
  0.0015302446, 0.0052080574, 1.1086242, -0.11635563, 0.0,
  VAV_Main_Heat_Out_Node, VAV_Supply_Outlet_Node;

AirLoopHVAC:SupplyPath,
  VAV_Supply_Path,
  VAV_Demand_Inlet_Node,
  AirLoopHVAC:ZoneSplitter,
  VAV_Zone_Splitter;

AirLoopHVAC:ZoneSplitter,
  VAV_Zone_Splitter,
  VAV_Demand_Inlet_Node,
  {splitter_nodes};

AirLoopHVAC:ReturnPath,
  VAV_Return_Path,
  VAV_Return_Outlet_Node,
  AirLoopHVAC:ZoneMixer,
  VAV_Zone_Mixer;

AirLoopHVAC:ZoneMixer,
  VAV_Zone_Mixer,
  VAV_Return_Outlet_Node,
  {mixer_nodes};

SetpointManager:Scheduled,
  VAV_Supply_Setpoint_Mgr,
  Temperature,
  VAV_Supply_Temp_Sch,
  VAV_Supply_Outlet_Node;

NodeList,
  VAV_Upstream_Nodes,
  VAV_Cool_In_Node,
  VAV_Cool_Out_Node,
  VAV_Main_Heat_Out_Node;

SetpointManager:MixedAir,
  VAV_Mixed_Air_Mgr,
  Temperature,
  VAV_Supply_Outlet_Node,
  VAV_Main_Heat_Out_Node,
  VAV_Supply_Outlet_Node,
  VAV_Upstream_Nodes;
"""
        else:
            central_vav_block = shared_curves

    def _reorder_polygon_upper_left_ccw(pts):
        """Cyclically rotate a vertical/tilted CCW polygon so Vertex 1 is UpperLeftCorner (A-02)."""
        if not pts or len(pts) < 3:
            return pts
        (nx, ny, nz), area = _newell_normal_and_area(pts)
        if area <= 1e-6 or abs(nz) >= 0.98:
            return pts
        # Viewer's right vector looking at the surface from outside: cross(Z_up, outward_normal)
        rx, ry = -ny, nx
        rmag = math.hypot(rx, ry)
        if rmag <= 1e-9:
            return pts
        rx /= rmag
        ry /= rmag
        z_max = max(p[2] for p in pts)
        best_idx = 0
        best_key = None
        for idx, (x, y, z) in enumerate(pts):
            is_top = 0 if (z_max - z) <= 0.05 else 1
            key = (is_top, -round(z, 3), x * rx + y * ry)
            if best_key is None or key < best_key:
                best_key = key
                best_idx = idx
        return pts[best_idx:] + pts[:best_idx]

    # 4. Building Surfaces (Exterior + Coupled Interior Pairs + Adiabatic)
    surf_blocks = []
    for s in model['surfaces']:
        cid = s['cid']
        con_name = con_id_to_ep.get(cid, defaults_r[s['construction_role']][0])
        if s.get('reverse_construction') and cid in con_layer_mats:
            mats = con_layer_mats[cid]
            if len(mats) > 1 and mats != list(reversed(mats)):
                if cid not in con_rev_ep:
                    rev_name = _ep_name(f'{con_name}_Rev', f'{con_name}_Rev', used_con_names)
                    con_rev_ep[cid] = rev_name
                    con_blocks.append(f"Construction, {rev_name}, {', '.join(reversed(mats))};")
                con_name = con_rev_ep[cid]
        s_pts = _reorder_polygon_upper_left_ccw(s['pts'])
        surf_blocks.append(f"""BuildingSurface:Detailed,
  {s['name']},              !- Name
  {s['ep_type']},           !- Surface Type
  {con_name},               !- Construction Name
  {s['zone']},              !- Zone Name
  ,                         !- Space Name
  {s['bc']},                !- Outside Boundary Condition
  {s['bc_obj']},            !- Outside Boundary Condition Object
  {s['sun']},               !- Sun Exposure
  {s['wind']},              !- Wind Exposure
  autocalculate,            !- View Factor to Ground
  {len(s_pts)},          !- Number of Vertices
{_fmt_vertices(s_pts)}""")

    # 5. Subsurfaces (Windows & Doors)
    op_blocks = []
    for op in model['openings']:
        con_name = 'Default_Door' if op['ep_type'] == 'Door' else wt_id_to_ep.get(op['wt_id'], 'Default_Glazing')
        op_pts = _reorder_polygon_upper_left_ccw(op['pts'])
        op_blocks.append(f"""FenestrationSurface:Detailed,
  {op['name']},             !- Name
  {op['ep_type']},          !- Surface Type
  {con_name},               !- Construction Name
  {op['parent']},           !- Building Surface Name
  ,                         !- Outside Boundary Condition Object
  autocalculate,            !- View Factor to Ground
  ,                         !- Frame and Divider Name
  1,                        !- Multiplier
  {len(op_pts)},         !- Number of Vertices
{_fmt_vertices(op_pts)}""")

    # 6. Exterior Shading Surfaces + Window Overhang Shading (when overhang_depth_m > 0)
    shade_blocks = []
    used_shade = set()
    for sh in model['shades']:
        sh_name = _ep_name(sh['id'], f'Shade_{len(shade_blocks)+1}', used_shade)
        shade_blocks.append(f"""Shading:Building:Detailed,
  {sh_name},                !- Name
  ,                         !- Transmittance Schedule Name
  {len(sh['pts'])},         !- Number of Vertices
{_fmt_vertices(sh['pts'])}""")
    overhang_m = float(options.get('overhang_depth_m', 0.0) or 0.0)
    oh_h_above = float(options.get('overhang_height_above_m', 0.0) or 0.0)
    oh_l_ext = float(options.get('overhang_left_ext_m', 0.0) or 0.0)
    oh_r_ext = float(options.get('overhang_right_ext_m', 0.0) or 0.0)
    if overhang_m > 0.01:
        for op in model['openings']:
            if op['ep_type'] == 'Window':
                shade_blocks.append(f"""Shading:Overhang,
  {op['name']}_Overhang,    !- Name
  {op['name']},             !- Window or Door Name
  {oh_h_above:.3f},         !- Height above Window or Door {{m}}
  90.0,                     !- Tilt Angle from Window/Door {{deg}}
  {oh_l_ext:.3f},           !- Left extension from Window/Door Width {{m}}
  {oh_r_ext:.3f},           !- Right extension from Window/Door Width {{m}}
  {overhang_m:.3f};         !- Depth {{m}}""")

    # Choose Hourly output for <= 50 zones (gives exact peak kW per zone!), Monthly for > 50 zones.
    out_freq = 'Hourly' if len(model['spaces']) <= 50 else 'Monthly'
    temp_freq = 'Daily' if len(model['spaces']) <= 50 else 'Monthly'
    sim_ctrl = 'Yes, Yes, No, No, Yes;' if is_vav else ('Yes, No, No, No, Yes;' if is_ptac else 'No, No, No, No, Yes;')
    hvac_out_vars = (
        f"Output:Variable,*,Zone Air System Sensible Heating Energy,{out_freq};\n"
        f"Output:Variable,*,Zone Air System Sensible Cooling Energy,{out_freq};\n"
        "Output:Variable,*,Cooling Coil Electricity Energy,RunPeriod;\n"
        "Output:Variable,*,Fan Electricity Energy,RunPeriod;\n"
        "Output:Variable,*,Heating Coil Electricity Energy,RunPeriod;\n"
        "Output:Variable,*,Zone Heating Setpoint Not Met Time,RunPeriod;\n"
        "Output:Variable,*,Zone Cooling Setpoint Not Met Time,RunPeriod;"
        if is_real_hvac
        else (
            f"Output:Variable,*,Zone Ideal Loads Zone Sensible Heating Energy,{out_freq};\n"
            f"Output:Variable,*,Zone Ideal Loads Zone Sensible Cooling Energy,{out_freq};"
        )
    )

    # N-11: Resolve terrain, solar distribution, and ground temperatures
    terrain_val = options.get('terrain', 'Suburbs')
    sd_opt = options.get('solar_distribution', 'auto')
    if sd_opt == 'auto':
        all_quads = all(len(s['pts']) <= 4 for s in model['surfaces'])
        solar_dist_val = 'FullInteriorAndExterior' if (len(model['spaces']) <= 10 and all_quads) else 'FullExterior'
    else:
        solar_dist_val = sd_opt
    gt_opt = options.get('ground_temperatures_C')
    if gt_opt and len(gt_opt) == 12:
        ground_temps = gt_opt
    elif isinstance(weather_meta.get('monthly_mean_temp_C'), (list, tuple)) and len(weather_meta['monthly_mean_temp_C']) == 12:
        ground_temps = weather_meta['monthly_mean_temp_C']
    elif weather_meta.get('mean_temp_C') is not None:
        mt = float(weather_meta['mean_temp_C'])
        ground_temps = [mt] * 12
    else:
        ground_temps = DEFAULT_MZ_GROUND_TEMPS_C
    ground_temps_str = ','.join(f'{float(t):.2f}' for t in ground_temps)

    return f"""!- Campus Energy Copilot Multi-Zone 3D gbXML -> EnergyPlus 24.1.0 IDF
!- Source: {model['filename']} ({len(model['spaces'])} zones, mode={model['translation_mode']}, hvac={options['hvac_system']})

Version,24.1;

SimulationControl,
  {sim_ctrl}

Building,
  {_ep_name(model['building_name'], 'Revit_MultiZone', set())}, !- Name
  {options.get('north_axis_deg', 0.0):.2f}, !- North Axis {{deg}}
  {terrain_val},            !- Terrain
  0.04,                     !- Loads Convergence Tolerance Value
  0.4,                      !- Temperature Convergence Tolerance Value
  {solar_dist_val},         !- Solar Distribution
  25,                       !- Maximum Number of Warmup Days
  6;                        !- Minimum Number of Warmup Days

Timestep,{options['timesteps_per_hour']};

SurfaceConvectionAlgorithm:Inside,TARP;
SurfaceConvectionAlgorithm:Outside,DOE-2;
HeatBalanceAlgorithm,ConductionTransferFunction;
ShadowCalculation,PolygonClipping,Periodic,30,15000;

Site:Location,
  {site_name},
  {weather_meta['latitude']:.4f},
  {weather_meta['longitude']:.4f},
  {weather_meta['time_zone']:.2f},
  {weather_meta['elevation_m']:.2f};
{design_day_block}
Site:GroundTemperature:BuildingSurface,
  {ground_temps_str};

RunPeriod,
  Annual MultiZone,
  1, 1, 2001,
  12, 31, 2001,
  Monday, No, No, No, Yes, Yes, No;

GlobalGeometryRules,
  UpperLeftCorner,
  CounterClockWise,
  Relative;

ScheduleTypeLimits,Fraction,0,1,Continuous;
ScheduleTypeLimits,Temperature,-50,100,Continuous;
ScheduleTypeLimits,ControlType,0,4,Discrete;
ScheduleTypeLimits,Any Number;

Schedule:Constant,Always_On,Fraction,1;
Schedule:Constant,Dual_Control_Type,ControlType,4;
Schedule:Constant,Activity_120W,Any Number,120;
{sched_idf}{(chr(10) + chr(10).join(extra_sched_blocks) + chr(10)) if extra_sched_blocks else ''}
ThermostatSetpoint:DualSetpoint,
  Dual_Setpoint_Obj,
  {sched_names['heating']},
  {sched_names['cooling']};

Material, Gypsum_13mm, MediumSmooth, 0.013, 0.16, 800, 1090, 0.9, 0.7, 0.7;
Material, Concrete_75mm, MediumRough, 0.075, 1.40, 2240, 900, 0.9, 0.7, 0.7;
Material, Wood_Door_40mm, MediumSmooth, 0.040, 0.15, 600, 1630, 0.9, 0.7, 0.7;
{chr(10).join(mat_blocks)}
{chr(10).join(con_blocks)}

{chr(10).join(zone_blocks)}

{chr(10).join(surf_blocks)}

{chr(10).join(op_blocks)}

{chr(10).join(shade_blocks)}

{chr(10).join(gains_blocks)}
{central_vav_block}
{chr(10).join(hvac_blocks)}

Output:SQLite,Simple;
{hvac_out_vars}
Output:Variable,*,Zone Mean Air Temperature,{temp_freq};
Output:Variable,*,Surface Inside Face Conduction Heat Transfer Energy,RunPeriod;
Output:Variable,*,Surface Window Net Heat Transfer Energy,RunPeriod;
Output:Variable,*,Surface Window Transmitted Solar Radiation Energy,RunPeriod;
Output:Variable,*,Zone Infiltration Sensible Heat Gain Energy,RunPeriod;
Output:Variable,*,Zone Infiltration Sensible Heat Loss Energy,RunPeriod;
Output:Variable,*,Zone People Sensible Heating Energy,RunPeriod;
Output:Variable,*,Zone Lights Total Heating Energy,RunPeriod;
Output:Variable,*,Zone Electric Equipment Total Heating Energy,RunPeriod;
"""


# ---------------------------------------------------------------------------
# SQLite Result Extractor (Per-Zone & Whole-Building KPIs)
# ---------------------------------------------------------------------------

def _extract_multizone_sql(sql_path, model, options, cfg):
    require(sql_path.is_file() and sql_path.stat().st_size <= cfg['sql_max_bytes'],
            'Missing or oversized EnergyPlus SQLite database.')
    con = sqlite3.connect(sql_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)

        dd_rows = con.execute(
            'SELECT ReportDataDictionaryIndex, Name, KeyValue, ReportingFrequency '
            'FROM ReportDataDictionary WHERE IsMeter = 0'
        ).fetchall()

        hvac_sys = options.get('hvac_system', 'ideal_loads')
        is_vav = hvac_sys == 'packaged_vav'
        is_ptac = hvac_sys == 'ptac_split'
        is_real_hvac = is_vav or is_ptac
        heat_var = 'Zone Air System Sensible Heating Energy' if is_real_hvac else 'Zone Ideal Loads Zone Sensible Heating Energy'
        cool_var = 'Zone Air System Sensible Cooling Energy' if is_real_hvac else 'Zone Ideal Loads Zone Sensible Cooling Energy'
        heat_idx = {}
        cool_idx = {}
        temp_idx = {}
        surf_cond_idx = {}
        win_net_idx = {}
        win_solar_idx = {}
        inf_gain_idx = {}
        inf_loss_idx = {}
        ppl_idx = {}
        lgt_idx = {}
        eqp_idx = {}
        dx_elec_idx = {}
        fan_elec_idx = {}
        htg_elec_idx = {}
        unmet_h_idx = {}
        unmet_c_idx = {}
        freq_used = 'Hourly'
        for idx, name, keyval, freq in dd_rows:
            k_up = (keyval or '').upper()
            if name == heat_var:
                heat_idx[k_up] = idx
                freq_used = freq
            elif name == cool_var:
                cool_idx[k_up] = idx
            elif name == 'Zone Mean Air Temperature':
                temp_idx[k_up] = idx
            elif name == 'Surface Inside Face Conduction Heat Transfer Energy':
                surf_cond_idx[k_up] = idx
            elif name == 'Surface Window Net Heat Transfer Energy':
                win_net_idx[k_up] = idx
            elif name == 'Surface Window Transmitted Solar Radiation Energy':
                win_solar_idx[k_up] = idx
            elif name == 'Zone Infiltration Sensible Heat Gain Energy':
                inf_gain_idx[k_up] = idx
            elif name == 'Zone Infiltration Sensible Heat Loss Energy':
                inf_loss_idx[k_up] = idx
            elif name == 'Zone People Sensible Heating Energy':
                ppl_idx[k_up] = idx
            elif name == 'Zone Lights Total Heating Energy':
                lgt_idx[k_up] = idx
            elif name == 'Zone Electric Equipment Total Heating Energy':
                eqp_idx[k_up] = idx
            elif name == 'Cooling Coil Electricity Energy':
                dx_elec_idx[k_up] = idx
            elif name == 'Fan Electricity Energy':
                fan_elec_idx[k_up] = idx
            elif name == 'Heating Coil Electricity Energy':
                htg_elec_idx[k_up] = idx
            elif name == 'Zone Heating Setpoint Not Met Time':
                unmet_h_idx[k_up] = idx
            elif name == 'Zone Cooling Setpoint Not Met Time':
                unmet_c_idx[k_up] = idx

        # Aggregate per-variable sum, max, min, avg directly in SQLite (fast even for 1M rows!).
        # Restrict strictly to EnvironmentType = 3 (Annual Weather RunPeriod) and non-warmup rows
        # so SizingPeriod:DesignDay rows never contaminate annual totals.
        annual_time_subquery = (
            'SELECT t.TimeIndex FROM Time t '
            'JOIN EnvironmentPeriods ep ON t.EnvironmentPeriodIndex = ep.EnvironmentPeriodIndex '
            'WHERE ep.EnvironmentType = 3 AND (t.WarmupFlag IS NULL OR t.WarmupFlag = 0)'
        )
        agg_rows = con.execute(
            f'SELECT ReportDataDictionaryIndex, SUM(Value), MAX(Value), MIN(Value), AVG(Value) '
            f'FROM ReportData WHERE TimeIndex IN ({annual_time_subquery}) '
            f'GROUP BY ReportDataDictionaryIndex'
        ).fetchall()
        agg_map = {r[0]: (r[1] or 0.0, r[2] or 0.0, r[3] or 0.0, r[4] or 0.0) for r in agg_rows}

        # Monthly whole-building heating & cooling totals (12 months, annual weather period only)
        m_heat = [0.0] * 12
        m_cool = [0.0] * 12
        if heat_idx:
            placeholders = ','.join('?' for _ in heat_idx)
            for mon, val in con.execute(
                f'SELECT t.Month, SUM(rd.Value) FROM ReportData rd '
                f'JOIN Time t ON rd.TimeIndex = t.TimeIndex '
                f'JOIN EnvironmentPeriods ep ON t.EnvironmentPeriodIndex = ep.EnvironmentPeriodIndex '
                f'WHERE ep.EnvironmentType = 3 AND (t.WarmupFlag IS NULL OR t.WarmupFlag = 0) '
                f'AND rd.ReportDataDictionaryIndex IN ({placeholders}) '
                f'GROUP BY t.Month',
                tuple(heat_idx.values()),
            ).fetchall():
                if 1 <= mon <= 12:
                    m_heat[mon - 1] = round((val or 0.0) / 3.6e6, 2)
        carpet_12x24 = None
        if cool_idx:
            placeholders = ','.join('?' for _ in cool_idx)
            for mon, val in con.execute(
                f'SELECT t.Month, SUM(rd.Value) FROM ReportData rd '
                f'JOIN Time t ON rd.TimeIndex = t.TimeIndex '
                f'JOIN EnvironmentPeriods ep ON t.EnvironmentPeriodIndex = ep.EnvironmentPeriodIndex '
                f'WHERE ep.EnvironmentType = 3 AND (t.WarmupFlag IS NULL OR t.WarmupFlag = 0) '
                f'AND rd.ReportDataDictionaryIndex IN ({placeholders}) '
                f'GROUP BY t.Month',
                tuple(cool_idx.values()),
            ).fetchall():
                if 1 <= mon <= 12:
                    m_cool[mon - 1] = round((val or 0.0) / 3.6e6, 2)
            # Extract 12-month x 24-hour diurnal cooling load matrix (Ladybug Carpet Plot, kW)
            if freq_used == 'Hourly':
                grid = [[0.0] * 24 for _ in range(12)]
                days_in_m = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
                for mon, hr, val in con.execute(
                    f'SELECT t.Month, t.Hour, SUM(rd.Value) FROM ReportData rd '
                    f'JOIN Time t ON rd.TimeIndex = t.TimeIndex '
                    f'JOIN EnvironmentPeriods ep ON t.EnvironmentPeriodIndex = ep.EnvironmentPeriodIndex '
                    f'WHERE ep.EnvironmentType = 3 AND (t.WarmupFlag IS NULL OR t.WarmupFlag = 0) '
                    f'AND rd.ReportDataDictionaryIndex IN ({placeholders}) '
                    f'GROUP BY t.Month, t.Hour',
                    tuple(cool_idx.values()),
                ).fetchall():
                    mi = int(mon) - 1
                    hi = (int(hr) - 1) % 24
                    if 0 <= mi < 12 and 0 <= hi < 24:
                        grid[mi][hi] = round((val or 0.0) / (3.6e6 * days_in_m[mi]), 2)
                max_kw = max((v for row in grid for v in row), default=0.0)
                pk_m = pk_h = 0
                for mi in range(12):
                    for hi in range(24):
                        if grid[mi][hi] >= max_kw and max_kw > 0:
                            pk_m, pk_h = mi + 1, hi
                carpet_12x24 = {
                    'matrix_kW': grid,
                    'max_kW': round(max_kw, 2),
                    'peak_month': pk_m,
                    'peak_hour': pk_h,
                }
    finally:
        con.close()

    cop = options['cop']
    tariff = options['tariff_sar_kwh']
    zones_out = []
    tot_heat_j = tot_cool_j = 0.0
    tot_area = 0.0
    tot_reheat_j = 0.0
    tot_unmet_h = 0.0
    tot_unmet_c = 0.0

    for sp in model['spaces']:
        zn = sp['zone_name']
        zn_up = zn.upper()
        load_key = zn_up if is_real_hvac else f'{zn}_IDEALLOADS'.upper()
        h_sum, h_max, _, _ = agg_map.get(heat_idx.get(load_key, -1), (0.0, 0.0, 0.0, 0.0))
        c_sum, c_max, _, _ = agg_map.get(cool_idx.get(load_key, -1), (0.0, 0.0, 0.0, 0.0))
        _, t_max, t_min, t_avg = agg_map.get(temp_idx.get(zn_up, -1), (0.0, 0.0, 0.0, 0.0))
        rh_j = agg_map.get(htg_elec_idx.get(f'{zn}_REHEAT_COIL'.upper(), -1), (0.0, 0.0, 0.0, 0.0))[0] if is_vav else 0.0
        uh = agg_map.get(unmet_h_idx.get(zn_up, -1), (0.0, 0.0, 0.0, 0.0))[0] if is_real_hvac else 0.0
        uc = agg_map.get(unmet_c_idx.get(zn_up, -1), (0.0, 0.0, 0.0, 0.0))[0] if is_real_hvac else 0.0
        tot_reheat_j += rh_j
        tot_unmet_h += uh
        tot_unmet_c += uc

        heat_kwh = h_sum / 3.6e6
        cool_kwh = c_sum / 3.6e6
        total_kwh = heat_kwh + cool_kwh
        area = max(0.1, sp['area_m2'])
        eui = total_kwh / area
        # Exact hourly peak kW when Hourly reporting is active; monthly-avg fallback otherwise.
        peak_h_kw = (h_max / 3.6e6) if freq_used == 'Hourly' else None
        peak_c_kw = (c_max / 3.6e6) if freq_used == 'Hourly' else None

        tot_heat_j += h_sum
        tot_cool_j += c_sum
        tot_area += area

        zones_out.append({
            'space_id': sp['id'],
            'display_name': sp['display_name'],
            'zone_name': zn,
            'storey_name': sp['storey_name'],
            'area_m2': round(area, 2),
            'volume_m3': round(sp['volume_m3'], 2),
            'heating_kWh': round(heat_kwh, 2),
            'cooling_kWh': round(cool_kwh, 2),
            'total_thermal_kWh': round(total_kwh, 2),
            'heating_GJ': round(h_sum / 1e9, 3),
            'cooling_GJ': round(c_sum / 1e9, 3),
            'thermal_eui_kWh_m2': round(eui, 2),
            'peak_heating_kW': round(peak_h_kw, 3) if peak_h_kw is not None else None,
            'peak_cooling_kW': round(peak_c_kw, 3) if peak_c_kw is not None else None,
            'min_temp_C': round(t_min, 2),
            'mean_temp_C': round(t_avg, 2),
            'max_temp_C': round(t_max, 2),
            'vav_reheat_kWh': round(rh_j / 3.6e6, 2) if is_vav else None,
            'unmet_heating_hours': round(uh, 1) if is_real_hvac else None,
            'unmet_cooling_hours': round(uc, 1) if is_real_hvac else None,
        })

    # Rank zones by thermal EUI (highest thermal hotspot first!)
    zones_out.sort(key=lambda z: z['thermal_eui_kWh_m2'], reverse=True)
    for rank, z in enumerate(zones_out, start=1):
        z['hotspot_rank'] = rank

    tot_heat_kwh = tot_heat_j / 3.6e6
    tot_cool_kwh = tot_cool_j / 3.6e6
    tot_thermal_kwh = tot_heat_kwh + tot_cool_kwh

    # Whole-building Multi-Zone energy breakdown ("Where Does the Energy Go?") from RunPeriod SQL streams.
    def _sum_map(idx_map, keys=None):
        if keys is None:
            return math.fsum(agg_map.get(i, (0.0, 0.0, 0.0, 0.0))[0] for i in idx_map.values())
        return math.fsum(agg_map.get(idx_map.get(k.upper(), -1), (0.0, 0.0, 0.0, 0.0))[0] for k in keys)

    hvac_end_uses = None
    if is_real_hvac:
        dx_cool_kwh = _sum_map(dx_elec_idx) / 3.6e6
        fan_kwh = _sum_map(fan_elec_idx) / 3.6e6
        if is_vav:
            main_htg_kwh = agg_map.get(htg_elec_idx.get('VAV_MAIN_HEATING_COIL', -1), (0.0, 0.0, 0.0, 0.0))[0] / 3.6e6
            reheat_kwh = tot_reheat_j / 3.6e6
        else:
            main_htg_kwh = _sum_map(htg_elec_idx) / 3.6e6
            reheat_kwh = 0.0
        est_elec_kwh = dx_cool_kwh + fan_kwh + main_htg_kwh + reheat_kwh
        eff_cop = (tot_cool_kwh / (dx_cool_kwh + fan_kwh)) if (dx_cool_kwh + fan_kwh) > 1e-3 else None
        max_uh = max((z['unmet_heating_hours'] or 0.0 for z in zones_out), default=0.0)
        max_uc = max((z['unmet_cooling_hours'] or 0.0 for z in zones_out), default=0.0)
        hvac_end_uses = {
            'hvac_system': hvac_sys,
            'dx_cooling_elec_kWh': round(dx_cool_kwh, 2),
            'supply_fan_elec_kWh': round(fan_kwh, 2),
            'central_heating_elec_kWh': round(main_htg_kwh, 2),
            'vav_reheat_elec_kWh': round(reheat_kwh, 2),
            'total_hvac_elec_kWh': round(est_elec_kwh, 2),
            'effective_system_cop': round(eff_cop, 2) if eff_cop is not None else None,
            'max_zone_unmet_heating_hours': round(max_uh, 1),
            'max_zone_unmet_cooling_hours': round(max_uc, 1),
            'sum_unmet_heating_hours': round(tot_unmet_h, 1),
            'sum_unmet_cooling_hours': round(tot_unmet_c, 1),
        }
    else:
        est_elec_kwh = (tot_heat_kwh / 0.96) + (tot_cool_kwh / cop)
    est_cost_sar = est_elec_kwh * tariff

    ext_walls = [s['name'] for s in model['surfaces'] if s['bc'] == 'Outdoors' and s['ep_type'] == 'Wall']
    ext_roofs = [s['name'] for s in model['surfaces'] if s['bc'] == 'Outdoors' and s['ep_type'] == 'Roof']
    ext_floors = [s['name'] for s in model['surfaces'] if s['bc'] in ('Ground', 'Outdoors') and s['ep_type'] == 'Floor']
    int_surfs = [s['name'] for s in model['surfaces'] if s['bc'] in ('Surface', 'Adiabatic')]

    walls_j = _sum_map(surf_cond_idx, ext_walls)
    roof_j = _sum_map(surf_cond_idx, ext_roofs)
    floor_j = _sum_map(surf_cond_idx, ext_floors)
    int_surf_j = _sum_map(surf_cond_idx, int_surfs)
    win_net_j = _sum_map(win_net_idx)
    win_solar_j = _sum_map(win_solar_idx)
    win_thermal_j = win_net_j - win_solar_j
    inf_net_j = _sum_map(inf_gain_idx) - _sum_map(inf_loss_idx)
    people_j = _sum_map(ppl_idx)
    lights_j = _sum_map(lgt_idx)
    equip_j = _sum_map(eqp_idx)
    internal_total_j = people_j + lights_j + equip_j

    cooling_dominated = tot_cool_j >= tot_heat_j
    if cooling_dominated:
        pathways_j = {
            'lighting': lights_j,
            'equipment': equip_j,
            'people': people_j,
            'window_solar': win_solar_j,
            'window_thermal': win_thermal_j,
            'walls': walls_j,
            'roof': roof_j,
            'floor': floor_j,
            'infiltration': inf_net_j,
        }
        tot_driver_j = math.fsum(max(0.0, v) for v in pathways_j.values())
        bd_items = []
        for k, net_j in pathways_j.items():
            mag_j = max(0.0, net_j)
            if mag_j <= 1e5 and k not in ('lighting', 'equipment', 'people', 'window_solar', 'walls', 'roof'):
                continue
            bd_items.append({
                'key': k,
                'net_GJ': round(net_j / 1e9, 4),
                'loss_GJ': round(mag_j / 1e9, 4),
                'loss_kWh': round(mag_j / 3.6e6, 2),
                'share_pct': round((100.0 * mag_j / tot_driver_j) if tot_driver_j > 0 else 0.0, 2),
            })
    else:
        pathways_j = {
            'walls': walls_j,
            'roof': roof_j,
            'floor': floor_j,
            'window_thermal': win_thermal_j,
            'infiltration': inf_net_j,
        }
        tot_driver_j = math.fsum(max(0.0, -v) for v in pathways_j.values())
        bd_items = []
        for k, net_j in pathways_j.items():
            mag_j = max(0.0, -net_j)
            bd_items.append({
                'key': k,
                'net_GJ': round(net_j / 1e9, 4),
                'loss_GJ': round(mag_j / 1e9, 4),
                'loss_kWh': round(mag_j / 3.6e6, 2),
                'share_pct': round((100.0 * mag_j / tot_driver_j) if tot_driver_j > 0 else 0.0, 2),
            })
    bd_items.sort(key=lambda item: item['loss_GJ'], reverse=True)

    # Whole-building sensible energy conservation residual across ALL zones (should be ~0 over 8,760 h).
    balance_j = (
        walls_j + roof_j + floor_j + int_surf_j + win_net_j + inf_net_j
        + internal_total_j + tot_heat_j - tot_cool_j
    )
    tot_hvac_j = tot_heat_j + tot_cool_j
    bal_rel_pct = (100.0 * abs(balance_j) / tot_hvac_j) if tot_hvac_j > 1e5 else 0.0

    annual_breakdown = {
        'dominant_mode': 'cooling' if cooling_dominated else 'heating',
        'loss_components': bd_items,
        'top_driver': bd_items[0] if bd_items else None,
        'totals_GJ': {
            'walls_GJ': round(walls_j / 1e9, 4),
            'roof_GJ': round(roof_j / 1e9, 4),
            'floor_GJ': round(floor_j / 1e9, 4),
            'interior_storage_GJ': round(int_surf_j / 1e9, 4),
            'window_solar_GJ': round(win_solar_j / 1e9, 4),
            'window_thermal_GJ': round(win_thermal_j / 1e9, 4),
            'window_net_GJ': round(win_net_j / 1e9, 4),
            'infiltration_GJ': round(inf_net_j / 1e9, 4),
            'people_GJ': round(people_j / 1e9, 4),
            'lighting_GJ': round(lights_j / 1e9, 4),
            'equipment_GJ': round(equip_j / 1e9, 4),
            'internal_total_GJ': round(internal_total_j / 1e9, 4),
            'balance_residual_GJ': round(balance_j / 1e9, 4),
            'balance_residual_pct': round(bal_rel_pct, 3),
        },
    }

    return {
        'total_zones': len(zones_out),
        'total_floor_area_m2': round(tot_area, 2),
        'annual_heating_kWh': round(tot_heat_kwh, 2),
        'annual_cooling_kWh': round(tot_cool_kwh, 2),
        'annual_total_thermal_kWh': round(tot_thermal_kwh, 2),
        'annual_heating_GJ': round(tot_heat_j / 1e9, 3),
        'annual_cooling_GJ': round(tot_cool_j / 1e9, 3),
        'annual_total_thermal_GJ': round((tot_heat_j + tot_cool_j) / 1e9, 3),
        'thermal_eui_kWh_m2': round(tot_thermal_kwh / max(1.0, tot_area), 2),
        'estimated_hvac_elec_kWh': round(est_elec_kwh, 2),
        'estimated_hvac_cost_SAR': round(est_cost_sar, 2),
        'monthly_heating_kWh': m_heat,
        'monthly_cooling_kWh': m_cool,
        'peak_frequency': freq_used,
        'hottest_zone': zones_out[0] if zones_out else None,
        'coolest_zone': zones_out[-1] if zones_out else None,
        'zones': zones_out,
        'annual_breakdown': annual_breakdown,
        'hvac_end_uses': hvac_end_uses,
        'hourly_carpet_12x24': carpet_12x24,
    }


# ---------------------------------------------------------------------------
# Bilingual Interactive Multi-Zone HTML Report + CSV Exporter
# ---------------------------------------------------------------------------

def _write_multizone_csv(csv_path, results):
    cols = [
        'hotspot_rank', 'display_name', 'zone_name', 'storey_name', 'area_m2', 'volume_m3',
        'heating_kWh', 'cooling_kWh', 'total_thermal_kWh', 'thermal_eui_kWh_m2',
        'peak_heating_kW', 'peak_cooling_kW', 'min_temp_C', 'mean_temp_C', 'max_temp_C',
        'vav_reheat_kWh', 'unmet_cooling_hours', 'unmet_heating_hours',
    ]
    with csv_path.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=cols)
        writer.writeheader()
        for z in results['zones']:
            writer.writerow({k: ('' if z.get(k) is None else z.get(k)) for k in cols})


_ZONE_PALETTE = (
    '#bfe3d5', '#c5dcf2', '#f7dfb8', '#e2d2f2', '#f5c7c7', '#c7ece8',
    '#d9ebc0', '#f7d5e5', '#d2dcf5', '#f2e4bd', '#cde8d0', '#e8d8c8',
)


def _ladybug_rgb_hex(t):
    """Interpolate a Ladybug/nuanced scientific false-color thermal ramp (blue -> cyan -> yellow -> red)."""
    t = max(0.0, min(1.0, float(t)))
    stops = (
        (0.00, (37, 99, 235)),    # cool blue
        (0.25, (6, 182, 212)),    # cyan
        (0.50, (132, 204, 22)),   # lime-green
        (0.75, (245, 158, 11)),   # warm amber
        (1.00, (220, 38, 38)),    # hotspot red
    )
    for i in range(len(stops) - 1):
        t0, c0 = stops[i]
        t1, c1 = stops[i + 1]
        if t <= t1:
            f = (t - t0) / max(1e-9, (t1 - t0))
            r = int(round(c0[0] + (c1[0] - c0[0]) * f))
            g = int(round(c0[1] + (c1[1] - c0[1]) * f))
            b = int(round(c0[2] + (c1[2] - c0[2]) * f))
            return f'#{r:02x}{g:02x}{b:02x}'
    return '#dc2626'


def render_multizone_3d_svg(viewer_zones, explode=False, width=420, height=250,
                            zone_values=None, value_unit='kWh/m²'):
    """Render an offline isometric 3D multi-zone SVG with optional Ladybug false-color heatmap."""
    if not viewer_zones:
        return ''
    z_levels = sorted({round(z['z0'], 2) for z in viewer_zones})
    avg_h = sum(max(0.5, z['z1'] - z['z0']) for z in viewer_zones) / max(1, len(viewer_zones))
    gap = max(1.2, avg_h * 0.65) if explode else 0.0

    use_heat = bool(zone_values)
    vmin = vmax = 0.0
    if use_heat:
        vals = [float(zone_values[z['id']]) for z in viewer_zones if z['id'] in zone_values]
        if vals:
            vmin, vmax = min(vals), max(vals)
        else:
            use_heat = False

    all_pts = []
    blocks = []
    for idx, z in enumerate(viewer_zones):
        fl_idx = z_levels.index(round(z['z0'], 2)) if round(z['z0'], 2) in z_levels else 0
        dz = fl_idx * gap
        z0, z1 = z['z0'] + dz, z['z1'] + dz
        poly2d = [(z['x0'], z['y0']), (z['x1'], z['y0']), (z['x1'], z['y1']), (z['x0'], z['y1'])]
        for x, y in poly2d:
            all_pts.append((x, y, z0))
            all_pts.append((x, y, z1))
        if use_heat and z['id'] in zone_values:
            val = float(zone_values[z['id']])
            t_norm = 0.5 if abs(vmax - vmin) < 1e-6 else (val - vmin) / (vmax - vmin)
            col = _ladybug_rgb_hex(t_norm)
            lbl_txt = f"{z['name'][:11]} ({val:.0f})"
        else:
            col = _ZONE_PALETTE[idx % len(_ZONE_PALETTE)]
            lbl_txt = z['name'][:16]
        blocks.append((lbl_txt, z0, z1, poly2d, col))

    cx = 0.5 * (min(p[0] for p in all_pts) + max(p[0] for p in all_pts))
    cy = 0.5 * (min(p[1] for p in all_pts) + max(p[1] for p in all_pts))
    cz = 0.5 * (min(p[2] for p in all_pts) + max(p[2] for p in all_pts))
    yaw = math.radians(-36.0)
    pitch = math.radians(26.0)
    cos_y, sin_y = math.cos(yaw), math.sin(yaw)
    cos_p, sin_p = math.cos(pitch), math.sin(pitch)

    def proj_raw(x, y, z):
        dx, dy, dz = x - cx, y - cy, z - cz
        rx = dx * cos_y - dy * sin_y
        ry = dx * sin_y + dy * cos_y
        return rx, -(dz * cos_p - ry * sin_p), ry * cos_p + dz * sin_p

    raw_b = [proj_raw(*p) for p in all_pts]
    span_x = max(1.0, max(p[0] for p in raw_b) - min(p[0] for p in raw_b))
    span_y = max(1.0, max(p[1] for p in raw_b) - min(p[1] for p in raw_b))
    scale = min((width - 84.0) / span_x, (height - 78.0) / span_y)
    ox, oy = width * 0.5, height * 0.48

    def project(x, y, z):
        sx, sy, depth = proj_raw(x, y, z)
        return ox + sx * scale, oy + sy * scale, depth

    faces = []
    for name, z0, z1, p2, color in blocks:
        bot = [project(x, y, z0) for x, y in p2]
        top = [project(x, y, z1) for x, y in p2]
        faces.append((sum(p[2] for p in bot) / 4.0 - 0.01, bot, '#dce8e2', '#4d7a6c', 0.45, None))
        for i in range(4):
            j = (i + 1) % 4
            quad = [bot[i], bot[j], top[j], top[i]]
            faces.append((sum(p[2] for p in quad) / 4.0, quad, color, '#18302c', 0.78, None))
        lbl = name if len(blocks) <= 14 else None
        faces.append((sum(p[2] for p in top) / 4.0 + 0.02, top, color, '#102824', 0.90, lbl))

    faces.sort(key=lambda f: f[0])
    sw = '0.9' if len(blocks) > 12 else '1.35'
    elems = []
    for _, pts, fill, stroke, op, lbl in faces:
        pstr = ' '.join(f'{p[0]:.1f},{p[1]:.1f}' for p in pts)
        elems.append(
            f"<polygon points='{pstr}' fill='{fill}' fill-opacity='{op}' stroke='{stroke}' stroke-width='{sw}' stroke-linejoin='round'/>"
        )
        if lbl:
            mx = sum(p[0] for p in pts) / len(pts)
            my = sum(p[1] for p in pts) / len(pts)
            fs = '8.2' if len(blocks) > 6 else '9.3'
            elems.append(
                f"<text x='{mx:.1f}' y='{my + 3:.1f}' text-anchor='middle' fill='#0d1f1d' stroke='#fff' stroke-width='2.2' paint-order='stroke' font-size='{fs}' font-weight='700'>{html.escape(lbl)}</text>"
            )

    # North compass arrow matching the interactive viewer
    ncx, ncy = 34.0, 32.0
    nx, ny = -sin_y * 15.0, -cos_y * sin_p * 15.0
    elems.append(f"<circle cx='{ncx}' cy='{ncy}' r='19' fill='#f4faf7' stroke='#9bc0b0' stroke-width='1.1'/>")
    elems.append(f"<line x1='{ncx}' y1='{ncy}' x2='{ncx + nx:.1f}' y2='{ncy - ny:.1f}' stroke='#005936' stroke-width='2' stroke-linecap='round'/>")
    elems.append(f"<text x='{ncx + nx * 1.45:.1f}' y='{ncy - ny * 1.45 + 3:.1f}' text-anchor='middle' fill='#005936' font-size='9.5' font-weight='800'>N</text>")

    if use_heat:
        bar_x, bar_y, bar_w, bar_h = 84.0, height - 30.0, width - 168.0, 9.0
        n_seg = 24
        seg_w = bar_w / n_seg
        for k in range(n_seg):
            col = _ladybug_rgb_hex(k / (n_seg - 1))
            elems.append(f"<rect x='{bar_x + k * seg_w:.1f}' y='{bar_y:.1f}' width='{seg_w + 0.6:.1f}' height='{bar_h:.1f}' fill='{col}'/>")
        elems.append(f"<rect x='{bar_x:.1f}' y='{bar_y:.1f}' width='{bar_w:.1f}' height='{bar_h:.1f}' fill='none' stroke='#64748b' stroke-width='0.7'/>")
        elems.append(f"<text x='{bar_x - 4:.1f}' y='{bar_y + 8:.1f}' text-anchor='end' fill='#1e3a8a' font-size='8.5' font-weight='700'>{vmin:.1f}</text>")
        elems.append(f"<text x='{bar_x + bar_w + 4:.1f}' y='{bar_y + 8:.1f}' text-anchor='start' fill='#991b1b' font-size='8.5' font-weight='700'>{vmax:.1f} {html.escape(value_unit)}</text>")

    title_ar = 'تفكيك الطوابق (خريطة حرارية EUI)' if (explode and use_heat) else ('خريطة حرارية ثلاثية الأبعاد (EUI)' if use_heat else ('تفكيك الطوابق' if explode else 'المجسم ثلاثي الأبعاد'))
    title_en = 'Exploded Storeys (Thermal EUI Heatmap)' if (explode and use_heat) else ('3D False-Color Thermal EUI Heatmap' if use_heat else ('Exploded Storeys' if explode else '3D Multi-Zone Model'))
    elems.append(f"<text class='ar' x='{width / 2:.1f}' y='{height - 7}' text-anchor='middle' fill='#35514b' font-size='10' font-weight='700'>{title_ar}</text>")
    elems.append(f"<text class='en' x='{width / 2:.1f}' y='{height - 7}' text-anchor='middle' fill='#35514b' font-size='10' font-weight='700'>{title_en}</text>")
    return (
        f"<svg viewBox='0 0 {width} {height}' dir='ltr' style='width:100%;max-width:28rem;background:#fff;border:1px solid #d4e4dc;border-radius:.6rem;display:block'>"
        + ''.join(elems)
        + '</svg>'
    )


def render_ladybug_carpet_svg(carpet, width=725, height=245):
    """Render a Ladybug-style 12-Month x 24-Hour Diurnal Cooling Load Heatmap SVG (kW)."""
    if not carpet or not carpet.get('matrix_kW'):
        return ''
    mat = carpet['matrix_kW']
    max_kw = max(0.01, float(carpet.get('max_kW') or 0.01))
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    pad_l, pad_r, pad_t, pad_b = 54.0, 96.0, 26.0, 32.0
    pw = width - pad_l - pad_r
    ph = height - pad_t - pad_b
    cw = pw / 12.0
    ch = ph / 24.0
    elems = [f"<rect x='0' y='0' width='{width}' height='{height}' rx='8' fill='#fbfdfc' stroke='#d5e2db'/>"]
    for mi in range(12):
        for hi in range(24):
            val = float(mat[mi][hi])
            col = '#eef5f2' if val <= 1e-4 else _ladybug_rgb_hex(val / max_kw)
            x = pad_l + mi * cw
            y = pad_t + (23 - hi) * ch
            elems.append(
                f"<rect x='{x:.1f}' y='{y:.1f}' width='{cw - 0.6:.1f}' height='{ch - 0.5:.1f}' fill='{col}'>"
                f"<title>{months[mi]} {hi:02d}:00 — {val:.2f} kW</title></rect>"
            )
    for mi, mn in enumerate(months):
        cx = pad_l + (mi + 0.5) * cw
        elems.append(f"<text x='{cx:.1f}' y='{height - 12:.1f}' text-anchor='middle' font-size='10.5' fill='#35514b' font-weight='600'>{mn}</text>")
    for hi in (0, 6, 12, 18, 23):
        cy = pad_t + (23 - hi + 0.5) * ch + 3.5
        elems.append(f"<text x='{pad_l - 7:.1f}' y='{cy:.1f}' text-anchor='end' font-size='9.8' fill='#47605a'>{hi:02d}:00</text>")
    # Vertical Ladybug colorbar on the right
    bx = width - pad_r + 14.0
    n_seg = 24
    sh = ph / n_seg
    for k in range(n_seg):
        col = _ladybug_rgb_hex(1.0 - k / (n_seg - 1))
        elems.append(f"<rect x='{bx:.1f}' y='{pad_t + k * sh:.1f}' width='12' height='{sh + 0.6:.1f}' fill='{col}'/>")
    elems.append(f"<rect x='{bx:.1f}' y='{pad_t:.1f}' width='12' height='{ph:.1f}' fill='none' stroke='#475569' stroke-width='0.7'/>")
    elems.append(f"<text x='{bx + 17:.1f}' y='{pad_t + 9:.1f}' font-size='9.5' font-weight='700' fill='#991b1b'>{max_kw:.1f} kW</text>")
    elems.append(f"<text x='{bx + 17:.1f}' y='{pad_t + ph / 2 + 3:.1f}' font-size='9' fill='#47605a'>{max_kw / 2:.1f} kW</text>")
    elems.append(f"<text x='{bx + 17:.1f}' y='{pad_t + ph:.1f}' font-size='9.5' font-weight='700' fill='#1e3a8a'>0.0 kW</text>")
    elems.append(f"<text class='ar' x='{pad_l:.1f}' y='17' font-size='11.5' font-weight='700' fill='#0d5a50'>خريطة الأحمال الساعية السنوية (12 شهراً × 24 ساعة — متوسط التبريد kW)</text>")
    elems.append(f"<text class='en' x='{pad_l:.1f}' y='17' font-size='11.5' font-weight='700' fill='#0d5a50'>Annual Diurnal Cooling Load Carpet Plot (12 Months × 24 Hours · Avg kW)</text>")
    return f"<svg viewBox='0 0 {width} {height}' dir='ltr' style='width:100%;max-width:46rem;display:block;margin:auto'>{''.join(elems)}</svg>"


def _weather_bilingual_html(weather_dict):
    """Render clean Arabic-only / English-only weather name spans without mixing scripts."""
    disp = str((weather_dict or {}).get('display_name') or 'Active EPW')
    m_paren = re.match(r'^([^\(]+?)\s*\(([^)]+)\)\s*$', disp)
    if m_paren and re.search(r'[\u0600-\u06FF]', m_paren.group(1)):
        ar_txt = m_paren.group(1).strip()
        en_txt = m_paren.group(2).strip()
        return f'<span class="ar">{html.escape(ar_txt)}</span><span class="en">{html.escape(en_txt)}</span>'
    return html.escape(disp)


def _render_multizone_html(summary):
    m = summary['model']
    r = summary['results']
    d = m['diagnostics']
    opt = summary['options']
    w = summary['weather']
    max_eui = max((z['thermal_eui_kWh_m2'] for z in r['zones']), default=1.0) or 1.0

    rows_html = []
    for z in r['zones']:
        pct = min(100.0, (z['thermal_eui_kWh_m2'] / max_eui) * 100.0)
        bar_color = '#c0392b' if pct >= 85 else ('#d68910' if pct >= 55 else '#0d5a50')
        pk_c = f"{z['peak_cooling_kW']:.2f}" if z['peak_cooling_kW'] is not None else '—'
        pk_h = f"{z['peak_heating_kW']:.2f}" if z['peak_heating_kW'] is not None else '—'
        rows_html.append(
            f"<tr>"
            f"<td><strong>#{z['hotspot_rank']}</strong></td>"
            f"<td><strong>{html.escape(z['display_name'])}</strong><br><small>{html.escape(z['storey_name'])}</small></td>"
            f"<td>{z['area_m2']:.1f}</td>"
            f"<td>{z['cooling_kWh']:,.1f}</td>"
            f"<td>{z['heating_kWh']:,.1f}</td>"
            f"<td><div class='eui-cell'><span>{z['thermal_eui_kWh_m2']:.1f}</span>"
            f"<div class='bar-bg'><div class='bar-fg' style='width:{pct:.1f}%;background:{bar_color}'></div></div></div></td>"
            f"<td>{pk_c} / {pk_h}</td>"
            f"<td><bdi>{z['min_temp_C']:.1f} – {z['max_temp_C']:.1f} °C</bdi></td>"
            f"</tr>"
        )
    sum_zones_cool = sum(z['cooling_kWh'] for z in r['zones'])
    sum_zones_heat = sum(z['heating_kWh'] for z in r['zones'])
    rows_html.append(
        f"<tr style='background:#edf6f1;font-weight:700'>"
        f"<td>∑</td>"
        f"<td><span class='ar'>إجمالي المبنى ({r['total_zones']} غرفة)</span>"
        f"<span class='en'>Whole Building ({r['total_zones']} Zones)</span></td>"
        f"<td>{r['total_floor_area_m2']:,.1f}</td>"
        f"<td>{sum_zones_cool:,.1f}</td>"
        f"<td>{sum_zones_heat:,.1f}</td>"
        f"<td><bdi>{r['thermal_eui_kWh_m2']:.1f} kWh_th/m²</bdi></td>"
        f"<td colspan='2'><span class='ar'>الكهرباء التقديرية: <bdi>{r['estimated_hvac_elec_kWh']:,.1f} kWh_e</bdi> ({r['estimated_hvac_cost_SAR']:,.0f} ريال)</span>"
        f"<span class='en'>Est. HVAC Electricity: {r['estimated_hvac_elec_kWh']:,.1f} kWh_e ({r['estimated_hvac_cost_SAR']:,.0f} SAR)</span></td>"
        f"</tr>"
    )

    months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    max_m = max(max(r['monthly_cooling_kWh'] + [1.0]), max(r['monthly_heating_kWh'] + [1.0]))
    grid_svg = []
    for k in range(5):
        val = max_m * k / 4.0
        y = 185.0 - (145.0 * k / 4.0)
        grid_svg.append(
            f"<line x1='58' y1='{y:.1f}' x2='712' y2='{y:.1f}' stroke='#dce6e0' stroke-width='1'/>"
            f"<text x='52' y='{y + 3.5:.1f}' text-anchor='end' font-size='10' fill='#47605a'>{val:,.0f}</text>"
        )
    bars_svg = []
    for i, mname in enumerate(months):
        x = 64 + i * 54
        cv = r['monthly_cooling_kWh'][i]
        hv = r['monthly_heating_kWh'][i]
        ch = (cv / max_m) * 145.0
        hh = (hv / max_m) * 145.0
        bars_svg.append(
            f"<rect x='{x}' y='{185 - ch:.1f}' width='18' height='{ch:.1f}' fill='#2980b9' rx='2'/>"
            f"<rect x='{x + 20}' y='{185 - hh:.1f}' width='18' height='{hh:.1f}' fill='#d35400' rx='2'/>"
            f"<text x='{x + 9}' y='{180 - ch:.1f}' text-anchor='middle' font-size='8.5' fill='#1b557a'>{cv:,.0f}</text>"
            f"<text x='{x + 19}' y='202' text-anchor='middle' font-size='11' fill='#35514b'>{mname}</text>"
        )

    vzones = m.get('viewer_zones') or []
    eui_map = {z['space_id']: z['thermal_eui_kWh_m2'] for z in r['zones'] if z.get('space_id')}
    geo_svg_pair = ''
    if vzones:
        svg_3d = render_multizone_3d_svg(vzones, explode=False, zone_values=eui_map, value_unit='kWh/m²')
        svg_exp = render_multizone_3d_svg(vzones, explode=(m.get('storeys_count', 1) > 1), zone_values=eui_map, value_unit='kWh/m²')
        geo_svg_pair = (
            '<h2><span class="ar">1. المجسم الهندسي ثلاثي الأبعاد — خريطة حرارية (False-Color EUI)</span>'
            '<span class="en">1. 3D Multi-Zone False-Color Thermal EUI Heatmap</span></h2>'
            '<div style="display:grid;gap:.85rem;grid-template-columns:repeat(auto-fit,minmax(19rem,1fr));justify-items:center;margin:.6rem 0">'
            f'{svg_3d}{svg_exp}</div>'
        )

    mode_badge_ar = (
        'ترابط ثلاثي الأبعاد حقيقي بين الغرف'
        if m['translation_mode'] == 'true_3d_adjacent'
        else 'غرف متعددة المناطق مولّدة من gbXML'
    )
    mode_badge_en = (
        'True 3D AdjacentSpaceId Coupling'
        if m['translation_mode'] == 'true_3d_adjacent'
        else 'Synthesized Multi-Zone Spaces'
    )

    bd = r.get('annual_breakdown') or {}
    bd_comps = bd.get('loss_components') or []
    bd_tots = bd.get('totals_GJ') or {}
    bd_labels = {
        'people': ('الإشغال البشري (حرارة محسوسة)', 'Occupants (Sensible)', '#0284c7'),
        'lighting': ('الإضاءة الداخلية', 'Interior Lighting', '#0d9488'),
        'equipment': ('الأجهزة الكهربائية', 'Electric Equipment', '#0891b2'),
        'window_solar': ('الكسب الشمسي عبر النوافذ', 'Window Solar Gain', '#e11d48'),
        'window_thermal': ('الانتقال الحراري عبر النوافذ', 'Window Thermal Conduction', '#d97706'),
        'walls': ('الجدران الخارجية', 'Exterior Walls', '#0d5a50'),
        'roof': ('السقف', 'Roof', '#7c3aed'),
        'floor': ('الأرضية', 'Ground Floor', '#c05621'),
        'infiltration': ('التسرب الهوائي', 'Air Infiltration', '#2563eb'),
    }
    bd_html = ''
    if bd_comps:
        max_bd = max((c['loss_GJ'] for c in bd_comps), default=0.01) or 0.01
        bd_rows = []
        for c in bd_comps:
            ar_l, en_l, col = bd_labels.get(c['key'], (c['key'], c['key'], '#0d5a50'))
            w_pct = max(2.0, 100.0 * c['loss_GJ'] / max_bd)
            bd_rows.append(
                f'<div class="bd-row">'
                f'<span><strong><span class="ar">{html.escape(ar_l)}</span><span class="en">{html.escape(en_l)}</span></strong></span>'
                f'<div class="bar-bg"><div class="bar-fg" style="width:{w_pct:.1f}%;background:{col}"></div></div>'
                f'<bdi style="font-weight:700;color:#152b2c;white-space:nowrap">{c["loss_GJ"]:.2f} GJ · {c["loss_kWh"]:,.0f} kWh_th ({c["share_pct"]:.1f}%)</bdi>'
                f'</div>'
            )
        bd_title_ar = (
            '4. من أين يأتي حمل التبريد؟ — تفصيل مصادر الطاقة عبر جميع الغرف'
            if bd.get('dominant_mode') == 'cooling'
            else '4. أين تذهب الحرارة؟ — تفصيل الفقد الحراري عبر جميع الغرف'
        )
        bd_title_en = (
            '4. Where Does the Cooling Load Come From? — Whole-Building Multi-Zone Breakdown'
            if bd.get('dominant_mode') == 'cooling'
            else '4. Where Does the Heat Go? — Whole-Building Multi-Zone Breakdown'
        )
        bd_note_ar = (
            f'صافي النوافذ: <bdi>{bd_tots.get("window_net_GJ", 0):+.2f} GJ</bdi> '
            f'(شمسي <bdi>+{bd_tots.get("window_solar_GJ", 0):.2f} GJ</bdi>) · '
            f'الأرضية: <bdi>{bd_tots.get("floor_GJ", 0):+.2f} GJ</bdi> · '
            f'صافي تبادل الجدران/الأسقف الداخلية المشتركة: <bdi>{bd_tots.get("interior_storage_GJ", 0):+.4f} GJ</bdi> · '
            f'فائض الاتزان السنوي: <bdi>{bd_tots.get("balance_residual_GJ", 0):+.2f} GJ ({bd_tots.get("balance_residual_pct", 0):.2f}%)</bdi>'
        )
        bd_note_en = (
            f'Net windows: {bd_tots.get("window_net_GJ", 0):+.2f} GJ '
            f'(solar +{bd_tots.get("window_solar_GJ", 0):.2f} GJ) · '
            f'Ground floor: {bd_tots.get("floor_GJ", 0):+.2f} GJ · '
            f'Coupled interior partition storage: {bd_tots.get("interior_storage_GJ", 0):+.4f} GJ · '
            f'Annual conservation residual: {bd_tots.get("balance_residual_GJ", 0):+.2f} GJ ({bd_tots.get("balance_residual_pct", 0):.2f}%)'
        )
        bd_html = (
            f'<h2><span class="ar">{bd_title_ar}</span><span class="en">{bd_title_en}</span></h2>'
            '<div class="chart-box">'
            + ''.join(bd_rows)
            + f'<p style="margin:.65rem 0 0;font-size:.82rem;color:#47605a">'
            f'<span class="ar">{bd_note_ar}</span><span class="en">{bd_note_en}</span></p>'
            + '</div>'
        )

    hvac_eu = r.get('hvac_end_uses')
    hvac_kind = (hvac_eu or {}).get('hvac_system') or opt.get('hvac_system', 'ideal_loads')
    is_vav = bool(hvac_eu and hvac_kind == 'packaged_vav')
    is_ptac = bool(hvac_eu and hvac_kind == 'ptac_split')
    is_real_hvac = is_vav or is_ptac
    hvac_badge_ar = (
        'تكييف مركزي حقيقي (Packaged VAV + Reheat)' if is_vav
        else ('تكييف سبليت مستقل لكل غرفة (Split DX / PTAC)' if is_ptac else 'أحمال حرارية مثالية لكل غرفة')
    )
    hvac_badge_en = (
        'Central Packaged VAV + Electric Reheat' if is_vav
        else ('Per-Room Split DX / PTAC' if is_ptac else 'Per-Zone Ideal Loads Air System')
    )
    vav_section_html = ''
    if is_real_hvac:
        tot_eu = max(0.01, float(hvac_eu.get('total_hvac_elec_kWh') or 0.01))
        if is_vav:
            eu_items = [
                ('ضواغط ومكثف التبريد المركزي (2-Speed DX)', '2-Speed DX Cooling Coil', hvac_eu.get('dx_cooling_elec_kWh', 0.0), '#2563eb'),
                ('مروحة الإمداد متغيرة التدفق (VAV Fan)', 'VAV Variable-Speed Supply Fan', hvac_eu.get('supply_fan_elec_kWh', 0.0), '#0d9488'),
                ('ملفات إعادة التسخين بالوحدات الطرفية (Reheat)', 'Per-Zone VAV Electric Reheat', hvac_eu.get('vav_reheat_elec_kWh', 0.0), '#d97706'),
                ('ملف التدفئة المركزي', 'Central Heating Coil', hvac_eu.get('central_heating_elec_kWh', 0.0), '#c05621'),
            ]
            sec_title_ar = 'تفصيل الكهرباء الفعلية لنظام التكييف المركزي (Packaged VAV + Reheat)'
            sec_title_en = 'Central Packaged VAV + Electric Reheat — Real EnergyPlus Electricity Metering'
        else:
            eu_items = [
                ('ضواغط وحدات السبليت المستقلة (Per-Room DX)', 'Per-Room Split DX Cooling Coils', hvac_eu.get('dx_cooling_elec_kWh', 0.0), '#2563eb'),
                ('مراوح الوحدات الداخلية المتقطعة (Cycling Fans)', 'Per-Room Cycling Supply Fans', hvac_eu.get('supply_fan_elec_kWh', 0.0), '#0d9488'),
                ('سخانات التدفئة الكهربائية بالوحدات', 'Per-Room Electric Heating Coils', hvac_eu.get('central_heating_elec_kWh', 0.0), '#c05621'),
            ]
            sec_title_ar = 'تفصيل الكهرباء الفعلية لوحدات التكييف المستقلة (Split DX / PTAC)'
            sec_title_en = 'Per-Room Split DX / PTAC — Real EnergyPlus Electricity Metering'
        eu_rows = []
        for ar_l, en_l, val_kwh, col in eu_items:
            pct = 100.0 * val_kwh / tot_eu
            eu_rows.append(
                f'<div class="bd-row">'
                f'<span><strong><span class="ar">{ar_l}</span><span class="en">{en_l}</span></strong></span>'
                f'<div class="bar-bg"><div class="bar-fg" style="width:{max(1.5, pct):.1f}%;background:{col}"></div></div>'
                f'<bdi style="font-weight:700;white-space:nowrap">{val_kwh:,.1f} kWh_e ({pct:.1f}%)</bdi>'
                f'</div>'
            )
        eff_cop_txt = f"{hvac_eu['effective_system_cop']:.2f}" if hvac_eu.get('effective_system_cop') is not None else '—'
        vav_section_html = (
            f'<h2><span class="ar">{sec_title_ar}</span><span class="en">{sec_title_en}</span></h2>'
            '<div class="chart-box">'
            + ''.join(eu_rows)
            + '<p style="margin:.65rem 0 0;font-size:.84rem;color:#35514b">'
            f'<span class="ar">إجمالي كهرباء التكييف الفعلية من EnergyPlus: <bdi><b>{hvac_eu.get("total_hvac_elec_kWh", 0):,.1f} kWh_e</b></bdi> · '
            f'معامل الأداء الفعلي للنظام (شامل المروحة): <bdi><b>COP = {eff_cop_txt}</b></bdi> · '
            f'أقصى ساعات عدم تلبية لغرفة (تبريد / تدفئة): <bdi><b>{hvac_eu.get("max_zone_unmet_cooling_hours", 0):.1f} h / {hvac_eu.get("max_zone_unmet_heating_hours", 0):.1f} h</b></bdi></span>'
            f'<span class="en">Total real HVAC electricity from EnergyPlus: <b>{hvac_eu.get("total_hvac_elec_kWh", 0):,.1f} kWh_e</b> · '
            f'Effective system COP (incl. fan): <b>{eff_cop_txt}</b> · '
            f'Max zone unmet hours (cooling / heating): <b>{hvac_eu.get("max_zone_unmet_cooling_hours", 0):.1f} h / {hvac_eu.get("max_zone_unmet_heating_hours", 0):.1f} h</b></span>'
            '</p></div>'
        )
    elec_kpi_ar = (
        'كهرباء التكييف الفعلية (Packaged VAV)' if is_vav
        else ('كهرباء التكييف الفعلية (Split DX / PTAC)' if is_ptac else f'الكهرباء والتكلفة التقديرية (COP {opt["cop"]})')
    )
    elec_kpi_en = (
        'Real HVAC Electricity (Packaged VAV)' if is_vav
        else ('Real HVAC Electricity (Split DX / PTAC)' if is_ptac else f'Est. HVAC Electricity & Cost (COP {opt["cop"]})')
    )

    sched_labels = {
        'saudi_classroom': ('قاعة جامعية سعودية', 'Saudi University Classroom'),
        'saudi_office': ('مبنى إداري / مكتبي', 'Saudi Office Building'),
        'saudi_residential': ('مبنى سكني سعودي', 'Saudi Residential Building'),
        'always_on': ('تشغيل مستمر 24/7', 'Continuous 24/7'),
    }
    sched_ar, sched_en = sched_labels.get(opt['schedule_profile'], (opt['schedule_profile'], opt['schedule_profile']))
    weather_html = _weather_bilingual_html(w)

    sbc = summary.get('sbc_compliance')
    sbc_html = ''
    if sbc and sbc.get('checks'):
        s_rows = []
        for c in sbc['checks']:
            u = f" {c['unit']}" if c.get('unit') else ''
            b_cls = 'background:#dcfce7;color:#166534' if c['passed'] else 'background:#fee2e2;color:#991b1b'
            b_ar = '✓ مطابق' if c['passed'] else '✗ تجاوز'
            b_en = '✓ Pass' if c['passed'] else '✗ Exceeds'
            s_rows.append(
                f'<tr><td><span class="ar">{html.escape(c["label_ar"])}</span><span class="en">{html.escape(c["label_en"])}</span></td>'
                f'<td><bdi>{c["actual"]}{u}</bdi></td><td><bdi>≤ {c["limit"]}{u}</bdi></td>'
                f'<td><span class="badge" style="{b_cls}"><span class="ar">{b_ar}</span><span class="en">{b_en}</span></span></td></tr>'
            )
        sbc_bg = '#ecfdf5;border-inline-start:4px solid #0d5a50;color:#065f46' if sbc['overall_pass'] else '#fff7ed;border-inline-start:4px solid #d97706;color:#9a3412'
        sbc_html = (
            f'<h2><span class="ar">{html.escape(sbc["title_ar"])} — {html.escape(sbc["climate_zone_ar"])}</span>'
            f'<span class="en">{html.escape(sbc["title_en"])} — {html.escape(sbc["climate_zone_en"])}</span></h2>'
            f'<p style="padding:.6rem .85rem;border-radius:8px;margin:.45rem 0;font-weight:600;background:{sbc_bg}">'
            f'<span class="ar">{html.escape(sbc["summary_ar"])}</span>'
            f'<span class="en">{html.escape(sbc["summary_en"])}</span></p>'
            '<table><thead><tr>'
            '<th><span class="ar">العنصر</span><span class="en">Component</span></th>'
            '<th><span class="ar">قيمة المبنى</span><span class="en">Building Value</span></th>'
            '<th><span class="ar">حد الكود</span><span class="en">SBC Limit</span></th>'
            '<th><span class="ar">الحالة</span><span class="en">Status</span></th>'
            f'</tr></thead><tbody>{"".join(s_rows)}</tbody></table>'
        )

    carpet_svg = render_ladybug_carpet_svg(r.get('hourly_carpet_12x24'))
    carpet_html = (
        '<div class="chart-box" style="margin-top:.75rem">' + carpet_svg + '</div>'
        if carpet_svg else ''
    )
    gv = m.get('geometry_validation') or {}
    gv_html = ''
    if gv:
        chk = gv.get('checks') or {}
        gv_bg = '#ecfdf5;border-inline-start:4px solid #0d5a50;color:#065f46' if gv.get('status') == 'valid' else '#fff7ed;border-inline-start:4px solid #d97706;color:#9a3412'
        gv_html = (
            f'<p style="padding:.55rem .8rem;border-radius:8px;margin:.55rem 0;font-weight:600;font-size:.86rem;background:{gv_bg}">'
            f'<span class="ar">{html.escape(gv.get("summary_ar", ""))} (تداخلات: {chk.get("zone_overlaps", 0)} · غير مستوية: {chk.get("non_planar_surfaces", 0)} · غرف مفتوحة: {chk.get("unclosed_zones", 0)} · تجاوز نوافذ: {chk.get("window_overflows", 0)})</span>'
            f'<span class="en">{html.escape(gv.get("summary_en", ""))} (Overlaps: {chk.get("zone_overlaps", 0)} · Non-Planar: {chk.get("non_planar_surfaces", 0)} · Open Zones: {chk.get("unclosed_zones", 0)} · Window Overflows: {chk.get("window_overflows", 0)})</span>'
            '</p>'
        )

    zo_report = opt.get('zone_overrides') or {}
    zo_html = ''
    if zo_report:
        zo_rows = []
        for zkey in sorted(zo_report.keys()):
            zcfg = zo_report[zkey]
            parts = ', '.join(f'{k}={v}' for k, v in sorted(zcfg.items()))
            zo_rows.append(
                f'<tr><td><bdi>{html.escape(str(zkey))}</bdi></td>'
                f'<td><bdi>{html.escape(parts)}</bdi></td></tr>'
            )
        zo_html = (
            '<h2><span class="ar">التخصيصات المطبّقة على المناطق (Per-Zone Overrides)</span>'
            '<span class="en">Per-Zone Custom Overrides</span></h2>'
            '<table><thead><tr>'
            '<th><span class="ar">معرّف المنطقة</span><span class="en">Zone ID / Name</span></th>'
            '<th><span class="ar">القيم المخصّصة</span><span class="en">Overridden Parameters</span></th>'
            f'</tr></thead><tbody>{"".join(zo_rows)}</tbody></table>'
        )

    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<title>Multi-Zone 3D EnergyPlus Report — {html.escape(m['building_name'])}</title>
<style>
body{{font-family:Tahoma,system-ui,sans-serif;margin:0;padding:1.5rem;background:#f5f8f6;color:#152b2c;line-height:1.55}}
.wrap{{max-width:72rem;margin:auto;background:#fff;border:1px solid #cbd9cf;border-radius:.85rem;padding:1.5rem;box-shadow:0 4px 18px rgba(0,0,0,.05)}}
.head{{display:flex;justify-content:space-between;align-items:flex-start;gap:1rem;flex-wrap:wrap;border-bottom:2.5px solid #005936;padding-bottom:.9rem;margin-bottom:1.1rem}}
.head-actions{{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}}
.print-btn{{font:inherit;font-size:.86rem;font-weight:700;padding:.35rem .8rem;border-radius:.5rem;border:1px solid #0d5a50;background:#0d5a50;color:#fff;cursor:pointer}}
.lang-btn{{font:inherit;font-size:.86rem;font-weight:700;padding:.35rem .8rem;border-radius:.5rem;border:1px solid #0d5a50;background:#fff;color:#0d5a50;cursor:pointer}}
h1{{margin:0;font-size:1.5rem;color:#005936}}
h2{{margin:1.3rem 0 .6rem;font-size:1.12rem;color:#0d5a50;border-bottom:1px solid #dce7e0;padding-bottom:.3rem}}
.badge{{display:inline-block;padding:.2rem .65rem;border-radius:999px;font-size:.82rem;font-weight:700;background:#e4f3ec;color:#005936}}
.kpis{{display:grid;gap:.75rem;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));margin:.8rem 0}}
.kpi{{padding:.75rem .9rem;background:#eef6f1;border:1px solid #cde0d5;border-radius:.6rem}}
.kpi small{{display:block;color:#47605a;font-size:.8rem}}
.kpi strong{{display:block;font-size:1.2rem;color:#0d5a50;margin-top:.15rem}}
table{{width:100%;border-collapse:collapse;font-size:.88rem;margin-top:.6rem}}
th,td{{padding:.5rem .55rem;border-bottom:1px solid #dce6e0;text-align:start}}
th{{background:#f0f6f2;color:#0d5a50}}
.eui-cell{{display:flex;align-items:center;gap:.45rem}}
.bd-row{{display:grid;grid-template-columns:minmax(13rem,18rem) 1fr auto;align-items:center;gap:.7rem;margin:.42rem 0;font-size:.86rem}}
.bar-bg{{flex:1;min-width:5rem;height:.65rem;background:#e6efea;border-radius:999px;overflow:hidden}}
.bar-fg{{height:100%;border-radius:999px}}
.diag-grid{{display:grid;gap:.55rem;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr));background:#fafcf9;border:1px solid #dce7e0;border-radius:.6rem;padding:.75rem;font-size:.85rem}}
.chart-box{{margin:.8rem 0;padding:.8rem;background:#fafcf9;border:1px solid #dce7e0;border-radius:.65rem;overflow-x:auto}}
html[lang="ar"] .en{{display:none}}
html[lang="en"] .ar{{display:none}}
@media print{{.no-print{{display:none !important}} body{{background:#fff;padding:0}}.wrap{{border:0;box-shadow:none}}}}
</style>
</head>
<body>
<div class="wrap">
<div class="head">
<div>
<h1><span class="ar">تقرير المحاكاة ثلاثية الأبعاد متعددة المناطق — EnergyPlus</span><span class="en">Multi-Zone 3D EnergyPlus Simulation Report</span></h1>
<p style="margin:.3rem 0 0"><strong>{html.escape(m['building_name'])}</strong> ({html.escape(m['filename'])}) · <span class="ar">الطقس:</span><span class="en">Weather:</span> {weather_html}</p>
</div>
<div class="head-actions">
<span class="badge"><span class="ar">{html.escape(mode_badge_ar)}</span><span class="en">{html.escape(mode_badge_en)}</span></span>
<span class="badge" style="background:#eef2ff;color:#1e40af"><span class="ar">{html.escape(hvac_badge_ar)}</span><span class="en">{html.escape(hvac_badge_en)}</span></span>
<button type="button" id="toggle-lang" class="lang-btn no-print"><span class="ar">English</span><span class="en">العربية</span></button>
<button type="button" class="print-btn no-print" onclick="window.print()"><span class="ar">طباعة / PDF</span><span class="en">Print / PDF</span></button>
</div>
</div>

<div class="kpis">
<div class="kpi"><small><span class="ar">عدد الغرف / الطوابق</span><span class="en">Zones &amp; Storeys</span></small><strong><span class="ar">{r['total_zones']} غرفة · {m.get('storeys_count', 1)} طابق</span><span class="en">{r['total_zones']} Zones · {m.get('storeys_count', 1)}F</span></strong></div>
<div class="kpi"><small><span class="ar">المساحة الإجمالية</span><span class="en">Total Floor Area</span></small><strong><bdi>{r['total_floor_area_m2']:,.1f} m²</bdi></strong></div>
<div class="kpi"><small><span class="ar">حمل التبريد الحراري</span><span class="en">Annual Thermal Cooling</span></small><strong><bdi>{r['annual_cooling_kWh']:,.1f} kWh_th</bdi></strong><small><bdi>{r['annual_cooling_GJ']:.2f} GJ</bdi></small></div>
<div class="kpi"><small><span class="ar">حمل التدفئة الحراري</span><span class="en">Annual Thermal Heating</span></small><strong><bdi>{r['annual_heating_kWh']:,.1f} kWh_th</bdi></strong><small><bdi>{r['annual_heating_GJ']:.2f} GJ</bdi></small></div>
<div class="kpi"><small><span class="ar">كثافة الحمل الحراري (EUI)</span><span class="en">Thermal EUI</span></small><strong><bdi>{r['thermal_eui_kWh_m2']:.1f} kWh_th/m²·yr</bdi></strong></div>
<div class="kpi"><small><span class="ar">{elec_kpi_ar}</span><span class="en">{elec_kpi_en}</span></small><strong><bdi>{r['estimated_hvac_elec_kWh']:,.1f} kWh_e</bdi></strong><small><span class="ar"><bdi>{r['estimated_hvac_cost_SAR']:,.0f}</bdi> ريال/سنة</span><span class="en">{r['estimated_hvac_cost_SAR']:,.0f} SAR/yr</span></small></div>
</div>

{geo_svg_pair}
{vav_section_html}

<h2><span class="ar">2. فحص الهندسة والربط الحراري ثلاثي الأبعاد</span><span class="en">2. 3D Topology &amp; Geometry Diagnostics</span></h2>
<div class="diag-grid">
<div><strong><span class="ar">الأسطح الخارجية:</span><span class="en">Exterior Surfaces:</span></strong> {d['exterior_surfaces']}</div>
<div><strong><span class="ar">أزواج الجدران/الأسقف المشتركة:</span><span class="en">Coupled Interior Pairs:</span></strong> {d['coupled_interior_pairs']}</div>
<div><strong><span class="ar">النوافذ المترجمة:</span><span class="en">Translated Windows:</span></strong> {d['windows_translated']} (<bdi>{m['total_window_area_m2']:.1f} m²</bdi>)</div>
<div><strong><span class="ar">أسطح التظليل:</span><span class="en">Shading Surfaces:</span></strong> {d['shading_surfaces']}</div>
<div><strong><span class="ar">متجهات مُصحّحة:</span><span class="en">Flipped Normals Fixed:</span></strong> {d['flipped_normals']}</div>
<div><strong><span class="ar">شظايا مهملة:</span><span class="en">Skipped Slivers:</span></strong> {d['skipped_slivers']}</div>
<div><strong><span class="ar">جدول التشغيل:</span><span class="en">Operating Schedule:</span></strong> <span class="ar">{html.escape(sched_ar)}</span><span class="en">{html.escape(sched_en)}</span></div>
<div><strong><span class="ar">ضبط الثرموستات:</span><span class="en">Thermostat Setpoints:</span></strong> <bdi>{opt['heating_setpoint_C']}–{opt['cooling_setpoint_C']} °C</bdi></div>
</div>
{gv_html}

<h2><span class="ar">3. التوزيع الشهري لأحمال التبريد والتدفئة الحرارية (kWh_th)</span><span class="en">3. Monthly Thermal Cooling &amp; Heating Loads (kWh_th)</span></h2>
<div class="chart-box">
<svg viewBox="0 0 725 220" dir="ltr" style="width:100%;max-width:46rem;display:block;margin:auto">
{''.join(grid_svg)}
<line x1="58" y1="185" x2="712" y2="185" stroke="#9ab2a6" stroke-width="1.2"/>
{''.join(bars_svg)}
<rect x="64" y="8" width="12" height="10" fill="#2980b9" rx="2"/><text class="en" x="82" y="17" font-size="11" fill="#152b2c">Cooling Load (kWh_th)</text><text class="ar" x="82" y="17" font-size="11" fill="#152b2c">حمل التبريد (kWh_th)</text>
<rect x="220" y="8" width="12" height="10" fill="#d35400" rx="2"/><text class="en" x="238" y="17" font-size="11" fill="#152b2c">Heating Load (kWh_th)</text><text class="ar" x="238" y="17" font-size="11" fill="#152b2c">حمل التدفئة (kWh_th)</text>
</svg>
</div>
{carpet_html}

{bd_html}

<h2><span class="ar">5. ترتيب الغرف حسب كثافة الطاقة الحرارية</span><span class="en">5. Room-by-Room Thermal Hotspots</span></h2>
<table>
<thead><tr>
<th><span class="ar">الترتيب</span><span class="en">Rank</span></th>
<th><span class="ar">الغرفة / الطابق</span><span class="en">Zone / Storey</span></th>
<th><span class="ar">المساحة (m²)</span><span class="en">Area (m²)</span></th>
<th><span class="ar">التبريد (kWh_th)</span><span class="en">Cooling (kWh_th)</span></th>
<th><span class="ar">التدفئة (kWh_th)</span><span class="en">Heating (kWh_th)</span></th>
<th><span class="ar">كثافة الحمل (kWh_th/m²·yr)</span><span class="en">Thermal EUI (kWh_th/m²·yr)</span></th>
<th><span class="ar">الذروة تبريد/تدفئة (kW)</span><span class="en">Peak Cool/Heat (kW)</span></th>
<th><span class="ar">مدى الحرارة</span><span class="en">Temp Range</span></th>
</tr></thead>
<tbody>{''.join(rows_html)}</tbody>
</table>
{zo_html}
{sbc_html}
</div>
<script>
'use strict';
function setReportLang(code) {{
  const next = code === 'en' ? 'en' : 'ar';
  document.documentElement.lang = next;
  document.documentElement.dir = next === 'ar' ? 'rtl' : 'ltr';
  try {{ localStorage.setItem('cec_lang', next); }} catch {{}}
}}
try {{
  const saved = localStorage.getItem('cec_lang');
  if (saved === 'en' || saved === 'ar') setReportLang(saved);
}} catch {{}}
document.getElementById('toggle-lang').addEventListener('click', () => {{
  setReportLang(document.documentElement.lang === 'ar' ? 'en' : 'ar');
}});
</script>
</body>
</html>"""


def _evaluate_multizone_sbc(model, options, weather_meta):
    """Evaluate Saudi Building Code (SBC 601/602) on the 3D multi-zone envelope."""
    cons = model.get('constructions') or {}
    wts = model.get('window_types') or {}
    def _avg_r(role, default_r):
        tot_a = 0.0
        tot_ar = 0.0
        for s in model.get('surfaces', []):
            if s.get('construction_role') == role:
                a = max(0.01, _newell_normal_and_area(s['pts'])[1])
                rv = (cons.get(s.get('cid')) or {}).get('r_value', default_r)
                tot_a += a
                tot_ar += a * rv
        return round(tot_ar / tot_a, 3) if tot_a > 0 else default_r

    wall_r = _avg_r('wall', 2.5)
    roof_r = _avg_r('roof', 4.0)
    floor_r = _avg_r('floor', 2.2)

    ext_wall_a = sum(_newell_normal_and_area(s['pts'])[1] for s in model.get('surfaces', [])
                     if s.get('bc') == 'Outdoors' and s.get('ep_type') == 'Wall')
    win_ops = [op for op in model.get('openings', []) if op.get('ep_type') == 'Window']
    win_a = sum(op['area'] for op in win_ops)
    surf_by_name = {s.get('name'): s for s in model.get('surfaces', [])}
    north_axis = float(options.get('north_axis_deg', 0.0) or 0.0) % 360.0
    sbc_window_entries = []
    if win_a > 0:
        win_u = sum(op['area'] * (wts.get(op.get('wt_id')) or {}).get('u_value', 2.2) for op in win_ops) / win_a
        win_shgc = sum(op['area'] * (wts.get(op.get('wt_id')) or {}).get('shgc', 0.35) for op in win_ops) / win_a
        for op in win_ops:
            pts = op.get('pts') or []
            if pts:
                zs = [p[2] for p in pts]
                wh = max(0.05, max(zs) - min(zs))
                (nx, ny, _nz), _a = _newell_normal_and_area(pts)
            else:
                parent_s = surf_by_name.get(op.get('parent'))
                wh = 1.5
                (nx, ny, _nz), _a = _newell_normal_and_area(parent_s['pts']) if parent_s else ((0.0, -1.0, 0.0), 1.0)
            # Outward azimuth in degrees clockwise from North (+Y = 0 deg, +X = 90 deg, -Y = 180 deg)
            base_az = (math.degrees(math.atan2(nx, ny)) + 360.0) % 360.0
            az = (base_az + north_axis) % 360.0
            is_north = (az <= 45.0 or az >= 315.0)
            sbc_window_entries.append({
                'area': float(op['area']),
                'height_m': round(wh, 4),
                'shgc': float((wts.get(op.get('wt_id')) or {}).get('shgc', 0.35)),
                'is_north': is_north,
            })
    else:
        win_u, win_shgc = 2.2, 0.35
    wwr = (win_a / ext_wall_a) if ext_wall_a > 0 else 0.0
    # Construct area-equivalent spec with per-window actual heights & orientations (A-03).
    spec_sbc = {
        'envelope_type': 'custom',
        'schedule_profile': options.get('schedule_profile', 'saudi_classroom'),
        'wall_R_m2K_W': wall_r,
        'roof_R_m2K_W': roof_r,
        'floor_R_m2K_W': floor_r,
        'window_U_W_m2K': round(win_u, 3),
        'window_SHGC': round(win_shgc, 3),
        'length_m': 25.0,
        'width_m': 25.0,
        'height_m': 1.0,
        'window_height_m': 1.0,
        'window_width_m': round(wwr * 100.0, 4),
        'east_window_width_m': 0.0,
        'west_window_width_m': 0.0,
        'north_window_width_m': 0.0,
        'overhang_depth_m': float(options.get('overhang_depth_m', 0.0) or 0.0),
        'north_axis_deg': north_axis,
        'sbc_window_entries': sbc_window_entries,
    }
    return evaluate_sbc_compliance(spec_sbc, weather_meta=weather_meta)


# ---------------------------------------------------------------------------
# End-to-End Multi-Zone EnergyPlus 24.1.0 Execution Entry Point
# ---------------------------------------------------------------------------

def run_multizone_gbxml(package, job_review, job_run, payload, cfg, weather_path=None, weather_meta=None):
    """Translate a multi-zone gbXML file to EnergyPlus 24.1.0 IDF, run it, and export reports."""
    raw_bytes = payload['raw_bytes']
    filename = payload.get('filename', 'revit_multizone.xml')
    model = parse_multizone_gbxml(raw_bytes, filename)
    options = validate_multizone_options(payload.get('options') or {}, model)

    if weather_path is None or weather_meta is None:
        weather_path, weather_meta = default_ottawa_weather(package)
    weather_path = Path(weather_path)

    idf_text = generate_multizone_idf(model, options, weather_meta)

    case_run = Path(job_run) / 'cases' / 'multizone'
    case_review = Path(job_review) / 'cases' / 'multizone'
    case_run.mkdir(parents=True, exist_ok=True)
    case_review.mkdir(parents=True, exist_ok=True)

    idf_path = case_run / 'multizone_model.idf'
    idf_path.write_text(idf_text, encoding='utf-8')
    epw_copy = case_run / weather_path.name
    shutil.copy2(weather_path, epw_copy)

    exe, idd = energyplus_paths(cfg)
    cmd = [str(exe), '-i', str(idd), '-w', str(epw_copy), '-d', str(case_run), str(idf_path)]
    guard_err = None
    try:
        guard = run_monitored(cmd, case_run, case_run, case_review, cfg, platform_resources())
    except RuntimeError as exc:
        guard_err = str(exc)
        guard = {'exit_code': 1, 'error': guard_err}

    err_path = case_run / 'eplusout.err'
    err_text = err_path.read_text(encoding='utf-8', errors='replace') if err_path.is_file() else ''
    counts = error_counts(err_text)

    # Copy key EnergyPlus logs and IDF to review directory for auditability & download
    for fname in LOGS:
        src = case_run / fname
        if src.is_file():
            shutil.copy2(src, case_review / fname)
    review_idf = Path(job_review) / 'multizone_model.idf'
    shutil.copy2(idf_path, review_idf)

    if guard_err or guard.get('exit_code', 1) != 0 or counts.get('fatal_message_markers', 0) > 0:
        return {
            'status': 'blocked_or_failed',
            'error': f"EnergyPlus multi-zone run failed ({guard_err or 'exit=' + str(guard.get('exit_code'))}, fatal={counts.get('fatal_message_markers', 0)}, severe={counts.get('severe_message_markers', 0)}).",
            'error_counts': counts,
            'model_diagnostics': model['diagnostics'],
            'guard': guard,
        }

    results = _extract_multizone_sql(case_run / 'eplusout.sql', model, options, cfg)

    # Trim raw vertex arrays from JSON summary while keeping building coords, weather stats, and compact space loads (L-01, L-02).
    sug_dist_km = None
    if model.get('latitude') is not None and model.get('longitude') is not None:
        from gbxml_importer import _SAUDI_CITIES
        sid_match = next((c for c in _SAUDI_CITIES if c[0] == model.get('suggested_weather_id')), None)
        if sid_match is not None:
            lat1, lon1 = math.radians(float(model['latitude'])), math.radians(float(model['longitude']))
            lat2, lon2 = math.radians(sid_match[2]), math.radians(sid_match[3])
            dlat, dlon = lat2 - lat1, lon2 - lon1
            a = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
            sug_dist_km = round(6371.0 * 2.0 * math.asin(min(1.0, math.sqrt(a))), 1)

    zo_map_sum = options.get('zone_overrides') or {}
    model_summary = {
        'filename': model['filename'],
        'building_name': model['building_name'],
        'building_type': model['building_type'],
        'location_name': model['location_name'],
        'latitude': model.get('latitude'),
        'longitude': model.get('longitude'),
        'suggested_weather_id': model.get('suggested_weather_id'),
        'suggested_weather_distance_km': sug_dist_km,
        'translation_mode': model['translation_mode'],
        'storeys_count': model['storeys_count'],
        'spaces_count': len(model['spaces']),
        'spaces': [
            {
                'id': sp['id'],
                'zone_name': sp['zone_name'],
                'display_name': sp['display_name'],
                'storey_name': sp.get('storey_name', ''),
                'area_m2': round(float(sp.get('area_m2', 0.0)), 3),
                'volume_m3': round(float(sp.get('volume_m3', 0.0)), 3),
                'lpd_w_m2': round(float((zo_map_sum.get(sp['id']) or zo_map_sum.get(sp['zone_name']) or {}).get('lpd_w_m2', sp.get('lpd_w_m2', 0.0))), 3),
                'epd_w_m2': round(float((zo_map_sum.get(sp['id']) or zo_map_sum.get(sp['zone_name']) or {}).get('epd_w_m2', sp.get('epd_w_m2', 0.0))), 3),
                'people': round(float((zo_map_sum.get(sp['id']) or zo_map_sum.get(sp['zone_name']) or {}).get('people', sp.get('people', 0.0))), 3),
                'infiltration_ach': round(float((zo_map_sum.get(sp['id']) or zo_map_sum.get(sp['zone_name']) or {}).get('infiltration_ach', options.get('infiltration_ach', 0.35))), 4),
                'heating_setpoint_C': round(float((zo_map_sum.get(sp['id']) or zo_map_sum.get(sp['zone_name']) or {}).get('heating_setpoint_C', options.get('heating_setpoint_C', 20.0))), 2),
                'cooling_setpoint_C': round(float((zo_map_sum.get(sp['id']) or zo_map_sum.get(sp['zone_name']) or {}).get('cooling_setpoint_C', options.get('cooling_setpoint_C', 24.0))), 2),
                'customized': bool(zo_map_sum.get(sp['id']) or zo_map_sum.get(sp['zone_name'])),
            }
            for sp in model.get('spaces', [])
        ],
        'total_floor_area_m2': model['total_floor_area_m2'],
        'total_volume_m3': model['total_volume_m3'],
        'total_window_area_m2': model['total_window_area_m2'],
        'diagnostics': model['diagnostics'],
        'geometry_validation': model.get('geometry_validation'),
        'viewer_zones': extract_viewer_zones(model),
    }
    weather_summary = {
        'id': weather_meta.get('id', 'active'),
        'display_name': weather_meta.get('display_name', weather_meta.get('city', 'Active EPW')),
        'city': weather_meta.get('city', ''),
        'country': weather_meta.get('country', ''),
        'latitude': weather_meta.get('latitude'),
        'longitude': weather_meta.get('longitude'),
        'elevation_m': weather_meta.get('elevation_m'),
        'annual_mean_C': weather_meta.get('annual_mean_C'),
        'mean_temp_C': weather_meta.get('mean_temp_C'),
    }
    summary = {
        'status': 'workflow_completed',
        'kind': 'multizone_gbxml',
        'model': model_summary,
        'options': options,
        'weather': weather_summary,
        'error_counts': counts,
        'idf_sha256': sha(review_idf),
        'sbc_compliance': _evaluate_multizone_sbc(model, options, weather_meta),
        'results': results,
        'guard': {'elapsed_seconds': guard.get('elapsed_seconds'), 'exit_code': guard.get('exit_code')},
    }

    csv_path = Path(job_review) / 'multizone_zones.csv'
    _write_multizone_csv(csv_path, results)
    report_path = Path(job_review) / 'multizone_report.html'
    report_path.write_text(_render_multizone_html(summary), encoding='utf-8')
    dump(Path(job_review) / 'multizone_summary.json', summary)
    return summary


# ---------------------------------------------------------------------------
# Lightweight 3D Viewer Geometry Extractor + Built-In Parametric Multi-Zone Builder
# ---------------------------------------------------------------------------

def extract_viewer_zones(model):
    """Return lightweight 3D bounding boxes per space for the interactive browser 3D viewer."""
    by_zone_pts = {}
    for s in model.get('surfaces', []):
        zn = s['zone']
        by_zone_pts.setdefault(zn, []).extend(s['pts'])
    out = []
    for sp in model.get('spaces', []):
        pts = by_zone_pts.get(sp['zone_name']) or sp.get('surface_pts') or []
        if not pts:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        zs = [p[2] for p in pts]
        out.append({
            'id': sp['id'],
            'name': sp['display_name'],
            'storey': sp['storey_name'],
            'x0': round(min(xs), 3), 'x1': round(max(xs), 3),
            'y0': round(min(ys), 3), 'y1': round(max(ys), 3),
            'z0': round(min(zs), 3), 'z1': round(max(zs), 3),
            'area_m2': round(sp['area_m2'], 2),
        })
    return out


def _poly_xml(pts):
    body = ''.join(
        f'<CartesianPoint><Coordinate>{x:.4f}</Coordinate><Coordinate>{y:.4f}</Coordinate><Coordinate>{z:.4f}</Coordinate></CartesianPoint>'
        for x, y, z in pts
    )
    return f'<PlanarGeometry><PolyLoop>{body}</PolyLoop></PlanarGeometry>'


def build_parametric_multizone_gbxml(spec):
    """Build a true 3D multi-zone gbXML file parametrically (NO Revit required!).

    Supports two engineering zoning layouts:
      - 'grid': zones_x (1..8) x zones_y (1..6) x floors (1..10) rectangular rooms
        with coupled interior partition walls and inter-floor slabs.
      - 'core_perimeter': ASHRAE 90.1 5-zone/floor layout (South, East, North, West
        perimeters + Interior Core) x floors (1..10) with full inter-zone coupling.
    """
    require(isinstance(spec, dict), 'Provide a parametric multi-zone specification.')
    layout = str(spec.get('layout') or 'grid').strip().lower()
    require(layout in ('grid', 'core_perimeter'), 'layout must be "grid" or "core_perimeter".')

    l = float(spec.get('length_m', 18.0))
    w = float(spec.get('width_m', 12.0))
    h = float(spec.get('height_m', 3.2))
    floors = int(spec.get('floors', 2))
    require(2.0 <= l <= 100.0 and 2.0 <= w <= 100.0 and 2.0 <= h <= 6.0,
            'Building dimensions must be within length/width [2, 100] m and height [2, 6] m.')
    require(1 <= floors <= 10, 'floors must be an integer in [1, 10].')

    wall_r = _clamp(float(spec.get('wall_R_m2K_W', 2.85)), 0.2, 10.0)
    roof_r = _clamp(float(spec.get('roof_R_m2K_W', 4.60)), 0.2, 10.0)
    floor_r = _clamp(float(spec.get('floor_R_m2K_W', 2.20)), 0.2, 10.0)
    wwr = _clamp(float(spec.get('window_wwr', 0.25)), 0.0, 0.65)
    win_u = _clamp(float(spec.get('window_U_W_m2K', 1.95)), 0.5, 6.0)
    win_shgc = _clamp(float(spec.get('window_SHGC', 0.26)), 0.1, 0.9)
    lpd = _clamp(float(spec.get('lpd_w_m2', 9.0)), 0.0, 40.0)
    epd = _clamp(float(spec.get('epd_w_m2', 7.5)), 0.0, 60.0)
    sched = str(spec.get('schedule_profile') or 'saudi_classroom')
    btype = 'Office' if sched == 'saudi_office' else ('MultiFamily' if sched == 'saudi_residential' else 'SchoolOrUniversity')

    storeys_xml = [
        f'<BuildingStorey id="st_{f}"><Name>Level {f + 1}</Name><Level>{f * h:.3f}</Level></BuildingStorey>'
        for f in range(floors)
    ]
    spaces_xml = []
    surfs_xml = []

    def win_on_wall(p0, p1, z0, z1, wid_tag):
        if wwr < 0.03:
            return ''
        wx = p1[0] - p0[0]
        wy = p1[1] - p0[1]
        wall_len = math.hypot(wx, wy)
        if wall_len < 0.8 or (z1 - z0) < 1.2:
            return ''
        sc = math.sqrt(min(0.75, wwr))
        mx = (1.0 - sc) * 0.5
        wz0 = z0 + (z1 - z0) * mx
        wz1 = z1 - (z1 - z0) * mx
        q0 = (p0[0] + wx * mx, p0[1] + wy * mx, wz0)
        q1 = (p1[0] - wx * mx, p1[1] - wy * mx, wz0)
        q2 = (p1[0] - wx * mx, p1[1] - wy * mx, wz1)
        q3 = (p0[0] + wx * mx, p0[1] + wy * mx, wz1)
        return f'<Opening id="win_{wid_tag}" openingType="FixedWindow" windowTypeIdRef="wt_param">{_poly_xml([q0, q1, q2, q3])}</Opening>'

    if layout == 'grid':
        nx = int(spec.get('zones_x', 3))
        ny = int(spec.get('zones_y', 2))
        require(1 <= nx <= 8 and 1 <= ny <= 6, 'zones_x must be in [1, 8] and zones_y in [1, 6].')
        total_z = nx * ny * floors
        require(total_z <= MAX_MULTIZONE_SPACES, f'Total zones ({total_z}) exceeds maximum {MAX_MULTIZONE_SPACES}.')
        dx, dy = l / nx, w / ny
        bldg_label = f'Parametric {nx}x{ny}x{floors}F Multi-Zone ({total_z} Zones)'

        for f in range(floors):
            z0, z1 = f * h, (f + 1) * h
            for ix in range(nx):
                for iy in range(ny):
                    sid = f'sp_f{f+1}_x{ix+1}_y{iy+1}'
                    x0, x1 = ix * dx, (ix + 1) * dx
                    y0, y1 = iy * dy, (iy + 1) * dy
                    area = dx * dy
                    spaces_xml.append(
                        f'<Space id="{sid}" buildingStoreyIdRef="st_{f}">'
                        f'<Name>L{f+1} Zone {ix+1}-{iy+1}</Name>'
                        f'<Area>{area:.3f}</Area><Volume>{area * h:.3f}</Volume>'
                        f'<PeopleNumber>{max(1.0, area / 12.0):.1f}</PeopleNumber>'
                        f'<LightPowerPerArea unit="WattPerSquareMeter">{lpd:.2f}</LightPowerPerArea>'
                        f'<EquipPowerPerArea unit="WattPerSquareMeter">{epd:.2f}</EquipPowerPerArea></Space>'
                    )
                    if iy == 0:
                        surfs_xml.append(
                            f'<Surface id="sw_{sid}" surfaceType="ExteriorWall" constructionIdRef="c_wall">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/>'
                            f'{_poly_xml([(x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)])}'
                            f'{win_on_wall((x0, y0), (x1, y0), z0, z1, "s_" + sid)}</Surface>'
                        )
                    if iy == ny - 1:
                        surfs_xml.append(
                            f'<Surface id="nw_{sid}" surfaceType="ExteriorWall" constructionIdRef="c_wall">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/>'
                            f'{_poly_xml([(x1, y1, z0), (x0, y1, z0), (x0, y1, z1), (x1, y1, z1)])}'
                            f'{win_on_wall((x1, y1), (x0, y1), z0, z1, "n_" + sid)}</Surface>'
                        )
                    else:
                        nb = f'sp_f{f+1}_x{ix+1}_y{iy+2}'
                        surfs_xml.append(
                            f'<Surface id="in_{sid}" surfaceType="InteriorWall" constructionIdRef="c_iwall">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/><AdjacentSpaceId spaceIdRef="{nb}"/>'
                            f'{_poly_xml([(x1, y1, z0), (x0, y1, z0), (x0, y1, z1), (x1, y1, z1)])}</Surface>'
                        )
                    if ix == 0:
                        surfs_xml.append(
                            f'<Surface id="ww_{sid}" surfaceType="ExteriorWall" constructionIdRef="c_wall">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/>'
                            f'{_poly_xml([(x0, y1, z0), (x0, y0, z0), (x0, y0, z1), (x0, y1, z1)])}'
                            f'{win_on_wall((x0, y1), (x0, y0), z0, z1, "w_" + sid)}</Surface>'
                        )
                    if ix == nx - 1:
                        surfs_xml.append(
                            f'<Surface id="ew_{sid}" surfaceType="ExteriorWall" constructionIdRef="c_wall">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/>'
                            f'{_poly_xml([(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)])}'
                            f'{win_on_wall((x1, y0), (x1, y1), z0, z1, "e_" + sid)}</Surface>'
                        )
                    else:
                        nb = f'sp_f{f+1}_x{ix+2}_y{iy+1}'
                        surfs_xml.append(
                            f'<Surface id="ie_{sid}" surfaceType="InteriorWall" constructionIdRef="c_iwall">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/><AdjacentSpaceId spaceIdRef="{nb}"/>'
                            f'{_poly_xml([(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)])}</Surface>'
                        )
                    if f == 0:
                        surfs_xml.append(
                            f'<Surface id="fl_{sid}" surfaceType="SlabOnGrade" constructionIdRef="c_floor">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/>'
                            f'{_poly_xml([(x0, y1, z0), (x1, y1, z0), (x1, y0, z0), (x0, y0, z0)])}</Surface>'
                        )
                    if f == floors - 1:
                        surfs_xml.append(
                            f'<Surface id="rf_{sid}" surfaceType="Roof" constructionIdRef="c_roof">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/>'
                            f'{_poly_xml([(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)])}</Surface>'
                        )
                    else:
                        up = f'sp_f{f+2}_x{ix+1}_y{iy+1}'
                        surfs_xml.append(
                            f'<Surface id="sl_{sid}" surfaceType="InteriorFloor" constructionIdRef="c_islab">'
                            f'<AdjacentSpaceId spaceIdRef="{sid}"/><AdjacentSpaceId spaceIdRef="{up}"/>'
                            f'{_poly_xml([(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)])}</Surface>'
                        )
    else:
        # ASHRAE 90.1 Core + 4 Perimeter Zones per floor (5 zones/floor, trapezoidal perimeter corners)
        d = min(4.5, 0.25 * min(l, w))
        require(l > 2.2 * d and w > 2.2 * d, 'Building must be at least 5 m x 5 m for Core + Perimeter zoning.')
        total_z = 5 * floors
        bldg_label = f'ASHRAE Core + 4 Perimeter ({total_z} Zones, {floors}F)'
        # Floor plan vertices: outer (0,0)-(l,0)-(l,w)-(0,w); inner (d,d)-(l-d,d)-(l-d,w-d)-(d,w-d)
        o0, o1, o2, o3 = (0.0, 0.0), (l, 0.0), (l, w), (0.0, w)
        i0, i1, i2, i3 = (d, d), (l - d, d), (l - d, w - d), (d, w - d)
        zone_defs = [
            ('south', 'South Perimeter', [o0, o1, i1, i0], (o0, o1)),
            ('east', 'East Perimeter', [o1, o2, i2, i1], (o1, o2)),
            ('north', 'North Perimeter', [o2, o3, i3, i2], (o2, o3)),
            ('west', 'West Perimeter', [o3, o0, i0, i3], (o3, o0)),
            ('core', 'Interior Core', [i0, i1, i2, i3], None),
        ]
        # Interior walls: 4 perimeter-core walls + 4 diagonal corner miter walls between adjacent perimeters
        int_walls = [
            ('south', 'core', i0, i1),
            ('east', 'core', i1, i2),
            ('north', 'core', i2, i3),
            ('west', 'core', i3, i0),
            ('south', 'east', o1, i1),
            ('east', 'north', o2, i2),
            ('north', 'west', o3, i3),
            ('west', 'south', o0, i0),
        ]

        def poly2d_area(poly):
            a = 0.0
            for idx in range(len(poly)):
                x1_, y1_ = poly[idx]
                x2_, y2_ = poly[(idx + 1) % len(poly)]
                a += x1_ * y2_ - x2_ * y1_
            return abs(a) * 0.5

        for f in range(floors):
            z0, z1 = f * h, (f + 1) * h
            for zkey, zlabel, poly2d, ext_edge in zone_defs:
                sid = f'sp_f{f+1}_{zkey}'
                area = poly2d_area(poly2d)
                spaces_xml.append(
                    f'<Space id="{sid}" buildingStoreyIdRef="st_{f}">'
                    f'<Name>L{f+1} {zlabel}</Name>'
                    f'<Area>{area:.3f}</Area><Volume>{area * h:.3f}</Volume>'
                    f'<PeopleNumber>{max(1.0, area / 12.0):.1f}</PeopleNumber>'
                    f'<LightPowerPerArea unit="WattPerSquareMeter">{lpd:.2f}</LightPowerPerArea>'
                    f'<EquipPowerPerArea unit="WattPerSquareMeter">{epd:.2f}</EquipPowerPerArea></Space>'
                )
                if ext_edge is not None:
                    p0, p1 = ext_edge
                    surfs_xml.append(
                        f'<Surface id="ext_{sid}" surfaceType="ExteriorWall" constructionIdRef="c_wall">'
                        f'<AdjacentSpaceId spaceIdRef="{sid}"/>'
                        f'{_poly_xml([(p0[0], p0[1], z0), (p1[0], p1[1], z0), (p1[0], p1[1], z1), (p0[0], p0[1], z1)])}'
                        f'{win_on_wall(p0, p1, z0, z1, sid)}</Surface>'
                    )
                if f == 0:
                    fl_pts = [(x, y, z0) for x, y in reversed(poly2d)]
                    surfs_xml.append(
                        f'<Surface id="fl_{sid}" surfaceType="SlabOnGrade" constructionIdRef="c_floor">'
                        f'<AdjacentSpaceId spaceIdRef="{sid}"/>{_poly_xml(fl_pts)}</Surface>'
                    )
                if f == floors - 1:
                    rf_pts = [(x, y, z1) for x, y in poly2d]
                    surfs_xml.append(
                        f'<Surface id="rf_{sid}" surfaceType="Roof" constructionIdRef="c_roof">'
                        f'<AdjacentSpaceId spaceIdRef="{sid}"/>{_poly_xml(rf_pts)}</Surface>'
                    )
                else:
                    up = f'sp_f{f+2}_{zkey}'
                    sl_pts = [(x, y, z1) for x, y in poly2d]
                    surfs_xml.append(
                        f'<Surface id="sl_{sid}" surfaceType="InteriorFloor" constructionIdRef="c_islab">'
                        f'<AdjacentSpaceId spaceIdRef="{sid}"/><AdjacentSpaceId spaceIdRef="{up}"/>'
                        f'{_poly_xml(sl_pts)}</Surface>'
                    )
            for k_a, k_b, p0, p1 in int_walls:
                sa, sb = f'sp_f{f+1}_{k_a}', f'sp_f{f+1}_{k_b}'
                surfs_xml.append(
                    f'<Surface id="iw_f{f+1}_{k_a}_{k_b}" surfaceType="InteriorWall" constructionIdRef="c_iwall">'
                    f'<AdjacentSpaceId spaceIdRef="{sa}"/><AdjacentSpaceId spaceIdRef="{sb}"/>'
                    f'{_poly_xml([(p0[0], p0[1], z0), (p1[0], p1[1], z0), (p1[0], p1[1], z1), (p0[0], p0[1], z1)])}</Surface>'
                )

    xml_str = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gbXML xmlns="http://www.gbxml.org/schema" version="6.01" temperatureUnit="C" '
        'lengthUnit="Meters" areaUnit="SquareMeters" volumeUnit="CubicMeters" useSIUnitsForResults="true">\n'
        '  <Campus id="campus-param">\n'
        '    <Location><Name>Parametric Multi-Zone Site</Name></Location>\n'
        f'    <Building id="bldg-param" buildingType="{btype}">\n'
        f'      <Name>{html.escape(bldg_label)}</Name>\n'
        f'      <Area>{l * w * floors:.2f}</Area>\n'
        + '\n'.join(storeys_xml) + '\n'
        + '\n'.join(spaces_xml) + '\n'
        '    </Building>\n'
        + '\n'.join(surfs_xml) + '\n'
        '  </Campus>\n'
        f'  <Construction id="c_wall"><Name>Parametric Ext Wall</Name><R-value unit="SquareMeterKPerW">{wall_r:.4f}</R-value></Construction>\n'
        f'  <Construction id="c_roof"><Name>Parametric Roof</Name><R-value unit="SquareMeterKPerW">{roof_r:.4f}</R-value></Construction>\n'
        f'  <Construction id="c_floor"><Name>Parametric Slab</Name><R-value unit="SquareMeterKPerW">{floor_r:.4f}</R-value></Construction>\n'
        '  <Construction id="c_iwall"><Name>Interior Partition</Name><R-value unit="SquareMeterKPerW">0.45</R-value></Construction>\n'
        '  <Construction id="c_islab"><Name>Interior Floor Slab</Name><R-value unit="SquareMeterKPerW">0.65</R-value></Construction>\n'
        f'  <WindowType id="wt_param"><Name>Parametric Glazing</Name><U-value unit="WPerSquareMeterK">{win_u:.4f}</U-value>'
        f'<SolarHeatGainCoeff>{win_shgc:.4f}</SolarHeatGainCoeff></WindowType>\n'
        '</gbXML>\n'
    )
    fname = f'parametric_{layout}_{floors}F.xml'
    return xml_str.encode('utf-8'), fname


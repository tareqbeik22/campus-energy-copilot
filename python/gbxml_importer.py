"""Autodesk Revit gbXML (.xml) BIM-to-BEM Importer for Campus Energy Copilot.

Parses standard gbXML files exported directly from Autodesk Revit
(File -> Export -> gbXML) using Python's standard library only (zero external
dependencies). Supports both Metric (SI) and Imperial (IP) Revit templates,
extracts geometry, storeys/floors, area-weighted Wall/Roof/Floor R-values from
Constructions/Layers/Materials, 4-facade windows (N/S/E/W) with U-factor and
SHGC, internal lighting/equipment/occupant gains from Spaces, and site location
with automatic nearest Saudi weather profile suggestion.
"""

import base64
import binascii
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from reference_inputs import require

GBXML_MAX_BYTES = 15 * 1024 * 1024
GBXML_REQUEST_LIMIT = (4 * ((GBXML_MAX_BYTES + 2) // 3)) + 32768

_LENGTH_TO_M = {
    'meters': 1.0, 'meter': 1.0, 'm': 1.0,
    'millimeters': 0.001, 'millimeter': 0.001, 'mm': 0.001,
    'centimeters': 0.01, 'centimeter': 0.01, 'cm': 0.01,
    'feet': 0.3048, 'foot': 0.3048, 'ft': 0.3048,
    'inches': 0.0254, 'inch': 0.0254, 'in': 0.0254,
}
_AREA_TO_M2 = {
    'squaremeters': 1.0, 'sqm': 1.0, 'm2': 1.0,
    'squarefeet': 0.09290304, 'sqft': 0.09290304, 'ft2': 0.09290304,
    'squaremillimeters': 1e-6, 'mm2': 1e-6,
    'squarecentimeters': 1e-4, 'cm2': 1e-4,
    'squareinches': 0.00064516, 'in2': 0.00064516,
}
_VOL_TO_M3 = {
    'cubicmeters': 1.0, 'm3': 1.0,
    'cubicfeet': 0.028316846592, 'ft3': 0.028316846592,
}

# Approximate coordinates of bundled Saudi weather profiles for auto-suggestion.
_SAUDI_CITIES = (
    ('sau_riyadh', 'الرياض (Riyadh)', 24.71, 46.73),
    ('sau_dhahran', 'الظهران (Dhahran)', 26.27, 50.15),
    ('sau_madinah', 'المدينة المنورة (Madinah)', 24.55, 39.70),
    ('sau_abha', 'أبها (Abha)', 18.24, 42.66),
)


def sanitize_gbxml_filename(name):
    raw = Path(str(name or 'revit_model.xml')).name
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '_', raw).strip('._')
    if not cleaned:
        cleaned = 'revit_model.xml'
    if not cleaned.lower().endswith(('.xml', '.gbxml')):
        cleaned += '.xml'
    return cleaned[:96]


def decode_gbxml_base64(encoded):
    require(isinstance(encoded, str) and bool(encoded), 'Provide a gbXML (.xml) file payload.')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('Invalid gbXML base64 payload.') from exc
    require(0 < len(data) <= GBXML_MAX_BYTES,
            f'gbXML file must be between 1 byte and {GBXML_MAX_BYTES // (1024 * 1024)} MB.')
    return data


def _local(tag):
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag


def _find_child(elem, name):
    for ch in elem:
        if _local(ch.tag) == name:
            return ch
    return None


def _iter_children(elem, name):
    for ch in elem:
        if _local(ch.tag) == name:
            yield ch


def _text_float(elem, child_name=None):
    node = _find_child(elem, child_name) if child_name else elem
    if node is None or node.text is None:
        return None
    try:
        v = float(node.text.strip())
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _u_to_si(val, unit_str):
    low = (unit_str or '').strip().lower()
    if 'btu' in low:
        return val * 5.67826334
    return val


def _r_to_si(val, unit_str):
    low = (unit_str or '').strip().lower()
    if 'btu' in low or 'ft' in low:
        return val * 0.17611018
    return val


def _k_to_si(val, unit_str):
    low = (unit_str or '').strip().lower()
    if 'btu' in low:
        return val * 1.73073467
    return val


def _power_density_to_w_m2(val, unit_str):
    low = (unit_str or '').strip().lower()
    if 'foot' in low or 'ft' in low:
        return val * 10.7639104
    return val


def _length_scale(unit_str, default=1.0):
    return _LENGTH_TO_M.get((unit_str or '').strip().lower(), default)


def _poly_area_and_bounds(elem, len_scale):
    """Extract surface area (m2) and XY bounds from RectangularGeometry or PlanarGeometry."""
    rect = _find_child(elem, 'RectangularGeometry')
    area_m2 = None
    w_m = h_m = None
    az = tilt = None
    if rect is not None:
        w = _text_float(rect, 'Width')
        h = _text_float(rect, 'Height')
        az = _text_float(rect, 'Azimuth')
        tilt = _text_float(rect, 'Tilt')
        if w is not None and h is not None and w > 0 and h > 0:
            w_m = w * len_scale
            h_m = h * len_scale
            area_m2 = w_m * h_m

    pts = []
    planar = _find_child(elem, 'PlanarGeometry')
    if planar is not None:
        loop = _find_child(planar, 'PolyLoop')
        if loop is not None:
            for pt in _iter_children(loop, 'CartesianPoint'):
                coords = [_text_float(c) for c in _iter_children(pt, 'Coordinate')]
                if len(coords) >= 3 and all(v is not None for v in coords[:3]):
                    pts.append((coords[0] * len_scale, coords[1] * len_scale, coords[2] * len_scale))
            if len(pts) >= 3:
                # 3D Newell polygon normal & area formula (derives true azimuth when RectangularGeometry is omitted).
                nx = ny = nz = 0.0
                n = len(pts)
                for i in range(n):
                    x1, y1, z1 = pts[i]
                    x2, y2, z2 = pts[(i + 1) % n]
                    nx += (y1 - y2) * (z1 + z2)
                    ny += (z1 - z2) * (x1 + x2)
                    nz += (x1 - x2) * (y1 + y2)
                mag = math.sqrt(nx * nx + ny * ny + nz * nz)
                if area_m2 is None:
                    area_m2 = 0.5 * mag
                if az is None and mag > 1e-6 and abs(nz / mag) < 0.5:
                    # +Y = North (0 deg), +X = East (90 deg), -Y = South (180 deg), -X = West (270 deg)
                    az = math.degrees(math.atan2(nx, ny)) % 360.0
    return area_m2, w_m, h_m, az, tilt, pts


def _azimuth_to_cardinal(az):
    if az is None:
        return 'south'
    a = az % 360.0
    if a < 45.0 or a >= 315.0:
        return 'north'
    if a < 135.0:
        return 'east'
    if a < 225.0:
        return 'south'
    return 'west'


def _suggest_schedule(building_type):
    low = (building_type or '').strip().lower()
    if any(k in low for k in ('school', 'univ', 'class', 'educ', 'campus', 'library')):
        return 'saudi_classroom'
    if any(k in low for k in ('office', 'admin', 'bank', 'clinic', 'hospital')):
        return 'saudi_office'
    if any(k in low for k in ('resid', 'family', 'home', 'villa', 'apart', 'dorm', 'hotel')):
        return 'saudi_residential'
    return 'saudi_classroom'


def _suggest_weather(lat, lon):
    if lat is None or lon is None:
        return None
    best = None
    for wid, label, clat, clon in _SAUDI_CITIES:
        # Equirectangular distance approximation in km.
        dlat = math.radians(lat - clat)
        dlon = math.radians(lon - clon) * math.cos(math.radians((lat + clat) / 2.0))
        km = 6371.0 * math.sqrt(dlat * dlat + dlon * dlon)
        if best is None or km < best[2]:
            best = (wid, label, round(km, 1))
    if best and best[2] <= 550.0:
        return {'weather_id': best[0], 'label': best[1], 'distance_km': best[2]}
    return None


def _clamp(val, lo, hi):
    return round(min(hi, max(lo, float(val))), 4)


def parse_gbxml_bytes(raw_bytes, filename='revit_model.xml'):
    """Parse an Autodesk Revit gbXML file into EnergyPlus workspace building parameters."""
    require(isinstance(raw_bytes, (bytes, bytearray)) and 0 < len(raw_bytes) <= GBXML_MAX_BYTES,
            'gbXML payload is empty or exceeds size limit.')
    # Reject DTD / external entities before XML parsing for security.
    head_check = raw_bytes[:8192].lower()
    require(b'<!doctype' not in head_check and b'<!entity' not in head_check,
            'XML files containing DOCTYPE or ENTITY declarations are rejected for security.')
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise ValueError(f'Invalid XML syntax in gbXML file: {exc}') from exc

    require(_local(root.tag).lower() == 'gbxml',
            'Uploaded XML is not a valid gbXML file (root element must be <gbXML>).')

    len_scale = _LENGTH_TO_M.get((root.attrib.get('lengthUnit') or 'Meters').strip().lower(), 1.0)
    area_scale = _AREA_TO_M2.get((root.attrib.get('areaUnit') or 'SquareMeters').strip().lower(), len_scale * len_scale)
    vol_scale = _VOL_TO_M3.get((root.attrib.get('volumeUnit') or 'CubicMeters').strip().lower(), len_scale ** 3)

    # 1. Materials, Layers, Constructions, WindowTypes
    materials_r = {}
    for mat in _iter_children(root, 'Material'):
        mid = mat.attrib.get('id')
        if not mid:
            continue
        r_node = _find_child(mat, 'R-value')
        r_val = _text_float(r_node) if r_node is not None else None
        if r_val is not None and r_val > 0:
            materials_r[mid] = _r_to_si(r_val, r_node.attrib.get('unit'))
            continue
        t_node = _find_child(mat, 'Thickness')
        k_node = _find_child(mat, 'Conductivity')
        t_val = _text_float(t_node) if t_node is not None else None
        k_val = _text_float(k_node) if k_node is not None else None
        if t_val and k_val and t_val > 0 and k_val > 0:
            t_m = t_val * _length_scale(t_node.attrib.get('unit'), len_scale)
            k_si = _k_to_si(k_val, k_node.attrib.get('unit'))
            materials_r[mid] = t_m / k_si

    layers_r = {}
    for lay in _iter_children(root, 'Layer'):
        lid = lay.attrib.get('id')
        if not lid:
            continue
        total_r = 0.0
        found_any = False
        for mref in _iter_children(lay, 'MaterialId'):
            ref_id = mref.attrib.get('materialIdRef')
            if ref_id in materials_r:
                total_r += materials_r[ref_id]
                found_any = True
        if found_any and total_r > 0:
            layers_r[lid] = total_r

    constructions_r = {}
    for con in _iter_children(root, 'Construction'):
        cid = con.attrib.get('id')
        if not cid:
            continue
        r_node = _find_child(con, 'R-value')
        u_node = _find_child(con, 'U-value')
        if r_node is not None and (_text_float(r_node) or 0) > 0:
            constructions_r[cid] = _r_to_si(_text_float(r_node), r_node.attrib.get('unit'))
        elif u_node is not None and (_text_float(u_node) or 0) > 0:
            u_si = _u_to_si(_text_float(u_node), u_node.attrib.get('unit'))
            constructions_r[cid] = max(0.15, (1.0 / u_si) - 0.17)
        else:
            sum_r = 0.0
            for lref in _iter_children(con, 'LayerId'):
                rid = lref.attrib.get('layerIdRef')
                if rid in layers_r:
                    sum_r += layers_r[rid]
            if sum_r > 0:
                constructions_r[cid] = sum_r

    window_types = {}
    for wt in _iter_children(root, 'WindowType'):
        wid = wt.attrib.get('id')
        if not wid:
            continue
        u_node = _find_child(wt, 'U-value')
        u_si = _u_to_si(_text_float(u_node), u_node.attrib.get('unit')) if (u_node is not None and _text_float(u_node)) else None
        shgc = None
        for s_node in _iter_children(wt, 'SolarHeatGainCoeff'):
            sv = _text_float(s_node)
            if sv is not None and 0.05 <= sv <= 0.99:
                if shgc is None or s_node.attrib.get('solarIncidentAngle') in ('0', '0.0', None):
                    shgc = sv
        window_types[wid] = {'u': u_si, 'shgc': shgc}

    # 2. Campus, Location, Building, Storeys, Spaces
    campus = _find_child(root, 'Campus')
    require(campus is not None, 'gbXML file is missing <Campus> element.')

    loc_node = _find_child(campus, 'Location')
    loc_name = (_find_child(loc_node, 'Name').text.strip()
                if (loc_node is not None and _find_child(loc_node, 'Name') is not None and _find_child(loc_node, 'Name').text)
                else 'Revit Site')
    lat = _text_float(loc_node, 'Latitude') if loc_node is not None else None
    lon = _text_float(loc_node, 'Longitude') if loc_node is not None else None
    elev = _text_float(loc_node, 'Elevation') if loc_node is not None else None
    cad_az_raw = (_text_float(loc_node, 'CADModelAzimuth') if loc_node is not None else None)
    if cad_az_raw is None:
        cad_az_raw = _text_float(campus, 'CADModelAzimuth')
    cad_az_deg = round(float(cad_az_raw) % 360.0, 3) if cad_az_raw is not None else 0.0

    bldg = _find_child(campus, 'Building')
    bldg_name = ''
    bldg_type = ''
    storey_count = 0
    space_count = 0
    total_space_area = 0.0
    total_space_vol = 0.0
    total_lighting_w = 0.0
    total_equip_w = 0.0
    total_people = 0.0

    if bldg is not None:
        bldg_type = bldg.attrib.get('buildingType', '')
        n_el = _find_child(bldg, 'Name')
        if n_el is not None and n_el.text:
            bldg_name = n_el.text.strip()
        storey_count = sum(1 for _ in _iter_children(bldg, 'BuildingStorey'))
        for sp in _iter_children(bldg, 'Space'):
            space_count += 1
            a_raw = _text_float(sp, 'Area')
            v_raw = _text_float(sp, 'Volume')
            a_m2 = a_raw * area_scale if (a_raw and a_raw > 0) else 0.0
            v_m3 = v_raw * vol_scale if (v_raw and v_raw > 0) else 0.0
            total_space_area += a_m2
            total_space_vol += v_m3

            lpd_node = _find_child(sp, 'LightPowerPerArea')
            if lpd_node is not None and _text_float(lpd_node) is not None and a_m2 > 0:
                total_lighting_w += _power_density_to_w_m2(_text_float(lpd_node), lpd_node.attrib.get('unit')) * a_m2
            epd_node = _find_child(sp, 'EquipPowerPerArea')
            if epd_node is not None and _text_float(epd_node) is not None and a_m2 > 0:
                total_equip_w += _power_density_to_w_m2(_text_float(epd_node), epd_node.attrib.get('unit')) * a_m2
            ppl = _text_float(sp, 'PeopleNumber')
            if ppl is not None and ppl > 0:
                total_people += ppl

    # 3. Surfaces & Openings
    wall_area_sum = wall_r_weighted = 0.0
    roof_area_sum = roof_r_weighted = 0.0
    floor_area_sum = floor_r_weighted = 0.0
    surface_counts = {'walls': 0, 'roofs': 0, 'floors': 0, 'other': 0}
    win_by_dir = {'south': 0.0, 'east': 0.0, 'west': 0.0, 'north': 0.0}
    win_count = 0
    win_u_weighted = win_u_area = 0.0
    win_shgc_weighted = win_shgc_area = 0.0
    win_heights = []
    all_xs, all_ys, all_zs = [], [], []

    for surf in _iter_children(campus, 'Surface'):
        stype = (surf.attrib.get('surfaceType') or '').strip()
        cid = surf.attrib.get('constructionIdRef')
        area_m2, _w_m, _h_m, az, _tilt, pts = _poly_area_and_bounds(surf, len_scale)
        for x, y, z in pts:
            all_xs.append(x)
            all_ys.append(y)
            all_zs.append(z)
        area_m2 = area_m2 or 0.0
        con_r = constructions_r.get(cid)

        if stype in ('ExteriorWall', 'UndergroundWall'):
            surface_counts['walls'] += 1
            if area_m2 > 0:
                wall_area_sum += area_m2
                if con_r:
                    wall_r_weighted += con_r * area_m2
        elif stype == 'Roof':
            surface_counts['roofs'] += 1
            if area_m2 > 0:
                roof_area_sum += area_m2
                if con_r:
                    roof_r_weighted += con_r * area_m2
        elif stype in ('SlabOnGrade', 'RaisedFloor', 'ExteriorFloor', 'UndergroundSlab'):
            surface_counts['floors'] += 1
            if area_m2 > 0:
                floor_area_sum += area_m2
                if con_r:
                    floor_r_weighted += con_r * area_m2
        else:
            surface_counts['other'] += 1

        # Extract windows inside exterior walls
        for op in _iter_children(surf, 'Opening'):
            otype = (op.attrib.get('openingType') or '').lower()
            if 'window' not in otype and 'skylight' not in otype and 'glass' not in otype:
                continue
            if 'skylight' in otype:
                continue
            o_area, _ow, oh, o_az, _ot, _opts = _poly_area_and_bounds(op, len_scale)
            if not o_area or o_area <= 0:
                continue
            win_count += 1
            direction = _azimuth_to_cardinal(o_az if o_az is not None else az)
            win_by_dir[direction] += o_area
            if oh and 0.3 <= oh <= 5.0:
                win_heights.append(oh)
            wt_id = op.attrib.get('windowTypeIdRef')
            wt = window_types.get(wt_id)
            if wt:
                if wt['u']:
                    win_u_weighted += wt['u'] * o_area
                    win_u_area += o_area
                if wt['shgc']:
                    win_shgc_weighted += wt['shgc'] * o_area
                    win_shgc_area += o_area

    # 4. Compute equivalent thermal building dimensions for EnergyPlus workspace
    floors = max(1, min(10, storey_count or 1))
    ref_total_area = total_space_area or floor_area_sum or roof_area_sum
    if ref_total_area <= 0 and all_xs and all_ys:
        ref_total_area = max(4.0, (max(all_xs) - min(all_xs)) * (max(all_ys) - min(all_ys))) * floors
    require(ref_total_area > 0, 'Could not determine building floor area from gbXML spaces or surfaces.')

    footprint_area = ref_total_area / floors
    if all_xs and all_ys and (max(all_xs) - min(all_xs)) >= 1.5 and (max(all_ys) - min(all_ys)) >= 1.5:
        dx = max(all_xs) - min(all_xs)
        dy = max(all_ys) - min(all_ys)
        aspect = dx / dy
        # Match exact footprint area while preserving Revit X:Y aspect ratio.
        length_raw = math.sqrt(footprint_area * aspect)
        width_raw = footprint_area / length_raw
    else:
        length_raw = math.sqrt(footprint_area * 1.5)
        width_raw = footprint_area / length_raw

    length_m = _clamp(length_raw, 2.0, 100.0)
    width_m = _clamp(width_raw, 2.0, 100.0)

    if total_space_vol > 0 and total_space_area > 0:
        height_raw = total_space_vol / total_space_area
    elif all_zs and (max(all_zs) - min(all_zs)) >= 2.0:
        height_raw = (max(all_zs) - min(all_zs)) / floors
    else:
        height_raw = 3.0
    height_m = _clamp(height_raw, 2.0, 6.0)

    wall_r = _clamp(wall_r_weighted / wall_area_sum, 0.2, 10.0) if wall_r_weighted > 0 else 2.5
    roof_r = _clamp(roof_r_weighted / roof_area_sum, 0.2, 10.0) if roof_r_weighted > 0 else 4.0
    floor_r = _clamp(floor_r_weighted / floor_area_sum, 0.2, 10.0) if floor_r_weighted > 0 else 2.2

    win_u = _clamp(win_u_weighted / win_u_area, 0.5, 6.0) if win_u_area > 0 else 2.2
    win_shgc = _clamp(win_shgc_weighted / win_shgc_area, 0.1, 0.9) if win_shgc_area > 0 else 0.35
    win_h = _clamp(sum(win_heights) / len(win_heights), 0.6, max(0.6, height_m - 0.8)) if win_heights else _clamp(min(1.8, height_m - 0.8), 0.6, 4.0)
    win_sill = _clamp(min(0.8, max(0.15, (height_m - win_h) / 2.0)), 0.1, 2.0)

    # Scale per-floor window widths safely to fit the equivalent box facades.
    def facade_width(total_dir_area, wall_len, min_if_nonzero=0.35):
        per_floor_area = total_dir_area / floors
        if per_floor_area <= 0.05:
            return 0.0
        return _clamp(per_floor_area / win_h, min_if_nonzero, min(80.0, max(min_if_nonzero, wall_len - 0.25)))

    south_w = facade_width(win_by_dir['south'], length_m, min_if_nonzero=0.5)
    if south_w < 0.5:
        # EnergyPlus lab requires South window >= 0.5 m; use proportional share if Revit had windows only elsewhere.
        south_w = _clamp(min(length_m - 0.3, max(0.5, length_m * 0.2)), 0.5, 80.0)
    east_w = facade_width(win_by_dir['east'], width_m)
    west_w = facade_width(win_by_dir['west'], width_m)
    north_w = facade_width(win_by_dir['north'], length_m)

    total_win_area_all = sum(win_by_dir.values())
    gross_wall_area = wall_area_sum if wall_area_sum > 0 else (2.0 * (length_m + width_m) * height_m * floors)
    wwr = _clamp(total_win_area_all / gross_wall_area, 0.05, 0.60) if total_win_area_all > 0 else 0.15

    # Per-floor internal gains (ASHRAE ~70 W sensible heat per seated occupant).
    lighting_per_floor = _clamp(total_lighting_w / floors, 0.0, 50000.0)
    equip_people_per_floor = _clamp((total_equip_w + total_people * 70.0) / floors, 0.0, 50000.0)
    if equip_people_per_floor == 0.0 and lighting_per_floor == 0.0:
        equip_people_per_floor = 400.0

    sched = _suggest_schedule(bldg_type)
    weather_hint = _suggest_weather(lat, lon)

    notes_ar = []
    notes_en = []
    if cad_az_deg != 0.0:
        notes_ar.append(f'تم استخراج زاوية الشمال من ملف gbXML (CADModelAzimuth = {cad_az_deg:g}°) وتطبيقها تلقائياً على توجيه المبنى (North Axis).')
        notes_en.append(f'Extracted building orientation from gbXML (CADModelAzimuth = {cad_az_deg:g}°) and applied it as default North Axis.')
    if space_count > 1:
        notes_ar.append(f'تم تحويل نموذج Revit ({space_count} فراغاً، {storey_count or 1} طابق) إلى نموذج حراري مكافئ بنفس المساحة والغلاف ونوافذ الجهات الأربع.')
        notes_en.append(f'Reduced multi-space Revit model ({space_count} spaces, {storey_count or 1} storey(s)) to an area-equivalent thermal model preserving envelope R-values and 4-facade glazing.')
    if wall_r_weighted == 0:
        notes_ar.append('لم تُذكر مقاومة عزل الجدران في ملف gbXML؛ تم استخدام قيمة افتراضية 2.5 م²·كلفن/واط (قابلة للتعديل).')
        notes_en.append('Wall thermal resistance not found in gbXML constructions; defaulted to R = 2.5 m²·K/W (editable).')

    return {
        'status': 'imported',
        'filename': sanitize_gbxml_filename(filename),
        'raw_bim': {
            'building_name': bldg_name or 'Revit Building',
            'building_type': bldg_type or 'General',
            'location_name': loc_name,
            'latitude': lat,
            'longitude': lon,
            'elevation_m': elev,
            'cad_model_azimuth_deg': cad_az_deg,
            'source_length_unit': root.attrib.get('lengthUnit', 'Meters'),
            'source_area_unit': root.attrib.get('areaUnit', 'SquareMeters'),
            'storeys_detected': storey_count or 1,
            'spaces_detected': space_count,
            'total_floor_area_m2': round(ref_total_area, 2),
            'footprint_area_m2': round(footprint_area, 2),
            'surface_counts': surface_counts,
            'window_count': win_count,
            'window_area_by_dir_m2': {k: round(v, 2) for k, v in win_by_dir.items()},
            'total_window_area_m2': round(total_win_area_all, 2),
            'wwr_pct': round(wwr * 100.0, 1),
            'suggested_schedule': sched,
            'suggested_weather': weather_hint,
        },
        'building_fields': {
            'length_m': round(length_m, 2),
            'width_m': round(width_m, 2),
            'height_m': round(height_m, 2),
            'wall_R_m2K_W': round(wall_r, 3),
            'roof_R_m2K_W': round(roof_r, 3),
            'floor_R_m2K_W': round(floor_r, 3),
            'window_wwr': round(wwr, 3),
            'window_U_W_m2K': round(win_u, 3),
            'window_SHGC': round(win_shgc, 3),
            'internal_gain_W': round(equip_people_per_floor, 1),
            'heating_setpoint_C': 20.0,
        },
        'annual_hvac_spec': {
            'envelope_type': 'custom',
            'schedule_profile': sched,
            'floors': floors,
            'length_m': round(length_m, 2),
            'width_m': round(width_m, 2),
            'height_m': round(height_m, 2),
            'wall_R_m2K_W': round(wall_r, 3),
            'roof_R_m2K_W': round(roof_r, 3),
            'floor_R_m2K_W': round(floor_r, 3),
            'window_width_m': round(south_w, 2),
            'east_window_width_m': round(east_w, 2),
            'west_window_width_m': round(west_w, 2),
            'north_window_width_m': round(north_w, 2),
            'window_height_m': round(win_h, 2),
            'window_sill_m': round(win_sill, 2),
            'window_U_W_m2K': round(win_u, 3),
            'window_SHGC': round(win_shgc, 3),
            'lighting_W': round(lighting_per_floor, 1),
            'internal_gain_W': round(equip_people_per_floor, 1),
            'heating_setpoint_C': 20.0,
            'cooling_setpoint_C': 24.0,
            'north_axis_deg': cad_az_deg,
        },
        'notes_ar': notes_ar,
        'notes_en': notes_en,
    }

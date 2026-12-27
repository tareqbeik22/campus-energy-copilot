"""FEAT-02: Silent Error Detector (S01-S11) for EnergyPlus models that ran without crashing.

Detects plausible physical/modeling mistakes that EnergyPlus executes silently.
Every check emits one of:
  - 'confirmed_error'   (خطأ مؤكد)
  - 'needs_review'      (يحتاج مراجعتك)
  - 'check_unavailable' (تعذّر الفحص)
  - 'no_issue_found'    (لم تُرصد مشكلة في هذا الفحص)

Never claims "the model is correct". When no alerts trigger, explicitly states:
  AR: «لم تجد هذه الفحوصات مشكلة، وهذا لا يثبت صحة النموذج.»
  EN: "These checks found no issues; this does not prove the model is correct."
"""

from datetime import date
import json
import math
from pathlib import Path
import re
import sqlite3

THRESHOLDS_PATH = Path(__file__).resolve().parents[1] / 'data/silent_check_thresholds.json'

CLEAN_BANNER_AR = 'لم تجد هذه الفحوصات مشكلة، وهذا لا يثبت صحة النموذج.'
CLEAN_BANNER_EN = 'These checks found no issues; this does not prove the model is correct.'


def load_thresholds(path=None):
    p = Path(path) if path else THRESHOLDS_PATH
    data = json.loads(p.read_text(encoding='utf-8'))
    return data['thresholds']


def _thr(thresholds, key):
    return thresholds[key]['value']


def _parse_idf_objects(idf_text):
    """Parse an IDF string into a list of (object_type_lower, [fields])."""
    if not isinstance(idf_text, str) or not idf_text.strip():
        return []
    cleaned_lines = []
    for raw in idf_text.splitlines():
        code = raw.split('!', 1)[0].strip()
        if code:
            cleaned_lines.append(code)
    joined = ' '.join(cleaned_lines)
    objects = []
    for stmt in joined.split(';'):
        stmt = stmt.strip()
        if not stmt:
            continue
        parts = [f.strip() for f in stmt.split(',')]
        if parts and parts[0]:
            objects.append((parts[0].lower(), parts[1:]))
    return objects


def _to_float(val):
    if val is None or val == '':
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def _newell_normal_and_area(pts):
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
    if mag <= 1e-12:
        return (0.0, 0.0, 0.0), 0.0
    return (nx / mag, ny / mag, nz / mag), 0.5 * mag


def _parse_vertices(fields, start_idx):
    nums = []
    for f in fields[start_idx:]:
        v = _to_float(f)
        if v is not None:
            nums.append(v)
    pts = []
    for i in range(0, len(nums) - 2, 3):
        pts.append((nums[i], nums[i + 1], nums[i + 2]))
    return pts


def _make_check(check_id, status, title_ar, title_en, msg_ar, msg_en, details=None):
    return {
        'id': check_id,
        'status': status,
        'title_ar': title_ar,
        'title_en': title_en,
        'message_ar': msg_ar,
        'message_en': msg_en,
        'details': details or {},
    }


def _check_s01(objs, weather_meta, thresholds, building_coords=None, from_platform_idf=False):
    """S01: Building/Site:Location coordinates far from EPW header coordinates (max: needs_review).

    K-04: When building_coords (e.g. from gbXML <Location>) is supplied, compare it against EPW.
    When running on a platform-generated IDF without independent building coordinates, Site:Location
    is copied from the EPW itself -> return check_unavailable rather than falsely claiming 0.0 km!
    """
    if not isinstance(weather_meta, dict):
        return _make_check(
            'S01', 'check_unavailable',
            'تطابق موقع المبنى مع ملف الطقس',
            'Building / Site:Location vs EPW coordinates',
            'تعذّر الفحص لعدم توفر بيانات ملف الطقس EPW.',
            'Check unavailable: missing EPW weather metadata.',
        )
    epw_lat = _to_float(weather_meta.get('latitude'))
    epw_lon = _to_float(weather_meta.get('longitude'))
    epw_elev = _to_float(weather_meta.get('elevation_m'))
    if epw_lat is None or epw_lon is None:
        return _make_check(
            'S01', 'check_unavailable',
            'تطابق موقع المبنى مع ملف الطقس',
            'Building / Site:Location vs EPW coordinates',
            'تعذّر الفحص لعدم اكتمال إحداثيات ملف الطقس EPW.',
            'Check unavailable: incomplete EPW latitude/longitude coordinates.',
        )

    if isinstance(building_coords, dict) and _to_float(building_coords.get('latitude')) is not None and _to_float(building_coords.get('longitude')) is not None:
        idf_lat = _to_float(building_coords.get('latitude'))
        idf_lon = _to_float(building_coords.get('longitude'))
        idf_elev = _to_float(building_coords.get('elevation_m'))
        coord_src = building_coords.get('source', 'gbxml')
    elif from_platform_idf:
        return _make_check(
            'S01', 'check_unavailable',
            'تطابق موقع المبنى مع ملف الطقس',
            'Building / Site:Location vs EPW coordinates',
            'تعذّر الفحص لعدم وجود إحداثيات مستقلة للمبنى (الموقع في IDF منسوخ تلقائياً من ملف الطقس المختار).',
            'Check unavailable: no independent building coordinates were supplied (IDF Site:Location was copied from the selected EPW).',
        )
    else:
        locs = [f for t, f in objs if t == 'site:location']
        if not locs:
            return _make_check(
                'S01', 'check_unavailable',
                'تطابق موقع المبنى مع ملف الطقس',
                'Building / Site:Location vs EPW coordinates',
                'تعذّر الفحص لعدم توفر عنصر Site:Location في ملف IDF.',
                'Check unavailable: missing Site:Location object in IDF.',
            )
        f = locs[0]
        idf_lat = _to_float(f[1] if len(f) > 1 else None)
        idf_lon = _to_float(f[2] if len(f) > 2 else None)
        idf_elev = _to_float(f[4] if len(f) > 4 else None)
        coord_src = 'idf_site_location'
        if idf_lat is None or idf_lon is None:
            return _make_check(
                'S01', 'check_unavailable',
                'تطابق موقع المبنى مع ملف الطقس',
                'Building / Site:Location vs EPW coordinates',
                'تعذّر الفحص لعدم اكتمال إحداثيات خط العرض والطول.',
                'Check unavailable: incomplete latitude/longitude coordinates.',
            )

    dist_km = _haversine_km(idf_lat, idf_lon, epw_lat, epw_lon)
    elev_diff = abs(idf_elev - epw_elev) if (idf_elev is not None and epw_elev is not None) else 0.0
    max_dist = _thr(thresholds, 'S01_max_distance_km')
    max_elev = _thr(thresholds, 'S01_max_elevation_diff_m')
    details = {
        'distance_km': round(dist_km, 1),
        'elevation_diff_m': round(elev_diff, 1),
        'coord_source': coord_src,
        'idf_lat': idf_lat, 'idf_lon': idf_lon,
        'epw_lat': epw_lat, 'epw_lon': epw_lon,
    }
    if dist_km > max_dist or elev_diff > max_elev:
        return _make_check(
            'S01', 'needs_review',
            'تطابق موقع المبنى مع ملف الطقس',
            'Building / Site:Location vs EPW coordinates',
            f'إحداثيات المبنى ({coord_src}) تبعد {dist_km:.1f} كم (وفرق الارتفاع {elev_diff:.0f} م) عن ملف الطقس EPW — تحقق من اختيار ملف الطقس الصحيح.',
            f'Building coordinates ({coord_src}) are {dist_km:.1f} km away (elevation diff {elev_diff:.0f} m) from the EPW file — verify the selected weather file.',
            details,
        )
    return _make_check(
        'S01', 'no_issue_found',
        'تطابق موقع المبنى مع ملف الطقس',
        'Building / Site:Location vs EPW coordinates',
        f'المسافة بين إحداثيات المبنى وملف EPW هي {dist_km:.1f} كم (ضمن الحد {max_dist:.0f} كم).',
        f'Distance between building coordinates and EPW is {dist_km:.1f} km (within {max_dist:.0f} km).',
        details,
    )


def _check_s02(objs, weather_meta, thresholds):
    """S02: Window area by cardinal direction + orientation question (max: needs_review)."""
    bldg = [f for t, f in objs if t == 'building']
    north_axis = _to_float(bldg[0][1] if (bldg and len(bldg[0]) > 1) else 0.0) or 0.0
    ggr = [f for t, f in objs if t == 'globalgeometryrules']
    coord_sys = (ggr[0][2].strip().lower() if (ggr and len(ggr[0]) > 2) else 'relative')
    effective_north = 0.0 if coord_sys == 'world' else (north_axis % 360.0)

    # Map parent surface name -> outward normal
    surf_normals = {}
    for t, f in objs:
        if t == 'buildingsurface:detailed' and len(f) >= 13:
            sname = f[0].lower()
            pts = _parse_vertices(f, 11)
            norm, _area = _newell_normal_and_area(pts)
            surf_normals[sname] = norm

    if not surf_normals:
        return _make_check(
            'S02', 'check_unavailable',
            'توزيع مساحة النوافذ حسب الاتجاه',
            'Window area by orientation',
            'تعذّر الفحص لعدم وجود أسطح BuildingSurface:Detailed في الملف.',
            'Check unavailable: no BuildingSurface:Detailed surfaces found in the IDF.',
        )

    by_dir = {'north': 0.0, 'east': 0.0, 'south': 0.0, 'west': 0.0}
    total_win_a = 0.0
    for t, f in objs:
        if t == 'fenestrationsurface:detailed' and len(f) >= 12:
            if (f[1] or '').strip().lower() != 'window':
                continue
            pts = _parse_vertices(f, 9)
            norm, area = _newell_normal_and_area(pts)
            if area <= 1e-6:
                continue
            if abs(norm[2]) > 0.7:
                continue  # skylight
            parent_norm = surf_normals.get((f[3] or '').strip().lower())
            nx, ny = (parent_norm[0], parent_norm[1]) if parent_norm and (abs(parent_norm[0]) + abs(parent_norm[1]) > 1e-6) else (norm[0], norm[1])
            az = (math.degrees(math.atan2(nx, ny)) + effective_north + 360.0) % 360.0
            if az < 45.0 or az >= 315.0:
                dkey = 'north'
            elif az < 135.0:
                dkey = 'east'
            elif az < 225.0:
                dkey = 'south'
            else:
                dkey = 'west'
            by_dir[dkey] += area
            total_win_a += area
        elif t == 'window' and len(f) >= 8:
            w_val = _to_float(f[6])
            h_val = _to_float(f[7])
            parent_norm = surf_normals.get((f[2] or '').strip().lower())
            if w_val and h_val and parent_norm:
                area = w_val * h_val
                az = (math.degrees(math.atan2(parent_norm[0], parent_norm[1])) + effective_north + 360.0) % 360.0
                dkey = 'north' if (az < 45.0 or az >= 315.0) else ('east' if az < 135.0 else ('south' if az < 225.0 else 'west'))
                by_dir[dkey] += area
                total_win_a += area

    rounded = {k: round(v, 2) for k, v in by_dir.items()}
    details = {
        'window_area_by_dir_m2': rounded,
        'total_window_area_m2': round(total_win_a, 2),
        'north_axis_deg': round(north_axis, 2),
        'coordinate_system': coord_sys,
    }
    if total_win_a <= 1e-6:
        return _make_check(
            'S02', 'no_issue_found',
            'توزيع مساحة النوافذ حسب الاتجاه',
            'Window area by orientation',
            'لا توجد نوافذ رأسية في ملف IDF.',
            'No vertical windows present in the IDF.',
            details,
        )

    # Suspicious case 1: Non-zero North Axis ignored because Coordinate System = World
    if abs(north_axis % 360.0) > 1e-3 and coord_sys == 'world':
        return _make_check(
            'S02', 'needs_review',
            'توزيع مساحة النوافذ حسب الاتجاه',
            'Window area by orientation',
            f'زاوية الشمال ({north_axis:g}°) مُهمَلة لأن نظام الإحداثيات World! توزيع النوافذ الفعلي: شمال {rounded["north"]}، شرق {rounded["east"]}، جنوب {rounded["south"]}، غرب {rounded["west"]} م². هل هذا اتجاه مبناك؟',
            f'Building North Axis ({north_axis:g}°) is ignored under Coordinate System = World! Effective glazing: N={rounded["north"]}, E={rounded["east"]}, S={rounded["south"]}, W={rounded["west"]} m². Does this match your building orientation?',
            details,
        )

    # Suspicious case 2: >60% of glazing faces polar side (North in Northern Hemisphere, South in Southern)
    lat = _to_float((weather_meta or {}).get('latitude'))
    if lat is None:
        locs = [f for t, f in objs if t == 'site:location']
        lat = _to_float(locs[0][1] if (locs and len(locs[0]) > 1) else None)
    polar_key = 'south' if (lat is not None and lat < 0.0) else 'north'
    polar_share = by_dir[polar_key] / total_win_a
    thresh = _thr(thresholds, 'S02_polar_glazing_share_warn')
    if polar_share > thresh:
        return _make_check(
            'S02', 'needs_review',
            'توزيع مساحة النوافذ حسب الاتجاه',
            'Window area by orientation',
            f'توزيع النوافذ: شمال {rounded["north"]}، شرق {rounded["east"]}، جنوب {rounded["south"]}، غرب {rounded["west"]} م² ({polar_share*100:.0f}% نحو {polar_key}). هل هذا اتجاه مبناك أم انعكس الشمال والجنوب؟',
            f'Glazing by facade: N={rounded["north"]}, E={rounded["east"]}, S={rounded["south"]}, W={rounded["west"]} m² ({polar_share*100:.0f}% facing {polar_key}). Does this match your building orientation?',
            details,
        )
    return _make_check(
        'S02', 'no_issue_found',
        'توزيع مساحة النوافذ حسب الاتجاه',
        'Window area by orientation',
        f'توزيع النوافذ: شمال {rounded["north"]}، شرق {rounded["east"]}، جنوب {rounded["south"]}، غرب {rounded["west"]} م². هل هذا اتجاه مبناك؟',
        f'Glazing by facade: N={rounded["north"]}, E={rounded["east"]}, S={rounded["south"]}, W={rounded["west"]} m². Does this match your building orientation?',
        details,
    )


def _check_s03(objs, thresholds):
    """S03: High latent fraction in ElectricEquipment (max: needs_review)."""
    max_lat = _thr(thresholds, 'S03_max_electric_latent_fraction')
    eq_objs = [f for t, f in objs if t == 'electricequipment']
    if not eq_objs:
        return _make_check(
            'S03', 'check_unavailable',
            'نسبة الحمل الكامن في الأجهزة الكهربائية',
            'High latent fraction in ElectricEquipment',
            'تعذّر الفحص لعدم وجود عناصر ElectricEquipment في الملف.',
            'Check unavailable: no ElectricEquipment objects found in the IDF.',
        )
    flagged = []
    for f in eq_objs:
        if len(f) >= 8:
            # ElectricEquipment field index 7 (0-based after class name) is Fraction Latent
            frac_lat = _to_float(f[7])
            if frac_lat is not None and frac_lat > max_lat:
                flagged.append({'name': f[0], 'fraction_latent': round(frac_lat, 3)})
    if flagged:
        names = ', '.join(f"{x['name']} ({x['fraction_latent']})" for x in flagged[:5])
        return _make_check(
            'S03', 'needs_review',
            'نسبة الحمل الكامن في الأجهزة الكهربائية',
            'High latent fraction in ElectricEquipment',
            f'وُجدت نسبة حمل كامن (Fraction Latent) مرتفعة (> {max_lat}) في الأجهزة الكهربائية: {names}. هل أُدخل الحمل المحسوس كحمل كامن بالخطأ؟',
            f'High Fraction Latent (> {max_lat}) found in ElectricEquipment: {names}. Verify sensible load was not entered as latent.',
            {'flagged': flagged},
        )
    return _make_check(
        'S03', 'no_issue_found',
        'نسبة الحمل الكامن في الأجهزة الكهربائية',
        'High latent fraction in ElectricEquipment',
        'لم تُرصد نسبة حمل كامن مرتفعة في عناصر ElectricEquipment.',
        'No abnormally high latent fraction detected in ElectricEquipment.',
    )


def _check_s04(objs, thresholds):
    """S04: Unclosed thermal zone envelope — any boundary edge not shared by 2 surfaces (max: confirmed_error)."""
    tol = _thr(thresholds, 'S04_vertex_snap_tolerance_m')
    inv_tol = 1.0 / max(1e-6, tol)

    def _qpt(p):
        return (round(p[0] * inv_tol), round(p[1] * inv_tol), round(p[2] * inv_tol))

    # J-02: Normalize zone names case-insensitively and ignore internal partitions whose both sides
    # belong to the same zone (Outside Boundary Condition = Surface -> partner in same zone).
    surf_zone_map = {}
    raw_surfs = []
    for t, f in objs:
        if t == 'buildingsurface:detailed' and len(f) >= 13:
            sname_low = (f[0] or '').strip().lower()
            zraw = (f[3] or '').strip()
            zlow = zraw.lower()
            bc_low = (f[5] or '').strip().lower()
            bc_obj_low = (f[6] or '').strip().lower()
            pts = _parse_vertices(f, 11)
            if zlow and len(pts) >= 3:
                surf_zone_map[sname_low] = zlow
                raw_surfs.append((zlow, zraw, bc_low, bc_obj_low, pts))

    zone_surfs = {}
    zone_display = {}
    for zlow, zraw, bc_low, bc_obj_low, pts in raw_surfs:
        if bc_low == 'surface' and bc_obj_low and surf_zone_map.get(bc_obj_low) == zlow:
            continue  # Same-zone internal partition does not form part of the exterior boundary shell
        zone_surfs.setdefault(zlow, []).append(pts)
        zone_display.setdefault(zlow, zraw)

    if not zone_surfs:
        return _make_check(
            'S04', 'check_unavailable',
            'إغلاق غلاف المناطق الحرارية (Watertight)',
            'Watertight zone envelope edge closure',
            'تعذّر الفحص لعدم وجود أسطح BuildingSurface:Detailed في الملف.',
            'Check unavailable: no BuildingSurface:Detailed surfaces found.',
        )

    def _point_on_segment(pt, a, b):
        if pt == a or pt == b:
            return None
        ax, ay, az = a
        bx, by, bz = b
        px, py, pz = pt
        dx, dy, dz = bx - ax, by - ay, bz - az
        seg_len2 = dx * dx + dy * dy + dz * dz
        if seg_len2 <= 0:
            return None
        t_param = ((px - ax) * dx + (py - ay) * dy + (pz - az) * dz) / seg_len2
        if t_param <= 1e-4 or t_param >= 1.0 - 1e-4:
            return None
        cx = ax + t_param * dx - px
        cy = ay + t_param * dy - py
        cz = az + t_param * dz - pz
        # Within 1.5 grid units of the segment -> T-junction vertex
        if (cx * cx + cy * cy + cz * cz) <= 2.25:
            return t_param
        return None

    open_zones = []
    for zlow, surf_list in zone_surfs.items():
        zname = zone_display.get(zlow, zlow)
        q_surfs = [[_qpt(p) for p in s] for s in surf_list]
        all_pts = {p for s in q_surfs for p in s}
        edge_counts = {}
        for qs in q_surfs:
            n = len(qs)
            for i in range(n):
                a, b = qs[i], qs[(i + 1) % n]
                if a == b:
                    continue
                # Split edge at any colinear T-junction vertex from sibling surfaces in the same zone
                mids = []
                for cand in all_pts:
                    tp = _point_on_segment(cand, a, b)
                    if tp is not None:
                        mids.append((tp, cand))
                mids.sort(key=lambda x: x[0])
                chain = [a] + [m[1] for m in mids] + [b]
                for k in range(len(chain) - 1):
                    u, v = chain[k], chain[k + 1]
                    if u == v:
                        continue
                    ekey = (u, v) if u < v else (v, u)
                    edge_counts[ekey] = edge_counts.get(ekey, 0) + 1
        unshared = sum(1 for c in edge_counts.values() if c != 2)
        if unshared > 0:
            open_zones.append({'zone': zname, 'unshared_edges': unshared, 'total_edges': len(edge_counts)})

    if open_zones:
        desc = ', '.join(f"{z['zone']} ({z['unshared_edges']})" for z in open_zones[:5])
        return _make_check(
            'S04', 'confirmed_error',
            'إغلاق غلاف المناطق الحرارية (Watertight)',
            'Watertight zone envelope edge closure',
            f'غلاف المنطقة غير مغلق (توجد حواف لا يشترك فيها سطحان): {desc}. راجع وجود سقف أو أرضية أو جدار مفقود.',
            f'Unclosed zone envelope (boundary edges not shared by exactly 2 surfaces): {desc}. Check for a missing roof, floor, or wall.',
            {'open_zones': open_zones},
        )
    return _make_check(
        'S04', 'no_issue_found',
        'إغلاق غلاف المناطق الحرارية (Watertight)',
        'Watertight zone envelope edge closure',
        f'جميع حواف الأسطح في {len(zone_surfs)} منطقة مشتركة بين سطحين.',
        f'All surface boundary edges across {len(zone_surfs)} zone(s) are shared by 2 surfaces.',
        {'zones_checked': len(zone_surfs)},
    )


def _check_s05(objs, results, thresholds):
    """S05: High setpoint unmet hours with manually fixed HVAC capacity (max: needs_review)."""
    if not isinstance(results, dict):
        return _make_check(
            'S05', 'check_unavailable',
            'ساعات عدم تحقق نقطة الضبط مع قدرة HVAC مثبتة',
            'High unmet setpoint hours with fixed HVAC capacity',
            'تعذّر الفحص لعدم توفر ساعات عدم تحقق نقطة الضبط في النتائج.',
            'Check unavailable: unmet setpoint hours not provided in results.',
        )
    unmet_h = _to_float(results.get('unmet_heating_hours'))
    unmet_c = _to_float(results.get('unmet_cooling_hours'))
    if unmet_h is None and unmet_c is None:
        return _make_check(
            'S05', 'check_unavailable',
            'ساعات عدم تحقق نقطة الضبط مع قدرة HVAC مثبتة',
            'High unmet setpoint hours with fixed HVAC capacity',
            'تعذّر الفحص لعدم توفر ساعات عدم تحقق نقطة الضبط في النتائج.',
            'Check unavailable: unmet setpoint hours not provided in results.',
        )
    # J-04: Compare combined heating + cooling unmet hours against the 300 h/yr limit (ASHRAE 90.1 G3.1.2.3).
    total_unmet = (unmet_h or 0.0) + (unmet_c or 0.0)
    limit = _thr(thresholds, 'S05_max_unmet_hours')

    fixed_caps = []
    for t, f in objs:
        if t.startswith('coil:cooling:dx:') and len(f) >= 3:
            cap = _to_float(f[2])
            if cap is not None and cap > 0:
                fixed_caps.append({'object': t, 'name': f[0], 'capacity_W': cap})
        elif t == 'coil:heating:electric' and len(f) >= 4:
            # IDD: 0=Name, 1=Avail, 2=Efficiency, 3=Nominal Capacity
            cap = _to_float(f[3])
            if cap is not None and cap > 0:
                fixed_caps.append({'object': t, 'name': f[0], 'capacity_W': cap})
        elif t == 'coil:heating:fuel' and len(f) >= 5:
            # J-04: IDD: 0=Name, 1=Avail, 2=FuelType, 3=Burner Efficiency, 4=Nominal Capacity
            cap = _to_float(f[4])
            if cap is not None and cap > 0:
                fixed_caps.append({'object': t, 'name': f[0], 'capacity_W': cap})
        elif t == 'zonehvac:idealloadsairsystem':
            for lim_i, cap_i in ((9, 11), (12, 14)):
                if len(f) > cap_i and (f[lim_i] or '').strip().lower() in ('limitcapacity', 'limitflowrateandcapacity'):
                    cap = _to_float(f[cap_i])
                    if cap is not None and cap > 0:
                        fixed_caps.append({'object': t, 'name': f[0], 'capacity_W': cap})

    details = {
        'unmet_heating_hours': round(unmet_h or 0.0, 1),
        'unmet_cooling_hours': round(unmet_c or 0.0, 1),
        'total_unmet_hours': round(total_unmet, 1),
        'limit_hours': limit,
        'fixed_capacities': fixed_caps,
    }
    if total_unmet > limit and fixed_caps:
        return _make_check(
            'S05', 'needs_review',
            'ساعات عدم تحقق نقطة الضبط مع قدرة HVAC مثبتة',
            'High unmet setpoint hours with fixed HVAC capacity',
            f'مجموع ساعات عدم تحقق نقطة الضبط مرتفع ({total_unmet:.0f} ساعة > {limit:.0f}) مع وجود قدرة تكييف/تدفئة مثبتة يدوياً ({fixed_caps[0]["name"]} = {fixed_caps[0]["capacity_W"]:g} W). تحقق من وحدات القدرة (W وليس kW).',
            f'Combined unmet setpoint hours ({total_unmet:.0f} h > {limit:.0f} h) paired with manually fixed HVAC capacity ({fixed_caps[0]["name"]} = {fixed_caps[0]["capacity_W"]:g} W). Verify units (W vs kW) or use Autosize.',
            details,
        )
    return _make_check(
        'S05', 'no_issue_found',
        'ساعات عدم تحقق نقطة الضبط مع قدرة HVAC مثبتة',
        'High unmet setpoint hours with fixed HVAC capacity',
        f'مجموع ساعات عدم التحقق ({total_unmet:.0f} ساعة) لا يقترن بقدرة HVAC مثبتة غير كافية.',
        f'Combined unmet hours ({total_unmet:.0f} h) without under-sized fixed HVAC capacity.',
        details,
    )


def _check_s06(objs, thresholds):
    """S06: Blank absorptance/emittance fields in Material / Material:NoMass (max: needs_review)."""
    d_th = _thr(thresholds, 'S06_default_thermal_absorptance')
    d_sol = _thr(thresholds, 'S06_default_solar_absorptance')
    d_vis = _thr(thresholds, 'S06_default_visible_absorptance')
    mat_objs = [(t, f) for t, f in objs if t in ('material', 'material:nomass')]
    if not mat_objs:
        return _make_check(
            'S06', 'check_unavailable',
            'حقول الامتصاصية والانبعاثية الفارغة في المواد',
            'Blank material absorptance/emittance fields',
            'تعذّر الفحص لعدم وجود عناصر Material أو Material:NoMass في الملف.',
            'Check unavailable: no Material or Material:NoMass objects found in the IDF.',
        )
    blank_items = []
    for t, f in mat_objs:
        if t == 'material':
            idxs = ((6, 'Thermal Absorptance', d_th), (7, 'Solar Absorptance', d_sol), (8, 'Visible Absorptance', d_vis))
        else:
            idxs = ((3, 'Thermal Absorptance', d_th), (4, 'Solar Absorptance', d_sol), (5, 'Visible Absorptance', d_vis))
        missing = []
        for idx, label, default_val in idxs:
            raw = f[idx] if len(f) > idx else ''
            if raw == '':
                missing.append(f'{label} (default={default_val})')
        if missing:
            blank_items.append({'material': f[0] if f else '(unnamed)', 'blank_fields': missing})

    if blank_items:
        sample = '; '.join(f"{x['material']}: {', '.join(x['blank_fields'])}" for x in blank_items[:4])
        return _make_check(
            'S06', 'needs_review',
            'حقول الامتصاصية والانبعاثية الفارغة في المواد',
            'Blank material absorptance/emittance fields',
            f'تُرِكت حقول امتصاصية/انبعاثية فارغة فاستخدم EnergyPlus قيمه الافتراضية (0.90 حراري / 0.70 شمسي ومرئي): {sample}.',
            f'Blank absorptance/emittance fields detected (EnergyPlus applied defaults 0.90 thermal / 0.70 solar & visible): {sample}.',
            {'blank_materials': blank_items},
        )
    return _make_check(
        'S06', 'no_issue_found',
        'حقول الامتصاصية والانبعاثية الفارغة في المواد',
        'Blank material absorptance/emittance fields',
        'جميع حقول الامتصاصية والانبعاثية مُدخلة صراحةً في المواد.',
        'All material absorptance/emittance fields are explicitly specified.',
    )


def _check_s07(objs, thresholds):
    """S07: Glazing U-factor or SHGC outside reasonable bounds (max: needs_review)."""
    u_min = _thr(thresholds, 'S07_window_u_min_W_m2K')
    u_max = _thr(thresholds, 'S07_window_u_max_W_m2K')
    s_min = _thr(thresholds, 'S07_window_shgc_min')
    s_max = _thr(thresholds, 'S07_window_shgc_max')
    sgs_objs = [f for t, f in objs if t == 'windowmaterial:simpleglazingsystem' and len(f) >= 3]
    if not sgs_objs:
        return _make_check(
            'S07', 'check_unavailable',
            'معقولية قيم U و SHGC للزجاج',
            'Reasonable glazing U-Factor and SHGC',
            'تعذّر الفحص لعدم وجود عناصر WindowMaterial:SimpleGlazingSystem في الملف.',
            'Check unavailable: no WindowMaterial:SimpleGlazingSystem objects found in the IDF.',
        )
    flagged = []
    for f in sgs_objs:
        u_val = _to_float(f[1])
        shgc = _to_float(f[2])
        issues = []
        if u_val is not None and (u_val < u_min or u_val > u_max):
            issues.append(f'U={u_val:g} W/m²·K (expected {u_min}–{u_max})')
        if shgc is not None and (shgc < s_min or shgc > s_max):
            issues.append(f'SHGC={shgc:g} (expected {s_min}–{s_max})')
        if issues:
            flagged.append({'name': f[0], 'issues': issues})
    if flagged:
        txt = '; '.join(f"{x['name']}: {', '.join(x['issues'])}" for x in flagged[:5])
        return _make_check(
            'S07', 'needs_review',
            'معقولية قيم U و SHGC للزجاج',
            'Reasonable glazing U-Factor and SHGC',
            f'قيم خصائص الزجاج خارج المدى العملي المعتاد: {txt}.',
            f'Glazing properties outside typical physical bounds: {txt}.',
            {'flagged': flagged},
        )
    return _make_check(
        'S07', 'no_issue_found',
        'معقولية قيم U و SHGC للزجاج',
        'Reasonable glazing U-Factor and SHGC',
        'قيم U و SHGC للزجاج ضمن المدى العملي المعتاد.',
        'Glazing U-Factor and SHGC values are within typical physical bounds.',
    )


def _check_s08(err_text):
    """S08: Warmup convergence warning in eplusout.err (max: needs_review)."""
    if not isinstance(err_text, str) or not err_text.strip():
        return _make_check(
            'S08', 'check_unavailable',
            'تحذير عدم تقارب فترة الإحماء (Warmup)',
            'Warmup convergence warning',
            'تعذّر الفحص لعدم توفر سجل eplusout.err.',
            'Check unavailable: eplusout.err log was not supplied.',
        )
    if re.search(r'Warmup Convergence|did not converge.*warmup|maximum number of warmup days', err_text, re.IGNORECASE):
        return _make_check(
            'S08', 'needs_review',
            'تحذير عدم تقارب فترة الإحماء (Warmup)',
            'Warmup convergence warning',
            'سُجّل تحذير عدم تقارب فترة الإحماء (Warmup Convergence) في eplusout.err — قد تشير إلى تذبذب تحكم HVAC أو أحمال غير مستقرة.',
            'Warmup convergence warning detected in eplusout.err — check thermostat deadband, HVAC control, or extreme loads.',
        )
    return _make_check(
        'S08', 'no_issue_found',
        'تحذير عدم تقارب فترة الإحماء (Warmup)',
        'Warmup convergence warning',
        'لم يُسجّل تحذير عدم تقارب الإحماء في eplusout.err.',
        'No warmup convergence warning recorded in eplusout.err.',
    )


def _check_s09(objs, results, thresholds):
    """S09: Exterior sun-exposed window exists, yet transmitted solar is zero all year (max: confirmed_error)."""
    surf_count = sum(1 for t, _ in objs if t == 'buildingsurface:detailed')
    if surf_count == 0:
        return _make_check(
            'S09', 'check_unavailable',
            'الإشعاع الشمسي النافذ عبر النوافذ الخارجية',
            'Transmitted solar through exterior windows',
            'تعذّر الفحص لعدم وجود أسطح BuildingSurface:Detailed في الملف.',
            'Check unavailable: no BuildingSurface:Detailed surfaces found in the IDF.',
        )
    sun_surfaces = set()
    for t, f in objs:
        if t == 'buildingsurface:detailed' and len(f) >= 8:
            bc = (f[5] or '').strip().lower()
            sun = (f[7] or '').strip().lower()
            if bc == 'outdoors' and sun == 'sunexposed':
                sun_surfaces.add(f[0].lower())
    has_ext_win = False
    for t, f in objs:
        if t == 'fenestrationsurface:detailed' and len(f) >= 4:
            if (f[1] or '').strip().lower() == 'window' and (f[3] or '').strip().lower() in sun_surfaces:
                has_ext_win = True
                break
        elif t == 'window' and len(f) >= 3:
            if (f[2] or '').strip().lower() in sun_surfaces:
                has_ext_win = True
                break
    if not has_ext_win:
        return _make_check(
            'S09', 'no_issue_found',
            'الإشعاع الشمسي النافذ عبر النوافذ الخارجية',
            'Transmitted solar through exterior windows',
            'لا توجد نوافذ خارجية معرّضة للشمس في النموذج.',
            'No sun-exposed exterior windows exist in the model.',
        )
    sol_gj = _to_float((results or {}).get('window_solar_GJ'))
    if sol_gj is None:
        return _make_check(
            'S09', 'check_unavailable',
            'الإشعاع الشمسي النافذ عبر النوافذ الخارجية',
            'Transmitted solar through exterior windows',
            'تعذّر الفحص لعدم توفر ناتج الإشعاع الشمسي النافذ (window_solar_GJ).',
            'Check unavailable: transmitted window solar result (window_solar_GJ) not supplied.',
        )
    eps = _thr(thresholds, 'S09_zero_solar_epsilon_GJ')
    if sol_gj <= eps:
        return _make_check(
            'S09', 'confirmed_error',
            'الإشعاع الشمسي النافذ عبر النوافذ الخارجية',
            'Transmitted solar through exterior windows',
            f'توجد نوافذ خارجية معرّضة للشمس لكن الإشعاع الشمسي النافذ طوال السنة يساوي صفراً ({sol_gj:.4f} GJ) — تحقق من معكوس اتجاه السطح أو التظليل أو ملف الطقس.',
            f'Exterior sun-exposed windows exist, yet annual transmitted solar radiation is zero ({sol_gj:.4f} GJ) — check surface normals, shading, or weather file.',
            {'window_solar_GJ': sol_gj},
        )
    return _make_check(
        'S09', 'no_issue_found',
        'الإشعاع الشمسي النافذ عبر النوافذ الخارجية',
        'Transmitted solar through exterior windows',
        f'الإشعاع الشمسي النافذ عبر النوافذ الخارجية موجب ({sol_gj:.2f} GJ).',
        f'Transmitted solar through exterior windows is positive ({sol_gj:.2f} GJ).',
        {'window_solar_GJ': round(sol_gj, 3)},
    )


def _check_s10(results, weather_meta, thresholds):
    """S10: End-use sum mismatch vs total OR zero cooling in a hot climate (max: needs_review)."""
    if not isinstance(results, dict):
        return _make_check(
            'S10', 'check_unavailable',
            'اتساق الاستخدامات النهائية والتبريد في المناخ الحار',
            'End-use sum consistency & hot-climate cooling',
            'تعذّر الفحص لعدم توفر ملخص نتائج الطاقة.',
            'Check unavailable: energy results summary not supplied.',
        )
    issues_ar = []
    issues_en = []
    details = {}
    checked_any = False

    # Part A: End-use sum vs reported total
    eu_map = results.get('end_uses_GJ')
    rep_tot = _to_float(results.get('total_energy_GJ'))
    if isinstance(eu_map, dict) and eu_map and rep_tot is not None and rep_tot > 0:
        checked_any = True
        eu_sum = sum(float(v) for v in eu_map.values() if _to_float(v) is not None)
        diff_pct = abs(eu_sum - rep_tot) / rep_tot * 100.0
        tol_pct = _thr(thresholds, 'S10_end_use_sum_tolerance_pct')
        details['end_use_sum_GJ'] = round(eu_sum, 3)
        details['reported_total_GJ'] = round(rep_tot, 3)
        details['end_use_diff_pct'] = round(diff_pct, 2)
        if diff_pct > tol_pct:
            issues_ar.append(f'مجموع الاستخدامات النهائية ({eu_sum:.2f} GJ) يختلف عن الإجمالي ({rep_tot:.2f} GJ) بنسبة {diff_pct:.1f}%')
            issues_en.append(f'End-use sum ({eu_sum:.2f} GJ) differs from reported total ({rep_tot:.2f} GJ) by {diff_pct:.1f}%')

    # Part B: Zero cooling in hot climate
    cool_gj = _to_float(results.get('cooling_GJ'))
    mean_c = _to_float((weather_meta or {}).get('annual_mean_C'))
    if cool_gj is not None and mean_c is not None:
        checked_any = True
        hot_c = _thr(thresholds, 'S10_hot_climate_mean_temp_C')
        zero_eps = _thr(thresholds, 'S10_zero_cooling_epsilon_GJ')
        details['cooling_GJ'] = round(cool_gj, 3)
        details['annual_mean_C'] = round(mean_c, 2)
        if mean_c >= hot_c and cool_gj <= zero_eps:
            issues_ar.append(f'حمل التبريد السنوي شبه معدوم ({cool_gj:.3f} GJ) رغم أن متوسط حرارة المناخ {mean_c:.1f} °م (مناخ حار) — تحقق من الثرموستات أو جدول التكييف')
            issues_en.append(f'Annual cooling is near zero ({cool_gj:.3f} GJ) despite hot climate (mean {mean_c:.1f} °C) — check thermostat or HVAC availability schedule')

    if not checked_any:
        return _make_check(
            'S10', 'check_unavailable',
            'اتساق الاستخدامات النهائية والتبريد في المناخ الحار',
            'End-use sum consistency & hot-climate cooling',
            'تعذّر الفحص لعدم توفر تفصيل الاستخدامات النهائية أو التبريد وبيانات المناخ.',
            'Check unavailable: neither end-use breakdown nor cooling+climate data provided.',
        )
    if issues_ar:
        return _make_check(
            'S10', 'needs_review',
            'اتساق الاستخدامات النهائية والتبريد في المناخ الحار',
            'End-use sum consistency & hot-climate cooling',
            '؛ '.join(issues_ar) + '.',
            '; '.join(issues_en) + '.',
            details,
        )
    return _make_check(
        'S10', 'no_issue_found',
        'اتساق الاستخدامات النهائية والتبريد في المناخ الحار',
        'End-use sum consistency & hot-climate cooling',
        'مجموع الاستخدامات النهائية واستجابة التبريد متسقان مع المناخ.',
        'End-use totals and cooling response are consistent with the climate.',
        details,
    )


def _check_s11(objs, claimed_annual, thresholds):
    """S11: Result labeled annual, but RunPeriod covers fewer than 365 days (max: confirmed_error)."""
    if not objs:
        return _make_check(
            'S11', 'check_unavailable',
            'تطابق طول فترة المحاكاة مع الوصف السنوي',
            'RunPeriod length vs annual label',
            'تعذّر الفحص لعدم وجود عناصر صالحة في ملف IDF.',
            'Check unavailable: empty or unparseable IDF.',
        )
    if not claimed_annual:
        return _make_check(
            'S11', 'no_issue_found',
            'تطابق طول فترة المحاكاة مع الوصف السنوي',
            'RunPeriod length vs annual label',
            'النتيجة غير موصوفة بأنها سنوية.',
            'Result is not labeled as annual.',
        )
    rps = [f for t, f in objs if t == 'runperiod']
    if not rps:
        return _make_check(
            'S11', 'confirmed_error',
            'تطابق طول فترة المحاكاة مع الوصف السنوي',
            'RunPeriod length vs annual label',
            'النتيجة موصوفة بأنها سنوية لكن لا يوجد عنصر RunPeriod في ملف IDF.',
            'Result is labeled as annual, but no RunPeriod object exists in the IDF.',
            {'run_period_days': 0},
        )
    total_days = 0
    for f in rps:
        bm = int(_to_float(f[1] if len(f) > 1 else None) or 0)
        bd = int(_to_float(f[2] if len(f) > 2 else None) or 0)
        em = int(_to_float(f[4] if len(f) > 4 else None) or 0)
        ed = int(_to_float(f[5] if len(f) > 5 else None) or 0)
        try:
            d0 = date(2001, bm, bd)
            d1 = date(2001, em, ed)
            span = (d1 - d0).days + 1
            if span <= 0:
                span += 365
            total_days += span
        except ValueError:
            continue
    min_days = int(_thr(thresholds, 'S11_min_annual_days'))
    if total_days < min_days:
        return _make_check(
            'S11', 'confirmed_error',
            'تطابق طول فترة المحاكاة مع الوصف السنوي',
            'RunPeriod length vs annual label',
            f'النتيجة موصوفة بأنها سنوية لكن فترة RunPeriod تغطي {total_days} يوماً فقط (أقل من {min_days} يوماً).',
            f'Result is labeled as annual, but RunPeriod spans only {total_days} day(s) (< {min_days} days).',
            {'run_period_days': total_days, 'min_annual_days': min_days},
        )
    return _make_check(
        'S11', 'no_issue_found',
        'تطابق طول فترة المحاكاة مع الوصف السنوي',
        'RunPeriod length vs annual label',
        f'فترة RunPeriod تغطي {total_days} يوماً (سنة كاملة).',
        f'RunPeriod covers {total_days} days (full year).',
        {'run_period_days': total_days},
    )


def run_silent_checks(idf_text, *, err_text=None, weather_meta=None, results=None,
                      claimed_annual=True, thresholds_path=None, building_coords=None,
                      from_platform_idf=False, checked_case=None):
    """Run all 11 silent-error checks (S01-S11) on an EnergyPlus model & optional outputs."""
    thresholds = load_thresholds(thresholds_path)
    objs = _parse_idf_objects(idf_text)

    checks = [
        _check_s01(objs, weather_meta, thresholds, building_coords=building_coords, from_platform_idf=from_platform_idf),
        _check_s02(objs, weather_meta, thresholds),
        _check_s03(objs, thresholds),
        _check_s04(objs, thresholds),
        _check_s05(objs, results, thresholds),
        _check_s06(objs, thresholds),
        _check_s07(objs, thresholds),
        _check_s08(err_text),
        _check_s09(objs, results, thresholds),
        _check_s10(results, weather_meta, thresholds),
        _check_s11(objs, claimed_annual, thresholds),
    ]

    confirmed = [c for c in checks if c['status'] == 'confirmed_error']
    review = [c for c in checks if c['status'] == 'needs_review']
    unavailable = [c for c in checks if c['status'] == 'check_unavailable']

    unavail_n = len(unavailable)
    case_ar = f' (الحالة المفحوصة: {checked_case})' if checked_case else ''
    case_en = f' (Checked case: {checked_case})' if checked_case else ''
    unavail_ar = f' وتعذّر تنفيذ {unavail_n} فحوصات لعدم توفر بياناتها.' if unavail_n > 0 else ''
    unavail_en = f' ({unavail_n} check(s) unavailable due to missing inputs.)' if unavail_n > 0 else ''

    if confirmed:
        overall = 'confirmed_error'
        summary_ar = f'رُصد {len(confirmed)} خطأ مؤكد و{len(review)} بند يحتاج مراجعتك{case_ar}.{unavail_ar}'
        summary_en = f'Detected {len(confirmed)} confirmed error(s) and {len(review)} item(s) needing review{case_en}.{unavail_en}'
    elif review:
        overall = 'needs_review'
        summary_ar = f'رُصد {len(review)} بند يحتاج مراجعتك (بدون أخطاء مؤكدة){case_ar}.{unavail_ar}'
        summary_en = f'Detected {len(review)} item(s) needing review (no confirmed errors){case_en}.{unavail_en}'
    elif unavail_n == len(checks):
        overall = 'check_unavailable'
        summary_ar = f'تعذّر تنفيذ جميع الفحوصات ({unavail_n}/{len(checks)}) لعدم توفر بيانات كافية.'
        summary_en = f'All {unavail_n}/{len(checks)} checks were unavailable due to missing inputs.'
    else:
        overall = 'no_issue_found'
        summary_ar = CLEAN_BANNER_AR + case_ar + unavail_ar
        summary_en = CLEAN_BANNER_EN + case_en + unavail_en

    return {
        'overall_status': overall,
        'checked_case': checked_case,
        'confirmed_error_count': len(confirmed),
        'needs_review_count': len(review),
        'check_unavailable_count': unavail_n,
        'summary_ar': summary_ar,
        'summary_en': summary_en,
        'checks': checks,
        'thresholds_file': 'data/silent_check_thresholds.json',
    }


def _read_unmet_hours_from_sql(sql_path, has_people):
    """Extract annual heating & cooling unmet hours from EnergyPlus eplusout.sql (J-04)."""
    if not sql_path or not Path(sql_path).is_file():
        return None, None
    try:
        conn = sqlite3.connect(str(sql_path))
        cur = conn.cursor()
        # J-04: Use 'During Heating'/'During Cooling' when no People exist; 'During Occupied' when People exist.
        rows = cur.execute(
            "SELECT RowName, Value FROM TabularDataWithStrings "
            "WHERE TableName='Comfort and Setpoint Not Met Summary' AND ColumnName='Facility'"
        ).fetchall()
        conn.close()
        kv = {str(r[0]).strip().lower(): _to_float(r[1]) for r in rows if r and r[0]}
        if has_people:
            uh = kv.get('time setpoint not met during occupied heating')
            uc = kv.get('time setpoint not met during occupied cooling')
            if uh is None:
                uh = kv.get('time setpoint not met during heating')
            if uc is None:
                uc = kv.get('time setpoint not met during cooling')
        else:
            uh = kv.get('time setpoint not met during heating')
            uc = kv.get('time setpoint not met during cooling')
        return uh, uc
    except Exception:
        return None, None


def extract_results_for_silent_checks(kind, idf_text, report, sql_path=None):
    """Map platform workflow summary + optional eplusout.sql into silent_checks results dict (J-01, J-04)."""
    objs = _parse_idf_objects(idf_text)
    has_people = any(t == 'people' for t, _ in objs)
    uh, uc = _read_unmet_hours_from_sql(sql_path, has_people)
    out = {}
    if uh is not None:
        out['unmet_heating_hours'] = uh
    if uc is not None:
        out['unmet_cooling_hours'] = uc

    if not isinstance(report, dict):
        return out

    if kind == 'chapter2':
        ann = report.get('annual') or {}
        bd = (report.get('annual_breakdown') or {}).get('totals_GJ') or {}
        if 'cooling_GJ' in ann:
            out['cooling_GJ'] = ann['cooling_GJ']
        if 'window_solar_GJ' in bd:
            out['window_solar_GJ'] = bd['window_solar_GJ']
    elif kind == 'multizone_gbxml':
        r = report.get('results') or {}
        bd = (r.get('annual_breakdown') or {}).get('totals_GJ') or {}
        if 'annual_cooling_kWh' in r:
            out['cooling_GJ'] = float(r['annual_cooling_kWh']) * 0.0036
        if 'window_solar_GJ' in bd:
            out['window_solar_GJ'] = bd['window_solar_GJ']
        eu = r.get('hvac_end_uses') or {}
        if eu.get('total_hvac_elec_kWh') is not None:
            parts = {
                k: float(eu.get(k) or 0.0) * 0.0036
                for k in ('dx_cooling_elec_kWh', 'supply_fan_elec_kWh', 'vav_reheat_elec_kWh', 'central_heating_elec_kWh')
                if k in eu
            }
            if parts:
                out['end_uses_GJ'] = parts
                out['total_energy_GJ'] = float(eu['total_hvac_elec_kWh']) * 0.0036
        if uh is None and eu.get('max_zone_unmet_heating_hours') is not None:
            out['unmet_heating_hours'] = eu['max_zone_unmet_heating_hours']
        if uc is None and eu.get('max_zone_unmet_cooling_hours') is not None:
            out['unmet_cooling_hours'] = eu['max_zone_unmet_cooling_hours']
    elif kind == 'hvac':
        sys_m = report.get('systems') or {}
        vav = sys_m.get('packaged_vav') or next(iter(sys_m.values()), {})
        eu = vav.get('end_uses') or {}
        rows = eu.get('rows') or {}
        tots = eu.get('totals') or {}
        if rows and tots:
            elec_tot = _to_float(tots.get('Electricity [GJ]'))
            if elec_tot is not None and elec_tot > 0:
                out['end_uses_GJ'] = {
                    rn: float(cols.get('Electricity [GJ]') or 0.0)
                    for rn, cols in rows.items()
                }
                out['total_energy_GJ'] = elec_tot
        comp = vav.get('compliance') or {}
        if uh is None and comp.get('annual_unmet_heating_hours') is not None:
            out['unmet_heating_hours'] = comp['annual_unmet_heating_hours']
        if uc is None and comp.get('annual_unmet_cooling_hours') is not None:
            out['unmet_cooling_hours'] = comp['annual_unmet_cooling_hours']

    return out


def run_silent_checks_for_job(kind, job_review, job_run, report, weather_meta=None):
    """Locate a completed job's matching IDF/err/sql, run S01-S11, save silent_checks.json, and return it (J-01, K-01, K-04)."""
    # K-01: For multi-case jobs like HVAC, align the checked IDF/err/sql with the exact system reported (packaged_vav).
    preferred_case = 'packaged_vav' if kind == 'hvac' else None
    checked_case = None
    idf_path = None
    err_path = None
    sql_path = None

    def _pick_from_case_dir(case_dir):
        nonlocal idf_path, err_path, sql_path
        if idf_path is None:
            idfs = sorted(case_dir.glob('*.idf'))
            if idfs:
                idf_path = idfs[0]
        if err_path is None and (case_dir / 'eplusout.err').is_file():
            err_path = case_dir / 'eplusout.err'
        if sql_path is None and (case_dir / 'eplusout.sql').is_file():
            sql_path = case_dir / 'eplusout.sql'

    if preferred_case:
        for base in (job_review, job_run):
            if base and (Path(base) / 'cases' / preferred_case).is_dir():
                _pick_from_case_dir(Path(base) / 'cases' / preferred_case)
                checked_case = preferred_case

    all_case_names = set()
    for base in (job_review, job_run):
        if base and (Path(base) / 'cases').is_dir():
            for sub in sorted((Path(base) / 'cases').iterdir()):
                if sub.is_dir() and list(sub.glob('*.idf')):
                    all_case_names.add(sub.name)

    if idf_path is None:
        for base in (job_review, job_run):
            if base is None or not Path(base).is_dir():
                continue
            p = Path(base)
            if idf_path is None:
                cands = sorted(p.rglob('*.idf'))
                if cands:
                    idf_path = cands[0]
                    if len(all_case_names) > 1 and idf_path.parent.parent.name == 'cases':
                        checked_case = idf_path.parent.name
            if err_path is None:
                cands = sorted(p.rglob('eplusout.err'))
                if cands:
                    err_path = cands[0]
            if sql_path is None:
                cands = sorted(p.rglob('eplusout.sql'))
                if cands:
                    sql_path = cands[0]

    idf_text = idf_path.read_text(encoding='utf-8', errors='replace') if idf_path else ''
    err_text = err_path.read_text(encoding='utf-8', errors='replace') if err_path else None
    results = extract_results_for_silent_checks(kind, idf_text, report, sql_path=sql_path)
    claimed_annual = kind in ('chapter2', 'hvac', 'whatif', 'multizone_gbxml', 'monthly_cal')

    # K-04: Use original gbXML building coordinates when available; otherwise mark from_platform_idf=True
    # so S01 does not falsely report 0.0 km against an EPW-copied Site:Location.
    building_coords = None
    if isinstance(report, dict) and isinstance(report.get('model'), dict):
        m = report['model']
        if _to_float(m.get('latitude')) is not None and _to_float(m.get('longitude')) is not None:
            building_coords = {
                'latitude': _to_float(m.get('latitude')),
                'longitude': _to_float(m.get('longitude')),
                'source': 'gbxml',
            }

    # Prefer the job's own recorded weather; when matching weather_meta is available, fill missing coords/mean_C (L-01, K-07).
    rep_w = report.get('weather') if isinstance(report, dict) and isinstance(report.get('weather'), dict) else None
    if rep_w and isinstance(weather_meta, dict):
        same_w = (not rep_w.get('id')) or (not weather_meta.get('id')) or (rep_w.get('id') == weather_meta.get('id'))
        if same_w:
            effective_weather = {**weather_meta, **{k: v for k, v in rep_w.items() if v is not None}}
        else:
            effective_weather = rep_w
    else:
        effective_weather = rep_w or weather_meta
    sc = run_silent_checks(
        idf_text,
        err_text=err_text,
        weather_meta=effective_weather,
        results=results,
        claimed_annual=claimed_annual,
        building_coords=building_coords,
        from_platform_idf=True,
        checked_case=checked_case,
    )
    if job_review is not None and Path(job_review).is_dir():
        (Path(job_review) / 'silent_checks.json').write_text(
            json.dumps(sc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
        )
    return sc

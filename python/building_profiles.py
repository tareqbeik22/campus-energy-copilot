"""Saudi/Campus Operating Schedules, Exterior Shading, and SBC 601/602 Compliance.

Provides:
  1. Realistic EnergyPlus 24.1.0 Schedule:Compact profiles aligned with Saudi
     Arabia's Sunday-Thursday workweek (classroom, office, residential) while
     preserving the 24/7 'always_on' reference mode.
  2. EnergyPlus Shading:Overhang IDF generation for exterior window shading.
  3. Saudi Building Code Energy Conservation (SBC 601 Commercial/Educational
     & SBC 602 Residential) envelope thermal compliance checks across Saudi
     Climate Zones 1, 2, and 3.
"""

SCHEDULE_PROFILES = {
    'always_on': {
        'label_ar': 'مستمر 24/7 (مرجعي)',
        'label_en': '24/7 Constant (Reference)',
        'code_default': 'SBC 601',
    },
    'saudi_classroom': {
        'label_ar': 'قاعة دراسية جامعية (الأحد–الخميس 8ص–5م + توفير ليلي)',
        'label_en': 'University Classroom (Sun–Thu 08:00–17:00 + Setback)',
        'code_default': 'SBC 601',
    },
    'saudi_office': {
        'label_ar': 'مبنى إداري / مكتبي (الأحد–الخميس 8ص–6م + توفير ليلي)',
        'label_en': 'Office Building (Sun–Thu 08:00–18:00 + Setback)',
        'code_default': 'SBC 601',
    },
    'saudi_residential': {
        'label_ar': 'مبنى سكني سعودي (ذروة مسائية وليلية)',
        'label_en': 'Saudi Residential (Evening/Night Peak)',
        'code_default': 'SBC 602',
    },
}

VALID_SCHEDULE_PROFILES = tuple(SCHEDULE_PROFILES.keys())

# Reference Beausoleil-Morrison (2020) Tables 1.3-1.5 layer thermal resistances (m2*K/W).
REFERENCE_ENVELOPE_R = {
    'wall_R_m2K_W': 5.12,
    'roof_R_m2K_W': 9.17,
    'floor_R_m2K_W': 2.64,
}

# Standard combined interior + exterior air film resistances (m2*K/W, ASHRAE/ISO 6946).
FILM_R = {
    'wall': 0.17,
    'roof': 0.14,
    'floor': 0.21,
}

# Saudi Building Code Energy Conservation envelope limits by climate zone.
# Units: U-values in W/(m2*K), SHGC dimensionless, WWR as fraction.
SBC_LIMITS = {
    'SBC 601': {
        'title_ar': 'كود البناء السعودي للمباني التجارية والتعليمية (SBC 601)',
        'title_en': 'Saudi Building Code — Non-Residential / Educational (SBC 601)',
        'zones': {
            'Zone 1': {'roof_U': 0.272, 'wall_U': 0.454, 'floor_U': 0.496, 'window_U': 2.668, 'window_SHGC': 0.25, 'max_wwr': 0.40},
            'Zone 2': {'roof_U': 0.272, 'wall_U': 0.591, 'floor_U': 0.606, 'window_U': 2.668, 'window_SHGC': 0.25, 'max_wwr': 0.40},
            'Zone 3': {'roof_U': 0.272, 'wall_U': 0.591, 'floor_U': 0.606, 'window_U': 2.668, 'window_SHGC': 0.35, 'max_wwr': 0.40},
        },
    },
    'SBC 602': {
        'title_ar': 'كود البناء السعودي للمباني السكنية (SBC 602)',
        'title_en': 'Saudi Building Code — Residential (SBC 602)',
        'zones': {
            'Zone 1': {'roof_U': 0.202, 'wall_U': 0.342, 'floor_U': 0.496, 'window_U': 2.668, 'window_SHGC': 0.25, 'max_wwr': 0.25},
            'Zone 2': {'roof_U': 0.238, 'wall_U': 0.397, 'floor_U': 0.606, 'window_U': 2.668, 'window_SHGC': 0.25, 'max_wwr': 0.25},
            'Zone 3': {'roof_U': 0.272, 'wall_U': 0.453, 'floor_U': 0.606, 'window_U': 2.668, 'window_SHGC': 0.35, 'max_wwr': 0.25},
        },
    },
}


def schedule_compact_idf(profile, heat_sp, cool_sp, *, occ_name='OccLights Schedule',
                         heat_name='Heating Setpoint', cool_name='Cooling Setpoint'):
    """Return EnergyPlus 24.1.0 Schedule:Compact IDF text for realistic operating profiles."""
    if profile == 'always_on':
        return ''

    h_occ = float(heat_sp)
    c_occ = float(cool_sp)
    h_unocc = round(max(14.0, h_occ - 3.0), 2)
    c_unocc = round(min(31.0, c_occ + 4.0), 2)
    if c_unocc <= h_unocc:
        c_unocc = h_unocc + 1.0

    if profile == 'saudi_classroom':
        return f"""
Schedule:Compact,
  {occ_name},               !- Name
  Fraction,                 !- Schedule Type Limits Name
  Through: 12/31,
  For: SummerDesignDay,
  Until: 24:00, 1.00,
  For: WinterDesignDay,
  Until: 24:00, 0.00,
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 07:00, 0.05,
  Until: 08:00, 0.25,
  Until: 17:00, 1.00,
  Until: 19:00, 0.25,
  Until: 24:00, 0.05,
  For: AllOtherDays,
  Until: 24:00, 0.05;

Schedule:Compact,
  {heat_name},              !- Name
  Temperature,              !- Schedule Type Limits Name
  Through: 12/31,
  For: WinterDesignDay SummerDesignDay,
  Until: 24:00, {h_occ:.2f},
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 07:00, {h_unocc:.2f},
  Until: 18:00, {h_occ:.2f},
  Until: 24:00, {h_unocc:.2f},
  For: AllOtherDays,
  Until: 24:00, {h_unocc:.2f};

Schedule:Compact,
  {cool_name},              !- Name
  Temperature,              !- Schedule Type Limits Name
  Through: 12/31,
  For: SummerDesignDay WinterDesignDay,
  Until: 24:00, {c_occ:.2f},
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 07:00, {c_unocc:.2f},
  Until: 18:00, {c_occ:.2f},
  Until: 24:00, {c_unocc:.2f},
  For: AllOtherDays,
  Until: 24:00, {c_unocc:.2f};
"""

    if profile == 'saudi_office':
        return f"""
Schedule:Compact,
  {occ_name},               !- Name
  Fraction,                 !- Schedule Type Limits Name
  Through: 12/31,
  For: SummerDesignDay,
  Until: 24:00, 1.00,
  For: WinterDesignDay,
  Until: 24:00, 0.00,
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 07:00, 0.10,
  Until: 08:00, 0.30,
  Until: 18:00, 1.00,
  Until: 20:00, 0.30,
  Until: 24:00, 0.10,
  For: AllOtherDays,
  Until: 24:00, 0.10;

Schedule:Compact,
  {heat_name},              !- Name
  Temperature,              !- Schedule Type Limits Name
  Through: 12/31,
  For: WinterDesignDay SummerDesignDay,
  Until: 24:00, {h_occ:.2f},
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 07:00, {h_unocc:.2f},
  Until: 19:00, {h_occ:.2f},
  Until: 24:00, {h_unocc:.2f},
  For: AllOtherDays,
  Until: 24:00, {h_unocc:.2f};

Schedule:Compact,
  {cool_name},              !- Name
  Temperature,              !- Schedule Type Limits Name
  Through: 12/31,
  For: SummerDesignDay WinterDesignDay,
  Until: 24:00, {c_occ:.2f},
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 07:00, {c_unocc:.2f},
  Until: 19:00, {c_occ:.2f},
  Until: 24:00, {c_unocc:.2f},
  For: AllOtherDays,
  Until: 24:00, {c_unocc:.2f};
"""

    # saudi_residential: occupied evenings/nights + weekends, light midday setback on weekdays.
    h_day = round(max(15.0, h_occ - 2.0), 2)
    c_day = round(min(30.0, c_occ + 2.5), 2)
    if c_day <= h_day:
        c_day = h_day + 1.0
    return f"""
Schedule:Compact,
  {occ_name},               !- Name
  Fraction,                 !- Schedule Type Limits Name
  Through: 12/31,
  For: SummerDesignDay,
  Until: 24:00, 1.00,
  For: WinterDesignDay,
  Until: 24:00, 0.00,
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 07:00, 0.40,
  Until: 15:00, 0.25,
  Until: 24:00, 1.00,
  For: AllOtherDays,
  Until: 10:00, 0.45,
  Until: 24:00, 0.90;

Schedule:Compact,
  {heat_name},              !- Name
  Temperature,              !- Schedule Type Limits Name
  Through: 12/31,
  For: WinterDesignDay SummerDesignDay,
  Until: 24:00, {h_occ:.2f},
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 08:00, {h_occ:.2f},
  Until: 14:00, {h_day:.2f},
  Until: 24:00, {h_occ:.2f},
  For: AllOtherDays,
  Until: 24:00, {h_occ:.2f};

Schedule:Compact,
  {cool_name},              !- Name
  Temperature,              !- Schedule Type Limits Name
  Through: 12/31,
  For: SummerDesignDay WinterDesignDay,
  Until: 24:00, {c_occ:.2f},
  For: Sunday Monday Tuesday Wednesday Thursday,
  Until: 08:00, {c_occ:.2f},
  Until: 14:00, {c_day:.2f},
  Until: 24:00, {c_occ:.2f},
  For: AllOtherDays,
  Until: 24:00, {c_occ:.2f};
"""


def overhang_idf(window_names, depth_m, height_above_m=0.0, left_ext_m=0.15, right_ext_m=0.15):
    """Emit EnergyPlus Shading:Overhang blocks for every active exterior window."""
    depth = float(depth_m or 0.0)
    if depth <= 0.0 or not window_names:
        return ''
    h_above = float(height_above_m or 0.0)
    l_ext = float(left_ext_m if left_ext_m is not None else 0.15)
    r_ext = float(right_ext_m if right_ext_m is not None else 0.15)
    blocks = []
    for wname in window_names:
        blocks.append(f"""
Shading:Overhang,
  {wname} Overhang,         !- Name
  {wname},                  !- Window or Door Name
  {h_above:.4f},            !- Height above Window or Door {{m}}
  90.0,                     !- Tilt Angle from Window/Door {{deg}}
  {l_ext:.4f},              !- Left extension from Window/Door Width {{m}}
  {r_ext:.4f},              !- Right extension from Window/Door Width {{m}}
  {depth:.4f};              !- Depth {{m}}
""")
    return ''.join(blocks)


def infer_sbc_climate_zone(weather_meta):
    """Map active weather metadata to SBC Climate Zone 1, 2, or 3."""
    if not weather_meta:
        return 'Zone 1', 'المنطقة المناخية 1 (حار جداً)', 'Climate Zone 1 (Very Hot)'
    wid = str(weather_meta.get('id', '')).lower()
    city = str(weather_meta.get('city', '')).lower()
    elev = float(weather_meta.get('elevation_m', 0.0) or 0.0)
    mean_c = weather_meta.get('annual_mean_C')

    if 'abha' in wid or 'abha' in city or 'baha' in city or 'khamis' in city or elev >= 1400.0:
        return 'Zone 3', 'المنطقة المناخية 3 (مرتفعات معتدلة — مثل أبها)', 'Climate Zone 3 (Highland Mild — e.g. Abha)'
    if 'riyadh' in wid or 'dhahran' in wid or 'madinah' in wid or 'jeddah' in city or 'dammam' in city or 'makkah' in city:
        return 'Zone 1', 'المنطقة المناخية 1 (شديدة الحرارة — مثل الرياض/الظهران/المدينة)', 'Climate Zone 1 (Very Hot — e.g. Riyadh/Dhahran/Madinah)'
    if mean_c is not None:
        if mean_c >= 25.5:
            return 'Zone 1', 'المنطقة المناخية 1 (شديدة الحرارة)', 'Climate Zone 1 (Very Hot)'
        if mean_c >= 21.0:
            return 'Zone 2', 'المنطقة المناخية 2 (حارة معتدلة)', 'Climate Zone 2 (Hot / Moderate)'
        return 'Zone 3', 'المنطقة المناخية 3 (معتدلة / باردة)', 'Climate Zone 3 (Mild / Cool)'
    return 'Zone 1', 'المنطقة المناخية 1 (شديدة الحرارة)', 'Climate Zone 1 (Very Hot)'


def evaluate_sbc_compliance(spec, weather_meta=None, code_type=None):
    """Evaluate a building spec against Saudi Building Code SBC 601 or SBC 602."""
    profile = spec.get('schedule_profile', 'always_on')
    code = code_type or SCHEDULE_PROFILES.get(profile, {}).get('code_default', 'SBC 601')
    if code not in SBC_LIMITS:
        code = 'SBC 601'

    zone_key, zone_ar, zone_en = infer_sbc_climate_zone(weather_meta)
    limits = SBC_LIMITS[code]['zones'][zone_key]

    if spec.get('envelope_type', 'custom') == 'reference':
        wall_r = REFERENCE_ENVELOPE_R['wall_R_m2K_W']
        roof_r = REFERENCE_ENVELOPE_R['roof_R_m2K_W']
        floor_r = REFERENCE_ENVELOPE_R['floor_R_m2K_W']
    else:
        wall_r = float(spec.get('wall_R_m2K_W', 5.0))
        roof_r = float(spec.get('roof_R_m2K_W', 9.0))
        floor_r = float(spec.get('floor_R_m2K_W', 2.64))

    wall_u = 1.0 / (wall_r + FILM_R['wall'])
    roof_u = 1.0 / (roof_r + FILM_R['roof'])
    floor_u = 1.0 / (floor_r + FILM_R['floor'])
    win_u = float(spec.get('window_U_W_m2K', 0.776))
    win_shgc = float(spec.get('window_SHGC', 0.585))

    l = float(spec.get('length_m', 12.2))
    w = float(spec.get('width_m', 6.1))
    h = float(spec.get('height_m', 2.7))
    gross_wall_area = 2.0 * (l + w) * h
    win_h = float(spec.get('window_height_m', 1.75))
    total_win_w = (
        float(spec.get('window_width_m', 3.0))
        + float(spec.get('east_window_width_m', 0.0))
        + float(spec.get('west_window_width_m', 0.0))
        + float(spec.get('north_window_width_m', 0.0))
    )
    total_win_area = total_win_w * win_h
    wwr = total_win_area / gross_wall_area if gross_wall_area > 0 else 0.0

    # A-03: Do NOT apply exterior overhang SHGC credit until the official SBC 601 projection-factor
    # table is verified directly from the published code text. Overhang shading is still simulated
    # physically in EnergyPlus; SBC SHGC compliance is evaluated conservatively on raw glazing SHGC.
    overhang = float(spec.get('overhang_depth_m', 0.0) or 0.0)
    eff_shgc = win_shgc
    pf_multiplier = 1.0
    overhang_note_ar = (
        f'ملاحظة: لم يُحتسب أثر الكاسرة ({overhang:.2f} م) كخصم في فحص SHGC (بانتظار جدول الكود الرسمي لـ SBC 601؛ أثر التظليل محاكى فعلياً في EnergyPlus).'
        if overhang > 0.0 else ''
    )
    overhang_note_en = (
        f'Note: Exterior overhang shading ({overhang:.2f} m) is not credited in the SBC SHGC check (awaiting the official SBC 601 projection-factor table; overhang shading is still simulated physically in EnergyPlus).'
        if overhang > 0.0 else ''
    )

    checks = [
        {
            'key': 'wall_U',
            'label_ar': 'معامل انتقال الحرارة للجدران (U)',
            'label_en': 'Exterior Wall U-Value',
            'actual': round(wall_u, 3),
            'limit': limits['wall_U'],
            'unit': 'W/m²·K',
            'passed': wall_u <= limits['wall_U'] + 1e-6,
        },
        {
            'key': 'roof_U',
            'label_ar': 'معامل انتقال الحرارة للسقف (U)',
            'label_en': 'Roof U-Value',
            'actual': round(roof_u, 3),
            'limit': limits['roof_U'],
            'unit': 'W/m²·K',
            'passed': roof_u <= limits['roof_U'] + 1e-6,
        },
        {
            'key': 'floor_U',
            'label_ar': 'معامل انتقال الحرارة للأرضية (U)',
            'label_en': 'Floor U-Value',
            'actual': round(floor_u, 3),
            'limit': limits['floor_U'],
            'unit': 'W/m²·K',
            'passed': floor_u <= limits['floor_U'] + 1e-6,
        },
        {
            'key': 'window_U',
            'label_ar': 'معامل انتقال الحرارة للزجاج (U)',
            'label_en': 'Glazing U-Factor',
            'actual': round(win_u, 3),
            'limit': limits['window_U'],
            'unit': 'W/m²·K',
            'passed': win_u <= limits['window_U'] + 1e-6,
        },
        {
            'key': 'window_SHGC',
            'label_ar': 'الكسب الشمسي للزجاج (SHGC — دون خصم الكاسرة)',
            'label_en': 'Glazing SHGC (overhang credit not applied)',
            'actual': round(eff_shgc, 3),
            'limit': limits['window_SHGC'],
            'unit': '',
            'passed': eff_shgc <= limits['window_SHGC'] + 1e-6,
        },
        {
            'key': 'wwr',
            'label_ar': 'نسبة النوافذ إلى الجدران (WWR)',
            'label_en': 'Window-to-Wall Ratio (WWR)',
            'actual': round(wwr * 100.0, 1),
            'limit': round(limits['max_wwr'] * 100.0, 1),
            'unit': '%',
            'passed': wwr <= limits['max_wwr'] + 1e-6,
        },
    ]

    passed_count = sum(1 for c in checks if c['passed'])
    overall_pass = passed_count == len(checks)
    failed_ar = [c['label_ar'] for c in checks if not c['passed']]
    failed_en = [c['label_en'] for c in checks if not c['passed']]

    base_summary_ar = (
        f'مطابق بالكامل لمتطلبات {code} ({zone_key}): اجتاز {passed_count}/{len(checks)} فحوصات.'
        if overall_pass else
        f'غير مطابق بالكامل لـ {code} ({zone_key}): اجتاز {passed_count}/{len(checks)} — يحتاج تحسين في: {"، ".join(failed_ar)}.'
    )
    base_summary_en = (
        f'Fully compliant with {code} ({zone_key}): passed {passed_count}/{len(checks)} checks.'
        if overall_pass else
        f'Partial compliance with {code} ({zone_key}): passed {passed_count}/{len(checks)} — needs upgrade in: {", ".join(failed_en)}.'
    )
    if overhang_note_ar:
        base_summary_ar = f'{base_summary_ar} {overhang_note_ar}'
        base_summary_en = f'{base_summary_en} {overhang_note_en}'

    return {
        'code': code,
        'title_ar': SBC_LIMITS[code]['title_ar'],
        'title_en': SBC_LIMITS[code]['title_en'],
        'climate_zone': zone_key,
        'climate_zone_ar': zone_ar,
        'climate_zone_en': zone_en,
        'overhang_depth_m': round(overhang, 2),
        'shgc_overhang_multiplier': pf_multiplier,
        'overhang_credit_applied': False,
        'overhang_note_ar': overhang_note_ar,
        'overhang_note_en': overhang_note_en,
        'passed_count': passed_count,
        'total_checks': len(checks),
        'overall_pass': overall_pass,
        'checks': checks,
        'summary_ar': base_summary_ar,
        'summary_en': base_summary_en,
    }

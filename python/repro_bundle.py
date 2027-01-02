"""FEAT-03 + FIX-06 (K-01, K-02): Portable Reproducibility Bundle (.zip) with Assumptions Log.

Packages everything a second researcher or reviewer needs to replay an EnergyPlus
simulation (single-case OR multi-case: HVAC, What-If, Monthly/CSV Calibration):
  - Single case: model.idf + eplusout.err
  - Multi-case:  models/<case>/model.idf + models/<case>/eplusout.err for EVERY case
  - weather.epw (exact bundled OR user-uploaded weather file)
  - results/*.csv
  - assumptions.csv (accurate per-field source: reference / code / platform_default / student_input_unsourced)
  - methods_ar.md & methods_en.md (complete, untruncated, explicitly naming platform defaults)
  - README.md (exact standalone EnergyPlus command for every bundled case)
  - manifest.json (EnergyPlus version, case list, and SHA-256 of every bundled file)

Privacy guarantee: scrubs API keys, host filesystem paths, and OS usernames.
"""

import csv
import datetime as dt
import getpass
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

_SECRET_PATTERNS = (
    re.compile(r'AIza[0-9A-Za-z\-_]{20,}'),
    re.compile(r'AQ\.[0-9A-Za-z\-_\.]{15,}'),
    re.compile(r'(?i)(?:GEMINI_API_KEY|GOOGLE_API_KEY|api_key)\s*[:=]\s*[^\s,\'"]+'),
)
_HOST_PATH_PATTERNS = (
    re.compile(r'[A-Za-z]:\\(?:Users|agent|EnergyPlus[^\s\\]*)[^\s\'"<>|;,]*', re.IGNORECASE),
    re.compile(r'[A-Za-z]:/(?:Users|agent|EnergyPlus[^\s/]*)[^\s\'"<>|;,]*', re.IGNORECASE),
    re.compile(r'/(?:home|Users|tmp|var|opt)/[^\s\'"<>|;,]+'),
)


def scrub_sensitive_text(text):
    """Remove API keys, host machine paths, and current OS username from exported text."""
    if not isinstance(text, str) or not text:
        return ''
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub('[REDACTED]', out)
    for pat in _HOST_PATH_PATTERNS:
        out = pat.sub('[PATH_REDACTED]', out)
    try:
        user = getpass.getuser()
        if user and len(user) >= 3:
            out = re.sub(re.escape(user), '[USER]', out, flags=re.IGNORECASE)
    except Exception:
        pass
    return out


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _workflow_defaults(job_kind):
    """Return known platform default values for a workflow so K-02 attributes sources accurately."""
    defaults = {}
    try:
        if job_kind in ('chapter2', 'whatif', 'monthly_cal', 'ashrae_cal'):
            from chapter2_lab import validate_lab_spec
            defaults.update(validate_lab_spec({}))
        elif job_kind == 'hvac':
            from hvac_lab import validate_hvac_spec
            defaults.update(validate_hvac_spec({}))
        elif job_kind == 'multizone_gbxml':
            from multizone_gbxml import MULTIZONE_DEFAULTS
            defaults.update(MULTIZONE_DEFAULTS)
    except Exception:
        pass
    return defaults


def _values_equal(a, b):
    if a == b:
        return True
    try:
        return abs(float(a) - float(b)) <= 1e-6
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()


def _parse_idf_mz_loads(idf_text):
    """Fallback parser for Multi-Zone LPD, EPD, and occupants directly from model.idf (L-02)."""
    if not idf_text:
        return None
    def _clean_fields(raw_body):
        return [ln.split('!')[0].strip() for ln in raw_body.split(',') if ln.split('!')[0].strip() or True]
    zones_area = {}
    for m in re.finditer(r'(?ims)^Zone\s*,([^;]+);', idf_text):
        f = [x.split('!')[0].strip() for x in re.split(r',', m.group(1))]
        f = [re.sub(r'!.*$', '', x).strip() for x in re.split(r',', '\n'.join(ln.split('!')[0] for ln in m.group(1).splitlines()))]
        if len(f) >= 9 and f[0]:
            try:
                zones_area[f[0].lower()] = float(f[8]) if f[8] and f[8].lower() != 'autocalculate' else 0.0
            except ValueError:
                zones_area[f[0].lower()] = 0.0
    lpd_num = epd_num = ppl_tot = 0.0
    has_lpd = has_epd = has_ppl = False
    for m in re.finditer(r'(?ims)^Lights\s*,([^;]+);', idf_text):
        cleaned = '\n'.join(ln.split('!')[0] for ln in m.group(1).splitlines())
        f = [x.strip() for x in cleaned.split(',')]
        if len(f) >= 6:
            z_area = zones_area.get(f[1].lower(), 0.0)
            try:
                if f[5]:
                    lpd_num += z_area * float(f[5])
                    has_lpd = True
            except ValueError:
                pass
    for m in re.finditer(r'(?ims)^ElectricEquipment\s*,([^;]+);', idf_text):
        cleaned = '\n'.join(ln.split('!')[0] for ln in m.group(1).splitlines())
        f = [x.strip() for x in cleaned.split(',')]
        if len(f) >= 6:
            z_area = zones_area.get(f[1].lower(), 0.0)
            try:
                if f[5]:
                    epd_num += z_area * float(f[5])
                    has_epd = True
            except ValueError:
                pass
    for m in re.finditer(r'(?ims)^People\s*,([^;]+);', idf_text):
        cleaned = '\n'.join(ln.split('!')[0] for ln in m.group(1).splitlines())
        f = [x.strip() for x in cleaned.split(',')]
        if len(f) >= 5 and f[4]:
            try:
                ppl_tot += float(f[4])
                has_ppl = True
            except ValueError:
                pass
    area_tot = sum(zones_area.values())
    if not (has_lpd or has_epd or has_ppl):
        return None
    return {
        'area_m2': area_tot,
        'avg_lpd': (lpd_num / area_tot) if (has_lpd and area_tot > 0) else 0.0,
        'avg_epd': (epd_num / area_tot) if (has_epd and area_tot > 0) else 0.0,
        'total_ppl': ppl_tot,
    }


def _extract_assumptions(job_kind, job_summary, weather_meta, submitted_inputs=None, idf_text=None):
    """Build accurate assumptions rows: (parameter, value, unit, source_category, source_detail) (K-02, L-02)."""
    rows = []
    s = job_summary if isinstance(job_summary, dict) else {}
    spec = s.get('spec') or s.get('base_spec') or s.get('options') or s.get('inputs') or {}
    w = weather_meta or s.get('weather') or {}
    defaults = _workflow_defaults(job_kind)
    sub_dict = submitted_inputs if isinstance(submitted_inputs, dict) else None

    if w.get('display_name') or w.get('filename'):
        wid = str(w.get('id', '')).strip().lower()
        # K-02: Uploaded EPW IDs start with 'epw_' (or 'upload_') -> student_input_unsourced
        w_src = 'student_input_unsourced' if wid.startswith(('epw_', 'upload_')) else 'reference'
        rows.append((
            'weather_file',
            w.get('filename') or w.get('display_name'),
            'EPW',
            w_src,
            'User-uploaded EPW weather file' if w_src == 'student_input_unsourced' else 'Bundled TMYx reference weather file',
        ))

    field_meta = [
        ('envelope_type', 'mode', 'Envelope construction preset or custom R-values'),
        ('thermal_mass', 'level', 'Interior thermal mass level'),
        ('length_m', 'm', 'Building length'),
        ('width_m', 'm', 'Building width'),
        ('height_m', 'm', 'Floor-to-ceiling height'),
        ('floors', 'count', 'Number of storeys'),
        ('wall_R_m2K_W', 'm2*K/W', 'Exterior wall thermal resistance'),
        ('roof_R_m2K_W', 'm2*K/W', 'Roof thermal resistance'),
        ('floor_R_m2K_W', 'm2*K/W', 'Floor thermal resistance'),
        ('layer_R_m2K_W', 'm2*K/W', 'Uniform envelope layer R-value'),
        ('window_width_m', 'm', 'South window width'),
        ('east_window_width_m', 'm', 'East window width'),
        ('west_window_width_m', 'm', 'West window width'),
        ('north_window_width_m', 'm', 'North window width'),
        ('window_height_m', 'm', 'Window height'),
        ('window_sill_m', 'm', 'Window sill height'),
        ('window_U_W_m2K', 'W/(m2*K)', 'Glazing U-factor'),
        ('window_SHGC', 'dimensionless', 'Glazing Solar Heat Gain Coefficient'),
        ('north_axis_deg', 'deg', 'Building North Axis rotation'),
        ('overhang_depth_m', 'm', 'Exterior horizontal overhang depth'),
        ('heating_setpoint_C', 'degC', 'Heating thermostat setpoint'),
        ('cooling_setpoint_C', 'degC', 'Cooling thermostat setpoint'),
        ('infiltration_ach', '1/h', 'Constant zone air infiltration rate'),
        ('lighting_W', 'W', 'Installed interior lighting power'),
        ('internal_gain_W', 'W', 'Constant internal heat gain'),
        ('schedule_profile', 'profile', 'Operating schedule profile'),
        ('hvac_system', 'type', 'HVAC system configuration'),
        ('cop', 'W/W', 'Nominal cooling COP assumption'),
        ('tariff_sar_kwh', 'SAR/kWh', 'Electricity tariff rate'),
        ('timesteps_per_hour', 'steps/h', 'Simulation timesteps per hour'),
    ]

    for key, unit, detail in field_meta:
        if key not in spec or spec[key] is None or spec[key] == '':
            continue
        val = spec[key]
        has_default = key in defaults
        matches_default = has_default and _values_equal(val, defaults[key])
        if sub_dict is not None:
            # Explicit submission record exists: only fields actually sent by user AND differing from default
            # (or without default) are attributed to student_input_unsourced.
            user_sent = key in sub_dict and sub_dict[key] is not None and sub_dict[key] != ''
            if user_sent and (not matches_default):
                cat = 'student_input_unsourced'
            else:
                cat = 'platform_default'
        else:
            if has_default:
                cat = 'platform_default' if matches_default else 'student_input_unsourced'
            else:
                cat = 'student_input_unsourced'
        rows.append((key, val, unit, cat, detail))

    # Multi-Zone 3D internal loads & geometry summary (K-02: never omit LPD, EPD, People!)
    mz_model = s.get('model') if isinstance(s.get('model'), dict) else {}
    mz_spaces = mz_model.get('spaces') or []
    mz_res = s.get('results') if isinstance(s.get('results'), dict) else {}
    if job_kind == 'multizone_gbxml':
        tot_area = float(mz_res.get('total_floor_area_m2') or mz_model.get('total_floor_area_m2') or 0.0)
        tot_win = float(mz_model.get('total_window_area_m2') or 0.0)
        if tot_area > 0:
            rows.append(('total_floor_area_m2', round(tot_area, 2), 'm2', 'student_input_unsourced', 'Total conditioned floor area from 3D model'))
        if tot_win > 0:
            rows.append(('total_window_area_m2', round(tot_win, 2), 'm2', 'student_input_unsourced', 'Total exterior glazing area from 3D model'))
        zo_map = (s.get('options') or {}).get('zone_overrides') or {}
        lpd_src = 'student_input' if any('lpd_w_m2' in v for v in zo_map.values() if isinstance(v, dict)) else 'platform_default'
        epd_src = 'student_input' if any('epd_w_m2' in v for v in zo_map.values() if isinstance(v, dict)) else 'platform_default'
        ppl_src = 'student_input' if any('people' in v for v in zo_map.values() if isinstance(v, dict)) else 'platform_default'
        if mz_spaces:
            area_sum = sum(float(sp.get('area_m2') or 0.0) for sp in mz_spaces) or 1.0
            avg_lpd = sum(float(sp.get('area_m2') or 0.0) * float(sp.get('lpd_w_m2') or 0.0) for sp in mz_spaces) / area_sum
            avg_epd = sum(float(sp.get('area_m2') or 0.0) * float(sp.get('epd_w_m2') or 0.0) for sp in mz_spaces) / area_sum
            tot_ppl = sum(float(sp.get('people') or 0.0) for sp in mz_spaces)
            rows.append(('lighting_power_density', round(avg_lpd, 2), 'W/m2', lpd_src, 'Area-weighted lighting power density in Multi-Zone model'))
            rows.append(('equipment_power_density', round(avg_epd, 2), 'W/m2', epd_src, 'Area-weighted electric equipment density in Multi-Zone model'))
            rows.append(('total_occupants', round(tot_ppl, 2), 'people', ppl_src, 'Total design occupants across all thermal zones'))
        else:
            parsed_loads = _parse_idf_mz_loads(idf_text)
            if parsed_loads:
                rows.append(('lighting_power_density', round(parsed_loads['avg_lpd'], 2), 'W/m2', lpd_src, 'Area-weighted lighting power density parsed from model.idf'))
                rows.append(('equipment_power_density', round(parsed_loads['avg_epd'], 2), 'W/m2', epd_src, 'Area-weighted electric equipment density parsed from model.idf'))
                rows.append(('total_occupants', round(parsed_loads['total_ppl'], 2), 'people', ppl_src, 'Total design occupants parsed from model.idf'))
        if zo_map:
            rows.append((
                'zone_overrides',
                f'{len(zo_map)} zone(s): ' + ', '.join(sorted(str(k) for k in zo_map.keys())[:10]),
                'override',
                'student_input',
                'Per-zone setpoint/load overrides applied by user',
            ))

    # Standard platform solver & envelope defaults
    rows.extend([
        ('surface_convection_inside', 'TARP', 'algorithm', 'platform_default', 'EnergyPlus inside convection algorithm'),
        ('surface_convection_outside', 'DOE-2', 'algorithm', 'platform_default', 'EnergyPlus outside convection algorithm'),
        ('heat_balance_algorithm', 'ConductionTransferFunction', 'algorithm', 'platform_default', 'EnergyPlus heat balance solver'),
        ('simulation_workflow', job_kind, 'workflow', 'platform_default', 'Campus Energy Copilot simulation module'),
    ])
    return rows


def _render_assumptions_csv(rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\n')
    writer.writerow(['parameter', 'value', 'unit', 'source_category', 'source_detail'])
    for r in rows:
        writer.writerow([scrub_sensitive_text(str(x)) for x in r])
    return buf.getvalue()


def _render_methods_md(lang, job_kind, engine_version, weather_name, rows, case_names):
    """Render complete, untruncated AR/EN methods paragraphs (K-02: no 12-item cap)."""
    defaults = [r for r in rows if r[3] == 'platform_default']
    unsourced = [r for r in rows if r[3] == 'student_input_unsourced']
    refs = [r for r in rows if r[3] in ('reference', 'code', 'measured')]
    if lang == 'ar':
        def_lines = '\n'.join(f'- `{r[0]}` = `{r[1]}` ({r[2]}): {r[4]}' for r in defaults) or '- لا توجد قيم افتراضية مسجلة.'
        usr_lines = '\n'.join(f'- `{r[0]}` = `{r[1]}` ({r[2]}): {r[4]}' for r in unsourced) or '- لم يُدخل المستخدم قيماً مخصصة خارج الافتراضيات.'
        ref_lines = '\n'.join(f'- `{r[0]}` = `{r[1]}` ({r[2]}): {r[4]}' for r in refs) or '- لا توجد مراجع إضافية.'
        cases_line = f'عدد النماذج المشمولة في الحزمة: `{len(case_names)}` ({", ".join(case_names)}).\n\n' if len(case_names) > 1 else ''
        return (
            f'# فقرة المنهجية الجاهزة للرسالة (Reproducibility Methods)\n\n'
            f'نُفّذت محاكاة طاقة المبنى (`{job_kind}`) باستخدام محرك **U.S. DOE EnergyPlus {engine_version}** '
            f'وملف الطقس **`{scrub_sensitive_text(weather_name)}`** (`weather.epw` المرفق في هذه الحزمة).\n\n'
            f'{cases_line}'
            f'## القيم الافتراضية للمنصة (Platform Defaults — يُفصح عنها صراحةً)\n'
            f'{def_lines}\n\n'
            f'## المدخلات المخصصة التي أدخلها الباحث/الطالب بدون مصدر مقاس\n'
            f'{usr_lines}\n\n'
            f'## المراجع والملفات القياسية\n'
            f'{ref_lines}\n\n'
            f'## ملاحظة إعادة الإنتاج\n'
            f'إعادة تشغيل ملف/ملفات IDF مع `weather.epw` على نفس إصدار EnergyPlus ({engine_version}) يعيد إنتاج النتائج نفسها؛ '
            f'أما تغيير إصدار المحرك أو ملف الطقس فقد يُحدث فروقاً.\n'
        )
    def_lines = '\n'.join(f'- `{r[0]}` = `{r[1]}` ({r[2]}): {r[4]}' for r in defaults) or '- None recorded.'
    usr_lines = '\n'.join(f'- `{r[0]}` = `{r[1]}` ({r[2]}): {r[4]}' for r in unsourced) or '- None (all parameters used platform defaults).'
    ref_lines = '\n'.join(f'- `{r[0]}` = `{r[1]}` ({r[2]}): {r[4]}' for r in refs) or '- None.'
    cases_line = f'Models included in this bundle: `{len(case_names)}` ({", ".join(case_names)}).\n\n' if len(case_names) > 1 else ''
    return (
        f'# Reproducibility Methods Paragraph\n\n'
        f'Building energy simulation (`{job_kind}`) was executed using **U.S. DOE EnergyPlus {engine_version}** '
        f'with weather file **`{scrub_sensitive_text(weather_name)}`** (`weather.epw`, bundled verbatim).\n\n'
        f'{cases_line}'
        f'## Explicit Platform Default Assumptions\n'
        f'{def_lines}\n\n'
        f'## Student / Researcher Custom Unsourced Inputs\n'
        f'{usr_lines}\n\n'
        f'## Reference / Code Inputs\n'
        f'{ref_lines}\n\n'
        f'## Reproducibility Scope\n'
        f'Re-running the bundled IDF model(s) with `weather.epw` on the same EnergyPlus version ({engine_version}) reproduces '
        f'these results; using a different EnergyPlus version or weather file may yield different outputs.\n'
    )


def _render_readme_md(engine_version, weather_name, case_names):
    if len(case_names) <= 1:
        cmds = 'energyplus -w weather.epw -d out model.idf'
        models_desc = '- `model.idf` — Exact EnergyPlus input file\n- `eplusout.err` — Original EnergyPlus diagnostic log'
    else:
        cmds = '\n'.join(
            f'energyplus -w weather.epw -d out/{cname} models/{cname}/model.idf'
            for cname in case_names
        )
        models_desc = (
            f'- `models/<case>/model.idf` — Exact EnergyPlus input files for all {len(case_names)} simulated cases '
            f'({", ".join(case_names)})\n'
            f'- `models/<case>/eplusout.err` — Original EnergyPlus diagnostic logs per case'
        )
    return (
        f'# Campus Energy Copilot — Reproducibility Bundle\n\n'
        f'This archive contains all inputs required to reproduce the simulation independently on another machine.\n\n'
        f'## Requirements\n'
        f'- EnergyPlus `{engine_version}` (recommended for exact parity; weather file: `{scrub_sensitive_text(weather_name)}`)\n\n'
        f'## Run Command(s)\n'
        f'Unzip this archive into an empty folder and run:\n\n'
        f'```bash\n'
        f'{cmds}\n'
        f'```\n\n'
        f'## Contents\n'
        f'{models_desc}\n'
        f'- `weather.epw` — Exact weather file used (bundled or user-uploaded)\n'
        f'- `results/` — Original CSV result tables\n'
        f'- `assumptions.csv` — Input parameters, units, and accurate source categories\n'
        f'- `methods_ar.md` / `methods_en.md` — Bilingual methodology summary\n'
        f'- `manifest.json` — Engine version, case list, and SHA-256 digests of every file\n'
    )


def _discover_job_cases(job_review, job_run):
    """Discover ALL simulated EnergyPlus cases (single or multi-case) across review & run dirs (K-01)."""
    cases_by_name = {}
    for base in (job_review, job_run):
        if base is None or not Path(base).is_dir():
            continue
        p = Path(base)
        cases_dir = p / 'cases'
        if cases_dir.is_dir():
            for sub in sorted(cases_dir.iterdir()):
                if not sub.is_dir():
                    continue
                idfs = sorted(sub.glob('*.idf'))
                if not idfs:
                    continue
                cname = sub.name
                rec = cases_by_name.setdefault(cname, {'name': cname, 'idf': None, 'err': None})
                if rec['idf'] is None:
                    rec['idf'] = idfs[0]
                err_p = sub / 'eplusout.err'
                if rec['err'] is None and err_p.is_file():
                    rec['err'] = err_p

    if cases_by_name:
        return [cases_by_name[k] for k in sorted(cases_by_name.keys())]

    # Fallback: single IDF anywhere in review/run
    idf_found = None
    err_found = None
    for base in (job_review, job_run):
        if base is None or not Path(base).is_dir():
            continue
        p = Path(base)
        if idf_found is None:
            cands = sorted(p.rglob('*.idf'))
            if cands:
                idf_found = cands[0]
        if err_found is None:
            cands = sorted(p.rglob('eplusout.err'))
            if cands:
                err_found = cands[0]
    if idf_found is not None:
        return [{'name': 'default', 'idf': idf_found, 'err': err_found}]
    return []


def _find_epw_fallback(dirs):
    for d in dirs:
        if d is None or not Path(d).is_dir():
            continue
        cands = sorted(Path(d).rglob('*.epw'))
        if cands:
            return cands[0]
    return None


def build_repro_bundle_bytes(job_id, job_kind, job_review, job_run=None, *,
                             weather_path=None, weather_meta=None, job_summary=None,
                             engine_version='24.1.0', submitted_inputs=None):
    """Build a privacy-scrubbed, self-contained reproducibility .zip in memory and return bytes."""
    cases = _discover_job_cases(job_review, job_run)
    if not cases:
        raise ValueError(f'No IDF model file found for {job_id}.')

    epw_path = Path(weather_path) if (weather_path and Path(weather_path).is_file()) else None
    if epw_path is None:
        epw_path = _find_epw_fallback([job_review, job_run])

    if submitted_inputs is None and job_review and (Path(job_review) / 'submitted_inputs.json').is_file():
        try:
            submitted_inputs = json.loads((Path(job_review) / 'submitted_inputs.json').read_text(encoding='utf-8'))
        except Exception:
            submitted_inputs = None

    weather_name = (weather_meta or {}).get('filename') or (epw_path.name if epw_path else 'unknown.epw')
    case_names = [c['name'] for c in cases]

    first_idf_text = cases[0]['idf'].read_text(encoding='utf-8', errors='replace')
    assumptions_rows = _extract_assumptions(
        job_kind, job_summary, weather_meta,
        submitted_inputs=submitted_inputs, idf_text=first_idf_text,
    )
    assumptions_csv = _render_assumptions_csv(assumptions_rows)
    methods_ar = _render_methods_md('ar', job_kind, engine_version, weather_name, assumptions_rows, case_names)
    methods_en = _render_methods_md('en', job_kind, engine_version, weather_name, assumptions_rows, case_names)
    readme_md = _render_readme_md(engine_version, weather_name, case_names)

    entries = {
        'assumptions.csv': assumptions_csv.encode('utf-8'),
        'methods_ar.md': methods_ar.encode('utf-8'),
        'methods_en.md': methods_en.encode('utf-8'),
        'README.md': readme_md.encode('utf-8'),
    }

    if len(cases) == 1:
        c = cases[0]
        entries['model.idf'] = scrub_sensitive_text(c['idf'].read_text(encoding='utf-8', errors='replace')).encode('utf-8')
        entries['eplusout.err'] = (
            scrub_sensitive_text(c['err'].read_text(encoding='utf-8', errors='replace')).encode('utf-8')
            if c['err'] is not None else b''
        )
    else:
        for c in cases:
            cname = c['name']
            entries[f'models/{cname}/model.idf'] = scrub_sensitive_text(
                c['idf'].read_text(encoding='utf-8', errors='replace')
            ).encode('utf-8')
            entries[f'models/{cname}/eplusout.err'] = (
                scrub_sensitive_text(c['err'].read_text(encoding='utf-8', errors='replace')).encode('utf-8')
                if c['err'] is not None else b''
            )

    if epw_path is not None and epw_path.is_file():
        entries['weather.epw'] = epw_path.read_bytes()

    if job_review and Path(job_review).is_dir():
        for csv_p in sorted(Path(job_review).rglob('*.csv')):
            rel_name = f'results/{csv_p.name}'
            if rel_name not in entries:
                csv_txt = scrub_sensitive_text(csv_p.read_text(encoding='utf-8', errors='replace'))
                entries[rel_name] = csv_txt.encode('utf-8')

    manifest = {
        'schema_version': '1.1',
        'job_id': str(job_id),
        'job_kind': str(job_kind),
        'cases': case_names,
        'energyplus_version': str(engine_version),
        'weather_source_filename': scrub_sensitive_text(str(weather_name)),
        'created_utc': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'privacy_scrubbed': True,
        'files': {k: _sha256_bytes(v) for k, v in sorted(entries.items())},
    }
    entries['manifest.json'] = (json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode('utf-8')

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, raw in sorted(entries.items()):
            zf.writestr(arcname, raw)
    return buf.getvalue()

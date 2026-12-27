"""Unified Executive Project Report & V&V Certificate Generator.

Compiles all completed EnergyPlus 24.1.0 simulation jobs from a local session
(Building Steady-State Check, Annual Energy & SBC 601/602, 3-System HVAC
Comparison, What-If Optimization, 12-Month Utility Bill Calibration, Hourly
ASHRAE 14 Calibration, P10A Reference Calibration, and saved AI interpretations)
into a single print-to-PDF bilingual (Arabic RTL / English LTR) HTML report
including an honest Verification & Validation (V&V) Certificate.
"""

import datetime as dt
import html
import json
from pathlib import Path
import re

from multizone_gbxml import render_ladybug_carpet_svg, render_multizone_3d_svg
from reference_inputs import require
from runtime_resources import detect_energyplus_version, energyplus_paths


def _detected_ep_version(package_dir, snapshot=None):
    """Return the active detected EnergyPlus version string (e.g. '24.1.0', '25.1.0', '26.1.0')."""
    if isinstance(snapshot, dict) and snapshot.get('engine_version'):
        return str(snapshot['engine_version'])
    try:
        cfg = _read_json(Path(package_dir) / 'data/settings.json') if package_dir else {}
        exe, _ = energyplus_paths(cfg)
        if exe.is_file():
            return detect_energyplus_version(exe)[1]
    except Exception:
        pass
    return '24.1.0'


def _weather_ar_en(display_name):
    disp = str(display_name or 'TMYx Weather')
    m = re.match(r'^([^\(]+?)\s*\(([^)]+)\)\s*$', disp)
    if m and re.search(r'[\u0600-\u06FF]', m.group(1)):
        return m.group(1).strip(), m.group(2).strip()
    return disp, disp


def _read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _esc(val):
    return html.escape(str(val if val is not None else ''))


def _badge(passed, ar_ok, en_ok, ar_no, en_no):
    cls = 'b-pass' if passed else 'b-fail'
    sym = '✓' if passed else '✗'
    ar = ar_ok if passed else ar_no
    en = en_ok if passed else en_no
    return f'<span class="badge {cls}"><span class="ar">{sym} {_esc(ar)}</span><span class="en">{sym} {_esc(en)}</span></span>'


def _fmt_pct(val):
    if val is None:
        return 'N/A'
    return f'+{val:.2f}%' if val > 0 else f'{val:.2f}%'


def _load_session_jobs(review_dir, snapshot):
    """Load full verified summary.json records for every completed job in the session."""
    records = []
    for job in snapshot.get('jobs', []):
        if job.get('status') != 'workflow_completed':
            continue
        jid = job['id']
        sp = Path(review_dir) / 'jobs' / jid / 'summary.json'
        if not sp.is_file():
            continue
        data = _read_json(sp)
        records.append({'id': jid, 'kind': job['kind'], 'summary': data, 'meta': job})
    return records


def _load_ai_interpretations(review_dir):
    out = []
    ai_dir = Path(review_dir) / 'ai_interpretations'
    if not ai_dir.is_dir():
        return out
    for fp in sorted(ai_dir.glob('*.json')):
        try:
            out.append(_read_json(fp))
        except Exception:
            continue
    return out


_SCHED_LABELS = {
    'saudi_classroom': ('قاعة جامعية سعودية', 'Saudi University Classroom'),
    'saudi_office': ('مبنى إداري / مكتبي', 'Saudi Office Building'),
    'saudi_residential': ('مبنى سكني سعودي', 'Saudi Residential Building'),
    'always_on': ('تشغيل مستمر 24/7', 'Continuous 24/7'),
}

_DRIVER_LABELS = {
    'internal_gain': ('الأحمال الداخلية (أشخاص/أجهزة/إضاءة)', 'Internal Gains (People/Equip/Lights)'),
    'people': ('الإشغال البشري (حرارة محسوسة)', 'Occupants (Sensible)'),
    'lighting': ('الإضاءة الداخلية', 'Interior Lighting'),
    'equipment': ('الأجهزة الكهربائية', 'Electric Equipment'),
    'window_solar': ('الكسب الشمسي عبر النوافذ', 'Window Solar Gain'),
    'window_thermal': ('الانتقال الحراري عبر النوافذ', 'Window Thermal Conduction'),
    'walls': ('الجدران الخارجية', 'Exterior Walls'),
    'roof': ('السقف', 'Roof'),
    'floor': ('الأرضية', 'Floor'),
    'infiltration': ('التسرب الهوائي', 'Air Infiltration'),
}


def _sched_html(code):
    ar, en = _SCHED_LABELS.get(str(code), (str(code), str(code)))
    return f'<span class="ar">{_esc(ar)}</span><span class="en">{_esc(en)}</span>'


def _driver_html(key):
    ar, en = _DRIVER_LABELS.get(str(key), (str(key), str(key)))
    return f'<span class="ar">{_esc(ar)}</span><span class="en">{_esc(en)}</span>'


def _render_building_and_sbc(records):
    """Extract the most detailed building spec and SBC compliance check from session jobs."""
    spec_job = None
    mz_job = None
    sbc = None
    for rec in reversed(records):
        s = rec['summary']
        if s.get('sbc_compliance') and sbc is None:
            sbc = s['sbc_compliance']
        if rec['kind'] == 'multizone_gbxml' and mz_job is None:
            mz_job = rec
        if rec['kind'] in ('chapter2', 'hvac', 'monthly_cal') and spec_job is None:
            cand_sp = s.get('spec') or s.get('base_spec') or {}
            if cand_sp.get('length_m') and cand_sp.get('width_m'):
                spec_job = rec
    if spec_job is None:
        for rec in reversed(records):
            if rec['kind'] in ('chapter2', 'hvac', 'monthly_cal', 'building', 'whatif', 'ashrae_cal'):
                spec_job = rec
                break
    if spec_job is None and mz_job is None:
        return ''

    s = (spec_job or mz_job)['summary']
    sp = s.get('spec') or s.get('base_spec') or s.get('inputs') or {}
    if mz_job is not None and (spec_job is None or spec_job['kind'] == 'building'):
        m_mz = mz_job['summary'].get('model', {})
        o_mz = mz_job['summary'].get('options', {})
        floors = m_mz.get('storeys_count', 1)
        zones_cnt = m_mz.get('spaces_count', 1)
        area_m2 = m_mz.get('total_floor_area_m2', 0)
        dims = f"{area_m2:,.1f} m² · {zones_cnt} Zones"
        sched = o_mz.get('schedule_profile', 'saudi_classroom')
        overhang = sp.get('overhang_depth_m', 0.0)
        north = sp.get('north_axis_deg', 0.0)
    else:
        dims = f"{sp.get('length_m', '—')} × {sp.get('width_m', '—')} × {sp.get('height_m', '—')} m"
        floors = sp.get('floors', 1)
        if mz_job is not None:
            m_mz = mz_job['summary'].get('model', {})
            zones_cnt = m_mz.get('spaces_count', 1)
            dims = f"{dims} · {zones_cnt} Zones (3D)"
        sched = sp.get('schedule_profile', 'always_on')
        overhang = sp.get('overhang_depth_m', 0.0)
        north = sp.get('north_axis_deg', 0.0)

    sbc_html = ''
    if sbc and sbc.get('checks'):
        rows = []
        for c in sbc['checks']:
            u = f" {c['unit']}" if c.get('unit') else ''
            rows.append(
                f'<tr><td><span class="ar">{_esc(c["label_ar"])}</span><span class="en">{_esc(c["label_en"])}</span></td>'
                f'<td>{c["actual"]}{u}</td><td>≤ {c["limit"]}{u}</td>'
                f'<td>{_badge(c["passed"], "مطابق", "Pass", "تجاوز", "Exceeds")}</td></tr>'
            )
        sbc_html = f'''
        <h3><span class="ar">{_esc(sbc["title_ar"])} — {_esc(sbc["climate_zone_ar"])}</span>
            <span class="en">{_esc(sbc["title_en"])} — {_esc(sbc["climate_zone_en"])}</span></h3>
        <p class="callout {'c-ok' if sbc['overall_pass'] else 'c-warn'}">
          <span class="ar">{_esc(sbc["summary_ar"])}</span>
          <span class="en">{_esc(sbc["summary_en"])}</span>
        </p>
        <table><thead><tr>
          <th><span class="ar">العنصر</span><span class="en">Component</span></th>
          <th><span class="ar">قيمة مبناك</span><span class="en">Building Value</span></th>
          <th><span class="ar">حد الكود</span><span class="en">SBC Limit</span></th>
          <th><span class="ar">الحالة</span><span class="en">Status</span></th>
        </tr></thead><tbody>{''.join(rows)}</tbody></table>
        '''

    return f'''
    <section class="card">
      <h2><span class="ar">بطاقة مواصفات المبنى وفحص كود البناء السعودي (SBC)</span>
          <span class="en">Building Specification &amp; Saudi Building Code (SBC) Compliance</span></h2>
      <div class="kpi-grid">
        <div class="kpi"><small><span class="ar">الأبعاد × الطوابق</span><span class="en">Dimensions × Floors</span></small><strong><bdi>{_esc(dims)} · {floors}F</bdi></strong></div>
        <div class="kpi"><small><span class="ar">جدول التشغيل</span><span class="en">Operating Schedule</span></small><strong>{_sched_html(sched)}</strong></div>
        <div class="kpi"><small><span class="ar">التوجيه / التظليل الخارجي</span><span class="en">Orientation / Overhang</span></small><strong><bdi>{north}° · {overhang} m</bdi></strong></div>
        <div class="kpi"><small><span class="ar">مقاومة العزل R (جدار/سقف/أرضية)</span><span class="en">Envelope R (Wall/Roof/Floor)</span></small><strong><bdi>{sp.get("wall_R_m2K_W", sp.get("layer_R_m2K_W", "—"))} / {sp.get("roof_R_m2K_W", "—")} / {sp.get("floor_R_m2K_W", "—")}</bdi></strong></div>
      </div>
      {sbc_html}
    </section>
    '''


def _render_steady_building(records):
    rec = next((r for r in reversed(records) if r['kind'] == 'building'), None)
    if not rec:
        return ''
    b = rec['summary'].get('building', {})
    exp_w = b.get('expected', {}).get('heating_W', 0.0)
    sim_w = b.get('mean_heating_W', 0.0)
    err = b.get('maximum_hourly_heating_relative_error_percent', 0.0)
    passed = bool(b.get('passed'))
    return f'''
    <section class="card">
      <h2><span class="ar">التحقق التحليلي للحالة المستقرة (Analytical Verification)</span>
          <span class="en">Steady-State Analytical Verification</span></h2>
      <div class="kpi-grid">
        <div class="kpi"><small><span class="ar">الحمل التحليلي النظري</span><span class="en">Analytical Reference</span></small><strong>{exp_w:.3f} W</strong></div>
        <div class="kpi"><small><span class="ar">محاكاة EnergyPlus</span><span class="en">EnergyPlus Mean Load</span></small><strong>{sim_w:.3f} W</strong></div>
        <div class="kpi"><small><span class="ar">أقصى خطأ نسبي ساعي</span><span class="en">Max Hourly Rel. Error</span></small><strong>{err:.4f}%</strong></div>
        <div class="kpi"><small><span class="ar">نتيجة التحقق</span><span class="en">Verification Status</span></small><strong>{_badge(passed, "ناجح", "Passed", "فشل", "Failed")}</strong></div>
      </div>
    </section>
    '''


def _render_annual_section(records):
    rec = next((r for r in reversed(records) if r['kind'] == 'chapter2'), None)
    if not rec:
        return ''
    s = rec['summary']
    a = s.get('annual', {})
    bd = s.get('annual_breakdown') or {}
    comps = bd.get('loss_components') or []
    res_gj = bd.get('totals_GJ', {}).get('balance_residual_GJ', 0.0)
    dom = bd.get('dominant_mode', 'cooling')

    bar_rows = []
    max_gj = max([c['loss_GJ'] for c in comps] + [0.01])
    for c in comps:
        pct_w = max(2.0, (c['loss_GJ'] / max_gj) * 100.0)
        bar_rows.append(
            f'<div class="bar-row"><span>{_driver_html(c["key"])}</span>'
            f'<div class="bar-track"><div class="bar-fill" style="width:{pct_w:.1f}%"></div></div>'
            f'<b><bdi>{c["loss_GJ"]:.2f} GJ ({c["share_pct"]:.1f}%)</bdi></b></div>'
        )

    sp = s.get('spec') or {}
    fl = int(sp.get('floors', 1) or 1)
    is_two = bool(sp.get('two_zones'))
    mode_ar = f'نموذج مكافئ المساحة: {"منطقتان/طابق" if is_two else "منطقة واحدة/طابق"} × {fl} طابق (مضاعف الطوابق) — لتفصيل الفقد الحراري عبر الغلاف.'
    mode_en = f'Area-equivalent envelope model: {"2 zones/floor" if is_two else "1 zone/floor"} × {fl} floor(s) (Zone Multiplier) — for envelope heat-loss breakdown.'
    dom_ar = 'غالبية تبريد' if dom == 'cooling' else 'غالبية تدفئة'
    dom_en = 'cooling-dominated' if dom == 'cooling' else 'heating-dominated'
    tot_load_gj = abs(float(a.get('cooling_GJ', 0.0))) + abs(float(a.get('heating_GJ', 0.0)))
    res_pct = (100.0 * abs(res_gj) / tot_load_gj) if tot_load_gj > 1e-6 else 0.0

    return f'''
    <section class="card">
      <h2><span class="ar">التحليل الديناميكي السنوي (8,760 ساعة) ومصادر الطاقة</span>
          <span class="en">Annual Dynamic Simulation (8,760 h) &amp; Energy Drivers</span></h2>
      <p style="margin:-.2rem 0 .65rem;font-size:.86rem;color:var(--muted)">
        <span class="ar">{_esc(mode_ar)}</span>
        <span class="en">{_esc(mode_en)}</span>
      </p>
      <div class="kpi-grid">
        <div class="kpi"><small><span class="ar">حمل التبريد الحراري السنوي</span><span class="en">Annual Thermal Cooling</span></small><strong><bdi>{a.get("cooling_GJ", 0):.2f} GJ ({a.get("cooling_kWh", 0):,.0f} kWh_th)</bdi></strong></div>
        <div class="kpi"><small><span class="ar">حمل التدفئة الحراري السنوي</span><span class="en">Annual Thermal Heating</span></small><strong><bdi>{a.get("heating_GJ", 0):.2f} GJ ({a.get("heating_kWh", 0):,.0f} kWh_th)</bdi></strong></div>
        <div class="kpi"><small><span class="ar">ذروة التبريد / التدفئة</span><span class="en">Peak Cooling / Heating</span></small><strong><bdi>{a.get("peak_cooling_kW", 0):.2f} / {a.get("peak_heating_kW", 0):.2f} kW</bdi></strong></div>
        <div class="kpi"><small><span class="ar">فائض حفظ الطاقة (8,760 ساعة)</span><span class="en">8,760h Conservation Residual</span></small><strong><bdi>{res_gj:+.4f} GJ ({res_pct:.2f}%)</bdi></strong><small><span class="ar">{dom_ar}</span><span class="en">{dom_en}</span></small></div>
      </div>
      <div style="margin-top:.75rem">{''.join(bar_rows)}</div>
    </section>
    '''


def _render_hvac_section(records):
    rec = next((r for r in reversed(records) if r['kind'] == 'hvac'), None)
    if not rec:
        return ''
    systems = rec['summary'].get('systems', {})
    labels = {'packaged_vav': 'Packaged Rooftop VAV + Reheat', 'ideal': 'Ideal Loads Air System', 'single_speed_dx': '1-Speed DX + Diffuser'}
    rows = []
    for k in ('packaged_vav', 'ideal', 'single_speed_dx'):
        v = systems.get(k)
        if not v:
            continue
        tot = v.get('end_uses', {}).get('totals', {})
        cp = v.get('compliance', {})
        rows.append(
            f'<tr><td><b>{labels[k]}</b></td>'
            f'<td>{tot.get("Electricity", 0):.2f}</td>'
            f'<td>{tot.get("Natural Gas", 0):.2f}</td>'
            f'<td>{tot.get("District Heating", 0):.2f} / {tot.get("District Cooling", 0):.2f}</td>'
            f'<td>{_badge(cp.get("meets_heating"), "نعم", "Yes", "لا", "No")}</td>'
            f'<td>{_badge(cp.get("meets_cooling"), "نعم", "Yes", "لا", "No")}</td></tr>'
        )
    return f'''
    <section class="card">
      <h2><span class="ar">مقارنة أنظمة التكييف الثلاثة (HVAC Systems Comparison)</span>
          <span class="en">3-System HVAC Comparison (Annual EnergyPlus End Uses)</span></h2>
      <table><thead><tr>
        <th><span class="ar">النظام</span><span class="en">System</span></th>
        <th><span class="ar">كهرباء (GJ)</span><span class="en">Electricity (GJ)</span></th>
        <th><span class="ar">غاز (GJ)</span><span class="en">Natural Gas (GJ)</span></th>
        <th><span class="ar">مركزي تدفئة/تبريد (GJ)</span><span class="en">District H/C (GJ)</span></th>
        <th><span class="ar">تدفئة شتاءً</span><span class="en">Winter Heat</span></th>
        <th><span class="ar">تبريد صيفاً</span><span class="en">Summer Cool</span></th>
      </tr></thead><tbody>{''.join(rows)}</tbody></table>
    </section>
    '''


def _render_whatif_section(records):
    rec = next((r for r in reversed(records) if r['kind'] == 'whatif'), None)
    if not rec:
        return ''
    s = rec['summary']
    rows = []
    for idx, r in enumerate(s.get('rows', [])):
        delta = 'Baseline' if idx == 0 else _fmt_pct(r.get('delta_total_pct'))
        rows.append(
            f'<tr><td><span class="ar">{_esc(r["label_ar"])}</span><span class="en">{_esc(r["label_en"])}</span></td>'
            f'<td>{r["heating_GJ"]:.2f}</td><td>{r["cooling_GJ"]:.2f}</td>'
            f'<td><b>{delta}</b></td><td>{r["peak_cooling_kW"]:.2f}</td><td>{r["est_savings_SAR"]:,.0f} SAR</td></tr>'
        )
    return f'''
    <section class="card">
      <h2><span class="ar">نتائج مختبر «ماذا لو؟» وتحسين كفاءة الطاقة</span>
          <span class="en">What-If Parametric Retrofit &amp; Savings Summary</span></h2>
      <p class="callout c-ok">
        <span class="ar">أفضل خيار: <b>{_esc(s.get("best_label_ar"))}</b> — خفض <b>{abs(s.get("best_delta_pct", 0)):.1f}%</b> · وفر تقديري <b>{s.get("best_savings_SAR", 0):,.0f} ريال/سنة</b> (COP={s.get("assumed_cop")} · تعرفة {s.get("tariff_sar_kwh")} ريال/kWh).</span>
        <span class="en">Best option: <b>{_esc(s.get("best_label_en"))}</b> — <b>{abs(s.get("best_delta_pct", 0)):.1f}%</b> reduction · Est. savings <b>{s.get("best_savings_SAR", 0):,.0f} SAR/yr</b> (COP={s.get("assumed_cop")}, tariff {s.get("tariff_sar_kwh")} SAR/kWh).</span>
      </p>
      <table><thead><tr>
        <th><span class="ar">السيناريو</span><span class="en">Scenario</span></th>
        <th><span class="ar">تدفئة (GJ)</span><span class="en">Heat (GJ)</span></th>
        <th><span class="ar">تبريد (GJ)</span><span class="en">Cool (GJ)</span></th>
        <th><span class="ar">التغير %</span><span class="en">Delta %</span></th>
        <th><span class="ar">ذروة التبريد (kW)</span><span class="en">Peak Cool (kW)</span></th>
        <th><span class="ar">الوفر (ريال/سنة)</span><span class="en">Est. Savings</span></th>
      </tr></thead><tbody>{''.join(rows)}</tbody></table>
    </section>
    '''


def _render_calibration_sections(records):
    blocks = []
    # 12-Month Utility Bill Calibration
    m_rec = next((r for r in reversed(records) if r['kind'] == 'monthly_cal'), None)
    if m_rec:
        s = m_rec['summary']
        m = s.get('metrics_12m', {})
        sel = s.get('selected_candidate', {})
        blocks.append(f'''
        <section class="card">
          <h2><span class="ar">معايرة الفواتير الشهرية (12 شهراً — معيار ASHRAE Guideline 14 الشهري)</span>
              <span class="en">12-Month Utility Bill Calibration (ASHRAE Guideline 14 Monthly)</span></h2>
          <div class="kpi-grid">
            <div class="kpi"><small>NMBE (±5%)</small><strong>{_fmt_pct(m.get("nmbe_pct"))}</strong>{_badge(m.get("nmbe_pass"), "مطابق", "Pass", "تجاوز", "Exceeds")}</div>
            <div class="kpi"><small>CV(RMSE) (≤15%)</small><strong>{_fmt_pct(m.get("cv_rmse_pct"))}</strong>{_badge(m.get("cv_rmse_pass"), "مطابق", "Pass", "تجاوز", "Exceeds")}</div>
            <div class="kpi"><small>Annual kWh / R²</small><strong>{m.get("observed_annual_kwh", 0):,.0f} kWh · R²={m.get("r2")}</strong></div>
            <div class="kpi"><small><span class="ar">النموذج المختار</span><span class="en">Selected Model</span></small><strong>COP {sel.get("cooling_cop")} · Base {sel.get("baseload_kwh_month", 0):,.0f} kWh/mo</strong></div>
          </div>
        </section>
        ''')
    # Single-CSV Hourly ASHRAE 14 Calibration
    a_rec = next((r for r in reversed(records) if r['kind'] == 'ashrae_cal'), None)
    if a_rec:
        s = a_rec['summary']
        cal = s.get('calibration_metrics', {})
        val = s.get('validation_metrics', {})
        wa = s.get('weather_alignment', {})
        wa_note = ''
        if wa.get('checked'):
            cls = 'c-warn' if wa.get('mismatch_warning') else 'c-ok'
            wa_note = f'<p class="callout {cls}"><span class="ar">{_esc(wa.get("message_ar"))}</span><span class="en">{_esc(wa.get("message_en"))}</span></p>'
        blocks.append(f'''
        <section class="card">
          <h2><span class="ar">المعايرة الساعية لملف CSV واحد (معيار ASHRAE Guideline 14 الساعي)</span>
              <span class="en">Single-CSV Hourly Calibration (ASHRAE Guideline 14 Hourly)</span></h2>
          <div class="kpi-grid">
            <div class="kpi"><small>Cal NMBE (±10%)</small><strong>{_fmt_pct(cal.get("nmbe_pct"))}</strong>{_badge(cal.get("nmbe_pass"), "مطابق", "Pass", "تجاوز", "Exceeds")}</div>
            <div class="kpi"><small>Cal CV(RMSE) (≤30%)</small><strong>{_fmt_pct(cal.get("cv_rmse_pct"))}</strong>{_badge(cal.get("cv_rmse_pass"), "مطابق", "Pass", "تجاوز", "Exceeds")}</div>
            <div class="kpi"><small>Val NMBE / CV(RMSE)</small><strong>{_fmt_pct(val.get("nmbe_pct"))} / {_fmt_pct(val.get("cv_rmse_pct"))}</strong>{_badge(val.get("ashrae_pass"), "مطابق ASHRAE 14", "ASHRAE 14 Pass", "غير مطابق", "Outside Limits")}</div>
            <div class="kpi"><small><span class="ar">ملف القياس</span><span class="en">CSV File</span></small><strong>{_esc(s.get("filename"))}</strong></div>
          </div>
          {wa_note}
        </section>
        ''')
    # P10A Reference Box Calibration
    c_rec = next((r for r in reversed(records) if r['kind'] == 'calibration'), None)
    if c_rec:
        s = c_rec['summary']
        fit, hold = s.get('fit', {}), s.get('holdout', {})
        blocks.append(f'''
        <section class="card">
          <h2><span class="ar">المعايرة المرجعية للصندوق الحراري</span>
              <span class="en">Reference Thermal-Mass Box Calibration</span></h2>
          <div class="kpi-grid">
            <div class="kpi"><small><span class="ar">الكثافة المختارة</span><span class="en">Selected Density</span></small><strong>{fit.get("selected_density_kg_m3")} kg/m³</strong></div>
            <div class="kpi"><small>Holdout RMSE</small><strong>{hold.get("rmse_W")} W</strong></div>
            <div class="kpi"><small>Holdout Bias</small><strong>{hold.get("bias_W")} W</strong></div>
          </div>
        </section>
        ''')
    return ''.join(blocks)


def _render_ai_section(ai_records):
    if not ai_records:
        return ''
    cards = []
    for item in ai_records:
        findings = ''.join(f'<li>{_esc(x)}</li>' for x in item.get('key_findings', []))
        recs = ''.join(f'<li>{_esc(x)}</li>' for x in item.get('recommendations', []))
        cards.append(f'''
        <div class="ai-sub">
          <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:.4rem">
            <strong>{_esc(item.get("job_id"))} · {_esc(item.get("kind"))}</strong>
            <span class="badge b-pass">{_esc(item.get("model"))}</span>
          </div>
          <p>{_esc(item.get("executive_summary"))}</p>
          <ul>{findings}</ul>
          <ol>{recs}</ol>
          <small style="color:var(--muted)">{_esc(item.get("limitations"))}</small>
        </div>
        ''')
    return f'''
    <section class="card">
      <h2><span class="ar">التفسير الهندسي والتوصيات الموثقة (Grounded AI Analysis)</span>
          <span class="en">Grounded Engineering Interpretation &amp; Recommendations</span></h2>
      {''.join(cards)}
    </section>
    '''


def _render_vv_certificate(records, package_dir, total_ep_runs, ep_ver='24.1.0'):
    import hashlib
    manifest_count = 0
    manifest_ok = False
    manifest_mismatches = 0
    manifest_checked = False
    ep_sha = 'unverified'
    runtime_prefixes = ('python/', 'web/', 'data/')
    if package_dir:
        pkg = Path(package_dir)
        mp = pkg / 'package_manifest.json'
        if mp.is_file():
            mfiles = _read_json(mp).get('files', {})
            # L-03: verify runtime files copied into Docker (python/, web/, data/) so deployment images pass honestly.
            runtime_files = {
                rel: digest for rel, digest in mfiles.items()
                if rel.replace('\\', '/').startswith(runtime_prefixes)
            }
            manifest_count = len(runtime_files)
            manifest_checked = manifest_count > 0
            for rel, expected_sha in runtime_files.items():
                fp = pkg / rel
                if not fp.is_file() or hashlib.sha256(fp.read_bytes()).hexdigest() != expected_sha:
                    manifest_mismatches += 1
            manifest_ok = manifest_checked and manifest_mismatches == 0
        ep_id = pkg / 'data/engine_identity.json'
        if ep_id.is_file():
            ep_sha = _read_json(ep_id).get('engine_sha256', '')[:16] + '…'

    # Compute actual Fatal/Severe counts across recorded jobs instead of hardcoding 0 (K-05, B-01).
    def _ec(ec_dict, k):
        return int(ec_dict.get(k, ec_dict.get(f'{k}_message_markers', 0)) or 0)

    tot_fatal = sum(_ec(r['summary'].get('error_counts') or {}, 'fatal') for r in records)
    tot_severe = sum(_ec(r['summary'].get('error_counts') or {}, 'severe') for r in records)
    ep_ok = (tot_fatal == 0 and tot_severe == 0)

    if manifest_checked and manifest_ok:
        m_ar = f'سلامة ملفات التشغيل البرمجية: تم التحقق فعلياً من بصمات SHA-256 لجميع الـ {manifest_count} ملفاً بنجاح (python/web/data).'
        m_en = f'Runtime package integrity verified: all {manifest_count} runtime manifest files (python/web/data) matched SHA-256 digests.'
    elif manifest_checked:
        m_ar = f'تنبيه سلامة الحزمة: يوجد {manifest_mismatches} ملفاً من أصل {manifest_count} معدّلاً أو مفقوداً لا يطابق package_manifest.json.'
        m_en = f'Package integrity notice: {manifest_mismatches} of {manifest_count} runtime manifest file(s) modified or missing.'
    else:
        m_ar = 'سلامة ملفات الحزمة: لم يُفحص تكامل بصمات الملفات (ملف package_manifest.json غير متاح).'
        m_en = 'Package integrity: not checked (package_manifest.json unavailable).'

    checks = [
        (ep_ok,
         f'محرك فيزيائي رسمي معتمد: U.S. DOE EnergyPlus {ep_ver} (بصمة المحرك {ep_sha}) · إجمالي العمليات المكتملة: {total_ep_runs} (Fatal={tot_fatal}, Severe={tot_severe}).',
         f'Official physics engine: U.S. DOE EnergyPlus {ep_ver} (engine SHA-256 {ep_sha}); {total_ep_runs} monitored runs completed (Fatal={tot_fatal}, Severe={tot_severe}).'),
        (manifest_ok, m_ar, m_en),
    ]
    mz_rec = next((r for r in reversed(records) if r['kind'] == 'multizone_gbxml'), None)
    if mz_rec:
        mz_m = mz_rec['summary'].get('model', {})
        mz_d = mz_m.get('diagnostics', {})
        mz_r = mz_rec['summary'].get('results', {})
        mz_eu = mz_r.get('hvac_end_uses') or {}
        if mz_eu.get('hvac_system') in ('packaged_vav', 'ptac_split'):
            max_uc = float(mz_eu.get('max_zone_unmet_cooling_hours', 0.0))
            max_uh = float(mz_eu.get('max_zone_unmet_heating_hours', 0.0))
            ok_mz = max_uc <= 300.0 and max_uh <= 300.0
            sys_lbl = 'Packaged VAV + Reheat' if mz_eu.get('hvac_system') == 'packaged_vav' else 'Split DX / PTAC'
            checks.append((ok_mz,
                           f'المحاكاة متعددة المناطق (Multi-Zone 3D · {sys_lbl}): {mz_r.get("total_zones", 0)} غرفة · {mz_d.get("coupled_interior_pairs", 0)} زوجاً مترابطاً · كهرباء HVAC فعلية {mz_eu.get("total_hvac_elec_kWh", 0):,.1f} kWh_e · أقصى ساعات عدم تلبية لغرفة = {max_uc:.1f} تبريد / {max_uh:.1f} تدفئة (حد ASHRAE 90.1 ≤ 300 h).',
                           f'Multi-Zone 3D {sys_lbl}: {mz_r.get("total_zones", 0)} zones · {mz_d.get("coupled_interior_pairs", 0)} coupled interior pairs · real HVAC electricity {mz_eu.get("total_hvac_elec_kWh", 0):,.1f} kWh_e · max zone unmet hours = {max_uc:.1f} cooling / {max_uh:.1f} heating (ASHRAE 90.1 limit ≤ 300 h).'))
        else:
            mz_ec = mz_rec['summary'].get('error_counts') or {}
            mz_fatal = _ec(mz_ec, 'fatal')
            mz_severe = _ec(mz_ec, 'severe')
            checks.append((mz_fatal == 0 and mz_severe == 0,
                           f'المحاكاة ثلاثية الأبعاد متعددة المناطق (Multi-Zone 3D): {mz_r.get("total_zones", 0)} غرفة · {mz_d.get("coupled_interior_pairs", 0)} زوجاً مترابطاً داخلياً · Fatal={mz_fatal}، Severe={mz_severe}.',
                           f'Multi-Zone 3D simulation: {mz_r.get("total_zones", 0)} thermal zones · {mz_d.get("coupled_interior_pairs", 0)} coupled interior pairs · Fatal={mz_fatal}, Severe={mz_severe}.'))
        mz_gv = mz_m.get('geometry_validation')
        if mz_gv:
            gchk = mz_gv.get('checks') or {}
            checks.append((mz_gv.get('status') == 'valid',
                           f'فحص هندسة BIM ثلاثية الأبعاد (Ladybug-Style Validator): الدرجة {mz_gv.get("score", 0)}/100 · تداخلات: {gchk.get("zone_overlaps", 0)} · أسطح غير مستوية: {gchk.get("non_planar_surfaces", 0)} · غرف مفتوحة: {gchk.get("unclosed_zones", 0)}.',
                           f'Pre-Flight 3D BIM Geometry Validator: Score {mz_gv.get("score", 0)}/100 · Overlaps: {gchk.get("zone_overlaps", 0)} · Non-Planar: {gchk.get("non_planar_surfaces", 0)} · Open Zones: {gchk.get("unclosed_zones", 0)}.'))
    b_rec = next((r for r in reversed(records) if r['kind'] == 'building'), None)
    if b_rec:
        ok = bool(b_rec['summary'].get('building', {}).get('passed'))
        checks.append((ok,
                       'التحقق التحليلي المغلق (Q = UA·ΔT − Q_int): مطابق للحل النظري ضمن هامش الدقة المعتمد.',
                       'Closed-form analytical verification (Q = UA·ΔT − Q_int): matched theoretical load within tolerance.'))
    c2_rec = next((r for r in reversed(records) if r['kind'] == 'chapter2'), None)
    if c2_rec:
        res_gj = float(c2_rec['summary'].get('annual_breakdown', {}).get('totals_GJ', {}).get('balance_residual_GJ', 0.0))
        c2_ann = c2_rec['summary'].get('annual', {})
        tot_gj = abs(float(c2_ann.get('cooling_GJ', 0.0))) + abs(float(c2_ann.get('heating_GJ', 0.0)))
        rel_pct = (100.0 * abs(res_gj) / tot_gj) if tot_gj > 1e-6 else 0.0
        ok = abs(res_gj) <= max(1.0, 0.015 * tot_gj)
        checks.append((ok,
                       f'حفظ الطاقة السنوي (8,760 ساعة): فائض الاتزان الحراري = {res_gj:+.4f} GJ ({rel_pct:.2f}% من الحمل السنوي؛ الحد ≤ 1.5%).',
                       f'Annual 8,760-hour energy conservation balance residual = {res_gj:+.4f} GJ ({rel_pct:.2f}% of annual load; limit ≤ 1.5%).'))
    h_rec = next((r for r in reversed(records) if r['kind'] == 'hvac'), None)
    if h_rec:
        vav_cp = (h_rec['summary'].get('systems', {}).get('packaged_vav') or {}).get('compliance', {})
        ok_hvac = bool(vav_cp.get('meets_both', True))
        u_c = vav_cp.get('annual_unmet_cooling_hours', 0)
        u_h = vav_cp.get('annual_unmet_heating_hours', 0)
        checks.append((ok_hvac,
                       f'مقارنة أنظمة التكييف الثلاثة (HVAC): اكتملت المحاكيات الثلاث؛ ساعات عدم تلبية Packaged VAV = {u_c} تبريد / {u_h} تدفئة.',
                       f'3-System HVAC comparison completed; Packaged VAV unmet hours = {u_c} cooling / {u_h} heating.'))
    w_rec = next((r for r in reversed(records) if r['kind'] == 'whatif'), None)
    if w_rec:
        n_scen = len(w_rec['summary'].get('rows') or [])
        checks.append((n_scen >= 2,
                       f'مختبر «ماذا لو؟» لتحسين الكفاءة: اكتمل {n_scen} سيناريوهات EnergyPlus مستقلة مع مقارنة التوفير بالـ GJ والريال.',
                       f'What-If parametric retrofit lab: {n_scen} independent EnergyPlus scenarios completed and compared.'))
    m_rec = next((r for r in reversed(records) if r['kind'] == 'monthly_cal'), None)
    if m_rec:
        m = m_rec['summary'].get('metrics_12m', {})
        checks.append((bool(m.get('ashrae_pass')),
                       f'معايرة الفواتير الشهرية (ASHRAE 14: ±5% / ≤15%): NMBE={_fmt_pct(m.get("nmbe_pct"))}, CV(RMSE)={_fmt_pct(m.get("cv_rmse_pct"))}.',
                       f'Monthly bill calibration (ASHRAE 14: ±5% / ≤15%): NMBE={_fmt_pct(m.get("nmbe_pct"))}, CV(RMSE)={_fmt_pct(m.get("cv_rmse_pct"))}.'))
    a_rec = next((r for r in reversed(records) if r['kind'] == 'ashrae_cal'), None)
    if a_rec:
        v = a_rec['summary'].get('validation_metrics', {})
        checks.append((bool(v.get('ashrae_pass')),
                       f'المعايرة الساعية (ASHRAE 14: ±10% / ≤30% على التحقق): NMBE={_fmt_pct(v.get("nmbe_pct"))}, CV(RMSE)={_fmt_pct(v.get("cv_rmse_pct"))}.',
                       f'Hourly calibration (ASHRAE 14: ±10% / ≤30% on validation): NMBE={_fmt_pct(v.get("nmbe_pct"))}, CV(RMSE)={_fmt_pct(v.get("cv_rmse_pct"))}.'))
    bm_rec = next((r for r in reversed(records) if r['kind'] == 'ashrae140_benchmark'), None)
    if bm_rec:
        bs = bm_rec['summary']
        checks.append((bool(bs.get('overall_pass')),
                       f'اختبارات المصادقة المعيارية ANSI/ASHRAE Standard 140 (BESTEST Case 600 / 900 / 600FF + تكافؤ Multi-Zone 3D): اجتياز {bs.get("passed_checks", 0)}/{bs.get("total_checks", 0)}.',
                       f'ANSI/ASHRAE Standard 140 (BESTEST Case 600 / 900 / 600FF + Multi-Zone 3D parity): passed {bs.get("passed_checks", 0)}/{bs.get("total_checks", 0)} published checks.'))

    rows = ''.join(
        f'<tr><td>{_badge(ok, "متحقق", "Verified", "تنبيه/خارج الحد", "Notice / Outside")}</td>'
        f'<td><span class="ar">{_esc(ar)}</span><span class="en">{_esc(en)}</span></td></tr>'
        for ok, ar, en in checks
    )
    return f'''
    <section class="card cert">
      <h2><span class="ar">تقرير التحقق وإمكانية إعادة الإنتاج (Verification Report)</span>
          <span class="en">Engineering Verification &amp; Reproducibility Report</span></h2>
      <table><tbody>{rows}</tbody></table>
      <p style="margin-top:.65rem;font-size:.9rem;color:var(--muted)">
        <span class="ar"><b>إعادة الإنتاج وحدود التحقق:</b> تُحفظ ملفات <code>model.idf</code> و<code>weather.epw</code> و<code>eplusout.err</code> و<code>manifest.json</code> داخل حزمة إعادة الإنتاج (<code>repro_*.zip</code>) بحيث يمكن إعادة تشغيل النموذج على جهاز آخر والحصول على نتائج مطابقة بشرط استخدام نفس إصدار EnergyPlus ونفس ملف الطقس. <b>ملاحظة مهمة:</b> اجتياز اختبارات ASHRAE 140 (BESTEST) يتحقق من سلامة المنصة والمحرك فقط، ولا يثبت صحة مدخلات أو افتراضات نموذج الطالب؛ كما أن طقس TMYx القياسي للمقارنة التصميمية لا يغني عن بيانات عداد حقيقي وطقس السنة الفعلية (AMY).</span>
        <span class="en"><b>Reproducibility &amp; Verification Scope:</b> The Reproducibility Bundle (<code>repro_*.zip</code>) preserves <code>model.idf</code>, <code>weather.epw</code>, <code>eplusout.err</code>, and <code>manifest.json</code> so another reviewer can replay the simulation and reproduce the outputs provided the same EnergyPlus version and the same weather file are used. <b>Important scope note:</b> Passing ANSI/ASHRAE Standard 140 (BESTEST) verifies the platform workflow only and does not prove the correctness of the student's building inputs or assumptions; TMYx simulations represent design-basis comparisons rather than metered AMY calibration.</span>
      </p>
    </section>
    '''


def _render_multizone_section(records):
    mz_recs = [r for r in records if r['kind'] == 'multizone_gbxml']
    if not mz_recs:
        return ''
    s = mz_recs[-1]['summary']
    m = s.get('model', {})
    r = s.get('results', {})
    d = m.get('diagnostics', {})
    rows = []
    for z in (r.get('zones') or [])[:15]:
        pk = f"{z['peak_cooling_kW']:.2f}" if z.get('peak_cooling_kW') is not None else '—'
        rows.append(
            f'<tr><td>#{z["hotspot_rank"]}</td><td>{_esc(z["display_name"])} ({_esc(z["storey_name"])})</td>'
            f'<td>{z["area_m2"]:.1f}</td><td>{z["cooling_kWh"]:,.1f}</td><td>{z["heating_kWh"]:,.1f}</td>'
            f'<td><b>{z["thermal_eui_kWh_m2"]:.1f}</b></td><td>{pk}</td></tr>'
        )
    vzones = m.get('viewer_zones') or []
    eui_map = {z['space_id']: z['thermal_eui_kWh_m2'] for z in (r.get('zones') or []) if 'space_id' in z}
    geo_html = ''
    if vzones:
        s3d = render_multizone_3d_svg(vzones, explode=False, zone_values=eui_map or None, value_unit='kWh/m²')
        sexp = render_multizone_3d_svg(vzones, explode=(m.get('storeys_count', 1) > 1), zone_values=eui_map or None, value_unit='kWh/m²')
        geo_html = (
            '<div style="display:grid;gap:.8rem;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));justify-items:center;margin:.7rem 0">'
            f'{s3d}{sexp}</div>'
        )
    mz_bd = r.get('annual_breakdown') or {}
    mz_comps = mz_bd.get('loss_components') or []
    mz_bd_html = ''
    if mz_comps:
        max_gj = max([c['loss_GJ'] for c in mz_comps] + [0.01])
        bd_rows = []
        for c in mz_comps:
            pct_w = max(2.0, (c['loss_GJ'] / max_gj) * 100.0)
            bd_rows.append(
                f'<div class="bar-row"><span>{_driver_html(c["key"])}</span>'
                f'<div class="bar-track"><div class="bar-fill" style="width:{pct_w:.1f}%"></div></div>'
                f'<b><bdi>{c["loss_GJ"]:.2f} GJ ({c["share_pct"]:.1f}%)</bdi></b></div>'
            )
        mz_bd_html = (
            '<h3><span class="ar">تفصيل مصادر الطاقة عبر جميع الغرف (Multi-Zone Energy Breakdown)</span>'
            '<span class="en">Whole-Building Multi-Zone Energy Drivers</span></h3>'
            f'<div style="margin:.4rem 0 .85rem">{"".join(bd_rows)}</div>'
        )
    mz_eu = r.get('hvac_end_uses') or {}
    vav_html = ''
    if mz_eu.get('hvac_system') == 'packaged_vav':
        eff_cop = f"{mz_eu['effective_system_cop']:.2f}" if mz_eu.get('effective_system_cop') is not None else '—'
        vav_html = f'''
        <p class="callout c-ok">
          <span class="ar"><b>نظام تكييف مركزي حقيقي (Packaged VAV + Electric Reheat):</b> تبريد DX <b>{mz_eu.get("dx_cooling_elec_kWh", 0):,.1f} kWh_e</b> · مروحة VAV <b>{mz_eu.get("supply_fan_elec_kWh", 0):,.1f} kWh_e</b> · إعادة تسخين طرفية <b>{mz_eu.get("vav_reheat_elec_kWh", 0):,.1f} kWh_e</b> · معامل الأداء الفعلي <b>COP = {eff_cop}</b> · أقصى ساعات عدم تلبية لغرفة <b>{mz_eu.get("max_zone_unmet_cooling_hours", 0):.1f} تبريد / {mz_eu.get("max_zone_unmet_heating_hours", 0):.1f} تدفئة</b>.</span>
          <span class="en"><b>Central Packaged VAV + Electric Reheat (Real EnergyPlus Metering):</b> DX Cooling <b>{mz_eu.get("dx_cooling_elec_kWh", 0):,.1f} kWh_e</b> · VAV Supply Fan <b>{mz_eu.get("supply_fan_elec_kWh", 0):,.1f} kWh_e</b> · VAV Reheat <b>{mz_eu.get("vav_reheat_elec_kWh", 0):,.1f} kWh_e</b> · Effective System COP <b>{eff_cop}</b> · Max zone unmet hours <b>{mz_eu.get("max_zone_unmet_cooling_hours", 0):.1f} cool / {mz_eu.get("max_zone_unmet_heating_hours", 0):.1f} heat</b>.</span>
        </p>'''
    elif mz_eu.get('hvac_system') == 'ptac_split':
        eff_cop = f"{mz_eu['effective_system_cop']:.2f}" if mz_eu.get('effective_system_cop') is not None else '—'
        vav_html = f'''
        <p class="callout c-ok">
          <span class="ar"><b>تكييف سبليت مستقل لكل غرفة (Split DX / PTAC):</b> ضواغط DX <b>{mz_eu.get("dx_cooling_elec_kWh", 0):,.1f} kWh_e</b> · مراوح متقطعة <b>{mz_eu.get("supply_fan_elec_kWh", 0):,.1f} kWh_e</b> · تدفئة كهربائية <b>{mz_eu.get("central_heating_elec_kWh", 0):,.1f} kWh_e</b> · معامل الأداء الفعلي <b>COP = {eff_cop}</b> · أقصى ساعات عدم تلبية لغرفة <b>{mz_eu.get("max_zone_unmet_cooling_hours", 0):.1f} تبريد / {mz_eu.get("max_zone_unmet_heating_hours", 0):.1f} تدفئة</b>.</span>
          <span class="en"><b>Per-Room Split DX / PTAC (Real EnergyPlus Metering):</b> DX Cooling <b>{mz_eu.get("dx_cooling_elec_kWh", 0):,.1f} kWh_e</b> · Cycling Fans <b>{mz_eu.get("supply_fan_elec_kWh", 0):,.1f} kWh_e</b> · Electric Heating <b>{mz_eu.get("central_heating_elec_kWh", 0):,.1f} kWh_e</b> · Effective System COP <b>{eff_cop}</b> · Max zone unmet hours <b>{mz_eu.get("max_zone_unmet_cooling_hours", 0):.1f} cool / {mz_eu.get("max_zone_unmet_heating_hours", 0):.1f} heat</b>.</span>
        </p>'''
    elec_lbl_ar = 'كهرباء التكييف الفعلية (VAV)' if mz_eu.get('hvac_system') == 'packaged_vav' else ('كهرباء التكييف الفعلية (Split DX)' if mz_eu.get('hvac_system') == 'ptac_split' else 'الكهرباء والتكلفة التقديرية')
    elec_lbl_en = 'Real HVAC Electricity (VAV)' if mz_eu.get('hvac_system') == 'packaged_vav' else ('Real HVAC Electricity (Split DX)' if mz_eu.get('hvac_system') == 'ptac_split' else 'Est. HVAC Electricity')
    carpet_svg = render_ladybug_carpet_svg(r.get('hourly_carpet_12x24'))
    carpet_html = f'<div style="margin:.7rem 0">{carpet_svg}</div>' if carpet_svg else ''
    return f'''
    <section class="card">
      <h2><span class="ar">المحاكاة ثلاثية الأبعاد متعددة المناطق (Multi-Zone 3D → EnergyPlus)</span>
          <span class="en">Multi-Zone 3D Building → EnergyPlus Simulation</span></h2>
      <div class="kpi-grid">
        <div class="kpi"><small><span class="ar">عدد الغرف / الطوابق</span><span class="en">Zones &amp; Storeys</span></small><strong><span class="ar">{r.get("total_zones", 0)} غرفة · {m.get("storeys_count", 1)} طابق</span><span class="en">{r.get("total_zones", 0)} Zones · {m.get("storeys_count", 1)}F</span></strong><small>{_esc(m.get("building_name", ""))}</small></div>
        <div class="kpi"><small><span class="ar">المساحة الإجمالية</span><span class="en">Total Floor Area</span></small><strong><bdi>{r.get("total_floor_area_m2", 0):,.1f} m²</bdi></strong><small><span class="ar">{d.get("coupled_interior_pairs", 0)} زوجاً مترابطاً داخلياً</span><span class="en">{d.get("coupled_interior_pairs", 0)} coupled interior pairs</span></small></div>
        <div class="kpi"><small><span class="ar">حمل التبريد الحراري</span><span class="en">Thermal Cooling Load</span></small><strong><bdi>{r.get("annual_cooling_kWh", 0):,.1f} kWh_th</bdi></strong><small><bdi>{r.get("annual_cooling_GJ", 0):.2f} GJ</bdi></small></div>
        <div class="kpi"><small><span class="ar">{elec_lbl_ar}</span><span class="en">{elec_lbl_en}</span></small><strong><bdi>{r.get("estimated_hvac_elec_kWh", 0):,.1f} kWh_e</bdi></strong><small><span class="ar"><bdi>{r.get("estimated_hvac_cost_SAR", 0):,.0f}</bdi> ريال/سنة · EUI {r.get("thermal_eui_kWh_m2", 0):.1f}</span><span class="en">{r.get("estimated_hvac_cost_SAR", 0):,.0f} SAR/yr · EUI {r.get("thermal_eui_kWh_m2", 0):.1f}</span></small></div>
      </div>
      {vav_html}
      {geo_html}
      {carpet_html}
      {mz_bd_html}
      <table>
        <thead><tr>
          <th>#</th>
          <th><span class="ar">الغرفة / الطابق</span><span class="en">Zone / Storey</span></th>
          <th>m²</th>
          <th><span class="ar">التبريد (kWh_th)</span><span class="en">Cooling (kWh_th)</span></th>
          <th><span class="ar">التدفئة (kWh_th)</span><span class="en">Heating (kWh_th)</span></th>
          <th>EUI (kWh_th/m²)</th>
          <th><span class="ar">ذروة التبريد (kW)</span><span class="en">Peak Cool (kW)</span></th>
        </tr></thead>
        <tbody>{"".join(rows)}</tbody>
      </table>
    </section>'''


def _render_silent_checks_section(review_dir, records):
    """Render bilingual Silent Error Checks (S01-S11) from completed jobs, incl. unavailable checks (J-01)."""
    blocks = []
    for rec in records:
        sc_path = Path(review_dir) / 'jobs' / rec['id'] / 'silent_checks.json'
        if not sc_path.is_file():
            continue
        sc = _read_json(sc_path)
        checks = sc.get('checks') or []
        if not checks:
            continue
        status_badges = {
            'confirmed_error': ('b-fail', 'خطأ مؤكد', 'Confirmed Error'),
            'needs_review': ('b-fail', 'يحتاج مراجعتك', 'Needs Review'),
            'check_unavailable': ('', 'تعذّر الفحص', 'Unavailable'),
            'no_issue_found': ('b-pass', 'لم تُرصد مشكلة', 'No Issue Found'),
        }
        rows = []
        for c in checks:
            bcls, bar, ben = status_badges.get(c.get('status'), ('', 'غير معروف', 'Unknown'))
            style = ' style="background:#e2e8f0;color:#334155"' if not bcls else ''
            rows.append(
                f'<tr><td><b>{_esc(c.get("id"))}</b></td>'
                f'<td><span class="ar">{_esc(c.get("title_ar"))}</span><span class="en">{_esc(c.get("title_en"))}</span></td>'
                f'<td><span class="badge {bcls}"{style}><span class="ar">{bar}</span><span class="en">{ben}</span></span></td>'
                f'<td><span class="ar">{_esc(c.get("message_ar"))}</span><span class="en">{_esc(c.get("message_en"))}</span></td></tr>'
            )
        callout_cls = 'c-ok' if sc.get('overall_status') == 'no_issue_found' else 'c-warn'
        blocks.append(f'''
        <div class="ai-sub">
          <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:.4rem">
            <strong>{_esc(rec["id"])} · {_esc(rec["kind"])}</strong>
            <small>
              <span class="ar">أخطاء مؤكدة: {sc.get("confirmed_error_count", 0)} · يحتاج مراجعة: {sc.get("needs_review_count", 0)} · تعذّر: {sc.get("check_unavailable_count", 0)}</span>
              <span class="en">Confirmed: {sc.get("confirmed_error_count", 0)} · Review: {sc.get("needs_review_count", 0)} · Unavailable: {sc.get("check_unavailable_count", 0)}</span>
            </small>
          </div>
          <div class="callout {callout_cls}">
            <span class="ar">{_esc(sc.get("summary_ar"))}</span>
            <span class="en">{_esc(sc.get("summary_en"))}</span>
          </div>
          <table>
            <thead><tr>
              <th>ID</th>
              <th><span class="ar">الفحص</span><span class="en">Check</span></th>
              <th><span class="ar">الحالة</span><span class="en">Status</span></th>
              <th><span class="ar">التفاصيل</span><span class="en">Details</span></th>
            </tr></thead>
            <tbody>{''.join(rows)}</tbody>
          </table>
        </div>
        ''')
    if not blocks:
        return ''
    return f'''
    <section class="card">
      <h2><span class="ar">فحوصات الأخطاء الصامتة (S01–S11)</span>
          <span class="en">Silent Error Checks (S01–S11)</span></h2>
      {''.join(blocks)}
    </section>
    '''


def generate_project_report(review_dir, package_dir, snapshot):
    """Compile all completed session jobs into review_dir/project_report.html."""
    records = _load_session_jobs(review_dir, snapshot)
    require(len(records) >= 1, 'Run at least one simulation before generating the unified project report.')
    ai_records = _load_ai_interpretations(review_dir)
    total_ep = sum(int(r['meta'].get('engine_processes_started', 0)) for r in records)
    weather_name = (snapshot.get('weather_active') or {}).get('display_name', 'TMYx Weather')
    weather_ar, weather_en = _weather_ar_en(weather_name)
    ep_ver = _detected_ep_version(package_dir, snapshot)
    now_str = dt.datetime.now().strftime('%Y-%m-%d %H:%M')

    body_sections = ''.join([
        _render_building_and_sbc(records),
        _render_steady_building(records),
        _render_multizone_section(records),
        _render_annual_section(records),
        _render_hvac_section(records),
        _render_whatif_section(records),
        _render_calibration_sections(records),
        _render_silent_checks_section(review_dir, records),
        _render_ai_section(ai_records),
        _render_vv_certificate(records, package_dir, total_ep, ep_ver=ep_ver),
    ])

    doc = f'''<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Campus Energy Copilot — Unified Engineering Project Report</title>
<style>
:root {{ --bg:#f4f7f5; --card:#fff; --ink:#152b2c; --muted:#4b605c; --accent:#0d5a50; --line:#d5e2db; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:1.25rem; background:var(--bg); color:var(--ink); font:15px/1.6 "Segoe UI",Tahoma,sans-serif; }}
.wrap {{ max-width:1060px; margin:0 auto; display:grid; gap:1rem; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:1.15rem 1.3rem; }}
.cover {{ background:linear-gradient(135deg,#0d5a50 0%,#147a6c 100%); color:#fff; border:none; }}
.cover h1 {{ color:#fff; margin:0 0 .3rem; font-size:1.45rem; }}
.cover small {{ color:#e2f3ee; display:block; }}
.top {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-start; gap:.8rem; }}
h2 {{ margin:0 0 .55rem; color:var(--accent); font-size:1.1rem; border-bottom:2px solid #e6f0eb; padding-bottom:.3rem; }}
h3 {{ margin:.85rem 0 .35rem; color:var(--ink); font-size:.98rem; }}
.btns {{ display:flex; gap:.5rem; flex-wrap:wrap; }}
button {{ font:inherit; padding:.42rem .85rem; border-radius:8px; border:1px solid #fff; background:rgba(255,255,255,.16); color:#fff; cursor:pointer; font-weight:600; }}
button.primary {{ background:#fff; color:#0d5a50; }}
.kpi-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(195px,1fr)); gap:.7rem; margin-top:.55rem; }}
.kpi {{ background:#f1f7f4; border:1px solid var(--line); border-radius:10px; padding:.7rem .85rem; }}
.kpi small {{ display:block; color:var(--muted); font-size:.82rem; }}
.kpi strong {{ display:block; font-size:1.08rem; margin:.15rem 0; }}
.badge {{ display:inline-block; padding:.14rem .55rem; border-radius:999px; font-size:.8rem; font-weight:700; white-space:nowrap; }}
.b-pass {{ background:#dcfce7; color:#166534; }}
.b-fail {{ background:#fee2e2; color:#991b1b; }}
.callout {{ padding:.7rem .95rem; border-radius:8px; margin:.5rem 0; font-weight:500; }}
.c-ok {{ background:#ecfdf5; border-inline-start:4px solid #0d5a50; color:#065f46; }}
.c-warn {{ background:#fff7ed; border-inline-start:4px solid #d97706; color:#9a3412; }}
table {{ width:100%; border-collapse:collapse; font-size:.9rem; margin-top:.45rem; font-variant-numeric:tabular-nums; }}
th,td {{ border-bottom:1px solid var(--line); padding:.45rem .55rem; text-align:start; }}
th {{ background:#eef5f0; color:var(--accent); }}
.bar-row {{ display:grid; grid-template-columns:11rem 1fr 8.5rem; align-items:center; gap:.6rem; margin:.35rem 0; font-size:.9rem; }}
.bar-track {{ height:12px; background:#e7f0eb; border-radius:999px; overflow:hidden; }}
.bar-fill {{ height:100%; background:#0d5a50; border-radius:999px; }}
.ai-sub {{ background:#f7faf8; border:1px solid var(--line); border-radius:10px; padding:.8rem .95rem; margin-top:.65rem; }}
.cert {{ border:2px solid #0d5a50; }}
html[lang="ar"] .en {{ display:none; }}
html[lang="en"] .ar {{ display:none; }}
@media print {{ .no-print {{ display:none !important; }} body {{ background:#fff; padding:0; }} .card {{ break-inside:avoid; box-shadow:none; }} .cover {{ -webkit-print-color-adjust:exact; print-color-adjust:exact; }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card cover">
    <div class="top">
      <div>
        <h1><span class="ar">التقرير الهندسي الشامل لمحاكاة ومعايرة طاقة المبنى</span><span class="en">Unified Building Energy Simulation &amp; Calibration Report</span></h1>
        <small>
          <span class="ar">Campus Energy Copilot · محرك EnergyPlus {ep_ver} · الطقس النشط: <b>{_esc(weather_ar)}</b> · التشغيلات المكتملة: <b>{len(records)}</b> ({total_ep} عملية EnergyPlus) · تاريخ التوليد: {now_str}</span>
          <span class="en">Campus Energy Copilot · Engine: EnergyPlus {ep_ver} · Active Weather: <b>{_esc(weather_en)}</b> · Completed Workflows: <b>{len(records)}</b> ({total_ep} EnergyPlus runs) · Generated: {now_str}</span>
        </small>
      </div>
      <div class="btns no-print">
        <button id="toggle-lang" type="button"><span class="ar">English</span><span class="en">العربية</span></button>
        <button id="btn-print" type="button" class="primary"><span class="ar">طباعة / حفظ PDF</span><span class="en">Print / Save PDF</span></button>
      </div>
    </div>
  </div>
  {body_sections}
  <footer class="card" style="border-top:2px solid #0d5a50;text-align:center;font-size:.86rem;color:var(--muted)">
    <span class="ar">أُصدر هذا التقرير الهندسي بواسطة Campus Energy Copilot · محرك U.S. DOE EnergyPlus</span>
    <span class="en">Generated by Campus Energy Copilot · U.S. DOE EnergyPlus Physics Engine</span>
  </footer>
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
document.getElementById('btn-print').addEventListener('click', () => window.print());
document.getElementById('toggle-lang').addEventListener('click', () => {{
  setReportLang(document.documentElement.lang === 'ar' ? 'en' : 'ar');
}});
</script>
</body>
</html>
'''
    out_path = Path(review_dir) / 'project_report.html'
    out_path.write_text(doc, encoding='utf-8')
    return {
        'ready': True,
        'filename': 'Campus_Energy_Project_Report.html',
        'jobs_included': len(records),
        'ai_sections_included': len(ai_records),
        'engine_processes_total': total_ep,
        'bytes': len(doc.encode('utf-8')),
    }

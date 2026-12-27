"""12-Month Electricity Utility Bill Calibration Engine (ASHRAE Guideline 14 Monthly).

Runs 5 real full-year (8,760 h) EnergyPlus 24.1.0 physical envelope/infiltration
candidates on the student's active building (including floors, operating schedule,
4-facade windows, overhangs, and active Saudi/custom EPW weather), evaluates a
discrete Cooling COP grid (2.2..4.0) with transparent non-HVAC baseload accounting,
computes official ASHRAE Guideline 14 Monthly metrics (|NMBE| <= 5%, CV(RMSE) <= 15%),
and exports a bilingual interactive HTML report, comparison CSV, and audit JSON.
"""

import csv
import html
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time

from building_profiles import evaluate_sbc_compliance
from chapter2_lab import IDEAL, LAB_LIMITS, ZONE, generate_lab_idf, validate_lab_spec
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from simulate_box import LOGS, read
from weather_epw import default_ottawa_weather
from runtime_resources import platform_resources, verify_engine_paths

MONTHLY_NMBE_LIMIT_PCT = 5.0
MONTHLY_CVRMSE_LIMIT_PCT = 15.0
COP_GRID = (2.0, 2.4, 2.8, 3.2, 3.6, 4.0, 4.5)
# OtherEquipment in the area-equivalent envelope model bundles human metabolic heat
# with electric plug loads; only the electrical plug fraction appears on the utility meter.
PLUG_ELECTRIC_FRACTION = 0.50

MONTH_NAMES_EN = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
MONTH_NAMES_AR = ('يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر', 'ديسمبر')


def monthly_ashrae_metrics(observed, simulated):
    """Compute official ASHRAE Guideline 14 monthly metrics (|NMBE| <= 5%, CV(RMSE) <= 15%)."""
    n = len(observed)
    if n < 2 or len(simulated) != n:
        return {
            'n': n, 'observed_annual_kwh': 0.0, 'simulated_annual_kwh': 0.0,
            'observed_mean_kwh': 0.0, 'simulated_mean_kwh': 0.0,
            'rmse_kwh': 0.0, 'mae_kwh': 0.0, 'nmbe_pct': None, 'cv_rmse_pct': None,
            'r2': None, 'nmbe_pass': False, 'cv_rmse_pass': False, 'ashrae_pass': False,
        }
    obs_sum = sum(observed)
    sim_sum = sum(simulated)
    obs_mean = obs_sum / n
    sim_mean = sim_sum / n
    diffs = [y - yhat for y, yhat in zip(observed, simulated)]
    sq_sum = sum(d * d for d in diffs)
    rmse = math.sqrt(sq_sum / n)
    mae = sum(abs(d) for d in diffs) / n

    ss_tot = sum((y - obs_mean) ** 2 for y in observed)
    r2 = (1.0 - sq_sum / ss_tot) if ss_tot > 1e-9 else None

    if abs(obs_mean) > 1e-9:
        nmbe_pct = (sum(diffs) / ((n - 1) * obs_mean)) * 100.0
        cv_rmse_pct = (math.sqrt(sq_sum / (n - 1)) / abs(obs_mean)) * 100.0
        nmbe_pass = abs(nmbe_pct) <= MONTHLY_NMBE_LIMIT_PCT
        cv_rmse_pass = cv_rmse_pct <= MONTHLY_CVRMSE_LIMIT_PCT
        ashrae_pass = nmbe_pass and cv_rmse_pass
    else:
        nmbe_pct = cv_rmse_pct = None
        nmbe_pass = cv_rmse_pass = ashrae_pass = False

    return {
        'n': n,
        'observed_annual_kwh': round(obs_sum, 2),
        'simulated_annual_kwh': round(sim_sum, 2),
        'observed_mean_kwh': round(obs_mean, 2),
        'simulated_mean_kwh': round(sim_mean, 2),
        'rmse_kwh': round(rmse, 2),
        'mae_kwh': round(mae, 2),
        'nmbe_pct': round(nmbe_pct, 2) if nmbe_pct is not None else None,
        'cv_rmse_pct': round(cv_rmse_pct, 2) if cv_rmse_pct is not None else None,
        'r2': round(r2, 4) if r2 is not None else None,
        'nmbe_pass': nmbe_pass,
        'cv_rmse_pass': cv_rmse_pass,
        'ashrae_pass': ashrae_pass,
    }


def validate_monthly_request(payload):
    """Validate 12-month utility bill calibration request payload."""
    require(isinstance(payload, dict), 'Provide a monthly bill calibration request object.')
    allowed = {
        'monthly_kwh', 'base_spec', 'heating_efficiency',
        'tariff_sar_kwh', 'baseload_kwh_month', 'auto_fit_baseload',
    }
    extra = set(payload) - allowed
    require(not extra, f'Unsupported fields: {", ".join(sorted(extra))}.')

    bills = payload.get('monthly_kwh')
    require(isinstance(bills, list) and len(bills) == 12,
            'Provide exactly 12 monthly electricity values (Jan–Dec) in kWh.')
    cleaned_bills = []
    for idx, val in enumerate(bills, start=1):
        require(type(val) in (int, float) and math.isfinite(val) and 0.0 <= val <= 5_000_000.0,
                f'Month {idx} kWh must be a finite number between 0 and 5,000,000.')
        cleaned_bills.append(float(val))
    require(sum(cleaned_bills) > 0.0, 'Total annual electricity bill must be greater than 0 kWh.')

    base_in = payload.get('base_spec') or {}
    require(isinstance(base_in, dict), 'base_spec must be an object.')
    base_clean = {
        'preset': 'custom',
        'envelope_type': 'custom',
        **base_in,
        'zones': 1,
        'timesteps_per_hour': 2,
    }
    base_spec = validate_lab_spec(base_clean)

    heating_eff = payload.get('heating_efficiency', 0.96)
    tariff = payload.get('tariff_sar_kwh', 0.18)
    baseload = payload.get('baseload_kwh_month', 0.0)
    auto_base = bool(payload.get('auto_fit_baseload', True))

    require(type(heating_eff) in (int, float) and math.isfinite(heating_eff) and 0.5 <= heating_eff <= 5.0,
            'heating_efficiency must be in [0.5, 5.0].')
    require(type(tariff) in (int, float) and math.isfinite(tariff) and 0.01 <= tariff <= 5.0,
            'tariff_sar_kwh must be in [0.01, 5.0].')
    require(type(baseload) in (int, float) and math.isfinite(baseload) and 0.0 <= baseload <= 500_000.0,
            'baseload_kwh_month must be in [0, 500,000].')

    return {
        'monthly_kwh': cleaned_bills,
        'base_spec': base_spec,
        'heating_efficiency': float(heating_eff),
        'tariff_sar_kwh': float(tariff),
        'baseload_kwh_month': float(baseload),
        'auto_fit_baseload': auto_base,
    }


def _build_envelope_candidates(base_spec):
    """Build 5 physical EnergyPlus building envelope/infiltration candidates."""
    w_r = base_spec['wall_R_m2K_W']
    r_r = base_spec['roof_R_m2K_W']
    f_r = base_spec['floor_R_m2K_W']
    inf0 = base_spec['infiltration_ach']

    def clamp(val, key):
        lo, hi = LAB_LIMITS[key]
        return round(min(hi, max(lo, val)), 4)

    tiers = (
        ('env_1', 0.55, max(0.45, inf0 * 2.0), 'عزل منخفض / تسرب مرتفع', 'Low Insulation / Leaky'),
        ('env_2', 0.75, max(0.25, inf0 * 1.4), 'عزل متوسط-منخفض', 'Below-Baseline Envelope'),
        ('env_3', 1.00, inf0, 'غلاف مبناك الحالي (الأساس)', 'Your Current Envelope (Baseline)'),
        ('env_4', 1.35, max(0.08, inf0 * 0.7), 'عزل معزّز / محكم', 'Enhanced Insulation / Tight'),
        ('env_5', 1.75, max(0.05, inf0 * 0.5), 'عزل عالٍ جداً / محكم جداً', 'High-Performance Envelope'),
    )
    out = []
    for cid, mult, ach_raw, ar_lbl, en_lbl in tiers:
        ach = clamp(ach_raw, 'infiltration_ach')
        sp = validate_lab_spec({
            **base_spec,
            'envelope_type': 'custom',
            'wall_R_m2K_W': clamp(w_r * mult, 'wall_R_m2K_W'),
            'roof_R_m2K_W': clamp(r_r * mult, 'roof_R_m2K_W'),
            'floor_R_m2K_W': clamp(f_r * mult, 'floor_R_m2K_W'),
            'infiltration_ach': ach,
        })
        out.append({
            'id': cid,
            'r_multiplier': mult,
            'infiltration_ach': ach,
            'label_ar': f'{ar_lbl} (R×{mult:.2f} · تسرب {ach:.2f})',
            'label_en': f'{en_lbl} (R×{mult:.2f}, {ach:.2f} ach)',
            'spec': sp,
        })
    return out


def _extract_monthly_energy_kwh(sql_path, cfg, spec):
    """Aggregate Jan..Dec heating, cooling, and internal equipment+lighting kWh from EnergyPlus SQL."""
    require(sql_path.is_file() and sql_path.stat().st_size <= cfg['sql_max_bytes'], 'Missing or oversized SQL.')
    con = sqlite3.connect(sql_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    deadline = time.monotonic() + cfg['query_timeout_seconds']
    try:
        con.execute('PRAGMA query_only=ON')
        con.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        dictionary = con.execute(
            'SELECT ReportDataDictionaryIndex, Name, KeyValue, Units, ReportingFrequency FROM ReportDataDictionary'
        ).fetchall()

        def monthly_sum_kwh(var_name, key_value, optional=False):
            matches = [
                r for r in dictionary
                if r[1] == var_name and r[2].upper() == key_value.upper()
                and r[3] == 'J' and r[4].strip().lower() == 'hourly'
            ]
            if not matches and optional:
                return [0.0] * 12
            require(len(matches) == 1, f'Missing SQL stream: {key_value} | {var_name}')
            rows = con.execute(
                'SELECT t.Month, SUM(r.Value) FROM ReportData r '
                'JOIN "Time" t USING(TimeIndex) JOIN EnvironmentPeriods e USING(EnvironmentPeriodIndex) '
                'WHERE r.ReportDataDictionaryIndex=? AND e.EnvironmentType=3 '
                'AND (t.WarmupFlag IS NULL OR t.WarmupFlag=0) GROUP BY t.Month ORDER BY t.Month',
                (matches[0][0],),
            ).fetchall()
            arr = [0.0] * 12
            for month, val in rows:
                if 1 <= int(month) <= 12:
                    arr[int(month) - 1] = max(0.0, float(val)) / 3_600_000.0
            return arr

        heat = monthly_sum_kwh('Zone Ideal Loads Zone Sensible Heating Energy', IDEAL)
        cool = monthly_sum_kwh('Zone Ideal Loads Zone Sensible Cooling Energy', IDEAL)
        mult = float(spec.get('floors', 1))
        equip_thermal = [v * mult for v in monthly_sum_kwh('Zone Other Equipment Convective Heating Energy', ZONE)]
        lights_elec = [v * mult for v in monthly_sum_kwh('Zone Lights Total Heating Energy', ZONE, optional=True)]
        # Exclude occupant metabolic heat from the electric utility meter; count 100% of lighting
        # plus the electrical plug-load share of OtherEquipment.
        internal = [(PLUG_ELECTRIC_FRACTION * e) + lt for e, lt in zip(equip_thermal, lights_elec)]
        return heat, cool, internal
    finally:
        con.close()


def _render_monthly_report_html(summary):
    """Build a self-contained bilingual interactive HTML report for 12-month bill calibration."""
    m_all = summary['metrics_12m']
    sel = summary['selected_candidate']
    rows = summary['monthly_rows']
    tariff = summary['tariff_sar_kwh']
    obs_sar = m_all['observed_annual_kwh'] * tariff
    sim_sar = m_all['simulated_annual_kwh'] * tariff
    sp = summary.get('base_spec') or {}
    area_m2 = float(sp.get('length_m', 0)) * float(sp.get('width_m', 0)) * int(sp.get('floors', 1))
    diag_banner = ''
    if m_all.get('nmbe_pct') is not None and abs(m_all['nmbe_pct']) > 25.0:
        diag_banner = (
            '<div class="card" style="background:#fff7ed;border-color:#f59e0b;color:#9a3412">'
            '<span class="ar"><b>ملاحظة تشخيصية:</b> يوجد فرق كبير بين مجموع الفواتير المُدخلة '
            f'({m_all["observed_annual_kwh"]:,.0f} kWh/سنة) واستهلاك النموذج المحاكى ({m_all["simulated_annual_kwh"]:,.0f} kWh/سنة لمساحة {area_m2:,.0f} m²). '
            'تأكد من أن الفواتير الـ 12 تخص نفس المساحة والطوابق ونفس المدينة/الجدول التشغيلي، أو اضغط «ملء فواتير تجريبية» لمواءمتها مع مساحة مبناك.</span>'
            '<span class="en"><b>Diagnostic Note:</b> Large scale gap between entered utility bills '
            f'({m_all["observed_annual_kwh"]:,.0f} kWh/yr) and the simulated model ({m_all["simulated_annual_kwh"]:,.0f} kWh/yr for {area_m2:,.0f} m²). '
            'Verify that the 12 entered monthly bills correspond to this building floor area, operating schedule, and climate — or click "Fill Sample Bills" to scale demo bills to your building area.</span>'
            '</div>'
        )
    safe_json = json.dumps({
        'rows': rows,
        'months_ar': MONTH_NAMES_AR,
        'months_en': MONTH_NAMES_EN,
    }, ensure_ascii=True).replace('</', '<\\/')

    def fmt_pct(v):
        return 'N/A' if v is None else (f'+{v:.2f}%' if v > 0 else f'{v:.2f}%')

    def badge(passed, ar, en):
        cls = 'badge-pass' if passed else 'badge-fail'
        sym = '✓' if passed else '✗'
        return f'<span class="badge {cls}"><span class="ar">{sym} {ar}</span><span class="en">{sym} {en}</span></span>'

    month_tr = []
    for r in rows:
        err_pct = ((r['simulated_total_kwh'] - r['observed_kwh']) / r['observed_kwh'] * 100.0) if r['observed_kwh'] > 0 else 0.0
        month_tr.append(
            f'<tr><td><span class="ar">{r["month_ar"]}</span><span class="en">{r["month_en"]}</span></td>'
            f'<td>{r["observed_kwh"]:,.1f}</td>'
            f'<td><b>{r["simulated_total_kwh"]:,.1f}</b></td>'
            f'<td>{r["cooling_elec_kwh"]:,.1f}</td>'
            f'<td>{r["heating_elec_kwh"]:,.1f}</td>'
            f'<td>{r["internal_and_base_kwh"]:,.1f}</td>'
            f'<td>{err_pct:+.1f}%</td></tr>'
        )

    cand_tr = []
    for c in summary['top_candidates']:
        sel_cls = ' class="sel-row"' if c['rank'] == 1 else ''
        cand_tr.append(
            f'<tr{sel_cls}>'
            f'<td><span class="ar">{html.escape(c["label_ar"])}</span><span class="en">{html.escape(c["label_en"])}</span></td>'
            f'<td>{c["cooling_cop"]:.1f}</td>'
            f'<td>{c["baseload_kwh_month"]:,.0f}</td>'
            f'<td>{fmt_pct(c["metrics"]["nmbe_pct"])}</td>'
            f'<td>{fmt_pct(c["metrics"]["cv_rmse_pct"])}</td>'
            f'<td>{c["metrics"]["r2"] if c["metrics"]["r2"] is not None else "N/A"}</td>'
            f'<td>{badge(c["metrics"]["ashrae_pass"], "مطابق", "Pass") if c["metrics"]["ashrae_pass"] else badge(False, "خارج الحد", "Outside")}</td>'
            f'</tr>'
        )

    weather_name = html.escape(summary['weather']['display_name'])
    floors = summary['base_spec']['floors']

    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>12-Month Electricity Bill Calibration — ASHRAE Guideline 14</title>
<style>
:root {{ --bg:#f5f8f6; --card:#fff; --ink:#152b2c; --muted:#4b605c; --accent:#0d5a50; --line:#d5e2db; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:1.25rem; background:var(--bg); color:var(--ink); font:15px/1.55 "Segoe UI",Tahoma,sans-serif; }}
.wrap {{ max-width:1080px; margin:0 auto; display:grid; gap:1rem; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:1.1rem 1.25rem; }}
.top {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:.8rem; }}
h1,h2 {{ margin:0 0 .45rem; color:var(--accent); }}
h1 {{ font-size:1.35rem; }} h2 {{ font-size:1.08rem; }}
.btns {{ display:flex; gap:.5rem; flex-wrap:wrap; }}
button {{ font:inherit; padding:.4rem .8rem; border-radius:8px; border:1px solid var(--accent); background:#fff; color:var(--accent); cursor:pointer; font-weight:600; }}
button.primary {{ background:var(--accent); color:#fff; }}
.kpi-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(195px,1fr)); gap:.75rem; margin-top:.6rem; }}
.kpi {{ background:#f1f7f4; border:1px solid var(--line); border-radius:10px; padding:.75rem .9rem; }}
.kpi small {{ display:block; color:var(--muted); }}
.kpi strong {{ display:block; font-size:1.2rem; margin:.15rem 0; }}
.badge {{ display:inline-block; padding:.15rem .55rem; border-radius:999px; font-size:.82rem; font-weight:700; }}
.badge-pass {{ background:#dcfce7; color:#166534; }}
.badge-fail {{ background:#fee2e2; color:#991b1b; }}
table {{ width:100%; border-collapse:collapse; font-size:.9rem; margin-top:.5rem; font-variant-numeric:tabular-nums; }}
th,td {{ border-bottom:1px solid var(--line); padding:.45rem .55rem; text-align:start; }}
th {{ background:#eef5f0; color:var(--accent); }}
tr.sel-row {{ background:#e6f4ee; font-weight:700; }}
svg {{ max-width:100%; height:auto; display:block; }}
html[lang="ar"] .en {{ display:none; }}
html[lang="en"] .ar {{ display:none; }}
@media print {{ .no-print {{ display:none; }} body {{ background:#fff; padding:0; }} .card {{ break-inside:avoid; }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="top">
      <div>
        <h1><span class="ar">تقرير معايرة الفواتير الشهرية للكهرباء (12 شهراً) — معيار ASHRAE Guideline 14</span><span class="en">12-Month Electricity Bill Calibration — ASHRAE Guideline 14 Monthly</span></h1>
        <small style="color:var(--muted)">
          <span class="ar">الطقس: <b>{weather_name}</b> · عدد الطوابق: <b>{floors}</b> · COP المختار: <b>{sel['cooling_cop']:.1f}</b> · الحمل الأساسي غير التكييفي: <b>{sel['baseload_kwh_month']:,.0f} kWh/شهر</b></span>
          <span class="en">Weather: <b>{weather_name}</b> · Floors: <b>{floors}</b> · Selected COP: <b>{sel['cooling_cop']:.1f}</b> · Non-HVAC Baseload: <b>{sel['baseload_kwh_month']:,.0f} kWh/mo</b></span>
        </small>
      </div>
      <div class="btns no-print">
        <button id="toggle-lang" type="button">English / العربية</button>
        <button id="btn-print" type="button" class="primary"><span class="ar">طباعة / PDF</span><span class="en">Print / PDF</span></button>
      </div>
    </div>
    <div class="kpi-grid">
      <div class="kpi">
        <small><span class="ar">المعيار الشهري — NMBE (الحد ±5%)</span><span class="en">Monthly NMBE (Limit ±5%)</span></small>
        <strong>{fmt_pct(m_all['nmbe_pct'])}</strong>
        {badge(m_all['nmbe_pass'], 'مطابق (±5%)', 'Pass (±5%)') if m_all['nmbe_pass'] else badge(False, 'خارج حد ±5%', 'Exceeds ±5%')}
      </div>
      <div class="kpi">
        <small><span class="ar">المعيار الشهري — CV(RMSE) (الحد 15%)</span><span class="en">Monthly CV(RMSE) (Limit 15%)</span></small>
        <strong>{fmt_pct(m_all['cv_rmse_pct'])}</strong>
        {badge(m_all['cv_rmse_pass'], 'مطابق (≤15%)', 'Pass (≤15%)') if m_all['cv_rmse_pass'] else badge(False, 'خارج حد 15%', 'Exceeds 15%')}
      </div>
      <div class="kpi">
        <small><span class="ar">الاستهلاك السنوي: الفواتير مقابل المحاكاة</span><span class="en">Annual Total: Utility vs EnergyPlus</span></small>
        <strong>{m_all['observed_annual_kwh']:,.0f} / {m_all['simulated_annual_kwh']:,.0f} kWh</strong>
        <small>R² = {m_all['r2'] if m_all['r2'] is not None else 'N/A'}</small>
      </div>
      <div class="kpi">
        <small><span class="ar">الفاتورة السنوية التقديرية ({tariff:.2f} ريال/kWh)</span><span class="en">Est. Annual Cost ({tariff:.2f} SAR/kWh)</span></small>
        <strong>{obs_sar:,.0f} / {sim_sar:,.0f} SAR</strong>
        {badge(m_all['ashrae_pass'], 'نموذج مُعايَر ASHRAE 14', 'Calibrated ASHRAE 14') if m_all['ashrae_pass'] else badge(False, 'يحتاج ضبطاً إضافياً', 'Needs Further Tuning')}
      </div>
    </div>
  </div>
  {diag_banner}

  <div class="card">
    <h2><span class="ar">1) المقارنة الشهرية: فاتورتك الفعلية (Observed) مقابل محاكاة EnergyPlus (Simulated)</span><span class="en">1) Monthly Comparison: Utility Bill vs EnergyPlus Simulation</span></h2>
    <div id="monthly-chart"></div>
  </div>

  <div class="card">
    <h2><span class="ar">2) التفصيل الشهري لاستهلاك الكهرباء (kWh)</span><span class="en">2) Monthly Electricity Breakdown (kWh)</span></h2>
    <table>
      <thead>
        <tr>
          <th><span class="ar">الشهر</span><span class="en">Month</span></th>
          <th><span class="ar">الفاتورة الفعلية</span><span class="en">Utility Bill</span></th>
          <th><span class="ar">المحاكاة الإجمالية</span><span class="en">Sim Total</span></th>
          <th><span class="ar">تبريد HVAC</span><span class="en">HVAC Cooling</span></th>
          <th><span class="ar">تدفئة HVAC</span><span class="en">HVAC Heating</span></th>
          <th><span class="ar">إضاءة/أجهزة/أساسي</span><span class="en">Lights/Equip/Base</span></th>
          <th><span class="ar">الفرق %</span><span class="en">Diff %</span></th>
        </tr>
      </thead>
      <tbody>{''.join(month_tr)}</tbody>
    </table>
  </div>

  <div class="card">
    <h2><span class="ar">3) أفضل 8 تركيبات فيزيائية (غلاف EnergyPlus × معامل الأداء COP)</span><span class="en">3) Top 8 Physical Candidates (EnergyPlus Envelope × Cooling COP)</span></h2>
    <table>
      <thead>
        <tr>
          <th><span class="ar">نموذج الغلاف في EnergyPlus</span><span class="en">EnergyPlus Envelope Candidate</span></th>
          <th>COP</th>
          <th><span class="ar">حمل أساسي/شهر</span><span class="en">Baseload/mo</span></th>
          <th>NMBE</th>
          <th>CV(RMSE)</th>
          <th>R²</th>
          <th>ASHRAE 14</th>
        </tr>
      </thead>
      <tbody>{''.join(cand_tr)}</tbody>
    </table>
  </div>
</div>
<script>
'use strict';
const D = {safe_json};
function setReportLang(code) {{
  const next = code === 'en' ? 'en' : 'ar';
  document.documentElement.lang = next;
  document.documentElement.dir = next === 'ar' ? 'rtl' : 'ltr';
  try {{ localStorage.setItem('cec_lang', next); }} catch {{}}
  drawChart();
}}
document.getElementById('btn-print').addEventListener('click', () => window.print());
document.getElementById('toggle-lang').addEventListener('click', () => {{
  setReportLang(document.documentElement.lang === 'ar' ? 'en' : 'ar');
}});
function drawChart() {{
  const ar = document.documentElement.lang === 'ar';
  const W = 980, H = 300, padL = 64, padR = 20, padT = 36, padB = 46;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const maxVal = Math.max(100, ...D.rows.map(r => Math.max(r.observed_kwh, r.simulated_total_kwh))) * 1.14;
  const yAt = v => padT + plotH - (v / maxVal) * plotH;
  const groupW = plotW / 12;
  const bw = Math.max(8, groupW * 0.34);
  let grid = '';
  for (let g = 0; g <= 4; g++) {{
    const v = (maxVal * g) / 4;
    const y = yAt(v);
    grid += `<line x1="${{padL}}" y1="${{y.toFixed(1)}}" x2="${{W - padR}}" y2="${{y.toFixed(1)}}" stroke="#e2ebe6"/>`;
    grid += `<text x="${{padL - 8}}" y="${{(y + 4).toFixed(1)}}" text-anchor="end" font-size="11" fill="#4b605c">${{Math.round(v).toLocaleString()}}</text>`;
  }}
  let bars = '';
  let labels = '';
  D.rows.forEach((r, i) => {{
    const cx = padL + groupW * (i + 0.5);
    const y1 = yAt(r.observed_kwh), h1 = padT + plotH - y1;
    const y2 = yAt(r.simulated_total_kwh), h2 = padT + plotH - y2;
    bars += `<rect x="${{(cx - bw - 1).toFixed(1)}}" y="${{y1.toFixed(1)}}" width="${{bw.toFixed(1)}}" height="${{h1.toFixed(1)}}" rx="3" fill="#0d5a50"/>`;
    bars += `<rect x="${{(cx + 1).toFixed(1)}}" y="${{y2.toFixed(1)}}" width="${{bw.toFixed(1)}}" height="${{h2.toFixed(1)}}" rx="3" fill="#c05621"/>`;
    const lbl = ar ? D.months_ar[i] : D.months_en[i];
    labels += `<text x="${{cx.toFixed(1)}}" y="${{H - 14}}" text-anchor="middle" font-size="11" fill="#152b2c">${{lbl}}</text>`;
  }});
  document.getElementById('monthly-chart').innerHTML = `<svg viewBox="0 0 ${{W}} ${{H}}" dir="ltr">
    <rect x="0" y="0" width="${{W}}" height="${{H}}" rx="8" fill="#fbfdfc" stroke="#d5e2db"/>
    <text x="${{padL}}" y="22" font-size="13" font-weight="700" fill="#0d5a50">${{ar ? 'الاستهلاك الشهري (kWh/شهر)' : 'Monthly Electricity (kWh/month)'}}</text>
    <rect x="${{W - 260}}" y="10" width="12" height="12" fill="#0d5a50"/><text x="${{W - 244}}" y="20" font-size="11.5" fill="#152b2c">${{ar ? 'الفاتورة الفعلية' : 'Utility Bill'}}</text>
    <rect x="${{W - 140}}" y="10" width="12" height="12" fill="#c05621"/><text x="${{W - 124}}" y="20" font-size="11.5" fill="#152b2c">EnergyPlus</text>
    ${{grid}}${{bars}}${{labels}}
  </svg>`;
}}
try {{
  const saved = localStorage.getItem('cec_lang');
  if (saved === 'en' || saved === 'ar') {{
    document.documentElement.lang = saved;
    document.documentElement.dir = saved === 'ar' ? 'rtl' : 'ltr';
  }}
}} catch {{}}
drawChart();
</script>
</body>
</html>
"""


def run_monthly_calibration(package, job_review, job_run, payload, config, weather_path=None, weather_meta=None):
    """Run 5 full-year EnergyPlus candidates and calibrate against 12 monthly utility bills."""
    req = validate_monthly_request(payload)
    bills = req['monthly_kwh']
    base_spec = req['base_spec']
    heat_eff = req['heating_efficiency']
    tariff = req['tariff_sar_kwh']
    fixed_base = req['baseload_kwh_month']
    auto_base = req['auto_fit_baseload']

    wmeta = weather_meta or default_ottawa_weather(package)
    identity = read(package / 'data/engine_identity.json')
    engine, idd = verify_engine_paths(config, identity)
    if weather_path is None:
        weather = package / 'data/Ottawa_CWEC_2016.epw'
        require(sha(weather) == identity['weather_sha256'], 'Installed weather identity changed.')
    else:
        weather = Path(weather_path)
        require(weather.is_file() and sha(weather) == wmeta['sha256'], 'Uploaded weather file changed or missing.')

    env_candidates = _build_envelope_candidates(base_spec)
    all_combos = []
    best_combo = None
    best_breakdown = None

    for env in env_candidates:
        idf_text, sp = generate_lab_idf(package, env['spec'], weather_meta=wmeta)
        work = job_run / env['id']
        inp, out = work / 'input', work / 'output'
        inp.mkdir(parents=True)
        out.mkdir()
        diag = job_review / 'cases' / env['id']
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
                f'EnergyPlus failed on monthly calibration candidate {env["id"]}.')

        heat_m, cool_m, int_m = _extract_monthly_energy_kwh(out / 'eplusout.sql', config, sp)

        for cop in COP_GRID:
            hvac_and_int = [(h / heat_eff) + (c / cop) + it for h, c, it in zip(heat_m, cool_m, int_m)]
            if auto_base:
                # Non-negative constant monthly non-HVAC baseload (appliances/water heaters/elevators).
                base_val = max(0.0, (sum(bills) - sum(hvac_and_int)) / 12.0)
            else:
                base_val = fixed_base
            sim_total = [v + base_val for v in hvac_and_int]
            met = monthly_ashrae_metrics(bills, sim_total)
            score = (
                met['cv_rmse_pct'] if met['cv_rmse_pct'] is not None else 9999.0,
                abs(met['nmbe_pct']) if met['nmbe_pct'] is not None else 9999.0,
            )
            entry = {
                'id': f'{env["id"]}_cop_{cop:.1f}',
                'envelope_id': env['id'],
                'label_ar': env['label_ar'],
                'label_en': env['label_en'],
                'r_multiplier': env['r_multiplier'],
                'wall_R_m2K_W': sp['wall_R_m2K_W'],
                'roof_R_m2K_W': sp['roof_R_m2K_W'],
                'infiltration_ach': sp['infiltration_ach'],
                'cooling_cop': cop,
                'baseload_kwh_month': round(base_val, 2),
                'metrics': met,
                '_score': score,
            }
            all_combos.append(entry)
            if best_combo is None or score < best_combo['_score']:
                best_combo = entry
                best_breakdown = (heat_m, cool_m, int_m, base_val, sim_total)

    all_combos.sort(key=lambda e: e['_score'])
    top_candidates = []
    for rank, item in enumerate(all_combos[:8], start=1):
        clean = {k: v for k, v in item.items() if k != '_score'}
        clean['rank'] = rank
        top_candidates.append(clean)
    selected = top_candidates[0]

    heat_m, cool_m, int_m, base_val, sim_total = best_breakdown
    cop_win = selected['cooling_cop']
    monthly_rows = []
    for idx in range(12):
        h_e = heat_m[idx] / heat_eff
        c_e = cool_m[idx] / cop_win
        ib = int_m[idx] + base_val
        monthly_rows.append({
            'month': idx + 1,
            'month_en': MONTH_NAMES_EN[idx],
            'month_ar': MONTH_NAMES_AR[idx],
            'observed_kwh': round(bills[idx], 2),
            'simulated_total_kwh': round(sim_total[idx], 2),
            'cooling_elec_kwh': round(c_e, 2),
            'heating_elec_kwh': round(h_e, 2),
            'internal_and_base_kwh': round(ib, 2),
            'residual_kwh': round(bills[idx] - sim_total[idx], 2),
        })

    # Odd vs even month cross-check to confirm seasonal consistency without overfitting.
    odd_met = monthly_ashrae_metrics([bills[i] for i in range(0, 12, 2)], [sim_total[i] for i in range(0, 12, 2)])
    even_met = monthly_ashrae_metrics([bills[i] for i in range(1, 12, 2)], [sim_total[i] for i in range(1, 12, 2)])

    csv_path = job_review / 'monthly_calibration_comparison.csv'
    with csv_path.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle)
        writer.writerow([
            'month', 'month_name', 'observed_kwh', 'simulated_total_kwh',
            'cooling_elec_kwh', 'heating_elec_kwh', 'internal_and_base_kwh', 'residual_kwh',
        ])
        for r in monthly_rows:
            writer.writerow([
                r['month'], r['month_en'], f'{r["observed_kwh"]:.2f}', f'{r["simulated_total_kwh"]:.2f}',
                f'{r["cooling_elec_kwh"]:.2f}', f'{r["heating_elec_kwh"]:.2f}',
                f'{r["internal_and_base_kwh"]:.2f}', f'{r["residual_kwh"]:.2f}',
            ])

    summary = {
        'status': 'workflow_completed',
        'workflow': 'monthly_bill_ashrae_calibration',
        'weather': {'id': wmeta.get('id', 'default'), 'display_name': wmeta.get('display_name', 'Weather')},
        'base_spec': base_spec,
        'sbc_compliance': evaluate_sbc_compliance(base_spec, weather_meta=wmeta),
        'heating_efficiency': heat_eff,
        'tariff_sar_kwh': tariff,
        'plug_electric_fraction': PLUG_ELECTRIC_FRACTION,
        'auto_fit_baseload': auto_base,
        'selected_candidate': selected,
        'metrics_12m': selected['metrics'],
        'odd_months_check': odd_met,
        'even_months_check': even_met,
        'monthly_rows': monthly_rows,
        'top_candidates': top_candidates,
        'ashrae_monthly_limits': {
            'nmbe_pct': MONTHLY_NMBE_LIMIT_PCT,
            'cv_rmse_pct': MONTHLY_CVRMSE_LIMIT_PCT,
        },
    }
    dump(job_review / 'monthly_calibration_summary.json', summary)
    (job_review / 'monthly_calibration_report.html').write_text(_render_monthly_report_html(summary), encoding='utf-8')
    return summary

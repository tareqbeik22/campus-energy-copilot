"""Parametric What-If Sensitivity & Retrofit Optimization Lab using EnergyPlus 24.1.0.

Supports two workflows on any student building and active EPW weather city:
  1. Single-parameter sensitivity sweep (2 to 6 values of cooling setpoint, SHGC,
     wall R, roof R, infiltration, or timesteps_per_hour).
  2. Multi-measure energy retrofit package (Baseline vs Low-E Glazing vs High
     Insulation vs +1.5 C Cooling Setpoint vs Combined Package).
"""

import csv
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time

from chapter2_lab import IDEAL, LAB_LIMITS, VALID_TIMESTEPS, generate_lab_idf, validate_lab_spec
from reference_inputs import require
from resource_guard import dump, error_counts, run_monitored, sha
from simulate_box import LOGS, read
from weather_epw import default_ottawa_weather
from runtime_resources import platform_resources, verify_engine_paths

SWEEP_PARAMETERS = {
    'cooling_setpoint_C': {'min': 21.0, 'max': 30.0, 'unit': '°C', 'is_int': False, 'forces_custom': False},
    'window_SHGC': {'min': 0.1, 'max': 0.9, 'unit': '', 'is_int': False, 'forces_custom': False},
    'overhang_depth_m': {'min': 0.0, 'max': 3.0, 'unit': 'm', 'is_int': False, 'forces_custom': False},
    'north_axis_deg': {'min': 0.0, 'max': 360.0, 'unit': '°', 'is_int': False, 'forces_custom': False},
    'wall_R_m2K_W': {'min': 0.2, 'max': 10.0, 'unit': 'm²·K/W', 'is_int': False, 'forces_custom': True},
    'roof_R_m2K_W': {'min': 0.2, 'max': 10.0, 'unit': 'm²·K/W', 'is_int': False, 'forces_custom': True},
    'infiltration_ach': {'min': 0.0, 'max': 3.0, 'unit': 'ac/h', 'is_int': False, 'forces_custom': False},
    'timesteps_per_hour': {'min': 1, 'max': 12, 'unit': '/h', 'is_int': True, 'forces_custom': False},
}


def validate_whatif_request(payload):
    """Validate a What-If parametric sweep or retrofit-package request."""
    require(isinstance(payload, dict), 'Provide a What-If simulation request object.')
    mode = payload.get('mode', 'retrofit_package')
    require(mode in ('single_param', 'retrofit_package'), 'mode must be single_param or retrofit_package.')

    base_raw = payload.get('base_spec', {})
    require(isinstance(base_raw, dict), 'base_spec must be an object.')
    merged_base = {
        'preset': 'custom',
        'envelope_type': 'custom',
        'timesteps_per_hour': 4,
        **base_raw,
    }
    base_spec = validate_lab_spec(merged_base)

    cop = payload.get('assumed_cop', 3.0)
    tariff = payload.get('tariff_sar_kwh', 0.18)
    require(type(cop) in (int, float) and math.isfinite(cop) and 1.0 <= cop <= 8.0,
            'assumed_cop must be in [1.0, 8.0].')
    require(type(tariff) in (int, float) and math.isfinite(tariff) and 0.01 <= tariff <= 5.0,
            'tariff_sar_kwh must be in [0.01, 5.0].')

    scenarios = []
    parameter = None
    if mode == 'single_param':
        parameter = payload.get('parameter')
        require(parameter in SWEEP_PARAMETERS, f'Unsupported sweep parameter: {parameter}.')
        meta = SWEEP_PARAMETERS[parameter]
        values = payload.get('values')
        require(isinstance(values, list) and 2 <= len(values) <= 6,
                'Provide between 2 and 6 sweep values.')
        for idx, val in enumerate(values):
            require(type(val) in (int, float) and math.isfinite(val),
                    f'Sweep value #{idx + 1} must be a finite number.')
            if meta['is_int']:
                ival = int(val)
                require(ival == val and ival in VALID_TIMESTEPS and meta['min'] <= ival <= meta['max'],
                        f'{parameter} value must be an integer in {list(VALID_TIMESTEPS)} <= {meta["max"]}.')
                v_clean = ival
            else:
                v_clean = float(val)
                require(meta['min'] <= v_clean <= meta['max'],
                        f'{parameter} value {v_clean} outside [{meta["min"]}, {meta["max"]}].')
            sc_spec = dict(base_spec)
            if meta['forces_custom']:
                sc_spec['envelope_type'] = 'custom'
            sc_spec[parameter] = v_clean
            sc_spec = validate_lab_spec(sc_spec)
            unit_sfx = f' {meta["unit"]}' if meta['unit'] else ''
            scenarios.append({
                'id': f'case_{idx + 1}',
                'label_ar': f'{v_clean:g}{unit_sfx}',
                'label_en': f'{v_clean:g}{unit_sfx}',
                'param_value': v_clean,
                'spec': sc_spec,
            })
    else:
        # 5-case retrofit package on the student's exact building.
        base_custom = dict(base_spec)
        base_custom['envelope_type'] = 'custom'
        base_custom = validate_lab_spec(base_custom)

        low_e = dict(base_custom)
        low_e['window_SHGC'] = min(base_custom['window_SHGC'], 0.25)
        low_e['window_U_W_m2K'] = min(base_custom['window_U_W_m2K'], 1.4)

        hi_ins = dict(base_custom)
        hi_ins['wall_R_m2K_W'] = round(min(LAB_LIMITS['wall_R_m2K_W'][1], max(base_custom['wall_R_m2K_W'] * 1.5, 4.5)), 2)
        hi_ins['roof_R_m2K_W'] = round(min(LAB_LIMITS['roof_R_m2K_W'][1], max(base_custom['roof_R_m2K_W'] * 1.5, 6.5)), 2)

        sp_up = dict(base_custom)
        sp_up['cooling_setpoint_C'] = round(min(LAB_LIMITS['cooling_setpoint_C'][1], base_custom['cooling_setpoint_C'] + 1.5), 2)

        combo = dict(base_custom)
        combo['window_SHGC'] = low_e['window_SHGC']
        combo['window_U_W_m2K'] = low_e['window_U_W_m2K']
        combo['wall_R_m2K_W'] = hi_ins['wall_R_m2K_W']
        combo['roof_R_m2K_W'] = hi_ins['roof_R_m2K_W']
        combo['cooling_setpoint_C'] = sp_up['cooling_setpoint_C']

        for cid, ar, en, sp in (
            ('baseline', 'الحالة الأساسية (مبناك الحالي)', 'Baseline (Current Building)', base_custom),
            ('low_e', 'زجاج منخفض الكسب الشمسي (SHGC≤0.25)', 'Low-E Solar Glazing (SHGC≤0.25)', low_e),
            ('insulation', 'تعزيز عزل الجدران والسقف (+50%)', 'Enhanced Wall & Roof Insulation (+50%)', hi_ins),
            ('setpoint', 'رفع ضبط التبريد (+1.5 °م)', 'Smart Cooling Setpoint (+1.5 °C)', sp_up),
            ('combined', 'الحزمة المدمجة (جميع التحسينات)', 'Combined Retrofit Package (All)', combo),
        ):
            scenarios.append({
                'id': cid,
                'label_ar': ar,
                'label_en': en,
                'param_value': None,
                'spec': validate_lab_spec(sp),
            })

    return {
        'mode': mode,
        'parameter': parameter,
        'base_spec': base_spec,
        'assumed_cop': float(cop),
        'tariff_sar_kwh': float(tariff),
        'scenarios': scenarios,
    }


def _extract_kpis(sql_path, cfg):
    """Extract annual heating/cooling energy and peak loads from EnergyPlus SQLite."""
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

        def stream(var_name, unit):
            matches = [
                r for r in dictionary
                if r[1] == var_name and r[2].upper() == IDEAL.upper()
                and r[3] == unit and r[4].strip().lower() == 'hourly'
            ]
            require(len(matches) == 1, f'Missing SQL stream: {IDEAL} | {var_name}')
            rows = con.execute(
                'SELECT r.Value FROM ReportData r JOIN "Time" t USING(TimeIndex) '
                'JOIN EnvironmentPeriods e USING(EnvironmentPeriodIndex) '
                'WHERE r.ReportDataDictionaryIndex=? AND e.EnvironmentType=3 '
                'AND (t.WarmupFlag IS NULL OR t.WarmupFlag=0)',
                (matches[0][0],),
            ).fetchall()
            require(len(rows) == 8760, f'Expected 8760 hours for {var_name}, got {len(rows)}.')
            return [r[0] for r in rows]

        heat_J = math.fsum(stream('Zone Ideal Loads Zone Sensible Heating Energy', 'J'))
        cool_J = math.fsum(stream('Zone Ideal Loads Zone Sensible Cooling Energy', 'J'))
        peak_heat_W = max(stream('Zone Ideal Loads Zone Sensible Heating Rate', 'W'))
        peak_cool_W = max(stream('Zone Ideal Loads Zone Sensible Cooling Rate', 'W'))
    finally:
        con.close()
    require(sha(sql_path) == before, 'SQL changed during read-only extraction.')
    tot_J = heat_J + cool_J
    return {
        'heating_GJ': heat_J / 1e9,
        'heating_kWh': heat_J / 3.6e6,
        'cooling_GJ': cool_J / 1e9,
        'cooling_kWh': cool_J / 3.6e6,
        'total_thermal_GJ': tot_J / 1e9,
        'total_thermal_kWh': tot_J / 3.6e6,
        'peak_heating_kW': peak_heat_W / 1000.0,
        'peak_cooling_kW': peak_cool_W / 1000.0,
    }


def _safe_json(value):
    return json.dumps(value, ensure_ascii=False).replace('</', '<\\/')


def _write_whatif_report(review, req, wmeta, rows):
    payload = _safe_json({
        'mode': req['mode'],
        'parameter': req['parameter'],
        'assumed_cop': req['assumed_cop'],
        'tariff_sar_kwh': req['tariff_sar_kwh'],
        'base_spec': req['base_spec'],
        'weather': wmeta,
        'rows': rows,
    })
    html_text = f'''<!doctype html>
<html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>تقرير مختبر «ماذا لو؟» — تحليل الحساسية وتحسين الكفاءة</title>
<style>
body{{margin:auto;max-width:64rem;padding:1.8rem 1rem 3rem;background:#f4f6f1;color:#152b2c;font:1rem/1.6 system-ui,sans-serif}}
.header-top{{display:flex;align-items:flex-start;justify-content:space-between;gap:1rem;flex-wrap:wrap}}
.lang-switch{{display:inline-flex;gap:.35rem;flex-shrink:0}}
.lang-switch button{{padding:.38rem .75rem;border:1px solid #0d5a50;border-radius:.4rem;background:#fff;color:#0d5a50;font:inherit;font-weight:600;cursor:pointer}}
.lang-switch button[aria-pressed="true"]{{background:#0d5a50;color:#fff}}
@media print{{.no-print{{display:none !important}} body{{background:#fff;padding:0;max-width:none}} section{{break-inside:avoid}}}}
section{{background:#fff;border:1px solid #cbd9cf;border-radius:.8rem;padding:1.2rem;margin-top:1.1rem}}
.insight{{padding:.75rem .95rem;background:#e8f5ee;border-inline-start:4px solid #0d5a50;border-radius:.45rem;margin:.5rem 0;font-weight:500}}
canvas{{display:block;width:100%;height:auto;background:#fbfdfb;border:1px solid #dce4de;border-radius:.5rem;margin-top:.6rem}}
.legend{{display:flex;flex-wrap:wrap;gap:1rem;margin:.45rem 0;font-size:.9rem}}
.legend span{{display:inline-flex;align-items:center;gap:.35rem}}
.swatch{{width:14px;height:6px;display:inline-block;border-radius:2px}}
table{{border-collapse:collapse;width:100%;margin:.7rem 0;font-size:.93rem;font-variant-numeric:tabular-nums}}
th,td{{padding:.45rem .6rem;border-bottom:1px solid #dce4de;text-align:start}}
.good{{color:#0d5a50;font-weight:700}}
.warn{{color:#b4411b;font-weight:700}}
a{{color:#0d5a50}}
</style>
<div class="header-top">
<div>
<h1 id="heading">تقرير مختبر «ماذا لو؟» — تحليل الحساسية وتحسين المبنى</h1>
<p id="sub"></p>
</div>
<div class="lang-switch no-print" role="group" aria-label="Language / اللغة">
<button id="print-btn" type="button">طباعة / PDF</button>
<button id="lang-ar" type="button" aria-pressed="true">العربية</button>
<button id="lang-en" type="button" aria-pressed="false">English</button>
</div>
</div>
<section>
<h2 id="best-h">أفضل سيناريو وتأثير التحسين</h2>
<p id="best-banner" class="insight"></p>
<table id="tbl-results"></table>
<p id="cost-note"></p>
</section>
<section>
<h2 id="ch1-h">مقارنة أحمال التدفئة والتبريد السنوية (GJ)</h2>
<div id="leg-1" class="legend"></div>
<canvas id="ch-1" width="880" height="290"></canvas>
</section>
<section>
<h2 id="ch2-h">مقارنة ذروة الحمل الكهربائي/الحراري (Peak kW)</h2>
<div id="leg-2" class="legend"></div>
<canvas id="ch-2" width="880" height="250"></canvas>
</section>
<section>
<h2 id="files-h">الملفات المرفقة</h2>
<p><a id="l-csv" href="whatif_results.csv">جدول النتائج CSV</a> · <a id="l-json" href="whatif_summary.json">الملخص الكامل JSON</a></p>
</section>
<script>
'use strict';
const D = {payload};
const STORAGE_KEY = 'cec_lang';
const COPY = {{
  ar: {{
    dir: 'rtl', title: 'تقرير مختبر «ماذا لو؟» — EnergyPlus',
    headingPkg: 'تقرير باقة تحسين كفاءة المبنى (What-If Retrofit)',
    headingParam: p => 'تقرير تحليل الحساسية للمتغير: ' + p,
    sub: (s, w) => 'المبنى ' + s.length_m + '×' + s.width_m + '×' + s.height_m + ' م' + ((s.floors || 1) > 1 ? ' × ' + s.floors + ' طوابق' : '') + ' · الطقس: ' + w.display_name,
    bestH: 'أفضل سيناريو ومقارنة الوفر السنوي',
    bestTxt: (lbl, pct, kwh, sar) => 'أفضل خيار في هذه التجربة هو «' + lbl + '» حيث يخفض الحمل الحراري السنوي بنسبة ' + Math.abs(pct).toFixed(1) + '% (وفر ' + kwh.toFixed(0) + ' kWh_th ≈ ' + sar.toFixed(0) + ' ريال/سنة تقديرياً).',
    cols: ['السيناريو', 'التدفئة (GJ)', 'التبريد (GJ)', 'الإجمالي (GJ)', 'التغير %', 'ذروة التبريد (kW)', 'التكلفة التقديرية (ريال/سنة)', 'الوفر (ريال/سنة)'],
    baselineTag: 'مرجع',
    costNote: (cop, tar) => 'ملاحظة: التكلفة التقديرية بالريال محسوبة من الحمل الحراري المثالي بقسمته على معامل أداء افتراضي COP = ' + cop.toFixed(1) + ' وضربه في تعرفة ' + tar.toFixed(2) + ' ريال/كيلوواط·ساعة، وهي للتوجيه الهندسي المقارن فقط.',
    ch1H: 'الشكل ١: أحمال التدفئة والتبريد السنوية عبر السيناريوهات (GJ)',
    ch2H: 'الشكل ٢: ذروة حمل التبريد والتدفئة (Peak kW)',
    legCool: 'التبريد السنوي (GJ)', legHeat: 'التدفئة السنوية (GJ)',
    legPeakC: 'ذروة التبريد (kW)', legPeakH: 'ذروة التدفئة (kW)',
    filesH: 'الملفات المرفقة', lCsv: 'جدول النتائج CSV', lJson: 'الملخص الكامل JSON'
  }},
  en: {{
    dir: 'ltr', title: 'What-If Sensitivity & Optimization Report — EnergyPlus',
    headingPkg: 'Building Energy Retrofit Optimization Report (What-If)',
    headingParam: p => 'Parametric Sensitivity Analysis: ' + p,
    sub: (s, w) => 'Building ' + s.length_m + '×' + s.width_m + '×' + s.height_m + ' m' + ((s.floors || 1) > 1 ? ' × ' + s.floors + 'F' : '') + ' · Weather: ' + w.display_name,
    bestH: 'Best Scenario & Annual Savings Comparison',
    bestTxt: (lbl, pct, kwh, sar) => 'Best-performing option: "' + lbl + '" — reduces annual thermal load by ' + Math.abs(pct).toFixed(1) + '% (' + kwh.toFixed(0) + ' kWh_th ≈ ' + sar.toFixed(0) + ' SAR/yr estimated savings).',
    cols: ['Scenario', 'Heating (GJ)', 'Cooling (GJ)', 'Total (GJ)', 'Change %', 'Peak Cool (kW)', 'Est. Cost (SAR/yr)', 'Est. Savings (SAR/yr)'],
    baselineTag: 'Baseline',
    costNote: (cop, tar) => 'Note: Estimated SAR electricity cost divides ideal thermal load by assumed COP = ' + cop.toFixed(1) + ' at ' + tar.toFixed(2) + ' SAR/kWh for comparative screening only.',
    ch1H: 'Figure 1: Annual Heating & Cooling Loads Across Scenarios (GJ)',
    ch2H: 'Figure 2: Peak Cooling & Heating Demand Across Scenarios (kW)',
    legCool: 'Annual Cooling (GJ)', legHeat: 'Annual Heating (GJ)',
    legPeakC: 'Peak Cooling (kW)', legPeakH: 'Peak Heating (kW)',
    filesH: 'Files', lCsv: 'Results Table CSV', lJson: 'Full Summary JSON'
  }}
}};

function drawGroupedBars(canvasId, legendId, labels, s1, s2, unit) {{
  const leg = document.getElementById(legendId);
  leg.replaceChildren();
  for (const s of [s1, s2]) {{
    const sp = document.createElement('span');
    const sw = document.createElement('i'); sw.className = 'swatch'; sw.style.background = s.color;
    sp.append(sw, s.label); leg.append(sp);
  }}
  const canvas = document.getElementById(canvasId);
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const maxV = Math.max(0.1, ...s1.values, ...s2.values) * 1.15;
  const L = 70, R = 20, T = 20, B = 58;
  const W = canvas.width - L - R, H = canvas.height - T - B;
  const yOf = v => T + H * (1 - v / maxV);
  ctx.font = '12px system-ui'; ctx.strokeStyle = '#dce4de'; ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {{
    const v = maxV * k / 4, y = yOf(v);
    ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(L + W, y); ctx.stroke();
    ctx.fillStyle = '#475b56'; ctx.textAlign = 'right';
    ctx.fillText(v.toFixed(1) + ' ' + unit, L - 8, y + 4);
  }}
  const n = labels.length;
  const slot = W / n;
  const bw = Math.min(34, slot * 0.32);
  for (let i = 0; i < n; i++) {{
    const cx = L + slot * (i + 0.5);
    const v1 = s1.values[i], v2 = s2.values[i];
    const h1 = H * (v1 / maxV), h2 = H * (v2 / maxV);
    ctx.fillStyle = s1.color; ctx.fillRect(cx - bw - 2, yOf(v1), bw, h1);
    ctx.fillStyle = s2.color; ctx.fillRect(cx + 2, yOf(v2), bw, h2);
    ctx.fillStyle = '#152b2c'; ctx.textAlign = 'center';
    const shortLbl = labels[i].length > 22 ? labels[i].slice(0, 21) + '…' : labels[i];
    ctx.fillText(shortLbl, cx, canvas.height - 20);
  }}
}}

function applyLang(lang) {{
  const code = lang === 'en' ? 'en' : 'ar';
  try {{ localStorage.setItem(STORAGE_KEY, code); }} catch {{}}
  const c = COPY[code];
  document.documentElement.lang = code; document.documentElement.dir = c.dir; document.title = c.title;
  document.getElementById('lang-ar').setAttribute('aria-pressed', String(code === 'ar'));
  document.getElementById('lang-en').setAttribute('aria-pressed', String(code === 'en'));
  document.getElementById('print-btn').textContent = code === 'ar' ? 'طباعة / حفظ PDF' : 'Print / Save PDF';
  document.getElementById('heading').textContent = D.mode === 'single_param' ? c.headingParam(D.parameter) : c.headingPkg;
  document.getElementById('sub').textContent = c.sub(D.base_spec, D.weather);
  document.getElementById('best-h').textContent = c.bestH;
  const best = D.rows.reduce((a, b) => (b.total_thermal_GJ < a.total_thermal_GJ ? b : a), D.rows[0]);
  const base = D.rows[0];
  const savedKwh = Math.max(0, base.total_thermal_kWh - best.total_thermal_kWh);
  document.getElementById('best-banner').textContent = c.bestTxt(
    code === 'ar' ? best.label_ar : best.label_en, best.delta_total_pct, savedKwh, Math.max(0, best.est_savings_SAR)
  );
  const tbl = document.getElementById('tbl-results');
  tbl.replaceChildren();
  const trH = document.createElement('tr');
  for (const h of c.cols) {{ const th = document.createElement('th'); th.textContent = h; trH.append(th); }}
  tbl.append(trH);
  D.rows.forEach((r, idx) => {{
    const tr = document.createElement('tr');
    const lbl = code === 'ar' ? r.label_ar : r.label_en;
    const pctTxt = idx === 0 ? c.baselineTag : ((r.delta_total_pct > 0 ? '+' : '') + r.delta_total_pct.toFixed(1) + '%');
    const vals = [
      lbl, r.heating_GJ.toFixed(2), r.cooling_GJ.toFixed(2), r.total_thermal_GJ.toFixed(2),
      pctTxt, r.peak_cooling_kW.toFixed(2), r.est_annual_cost_SAR.toFixed(0), r.est_savings_SAR.toFixed(0)
    ];
    vals.forEach((txt, ci) => {{
      const td = document.createElement('td'); td.textContent = txt;
      if (ci === 4 && idx > 0) td.className = r.delta_total_pct < -0.1 ? 'good' : (r.delta_total_pct > 0.1 ? 'warn' : '');
      tr.append(td);
    }});
    tbl.append(tr);
  }});
  document.getElementById('cost-note').textContent = c.costNote(D.assumed_cop, D.tariff_sar_kwh);
  const labels = D.rows.map(r => code === 'ar' ? r.label_ar : r.label_en);
  document.getElementById('ch1-h').textContent = c.ch1H;
  drawGroupedBars('ch-1', 'leg-1', labels,
    {{label: c.legCool, color: '#2563eb', values: D.rows.map(r => r.cooling_GJ)}},
    {{label: c.legHeat, color: '#c05621', values: D.rows.map(r => r.heating_GJ)}}, 'GJ');
  document.getElementById('ch2-h').textContent = c.ch2H;
  drawGroupedBars('ch-2', 'leg-2', labels,
    {{label: c.legPeakC, color: '#0d5a50', values: D.rows.map(r => r.peak_cooling_kW)}},
    {{label: c.legPeakH, color: '#d97706', values: D.rows.map(r => r.peak_heating_kW)}}, 'kW');
  document.getElementById('files-h').textContent = c.filesH;
  document.getElementById('l-csv').textContent = c.lCsv;
  document.getElementById('l-json').textContent = c.lJson;
}}

let saved = 'ar';
try {{ const v = localStorage.getItem(STORAGE_KEY); if (v === 'en' || v === 'ar') saved = v; }} catch {{}}
document.getElementById('print-btn').addEventListener('click', () => window.print());
document.getElementById('lang-ar').addEventListener('click', () => applyLang('ar'));
document.getElementById('lang-en').addEventListener('click', () => applyLang('en'));
applyLang(saved);
</script>
</html>'''
    (review / 'whatif_report.html').write_text(html_text, encoding='utf-8')


def run_whatif_sweep(package, review, run, payload, config, weather_path=None, weather_meta=None):
    req = validate_whatif_request(payload)
    wmeta = weather_meta or default_ottawa_weather(package)
    identity = read(package / 'data/engine_identity.json')
    engine, idd = verify_engine_paths(config, identity)
    if weather_path is None:
        weather = package / 'data/Ottawa_CWEC_2016.epw'
        require(sha(weather) == identity['weather_sha256'], 'Installed weather identity changed.')
    else:
        weather = Path(weather_path)
        require(weather.is_file() and sha(weather) == wmeta['sha256'], 'Uploaded weather file changed or missing.')

    rows = []
    cop = req['assumed_cop']
    tariff = req['tariff_sar_kwh']
    for sc in req['scenarios']:
        cid = sc['id']
        idf_text, _ = generate_lab_idf(package, sc['spec'], weather_meta=wmeta)
        work = run / cid
        inp, out = work / 'input', work / 'output'
        inp.mkdir(parents=True)
        out.mkdir()
        diag = review / 'cases' / cid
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
                f'Severe or fatal EnergyPlus diagnostics in What-If case {cid}.')
        require('Completed Successfully' in (diag / 'eplusout.end').read_text(encoding='utf-8', errors='replace'),
                f'Normal EnergyPlus end marker missing for What-If case {cid}.')
        kpis = _extract_kpis(out / 'eplusout.sql', config)
        est_elec_kWh = kpis['total_thermal_kWh'] / cop
        est_cost_SAR = est_elec_kWh * tariff
        rows.append({
            'id': cid,
            'label_ar': sc['label_ar'],
            'label_en': sc['label_en'],
            'param_value': sc['param_value'],
            **kpis,
            'est_elec_kWh': est_elec_kWh,
            'est_annual_cost_SAR': est_cost_SAR,
        })

    base = rows[0]
    base_tot = max(1e-9, base['total_thermal_GJ'])
    for r in rows:
        r['delta_total_GJ'] = r['total_thermal_GJ'] - base['total_thermal_GJ']
        r['delta_total_pct'] = 100.0 * r['delta_total_GJ'] / base_tot
        r['est_savings_SAR'] = base['est_annual_cost_SAR'] - r['est_annual_cost_SAR']

    with (review / 'whatif_results.csv').open('w', encoding='utf-8', newline='') as f:
        fields = [
            'id', 'label_en', 'param_value', 'heating_GJ', 'cooling_GJ', 'total_thermal_GJ',
            'delta_total_pct', 'peak_heating_kW', 'peak_cooling_kW', 'est_elec_kWh',
            'est_annual_cost_SAR', 'est_savings_SAR',
        ]
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)

    _write_whatif_report(review, req, wmeta, rows)
    best = min(rows, key=lambda r: r['total_thermal_GJ'])
    summary = {
        'status': 'workflow_completed',
        'mode': req['mode'],
        'parameter': req['parameter'],
        'assumed_cop': cop,
        'tariff_sar_kwh': tariff,
        'weather': wmeta,
        'base_spec': req['base_spec'],
        'best_id': best['id'],
        'best_label_ar': best['label_ar'],
        'best_label_en': best['label_en'],
        'best_delta_pct': best['delta_total_pct'],
        'best_savings_SAR': best['est_savings_SAR'],
        'rows': rows,
    }
    dump(review / 'whatif_summary.json', summary)
    return summary

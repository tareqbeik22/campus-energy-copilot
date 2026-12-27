"""Generate and verify a student-submitted parametric EnergyPlus box."""

import csv
from html import escape
import json
import math
from pathlib import Path

from reference_inputs import require
from resource_guard import dump, sha
from runtime_resources import verify_engine_paths
from simulate_box import contract_for, read, run_case

# Arabic translations for the known template assumptions from intake.py.
ASSUMPTION_AR = {
    'Single rectangular zone; six opaque surfaces; no windows, infiltration, ventilation, solar, wind or thermal mass.':
        'منطقة مستطيلة واحدة؛ ستة أسطح مصمتة؛ بلا نوافذ أو تسرب هواء أو تهوية أو إشعاع شمسي أو رياح أو كتلة حرارية.',
    'Single rectangular zone with centered SimpleGlazingSystem windows on all four walls; walls, windows, and roof use bundled Ottawa EPW Outdoors boundary (SunExposed, WindExposed); floor stays at 0 C fixed boundary.':
        'منطقة مستطيلة واحدة مع نوافذ SimpleGlazingSystem متمركزة في الجدران الأربعة؛ الجدران والنوافذ والسقف تستخدم الطقس الخارجي المدمج لأوتاوا (مع الشمس والرياح)، وتبقى الأرضية عند الحد الثابت 0°م.',
    'Uniform layer resistance for all six faces, including the floor. The floor is not ground coupled.':
        'مقاومة حرارية موحدة لطبقة الغلاف في جميع الأوجه الستة بما فيها الأرضية، والأرضية غير مقترنة بالتربة.',
    'Separate opaque layer resistances for walls, roof, and floor (not ground coupled); interior longwave radiation exchange is active between surfaces.':
        'مقاومات حرارية مستقلة لطبقة الجدران والسقف والأرضية (الأرضية غير مقترنة بالتربة)، مع تفعيل التبادل الإشعاعي الحراري طويل الموجة بين الأسطح الداخلية.',
    'All six outside boundaries are fixed at 0 C with combined outside film coefficient 10 W/m2-K; fixed inside convection 3 W/m2-K.':
        'جميع الحدود الخارجية الستة ثابتة عند 0°م بمعامل انتقال حراري خارجي مجمّع 10 واط/(م²·كلفن)، وحمل حراري داخلي ثابت 3 واط/(م²·كلفن).',
    'Constant purely convective internal gain; constant heating setpoint; cooling setpoint 25 C; unlimited ideal loads, not electricity.':
        'كسب حراري داخلي حملي ثابت؛ درجة ضبط تدفئة ثابتة؛ درجة ضبط تبريد 25°م؛ أحمال مثالية غير محدودة وليست استهلاكاً كهربائياً.',
    'Three-day January run, 12 timesteps per hour; evaluate the final 48 hours.':
        'محاكاة لمدة ثلاثة أيام في يناير بمعدل 12 خطوة زمنية في الساعة، مع تقييم آخر 48 ساعة.',
    'The bundled Ottawa EPW supplies the run-period weather input. Fixed boundary conditions govern the envelope.':
        'يوفر ملف الطقس المدمج لأوتاوا (EPW) مدخلات فترة التشغيل، بينما تحكم شروط الحدود الثابتة الغلاف الحراري.',
}


def _safe_json(value):
    return json.dumps(value, ensure_ascii=False).replace('</', '<\\/')


def _extract_report_series(csv_path, contract):
    """Read evaluation-period hourly loads and mean per-group convective heat loss from hourly_results.csv."""
    if not csv_path.is_file():
        return [], []
    with csv_path.open('r', encoding='utf-8', newline='') as f:
        rows = list(csv.DictReader(f))
    eval_set = set(contract.get('evaluation_hours', range(25, 73)))
    selected = [r for r in rows if int(float(r.get('hour_index', 0))) in eval_set]
    if not selected:
        return [], []
    hourly = []
    for r in selected:
        hourly.append({
            'hour': int(float(r['hour_index'])),
            'heating_W': float(r['Zone Ideal Loads Zone Sensible Heating Rate']),
            'zone_C': float(r['Zone Mean Air Temperature']),
        })
    n = len(selected)
    def mean_conv(names):
        cols = [f'{name} | Surface Inside Face Convection Heat Gain Rate' for name in names]
        present = [c for c in cols if c in selected[0]]
        if not present:
            return None
        return math.fsum(float(r[c]) for r in selected for c in present) / n

    raw_groups = [
        ('walls', mean_conv(('South', 'East', 'North', 'West'))),
        ('roof', mean_conv(('Roof',))),
        ('floor', mean_conv(('Floor',))),
    ]
    win_names = contract.get('windows', {}).get('names', ())
    if win_names:
        raw_groups.append(('windows', mean_conv(win_names)))
    valid = [(k, v) for k, v in raw_groups if v is not None]
    total_loss = math.fsum(max(0.0, v) for _, v in valid)
    breakdown = [
        {
            'key': k,
            'mean_W': v,
            'loss_W': max(0.0, v),
            'share_pct': (100.0 * max(0.0, v) / total_loss) if total_loss > 1e-9 else 0.0,
        }
        for k, v in valid
    ]
    breakdown.sort(key=lambda item: item['loss_W'], reverse=True)
    return hourly, breakdown


def run_building(package, review, run, draft_dir, draft, config):
    weather = package / 'data/Ottawa_CWEC_2016.epw'
    identity = read(package / 'data/engine_identity.json')
    engine, idd = verify_engine_paths(config, identity)
    require(sha(weather) == identity['weather_sha256'], 'Installed weather identity changed.')
    entry = {'case': 'building', 'inputs': draft['inputs'], 'idf_sha256': draft['model_sha256']}
    contract = contract_for(entry, read(package / 'data/analytical_contract.json'))
    dump(review / 'building_contract.json', {'submitted_inputs': entry['inputs'],
         'draft_id': draft['id'], 'idf_sha256': entry['idf_sha256'],
         'assumptions': draft['assumptions'], 'analytical_contract': contract})
    cases = review / 'cases'
    cases.mkdir()
    result = run_case(entry, contract, engine, idd, weather, identity, draft_dir / 'model.idf',
                      run, cases, config)
    expected = result['expected']['heating_W']
    simulated = result['mean_heating_W']
    hourly_series, surface_breakdown = _extract_report_series(cases / 'building' / 'hourly_results.csv', contract)
    label = 'اجتاز فحوص النموذج المرجعي' if result['passed'] else 'توجد فحوص لم تجتز الحدود'
    assumptions_en = list(draft['assumptions'][:6])
    assumptions_ar = [ASSUMPTION_AR.get(item, item) for item in assumptions_en]
    assumptions = ''.join(f'<li>{escape(item)}</li>' for item in assumptions_ar)
    inputs = ''.join(f'<tr><th scope="row" data-key="{escape(key)}">{escape(key)}</th><td>{value:g}</td></tr>'
                     for key, value in entry['inputs'].items())
    report_data = _safe_json({
        'passed': bool(result['passed']),
        'hours': result['evaluation_hours'],
        'simulated': f'{simulated:.3f}',
        'simulatedNum': simulated,
        'expected': f'{expected:.3f}',
        'expectedNum': expected,
        'maxError': f"{result['maximum_hourly_heating_relative_error_percent']:.4f}",
        'inputs': [[key, f'{value:g}'] for key, value in entry['inputs'].items()],
        'inputsMap': entry['inputs'],
        'hourly': hourly_series,
        'breakdown': surface_breakdown,
        'assumptionsAr': assumptions_ar,
        'assumptionsEn': assumptions_en,
    })
    (review / 'building_report.html').write_text(f'''<!doctype html>
<html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>تقرير محاكاة المبنى</title>
<style>
body{{margin:auto;padding:1.6rem 1rem 3rem;max-width:60rem;background:#f4f6f1;font:1rem/1.65 system-ui,sans-serif;color:#152b2c}}
.header-top{{display:flex;align-items:flex-start;justify-content:space-between;gap:1rem;flex-wrap:wrap}}
.lang-switch{{display:inline-flex;gap:.35rem;flex-shrink:0}}
.lang-switch button{{padding:.35rem .7rem;border:1px solid #0d5a50;border-radius:.4rem;background:#fff;color:#0d5a50;font:inherit;font-size:.92rem;font-weight:600;cursor:pointer}}
.lang-switch button[aria-pressed="true"]{{background:#0d5a50;color:#fff}}
section{{background:#fff;border:1px solid #cbd9cf;border-radius:.8rem;padding:1.15rem;margin-top:1rem}}
.metrics{{display:grid;gap:.8rem;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));margin:.7rem 0}}
.metric{{padding:.65rem .85rem;background:#ecf4ef;border-radius:.5rem}}
.metric strong{{display:block;font-size:1.15rem}}
.fig-wrap{{display:flex;justify-content:center;background:#f8fbf9;border:1px solid #dce4de;border-radius:.6rem;padding:.6rem;margin-top:.5rem}}
.fig-wrap svg{{max-width:100%;height:auto}}
canvas{{display:block;width:100%;height:auto;background:#fbfdfb;border:1px solid #dce4de;border-radius:.5rem;margin-top:.6rem}}
.legend{{display:flex;flex-wrap:wrap;gap:1rem;margin:.4rem 0;font-size:.9rem}}
.legend span{{display:inline-flex;align-items:center;gap:.35rem}}
.swatch{{width:14px;height:4px;display:inline-block;border-radius:2px}}
@media print{{.no-print{{display:none !important}} body{{margin:0;padding:0;background:#fff;max-width:none}} section{{break-inside:avoid}}}}
table{{border-collapse:collapse;width:100%}}
td,th{{padding:.38rem .8rem;border-bottom:1px solid #ccd7d1;text-align:start}} a{{color:#0d5a50}}
</style>
<div class="header-top">
<h1 id="report-heading">تقرير محاكاة النموذج أحادي المنطقة</h1>
<div class="lang-switch no-print" role="group" aria-label="Language / اللغة">
<button id="print-btn" type="button">طباعة / PDF</button>
<button id="lang-ar" type="button" aria-pressed="true">العربية</button>
<button id="lang-en" type="button" aria-pressed="false">English</button>
</div>
</div>
<section>
<div id="kpi-cards" class="metrics"></div>
<p id="summary-line">{label}. متوسط حمل التدفئة المحاكى لآخر {result['evaluation_hours']} ساعة هو <bdi>{simulated:.3f} W</bdi>،
مقابل <bdi>{expected:.3f} W</bdi> حسب الحل التحليلي.</p>
<p id="error-line">أكبر فرق نسبي ساعي <bdi>{result['maximum_hourly_heating_relative_error_percent']:.4f}%</bdi>.
القيم تمثل حمل التدفئة الحراري المثالي.</p>
</section>
<section>
<h2 id="fig-geo-h">الشكل الهندسي للنموذج الحراري</h2>
<div class="fig-wrap"><svg id="geo-svg" viewBox="0 0 420 215" width="420" height="215" dir="ltr" role="img" aria-label="Building diagram"></svg></div>
</section>
<section id="sec-hourly" hidden>
<h2 id="fig-hourly-h">منحنى حمل التدفئة الساعي (آخر 48 ساعة)</h2>
<div id="legend-hourly" class="legend"></div>
<canvas id="chart-hourly" width="840" height="250"></canvas>
</section>
<section id="sec-breakdown" hidden>
<h2 id="fig-bd-h">أين تذهب الحرارة؟ (توزيع الفقد الحراري عبر الغلاف)</h2>
<canvas id="chart-bd" width="840" height="215"></canvas>
</section>
<section>
<h2 id="inputs-heading">المدخلات المعتمدة</h2>
<table id="inputs-table">{inputs}</table>
</section>
<section>
<h2 id="assumptions-heading">افتراضات القالب</h2>
<ul id="assumptions-list">{assumptions}</ul>
<p id="links-line"><a id="link-idf" href="cases/building/model.idf">نموذج IDF</a> · <a id="link-csv" href="cases/building/hourly_results.csv">جداول الساعات CSV</a>
 · <a id="link-checks" href="cases/building/analytical_comparison.json">فحوص المطابقة</a> · <a id="link-contract" href="building_contract.json">مصدر المدخلات</a></p>
</section>
<script>
'use strict';
const DATA = {report_data};
const STORAGE_KEY = 'cec_lang';
const COPY = {{
  ar: {{
    dir: 'rtl',
    title: 'تقرير محاكاة المبنى',
    heading: 'تقرير محاكاة النموذج أحادي المنطقة',
    passed: 'اجتاز فحوص النموذج المرجعي',
    failed: 'توجد فحوص لم تجتز الحدود',
    kpiSim: 'متوسط حمل التدفئة المحاكى',
    kpiExp: 'الحمل التحليلي المرجعي',
    kpiErr: 'أقصى خطأ نسبي ساعي',
    kpiArea: 'مساحة الأرضية والحجم',
    figGeoH: 'الشكل ١: المخطط الهندسي ثلاثي الأبعاد للمبنى',
    figHourlyH: 'الشكل ٢: منحنى حمل التدفئة الساعي خلال فترة التقييم (48 ساعة)',
    figBdH: 'الشكل ٣: أين تذهب الحرارة؟ (متوسط الفقد الحراري عبر عناصر الغلاف)',
    legSim: 'حمل التدفئة المحاكى (EnergyPlus)',
    legRef: 'المرجع التحليلي للحالة المستقرة',
    bdLabels: {{walls: 'الجدران الأربعة', floor: 'الأرضية', roof: 'السقف', windows: 'النوافذ'}},
    summary: (status, d) => status + '. متوسط حمل التدفئة المحاكى لآخر ' + d.hours + ' ساعة هو ',
    summaryMid: '، مقابل ',
    summaryEnd: ' حسب الحل التحليلي.',
    errorPrefix: 'أكبر فرق نسبي ساعي ',
    errorSuffix: '. القيم تمثل حمل التدفئة الحراري المثالي.',
    inputsHeading: 'المدخلات المعتمدة',
    assumptionsHeading: 'افتراضات القالب',
    links: {{idf: 'نموذج IDF', csv: 'جداول الساعات CSV', checks: 'فحوص المطابقة', contract: 'مصدر المدخلات'}},
    labels: {{
      length_m: ['الطول', 'م'],
      width_m: ['العرض', 'م'],
      height_m: ['الارتفاع', 'م'],
      layer_R_m2K_W: ['المقاومة الحرارية لطبقة الغلاف', 'م²·كلفن/واط'],
      wall_R_m2K_W: ['مقاومة طبقة الجدران', 'م²·كلفن/واط'],
      roof_R_m2K_W: ['مقاومة طبقة السقف', 'م²·كلفن/واط'],
      floor_R_m2K_W: ['مقاومة طبقة الأرضية', 'م²·كلفن/واط'],
      window_wwr: ['نسبة النوافذ إلى الجدار (WWR)', ''],
      window_U_W_m2K: ['معامل انتقال الحرارة للنافذة (U)', 'واط/(م²·كلفن)'],
      window_SHGC: ['معامل الكسب الشمسي للنافذة (SHGC)', ''],
      internal_gain_W: ['الكسب الحراري الداخلي', 'واط'],
      heating_setpoint_C: ['درجة ضبط التدفئة', '°م']
    }}
  }},
  en: {{
    dir: 'ltr',
    title: 'Building Simulation Report',
    heading: 'Single-Zone Building Simulation Report',
    passed: 'Passed analytical reference checks',
    failed: 'Some verification checks exceeded tolerance',
    kpiSim: 'Mean Simulated Heating',
    kpiExp: 'Analytical Steady Reference',
    kpiErr: 'Max Hourly Balance Error',
    kpiArea: 'Floor Area & Volume',
    figGeoH: 'Figure 1: 3D Building Geometry Schematic',
    figHourlyH: 'Figure 2: Hourly Heating Load Over the 48-Hour Evaluation Period',
    figBdH: 'Figure 3: Where Does the Heat Go? (Mean Envelope Heat Transfer)',
    legSim: 'Simulated Heating Rate (EnergyPlus)',
    legRef: 'Analytical Steady-State Reference',
    bdLabels: {{walls: 'Exterior Walls', floor: 'Floor', roof: 'Roof', windows: 'Windows'}},
    summary: (status, d) => status + '. Mean simulated heating load over the final ' + d.hours + ' hours is ',
    summaryMid: ', compared with ',
    summaryEnd: ' from the analytical solution.',
    errorPrefix: 'Maximum hourly relative error is ',
    errorSuffix: '. Values represent ideal sensible heating load.',
    inputsHeading: 'Approved Inputs',
    assumptionsHeading: 'Template Assumptions',
    links: {{idf: 'Model IDF', csv: 'Hourly Results CSV', checks: 'Analytical Checks JSON', contract: 'Input Contract JSON'}},
    labels: {{
      length_m: ['Length', 'm'],
      width_m: ['Width', 'm'],
      height_m: ['Height', 'm'],
      layer_R_m2K_W: ['Envelope layer thermal resistance', 'm²·K/W'],
      wall_R_m2K_W: ['Wall layer thermal resistance', 'm²·K/W'],
      roof_R_m2K_W: ['Roof layer thermal resistance', 'm²·K/W'],
      floor_R_m2K_W: ['Floor layer thermal resistance', 'm²·K/W'],
      window_wwr: ['Window-to-wall ratio (WWR)', ''],
      window_U_W_m2K: ['Window U-factor', 'W/(m²·K)'],
      window_SHGC: ['Window SHGC', ''],
      internal_gain_W: ['Internal heat gain', 'W'],
      heating_setpoint_C: ['Heating setpoint', '°C']
    }}
  }}
}};

function bdi(text) {{
  const el = document.createElement('bdi');
  el.textContent = text;
  return el;
}}

function drawGeoSvg(inp) {{
  const svg = document.getElementById('geo-svg');
  const L = Number(inp.length_m) || 15, W = Number(inp.width_m) || 8, H = Number(inp.height_m) || 3;
  const wwr = Number(inp.window_wwr) || 0;
  const scale = Math.min(185 / Math.max(L, 1), 100 / Math.max(W, 1), 78 / Math.max(H, 1));
  const dl = Math.max(55, Math.min(200, L * scale));
  const dw = Math.max(36, Math.min(105, W * scale));
  const dh = Math.max(30, Math.min(82, H * scale));
  const dx = dw * 0.68, dy = dw * 0.42;
  const x0 = Math.round((420 - dl - dx) / 2), y0 = Math.round(172);
  const p = (x, y) => Math.round(x) + ',' + Math.round(y);
  let winSvg = '';
  if (wwr > 0) {{
    const f = Math.min(0.84, Math.sqrt(wwr));
    const fw = dl * f, fh = dh * f, fx = x0 + (dl - fw) / 2, fy = y0 - dh + (dh - fh) / 2;
    const sw = dx * f, sd = dy * f, sh = dh * f;
    const sx = x0 + dl + (dx - sw) / 2, sy = y0 - dh - (dy - sd) / 2 + (dh - sh) / 2;
    winSvg = '<rect x="' + fx.toFixed(1) + '" y="' + fy.toFixed(1) + '" width="' + fw.toFixed(1) + '" height="' + fh.toFixed(1) + '" fill="#6ec5e9" fill-opacity=".8" stroke="#0b4e6b" stroke-width="1.3"/>' +
      '<polygon points="' + p(sx, sy) + ' ' + p(sx + sw, sy - sd) + ' ' + p(sx + sw, sy - sd + sh) + ' ' + p(sx, sy + sh) + '" fill="#55b4dc" fill-opacity=".8" stroke="#0b4e6b" stroke-width="1.3"/>';
  }}
  svg.innerHTML =
    '<polygon points="' + p(x0, y0 - dh) + ' ' + p(x0 + dx, y0 - dh - dy) + ' ' + p(x0 + dl + dx, y0 - dh - dy) + ' ' + p(x0 + dl, y0 - dh) + '" fill="#cde2d6" stroke="#0d5a50" stroke-width="1.6"/>' +
    '<polygon points="' + p(x0 + dl, y0) + ' ' + p(x0 + dl + dx, y0 - dy) + ' ' + p(x0 + dl + dx, y0 - dh - dy) + ' ' + p(x0 + dl, y0 - dh) + '" fill="#a9c9b8" stroke="#0d5a50" stroke-width="1.6"/>' +
    '<rect x="' + x0 + '" y="' + (y0 - dh) + '" width="' + dl.toFixed(1) + '" height="' + dh.toFixed(1) + '" fill="#e4f0e9" stroke="#0d5a50" stroke-width="1.6"/>' +
    winSvg +
    '<text x="' + (x0 + dl / 2).toFixed(1) + '" y="' + (y0 + 18) + '" text-anchor="middle" font-size="12" fill="#152b2c" font-weight="600">L = ' + L + ' m</text>' +
    '<text x="' + (x0 + dl + dx / 2 + 18).toFixed(1) + '" y="' + (y0 - dy / 2 + 12).toFixed(1) + '" text-anchor="start" font-size="12" fill="#152b2c" font-weight="600">W = ' + W + ' m</text>' +
    '<text x="' + (x0 - 8) + '" y="' + (y0 - dh / 2 + 4).toFixed(1) + '" text-anchor="end" font-size="12" fill="#152b2c" font-weight="600">H = ' + H + ' m</text>';
}}

function drawHourlyChart(c) {{
  const sec = document.getElementById('sec-hourly');
  const rows = DATA.hourly || [];
  sec.hidden = !rows.length;
  if (!rows.length) return;
  const leg = document.getElementById('legend-hourly');
  leg.replaceChildren();
  for (const [col, txt] of [['#0d5a50', c.legSim], ['#c05621', c.legRef]]) {{
    const sp = document.createElement('span');
    const sw = document.createElement('i'); sw.className = 'swatch'; sw.style.background = col;
    sp.append(sw, txt);
    leg.append(sp);
  }}
  const canvas = document.getElementById('chart-hourly');
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const vals = rows.map(r => r.heating_W);
  let ymin = Math.min(...vals, DATA.expectedNum), ymax = Math.max(...vals, DATA.expectedNum);
  const span = Math.max(20, ymax - ymin);
  ymin = Math.max(0, ymin - span * 0.18);
  ymax = ymax + span * 0.18;
  const L = 78, R = 24, T = 20, B = 36;
  const W = canvas.width - L - R, H = canvas.height - T - B;
  const xOf = i => L + W * i / Math.max(1, rows.length - 1);
  const yOf = v => T + H * (ymax - v) / (ymax - ymin);
  ctx.font = '12px system-ui';
  ctx.strokeStyle = '#dce4de'; ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {{
    const v = ymin + (ymax - ymin) * k / 4, y = yOf(v);
    ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(L + W, y); ctx.stroke();
    ctx.fillStyle = '#475b56'; ctx.textAlign = 'right';
    ctx.fillText(v.toFixed(0) + ' W', L - 8, y + 4);
  }}
  ctx.fillStyle = '#475b56'; ctx.textAlign = 'center';
  for (let i = 0; i < rows.length; i += 6) {{
    ctx.fillText('H' + rows[i].hour, xOf(i), canvas.height - 12);
  }}
  // Analytical steady-state reference dashed line
  const yRef = yOf(DATA.expectedNum);
  ctx.save(); ctx.setLineDash([7, 5]); ctx.strokeStyle = '#c05621'; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.moveTo(L, yRef); ctx.lineTo(L + W, yRef); ctx.stroke(); ctx.restore();
  // Simulated EnergyPlus curve
  ctx.strokeStyle = '#0d5a50'; ctx.lineWidth = 2.4;
  ctx.beginPath();
  rows.forEach((r, i) => {{ const x = xOf(i), y = yOf(r.heating_W); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); }});
  ctx.stroke();
}}

function drawBreakdownChart(c) {{
  const sec = document.getElementById('sec-breakdown');
  const items = DATA.breakdown || [];
  sec.hidden = !items.length;
  if (!items.length) return;
  const canvas = document.getElementById('chart-bd');
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const maxW = Math.max(1, ...items.map(x => x.loss_W));
  const colors = {{walls: '#0d5a50', floor: '#c05621', roof: '#7c3aed', windows: '#2563eb'}};
  const L = 175, R = 175, T = 20, rowH = 44;
  const W = canvas.width - L - R;
  ctx.font = '13px system-ui';
  items.forEach((item, idx) => {{
    const y = T + idx * rowH;
    const barW = Math.max(4, W * (item.loss_W / maxW));
    ctx.fillStyle = '#152b2c'; ctx.textAlign = 'right';
    ctx.fillText(c.bdLabels[item.key] || item.key, L - 12, y + 20);
    ctx.fillStyle = '#edf3ef'; ctx.fillRect(L, y + 4, W, 24);
    ctx.fillStyle = colors[item.key] || '#0d5a50'; ctx.fillRect(L, y + 4, barW, 24);
    ctx.fillStyle = '#152b2c'; ctx.textAlign = 'left';
    ctx.fillText(item.loss_W.toFixed(1) + ' W (' + item.share_pct.toFixed(1) + '%)', L + W + 10, y + 20);
  }});
}}

function applyLang(lang) {{
  const code = lang === 'en' ? 'en' : 'ar';
  try {{ localStorage.setItem(STORAGE_KEY, code); }} catch {{}}
  const c = COPY[code];
  document.documentElement.lang = code;
  document.documentElement.dir = c.dir;
  document.title = c.title;
  document.getElementById('lang-ar').setAttribute('aria-pressed', String(code === 'ar'));
  document.getElementById('lang-en').setAttribute('aria-pressed', String(code === 'en'));
  document.getElementById('print-btn').textContent = code === 'ar' ? 'طباعة / حفظ PDF' : 'Print / Save PDF';
  document.getElementById('report-heading').textContent = c.heading;
  const inp = DATA.inputsMap || {{}};
  const area = ((inp.length_m || 0) * (inp.width_m || 0)).toFixed(1);
  const vol = ((inp.length_m || 0) * (inp.width_m || 0) * (inp.height_m || 0)).toFixed(1);
  const kpis = document.getElementById('kpi-cards');
  kpis.replaceChildren();
  for (const [lbl, val] of [
    [c.kpiSim, DATA.simulated + ' W'],
    [c.kpiExp, DATA.expected + ' W'],
    [c.kpiErr, DATA.maxError + '%'],
    [c.kpiArea, area + ' m² · ' + vol + ' m³']
  ]) {{
    const div = document.createElement('div'); div.className = 'metric'; div.textContent = lbl;
    const st = document.createElement('strong'); st.textContent = val; div.append(st); kpis.append(div);
  }}
  const summary = document.getElementById('summary-line');
  summary.replaceChildren(c.summary(DATA.passed ? c.passed : c.failed, DATA), bdi(DATA.simulated + ' W'), c.summaryMid, bdi(DATA.expected + ' W'), c.summaryEnd);
  const err = document.getElementById('error-line');
  err.replaceChildren(c.errorPrefix, bdi(DATA.maxError + '%'), c.errorSuffix);
  document.getElementById('fig-geo-h').textContent = c.figGeoH;
  document.getElementById('fig-hourly-h').textContent = c.figHourlyH;
  document.getElementById('fig-bd-h').textContent = c.figBdH;
  drawGeoSvg(inp);
  drawHourlyChart(c);
  drawBreakdownChart(c);
  document.getElementById('inputs-heading').textContent = c.inputsHeading;
  const table = document.getElementById('inputs-table');
  table.replaceChildren();
  for (const [key, value] of DATA.inputs) {{
    const tr = document.createElement('tr');
    const th = document.createElement('th');
    th.scope = 'row';
    const meta = c.labels[key];
    th.textContent = meta ? meta[0] + ' (' + key + ')' : key;
    const td = document.createElement('td');
    td.append(bdi(meta ? value + ' ' + meta[1] : value));
    tr.append(th, td);
    table.append(tr);
  }}
  document.getElementById('assumptions-heading').textContent = c.assumptionsHeading;
  const list = document.getElementById('assumptions-list');
  list.replaceChildren();
  const items = code === 'ar' ? DATA.assumptionsAr : DATA.assumptionsEn;
  for (const item of items) {{
    const li = document.createElement('li');
    li.textContent = item;
    list.append(li);
  }}
  document.getElementById('link-idf').textContent = c.links.idf;
  document.getElementById('link-csv').textContent = c.links.csv;
  document.getElementById('link-checks').textContent = c.links.checks;
  document.getElementById('link-contract').textContent = c.links.contract;
}}

let saved = 'ar';
try {{ const v = localStorage.getItem(STORAGE_KEY); if (v === 'en' || v === 'ar') saved = v; }} catch {{}}
document.getElementById('print-btn').addEventListener('click', () => window.print());
document.getElementById('lang-ar').addEventListener('click', () => applyLang('ar'));
document.getElementById('lang-en').addEventListener('click', () => applyLang('en'));
applyLang(saved);
</script>
</html>''', encoding='utf-8')
    return {'status': 'workflow_completed', 'building': result, 'draft_id': draft['id'],
            'inputs': draft['inputs'], 'model_sha256': draft['model_sha256']}

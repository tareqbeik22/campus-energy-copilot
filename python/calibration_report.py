"""Produce a portable calibration report with local data and model links."""

import json


def _safe_json(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False).replace('</', '<\\/')


def write_report(review, mode, fit, holdout, rows):
    density = fit['selected_density_kg_m3']
    records = fit['candidate_metrics']
    table = ''.join(f'<tr><td>{candidate}</td><td>{records[candidate]["rmse_W"]:.3f}</td>'
                    f'<td>{records[candidate]["bias_W"]:+.3f}</td></tr>'
                    for candidate in fit['training_ranked_densities_kg_m3'])
    residuals = _safe_json([row[3] for row in rows])
    source = 'Bundled synthetic target' if mode == 'bundled_synthetic_demo' else 'User-supplied target'
    first, last = rows[0][0], rows[-1][0]
    meta = _safe_json({
        'mode': mode,
        'rowCount': len(rows),
        'density': density,
        'heatCapacity': f"{fit['selected_areal_heat_capacity_kJ_m2K']:.0f}",
        'holdoutRmse': f"{holdout['rmse_W']:.3f}",
        'holdoutBias': f"{holdout['bias_W']:+.3f}",
        'holdoutMae': f"{holdout['mae_W']:.3f}",
        'first': first,
        'last': last,
    })
    content = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EnergyPlus calibration report</title>
<style>
body{{margin:auto;max-width:58rem;padding:2rem 1rem 3rem;background:#f8fafc;color:#172b37;font:1rem/1.5 system-ui,sans-serif}}
.header-top{{display:flex;align-items:flex-start;justify-content:space-between;gap:1rem;flex-wrap:wrap}}
.lang-switch{{display:inline-flex;gap:.35rem;flex-shrink:0}}
.lang-switch button{{padding:.35rem .7rem;border:1px solid #065960;border-radius:.4rem;background:#fff;color:#065960;font:inherit;font-size:.92rem;font-weight:600;cursor:pointer}}
.lang-switch button[aria-pressed="true"]{{background:#065960;color:#fff}}
@media print{{.no-print{{display:none !important}} body{{background:#fff;padding:0;max-width:none}} section{{break-inside:avoid}}}}
h1,h2{{line-height:1.15}} section{{margin:1.25rem 0;padding:1rem 1.25rem;background:white;border:1px solid #cad7dd;border-radius:.7rem}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}}
th,td{{padding:.55rem;text-align:start;border-bottom:1px solid #cad7dd}}
tbody tr:first-child{{background:#e5f3ee;font-weight:bold}} canvas{{display:block;width:100%;height:auto}} a{{color:#065960}}
ul{{padding-inline-start:1.3em}}
</style>
<div class="header-top">
<h1 id="report-heading">EnergyPlus calibration report</h1>
<div class="lang-switch no-print" role="group" aria-label="Language / اللغة">
<button id="print-btn" type="button">Print / Save PDF</button>
<button id="lang-ar" type="button" aria-pressed="false">العربية</button>
<button id="lang-en" type="button" aria-pressed="true">English</button>
</div>
</div>
<p id="report-subtitle">{source} · Controlled single-zone slab · {len(rows)} hourly values per scenario</p>
<section>
<h2 id="training-heading">Training</h2>
<p id="training-summary">Selected density <strong>{density} kg/m³</strong> · Areal heat capacity {fit['selected_areal_heat_capacity_kJ_m2K']:.0f} kJ/(m²·K)</p>
<table>
<thead><tr><th id="col-density" scope="col">Density (kg/m³)</th><th id="col-rmse" scope="col">RMSE (W)</th><th id="col-bias" scope="col">Bias (W)</th></tr></thead>
<tbody>{table}</tbody>
</table>
</section>
<section>
<h2 id="holdout-heading">Frozen holdout</h2>
<p id="holdout-summary">RMSE <strong>{holdout['rmse_W']:.3f} W</strong> · Bias {holdout['bias_W']:+.3f} W · MAE {holdout['mae_W']:.3f} W</p>
<p id="residual-note">Residual is simulated minus target heating power. Positive values indicate overprediction.</p>
<canvas id="chart" width="820" height="220" role="img" aria-label="Hourly holdout residual in watts by UTC interval">Hourly residuals are available in the holdout comparison CSV.</canvas>
<noscript><p>The residual plot requires JavaScript. The same values are available as CSV.</p></noscript>
<p id="window-note">UTC window {first} to {last}, inclusive. Training and holdout use distinct exterior temperature profiles.</p>
</section>
<section>
<h2 id="files-heading">Files</h2>
<ul>
<li><a id="link-train-idf" href="training_model.idf">Training model IDF</a> <span class="conj">and</span> <a id="link-holdout-idf" href="cases/holdout_frozen_density/model.idf">holdout model IDF</a></li>
<li><a id="link-train-csv" href="training_comparison.csv">Training comparison CSV</a> <span class="conj">and</span> <a id="link-holdout-csv" href="holdout_comparison.csv">holdout comparison CSV</a></li>
<li><a id="link-contract" href="calibration_contract.json">Calibration contract JSON</a> <span class="conj">and</span> <a id="link-fit" href="frozen_training_fit.json">frozen fit JSON</a></li>
</ul>
</section>
<script>
'use strict';
const values = {residuals};
const META = {meta};
const STORAGE_KEY = 'cec_lang';
const COPY = {{
  en: {{
    dir: 'ltr',
    title: 'EnergyPlus calibration report',
    heading: 'EnergyPlus calibration report',
    sourceDemo: 'Bundled synthetic target',
    sourceUpload: 'User-supplied target',
    subtitle: (src, n) => src + ' · Controlled single-zone slab · ' + n + ' hourly values per scenario',
    trainingHeading: 'Training',
    trainingPrefix: 'Selected density ',
    densityUnit: ' kg/m³',
    heatCap: cap => ' · Areal heat capacity ' + cap + ' kJ/(m²·K)',
    colDensity: 'Density (kg/m³)',
    colRmse: 'RMSE (W)',
    colBias: 'Bias (W)',
    holdoutHeading: 'Frozen holdout',
    rmseLabel: 'RMSE ',
    wattUnit: ' W',
    biasMae: (bias, mae) => ' · Bias ' + bias + ' W · MAE ' + mae + ' W',
    residualNote: 'Residual is simulated minus target heating power. Positive values indicate overprediction.',
    chartAria: 'Hourly holdout residual in watts by UTC interval',
    chartZero: '0 W',
    chartFirst: 'First hour',
    chartLast: 'Last hour',
    windowParts: ['UTC window ', ' to ', ', inclusive. Training and holdout use distinct exterior temperature profiles.'],
    filesHeading: 'Files',
    conj: 'and',
    links: {{
      trainIdf: 'Training model IDF',
      holdoutIdf: 'holdout model IDF',
      trainCsv: 'Training comparison CSV',
      holdoutCsv: 'holdout comparison CSV',
      contract: 'Calibration contract JSON',
      fit: 'frozen fit JSON'
    }}
  }},
  ar: {{
    dir: 'rtl',
    title: 'تقرير معايرة EnergyPlus',
    heading: 'تقرير معايرة EnergyPlus',
    sourceDemo: 'الهدف الاصطناعي المدمج',
    sourceUpload: 'ملفات المستخدم',
    subtitle: (src, n) => src + ' · بلاطة مرجعية أحادية المنطقة · ' + n + ' قيمة ساعية لكل سيناريو',
    trainingHeading: 'التدريب',
    trainingPrefix: 'الكثافة المختارة ',
    densityUnit: ' كغ/م³',
    heatCap: cap => ' · السعة الحرارية المساحية ' + cap + ' كيلوجول/(م²·كلفن)',
    colDensity: 'الكثافة (كغ/م³)',
    colRmse: 'RMSE (واط)',
    colBias: 'الانحياز (واط)',
    holdoutHeading: 'التحقق المجمّد (Holdout)',
    rmseLabel: 'RMSE ',
    wattUnit: ' واط',
    biasMae: (bias, mae) => ' · الانحياز ' + bias + ' واط · MAE ' + mae + ' واط',
    residualNote: 'الباقي (Residual) يساوي حمل التدفئة المحاكى مطروحاً منه الحمل المستهدف. القيم الموجبة تعني تقديراً أعلى من الهدف.',
    chartAria: 'الباقي الساعي في التحقق بالواط حسب الفواصل الزمنية UTC',
    chartZero: '0 واط',
    chartFirst: 'الساعة الأولى',
    chartLast: 'الساعة الأخيرة',
    windowParts: ['النافذة الزمنية (UTC) من ', ' إلى ', ' شاملة الطرفين. يستخدم التدريب والتحقق جدولَي حرارة خارجية مختلفَين.'],
    filesHeading: 'الملفات',
    conj: 'و',
    links: {{
      trainIdf: 'نموذج التدريب IDF',
      holdoutIdf: 'نموذج التحقق IDF',
      trainCsv: 'مقارنة التدريب CSV',
      holdoutCsv: 'مقارنة التحقق CSV',
      contract: 'عقد المعايرة JSON',
      fit: 'نتيجة ملاءمة التدريب JSON'
    }}
  }}
}};

function drawChart(cCopy) {{
  const canvas = document.getElementById('chart');
  canvas.setAttribute('aria-label', cCopy.chartAria);
  const c = canvas.getContext('2d');
  c.clearRect(0, 0, canvas.width, canvas.height);
  const peak = Math.max(1e-6, ...values.map(Math.abs));
  const left = 78, width = 720, middle = 104, scale = 75 / peak;
  c.font = '15px system-ui';
  c.fillStyle = '#294953';
  c.textAlign = 'left';
  const number = value => (value < 0.01 || value >= 10000) ? value.toExponential(2) : value.toFixed(2);
  c.fillText('+' + number(peak), 4, 34);
  c.fillText(cCopy.chartZero, 4, middle + 5);
  c.fillText('−' + number(peak), 4, 185);
  c.fillText(cCopy.chartFirst, left, 211);
  c.textAlign = 'right';
  c.fillText(cCopy.chartLast, left + width, 211);
  c.strokeStyle = '#8ea5ae';
  c.lineWidth = 1;
  c.beginPath(); c.moveTo(left, middle); c.lineTo(left + width, middle); c.stroke();
  c.strokeStyle = '#087b71'; c.lineWidth = 2;
  c.beginPath();
  values.forEach((value, index) => {{
    const x = left + width * index / (values.length - 1);
    const y = middle - scale * value;
    if (index === 0) c.moveTo(x, y); else c.lineTo(x, y);
  }});
  c.stroke();
}}

function strong(text) {{
  const el = document.createElement('strong');
  el.textContent = text;
  return el;
}}

function bdi(text) {{
  const el = document.createElement('bdi');
  el.textContent = text;
  return el;
}}

function applyLang(lang) {{
  const code = lang === 'en' ? 'en' : 'ar';
  try {{ localStorage.setItem(STORAGE_KEY, code); }} catch {{}}
  const copy = COPY[code];
  document.documentElement.lang = code;
  document.documentElement.dir = copy.dir;
  document.title = copy.title;
  document.getElementById('lang-ar').setAttribute('aria-pressed', String(code === 'ar'));
  document.getElementById('lang-en').setAttribute('aria-pressed', String(code === 'en'));
  document.getElementById('print-btn').textContent = code === 'ar' ? 'طباعة / حفظ PDF' : 'Print / Save PDF';
  document.getElementById('report-heading').textContent = copy.heading;
  const src = META.mode === 'bundled_synthetic_demo' ? copy.sourceDemo : copy.sourceUpload;
  document.getElementById('report-subtitle').textContent = copy.subtitle(src, META.rowCount);
  document.getElementById('training-heading').textContent = copy.trainingHeading;
  document.getElementById('training-summary').replaceChildren(
    copy.trainingPrefix, strong(META.density + copy.densityUnit), copy.heatCap(META.heatCapacity)
  );
  document.getElementById('col-density').textContent = copy.colDensity;
  document.getElementById('col-rmse').textContent = copy.colRmse;
  document.getElementById('col-bias').textContent = copy.colBias;
  document.getElementById('holdout-heading').textContent = copy.holdoutHeading;
  document.getElementById('holdout-summary').replaceChildren(
    copy.rmseLabel, strong(META.holdoutRmse + copy.wattUnit), copy.biasMae(META.holdoutBias, META.holdoutMae)
  );
  document.getElementById('residual-note').textContent = copy.residualNote;
  document.getElementById('window-note').replaceChildren(
    copy.windowParts[0], bdi(META.first), copy.windowParts[1], bdi(META.last), copy.windowParts[2]
  );
  document.getElementById('files-heading').textContent = copy.filesHeading;
  document.querySelectorAll('.conj').forEach(el => {{ el.textContent = copy.conj; }});
  document.getElementById('link-train-idf').textContent = copy.links.trainIdf;
  document.getElementById('link-holdout-idf').textContent = copy.links.holdoutIdf;
  document.getElementById('link-train-csv').textContent = copy.links.trainCsv;
  document.getElementById('link-holdout-csv').textContent = copy.links.holdoutCsv;
  document.getElementById('link-contract').textContent = copy.links.contract;
  document.getElementById('link-fit').textContent = copy.links.fit;
  drawChart(copy);
}}

let saved = 'ar';
try {{ const v = localStorage.getItem(STORAGE_KEY); if (v === 'en' || v === 'ar') saved = v; }} catch {{}}
document.getElementById('print-btn').addEventListener('click', () => window.print());
document.getElementById('lang-ar').addEventListener('click', () => applyLang('ar'));
document.getElementById('lang-en').addEventListener('click', () => applyLang('en'));
applyLang(saved);
</script>
</html>
"""
    with (review / 'calibration_report.html').open('x', encoding='utf-8') as stream:
        stream.write(content)

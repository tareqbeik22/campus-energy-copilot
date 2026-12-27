"""Grounded Engineering & Gemini AI Result Interpreter for EnergyPlus outputs.

Generates concise Arabic or English interpretations strictly from verified
EnergyPlus simulation JSON summaries (building, annual/chapter2, hvac, whatif,
calibration). Uses Gemini API when an API key is available (env or session-only
input, never written to disk) and falls back cleanly to a deterministic
engineering interpreter when no API key is configured.
"""

import json
import os
import urllib.error
import urllib.request

from pdf_extractor import (
    DEFAULT_GEMINI_MODEL,
    FALLBACK_GEMINI_MODELS,
    GEMINI_API_BASE,
    VERTEX_EXPRESS_API_BASE,
    _format_http_error,
    clean_api_key,
    redact_secret,
)
from reference_inputs import require

INTERPRET_TIMEOUT_SECONDS = 30

INTERPRET_PROMPT = '''You are a senior building energy simulation engineer explaining verified EnergyPlus 24.1.0 results to a university student.

STRICT RULES:
1. Write EVERY text value in the requested language ({lang_name}).
2. Ground EVERY single number strictly in the JSON facts below. NEVER invent, guess, or extrapolate any number not present in the facts.
3. Return ONLY a valid JSON object matching this exact schema:
{{
  "executive_summary": "2-3 concise sentences summarizing the building, climate, and primary EnergyPlus outcome.",
  "key_findings": ["3-4 short bullet points citing exact numbers from the JSON facts."],
  "recommendations": ["3 practical, ranked engineering recommendations tailored to these exact results and climate."],
  "limitations": "1 honest sentence noting model scope/assumptions (e.g. ideal loads vs real HVAC, constant schedule, typical TMYx weather, not measured utility bills)."
}}

VERIFIED ENERGYPLUS FACTS (JSON):
{facts_json}
'''


def compact_facts(kind, report):
    """Extract only compact verified numerical facts (no large hourly arrays or secrets)."""
    if kind == 'building':
        b = report.get('building', {})
        return {
            'workflow': 'single_zone_steady_check',
            'inputs': report.get('inputs', {}),
            'passed_checks': b.get('passed'),
            'simulated_mean_heating_W': round(float(b.get('mean_heating_W', 0.0)), 3),
            'analytical_reference_W': round(float(b.get('expected', {}).get('heating_W', 0.0)), 3),
            'max_hourly_relative_error_pct': b.get('maximum_hourly_heating_relative_error_percent'),
            'envelope_mode': b.get('expected', {}).get('envelope_mode', 'uniform'),
            'has_windows': b.get('expected', {}).get('has_windows', False),
        }
    if kind == 'chapter2':
        bd = report.get('annual_breakdown', {})
        return {
            'workflow': 'annual_dynamic_simulation',
            'weather': report.get('weather', {}).get('display_name', 'Ottawa CWEC 2016'),
            'zones': report.get('zones', 1),
            'spec': report.get('spec', {}),
            'annual': report.get('annual', {}),
            'sbc_compliance': report.get('sbc_compliance'),
            'dominant_mode': bd.get('dominant_mode'),
            'top_driver_key': bd.get('top_loss_key'),
            'top_driver_share_pct': round(float(bd.get('top_loss_share_pct', 0.0)), 1) if bd else None,
            'drivers': [
                {'key': x['key'], 'GJ': round(x['loss_GJ'], 3), 'share_pct': round(x['share_pct'], 1)}
                for x in bd.get('loss_components', [])
            ],
            'totals_GJ': {k: round(v, 3) for k, v in bd.get('totals_GJ', {}).items()},
        }
    if kind == 'hvac':
        sys_facts = {}
        for k, v in report.get('systems', {}).items():
            eu = v.get('end_uses', {})
            nonzero = {
                rn: {c: val for c, val in cols.items() if abs(val) > 1e-4}
                for rn, cols in eu.get('rows', {}).items()
                if any(abs(val) > 1e-4 for val in cols.values())
            }
            sys_facts[k] = {
                'totals_GJ': eu.get('totals', {}),
                'nonzero_end_uses_GJ': nonzero,
                'compliance': v.get('compliance', {}),
            }
        return {
            'workflow': 'hvac_systems_comparison',
            'weather': report.get('weather', {}).get('display_name', 'Ottawa CWEC 2016'),
            'spec': report.get('spec', {}),
            'sbc_compliance': report.get('sbc_compliance'),
            'systems': sys_facts,
        }
    if kind == 'whatif':
        return {
            'workflow': 'whatif_parametric_optimization',
            'mode': report.get('mode'),
            'parameter': report.get('parameter'),
            'weather': report.get('weather', {}).get('display_name', 'Ottawa CWEC 2016'),
            'assumed_cop': report.get('assumed_cop'),
            'tariff_sar_kwh': report.get('tariff_sar_kwh'),
            'rows': [
                {
                    'scenario': r.get('label_en'),
                    'heating_GJ': round(r['heating_GJ'], 2),
                    'cooling_GJ': round(r['cooling_GJ'], 2),
                    'total_GJ': round(r['total_thermal_GJ'], 2),
                    'delta_pct': round(r['delta_total_pct'], 1),
                    'peak_cooling_kW': round(r['peak_cooling_kW'], 2),
                    'est_savings_SAR': round(r['est_savings_SAR'], 1),
                }
                for r in report.get('rows', [])
            ],
        }
    if kind == 'multizone_gbxml':
        m = report.get('model', {})
        r = report.get('results', {})
        return {
            'workflow': 'multizone_3d_gbxml_simulation',
            'building_name': m.get('building_name'),
            'filename': m.get('filename'),
            'translation_mode': m.get('translation_mode'),
            'weather': report.get('weather', {}).get('display_name'),
            'total_zones': r.get('total_zones'),
            'total_floor_area_m2': r.get('total_floor_area_m2'),
            'annual_cooling_kWh': r.get('annual_cooling_kWh'),
            'annual_heating_kWh': r.get('annual_heating_kWh'),
            'thermal_eui_kWh_m2': r.get('thermal_eui_kWh_m2'),
            'estimated_hvac_cost_SAR': r.get('estimated_hvac_cost_SAR'),
            'coupled_interior_pairs': m.get('diagnostics', {}).get('coupled_interior_pairs', 0),
            'windows_translated': m.get('diagnostics', {}).get('windows_translated', 0),
            'hottest_zone': r.get('hottest_zone'),
            'coolest_zone': r.get('coolest_zone'),
            'annual_breakdown': r.get('annual_breakdown'),
            'hvac_end_uses': r.get('hvac_end_uses'),
        }
    if kind == 'monthly_cal':
        return {
            'workflow': 'monthly_utility_bill_ashrae_14_calibration',
            'weather': report.get('weather', {}).get('display_name'),
            'floors': report.get('base_spec', {}).get('floors', 1),
            'schedule_profile': report.get('base_spec', {}).get('schedule_profile'),
            'tariff_sar_kwh': report.get('tariff_sar_kwh'),
            'selected_candidate': report.get('selected_candidate'),
            'metrics_12m': report.get('metrics_12m'),
            'sbc_compliance': report.get('sbc_compliance'),
        }
    if kind == 'ashrae_cal':
        return {
            'workflow': 'ashrae_guideline_14_calibration',
            'filename': report.get('filename'),
            'weather': report.get('weather', {}).get('display_name'),
            'target_column': report.get('csv_meta', {}).get('target_column'),
            'target_unit': report.get('csv_meta', {}).get('target_unit'),
            'calibration_mode': report.get('calibration_mode'),
            'used_csv_setpoints': report.get('used_csv_setpoints'),
            'heating_efficiency': report.get('heating_efficiency'),
            'cooling_cop': report.get('cooling_cop'),
            'selected_candidate': report.get('selected_candidate', {}).get('label_en'),
            'calibration_metrics': report.get('calibration_metrics', {}),
            'validation_metrics': report.get('validation_metrics', {}),
            'season_metrics': report.get('season_metrics', {}),
            'weather_alignment': report.get('weather_alignment', {}),
        }
    # Calibration workflow
    fit = report.get('fit', {})
    holdout = report.get('holdout', {})
    return {
        'workflow': 'thermal_mass_csv_calibration',
        'input_mode': report.get('input_mode'),
        'selected_density_kg_m3': fit.get('selected_density_kg_m3'),
        'selected_areal_heat_capacity_kJ_m2K': fit.get('selected_areal_heat_capacity_kJ_m2K'),
        'holdout_rmse_W': holdout.get('rmse_W'),
        'holdout_bias_W': holdout.get('bias_W'),
    }


def _deterministic_interpret(kind, facts, lang):
    """Rule-based zero-hallucination explanation when no Gemini API key is configured."""
    ar = lang != 'en'
    if kind == 'chapter2':
        a = facts.get('annual', {})
        heat, cool = a.get('heating_GJ', 0.0), a.get('cooling_GJ', 0.0)
        city = facts.get('weather', '')
        mode = facts.get('dominant_mode', 'cooling' if cool > heat else 'heating')
        top_k = facts.get('top_driver_key', 'envelope')
        top_p = facts.get('top_driver_share_pct') or 0.0
        if ar:
            mode_txt = 'التبريد' if mode == 'cooling' else 'التدفئة'
            return {
                'executive_summary': f'في مناخ {city}، يغلب حمل {mode_txt} على المبنى بحمل تبريد سنوي {cool:.2f} GJ وتدفئة {heat:.2f} GJ، مع ذروة تبريد {a.get("peak_cooling_kW", 0):.2f} kW وذروة تدفئة {a.get("peak_heating_kW", 0):.2f} kW.',
                'key_findings': [
                    f'حمل التبريد السنوي يبلغ {cool:.2f} GJ ({a.get("cooling_kWh", 0):.0f} kWh) مقابل تدفئة {heat:.2f} GJ ({a.get("heating_kWh", 0):.0f} kWh).',
                    f'العامل الأكبر المؤثر على الطاقة هو ({top_k}) بنسبة {top_p:.1f}% من إجمالي مسارات الانتقال الحراري.',
                    f'فحص حفظ الطاقة السنوي على 8,760 ساعة يظهر دقة رقمية عالية ({facts.get("totals_GJ", {}).get("balance_residual_GJ", 0):.4f} GJ).',
                ],
                'recommendations': [
                    'اختبر خفض معامل الكسب الشمسي (SHGC) للزجاج أو إضافة تظليل خارجي إذا كان الإشعاع الشمسي مرتفعاً.',
                    'ارفع مقاومة العزل للعنصر الأعلى فقداً/كسباً (الجدران أو السقف أو الأرضية) وقارن الأثر في مختبر «ماذا لو؟».',
                    'راجع الأحمال الداخلية والإضاءة واضبط الثرموستات (+1 إلى +1.5 °م في التبريد) لخفض الذروة السنوية.',
                ],
                'limitations': 'تعتمد هذه النتائج على أحمال مثالية (Ideal Loads) وجدول تشغيل ثابت وملف طقس قياسي TMYx وليست قياسات فاتورة فعلية.',
            }
        return {
            'executive_summary': f'Under {city}, the building is {mode}-dominated with {cool:.2f} GJ annual cooling and {heat:.2f} GJ annual heating (peak cooling {a.get("peak_cooling_kW", 0):.2f} kW, peak heating {a.get("peak_heating_kW", 0):.2f} kW).',
            'key_findings': [
                f'Annual cooling demand is {cool:.2f} GJ ({a.get("cooling_kWh", 0):.0f} kWh) vs heating {heat:.2f} GJ ({a.get("heating_kWh", 0):.0f} kWh).',
                f'The largest thermal driver is "{top_k}" at {top_p:.1f}% of the dominant annual transfer.',
                f'Whole-building 8,760-hour energy conservation residual is {facts.get("totals_GJ", {}).get("balance_residual_GJ", 0):.4f} GJ.',
            ],
            'recommendations': [
                'Evaluate lower window SHGC or exterior shading if solar gain is a major cooling driver.',
                'Increase insulation R-value on the highest-impact envelope component and verify savings in What-If Optimization.',
                'Optimize internal lighting/equipment efficiency and test a +1.5 °C cooling setpoint adjustment.',
            ],
            'limitations': 'Results represent ideal sensible thermal loads under constant schedules and typical TMYx weather, not metered utility bills.',
        }

    if kind == 'hvac':
        s = facts.get('systems', {})
        vav = s.get('packaged_vav', {})
        dx1 = s.get('single_speed_dx', {})
        ideal = s.get('ideal', {})
        city = facts.get('weather', '')
        vav_e = vav.get('totals_GJ', {}).get('Electricity', 0.0)
        vav_g = vav.get('totals_GJ', {}).get('Natural Gas', 0.0)
        dx1_e = dx1.get('totals_GJ', {}).get('Electricity', 0.0)
        dx1_heat_ok = dx1.get('compliance', {}).get('meets_heating', False)
        if ar:
            return {
                'executive_summary': f'في مناخ {city}، استهلك نظام Packaged VAV مقدار {vav_e:.2f} GJ كهرباء و{vav_g:.2f} GJ غاز، مقابل {dx1_e:.2f} GJ كهرباء لنظام 1-Speed DX و{ideal.get("totals_GJ", {}).get("District Cooling", 0):.2f} GJ تبريد مركزي لنظام Ideal.',
                'key_findings': [
                    f'نظام Packaged VAV يخفض استهلاك الكهرباء بمقدار {dx1_e - vav_e:.2f} GJ سنوياً مقارنةً بـ 1-Speed DX بفضل مروحة السرعة المتغيرة.',
                    f'التحقق الشتوي لنظام 1-Speed DX: {"ناجح في هذا المناخ المعتدل شتاءً" if dx1_heat_ok else "يفشل شتاءً لعدم وجود ملف تدفئة"}.',
                    'نظام Ideal Loads يعكس الحمل الحراري الصافي للمبنى بدون مراوح أو كفاءة ضواغط أو هواء خارجي.',
                ],
                'recommendations': [
                    'فضّل أنظمة السرعة المتغيرة (VAV / Inverter) لخفض استهلاك المراوح والضواغط عند الأحمال الجزئية.',
                    'في المناخات الباردة شتاءً، يجب تزويد أنظمة DX بملف تدفئة لضمان تحقيق درجة ضبط الثرموستات.',
                    'قارن منحنيات درجات الحرارة قبل وبعد ملف التبريد للتأكد من عدم الإفراط في التبريد وإعادة التسخين.',
                ],
                'limitations': 'تعتمد المقارنة على أنظمة EnergyPlus محجَّمة تلقائياً (Autosized) بكفاءات افتراضية قياسية وليس بمعدات مصنّع محدد.',
            }
        return {
            'executive_summary': f'Under {city}, Packaged VAV used {vav_e:.2f} GJ electricity + {vav_g:.2f} GJ gas vs {dx1_e:.2f} GJ electricity for 1-Speed DX and {ideal.get("totals_GJ", {}).get("District Cooling", 0):.2f} GJ district cooling for Ideal Loads.',
            'key_findings': [
                f'Packaged VAV reduced electricity use by {dx1_e - vav_e:.2f} GJ/yr relative to constant-volume 1-Speed DX.',
                f'1-Speed DX winter heating compliance: {"met under this mild winter climate" if dx1_heat_ok else "failed in winter because it has no heating coil"}.',
                'Ideal Loads represents pure zone thermal loads without fan power, DX COP, or ventilation penalties.',
            ],
            'recommendations': [
                'Prefer variable-speed fans and multi-stage DX cooling to cut part-load fan and compressor electricity.',
                'Always pair DX cooling loops with heating coils in climates with winter heating demand.',
                'Inspect cooling coil inlet/outlet node curves to minimize overcooling and simultaneous reheat.',
            ],
            'limitations': 'Systems use standard autosized EnergyPlus performance curves and continuous operation schedules rather than manufacturer-specific submittals.',
        }

    if kind == 'whatif':
        rows = facts.get('rows', [])
        best = min(rows, key=lambda r: r['total_GJ']) if rows else {}
        city = facts.get('weather', '')
        if ar:
            return {
                'executive_summary': f'في دراسة «ماذا لو؟» لمناخ {city} عبر {len(rows)} سيناريوهات، حقق خيار «{best.get("scenario", "")}» أفضل نتيجة بخفض {abs(best.get("delta_pct", 0)):.1f}% في الحمل الحراري ووفر تقديري {best.get("est_savings_SAR", 0):.0f} ريال/سنة.',
                'key_findings': [
                    f'انخفض الحمل الإجمالي إلى {best.get("total_GJ", 0):.2f} GJ مع ذروة تبريد {best.get("peak_cooling_kW", 0):.2f} kW.',
                    f'التوفير التقديري محسوب عند COP = {facts.get("assumed_cop", 3.0)} وتعرفة {facts.get("tariff_sar_kwh", 0.18)} ريال/كيلوواط·ساعة.',
                ],
                'recommendations': [
                    'ابدأ بالإجراءات الأعلى أثراً وأقل تكلفة (ضبط الثرموستات وتظليل/زجاج منخفض SHGC) قبل الإجراءات الإنشائية المكلفة.',
                    'استثمر انخفاض ذروة التبريد (Peak kW) لتقليل سعة وتكلفة أجهزة التكييف عند التصميم.',
                    'اختبر الحساسية لمتغير واحد إضافي لتحديد نقطة التناقص في العائد لكل سم عزل.',
                ],
                'limitations': 'تقديرات التكلفة بالريال ناتجة عن قسمة الحمل الحراري المثالي على COP افتراضي ثابت وهي للمقارنة الهندسية الأولية فقط.',
            }
        return {
            'executive_summary': f'Across {len(rows)} What-If scenarios in {city}, "{best.get("scenario", "")}" achieved the largest reduction at {abs(best.get("delta_pct", 0)):.1f}% ({best.get("est_savings_SAR", 0):.0f} SAR/yr estimated savings).',
            'key_findings': [
                f'Best scenario lowered total annual thermal demand to {best.get("total_GJ", 0):.2f} GJ and peak cooling to {best.get("peak_cooling_kW", 0):.2f} kW.',
                f'Cost estimates assume COP = {facts.get("assumed_cop", 3.0)} and tariff = {facts.get("tariff_sar_kwh", 0.18)} SAR/kWh.',
            ],
            'recommendations': [
                'Prioritize low-cost high-impact measures (setpoint optimization and low-SHGC glazing) first.',
                'Leverage peak cooling kW reductions to downsize HVAC equipment capacity during design.',
                'Run a single-parameter sweep on wall/roof R-value to locate diminishing returns.',
            ],
            'limitations': 'SAR savings are comparative estimates derived from ideal thermal loads divided by a fixed assumed COP, not full utility tariff modeling.',
        }

    if kind == 'multizone_gbxml':
        city = facts.get('weather', '')
        nz = facts.get('total_zones', 0)
        area = facts.get('total_floor_area_m2', 0)
        cool = facts.get('annual_cooling_kWh', 0)
        heat = facts.get('annual_heating_kWh', 0)
        eui = facts.get('thermal_eui_kWh_m2', 0)
        hot = facts.get('hottest_zone') or {}
        cold = facts.get('coolest_zone') or {}
        pairs = facts.get('coupled_interior_pairs', 0)
        bd = facts.get('annual_breakdown') or {}
        bd_comps = bd.get('loss_components') or []
        eu = facts.get('hvac_end_uses') or {}
        is_vav = eu.get('hvac_system') == 'packaged_vav'
        d_ar = {
            'people': 'الإشغال البشري', 'lighting': 'الإضاءة الداخلية', 'equipment': 'الأجهزة الكهربائية',
            'window_solar': 'الكسب الشمسي عبر النوافذ', 'window_thermal': 'الانتقال الحراري عبر النوافذ',
            'walls': 'الجدران الخارجية', 'roof': 'السقف', 'floor': 'الأرضية', 'infiltration': 'التسرب الهوائي',
        }
        d_en = {
            'people': 'Occupants (Sensible)', 'lighting': 'Interior Lighting', 'equipment': 'Electric Equipment',
            'window_solar': 'Window Solar Gain', 'window_thermal': 'Window Thermal Conduction',
            'walls': 'Exterior Walls', 'roof': 'Roof', 'floor': 'Ground Floor', 'infiltration': 'Air Infiltration',
        }
        if ar:
            findings = [
                f'أعلى نقطة حرارية ساخنة (Thermal Hotspot): غرفة «{hot.get("display_name", "—")}» بكثافة {hot.get("thermal_eui_kWh_m2", 0):.1f} kWh_th/m²·yr وذروة تبريد {hot.get("peak_cooling_kW", "—")} kW.',
                f'أقل غرفة استهلاكاً: «{cold.get("display_name", "—")}» بكثافة {cold.get("thermal_eui_kWh_m2", 0):.1f} kWh_th/m²·yr بفضل موقعها الداخلي أو انخفاض التعرض الشمسي والأحمال.',
            ]
            if is_vav:
                findings.append(
                    f'استهلاك الكهرباء الفعلي لنظام Packaged VAV + Reheat من EnergyPlus = {eu.get("total_hvac_elec_kWh", 0):,.1f} kWh_e '
                    f'(ضواغط DX: {eu.get("dx_cooling_elec_kWh", 0):,.0f}، مروحة VAV: {eu.get("supply_fan_elec_kWh", 0):,.0f}، إعادة التسخين: {eu.get("vav_reheat_elec_kWh", 0):,.0f}) · '
                    f'معامل الأداء الفعلي Effective COP = {eu.get("effective_system_cop", "—")} · أقصى عدم تلبية تبريد = {eu.get("max_zone_unmet_cooling_hours", 0):.1f} ساعة.'
                )
            if bd_comps:
                top_str = '، '.join(f'{d_ar.get(c["key"], c["key"])} ({c["loss_GJ"]:.1f} GJ · {c["share_pct"]:.1f}%)' for c in bd_comps[:3])
                findings.append(f'أكبر مصادر الحمل الحراري عبر جميع الغرف الـ {nz}: {top_str}.')
            elif not is_vav:
                findings.append(f'التكلفة السنوية التقديرية للتكييف تبلغ {facts.get("estimated_hvac_cost_SAR", 0):,.0f} ريال/سنة مع ربط حراري مباشر عبر {pairs} زوجاً من الجدران والأسقف الداخلية.')
            lim_ar = (
                'يمثل نظام Packaged VAV + Electric Reheat محاكاة فيزيائية حقيقية لضواغط DX ثنائية السرعة ومروحة متغيرة التدفق ووحدات VAV لكل غرفة، مع جدول تشغيل موحّد وطقس TMYx قياسي.'
                if is_vav
                else 'تعتمد المرحلة الأولى على Ideal Loads مستقل لكل غرفة مع ثرموستات منفصل وجدول تشغيل موحّد؛ وتُمثل الأحمال الصافية لكل غرفة قبل فقد المراوح ومجاري الهواء.'
            )
            return {
                'executive_summary': f'اكتملت محاكاة EnergyPlus ثلاثية الأبعاد متعددة المناطق لمبنى «{facts.get("building_name")}» ({nz} غرف، {area:,.1f} م²، {pairs} زوج جدار/سقف داخلي مشترك) تحت طقس {city} بحمل تبريد {cool:,.0f} kWh_th/سنة وتدفئة {heat:,.0f} kWh_th/سنة (Thermal EUI = {eui:.1f} kWh_th/m²·yr).',
                'key_findings': findings,
                'recommendations': [
                    f'وجّه أولوية التحديث والتظليل الخارجي وتقليل أحمال الأجهزة/الإضاءة إلى غرفة «{hot.get("display_name", "—")}» والغرف المتصدرة لقائمة النقاط الساخنة.',
                    'افصل دوائر/مناطق التكييف (Zoning) بين الغرف المحيطية عالية الإشعاع الشمسي والممرات/الغرف الداخلية منخفضة الحمل لتقليل طاقة المراوح وإعادة التسخين.',
                    'نزّل ملف multizone_model.idf وملف multizone_zones.csv لمراجعة الأحمال التفصيلية لكل غرفة وإعادة تشغيلها مباشرة في EnergyPlus.',
                ],
                'limitations': lim_ar,
            }
        findings = [
            f'Top thermal hotspot: "{hot.get("display_name", "—")}" at {hot.get("thermal_eui_kWh_m2", 0):.1f} kWh_th/m²·yr (peak cooling {hot.get("peak_cooling_kW", "—")} kW).',
            f'Lowest-demand zone: "{cold.get("display_name", "—")}" at {cold.get("thermal_eui_kWh_m2", 0):.1f} kWh_th/m²·yr due to core buffering or lower solar/internal gains.',
        ]
        if is_vav:
            findings.append(
                f'Real EnergyPlus Packaged VAV + Reheat electricity = {eu.get("total_hvac_elec_kWh", 0):,.1f} kWh_e '
                f'(DX Cooling {eu.get("dx_cooling_elec_kWh", 0):,.0f}, VAV Fan {eu.get("supply_fan_elec_kWh", 0):,.0f}, Reheat {eu.get("vav_reheat_elec_kWh", 0):,.0f}); '
                f'Effective System COP = {eu.get("effective_system_cop", "—")}; max zone unmet cooling = {eu.get("max_zone_unmet_cooling_hours", 0):.1f} h.'
            )
        if bd_comps:
            top_str = ', '.join(f'{d_en.get(c["key"], c["key"])} ({c["loss_GJ"]:.1f} GJ, {c["share_pct"]:.1f}%)' for c in bd_comps[:3])
            findings.append(f'Top whole-building thermal drivers across all {nz} zones: {top_str}.')
        elif not is_vav:
            findings.append(f'Estimated annual HVAC electricity cost is {facts.get("estimated_hvac_cost_SAR", 0):,.0f} SAR/yr with full inter-zone heat transfer across {pairs} coupled interior pairs.')
        lim_en = (
            'Packaged VAV + Electric Reheat models actual 2-speed DX cooling, variable-speed supply fan, and per-zone VAV reheat terminals under TMYx design weather.'
            if is_vav
            else 'Phase 1 uses independent per-zone Ideal Loads with individual thermostats; values represent pure zone thermal loads prior to fan and duct losses.'
        )
        return {
            'executive_summary': f'Multi-zone 3D EnergyPlus simulation for "{facts.get("building_name")}" ({nz} zones, {area:,.1f} m², {pairs} coupled interior wall/slab pairs) under {city} produced {cool:,.0f} kWh_th/yr cooling and {heat:,.0f} kWh_th/yr heating (Thermal EUI = {eui:.1f} kWh_th/m²·yr).',
            'key_findings': findings,
            'recommendations': [
                f'Target shading, glazing SHGC upgrades, and equipment/lighting efficiency on "{hot.get("display_name", "—")}" and the top-ranked hotspot rooms first.',
                'Separate perimeter high-solar zones from low-load interior/corridor zones to minimize VAV fan and terminal reheat energy.',
                'Download multizone_model.idf and multizone_zones.csv for room-level load schedules or independent EnergyPlus verification.',
            ],
            'limitations': lim_en,
        }

    if kind == 'monthly_cal':
        m = facts.get('metrics_12m') or {}
        sel = facts.get('selected_candidate') or {}
        city = facts.get('weather', '')
        passed = bool(m.get('ashrae_pass'))
        if ar:
            status_txt = 'نجحت ضمن حدود ASHRAE Guideline 14 الشهرية (|NMBE| ≤ 5% وCV(RMSE) ≤ 15%)' if passed else 'لم تحقق بعد حدود ASHRAE Guideline 14 الشهرية (|NMBE| ≤ 5% وCV(RMSE) ≤ 15%)'
            return {
                'executive_summary': f'اكتملت معايرة الـ 12 فاتورة كهرباء شهرية لمبناك ({facts.get("floors", 1)} طابق/طوابق) تحت طقس {city}، والنتيجة {status_txt}.',
                'key_findings': [
                    f'أفضل نموذج فيزيائي في EnergyPlus هو ({sel.get("label_ar", "")}) عند معامل أداء تبريد COP = {sel.get("cooling_cop")} وحمل أساسي {sel.get("baseload_kwh_month", 0):.0f} kWh/شهر.',
                    f'مقاييس ASHRAE 14 الشهرية: NMBE = {m.get("nmbe_pct")}% · CV(RMSE) = {m.get("cv_rmse_pct")}% · معامل التحديد R² = {m.get("r2")}.',
                    f'الاستهلاك السنوي: الفواتير {m.get("observed_annual_kwh", 0):,.0f} kWh مقابل المحاكاة {m.get("simulated_annual_kwh", 0):,.0f} kWh.',
                ],
                'recommendations': [
                    'انقل خصائص الغلاف المختارة (R وCOP) لتقييم وفر التحديثات في مختبر «ماذا لو؟» بحسابات موثوقة للفاتورة.',
                    'إذا كان CV(RMSE) أعلى من 15%، راجع عدد الطوابق وجدول التشغيل (سكني/مكتبي/جامعي) ومساحة النوافذ لتتطابق مع المبنى الفعلي.',
                    'لأعلى دقة ميدانية، استخدم ملف طقس السنة الفعلية (AMY) المطابق لسنة الفواتير بدلاً من سنة TMYx القياسية.',
                ],
                'limitations': 'تعتمد المعايرة الشهرية على 12 قراءة إجمالية وتحويل أحمال EnergyPlus عبر COP ثابت وحمل أساسي شهري منتظم.',
            }
        status_txt = 'passed ASHRAE Guideline 14 monthly limits (|NMBE| <= 5%, CV(RMSE) <= 15%)' if passed else 'did not yet meet ASHRAE Guideline 14 monthly limits (|NMBE| <= 5%, CV(RMSE) <= 15%)'
        return {
            'executive_summary': f'12-month utility bill calibration for your {facts.get("floors", 1)}-floor building under {city} {status_txt}.',
            'key_findings': [
                f'Best physical EnergyPlus candidate: {sel.get("label_en", "")} with Cooling COP = {sel.get("cooling_cop")} and baseload {sel.get("baseload_kwh_month", 0):.0f} kWh/mo.',
                f'ASHRAE 14 Monthly metrics: NMBE = {m.get("nmbe_pct")}%, CV(RMSE) = {m.get("cv_rmse_pct")}%, R² = {m.get("r2")}.',
                f'Annual electricity: Utility {m.get("observed_annual_kwh", 0):,.0f} kWh vs EnergyPlus {m.get("simulated_annual_kwh", 0):,.0f} kWh.',
            ],
            'recommendations': [
                'Use this calibrated envelope and COP as your baseline in What-If Optimization to estimate retrofit bill savings.',
                'If CV(RMSE) > 15%, refine floor count, operating schedule (classroom/office/residential), and glazing area to match the actual building.',
                'For field M&V compliance, pair actual-year (AMY) weather with the exact billing year.',
            ],
            'limitations': 'Monthly bill calibration fits 12 monthly totals using constant Cooling COP and uniform non-HVAC baseload rather than sub-metered hourly loads.',
        }

    if kind == 'ashrae_cal':
        cal = facts.get('calibration_metrics', {})
        val = facts.get('validation_metrics', {})
        wa = facts.get('weather_alignment', {})
        cand = facts.get('selected_candidate', '')
        unit = facts.get('target_unit', 'kWh')
        city = facts.get('weather', '')
        c_nmbe = cal.get('nmbe_pct')
        c_cv = cal.get('cv_rmse_pct')
        v_nmbe = val.get('nmbe_pct')
        v_cv = val.get('cv_rmse_pct')
        passed = bool(cal.get('ashrae_pass') and val.get('ashrae_pass'))
        if ar:
            status_txt = 'نجحت ضمن حدود ASHRAE Guideline 14 (|NMBE| ≤ 10% وCV(RMSE) ≤ 30%)' if passed else 'لم تحقق بعد حدود ASHRAE Guideline 14 الساعية (|NMBE| ≤ 10% وCV(RMSE) ≤ 30%)'
            findings = [
                f'أفضل مرشح EnergyPlus على بيانات التدريب هو ({cand}) بـ RMSE = {cal.get("rmse", 0):.3f} {unit}.',
                f'مقاييس التدريب: NMBE = {c_nmbe}% · CV(RMSE) = {c_cv}% ({cal.get("n", 0)} ساعة).',
                f'مقاييس التحقق المجمّد: NMBE = {v_nmbe}% · CV(RMSE) = {v_cv}% ({val.get("n", 0)} ساعة).',
            ]
            if wa.get('mismatch_warning'):
                findings.append(f'تنبيه مهم: فرق الحرارة الخارجية بين ملف CSV وملف الطقس «{city}» يبلغ {wa.get("mean_abs_diff_C")} °م، وهو السبب الأبرز لارتفاع الخطأ.')
            recs = [
                'تأكد أولاً من رفع ملف الطقس (.epw) المطابق تماماً لموقع وسنة القياس في شريط الطقس العلوي.' if wa.get('mismatch_warning') else 'احتفظ بملف الطقس الحالي لأنه متطابق حرارياً مع بيانات القياس.',
                'طابق أبعاد المبنى ومواصفات الغلاف والأحمال الداخلية في تبويب «تعريف مبناي» ثم اضغط «طبّق مبناي» قبل إعادة المعايرة.',
                'عدّل معامل أداء التبريد (COP) وكفاءة التدفئة أو جرّب نمط معايرة التسرب الهوائي / الكتلة الحرارية لخفض CV(RMSE).',
            ]
            return {
                'executive_summary': f'اكتملت المعايرة الساعية لملف «{facts.get("filename")}» باستخدام EnergyPlus تحت طقس {city}، والنتيجة {status_txt}.',
                'key_findings': findings,
                'recommendations': recs,
                'limitations': 'تعتمد المعايرة السريعة على نموذج أحادي المنطقة بأحمال مثالية محوّلة عبر معامل أداء (COP/كفاءة) ثابتة وليس محاكاة تفصيلية لمنحنيات ضاغط محدد.',
            }
        status_txt = 'passed ASHRAE Guideline 14 hourly limits (|NMBE| <= 10%, CV(RMSE) <= 30%)' if passed else 'did not yet meet ASHRAE Guideline 14 hourly limits (|NMBE| <= 10%, CV(RMSE) <= 30%)'
        findings = [
            f'Best EnergyPlus physical candidate on calibration rows: {cand} (RMSE = {cal.get("rmse", 0):.3f} {unit}).',
            f'Calibration split ({cal.get("n", 0)} h): NMBE = {c_nmbe}%, CV(RMSE) = {c_cv}%.',
            f'Frozen validation split ({val.get("n", 0)} h): NMBE = {v_nmbe}%, CV(RMSE) = {v_cv}%.',
        ]
        if wa.get('mismatch_warning'):
            findings.append(f'Weather mismatch detected: outdoor temperature differs by {wa.get("mean_abs_diff_C")} °C MAE between CSV and "{city}".')
        recs = [
            'Upload the exact matching .epw weather file in the top weather bar before tuning envelope parameters.' if wa.get('mismatch_warning') else 'Keep the current weather file as outdoor temperatures align well with the CSV.',
            'Align building geometry, window area, and internal gains in "My Building" and sync before re-running calibration.',
            'Refine heating efficiency / cooling COP or test infiltration and thermal-mass sweeps to tighten CV(RMSE).',
        ]
        return {
            'executive_summary': f'Hourly EnergyPlus calibration of "{facts.get("filename")}" under {city} {status_txt}.',
            'key_findings': findings,
            'recommendations': recs,
            'limitations': 'This calibration maps EnergyPlus single-zone ideal loads through fixed heating efficiency and cooling COP rather than full equipment performance curves.',
        }

    if kind == 'building':
        inp = facts.get('inputs') or {}
        passed = bool(facts.get('passed_checks'))
        sim_w = float(facts.get('simulated_mean_heating_W', 0.0))
        ref_w = float(facts.get('analytical_reference_W', 0.0))
        err_p = float(facts.get('max_hourly_relative_error_pct', 0.0))
        dims = f"{inp.get('length_m', '—')} × {inp.get('width_m', '—')} × {inp.get('height_m', '—')} m"
        if ar:
            status_txt = 'اجتازت جميع فحوص التحقق التحليلي بنجاح' if passed else 'اكتملت مع تجاوز حدّ الفحص التحليلي للحالة المستقرة'
            return {
                'executive_summary': f'محاكاة التحقق التحليلي لنموذج طابق واحد ({dims}) في EnergyPlus 24.1.0 {status_txt}: متوسط حمل التدفئة المحاكى {sim_w:,.1f} واط مقابل المرجع التحليلي {ref_w:,.1f} واط.',
                'key_findings': [
                    f'نتيجة التحقق: {"متحقق بالكامل (Passed)" if passed else "توجد ملاحظة فحص (Check Failed)"} · أكبر فرق نسبي ساعي {err_p:.3f}%.',
                    f'وضع الغلاف: {facts.get("envelope_mode", "uniform")} · النوافذ: {"مفعّلة" if facts.get("has_windows") else "غير مفعّلة"}.',
                    'ملاحظة: فحص التبويب الأول يختبر طابقاً واحداً مرجعياً؛ للتحليل متعدد الغرف أو الطوابق استخدم قسم Multi-Zone 3D أو التحليل السنوي.',
                ],
                'recommendations': [
                    'انتقل إلى التحليل السنوي أو قسم Multi-Zone 3D لمحاكاة جميع الطوابق والغرف على 8,760 ساعة بملف طقس سعودي.',
                    'قارن أنظمة التكييف الثلاثة في تبويب HVAC لتقدير استهلاك الكهرباء والمراوح الفعلي.',
                    'اختبر تحسينات العزل والزجاج في مختبر «ماذا لو؟».',
                ],
                'limitations': 'يمثل هذا الاختبار تحققاً منضبطاً لطابق واحد مرجعي على 72 ساعة يناير، وليس نموذج المبنى متعدد الغرف الكامل.',
            }
        status_txt = 'passed all analytical verification checks' if passed else 'completed with a steady-state check flag'
        return {
            'executive_summary': f'Single-floor analytical verification ({dims}) in EnergyPlus 24.1.0 {status_txt}: simulated mean heating {sim_w:,.1f} W vs analytical reference {ref_w:,.1f} W.',
            'key_findings': [
                f'Verification status: {"Passed" if passed else "Failed check"} · max hourly relative error {err_p:.3f}%.',
                f'Envelope mode: {facts.get("envelope_mode", "uniform")} · windows: {"enabled" if facts.get("has_windows") else "disabled"}.',
                'Note: Tab 1 steady check validates 1 reference floor; use Multi-Zone 3D or Annual Energy tabs for full multi-storey/multi-room simulation.',
            ],
            'recommendations': [
                'Use Multi-Zone 3D or Annual Energy analysis for a full 8,760-hour climate simulation across all storeys and rooms.',
                'Run HVAC Systems Comparison to evaluate real fan, DX cooling, and heating electricity.',
                'Test envelope and glazing upgrades in What-If Optimization.',
            ],
            'limitations': 'This controlled 72-hour test verifies a single reference floor rather than a multi-zone building or metered utility bills.',
        }

    # Calibration fallback
    if ar:
        return {
            'executive_summary': f'اكتملت محاكاة ({facts.get("workflow")}) بنجاح وفق الأرقام الموثقة من EnergyPlus 24.1.0.',
            'key_findings': [f'{k}: {v}' for k, v in list(facts.items())[:4] if not isinstance(v, dict)],
            'recommendations': [
                'انقل مواصفات مبناك إلى التحليل السنوي لتقييم الأداء على 8,760 ساعة بمدينة حقيقية.',
                'قارن بين أنظمة الـ HVAC الثلاثة لتقدير استهلاك الكهرباء والغاز الفعلي.',
                'اختبر حزمة تحسينات العزل والزجاج في مختبر «ماذا لو؟».',
            ],
            'limitations': 'تمثل هذه النتيجة تحققاً منضبطاً لنموذج مرجعي أحادي المنطقة وليست نموذج مبنى مقاس بالكامل.',
        }
    return {
        'executive_summary': f'Simulation ({facts.get("workflow")}) completed in EnergyPlus 24.1.0.',
        'key_findings': [f'{k}: {v}' for k, v in list(facts.items())[:4] if not isinstance(v, dict)],
        'recommendations': [
            'Sync this building into Annual Energy analysis for a full 8,760-hour climate simulation.',
            'Run HVAC Systems Comparison to evaluate real fan, DX cooling, and heating energy.',
            'Test envelope and glazing upgrades in What-If Optimization.',
        ],
        'limitations': 'This controlled simulation validates the configured model rather than a metered real building.',
    }


def _call_gemini_text(prompt, api_key, model=DEFAULT_GEMINI_MODEL, transport=None):
    is_vertex = api_key.startswith('AQ.')
    body = {
        'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
        'generationConfig': {
            'temperature': 0.2,
            'responseMimeType': 'application/json',
        },
    }
    candidates = [model] + [m for m in FALLBACK_GEMINI_MODELS if m != model]
    last_error = None
    for candidate in candidates:
        base = VERTEX_EXPRESS_API_BASE if is_vertex else GEMINI_API_BASE
        url = f'{base}/{candidate}:generateContent'
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'x-goog-api-key': api_key},
            method='POST',
        )
        try:
            if transport is not None:
                raw_response = transport(req, INTERPRET_TIMEOUT_SECONDS)
            else:
                with urllib.request.urlopen(req, timeout=INTERPRET_TIMEOUT_SECONDS) as resp:
                    raw_response = resp.read()
            payload = json.loads(raw_response.decode('utf-8'))
            text = payload['candidates'][0]['content']['parts'][0]['text']
            parsed = json.loads(text)
            if isinstance(parsed, dict) and 'executive_summary' in parsed:
                return parsed, candidate
            raise ValueError('Gemini returned unexpected JSON structure.')
        except urllib.error.HTTPError as exc:
            err_body = ''
            try:
                err_body = exc.read().decode('utf-8', 'replace')
            except Exception:
                err_body = str(exc.reason or '')
            last_error = ValueError(_format_http_error(exc.code, err_body, api_key))
            if exc.code in (404, 429, 503):
                continue
            raise last_error from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError) as exc:
            last_error = ValueError(redact_secret(str(exc), api_key))
            continue
    raise last_error or ValueError('Gemini interpretation failed.')


def interpret_job_summary(kind, report, *, lang='ar', session_api_key=None, model=DEFAULT_GEMINI_MODEL, transport=None):
    """Return a grounded Arabic or English engineering interpretation for a completed job."""
    lang_code = 'en' if lang == 'en' else 'ar'
    facts = compact_facts(kind, report)
    key = ''
    key_source = None
    try:
        key = clean_api_key(session_api_key)
        if key:
            key_source = 'session_input'
        else:
            env_key = clean_api_key(os.environ.get('GEMINI_API_KEY', ''))
            if env_key:
                key = env_key
                key_source = 'environment'
    except ValueError as exc:
        content = _deterministic_interpret(kind, facts, lang_code)
        return {
            'mode': 'deterministic_fallback',
            'model': 'built-in-engineering-rules',
            'lang': lang_code,
            'api_key_source': 'session_input',
            'fallback_note': str(exc),
            **content,
        }

    if not key:
        content = _deterministic_interpret(kind, facts, lang_code)
        return {
            'mode': 'deterministic',
            'model': 'built-in-engineering-rules',
            'lang': lang_code,
            'api_key_source': 'none',
            **content,
        }

    lang_name = 'Arabic (clear modern engineering Arabic)' if lang_code == 'ar' else 'English'
    prompt = INTERPRET_PROMPT.format(
        lang_name=lang_name,
        facts_json=json.dumps(facts, ensure_ascii=False, indent=2),
    )
    try:
        parsed, used_model = _call_gemini_text(prompt, key, model=model, transport=transport)
        return {
            'mode': 'gemini',
            'model': used_model,
            'lang': lang_code,
            'api_key_source': key_source,
            'executive_summary': str(parsed.get('executive_summary', '')).strip(),
            'key_findings': [str(x).strip() for x in (parsed.get('key_findings') or []) if str(x).strip()],
            'recommendations': [str(x).strip() for x in (parsed.get('recommendations') or []) if str(x).strip()],
            'limitations': str(parsed.get('limitations', '')).strip(),
        }
    except Exception as exc:
        # Never block the student if the external AI service is unavailable: fall back cleanly with note.
        content = _deterministic_interpret(kind, facts, lang_code)
        return {
            'mode': 'deterministic_fallback',
            'model': 'built-in-engineering-rules',
            'lang': lang_code,
            'api_key_source': key_source,
            'fallback_note': redact_secret(str(exc), key),
            **content,
        }

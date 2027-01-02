import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PACKAGE / 'python'))

from multizone_gbxml import (
    build_parametric_multizone_gbxml,
    generate_multizone_idf,
    parse_multizone_gbxml,
    run_multizone_gbxml,
    validate_multizone_options,
)
from repro_bundle import build_repro_bundle_bytes
from weather_epw import parse_epw_bytes


def _two_zone_model_and_weather():
    spec = {
        'layout': 'grid',
        'length_m': 16.0,
        'width_m': 8.0,
        'height_m': 3.0,
        'floors': 1,
        'zones_x': 2,
        'zones_y': 1,
        'wall_R_m2K_W': 2.5,
        'roof_R_m2K_W': 4.0,
        'floor_R_m2K_W': 2.0,
        'window_wwr': 0.25,
        'window_U_W_m2K': 1.95,
        'window_SHGC': 0.26,
        'schedule_profile': 'always_on',
    }
    raw_xml, fname = build_parametric_multizone_gbxml(spec)
    model = parse_multizone_gbxml(raw_xml, fname)
    epw_path = PACKAGE / 'data/weather/SAU_Dhahran_TMYx.epw'
    wmeta = parse_epw_bytes(epw_path.read_bytes(), epw_path.name)
    return spec, raw_xml, model, epw_path, wmeta


class ZoneOverridesTests(unittest.TestCase):
    def test_empty_zone_overrides_is_bit_identical(self):
        _, _, model, _, wmeta = _two_zone_model_and_weather()
        opt_none = validate_multizone_options({'schedule_profile': 'always_on', 'hvac_system': 'ideal_loads'}, model)
        opt_empty = validate_multizone_options(
            {'schedule_profile': 'always_on', 'hvac_system': 'ideal_loads', 'zone_overrides': {}},
            model,
        )
        idf_none = generate_multizone_idf(model, opt_none, wmeta)
        idf_empty = generate_multizone_idf(model, opt_empty, wmeta)
        self.assertEqual(idf_none, idf_empty)

    def test_zone_override_validation_bounds(self):
        _, _, model, _, _ = _two_zone_model_and_weather()
        # Cooling < Heating + 1.0 (against global cooling 24)
        with self.assertRaises(ValueError):
            validate_multizone_options({'zone_overrides': {'sp_f1_x2_y1': {'heating_setpoint_C': 23.5}}}, model)
        # Cooling < Heating + 1.0 (both overridden)
        with self.assertRaises(ValueError):
            validate_multizone_options(
                {'zone_overrides': {'sp_f1_x2_y1': {'heating_setpoint_C': 22.0, 'cooling_setpoint_C': 22.5}}},
                model,
            )
        # Out-of-range LPD, EPD, people, infiltration
        for bad in (
            {'lpd_w_m2': 80.0},
            {'epd_w_m2': -5.0},
            {'people': 900.0},
            {'infiltration_ach': 4.0},
        ):
            with self.assertRaises(ValueError):
                validate_multizone_options({'zone_overrides': {'sp_f1_x2_y1': bad}}, model)

    def test_per_zone_idf_generation_all_hvac_modes(self):
        _, _, model, _, wmeta = _two_zone_model_and_weather()
        sp1, sp2 = model['spaces'][0], model['spaces'][1]
        z1, z2 = sp1['zone_name'], sp2['zone_name']
        ov = {
            sp2['id']: {
                'heating_setpoint_C': 18.0,
                'cooling_setpoint_C': 21.5,
                'lpd_w_m2': 22.5,
                'epd_w_m2': 30.0,
                'people': 25.0,
                'infiltration_ach': 0.9,
            }
        }
        for hvac in ('ideal_loads', 'ptac_split', 'packaged_vav'):
            with self.subTest(hvac=hvac):
                opts = validate_multizone_options(
                    {'schedule_profile': 'always_on', 'hvac_system': hvac, 'zone_overrides': ov},
                    model,
                )
                idf = generate_multizone_idf(model, opts, wmeta)
                self.assertIn(f'ThermostatSetpoint:DualSetpoint,{z2}_DualSP,{z2}_HeatSP,{z2}_CoolSP;', idf)
                self.assertIn(f'Schedule:Constant,{z2}_CoolSP,Temperature,21.50;', idf)
                self.assertIn(f'Schedule:Constant,{z2}_HeatSP,Temperature,18.00;', idf)
                self.assertIn(f'{z2}_DualSP;', idf)
                # Zone 1 stays on shared default Dual_Setpoint_Obj
                self.assertNotIn(f'{z1}_DualSP', idf)
                self.assertIn('Dual_Setpoint_Obj;', idf)
                # Custom loads applied only to Zone 2
                self.assertIn('22.500,            !- Watts per Floor Area {W/m2}', idf)
                self.assertIn('30.000,            !- Watts per Floor Area {W/m2}', idf)
                self.assertIn('25.00,         !- Number of People', idf)
                self.assertIn('0.9000,          !- Air Changes per Hour', idf)

    def test_live_energyplus_two_zone_override_changes_target_zone_cooling(self):
        spec, raw_xml, model, epw_path, wmeta = _two_zone_model_and_weather()
        sp1, sp2 = model['spaces'][0], model['spaces'][1]
        cfg = json.loads((PACKAGE / 'data/settings.json').read_text(encoding='utf-8'))
        payload = {
            'raw_bytes': raw_xml,
            'filename': 'two_zone.xml',
            'options': {
                'schedule_profile': 'always_on',
                'hvac_system': 'ideal_loads',
                'heating_setpoint_C': 19.0,
                'cooling_setpoint_C': 26.0,
                'zone_overrides': {
                    sp2['id']: {
                        'cooling_setpoint_C': 21.0,
                        'lpd_w_m2': 25.0,
                        'epd_w_m2': 30.0,
                        'people': 30.0,
                    }
                },
            },
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            jrev, jrun = Path(td) / 'rev', Path(td) / 'run'
            jrev.mkdir()
            jrun.mkdir()
            summary = run_multizone_gbxml(PACKAGE, jrev, jrun, payload, cfg, weather_path=epw_path, weather_meta=wmeta)
            self.assertEqual(summary['status'], 'workflow_completed', summary.get('error'))
            self.assertIn(sp2['id'], summary['options']['zone_overrides'])
            zlist = summary['results'].get('zones') or []
            zones = {z['zone_name']: z for z in zlist}
            self.assertIn(sp1['zone_name'], zones)
            self.assertIn(sp2['zone_name'], zones)
            c1 = float(zones[sp1['zone_name']]['cooling_kWh'])
            c2 = float(zones[sp2['zone_name']]['cooling_kWh'])
            self.assertGreater(c2, c1, f'Expected overridden Zone 2 ({c2} kWh) > Zone 1 ({c1} kWh)')
            # GAP-1: model['spaces'] reflects effective overridden values
            smap = {s['id']: s for s in summary['model']['spaces']}
            self.assertEqual(smap[sp2['id']]['lpd_w_m2'], 25.0)
            self.assertEqual(smap[sp2['id']]['epd_w_m2'], 30.0)
            self.assertEqual(smap[sp2['id']]['people'], 30.0)
            self.assertEqual(smap[sp2['id']]['cooling_setpoint_C'], 21.0)
            self.assertTrue(smap[sp2['id']]['customized'])
            self.assertFalse(smap[sp1['id']]['customized'])
            # GAP-5: HTML report explicitly lists per-zone overrides
            rep = (jrev / 'multizone_report.html').read_text(encoding='utf-8')
            self.assertIn('Per-Zone Custom Overrides', rep)
            self.assertIn(sp2['id'], rep)
            # GAP-3: Repro bundle documents zone_overrides with student_input provenance
            zbytes = build_repro_bundle_bytes(
                'job_001', 'multizone_gbxml', jrev, jrun,
                weather_path=epw_path, weather_meta=wmeta, job_summary=summary,
            )
            with zipfile.ZipFile(io.BytesIO(zbytes), 'r') as zf:
                acsv = zf.read('assumptions.csv').decode('utf-8')
                self.assertIn('zone_overrides', acsv)
                self.assertIn('lighting_power_density,', acsv)
                self.assertIn('student_input', acsv)

    def test_zone_override_rejects_excessive_count_and_long_key(self):
        _, _, model, _, _ = _two_zone_model_and_weather()
        too_many = {f'z_{i}': {'lpd_w_m2': 10.0} for i in range(201)}
        with self.assertRaises(ValueError):
            validate_multizone_options({'zone_overrides': too_many}, model)
        with self.assertRaises(ValueError):
            validate_multizone_options({'zone_overrides': {'a' * 81: {'lpd_w_m2': 10.0}}}, model)


if __name__ == '__main__':
    unittest.main()

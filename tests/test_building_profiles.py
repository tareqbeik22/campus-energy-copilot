"""Unit tests for Saudi operating schedules, 4-facade glazing, shading, and SBC 601/602."""

from pathlib import Path
import sys
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from building_profiles import (
    evaluate_sbc_compliance,
    infer_sbc_climate_zone,
    overhang_idf,
    schedule_compact_idf,
)
from chapter2_lab import generate_lab_idf
from hvac_lab import generate_hvac_idf
from whatif_lab import validate_whatif_request


class BuildingProfilesTests(unittest.TestCase):
    def test_saudi_schedule_compact_generation(self):
        self.assertEqual(schedule_compact_idf('always_on', 20, 25), '')
        for prof in ('saudi_classroom', 'saudi_office', 'saudi_residential'):
            idf = schedule_compact_idf(prof, 20.0, 24.0)
            self.assertIn('Schedule:Compact,', idf)
            self.assertIn('OccLights Schedule', idf)
            self.assertIn('Heating Setpoint', idf)
            self.assertIn('Cooling Setpoint', idf)
            self.assertIn('Sunday Monday Tuesday Wednesday Thursday', idf)

    def test_overhang_idf_emits_all_windows(self):
        self.assertEqual(overhang_idf(['South Window'], 0.0), '')
        idf = overhang_idf(['South Window', 'East Window', 'West Window'], 1.0)
        self.assertEqual(idf.count('Shading:Overhang,'), 3)
        self.assertIn('East Window Overhang', idf)

    def test_sbc_compliance_zone1_and_zone3(self):
        riyadh = {'id': 'sau_riyadh', 'city': 'Riyadh', 'elevation_m': 612.0, 'annual_mean_C': 26.9}
        abha = {'id': 'sau_abha', 'city': 'Abha', 'elevation_m': 2090.3, 'annual_mean_C': 19.9}
        self.assertEqual(infer_sbc_climate_zone(riyadh)[0], 'Zone 1')
        self.assertEqual(infer_sbc_climate_zone(abha)[0], 'Zone 3')

        # Poorly insulated building fails SBC 601 Zone 1
        weak = {
            'envelope_type': 'custom', 'schedule_profile': 'saudi_classroom',
            'wall_R_m2K_W': 0.8, 'roof_R_m2K_W': 1.2, 'floor_R_m2K_W': 1.0,
            'window_U_W_m2K': 3.5, 'window_SHGC': 0.65, 'overhang_depth_m': 0.0,
            'length_m': 15.0, 'width_m': 8.0, 'height_m': 3.0, 'window_width_m': 4.0, 'window_height_m': 1.75,
        }
        res_fail = evaluate_sbc_compliance(weak, weather_meta=riyadh)
        self.assertEqual(res_fail['code'], 'SBC 601')
        self.assertFalse(res_fail['overall_pass'])
        self.assertLess(res_fail['passed_count'], res_fail['total_checks'])

        # Well-insulated building with compliant raw SHGC (0.24 <= 0.25) passes SBC 601 Zone 1 (6/6)
        good = {
            'envelope_type': 'custom', 'schedule_profile': 'saudi_classroom',
            'wall_R_m2K_W': 3.0, 'roof_R_m2K_W': 4.5, 'floor_R_m2K_W': 2.5,
            'window_U_W_m2K': 1.8, 'window_SHGC': 0.24, 'overhang_depth_m': 1.0,
            'length_m': 15.0, 'width_m': 8.0, 'height_m': 3.0, 'window_width_m': 4.0, 'window_height_m': 1.75,
        }
        res_pass = evaluate_sbc_compliance(good, weather_meta=riyadh)
        self.assertTrue(res_pass['overall_pass'])
        self.assertEqual(res_pass['passed_count'], 6)
        self.assertFalse(res_pass['overhang_credit_applied'])
        self.assertIn('لم يُحتسب أثر الكاسرة', res_pass['summary_ar'])
        self.assertIn('not credited', res_pass['summary_en'])

        # Residential profile auto-selects SBC 602
        res_abha = evaluate_sbc_compliance({**good, 'schedule_profile': 'saudi_residential'}, weather_meta=abha)
        self.assertEqual(res_abha['code'], 'SBC 602')
        self.assertEqual(res_abha['climate_zone'], 'Zone 3')

    def test_chapter2_hvac_and_whatif_support_phase1_features(self):
        spec = {
            'envelope_type': 'custom',
            'schedule_profile': 'saudi_classroom',
            'north_axis_deg': 90.0,
            'overhang_depth_m': 0.8,
            'east_window_width_m': 2.0,
            'west_window_width_m': 2.0,
            'north_window_width_m': 2.5,
            'lighting_W': 400.0,
        }
        ch2_idf, _ = generate_lab_idf(PACKAGE, spec)
        for token in ('East Window', 'West Window', 'North Window', 'Shading:Overhang', 'OccLights Schedule', '90.0'):
            self.assertIn(token, ch2_idf)

        hvac_idf, _ = generate_hvac_idf('packaged_vav', spec)
        for token in ('East Window', 'West Window', 'North Window', 'Shading:Overhang', 'OccLights Schedule'):
            self.assertIn(token, hvac_idf)

        wi_ov = validate_whatif_request({'mode': 'single_param', 'parameter': 'overhang_depth_m', 'values': [0, 0.5, 1.0]})
        self.assertEqual([s['param_value'] for s in wi_ov['scenarios']], [0.0, 0.5, 1.0])
        wi_na = validate_whatif_request({'mode': 'single_param', 'parameter': 'north_axis_deg', 'values': [0, 90, 180, 270]})
        self.assertEqual(len(wi_na['scenarios']), 4)


if __name__ == '__main__':
    unittest.main()

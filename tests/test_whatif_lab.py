"""Verify What-If parametric sweep validation and Session integration."""

from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from serve_calibration import Session
from whatif_lab import validate_whatif_request


class WhatIfLabTests(unittest.TestCase):
    def test_builds_five_scenario_retrofit_package(self):
        req = validate_whatif_request({
            'mode': 'retrofit_package',
            'base_spec': {'length_m': 15.0, 'width_m': 8.0, 'height_m': 3.0, 'wall_R_m2K_W': 2.0, 'roof_R_m2K_W': 3.0},
            'assumed_cop': 3.2,
            'tariff_sar_kwh': 0.18,
        })
        self.assertEqual([s['id'] for s in req['scenarios']], ['baseline', 'low_e', 'insulation', 'setpoint', 'combined'])
        self.assertEqual(req['scenarios'][1]['spec']['window_SHGC'], 0.25)
        self.assertGreater(req['scenarios'][2]['spec']['wall_R_m2K_W'], 2.0)
        self.assertGreater(req['scenarios'][3]['spec']['cooling_setpoint_C'], 25.0)

    def test_validates_single_param_sweep_and_rejects_bad_values(self):
        req = validate_whatif_request({
            'mode': 'single_param',
            'parameter': 'cooling_setpoint_C',
            'values': [22, 24, 25, 27],
        })
        self.assertEqual([s['param_value'] for s in req['scenarios']], [22.0, 24.0, 25.0, 27.0])
        with self.assertRaisesRegex(ValueError, 'between 2 and 6'):
            validate_whatif_request({'mode': 'single_param', 'parameter': 'window_SHGC', 'values': [0.5]})
        with self.assertRaisesRegex(ValueError, 'outside'):
            validate_whatif_request({'mode': 'single_param', 'parameter': 'window_SHGC', 'values': [0.2, 1.5]})

    def test_session_starts_and_records_whatif_job(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def fake_whatif(review, run, payload):
                (review / 'whatif_report.html').write_text('<html></html>', encoding='utf-8')
                (review / 'whatif_results.csv').write_text('id,cooling_GJ\n', encoding='utf-8')
                return {
                    'status': 'workflow_completed',
                    'mode': payload['mode'],
                    'parameter': None,
                    'weather': {'display_name': 'Riyadh'},
                    'best_label_ar': 'الحزمة المدمجة',
                    'best_label_en': 'Combined',
                    'best_delta_pct': -35.0,
                    'best_savings_SAR': 310.0,
                    'rows': [
                        {'id': 'baseline', 'label_ar': 'أساسي', 'label_en': 'Baseline', 'heating_GJ': 0.0,
                         'cooling_GJ': 40.0, 'total_thermal_GJ': 40.0, 'delta_total_pct': 0.0,
                         'peak_cooling_kW': 4.0, 'est_savings_SAR': 0.0},
                        {'id': 'combined', 'label_ar': 'مدمج', 'label_en': 'Combined', 'heating_GJ': 0.0,
                         'cooling_GJ': 26.0, 'total_thermal_GJ': 26.0, 'delta_total_pct': -35.0,
                         'peak_cooling_kW': 2.7, 'est_savings_SAR': 310.0},
                    ],
                }

            session = Session(root / 'review', root / 'raw', None, package=PACKAGE, execute_whatif=fake_whatif)
            session.start_whatif({'mode': 'retrofit_package'})
            session.worker.join(3)
            job = session.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'whatif')
            self.assertEqual(job['status'], 'workflow_completed')
            self.assertIn('whatif-report', job['downloads'])
            self.assertIn('whatif-csv', job['downloads'])
            self.assertAlmostEqual(job['best_delta_pct'], -35.0)


if __name__ == '__main__':
    unittest.main()

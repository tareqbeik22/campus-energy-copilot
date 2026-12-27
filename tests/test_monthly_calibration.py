"""Unit tests for 12-month utility bill calibration and multi-story floors multiplier."""

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from ai_interpreter import interpret_job_summary
from chapter2_lab import generate_lab_idf
from hvac_lab import generate_hvac_idf
from monthly_calibration import monthly_ashrae_metrics, validate_monthly_request
from serve_calibration import Session


class MonthlyCalibrationTests(unittest.TestCase):
    def test_monthly_ashrae_14_pass_and_fail(self):
        obs = [1000, 1050, 1300, 1800, 2500, 3000, 3300, 3200, 2700, 2000, 1400, 1050]
        # Tight fit within |NMBE| <= 5% and CV(RMSE) <= 15%
        sim_good = [v * 1.02 for v in obs]
        m_good = monthly_ashrae_metrics(obs, sim_good)
        self.assertTrue(m_good['nmbe_pass'])
        self.assertTrue(m_good['cv_rmse_pass'])
        self.assertTrue(m_good['ashrae_pass'])
        self.assertGreater(m_good['r2'], 0.98)

        # Large 25% bias fails both monthly thresholds
        sim_bad = [v * 0.75 for v in obs]
        m_bad = monthly_ashrae_metrics(obs, sim_bad)
        self.assertFalse(m_bad['nmbe_pass'])
        self.assertFalse(m_bad['cv_rmse_pass'])
        self.assertFalse(m_bad['ashrae_pass'])

    def test_validate_monthly_request_and_floors_multiplier(self):
        req = validate_monthly_request({
            'monthly_kwh': [1000] * 12,
            'base_spec': {'floors': 4, 'schedule_profile': 'saudi_classroom'},
            'tariff_sar_kwh': 0.18,
        })
        self.assertEqual(req['base_spec']['floors'], 4)
        self.assertEqual(len(req['monthly_kwh']), 12)

        with self.assertRaises(ValueError):
            validate_monthly_request({'monthly_kwh': [1000] * 11})
        with self.assertRaises(ValueError):
            validate_monthly_request({'monthly_kwh': [0] * 12})
        with self.assertRaises(ValueError):
            validate_monthly_request({'monthly_kwh': [1000] * 12, 'base_spec': {'floors': 15}})

        ch2_idf, sp = generate_lab_idf(PACKAGE, {'floors': 3})
        self.assertEqual(sp['floors'], 3)
        # N-09 (A-05): 3 floors -> Ground (mult=1) + Mid (mult=1, Adiabatic) + Top (mult=1, Adiabatic floor).
        self.assertIn('Ottawa Zone Mid', ch2_idf)
        self.assertIn('Ottawa Zone Top', ch2_idf)
        self.assertIn('Adiabatic', ch2_idf)
        ch2_idf5, _ = generate_lab_idf(PACKAGE, {'floors': 5})
        self.assertIn('3,  !- Multiplier', ch2_idf5)

        hvac_idf, _ = generate_hvac_idf('packaged_vav', {'floors': 3})
        self.assertIn('0, 0, 0, 0, 1, 3,', hvac_idf)

    def test_session_monthly_cal_and_ai_interpret(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            review, run = root / 'review', root / 'run'
            review.mkdir()
            run.mkdir()

            def fake_monthly(job_review, _job_run, payload):
                (job_review / 'monthly_calibration_report.html').write_text('<html>ok</html>', encoding='utf-8')
                (job_review / 'monthly_calibration_comparison.csv').write_text('m,obs,sim\n1,1000,1010\n', encoding='utf-8')
                summary = {
                    'status': 'workflow_completed',
                    'workflow': 'monthly_bill_ashrae_calibration',
                    'weather': {'id': 'sau_riyadh', 'display_name': 'الرياض (Riyadh)'},
                    'base_spec': {'floors': 2, 'schedule_profile': 'saudi_classroom'},
                    'tariff_sar_kwh': 0.18,
                    'selected_candidate': {
                        'rank': 1, 'label_ar': 'الأساس', 'label_en': 'Baseline',
                        'cooling_cop': 3.0, 'baseload_kwh_month': 400.0,
                    },
                    'metrics_12m': {
                        'n': 12, 'observed_annual_kwh': 24000.0, 'simulated_annual_kwh': 24000.0,
                        'nmbe_pct': 0.0, 'cv_rmse_pct': 9.5, 'r2': 0.94,
                        'nmbe_pass': True, 'cv_rmse_pass': True, 'ashrae_pass': True,
                    },
                    'monthly_rows': [
                        {'month': 1, 'month_ar': 'يناير', 'month_en': 'Jan',
                         'observed_kwh': 1000.0, 'simulated_total_kwh': 1010.0,
                         'cooling_elec_kwh': 200.0, 'heating_elec_kwh': 0.0, 'internal_and_base_kwh': 810.0},
                    ],
                    'top_candidates': [],
                }
                (job_review / 'monthly_calibration_summary.json').write_text(json.dumps(summary), encoding='utf-8')
                return summary

            session = Session(review, run, lambda *a: None, execute_monthly_cal=fake_monthly)
            session.start_monthly_cal({'monthly_kwh': [1000] * 12, 'base_spec': {'floors': 2}})
            for _ in range(50):
                snap = session.snapshot()
                if snap['jobs'] and snap['jobs'][0]['status'] != 'running':
                    break
                time.sleep(0.02)
            job = session.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'monthly_cal')
            self.assertEqual(job['status'], 'workflow_completed')
            self.assertIn('monthly-report', job['downloads'])
            self.assertIn('monthly-csv', job['downloads'])
            self.assertIn('monthly-summary', job['downloads'])

            rep = json.loads((review / 'jobs/job_001/summary.json').read_text(encoding='utf-8'))
            interp_ar = interpret_job_summary('monthly_cal', rep, lang='ar')
            self.assertIn('ASHRAE Guideline 14', interp_ar['executive_summary'])
            interp_en = interpret_job_summary('monthly_cal', rep, lang='en')
            self.assertIn('passed ASHRAE Guideline 14 monthly limits', interp_en['executive_summary'])


if __name__ == '__main__':
    unittest.main()

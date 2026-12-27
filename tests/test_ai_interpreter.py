"""Verify grounded AI & deterministic EnergyPlus result interpretation and key safety."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from ai_interpreter import interpret_job_summary
from serve_calibration import Session


class AiInterpreterTests(unittest.TestCase):
    def setUp(self):
        self._old_env = os.environ.pop('GEMINI_API_KEY', None)

    def tearDown(self):
        if self._old_env is not None:
            os.environ['GEMINI_API_KEY'] = self._old_env

    def test_deterministic_interpretation_works_offline_in_ar_and_en(self):
        sample = {
            'zones': 1,
            'weather': {'display_name': 'Dhahran, SAU'},
            'spec': {'length_m': 12.2, 'width_m': 6.1, 'height_m': 2.7},
            'annual': {'heating_GJ': 0.01, 'heating_kWh': 3.0, 'cooling_GJ': 34.14, 'cooling_kWh': 9483.0,
                       'peak_heating_kW': 0.1, 'peak_cooling_kW': 3.5},
            'annual_breakdown': {
                'dominant_mode': 'cooling',
                'top_loss_key': 'internal_gain',
                'top_loss_share_pct': 35.1,
                'loss_components': [{'key': 'internal_gain', 'loss_GJ': 12.6, 'share_pct': 35.1}],
                'totals_GJ': {'balance_residual_GJ': 0.001},
            },
        }
        ar = interpret_job_summary('chapter2', sample, lang='ar')
        self.assertEqual(ar['mode'], 'deterministic')
        self.assertIn('34.14', ar['executive_summary'])
        self.assertEqual(len(ar['recommendations']), 3)

        en = interpret_job_summary('chapter2', sample, lang='en')
        self.assertEqual(en['mode'], 'deterministic')
        self.assertIn('34.14', en['executive_summary'])

    def test_gemini_transport_and_secret_redaction_on_fallback(self):
        captured = {}

        def fake_ok(req, timeout):
            captured['url'] = req.full_url
            captured['header'] = req.get_header('X-goog-api-key')
            payload = {
                'executive_summary': 'Cooling dominates at 31.85 GJ in Riyadh.',
                'key_findings': ['Cooling is 31.85 GJ.'],
                'recommendations': ['Reduce window SHGC to 0.25.'],
                'limitations': 'Ideal loads simulation.',
            }
            return json.dumps({
                'candidates': [{'content': {'parts': [{'text': json.dumps(payload)}]}}]
            }).encode('utf-8')

        sample = {'mode': 'retrofit_package', 'weather': {'display_name': 'Riyadh'}, 'rows': []}
        res = interpret_job_summary('whatif', sample, lang='en', session_api_key='AQ.testSecretVertexKey', transport=fake_ok)
        self.assertEqual(res['mode'], 'gemini')
        self.assertIn('aiplatform.googleapis.com', captured['url'])
        self.assertEqual(captured['header'], 'AQ.testSecretVertexKey')
        self.assertIn('31.85', res['executive_summary'])

        def fake_fail(req, timeout):
            raise TimeoutError('timeout with key AQ.testSecretVertexKey')

        fb = interpret_job_summary('whatif', sample, lang='ar', session_api_key='AQ.testSecretVertexKey', transport=fake_fail)
        self.assertEqual(fb['mode'], 'deterministic_fallback')
        self.assertNotIn('AQ.testSecretVertexKey', json.dumps(fb))
        self.assertIn('[REDACTED]', fb['fallback_note'])

    def test_session_interpret_job_saves_audit_without_api_key(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def fake_whatif(review, run, payload):
                return {
                    'status': 'workflow_completed',
                    'mode': 'retrofit_package',
                    'parameter': None,
                    'weather': {'display_name': 'Riyadh'},
                    'best_label_ar': 'المدمجة', 'best_label_en': 'Combined',
                    'best_delta_pct': -30.0, 'best_savings_SAR': 250.0,
                    'rows': [{'id': 'baseline', 'label_en': 'Baseline', 'heating_GJ': 0.0, 'cooling_GJ': 40.0,
                              'total_thermal_GJ': 40.0, 'delta_total_pct': 0.0, 'peak_cooling_kW': 4.0, 'est_savings_SAR': 0.0}],
                }

            session = Session(root / 'review', root / 'raw', None, package=PACKAGE, execute_whatif=fake_whatif)
            session.start_whatif({'mode': 'retrofit_package'})
            session.worker.join(3)
            out = session.interpret_job({'job_id': 'job_001', 'lang': 'ar'})
            self.assertEqual(out['job_id'], 'job_001')
            self.assertEqual(out['mode'], 'deterministic')
            audit = root / 'review/ai_interpretations/job_001_ar.json'
            self.assertTrue(audit.is_file())


if __name__ == '__main__':
    unittest.main()

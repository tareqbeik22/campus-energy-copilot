"""Unit tests for the unified executive project report and V&V certificate."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from building_profiles import evaluate_sbc_compliance
from project_report import generate_project_report
from serve_calibration import Session


class ProjectReportTests(unittest.TestCase):
    def test_requires_at_least_one_completed_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                generate_project_report(Path(tmp), PACKAGE, {'jobs': []})

    def test_compiles_multi_workflow_session_and_vv_certificate(self):
        with tempfile.TemporaryDirectory() as tmp:
            rev = Path(tmp)
            sbc = evaluate_sbc_compliance({
                'envelope_type': 'custom', 'schedule_profile': 'saudi_classroom',
                'wall_R_m2K_W': 3.0, 'roof_R_m2K_W': 4.5, 'floor_R_m2K_W': 2.5,
                'window_U_W_m2K': 1.8, 'window_SHGC': 0.24, 'length_m': 15.0, 'width_m': 8.0, 'height_m': 3.0,
            }, weather_meta={'id': 'sau_riyadh', 'city': 'Riyadh', 'elevation_m': 612.0, 'annual_mean_C': 26.9})

            jobs = [
                ('job_001', 'building', 1, {
                    'status': 'workflow_completed',
                    'inputs': {'length_m': 15, 'width_m': 8, 'height_m': 3, 'layer_R_m2K_W': 2.0},
                    'building': {'passed': True, 'mean_heating_W': 2322.136, 'expected': {'heating_W': 2322.136},
                                 'maximum_hourly_heating_relative_error_percent': 0.001},
                }),
                ('job_002', 'chapter2', 1, {
                    'status': 'workflow_completed',
                    'spec': {'length_m': 15, 'width_m': 8, 'height_m': 3, 'floors': 2, 'schedule_profile': 'saudi_classroom',
                             'wall_R_m2K_W': 3.0, 'roof_R_m2K_W': 4.5, 'floor_R_m2K_W': 2.5, 'overhang_depth_m': 1.0, 'north_axis_deg': 45},
                    'sbc_compliance': sbc,
                    'annual': {'cooling_GJ': 32.5, 'cooling_kWh': 9028, 'heating_GJ': 0.0, 'heating_kWh': 0,
                               'peak_cooling_kW': 6.4, 'peak_heating_kW': 0.0},
                    'annual_breakdown': {
                        'dominant_mode': 'cooling',
                        'loss_components': [{'key': 'window_solar', 'loss_GJ': 12.0, 'share_pct': 40.0}],
                        'totals_GJ': {'balance_residual_GJ': 0.0012},
                    },
                }),
                ('job_003', 'monthly_cal', 5, {
                    'status': 'workflow_completed',
                    'base_spec': {'floors': 2},
                    'selected_candidate': {'cooling_cop': 3.0, 'baseload_kwh_month': 420.0},
                    'metrics_12m': {'nmbe_pct': 0.0, 'cv_rmse_pct': 11.4, 'r2': 0.94, 'observed_annual_kwh': 24000,
                                    'nmbe_pass': True, 'cv_rmse_pass': True, 'ashrae_pass': True},
                }),
            ]
            snap_jobs = []
            for jid, kind, ep, data in jobs:
                jdir = rev / 'jobs' / jid
                jdir.mkdir(parents=True)
                (jdir / 'summary.json').write_text(json.dumps(data), encoding='utf-8')
                snap_jobs.append({'id': jid, 'kind': kind, 'status': 'workflow_completed', 'engine_processes_started': ep})

            ai_dir = rev / 'ai_interpretations'
            ai_dir.mkdir()
            (ai_dir / 'job_002_ar.json').write_text(json.dumps({
                'job_id': 'job_002', 'kind': 'chapter2', 'model': 'gemini-3.5-flash-lite',
                'executive_summary': 'ملخص هندسي موثق', 'key_findings': ['حمل التبريد 32.5 GJ'],
                'recommendations': ['تظليل النوافذ'], 'limitations': 'طقس TMYx قياسي',
            }), encoding='utf-8')

            meta = generate_project_report(rev, PACKAGE, {
                'jobs': snap_jobs,
                'weather_active': {'display_name': 'الرياض (Riyadh · TMYx)'},
            })
            self.assertTrue(meta['ready'])
            self.assertEqual(meta['jobs_included'], 3)
            self.assertEqual(meta['ai_sections_included'], 1)
            self.assertEqual(meta['engine_processes_total'], 7)

            html_text = (rev / 'project_report.html').read_text(encoding='utf-8')
            for marker in ('SBC 601', '2322.136 W', '11.40%', 'gemini-3.5-flash-lite', 'Verification Report',
                           'قاعة جامعية سعودية', 'الكسب الشمسي عبر النوافذ', 'kWh_th'):
                self.assertIn(marker, html_text)
            for forbidden in ('KFUPM', 'جامعة الملك فهد', 'King Fahd', 'College of Design', 'window_solar', 'saudi_classroom'):
                self.assertNotIn(forbidden, html_text)

    def test_session_finish_auto_generates_project_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rev, run = root / 'review', root / 'run'
            rev.mkdir()
            run.mkdir()
            session = Session(rev, run, lambda *a: None, package=PACKAGE)
            jdir = rev / 'jobs/job_001'
            jdir.mkdir(parents=True)
            (jdir / 'summary.json').write_text(json.dumps({
                'status': 'workflow_completed',
                'inputs': {'length_m': 15, 'width_m': 8, 'height_m': 3},
                'building': {'passed': True, 'mean_heating_W': 2322.136, 'expected': {'heating_W': 2322.136},
                             'maximum_hourly_heating_relative_error_percent': 0.001},
            }), encoding='utf-8')
            session.jobs.append({'id': 'job_001', 'kind': 'building', 'status': 'workflow_completed', 'engine_processes_started': 1})
            session.finish()
            self.assertTrue((rev / 'project_report.html').is_file())


if __name__ == '__main__':
    unittest.main()

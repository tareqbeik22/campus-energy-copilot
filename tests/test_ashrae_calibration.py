"""Unit tests for the general single-CSV ASHRAE Guideline 14 calibration workflow."""

import base64
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))

from ai_interpreter import interpret_job_summary
from ashrae_calibration import (
    _weather_alignment_check,
    ashrae_metrics,
    parse_ashrae_csv,
    preview_ashrae_csv,
)
from serve_calibration import Session


def _sample_two_season_csv():
    lines = [
        'interval_end_local_standard_time,season,split,outdoor_air_temperature_c,'
        'heating_setpoint_c,cooling_setpoint_c,target_hvac_electricity_kwh',
    ]
    # 24 winter calibration + 24 winter validation
    for day, split in ((15, 'calibration'), (16, 'validation')):
        for hr in range(1, 25):
            hsp = 21.0 if 9 <= hr <= 18 else 18.0
            csp = 24.5 if 9 <= hr <= 18 else 28.0
            lines.append(f'01/{day:02d} {hr:02d}:00:00,winter,{split},2.5,{hsp},{csp},{1.5 + 0.02 * hr:.4f}')
    # 24 summer calibration + 24 summer validation
    for day, split in ((15, 'calibration'), (16, 'validation')):
        for hr in range(1, 25):
            hsp = 21.0 if 9 <= hr <= 18 else 18.0
            csp = 24.5 if 9 <= hr <= 18 else 28.0
            lines.append(f'07/{day:02d} {hr:02d}:00:00,summer,{split},31.0,{hsp},{csp},{0.9 + 0.01 * hr:.4f}')
    return ('\n'.join(lines) + '\n').encode('utf-8')


class AshraeCalibrationTests(unittest.TestCase):
    def test_parse_two_season_csv_with_midnight_24h_and_splits(self):
        raw = _sample_two_season_csv()
        parsed = parse_ashrae_csv(raw)
        meta = parsed['meta']
        self.assertEqual(meta['valid_rows'], 96)
        self.assertEqual(meta['invalid_rows'], 0)
        self.assertEqual(meta['target_column'], 'target_hvac_electricity_kwh')
        self.assertEqual(meta['target_mode'], 'electric_hvac_kwh')
        self.assertEqual(meta['target_unit'], 'kWh')
        self.assertEqual(meta['split_source'], 'csv_column')
        self.assertEqual(meta['calibration_rows'], 48)
        self.assertEqual(meta['validation_rows'], 48)
        self.assertEqual(meta['seasons'], ['summer', 'winter'])
        self.assertTrue(meta['has_setpoint_schedules'])
        self.assertTrue(meta['has_outdoor_temp'])
        self.assertEqual(len(meta['date_windows']), 2)
        # Ensure 24:00:00 rows parsed accurately as hour=24
        hours_24 = [r for r in parsed['rows'] if r['key'][2] == 24]
        self.assertEqual(len(hours_24), 4)

    def test_parse_iso_utc_auto_70_30_split(self):
        lines = ['interval_start_utc,sensible_heating_W']
        for hr in range(20):
            lines.append(f'2001-01-26T{hr:02d}:00:00Z,{1200.0 + hr * 10:.1f}')
        raw = ('\n'.join(lines) + '\n').encode('utf-8')
        parsed = parse_ashrae_csv(raw)
        meta = parsed['meta']
        self.assertEqual(meta['valid_rows'], 20)
        self.assertEqual(meta['target_mode'], 'thermal_heating_w')
        self.assertEqual(meta['target_unit'], 'W')
        self.assertEqual(meta['split_source'], 'auto_70_30')
        self.assertEqual(meta['calibration_rows'], 14)
        self.assertEqual(meta['validation_rows'], 6)

    def test_ashrae_metrics_pass_and_fail(self):
        obs = [1.0, 2.0, 3.0, 4.0, 5.0]
        # Exact match passes with 0% NMBE and 0% CV(RMSE)
        exact = ashrae_metrics(obs, obs)
        self.assertEqual(exact['nmbe_pct'], 0.0)
        self.assertEqual(exact['cv_rmse_pct'], 0.0)
        self.assertTrue(exact['ashrae_pass'])

        # Small perturbation passes (|NMBE| <= 10% and CV(RMSE) <= 30%)
        close = ashrae_metrics(obs, [1.05, 1.95, 3.1, 3.9, 5.05])
        self.assertTrue(close['nmbe_pass'])
        self.assertTrue(close['cv_rmse_pass'])
        self.assertTrue(close['ashrae_pass'])

        # Large bias fails both
        bad = ashrae_metrics(obs, [0.2, 0.4, 0.6, 0.8, 1.0])
        self.assertFalse(bad['nmbe_pass'])
        self.assertFalse(bad['cv_rmse_pass'])
        self.assertFalse(bad['ashrae_pass'])

    def test_weather_alignment_diagnostic(self):
        rows = [
            {'key': (1, 15, 1), 'outdoor_temp_c': -2.0},
            {'key': (1, 15, 2), 'outdoor_temp_c': -1.0},
        ]
        warn = _weather_alignment_check(rows, {(1, 15, 1): 15.0, (1, 15, 2): 16.0}, 'Riyadh')
        self.assertTrue(warn['checked'])
        self.assertTrue(warn['mismatch_warning'])
        self.assertAlmostEqual(warn['mean_abs_diff_C'], 17.0)

        ok = _weather_alignment_check(rows, {(1, 15, 1): -1.5, (1, 15, 2): -0.5}, 'Matched')
        self.assertTrue(ok['checked'])
        self.assertFalse(ok['mismatch_warning'])

    def test_session_preview_run_and_ai_interpret(self):
        raw = _sample_two_season_csv()
        encoded = base64.b64encode(raw).decode('ascii')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            review, run = root / 'review', root / 'run'
            review.mkdir()
            run.mkdir()

            def fake_ashrae(job_review, _job_run, payload):
                prev = preview_ashrae_csv(raw, payload['filename'])
                (job_review / 'ashrae_calibration_report.html').write_text('<html>ok</html>', encoding='utf-8')
                (job_review / 'ashrae_calibration_comparison.csv').write_text('a,b\n1,2\n', encoding='utf-8')
                summary = {
                    'status': 'workflow_completed',
                    'workflow': 'ashrae_single_csv_calibration',
                    'filename': payload['filename'],
                    'calibration_mode': payload.get('calibration_mode', 'envelope_infiltration'),
                    'heating_efficiency': 0.96,
                    'cooling_cop': 3.0,
                    'used_csv_setpoints': True,
                    'weather': {'id': 'sau_riyadh', 'display_name': 'الرياض (Riyadh)'},
                    'csv_meta': prev,
                    'selected_candidate': {'id': 'cand_01', 'label_ar': 'مرشح 1', 'label_en': 'Cand 1'},
                    'calibration_metrics': {'n': 48, 'rmse': 0.12, 'nmbe_pct': 2.5, 'cv_rmse_pct': 9.8, 'nmbe_pass': True, 'cv_rmse_pass': True, 'ashrae_pass': True},
                    'validation_metrics': {'n': 48, 'rmse': 0.14, 'nmbe_pct': 3.1, 'cv_rmse_pct': 11.2, 'nmbe_pass': True, 'cv_rmse_pass': True, 'ashrae_pass': True},
                    'weather_alignment': {'checked': True, 'mismatch_warning': False, 'mean_abs_diff_C': 0.8, 'message_ar': 'متطابق', 'message_en': 'Aligned'},
                    'candidates': [{
                        'id': 'cand_01', 'label_ar': 'مرشح 1', 'label_en': 'Cand 1',
                        'calibration': {'rmse': 0.12, 'nmbe_pct': 2.5, 'cv_rmse_pct': 9.8},
                        'validation': {'rmse': 0.14, 'nmbe_pct': 3.1, 'cv_rmse_pct': 11.2},
                    }],
                }
                (job_review / 'ashrae_calibration_summary.json').write_text(json.dumps(summary), encoding='utf-8')
                return summary

            session = Session(review, run, lambda *a: None, execute_ashrae_cal=fake_ashrae)
            prev = session.preview_ashrae_cal({'filename': 'test.csv', 'csv_base64': encoded})
            self.assertEqual(prev['valid_rows'], 96)
            self.assertEqual(len(session.jobs), 0)

            session.start_ashrae_cal({
                'filename': 'test.csv',
                'csv_base64': encoded,
                'base_spec': {'envelope_type': 'custom'},
                'calibration_mode': 'envelope_r',
            })
            for _ in range(50):
                snap = session.snapshot()
                if snap['jobs'] and snap['jobs'][0]['status'] != 'running':
                    break
                time.sleep(0.02)
            job = session.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'ashrae_cal')
            self.assertEqual(job['status'], 'workflow_completed')
            self.assertIn('ashrae-report', job['downloads'])
            self.assertIn('ashrae-csv', job['downloads'])
            self.assertIn('ashrae-summary', job['downloads'])

            interp_ar = interpret_job_summary('ashrae_cal', json.loads((review / 'jobs/job_001/summary.json').read_text()), lang='ar')
            self.assertEqual(interp_ar['mode'], 'deterministic')
            self.assertIn('ASHRAE Guideline 14', interp_ar['executive_summary'])
            interp_en = interpret_job_summary('ashrae_cal', json.loads((review / 'jobs/job_001/summary.json').read_text()), lang='en')
            self.assertIn('passed ASHRAE Guideline 14', interp_en['executive_summary'])

    def test_calibration_idf_supports_floors_orientation_four_facades_and_overhangs(self):
        from ashrae_calibration import _generate_calibration_idf
        from chapter2_lab import validate_lab_spec

        spec = validate_lab_spec({
            'envelope_type': 'custom',
            'floors': 3,
            'north_axis_deg': 45.0,
            'length_m': 20.0,
            'width_m': 12.0,
            'height_m': 3.5,
            'window_width_m': 8.0,
            'east_window_width_m': 4.0,
            'west_window_width_m': 3.0,
            'north_window_width_m': 6.0,
            'overhang_depth_m': 1.2,
        })
        idf = _generate_calibration_idf(
            spec,
            {'city': 'Dhahran', 'country': 'SAU', 'latitude': 26.27, 'longitude': 50.15, 'time_zone': 3.0, 'elevation_m': 17.0},
            [{'start_month': 1, 'start_day': 1, 'end_month': 1, 'end_day': 7}],
        )
        self.assertIn('45.00,         !- North Axis {deg}', idf)
        self.assertIn('0,0,0,0,1,3,', idf)
        self.assertIn('East Window,Window,Window Assembly,East', idf)
        self.assertIn('North Window,Window,Window Assembly,North', idf)
        self.assertIn('West Window,Window,Window Assembly,West', idf)
        self.assertIn('Shading:Overhang', idf)


if __name__ == '__main__':
    unittest.main()

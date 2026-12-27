"""Check training-only selection, input rejection, and report artifacts."""

from datetime import timedelta
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from align_hourly import HEADER, label, read_series
from calibrate_csv import START, workflow
from convert_energyplus import write_csv
from run_native_csv import read
from run_spatial import DAYS


class CsvCalibrationTests(unittest.TestCase):
    def test_demo_has_expected_grid_ranking_and_report(self):
        with tempfile.TemporaryDirectory() as folder:
            review = Path(folder)
            calls = []

            def run_holdout(name, resistance, density, profile, constant, tolerance):
                fit = read(review / 'frozen_training_fit.json')
                self.assertEqual(fit['selected_density_kg_m3'], density)
                calls.append((name, density))
                eio = PACKAGE / 'data/training_density_800.eio'
                target, _ = read_series(PACKAGE / 'data/demo_holdout_loads.csv')
                cycle = list(target.values())[-24:]
                path = review / 'holdout_simulated.csv'
                write_csv(path, HEADER, [(label(START + timedelta(hours=i)), cycle[i % 24] + 1)
                                         for i in range(DAYS * 24)])
                return path, eio

            result = workflow(PACKAGE, review, run_holdout)
            self.assertEqual(calls, [('holdout_frozen_density', 800)])
            self.assertEqual(result['fit']['training_ranked_densities_kg_m3'], [800, 1200, 400])
            self.assertAlmostEqual(result['fit']['candidate_metrics'][800]['rmse_W'], 0.40085223842539497)
            self.assertAlmostEqual(result['holdout']['bias_W'], 1)
            self.assertAlmostEqual(result['holdout']['rmse_W'], 1)
            self.assertTrue((review / 'training_model.idf').is_file())
            self.assertEqual(len((review / 'holdout_comparison.csv').read_text().splitlines()), 121)
            report_html = (review / 'calibration_report.html').read_text(encoding='utf-8')
            self.assertIn('Frozen holdout', report_html)
            self.assertIn('تقرير معايرة EnergyPlus', report_html)
            self.assertIn('id="lang-ar"', report_html)
            self.assertIn('id="lang-en"', report_html)

    def test_comparison_requires_exact_coverage_and_rejects_before_run(self):
        with tempfile.TemporaryDirectory() as folder:
            review = Path(folder)
            training = PACKAGE / 'data/demo_training_loads.csv'
            holdout = review / 'missing.csv'
            lines = (PACKAGE / 'data/demo_holdout_loads.csv').read_text().splitlines()
            holdout.write_text('\n'.join(lines[:-1]) + '\n')

            def unexpected_simulation(*args):
                self.fail('An invalid CSV must not launch EnergyPlus.')

            with self.assertRaisesRegex(ValueError, 'Observation CSV validation failed'):
                workflow(PACKAGE, review, unexpected_simulation, training, holdout)
            status = read(review / 'input_validation.json')
            self.assertEqual(status['scenarios']['holdout']['missing_hours'], 1)
            self.assertFalse((review / 'frozen_training_fit.json').exists())

    def test_supplied_training_can_select_another_density(self):
        with tempfile.TemporaryDirectory() as folder:
            review = Path(folder)
            training = review / 'training.csv'
            pool, _ = read_series(PACKAGE / 'data/training_density_400.csv')
            write_csv(training, HEADER, [(label(stamp), value) for stamp, value in list(pool.items())[-120:]])
            holdout = review / 'holdout.csv'
            shutil.copyfile(PACKAGE / 'data/demo_holdout_loads.csv', holdout)

            def run_holdout(name, resistance, density, profile, constant, tolerance):
                self.assertEqual(density, 400)
                return (PACKAGE / 'data/training_density_400.csv',
                        PACKAGE / 'data/training_density_400.eio')

            result = workflow(PACKAGE, review, run_holdout, training, holdout)
            self.assertEqual(result['input_mode'], 'user_supplied')
            self.assertEqual(result['fit']['selected_density_kg_m3'], 400)

    def test_analytical_1200_csv_selects_a_different_grid_member(self):
        with tempfile.TemporaryDirectory() as folder:
            review = Path(folder)
            training = PACKAGE / 'data/example_1200_training.csv'
            holdout = PACKAGE / 'data/example_1200_holdout.csv'

            def staged_holdout(name, resistance, density, profile, constant, tolerance):
                self.assertEqual(density, 1200)
                self.assertEqual(profile, ((4, -7), (10, 0), (17, 7), (24, 1)))
                self.assertEqual(read(review / 'frozen_training_fit.json')['selected_density_kg_m3'], 1200)
                target, _ = read_series(holdout)
                daily = list(target.values())[-24:]
                path = review / 'staged_holdout.csv'
                write_csv(path, HEADER, [(label(START + timedelta(hours=i)), daily[i % 24])
                                         for i in range(DAYS * 24)])
                return path, PACKAGE / 'data/training_density_1200.eio'

            result = workflow(PACKAGE, review, staged_holdout, training, holdout)
            self.assertEqual(result['input_mode'], 'user_supplied')
            self.assertEqual(result['fit']['selected_areal_heat_capacity_kJ_m2K'], 240)
            self.assertAlmostEqual(result['fit']['candidate_metrics'][1200]['rmse_W'], 0.2029884403115143)


if __name__ == '__main__':
    unittest.main()

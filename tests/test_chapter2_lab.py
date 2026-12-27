"""Verify Chapter 2 annual thermal-mass IDF generation and session wiring."""

from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from chapter2_lab import generate_lab_idf, validate_lab_spec
from serve_calibration import Session


class Chapter2LabTests(unittest.TestCase):
    def test_validates_geometry_window_and_focus_date(self):
        spec = validate_lab_spec({'preset': 'exercise_2d', 'length_m': 11.0, 'width_m': 6.8})
        self.assertEqual(spec['length_m'], 11.0)
        self.assertEqual(spec['width_m'], 6.8)
        self.assertEqual((spec['focus_month'], spec['focus_day']), (3, 6))
        with self.assertRaisesRegex(ValueError, 'Invalid focus date'):
            validate_lab_spec({'focus_month': 2, 'focus_day': 29})
        with self.assertRaisesRegex(ValueError, '0 or between 0.3 m and room length - 0.2 m'):
            validate_lab_spec({'length_m': 3.0, 'window_width_m': 3.0})

    def test_generates_annual_base_case_idf_with_tables_1_3_to_1_5(self):
        idf, spec = generate_lab_idf(PACKAGE, {'preset': 'base_case'})
        self.assertEqual(spec['infiltration_ach'], 0.1)
        for marker in (
            'Begin Month', 'End Month', 'Cedar', 'Wall Air Gap', 'OSB', 'EPS', 'Wall Glass Fibre',
            'Gypsum Board', 'XPS', 'Cast Concrete', 'Asphalt Shingles', 'Roof Air Gap',
            'Roof Glass Fibre', 'ZoneInfiltration:DesignFlowRate', 'South Window',
            'Surface Inside Face Solar Radiation Heat Gain Rate',
            'Surface Inside Face Conduction Heat Transfer Rate',
            'Surface Inside Face Conduction Heat Transfer Energy',
            'Surface Window Heat Gain Energy',
            'Surface Window Heat Loss Energy',
            'Surface Window Transmitted Solar Radiation Energy',
        ):
            self.assertIn(marker, idf)

    def test_session_starts_and_records_chapter2_job(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def fake_ch2(review, run, spec):
                (review / 'chapter2_report.html').write_text('<html></html>', encoding='utf-8')
                return {
                    'status': 'workflow_completed',
                    'zones': 1,
                    'spec': spec,
                    'focus_date': '2001-03-06',
                    'annual': {
                        'heating_GJ': 12.05, 'heating_kWh': 3347.0,
                        'cooling_GJ': 3.03, 'cooling_kWh': 843.0,
                        'peak_heating_kW': 2.31, 'peak_heating_time': '2001-01-24 08:00',
                        'peak_cooling_kW': 1.50, 'peak_cooling_time': '2001-08-31 15:00',
                    },
                    'focus_day_integrals_MJ': {'balance_sum_MJ': -0.013},
                    'max_north_surface_balance_residual_W': 0.27,
                }

            session = Session(root / 'review', root / 'raw', None, package=PACKAGE, execute_chapter2=fake_ch2)
            session.start_chapter2({'preset': 'base_case'})
            session.worker.join(3)
            job = session.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'chapter2')
            self.assertEqual(job['status'], 'workflow_completed')
            self.assertIn('ch2-report', job['downloads'])

    def test_generates_two_zone_exercise_2e_with_gypsum_partition(self):
        with self.assertRaisesRegex(ValueError, 'North hallway depth'):
            validate_lab_spec({'preset': 'exercise_2e', 'zones': 2, 'width_m': 3.0, 'hallway_depth_m': 2.8})
        idf, spec = generate_lab_idf(PACKAGE, {'preset': 'exercise_2e', 'zones': 2})
        self.assertEqual(spec['zones'], 2)
        self.assertEqual(spec['hallway_depth_m'], 2.0)
        self.assertEqual(spec['partition_thickness_mm'], 25.0)
        for marker in (
            'South Zone', 'North Hallway', 'Partition Gypsum', 'Partition Assembly',
            'South Partition', 'North Partition', 'South Ideal Loads', 'North Ideal Loads',
            '0.025',
        ):
            self.assertIn(marker, idf)

    def test_generates_custom_envelope_and_lighting_idf(self):
        idf, spec = generate_lab_idf(PACKAGE, {
            'preset': 'custom',
            'envelope_type': 'custom',
            'wall_R_m2K_W': 2.5,
            'roof_R_m2K_W': 4.0,
            'floor_R_m2K_W': 1.8,
            'thermal_mass': 'heavy',
            'lighting_W': 300.0,
        })
        self.assertEqual(spec['envelope_type'], 'custom')
        self.assertEqual(spec['thermal_mass'], 'heavy')
        for marker in ('Custom Wall Insulation', 'Custom Roof Insulation', 'Custom Floor Insulation',
                       'Heavy Concrete', 'Lights,', 'Interior Lighting'):
            self.assertIn(marker, idf)


if __name__ == '__main__':
    unittest.main()

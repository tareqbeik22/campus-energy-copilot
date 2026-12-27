"""Verify Assignment 3 HVAC systems IDF generation and Session integration."""

from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from hvac_lab import END_USE_COLS, END_USE_ROWS, generate_hvac_idf, validate_hvac_spec
from serve_calibration import Session


class HvacLabTests(unittest.TestCase):
    def test_validates_hvac_spec_bounds(self):
        spec = validate_hvac_spec({})
        self.assertEqual((spec['length_m'], spec['width_m'], spec['height_m']), (12.2, 6.1, 2.7))
        self.assertEqual((spec['heating_setpoint_C'], spec['cooling_setpoint_C']), (20.0, 25.0))
        with self.assertRaisesRegex(ValueError, 'greater than or equal'):
            validate_hvac_spec({'heating_setpoint_C': 23.0, 'cooling_setpoint_C': 22.0})

    def test_generates_all_three_hvac_idfs_with_required_nodes(self):
        idf_ideal, _ = generate_hvac_idf('ideal', {})
        self.assertIn('ZoneHVAC:IdealLoadsAirSystem', idf_ideal)
        self.assertIn('Output:Table:SummaryReports', idf_ideal)
        self.assertIn('AllSummary', idf_ideal)

        idf_vav, _ = generate_hvac_idf('packaged_vav', {})
        for marker in (
            'Coil:Cooling:DX:TwoSpeed', 'Fan:VariableVolume', 'AirTerminal:SingleDuct:VAV:Reheat',
            'Coil:Heating:Fuel', 'Cooling Coil Inlet Node', 'Cooling Coil Outlet Node',
            'System Node Temperature', 'Sizing:System',
        ):
            self.assertIn(marker, idf_vav)

        idf_dx1, _ = generate_hvac_idf('single_speed_dx', {})
        for marker in (
            'Coil:Cooling:DX:SingleSpeed', 'Fan:ConstantVolume',
            'AirTerminal:SingleDuct:ConstantVolume:NoReheat',
            'Cooling Coil Inlet Node', 'Cooling Coil Outlet Node',
            'SetpointManager:SingleZone:Cooling',
        ):
            self.assertIn(marker, idf_dx1)
        self.assertNotIn('Coil:Heating:Fuel', idf_dx1)

    def test_generates_custom_student_envelope_and_lighting_for_hvac(self):
        idf, spec = generate_hvac_idf('packaged_vav', {
            'envelope_type': 'custom',
            'wall_R_m2K_W': 2.5,
            'roof_R_m2K_W': 4.0,
            'floor_R_m2K_W': 1.8,
            'thermal_mass': 'heavy',
            'lighting_W': 300.0,
        })
        self.assertEqual(spec['envelope_type'], 'custom')
        for marker in ('Custom Wall Insulation', 'Custom Roof Insulation', 'Custom Floor Insulation',
                       'Heavy Concrete', 'Lights,', 'Interior Lighting'):
            self.assertIn(marker, idf)

    def test_session_starts_and_records_hvac_comparison_job(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def fake_hvac(review, run, spec):
                (review / 'hvac_report.html').write_text('<html></html>', encoding='utf-8')
                (review / 'hvac_end_uses.csv').write_text('System,End Use\n', encoding='utf-8')
                zero_eu = {
                    'rows': {r: {c: 0.0 for c in END_USE_COLS} for r in END_USE_ROWS},
                    'totals': {c: 0.0 for c in END_USE_COLS},
                    'units': 'GJ',
                }
                comp = {
                    'annual_unmet_heating_hours': 0, 'annual_unmet_cooling_hours': 0,
                    'june_min_C': 20.0, 'june_max_C': 25.0, 'june_unmet_cooling_hours': 0,
                    'june_max_coil_delta_C': 8.0, 'dec_min_C': 20.0, 'dec_max_C': 20.0,
                    'dec_unmet_heating_hours': 0, 'meets_heating': True, 'meets_cooling': True, 'meets_both': True,
                }
                return {
                    'status': 'workflow_completed',
                    'spec': spec,
                    'systems': {
                        'ideal': {'end_uses': zero_eu, 'compliance': comp},
                        'packaged_vav': {'end_uses': zero_eu, 'compliance': comp},
                        'single_speed_dx': {'end_uses': zero_eu, 'compliance': {**comp, 'meets_heating': False}},
                    },
                }

            session = Session(root / 'review', root / 'raw', None, package=PACKAGE, execute_hvac=fake_hvac)
            session.start_hvac({})
            session.worker.join(3)
            job = session.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'hvac')
            self.assertEqual(job['status'], 'workflow_completed')
            self.assertIn('hvac-report', job['downloads'])
            self.assertIn('hvac-end-uses', job['downloads'])
            self.assertFalse(job['systems_summary']['single_speed_dx']['compliance']['meets_heating'])


if __name__ == '__main__':
    unittest.main()

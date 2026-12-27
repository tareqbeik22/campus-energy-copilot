"""Check that a reviewed building specification controls the staged model."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from resource_guard import sha
from serve_calibration import Session
from simulate_box import contract_for
import verification


class BuildingTests(unittest.TestCase):
    def test_draft_is_validated_and_frozen_before_run(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            submitted = json.loads((PACKAGE / 'data/example_building.json').read_text())
            calls = []
            def execute(review, run, draft_dir, draft):
                self.assertEqual(sha(draft_dir / 'model.idf'), draft['model_sha256'])
                self.assertEqual(draft['inputs']['length_m'], 15)
                calls.append(draft['id'])
                expected = draft['prediction']['analytical_heating_W']
                return {'status': 'workflow_completed', 'draft_id': draft['id'],
                        'building': {'expected': {'heating_W': expected}, 'passed': True,
                                     'mean_heating_W': expected,
                                     'maximum_hourly_heating_relative_error_percent': 0}}
            session = Session(root / 'review', root / 'raw', None, package=PACKAGE, execute_building=execute)
            with self.assertRaisesRegex(ValueError, 'Draft not found'):
                session.start_building({'draft_id': 'draft_001'})
            with self.assertRaisesRegex(ValueError, 'finite number'):
                session.building_draft({**submitted, 'length_m': False})
            draft = session.building_draft(submitted)
            self.assertEqual(session.snapshot()['jobs'], [])
            self.assertAlmostEqual(draft['prediction']['analytical_heating_W'], 2322.135922330097)
            submitted['length_m'] = 30
            session.start_building({'draft_id': draft['id']})
            session.worker.join(3)
            self.assertEqual(calls, [draft['id']])
            job = session.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'building')
            self.assertEqual(job['status'], 'workflow_completed')
            self.assertTrue(job['verified'])

    def test_separate_wall_roof_floor_constructions_and_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            split_payload = {
                'length_m': 12.2,
                'width_m': 6.1,
                'height_m': 2.7,
                'wall_R_m2K_W': 5.0003,
                'roof_R_m2K_W': 9.0163,
                'floor_R_m2K_W': 2.6388,
                'internal_gain_W': 200,
                'heating_setpoint_C': 20,
            }
            session = Session(root / 'review', root / 'raw', None, package=PACKAGE)
            with self.assertRaisesRegex(ValueError, 'either the 6 uniform fields'):
                session.building_draft({**split_payload, 'layer_R_m2K_W': 3.0})
            draft = session.building_draft(split_payload)
            self.assertEqual(draft['prediction']['envelope_mode'], 'separate_surfaces')
            idf_text = (root / 'review/building_drafts/draft_001/model.idf').read_text(encoding='utf-8')
            for marker in ('Wall Resistance', 'Roof Resistance', 'Floor Resistance',
                           'Wall Assembly', 'Roof Assembly', 'Floor Assembly'):
                self.assertIn(marker, idf_text)
            self.assertNotIn('Uniform Assembly', idf_text)
            base_contract = json.loads((PACKAGE / 'data/analytical_contract.json').read_text())
            contract = contract_for({'inputs': draft['inputs']}, base_contract)
            # Construct synthetic exact steady-state hourly rows with realistic coupled surface temps.
            areas = verification.surface_areas(contract['dimensions_m'])
            h_out = contract['outside_combined_h_W_m2K']
            t_in_map = {'South': 18.8, 'East': 18.8, 'North': 18.8, 'West': 18.8, 'Roof': 19.2, 'Floor': 17.9}
            cond_sum = sum(areas[s] * t_in_map[s] / (contract['surface_resistances_m2K_W'][s] + 1.0 / h_out)
                           for s in verification.SURFACES)
            q_heat = cond_sum - 200.0
            rows = []
            for hour in range(1, 73):
                row = {
                    'hour_index': hour,
                    verification.AIR: 20.0,
                    verification.HEAT: q_heat * 3600.0,
                    verification.COOL: 0.0,
                    verification.HR: q_heat,
                    verification.CR: 0.0,
                    verification.GAIN: 200.0,
                }
                for s in verification.SURFACES:
                    r_layer = contract['surface_resistances_m2K_W'][s]
                    t_in = t_in_map[s]
                    t_ext = t_in / (1.0 + h_out * r_layer)
                    row[s + ' | Surface Inside Face Temperature'] = t_in
                    row[s + ' | Surface Outside Face Temperature'] = t_ext
                    row[s + ' | Surface Inside Face Convection Heat Transfer Coefficient'] = 3.0
                    row[s + ' | Surface Inside Face Convection Heat Gain Rate'] = 0.0
                rows.append(row)
            assessed = verification.assess(rows, contract)
            self.assertTrue(assessed['passed'])
            self.assertAlmostEqual(assessed['maximum_hourly_heating_relative_error_percent'], 0.0, places=9)
            self.assertAlmostEqual(assessed['maximum_surface_temperature_error_K'], 0.0, places=9)

    def test_windows_idf_generation_and_zone_balance_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            payload = {
                'length_m': 12.2,
                'width_m': 6.1,
                'height_m': 2.7,
                'wall_R_m2K_W': 5.0003,
                'roof_R_m2K_W': 9.0163,
                'floor_R_m2K_W': 2.6388,
                'window_wwr': 0.20,
                'window_U_W_m2K': 1.8,
                'window_SHGC': 0.45,
                'internal_gain_W': 200,
                'heating_setpoint_C': 20,
            }
            session = Session(root / 'review', root / 'raw', None, package=PACKAGE)
            with self.assertRaisesRegex(ValueError, 'all three window fields'):
                session.building_draft({k: v for k, v in payload.items() if k != 'window_SHGC'})
            draft = session.building_draft(payload)
            self.assertTrue(draft['prediction']['has_windows'])
            idf_text = (root / 'review/building_drafts/draft_001/model.idf').read_text(encoding='utf-8')
            for marker in ('WindowMaterial:SimpleGlazingSystem', 'Simple Window Assembly',
                           'South Window', 'East Window', 'North Window', 'West Window', 'Outdoors'):
                self.assertIn(marker, idf_text)
            base_contract = json.loads((PACKAGE / 'data/analytical_contract.json').read_text())
            contract = contract_for({'inputs': draft['inputs']}, base_contract)
            h_out = contract['outside_combined_h_W_m2K']
            rows = []
            for hour in range(1, 73):
                # 10 surfaces each receiving 160 W convection from zone air -> 1600 W - 200 W gain = 1400 W heating.
                row = {
                    'hour_index': hour,
                    verification.AIR: 20.0,
                    verification.HEAT: 1400.0 * 3600.0,
                    verification.COOL: 0.0,
                    verification.HR: 1400.0,
                    verification.CR: 0.0,
                    verification.GAIN: 200.0,
                }
                for s in verification.SURFACES:
                    t_in = 18.0
                    t_ext = t_in / (1.0 + h_out * contract['surface_resistances_m2K_W'][s])
                    row[s + ' | Surface Inside Face Temperature'] = t_in
                    row[s + ' | Surface Outside Face Temperature'] = t_ext
                    row[s + ' | Surface Inside Face Convection Heat Transfer Coefficient'] = 3.0
                    row[s + ' | Surface Inside Face Convection Heat Gain Rate'] = 160.0
                for wn in contract['windows']['names']:
                    row[wn + ' | Surface Inside Face Temperature'] = 14.0
                    row[wn + ' | Surface Outside Face Temperature'] = 2.0
                    row[wn + ' | Surface Inside Face Convection Heat Transfer Coefficient'] = 3.0
                    row[wn + ' | Surface Inside Face Convection Heat Gain Rate'] = 160.0
                rows.append(row)
            assessed = verification.assess(rows, contract)
            self.assertTrue(assessed['passed'])
            self.assertAlmostEqual(assessed['maximum_hourly_heating_relative_error_percent'], 0.0, places=9)


if __name__ == '__main__':
    unittest.main()

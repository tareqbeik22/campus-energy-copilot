"""Unit tests for Gemini key diagnostics, ANSI/ASHRAE 140 BESTEST suite,
Ladybug-style BIM/gbXML geometry validator, and 3D false-color heatmap rendering."""

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from ashrae140_benchmark import generate_ashrae140_idf
from multizone_gbxml import (
    _ladybug_rgb_hex,
    extract_viewer_zones,
    parse_multizone_gbxml,
    render_multizone_3d_svg,
    validate_gbxml_geometry,
)
from pdf_extractor import DEFAULT_GEMINI_MODEL, test_gemini_api_key
from project_report import generate_project_report
from serve_calibration import Session

WEATHER_CO = {
    'city': 'Golden CO', 'country': 'USA',
    'latitude': 39.74, 'longitude': -105.18, 'time_zone': -7.0, 'elevation_m': 1829.0,
}


class GeminiDiagnosticsTests(unittest.TestCase):
    def test_default_model_and_key_probe(self):
        self.assertEqual(DEFAULT_GEMINI_MODEL, 'gemini-2.5-flash')

        def ok_transport(url, payload, api_key):
            self.assertIn('gemini-2.5-flash', url)
            self.assertEqual(api_key, 'AIzaCleanKey123')
            return 200, json.dumps({'candidates': [{'content': {'parts': [{'text': 'OK'}]}}]})

        res = test_gemini_api_key('  "AIzaCleanKey123"  ', transport=ok_transport)
        self.assertTrue(res['ok'])
        self.assertEqual(res['model'], 'gemini-2.5-flash')

        def bad_key_transport(url, payload, api_key):
            return 400, json.dumps({'error': {'message': 'API key not valid.'}})

        with self.assertRaisesRegex(ValueError, 'aistudio.google.com/apikey'):
            test_gemini_api_key('AIzaBadKey', transport=bad_key_transport)


class Ashrae140AndValidatorTests(unittest.TestCase):
    def test_generates_ashrae140_case600_900_and_600ff_idfs(self):
        idf600 = generate_ashrae140_idf('case600', WEATHER_CO)
        idf620 = generate_ashrae140_idf('case620', WEATHER_CO)
        idf640 = generate_ashrae140_idf('case640', WEATHER_CO)
        idf900 = generate_ashrae140_idf('case900', WEATHER_CO)
        idf600ff = generate_ashrae140_idf('case600ff', WEATHER_CO)

        self.assertIn('Plasterboard_12mm', idf600)
        self.assertIn('SOUTH_WIN_1', idf600)
        self.assertIn('SOUTH_WIN_2', idf600)
        self.assertIn('ZoneHVAC:IdealLoadsAirSystem', idf600)

        self.assertIn('EAST_WIN_1', idf620)
        self.assertIn('WEST_WIN_1', idf620)
        self.assertNotIn('SOUTH_WIN_1', idf620)

        self.assertIn('Until: 07:00, 10.0,', idf640)
        self.assertIn('Until: 23:00, 20.0,', idf640)

        self.assertIn('Concrete_Block_100mm', idf900)
        self.assertIn('Concrete_Slab_80mm', idf900)

        self.assertNotIn('ZoneHVAC:IdealLoadsAirSystem', idf600ff)
        self.assertIn('Zone Mean Air Temperature', idf600ff)

    def test_ladybug_carpet_plot_svg(self):
        from multizone_gbxml import render_ladybug_carpet_svg
        mat = [[round((m + 1) * 0.5 + (h / 4.0), 2) for h in range(24)] for m in range(12)]
        svg = render_ladybug_carpet_svg({'matrix_kW': mat, 'max_kW': 12.0, 'peak_month': 8, 'peak_hour': 15})
        self.assertIn('<svg', svg)
        self.assertIn('12.0 kW', svg)
        self.assertIn('Aug 15:00', svg)

    def test_bim_geometry_validator_clean_and_defects(self):
        raw = (PACKAGE / 'data/example_kfupm_multizone.xml').read_bytes()
        clean_model = parse_multizone_gbxml(raw, 'example_kfupm_multizone.xml')
        gv_clean = clean_model['geometry_validation']
        self.assertEqual(gv_clean['status'], 'valid')
        self.assertEqual(gv_clean['score'], 100)
        self.assertEqual(gv_clean['checks']['zone_overlaps'], 0)
        self.assertEqual(gv_clean['checks']['non_planar_surfaces'], 0)
        self.assertEqual(gv_clean['checks']['unclosed_zones'], 0)

        # Synthetic defective model: 2 overlapping zones + 1 non-planar wall + 1 missing roof
        bad_model = {
            'spaces': [
                {'id': 'sp1', 'display_name': 'Room A', 'zone_name': 'Z1'},
                {'id': 'sp2', 'display_name': 'Room B', 'zone_name': 'Z2'},
            ],
            'surfaces': [
                # Z1: 0..6 x 0..4 x 0..3 with a twisted (non-planar by 0.25 m!) south wall and NO roof
                {'name': 'Z1_Floor', 'zone': 'Z1', 'ep_type': 'Floor', 'bc': 'Ground', 'bc_obj': '',
                 'pts': [(0, 0, 0), (0, 4, 0), (6, 4, 0), (6, 0, 0)]},
                {'name': 'Z1_SouthTwisted', 'zone': 'Z1', 'ep_type': 'Wall', 'bc': 'Outdoors', 'bc_obj': '',
                 'pts': [(0, 0, 0), (6, 0, 0), (6, 0.25, 3), (0, 0, 3)]},
                {'name': 'Z1_East', 'zone': 'Z1', 'ep_type': 'Wall', 'bc': 'Outdoors', 'bc_obj': '',
                 'pts': [(6, 0, 0), (6, 4, 0), (6, 4, 3), (6, 0, 3)]},
                {'name': 'Z1_North', 'zone': 'Z1', 'ep_type': 'Wall', 'bc': 'Outdoors', 'bc_obj': '',
                 'pts': [(6, 4, 0), (0, 4, 0), (0, 4, 3), (6, 4, 3)]},
                # Z2: 4..10 x 0..4 x 0..3 -> overlaps Z1 by 2x4x3 = 24 m3!
                {'name': 'Z2_Floor', 'zone': 'Z2', 'ep_type': 'Floor', 'bc': 'Ground', 'bc_obj': '',
                 'pts': [(4, 0, 0), (4, 4, 0), (10, 4, 0), (10, 0, 0)]},
                {'name': 'Z2_Roof', 'zone': 'Z2', 'ep_type': 'Roof', 'bc': 'Outdoors', 'bc_obj': '',
                 'pts': [(4, 4, 3), (4, 0, 3), (10, 0, 3), (10, 4, 3)]},
                {'name': 'Z2_W1', 'zone': 'Z2', 'ep_type': 'Wall', 'bc': 'Outdoors', 'bc_obj': '',
                 'pts': [(4, 0, 0), (10, 0, 0), (10, 0, 3), (4, 0, 3)]},
                {'name': 'Z2_W2', 'zone': 'Z2', 'ep_type': 'Wall', 'bc': 'Outdoors', 'bc_obj': '',
                 'pts': [(10, 0, 0), (10, 4, 0), (10, 4, 3), (10, 0, 3)]},
                {'name': 'Z2_W3', 'zone': 'Z2', 'ep_type': 'Wall', 'bc': 'Outdoors', 'bc_obj': '',
                 'pts': [(10, 4, 0), (4, 4, 0), (4, 4, 3), (10, 4, 3)]},
            ],
            'openings': [],
            'diagnostics': {},
        }
        gv_bad = validate_gbxml_geometry(bad_model)
        self.assertEqual(gv_bad['status'], 'error')
        self.assertGreaterEqual(gv_bad['checks']['zone_overlaps'], 1)
        self.assertGreaterEqual(gv_bad['checks']['non_planar_surfaces'], 1)
        self.assertGreaterEqual(gv_bad['checks']['unclosed_zones'], 1)
        self.assertEqual(gv_bad['zone_statuses']['sp1'], 'error')
        self.assertEqual(gv_bad['zone_statuses']['sp2'], 'error')

    def test_ladybug_3d_false_color_svg_and_session_benchmark_vv(self):
        self.assertEqual(_ladybug_rgb_hex(0.0), '#2563eb')
        self.assertEqual(_ladybug_rgb_hex(1.0), '#dc2626')
        raw = (PACKAGE / 'data/example_kfupm_multizone.xml').read_bytes()
        m = parse_multizone_gbxml(raw, 'example_kfupm_multizone.xml')
        vz = extract_viewer_zones(m)
        vals = {z['id']: 70.0 + idx * 15.0 for idx, z in enumerate(vz)}
        svg = render_multizone_3d_svg(vz, explode=True, zone_values=vals, value_unit='kWh/m²')
        self.assertIn('#2563eb', svg)
        self.assertIn('#dc2626', svg)
        self.assertIn('kWh/m²', svg)

        # Verify Session.start_benchmark wires cleanly into V&V Certificate
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rev, run = root / 'rev', root / 'run'
            rev.mkdir(); run.mkdir()

            def fake_bm(jrev, _jrun):
                (jrev / 'benchmark_report.html').write_text('<html>ok</html>', encoding='utf-8')
                summ = {
                    'status': 'workflow_completed',
                    'kind': 'ashrae140_benchmark',
                    'engine_version': '24.1.0',
                    'weather': {'id': 'ashrae140_golden_co', 'display_name': 'Golden CO'},
                    'checks': [],
                    'passed_checks': 8,
                    'total_checks': 8,
                    'overall_pass': True,
                }
                (jrev / 'benchmark_summary.json').write_text(json.dumps(summ), encoding='utf-8')
                return summ

            sess = Session(rev, run, lambda *a: None, package=PACKAGE, execute_benchmark=fake_bm)
            sess.start_benchmark()
            for _ in range(50):
                snap = sess.snapshot()
                if snap['jobs'] and snap['jobs'][0]['status'] != 'running':
                    break
                time.sleep(0.02)
            job = sess.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'ashrae140_benchmark')
            self.assertEqual(job['status'], 'workflow_completed')
            self.assertIn('benchmark-report', job['downloads'])

            generate_project_report(rev, PACKAGE, sess.snapshot())
            pr = (rev / 'project_report.html').read_text(encoding='utf-8')
            self.assertIn('ANSI/ASHRAE Standard 140', pr)
            self.assertIn('8/8', pr)


if __name__ == '__main__':
    unittest.main()

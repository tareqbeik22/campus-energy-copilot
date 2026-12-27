"""Unit tests for the Native Multi-Zone 3D gbXML -> EnergyPlus 24.1.0 IDF translator."""

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from ai_interpreter import interpret_job_summary
from multizone_gbxml import (
    generate_multizone_idf,
    parse_multizone_gbxml,
    validate_multizone_options,
)
from project_report import generate_project_report
from serve_calibration import Session

WEATHER_DHAHRAN = {
    'id': 'sau_dhahran',
    'display_name': 'Dhahran (TMYx)',
    'city': 'Dhahran',
    'country': 'SAU',
    'latitude': 26.27,
    'longitude': 50.15,
    'time_zone': 3.0,
    'elevation_m': 17.0,
}


class MultiZoneGbxmlTests(unittest.TestCase):
    def test_parses_6zone_kfupm_multizone_and_generates_coupled_idf(self):
        raw = (ROOT / 'data/example_kfupm_multizone.xml').read_bytes()
        model = parse_multizone_gbxml(raw, 'example_kfupm_multizone.xml')
        self.assertEqual(model['translation_mode'], 'true_3d_adjacent')
        self.assertEqual(len(model['spaces']), 6)
        self.assertEqual(model['storeys_count'], 2)
        self.assertAlmostEqual(model['total_floor_area_m2'], 432.0, places=1)
        d = model['diagnostics']
        self.assertEqual(d['coupled_interior_pairs'], 9)
        self.assertEqual(d['exterior_surfaces'], 20)
        self.assertEqual(d['windows_translated'], 9)
        self.assertEqual(d['shading_surfaces'], 1)
        self.assertEqual(d['skipped_slivers'], 0)

        # Verify every coupled surface pair has reciprocal references and reversed vertices.
        by_name = {s['name']: s for s in model['surfaces']}
        coupled = [s for s in model['surfaces'] if s['bc'] == 'Surface']
        self.assertEqual(len(coupled), 18)
        for s in coupled:
            mate = by_name[s['bc_obj']]
            self.assertEqual(mate['bc_obj'], s['name'])
            self.assertEqual(mate['pts'], list(reversed(s['pts'])))

        opts = validate_multizone_options({}, model)
        self.assertEqual(opts['schedule_profile'], 'saudi_classroom')
        idf = generate_multizone_idf(model, opts, WEATHER_DHAHRAN)
        self.assertEqual(idf.count('\nZoneHVAC:IdealLoadsAirSystem,\n'), 6)
        self.assertEqual(idf.count('ZoneControl:Thermostat,'), 6)
        self.assertIn('Shading:Building:Detailed,', idf)
        self.assertIn('Surface,', idf)

    def test_sanitizes_slivers_flipped_normals_and_flush_curtain_wall(self):
        messy_xml = b'''<?xml version="1.0" encoding="UTF-8"?>
        <gbXML lengthUnit="Meters" areaUnit="SquareMeters" volumeUnit="CubicMeters">
          <Campus id="c1">
            <Location><Name>Test</Name><Latitude>24.7</Latitude><Longitude>46.7</Longitude></Location>
            <Building id="b1" buildingType="Office">
              <Name>Messy Revit Export</Name>
              <Space id="sp1"><Name>Room A</Name><Area>25</Area><Volume>75</Volume></Space>
              <Space id="sp2"><Name>Room B</Name><Area>25</Area><Volume>75</Volume></Space>
            </Building>
            <!-- Sliver surface (<0.01 m2) should be skipped -->
            <Surface id="sliver" surfaceType="ExteriorWall">
              <AdjacentSpaceId spaceIdRef="sp1"/>
              <PlanarGeometry><PolyLoop>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>0.02</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>0.02</Coordinate><Coordinate>0</Coordinate><Coordinate>0.02</Coordinate></CartesianPoint>
              </PolyLoop></PlanarGeometry>
            </Surface>
            <!-- Inverted roof normal pointing DOWN should be auto-flipped UP -->
            <Surface id="roof_inv" surfaceType="Roof">
              <AdjacentSpaceId spaceIdRef="sp1"/>
              <PlanarGeometry><PolyLoop>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>5</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>5</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
              </PolyLoop></PlanarGeometry>
            </Surface>
            <!-- South exterior wall with 100% flush curtain wall opening (must be auto-inset < 95% area) -->
            <Surface id="wall_cw" surfaceType="ExteriorWall">
              <AdjacentSpaceId spaceIdRef="sp1"/>
              <PlanarGeometry><PolyLoop>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
              </PolyLoop></PlanarGeometry>
              <Opening id="cw1" openingType="FixedWindow">
                <PlanarGeometry><PolyLoop>
                  <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                  <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                  <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
                  <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
                </PolyLoop></PlanarGeometry>
              </Opening>
            </Surface>
            <Surface id="fl1" surfaceType="SlabOnGrade">
              <AdjacentSpaceId spaceIdRef="sp1"/>
              <PlanarGeometry><PolyLoop>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>5</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>5</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
              </PolyLoop></PlanarGeometry>
            </Surface>
            <Surface id="part12" surfaceType="InteriorWall">
              <AdjacentSpaceId spaceIdRef="sp1"/><AdjacentSpaceId spaceIdRef="sp2"/>
              <PlanarGeometry><PolyLoop>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>5</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>5</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>5</Coordinate><Coordinate>0</Coordinate><Coordinate>3</Coordinate></CartesianPoint>
              </PolyLoop></PlanarGeometry>
            </Surface>
          </Campus>
        </gbXML>'''
        model = parse_multizone_gbxml(messy_xml, 'messy.xml')
        self.assertEqual(model['diagnostics']['skipped_slivers'], 1)
        self.assertGreaterEqual(model['diagnostics']['flipped_normals'], 1)
        self.assertEqual(model['diagnostics']['coupled_interior_pairs'], 1)
        self.assertEqual(len(model['openings']), 1)
        # Flush 15 m2 curtain wall must be inset strictly below parent 15 m2 area
        self.assertLess(model['openings'][0]['area'], 14.5)

    def test_synthesized_fallback_for_gbxml_without_adjacent_space_ids(self):
        raw = (ROOT / 'data/example_kfupm_revit.xml').read_bytes()
        model = parse_multizone_gbxml(raw, 'example_kfupm_revit.xml')
        self.assertEqual(model['translation_mode'], 'synthesized_spaces')
        self.assertEqual(len(model['spaces']), 2)
        self.assertGreaterEqual(len(model['surfaces']), 12)

    def test_session_multizone_workflow_ai_and_project_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rev, run = root / 'review', root / 'run'
            rev.mkdir()
            run.mkdir()

            def fake_mz(job_review, _job_run, payload):
                (job_review / 'multizone_report.html').write_text('<html>mz</html>', encoding='utf-8')
                (job_review / 'multizone_model.idf').write_text('Version,24.1;\n', encoding='utf-8')
                (job_review / 'multizone_zones.csv').write_text('hotspot_rank,display_name\n1,Lab\n', encoding='utf-8')
                summary = {
                    'status': 'workflow_completed',
                    'kind': 'multizone_gbxml',
                    'model': {
                        'filename': payload['filename'],
                        'building_name': 'KFUPM 6-Zone Wing',
                        'translation_mode': 'true_3d_adjacent',
                        'diagnostics': {'coupled_interior_pairs': 9, 'windows_translated': 9},
                    },
                    'options': payload['options'],
                    'weather': {'display_name': 'Dhahran (TMYx)'},
                    'error_counts': {'fatal_message_markers': 0, 'severe_message_markers': 0},
                    'results': {
                        'total_zones': 6,
                        'total_floor_area_m2': 432.0,
                        'annual_cooling_kWh': 55020.4,
                        'annual_heating_kWh': 0.6,
                        'annual_cooling_GJ': 198.07,
                        'thermal_eui_kWh_m2': 127.36,
                        'estimated_hvac_cost_SAR': 3301.3,
                        'hottest_zone': {'hotspot_rank': 1, 'display_name': 'L1 Lab', 'storey_name': 'Level 1',
                                         'area_m2': 42.0, 'cooling_kWh': 8067.8, 'heating_kWh': 0.0,
                                         'thermal_eui_kWh_m2': 192.09, 'peak_cooling_kW': 3.72,
                                         'min_temp_C': 23.4, 'max_temp_C': 28.0},
                        'coolest_zone': {'hotspot_rank': 6, 'display_name': 'L1 Corridor', 'storey_name': 'Level 1',
                                         'area_m2': 90.0, 'cooling_kWh': 6266.0, 'heating_kWh': 0.1,
                                         'thermal_eui_kWh_m2': 69.62, 'peak_cooling_kW': 4.43,
                                         'min_temp_C': 21.1, 'max_temp_C': 28.0},
                        'zones': [
                            {'hotspot_rank': 1, 'display_name': 'L1 Lab', 'storey_name': 'Level 1',
                             'area_m2': 42.0, 'cooling_kWh': 8067.8, 'heating_kWh': 0.0,
                             'thermal_eui_kWh_m2': 192.09, 'peak_cooling_kW': 3.72,
                             'min_temp_C': 23.4, 'max_temp_C': 28.0},
                        ],
                        'annual_breakdown': {
                            'dominant_mode': 'cooling',
                            'loss_components': [
                                {'key': 'people', 'net_GJ': 53.15, 'loss_GJ': 53.15, 'loss_kWh': 14764.0, 'share_pct': 24.4},
                                {'key': 'window_solar', 'net_GJ': 50.31, 'loss_GJ': 50.31, 'loss_kWh': 13975.7, 'share_pct': 23.1},
                            ],
                            'totals_GJ': {'window_solar_GJ': 50.31, 'window_net_GJ': 78.35, 'balance_residual_GJ': 4.49, 'balance_residual_pct': 2.27},
                        },
                    },
                }
                (job_review / 'multizone_summary.json').write_text(json.dumps(summary), encoding='utf-8')
                return summary

            session = Session(rev, run, lambda *a: None, package=ROOT, execute_multizone=fake_mz)
            imp = session.import_gbxml({'sample': 'kfupm_multizone', 'auto_select_weather': True})
            self.assertTrue(imp['multizone_preview']['ready'])
            self.assertEqual(imp['multizone_preview']['spaces_count'], 6)
            self.assertEqual(imp['multizone_preview']['coupled_interior_pairs'], 9)

            session.start_multizone({'gbxml_id': imp['id']})
            for _ in range(50):
                snap = session.snapshot()
                if snap['jobs'] and snap['jobs'][0]['status'] != 'running':
                    break
                time.sleep(0.02)
            job = session.snapshot()['jobs'][0]
            self.assertEqual(job['kind'], 'multizone_gbxml')
            self.assertEqual(job['status'], 'workflow_completed')
            for dl in ('multizone-report', 'multizone-idf', 'multizone-csv', 'multizone-summary'):
                self.assertIn(dl, job['downloads'])

            s_json = json.loads((rev / 'jobs/job_001/summary.json').read_text(encoding='utf-8'))
            ar_ai = interpret_job_summary('multizone_gbxml', s_json, lang='ar')
            en_ai = interpret_job_summary('multizone_gbxml', s_json, lang='en')
            self.assertIn('L1 Lab', ar_ai['key_findings'][0])
            self.assertIn('L1 Lab', en_ai['key_findings'][0])
            self.assertIn('الإشغال البشري', ar_ai['key_findings'][2])
            self.assertIn('Occupants', en_ai['key_findings'][2])

            rep = generate_project_report(rev, ROOT, session.snapshot())
            self.assertTrue(rep['ready'])
            html_txt = (rev / 'project_report.html').read_text(encoding='utf-8')
            self.assertIn('Multi-Zone', html_txt)
            self.assertIn('L1 Lab', html_txt)
            self.assertIn('الإشغال البشري', html_txt)
            self.assertIn('الكسب الشمسي عبر النوافذ', html_txt)

    def test_parametric_multizone_grid_and_ashrae_core_perimeter_builders(self):
        from multizone_gbxml import build_parametric_multizone_gbxml, extract_viewer_zones

        # 1) Grid: 3 x 2 x 2 floors = 12 zones
        xml_grid, fn_grid = build_parametric_multizone_gbxml({
            'layout': 'grid', 'length_m': 18.0, 'width_m': 12.0, 'height_m': 3.2,
            'floors': 2, 'zones_x': 3, 'zones_y': 2, 'window_wwr': 0.25,
        })
        m_grid = parse_multizone_gbxml(xml_grid, fn_grid)
        self.assertEqual(m_grid['translation_mode'], 'true_3d_adjacent')
        self.assertEqual(len(m_grid['spaces']), 12)
        self.assertEqual(len(extract_viewer_zones(m_grid)), 12)
        self.assertGreaterEqual(m_grid['diagnostics']['coupled_interior_pairs'], 20)

        # 2) ASHRAE 90.1 Core + 4 Perimeter: 5 zones/floor x 2 floors = 10 zones
        xml_cp, fn_cp = build_parametric_multizone_gbxml({
            'layout': 'core_perimeter', 'length_m': 24.0, 'width_m': 18.0, 'height_m': 3.5,
            'floors': 2, 'window_wwr': 0.30,
        })
        m_cp = parse_multizone_gbxml(xml_cp, fn_cp)
        self.assertEqual(m_cp['translation_mode'], 'true_3d_adjacent')
        self.assertEqual(len(m_cp['spaces']), 10)
        self.assertEqual(m_cp['diagnostics']['coupled_interior_pairs'], 21)  # 8 walls*2 floors + 5 inter-floor slabs
        idf_cp = generate_multizone_idf(m_cp, validate_multizone_options({}, m_cp), WEATHER_DHAHRAN)
        self.assertEqual(idf_cp.count('\nZoneHVAC:IdealLoadsAirSystem,\n'), 10)

    def test_phase2_central_packaged_vav_with_reheat_idf_and_reports(self):
        raw = (ROOT / 'data/example_kfupm_multizone.xml').read_bytes()
        model = parse_multizone_gbxml(raw, 'example_kfupm_multizone.xml')
        opts = validate_multizone_options({'hvac_system': 'packaged_vav', 'cop': 3.2}, model)
        self.assertEqual(opts['hvac_system'], 'packaged_vav')
        idf = generate_multizone_idf(model, opts, WEATHER_DHAHRAN)
        self.assertIn('\nAirLoopHVAC,\n', idf)
        self.assertIn('\nAirLoopHVAC:ZoneSplitter,\n', idf)
        self.assertIn('\nAirLoopHVAC:ZoneMixer,\n', idf)
        self.assertIn('\nCoil:Cooling:DX:TwoSpeed,\n', idf)
        self.assertIn('\nFan:VariableVolume,\n', idf)
        self.assertEqual(idf.count('\nAirTerminal:SingleDuct:VAV:Reheat,\n'), 6)
        self.assertEqual(idf.count('\nSizing:Zone,\n'), 6)
        self.assertEqual(idf.count('\nZoneHVAC:IdealLoadsAirSystem,\n'), 0)
        self.assertIn('Zone Cooling Setpoint Not Met Time,RunPeriod;', idf)

    def test_ptac_split_hvac_and_window_overhangs_with_sbc_credit(self):
        from multizone_gbxml import _evaluate_multizone_sbc
        raw = (ROOT / 'data/example_kfupm_multizone.xml').read_bytes()
        model = parse_multizone_gbxml(raw, 'example_kfupm_multizone.xml')
        opts = validate_multizone_options({'hvac_system': 'ptac_split', 'overhang_depth_m': 0.9, 'cop': 3.2}, model)
        self.assertEqual(opts['hvac_system'], 'ptac_split')
        self.assertEqual(opts['overhang_depth_m'], 0.9)
        idf = generate_multizone_idf(model, opts, WEATHER_DHAHRAN)
        self.assertEqual(idf.count('\nZoneHVAC:PackagedTerminalAirConditioner,\n'), 6)
        self.assertEqual(idf.count('\nCoil:Cooling:DX:SingleSpeed,\n'), 6)
        self.assertEqual(idf.count('\nFan:OnOff,\n'), 6)
        self.assertGreater(idf.count('\nShading:Overhang,\n'), 0)
        self.assertEqual(idf.count('\nAirLoopHVAC,\n'), 0)
        # A-03: Overhang is simulated in EnergyPlus (Shading:Overhang), but SBC SHGC check does NOT
        # apply an unverified overhang credit (raw SHGC 0.26 > 0.25 fails with explicit bilingual note).
        sbc = _evaluate_multizone_sbc(model, opts, WEATHER_DHAHRAN)
        self.assertFalse(sbc['overhang_credit_applied'])
        self.assertEqual(sbc['shgc_overhang_multiplier'], 1.0)
        self.assertFalse(sbc['overall_pass'])
        self.assertIn('لم يُحتسب أثر الكاسرة', sbc['summary_ar'])
        self.assertIn('not credited', sbc['summary_en'])

    def test_multizone_html_report_strict_bilingual_separation(self):
        from html.parser import HTMLParser
        import re
        from multizone_gbxml import _render_multizone_html, extract_viewer_zones

        raw = (ROOT / 'data/example_kfupm_multizone.xml').read_bytes()
        model = parse_multizone_gbxml(raw, 'example_kfupm_multizone.xml')
        summary = {
            'model': {
                'filename': model['filename'], 'building_name': model['building_name'],
                'translation_mode': model['translation_mode'], 'storeys_count': model['storeys_count'],
                'total_window_area_m2': model['total_window_area_m2'], 'diagnostics': model['diagnostics'],
                'viewer_zones': extract_viewer_zones(model),
            },
            'options': validate_multizone_options({'hvac_system': 'packaged_vav'}, model),
            'weather': {'id': 'sau_madinah', 'display_name': 'المدينة المنورة (Madinah, SAU · TMYx)'},
            'results': {
                'total_zones': 6, 'total_floor_area_m2': 240.0,
                'annual_cooling_kWh': 20000.0, 'annual_cooling_GJ': 72.0,
                'annual_heating_kWh': 500.0, 'annual_heating_GJ': 1.8,
                'thermal_eui_kWh_m2': 85.4, 'estimated_hvac_elec_kWh': 9000.0,
                'estimated_hvac_cost_SAR': 1620.0,
                'monthly_cooling_kWh': [1500.0] * 12, 'monthly_heating_kWh': [40.0] * 12,
                'zones': [{
                    'hotspot_rank': 1, 'display_name': 'Studio A', 'storey_name': 'Level 1',
                    'area_m2': 40.0, 'cooling_kWh': 3500.0, 'heating_kWh': 80.0,
                    'thermal_eui_kWh_m2': 89.5, 'peak_cooling_kW': 4.2, 'peak_heating_kW': 0.5,
                    'min_temp_C': 20.0, 'max_temp_C': 24.5,
                }],
                'hvac_end_uses': {
                    'hvac_system': 'packaged_vav', 'total_hvac_elec_kWh': 9000.0,
                    'dx_cooling_elec_kWh': 6800.0, 'supply_fan_elec_kWh': 1500.0,
                    'vav_reheat_elec_kWh': 600.0, 'central_heating_elec_kWh': 100.0,
                    'effective_system_cop': 2.28, 'max_zone_unmet_cooling_hours': 0.0,
                    'max_zone_unmet_heating_hours': 0.0,
                },
            },
        }
        doc = _render_multizone_html(summary)
        self.assertIn("localStorage.getItem('cec_lang')", doc)

        class _VisibleEn(HTMLParser):
            def __init__(self):
                super().__init__()
                self.skip = 0
                self.ign = False
                self.txt = []

            def handle_starttag(self, tag, attrs):
                if tag in ('style', 'script', 'title'):
                    self.ign = True
                elif self.skip > 0:
                    self.skip += 1
                elif 'ar' in (dict(attrs).get('class') or '').split():
                    self.skip = 1

            def handle_endtag(self, tag):
                if tag in ('style', 'script', 'title'):
                    self.ign = False
                elif self.skip > 0:
                    self.skip -= 1

            def handle_data(self, data):
                if not self.ign and self.skip == 0 and data.strip():
                    self.txt.append(data.strip())

        p = _VisibleEn()
        p.feed(doc)
        ar_words = [w for w in re.findall(r'[\u0600-\u06FF]+', ' '.join(p.txt)) if w != 'العربية']
        self.assertEqual(ar_words, [], f'Unexpected Arabic words leaked into EN mode: {ar_words}')


if __name__ == '__main__':
    unittest.main()

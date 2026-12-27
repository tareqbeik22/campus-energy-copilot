"""Unit tests for the Autodesk Revit gbXML (.xml) BIM-to-BEM importer."""

import base64
from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from chapter2_lab import validate_lab_spec
from gbxml_importer import parse_gbxml_bytes
from serve_calibration import Session


class GbxmlImporterTests(unittest.TestCase):
    def test_parses_kfupm_revit_sample_metric_si(self):
        sample = (PACKAGE / 'data/example_kfupm_revit.xml').read_bytes()
        res = parse_gbxml_bytes(sample, 'example_kfupm_revit.xml')
        bim = res['raw_bim']
        spec = res['annual_hvac_spec']

        self.assertEqual(bim['storeys_detected'], 2)
        self.assertEqual(bim['spaces_detected'], 2)
        self.assertAlmostEqual(bim['total_floor_area_m2'], 360.0)
        self.assertEqual(bim['window_count'], 8)
        self.assertEqual(bim['suggested_schedule'], 'saudi_classroom')
        self.assertEqual(bim['suggested_weather']['weather_id'], 'sau_dhahran')

        self.assertEqual(spec['floors'], 2)
        self.assertAlmostEqual(spec['length_m'], 18.0, places=1)
        self.assertAlmostEqual(spec['width_m'], 10.0, places=1)
        self.assertAlmostEqual(spec['height_m'], 3.2, places=1)
        self.assertGreater(spec['wall_R_m2K_W'], 2.8)
        self.assertGreater(spec['roof_R_m2K_W'], 4.0)
        self.assertGreater(spec['east_window_width_m'], 2.5)
        self.assertGreater(spec['west_window_width_m'], 2.0)
        self.assertGreater(spec['north_window_width_m'], 4.0)
        # Must pass EnergyPlus lab validation cleanly without adjustment
        validated = validate_lab_spec(spec)
        self.assertEqual(validated['floors'], 2)

    def test_converts_imperial_revit_gbxml_units_to_si(self):
        ip_xml = b'''<?xml version="1.0" encoding="utf-8"?>
        <gbXML lengthUnit="Feet" areaUnit="SquareFeet" volumeUnit="CubicFeet" temperatureUnit="F">
          <Campus id="c1">
            <Location><Name>Riyadh IP Test</Name><Latitude>24.7</Latitude><Longitude>46.7</Longitude></Location>
            <Building id="b1" buildingType="Office">
              <Name>IP Office</Name>
              <BuildingStorey id="s1"><Name>L1</Name></BuildingStorey>
              <Space id="sp1">
                <Area>1000</Area>
                <Volume>10000</Volume>
                <LightPowerPerArea unit="WattPerSquareFoot">1.0</LightPowerPerArea>
              </Space>
            </Building>
            <Surface id="w1" surfaceType="ExteriorWall" constructionIdRef="con1">
              <RectangularGeometry><Azimuth>180</Azimuth><Width>40</Width><Height>10</Height></RectangularGeometry>
              <Opening id="op1" openingType="FixedWindow" windowTypeIdRef="wt1">
                <RectangularGeometry><Azimuth>180</Azimuth><Width>10</Width><Height>6</Height></RectangularGeometry>
              </Opening>
            </Surface>
          </Campus>
          <Construction id="con1"><R-value unit="HrSquareFootFPerBtu">15.0</R-value></Construction>
          <WindowType id="wt1"><U-value unit="BtuPerHourSquareFootF">0.35</U-value><SolarHeatGainCoeff>0.28</SolarHeatGainCoeff></WindowType>
        </gbXML>'''
        res = parse_gbxml_bytes(ip_xml, 'office_ip.xml')
        self.assertAlmostEqual(res['raw_bim']['total_floor_area_m2'], 92.9, places=1)
        self.assertAlmostEqual(res['annual_hvac_spec']['height_m'], 3.05, places=1)
        self.assertAlmostEqual(res['annual_hvac_spec']['wall_R_m2K_W'], 15.0 * 0.17611018, places=2)
        self.assertAlmostEqual(res['annual_hvac_spec']['window_U_W_m2K'], 0.35 * 5.67826334, places=2)
        self.assertEqual(res['annual_hvac_spec']['schedule_profile'], 'saudi_office')
        self.assertEqual(res['raw_bim']['suggested_weather']['weather_id'], 'sau_riyadh')

    def test_rejects_doctype_xxe_and_invalid_root(self):
        with self.assertRaises(ValueError):
            parse_gbxml_bytes(b'<!DOCTYPE foo><gbXML></gbXML>')
        with self.assertRaises(ValueError):
            parse_gbxml_bytes(b'<notGbxml></notGbxml>')

    def test_session_import_gbxml_sample_and_upload_auto_selects_weather(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rev, run = root / 'review', root / 'run'
            rev.mkdir()
            run.mkdir()
            session = Session(rev, run, lambda *a: None, package=PACKAGE)
            rec = session.import_gbxml({'sample': 'kfupm_revit', 'auto_select_weather': True})
            self.assertEqual(rec['status'], 'imported')
            self.assertEqual(session.active_weather_id, 'sau_dhahran')
            self.assertTrue((rev / 'gbxml_imports/gbxml_001.json').is_file())

            raw = (PACKAGE / 'data/example_kfupm_revit.xml').read_bytes()
            rec2 = session.import_gbxml({
                'filename': 'my_revit.xml',
                'gbxml_base64': base64.b64encode(raw).decode('ascii'),
                'auto_select_weather': False,
            })
            self.assertEqual(rec2['id'], 'gbxml_002')

    def test_large_900m2_40_space_revit_building_no_30m_clamping(self):
        from chapter2_lab import validate_lab_spec
        from hvac_lab import validate_hvac_spec

        spaces_xml = '\n'.join(
            f'<Space id="sp{i}"><Area>22.5</Area><Volume>78.75</Volume>'
            f'<LightPowerPerArea unit="WattPerSquareMeter">10.0</LightPowerPerArea>'
            f'<EquipPowerPerArea unit="WattPerSquareMeter">12.0</EquipPowerPerArea>'
            f'<PeopleNumber>2</PeopleNumber></Space>'
            for i in range(1, 41)
        )
        big_xml = f'''<?xml version="1.0" encoding="UTF-8"?>
        <gbXML lengthUnit="Meters" areaUnit="SquareMeters" volumeUnit="CubicMeters">
          <Campus id="c1">
            <Location><Name>KFUPM Large Lab</Name><Latitude>26.31</Latitude><Longitude>50.14</Longitude></Location>
            <Building id="b1" buildingType="SchoolOrUniversity">
              <Name>Large Campus Hall (900 m2)</Name>
              <BuildingStorey id="st1"><Name>Level 1</Name><Level>0.0</Level></BuildingStorey>
              {spaces_xml}
            </Building>
            <Surface id="s1" surfaceType="ExteriorWall" constructionIdRef="con1">
              <PlanarGeometry><PolyLoop>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>45</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>45</Coordinate><Coordinate>0</Coordinate><Coordinate>3.5</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>0</Coordinate><Coordinate>0</Coordinate><Coordinate>3.5</Coordinate></CartesianPoint>
              </PolyLoop></PlanarGeometry>
              <Opening id="op1" openingType="FixedWindow" windowTypeIdRef="wt1">
                <RectangularGeometry><Azimuth>180</Azimuth><Width>25</Width><Height>1.8</Height></RectangularGeometry>
              </Opening>
            </Surface>
            <Surface id="s2" surfaceType="ExteriorWall" constructionIdRef="con1">
              <PlanarGeometry><PolyLoop>
                <CartesianPoint><Coordinate>45</Coordinate><Coordinate>0</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>45</Coordinate><Coordinate>20</Coordinate><Coordinate>0</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>45</Coordinate><Coordinate>20</Coordinate><Coordinate>3.5</Coordinate></CartesianPoint>
                <CartesianPoint><Coordinate>45</Coordinate><Coordinate>0</Coordinate><Coordinate>3.5</Coordinate></CartesianPoint>
              </PolyLoop></PlanarGeometry>
            </Surface>
          </Campus>
          <Construction id="con1"><R-value unit="SquareMeterKPerWatt">2.8</R-value></Construction>
          <WindowType id="wt1"><U-value unit="WPerSquareMeterK">1.9</U-value><SolarHeatGainCoeff>0.25</SolarHeatGainCoeff></WindowType>
        </gbXML>'''.encode('utf-8')

        res = parse_gbxml_bytes(big_xml, 'large_900m2.xml')
        self.assertEqual(res['raw_bim']['spaces_detected'], 40)
        self.assertAlmostEqual(res['raw_bim']['total_floor_area_m2'], 900.0, places=1)
        spec = res['annual_hvac_spec']
        self.assertAlmostEqual(spec['length_m'], 45.0, places=1)
        self.assertAlmostEqual(spec['width_m'], 20.0, places=1)
        self.assertAlmostEqual(spec['window_width_m'], 25.0, places=1)
        self.assertAlmostEqual(spec['lighting_W'], 9000.0, places=1)
        self.assertAlmostEqual(spec['internal_gain_W'], 16400.0, places=1)
        # Ensure both EnergyPlus engines accept the 900 m2 model without clamping errors.
        self.assertAlmostEqual(validate_lab_spec(spec)['length_m'], 45.0, places=1)
        self.assertAlmostEqual(validate_hvac_spec(spec)['length_m'], 45.0, places=1)

    def test_polyloop_window_azimuth_distributes_across_all_four_facades(self):
        raw = (PACKAGE / 'data/example_kfupm_multizone.xml').read_bytes()
        res = parse_gbxml_bytes(raw, 'example_kfupm_multizone.xml')
        by_dir = res['raw_bim']['window_area_by_dir_m2']
        # All 4 facades have windows in example_kfupm_multizone.xml (not all lumped into south!).
        self.assertGreater(by_dir['south'], 40.0)
        self.assertGreater(by_dir['north'], 25.0)
        self.assertGreater(by_dir['east'], 10.0)
        self.assertGreater(by_dir['west'], 5.0)

    def test_manual_weather_selection_is_not_overwritten_by_gbxml_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            rev, run = Path(tmp) / 'rev', Path(tmp) / 'run'
            rev.mkdir()
            run.mkdir()
            session = Session(rev, run, lambda *a: None, package=PACKAGE)
            session.select_weather({'weather_id': 'sau_riyadh'})
            rec = session.import_gbxml({'sample': 'kfupm_multizone', 'auto_select_weather': True})
            self.assertIsNone(rec['activated_weather'])
            self.assertEqual(session.snapshot()['weather_active']['id'], 'sau_riyadh')


if __name__ == '__main__':
    unittest.main()

"""Verify custom .epw parsing, validation, and session weather management."""

import base64
from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from serve_calibration import Session
from weather_epw import default_ottawa_weather, parse_epw_bytes


class WeatherEpwTests(unittest.TestCase):
    def test_parses_real_ottawa_epw_and_extracts_design_conditions(self):
        raw = (PACKAGE / 'data/Ottawa_CWEC_2016.epw').read_bytes()
        meta = parse_epw_bytes(raw, 'Ottawa_CWEC_2016.epw')
        self.assertEqual(meta['hours'], 8760)
        self.assertAlmostEqual(meta['latitude'], 45.32, places=1)
        self.assertAlmostEqual(meta['time_zone'], -5.0, places=1)
        self.assertLess(meta['winter_design_C'], -15.0)
        self.assertGreater(meta['summer_design_C'], 27.0)
        self.assertEqual((meta['winter_month'], meta['summer_month']), (1, 7))
        self.assertFalse(meta['is_default'])

    def test_rejects_invalid_header_or_truncated_epw(self):
        with self.assertRaisesRegex(ValueError, 'at least 8760'):
            parse_epw_bytes(b'LOCATION,Amman,AM,JOR,SRC,402700,31.97,35.98,2.0,779.0\n' + b'x' * 1500)
        bad = b'NOTLOCATION,Test\n' + (b'2001,1,1,1,60,?,20,10,50,101325\n' * 8768)
        with self.assertRaisesRegex(ValueError, 'Invalid EPW header'):
            parse_epw_bytes(bad)

    def test_detects_southern_hemisphere_seasons(self):
        header = (
            'LOCATION,Sydney,NSW,AUS,IWEC,947670,-33.95,151.18,10.0,3.0\n'
            + 'COMMENTS 1,\n' * 7
        )
        rows = []
        for idx in range(8760):
            month = (idx // 730) % 12 + 1
            day = (idx // 24) % 28 + 1
            hr = idx % 24 + 1
            t = 32.0 if month == 1 else (8.0 if month == 7 else 20.0)
            rows.append(f'2001,{month},{day},{hr},60,?,{t:.1f},10.0,55,101300')
        data = (header + '\n'.join(rows) + '\n').encode('ascii')
        meta = parse_epw_bytes(data, 'Sydney.epw')
        self.assertEqual((meta['winter_month'], meta['summer_month']), (7, 1))
        self.assertIn('Sydney', meta['display_name'])

    def test_session_upload_and_switch_weather(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            session = Session(root / 'review', root / 'raw', None, package=PACKAGE)
            snap = session.snapshot()
            # Saudi cities are bundled by default with Riyadh as the initial active city.
            self.assertEqual(snap['weather_active']['id'], 'sau_riyadh')
            option_ids = [item['id'] for item in snap['weather_options']]
            for expected_id in ('sau_riyadh', 'sau_dhahran', 'sau_madinah', 'sau_abha', 'default_ottawa'):
                self.assertIn(expected_id, option_ids)
            self.assertEqual(default_ottawa_weather(PACKAGE)['id'], 'default_ottawa')
            raw = (PACKAGE / 'data/Ottawa_CWEC_2016.epw').read_bytes()
            # Relabel city in header to simulate uploading another city's EPW.
            modified = raw.replace(b'Ottawa', b'Amman_Test', 1)
            rec = session.upload_weather({
                'filename': 'Amman_Test.epw',
                'epw_base64': base64.b64encode(modified).decode('ascii'),
            })
            self.assertEqual(rec['id'], 'epw_001')
            self.assertIn('Amman_Test', rec['display_name'])
            self.assertTrue((root / 'raw/weather_uploads/epw_001_Amman_Test.epw').is_file())
            self.assertTrue((root / 'review/weather_uploads/epw_001.json').is_file())
            self.assertEqual(session.snapshot()['weather_active']['id'], 'epw_001')
            session.select_weather({'weather_id': 'sau_abha'})
            self.assertEqual(session.snapshot()['weather_active']['id'], 'sau_abha')
            session.select_weather({'weather_id': 'default_ottawa'})
            self.assertEqual(session.snapshot()['weather_active']['id'], 'default_ottawa')


if __name__ == '__main__':
    unittest.main()

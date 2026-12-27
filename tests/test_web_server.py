"""Tests for cross-platform runtime helpers and the multi-session public web server."""

import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from runtime_resources import (
    PosixResources,
    adapt_idf_version,
    detect_energyplus_version,
    energyplus_paths,
    platform_resources,
)
from web_server import SessionManager, build_web_config, make_web_server


def _http_json(url, method='GET', headers=None, body=None):
    req_headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        req_headers['Content-Type'] = 'application/json'
    req = Request(url, data=data, headers=req_headers, method=method)
    with urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8'))


class RuntimeResourcesTests(unittest.TestCase):
    def test_adapt_idf_version_for_ep25_and_ep26(self):
        sample = 'Version,24.1;\nBuilding,\n  Test, 0.0;\n'
        self.assertEqual(adapt_idf_version(sample, '24.1'), sample)
        self.assertEqual(adapt_idf_version(sample, ''), sample)
        self.assertIn('Version,25.1;', adapt_idf_version(sample, '25.1'))
        self.assertIn('Version,26.1;', adapt_idf_version(sample, '26.1'))
        self.assertNotIn('Version,24.1;', adapt_idf_version(sample, '26.1'))

    def test_platform_resources_and_posix_fallback(self):
        res = platform_resources()
        mem = res.memory()
        self.assertGreater(mem['total_bytes'], 0)
        self.assertGreaterEqual(mem['available_bytes'], 0)
        posix = PosixResources()
        pmem = posix.memory()
        self.assertGreater(pmem['total_bytes'], 0)
        with posix.prevent_sleep():
            pass

    def test_energyplus_discovery_and_version_detection(self):
        cfg = build_web_config(PACKAGE)
        exe, idd = energyplus_paths(cfg)
        self.assertTrue(exe.is_file(), f'Expected EnergyPlus executable at {exe}')
        self.assertTrue(idd.is_file(), f'Expected Energy+.idd at {idd}')
        mm, full = detect_energyplus_version(exe)
        self.assertRegex(mm, r'^\d+\.\d+$')
        self.assertTrue(full.startswith(mm))


class PublicWebServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = build_web_config(PACKAGE)
        self.manager = SessionManager(PACKAGE, Path(self.tmp.name), cfg, max_concurrent=2)
        self.server = make_web_server('127.0.0.1', 0, self.manager)
        self.port = self.server.server_port
        self.base = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def test_health_and_root_html(self):
        with urlopen(f'{self.base}/', timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode('utf-8')
            self.assertIn('Campus Energy Copilot', html)
            self.assertIn('bootstrapPublicSessionIfNeeded', html)

        status, health = _http_json(f'{self.base}/health')
        self.assertEqual(status, 200)
        self.assertTrue(health['ok'])
        self.assertTrue(health['engine_ready'])
        self.assertEqual(health['mode'], 'public_web')
        self.assertRegex(health['engine_version'], r'^\d+\.\d+')

    def test_session_creation_rate_limiter(self):
        for _ in range(5):
            self.assertTrue(self.manager.allow_new_session('10.0.0.9', limit_per_minute=5))
        self.assertFalse(self.manager.allow_new_session('10.0.0.9', limit_per_minute=5))
        self.assertTrue(self.manager.allow_new_session('10.0.0.10', limit_per_minute=5))

    def test_missing_token_returns_403(self):
        with self.assertRaises(HTTPError) as ctx:
            _http_json(f'{self.base}/api/state')
        self.assertEqual(ctx.exception.code, 403)

        with self.assertRaises(HTTPError) as ctx2:
            _http_json(f'{self.base}/api/state', headers={'X-Session-Token': 'invalid-token'})
        self.assertEqual(ctx2.exception.code, 403)

    def test_multi_visitor_session_isolation_and_bundle_download(self):
        s1_code, s1 = _http_json(f'{self.base}/api/session/new', method='POST', body={})
        s2_code, s2 = _http_json(f'{self.base}/api/session/new', method='POST', body={})
        self.assertEqual(s1_code, 200)
        self.assertEqual(s2_code, 200)
        self.assertNotEqual(s1['token'], s2['token'])
        self.assertNotEqual(s1['session_id'], s2['session_id'])

        h1 = {'X-Session-Token': s1['token']}
        h2 = {'X-Session-Token': s2['token']}

        # Visitor 1 switches weather to Madinah; Visitor 2 must remain on default (Riyadh).
        st_w, snap1 = _http_json(
            f'{self.base}/api/weather/select',
            method='POST',
            headers=h1,
            body={'weather_id': 'sau_madinah'},
        )
        self.assertEqual(st_w, 200)
        self.assertTrue(snap1['public_web'])
        self.assertEqual(snap1['weather_active']['id'], 'sau_madinah')

        st_s2, snap2 = _http_json(f'{self.base}/api/state', headers=h2)
        self.assertEqual(st_s2, 200)
        self.assertTrue(snap2['public_web'])
        self.assertNotEqual(snap2['weather_active']['id'], 'sau_madinah')

        # Visitor 1 imports the bundled Revit sample and downloads a valid REVIEW.zip.
        st_imp, imp = _http_json(
            f'{self.base}/api/building/import-gbxml',
            method='POST',
            headers=h1,
            body={'sample': 'kfupm_multizone'},
        )
        self.assertEqual(st_imp, 200)
        self.assertTrue(imp['multizone_preview']['ready'])

        req = Request(f'{self.base}/api/bundle', headers=h1, method='GET')
        with urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get('Content-Type'), 'application/zip')
            raw = resp.read()
        with zipfile.ZipFile(io.BytesIO(raw), 'r') as zf:
            names = zf.namelist()
            self.assertTrue(any(n.startswith('gbxml_imports/') for n in names), names)

    def test_accepts_x_cec_token_and_gemini_test_key_route(self):
        _, s1 = _http_json(f'{self.base}/api/session/new', method='POST', body={})
        headers = {'X-CEC-Token': s1['token']}
        st, snap = _http_json(f'{self.base}/api/state', headers=headers)
        self.assertEqual(st, 200)
        self.assertTrue(snap['public_web'])

        from unittest.mock import patch
        with patch('web_server.test_gemini_api_key',
                   return_value={'ok': True, 'provider': 'gemini', 'model': 'gemini-2.5-flash',
                                 'api_key_source': 'session_input'}) as mock_probe:
            st2, res = _http_json(
                f'{self.base}/api/gemini/test-key',
                method='POST',
                headers=headers,
                body={'api_key': 'AIzaMockTestKey'},
            )
        self.assertEqual(st2, 200)
        self.assertTrue(res['ok'])
        mock_probe.assert_called_once_with('AIzaMockTestKey')


if __name__ == '__main__':
    unittest.main()

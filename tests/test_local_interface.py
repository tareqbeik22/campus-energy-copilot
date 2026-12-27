"""Exercise the loopback session and its serial job workflow."""

import base64
from http.client import HTTPConnection
import json
from pathlib import Path
from queue import Queue
import sys
import tempfile
from threading import Event, Thread
import unittest
from urllib.parse import urlsplit

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from serve_calibration import Session, serve, submission


class LocalInterfaceTests(unittest.TestCase):
    def test_web_index_has_bilingual_switcher(self):
        markup = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        for marker in ('id="lang-ar"', 'id="lang-en"', 'مساحة عمل EnergyPlus', 'EnergyPlus Workspace',
                       'id="pdf-file"', 'id="pdf-extract"', 'id="building-fields"',
                       'id="tab-building"', 'id="tab-chapter2"', 'id="tab-calibration"',
                       'id="building-svg"', 'id="ch2-svg"', 'id="comparison-panel"',
                       'id="spec-export"', 'id="send-to-ch2"',
                       'id="report-modal"', 'id="report-frame"'):
            self.assertIn(marker, markup)

    def test_pdf_extraction_endpoint_stores_audit_without_api_key(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            seen = {}

            def fake_extract(pdf_bytes, session_api_key=None, *, filename='uploaded.pdf'):
                seen['key'] = session_api_key
                seen['filename'] = filename
                return {
                    'provider': 'gemini',
                    'model': 'gemini-3.8-flash',
                    'api_key_source': 'session_input',
                    'filename': filename,
                    'pdf_bytes': len(pdf_bytes),
                    'pdf_sha256': '0' * 64,
                    'fields': {
                        'length_m': {'value': 15.0, 'status': 'extracted', 'limits': [2, 30], 'source_quote': '15 m', 'page': 1, 'unit_note': ''},
                        'width_m': {'value': 8.0, 'status': 'extracted', 'limits': [2, 30], 'source_quote': '8 m', 'page': 1, 'unit_note': ''},
                        'height_m': {'value': 3.0, 'status': 'extracted', 'limits': [2, 6], 'source_quote': '3 m', 'page': 1, 'unit_note': ''},
                        'layer_R_m2K_W': {'value': 3.0, 'status': 'extracted', 'limits': [0.2, 10], 'source_quote': 'R=3', 'page': 1, 'unit_note': ''},
                        'internal_gain_W': {'value': None, 'status': 'missing', 'limits': [0, 2000], 'source_quote': '', 'page': None, 'unit_note': ''},
                        'heating_setpoint_C': {'value': None, 'status': 'missing', 'limits': [15, 24], 'source_quote': '', 'page': None, 'unit_note': ''},
                    },
                    'missing_fields': ['internal_gain_W', 'heating_setpoint_C'],
                    'out_of_range_fields': [],
                    'complete': False,
                    'document_notes': '',
                }

            session = Session(root / 'review', root / 'raw', None, extract_pdf=fake_extract)
            pdf = b'%PDF-1.4\n%%EOF\n'
            result = session.extract_building_pdf({
                'filename': 'classroom.pdf',
                'pdf_base64': base64.b64encode(pdf).decode('ascii'),
                'api_key': 'ephemeral-key-123',
            })
            self.assertEqual(seen['key'], 'ephemeral-key-123')
            self.assertEqual(result['missing_fields'], ['internal_gain_W', 'heating_setpoint_C'])
            audit_file = root / 'review/pdf_extractions/extract_001.json'
            self.assertTrue(audit_file.is_file())
            self.assertNotIn('ephemeral-key-123', audit_file.read_text(encoding='utf-8'))
            self.assertTrue((root / 'raw/pdf_uploads/extract_001_classroom.pdf').is_file())

    def test_upload_preserves_original_csv_bytes(self):
        source = b'\xef\xbb\xbfinterval_start_utc,sensible_heating_W\r\n'
        encoded = base64.b64encode(source).decode('ascii')
        self.assertEqual(submission({'mode': 'upload', 'training': encoded, 'holdout': encoded}),
                         {'training': source, 'holdout': source})
        with self.assertRaisesRegex(ValueError, 'Invalid CSV payload'):
            submission({'mode': 'upload', 'training': '%', 'holdout': encoded})

    def test_authenticated_start_progress_download_and_finish(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            waiting, release = Event(), Event()
            ready = Queue()

            def execute(review, run, training, holdout):
                waiting.set()
                if not release.wait(5):
                    raise RuntimeError('Test did not release the worker.')
                (review / 'input_validation.json').write_text('{"verified":true}', encoding='utf-8')
                return {'status': 'blocked_or_failed', 'error': 'Test result'}

            session = Session(root / 'review', root / 'raw', execute)
            server = Thread(target=serve, args=(session, b'<html lang="ar"></html>', ready.put))
            server.start()
            try:
                url = urlsplit(ready.get(timeout=5))
                headers = {'X-CEC-Token': url.fragment, 'Origin': f'http://{url.netloc}',
                           'Content-Type': 'application/json'}
                def request(method, route, sent=None, data=None):
                    conn = HTTPConnection(url.hostname, url.port, timeout=4)
                    try:
                        conn.request(method, route, None if data is None else json.dumps(data), sent or {})
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()

                self.assertEqual(request('GET', '/')[0], 200)
                self.assertEqual(request('GET', '/api/state')[0], 403)
                self.assertEqual(request('POST', '/api/start', {**headers, 'Origin': 'http://example.invalid'},
                                         {'mode': 'demo'})[0], 403)
                data = PACKAGE / 'data'
                encode = lambda p: base64.b64encode((data / p).read_bytes()).decode('ascii')
                pair = {'mode': 'upload', 'training': encode('example_1200_training.csv'),
                        'holdout': encode('example_1200_holdout_missing_hour.csv')}
                status, body = request('POST', '/api/preview', headers, pair)
                self.assertEqual(status, 200)
                first = json.loads(body)
                self.assertFalse(first['valid'])
                self.assertEqual(first['scenarios']['holdout']['first_missing_utc'], ['2001-01-31T04:00:00Z'])
                pair['holdout'] = encode('example_1200_holdout.csv')
                status, body = request('POST', '/api/preview', headers, pair)
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)['valid'])
                self.assertEqual(len(list((session.review / 'csv_previews').glob('*.json'))), 2)
                self.assertEqual(session.snapshot()['jobs'], [])
                self.assertFalse(waiting.is_set())
                status, body = request('POST', '/api/start', headers, {'mode': 'demo'})
                self.assertEqual(status, 200)
                self.assertTrue(waiting.wait(2))
                self.assertEqual(json.loads(body)['jobs'][0]['status'], 'running')
                self.assertEqual(request('POST', '/api/start', headers, {'mode': 'demo'})[0], 409)
                self.assertEqual(request('POST', '/api/finish', headers, {})[0], 409)
                release.set()
                session.worker.join(3)
                self.assertEqual(request('GET', '/api/download/job_001/validation', headers),
                                 (200, b'{"verified":true}'))
                self.assertEqual(request('GET', '/api/download/job_001/error.log', headers)[0], 404)
                status, body = request('POST', '/api/finish', headers, {})
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)['finished'])
            finally:
                release.set()
                session.done.set()
                server.join(5)
                self.assertFalse(server.is_alive())


if __name__ == '__main__':
    unittest.main()

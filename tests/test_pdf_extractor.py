"""Verify Gemini PDF building extraction, missing-field handling, and key safety."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from pdf_extractor import clean_api_key, extract_building_pdf, test_gemini_api_key, validate_pdf_bytes


SAMPLE_PDF = b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n'


class PdfExtractorTests(unittest.TestCase):
    def test_rejects_non_pdf_header_and_missing_api_key(self):
        with self.assertRaisesRegex(ValueError, 'PDF header'):
            validate_pdf_bytes(b'not a pdf file')
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, 'Gemini API key is required'):
                extract_building_pdf(SAMPLE_PDF, None)

    def test_extracts_partial_fields_flags_missing_and_out_of_range(self):
        captured = {}

        def fake_transport(url, payload, api_key):
            captured['url'] = url
            captured['payload'] = payload
            captured['api_key'] = api_key
            body = {
                'candidates': [{
                    'content': {
                        'parts': [{
                            'text': json.dumps({
                                'fields': {
                                    'length_m': {'value': 15, 'source_quote': 'Length: 15 m', 'page': 1, 'unit_note': ''},
                                    'width_m': {'value': 8, 'source_quote': 'Width: 8 m', 'page': 1, 'unit_note': ''},
                                    'height_m': {'value': 9.5, 'source_quote': 'Height: 9.5 m', 'page': 1, 'unit_note': ''},
                                    'layer_R_m2K_W': {'value': 3.0, 'source_quote': 'R = 3.0 m2K/W', 'page': 1, 'unit_note': ''},
                                    'internal_gain_W': {'value': None, 'source_quote': '', 'page': None, 'unit_note': ''},
                                    'heating_setpoint_C': {'value': None, 'source_quote': '', 'page': None, 'unit_note': ''},
                                },
                                'document_notes': 'Internal gain and heating setpoint omitted.',
                            })
                        }]
                    }
                }]
            }
            return 200, json.dumps(body)

        result = extract_building_pdf(
            SAMPLE_PDF,
            'secret-test-key-999',
            filename='room_sheet.pdf',
            model='gemini-3.8-flash',
            transport=fake_transport,
        )
        # Key must never be placed in the URL query string or returned in the result.
        self.assertNotIn('secret-test-key-999', captured['url'])
        self.assertNotIn('secret-test-key-999', json.dumps(result))
        self.assertEqual(result['api_key_source'], 'session_input')
        self.assertFalse(result['complete'])
        self.assertEqual(result['missing_fields'], ['internal_gain_W', 'heating_setpoint_C'])
        self.assertEqual(result['out_of_range_fields'], ['height_m'])
        self.assertEqual(result['fields']['length_m']['status'], 'extracted')
        self.assertEqual(result['fields']['height_m']['status'], 'out_of_range')
        self.assertEqual(result['fields']['internal_gain_W']['status'], 'missing')
        self.assertIsNone(result['fields']['internal_gain_W']['value'])

    def test_redacts_api_key_from_transport_errors(self):
        def failing_transport(url, payload, api_key):
            return 500, 'Upstream failure for ' + api_key

        with self.assertRaises(ValueError) as ctx:
            extract_building_pdf(SAMPLE_PDF, 'top-secret-key-xyz', model='gemini-3.8-flash',
                                 transport=failing_transport, sleep_fn=lambda _s: None)
        self.assertNotIn('top-secret-key-xyz', str(ctx.exception))

    def test_retries_on_503_and_falls_back_to_next_model(self):
        calls = []

        def flaky_transport(url, payload, api_key):
            calls.append(url)
            if 'gemini-2.5-flash:' in url:
                return 503, json.dumps({'error': {'message': 'High demand'}})
            body = {
                'candidates': [{
                    'content': {
                        'parts': [{
                            'text': json.dumps({
                                'fields': {
                                    'length_m': {'value': 15, 'source_quote': '15 m', 'page': 1, 'unit_note': ''},
                                    'width_m': {'value': 8, 'source_quote': '8 m', 'page': 1, 'unit_note': ''},
                                    'height_m': {'value': 3, 'source_quote': '3 m', 'page': 1, 'unit_note': ''},
                                    'layer_R_m2K_W': {'value': 3, 'source_quote': 'R=3', 'page': 1, 'unit_note': ''},
                                    'internal_gain_W': {'value': None, 'source_quote': '', 'page': None, 'unit_note': ''},
                                    'heating_setpoint_C': {'value': None, 'source_quote': '', 'page': None, 'unit_note': ''},
                                },
                                'document_notes': '',
                            })
                        }]
                    }
                }]
            }
            return 200, json.dumps(body)

        with patch.dict(os.environ, {}, clear=True):
            result = extract_building_pdf(SAMPLE_PDF, 'key-123', transport=flaky_transport, sleep_fn=lambda _s: None)
        # Retried primary model twice, then succeeded on first fallback model.
        self.assertEqual(len(calls), 3)
        self.assertIn('gemini-2.5-flash:', calls[0])
        self.assertIn('gemini-2.5-flash:', calls[1])
        self.assertEqual(result['model'], 'gemini-2.5-flash-lite')
        self.assertEqual(result['missing_fields'], ['internal_gain_W', 'heating_setpoint_C'])

    def test_falls_back_to_next_model_on_timeout(self):
        calls = []

        def timeout_first(url, payload, api_key):
            calls.append(url)
            if len(calls) == 1:
                raise TimeoutError('timed out')
            body = {
                'candidates': [{
                    'content': {
                        'parts': [{
                            'text': json.dumps({
                                'fields': {
                                    'length_m': {'value': 15, 'source_quote': '15 m', 'page': 1, 'unit_note': ''},
                                    'width_m': {'value': 8, 'source_quote': '8 m', 'page': 1, 'unit_note': ''},
                                    'height_m': {'value': 3, 'source_quote': '3 m', 'page': 1, 'unit_note': ''},
                                    'layer_R_m2K_W': {'value': 3, 'source_quote': 'R=3', 'page': 1, 'unit_note': ''},
                                    'internal_gain_W': {'value': 100, 'source_quote': '100 W', 'page': 1, 'unit_note': ''},
                                    'heating_setpoint_C': {'value': 22, 'source_quote': '22 C', 'page': 1, 'unit_note': ''},
                                },
                                'document_notes': '',
                            })
                        }]
                    }
                }]
            }
            return 200, json.dumps(body)

        with patch.dict(os.environ, {}, clear=True):
            result = extract_building_pdf(SAMPLE_PDF, 'key-123', transport=timeout_first, sleep_fn=lambda _s: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result['model'], 'gemini-2.5-flash-lite')
        self.assertTrue(result['complete'])

    def test_routes_aq_keys_to_vertex_ai_express_endpoint(self):
        seen_urls = []

        def fake_transport(url, payload, api_key):
            seen_urls.append(url)
            body = {
                'candidates': [{
                    'content': {
                        'parts': [{
                            'text': json.dumps({
                                'fields': {
                                    'length_m': {'value': 15, 'source_quote': '15 m', 'page': 1, 'unit_note': ''},
                                    'width_m': {'value': 8, 'source_quote': '8 m', 'page': 1, 'unit_note': ''},
                                    'height_m': {'value': 3, 'source_quote': '3 m', 'page': 1, 'unit_note': ''},
                                    'layer_R_m2K_W': {'value': 3, 'source_quote': 'R=3', 'page': 1, 'unit_note': ''},
                                    'internal_gain_W': {'value': 100, 'source_quote': '100 W', 'page': 1, 'unit_note': ''},
                                    'heating_setpoint_C': {'value': 22, 'source_quote': '22 C', 'page': 1, 'unit_note': ''},
                                },
                                'document_notes': '',
                            })
                        }]
                    }
                }]
            }
            return 200, json.dumps(body)

        result = extract_building_pdf(SAMPLE_PDF, 'AQ.fake_vertex_express_key',
                                      model='gemini-2.5-flash', transport=fake_transport)
        self.assertEqual(result['provider'], 'vertex_express')
        self.assertTrue(seen_urls[0].startswith('https://aiplatform.googleapis.com/v1/publishers/google/models/'))
        self.assertTrue(result['complete'])

    def test_computes_multilayer_assembly_and_area_weighted_equivalent_r(self):
        def fake_transport(url, payload, api_key):
            body = {
                'candidates': [{
                    'content': {
                        'parts': [{
                            'text': json.dumps({
                                'fields': {
                                    'length_m': {'value': 12.2, 'source_quote': '12.2 m', 'page': 1, 'unit_note': ''},
                                    'width_m': {'value': 6.1, 'source_quote': '6.1 m', 'page': 1, 'unit_note': ''},
                                    'height_m': {'value': 2.7, 'source_quote': '2.7 m', 'page': 1, 'unit_note': ''},
                                    'layer_R_m2K_W': {'value': None, 'source_quote': '', 'page': None, 'unit_note': ''},
                                    'internal_gain_W': {'value': 200, 'source_quote': '200 W', 'page': 9, 'unit_note': ''},
                                    'heating_setpoint_C': {'value': 20, 'source_quote': '20 C', 'page': 9, 'unit_note': ''},
                                },
                                'detected_assemblies': [
                                    {
                                        'surface': 'wall',
                                        'label': 'Exterior Wall',
                                        'layers': [
                                            {'name': 'Brick', 'thickness_mm': 100, 'conductivity_W_mK': 0.8, 'r_value_m2K_W': None, 'page': 3},
                                            {'name': 'Air gap', 'thickness_mm': 50, 'conductivity_W_mK': None, 'r_value_m2K_W': 0.18, 'page': 3},
                                            {'name': 'Insulation', 'thickness_mm': 100, 'conductivity_W_mK': 0.04, 'r_value_m2K_W': None, 'page': 3},
                                        ],
                                    },
                                    {
                                        'surface': 'roof',
                                        'label': 'Roof',
                                        'layers': [
                                            {'name': 'Roof insulation', 'thickness_mm': 200, 'conductivity_W_mK': 0.04, 'r_value_m2K_W': None, 'page': 4},
                                        ],
                                    },
                                ],
                                'document_notes': 'Multi-layer wall and roof construction.',
                            })
                        }]
                    }
                }]
            }
            return 200, json.dumps(body)

        result = extract_building_pdf(SAMPLE_PDF, 'AIzaFakeKey', model='gemini-3.5-flash-lite', transport=fake_transport)
        self.assertEqual(result['missing_fields'], ['layer_R_m2K_W'])
        wall, roof = result['detected_assemblies']
        # Wall R = 0.1/0.8 + 0.18 + 0.1/0.04 = 0.125 + 0.18 + 2.5 = 2.805
        self.assertAlmostEqual(wall['computed_R_m2K_W'], 2.805, places=4)
        # Roof R = 0.2/0.04 = 5.0
        self.assertAlmostEqual(roof['computed_R_m2K_W'], 5.0, places=4)
        # Verify exact area-weighted steady-state conduction equivalence
        film = 1 / 3 + 1 / 10
        a_wall = 2 * (12.2 + 6.1) * 2.7
        a_roof = 12.2 * 6.1
        expected_eq = (a_wall + a_roof) / (a_wall / (2.805 + film) + a_roof / (5.0 + film)) - film
        self.assertAlmostEqual(result['equivalent_layer_R']['value_m2K_W'], expected_eq, places=4)
        self.assertTrue(result['equivalent_layer_R']['in_range'])
        self.assertEqual(result['equivalent_layer_R']['surfaces_used'], ['roof', 'wall'])

    def test_extracts_windows_and_computes_wwr_from_total_area(self):
        def fake_transport(url, payload, api_key):
            body = {
                'candidates': [{
                    'content': {
                        'parts': [{
                            'text': json.dumps({
                                'fields': {
                                    'length_m': {'value': 12.2, 'source_quote': '12.2 m', 'page': 1, 'unit_note': ''},
                                    'width_m': {'value': 6.1, 'source_quote': '6.1 m', 'page': 1, 'unit_note': ''},
                                    'height_m': {'value': 2.7, 'source_quote': '2.7 m', 'page': 1, 'unit_note': ''},
                                    'layer_R_m2K_W': {'value': None, 'source_quote': '', 'page': None, 'unit_note': ''},
                                    'internal_gain_W': {'value': 200, 'source_quote': '200 W', 'page': 9, 'unit_note': ''},
                                    'heating_setpoint_C': {'value': 20, 'source_quote': '20 C', 'page': 9, 'unit_note': ''},
                                },
                                'detected_assemblies': [],
                                'detected_windows': {
                                    'has_windows': True,
                                    'window_wwr': None,
                                    'total_window_area_m2': 19.764,
                                    'window_U_W_m2K': 1.8,
                                    'window_SHGC': 0.45,
                                    'source_quote': 'Total glazing 19.764 m2, U=1.8, SHGC=0.45',
                                    'page': 6,
                                },
                                'document_notes': '',
                            })
                        }]
                    }
                }]
            }
            return 200, json.dumps(body)

        result = extract_building_pdf(SAMPLE_PDF, 'AIzaFakeKey', model='gemini-3.5-flash-lite', transport=fake_transport)
        win = result['detected_windows']
        self.assertTrue(win['has_windows'])
        # Wall gross area = 2*(12.2+6.1)*2.7 = 98.82 -> 19.764 / 98.82 = 0.2000
        self.assertAlmostEqual(win['fields']['window_wwr']['value'], 0.2, places=4)
        self.assertEqual(win['fields']['window_wwr']['status'], 'extracted')
        self.assertAlmostEqual(win['fields']['window_U_W_m2K']['value'], 1.8, places=4)
        self.assertAlmostEqual(win['fields']['window_SHGC']['value'], 0.45, places=4)

    def test_clean_api_key_strips_prefixes_quotes_and_invisible_chars(self):
        self.assertEqual(clean_api_key('  "AIzaSyTest123"  '), 'AIzaSyTest123')
        self.assertEqual(clean_api_key("GEMINI_API_KEY='AIzaSyTest456'"), 'AIzaSyTest456')
        self.assertEqual(clean_api_key('Bearer AIzaSyTest789\u200f\ufeff'), 'AIzaSyTest789')
        with self.assertRaisesRegex(ValueError, 'spaces or non-ASCII'):
            clean_api_key('AIza bad key')

    def test_gemini_api_key_probe_and_fallback(self):
        calls = []

        def transport(url, payload, api_key):
            calls.append((url, payload['generationConfig']['maxOutputTokens'], api_key))
            if 'gemini-2.5-flash:' in url:
                return 404, json.dumps({'error': {'message': 'model not found'}})
            return 200, json.dumps({'candidates': [{'content': {'parts': [{'text': 'OK'}]}}]})

        with patch.dict(os.environ, {}, clear=True):
            res = test_gemini_api_key('GEMINI_API_KEY="AIzaProbeKey123"', transport=transport)
        self.assertTrue(res['ok'])
        self.assertEqual(res['provider'], 'gemini')
        self.assertEqual(res['model'], 'gemini-2.5-flash-lite')
        self.assertEqual(res['api_key_source'], 'session_input')
        self.assertEqual(calls[0][1], 32)
        self.assertEqual(calls[0][2], 'AIzaProbeKey123')

        def invalid_transport(url, payload, api_key):
            return 400, json.dumps({'error': {'message': 'API key not valid. Please pass a valid API key.'}})

        with self.assertRaisesRegex(ValueError, 'aistudio.google.com/apikey') as ctx:
            test_gemini_api_key('AIzaBadKeySecret', transport=invalid_transport)
        self.assertNotIn('AIzaBadKeySecret', str(ctx.exception))

    def test_frontend_request_helper_never_double_wraps_fetch_options(self):
        html = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        self.assertIn("request('/api/gemini/test-key', {api_key:", html)
        self.assertNotRegex(html, r"request\([^)]*,\s*\{\s*method\s*:")


if __name__ == '__main__':
    unittest.main()

"""Verification tests for FEAT-01 & FIX-02 (F-01 through F-05)."""

import base64
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from err_explainer import (
    MAX_DIAGNOSE_BYTES,
    explain_err_bytes,
    explain_err_file,
    explain_err_text,
    parse_err_log,
)
from web_server import SessionManager, build_web_config, make_web_server

FIXTURE_ROOT = PACKAGE / 'tests/fixtures/err'


class ErrExplainerTests(unittest.TestCase):
    def test_30_real_energyplus_fixtures_strict_no_misclassification(self):
        """F-02: ANY known rule that disagrees with expected_rule fails immediately."""
        manifest = json.loads((FIXTURE_ROOT / 'manifest.json').read_text(encoding='utf-8'))
        dev_hits = 0
        extra_hits = 0
        self.assertEqual(len(manifest['dev']), 20)
        self.assertEqual(len(manifest['holdout']), 10)

        for split, counter_name in (('dev', 'dev'), ('holdout', 'extra')):
            for case in manifest[split]:
                res = explain_err_file(FIXTURE_ROOT / case['file'])
                self.assertIsNotNone(res)
                self.assertTrue(res['deterministic'])
                top = res['root_causes'][0] if res['root_causes'] else None
                if top and top['known']:
                    # F-02 strictness: a known rule must NEVER give a wrong diagnosis / wrong fix.
                    self.assertEqual(
                        top['rule_id'],
                        case['expected_rule'],
                        f"Misclassified {case['name']}: expected {case['expected_rule']}, got {top['rule_id']}",
                    )
                if top and not top['known']:
                    self.assertEqual(top['fix_steps_ar'], [])
                    self.assertEqual(top['fix_steps_en'], [])
                if top and top['rule_id'] == case['expected_rule']:
                    if counter_name == 'dev':
                        dev_hits += 1
                    else:
                        extra_hits += 1

        self.assertEqual(dev_hits, 20)
        self.assertGreaterEqual(dev_hits + extra_hits, 28)

    def test_f01_clean_incomplete_unclassified_warnings_and_u_factor(self):
        """F-01: clean ONLY with version + Completed Successfully + 0 warnings."""
        # 1. Truly clean completed log (0 warnings, 0 severe, 0 fatal)
        truly_clean = (
            'Program Version,EnergyPlus, Version 24.1.0-9d7789a3ac, YMD=2026.12.26 18:00,\n'
            '   ************* EnergyPlus Completed Successfully-- 0 Warning; 0 Severe Errors;\n'
        )
        r_clean = explain_err_text(truly_clean)
        self.assertEqual(r_clean['status'], 'clean')
        self.assertEqual(r_clean['root_causes'], [])

        # 2. Empty, binary, truncated, and README.md must NEVER be marked clean
        readme_bytes = (PACKAGE / 'README.md').read_bytes()
        for label, blob in (
            ('empty', b''),
            ('whitespace', b'   \n\t\n'),
            ('binary', b'\xff\xfe\x00\x80\x81binary-garbage'),
            ('truncated', b'Program Version,EnergyPlus, Version 24.1.0\n   ** Warning ** Partial'),
            ('readme', readme_bytes),
        ):
            r = explain_err_bytes(blob)
            self.assertEqual(r['status'], 'incomplete_log', f'{label} got {r["status"]}')

        # 3. Completed log with unclassified warnings -> warnings_unclassified (not clean)
        r_ok_warn = explain_err_file(FIXTURE_ROOT / 'clean_ok.err')
        self.assertEqual(r_ok_warn['status'], 'warnings_unclassified')
        self.assertEqual(r_ok_warn['root_causes'], [])
        self.assertGreater(len(r_ok_warn['unclassified_warnings']), 0)

        # 4. U-factor warning (holdout_10) -> warnings_found with E015_OUT_OF_RANGE_VALUE
        r_u = explain_err_file(FIXTURE_ROOT / 'holdout/holdout_10_bad_window_u_value.err')
        self.assertEqual(r_u['status'], 'warnings_found')
        self.assertEqual(r_u['root_causes'][0]['rule_id'], 'E015_OUT_OF_RANGE_VALUE')

    def test_f02_duplicate_hvac_node_routes_to_e014_with_node_name(self):
        """F-02: Duplicate HVAC node must map to E014 and extract SAMENODE (not ROOM1/E005)."""
        r = explain_err_file(FIXTURE_ROOT / 'holdout/holdout_09_hvac_duplicate_node.err')
        self.assertEqual(r['status'], 'errors_found')
        top = r['root_causes'][0]
        self.assertEqual(top['rule_id'], 'E014_HVAC_NODE_ERROR')
        self.assertEqual(top['object_name'], 'SAMENODE')

    def test_f03_redos_resistance_5mb_single_line_under_2s(self):
        """F-03: 5 MB single-line log must finish in < 2.0 seconds without ReDoS."""
        payload = b'   ** Severe  ** ' + (b'Construction ' * 380000)
        self.assertLessEqual(len(payload), MAX_DIAGNOSE_BYTES)
        t0 = time.monotonic()
        res = explain_err_bytes(payload)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, f'5 MB single-line diagnosis took {elapsed:.2f}s')
        self.assertEqual(res['status'], 'errors_found')

    def test_f03_5000_errors_with_1600kb_idf_under_2s(self):
        """F-03: 5,000 errors paired with a 1.6 MB IDF must complete in < 2.0 seconds."""
        # Build a ~1.65 MB IDF (30,000 objects)
        idf_lines = ['Version,24.1;']
        for i in range(30000):
            idf_lines.append(f'Material,Mat_{i:05d},Rough,0.2,1.4,2200,880,0.9,0.7,0.7;')
        idf_text = '\n'.join(idf_lines)
        self.assertGreater(len(idf_text), 1_600_000)

        err_lines = ['Program Version,EnergyPlus, Version 24.1.0-9d7789a3ac,']
        for i in range(5000):
            err_lines.append(
                f'   ** Severe  ** BuildingSurface:Detailed="WALL_{i:04d}", invalid Construction Name="GHOST_{i:04d}".'
            )
        err_text = '\n'.join(err_lines)

        t0 = time.monotonic()
        res = explain_err_text(err_text, idf_text)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, f'5,000 errors + 1.6 MB IDF took {elapsed:.2f}s')
        self.assertEqual(res['status'], 'errors_found')
        self.assertEqual(len(res['root_causes']), 50)

    def test_f04_quoted_names_with_spaces_and_exact_idf_line_matching(self):
        """F-04: Preserve names with spaces, exact IDF field match, omit ambiguous lines."""
        idf = '\n'.join([
            'Version,24.1;',                                                      # line 1
            'Zone,Room10,0,0,0,0,1,1,3,30;',                                      # line 2
            'Zone,Room1,0,10,0,0,1,1,3,30;',                                      # line 3
            'Zone,,0,20,0,0,1,1,3,30;',                                           # line 4
            'BuildingSurface:Detailed,Wall North,Wall,ExtWall,Room1,,Outdoors;',  # line 5
            'BuildingSurface:Detailed,Wall South,Wall,ExtWall,Room1,,Outdoors;',  # line 6
            'Construction,Roof Assembly,GhostMat;',                               # line 7
        ])

        # Case 1: WALL SOUTH must point to line 6 (NOT Wall North on line 5)
        e1 = 'Program Version,EnergyPlus, Version 24.1.0,\n   ** Severe  ** BuildingSurface:Detailed="WALL SOUTH", invalid Construction Name="BAD".\n'
        r1 = explain_err_text(e1, idf)['root_causes'][0]
        self.assertEqual(r1['object_name'], 'WALL SOUTH')
        self.assertEqual(r1['idf_line'], 6)

        # Case 2: ROOM1 must point to line 3 (NOT Room10 on line 2)
        e2 = 'Program Version,EnergyPlus, Version 24.1.0,\n   ** Severe  ** InitSolarViewFactors: No surfaces in enclosure=ROOM1.\n'
        r2 = explain_err_text(e2, idf)['root_causes'][0]
        self.assertEqual(r2['object_name'], 'ROOM1')
        self.assertEqual(r2['idf_line'], 3)

        # Case 3: Blank zone name must point to line 4 (Zone,,), NOT Room10 on line 2
        e3 = 'Program Version,EnergyPlus, Version 24.1.0,\n   ** Severe  ** <root>[Zone] - Object name is required and cannot be blank or whitespace\n'
        r3 = explain_err_text(e3, idf)['root_causes'][0]
        self.assertEqual(r3['idf_line'], 4)

        # Case 4: Names with spaces in "DUAL SETPOINT" and "Construction ROOF ASSEMBLY"
        e4 = 'Program Version,EnergyPlus, Version 24.1.0,\n   ** Severe  ** Did not find matching material for Construction ROOF ASSEMBLY, missing material = GHOSTMAT\n'
        r4 = explain_err_text(e4, idf)['root_causes'][0]
        self.assertEqual(r4['object_type'], 'Construction')
        self.assertEqual(r4['object_name'], 'ROOF ASSEMBLY')
        self.assertEqual(r4['idf_line'], 7)

        e5 = 'Program Version,EnergyPlus, Version 24.1.0,\n   ** Severe  ** ThermostatSetpoint:DualSetpoint="DUAL SETPOINT", invalid Schedule Name="BAD".\n'
        r5 = explain_err_text(e5, idf)['root_causes'][0]
        self.assertEqual(r5['object_name'], 'DUAL SETPOINT')
        self.assertIsNone(r5['idf_line'])  # Not in IDF -> must omit line instead of guessing

    def test_f05_frontend_renders_job_diagnosis_bilingually(self):
        """F-05: Failed job cards in web/index.html must render job.diagnosis using renderDiagnosisInto."""
        html = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        self.assertIn('if (job.diagnosis)', html)
        self.assertIn('renderDiagnosisInto(diagWrap, job.diagnosis)', html)
        self.assertIn('warnings_unclassified', html)
        self.assertIn('incomplete_log', html)

    def test_unknown_error_never_invents_fix(self):
        novel = (
            'Program Version,EnergyPlus, Version 24.1.0-9d7789a3ac,\n'
            '   ** Severe  ** CustomExoticModule: QuantumFluxCapacitor failed in unit QFC-7.\n'
            '   **   ~~~   ** Continuation detail line about QFC-7.\n'
            '   **  Fatal  ** Errors occurred on processing input file. Preceding condition(s) cause termination.\n'
        )
        res = explain_err_text(novel)
        self.assertEqual(res['status'], 'errors_found')
        self.assertEqual(len(res['root_causes']), 1)
        top = res['root_causes'][0]
        self.assertEqual(top['rule_id'], 'E000_UNKNOWN')
        self.assertFalse(top['known'])
        self.assertEqual(top['fix_steps_ar'], [])
        self.assertEqual(top['fix_steps_en'], [])
        self.assertIn('Continuation detail line about QFC-7.', top['raw_message'])
        self.assertEqual(len(res['cascade_errors']), 1)

    def test_continuation_folding_and_size_limit(self):
        err_text = (
            'Program Version,EnergyPlus, Version 24.1.0,\n'
            '   ** Severe  ** InitPurchasedAir: In ZoneHVAC:IdealLoadsAirSystem = IDEAL1\n'
            '   **   ~~~   ** Zone Supply Air Node Name=WRONGNODE is not a zone inlet node.\n'
            '   **  Fatal  ** Preceding condition causes termination.\n'
        )
        idf_text = (
            'Version,24.1;\n'
            'Zone,Room1;\n'
            'ZoneHVAC:IdealLoadsAirSystem,IDEAL1,,WRONGNODE,EXH1;\n'
        )
        parsed = parse_err_log(err_text)
        self.assertEqual(len(parsed['entries']), 2)
        res = explain_err_text(err_text, idf_text)
        top = res['root_causes'][0]
        self.assertEqual(top['rule_id'], 'E014_HVAC_NODE_ERROR')
        self.assertEqual(top['idf_line'], 3)

        with self.assertRaisesRegex(ValueError, 'maximum allowed size'):
            explain_err_bytes(b'x' * (MAX_DIAGNOSE_BYTES + 1))

    def test_http_api_diagnose_endpoint_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = build_web_config(PACKAGE)
            mgr = SessionManager(PACKAGE, Path(td), cfg, max_concurrent=1)
            srv = make_web_server('127.0.0.1', 0, mgr)
            base = f'http://127.0.0.1:{srv.server_port}'
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                req_new = Request(f'{base}/api/session/new', data=b'{}',
                                  headers={'Content-Type': 'application/json'}, method='POST')
                with urlopen(req_new, timeout=10) as r:
                    tok = json.loads(r.read().decode('utf-8'))['token']

                err_raw = (FIXTURE_ROOT / 'dev/dev_03_low_specific_heat.err').read_bytes()
                idf_raw = b'Version,24.1;\nMaterial,Concrete,Rough,0.2,1.4,2200,50,0.9,0.7,0.7;\n'
                body = json.dumps({
                    'err_base64': base64.b64encode(err_raw).decode('ascii'),
                    'err_filename': '../../evil/eplusout.err',
                    'idf_base64': base64.b64encode(idf_raw).decode('ascii'),
                    'idf_filename': 'my_model.idf',
                }).encode('utf-8')
                req_diag = Request(
                    f'{base}/api/diagnose',
                    data=body,
                    headers={'Content-Type': 'application/json', 'X-CEC-Token': tok},
                    method='POST',
                )
                with urlopen(req_diag, timeout=10) as r:
                    self.assertEqual(r.status, 200)
                    data = json.loads(r.read().decode('utf-8'))
                self.assertEqual(data['status'], 'errors_found')
                self.assertEqual(data['err_filename'], 'eplusout.err')
                self.assertEqual(data['root_causes'][0]['rule_id'], 'E003_LOW_SPECIFIC_HEAT')
                self.assertEqual(data['root_causes'][0]['idf_line'], 2)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)


if __name__ == '__main__':
    unittest.main()

"""FEAT-03 verification tests: Reproducibility Bundle (.zip), live EP replay <=0.1%, privacy & report wording."""

import base64
import getpass
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen
import zipfile

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from chapter2_lab import run_chapter2_lab
from project_report import generate_project_report
from repro_bundle import _extract_assumptions, build_repro_bundle_bytes, scrub_sensitive_text
from runtime_resources import energyplus_paths
from serve_calibration import Session, handler_type
from weather_epw import parse_epw_bytes
from web_server import SessionManager, build_web_config, make_web_server
from whatif_lab import run_whatif_sweep
import csv
import http.server
import re

DHAHRAN_EPW = PACKAGE / 'data/weather/SAU_Dhahran_TMYx.epw'
RIYADH_EPW = PACKAGE / 'data/weather/SAU_Riyadh_TMYx.epw'


def _ep_exe():
    try:
        exe, idd = energyplus_paths(build_web_config(PACKAGE))
        return (exe, idd) if (exe.is_file() and idd.is_file()) else (None, None)
    except Exception:
        return None, None


def _total_site_energy_gj(sql_path):
    conn = sqlite3.connect(str(sql_path))
    row = conn.execute(
        "SELECT SUM(rd.Value) FROM ReportData rd "
        "JOIN ReportDataDictionary rdd ON rd.ReportDataDictionaryIndex = rdd.ReportDataDictionaryIndex "
        "WHERE rdd.Name LIKE '%Ideal Loads%Cooling Energy%'"
    ).fetchone()
    conn.close()
    return float(row[0]) / 1e9


class ReproBundleTests(unittest.TestCase):
    def test_privacy_scrubber_strips_keys_paths_and_username(self):
        user = getpass.getuser()
        sample = (
            f'Key=AIzaSyDummySecretKey123456789012345 path=D:\\agent\\runs\\P10A\\model.idf '
            f'user=C:\\Users\\{user}\\Desktop\\x.idf unix=/home/{user}/file.epw'
        )
        cleaned = scrub_sensitive_text(sample)
        self.assertNotIn('AIzaSyDummySecretKey', cleaned)
        self.assertNotIn('D:\\agent', cleaned)
        self.assertNotIn('C:\\Users', cleaned)
        if len(user) >= 3:
            self.assertNotIn(user.lower(), cleaned.lower())

    def test_project_report_uses_honest_verification_wording_and_bestest_disclaimer(self):
        with tempfile.TemporaryDirectory() as td:
            rev = Path(td)
            jdir = rev / 'jobs/job_001'
            jdir.mkdir(parents=True)
            (jdir / 'summary.json').write_text(json.dumps({
                'status': 'workflow_completed',
                'building': {'passed': True, 'mean_heating_W': 2322.1, 'expected': {'heating_W': 2322.1}},
                'inputs': {'length_m': 15, 'width_m': 8, 'height_m': 3, 'layer_R_m2K_W': 3.0},
            }), encoding='utf-8')
            snap = {
                'weather_active': {'display_name': 'Dhahran'},
                'jobs': [{'id': 'job_001', 'kind': 'building', 'status': 'workflow_completed', 'engine_processes_started': 1}],
            }
            generate_project_report(rev, PACKAGE, snap)
            html = (rev / 'project_report.html').read_text(encoding='utf-8')
            self.assertNotIn('نفس النتائج بدقة 100%', html)
            self.assertNotIn('V&amp;V Certificate', html)
            self.assertIn('تقرير التحقق', html)
            self.assertIn('Verification &amp; Reproducibility Report', html)
            self.assertIn('ولا يثبت صحة مدخلات أو افتراضات نموذج الطالب', html)
            self.assertIn("does not prove the correctness of the student's building inputs", html)

    def test_frontend_and_web_server_expose_repro_bundle_and_save_uploaded_epw(self):
        html = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        self.assertIn('downloadReproBundle', html)
        self.assertIn('/api/repro-bundle/', html)

        # Verify uploaded EPW bytes are preserved inside review/weather_uploads/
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
                epw_bytes = RIYADH_EPW.read_bytes()
                up_body = json.dumps({
                    'filename': 'custom_riyadh.epw',
                    'epw_base64': base64.b64encode(epw_bytes).decode('ascii'),
                }).encode('utf-8')
                req_up = Request(
                    f'{base}/api/weather/upload',
                    data=up_body,
                    headers={'Content-Type': 'application/json', 'X-CEC-Token': tok},
                    method='POST',
                )
                with urlopen(req_up, timeout=15) as r:
                    self.assertEqual(r.status, 200)
                info = mgr.get(tok)
                saved_epws = list((info['session'].review / 'weather_uploads').glob('*.epw'))
                self.assertEqual(len(saved_epws), 1)
                self.assertEqual(saved_epws[0].read_bytes(), epw_bytes)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

    def test_live_repro_bundle_unpack_and_replay_within_0_1_pct_bundled_and_uploaded_epw(self):
        """FEAT-03 acceptance: unpack zip outside project, run README command, match <=0.1% for bundled & uploaded EPW."""
        exe, idd = _ep_exe()
        if exe is None:
            self.skipTest('EnergyPlus executable not available; skipping live repro replay test.')
        cfg = build_web_config(PACKAGE)
        user = getpass.getuser()

        for label, epw_src in (('bundled', DHAHRAN_EPW), ('uploaded_custom', RIYADH_EPW)):
            with tempfile.TemporaryDirectory() as td_orig, tempfile.TemporaryDirectory() as td_clean:
                torig = Path(td_orig)
                tclean = Path(td_clean)
                # For uploaded_custom, copy EPW to a custom path simulating an uploaded user file
                actual_epw = tclean / 'user_uploaded_weather.epw' if label == 'uploaded_custom' else epw_src
                if label == 'uploaded_custom':
                    actual_epw.write_bytes(epw_src.read_bytes())
                wmeta = parse_epw_bytes(actual_epw.read_bytes(), filename=actual_epw.name)

                job_rev = torig / 'rev'
                job_run = torig / 'run'
                res = run_chapter2_lab(
                    PACKAGE, job_rev, job_run,
                    {
                        'envelope_type': 'custom', 'schedule_profile': 'saudi_classroom',
                        'length_m': 12.0, 'width_m': 8.0, 'height_m': 3.0,
                        'wall_R_m2K_W': 2.5, 'roof_R_m2K_W': 4.0, 'floor_R_m2K_W': 2.0,
                        'window_width_m': 4.0, 'window_height_m': 1.5, 'window_U_W_m2K': 2.2, 'window_SHGC': 0.35,
                    },
                    cfg, weather_path=actual_epw, weather_meta=wmeta,
                )
                self.assertEqual(res['status'], 'workflow_completed', res.get('error'))
                orig_sql = next(job_run.rglob('eplusout.sql'))
                orig_site_gj = _total_site_energy_gj(orig_sql)

                zip_bytes = build_repro_bundle_bytes(
                    'job_001', 'chapter2', job_rev, job_run,
                    weather_path=actual_epw, weather_meta=wmeta, job_summary=res, engine_version='24.1.0',
                )

                # Unpack into a completely clean folder outside the project
                unpack_dir = tclean / f'replay_{label}'
                unpack_dir.mkdir()
                with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
                    names = set(zf.namelist())
                    for req_file in ('model.idf', 'weather.epw', 'eplusout.err', 'manifest.json',
                                     'assumptions.csv', 'methods_ar.md', 'methods_en.md', 'README.md'):
                        self.assertIn(req_file, names, f'Missing {req_file} in {label} repro bundle')
                    self.assertTrue(any(n.startswith('results/') and n.endswith('.csv') for n in names))
                    zf.extractall(unpack_dir)

                # Verify manifest SHA-256 digests and privacy scrubbing
                manifest = json.loads((unpack_dir / 'manifest.json').read_text(encoding='utf-8'))
                for rel_name, expected_sha in manifest['files'].items():
                    actual_sha = hashlib.sha256((unpack_dir / rel_name).read_bytes()).hexdigest()
                    self.assertEqual(actual_sha, expected_sha, f'SHA mismatch for {rel_name}')
                    if not rel_name.endswith('.epw'):
                        txt = (unpack_dir / rel_name).read_text(encoding='utf-8', errors='replace')
                        self.assertNotIn('D:\\agent', txt)
                        self.assertNotIn('C:\\Users', txt)
                        if len(user) >= 3:
                            self.assertNotIn(user.lower(), txt.lower())

                # Run the exact README command in the clean unpacked folder
                readme = (unpack_dir / 'README.md').read_text(encoding='utf-8')
                self.assertIn('energyplus -w weather.epw -d out model.idf', readme)
                out_dir = unpack_dir / 'out'
                proc = subprocess.run(
                    [str(exe), '-i', str(idd), '-w', 'weather.epw', '-d', str(out_dir), 'model.idf'],
                    cwd=str(unpack_dir),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                replay_site_gj = _total_site_energy_gj(out_dir / 'eplusout.sql')
                rel_diff_pct = abs(replay_site_gj - orig_site_gj) / max(1e-6, orig_site_gj) * 100.0
                self.assertLessEqual(
                    rel_diff_pct,
                    0.1,
                    f'{label} replay mismatch: orig={orig_site_gj:.4f} GJ vs replay={replay_site_gj:.4f} GJ ({rel_diff_pct:.3f}%)',
                )

    def test_k01_multi_case_whatif_repro_bundle_replays_every_case_within_0_1_pct(self):
        """K-01: Multi-case jobs bundle EVERY case under models/<case>/ and replay each within <=0.1%."""
        exe, idd = _ep_exe()
        if exe is None:
            self.skipTest('EnergyPlus executable not available; skipping multi-case live replay test.')
        cfg = build_web_config(PACKAGE)
        wmeta = parse_epw_bytes(DHAHRAN_EPW.read_bytes(), filename=DHAHRAN_EPW.name)
        with tempfile.TemporaryDirectory() as td_orig, tempfile.TemporaryDirectory() as td_clean:
            job_rev, job_run = Path(td_orig) / 'rev', Path(td_orig) / 'run'
            payload = {
                'mode': 'single_param',
                'parameter': 'window_SHGC',
                'values': [0.25, 0.55],
                'base_spec': {
                    'envelope_type': 'custom', 'schedule_profile': 'saudi_classroom',
                    'length_m': 12.0, 'width_m': 8.0, 'height_m': 3.0,
                    'wall_R_m2K_W': 2.5, 'roof_R_m2K_W': 4.0, 'floor_R_m2K_W': 2.0,
                    'window_width_m': 4.0, 'window_height_m': 1.5, 'window_U_W_m2K': 2.2, 'window_SHGC': 0.35,
                },
            }
            res = run_whatif_sweep(PACKAGE, job_rev, job_run, payload, cfg, weather_path=DHAHRAN_EPW, weather_meta=wmeta)
            self.assertEqual(res['status'], 'workflow_completed', res.get('error'))
            self.assertEqual(len(res['rows']), 2)

            zip_bytes = build_repro_bundle_bytes(
                'job_whatif', 'whatif', job_rev, job_run,
                weather_path=DHAHRAN_EPW, weather_meta=wmeta, job_summary=res, engine_version='24.1.0',
            )
            unpack = Path(td_clean) / 'unpacked'
            unpack.mkdir()
            with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
                zf.extractall(unpack)
            manifest = json.loads((unpack / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(len(manifest['cases']), 2)
            readme = (unpack / 'README.md').read_text(encoding='utf-8')
            for idx, cname in enumerate(manifest['cases']):
                self.assertIn(f'models/{cname}/model.idf', readme)
                out_dir = unpack / 'out' / cname
                proc = subprocess.run(
                    [str(exe), '-i', str(idd), '-w', 'weather.epw', '-d', str(out_dir), f'models/{cname}/model.idf'],
                    cwd=str(unpack), capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                replay_cool_gj = _total_site_energy_gj(out_dir / 'eplusout.sql')
                orig_cool_gj = float(res['rows'][idx]['cooling_GJ'])
                diff_pct = abs(replay_cool_gj - orig_cool_gj) / max(1e-6, orig_cool_gj) * 100.0
                self.assertLessEqual(diff_pct, 0.1, f'Case {cname}: orig={orig_cool_gj} vs replay={replay_cool_gj}')

    def test_k02_accurate_source_attribution_and_no_12_item_truncation(self):
        """K-02: Default run has 0 student_input_unsourced; custom values & epw_001 are attributed accurately."""
        from hvac_lab import validate_hvac_spec
        HVAC_DEF = validate_hvac_spec({})
        rows_def = _extract_assumptions(
            'hvac', {'spec': dict(HVAC_DEF)},
            {'id': 'sau_dhahran', 'filename': 'SAU_Dhahran_TMYx.epw'},
            submitted_inputs={},
        )
        self.assertEqual([r for r in rows_def if r[3] == 'student_input_unsourced'], [])

        # Custom infiltration_ach=1.7 + uploaded epw_001 -> BOTH marked student_input_unsourced
        custom_spec = dict(HVAC_DEF, infiltration_ach=1.7)
        rows_cust = _extract_assumptions(
            'hvac', {'spec': custom_spec},
            {'id': 'epw_001', 'filename': 'my_site.epw'},
            submitted_inputs={'infiltration_ach': 1.7},
        )
        by_param = {r[0]: r[3] for r in rows_cust}
        self.assertEqual(by_param['infiltration_ach'], 'student_input_unsourced')
        self.assertEqual(by_param['weather_file'], 'student_input_unsourced')
        self.assertEqual(by_param['wall_R_m2K_W'], 'platform_default')

        # Multi-Zone assumptions include LPD, EPD, and occupants
        rows_mz = _extract_assumptions(
            'multizone_gbxml',
            {
                'options': {'hvac_system': 'ideal_loads', 'infiltration_ach': 0.35},
                'model': {
                    'total_floor_area_m2': 120.0, 'total_window_area_m2': 24.0,
                    'spaces': [{'area_m2': 120.0, 'lpd_w_m2': 9.5, 'epd_w_m2': 7.5, 'people': 12.0}],
                },
            },
            {'id': 'sau_dhahran', 'filename': 'SAU_Dhahran_TMYx.epw'},
        )
        mz_params = {r[0]: r[1] for r in rows_mz}
        self.assertEqual(mz_params['lighting_power_density'], 9.5)
        self.assertEqual(mz_params['equipment_power_density'], 7.5)
        self.assertEqual(mz_params['total_occupants'], 12.0)

    def test_k03_api_route_parity_and_get_project_report_on_both_servers(self):
        """K-03: Every /api/ route called in web/index.html exists in both local & web servers; GET /api/project-report works on both."""
        html = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        local_src = (PACKAGE / 'python/serve_calibration.py').read_text(encoding='utf-8')
        web_src = (PACKAGE / 'python/web_server.py').read_text(encoding='utf-8')
        routes = set(re.findall(r"request\('(/api/[a-z0-9\-/]+)", html))
        for rt in sorted(routes):
            prefix = rt.rstrip('/')
            if prefix in ('/api/download', '/api/repro-bundle'):
                continue
            self.assertIn(prefix, local_src, f'Route {prefix} missing in serve_calibration.py')
            self.assertIn(prefix, web_src, f'Route {prefix} missing in web_server.py')

        # Live GET /api/project-report on web_server.py AND serve_calibration.py
        with tempfile.TemporaryDirectory() as td:
            # 1. Public web server
            cfg = build_web_config(PACKAGE)
            mgr = SessionManager(PACKAGE, Path(td) / 'web', cfg, max_concurrent=1)
            srv = make_web_server('127.0.0.1', 0, mgr)
            base = f'http://127.0.0.1:{srv.server_port}'
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                req_new = Request(f'{base}/api/session/new', data=b'{}',
                                  headers={'Content-Type': 'application/json'}, method='POST')
                with urlopen(req_new, timeout=10) as r:
                    tok = json.loads(r.read().decode('utf-8'))['token']
                sess = mgr.get(tok)['session']
                jdir = sess.review / 'jobs/job_001'
                jdir.mkdir(parents=True)
                (jdir / 'summary.json').write_text(json.dumps({
                    'status': 'workflow_completed',
                    'building': {'passed': True, 'mean_heating_W': 2322.1, 'expected': {'heating_W': 2322.1}},
                    'inputs': {'length_m': 15, 'width_m': 8, 'height_m': 3, 'layer_R_m2K_W': 3.0},
                }), encoding='utf-8')
                sess.jobs.append({'id': 'job_001', 'kind': 'building', 'status': 'workflow_completed', 'engine_processes_started': 1})

                req_pr = Request(f'{base}/api/project-report', headers={'X-CEC-Token': tok}, method='GET')
                with urlopen(req_pr, timeout=10) as r:
                    self.assertEqual(r.status, 200)
                    body = r.read().decode('utf-8')
                    self.assertIn('Verification', body)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

            # 2. Local server (serve_calibration.py)
            lrev, lrun = Path(td) / 'lrev', Path(td) / 'lrun'
            lrev.mkdir()
            lrun.mkdir()
            lsess = Session(lrev, lrun, lambda *a: None, package=PACKAGE)
            ljdir = lrev / 'jobs/job_001'
            ljdir.mkdir(parents=True)
            (ljdir / 'summary.json').write_text(json.dumps({
                'status': 'workflow_completed',
                'building': {'passed': True, 'mean_heating_W': 2322.1, 'expected': {'heating_W': 2322.1}},
                'inputs': {'length_m': 15, 'width_m': 8, 'height_m': 3, 'layer_R_m2K_W': 3.0},
            }), encoding='utf-8')
            lsess.jobs.append({'id': 'job_001', 'kind': 'building', 'status': 'workflow_completed', 'engine_processes_started': 1})
            ltok = 'local-test-token-123'
            lsrv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), http.server.BaseHTTPRequestHandler)
            lhost = f'127.0.0.1:{lsrv.server_port}'
            lsrv.RequestHandlerClass = handler_type(lsess, lhost, ltok, b'<html></html>')
            lth = threading.Thread(target=lsrv.serve_forever, daemon=True)
            lth.start()
            try:
                req_lpr = Request(f'http://{lhost}/api/project-report', headers={'X-CEC-Token': ltok}, method='GET')
                with urlopen(req_lpr, timeout=10) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn('Verification', r.read().decode('utf-8'))
            finally:
                lsrv.shutdown()
                lsrv.server_close()
                lth.join(timeout=5)

    def test_k05_modified_package_file_fails_manifest_check_and_ui_has_no_vv_certificate(self):
        """K-05: Tampered manifest file must NOT show Verified; web/index.html has no V&V Certificate labels."""
        ui_html = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        self.assertNotIn('شهادة V&V', ui_html)
        self.assertNotIn('شهادة التحقق V&V', ui_html)
        self.assertNotIn('V&V Certificate', ui_html)

        with tempfile.TemporaryDirectory() as td:
            fake_pkg = Path(td) / 'pkg'
            (fake_pkg / 'python').mkdir(parents=True)
            (fake_pkg / 'python/sample.py').write_text('print("tampered")\n', encoding='utf-8')
            (fake_pkg / 'package_manifest.json').write_text(json.dumps({
                'files': {'python/sample.py': '0' * 64}
            }), encoding='utf-8')
            rev = Path(td) / 'rev'
            jdir = rev / 'jobs/job_001'
            jdir.mkdir(parents=True)
            (jdir / 'summary.json').write_text(json.dumps({
                'status': 'workflow_completed',
                'building': {'passed': True, 'mean_heating_W': 2322.1, 'expected': {'heating_W': 2322.1}},
                'inputs': {'length_m': 15, 'width_m': 8, 'height_m': 3, 'layer_R_m2K_W': 3.0},
            }), encoding='utf-8')
            snap = {
                'weather_active': {'display_name': 'Dhahran'},
                'jobs': [{'id': 'job_001', 'kind': 'building', 'status': 'workflow_completed', 'engine_processes_started': 1}],
            }
            generate_project_report(rev, fake_pkg, snap)
            pr = (rev / 'project_report.html').read_text(encoding='utf-8')
            self.assertIn('Package integrity notice: 1 of 1', pr)
            self.assertIn('تنبيه سلامة الحزمة', pr)

    def test_l02_actual_multizone_run_repro_bundle_includes_lpd_epd_people(self):
        """L-02: Real Multi-Zone run repro bundle contains LPD, EPD, and occupants (no missing spaces!)."""
        from multizone_gbxml import run_multizone_gbxml
        from weather_epw import parse_epw_bytes
        raw = (PACKAGE / 'data/example_kfupm_multizone.xml').read_bytes()
        epw = PACKAGE / 'data/weather/SAU_Dhahran_TMYx.epw'
        wmeta = parse_epw_bytes(epw.read_bytes(), epw.name)
        cfg = json.loads((PACKAGE / 'data/settings.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as td:
            jrev, jrun = Path(td) / 'rev', Path(td) / 'run'
            jrev.mkdir()
            jrun.mkdir()
            summary = run_multizone_gbxml(
                PACKAGE, jrev, jrun,
                {'raw_bytes': raw, 'filename': 'kfupm.xml', 'options': {}},
                cfg, weather_path=epw, weather_meta=wmeta,
            )
            self.assertEqual(summary['status'], 'workflow_completed')
            zbytes = build_repro_bundle_bytes(
                'job_001', 'multizone_gbxml', jrev, jrun,
                weather_path=epw, weather_meta=wmeta, job_summary=summary,
            )
            with zipfile.ZipFile(io.BytesIO(zbytes), 'r') as zf:
                acsv = zf.read('assumptions.csv').decode('utf-8')
                mar = zf.read('methods_ar.md').decode('utf-8')
                men = zf.read('methods_en.md').decode('utf-8')
                for key in ('lighting_power_density', 'equipment_power_density', 'total_occupants'):
                    self.assertIn(key, acsv)
                    self.assertIn(key, mar)
                    self.assertIn(key, men)

            # Also verify fallback IDF parsing when summary lacks model['spaces']
            stripped = json.loads(json.dumps(summary))
            stripped['model'].pop('spaces', None)
            zbytes2 = build_repro_bundle_bytes(
                'job_001', 'multizone_gbxml', jrev, jrun,
                weather_path=epw, weather_meta=wmeta, job_summary=stripped,
            )
            with zipfile.ZipFile(io.BytesIO(zbytes2), 'r') as zf:
                acsv2 = zf.read('assumptions.csv').decode('utf-8')
                for key in ('lighting_power_density', 'equipment_power_density', 'total_occupants'):
                    self.assertIn(key, acsv2)

    def test_l03_docker_like_runtime_dir_passes_manifest_verification(self):
        """L-03: Package containing only python/, web/, data/, package_manifest.json passes verification."""
        import shutil
        with tempfile.TemporaryDirectory() as td:
            dk = Path(td) / 'docker_app'
            dk.mkdir()
            for sub in ('python', 'web', 'data'):
                shutil.copytree(PACKAGE / sub, dk / sub)
            shutil.copy2(PACKAGE / 'package_manifest.json', dk / 'package_manifest.json')
            rev = Path(td) / 'rev'
            jdir = rev / 'jobs/job_001'
            jdir.mkdir(parents=True)
            (jdir / 'summary.json').write_text(json.dumps({
                'status': 'workflow_completed',
                'building': {'passed': True, 'mean_heating_W': 2322.1, 'expected': {'heating_W': 2322.1}},
                'inputs': {'length_m': 15, 'width_m': 8, 'height_m': 3, 'layer_R_m2K_W': 3.0},
            }), encoding='utf-8')
            snap = {
                'weather_active': {'display_name': 'Dhahran'},
                'jobs': [{'id': 'job_001', 'kind': 'building', 'status': 'workflow_completed', 'engine_processes_started': 1}],
            }
            generate_project_report(rev, dk, snap)
            pr = (rev / 'project_report.html').read_text(encoding='utf-8')
            self.assertIn('Runtime package integrity verified', pr)
            self.assertNotIn('معدّلاً أو مفقوداً', pr)

            # Tampering a runtime file MUST still fail
            (dk / 'python/repro_bundle.py').write_text('# tampered\n', encoding='utf-8')
            generate_project_report(rev, dk, snap)
            pr2 = (rev / 'project_report.html').read_text(encoding='utf-8')
            self.assertIn('Package integrity notice: 1 of', pr2)


if __name__ == '__main__':
    unittest.main()

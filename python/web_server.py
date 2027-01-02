"""Multi-Session Public Web Server for Campus Energy Copilot.

Serves Campus Energy Copilot on 0.0.0.0:$PORT (default 7860 for Hugging Face Spaces,
Docker, Railway, Fly.io, or university Linux/Windows VMs) using Python's standard
library only:
  - Isolated per-visitor Session workspaces created via POST /api/session/new.
  - Cross-platform EnergyPlus auto-detection (24.x, 25.x, or 26.x on Linux & Windows).
  - Global simulation semaphore to protect RAM across concurrent users.
  - Automatic idle-session expiration and temp-directory cleanup.
  - Direct in-browser REVIEW.zip export via GET /api/bundle.
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit
import zipfile

PYTHON_DIR = Path(__file__).resolve().parent
PACKAGE_ROOT = PYTHON_DIR.parent
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

from ashrae140_benchmark import run_ashrae140_benchmark
from ashrae_calibration import run_ashrae_calibration
from building_workflow import run_building
from calibrate_csv import workflow
from chapter2_lab import run_chapter2_lab
from hvac_lab import run_hvac_comparison
from monthly_calibration import run_monthly_calibration
from multizone_gbxml import run_multizone_gbxml
from pdf_extractor import test_gemini_api_key
from reference_inputs import require
from resource_guard import dump
from run_native_csv import run_case
from run_spatial import ALGORITHM, DAYS, STEPS_PER_HOUR
from runtime_resources import detect_energyplus_version, energyplus_paths
from serve_calibration import (
    ASHRAE_REQUEST_LIMIT,
    DIAGNOSE_REQUEST_LIMIT,
    EPW_REQUEST_LIMIT,
    GBXML_REQUEST_LIMIT,
    PDF_REQUEST_LIMIT,
    REQUEST_LIMIT,
    Session,
    diagnose_submission,
    unique_json,
)
from simulate_box import read
from whatif_lab import run_whatif_sweep

CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:; frame-src 'self' blob:; "
    "base-uri 'none'; form-action 'none'"
)


class SessionManager:
    """Thread-safe multi-visitor Session registry with concurrency & TTL management."""

    def __init__(self, package, work_root, config, max_concurrent=2, ttl_seconds=5400, max_sessions=60):
        self.package = Path(package).resolve()
        self.work_root = Path(work_root).resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.config = dict(config)
        self.sem = threading.Semaphore(max(1, int(max_concurrent)))
        self.ttl_seconds = max(300, int(ttl_seconds))
        self.max_sessions = max(5, int(max_sessions))
        self.lock = threading.Lock()
        self.sessions = {}  # token -> {'sid', 'session', 'review', 'run', 'last_seen'}
        self._ip_hits = {}  # ip -> [monotonic timestamps] for /api/session/new rate limiting

        exe, idd = energyplus_paths(self.config)
        self.engine_ready = bool(exe.is_file() and idd.is_file())
        mm, full = detect_energyplus_version(exe) if self.engine_ready else ('24.1', 'unavailable')
        self.config['energyplus_version_mm'] = mm
        self.engine_version = full
        self.engine_executable = str(exe)

        self._janitor = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._janitor.start()

    def allow_new_session(self, client_ip, limit_per_minute=20):
        """Sliding-window per-IP rate limiter for POST /api/session/new."""
        now = time.monotonic()
        ip = str(client_ip or 'unknown')
        with self.lock:
            hits = [t for t in self._ip_hits.get(ip, []) if now - t < 60.0]
            if len(hits) >= limit_per_minute:
                self._ip_hits[ip] = hits
                return False
            hits.append(now)
            self._ip_hits[ip] = hits
            return True

    def _build_session(self, review, run):
        pkg = self.package
        cfg = self.config
        sem = self.sem

        def execute(job_review, job_run, training, holdout):
            def simulate(name, resistance, density, profile, constant, tolerance):
                case = job_review / 'cases' / name
                case.mkdir(parents=True)
                result = run_case(
                    pkg, job_run / name, case, cfg, resistance, density, DAYS, STEPS_PER_HOUR,
                    ALGORITHM, space_constant=constant, inside_face_tolerance=tolerance, profile=profile,
                )
                dump(case / 'native_csv_checks.json', result)
                require(result['csv_sql_passed'] and result['transient_run_checks']['passed'],
                        f'Native CSV or transient verification failed for {name}.')
                return case / 'energyplus_utc.csv', case / 'eplusout.eio'

            with sem:
                return workflow(pkg, job_review, simulate, training, holdout)

        def execute_building(job_review, job_run, draft_dir, draft):
            with sem:
                return run_building(pkg, job_review, job_run, draft_dir, draft, cfg)

        def execute_chapter2(job_review, job_run, spec):
            w_path, w_meta = sess.active_weather()
            with sem:
                return run_chapter2_lab(pkg, job_review, job_run, spec, cfg,
                                        weather_path=w_path, weather_meta=w_meta)

        def execute_hvac(job_review, job_run, spec):
            w_path, w_meta = sess.active_weather()
            with sem:
                return run_hvac_comparison(pkg, job_review, job_run, spec, cfg,
                                           weather_path=w_path, weather_meta=w_meta)

        def execute_whatif(job_review, job_run, payload):
            w_path, w_meta = sess.active_weather()
            with sem:
                return run_whatif_sweep(pkg, job_review, job_run, payload, cfg,
                                        weather_path=w_path, weather_meta=w_meta)

        def execute_ashrae_cal(job_review, job_run, payload):
            w_path, w_meta = sess.active_weather()
            with sem:
                return run_ashrae_calibration(pkg, job_review, job_run, payload, cfg,
                                              weather_path=w_path, weather_meta=w_meta)

        def execute_monthly_cal(job_review, job_run, payload):
            w_path, w_meta = sess.active_weather()
            with sem:
                return run_monthly_calibration(pkg, job_review, job_run, payload, cfg,
                                               weather_path=w_path, weather_meta=w_meta)

        def execute_multizone(job_review, job_run, payload):
            w_path, w_meta = sess.active_weather()
            with sem:
                return run_multizone_gbxml(pkg, job_review, job_run, payload, cfg,
                                           weather_path=w_path, weather_meta=w_meta)

        def execute_benchmark(job_review, job_run):
            with sem:
                return run_ashrae140_benchmark(pkg, job_review, job_run, cfg)

        sess = Session(
            review, run, execute,
            execute_building=execute_building,
            execute_chapter2=execute_chapter2,
            execute_hvac=execute_hvac,
            execute_whatif=execute_whatif,
            execute_ashrae_cal=execute_ashrae_cal,
            execute_monthly_cal=execute_monthly_cal,
            execute_multizone=execute_multizone,
            execute_benchmark=execute_benchmark,
            package=pkg,
        )
        return sess

    def create(self):
        with self.lock:
            self._evict_expired_locked()
            if len(self.sessions) >= self.max_sessions:
                # Evict oldest idle session without an active running worker.
                oldest = sorted(self.sessions.items(), key=lambda kv: kv[1]['last_seen'])
                for tok, info in oldest:
                    if not info['session'].worker or not info['session'].worker.is_alive():
                        self._drop_locked(tok)
                        break
            sid = f'web_{secrets.token_hex(6)}'
            token = secrets.token_urlsafe(32)
            base = self.work_root / sid
            review = base / 'review'
            run = base / 'run'
            review.mkdir(parents=True, exist_ok=True)
            run.mkdir(parents=True, exist_ok=True)
            sess = self._build_session(review, run)
            self.sessions[token] = {
                'sid': sid,
                'session': sess,
                'review': review,
                'run': run,
                'base': base,
                'last_seen': time.monotonic(),
            }
            return {
                'token': token,
                'session_id': sid,
                'mode': 'public_web',
                'engine_version': self.engine_version,
            }

    def get(self, token):
        if not token:
            return None
        with self.lock:
            info = self.sessions.get(token)
            if not info:
                return None
            info['last_seen'] = time.monotonic()
            return info

    def build_bundle_bytes(self, info):
        """Package the visitor's review directory as an in-memory ZIP archive."""
        sess = info['session']
        try:
            sess.build_project_report()
        except Exception:
            pass
        buf = io.BytesIO()
        review = info['review']
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for fp in sorted(review.rglob('*')):
                if fp.is_file():
                    zf.write(fp, fp.relative_to(review).as_posix())
        return buf.getvalue()

    def _drop_locked(self, token):
        info = self.sessions.pop(token, None)
        if info:
            try:
                info['session'].done.set()
            except Exception:
                pass
            shutil.rmtree(info['base'], ignore_errors=True)

    def _evict_expired_locked(self):
        now = time.monotonic()
        expired = [
            tok for tok, info in self.sessions.items()
            if (now - info['last_seen'] > self.ttl_seconds)
            and (not info['session'].worker or not info['session'].worker.is_alive())
        ]
        for tok in expired:
            self._drop_locked(tok)

    def _cleanup_loop(self):
        while True:
            time.sleep(120)
            with self.lock:
                self._evict_expired_locked()


def make_web_server(host, port, manager):
    page = (manager.package / 'web/index.html').read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def send_headers(self, status, content_type, length, extra=None):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(length))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'SAMEORIGIN')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', CSP)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()

        def reply(self, status, payload):
            body = json.dumps(payload, ensure_ascii=True).encode('utf-8')
            self.send_headers(status, 'application/json; charset=utf-8', len(body))
            self.wfile.write(body)

        def _session_info(self):
            tok = self.headers.get('X-CEC-Token') or self.headers.get('X-Session-Token', '')
            return manager.get(tok)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ('/', '/index.html'):
                self.send_headers(200, 'text/html; charset=utf-8', len(page))
                self.wfile.write(page)
                return
            if path == '/health':
                with manager.lock:
                    cnt = len(manager.sessions)
                self.reply(200, {
                    'ok': bool(manager.engine_ready),
                    'mode': 'public_web',
                    'engine_ready': bool(manager.engine_ready),
                    'engine_version': manager.engine_version,
                    'active_sessions': cnt,
                })
                return
            if path == '/assets/author_tarek.jpg':
                photo = manager.package / 'web/author_tarek.jpg'
                if photo.is_file():
                    data = photo.read_bytes()
                    self.send_headers(200, 'image/jpeg', len(data))
                    self.wfile.write(data)
                    return
                self.reply(404, {'error': 'Asset not found.'})
                return

            info = self._session_info()
            if not info:
                self.reply(403, {'error': 'Session expired or missing. Reload to start a new session.'})
                return
            sess = info['session']
            if path == '/api/state':
                snap = sess.snapshot()
                snap['public_web'] = True
                snap['engine_version'] = manager.engine_version
                self.reply(200, snap)
                return
            if path == '/api/bundle':
                data = manager.build_bundle_bytes(info)
                self.send_headers(200, 'application/zip', len(data), {
                    'Content-Disposition': f'attachment; filename="CEC_{info["sid"]}_REVIEW.zip"',
                })
                self.wfile.write(data)
                return
            if path == '/api/project-report':
                try:
                    data, fname = sess.project_report_bytes()
                    self.send_headers(200, 'text/html; charset=utf-8', len(data), {
                        'Content-Disposition': f'attachment; filename="{fname}"',
                    })
                    self.wfile.write(data)
                except ValueError as exc:
                    self.reply(400, {'error': str(exc)})
                return
            if path == '/api/project-report/file':
                rp = sess.review / 'project_report.html'
                if not rp.is_file():
                    self.reply(404, {'error': 'Project report not yet generated.'})
                    return
                data = rp.read_bytes()
                self.send_headers(200, 'text/html; charset=utf-8', len(data), {
                    'Content-Disposition': 'attachment; filename="project_report.html"',
                })
                self.wfile.write(data)
                return
            parts = [unquote(p) for p in path.split('/') if p]
            if len(parts) == 3 and parts[:2] == ['api', 'repro-bundle']:
                try:
                    data, fname = sess.repro_bundle_bytes(parts[2], engine_version=manager.engine_version)
                    self.send_headers(200, 'application/zip', len(data), {
                        'Content-Disposition': f'attachment; filename="{fname}"',
                    })
                    self.wfile.write(data)
                except ValueError as exc:
                    self.reply(400, {'error': str(exc)})
                return
            if len(parts) == 4 and parts[:2] == ['api', 'download']:
                target = sess.download_path(parts[2], parts[3])
                if target is None:
                    self.reply(404, {'error': 'File unavailable.'})
                    return
                data = target[0].read_bytes()
                ctype = (
                    'text/html; charset=utf-8' if target[1].endswith('.html')
                    else 'application/json; charset=utf-8' if target[1].endswith('.json')
                    else 'text/csv; charset=utf-8' if target[1].endswith('.csv')
                    else 'text/plain; charset=utf-8'
                )
                self.send_headers(200, ctype, len(data), {
                    'Content-Disposition': f'attachment; filename="{target[1]}"',
                })
                self.wfile.write(data)
                return
            self.reply(404, {'error': 'Unknown route.'})

        def do_POST(self):
            path = urlsplit(self.path).path
            if path == '/api/session/new':
                fwd = self.headers.get('X-Forwarded-For', '').split(',')[0].strip()
                client_ip = fwd or (self.client_address[0] if self.client_address else 'unknown')
                if not manager.allow_new_session(client_ip):
                    self.reply(429, {'error': 'Too many new sessions from this IP. Please wait a minute.'})
                    return
                self.reply(200, manager.create())
                return
            info = self._session_info()
            if not info:
                self.reply(403, {'error': 'Session expired or missing. Reload to start a new session.'})
                return
            if not manager.engine_ready and path in (
                '/api/start', '/api/ashrae-cal/run', '/api/monthly-cal/run',
                '/api/building/multizone-run', '/api/benchmark/run', '/api/building/run',
                '/api/chapter2/run', '/api/hvac/run', '/api/whatif/run',
            ):
                self.reply(503, {'error': 'EnergyPlus simulation engine is not configured on this server.'})
                return
            sess = info['session']
            try:
                if path == '/api/building/extract-pdf':
                    self.connection.settimeout(120)
                elif path in ('/api/weather/upload', '/api/interpret', '/api/building/import-gbxml',
                              '/api/building/multizone-run', '/api/ashrae-cal/preview', '/api/ashrae-cal/run'):
                    self.connection.settimeout(45)
                length = int(self.headers.get('Content-Length', '0'))
                if path == '/api/building/extract-pdf':
                    limit = PDF_REQUEST_LIMIT
                elif path == '/api/diagnose':
                    limit = DIAGNOSE_REQUEST_LIMIT
                elif path in ('/api/building/import-gbxml', '/api/building/multizone-run'):
                    limit = GBXML_REQUEST_LIMIT
                elif path == '/api/weather/upload':
                    limit = EPW_REQUEST_LIMIT
                elif path in ('/api/ashrae-cal/preview', '/api/ashrae-cal/run'):
                    limit = ASHRAE_REQUEST_LIMIT
                elif path in ('/api/start', '/api/preview'):
                    limit = REQUEST_LIMIT
                else:
                    limit = 4096
                require(0 <= length <= limit, 'Invalid request size.')
                raw = self.rfile.read(length) if length > 0 else b'{}'
                payload = json.loads(raw, object_pairs_hook=unique_json)

                if path == '/api/start':
                    sess.start(payload)
                elif path == '/api/preview':
                    self.reply(200, sess.preview(payload))
                    return
                elif path == '/api/ashrae-cal/preview':
                    self.reply(200, sess.preview_ashrae_cal(payload))
                    return
                elif path == '/api/ashrae-cal/run':
                    sess.start_ashrae_cal(payload)
                elif path == '/api/monthly-cal/run':
                    sess.start_monthly_cal(payload)
                elif path == '/api/building/extract-pdf':
                    self.reply(200, sess.extract_building_pdf(payload))
                    return
                elif path == '/api/gemini/test-key':
                    key = payload.get('api_key') if isinstance(payload, dict) else None
                    self.reply(200, test_gemini_api_key(key))
                    return
                elif path == '/api/diagnose':
                    self.reply(200, diagnose_submission(payload))
                    return
                elif path == '/api/building/import-gbxml':
                    self.reply(200, sess.import_gbxml(payload))
                    return
                elif path == '/api/building/multizone-run':
                    sess.start_multizone(payload)
                elif path == '/api/benchmark/run':
                    sess.start_benchmark()
                elif path == '/api/weather/upload':
                    sess.upload_weather(payload)
                elif path == '/api/weather/select':
                    sess.select_weather(payload)
                elif path == '/api/building/draft':
                    self.reply(200, sess.building_draft(payload))
                    return
                elif path == '/api/building/run':
                    sess.start_building(payload)
                elif path == '/api/chapter2/run':
                    sess.start_chapter2(payload)
                elif path == '/api/hvac/run':
                    sess.start_hvac(payload)
                elif path == '/api/whatif/run':
                    sess.start_whatif(payload)
                elif path == '/api/interpret':
                    self.reply(200, sess.interpret_job(payload))
                    return
                elif path == '/api/project-report':
                    self.reply(200, sess.build_project_report())
                    return
                elif path == '/api/finish':
                    # In public web mode, generate the unified report cleanly without killing the server.
                    try:
                        sess.build_project_report()
                    except Exception:
                        pass
                else:
                    self.reply(404, {'error': 'Unknown route.'})
                    return
                snap = sess.snapshot()
                snap['public_web'] = True
                snap['engine_version'] = manager.engine_version
                self.reply(200, snap)
            except (ValueError, UnicodeError, TimeoutError, json.JSONDecodeError) as exc:
                self.reply(400, {'error': str(exc)})
            except RuntimeError as exc:
                self.reply(409, {'error': str(exc)})

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def build_web_config(package_dir, energyplus_dir=None):
    base = read(Path(package_dir) / 'data/settings.json')
    cfg = dict(base)
    if energyplus_dir:
        cfg['energyplus_dir'] = str(energyplus_dir)
    elif os.environ.get('ENERGYPLUS_DIR'):
        cfg['energyplus_dir'] = os.environ['ENERGYPLUS_DIR']
    cfg['strict_engine_identity'] = False
    cfg['minimum_start_available_fraction'] = float(os.environ.get('CEC_MIN_START_RAM_FRAC', '0.05'))
    cfg['minimum_runtime_available_fraction'] = float(os.environ.get('CEC_MIN_RUN_RAM_FRAC', '0.03'))
    return cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('HOST', '0.0.0.0'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', '7860')))
    parser.add_argument('--work-dir', default=os.environ.get('CEC_WORK_DIR', str(Path(tempfile.gettempdir()) / 'cec_web_sessions')))
    parser.add_argument('--energyplus-dir', default=os.environ.get('ENERGYPLUS_DIR'))
    parser.add_argument('--max-concurrent', type=int, default=int(os.environ.get('CEC_MAX_CONCURRENT', '2')))
    args = parser.parse_args()

    cfg = build_web_config(PACKAGE_ROOT, args.energyplus_dir)
    manager = SessionManager(PACKAGE_ROOT, args.work_dir, cfg, max_concurrent=args.max_concurrent)
    server = make_web_server(args.host, args.port, manager)
    print(f'Campus Energy Copilot Web Server listening on http://{args.host}:{args.port} '
          f'(EnergyPlus {manager.engine_version} at {manager.engine_executable})', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()

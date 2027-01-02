"""Run the validated calibration workflow from a local browser session."""

import argparse
import base64
import binascii
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import secrets
import struct
import sys
from threading import Event, Lock, Thread
import traceback
import webbrowser

from ai_interpreter import interpret_job_summary
from align_hourly import MAX_BYTES
from ashrae140_benchmark import run_ashrae140_benchmark
from ashrae_calibration import (
    ASHRAE_REQUEST_LIMIT,
    decode_ashrae_csv_base64,
    preview_ashrae_csv,
    run_ashrae_calibration,
    sanitize_csv_filename,
    validate_ashrae_request,
)
from building_workflow import run_building
from chapter2_lab import run_chapter2_lab, validate_lab_spec
from err_explainer import (
    DIAGNOSE_REQUEST_LIMIT,
    MAX_DIAGNOSE_BYTES,
    explain_err_bytes,
    explain_err_file,
    sanitize_diag_filename,
)
from gbxml_importer import (
    GBXML_REQUEST_LIMIT,
    decode_gbxml_base64,
    parse_gbxml_bytes,
    sanitize_gbxml_filename,
)
from hvac_lab import run_hvac_comparison, validate_hvac_spec
from intake import write_draft
from calibrate_csv import preview_targets, workflow
from local_auth import authorized, unique_json
from monthly_calibration import run_monthly_calibration, validate_monthly_request
from multizone_gbxml import (
    build_parametric_multizone_gbxml,
    extract_viewer_zones,
    parse_multizone_gbxml,
    run_multizone_gbxml,
    validate_multizone_options,
)
from pdf_extractor import PDF_REQUEST_LIMIT, extract_building_pdf, sanitize_filename, test_gemini_api_key, validate_pdf_bytes
from project_report import generate_project_report
from reference_inputs import require
from repro_bundle import build_repro_bundle_bytes
from resource_guard import dump, project_lock, sha
from run_native_csv import read, run_case
from run_spatial import ALGORITHM, DAYS, STEPS_PER_HOUR
from silent_checks import run_silent_checks_for_job
from weather_epw import EPW_REQUEST_LIMIT, bundled_weather_catalog, parse_epw_bytes, sanitize_epw_filename
from whatif_lab import run_whatif_sweep, validate_whatif_request

REQUEST_LIMIT = 2 * (4 * ((MAX_BYTES + 2) // 3)) + 1024
DOWNLOADS = {
    'report': ('calibration_report.html', 'calibration_report.html'),
    'training-idf': ('training_model.idf', 'training_model.idf'),
    'holdout-idf': ('cases/holdout_frozen_density/model.idf', 'holdout_model.idf'),
    'training-csv': ('training_comparison.csv', 'training_comparison.csv'),
    'holdout-csv': ('holdout_comparison.csv', 'holdout_comparison.csv'),
    'validation': ('input_validation.json', 'input_validation.json'),
    'building-report': ('building_report.html', 'building_report.html'),
    'building-idf': ('cases/building/model.idf', 'building_model.idf'),
    'building-csv': ('cases/building/hourly_results.csv', 'building_hourly.csv'),
    'building-checks': ('cases/building/analytical_comparison.json', 'analytical_comparison.json'),
    'ch2-report': ('chapter2_report.html', 'chapter2_report.html'),
    'ch2-idf': ('cases/chapter2/model.idf', 'chapter2_model.idf'),
    'ch2-csv': ('focus_day_hourly.csv', 'march6_hourly.csv'),
    'ch2-summary': ('annual_summary.json', 'annual_summary.json'),
    'hvac-report': ('hvac_report.html', 'hvac_report.html'),
    'hvac-end-uses': ('hvac_end_uses.csv', 'hvac_end_uses.csv'),
    'hvac-june': ('hvac_nodes_june21.csv', 'hvac_nodes_june21.csv'),
    'hvac-dec': ('hvac_nodes_dec21.csv', 'hvac_nodes_dec21.csv'),
    'hvac-tbl-vav': ('cases/packaged_vav/eplustbl.htm', 'packaged_vav_Table.html'),
    'hvac-tbl-ideal': ('cases/ideal/eplustbl.htm', 'ideal_Table.html'),
    'hvac-tbl-dx1': ('cases/single_speed_dx/eplustbl.htm', 'single_speed_dx_Table.html'),
    'hvac-summary': ('hvac_summary.json', 'hvac_summary.json'),
    'whatif-report': ('whatif_report.html', 'whatif_report.html'),
    'whatif-csv': ('whatif_results.csv', 'whatif_results.csv'),
    'whatif-summary': ('whatif_summary.json', 'whatif_summary.json'),
    'ashrae-report': ('ashrae_calibration_report.html', 'ashrae_calibration_report.html'),
    'ashrae-csv': ('ashrae_calibration_comparison.csv', 'ashrae_calibration_comparison.csv'),
    'ashrae-summary': ('ashrae_calibration_summary.json', 'ashrae_calibration_summary.json'),
    'monthly-report': ('monthly_calibration_report.html', 'monthly_calibration_report.html'),
    'monthly-csv': ('monthly_calibration_comparison.csv', 'monthly_calibration_comparison.csv'),
    'monthly-summary': ('monthly_calibration_summary.json', 'monthly_calibration_summary.json'),
    'multizone-report': ('multizone_report.html', 'multizone_report.html'),
    'multizone-idf': ('multizone_model.idf', 'multizone_model.idf'),
    'multizone-csv': ('multizone_zones.csv', 'multizone_zones.csv'),
    'multizone-summary': ('multizone_summary.json', 'multizone_summary.json'),
    'benchmark-report': ('benchmark_report.html', 'ashrae140_benchmark_report.html'),
    'benchmark-summary': ('benchmark_summary.json', 'ashrae140_benchmark_summary.json'),
}


def submission(payload):
    if payload == {'mode': 'demo'}:
        return {}
    require(isinstance(payload, dict) and set(payload) == {'mode', 'training', 'holdout'}
            and payload['mode'] == 'upload', 'Choose the demo or supply both CSV files.')
    inputs = {}
    for name in ('training', 'holdout'):
        encoded = payload[name]
        require(isinstance(encoded, str), 'Invalid CSV payload.')
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError('Invalid CSV payload.') from exc
        require(0 < len(data) <= MAX_BYTES, 'Each CSV must contain 1 to 2000000 bytes.')
        inputs[name] = data
    return inputs


def pdf_submission(payload):
    allowed = {'pdf_base64', 'filename', 'api_key'}
    require(isinstance(payload, dict) and 'pdf_base64' in payload and set(payload) <= allowed,
            'Provide a PDF file for extraction.')
    encoded = payload['pdf_base64']
    require(isinstance(encoded, str) and bool(encoded), 'Invalid PDF payload.')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('Invalid PDF payload.') from exc
    validate_pdf_bytes(data)
    filename = sanitize_filename(payload.get('filename'))
    api_key = payload.get('api_key')
    if api_key is not None:
        require(isinstance(api_key, str) and len(api_key) <= 512, 'Invalid API key format.')
    return data, filename, api_key


def epw_submission(payload):
    allowed = {'epw_base64', 'filename'}
    require(isinstance(payload, dict) and 'epw_base64' in payload and set(payload) <= allowed,
            'Provide an EnergyPlus .epw weather file.')
    encoded = payload['epw_base64']
    require(isinstance(encoded, str) and bool(encoded), 'Invalid EPW payload.')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('Invalid EPW payload.') from exc
    filename = sanitize_epw_filename(payload.get('filename'))
    meta = parse_epw_bytes(data, filename=filename)
    return data, filename, meta


def diagnose_submission(payload):
    allowed = {'err_base64', 'err_filename', 'idf_base64', 'idf_filename'}
    require(isinstance(payload, dict) and 'err_base64' in payload and set(payload) <= allowed,
            'Provide an EnergyPlus eplusout.err file for diagnosis.')
    err_enc = payload['err_base64']
    require(isinstance(err_enc, str), 'Invalid eplusout.err payload.')
    try:
        err_bytes = base64.b64decode(err_enc, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('Invalid eplusout.err base64 payload.') from exc
    require(len(err_bytes) <= MAX_DIAGNOSE_BYTES,
            f'eplusout.err exceeds maximum size ({MAX_DIAGNOSE_BYTES // (1024 * 1024)} MB).')
    err_name = sanitize_diag_filename(payload.get('err_filename'), 'eplusout.err')
    idf_bytes = None
    idf_name = None
    if payload.get('idf_base64') is not None:
        idf_enc = payload['idf_base64']
        require(isinstance(idf_enc, str), 'Invalid IDF payload.')
        try:
            idf_bytes = base64.b64decode(idf_enc, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError('Invalid IDF base64 payload.') from exc
        require(len(idf_bytes) <= MAX_DIAGNOSE_BYTES,
                f'IDF file exceeds maximum size ({MAX_DIAGNOSE_BYTES // (1024 * 1024)} MB).')
        idf_name = sanitize_diag_filename(payload.get('idf_filename'), 'model.idf')
    return explain_err_bytes(err_bytes, idf_bytes, err_filename=err_name, idf_filename=idf_name)


def _diagnose_job_dirs(review_dir, run_dir):
    """Best-effort root-cause diagnosis from any eplusout.err produced by a failed job."""
    for base in (review_dir, run_dir):
        if base is None or not Path(base).is_dir():
            continue
        for err_path in sorted(Path(base).rglob('eplusout.err')):
            idf_candidate = err_path.parent / 'model.idf'
            if not idf_candidate.is_file():
                idfs = list(err_path.parent.glob('*.idf'))
                idf_candidate = idfs[0] if idfs else None
            diag = explain_err_file(err_path, idf_candidate)
            if diag and diag.get('root_causes'):
                return diag
    return None


class Session:
    def __init__(self, review, run, execute, preview_window=120, package=None, execute_building=None,
                 extract_pdf=None, execute_chapter2=None, execute_hvac=None, execute_whatif=None,
                 execute_ashrae_cal=None, execute_monthly_cal=None, execute_multizone=None,
                 execute_benchmark=None):
        self.review, self.run, self.execute = review, run, execute
        self.lock = Lock()
        self.done = Event()
        self.jobs = []
        self.worker = None
        self.preview_window = preview_window
        self.preview_count = 0
        self.ashrae_preview_count = 0
        self.pdf_extract_count = 0
        self.gbxml_import_count = 0
        self.gbxml_files = {}
        self.weather_upload_count = 0
        self.user_selected_weather = False
        self.package = package
        self.execute_building = execute_building
        self.extract_pdf = extract_pdf or extract_building_pdf
        self.execute_chapter2 = execute_chapter2
        self.execute_hvac = execute_hvac
        self.execute_whatif = execute_whatif
        self.execute_ashrae_cal = execute_ashrae_cal
        self.execute_monthly_cal = execute_monthly_cal
        self.execute_multizone = execute_multizone
        self.execute_benchmark = execute_benchmark
        self.drafts = {}
        if package is not None and (Path(package) / 'data/Ottawa_CWEC_2016.epw').is_file():
            self.weather_registry, self.active_weather_id = bundled_weather_catalog(package)
        else:
            fallback = {'id': 'default_ottawa', 'display_name': 'Ottawa CWEC 2016 (Reference)', 'is_default': True}
            self.weather_registry = {'default_ottawa': (None, fallback)}
            self.active_weather_id = 'default_ottawa'

    def active_weather(self):
        with self.lock:
            return self.weather_registry[self.active_weather_id]

    def upload_weather(self, payload):
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
        data, filename, meta = epw_submission(payload)
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            idx = self.weather_upload_count + 1
            wid = f'epw_{idx:03}'
            raw_dir = self.run / 'weather_uploads'
            raw_dir.mkdir(exist_ok=True, parents=True)
            epw_path = raw_dir / f'{wid}_{filename}'
            epw_path.write_bytes(data)
            record = {'id': wid, **meta}
            audit_dir = self.review / 'weather_uploads'
            audit_dir.mkdir(exist_ok=True, parents=True)
            (audit_dir / f'{wid}_{filename}').write_bytes(data)
            dump(audit_dir / f'{wid}.json', record)
            self.weather_registry[wid] = (epw_path, record)
            self.active_weather_id = wid
            self.user_selected_weather = True
            self.weather_upload_count = idx
            return record

    def select_weather(self, payload):
        require(isinstance(payload, dict) and set(payload) == {'weather_id'}
                and isinstance(payload['weather_id'], str), 'Provide weather_id.')
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            require(payload['weather_id'] in self.weather_registry, 'Weather profile not found.')
            self.active_weather_id = payload['weather_id']
            self.user_selected_weather = True

    def interpret_job(self, payload):
        allowed = {'job_id', 'lang', 'api_key'}
        require(isinstance(payload, dict) and 'job_id' in payload and set(payload) <= allowed,
                'Provide job_id to interpret.')
        job_id = payload['job_id']
        lang = payload.get('lang', 'ar')
        api_key = payload.get('api_key')
        require(isinstance(job_id, str) and bool(job_id), 'Invalid job_id.')
        require(lang in ('ar', 'en'), 'lang must be ar or en.')
        if api_key is not None:
            require(isinstance(api_key, str) and len(api_key) <= 512, 'Invalid API key format.')
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            match = next((j for j in self.jobs if j['id'] == job_id), None)
        require(match is not None and match.get('status') == 'workflow_completed',
                'Completed job not found.')
        summary_path = self.review / 'jobs' / job_id / 'summary.json'
        require(summary_path.is_file(), 'Job summary file missing.')
        report = read(summary_path)
        result = interpret_job_summary(match['kind'], report, lang=lang, session_api_key=api_key)
        record = {'job_id': job_id, 'kind': match['kind'], **result}
        with self.lock:
            if not self.done.is_set():
                out_dir = self.review / 'ai_interpretations'
                out_dir.mkdir(exist_ok=True, parents=True)
                dump(out_dir / f'{job_id}_{lang}.json', record)
        return record

    def snapshot(self):
        with self.lock:
            return {
                'finished': self.done.is_set(),
                'jobs': list(self.jobs),
                'gemini_key_env': bool(os.environ.get('GEMINI_API_KEY', '').strip()),
                'weather_active': self.weather_registry[self.active_weather_id][1],
                'weather_options': [entry[1] for entry in self.weather_registry.values()],
            }

    def start(self, payload):
        self.start_job(submission(payload))

    def extract_building_pdf(self, payload):
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
        pdf_bytes, filename, api_key = pdf_submission(payload)
        # Run the external API request outside self.lock so state polling stays responsive.
        result = self.extract_pdf(pdf_bytes, api_key, filename=filename)
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            index = self.pdf_extract_count + 1
            extract_id = f'extract_{index:03}'
            raw_dir = self.run / 'pdf_uploads'
            raw_dir.mkdir(exist_ok=True, parents=True)
            (raw_dir / f'{extract_id}_{filename}').write_bytes(pdf_bytes)
            audit_dir = self.review / 'pdf_extractions'
            audit_dir.mkdir(exist_ok=True, parents=True)
            record = {'id': extract_id, **result}
            dump(audit_dir / f'{extract_id}.json', record)
            self.pdf_extract_count = index
            return record

    def import_gbxml(self, payload):
        allowed = {'gbxml_base64', 'filename', 'sample', 'auto_select_weather'}
        require(isinstance(payload, dict) and set(payload) <= allowed, 'Invalid gbXML import request.')
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
        if payload.get('sample') in ('kfupm_revit', 'kfupm_multizone'):
            require(self.package is not None, 'Sample gbXML unavailable.')
            rel = 'data/example_kfupm_multizone.xml' if payload.get('sample') == 'kfupm_multizone' else 'data/example_kfupm_revit.xml'
            sample_path = Path(self.package) / rel
            require(sample_path.is_file(), f'Bundled Revit sample not found: {rel}.')
            raw_bytes = sample_path.read_bytes()
            filename = sample_path.name
        else:
            raw_bytes = decode_gbxml_base64(payload.get('gbxml_base64'))
            filename = sanitize_gbxml_filename(payload.get('filename'))
        result = parse_gbxml_bytes(raw_bytes, filename=filename)
        mz_preview = None
        try:
            mz_model = parse_multizone_gbxml(raw_bytes, filename=filename)
            mz_preview = {
                'ready': True,
                'spaces_count': len(mz_model['spaces']),
                'translation_mode': mz_model['translation_mode'],
                'coupled_interior_pairs': mz_model['diagnostics']['coupled_interior_pairs'],
                'exterior_surfaces': mz_model['diagnostics']['exterior_surfaces'],
                'windows_translated': mz_model['diagnostics']['windows_translated'],
                'viewer_zones': extract_viewer_zones(mz_model),
                'geometry_validation': mz_model.get('geometry_validation'),
            }
        except ValueError:
            mz_preview = {'ready': False}
        auto_weather = bool(payload.get('auto_select_weather', True))
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            idx = self.gbxml_import_count + 1
            gid = f'gbxml_{idx:03}'
            raw_dir = self.run / 'gbxml_uploads'
            raw_dir.mkdir(exist_ok=True, parents=True)
            (raw_dir / f'{gid}_{filename}').write_bytes(raw_bytes)
            self.gbxml_files[gid] = (raw_bytes, filename)
            suggested = (result.get('raw_bim') or {}).get('suggested_weather')
            activated_weather = None
            if auto_weather and not self.user_selected_weather and suggested and suggested['weather_id'] in self.weather_registry:
                self.active_weather_id = suggested['weather_id']
                activated_weather = self.weather_registry[self.active_weather_id][1]
            audit_dir = self.review / 'gbxml_imports'
            audit_dir.mkdir(exist_ok=True, parents=True)
            record = {'id': gid, 'activated_weather': activated_weather, 'multizone_preview': mz_preview, **result}
            dump(audit_dir / f'{gid}.json', record)
            self.gbxml_import_count = idx
            return record

    def building_draft(self, payload):
        require(self.package is not None, 'Building workflow unavailable.')
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            name = f'draft_{len(self.drafts) + 1:03}'
            directory = self.review / 'building_drafts' / name
            draft = {'id': name, **write_draft(self.package, directory, payload)}
            self.drafts[name] = (directory, draft)
            return draft

    def start_building(self, payload):
        require(isinstance(payload, dict) and set(payload) == {'draft_id'}
                and isinstance(payload['draft_id'], str), 'Select a reviewed draft.')
        with self.lock:
            draft = self.drafts.get(payload['draft_id'])
        require(draft is not None, 'Draft not found. Review the inputs again.')
        self.start_job({}, draft)

    def start_chapter2(self, payload):
        require(self.execute_chapter2 is not None, 'Chapter 2 lab workflow unavailable.')
        spec = validate_lab_spec(payload)
        self.start_job({}, None, chapter2_spec=spec, submitted_inputs=dict(payload) if isinstance(payload, dict) else {})

    def start_hvac(self, payload):
        require(self.execute_hvac is not None, 'HVAC comparison workflow unavailable.')
        spec = validate_hvac_spec(payload)
        self.start_job({}, None, hvac_spec=spec, submitted_inputs=dict(payload) if isinstance(payload, dict) else {})

    def start_whatif(self, payload):
        require(self.execute_whatif is not None, 'What-If parametric workflow unavailable.')
        validate_whatif_request(payload)
        sub = dict(payload.get('base_spec') or {}) if isinstance(payload, dict) else {}
        self.start_job({}, None, whatif_payload=payload, submitted_inputs=sub)

    def preview_ashrae_cal(self, payload):
        allowed = {'csv_base64', 'filename', 'target_column'}
        require(isinstance(payload, dict) and 'csv_base64' in payload and set(payload) <= allowed,
                'Provide a CSV file to preview.')
        raw_bytes = decode_ashrae_csv_base64(payload.get('csv_base64'))
        filename = sanitize_csv_filename(payload.get('filename'))
        target_col = payload.get('target_column')
        if target_col is not None:
            require(isinstance(target_col, str) and len(target_col) <= 128, 'Invalid target_column.')
            target_col = target_col.strip() or None
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            report = preview_ashrae_csv(raw_bytes, filename=filename, target_column=target_col)
            folder = self.review / 'ashrae_previews'
            folder.mkdir(exist_ok=True, parents=True)
            dump(folder / f'preview_{self.ashrae_preview_count + 1:03}.json', report)
            self.ashrae_preview_count += 1
            return report

    def start_ashrae_cal(self, payload):
        require(self.execute_ashrae_cal is not None, 'ASHRAE 14 calibration workflow unavailable.')
        validate_ashrae_request(payload)
        self.start_job({}, None, ashrae_payload=payload)

    def start_monthly_cal(self, payload):
        require(self.execute_monthly_cal is not None, 'Monthly utility bill calibration workflow unavailable.')
        validate_monthly_request(payload)
        self.start_job({}, None, monthly_payload=payload)

    def start_multizone(self, payload):
        require(self.execute_multizone is not None, 'Multi-zone gbXML workflow unavailable.')
        allowed = {'gbxml_id', 'sample', 'gbxml_base64', 'filename', 'parametric', 'options'}
        require(isinstance(payload, dict) and set(payload) <= allowed, 'Invalid multi-zone gbXML request.')
        if payload.get('parametric') is not None:
            raw_bytes, filename = build_parametric_multizone_gbxml(payload['parametric'])
        elif payload.get('sample') in ('kfupm_multizone', 'kfupm_revit'):
            require(self.package is not None, 'Sample gbXML unavailable.')
            rel = 'data/example_kfupm_multizone.xml' if payload.get('sample') == 'kfupm_multizone' else 'data/example_kfupm_revit.xml'
            sample_path = Path(self.package) / rel
            require(sample_path.is_file(), f'Sample gbXML not found: {rel}.')
            raw_bytes, filename = sample_path.read_bytes(), sample_path.name
        elif payload.get('gbxml_id'):
            with self.lock:
                entry = self.gbxml_files.get(payload['gbxml_id'])
            require(entry is not None, 'Imported gbXML model not found in this session; re-import it first.')
            raw_bytes, filename = entry
        else:
            raw_bytes = decode_gbxml_base64(payload.get('gbxml_base64'))
            filename = sanitize_gbxml_filename(payload.get('filename'))
        parsed = parse_multizone_gbxml(raw_bytes, filename=filename)
        opts = validate_multizone_options(payload.get('options') or {}, parsed)
        sub_opts = dict(payload.get('options') or {}) if isinstance(payload.get('options'), dict) else {}
        self.start_job({}, None, multizone_payload={'raw_bytes': raw_bytes, 'filename': filename, 'options': opts},
                       submitted_inputs=sub_opts)

    def start_benchmark(self):
        require(self.execute_benchmark is not None, 'ASHRAE 140 benchmark suite unavailable.')
        self.start_job({}, None, benchmark_run=True)

    def start_job(self, inputs, draft=None, chapter2_spec=None, hvac_spec=None,
                  whatif_payload=None, ashrae_payload=None, monthly_payload=None,
                  multizone_payload=None, benchmark_run=False, submitted_inputs=None):
        with self.lock:
            if self.done.is_set() or (self.jobs and self.jobs[-1]['status'] == 'running'):
                raise RuntimeError('The session is finished or another calibration is running.')
            name = f'job_{len(self.jobs) + 1:03}'
            review, run = self.review / 'jobs' / name, self.run / name
            review.mkdir(parents=True)
            run.mkdir(parents=True)
            if isinstance(submitted_inputs, dict):
                safe_sub = {k: v for k, v in submitted_inputs.items() if isinstance(v, (str, int, float, bool)) and len(str(v)) <= 256}
                dump(review / 'submitted_inputs.json', safe_sub)
            if benchmark_run:
                kind = 'ashrae140_benchmark'
            elif multizone_payload is not None:
                kind = 'multizone_gbxml'
            elif monthly_payload is not None:
                kind = 'monthly_cal'
            elif ashrae_payload is not None:
                kind = 'ashrae_cal'
            elif whatif_payload is not None:
                kind = 'whatif'
            elif hvac_spec is not None:
                kind = 'hvac'
            elif chapter2_spec is not None:
                kind = 'chapter2'
            elif draft is not None:
                kind = 'building'
            else:
                kind = 'calibration'
            self.jobs.append({'id': name, 'status': 'running', 'kind': kind})
            self.worker = Thread(
                target=self._execute,
                args=(name, review, run, inputs, draft, kind, chapter2_spec, hvac_spec,
                      whatif_payload, ashrae_payload, monthly_payload, multizone_payload, benchmark_run),
                name=name,
            )
            self.worker.start()

    def preview(self, payload):
        inputs = submission(payload)
        require(bool(inputs), 'Select two CSV files for preview.')
        with self.lock:
            if self.done.is_set():
                raise RuntimeError('The session is already finished.')
            report = preview_targets(inputs, self.preview_window)
            folder = self.review / 'csv_previews'
            folder.mkdir(exist_ok=True, parents=True)
            dump(folder / f'preview_{self.preview_count + 1:03}.json', report)
            self.preview_count += 1
            return report

    def _execute(self, name, review, run, inputs, draft, kind, chapter2_spec=None,
                 hvac_spec=None, whatif_payload=None, ashrae_payload=None, monthly_payload=None,
                 multizone_payload=None, benchmark_run=False):
        paths = {}
        try:
            for scenario, data in inputs.items():
                path = run / f'{scenario}_input.csv'
                path.write_bytes(data)
                paths[scenario] = path
            if benchmark_run:
                report = self.execute_benchmark(review, run)
            elif multizone_payload is not None:
                report = self.execute_multizone(review, run, multizone_payload)
            elif monthly_payload is not None:
                report = self.execute_monthly_cal(review, run, monthly_payload)
            elif ashrae_payload is not None:
                report = self.execute_ashrae_cal(review, run, ashrae_payload)
            elif whatif_payload is not None:
                report = self.execute_whatif(review, run, whatif_payload)
            elif hvac_spec is not None:
                report = self.execute_hvac(review, run, hvac_spec)
            elif chapter2_spec is not None:
                report = self.execute_chapter2(review, run, chapter2_spec)
            elif draft is None:
                report = self.execute(review, run, paths.get('training'), paths.get('holdout'))
            else:
                report = self.execute_building(review, run, *draft)
        except Exception as exc:
            report = {'status': 'blocked_or_failed', 'error': str(exc)}
            try:
                (review / 'error.log').write_text(traceback.format_exc(), encoding='utf-8')
            except OSError:
                pass
        report['engine_processes_started'] = len(list(review.glob('cases/*/engine_started.json')))
        item = {'id': name, 'kind': kind, 'status': report['status'], 'engine_processes_started': report['engine_processes_started']}
        try:
            dump(review / 'summary.json', report)
            if report['status'] == 'workflow_completed' and kind == 'building':
                result = report['building']
                item.update(analytical_W=result['expected']['heating_W'], simulated_W=result['mean_heating_W'],
                            verified=result['passed'], draft_id=report['draft_id'],
                            max_hourly_relative_error_percent=result['maximum_hourly_heating_relative_error_percent'])
            elif report['status'] == 'workflow_completed' and kind == 'chapter2':
                item.update(
                    zones=report['zones'],
                    preset=report['spec']['preset'],
                    focus_date=report['focus_date'],
                    annual=report['annual'],
                )
                if 'annual_breakdown' in report:
                    item['annual_breakdown'] = report['annual_breakdown']
                if 'sbc_compliance' in report:
                    item['sbc_compliance'] = report['sbc_compliance']
                if 'weather' in report:
                    item['weather_name'] = report['weather'].get('display_name')
                item['schedule_profile'] = report['spec'].get('schedule_profile', 'always_on')
                if report['zones'] == 1:
                    item.update(
                        focus_day_integrals_MJ=report['focus_day_integrals_MJ'],
                        max_north_surface_balance_residual_W=report['max_north_surface_balance_residual_W'],
                    )
                else:
                    item.update(max_zone_temp_diff_C=report['max_zone_temp_diff_C'])
            elif report['status'] == 'workflow_completed' and kind == 'hvac':
                item.update(
                    spec=report['spec'],
                    weather_name=report.get('weather', {}).get('display_name'),
                    sbc_compliance=report.get('sbc_compliance'),
                    systems_summary={
                        k: {
                            'totals': v['end_uses']['totals'],
                            'compliance': v['compliance'],
                        }
                        for k, v in report['systems'].items()
                    },
                )
            elif report['status'] == 'workflow_completed' and kind == 'whatif':
                item.update(
                    mode=report['mode'],
                    parameter=report.get('parameter'),
                    weather_name=report.get('weather', {}).get('display_name'),
                    best_label_ar=report['best_label_ar'],
                    best_label_en=report['best_label_en'],
                    best_delta_pct=report['best_delta_pct'],
                    best_savings_SAR=report['best_savings_SAR'],
                    rows=report['rows'],
                )
            elif report['status'] == 'workflow_completed' and kind == 'monthly_cal':
                item.update(
                    weather_name=report.get('weather', {}).get('display_name'),
                    floors=report['base_spec'].get('floors', 1),
                    tariff_sar_kwh=report['tariff_sar_kwh'],
                    selected_candidate=report['selected_candidate'],
                    metrics_12m=report['metrics_12m'],
                    monthly_rows=report['monthly_rows'],
                    top_candidates=report['top_candidates'],
                )
            elif report['status'] == 'workflow_completed' and kind == 'ashrae_cal':
                item.update(
                    filename=report['filename'],
                    weather_name=report.get('weather', {}).get('display_name'),
                    target_column=report['csv_meta']['target_column'],
                    target_unit=report['csv_meta']['target_unit'],
                    calibration_mode=report['calibration_mode'],
                    used_csv_setpoints=report['used_csv_setpoints'],
                    selected_candidate=report['selected_candidate'],
                    calibration_metrics=report['calibration_metrics'],
                    validation_metrics=report['validation_metrics'],
                    weather_alignment=report['weather_alignment'],
                    candidates=[
                        {
                            'id': c['id'],
                            'label_ar': c['label_ar'],
                            'label_en': c['label_en'],
                            'cal_rmse': c['calibration']['rmse'],
                            'cal_nmbe': c['calibration']['nmbe_pct'],
                            'cal_cv': c['calibration']['cv_rmse_pct'],
                            'val_rmse': c['validation']['rmse'],
                            'val_nmbe': c['validation']['nmbe_pct'],
                            'val_cv': c['validation']['cv_rmse_pct'],
                        }
                        for c in report['candidates']
                    ],
                )
            elif report['status'] == 'workflow_completed' and kind == 'multizone_gbxml':
                item.update(
                    building_name=report['model']['building_name'],
                    filename=report['model']['filename'],
                    translation_mode=report['model']['translation_mode'],
                    weather_name=report.get('weather', {}).get('display_name'),
                    diagnostics=report['model']['diagnostics'],
                    geometry_validation=report['model'].get('geometry_validation'),
                    viewer_zones=report['model'].get('viewer_zones', []),
                    options=report['options'],
                    results={
                        k: v for k, v in report['results'].items() if k != 'zones'
                    },
                    zones_top=report['results']['zones'][:12],
                    zones_all=report['results']['zones'][:60],
                    sbc_compliance=report.get('sbc_compliance'),
                    error_counts=report.get('error_counts', {}),
                )
            elif report['status'] == 'workflow_completed' and kind == 'ashrae140_benchmark':
                item.update(
                    overall_pass=report['overall_pass'],
                    passed_checks=report['passed_checks'],
                    total_checks=report['total_checks'],
                    weather_name=report.get('weather', {}).get('display_name'),
                    engine_version=report.get('engine_version'),
                    checks=report['checks'],
                )
            elif report['status'] == 'workflow_completed':
                fit, holdout = report['fit'], report['holdout']
                item.update(
                    input_mode=report['input_mode'],
                    density=fit['selected_density_kg_m3'],
                    capacity=fit['selected_areal_heat_capacity_kJ_m2K'],
                    holdout_rmse=holdout['rmse_W'],
                    holdout_bias=holdout['bias_W'],
                    ranking=[{'density': d, 'rmse': fit['candidate_metrics'][d]['rmse_W']}
                             for d in fit['training_ranked_densities_kg_m3']],
                )
            else:
                item['error'] = report['error']
            item['downloads'] = [key for key, (relative, _) in DOWNLOADS.items() if (review / relative).is_file()]
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            item = {'id': name, 'kind': kind, 'status': 'blocked_or_failed', 'error': str(exc),
                    'engine_processes_started': report['engine_processes_started']}
        finally:
            if item.get('status') == 'workflow_completed' and kind != 'ashrae140_benchmark':
                try:
                    _wpath, wmeta = self.active_weather()
                    sc = run_silent_checks_for_job(kind, review, run, report, weather_meta=wmeta)
                    if sc:
                        item['silent_checks'] = sc
                except Exception:
                    pass
            elif item.get('status') != 'workflow_completed':
                try:
                    diag = _diagnose_job_dirs(review, run)
                    if diag and diag.get('root_causes'):
                        item['diagnosis'] = diag
                        top = diag['root_causes'][0]
                        if top['rule_id'] not in str(item.get('error', '')):
                            item['error'] = f"{item.get('error', 'Simulation failed')} — [{top['rule_id']}] {top['title_en']}"
                except Exception:
                    pass
            with self.lock:
                self.jobs[-1] = item

    def artifact(self, job, key):
        with self.lock:
            match = next((item for item in self.jobs if item['id'] == job), {})
            if key not in match.get('downloads', ()):
                return None
        relative, name = DOWNLOADS[key]
        return (self.review / 'jobs' / job / relative).read_bytes(), name

    def build_project_report(self):
        snap = self.snapshot()
        return generate_project_report(self.review, self.package, snap)

    def project_report_bytes(self):
        self.build_project_report()
        path = self.review / 'project_report.html'
        return path.read_bytes(), 'Campus_Energy_Project_Report.html'

    def repro_bundle_bytes(self, job_id, engine_version='24.1.0'):
        with self.lock:
            match = next((item for item in self.jobs if item['id'] == job_id and item.get('status') == 'workflow_completed'), None)
            w_path, w_meta = self.weather_registry[self.active_weather_id]
        require(match is not None, 'Completed job not found for reproducibility bundle.')
        job_rev = self.review / 'jobs' / job_id
        job_run = self.run / 'jobs' / job_id
        summary_path = job_rev / 'summary.json'
        summary = read(summary_path) if summary_path.is_file() else {}
        # Prefer the job's own recorded weather; ASHRAE 140 bundles must attach official 725650TYCST.epw (L-04).
        rec_w = (summary.get('weather') or {}).get('id') if isinstance(summary, dict) else None
        if match['kind'] == 'ashrae140' or rec_w == 'ashrae140_denver_725650':
            from ashrae140_benchmark import find_bestest_weather
            w_path, w_meta = find_bestest_weather(self.package, getattr(self, 'config', {}))
        elif rec_w and rec_w in self.weather_registry:
            w_path, w_meta = self.weather_registry[rec_w]
        data = build_repro_bundle_bytes(
            job_id,
            match['kind'],
            job_rev,
            job_run,
            weather_path=w_path,
            weather_meta=w_meta,
            job_summary=summary,
            engine_version=engine_version,
        )
        return data, f'repro_{job_id}.zip'

    def finish(self):
        with self.lock:
            if self.jobs and self.jobs[-1]['status'] == 'running':
                raise RuntimeError('Wait for the running calibration to finish.')
            has_done = any(j.get('status') == 'workflow_completed' for j in self.jobs)
        if has_done:
            try:
                self.build_project_report()
            except Exception:
                pass
        with self.lock:
            self.done.set()


def handler_type(session, host, token, markup):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(8)

        def log_message(self, *_args):
            pass

        def send_bytes(self, status, body, mime, filename=None):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'SAMEORIGIN')
            self.send_header('Content-Security-Policy',
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "img-src 'self' data:; frame-src blob: 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            if filename:
                self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)

        def reply(self, status, value):
            self.send_bytes(status, json.dumps(value, ensure_ascii=True).encode(), 'application/json')

        def do_GET(self):
            if self.headers.get('Host') == host and self.path == '/':
                self.send_bytes(200, markup, 'text/html; charset=utf-8')
                return
            if self.headers.get('Host') == host and self.path == '/assets/author_tarek.jpg':
                photo = session.package / 'web/author_tarek.jpg'
                if photo.is_file():
                    self.send_bytes(200, photo.read_bytes(), 'image/jpeg')
                    return
            if not authorized(self.headers, host, token):
                self.reply(403, {'error': 'Invalid local session token.'})
                return
            if self.path == '/api/state':
                self.reply(200, session.snapshot())
                return
            if self.path == '/api/project-report':
                try:
                    data, fname = session.project_report_bytes()
                    self.send_bytes(200, data, 'application/octet-stream', fname)
                except ValueError as exc:
                    self.reply(400, {'error': str(exc)})
                return
            parts = self.path.split('/')
            if len(parts) == 4 and parts[1:3] == ['api', 'repro-bundle']:
                try:
                    data, fname = session.repro_bundle_bytes(parts[3])
                    self.send_bytes(200, data, 'application/zip', fname)
                except ValueError as exc:
                    self.reply(400, {'error': str(exc)})
                return
            if len(parts) == 5 and parts[1:3] == ['api', 'download']:
                try:
                    artifact = session.artifact(parts[3], parts[4])
                except OSError:
                    artifact = None
                if artifact:
                    self.send_bytes(200, artifact[0], 'application/octet-stream', artifact[1])
                    return
            self.reply(404, {'error': 'The requested file was not found.'})

        def do_POST(self):
            if not authorized(self.headers, host, token, mutation=True):
                self.reply(403, {'error': 'Invalid local session request.'})
                return
            if self.path not in ('/api/start', '/api/preview', '/api/building/extract-pdf', '/api/gemini/test-key',
                                 '/api/diagnose',
                                 '/api/building/import-gbxml', '/api/building/multizone-run', '/api/benchmark/run',
                                 '/api/building/draft', '/api/building/run', '/api/chapter2/run',
                                 '/api/hvac/run', '/api/whatif/run', '/api/ashrae-cal/preview',
                                 '/api/ashrae-cal/run', '/api/monthly-cal/run', '/api/interpret',
                                 '/api/project-report', '/api/weather/upload', '/api/weather/select', '/api/finish'):
                self.reply(404, {'error': 'Route not found.'})
                return
            if self.headers.get('Content-Type') != 'application/json':
                self.reply(415, {'error': 'Expected application/json.'})
                return
            try:
                if self.path == '/api/building/extract-pdf':
                    self.connection.settimeout(120)
                elif self.path in ('/api/gemini/test-key', '/api/weather/upload', '/api/interpret',
                                   '/api/building/import-gbxml', '/api/building/multizone-run',
                                   '/api/ashrae-cal/preview', '/api/ashrae-cal/run'):
                    self.connection.settimeout(45)
                length = int(self.headers.get('Content-Length', '-1'))
                if self.path == '/api/building/extract-pdf':
                    limit = PDF_REQUEST_LIMIT
                elif self.path == '/api/diagnose':
                    limit = DIAGNOSE_REQUEST_LIMIT
                elif self.path in ('/api/building/import-gbxml', '/api/building/multizone-run'):
                    limit = GBXML_REQUEST_LIMIT
                elif self.path == '/api/weather/upload':
                    limit = EPW_REQUEST_LIMIT
                elif self.path in ('/api/ashrae-cal/preview', '/api/ashrae-cal/run'):
                    limit = ASHRAE_REQUEST_LIMIT
                elif self.path in ('/api/start', '/api/preview'):
                    limit = REQUEST_LIMIT
                else:
                    limit = 4096
                require(0 < length <= limit, 'Invalid request size.')
                payload = json.loads(self.rfile.read(length), object_pairs_hook=unique_json)
                if self.path == '/api/start':
                    session.start(payload)
                elif self.path == '/api/preview':
                    self.reply(200, session.preview(payload))
                    return
                elif self.path == '/api/ashrae-cal/preview':
                    self.reply(200, session.preview_ashrae_cal(payload))
                    return
                elif self.path == '/api/ashrae-cal/run':
                    session.start_ashrae_cal(payload)
                elif self.path == '/api/monthly-cal/run':
                    session.start_monthly_cal(payload)
                elif self.path == '/api/building/extract-pdf':
                    self.reply(200, session.extract_building_pdf(payload))
                    return
                elif self.path == '/api/gemini/test-key':
                    key = payload.get('api_key') if isinstance(payload, dict) else None
                    self.reply(200, test_gemini_api_key(key))
                    return
                elif self.path == '/api/diagnose':
                    self.reply(200, diagnose_submission(payload))
                    return
                elif self.path == '/api/building/import-gbxml':
                    self.reply(200, session.import_gbxml(payload))
                    return
                elif self.path == '/api/building/multizone-run':
                    session.start_multizone(payload)
                elif self.path == '/api/benchmark/run':
                    session.start_benchmark()
                elif self.path == '/api/weather/upload':
                    session.upload_weather(payload)
                elif self.path == '/api/weather/select':
                    session.select_weather(payload)
                elif self.path == '/api/building/draft':
                    self.reply(200, session.building_draft(payload))
                    return
                elif self.path == '/api/building/run':
                    session.start_building(payload)
                elif self.path == '/api/chapter2/run':
                    session.start_chapter2(payload)
                elif self.path == '/api/hvac/run':
                    session.start_hvac(payload)
                elif self.path == '/api/whatif/run':
                    session.start_whatif(payload)
                elif self.path == '/api/interpret':
                    self.reply(200, session.interpret_job(payload))
                    return
                elif self.path == '/api/project-report':
                    self.reply(200, session.build_project_report())
                    return
                else:
                    require(payload == {}, 'Expected an empty finish request.')
                    session.finish()
                self.reply(200, session.snapshot())
            except (ValueError, UnicodeError, TimeoutError) as exc:
                self.reply(400, {'error': str(exc)})
            except RuntimeError as exc:
                self.reply(409, {'error': str(exc)})

    return Handler


def serve(session, markup, ready):
    with ThreadingHTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler) as server:
        server.daemon_threads = False
        host = f'127.0.0.1:{server.server_port}'
        token = secrets.token_urlsafe(32)
        server.RequestHandlerClass = handler_type(session, host, token, markup)
        server.timeout = 0.25
        ready(f'http://{host}/#{token}')
        try:
            while not session.done.is_set():
                server.handle_request()
        finally:
            if session.worker is not None:
                session.worker.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('package', 'run', 'review'):
        parser.add_argument('--' + flag, type=Path, required=True)
    parser.add_argument('--no-open', action='store_true')
    args = parser.parse_args()
    package, run, review = (path.resolve() for path in (args.package, args.run, args.review))
    session_link = review / 'session_link.txt'
    try:
        for name, digest in read(package / 'package_manifest.json')['files'].items():
            require(sha(package / name) == digest, f'Package file changed: {name}')
        config = read(package / 'data/settings.json')
        root = Path(config['project_root']).resolve()
        require(platform.system() == 'Windows' and platform.python_version() == config['expected_python']
                and struct.calcsize('P') == 8 and Path(sys.executable).resolve()
                == Path(config['python_executable']).resolve(), 'Use the project Windows Python 3.12.3 x64.')
        require(run.parent == root / 'runs' and review.parent == root / 'workspaces'
                and run.name == review.name and run.name.startswith('P10A_'), 'Unexpected output paths.')
        run.mkdir(parents=True, exist_ok=False)

        def execute(job_review, job_run, training, holdout):
            def simulate(name, resistance, density, profile, constant, tolerance):
                case = job_review / 'cases' / name
                case.mkdir(parents=True)
                result = run_case(package, job_run / name, case, config, resistance, density, DAYS, STEPS_PER_HOUR,
                                  ALGORITHM, space_constant=constant, inside_face_tolerance=tolerance, profile=profile)
                dump(case / 'native_csv_checks.json', result)
                require(result['csv_sql_passed'] and result['transient_run_checks']['passed'],
                        f'Native CSV or transient verification failed for {name}.')
                return case / 'energyplus_utc.csv', case / 'eplusout.eio'

            with project_lock(root, job_run):
                return workflow(package, job_review, simulate, training, holdout)

        def execute_building(job_review, job_run, draft_dir, draft):
            with project_lock(root, job_run):
                return run_building(package, job_review, job_run, draft_dir, draft, config)

        session = None

        def execute_chapter2(job_review, job_run, spec):
            w_path, w_meta = session.active_weather()
            with project_lock(root, job_run):
                return run_chapter2_lab(package, job_review, job_run, spec, config,
                                        weather_path=w_path, weather_meta=w_meta)

        def execute_hvac(job_review, job_run, spec):
            w_path, w_meta = session.active_weather()
            with project_lock(root, job_run):
                return run_hvac_comparison(package, job_review, job_run, spec, config,
                                           weather_path=w_path, weather_meta=w_meta)

        def execute_whatif(job_review, job_run, payload):
            w_path, w_meta = session.active_weather()
            with project_lock(root, job_run):
                return run_whatif_sweep(package, job_review, job_run, payload, config,
                                        weather_path=w_path, weather_meta=w_meta)

        def execute_ashrae_cal(job_review, job_run, payload):
            w_path, w_meta = session.active_weather()
            with project_lock(root, job_run):
                return run_ashrae_calibration(package, job_review, job_run, payload, config,
                                              weather_path=w_path, weather_meta=w_meta)

        def execute_monthly_cal(job_review, job_run, payload):
            w_path, w_meta = session.active_weather()
            with project_lock(root, job_run):
                return run_monthly_calibration(package, job_review, job_run, payload, config,
                                               weather_path=w_path, weather_meta=w_meta)

        def execute_multizone(job_review, job_run, payload):
            w_path, w_meta = session.active_weather()
            with project_lock(root, job_run):
                return run_multizone_gbxml(package, job_review, job_run, payload, config,
                                           weather_path=w_path, weather_meta=w_meta)

        def execute_benchmark(job_review, job_run):
            with project_lock(root, job_run):
                return run_ashrae140_benchmark(package, job_review, job_run, config)

        def ready(url):
            session_link.write_text(url + '\n', encoding='ascii')
            print(f'SESSION LINK FILE: {session_link}', flush=True)
            if not args.no_open:
                try:
                    webbrowser.open(url)
                except (OSError, webbrowser.Error):
                    pass

        window = read(package / 'data/dynamic_calibration.json')['comparison_window_hours']
        session = Session(review, run, execute, window, package, execute_building,
                          execute_chapter2=execute_chapter2, execute_hvac=execute_hvac,
                          execute_whatif=execute_whatif, execute_ashrae_cal=execute_ashrae_cal,
                          execute_monthly_cal=execute_monthly_cal, execute_multizone=execute_multizone,
                          execute_benchmark=execute_benchmark)
        serve(session, (package / 'web/index.html').read_bytes(), ready)
        state = session.snapshot()
        dump(review / 'session_summary.json', state)
        print('session_finished', flush=True)
        return 0 if any(job['status'] == 'workflow_completed' for job in state['jobs']) else 2
    except (Exception, KeyboardInterrupt):
        (review / 'session_error.log').write_text(traceback.format_exc(), encoding='utf-8')
        return 2
    finally:
        session_link.unlink(missing_ok=True)


if __name__ == '__main__':
    sys.exit(main())

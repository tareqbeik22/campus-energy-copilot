"""Extract parametric classroom building fields from a PDF using Gemini REST API.

Uses only the Python standard library. Missing or ambiguous values are returned
as null so the student can enter them manually before running EnergyPlus.
"""

import base64
import hashlib
import json
import math
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from intake import LIMITS, WINDOW_LIMITS
from reference_inputs import require

MAX_PDF_BYTES = 10 * 1024 * 1024
PDF_REQUEST_LIMIT = 4 * ((MAX_PDF_BYTES + 2) // 3) + 16384
DEFAULT_GEMINI_MODEL = 'gemini-2.5-flash'
FALLBACK_GEMINI_MODELS = ('gemini-2.5-flash-lite', 'gemini-2.0-flash', 'gemini-2.0-flash-lite')
RETRYABLE_HTTP_STATUSES = (429, 500, 503)
GEMINI_API_BASE = 'https://generativelanguage.googleapis.com/v1beta/models'
VERTEX_EXPRESS_API_BASE = 'https://aiplatform.googleapis.com/v1/publishers/google/models'
REQUEST_TIMEOUT_SECONDS = 30

FIELD_ORDER = tuple(LIMITS.keys())
FILM_RESISTANCE_M2K_W = 1.0 / 3.0 + 1.0 / 10.0

EXTRACTION_PROMPT = """You are an engineering data extractor for a single-zone rectangular classroom building thermal model.
Inspect the attached PDF carefully (including tables, diagrams, Arabic or English text, and scanned pages).
Extract ONLY values that are explicitly stated in the PDF for these six numeric fields:
1. length_m: interior/room length in meters (m). Valid model range: [2, 100].
2. width_m: interior/room width in meters (m). Valid model range: [2, 100].
3. height_m: ceiling/room height in meters (m). Valid model range: [2, 6].
4. layer_R_m2K_W: uniform opaque envelope layer thermal resistance R in m^2*K/W ONLY if the document specifies a single uniform envelope layer R-value. Valid model range: [0.2, 10].
5. internal_gain_W: total constant internal convective heat gain in watts (W). Valid model range: [0, 50000].
6. heating_setpoint_C: constant heating thermostat setpoint in degrees Celsius (C). Valid model range: [15, 24].

Strict rules:
- NEVER guess, invent, assume, or apply default values for missing fields.
- If a field is NOT explicitly stated in the PDF (or is ambiguous), set its "value" to null and "source_quote" to "".
- CRITICAL for layer_R_m2K_W: NEVER pick a single sub-layer (such as an air gap, gypsum board, concrete, brick, or insulation alone) from a multi-layer wall/roof/floor construction table as layer_R_m2K_W. If the document defines multi-layer wall, roof, or floor assemblies instead of one uniform R-value, set layer_R_m2K_W.value to null and list every construction assembly and its layers inside "detected_assemblies".
- For each layer in "detected_assemblies", extract its material name, thickness in millimeters (thickness_mm, convert if given in m/cm), thermal conductivity k in W/(m*K) (conductivity_W_mK), or nominal thermal resistance R in m^2*K/W (r_value_m2K_W, e.g., for air gaps or massless layers), and the 1-based page number. Leave unknown layer properties as null; do NOT calculate sums yourself.
- Also check if the PDF specifies windows / glazing! Populate "detected_windows" with:
  - has_windows: true if the document mentions windows/glazing, else false.
  - window_wwr: overall window-to-wall ratio as a fraction in (0, 1) (e.g., 20% -> 0.20), or null if not stated directly.
  - total_window_area_m2: total window glazing area across all walls in m^2 (sum explicitly stated window areas if given as dimensions/counts, e.g. two 1.5 m x 2 m windows -> 6.0), or null if not stated.
  - window_U_W_m2K: glazing U-factor in W/(m^2*K), or null if not stated.
  - window_SHGC: Solar Heat Gain Coefficient (SHGC / g-value) in (0, 1), or null if not stated.
  - source_quote: short verbatim quote supporting the window specs (or "").
  - page: 1-based page number (or null).
- You may convert units to SI (e.g., cm or mm to m, kW to W, Fahrenheit to C) ONLY when the original unit is explicitly written, and explain the conversion in "unit_note".
- For every extracted field, include a short verbatim "source_quote" from the PDF and the 1-based "page" number if clear.
- Put any important ambiguities, missing-data observations, or construction notes in "document_notes".
"""


def _field_schema():
    return {
        'type': 'OBJECT',
        'properties': {
            'value': {'type': 'NUMBER', 'nullable': True},
            'source_quote': {'type': 'STRING'},
            'page': {'type': 'INTEGER', 'nullable': True},
            'unit_note': {'type': 'STRING'},
        },
        'required': ['value', 'source_quote', 'page', 'unit_note'],
    }


def _layer_schema():
    return {
        'type': 'OBJECT',
        'properties': {
            'name': {'type': 'STRING'},
            'thickness_mm': {'type': 'NUMBER', 'nullable': True},
            'conductivity_W_mK': {'type': 'NUMBER', 'nullable': True},
            'r_value_m2K_W': {'type': 'NUMBER', 'nullable': True},
            'page': {'type': 'INTEGER', 'nullable': True},
        },
        'required': ['name', 'thickness_mm', 'conductivity_W_mK', 'r_value_m2K_W', 'page'],
    }


def _assembly_schema():
    return {
        'type': 'OBJECT',
        'properties': {
            'surface': {'type': 'STRING', 'enum': ['wall', 'roof', 'floor', 'other']},
            'label': {'type': 'STRING'},
            'layers': {'type': 'ARRAY', 'items': _layer_schema()},
        },
        'required': ['surface', 'label', 'layers'],
    }


def _windows_schema():
    return {
        'type': 'OBJECT',
        'properties': {
            'has_windows': {'type': 'BOOLEAN'},
            'window_wwr': {'type': 'NUMBER', 'nullable': True},
            'total_window_area_m2': {'type': 'NUMBER', 'nullable': True},
            'window_U_W_m2K': {'type': 'NUMBER', 'nullable': True},
            'window_SHGC': {'type': 'NUMBER', 'nullable': True},
            'source_quote': {'type': 'STRING'},
            'page': {'type': 'INTEGER', 'nullable': True},
        },
        'required': ['has_windows', 'window_wwr', 'total_window_area_m2', 'window_U_W_m2K', 'window_SHGC', 'source_quote', 'page'],
    }


RESPONSE_SCHEMA = {
    'type': 'OBJECT',
    'properties': {
        'fields': {
            'type': 'OBJECT',
            'properties': {name: _field_schema() for name in FIELD_ORDER},
            'required': list(FIELD_ORDER),
        },
        'detected_assemblies': {
            'type': 'ARRAY',
            'items': _assembly_schema(),
        },
        'detected_windows': _windows_schema(),
        'document_notes': {'type': 'STRING'},
    },
    'required': ['fields', 'detected_assemblies', 'detected_windows', 'document_notes'],
}


def sanitize_filename(name):
    if not isinstance(name, str) or not name.strip():
        return 'uploaded.pdf'
    cleaned = Path(name.replace('\\', '/')).name.strip()
    cleaned = ''.join(ch if ch.isalnum() or ch in '._- ' else '_' for ch in cleaned)
    return cleaned[:120] or 'uploaded.pdf'


def redact_secret(text, secret):
    if not secret:
        return text
    return text.replace(secret, '[REDACTED]')


INVISIBLE_KEY_CHARS = '\u200b\u200c\u200d\u200e\u200f\ufeff\u00a0'
_KEY_TRANSLATE = str.maketrans('', '', INVISIBLE_KEY_CHARS)


def clean_api_key(raw):
    if not isinstance(raw, str):
        return ''
    cleaned = raw.translate(_KEY_TRANSLATE).strip()
    for prefix in ('GEMINI_API_KEY=', 'GOOGLE_API_KEY=', 'API_KEY=', 'Bearer ', 'bearer '):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):].strip()
    cleaned = cleaned.strip('"').strip("'").strip('`').strip()
    if cleaned and not all(33 <= ord(ch) <= 126 for ch in cleaned):
        raise ValueError('Gemini API key contains spaces or non-ASCII characters. Paste only the raw key.')
    return cleaned


def resolve_api_key(session_key=None):
    cleaned = clean_api_key(session_key)
    if cleaned:
        return cleaned, 'session_input'
    env_key = clean_api_key(os.environ.get('GEMINI_API_KEY', ''))
    if env_key:
        return env_key, 'env'
    raise ValueError('Gemini API key is required. Set GEMINI_API_KEY or enter a session key.')


def resolve_model(model=None):
    chosen = (model or os.environ.get('GEMINI_MODEL', '') or DEFAULT_GEMINI_MODEL).strip()
    require(chosen and all(ch.isalnum() or ch in '.-_' for ch in chosen), 'Invalid Gemini model name.')
    return chosen


def validate_pdf_bytes(pdf_bytes):
    require(isinstance(pdf_bytes, (bytes, bytearray)), 'Invalid PDF binary data.')
    require(0 < len(pdf_bytes) <= MAX_PDF_BYTES, f'PDF size must be between 1 byte and {MAX_PDF_BYTES // (1024 * 1024)} MB.')
    require(bytes(pdf_bytes[:5]) == b'%PDF-', 'Selected file does not have a valid PDF header (%PDF-).')


def build_gemini_payload(pdf_bytes):
    encoded = base64.b64encode(pdf_bytes).decode('ascii')
    return {
        'contents': [{
            'role': 'user',
            'parts': [
                {'text': EXTRACTION_PROMPT},
                {'inlineData': {'mimeType': 'application/pdf', 'data': encoded}},
            ],
        }],
        'generationConfig': {
            'responseMimeType': 'application/json',
            'responseSchema': RESPONSE_SCHEMA,
        },
    }


def _http_post_json(url, body, api_key, timeout=REQUEST_TIMEOUT_SECONDS):
    data = json.dumps(body, ensure_ascii=True).encode('utf-8')
    # Pass the API key via header so it never appears in URLs or logs.
    req = Request(
        url,
        data=data,
        headers={
            'Content-Type': 'application/json',
            'x-goog-api-key': api_key,
        },
        method='POST',
    )
    try:
        with urlopen(req, timeout=timeout) as response:
            return response.status, response.read().decode('utf-8', 'replace')
    except HTTPError as exc:
        err_body = ''
        try:
            err_body = exc.read().decode('utf-8', 'replace')
        except Exception:
            err_body = exc.reason or ''
        return exc.code, err_body
    except URLError as exc:
        msg = f'Could not reach Gemini API: {exc.reason}'
        raise ValueError(redact_secret(msg, api_key)) from None
    except TimeoutError:
        raise TimeoutError('Gemini API request timed out while reading the PDF.') from None


def _is_model_fallback_error(status, raw_body):
    if status in (*RETRYABLE_HTTP_STATUSES, 404):
        return True
    if status == 400:
        low = (raw_body or '').lower()
        if 'api_key_invalid' in low or 'api key not valid' in low:
            return False
        return any(tok in low for tok in ('not found', 'not supported', 'deprecated', 'retired', 'unknown model'))
    return False


def _format_http_error(status, raw_body, api_key):
    detail = ''
    try:
        parsed = json.loads(raw_body)
        detail = parsed.get('error', {}).get('message', '') or raw_body[:240]
    except Exception:
        detail = (raw_body or '')[:240]
    low = (detail + ' ' + (raw_body or '')).lower()
    if status in (401, 403) or 'api_key_invalid' in low or 'api key not valid' in low:
        hint = 'API key rejected by Google — check for typos, revocation, or create a new key at aistudio.google.com/apikey.'
        return redact_secret(f'Gemini API key error (HTTP {status}): {detail} ({hint})'.strip(), api_key)
    if status == 429 or 'resource_exhausted' in low or 'quota' in low:
        hint = 'Quota or rate limit reached for this API key — wait a minute or verify billing/quota in Google AI Studio.'
        return redact_secret(f'Gemini API quota error (HTTP {status}): {detail} ({hint})'.strip(), api_key)
    return redact_secret(f'Gemini API error (HTTP {status}): {detail}'.strip(), api_key)


def test_gemini_api_key(session_api_key=None, *, model=None, transport=None):
    """Lightweight connectivity & key validity test without uploading a PDF."""
    api_key, key_source = resolve_api_key(session_api_key)
    provider, api_base = resolve_endpoint(api_key)
    candidates = _candidate_models(model)
    probe = {
        'contents': [{'role': 'user', 'parts': [{'text': 'Reply with OK'}]}],
        'generationConfig': {'maxOutputTokens': 32},
    }
    last_err = None
    for candidate in candidates:
        url = f'{api_base}/{candidate}:generateContent'
        try:
            if transport is not None:
                status, body = transport(url, probe, api_key)
            else:
                status, body = _http_post_json(url, probe, api_key, timeout=15)
        except TimeoutError:
            last_err = f'Timed out contacting {candidate}.'
            continue
        if status == 200:
            return {
                'ok': True,
                'provider': provider,
                'model': candidate,
                'api_key_source': key_source,
            }
        last_err = _format_http_error(status, body, api_key)
        if _is_model_fallback_error(status, body):
            continue
        raise ValueError(last_err)
    raise ValueError(last_err or 'Gemini API key check failed.')


def _parse_gemini_response(raw_text):
    try:
        envelope = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError('Gemini API returned invalid JSON.') from exc
    candidates = envelope.get('candidates')
    if not isinstance(candidates, list) or not candidates:
        block = envelope.get('promptFeedback', {}).get('blockReason')
        raise ValueError(f'Gemini API returned no candidates{f" ({block})" if block else ""}.')
    parts = candidates[0].get('content', {}).get('parts', [])
    text = ''.join(part.get('text', '') for part in parts if isinstance(part, dict))
    require(bool(text.strip()), 'Gemini API returned an empty extraction result.')
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError('Gemini API did not return valid JSON for extracted fields.') from exc


def _positive_float(val):
    if type(val) in (int, float) and math.isfinite(val) and val > 0:
        return float(val)
    return None


def _normalize_assemblies(raw_assemblies, normalized_fields):
    if not isinstance(raw_assemblies, list):
        return [], None
    assemblies = []
    surface_r = {}
    for item in raw_assemblies[:12]:
        if not isinstance(item, dict):
            continue
        surface = item.get('surface')
        surface = surface if surface in ('wall', 'roof', 'floor', 'other') else 'other'
        label = item.get('label') if isinstance(item.get('label'), str) else ''
        raw_layers = item.get('layers') if isinstance(item.get('layers'), list) else []
        layers = []
        total_r = 0.0
        complete_r = bool(raw_layers)
        for layer in raw_layers[:20]:
            if not isinstance(layer, dict):
                continue
            name = layer.get('name') if isinstance(layer.get('name'), str) else ''
            thickness_mm = _positive_float(layer.get('thickness_mm'))
            conductivity = _positive_float(layer.get('conductivity_W_mK'))
            direct_r = _positive_float(layer.get('r_value_m2K_W'))
            page = layer.get('page')
            page = page if type(page) is int and page >= 1 else None
            # Prefer explicit layer R (e.g. air gap); otherwise compute d / k deterministically.
            if direct_r is not None:
                computed_r = direct_r
            elif thickness_mm is not None and conductivity is not None:
                computed_r = (thickness_mm / 1000.0) / conductivity
            else:
                computed_r = None
                complete_r = False
            if computed_r is not None:
                total_r += computed_r
            layers.append({
                'name': name.strip()[:120] or 'Unnamed layer',
                'thickness_mm': thickness_mm,
                'conductivity_W_mK': conductivity,
                'r_value_m2K_W': direct_r,
                'computed_R_m2K_W': round(computed_r, 4) if computed_r is not None else None,
                'page': page,
            })
        if not layers:
            continue
        assembly_r = round(total_r, 4) if complete_r and total_r > 0 else None
        assemblies.append({
            'surface': surface,
            'label': label.strip()[:120],
            'layers': layers,
            'computed_R_m2K_W': assembly_r,
        })
        if surface in ('wall', 'roof', 'floor') and assembly_r is not None and surface not in surface_r:
            surface_r[surface] = assembly_r

    # Compute exact steady-state equivalent uniform layer R when geometry and surfaces are known.
    equivalent_r = None
    dims = [normalized_fields[k]['value'] for k in ('length_m', 'width_m', 'height_m')]
    if surface_r and all(v is not None and v > 0 for v in dims):
        length, width, height = dims
        areas = {
            'wall': 2.0 * (length + width) * height,
            'roof': length * width,
            'floor': length * width,
        }
        covered_area = 0.0
        ua_sum = 0.0
        for surf, r_val in surface_r.items():
            covered_area += areas[surf]
            ua_sum += areas[surf] / (r_val + FILM_RESISTANCE_M2K_W)
        if covered_area > 0 and ua_sum > 0:
            eq_total_r = covered_area / ua_sum
            eq_layer_r = eq_total_r - FILM_RESISTANCE_M2K_W
            low, high = LIMITS['layer_R_m2K_W']
            if math.isfinite(eq_layer_r) and eq_layer_r > 0:
                equivalent_r = {
                    'value_m2K_W': round(eq_layer_r, 4),
                    'in_range': low <= eq_layer_r <= high,
                    'surfaces_used': sorted(surface_r.keys()),
                    'complete_envelope': set(surface_r.keys()) == {'wall', 'roof', 'floor'},
                }
    elif len(surface_r) == 1:
        only_surface, only_r = next(iter(surface_r.items()))
        low, high = LIMITS['layer_R_m2K_W']
        equivalent_r = {
            'value_m2K_W': round(only_r, 4),
            'in_range': low <= only_r <= high,
            'surfaces_used': [only_surface],
            'complete_envelope': False,
        }
    return assemblies, equivalent_r


def _normalize_windows(raw_win, normalized_fields):
    if not isinstance(raw_win, dict):
        return None
    has_win = bool(raw_win.get('has_windows'))
    wwr = _positive_float(raw_win.get('window_wwr'))
    if wwr is not None and wwr > 1.0 and wwr <= 100.0:
        wwr = wwr / 100.0
    total_area = _positive_float(raw_win.get('total_window_area_m2'))
    u_val = _positive_float(raw_win.get('window_U_W_m2K'))
    shgc = _positive_float(raw_win.get('window_SHGC'))
    if shgc is not None and shgc > 1.0 and shgc <= 100.0:
        shgc = shgc / 100.0
    dims = [normalized_fields[k]['value'] for k in ('length_m', 'width_m', 'height_m')]
    wwr_note = ''
    if wwr is None and total_area is not None and all(v is not None and v > 0 for v in dims):
        wall_gross = 2.0 * (dims[0] + dims[1]) * dims[2]
        if wall_gross > 0:
            wwr = round(total_area / wall_gross, 4)
            wwr_note = f'Computed from {total_area:g} m^2 / {wall_gross:.2f} m^2 wall area'
    if not (has_win or wwr is not None or total_area is not None or u_val is not None or shgc is not None):
        return None
    quote = raw_win.get('source_quote') if isinstance(raw_win.get('source_quote'), str) else ''
    page = raw_win.get('page')
    page = page if type(page) is int and page >= 1 else None
    result_fields = {}
    for key, val, note in (
        ('window_wwr', wwr, wwr_note),
        ('window_U_W_m2K', u_val, ''),
        ('window_SHGC', shgc, ''),
    ):
        low, high = WINDOW_LIMITS[key]
        if val is None:
            result_fields[key] = {'value': None, 'status': 'missing', 'limits': [low, high], 'unit_note': ''}
        else:
            result_fields[key] = {
                'value': round(val, 4),
                'status': 'extracted' if low <= val <= high else 'out_of_range',
                'limits': [low, high],
                'unit_note': note,
            }
    return {
        'has_windows': True,
        'total_window_area_m2': total_area,
        'source_quote': quote.strip()[:240],
        'page': page,
        'fields': result_fields,
    }


def normalize_extraction(parsed):
    require(isinstance(parsed, dict) and isinstance(parsed.get('fields'), dict),
            'Unexpected extraction schema returned by Gemini API.')
    raw_fields = parsed['fields']
    normalized = {}
    missing_fields = []
    out_of_range_fields = []
    for key in FIELD_ORDER:
        low, high = LIMITS[key]
        entry = raw_fields.get(key)
        entry = entry if isinstance(entry, dict) else {}
        val = entry.get('value')
        quote = entry.get('source_quote') if isinstance(entry.get('source_quote'), str) else ''
        unit_note = entry.get('unit_note') if isinstance(entry.get('unit_note'), str) else ''
        page = entry.get('page')
        page = page if type(page) is int and page >= 1 else None
        if val is None:
            missing_fields.append(key)
            normalized[key] = {
                'value': None,
                'status': 'missing',
                'limits': [low, high],
                'source_quote': '',
                'page': None,
                'unit_note': '',
            }
            continue
        if type(val) not in (int, float) or not math.isfinite(val):
            missing_fields.append(key)
            normalized[key] = {
                'value': None,
                'status': 'missing',
                'limits': [low, high],
                'source_quote': '',
                'page': None,
                'unit_note': 'Non-numeric extraction ignored',
            }
            continue
        num = float(val)
        in_range = low <= num <= high
        if not in_range:
            out_of_range_fields.append(key)
        normalized[key] = {
            'value': num,
            'status': 'extracted' if in_range else 'out_of_range',
            'limits': [low, high],
            'source_quote': quote.strip()[:240],
            'page': page,
            'unit_note': unit_note.strip()[:120],
        }
    assemblies, equivalent_r = _normalize_assemblies(parsed.get('detected_assemblies'), normalized)
    windows = _normalize_windows(parsed.get('detected_windows'), normalized)
    notes = parsed.get('document_notes')
    notes = notes.strip()[:500] if isinstance(notes, str) else ''
    return {
        'fields': normalized,
        'missing_fields': missing_fields,
        'out_of_range_fields': out_of_range_fields,
        'complete': not missing_fields and not out_of_range_fields,
        'detected_assemblies': assemblies,
        'equivalent_layer_R': equivalent_r,
        'detected_windows': windows,
        'document_notes': notes,
    }


def _candidate_models(model=None):
    explicit = model or os.environ.get('GEMINI_MODEL', '').strip()
    if explicit:
        return [resolve_model(explicit)]
    ordered = [DEFAULT_GEMINI_MODEL]
    for fallback in FALLBACK_GEMINI_MODELS:
        if fallback not in ordered:
            ordered.append(fallback)
    return ordered


def resolve_endpoint(api_key):
    # Vertex AI Express Mode keys start with "AQ." and target aiplatform.googleapis.com.
    if api_key.startswith('AQ.'):
        return 'vertex_express', VERTEX_EXPRESS_API_BASE
    return 'gemini', GEMINI_API_BASE


def extract_building_pdf(pdf_bytes, session_api_key=None, *, filename='uploaded.pdf', model=None,
                         transport=None, sleep_fn=time.sleep):
    validate_pdf_bytes(pdf_bytes)
    api_key, key_source = resolve_api_key(session_api_key)
    provider, api_base = resolve_endpoint(api_key)
    candidates = _candidate_models(model)
    safe_name = sanitize_filename(filename)
    payload = build_gemini_payload(pdf_bytes)
    sender = transport or _http_post_json
    last_error = None
    used_model = candidates[0]
    raw_text = None
    for index, candidate in enumerate(candidates):
        url = f'{api_base}/{candidate}:generateContent'
        attempts = 2 if index == 0 else 1
        for attempt in range(attempts):
            try:
                status, body = sender(url, payload, api_key)
            except TimeoutError:
                last_error = f'Gemini API request timed out on {candidate} while reading the PDF.'
                if index + 1 < len(candidates):
                    # Move straight to the next fallback model instead of stalling on a hung model.
                    break
                raise TimeoutError(last_error) from None
            if status == 200:
                used_model = candidate
                raw_text = body
                break
            last_error = _format_http_error(status, body, api_key)
            if status in RETRYABLE_HTTP_STATUSES and attempt + 1 < attempts:
                sleep_fn(2.0)
                continue
            # Try next fallback model on transient overload or unavailable model id.
            if _is_model_fallback_error(status, body) and index + 1 < len(candidates):
                break
            raise ValueError(last_error)
        if raw_text is not None:
            break
    if raw_text is None:
        raise ValueError(last_error or 'Gemini API extraction failed.')
    result = normalize_extraction(_parse_gemini_response(raw_text))
    return {
        'provider': provider,
        'model': used_model,
        'api_key_source': key_source,
        'filename': safe_name,
        'pdf_bytes': len(pdf_bytes),
        'pdf_sha256': hashlib.sha256(pdf_bytes).hexdigest(),
        **result,
    }

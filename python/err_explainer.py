"""Deterministic bilingual (Arabic/English) EnergyPlus eplusout.err root-cause explainer.

Read-only diagnostic engine (no LLM calls, no EnergyPlus execution on uploaded files).
Parses eplusout.err (and optionally looks up exact line numbers in a companion .idf),
folds continuation lines (**   ~~~   **), isolates cascade/termination messages,
and maps root causes to numbered rules (E001..E016) or an explicit E000_UNKNOWN
fallback without inventing fixes.
"""

from pathlib import Path
import re

MAX_DIAGNOSE_BYTES = 5 * 1024 * 1024
DIAGNOSE_REQUEST_LIMIT = 4 * ((MAX_DIAGNOSE_BYTES * 2 + 2) // 3) + 65536
MAX_MATCH_CHARS = 2000
MAX_RAW_CHARS = 4000
MAX_FINDINGS = 50

# Regex patterns for standard EnergyPlus .err lines
_VERSION_RE = re.compile(r'Program Version,\s*EnergyPlus,\s*Version\s+([^\s,]+)', re.IGNORECASE)
_COMPLETED_OK_RE = re.compile(r'EnergyPlus Completed Successfully', re.IGNORECASE)
_ENTRY_RE = re.compile(r'^\s*\*\*\s*(Warning|Severe|Fatal)\s*\*\*\s*(.*)$')
_CONT_RE = re.compile(r'^\s*\*\*\s*~~~\s*\*\*\s*(.*)$')
_BANNER_RE = re.compile(r'^\s*\*{10,}\s*(.+?)\s*$')

# Known cascade / secondary termination messages that should never outrank a preceding Severe root cause
_CASCADE_PATTERNS = (
    re.compile(r'Errors occurred on processing input file\. Preceding condition', re.IGNORECASE),
    re.compile(r'Preceding condition(?:s)? cause(?:s)? termination', re.IGNORECASE),
    re.compile(r'Due to previous error condition,\s*simulation terminated', re.IGNORECASE),
    re.compile(r'Errors discovered,\s*program terminates', re.IGNORECASE),
    re.compile(r'Errors found in getting [^.\n]{1,120}input', re.IGNORECASE),
    re.compile(r'Errors found [^.\n]{0,120}Program (?:terminated|Stopped)', re.IGNORECASE),
    re.compile(r'Program terminates due to previous condition', re.IGNORECASE),
    re.compile(r'Failed to validate against child schema', re.IGNORECASE),
    re.compile(r'Failed to validate against any schemas allowed by anyOf constraint', re.IGNORECASE),
    re.compile(r"could not be validated using 'properties' or 'additionalProperties' constraints:\s*''", re.IGNORECASE),
    re.compile(r'Nominal U is zero,\s*for construction=', re.IGNORECASE),
)

# High-priority actionable warning rule IDs surfaced even when Severe=0 & Fatal=0
_ACTIONABLE_WARNING_RULES = frozenset({
    'E008_VERSION_MISMATCH',
    'E010_WINDOW_OUTSIDE_WALL',
    'E013_WARMUP_CONVERGENCE',
    'E015_OUT_OF_RANGE_VALUE',
})

# Recurring ************* banners that represent real model diagnostics (not benign summary lines)
_ACTIONABLE_BANNER_PATTERNS = (
    re.compile(r'Base Surface does not surround subsurface', re.IGNORECASE),
    re.compile(r'Warmup Convergence[^.\n]{0,80}errors', re.IGNORECASE),
)


def sanitize_diag_filename(name, default='eplusout.err'):
    if not isinstance(name, str) or not name.strip():
        return default
    cleaned = Path(name.replace('\\', '/')).name.strip()
    cleaned = ''.join(ch if ch.isalnum() or ch in '._- ' else '_' for ch in cleaned)
    return cleaned[:120] or default


def decode_diagnostic_bytes(raw_bytes):
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError('Invalid binary payload for diagnostic file.')
    if len(raw_bytes) > MAX_DIAGNOSE_BYTES:
        raise ValueError(f'File exceeds maximum allowed size of {MAX_DIAGNOSE_BYTES // (1024 * 1024)} MB.')
    if not raw_bytes:
        return ''
    if raw_bytes.startswith((b'\xff\xfe', b'\xfe\xff')):
        try:
            return raw_bytes.decode('utf-16')
        except UnicodeError:
            pass
    for enc in ('utf-8-sig', 'utf-8', 'cp1252'):
        try:
            return raw_bytes.decode(enc)
        except UnicodeError:
            continue
    return raw_bytes.decode('latin-1', errors='replace')


def _clip_for_match(text):
    return text[:MAX_MATCH_CHARS] if len(text) > MAX_MATCH_CHARS else text


def _is_cascade_message(clipped_message):
    return any(pat.search(clipped_message) for pat in _CASCADE_PATTERNS)


def parse_err_log(err_text):
    """Parse an EnergyPlus eplusout.err text into structured diagnostic entries."""
    if not isinstance(err_text, str):
        err_text = ''
    version = None
    completed_successfully = False
    entries = []
    current = None
    counts = {'fatal': 0, 'severe': 0, 'warning': 0}

    for line_no, raw_line in enumerate(err_text.splitlines(), start=1):
        # Bound per-line regex work to prevent quadratic backtracking on adversarial lines (F-03).
        scan_line = raw_line[:MAX_RAW_CHARS]
        if version is None and 'Program Version' in scan_line:
            m_ver = _VERSION_RE.search(scan_line)
            if m_ver:
                version = m_ver.group(1).strip()
        if not completed_successfully and 'Completed Successfully' in scan_line:
            if _COMPLETED_OK_RE.search(scan_line):
                completed_successfully = True

        m_entry = _ENTRY_RE.match(scan_line)
        if m_entry:
            sev = m_entry.group(1).lower()
            msg = m_entry.group(2).strip()[:MAX_RAW_CHARS]
            counts[sev] += 1
            current = {
                'severity': sev,
                'err_line': line_no,
                'headline': msg,
                'continuations': [],
                'full_message': msg,
                'is_banner': False,
            }
            entries.append(current)
            continue

        m_cont = _CONT_RE.match(scan_line)
        if m_cont and current is not None:
            cont_text = m_cont.group(1).strip()
            if cont_text and len(current['full_message']) < MAX_RAW_CHARS:
                current['continuations'].append(cont_text)
                joined = current['headline'] + '\n' + '\n'.join(current['continuations'])
                current['full_message'] = joined[:MAX_RAW_CHARS]
            continue

        m_banner = _BANNER_RE.match(scan_line)
        if m_banner:
            banner_msg = m_banner.group(1).strip()[:MAX_RAW_CHARS]
            if any(p.search(banner_msg[:MAX_MATCH_CHARS]) for p in _ACTIONABLE_BANNER_PATTERNS):
                current = {
                    'severity': 'warning',
                    'err_line': line_no,
                    'headline': banner_msg,
                    'continuations': [],
                    'full_message': banner_msg,
                    'is_banner': True,
                }
                entries.append(current)
            else:
                current = None
            continue

        if scan_line.strip():
            current = None

    for entry in entries:
        entry['is_cascade'] = _is_cascade_message(_clip_for_match(entry['full_message']))

    return {
        'program_version': version,
        'completed_successfully': completed_successfully,
        'counts': counts,
        'entries': entries,
    }


def _extract_entity(msg):
    """Best-effort deterministic extraction of (object_type, object_name, field_name, explicit_line)."""
    clipped = _clip_for_match(msg)
    obj_type = ''
    obj_name = ''
    field_name = ''
    explicit_line = None

    m_line = re.search(r'\bLine:\s*(\d+)', clipped)
    if m_line:
        explicit_line = int(m_line.group(1))

    # Duplicate HVAC node name: prefer extracting the actual duplicated node name (F-02)
    m_dup_node = re.search(r'duplicate node name\s*=\s*"([^"]+)"', clipped, re.IGNORECASE)
    if m_dup_node:
        return 'HVAC Node', m_dup_node.group(1).strip(), '', explicit_line

    # EP 24+ JSON-schema format: <root>[ObjectType][ObjectName][field_name]
    m_root = re.search(r'<root>\[([^\]]+)\](?:\[([^\]]*)\])?(?:\[([^\]]*)\])?', clipped)
    if m_root:
        obj_type = (m_root.group(1) or '').strip()
        obj_name = (m_root.group(2) or '').strip()
        field_name = (m_root.group(3) or '').strip()
        return obj_type, obj_name, field_name, explicit_line

    # Duplicate object name format: object of type "Zone" named "Room 1"
    m_dup = re.search(r'object of type\s+"([^"]+)"\s+named\s+"([^"]+)"', clipped, re.IGNORECASE)
    if m_dup:
        return m_dup.group(1).strip(), m_dup.group(2).strip(), '', explicit_line

    # Unknown object type: "BuildingSurfaces:Detailed" is not a valid Object Type
    m_unk = re.search(r'"([^"]+)"\s+is not a valid Object Type', clipped, re.IGNORECASE)
    if m_unk:
        return m_unk.group(1).strip(), '', '', explicit_line

    # Construction ROOF ASSEMBLY, missing material = GHOSTMAT (supports spaces in names, F-04)
    m_con = re.search(r'Construction\s+([^,\n]+?),\s*missing material\s*=\s*([^\n,]+)', clipped, re.IGNORECASE)
    if m_con:
        return 'Construction', m_con.group(1).strip().strip('"'), m_con.group(2).strip().strip('"'), explicit_line

    # Surface "WALL SOUTH" overlaps SubSurface "WIN BAD" (supports spaces, F-04)
    m_sub = re.search(r'Surface\s+"([^"]+)"\s+overlaps\s+SubSurface\s+"([^"]+)"', clipped, re.IGNORECASE)
    if m_sub:
        return 'FenestrationSurface:Detailed', m_sub.group(2).strip(), m_sub.group(1).strip(), explicit_line

    # Suspected non-planar surface:"WALL SOUTH" (supports spaces, F-04)
    m_surf = re.search(r'surface\s*[:=]\s*"([^"]+)"', clipped, re.IGNORECASE)
    if m_surf:
        return 'BuildingSurface:Detailed', m_surf.group(1).strip(), '', explicit_line

    # Quoted classic EP format: ObjectType="NAME WITH SPACES" (F-04)
    m_q = re.search(r'\b([A-Z][A-Za-z0-9:]+)\s*=\s*"([^"]+)"', clipped)
    if m_q:
        cand_type = m_q.group(1).strip()
        cand_name = m_q.group(2).strip()
        if cand_type.lower() not in ('version', 'line', 'index', 'max', 'expected', 'entered'):
            return cand_type, cand_name, '', explicit_line

    # SimpleGlazingSystem: CLEARWIN has U-factor ...
    m_sgs = re.search(r'(WindowMaterial:SimpleGlazingSystem):\s*([^,\n]+?)\s+has\s+U-factor', clipped, re.IGNORECASE)
    if m_sgs:
        return m_sgs.group(1).strip(), m_sgs.group(2).strip().strip('"'), 'u_factor', explicit_line

    # Classic unquoted format: In ObjectType = NAME (stop at newline/comma)
    m_eq = re.search(r'\b([A-Z][A-Za-z0-9:]+)\s*=\s*([^\n,"]+)', clipped)
    if m_eq:
        cand_type = m_eq.group(1).strip()
        cand_name = m_eq.group(2).strip().rstrip('.')
        if cand_type.lower() not in ('version', 'line', 'index', 'max', 'expected', 'entered'):
            obj_type = cand_type
            obj_name = cand_name

    # No surfaces in enclosure=EMPTYZONE
    m_enc = re.search(r'enclosure\s*=\s*([^\n,.]+)', clipped, re.IGNORECASE)
    if m_enc and not obj_name:
        obj_type = 'Zone'
        obj_name = m_enc.group(1).strip().strip('"')

    return obj_type, obj_name, field_name, explicit_line


def _parse_idf_objects(idf_text):
    """Pre-parse IDF text ONCE into O(1) lookup dictionaries (F-03, F-04)."""
    empty = {
        'raw_lines': [],
        'by_type_name': {},
        'by_type_blank': {},
        'by_type_field': {},
        'by_name': {},
        'by_field': {},
        'by_type': {},
    }
    if not isinstance(idf_text, str) or not idf_text:
        return empty
    raw_lines = idf_text.splitlines()
    by_type_name = {}
    by_type_blank = {}
    by_type_field = {}
    by_name = {}
    by_field = {}
    by_type = {}

    def _add(mapping, key, item):
        bucket = mapping.get(key)
        if bucket is None:
            mapping[key] = [item]
        elif len(bucket) < 2:
            bucket.append(item)

    buf_parts = []
    start_line = None

    for idx, raw in enumerate(raw_lines, start=1):
        code = raw.split('!', 1)[0].strip()
        if not code:
            continue
        if start_line is None:
            start_line = idx
        buf_parts.append(code)
        if ';' in code:
            joined = ' '.join(buf_parts)
            for stmt in joined.split(';'):
                stmt = stmt.strip()
                if not stmt:
                    continue
                fields = [f.strip() for f in stmt.split(',')]
                if not fields:
                    continue
                otype = fields[0].lower()
                item = (start_line, stmt[:180])
                _add(by_type, otype, item)
                if len(fields) == 1 or fields[1] == '':
                    _add(by_type_blank, otype, item)
                else:
                    name_low = fields[1].lower()
                    _add(by_type_name, (otype, name_low), item)
                    _add(by_name, name_low, item)
                for fld in fields[2:]:
                    fl = fld.lower()
                    if 2 <= len(fl) <= 80 and not (fl[0].isdigit() or fl[0] == '-'):
                        _add(by_type_field, (otype, fl), item)
                        _add(by_field, fl, item)
            buf_parts = []
            start_line = None

    return {
        'raw_lines': raw_lines,
        'by_type_name': by_type_name,
        'by_type_blank': by_type_blank,
        'by_type_field': by_type_field,
        'by_name': by_name,
        'by_field': by_field,
        'by_type': by_type,
    }


def find_idf_line(idf_index, object_type='', object_name='', explicit_line=None, *, blank_name=False):
    """Locate the exact 1-based line number and snippet in O(1) time (F-03, F-04).

    Uses exact field-value equality (never substring match) and omits the line if ambiguous.
    """
    raw_lines = idf_index['raw_lines']
    if explicit_line and raw_lines and 1 <= explicit_line <= len(raw_lines):
        return explicit_line, raw_lines[explicit_line - 1].strip()[:180]
    if not idf_index['by_type']:
        return explicit_line, ''

    ot_low = (object_type or '').strip().lower()
    on_low = (object_name or '').strip().lower()

    if blank_name and ot_low:
        matches = idf_index['by_type_blank'].get(ot_low, ())
        return matches[0] if len(matches) == 1 else (None, '')

    if ot_low and on_low:
        primary = idf_index['by_type_name'].get((ot_low, on_low), ())
        if primary:
            return primary[0]
        secondary = idf_index['by_type_field'].get((ot_low, on_low), ())
        if len(secondary) == 1:
            return secondary[0]
        return None, ''

    if on_low:
        by_n = idf_index['by_name'].get(on_low, ())
        if len(by_n) == 1:
            return by_n[0]
        by_f = idf_index['by_field'].get(on_low, ())
        if len(by_f) == 1:
            return by_f[0]
        return None, ''

    if ot_low:
        by_t = idf_index['by_type'].get(ot_low, ())
        if len(by_t) == 1:
            return by_t[0]

    return None, ''


# Deterministic diagnostic rule table (ordered most-specific -> general).
# Every pattern uses bounded quantifiers (no catastrophic .* backtracking, F-03).
RULES = (
    {
        'rule_id': 'E001_BLANK_OR_BAD_NAME',
        'patterns': (
            re.compile(r'Object name is required and cannot be blank', re.IGNORECASE),
            re.compile(r'Blank\s+"Name"\s+field', re.IGNORECASE),
            re.compile(r'Name\s+is\s+blank', re.IGNORECASE),
            re.compile(r'invalid character[^.\n]{0,80}name', re.IGNORECASE),
        ),
        'title_ar': 'اسم العنصر فارغ أو يحتوي على حرف غير مدعوم',
        'title_en': 'Blank object name or unsupported character in name',
        'cause_ar': 'يتطلب EnergyPlus اسماً غير فارغ وفريداً لكل عنصر (مثل Zone أو Material أو Surface) بأحرف ASCII سليمة دون فراغ في حقل الاسم.',
        'cause_en': 'EnergyPlus requires a non-empty, valid ASCII Name field for this object (e.g. Zone, Material, or Surface).',
        'fix_steps_ar': [
            'افتح ملف IDF عند العنصر المذكور وأدخل اسماً واضحاً بالأحرف الإنجليزية والأرقام فقط (مثل Room1 أو Concrete_Wall).',
            'تجنّب الأحرف الخاصة والفواصل أو العلامات التشكيلية داخل أسماء العناصر.',
            'تأكد من تحديث أي عناصر أخرى تشير إلى هذا الاسم ثم أعد التشغيل.',
        ],
        'fix_steps_en': [
            'Locate the reported object in the IDF and enter a non-empty ASCII name (e.g. Room1 or Concrete_Wall).',
            'Avoid accented characters, commas, or unsupported symbols in object names.',
            'Update any referencing objects to match the new name and re-run.',
        ],
    },
    {
        'rule_id': 'E002_MISSING_OUTSIDE_LAYER',
        'patterns': (
            re.compile(r"Missing required property\s+'outside_layer'", re.IGNORECASE),
            re.compile(r'Construction[^.\n]{0,80}has no layers', re.IGNORECASE),
            re.compile(r'Outside Layer[^.\n]{0,60}blank', re.IGNORECASE),
        ),
        'title_ar': 'الطبقة الخارجية ناقصة في تعريف التركيب الإنشائي (Construction)',
        'title_en': 'Missing Outside Layer in Construction definition',
        'cause_ar': 'عنصر Construction مُعرّف بدون أي طبقة مادة في الحقل الأول (Outside Layer)، ولا يمكن لـ EnergyPlus حساب انتقال الحرارة لتركيب فارغ.',
        'cause_en': 'A Construction object has no material assigned to its required first field (Outside Layer).',
        'fix_steps_ar': [
            'أضف اسم مادة صالحة (معرّفة في Material أو Material:NoMass أو WindowMaterial) كأول طبقة (Outside Layer) في هذا الـ Construction.',
            'إذا كان التركيب غير مستخدم في أي سطح، احذف عنصر Construction الفارغ بالكامل.',
        ],
        'fix_steps_en': [
            'Assign at least one valid material (defined in Material, Material:NoMass, or WindowMaterial) as the Outside Layer.',
            'If this Construction is unused, remove the empty Construction object from the IDF.',
        ],
    },
    {
        'rule_id': 'E003_LOW_SPECIFIC_HEAT',
        'patterns': (
            re.compile(r'\[specific_heat\][^\n]{0,120}Expected number greater than or equal to\s+100', re.IGNORECASE),
            re.compile(r'Specific Heat[^\n]{0,80}(?:less than minimum|<\s*100|>=?\s*100)', re.IGNORECASE),
        ),
        'title_ar': 'السعة الحرارية النوعية للمادة أقل من الحد الأدنى (100 J/kg·K)',
        'title_en': 'Material Specific Heat is below EnergyPlus minimum (100 J/kg·K)',
        'cause_ar': 'يشترط EnergyPlus أن تكون السعة الحرارية النوعية (Specific Heat) لأي مادة في عنصر Material لا تقل عن 100 J/(kg·K) لاستقرار الحل الحراري.',
        'cause_en': 'EnergyPlus requires Specific Heat >= 100 J/(kg·K) for standard Material objects to maintain numerical stability.',
        'fix_steps_ar': [
            'راجع وحدات السعة الحرارية النوعية في المادة المذكورة: يجب أن تكون بوحدة J/(kg·K) وليس kJ/(kg·K) (مثلاً الخرسانة ~880، الجبس ~1090).',
            'إذا كانت المادة طبقة هوائية أو عازل خفيف جداً بلا كتلة حرارية، استخدم Material:NoMass أو Material:AirGap بدلاً من Material.',
        ],
        'fix_steps_en': [
            'Check units for Specific Heat: EnergyPlus expects J/(kg·K), not kJ/(kg·K) (e.g. concrete ~880, gypsum ~1090).',
            'For air gaps or very low-mass insulation layers, use Material:AirGap or Material:NoMass instead of Material.',
        ],
    },
    {
        'rule_id': 'E014_HVAC_NODE_ERROR',
        'patterns': (
            re.compile(r'duplicate node names? found', re.IGNORECASE),
            re.compile(r'duplicate node name\s*=', re.IGNORECASE),
            re.compile(r'is not a zone inlet node', re.IGNORECASE),
            re.compile(r'Check ZoneHVAC:EquipmentConnections', re.IGNORECASE),
            re.compile(r'Node Connection Error', re.IGNORECASE),
            re.compile(r'(?:orphan|unconnected|duplicate)\s+(?:air\s+|water\s+)?node', re.IGNORECASE),
            re.compile(r'Node\s+Name=[^\n]{0,80}(?:not found|duplicate|same as|matches)', re.IGNORECASE),
            re.compile(r'(?:supply|exhaust|inlet|outlet|return)\s+air\s+node[^\n]{0,80}(?:same|duplicate|invalid|not)', re.IGNORECASE),
        ),
        'title_ar': 'خطأ ربط أو تكرار عقد هواء/ماء في نظام التكييف (HVAC Node)',
        'title_en': 'HVAC node connection mismatch, orphan node, or duplicate node',
        'cause_ar': 'أسماء عقد الهواء (Supply / Inlet / Exhaust / Return Nodes) غير متطابقة بين معدة التكييف و ZoneHVAC:EquipmentConnections، أو استُخدم نفس اسم العقدة للدخول والخروج معاً.',
        'cause_en': 'Air/water node names do not match between the HVAC equipment and ZoneHVAC:EquipmentConnections, or the same node name is reused for both inlet and exhaust/outlet.',
        'fix_steps_ar': [
            'تأكد أن اسم عقدة الإمداد (Supply/Inlet Node) في معدة التكييف يطابق تماماً قائمة عقد الدخول في ZoneHVAC:EquipmentConnections لنفس المنطقة.',
            'تأكد أن لكل من عقدة الدخول (Inlet) والعادم (Exhaust) والراجع (Return) وعقدة هواء المنطقة (Zone Air Node) اسماً فريداً مختلفاً عن الآخر (لا تحذف ZoneHVAC:EquipmentConnections بل غيّر اسم العقدة المكررة).',
        ],
        'fix_steps_en': [
            'Verify that the equipment Supply/Inlet Air Node Name exactly matches the Zone Inlet Node List in ZoneHVAC:EquipmentConnections.',
            'Ensure Inlet, Exhaust, Return, and Zone Air nodes each have distinct, unique node names (rename the duplicated node rather than deleting the connection object).',
        ],
    },
    {
        'rule_id': 'E004_MISSING_REFERENCE',
        'patterns': (
            re.compile(r'Did not find matching material for Construction', re.IGNORECASE),
            re.compile(r'invalid (?:Construction|Schedule|Zone|Material|Surface|Space) Name', re.IGNORECASE),
            re.compile(r'(?:Construction|Schedule|Zone|Material)\s+Name[^\n]{0,80}not found', re.IGNORECASE),
            re.compile(r'referenced\s+\w+\s+[^\n]{0,80}does not exist', re.IGNORECASE),
            re.compile(r'did not find[^\n]{0,80}(?:material|construction|schedule|zone)', re.IGNORECASE),
        ),
        'title_ar': 'مرجع إلى عنصر غير موجود في ملف IDF',
        'title_en': 'Reference to a non-existent object in the IDF',
        'cause_ar': 'أحد العناصر يشير بالاسم إلى مادة أو تركيب أو جدول تشغيل أو منطقة (Zone) غير معرّفة في الملف أو بها خطأ إملائي في الاسم.',
        'cause_en': 'An object references a Material, Construction, Schedule, or Zone name that does not exist in the IDF (often due to a typo or deleted object).',
        'fix_steps_ar': [
            'تحقق من تطابق الاسم المذكور في الرسالة حرفاً بحرف مع العنصر المعرّف في الملف.',
            'إذا كان العنصر المرجعي محذوفاً، أضف تعريفه (مثل Material أو Construction أو Schedule:Constant أو Zone) قبل إعادة التشغيل.',
        ],
        'fix_steps_en': [
            'Check the exact spelling of the referenced name reported in the diagnostic message.',
            'Either fix the typo to match an existing object or add the missing Material / Construction / Schedule / Zone definition.',
        ],
    },
    {
        'rule_id': 'E005_DUPLICATE_NAME',
        'patterns': (
            re.compile(r'Duplicate name found for object of type', re.IGNORECASE),
            re.compile(r'Duplicate\s+(?:Zone|Surface|Material|Construction|Schedule)\s+Name', re.IGNORECASE),
        ),
        'title_ar': 'تكرار اسم العنصر أكثر من مرة',
        'title_en': 'Duplicate object name found',
        'cause_ar': 'يوجد عنصران أو أكثر من نفس النوع يحملان الاسم نفسه، مما يجعل EnergyPlus يرفض الملف أو يطمس أحد التعريفين.',
        'cause_en': 'Two or more objects of the same class share the exact same Name, causing a conflict.',
        'fix_steps_ar': [
            'ابحث في ملف IDF عن الاسم المكرر المذكور في الرسالة.',
            'احذف النسخة المكررة غير المطلوبة أو أعطِ كل عنصر اسماً فريداً (مثل WallN_1 و WallN_2).',
        ],
        'fix_steps_en': [
            'Search the IDF for all occurrences of the duplicated object name.',
            'Remove the redundant duplicate object or rename each instance uniquely.',
        ],
    },
    {
        'rule_id': 'E006_MISSING_REQUIRED_FIELD',
        'patterns': (
            re.compile(r'Missing required property\s+', re.IGNORECASE),
            re.compile(r'required field[^\n]{0,60}(?:blank|missing)', re.IGNORECASE),
            re.compile(r'must be entered', re.IGNORECASE),
        ),
        'title_ar': 'حقل إلزامي ناقص داخل أحد العناصر',
        'title_en': 'Missing required field in an IDF object',
        'cause_ar': 'تُرِك أحد الحقول الإلزامية فارغاً (مثل السماكة أو الموصلية أو نوع السطح)، ولا يوجد له قيمة افتراضية في EnergyPlus.',
        'cause_en': 'A mandatory field without a default value was left blank in the reported IDF object.',
        'fix_steps_ar': [
            'افتح العنصر المذكور في ملف IDF وأدخل قيمة صالحة في الحقل المطلوب الموضح بين علامتي التنصيص.',
            'تأكد من عدم وجود فاصلة إضافية (,,) تسببت في إزاحة الحقول عن مواقعها.',
        ],
        'fix_steps_en': [
            'Open the reported object in the IDF and supply a valid value for the missing required field.',
            'Check for accidental extra commas (,,) that may have shifted subsequent fields.',
        ],
    },
    {
        'rule_id': 'E007_UNKNOWN_OBJECT_TYPE',
        'patterns': (
            re.compile(r'is not a valid Object Type', re.IGNORECASE),
            re.compile(r'Unknown object\s+type', re.IGNORECASE),
            re.compile(r'not found in IDD', re.IGNORECASE),
        ),
        'title_ar': 'نوع عنصر (Object Type) غير معروف في قاموس EnergyPlus',
        'title_en': 'Unknown EnergyPlus Object Type (class name)',
        'cause_ar': 'اسم فئة العنصر غير مطابق لقاموس EnergyPlus (IDD)، وغالباً بسبب خطأ إملائي أو استخدام عنصر من إصدار قديم تغيّر اسمه.',
        'cause_en': 'The object class name does not exist in this EnergyPlus version IDD — typically a spelling mistake or a renamed legacy object.',
        'fix_steps_ar': [
            'صحّح تهجئة اسم الفئة المذكور مقارنة بقاموس Energy+.idd.',
            'إذا كان الملف من إصدار أقدم، حوّله أولاً باستخدام أداة IDFVersionUpdater.',
        ],
        'fix_steps_en': [
            'Fix the spelling of the object class name against Energy+.idd.',
            'If migrating from an older EnergyPlus version, transition the file with IDFVersionUpdater.',
        ],
    },
    {
        'rule_id': 'E008_VERSION_MISMATCH',
        'patterns': (
            re.compile(r'Version:\s*in IDF="[^"]{1,32}"\s*not the same as expected="[^"]{1,32}"', re.IGNORECASE),
            re.compile(r'IDF version[^\n]{0,60}differs from', re.IGNORECASE),
        ),
        'title_ar': 'اختلاف إصدار ملف IDF عن إصدار محرك EnergyPlus',
        'title_en': 'IDF Version does not match EnergyPlus engine version',
        'cause_ar': 'حقل Version في ملف IDF يشير إلى إصدار مختلف عن محرك EnergyPlus المثبّت، وقد يسبب تغيّر أسماء أو ترتيب بعض الحقول أخطاء صامتة أو فشل تشغيل.',
        'cause_en': 'The IDF Version object does not match the running EnergyPlus version, which can cause schema mismatches or silent input shifts.',
        'fix_steps_ar': [
            'إذا كان الفرق بسيطاً والملف متوافقاً، حدّث سطر Version ليطابق إصدار المحرك المتوقع (مثلاً Version, 24.1;).',
            'إذا كان الملف من إصدار أقدم بفارق كبير (مثل 9.x أو 22.x)، رقّه أولاً باستخدام IDFVersionUpdater الرسمي ثم أعد التحقق.',
        ],
        'fix_steps_en': [
            'If the IDF syntax is already compatible, update the Version object to match the expected engine version.',
            'For older IDFs (e.g. 9.x or 22.x), transition the file with EnergyPlus IDFVersionUpdater before simulating.',
        ],
    },
    {
        'rule_id': 'E009_SURFACE_GEOMETRY',
        'patterns': (
            re.compile(r'non-planar', re.IGNORECASE),
            re.compile(r'Surface Area\s*<=\s*0', re.IGNORECASE),
            re.compile(r'CheckConvexity:', re.IGNORECASE),
            re.compile(r'ProcessSurfaceVertices:[^\n]{0,120}out of line', re.IGNORECASE),
            re.compile(r'degenerate[^\n]{0,40}surface|zero area', re.IGNORECASE),
        ),
        'title_ar': 'خطأ هندسي في رؤوس السطح (غير مستوٍ أو مساحته صفر)',
        'title_en': 'Surface geometry error (non-planar, degenerate, or zero area)',
        'cause_ar': 'إحداثيات رؤوس السطح المذكور لا تقع في مستوى واحد (Non-Planar) أو تتطابق نقاطه فتصبح مساحته صفراً.',
        'cause_en': 'The vertices of the reported surface are either not coplanar or collapse to zero/degenerate area.',
        'fix_steps_ar': [
            'راجع إحداثيات (X, Y, Z) لكل رأس في السطح المذكور وتأكد أنها تقع جميعاً في مستوى هندسي واحد (نفس X أو Y أو Z للأسطح المتعامدة).',
            'تأكد من عدم تكرار نفس النقطة مرتين ومن ترتيب الرؤوس بعكس عقارب الساعة وفق GlobalGeometryRules.',
        ],
        'fix_steps_en': [
            'Verify all (X, Y, Z) vertices of the surface lie in a single geometric plane.',
            'Remove duplicate/collinear vertices and ensure vertex ordering follows GlobalGeometryRules.',
        ],
    },
    {
        'rule_id': 'E010_WINDOW_OUTSIDE_WALL',
        'patterns': (
            re.compile(r'Base Surface does not surround subsurface', re.IGNORECASE),
            re.compile(r'overlaps SubSurface', re.IGNORECASE),
            re.compile(r'Subsurface[^\n]{0,80}(?:larger|outside|extends beyond|not contained)', re.IGNORECASE),
            re.compile(r'FenestrationSurface[^\n]{0,80}(?:outside|larger|not contained|base surface)', re.IGNORECASE),
            re.compile(r'Gross Area of[^\n]{0,60}>=[^\n]{0,60}Base Surface', re.IGNORECASE),
        ),
        'title_ar': 'نافذة أو سطح فرعي يتجاوز حدود الجدار الحاضن له',
        'title_en': 'Window / subsurface extends outside or exceeds its parent base surface',
        'cause_ar': 'إحداثيات النافذة (FenestrationSurface:Detailed) تخرج خارج حدود الجدار الأم (Base Surface) أو أن مساحتها أكبر من أو تساوي مساحة الجدار.',
        'cause_en': 'The window vertices lie outside the parent wall boundary or the window area equals/exceeds the parent wall area.',
        'fix_steps_ar': [
            'تأكد أن إحداثيات النافذة تقع بالكامل داخل حدود الجدار الحاضن لها مع ترك هامش بسيط (مثلاً 0.05 م على الأقل من الحواف).',
            'تحقق من أن اسم Base Surface Name يشير إلى الجدار الصحيح وليس جداراً آخر.',
        ],
        'fix_steps_en': [
            'Adjust the window vertices so they lie strictly inside the parent wall perimeter (leave at least ~0.05 m margin).',
            'Confirm that Base Surface Name points to the intended parent wall.',
        ],
    },
    {
        'rule_id': 'E011_ZONE_NO_SURFACES',
        'patterns': (
            re.compile(r'No surfaces in enclosure', re.IGNORECASE),
            re.compile(r'Zone[^\n]{0,60}has no (?:heat transfer )?surfaces', re.IGNORECASE),
            re.compile(r'Zone[^\n]{0,60}(?:Floor Area|Volume)\s*=\s*0', re.IGNORECASE),
        ),
        'title_ar': 'منطقة حرارية (Zone) بلا أسطح مغلقة',
        'title_en': 'Thermal Zone has no enclosing surfaces',
        'cause_ar': 'تم تعريف عنصر Zone في الملف دون ربط أي أسطح (BuildingSurface:Detailed) به، فيفشل حساب تبادل الإشعاع والتوازن الحراري.',
        'cause_en': 'A Zone object exists in the IDF with zero BuildingSurface:Detailed surfaces assigned to it.',
        'fix_steps_ar': [
            'اربط الأسطح المحيطة بهذه المنطقة عبر حقل Zone Name في BuildingSurface:Detailed.',
            'إذا كانت هذه المنطقة زائدة وغير مستخدمة، احذف عنصر Zone الخاص بها من الملف.',
        ],
        'fix_steps_en': [
            'Assign enclosing BuildingSurface:Detailed objects to this Zone via their Zone Name field.',
            'If the empty Zone is unused, delete it from the IDF.',
        ],
    },
    {
        'rule_id': 'E012_WEATHER_MISSING_OR_BAD',
        'patterns': (
            re.compile(r'Weather Environment\(s\) requested,\s*but no weather file found', re.IGNORECASE),
            re.compile(r'no weather file (?:found|specified)', re.IGNORECASE),
            re.compile(r'Weather File[^\n]{0,80}(?:does not exist|could not be opened|invalid)', re.IGNORECASE),
        ),
        'title_ar': 'ملف الطقس (EPW) مفقود أو غير صالح مع وجود RunPeriod',
        'title_en': 'Missing or unreadable EPW weather file for requested RunPeriod',
        'cause_ar': 'يطلب الملف تشغيل محاكاة بطقس حقيقي (RunPeriod / SimulationControl) لكن لم يُمرّر ملف EPW صالح إلى EnergyPlus.',
        'cause_en': 'The IDF requests weather-file simulation (RunPeriod), but no valid EPW weather file was supplied or found.',
        'fix_steps_ar': [
            'مرّر ملف طقس .epw صالحاً عند تشغيل EnergyPlus (خيار -w في سطر الأوامر أو اختيار مدينة من قائمة الطقس في المنصة).',
            'أو إذا كنت تريد محاكاة أيام التصميم فقط، أضف SizingPeriod:DesignDay واضبط Run Simulation for Weather File Run Periods = No.',
        ],
        'fix_steps_en': [
            'Supply a valid .epw weather file when invoking EnergyPlus (using -w or selecting a city in the interface).',
            'Alternatively, for design-day-only runs, add SizingPeriod:DesignDay and set Run Simulation for Weather File Run Periods = No.',
        ],
    },
    {
        'rule_id': 'E013_WARMUP_CONVERGENCE',
        'patterns': (
            re.compile(r'Warmup Convergence', re.IGNORECASE),
            re.compile(r'did not converge[^\n]{0,60}warmup', re.IGNORECASE),
            re.compile(r'maximum number of warmup days', re.IGNORECASE),
        ),
        'title_ar': 'عدم تقارب فترة الإحماء (Warmup Convergence)',
        'title_en': 'Warmup convergence did not reach tolerance',
        'cause_ar': 'لم تستقر درجات الحرارة أو الأحمال خلال عدد أيام الإحماء القصوى، غالباً بسبب تذبذب تحكم HVAC أو أحمال متطرفة أو سعة نظام غير كافية.',
        'cause_en': 'Zone temperatures or loads did not stabilize within the maximum warmup days, often due to HVAC control oscillation or extreme loads.',
        'fix_steps_ar': [
            'افحص نقاط ضبط الثرموستات (Heating < Cooling بفاصل كافٍ) وتأكد من عدم تداخل التدفئة والتبريد في نفس الساعة.',
            'راجع قدرات التكييف (Autosize أو قدرة مناسبة) ويمكن رفع Maximum Number of Warmup Days في عنصر Building عند الحاجة.',
        ],
        'fix_steps_en': [
            'Verify thermostat deadband (heating setpoint strictly below cooling setpoint) to prevent control oscillation.',
            'Check HVAC sizing and schedules; if oscillations are minor, review Maximum Number of Warmup Days in Building.',
        ],
    },
    {
        'rule_id': 'E015_OUT_OF_RANGE_VALUE',
        'patterns': (
            re.compile(r'Expected number (?:greater|less) than', re.IGNORECASE),
            re.compile(r'(?:less than minimum|greater than maximum|out of range)', re.IGNORECASE),
            re.compile(r'U-factor higher than that provided by surface film resistances', re.IGNORECASE),
            re.compile(r'U-Factor[^\n]{0,60}(?:>|greater|maximum|exceeds|out of)', re.IGNORECASE),
        ),
        'title_ar': 'قيمة عددية خارج المدى الفيزيائي المسموح في EnergyPlus',
        'title_en': 'Numeric input value is out of valid EnergyPlus range',
        'cause_ar': 'أحد الحقول العددية (مثل الموصلية أو الامتصاصية أو معامل U للزجاج) يحمل قيمة سالبة أو أكبر من الحد الأقصى الفيزيائي المسموح.',
        'cause_en': 'A numeric property (e.g. conductivity, absorptance, or glazing U-Factor) violates EnergyPlus physical min/max bounds.',
        'fix_steps_ar': [
            'راجع القيمة والحد المسموح المذكورين في رسالة الخطأ (مثلاً: الموصلية > 0، الامتصاصية بين 0 و 0.99999، ومعامل U للزجاج البسيط ≤ 7.0 W/m²K).',
            'تأكد من استخدام الوحدات الدولية SI الصحيحة (W/m·K، W/m²·K، m) دون تحويل خاطئ.',
        ],
        'fix_steps_en': [
            'Check the offending value against the stated valid range (e.g. conductivity > 0, absorptance in (0, 1), SimpleGlazing U-factor within physical limits).',
            'Verify SI units (W/m·K, W/m²·K, m) so no unit-conversion mistake caused the out-of-range value.',
        ],
    },
    {
        'rule_id': 'E016_INVALID_CHOICE_KEY',
        'patterns': (
            re.compile(r'Failed to match against any enum values', re.IGNORECASE),
            re.compile(r'not a valid choice', re.IGNORECASE),
            re.compile(r'invalid key', re.IGNORECASE),
        ),
        'title_ar': 'خيار نصي (Enum/Key) غير مسموح في هذا الحقل',
        'title_en': 'Invalid keyword / choice value for an enumerated field',
        'cause_ar': 'الكلمة المدخلة في هذا الحقل ليست ضمن القائمة المغلقة التي يقبلها EnergyPlus (مثل Surface Type أو Outside Boundary Condition).',
        'cause_en': 'The string entered for this field is not one of the permitted EnergyPlus choice keywords (e.g. Wall/Roof/Floor or Outdoors/Ground/Surface).',
        'fix_steps_ar': [
            'استبدل الكلمة المذكورة بقيمة معتمدة في EnergyPlus (مثلاً: Wall/Roof/Floor/Ceiling أو Outdoors/Ground/Surface/Adiabatic).',
            'راجع القائمة المسموحة للحقل في Energy+.idd عند الحاجة.',
        ],
        'fix_steps_en': [
            'Replace the invalid keyword with a supported EnergyPlus choice (e.g. Wall/Roof/Floor or Outdoors/Ground/Surface/Adiabatic).',
            'Consult Energy+.idd if unsure of the exact spelling of allowed enum values.',
        ],
    },
)


def _match_rule(entry):
    clipped = _clip_for_match(entry['full_message'])
    for rule in RULES:
        if any(pat.search(clipped) for pat in rule['patterns']):
            return rule
    return None


def _build_finding(entry, rule, idf_index):
    obj_type, obj_name, field_name, explicit_line = _extract_entity(entry['full_message'])
    is_blank_rule = rule is not None and rule['rule_id'] == 'E001_BLANK_OR_BAD_NAME'
    idf_line, idf_snippet = find_idf_line(
        idf_index,
        obj_type,
        obj_name,
        explicit_line=explicit_line,
        blank_name=is_blank_rule and not obj_name,
    )
    if rule is None:
        return {
            'rule_id': 'E000_UNKNOWN',
            'known': False,
            'severity': entry['severity'],
            'is_cascade': entry['is_cascade'],
            'err_line': entry['err_line'],
            'object_type': obj_type,
            'object_name': obj_name,
            'field_name': field_name,
            'idf_line': idf_line,
            'idf_snippet': idf_snippet,
            'title_ar': 'لا أعرف هذا الخطأ (غير مصنّف في القواعد الثابتة)',
            'title_en': 'Unknown error (not matched by a deterministic rule)',
            'cause_ar': 'لم تطابق هذه الرسالة أياً من القواعد الثابتة المعتمدة. لا نقوم بالتخمين أو اختراع إصلاح — راجع النص الأصلي أدناه من سجل EnergyPlus.',
            'cause_en': 'This diagnostic did not match any deterministic rule. We do not guess or invent fixes — inspect the verbatim EnergyPlus message below.',
            'fix_steps_ar': [],
            'fix_steps_en': [],
            'raw_message': entry['full_message'],
        }
    return {
        'rule_id': rule['rule_id'],
        'known': True,
        'severity': entry['severity'],
        'is_cascade': entry['is_cascade'],
        'err_line': entry['err_line'],
        'object_type': obj_type,
        'object_name': obj_name,
        'field_name': field_name,
        'idf_line': idf_line,
        'idf_snippet': idf_snippet,
        'title_ar': rule['title_ar'],
        'title_en': rule['title_en'],
        'cause_ar': rule['cause_ar'],
        'cause_en': rule['cause_en'],
        'fix_steps_ar': list(rule['fix_steps_ar']),
        'fix_steps_en': list(rule['fix_steps_en']),
        'raw_message': entry['full_message'],
    }


def explain_err_text(err_text, idf_text='', *, err_filename='eplusout.err', idf_filename=None):
    """Analyze an eplusout.err string (+ optional IDF text) and return ranked root causes."""
    parsed = parse_err_log(err_text)
    entries = parsed['entries']
    counts = parsed['counts']
    is_complete_log = bool(parsed['program_version']) and bool(parsed['completed_successfully'])
    idf_index = _parse_idf_objects(idf_text)

    severe_root = []
    fatal_root = []
    cascade_items = []
    actionable_warnings = []
    unclassified_warnings = []

    seen_keys = set()
    for entry in entries:
        sev = entry['severity']
        if sev in ('severe', 'fatal'):
            # F-03: Check finding caps BEFORE matching/building to keep worst-case runtime O(1) per excess error.
            if entry['is_cascade']:
                if len(cascade_items) >= MAX_FINDINGS:
                    continue
                rule = _match_rule(entry)
                cascade_items.append(_build_finding(entry, rule, idf_index))
                continue
            target_list = severe_root if sev == 'severe' else fatal_root
            if len(target_list) >= MAX_FINDINGS:
                continue
            rule = _match_rule(entry)
            finding = _build_finding(entry, rule, idf_index)
            dedup_key = (finding['rule_id'], finding['object_type'], finding['object_name'], finding['raw_message'][:120])
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            target_list.append(finding)
        elif sev == 'warning':
            if len(actionable_warnings) >= MAX_FINDINGS and len(unclassified_warnings) >= MAX_FINDINGS:
                continue
            rule = _match_rule(entry)
            if rule is not None and rule['rule_id'] in _ACTIONABLE_WARNING_RULES:
                if len(actionable_warnings) >= MAX_FINDINGS:
                    continue
                finding = _build_finding(entry, rule, idf_index)
                dedup_key = (finding['rule_id'], finding['object_type'], finding['object_name'])
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    actionable_warnings.append(finding)
            elif len(unclassified_warnings) < MAX_FINDINGS:
                unclassified_warnings.append({
                    'err_line': entry['err_line'],
                    'raw_message': entry['full_message'],
                })

    if severe_root or fatal_root:
        root_causes = (severe_root + fatal_root)[:MAX_FINDINGS]
        status = 'errors_found'
    elif actionable_warnings:
        root_causes = actionable_warnings[:MAX_FINDINGS]
        status = 'warnings_found'
    elif cascade_items:
        root_causes = [cascade_items[0]]
        cascade_items = cascade_items[1:]
        status = 'errors_found'
    elif not is_complete_log:
        # F-01: Never claim a log is clean unless both EP version header & Completed Successfully exist.
        root_causes = []
        status = 'incomplete_log'
    elif counts['warning'] > 0:
        # F-01: Complete log with 0 Severe/Fatal but N unclassified warnings -> show warnings honestly.
        root_causes = []
        status = 'warnings_unclassified'
    else:
        root_causes = []
        status = 'clean'

    if status == 'clean':
        summary_ar = 'اكتمل تشغيل EnergyPlus بنجاح بدون أخطاء Severe أو Fatal أو تحذيرات.'
        summary_en = 'EnergyPlus completed successfully with 0 Severe, 0 Fatal, and 0 warnings.'
    elif status == 'incomplete_log':
        summary_ar = 'ليس سجل EnergyPlus مكتملاً (ملف فارغ أو مقطوع أو ليس سجل eplusout.err) — لا يمكن الجزم بسلامة المحاكاة.'
        summary_en = 'Not a complete EnergyPlus log (empty, truncated, or non-eplusout.err file) — cannot confirm simulation succeeded.'
    elif status == 'warnings_unclassified':
        w_cnt = counts['warning']
        summary_ar = f'لا توجد أخطاء Severe أو Fatal، لكن توجد {w_cnt} تحذيرات في السجل — راجع نصوصها أدناه.'
        summary_en = f'No Severe or Fatal errors, but {w_cnt} warning(s) were recorded — review them below.'
    elif status == 'warnings_found':
        top = root_causes[0]
        summary_ar = f'لم يتوقف التشغيل بأخطاء Fatal، لكن وُجد تنبيه مهم: [{top["rule_id"]}] {top["title_ar"]}.'
        summary_en = f'No Fatal/Severe errors, but an actionable diagnostic was found: [{top["rule_id"]}] {top["title_en"]}.'
    else:
        top = root_causes[0]
        summary_ar = f'السبب الأصلي المرجّح: [{top["rule_id"]}] {top["title_ar"]}.'
        summary_en = f'Primary root cause: [{top["rule_id"]}] {top["title_en"]}.'

    return {
        'status': status,
        'is_complete_log': is_complete_log,
        'program_version': parsed['program_version'],
        'err_filename': sanitize_diag_filename(err_filename, 'eplusout.err'),
        'idf_filename': sanitize_diag_filename(idf_filename, 'model.idf') if idf_filename else None,
        'counts': counts,
        'root_causes': root_causes,
        'cascade_errors': cascade_items,
        'unclassified_warnings': unclassified_warnings,
        'summary_ar': summary_ar,
        'summary_en': summary_en,
        'deterministic': True,
    }


def explain_err_bytes(err_bytes, idf_bytes=None, *, err_filename='eplusout.err', idf_filename=None):
    err_text = decode_diagnostic_bytes(err_bytes)
    idf_text = decode_diagnostic_bytes(idf_bytes) if idf_bytes is not None else ''
    return explain_err_text(err_text, idf_text, err_filename=err_filename, idf_filename=idf_filename)


def explain_err_file(err_path, idf_path=None):
    ep = Path(err_path)
    if not ep.is_file():
        return None
    err_bytes = ep.read_bytes()[:MAX_DIAGNOSE_BYTES]
    idf_bytes = None
    idf_name = None
    if idf_path is not None and Path(idf_path).is_file():
        idf_bytes = Path(idf_path).read_bytes()[:MAX_DIAGNOSE_BYTES]
        idf_name = Path(idf_path).name
    return explain_err_bytes(err_bytes, idf_bytes, err_filename=ep.name, idf_filename=idf_name)


def summarize_err_file(err_path):
    """Return a concise one-line bilingual-friendly root-cause string for runtime errors, or ''."""
    diag = explain_err_file(err_path)
    if not diag or not diag.get('root_causes'):
        return ''
    top = diag['root_causes'][0]
    ent = f' ({top["object_type"]}: {top["object_name"]})' if (top.get('object_type') or top.get('object_name')) else ''
    return f'[{top["rule_id"]}]{ent} {top["title_en"]} — {top["raw_message"].splitlines()[0][:200]}'

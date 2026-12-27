"""Cross-platform resource sampling and version-agnostic EnergyPlus discovery.

Supports Windows (via WindowsResources) and Linux/macOS containers (via /proc and
cgroup v2 memory readings) using Python's standard library only, plus automatic
discovery of EnergyPlus 24.x, 25.x, or 26.x executables and IDF version adaptation.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import subprocess

from reference_inputs import require
from resource_guard import sha
from windows_runtime import WindowsResources

_VERSION_CACHE = {}


class PosixResources:
    """Linux/POSIX memory and process-tree sampler compatible with resource_guard."""

    def memory(self):
        total = 0
        available = 0
        meminfo = Path('/proc/meminfo')
        if meminfo.is_file():
            for line in meminfo.read_text(encoding='utf-8', errors='ignore').splitlines():
                if line.startswith('MemTotal:'):
                    total = int(line.split()[1]) * 1024
                elif line.startswith('MemAvailable:'):
                    available = int(line.split()[1]) * 1024
        # Respect Docker / Hugging Face Spaces cgroup v2 memory limits when present.
        cg_max = Path('/sys/fs/cgroup/memory.max')
        cg_cur = Path('/sys/fs/cgroup/memory.current')
        if cg_max.is_file() and cg_cur.is_file():
            try:
                raw_max = cg_max.read_text(encoding='utf-8').strip()
                if raw_max != 'max':
                    lim = int(raw_max)
                    cur = int(cg_cur.read_text(encoding='utf-8').strip())
                    if lim > 0 and (total == 0 or lim < total):
                        total = lim
                        available = max(0, lim - cur)
            except Exception:
                pass
        if total <= 0:
            total = 4 * 1024 * 1024 * 1024
            available = 2 * 1024 * 1024 * 1024
        return {'total_bytes': total, 'available_bytes': available}

    def tree_memory(self, root_pid):
        rss_bytes = 0
        sampled = 0
        status_file = Path(f'/proc/{int(root_pid)}/status')
        if status_file.is_file():
            for line in status_file.read_text(encoding='utf-8', errors='ignore').splitlines():
                if line.startswith('VmRSS:'):
                    try:
                        rss_bytes = int(line.split()[1]) * 1024
                        sampled = 1
                    except Exception:
                        pass
                    break
        return {
            'tree_process_count': 1 if sampled else 0,
            'sampled_process_count': sampled,
            'sum_working_set_bytes': rss_bytes,
            'sum_private_bytes': rss_bytes,
        }

    @contextmanager
    def prevent_sleep(self):
        yield


def platform_resources():
    """Return the active OS resource monitor (WindowsResources on NT, PosixResources on Linux/POSIX)."""
    if os.name == 'nt':
        return WindowsResources()
    return PosixResources()


def energyplus_paths(config):
    """Locate the EnergyPlus executable and Energy+.idd across Windows and Linux."""
    exe_names = ('energyplus.exe', 'energyplus') if os.name == 'nt' else ('energyplus', 'energyplus.exe')
    candidates = []
    if config and config.get('energyplus_dir'):
        candidates.append(Path(config['energyplus_dir']))
    if os.environ.get('ENERGYPLUS_DIR'):
        candidates.append(Path(os.environ['ENERGYPLUS_DIR']))
    which_ep = shutil.which('energyplus')
    if which_ep:
        candidates.append(Path(which_ep).resolve().parent)
    if os.name == 'nt':
        for p in sorted(Path('C:/').glob('EnergyPlusV*'), reverse=True):
            candidates.append(p)
    else:
        for base in (Path('/usr/local'), Path('/opt')):
            if base.is_dir():
                for p in sorted(base.glob('EnergyPlus*'), reverse=True):
                    candidates.append(p)

    for folder in candidates:
        for ename in exe_names:
            exe = folder / ename
            idd = folder / 'Energy+.idd'
            if exe.is_file() and idd.is_file():
                return exe, idd

    # Fallback to configured directory so downstream error messages remain clear.
    base = Path((config or {}).get('energyplus_dir', '.'))
    return base / exe_names[0], base / 'Energy+.idd'


def verify_engine_paths(config, identity=None):
    """Resolve (engine, idd) and enforce SHA-256 identity when strict_engine_identity is enabled."""
    engine, idd = energyplus_paths(config)
    require(engine.is_file(), f'EnergyPlus executable not found: {engine}')
    require(idd.is_file(), f'Energy+.idd not found: {idd}')
    if (config or {}).get('strict_engine_identity', True) and identity:
        for name, path in (('engine', engine), ('idd', idd)):
            require(sha(path) == identity[f'{name}_sha256'], f'Installed {name} identity changed.')
    return engine, idd


def detect_energyplus_version(engine_path):
    """Query `energyplus --version` and return (major_minor, full_version), e.g. ('24.1', '24.1.0')."""
    key = str(engine_path)
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    try:
        res = subprocess.run(
            [key, '--version'],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        out = (res.stdout or '') + ' ' + (res.stderr or '')
        m = re.search(r'(\d+\.\d+)(?:\.(\d+))?', out)
        if m:
            mm = m.group(1)
            full = f'{mm}.{m.group(2)}' if m.group(2) is not None else mm
            _VERSION_CACHE[key] = (mm, full)
            return mm, full
    except Exception:
        pass
    return '24.1', '24.1.0'


def adapt_idf_version(idf_text, target_mm):
    """Adapt an IDF Version header to match the installed EnergyPlus major.minor (e.g. 24.1, 25.1, 26.1)."""
    if not target_mm or target_mm == '24.1':
        return idf_text
    return re.sub(
        r'(?im)^(\s*Version\s*,\s*)24\.1(\s*;)',
        rf'\g<1>{target_mm}\g<2>',
        idf_text,
        count=1,
    )

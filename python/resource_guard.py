"""Single-process resource guard preserved from the P01B smoke run."""
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from contextlib import contextmanager

def dump(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=True) + '\n', encoding='utf-8')

def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()

@contextmanager
def project_lock(root, run_dir):
    path = Path(root)/'.cec_simulation.lock'
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise RuntimeError('Project simulation lock exists. Preserve it and review before retrying') from exc
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as handle:
            json.dump({'pid':os.getpid(),'run_dir':str(run_dir)},handle)
        yield
    finally:
        path.unlink()

def error_counts(text):
    return {level.lower() + '_message_markers': len(re.findall(
        r'\*\*\s*' + level + r'\s*\*\*', text, re.IGNORECASE))
            for level in ('Warning', 'Severe', 'Fatal')}

def stop_own_tree(process, diagnostic_dir):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        executable = Path(os.environ.get('SystemRoot', 'C:\\Windows')) / 'System32/taskkill.exe'
        try:
            result = subprocess.run([str(executable), '/PID', str(process.pid), '/T', '/F'],
                                    capture_output=True, text=True, errors='replace', timeout=15, check=False)
            (diagnostic_dir / 'termination.log').write_text(result.stdout + '\n' + result.stderr, encoding='utf-8')
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=15)
    else:
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)

def run_monitored(command, work_dir, output_dir, diagnostic_dir, cfg, resources):
    memory = resources.memory()
    start_limit = int(memory['total_bytes'] * cfg['minimum_start_available_fraction'])
    runtime_limit = int(memory['total_bytes'] * cfg['minimum_runtime_available_fraction'])
    policy = {'system_memory_before': memory, 'start_available_threshold_bytes': start_limit,
              'runtime_available_threshold_bytes': runtime_limit,
              'consecutive_low_samples_to_stop': cfg['low_memory_consecutive_samples'],
              'fixed_4_GiB_limit_used': False, 'parallel_runs': 1}
    dump(diagnostic_dir / 'resource_policy.json', policy)
    if memory['available_bytes'] < start_limit:
        raise RuntimeError('Insufficient currently available memory for the configured adaptive start margin; no simulation started')
    # Automatically adapt IDF Version header when running on EnergyPlus 25.x / 26.x in web/portable mode.
    target_mm = cfg.get('energyplus_version_mm')
    if target_mm and target_mm != '24.1':
        for arg in command:
            if isinstance(arg, str) and arg.lower().endswith('.idf'):
                p_idf = Path(arg)
                if p_idf.is_file():
                    raw_idf = p_idf.read_text(encoding='utf-8', errors='replace')
                    patched = re.sub(r'(?im)^(\s*Version\s*,\s*)24\.1(\s*;)', rf'\g<1>{target_mm}\g<2>', raw_idf, count=1)
                    if patched != raw_idf:
                        p_idf.write_text(patched, encoding='utf-8')
    process, samples, low, reason = None, [], 0, None
    started = time.monotonic()
    try:
        with resources.prevent_sleep():
            with (output_dir / 'engine_stdout.log').open('w', encoding='utf-8') as stdout, (output_dir / 'engine_stderr.log').open('w', encoding='utf-8') as stderr:
                process = subprocess.Popen(command, cwd=str(work_dir), stdout=stdout, stderr=stderr,
                                           shell=False, creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
                dump(diagnostic_dir / 'engine_started.json', {'pid': process.pid, 'command': command})
                print('Running one monitored EnergyPlus process. Keep this window open.', flush=True)
                while process.poll() is None:
                    elapsed = time.monotonic() - started
                    memory = resources.memory()
                    tree = resources.tree_memory(process.pid)
                    record = {'elapsed_seconds': round(elapsed, 3), **memory, **tree}
                    samples.append(record)
                    with (diagnostic_dir / 'memory_samples.jsonl').open('a', encoding='utf-8') as handle:
                        handle.write(json.dumps(record) + '\n')
                    low = low + 1 if memory['available_bytes'] < runtime_limit else 0
                    if low >= cfg['low_memory_consecutive_samples']:
                        reason = 'sustained_low_available_system_memory'
                        break
                    if elapsed > cfg['simulation_timeout_seconds']:
                        reason = 'configured_timeout'
                        break
                    time.sleep(cfg['monitor_interval_seconds'])
                if reason:
                    stop_own_tree(process, diagnostic_dir)
                else:
                    process.wait()
    finally:
        if process is not None and process.poll() is None:
            stop_own_tree(process, diagnostic_dir)
        observed = [row for row in samples if row['sampled_process_count'] > 0]
        summary = {'sample_count': len(samples), 'samples_with_process_memory':len(observed),
                   'elapsed_seconds': round(time.monotonic()-started,3),
                   'stop_reason': reason, 'exit_code': process.returncode if process is not None else None,
                   'sampled_peak_sum_working_set_bytes': max((r['sum_working_set_bytes'] for r in observed), default=None),
                   'sampled_peak_sum_private_bytes': max((r['sum_private_bytes'] for r in observed), default=None),
                   'minimum_available_system_bytes': min((r['available_bytes'] for r in samples), default=None),
                   'memory_note': 'Sampled peaks may miss short spikes; summed working sets can include shared pages.'}
        dump(diagnostic_dir / 'resource_summary.json', summary)
    if reason:
        raise RuntimeError('Simulation stopped: ' + reason + '. Preserve all outputs; do not rerun automatically')
    if process.returncode != 0:
        detail = ''
        try:
            from err_explainer import summarize_err_file
            err_candidate = output_dir / 'eplusout.err'
            if err_candidate.is_file():
                detail = summarize_err_file(err_candidate)
        except Exception:
            detail = ''
        msg = 'EnergyPlus returned exit code ' + str(process.returncode)
        if detail:
            msg += ' — ' + detail
        raise RuntimeError(msg)
    return summary


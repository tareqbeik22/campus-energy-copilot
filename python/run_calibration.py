"""Native hourly-series checks and comparison metrics from P09Q."""

from reference_inputs import require
from run_spatial import REPEAT_DAY_PAIRS, REPEAT_LIMIT_W, comparison, ordered_trace, verify_settings


def verified_loads(path, eio, times, constant, tolerance, window):
    trace, digest = ordered_trace(path, times)
    repeat_error = max(abs(trace[i] - trace[i - 24])
                       for i in range(len(trace) - REPEAT_DAY_PAIRS * 24, len(trace)))
    require(repeat_error <= REPEAT_LIMIT_W, f'Daily recurrence failed in {path.parent.name}/{path.name}.')
    settings = verify_settings(eio, constant, tolerance)
    return trace[-window:], {'trace_sha256': digest, 'daily_recurrence_max_W': repeat_error,
                            'effective_solver_settings': settings}


def errors(target, values):
    stats = comparison(target, values)
    return {'rmse_W': stats['rmse_W'], 'bias_W': stats['mean_bias_W'], 'mae_W': stats['mae_W'],
            'mean_target_W': stats['mean_observed_W'], 'mean_simulated_W': stats['mean_simulated_W']}

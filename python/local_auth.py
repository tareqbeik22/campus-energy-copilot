"""Loopback Host, token and Origin checks from the earlier local interface."""

import hmac


def unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate request key.')
        result[key] = value
    return result


def authorized(headers, host, token, mutation=False):
    if headers.get('Host') != host:
        return False
    try:
        if not hmac.compare_digest(headers.get('X-CEC-Token', ''), token):
            return False
    except (TypeError, ValueError):
        return False
    return not mutation or headers.get('Origin') == f'http://{host}'

"""Read-only eBay usage diagnostics; only allowlisted quota fields leave this module."""
import datetime as dt
import re
from upstream import UpstreamError, failure_metadata

LIMITS_URL = 'https://api.ebay.com/developer/analytics/v1_beta/rate_limit/?api_context=buy&api_name=browse'


def read_limits(client, headers):
    data = client.api(LIMITS_URL, headers)
    rows = []
    for api in data.get('rateLimits', []):
        if not isinstance(api, dict) or api.get('apiName') != 'browse' or api.get('apiContext') != 'buy':
            continue
        for resource in api.get('resources', []):
            if not isinstance(resource, dict):
                continue
            name = resource.get('name', '')
            if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_. -]{1,100}', name):
                continue
            for rate in resource.get('rates', []):
                if not isinstance(rate, dict):
                    continue
                row = {'resource': name}
                for key in ('limit', 'remaining', 'count', 'timeWindow'):
                    value = rate.get(key)
                    if type(value) is int and value >= 0:
                        row[key] = value
                try:
                    reset = dt.datetime.fromisoformat(rate.get('reset', '').replace('Z', '+00:00'))
                    if reset.tzinfo:
                        row['reset'] = reset.isoformat()
                except (ValueError, TypeError, AttributeError):
                    pass
                rows.append(row)
    return rows


def recover_request(client, url, headers, state, sleep):
    """One source recovery after transport retries; no retry of known exhausted quota."""
    try:
        return client.api(url, headers)
    except UpstreamError as exc:
        if exc.kind != 'rate_limit':
            raise
        # Keep diagnostics private alongside the report. Failure to read analytics
        # is not evidence of either available or exhausted Browse quota.
        try:
            limits = read_limits(client, headers)
            state['rate_limits'] = limits
        except Exception as diagnostic:
            limits = []
            state['rate_limit_diagnostic'] = failure_metadata(diagnostic)
        # Only the resource for the failing single-item method is relevant here.
        # Unknown resource names must not be used to assert quota exhaustion.
        method = 'getitembylegacyid' if '/get_item_by_legacy_id?' in url else 'getitem'
        relevant = [r for r in limits if r['resource'].lower() == method]
        exhausted = [r for r in relevant if r.get('remaining') == 0]
        if exhausted:
            raise UpstreamError(429, kind='quota_exhausted',
                                error_ids=exc.error_ids, retry_after=exc.retry_after) from None
        if state.get('rate_limit_recovery_attempts', 0):
            raise
        state['rate_limit_recovery_attempts'] = 1
        delay = exc.retry_after if exc.retry_after is not None else 60
        # Chunk waits so the recovery remains observable to the workflow runtime.
        while delay > 0:
            pause = min(delay, 30)
            sleep(pause)
            delay -= pause
        result = client.api(url, headers)
        state['rate_limit_recovered_requests'] = state.get('rate_limit_recovered_requests', 0) + 1
        return result

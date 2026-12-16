"""Safe upstream failure metadata. Never retain response messages, URLs or credentials."""
from email.utils import parsedate_to_datetime
import json
import math
import re
import time


def header(headers, name):
    return next((str(v) for k,v in headers.items() if k.lower() == name.lower()), '')


def retry_seconds(headers, now=None):
    now = time.time() if now is None else now
    value = header(headers, 'retry-after')
    if value:
        try:
            seconds = float(value)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(value).timestamp() - now
            except (ValueError, TypeError, OverflowError):
                return None
    else:
        value = header(headers, 'x-ratelimit-reset')
        try:
            seconds = float(value)
            if seconds > 1_000_000_000:
                seconds -= now
        except ValueError:
            return None
    return max(0, seconds) if math.isfinite(seconds) else None


class UpstreamError(RuntimeError):
    def __init__(self, status, *, kind=None, error_ids=(), retry_after=None):
        super().__init__('HTTP ' + str(status))
        self.status = status
        self.kind = kind or ({401:'authentication',403:'access_denied',429:'rate_limit',
                              432:'plan_limit',433:'spending_limit'}.get(status,
                              'temporary' if status in (408,500,502,503,504) else 'http_error'))
        self.error_ids = tuple(error_ids)
        self.retry_after = retry_after

    def public(self):
        return {'status':self.status, 'kind':self.kind,
                **({'error_ids':list(self.error_ids)} if self.error_ids else {}),
                **({'retry_after_seconds':self.retry_after} if self.retry_after is not None else {})}


def http_error(status, headers, body, host):
    try:
        payload = json.loads(body)
    except (ValueError, TypeError, UnicodeError):
        payload = {}
    errors = payload.get('errors', []) if isinstance(payload,dict) else []
    ids = tuple(dict.fromkeys(e['errorId'] for e in errors if isinstance(e,dict)
                             and type(e.get('errorId')) is int and 0 < e['errorId'] < 1_000_000)) if isinstance(errors,list) else ()
    # Message text is inspected only to categorize an error, never returned or logged.
    text = json.dumps(payload, ensure_ascii=False) if isinstance(payload,dict) else ''
    kind = None
    if status == 429:
        if re.search(r'(?:monthly|daily|subscription|plan).{0,100}(?:quota|limit).{0,80}(?:exceed|exhaust|reach)|'
                     r'(?:exceed|exhaust|reach).{0,100}(?:monthly|daily|subscription|plan).{0,50}(?:quota|limit)', text, re.I):
            kind = 'quota_exhausted'
        elif host.endswith('.rapidapi.com') and header(headers,'x-ratelimit-requests-remaining') == '0' and header(headers,'x-ratelimit-remaining') != '0':
            kind = 'quota_exhausted'
    if host == 'api.ebay.com' and status in (400,404) and any(i in (11001,11003) for i in ids):
        kind = 'item_not_found'
    return UpstreamError(status,kind=kind,error_ids=ids,retry_after=retry_seconds(headers))


def failure_metadata(exc):
    if isinstance(exc, UpstreamError):
        return exc.public()
    match = re.fullmatch(r'HTTP (\d{3})',str(exc))
    return UpstreamError(int(match[1])).public() if match else {'kind':'unavailable'}


def failure_hint(exc):
    kind = failure_metadata(exc)['kind']
    return {'plan_limit':'服务商套餐或密钥额度已耗尽，需检查服务商账户，重试不能解除',
            'spending_limit':'服务商付费支出上限已达到，需在服务商账户处理',
            'quota_exhausted':'服务商调用额度已耗尽，需等待重置或调整套餐',
            'rate_limit':'服务商仍在限流，已保留未核验范围',
            'authentication':'服务商授权无效或过期，需更新授权',
            'access_denied':'服务商拒绝访问，需核对接口权限',
            'temporary':'服务商暂时异常，短暂重试后仍未恢复'}.get(kind,'来源未完成，请查看覆盖记录')

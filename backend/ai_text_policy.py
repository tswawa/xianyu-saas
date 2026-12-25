"""Budgets and narrowly scoped compatibility fixes for internal text generation."""
from __future__ import annotations

import json
import re

from ai_provider_adapters import TEXT_MAX_TOKENS

PROBE_TOKENS = 4_096
GENERATION_TOKENS = 8_192
TEXT_TIMEOUT = 40.0  # The Worker's internal HTTP client stops waiting after 45 s.
MIN_RETRY_TIME = 5.0


def customer_payload(provider, model, messages, *, probe=False, max_tokens=GENERATION_TOKENS):
    tokens = PROBE_TOKENS if probe else max(1, min(int(max_tokens), TEXT_MAX_TOKENS))
    payload = {'messages': messages, 'max_tokens': tokens, 'temperature': 0 if probe else 0.2}
    if provider == 'openai_chat_completions' and model.lower() in {'deepseek-v4-flash', 'deepseek-v4-pro'}:
        payload['thinking'] = {'type': 'disabled'}
    return payload


def probe_payload(provider, model):
    return customer_payload(provider, model, [
        {'role': 'system', 'content': 'Return only OK.'},
        {'role': 'user', 'content': 'Connection test.'},
    ], probe=True)


def _error_fields(body):
    # Use only structured parameter errors. Do not log, cache or return their text.
    if isinstance(body, (str, bytes)):
        if len(body) > 65_536:
            return '', '', ''
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            return '', '', ''
    if not isinstance(body, dict):
        return '', '', ''
    error = body.get('error', body)
    if isinstance(error, str):
        return '', '', error[:2048].lower()
    if not isinstance(error, dict):
        return '', '', ''
    return tuple(value[:2048].lower() if isinstance(value := error.get(k), str) else ''
                 for k in ('param', 'code', 'message'))


def parameter_correction(provider, payload, body):
    """Return a safer request only for a specific HTTP 400/422 parameter rejection."""
    param, code, message = _error_fields(body)
    if code in {'content_filter', 'content_policy_violation', 'insufficient_quota', 'invalid_api_key'}:
        return None
    unsupported = code in {'unsupported_parameter', 'unsupported_value'} or re.search(
        r'not supported|unsupported|does not support|only the default|unrecognized|unknown parameter|不支持', message)
    candidate = dict(payload)
    if unsupported:
        if (provider == 'openai_chat_completions' and 'max_tokens' in payload
                and (param == 'max_tokens' or 'max_tokens' in message)
                and ('max_completion_tokens' in message or code == 'unsupported_parameter')):
            candidate['max_completion_tokens'] = candidate.pop('max_tokens')
            candidate.pop('temperature', None)
            return candidate
        for key in ('temperature', 'thinking'):
            if key in payload and (param == key or re.search(rf'\b{key}\b', message)):
                candidate.pop(key)
                return candidate
        return None

    # Never infer a limit from an arbitrary number in the provider response.
    output_field = re.search(r'\b(?:max_(?:completion_|output_)?tokens|maxoutputtokens|num_predict)\b',
                             param + ' ' + message)
    context_error = code == 'context_length_exceeded' or 'maximum context length' in message
    if not context_error and not (output_field and re.search(
            r'too (?:large|high|many)|exceed|at most|less than|maximum|must be (?:<=|between)|supports? (?:up to|at most)|超出|超过|上限', message)):
        return None
    key = 'max_completion_tokens' if 'max_completion_tokens' in payload else 'max_tokens'
    current = payload.get(key)
    if type(current) is not int or current <= 1:
        return None
    limit = re.search(r'(?:at most|up to|maximum (?:of |is )?|must be <=|less than or equal to|上限为)\s*(\d{1,6})\b', message)
    reduced = int(limit[1]) if limit and not context_error else min(4096, current // 2)
    if not 0 < reduced < current:
        return None
    candidate[key] = reduced
    return candidate

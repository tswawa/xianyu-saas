"""Attempt official Passport renewal at most once a day on the existing worker task."""

import math
import time

DOCUMENT_URL = "https://www.goofish.com/"
RENEW_URL = "https://passport.goofish.com/newlogin/silentHasLogin.do"
MIN_ATTEMPT_INTERVAL = 24 * 60 * 60
FIRST_ATTEMPT_DELAY = 20 * 60 * 60


def timestamp(value):
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    return result if math.isfinite(result) and result > 0 else 0.0


class PassportRenewal:
    def __init__(self, storage, clock=None):
        self.storage = storage
        self.clock = clock or time.time

    def attempt(self, api, *, recovery=False):
        now = self.clock()
        with api._session_lock:
            havana = timestamp(api.cookie_value_for_url("havana_lgc_exp", DOCUMENT_URL, visible=True)) / 1000
            cookie3 = timestamp(api.cookie_value_for_url("cookie3_bak_exp", DOCUMENT_URL, visible=True)) / 1000
            if max(havana, cookie3) <= now:
                return "no_long_login"
            state = self.storage.load_renewal_state()
            last_attempt = timestamp(state.get("last_attempt_at"))
            fatigue = timestamp(api.cookie_value_for_url("sdkSilent", DOCUMENT_URL, visible=True)) / 1000
            earliest = max(last_attempt + MIN_ATTEMPT_INTERVAL if last_attempt else 0, fatigue)
            if not recovery and not last_attempt:
                earliest = max(earliest, self.storage.authorized_at + FIRST_ATTEMPT_DELAY)
            if now < earliest:
                return "cooldown"
            self.storage.save_renewal_state({
                "last_attempt_at": now, "next_attempt_at": now + MIN_ATTEMPT_INTERVAL,
                "result": "started",
            })
            query = {
                "documentReferer": DOCUMENT_URL, "appName": "xianyu",
                "appEntrance": "xianyu_sdkSilent", "fromSite": "0",
            }
            if havana > now:
                query["ltl"] = "true"
            else:
                query.update({"skipSessionFilter": "true", "c2r": "true"})
            try:
                response, payload = api._post_json(
                    RENEW_URL, params=query, data=b"", allow_redirects=False,
                    headers={"Origin": DOCUMENT_URL.rstrip("/"), "Referer": DOCUMENT_URL},
                )
            except (OSError, RuntimeError, ValueError, TypeError) as error:
                result = getattr(error, "code", "request_failed")
                if result not in {"risk_control", "verification_required", "account_restricted"}:
                    result = "request_failed"
                self.storage.save_renewal_state({
                    "last_attempt_at": now, "next_attempt_at": now + MIN_ATTEMPT_INTERVAL,
                    "result": result,
                })
                return result
            content = payload.get("content")
            nested = payload.get("data")
            if isinstance(nested, dict) and nested.get("content"):
                content = nested["content"]
            data = content.get("data") if isinstance(content, dict) else None
            data = data if isinstance(data, dict) else {}
            result = "not_confirmed"
            if data.get("iframeRedirect") is True:
                result = "verification_required"
            elif (
                200 <= response.status_code < 300 and data.get("processFinished") is True
                and type(data.get("resultCode")) is int and data["resultCode"] == 100
            ):
                result = "renewed"
            else:
                code = api._response_error_code(payload, response.status_code)
                if code in {"risk_control", "verification_required", "account_restricted"}:
                    result = code
            fatigue = timestamp(api.cookie_value_for_url("sdkSilent", DOCUMENT_URL, visible=True)) / 1000
            self.storage.save_renewal_state({
                "last_attempt_at": now, "next_attempt_at": max(now + MIN_ATTEMPT_INTERVAL, fatigue),
                "result": result,
            })
            return result

"""Validate the official keep-login confirmation returned by QR polling."""

import json
import re
from urllib.parse import parse_qs, urlsplit

TOKEN = re.compile(r"^[\x21-\x7e]{8,4096}$")


def login_form_data(html):
    if not isinstance(html, str) or len(html.encode()) > 256 * 1024:
        raise ValueError("invalid official login page")
    assignment = re.search(r"window\.viewData\s*=\s*", html)
    if assignment is None:
        raise ValueError("official login page has no form data")
    try:
        view, _end = json.JSONDecoder().raw_decode(html[assignment.end():])
    except (ValueError, TypeError):
        raise ValueError("invalid official login form") from None
    values = view.get("loginFormData") if isinstance(view, dict) else None
    if not isinstance(values, dict) or not 1 <= len(values) <= 64:
        raise ValueError("invalid official login form")
    form = {}
    for name, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name):
            raise ValueError("invalid official login field")
        if type(value) is bool:
            text = "true" if value else "false"
        elif type(value) is int or isinstance(value, str):
            text = str(value)
        else:
            raise ValueError("unsupported official login field")
        if len(text) > 8192 or any(character in text for character in "\r\n"):
            raise ValueError("invalid official login field")
        form[name] = text
    if form.get("appName") != "xianyu" or form.get("fromSite") != "77":
        raise ValueError("unexpected official login application")
    form["umidTag"] = "SERVER"
    return form


def response_summary(payload, cookies):
    content = payload.get("content") if isinstance(payload, dict) else None
    data = content.get("data") if isinstance(content, dict) else None
    data = data if isinstance(data, dict) else {}
    summary = {"field_names": sorted(data)[:64]}
    for key in ["qrCodeStatus", "dialogAction"]:
        value = data.get(key)
        if isinstance(value, str):
            summary[key] = value if re.fullmatch(r"[A-Za-z_]{1,48}", value) else "other"
    for key in ["iframeRedirect", "redirect", "parentRedirect", "processFinished", "isCheckCodeShowed"]:
        if type(data.get(key)) is bool:
            summary[key] = data[key]
    if isinstance(content, dict) and type(content.get("success")) is bool:
        summary["content_success"] = content["success"]
    if isinstance(payload, dict) and type(payload.get("hasError")) is bool:
        summary["has_error"] = payload["hasError"]
    title = data.get("titleMsg")
    if isinstance(title, str):
        if any(word in title for word in ["验证", "captcha", "CAPTCHA"]):
            summary["message_category"] = "verification"
        elif "过期" in title or "失效" in title:
            summary["message_category"] = "expired"
        elif "确认" in title:
            summary["message_category"] = "confirmation"
    feedback = data.get("feedbackPayload")
    if isinstance(feedback, dict):
        summary["feedback_fields"] = sorted(feedback)[:32]
    summary["long_cookie_names"] = sorted({cookie.name for cookie in cookies if cookie.name in {
        "havana_lgc2_77", "_hvn_lgc_", "havana_lgc_exp", "cookie3_bak_exp",
    }})
    return summary


def keep_login_token(data):
    action = data.get("dialogAction")
    if action not in {"keepLoginConfirm", "keepLoginConfirmDialog", "keepLoginSilentNoticeDialog"}:
        return ""
    feedback = data.get("feedbackPayload")
    links = feedback.get("dynamicUrl") if isinstance(feedback, dict) else None
    value = links.get("dialogConfirmLoginUrl") if isinstance(links, dict) else None
    if value is None and action == "keepLoginSilentNoticeDialog":
        return ""
    if not isinstance(value, str) or not 1 <= len(value) <= 8192:
        raise ValueError("invalid keep-login confirmation")
    try:
        url = urlsplit(value)
        query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        valid = (
            url.scheme == "https" and url.hostname == "passport.goofish.com"
            and url.path == "/login_token/login.do" and url.port in (None, 443)
            and url.username is None and url.password is None and not url.fragment
            and set(query) == {"token", "confirm", "subFlow", "nextCode", "bizScene"}
            and all(len(values) == 1 for values in query.values())
            and query["confirm"] == ["true"]
            and query["subFlow"] == ["DIALOG_CHECK_LOGIN_RPC"]
            and query["nextCode"] == ["0018"] and query["bizScene"] == ["qrcode"]
        )
    except ValueError:
        raise ValueError("invalid keep-login confirmation") from None
    token = query.get("token", [""])[0]
    if not valid or not TOKEN.fullmatch(token) or any(char in token for char in "\r\n;"):
        raise ValueError("invalid keep-login confirmation")
    return token

"""Follow official browser login results without confusing navigation with failed authorization."""

from urllib.parse import urlsplit, urljoin

LONG_COOKIE_NAMES = frozenset({"havana_lgc2_77", "_hvn_lgc_", "havana_lgc_exp", "cookie3_bak_exp"})


def redirect_summary(data):
    result = {}
    for flag, name in [("iframeRedirect", "iframeRedirectUrl"), ("redirect", "redirectUrl"),
                       ("parentRedirect", "parentRedirectUrl")]:
        if data.get(flag) is not True:
            continue
        value = data.get(name)
        if not isinstance(value, str):
            continue
        parsed = urlsplit(urljoin("https://passport.goofish.com/", value))
        # Never record query strings or URL fragments containing one-time secrets.
        result[flag] = {"host": parsed.hostname, "path": parsed.path[:160]}
    return result


def requires_navigation(data):
    return any(data.get(flag) is True for flag in ["iframeRedirect", "redirect", "parentRedirect"])


def keep_login_action(data):
    if data.get("dialogAction") not in {
        "keepLoginConfirm", "keepLoginConfirmDialog", "keepLoginSilentNoticeDialog",
    }:
        return False
    feedback = data.get("feedbackPayload")
    links = feedback.get("dynamicUrl") if isinstance(feedback, dict) else None
    return isinstance(links, dict) and all(isinstance(links.get(name), str) for name in [
        "dialogConfirmLoginUrl", "dialogRefuseLoginUrl",
    ])


def completed_result(data):
    return not requires_navigation(data) and data.get("processFinished") is True and data.get("resultCode") == 100

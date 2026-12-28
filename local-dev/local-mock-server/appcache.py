"""Mark mock_values.json businesses as managed via DBM's own API.

Calls POST /apis/configuration/db_admin/manage_biz/ with admin cookies so DBM
itself writes db_meta_appcache (and AppOperate), instead of the mock touching
DBM's MySQL tables directly.
"""
import logging
import os
import time
from typing import Dict

import requests

log = logging.getLogger("dbm-mock")

_last_attempt = 0.0
_synced = False


def _admin_cookies() -> Dict[str, str]:
    return {
        "bk_app_code": os.getenv("MOCK_APP_ID", "bk-dbm"),
        "bk_app_secret": os.getenv("MOCK_APP_TOKEN", "mock-token-1234567890"),
    }


def _base_url() -> str:
    return os.getenv("MOCK_DBM_API_URL", "http://dbm-web:8000").rstrip("/")


def _csrf_token(cookies: Dict[str, str]) -> str:
    """Fetch a CSRF cookie from a logged-in GET before the POST."""
    try:
        resp = requests.get(
            f"{_base_url()}/apis/cmdb/list_bizs/",
            cookies=cookies,
            timeout=5,
            allow_redirects=False,
        )
        if resp.status_code == 200:
            return resp.cookies.get("dbm_csrftoken", "")
    except requests.RequestException as exc:
        log.debug("CSRF bootstrap failed: %s", exc)
    return ""


def sync_app_cache(values: Dict, force: bool = False) -> bool:
    """Idempotently call manage_biz for each business in mock_values.json.

    Safe to call before dbm-web is up: failures are logged and retried on a
    later CC request (throttled to once every 3 seconds).
    """
    global _last_attempt, _synced
    if os.getenv("MOCK_SYNC_APPCACHE", "true").lower() in ("0", "false", "no"):
        return False
    businesses = values.get("businesses") or []
    if not businesses:
        return False
    if _synced and not force:
        return True
    now = time.monotonic()
    if not force and now - _last_attempt < 3:
        return False
    _last_attempt = now

    cookies = _admin_cookies()
    csrf = _csrf_token(cookies)
    headers = {"X-CSRFToken": csrf} if csrf else {}
    url = f"{_base_url()}/apis/configuration/db_admin/manage_biz/"

    for biz in businesses:
        biz_id = biz["bk_biz_id"]
        try:
            resp = requests.post(
                url,
                json={"bk_biz_id": int(biz_id)},
                cookies=cookies,
                headers=headers,
                timeout=5,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            log.warning("manage_biz request failed for %s: %s", biz_id, exc)
            return False
        try:
            body = resp.json()
        except ValueError:
            log.warning("manage_biz non-JSON for %s: status=%s", biz_id, resp.status_code)
            return False
        if resp.status_code != 200 or body.get("result") is False:
            log.warning("manage_biz rejected for %s: status=%s body=%s", biz_id, resp.status_code, body)
            return False

    _synced = True
    log.info("AppCache synced via manage_biz API: %d businesses", len(businesses))
    return True

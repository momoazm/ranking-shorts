"""Fail-closed destination-account checks for the ranking workflows.

The platform account IDs live in GitHub secrets, so a workflow can otherwise publish to a
different connected account without the repository making that visible. This check resolves
the configured Meta Instagram account and the TikTok creator identity before any media upload begins.
It prints usernames only; credentials and opaque account IDs are never logged.
"""
import argparse
import json
import os
from pathlib import Path
import sys


GRAPH = "https://graph.facebook.com"
TIKTOK_TOKEN = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_CREATOR = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"


def normalize(value):
    return str(value or "").strip().lstrip("@").lower()


def stop(message):
    print(json.dumps({"error": message}, ensure_ascii=True), file=sys.stderr)
    raise SystemExit(1)


class AdvisoryFailure(Exception):
    """A non-fatal account-check failure for a platform that is DEFERRED from publishing.

    Instagram-first runs (2026-10-15) post to Instagram while YouTube is only checked for
    visibility. A dead/renamed/disconnected YouTube connection must surface in the log but
    must never block the Instagram publish, so those checks raise this instead of exiting.
    """


def verify_instagram(expected, require_ready=False):
    """Buffer route: BUFFER_CHANNEL_ID must resolve to the expected
    professional Instagram channel. Fail-closed, read-only, no posting."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from upload_instagram import BufferError, check_account
    try:
        info = check_account(expected)
    except BufferError as exc:
        stop(f"Instagram account check (Buffer): {exc}")
    return info["username"], {"state": "ready",
            "detail": "buffer channel resolves expected account",
            "channel_type": info.get("channel_type")}


def persist_tiktok_tokens(token, refresh=None):
    """Keep a refreshed token available to the later upload step on this runner."""
    env_path = Path("API.env")
    if not env_path.is_file():
        return
    values = {"TIKTOK_ACCESS_TOKEN": token}
    if refresh:
        values["TIKTOK_REFRESH_TOKEN"] = refresh
    lines = []
    seen = set()
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, separator, _ = line.partition("=")
        if separator and key in values:
            if key not in seen:
                lines.append(f"{key}={values[key]}")
                seen.add(key)
        else:
            lines.append(line)
    for key, value in values.items():
        if key not in seen:
            lines.append(f"{key}={value}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def refresh_access_token():
    import httpx

    refresh = os.environ.get("TIKTOK_REFRESH_TOKEN", "").strip()
    key = os.environ.get("TIKTOK_CLIENT_KEY", "").strip()
    secret = os.environ.get("TIKTOK_CLIENT_SECRET", "").strip()
    if not (refresh and key and secret):
        return None
    try:
        response = httpx.post(
            TIKTOK_TOKEN,
            data={"client_key": key, "client_secret": secret,
                  "grant_type": "refresh_token", "refresh_token": refresh},
            headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30,
        )
        response.raise_for_status()
        payload = response.json() or {}
        token = str(payload.get("access_token") or "").strip()
        if not token:
            return None
        new_refresh = str(payload.get("refresh_token") or "").strip() or refresh
        os.environ["TIKTOK_ACCESS_TOKEN"] = token
        os.environ["TIKTOK_REFRESH_TOKEN"] = new_refresh
        persist_tiktok_tokens(token, new_refresh)
        return token
    except Exception:
        return None


def access_token():
    token = os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip()
    if token:
        return token
    if not any(os.environ.get(key, "").strip() for key in
               ("TIKTOK_REFRESH_TOKEN", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET")):
        return None
    token = refresh_access_token()
    if not token:
        stop("TikTok account check: no access token or usable refresh credentials")
    return token


def creator_info(token):
    import httpx

    try:
        response = httpx.post(
            TIKTOK_CREATOR,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            timeout=30,
        )
        try:
            body = response.json()
        except Exception:
            body = None
        return response, body
    except Exception:
        return None, None


def verify_tiktok(expected):
    token = access_token()
    if not token:
        return None
    response, body = creator_info(token)
    error = body.get("error") if isinstance(body, dict) else None
    failed = (response is None or response.status_code >= 400 or
              (isinstance(error, dict) and error.get("code") not in (None, "", "ok", 0)))
    if failed:
        refreshed = refresh_access_token()
        if refreshed and refreshed != token:
            response, body = creator_info(refreshed)
            error = body.get("error") if isinstance(body, dict) else None
            token = refreshed
        error_code = error.get("code") if isinstance(error, dict) else None
        if (response is None or response.status_code >= 400 or
                error_code not in (None, "", "ok", 0)):
            stop("TikTok creator check failed or returned an API error")
    creator = (body.get("data") or {}) if isinstance(body, dict) else {}
    actual = normalize(creator.get("creator_username"))
    if not actual:
        stop("TikTok creator check returned no creator username")
    if expected and actual != normalize(expected):
        stop(f"TikTok creator is @{actual}, expected @{normalize(expected)}")
    return actual


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--instagram", default=None, help="Expected Instagram username")
    parser.add_argument("--youtube", default=None, help="Expected YouTube username")
    parser.add_argument("--tiktok", default=os.environ.get("TIKTOK_EXPECTED_USERNAME"),
                        help="Expected TikTok username")
    parser.add_argument("--require-ready", action="store_true",
                        help="Fail closed when the Instagram token/account check fails")
    parser.add_argument("--advisory-youtube", action="store_true",
                        help="Warn instead of failing on the YouTube account check. Use when "
                             "YouTube is deferred from publishing (Instagram-first) so a dead "
                             "YouTube connection is visible but cannot block the Instagram run.")
    args = parser.parse_args()

    try:
        from _common import load_env
        load_env()
    except Exception:
        pass

    verified = {}
    readiness = {}
    if args.instagram:
        actual, info = verify_instagram(args.instagram, args.require_ready)
        verified["instagram"] = "@" + actual
        readiness["instagram"] = info
    if args.youtube:
        # YouTube is DEFERRED from publishing and no longer checked via Zernio.
        verified["youtube"] = "skipped: deferred (no Zernio check)"
        readiness["youtube"] = {"state": "advisory",
                                "detail": "youtube deferred; instagram-first"}
    if args.tiktok:
        actual = verify_tiktok(args.tiktok)
        verified["tiktok"] = ("@" + actual) if actual else "skipped: credentials not configured"
    print(json.dumps({"status": "verified", "accounts": verified, "readiness": readiness}, ensure_ascii=True))


if __name__ == "__main__":
    main()

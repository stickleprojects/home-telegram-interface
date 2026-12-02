"""GitHub OAuth device flow (client id only, no scopes) and the identity check.

The access token is used once, to read GET /user, and then dropped. It is never stored or logged.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


class GitHubError(Exception):
    pass


def _request(url: str, data: dict | None = None, token: str | None = None) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "claude-tg"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise GitHubError(f"HTTP {e.code} from GitHub") from None
    except Exception as e:  # noqa: BLE001
        raise GitHubError(type(e).__name__) from None


class GitHub:
    def start_device_flow(self, client_id: str) -> dict:
        d = _request("https://github.com/login/device/code", {"client_id": client_id, "scope": ""})
        if "device_code" not in d:
            raise GitHubError(d.get("error", "no device code"))
        return d

    def poll_token(self, client_id: str, device_code: str) -> tuple[str, str | None]:
        """Return (status, token). Status: ok, authorization_pending, slow_down, expired_token,
        access_denied, or another error code."""
        d = _request(
            "https://github.com/login/oauth/access_token",
            {
                "client_id": client_id,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
        if d.get("access_token"):
            return "ok", d["access_token"]
        return d.get("error", "unknown_error"), None

    def get_user(self, token: str) -> dict:
        return _request("https://api.github.com/user", token=token)


def is_owner(user: dict, owner_id: int) -> bool:
    """The account counts only if its numeric id matches (logins can be renamed or reused)."""
    uid = user.get("id")
    return isinstance(uid, int) and not isinstance(uid, bool) and uid == int(owner_id) and owner_id > 0


def user_id(username: str) -> int | None:
    """A GitHub account's numeric id, from its public profile."""
    try:
        d = _request(f"https://api.github.com/users/{urllib.parse.quote(username)}")
    except GitHubError:
        return None
    uid = d.get("id")
    return uid if isinstance(uid, int) else None


def check_client_id(client_id: str) -> str:
    """Ask GitHub for a device code with this client id. Returns "ok", or GitHub's error code
    (e.g. "device_flow_disabled", "incorrect_client_credentials"). The code is never shown or used,
    and simply expires."""
    try:
        d = _request("https://github.com/login/device/code", {"client_id": client_id, "scope": ""})
    except GitHubError as e:
        return str(e)
    return "ok" if "device_code" in d else d.get("error", "unknown_error")

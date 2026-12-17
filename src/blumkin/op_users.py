"""Manage 1Password users through the OAuth Users API (issue #958).

The Users API lets an OAuth app list people in a 1Password Business or Enterprise account and
suspend or reactivate them. The rules behind every choice here:

- The OAuth client id and secret are secrets. They come from the environment
  (``OP_USERS_CLIENT_ID`` and ``OP_USERS_CLIENT_SECRET``) or the OS keychain, which a person
  fills with a hidden prompt (``onepassword users set-credentials``). They are never an argument,
  never in ``config.toml``, never printed, never in ``--json`` and never in an error: every error
  text is a fixed string (nothing the server or the keychain says is repeated), and any text
  from the API that is shown is made printable first.
- The 15-minute access token is held in memory for the life of the process and never written.
- ``list`` and ``get`` only read. ``suspend`` and ``reactivate`` change a real person's access,
  so they are for a person at a terminal: the user is resolved and checked first (so nobody
  confirms for nothing), then the person types the user's email to confirm. There is no flag an
  agent could pass to skip that.
- The base URL must be one of 1Password's own regional hosts over https, so the client secret is
  never sent anywhere else.

Network calls have a 30 second timeout. Reads and the token request retry transient failures a
few times; a suspend or reactivate is retried only after a ``429`` (the request was not
processed) and never after a timeout or a server error, where it may already have been applied.
"""

from __future__ import annotations

import base64
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from blumkin import app_secrets, dialog
from blumkin.config import BlumkinConfig
from blumkin.dialog import Row
from blumkin.op_secrets import (
    KIND_ABORTED,
    KIND_AUTH,
    KIND_FAILED,
    KIND_NOT_FOUND,
    KIND_USAGE,
    SecretError,
    Tty,
    integration_version,
    is_email,
)
from blumkin.secret_store import SecretWriteError
from blumkin.version import build_version

ACTION_REACTIVATE = "reactivate"
ACTION_SUSPEND = "suspend"
ALLOWED_HOSTS = frozenset(
    {"api.1password.ca", "api.1password.com", "api.1password.eu", "api.ent.1password.com"}
)
BASE_URL_DEFAULT = "https://api.1password.com"
CONNECT_TIMEOUT_SECONDS = 10.0
ENV_CLIENT_ID = "OP_USERS_CLIENT_ID"
ENV_CLIENT_SECRET = "OP_USERS_CLIENT_SECRET"
KEYCHAIN_CLIENT_ID = "onepassword_users_client_id"
KEYCHAIN_CLIENT_SECRET = "onepassword_users_client_secret"
MAX_ATTEMPTS = 3
MAX_PAGES = 200
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_RETRY_AFTER_SECONDS = 30.0
PAGE_SIZE = 1000
REQUEST_TIMEOUT_SECONDS = 30.0
SCOPES = {
    ACTION_REACTIVATE: "users.reactivate",
    ACTION_SUSPEND: "users.suspend",
    "view": "users.view",
}
STATE_ACTIVE = "ACTIVE"
STATE_SUSPENDED = "SUSPENDED"
STATE_UNSPECIFIED = "UNSPECIFIED"
TOTAL_BUDGET_SECONDS = 150.0


@dataclass(frozen=True, slots=True)
class Credentials:
    """The OAuth app's client id and secret; the text of both stays out of every repr."""

    client_id: str
    client_secret: str

    def __repr__(self) -> str:
        return "Credentials(<hidden>)"


@dataclass(frozen=True, slots=True)
class User:
    """A person in the account, as the API describes them (no secret in any field)."""

    create_time: str
    display_name: str
    email: str
    id: str
    state: str


class UsersClient:
    """A small client for the Users API: one token in memory, bounded retries, scrubbed errors."""

    def __init__(
        self,
        base_url: str,
        account_id: str,
        credentials: Credentials,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._account_id = account_id
        self._base_url = base_url
        self._credentials = credentials
        self._expires_at = 0.0
        self._http = httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            transport=transport,
        )
        self._monotonic = monotonic
        self._sleep = sleep
        self._token: str | None = None
        self._user_agent = f"blumkin/{integration_version(build_version())}"

    def __repr__(self) -> str:
        return "UsersClient(<credentials hidden>)"

    def change_state(self, user_id: str, action: str) -> User:
        """Suspend or reactivate one user; returns the user as the API now describes them."""
        _check_user_id(user_id)
        body = self._send(
            "POST", f"{self._users_path()}/{quote(user_id, safe='')}:{action}", scope=action
        )
        return _user_from(body)

    def close(self) -> None:
        self._http.close()

    def get_user(self, user_id: str) -> User:
        _check_user_id(user_id)
        return _user_from(
            self._send("GET", f"{self._users_path()}/{quote(user_id, safe='')}", scope="view")
        )

    def list_users(self) -> list[User]:
        """Every user, following the page tokens (bounded)."""
        seen: set[str] = set()
        users: list[User] = []
        token = ""
        for _ in range(MAX_PAGES):
            params = {"page_token": token} if token else {"max_page_size": str(PAGE_SIZE)}
            body = self._send("GET", self._users_path(), params=params, scope="view")
            results = body.get("results", [])
            if not isinstance(results, list):
                raise _unreadable()
            for item in results:
                user = _user_from(item)
                # Users can shift between pages while paging: one id is one user.
                if not user.id or user.id not in seen:
                    seen.add(user.id)
                    users.append(user)
            next_token = body.get("next_page_token", "")
            if not isinstance(next_token, str):
                raise _unreadable()
            if not next_token:
                return users
            token = next_token
        raise SecretError(
            KIND_FAILED,
            "The account has more users than this command will read in one go.",
            hint="Use `onepassword users get <email-or-id>` for one person.",
        )

    def _auth_header(self) -> str:
        pair = f"{self._credentials.client_id}:{self._credentials.client_secret}"
        return "Basic " + base64.b64encode(pair.encode()).decode()

    def _error(self, response: httpx.Response, *, scope: str, token: bool = False) -> SecretError:
        status = response.status_code
        code = _error_code(response)
        detail = f" (code {code})" if code else ""
        if status == 401 or (token and status in (400, 401)):
            return SecretError(
                KIND_AUTH,
                "1Password rejected the OAuth client id and secret." + detail,
                hint=(
                    "Check the OAuth app still exists and is not revoked, and store the "
                    "credentials again with `blumkin onepassword users set-credentials` "
                    f"(or set {ENV_CLIENT_ID} and {ENV_CLIENT_SECRET})."
                ),
            )
        if status == 403:
            needed = SCOPES.get(scope, "users.view")
            return SecretError(
                KIND_AUTH,
                f"This OAuth app lacks the `{needed}` scope ({_SCOPE_NAMES[scope]}); create an "
                "app with it. (1Password also answers 403 for the last owner and for another "
                "account's user.)" + detail,
                hint=(
                    "An OAuth app's scopes are fixed when it is created: make a new app with "
                    f"`{needed}` in 1Password (Integrations > OAuth Application). Other causes: "
                    "the account id is not the app's own account, the user is the last owner, "
                    "or the account uses automated provisioning, where users are managed in the "
                    "identity provider instead."
                ),
            )
        if status == 404:
            return SecretError(
                KIND_NOT_FOUND,
                "1Password has no such user or account." + detail,
                hint="Check `onepassword_users_account_id` and the user id.",
            )
        if status == 400 and code == "failed_precondition":
            return SecretError(
                KIND_FAILED,
                "The user is not in a state this can be applied to (for example they have not "
                "finished joining, or are in account recovery).",
                hint="Run `blumkin onepassword users get <email-or-id>` to see their state.",
            )
        if status == 429:
            return SecretError(
                KIND_FAILED,
                "1Password's rate limit was reached (100 requests a minute, 6,000 an hour).",
                hint="Wait a minute and retry.",
            )
        if status >= 500 and scope in (ACTION_REACTIVATE, ACTION_SUSPEND):
            # A server error can come after the change was applied (and it is never retried).
            return SecretError(
                KIND_FAILED,
                f"1Password returned HTTP {status}." + detail + " The change may or may not "
                "have been applied.",
                hint="Run `blumkin onepassword users get <email-or-id>` before retrying.",
            )
        return SecretError(KIND_FAILED, f"1Password returned HTTP {status}." + detail)

    def _fetch_token(self, deadline: float) -> str:
        response = self._request(
            "POST",
            f"{self._base_url}/v1/oauth/token",
            deadline=deadline,
            retry_transient=True,
            headers={
                "Authorization": self._auth_header(),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            content="grant_type=client_credentials",
        )
        if response.status_code != 200:
            raise self._error(response, scope="view", token=True)
        body = _json_object(response)
        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            raise _unreadable()
        lifetime = body.get("expires_in")
        seconds = float(lifetime) if isinstance(lifetime, (int, float)) else 900.0
        self._expires_at = self._monotonic() + max(0.0, min(seconds, 900.0) - 30.0)
        return token

    def _exchange(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        *,
        content: str | None,
        params: Mapping[str, str] | None,
        deadline: float,
    ) -> httpx.Response:
        """One request whose whole response must arrive within the time limit.

        HTTPX's timeouts bound each wait, not the total, so a peer that sends a chunk every few
        seconds could run on for ever. The body is read in pieces against a clock, and a late,
        slow or oversized reply is cut off as a timeout.
        """
        limit = min(deadline, self._monotonic() + REQUEST_TIMEOUT_SECONDS)
        with self._http.stream(
            method, url, content=content, headers=headers, params=params
        ) as streamed:
            body = bytearray()
            for chunk in streamed.iter_bytes():
                # A chunk that arrives after the limit, the first one included, is a reply that
                # came too late. A reply with no body at all has nothing to check.
                if self._monotonic() >= limit:
                    raise httpx.ReadTimeout("response too slow")
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise httpx.ReadTimeout("response too large")
            # `iter_bytes` has already decoded the body, so the headers that describe the wire
            # form (compression, its length, chunking) must not be carried over: httpx would
            # decode the decoded bytes a second time and fail on every compressed reply.
            # Copy, then delete: the raw header bytes and any repeated headers survive as they
            # came (turning them into text and back would fail on a non-ASCII value).
            headers_now = streamed.headers.copy()
            for name in _WIRE_HEADERS:
                if name in headers_now:
                    del headers_now[name]
            return httpx.Response(streamed.status_code, headers=headers_now, content=bytes(body))

    def _fits(self, wait: float, deadline: float) -> bool:
        """Whether waiting ``wait`` seconds still leaves time before the deadline."""
        return self._monotonic() + wait < deadline

    def _request(
        self,
        method: str,
        url: str,
        *,
        deadline: float,
        retry_transient: bool,
        headers: Mapping[str, str],
        content: str | None = None,
        params: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """One HTTP exchange with bounded retries: 429 always, transient failures if safe."""
        all_headers = {"Accept": "application/json", "User-Agent": self._user_agent, **headers}
        attempt = 0
        while True:
            attempt += 1
            if self._monotonic() >= deadline:
                # Checked before a request is sent: this command's own time ran out, whatever
                # 1Password said earlier, and nothing was started or changed by this attempt.
                raise SecretError(
                    KIND_FAILED,
                    "This command ran out of its time allowance, so no further request was made.",
                    hint="Retry; nothing was changed by this attempt.",
                )
            can_retry = attempt < MAX_ATTEMPTS
            try:
                response = self._exchange(
                    method, url, all_headers, content=content, params=params, deadline=deadline
                )
            except httpx.TimeoutException:
                if retry_transient and can_retry and self._fits(2.0**attempt, deadline):
                    self._sleep(float(2**attempt))
                    continue
                raise SecretError(
                    KIND_FAILED,
                    "1Password did not answer in time."
                    + ("" if retry_transient else " The change may or may not have been applied."),
                    hint=(
                        "Check the network and retry."
                        if retry_transient
                        else "Run `blumkin onepassword users get <email-or-id>` before retrying."
                    ),
                ) from None
            except httpx.HTTPError:
                if retry_transient and can_retry and self._fits(2.0**attempt, deadline):
                    self._sleep(float(2**attempt))
                    continue
                raise SecretError(
                    KIND_FAILED,
                    "Could not reach 1Password."
                    + ("" if retry_transient else " The change may or may not have been applied."),
                    hint=(
                        "Check the network and the base URL, then retry."
                        if retry_transient
                        else "Run `blumkin onepassword users get <email-or-id>` before retrying."
                    ),
                ) from None
            status = response.status_code
            if status == 429:
                wait = _retry_after(response)
                if can_retry and wait <= MAX_RETRY_AFTER_SECONDS and self._fits(wait, deadline):
                    self._sleep(wait)
                    continue
            elif status in (500, 502, 503, 504) and retry_transient and can_retry:
                asked = response.headers.get("Retry-After")
                wait = _retry_after(response) if asked else float(2**attempt)
                if wait <= MAX_RETRY_AFTER_SECONDS and self._fits(wait, deadline):
                    self._sleep(wait)
                    continue
            return response

    def _send(
        self,
        method: str,
        path: str,
        *,
        scope: str,
        params: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """An authenticated API call; a ``401`` gets one fresh token, then fails."""
        deadline = self._monotonic() + TOTAL_BUDGET_SECONDS
        retry_transient = method == "GET"
        for fresh in (False, True):
            if self._token is None or self._monotonic() >= self._expires_at:
                self._token = self._fetch_token(deadline)
            response = self._request(
                method,
                f"{self._base_url}{path}",
                deadline=deadline,
                retry_transient=retry_transient,
                headers={"Authorization": f"Bearer {self._token}"},
                params=params,
            )
            if response.status_code == 401 and not fresh:
                self._token = None  # expired or revoked: one new token, then give up
                continue
            if response.status_code != 200:
                raise self._error(response, scope=scope)
            return _json_object(response)
        raise AssertionError("unreachable")  # pragma: no cover

    def _users_path(self) -> str:
        return f"/v1/accounts/{self._account_id}/users"


def apply_change(client: UsersClient, planned: User, action: str) -> User:
    """Re-read the user just before the change, so what was confirmed is what is changed."""
    current = client.get_user(planned.id)
    if (current.email, current.state) != (planned.email, planned.state):
        raise SecretError(
            KIND_ABORTED,
            "The user changed while you were confirming, so nothing was changed.",
            hint="Run the command again to see their current state.",
        )
    return client.change_state(planned.id, action)


def build_client(
    config: BlumkinConfig,
    credentials: Credentials,
    *,
    transport: httpx.BaseTransport | None = None,
) -> UsersClient:
    """A client for the profile's account (see ``settings`` for what is checked)."""
    base_url, account_id = settings(config)
    return UsersClient(base_url, account_id, credentials, transport=transport)


def confirm_change(tty: Tty, account_id: str, user: User, action: str) -> None:
    """Show who will lose or regain access, and require their email (or id) typed back."""
    answer = user.email or user.id
    tone = "danger" if action == ACTION_SUSPEND else "warn"
    rows: list[Row] = [
        ("account", account_id),
        ("user", f"{plain(user.email)} ({plain(user.display_name)})"),
        ("id", plain(user.id)),
        (
            "state",
            f"{user.state} -> {_TO_STATE[action]}",
            "danger" if action == ACTION_SUSPEND else "warn",
        ),
    ]
    tty.write("")
    for line in dialog.summary_lines(
        f"About to {action} a 1Password user:",
        rows,
        tone=tone,
    ):
        tty.write(line)
    if action == ACTION_SUSPEND:
        tty.write("  They are signed out of 1Password and lose access until reactivated.")
    if not dialog.confirm_typed(
        tty.ask,
        answer,
        f"Type the user's {'email' if user.email else 'id'} to confirm",
        casefold=True,
    ):
        raise SecretError(KIND_ABORTED, f"Not confirmed, so the user was not {_PAST[action]}.")


def delete_credentials(config: BlumkinConfig) -> None:
    """Remove both vaulted credentials, then confirm neither is still there.

    A missing entry is not an error, but the keychain's "not found" answer also covers a delete
    it refused, so success is only reported once a check (which ignores ``token_storage``, as the
    delete does) finds nothing.
    """
    for kind in (KEYCHAIN_CLIENT_ID, KEYCHAIN_CLIENT_SECRET):
        try:
            app_secrets.delete_app_secret(config, kind)
            remaining = app_secrets.app_secret_still_vaulted(config, kind)
        except SecretWriteError:
            raise SecretError(
                KIND_FAILED,
                "The OS keychain could not remove the credentials.",
                hint=_DELETE_HINT,
            ) from None
        except Exception:
            remaining = True  # could not tell: not the same as gone
        if remaining:
            raise SecretError(
                KIND_FAILED,
                "The OS keychain did not confirm that the credentials were removed.",
                hint=_DELETE_HINT,
            )


def find_user(client: UsersClient, identifier: str) -> User:
    """The one user an email or id names; no match or several are refused (ids named)."""
    text = identifier.strip()
    if "@" not in text:
        _check_user_id(text)
        return client.get_user(text)
    if not is_email(text):
        raise _not_an_identifier()
    wanted = text.casefold()
    found = [user for user in client.list_users() if user.email.casefold() == wanted]
    if not found:
        raise SecretError(
            KIND_NOT_FOUND,
            "No user in the account has that email.",
            hint=(
                "Run `blumkin onepassword users list` to see who is there. A person who has "
                "not finished joining, or is in account recovery, is not listed: look them up "
                "by id."
            ),
        )
    if len(found) > 1:
        raise SecretError(
            KIND_USAGE,
            "More than one user has that email, so nothing was changed. Their ids: "
            + ", ".join(plain(user.id) for user in found),
            hint="Run the command again with one of those ids.",
        )
    return found[0]


def load_credentials(
    config: BlumkinConfig, environ: Mapping[str, str] | None = None
) -> Credentials:
    """The OAuth client id and secret: the environment first, then the OS keychain."""
    env = os.environ if environ is None else environ
    client_id = env.get(ENV_CLIENT_ID, "").strip()
    client_secret = env.get(ENV_CLIENT_SECRET, "").strip()
    if client_id or client_secret:
        if not (client_id and client_secret):
            raise SecretError(
                KIND_USAGE,
                f"Set both {ENV_CLIENT_ID} and {ENV_CLIENT_SECRET}, or neither.",
            )
        return Credentials(client_id, client_secret)
    stored_id, id_problem = app_secrets.read_app_secret_or_reason(config, KEYCHAIN_CLIENT_ID)
    stored_secret, secret_problem = app_secrets.read_app_secret_or_reason(
        config,
        KEYCHAIN_CLIENT_SECRET,
    )
    if stored_id and stored_secret:
        return Credentials(stored_id, stored_secret)
    unreadable = bool(id_problem or secret_problem)
    raise SecretError(
        KIND_AUTH,
        "The OS keychain could not be read for the OAuth client credentials."
        if unreadable
        else "No OAuth client credentials are set for the 1Password Users API.",
        hint=(
            "Ask the account owner for the OAuth app's client id and secret, then run "
            "`blumkin onepassword users set-credentials` in your own terminal window, or set "
            f"{ENV_CLIENT_ID} and {ENV_CLIENT_SECRET} in the environment."
        ),
    )


def plain(text: str) -> str:
    """``text`` made safe to show on a terminal: no control or escape characters, bounded."""
    cleaned = "".join(c if c.isprintable() else "?" for c in text)
    return cleaned[:200]


def plan_change(client: UsersClient, identifier: str, action: str) -> tuple[User, bool]:
    """Resolve the user and check their state before anyone is asked anything.

    Returns the user and whether a change is needed; ``False`` means the user is already in the
    wanted state (a no-op). A user who is neither active nor suspended cannot be changed.
    """
    user = find_user(client, identifier)
    if user.state == _TO_STATE[action]:
        return user, False
    if user.state != _FROM_STATE[action]:
        raise SecretError(
            KIND_FAILED,
            f"This user cannot be {_PAST[action]}: their state is {user.state}, and only "
            f"{_FROM_STATE[action]} users can be.",
            hint="Users still joining, or in account recovery, cannot be changed.",
        )
    return user, True


def settings(config: BlumkinConfig) -> tuple[str, str]:
    """The base URL and account id from the profile, validated (the secret goes nowhere else)."""
    account_id = config.onepassword_users_account_id
    if not _ACCOUNT_ID.fullmatch(account_id):
        raise SecretError(
            KIND_USAGE,
            "`onepassword_users_account_id` is not set (or is not a 26-character account id) "
            "in the profile.",
            hint=(
                "Open the 1Password web app signed in (an agent: ask the user to, and to paste "
                "it) and take the first path segment after `#/` in the address "
                "(`https://<team>.1password.com/app#/<26 characters>/AllItems`): it is the id, "
                'and not a secret. Then set `onepassword_users_account_id = "<that id>"` in '
                "the profile's table in config.toml. Never guess one."
            ),
        )
    base_url = (config.onepassword_users_base_url or BASE_URL_DEFAULT).rstrip("/")
    try:
        parts = urlsplit(base_url)
        allowed = (
            parts.scheme == "https"
            and parts.hostname in ALLOWED_HOSTS
            and parts.port is None
            and parts.username is None
            and not (parts.path or parts.query or parts.fragment)
        )
    except ValueError:  # a bad port or an unmatched bracket
        allowed = False
    if not allowed:
        raise SecretError(
            KIND_USAGE,
            "`onepassword_users_base_url` must be one of 1Password's own https hosts: "
            + ", ".join(f"https://{host}" for host in sorted(ALLOWED_HOSTS))
            + ".",
            hint="Use the host that matches the account's region.",
        )
    return base_url, account_id


def store_credentials(config: BlumkinConfig, credentials: Credentials) -> None:
    """Vault both credentials as a pair: a failure puts the previous pair back.

    A new id next to an old secret would be accepted and then fail to sign in, so when the second
    write fails the first is undone, and what could not be undone is said.
    """
    if config.token_storage == "file":
        raise SecretError(KIND_FAILED, _fixed_write_error(config))  # nothing was changed
    kinds = (KEYCHAIN_CLIENT_ID, KEYCHAIN_CLIENT_SECRET)
    values = (credentials.client_id, credentials.client_secret)
    try:
        previous = [_vaulted_value(config, kind) for kind in kinds]
    except Exception:
        raise SecretError(
            KIND_FAILED,
            "The OS keychain could not be read, so the credentials were not changed.",
            hint="Unlock the keychain and retry.",
        ) from None
    attempted = 0
    try:
        for kind, value in zip(kinds, values, strict=True):
            attempted += 1  # a write that failed may still have landed
            app_secrets.write_app_secret(config, kind, value)
    except (KeyboardInterrupt, SecretWriteError) as exc:
        # Ctrl+C between the two writes must not leave a new id next to the old secret.
        stuck = _restore(config, kinds[:attempted], previous[:attempted])
        message = _fixed_write_error(config)
        if isinstance(exc, KeyboardInterrupt):
            message = "Interrupted while storing the credentials."
        if stuck:
            message += (
                " The previous credentials could not be fully put back: run "
                "`blumkin onepassword users set-credentials` again."
            )
        raise SecretError(KIND_FAILED, message) from None


def user_json(user: User) -> dict[str, str]:
    return {
        "create_time": user.create_time,
        "display_name": user.display_name,
        "email": user.email,
        "id": user.id,
        "state": user.state,
    }


_ACCOUNT_ID = re.compile(r"[A-Za-z0-9]{26}")
_CODE = re.compile(r"[a-z_]{1,40}")
_DELETE_HINT = (
    "Unlock the keychain and retry, or remove the entries yourself in Keychain Access "
    "(search for blumkin)."
)
_FROM_STATE = {ACTION_REACTIVATE: STATE_SUSPENDED, ACTION_SUSPEND: STATE_ACTIVE}
_SCOPE_NAMES = {
    ACTION_REACTIVATE: "reactivate user",
    ACTION_SUSPEND: "suspend user",
    "view": "view users",
}
_PAST = {ACTION_REACTIVATE: "reactivated", ACTION_SUSPEND: "suspended"}
_TO_STATE = {ACTION_REACTIVATE: STATE_ACTIVE, ACTION_SUSPEND: STATE_SUSPENDED}
_USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_WIRE_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding"})


def _check_user_id(user_id: str) -> None:
    """Refuse anything that is not shaped like an id, without repeating it."""
    if not _USER_ID.fullmatch(user_id):
        raise _not_an_identifier()


def _error_code(response: httpx.Response) -> str:
    """The API's machine-readable error code, only when it has the expected plain shape."""
    try:
        body = response.json()
    except ValueError:
        return ""
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else ""


def _fixed_write_error(config: BlumkinConfig) -> str:
    """Why a keychain write failed, from fixed text only (the keychain's own text is not ours)."""
    if config.token_storage == "file":
        return (
            'This profile has token_storage = "file", which never vaults app secrets: set '
            '"auto" or "keyring" in config.toml, or set OP_USERS_CLIENT_ID and '
            "OP_USERS_CLIENT_SECRET in the environment instead."
        )
    return "The OS keychain could not be written (is a keychain available and unlocked?)."


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        raise _unreadable() from None
    if not isinstance(body, dict):
        raise _unreadable()
    return body


def _not_an_identifier() -> SecretError:
    return SecretError(
        KIND_USAGE,
        "That is neither an email address nor a user id.",
        hint="Give the user's email, or the id `onepassword users list` shows.",
    )


def _retry_after(response: httpx.Response) -> float:
    """The delay a ``Retry-After`` asks for: seconds, or an HTTP-date (a past one is no wait)."""
    raw = response.headers.get("Retry-After", "").strip()
    try:
        return max(1.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except TypeError, ValueError, IndexError:
        return 5.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _restore(config: BlumkinConfig, kinds: tuple[Any, ...], previous: list[str | None]) -> bool:
    """Put each written kind back as it was; True when any cannot be shown to be.

    A normal return from the keychain is not proof either (a delete it refused can look like
    success), so every slot is read back: a value that differs, or a slot that cannot be read,
    counts as not restored, and so does a slot with a keychain write still outstanding after a
    timeout (it may land later). A slot that was empty and is empty again is fine.
    """
    stuck = False
    for kind, old in zip(kinds, previous, strict=True):
        try:
            if old is None:
                app_secrets.delete_app_secret(config, kind)
            else:
                app_secrets.write_app_secret(config, kind, old)
        except Exception:
            pass  # the read-back below decides: the slot may already be as it was
        try:
            if _vaulted_value(config, kind) != old:
                stuck = True
        except Exception:
            stuck = True
        # A write the keychain abandoned on a timeout may still land after this read-back, so
        # the slot cannot be called restored while one is outstanding.
        if app_secrets.app_secret_mutation_pending(config, kind):
            stuck = True
    return stuck


def _state(raw: str) -> str:
    """The state, only ever one of the three known words (anything else is UNSPECIFIED)."""
    name = raw.removeprefix("STATE_")
    return name if name in (STATE_ACTIVE, STATE_SUSPENDED) else STATE_UNSPECIFIED


def _vaulted_value(config: BlumkinConfig, kind: Any) -> str | None:
    """What is in the keychain for ``kind``; a keychain failure propagates."""
    return app_secrets._read_app_secret_or_raise(config, kind)


def _unreadable() -> SecretError:
    return SecretError(KIND_FAILED, "1Password sent a reply that could not be understood.")


def _user_from(item: Any) -> User:
    if not isinstance(item, dict):
        raise _unreadable()

    def text(key: str) -> str:
        value = item.get(key, "")
        return value if isinstance(value, str) else ""

    return User(
        create_time=text("create_time"),
        display_name=text("display_name"),
        email=text("email"),
        id=text("id"),
        state=_state(text("state")),
    )

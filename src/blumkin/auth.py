"""Delegated Graph auth: InteractiveBrowserCredential + file cache + auth record."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from azure.identity import AuthenticationRecord, InteractiveBrowserCredential
from msal import SerializableTokenCache

from blumkin import keychain_unlock, secret_store
from blumkin.app_secrets import read_app_secret, read_app_secret_or_reason
from blumkin.config import BlumkinConfig, load_config
from blumkin.providers.kind import ProviderConfigError, ProviderKind
from blumkin.secret_store import SecretWriteError as SecretWriteError
from blumkin.secret_store import SecretWriteTimeoutError as SecretWriteTimeoutError


class AuthError(ValueError):
    """Base for typed, classified auth failures (issue #133).

    A ``ValueError`` subclass so existing ``except ValueError`` call sites keep
    working; new code should ``isinstance``-check the specific subclass instead
    of sniffing ``str(exc)``.
    """


class AuthRequiredError(AuthError):
    """No usable token: the refresh token is dead, revoked, or missing.

    The fix is always the same across providers and flows: `blumkin auth login`
    on a TTY.
    """


class ScopeConsentRequiredError(AuthRequiredError):
    """A requested permission was never consented to (AADSTS65001/65004), the sign-in is fine.

    `facts` is the description without the instruction, for a caller that gives its own.
    """

    facts: str = ""

    #: What to do, for an error envelope: the generic "run `auth login`" hint would repeat what
    #: the message already says and miss the consent page and the tenant admin.
    HINT = (
        "Approve every permission on the consent page when `blumkin auth login` opens it; "
        "if the page does not offer one or it is refused, ask a tenant admin to approve it. "
        "No `auth logout` is needed."
    )


class AuthTransientError(AuthError):
    """A network or server-side error while talking to the auth provider.

    Distinct from :class:`AuthRequiredError` so the CLI can tell the operator
    this is safe to retry, rather than implying the grant itself is bad.
    """


# Request exact granted scope names for MSAL silent refresh (e.g. Calendars.ReadWrite
# not .Read). Phase 4 add-ons stay off until config enables them and Entra grant
# + re-consent land (see wo1162425_scopes in config.toml).
BASE_SCOPES = [
    "Calendars.ReadWrite",
    "Chat.Read",
    "Mail.ReadWrite",
    "Mail.Send",
    "User.Read",
]

# `docs create` uploads a .docx to the user's OneDrive. Off until the tenant
# grants Files.ReadWrite and the user re-consents (docs_scopes in config.toml) -
# a separate toggle from files_scopes, which unlocks only chat-file reads
# (docs/DECISIONS.md D10). Requesting an ungranted scope breaks silent refresh.
DOCS_SCOPES = [
    "Files.ReadWrite",
]

# Teams chat files live in SharePoint/OneDrive, so `chat attachments download` needs a
# Files scope. Off until the tenant grants it and the user re-consents
# (files_scopes in config.toml), because requesting an ungranted scope breaks silent refresh.
FILES_SCOPES = [
    "Files.Read",
]


# `channel list` / `channel last` read Teams channels (issue #850). Off until the tenant admin
# has consented to ChannelMessage.Read.All and the user re-consents (channel_scopes in
# config.toml), because requesting an ungranted scope breaks silent refresh.
CHANNEL_SCOPES = [
    "Channel.ReadBasic.All",
    "ChannelMessage.Read.All",
    "Team.ReadBasic.All",
]


# Posting to a channel (issue #855). A separate toggle (`channel_write_scopes`) because the
# write scope has its own consent; turning it on also turns the read scopes on.
CHANNEL_WRITE_SCOPES = [
    "ChannelMessage.Send",
]

# Editing and deleting your own channel posts. Graph's PATCH and softDelete on a channel
# message refuse a token holding only ChannelMessage.Send and ChannelMessage.Edit ("API
# requires one of 'ChannelMessage.ReadWrite, Group.ReadWrite.All'", checked 2026-12-03,
# issue #860), so the toggle requests the broader ChannelMessage.ReadWrite, which needs tenant
# admin consent. A separate toggle (`channel_edit_scopes`) keeps posting free of that.
CHANNEL_EDIT_SCOPES = [
    "ChannelMessage.ReadWrite",
]

# Reading a guest's directory object id, which a guest chat member is bound by (their UPN holds
# a `#` a bind key cannot carry; issue #862). A user can consent to this alone; it stays a
# separate toggle (`directory_scopes`) so nothing changes for a profile that does not ask.
DIRECTORY_SCOPES = [
    "User.ReadBasic.All",
]

# Creating and listing folders in a team's or channel's Files (issue #874). The files of a
# channel live in a SharePoint document library that Graph guards with the all-sites scope, so
# the toggle (`channel_files_scopes`) is separate from `files_scopes` (chat-file reads) and from
# `docs_scopes` (your own OneDrive), and it may need tenant admin consent (depending on the
# tenant's policy).
CHANNEL_FILES_SCOPES = [
    "Files.ReadWrite.All",
]

# Mentioning a guest (issue #936). Guests are not in the directory search, so `channel draft`
# reads the members of the team (TeamMember.Read.All) or of a private or shared channel
# (ChannelMember.Read.All). Both need tenant admin consent, so the toggle
# (`channel_member_scopes`) is separate from the channel read scopes it implies.
CHANNEL_MEMBER_SCOPES = [
    "ChannelMember.Read.All",
    "TeamMember.Read.All",
]


class MissingScopeError(AuthError):
    """The stored grant does not cover every scope this build requests.

    ``current`` and ``missing`` are the granted vs. still-needed scope sets, so
    the error message can show the gap explicitly instead of failing late on a
    provider 403.
    """

    def __init__(self, message: str, *, current: frozenset[str], missing: frozenset[str]) -> None:
        super().__init__(message)
        self.current = current
        self.missing = missing


# Remedy WO1162425 was augmented beyond the original chat/meetings pair; Identity has
# not finished granting the new asks. Keep these off until wo1162425_scopes + re-consent.
# Full ask list (Teams / mailbox / productivity) lives in HANDOFF.md — only scopes we
# actually request at runtime belong here.
WO1162425_SCOPES = [
    "Chat.ReadWrite",
    "MailboxSettings.ReadWrite",
    "OnlineMeetings.ReadWrite",
    "People.Read",
]

# Teams/People-directory features are work/school-only - Entra will never grant
# these to a personal Microsoft Account (MSA), so effective_scopes() drops them
# for an `account_type = "personal"` profile (issue #297) rather than requesting
# a scope that would break silent refresh entirely. MailboxSettings.ReadWrite is
# deliberately not in this set - auto-reply is a plain mailbox setting, not a
# Teams/org-only feature.
PERSONAL_ACCOUNT_UNSUPPORTED_SCOPES = frozenset(
    {
        "Channel.Create",
        "Channel.ReadBasic.All",
        "ChannelMember.Read.All",
        "ChannelMember.ReadWrite.All",
        "ChannelMessage.Read.All",
        "ChannelMessage.ReadWrite",
        "ChannelMessage.Send",
        "Chat.Read",
        "Chat.ReadWrite",
        "Files.ReadWrite.All",
        "OnlineMeetings.ReadWrite",
        "People.Read",
        "Team.ReadBasic.All",
        "TeamMember.Read.All",
        "User.ReadBasic.All",
    }
)

_token_cache = SerializableTokenCache()
_atexit_registered = False
_cache_bound_cfg: BlumkinConfig | None = None
_cache_bound_key: tuple[str, str] | None = None


def _resolved_client_id(cfg: BlumkinConfig) -> str:
    """The OS keychain's ``ms_client_id`` (issue #368) > ``config.toml``'s own value.

    Mirrors Google's ``client_secret`` precedence (``_vaulted_or_file_client_secret``
    in ``google_auth.py``): vaulting is opt-in, so an unvaulted profile is
    unaffected and keeps reading straight from ``config.toml``.
    """
    return read_app_secret(cfg, "ms_client_id") or cfg.client_id


def _resolved_client_id_or_reason(cfg: BlumkinConfig) -> tuple[str, str | None]:
    """`_resolved_client_id`, plus why the keychain could not be read when that is why none.

    The reason is only given when there is no client id at all: a readable `config.toml` value
    still signs in when the keychain is briefly unreadable.
    """
    vaulted, reason = read_app_secret_or_reason(cfg, "ms_client_id")
    client_id = vaulted or cfg.client_id
    return client_id, (None if client_id else reason)


def _active_client_id_for_entries(cfg: BlumkinConfig, entry_client_ids: set[Any]) -> str:
    """The client_id whose cache entries ``_granted_scopes_from_cache`` should
    count, matching whichever id ``_resolved_client_id`` actually used to log in
    - without an extra keychain touch unless the free (toml) candidate provably
    cannot be right.

    ``config.toml``'s ``client_id`` is tried first (free - already loaded). If
    the cache is empty, or already has an entry for that id, it is used as-is:
    this covers both the common case (``client_id`` in toml, matching entries)
    and a fresh, never-logged-in profile, with zero extra keychain reads -
    see ``test_status_dict_touches_one_keychain_item_for_both_bundled_kinds``.

    Only when the cache is non-empty *and* none of its entries match the toml
    id do we consider the id might have moved: an ``auth set-app-secret``
    vault leaves the old ``config.toml`` value in place by default (see the
    ``app_secrets`` module docstring), so a profile can have a stale toml
    ``client_id`` and a different, vaulted ``ms_client_id`` that logins
    actually use. Only then is the keychain probed, and only used if the
    vaulted id actually appears among the cache's entries - otherwise the toml
    id is kept, so an unrelated stale entry (a previously configured
    ``client_id``, issue #133 review) cannot itself trigger a keychain read
    (issue #368 review, round 4/5).
    """
    toml_client_id = cfg.client_id
    if not toml_client_id:
        return read_app_secret(cfg, "ms_client_id") or ""
    if not entry_client_ids or toml_client_id in entry_client_ids:
        return toml_client_id
    vaulted_client_id = read_app_secret(cfg, "ms_client_id") or ""
    if vaulted_client_id in entry_client_ids:
        return vaulted_client_id
    return toml_client_id


def client_id_available(cfg: BlumkinConfig) -> bool:
    """Whether a Microsoft client id exists anywhere the runtime looks: keychain, then config.

    Unlike `status_dict`'s `client_id_configured`, which deliberately reads `config.toml` only so
    that `auth status` touches the keychain once (issue #368), this resolves the id the way
    sign-in does, so a vaulted id counts (issue #735). It reads the keychain: for tests and
    tooling that gate on a working profile, not for `auth status`.
    """
    return bool(_resolved_client_id(cfg))


def _launch_login_browser(argv: list[str]) -> bool:
    """Start the `login_browser` command; True when it launched, False when it failed.

    A launcher such as `open` exits at once (its status says whether it worked); a browser
    that stays running is a launch, and is left running, never killed.
    """
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        return proc.wait(timeout=5) == 0
    except subprocess.TimeoutExpired:
        return True


_GOOGLE_LOGIN_BROWSER_LOCK = threading.Lock()


@contextlib.contextmanager
def google_login_browser(config: BlumkinConfig) -> Iterator[str | None]:
    """Offer the `login_browser` command to Google's consent flow, for the duration of the block.

    Yields the name to hand to ``run_local_server(browser=...)``, or None when the setting is
    unset (the system default is used). ``webbrowser.get`` is swapped for the block only, so
    nothing stays in the module's global browser registry (no leftovers, no fallback loop). The
    address is printed with the expected account, and a command that fails or is missing falls
    back to the system default, as for Microsoft.
    """
    argv: tuple[str, ...] = config.login_browser
    if not argv:
        yield None
        return
    account = getattr(config, "email", "") or "the account for this profile"
    default_open = webbrowser.open
    original_get = webbrowser.get
    name = "blumkin-login-browser"

    class _LoginBrowser(webbrowser.BaseBrowser):
        def open(self, url: str, new: int = 0, autoraise: bool = True) -> bool:
            # The consent prompt already shows the address as a short link: name the account only.
            print(f"Sign in as {account} in the browser that opens.", file=sys.stderr)
            if _launch_login_browser([url if item == "{url}" else item for item in argv]):
                return True
            print("login_browser did not open the page; using the default browser", file=sys.stderr)
            return bool(default_open(url, new, autoraise))

    browser = _LoginBrowser(name)

    def get(using: str | None = None) -> Any:
        return browser if using == name else original_get(using)

    with (
        _GOOGLE_LOGIN_BROWSER_LOCK
    ):  # consent attempts never overlap, so the swap is undone in order
        original_get = webbrowser.get
        webbrowser.get = get
        try:
            yield name
        finally:
            webbrowser.get = original_get


@contextlib.contextmanager
def sign_in_page(config: BlumkinConfig) -> Iterator[None]:
    """While the interactive login runs, print the sign-in address and honor `login_browser`.

    azure-identity opens the page with ``webbrowser.open``, looked up on the module when it runs
    (a browser chosen some other way would not be caught). The address is printed with the
    account it expects, so it can be pasted into the right browser profile (issue #992). With
    ``login_browser`` set the page is opened by that command instead (no shell, the address one
    argument); a command that fails or is missing falls back to the system default.
    """
    argv: tuple[str, ...] = tuple(getattr(config, "login_browser", None) or ())
    original = webbrowser.open
    account = getattr(config, "email", "") or "the account for this profile"

    def open_page(url: str, *args: Any, **kwargs: Any) -> bool:
        print(f"Sign-in page (sign in as {account}): {url}", file=sys.stderr)
        if argv:
            if _launch_login_browser([url if item == "{url}" else item for item in argv]):
                return True
            print("login_browser did not open the page; using the default browser", file=sys.stderr)
        return bool(original(url, *args, **kwargs))

    webbrowser.open = open_page
    try:
        yield
    finally:
        webbrowser.open = original


def create_credential(
    config: BlumkinConfig | None = None,
    *,
    allow_interactive: bool | None = None,
) -> InteractiveBrowserCredential:
    """Build a credential that can silently reuse the cached refresh token.

    When ``allow_interactive`` is false (or auto-detected non-TTY /
    ``BLUMKIN_NONINTERACTIVE=1``), never call ``authenticate()`` — raise so the
    CLI can exit ``auth_required`` instead of hanging on a browser prompt.
    """
    cfg = config or load_config()
    scopes = effective_scopes(cfg)
    client_id, unreadable = _resolved_client_id_or_reason(cfg)
    if not client_id:
        keychain_unlock.raise_if_unauthorized()
        if unreadable:
            raise ProviderConfigError(
                keychain_unlock.explain_if_locked(
                    "Could not read the client_id",
                    f"Could not read the client_id from the OS keychain ({unreadable}). Nothing "
                    "is wrong with your configuration: retry, or run `blumkin auth keychain` "
                    "in a terminal if macOS is waiting on a prompt.",
                )
            )
        raise ProviderConfigError(
            keychain_unlock.explain_if_locked(
                "Missing client_id",
                "Missing client_id — set client_id in ~/.config/blumkin/config.toml, "
                "or vault it with `blumkin auth set-app-secret --kind ms_client_id`.",
            )
        )
    interactive = interactive_auth_allowed() if allow_interactive is None else allow_interactive
    _ensure_cache(cfg)
    record = _load_auth_record(cfg)
    timeout_s = float(cfg.graph_timeout_seconds)
    connect_s = min(30.0, timeout_s)
    kwargs: dict = {
        "client_id": client_id,
        "tenant_id": cfg.tenant_id,
        "_cache": _token_cache,
        "_cae_cache": _token_cache,
        "connection_timeout": connect_s,
        "read_timeout": timeout_s,
        "timeout": int(timeout_s) if timeout_s >= 1 else 1,
    }
    if not interactive:
        kwargs["disable_automatic_authentication"] = True
    if record:
        kwargs["authentication_record"] = record

    credential = InteractiveBrowserCredential(**kwargs)
    if record:
        try:
            # With automatic authentication on, azure-identity opens the browser from inside
            # get_token when the silent attempt fails (a stale record or a new scope).
            with sign_in_page(cfg):
                credential.get_token(*scopes)
        except Exception as exc:
            # Stale auth record / missing refresh token — force interactive login
            # when a TTY is available. Do not wrap save_token_cache here: its
            # OSError (e.g. O_NOFOLLOW) must surface, and get_token transport
            # OSErrors must still fall through when interactive is allowed.
            if not interactive:
                raise _classify_get_token_error(exc, cfg) from exc
        else:
            secret_store.save_after_refresh(lambda: save_token_cache(cfg))
            return credential

    if not interactive:
        keychain_unlock.raise_if_unauthorized()
        raise AuthRequiredError(
            keychain_unlock.explain_if_locked(
                "Authentication required",
                "Authentication required. Run `blumkin auth login` on a TTY "
                "(agent shells should set BLUMKIN_NONINTERACTIVE=1 and never open a browser).",
            )
        )

    with sign_in_page(cfg):
        record = credential.authenticate(scopes=scopes)
    secret_store.invalidate_agent_cache(cfg)
    _save_auth_record(cfg, record)
    save_token_cache(cfg)
    return credential


# Creating a channel and managing its members (issue #942). Separate toggle
# (`channel_manage_scopes`): the write scopes may need tenant admin consent.
CHANNEL_MANAGE_SCOPES = [
    "Channel.Create",
    "ChannelMember.ReadWrite.All",
    "TeamMember.Read.All",
]


def effective_scopes(config: BlumkinConfig | None = None) -> list[str]:
    """Return MSAL scopes for the current config (Phase 4 add-ons optional)."""
    cfg = config or load_config()
    scopes = list(BASE_SCOPES)
    if cfg.docs_scopes:
        scopes.extend(DOCS_SCOPES)
    if cfg.channel_scopes:
        scopes.extend(CHANNEL_SCOPES)
    if cfg.channel_write_scopes:
        scopes.extend(CHANNEL_WRITE_SCOPES)
    if cfg.channel_edit_scopes:
        scopes.extend(CHANNEL_EDIT_SCOPES)
    if cfg.channel_files_scopes:
        scopes.extend(CHANNEL_FILES_SCOPES)
    if cfg.channel_member_scopes:
        scopes.extend(CHANNEL_MEMBER_SCOPES)
    if cfg.channel_manage_scopes:
        scopes.extend(s for s in CHANNEL_MANAGE_SCOPES if s not in scopes)
    if cfg.files_scopes:
        scopes.extend(FILES_SCOPES)
    if cfg.directory_scopes:
        scopes.extend(DIRECTORY_SCOPES)
    if cfg.wo1162425_scopes:
        scopes.extend(WO1162425_SCOPES)
    if cfg.account_type == "personal":
        scopes = [s for s in scopes if s not in PERSONAL_ACCOUNT_UNSUPPORTED_SCOPES]
    return scopes


def flags_for_missing_scopes(cfg: BlumkinConfig, missing: Iterable[str]) -> list[str]:
    """The enabled config flags whose scope groups hold any of ``missing`` (sorted).

    The loaded config cannot tell a flag the person wrote from one another flag switched on
    (`channel_member_scopes = true` also makes `channel_scopes` true), so every enabled flag that
    brings a missing scope is named, and the error says some may be implied.
    """
    wanted = {m.casefold() for m in missing}
    return sorted(
        flag
        for flag, group in _SCOPE_FLAGS
        if getattr(cfg, flag, False) and any(scope.casefold() in wanted for scope in group)
    )


def unconsented_scopes(cfg: BlumkinConfig) -> list[str]:
    """Scopes this profile requests that its token cache does not hold (empty when unknown)."""
    try:
        raw = secret_store.read_text(cfg, "token_cache")
        requested = effective_scopes(cfg)
        granted = _granted_scopes_from_cache(raw, cfg, requested)
    except Exception:  # noqa: BLE001 - a diagnostic must never raise over the real error
        return []
    if raw is None or not granted:
        # No cache, one that does not parse, or one with no access token for this client: what
        # was consented is unknown, so nothing is listed (listing every scope would be wrong).
        return []
    return sorted(_missing_scopes(requested, granted))


def channel_scope_report(cfg: BlumkinConfig, granted: Iterable[str]) -> dict[str, Any]:
    """Channel scopes this profile requests versus what its cached token holds (issue #855).

    ``applicable`` is false off Microsoft and on a personal account, which never get them.
    """
    if cfg.provider is not ProviderKind.MICROSOFT or cfg.account_type == "personal":
        return {"applicable": False}
    channel_scopes = {
        *CHANNEL_SCOPES,
        *CHANNEL_WRITE_SCOPES,
        *CHANNEL_EDIT_SCOPES,
        *CHANNEL_MEMBER_SCOPES,
        *CHANNEL_MANAGE_SCOPES,
    }
    requested = [s for s in effective_scopes(cfg) if s in channel_scopes]
    held = {s.casefold() for s in granted}  # scope names compare case-insensitively
    missing = [s for s in requested if s.casefold() not in held]
    if not requested:
        step = (
            "off: set channel_scopes = true (read), channel_write_scopes = true (post), "
            "channel_edit_scopes = true (edit and delete your own posts) or "
            "channel_member_scopes = true (mention a guest) or "
            "channel_manage_scopes = true (create channels, manage members)"
        )
    elif missing:
        step = (
            "run `blumkin auth login` to consent; ChannelMessage.Read.All, "
            "ChannelMessage.ReadWrite, TeamMember.Read.All, ChannelMember.Read.All, "
            "Channel.Create and ChannelMember.ReadWrite.All need tenant admin consent, so ask "
            "the admin first if the sign-in is refused"
        )
    else:
        step = None
    return {
        "applicable": True,
        "granted": [s for s in requested if s.casefold() in held],
        "missing": missing,
        "next_step": step,
        "read_toggle": cfg.channel_scopes,
        "requested": requested,
        "edit_toggle": cfg.channel_edit_scopes,
        "manage_toggle": cfg.channel_manage_scopes,
        "member_toggle": cfg.channel_member_scopes,
        "write_toggle": cfg.channel_write_scopes,
    }


def format_scope_gap(*, current: Iterable[str], missing: Iterable[str]) -> str:
    """Render the granted-vs-needed scope sets so the gap is obvious (issue #133).

    Provider scope names are shortened for display (Google's full
    ``https://www.googleapis.com/auth/...`` URIs collapse to the trailing
    segment; Microsoft's bare names pass through unchanged).
    """
    current_s = ", ".join(sorted(_short_scope(s) for s in current)) or "(none)"
    missing_s = ", ".join(sorted(_short_scope(s) for s in missing)) or "(none)"
    return f"current scopes:  {current_s}\nmissing scopes:  {missing_s}"


def interactive_auth_allowed() -> bool:
    """False for non-TTY or when ``BLUMKIN_NONINTERACTIVE`` is truthy."""
    raw = os.environ.get("BLUMKIN_NONINTERACTIVE", "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return False
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def refresh_silent(config: BlumkinConfig | None = None) -> dict[str, Any]:
    """Force silent ``get_token`` + persist cache; never open a browser."""
    create_credential(config, allow_interactive=False)
    return status_dict(config)


def verify_login(config: BlumkinConfig | None = None) -> None:
    """After an interactive sign-in, check the cached grant covers every scope (issue #991).

    A token request without a browser for every scope the profile asks for. It is normally
    answered from the access token the login just stored, so it proves the cached grant covers
    those scopes (a consent that did not stick fails here), not that the refresh token can mint
    a new one later. A network error is not a grant problem: the check is skipped then. Any other
    failure keeps its own message (it already says what to do) behind a note that the sign-in
    itself finished.
    """
    cfg = config or load_config()
    try:
        create_credential(cfg, allow_interactive=False)
    except AuthTransientError:
        return
    except ScopeConsentRequiredError as exc:
        # The login just ran, so "run `auth login`" would only repeat it: the permission needs
        # approving on the consent page, or by a tenant admin when the tenant requires one.
        error = ScopeConsentRequiredError(
            "The sign-in finished, but a permission this profile asks for was still not granted: "
            "approve every permission on the consent page (do not skip any), and if the page "
            "does not offer it or it is refused, ask a tenant admin to approve it. "
            f"What is missing: {exc.facts or str(exc)}"
        )
        error.facts = exc.facts
        raise error from exc
    except AuthError as exc:
        raise AuthRequiredError(
            f"The sign-in finished, but a check afterwards failed: {exc}"
        ) from exc


def logout(config: BlumkinConfig | None = None) -> None:
    global _cache_bound_cfg, _cache_bound_key
    cfg = config or load_config()
    secret_store.delete(cfg, "token_cache")
    secret_store.delete(cfg, "auth_record")
    # Drop in-memory cache so atexit cannot recreate deleted secrets.
    _token_cache.deserialize("")
    if _cache_bound_key == _cache_key(cfg):
        _cache_bound_cfg = None
        _cache_bound_key = None


def reload_token_cache_from_disk(config: BlumkinConfig | None = None) -> None:
    """Force re-read MSAL cache from disk (e.g. after a test mutates the file)."""
    global _cache_bound_cfg, _cache_bound_key
    cfg = config or load_config()
    _cache_bound_cfg = None
    _cache_bound_key = None
    _ensure_cache(cfg)


def save_token_cache(config: BlumkinConfig | None = None) -> None:
    cfg = config or load_config()
    if _cache_bound_key != _cache_key(cfg):
        return
    if _token_cache.has_state_changed:
        secret_store.write_text(cfg, "token_cache", _token_cache.serialize())


def status_dict(config: BlumkinConfig | None = None) -> dict[str, Any]:
    cfg = config or load_config()
    # Read auth_record and token_cache together in one round trip and reuse
    # it below - they share one keychain item (see
    # `secret_store._BUNDLED_KINDS`), so `_access_token_expiry`,
    # `_granted_scopes_from_cache`, both presence flags, and
    # `token_storage_backend` each independently reading/probing their own
    # kind would still cost a second keyring round trip (and, on a Keychain
    # that reprompts on every access rather than remembering "Always Allow",
    # a second authorization prompt) for the exact same item.
    bundle, cache_backend = secret_store.read_ms_bundle_and_backend(cfg)
    raw_cache = bundle.get("token_cache")
    access = _access_token_expiry(raw_cache)
    requested = effective_scopes(cfg)
    granted = _granted_scopes_from_cache(raw_cache, cfg, requested)
    return {
        "access_token_expires_at": access.get("expires_at"),
        "access_token_expires_in_seconds": access.get("expires_in_seconds"),
        "access_token_expired": access.get("expired"),
        "account_type": cfg.account_type,
        "auth_record": "auth_record" in bundle,
        "client_id_configured": bool(cfg.client_id),
        "channel_scopes": cfg.channel_scopes,
        "channel_edit_scopes": cfg.channel_edit_scopes,
        "channel_files_scopes": cfg.channel_files_scopes,
        "channel_manage_scopes": cfg.channel_manage_scopes,
        "channel_member_scopes": cfg.channel_member_scopes,
        "channel_write_scopes": cfg.channel_write_scopes,
        "directory_scopes": cfg.directory_scopes,
        "config_dir": str(cfg.config_dir),
        "config_path": str(cfg.config_path),
        "docs_scopes": cfg.docs_scopes,
        "files_scopes": cfg.files_scopes,
        "wo1162425_scopes": cfg.wo1162425_scopes,
        "granted_scopes": sorted(granted),
        # Empty until a cache exists: nothing to diff a fresh, never-logged-in
        # profile against (auth_required already covers that state).
        "missing_scopes": sorted(_missing_scopes(requested, granted)) if granted else [],
        "refresh_token_present": access.get("refresh_token_present", False),
        "requested_scopes": requested,
        "tenant_id": cfg.tenant_id,
        "token_cache": raw_cache is not None,
        # token_cache (not auth_record): it is the one refreshed - and thus
        # re-serialized/re-persisted - on virtually every silent auth call,
        # so it is the secret most likely to reveal a backend that only
        # falls back to the file at write time (issue #287 review).
        "token_storage_backend": cache_backend,
    }


def _access_token_expiry(raw: str | None) -> dict[str, Any]:
    """Read earliest access-token expires_on from the MSAL cache (no secrets).

    Takes the already-read cache text rather than reading it itself, so a
    caller building a full status payload (``status_dict``) does not pay for
    a second keyring round trip on top of its own read of the same secret.
    """
    out: dict[str, Any] = {
        "expired": None,
        "expires_at": None,
        "expires_in_seconds": None,
        "refresh_token_present": False,
    }
    if raw is None:
        return out
    try:
        data = json.loads(raw)
    except json.JSONDecodeError, OSError:
        return out
    out["refresh_token_present"] = bool(data.get("RefreshToken"))
    expires_values: list[int] = []
    for entry in (data.get("AccessToken") or {}).values():
        if not isinstance(entry, dict):
            continue
        raw = entry.get("expires_on")
        if raw is None:
            continue
        try:
            expires_values.append(int(raw))
        except TypeError, ValueError:
            continue
    if not expires_values:
        return out
    expires_on = min(expires_values)
    expires_at = datetime.fromtimestamp(expires_on, tz=UTC)
    now = datetime.now(UTC)
    remaining = int((expires_at - now).total_seconds())
    out["expires_at"] = expires_at.isoformat()
    out["expires_in_seconds"] = remaining
    out["expired"] = remaining <= 0
    return out


def _cache_key(cfg: BlumkinConfig) -> tuple[str, str]:
    """Identify the profile a bound in-memory cache belongs to (config dir + profile).

    A tuple, not an f-string join: ``:`` does not safely delimit the two
    values (e.g. ``("/tmp/a:work", "one")`` and ``("/tmp/a", "work:one")``
    would otherwise collide onto the same string key), and a collision here
    lets ``_ensure_cache``/``save_token_cache`` persist one profile's token
    cache into another's (issue #287 review).
    """
    return (str(cfg.config_dir), cfg.profile)


#: The `config.toml` flag that adds each optional scope group (issue #991), so an error can name
#: the flag behind a scope that was never consented.
_SCOPE_FLAGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("channel_edit_scopes", tuple(CHANNEL_EDIT_SCOPES)),
    ("channel_files_scopes", tuple(CHANNEL_FILES_SCOPES)),
    ("channel_manage_scopes", tuple(CHANNEL_MANAGE_SCOPES)),
    ("channel_member_scopes", tuple(CHANNEL_MEMBER_SCOPES)),
    ("channel_scopes", tuple(CHANNEL_SCOPES)),
    ("channel_write_scopes", tuple(CHANNEL_WRITE_SCOPES)),
    ("directory_scopes", tuple(DIRECTORY_SCOPES)),
    ("docs_scopes", tuple(DOCS_SCOPES)),
    ("files_scopes", tuple(FILES_SCOPES)),
    ("wo1162425_scopes", tuple(WO1162425_SCOPES)),
)


def _consent_facts(cfg: BlumkinConfig | None, code: str) -> str:
    """What is wrong for AADSTS65001/65004, with no instruction: which scopes, which flags."""
    missing = unconsented_scopes(cfg) if cfg is not None else []
    flags = flags_for_missing_scopes(cfg, missing) if cfg is not None and missing else []
    text = (
        "A permission this profile asks for has not been consented to "
        f"({code}{', declined' if code == 'AADSTS65004' else ''}); the sign-in itself is still "
        "valid, so the refresh token was not revoked or expired."
    )
    if missing:
        text += f" Absent from the cached token: {', '.join(missing)}."
    if flags:
        named = ", ".join(f"{flag} = true" for flag in flags)
        text += (
            f" Flags that bring them: {named} (config.toml; a flag such as channel_scopes can "
            "also be switched on by a more specific channel flag)."
        )
    return text


def _consent_required_error(cfg: BlumkinConfig | None, code: str) -> ScopeConsentRequiredError:
    """The error for AADSTS65001 or AADSTS65004: consent is missing, the sign-in itself is fine.

    `code` is the one the token endpoint sent (65004 means consent was declined).
    """
    facts = _consent_facts(cfg, code)  # once: it reads the token cache from the keychain
    error = ScopeConsentRequiredError(
        f"{facts} Run `blumkin auth login` on a TTY to grant it: no `auth logout` is needed, "
        "and a tenant admin may have to approve a permission that needs admin consent."
    )
    error.facts = facts
    return error


def _classify_get_token_error(exc: BaseException, cfg: BlumkinConfig | None = None) -> AuthError:
    """Map a non-interactive ``get_token`` failure to a typed auth error."""
    if isinstance(exc, OSError):
        # TimeoutError and most requests/httpx transport errors are OSError
        # subclasses — a real network problem, not a bad grant.
        return AuthTransientError(
            f"Microsoft token refresh hit a transient network error: {exc}. Safe to retry."
        )
    msg = str(exc)
    # MSAL/AAD use the standard OAuth2 (RFC 6749 §5.2) codes for a token-endpoint
    # outage - server_error / temporarily_unavailable - distinct from a dead grant
    # (issue #133 review: a plain HTTP 5xx must not read as "re-login").
    if "temporarily_unavailable" in msg or "server_error" in msg:
        return AuthTransientError(
            f"Microsoft token endpoint returned a transient error: {exc}. Safe to retry."
        )
    # Consent first: AADSTS65001 arrives wrapped in `invalid_grant`, which is not a dead grant.
    for consent_code in ("AADSTS65001", "AADSTS65004"):
        if consent_code in msg:
            return _consent_required_error(cfg, consent_code)
    if "invalid_grant" in msg or "AADSTS70008" in msg or "AADSTS700082" in msg:
        return AuthRequiredError(
            "Microsoft refresh token was revoked or expired. Run `blumkin auth login` "
            "on a TTY, then retry."
        )
    keychain_unlock.raise_if_unauthorized()
    return AuthRequiredError(
        keychain_unlock.explain_if_locked(
            "Silent token refresh failed",
            "Silent token refresh failed. Run `blumkin auth login` on a TTY "
            "(or unset BLUMKIN_NONINTERACTIVE), then retry.",
        )
    )


def _ensure_cache(cfg: BlumkinConfig) -> None:
    global _atexit_registered, _cache_bound_cfg, _cache_bound_key
    key = _cache_key(cfg)
    if _cache_bound_key == key:
        return
    _token_cache.deserialize("")
    cached = secret_store.read_text(cfg, "token_cache")
    if cached is not None:
        _token_cache.deserialize(cached)
    _cache_bound_cfg = cfg
    _cache_bound_key = key
    # Register once: save only the currently bound profile (never stale ones).
    if not _atexit_registered:
        atexit.register(_save_bound_token_cache_at_exit)
        _atexit_registered = True


def _granted_scopes_from_cache(
    raw: str | None, cfg: BlumkinConfig, requested: Iterable[str]
) -> frozenset[str]:
    """Bare scope names granted per the MSAL cache's ``AccessToken`` ``target`` claims.

    Empty when there is no cache yet — nothing to diff a fresh, never-logged-in
    profile against. MSAL's ``SerializableTokenCache`` never prunes, so an entry
    for a previously configured ``client_id`` (issue #133 review) or an earlier,
    wider ``effective_scopes(cfg)`` (issue #133 review, round 3 - e.g. a scope
    toggled off, or an Entra grant later shrunk) can linger in the same file. A
    scope only counts when it is both in an entry for the *active* client **and**
    still in ``requested`` - otherwise a stale entry could mask a real gap for
    the client's *current* configuration. Unlike the client_id filter, entries
    are **not** filtered by ``expires_on``: access tokens live ~1h and this is
    read by ``auth status`` / ``doctor`` without a refresh first, so excluding
    expired-but-current entries would report an empty (falsely reassuring) gap
    in the routine post-expiry steady state (issue #133 review, round 2) -
    Google's equivalent (``persisted_granted_scopes``, reading the token file)
    has no expiry filter either, for the same reason.

    Takes the already-read cache text (``raw``) rather than reading it itself,
    so ``status_dict`` does not pay for a second keyring round trip on top of
    its own read of the same secret. The *active* client_id for this filter is
    ``_active_client_id_for_entries`` rather than always ``cfg.client_id``
    directly - an ``ms_client_id`` vaulted-only-in-keychain profile (empty
    toml ``client_id``) or one that vaulted a *replacement* id while leaving
    the old value in ``config.toml`` (``app_secrets``'s documented
    leave-in-place default) both log in with the vaulted id, so filtering on
    the toml value alone could silently exclude every real cache entry,
    reporting zero granted scopes / capabilities for an otherwise fully
    working profile (issue #368 review, rounds 4-5). The extra keychain read
    only happens when the toml id does not already explain the cache's
    entries - a toml-configured profile whose entries match it (the common
    case) still costs ``status_dict`` exactly one keychain touch, per
    ``test_status_dict_touches_one_keychain_item_for_both_bundled_kinds``.
    """
    if raw is None:
        return frozenset()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError, OSError:
        return frozenset()
    entries = [
        entry for entry in (data.get("AccessToken") or {}).values() if isinstance(entry, dict)
    ]
    entry_client_ids = {entry.get("client_id") for entry in entries}
    active_client_id = _active_client_id_for_entries(cfg, entry_client_ids)
    requested_casefold = {s.casefold() for s in requested}
    scopes: set[str] = set()
    for entry in entries:
        if entry.get("client_id") != active_client_id:
            continue
        target = entry.get("target")
        if not isinstance(target, str):
            continue
        for raw in target.split():
            name = raw.rsplit("/", 1)[-1]
            if name.casefold() in requested_casefold:
                scopes.add(name)
    return frozenset(scopes)


def _load_auth_record(cfg: BlumkinConfig) -> AuthenticationRecord | None:
    raw = secret_store.read_text(cfg, "auth_record")
    if raw is None:
        return None
    try:
        return AuthenticationRecord.deserialize(raw)
    except Exception:
        return None


def _missing_scopes(requested: Iterable[str], granted: frozenset[str]) -> set[str]:
    """Requested scope names not present in ``granted`` (case-insensitive)."""
    granted_casefold = {g.casefold() for g in granted}
    return {s for s in requested if s.casefold() not in granted_casefold}


def _save_auth_record(cfg: BlumkinConfig, record: AuthenticationRecord) -> None:
    secret_store.write_text(cfg, "auth_record", record.serialize())


def _save_bound_token_cache_at_exit() -> None:
    """Persist the in-memory MSAL cache to the currently bound profile only."""
    if _cache_bound_cfg is None or not _token_cache.has_state_changed:
        return
    try:
        secret_store.write_text(_cache_bound_cfg, "token_cache", _token_cache.serialize())
    except OSError:
        # Avoid "Exception ignored" on atexit when the secret path is a symlink
        # or the filesystem rejects mode/write; process is already exiting.
        pass


def _short_scope(scope: str) -> str:
    """Collapse a Google scope URI to its trailing segment; other scopes pass through."""
    return scope.removeprefix("https://www.googleapis.com/auth/")

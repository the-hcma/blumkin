"""Abstract workspace provider surface (skill-shaped payloads)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from blumkin.providers.kind import ProviderKind
from blumkin.skills.calendar_writes import Recurrence


class WorkspaceProvider(Protocol):
    """Provider-agnostic ops used by the CLI.

    Implementations return the same ``dict`` payloads as today's skill modules so
    ``--json`` schemas stay stable when a Google adapter is added later.
    """

    @property
    def kind(self) -> ProviderKind: ...

    def account_email(self) -> str: ...

    def auth_login(self) -> None: ...

    def auth_logout(self) -> None: ...

    def auth_refresh(self) -> dict[str, Any]: ...

    def auth_status(self) -> dict[str, Any]: ...

    async def calendar_accept(
        self,
        *,
        event_id: str | None = None,
        today_pending: bool = False,
        comment: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_cancel(
        self, *, event_id: str, calendar: str | None = None
    ) -> dict[str, Any]: ...

    async def calendar_check(
        self,
        *,
        start_raw: str,
        duration: str | None = None,
        with_emails: Sequence[str] = (),
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_decline(
        self,
        *,
        event_id: str | None = None,
        today_pending: bool = False,
        comment: str | None = None,
        propose_start: str | None = None,
        propose_duration: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_tentative(
        self,
        *,
        event_id: str | None = None,
        today_pending: bool = False,
        comment: str | None = None,
        propose_start: str | None = None,
        propose_duration: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_create(
        self,
        *,
        subject: str,
        start_raw: str,
        all_day: bool = False,
        body: str | None = None,
        body_file: str | None = None,
        body_type: str = "text",
        calendar: str | None = None,
        duration: str | None = None,
        location: str | None = None,
        recurrence: Recurrence | None = None,
        remind_email: str | None = None,
        show_as: str | None = None,
        teams: bool = True,
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_freebusy(
        self,
        *,
        with_emails: list[str],
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]: ...

    async def calendar_get(
        self,
        *,
        event_id: str,
        body_type: str = "text",
        calendar: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_list(self) -> dict[str, Any]: ...

    async def calendar_organizer(self) -> str: ...

    async def calendar_remove_cancelled(self, *, event_id: str) -> dict[str, Any]: ...

    async def calendar_suggest(
        self,
        *,
        with_emails: list[str],
        start: datetime,
        end: datetime,
        duration: timedelta,
        window: str | None = None,
        treat_tentative: str = "busy",
        step: timedelta | None = None,
        limit: int = 10,
    ) -> dict[str, Any]: ...

    async def calendar_today(
        self,
        *,
        day: date | None = None,
        calendar: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_update(
        self,
        *,
        event_id: str,
        all_day: bool | None = None,
        body: str | None = None,
        body_file: str | None = None,
        body_type: str = "text",
        calendar: str | None = None,
        duration: str | None = None,
        end_raw: str | None = None,
        location: str | None = None,
        show_as: str | None = None,
        start_raw: str | None = None,
        subject: str | None = None,
        teams: bool | None = None,
        with_emails: list[str] | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def calendar_view(
        self,
        *,
        start: datetime,
        end: datetime,
        calendar: str | None = None,
    ) -> dict[str, Any]: ...

    async def chat_attachments_download(
        self,
        *,
        out: str,
        attachment_id: str | None = None,
        chat_id: str | None = None,
        download_all: bool = False,
        latest: bool = False,
        message_id: str | None = None,
        with_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def chat_attachments_list(
        self,
        *,
        chat_id: str | None = None,
        latest: bool = False,
        message_id: str | None = None,
        with_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def chat_delete(
        self, *, chat_id: str, expected_text: str, message_id: str
    ) -> dict[str, Any]: ...

    async def chat_react(
        self,
        *,
        chat_id: str,
        message_id: str,
        reaction: str,
        expected_text: str,
        remove: bool = False,
    ) -> dict[str, Any]: ...

    async def channel_last(
        self,
        *,
        team: str,
        channel: str,
        n: int = 5,
        replies: bool = False,
        before: str | None = None,
    ) -> dict[str, Any]: ...

    async def channel_watch(
        self,
        *,
        team: str,
        channel: str,
        since: str | None = None,
        timeout: float = 300.0,
        interval: float = 10.0,
    ) -> dict[str, Any]: ...

    async def channel_thread(
        self, *, team: str, channel: str, message_id: str
    ) -> dict[str, Any]: ...

    async def channel_attachments(
        self, *, team: str, channel: str, message_id: str
    ) -> dict[str, Any]: ...

    async def channel_attachments_download(
        self,
        *,
        team: str,
        channel: str,
        message_id: str,
        out: str,
        attachment_id: str | None = None,
        download_all: bool = False,
    ) -> dict[str, Any]: ...

    async def channel_draft(
        self,
        *,
        team: str,
        channel: str,
        text: str,
        reply_to: str | None = None,
        body_type: str | None = None,
        allow_mass_mention: bool = False,
    ) -> dict[str, Any]: ...

    async def channel_edit_draft(
        self,
        *,
        team: str,
        channel: str,
        message_id: str,
        text: str,
        reply_to: str | None = None,
        body_type: str | None = None,
    ) -> dict[str, Any]: ...

    async def channel_edit(self, *, draft_id: str) -> dict[str, Any]: ...

    async def channel_delete(
        self,
        *,
        team: str,
        channel: str,
        message_id: str,
        expected_text: str,
        reply_to: str | None = None,
    ) -> dict[str, Any]: ...

    async def channel_files_list(
        self,
        *,
        team: str,
        channel: str,
        path: str | None = None,
        drive_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def channel_files_mkdir(
        self, *, team: str, channel: str, path: str, drive_id: str | None = None
    ) -> dict[str, Any]: ...

    async def channel_create(
        self,
        *,
        team: str,
        name: str,
        description: str | None = None,
        kind: str = "standard",
        owner: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]: ...

    async def channel_members_list(self, *, team: str, channel: str) -> dict[str, Any]: ...

    async def channel_members_add(
        self, *, team: str, channel: str, user: str, role: str = "member", dry_run: bool = False
    ) -> dict[str, Any]: ...

    async def channel_members_remove(
        self, *, team: str, channel: str, user: str, dry_run: bool = False
    ) -> dict[str, Any]: ...

    async def channel_members_set_role(
        self, *, team: str, channel: str, user: str, role: str, dry_run: bool = False
    ) -> dict[str, Any]: ...

    async def team_members_list(self, *, team: str) -> dict[str, Any]: ...

    async def channel_list(self, *, team: str) -> dict[str, Any]: ...

    async def channel_react(
        self,
        *,
        team: str,
        channel: str,
        message_id: str,
        reaction: str,
        expected_text: str,
        remove: bool = False,
        reply_to: str | None = None,
    ) -> dict[str, Any]: ...

    async def channel_send(self, *, draft_id: str) -> dict[str, Any]: ...

    async def team_list(self) -> dict[str, Any]: ...

    async def chat_draft(
        self,
        *,
        text: str,
        with_name: str | Sequence[str] | None = None,
        chat_id: str | None = None,
        body_type: str | None = None,
        topic: str | None = None,
        attach: Sequence[str] | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def chat_edit(self, *, draft_id: str) -> dict[str, Any]: ...

    async def chat_edit_draft(
        self, *, chat_id: str, message_id: str, text: str, body_type: str | None = None
    ) -> dict[str, Any]: ...

    async def chat_find(self, *, with_name: str) -> dict[str, Any]: ...

    async def chat_last(
        self,
        *,
        with_name: str | None = None,
        chat_id: str | None = None,
        contains: str | None = None,
        n: int = 3,
        allow_partial: bool = False,
    ) -> dict[str, Any]: ...

    async def chat_send(self, *, draft_id: str) -> dict[str, Any]: ...

    async def chat_watch(
        self,
        *,
        with_name: str | None = None,
        chat_id: str | None = None,
        since: str | None = None,
        timeout: float = 300.0,
        interval: float = 10.0,
        allow_partial: bool = False,
    ) -> dict[str, Any]: ...

    async def docs_create(
        self,
        *,
        title: str,
        body: str | None = None,
        body_file: str | None = None,
        body_format: str = "markdown",
        folder: str | None = None,
    ) -> dict[str, Any]: ...

    async def docs_update(
        self,
        *,
        document_id: str,
        title: str | None = None,
        body: str | None = None,
        body_file: str | None = None,
        body_format: str = "markdown",
    ) -> dict[str, Any]: ...

    async def drive_download(self, *, item_id: str, out: str) -> dict[str, Any]: ...

    async def drive_export(self, *, item_id: str, to: str) -> dict[str, Any]: ...

    async def drive_get(self, *, item_id: str) -> dict[str, Any]: ...

    async def drive_list(
        self,
        *,
        folder_id: str | None = None,
        folder: str | None = None,
        query: str | None = None,
        order: str = "modified",
        top: int = 50,
    ) -> dict[str, Any]: ...

    async def drive_mkdir(self, *, path: str) -> dict[str, Any]: ...

    async def drive_move(
        self,
        *,
        item_id: str,
        dest_folder_id: str | None = None,
        dest_path: str | None = None,
        make_parents: bool = False,
    ) -> dict[str, Any]: ...

    async def drive_read(self, *, item_id: str) -> dict[str, Any]: ...

    async def drive_rename(self, *, item_id: str, name: str) -> dict[str, Any]: ...

    async def drive_upload(
        self,
        *,
        file: str,
        folder: str | None = None,
        folder_id: str | None = None,
        mime_type: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]: ...

    async def mail_attachments_download(
        self,
        *,
        message_id: str,
        out: str,
        attachment_id: str | None = None,
        download_all: bool = False,
    ) -> dict[str, Any]: ...

    async def mail_attachments_list(self, *, message_id: str) -> dict[str, Any]: ...

    async def mail_cancel_send(self, *, message_id: str) -> dict[str, Any]: ...

    async def mail_delete_draft(self, *, draft_id: str) -> dict[str, Any]: ...

    async def mail_draft(
        self,
        *,
        to: str | Sequence[str],
        subject: str,
        attach: Sequence[str] = (),
        bcc: str | Sequence[str] = (),
        body: str | None = None,
        body_file: str | None = None,
        body_type: str | None = None,
        cc: str | Sequence[str] = (),
        new_thread: bool = False,
        no_signature: bool = False,
    ) -> dict[str, Any]: ...

    async def mail_folders(self) -> dict[str, Any]: ...

    async def mail_forward(
        self,
        *,
        message_id: str,
        to: str,
        body: str | None = None,
        body_file: str | None = None,
        body_type: str | None = None,
        bcc: str | Sequence[str] | None = None,
        cc: str | Sequence[str] | None = None,
        no_signature: bool = False,
    ) -> dict[str, Any]: ...

    async def mail_get(self, *, message_id: str, body_type: str = "text") -> dict[str, Any]: ...

    async def mail_delete(self, *, message_ids: Sequence[str]) -> dict[str, Any]: ...

    async def mail_mark(
        self,
        *,
        message_ids: Sequence[str],
        read: bool | None = None,
        flagged: bool | None = None,
        importance: str | None = None,
    ) -> dict[str, Any]: ...

    async def mail_move(self, *, message_ids: Sequence[str], to: str) -> dict[str, Any]: ...

    async def mail_auto_reply(
        self,
        *,
        enable: bool | None = None,
        message: str | None = None,
        message_file: str | None = None,
        external_message: str | None = None,
        external_audience: str | None = None,
        start: date | None = None,
        until: date | None = None,
    ) -> dict[str, Any]: ...

    async def mail_inbox(
        self,
        *,
        top: int = 10,
        has_attachments: bool = False,
        importance: str | None = None,
        search: str | None = None,
        sender: str | None = None,
        since: datetime | None = None,
        subject: str | None = None,
        unread: bool = False,
        until: datetime | None = None,
    ) -> dict[str, Any]: ...

    async def mail_list(
        self,
        *,
        top: int = 10,
        folder: str | None = None,
        has_attachments: bool = False,
        importance: str | None = None,
        orderby: str | None = None,
        search: str | None = None,
        sender: str | None = None,
        since: datetime | None = None,
        subject: str | None = None,
        unread: bool = False,
        until: datetime | None = None,
    ) -> dict[str, Any]: ...

    async def mail_new(
        self, *, state: str | None, since: datetime, top: int = 50
    ) -> dict[str, Any]:
        """Inbox messages that arrived since `state`, and the state to use next.

        `{"items": [...], "state": "<opaque token>"}`. With no `state` it returns a fresh
        token (and the messages received since `since`). Raises
        `blumkin.mail_sync.MailSyncResetError` when `state` is no longer valid.
        """
        ...

    async def mail_reply(
        self,
        *,
        message_id: str,
        body: str | None = None,
        body_file: str | None = None,
        body_type: str | None = None,
        bcc: str | Sequence[str] | None = None,
        cc: str | Sequence[str] | None = None,
        reply_all: bool = False,
        no_signature: bool = False,
    ) -> dict[str, Any]: ...

    async def mail_search(
        self,
        *,
        query: str,
        top: int = 25,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]: ...

    async def mail_send_draft(self, *, draft_id: str) -> dict[str, Any]: ...

    async def mail_thread(
        self,
        *,
        message_id: str,
        full: bool = False,
        body_type: str = "text",
    ) -> dict[str, Any]: ...

    async def mail_update_draft(
        self,
        *,
        draft_id: str,
        attach: Sequence[str] = (),
        bcc: str | Sequence[str] | None = None,
        subject: str | None = None,
        body: str | None = None,
        body_file: str | None = None,
        body_type: str | None = None,
        cc: str | Sequence[str] | None = None,
        keep_quoted: bool = False,
        new_thread: bool = False,
        no_signature: bool = False,
        to: str | Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    async def meeting_get(self, *, event_id: str) -> dict[str, Any]: ...

    async def meeting_transcription(
        self, *, event_id: str, enable: bool = False
    ) -> dict[str, Any]: ...

    async def people_resolve(
        self,
        *,
        name: str | None = None,
        email: str | None = None,
        top: int = 10,
    ) -> dict[str, Any]: ...

    async def probe_mail_signature(self) -> bool | None:
        """Detect whether the mail client auto-inserts its own signature.

        ``True`` / ``False`` when known; ``None`` when the probe could not run.
        Not a skill - called from ``auth login`` / ``doctor`` to keep
        ``append_mail_signature`` from double-signing drafts.
        """
        ...

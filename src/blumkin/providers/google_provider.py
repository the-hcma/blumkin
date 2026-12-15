"""Google Workspace provider (calendar + mail reads MVP)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from blumkin.config import BlumkinConfig
from blumkin.providers import google_auth
from blumkin.providers.google import calendar as google_calendar
from blumkin.providers.google import chat as google_chat
from blumkin.providers.google import docs as google_docs
from blumkin.providers.google import drive as google_drive
from blumkin.providers.google import mail as google_mail
from blumkin.providers.google import mail_writes as google_mail_writes
from blumkin.providers.google import people as google_people
from blumkin.providers.google_http import build_api_service, execute
from blumkin.providers.kind import ProviderKind
from blumkin.skills.calendar_writes import Recurrence


class GoogleWorkspaceProvider:
    """Delegates supported Google skills; unsupported ops fail closed."""

    def __init__(self, config: BlumkinConfig) -> None:
        self._config = config

    def auth_login(self) -> None:
        google_auth.login(self._config)

    def auth_logout(self) -> None:
        google_auth.logout(self._config)

    def auth_refresh(self) -> dict[str, Any]:
        return google_auth.refresh_silent(self._config)

    def account_email(self) -> str:
        """Signed-in address via Gmail users.getProfile (no extra scope).

        Google's saved credential JSON carries no email, so this is a live call.
        Best-effort: callers use it for a display label and a doctor drift check,
        neither of which should fail because the network or a scope is missing.
        """
        try:
            creds = google_auth.get_credentials(
                self._config,
                allow_interactive=False,
                required_scopes=google_auth.MAIL_READ_SCOPES,
            )
            service = build_api_service("gmail", "v1", creds=creds, config=self._config)
            profile = execute(service.users().getProfile(userId="me"))
        except Exception:
            return ""
        return str(profile.get("emailAddress") or "").strip()

    def auth_status(self) -> dict[str, Any]:
        return google_auth.status_dict(self._config)

    async def calendar_accept(
        self,
        *,
        event_id: str | None = None,
        today_pending: bool = False,
        comment: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]:
        return await google_calendar.calendar_accept(
            event_id=event_id,
            today_pending=today_pending,
            comment=comment,
            tz_name=tz_name,
            config=self._config,
        )

    async def calendar_cancel(
        self, *, event_id: str, calendar: str | None = None
    ) -> dict[str, Any]:
        return await google_calendar.calendar_cancel(
            event_id=event_id, calendar=calendar, config=self._config
        )

    async def calendar_check(
        self,
        *,
        start_raw: str,
        duration: str | None = None,
        with_emails: Sequence[str] = (),
        tz_name: str | None = None,
    ) -> dict[str, Any]:
        from blumkin.booking_guard import slot_report

        return await slot_report(
            self,
            self._config,
            {
                "duration": duration,
                "start_raw": start_raw,
                "tz_name": tz_name,
                "with_emails": list(with_emails),
            },
        )

    async def calendar_decline(
        self,
        *,
        event_id: str | None = None,
        today_pending: bool = False,
        comment: str | None = None,
        propose_start: str | None = None,
        propose_duration: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]:
        return await google_calendar.calendar_decline(
            event_id=event_id,
            today_pending=today_pending,
            comment=comment,
            propose_start=propose_start,
            propose_duration=propose_duration,
            tz_name=tz_name,
            config=self._config,
        )

    async def calendar_tentative(
        self,
        *,
        event_id: str | None = None,
        today_pending: bool = False,
        comment: str | None = None,
        propose_start: str | None = None,
        propose_duration: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]:
        return await google_calendar.calendar_tentative(
            event_id=event_id,
            today_pending=today_pending,
            comment=comment,
            propose_start=propose_start,
            propose_duration=propose_duration,
            tz_name=tz_name,
            config=self._config,
        )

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
    ) -> dict[str, Any]:
        return await google_calendar.calendar_create(
            subject=subject,
            start_raw=start_raw,
            all_day=all_day,
            body=body,
            body_file=body_file,
            body_type=body_type,
            calendar=calendar,
            duration=duration,
            location=location,
            recurrence=recurrence,
            remind_email=remind_email,
            show_as=show_as,
            tz_name=tz_name,
            config=self._config,
        )

    async def calendar_freebusy(
        self,
        *,
        with_emails: list[str],
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        return await google_calendar.calendar_freebusy(
            with_emails=with_emails,
            start=start,
            end=end,
            config=self._config,
        )

    async def calendar_get(
        self,
        *,
        event_id: str,
        body_type: str = "text",  # Microsoft-only; ignored on Google
        calendar: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]:
        return await google_calendar.calendar_get(
            event_id=event_id,
            calendar=calendar,
            tz_name=tz_name,
            config=self._config,
        )

    async def calendar_list(self) -> dict[str, Any]:
        return await google_calendar.calendar_list(config=self._config)

    async def calendar_organizer(self) -> str:
        # "primary" is the signed-in account's own calendar, so no address lookup is needed.
        return "primary"

    async def calendar_remove_cancelled(self, *, event_id: str) -> dict[str, Any]:
        return await google_calendar.calendar_remove_cancelled(
            event_id=event_id, config=self._config
        )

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
    ) -> dict[str, Any]:
        return await google_calendar.calendar_suggest(
            with_emails=with_emails,
            start=start,
            end=end,
            duration=duration,
            window=window,
            treat_tentative=treat_tentative,
            step=step,
            limit=limit,
            config=self._config,
        )

    async def calendar_today(
        self,
        *,
        day: date | None = None,
        calendar: str | None = None,
        tz_name: str | None = None,
    ) -> dict[str, Any]:
        return await google_calendar.calendar_today(
            day=day, calendar=calendar, tz_name=tz_name, config=self._config
        )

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
    ) -> dict[str, Any]:
        return await google_calendar.calendar_update(
            event_id=event_id,
            all_day=all_day,
            body=body,
            body_file=body_file,
            body_type=body_type,
            calendar=calendar,
            duration=duration,
            end_raw=end_raw,
            location=location,
            show_as=show_as,
            start_raw=start_raw,
            subject=subject,
            teams=teams,
            with_emails=with_emails,
            tz_name=tz_name,
            config=self._config,
        )

    async def calendar_view(
        self,
        *,
        start: datetime,
        end: datetime,
        calendar: str | None = None,
    ) -> dict[str, Any]:
        return await google_calendar.calendar_view(
            start=start, end=end, calendar=calendar, config=self._config
        )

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
    ) -> dict[str, Any]:
        return await google_chat.chat_attachments_download(
            out=out,
            attachment_id=attachment_id,
            chat_id=chat_id,
            download_all=download_all,
            latest=latest,
            message_id=message_id,
            with_name=with_name,
            config=self._config,
        )

    async def chat_attachments_list(
        self,
        *,
        chat_id: str | None = None,
        latest: bool = False,
        message_id: str | None = None,
        with_name: str | None = None,
    ) -> dict[str, Any]:
        return await google_chat.chat_attachments_list(
            chat_id=chat_id,
            latest=latest,
            message_id=message_id,
            with_name=with_name,
            config=self._config,
        )

    async def chat_delete(
        self, *, chat_id: str, expected_text: str, message_id: str
    ) -> dict[str, Any]:
        return await google_chat.chat_delete(
            chat_id=chat_id, expected_text=expected_text, message_id=message_id, config=self._config
        )

    async def chat_react(
        self,
        *,
        chat_id: str,
        message_id: str,
        reaction: str,
        expected_text: str,
        remove: bool = False,
    ) -> dict[str, Any]:
        return self._channels_unsupported("chat react")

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
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel react")

    async def channel_watch(
        self,
        *,
        team: str,
        channel: str,
        since: str | None = None,
        timeout: float = 300.0,
        interval: float = 10.0,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel watch")

    async def channel_last(
        self,
        *,
        team: str,
        channel: str,
        n: int = 5,
        replies: bool = False,
        before: str | None = None,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel last")

    async def channel_edit_draft(
        self,
        *,
        team: str,
        channel: str,
        message_id: str,
        text: str,
        reply_to: str | None = None,
        body_type: str | None = None,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel edit-draft")

    async def channel_edit(self, *, draft_id: str) -> dict[str, Any]:
        return self._channels_unsupported("channel edit")

    async def channel_delete(
        self,
        *,
        team: str,
        channel: str,
        message_id: str,
        expected_text: str,
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel delete")

    async def channel_files_list(
        self,
        *,
        team: str,
        channel: str,
        path: str | None = None,
        drive_id: str | None = None,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel files list")

    async def channel_files_mkdir(
        self, *, team: str, channel: str, path: str, drive_id: str | None = None
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel files mkdir")

    async def channel_create(
        self,
        *,
        team: str,
        name: str,
        description: str | None = None,
        kind: str = "standard",
        owner: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel create")

    async def channel_members_list(self, *, team: str, channel: str) -> dict[str, Any]:
        return self._channels_unsupported("channel members list")

    async def channel_members_add(
        self, *, team: str, channel: str, user: str, role: str = "member", dry_run: bool = False
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel members add")

    async def channel_members_remove(
        self, *, team: str, channel: str, user: str, dry_run: bool = False
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel members remove")

    async def channel_members_set_role(
        self, *, team: str, channel: str, user: str, role: str, dry_run: bool = False
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel members set role")

    async def team_members_list(self, *, team: str) -> dict[str, Any]:
        return self._channels_unsupported("team members list")

    async def channel_thread(self, *, team: str, channel: str, message_id: str) -> dict[str, Any]:
        return self._channels_unsupported("channel thread")

    async def channel_attachments(
        self, *, team: str, channel: str, message_id: str
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel attachments")

    async def channel_attachments_download(
        self,
        *,
        team: str,
        channel: str,
        message_id: str,
        out: str,
        attachment_id: str | None = None,
        download_all: bool = False,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel attachments download")

    async def channel_draft(
        self,
        *,
        team: str,
        channel: str,
        text: str,
        reply_to: str | None = None,
        body_type: str | None = None,
        allow_mass_mention: bool = False,
    ) -> dict[str, Any]:
        return self._channels_unsupported("channel draft")

    async def channel_list(self, *, team: str) -> dict[str, Any]:
        return self._channels_unsupported("channel list")

    async def channel_send(self, *, draft_id: str) -> dict[str, Any]:
        return self._channels_unsupported("channel send")

    async def team_list(self) -> dict[str, Any]:
        return self._channels_unsupported("team list")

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
    ) -> dict[str, Any]:
        if user_id:
            return self._channels_unsupported("chat draft --user-id")
        if attach:
            return self._channels_unsupported("chat draft --attach")
        return await google_chat.chat_draft(
            text=text,
            with_name=with_name,
            chat_id=chat_id,
            body_type=body_type,
            topic=topic,
            config=self._config,
        )

    async def chat_edit(self, *, draft_id: str) -> dict[str, Any]:
        return await google_chat.chat_edit(draft_id=draft_id, config=self._config)

    async def chat_edit_draft(
        self, *, chat_id: str, message_id: str, text: str, body_type: str | None = None
    ) -> dict[str, Any]:
        return await google_chat.chat_edit_draft(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            body_type=body_type,
            config=self._config,
        )

    async def chat_find(self, *, with_name: str) -> dict[str, Any]:
        return await google_chat.chat_find(with_name=with_name, config=self._config)

    async def chat_last(
        self,
        *,
        with_name: str | None = None,
        chat_id: str | None = None,
        contains: str | None = None,
        n: int = 3,
        allow_partial: bool = False,
    ) -> dict[str, Any]:
        return await google_chat.chat_last(
            with_name=with_name,
            chat_id=chat_id,
            contains=contains,
            n=n,
            allow_partial=allow_partial,
            config=self._config,
        )

    async def chat_send(self, *, draft_id: str) -> dict[str, Any]:
        return await google_chat.chat_send(draft_id=draft_id, config=self._config)

    async def chat_watch(
        self,
        *,
        with_name: str | None = None,
        chat_id: str | None = None,
        since: str | None = None,
        timeout: float = 300.0,
        interval: float = 10.0,
        allow_partial: bool = False,
    ) -> dict[str, Any]:
        # Google's reads block the event loop, so a watch could not honour its timeout.
        return self._channels_unsupported("chat watch")

    async def docs_create(
        self,
        *,
        title: str,
        body: str | None = None,
        body_file: str | None = None,
        body_format: str = "markdown",
        folder: str | None = None,
    ) -> dict[str, Any]:
        return await google_docs.docs_create(
            title=title,
            body=body,
            body_file=body_file,
            body_format=body_format,
            folder=folder,
            config=self._config,
        )

    async def docs_update(
        self,
        *,
        document_id: str,
        title: str | None = None,
        body: str | None = None,
        body_file: str | None = None,
        body_format: str = "markdown",
    ) -> dict[str, Any]:
        return await google_docs.docs_update(
            document_id=document_id,
            title=title,
            body=body,
            body_file=body_file,
            body_format=body_format,
            config=self._config,
        )

    async def drive_download(self, *, item_id: str, out: str) -> dict[str, Any]:
        return await google_drive.drive_download(item_id=item_id, out=out, config=self._config)

    async def drive_export(self, *, item_id: str, to: str) -> dict[str, Any]:
        return await google_drive.drive_export(item_id=item_id, to=to, config=self._config)

    async def drive_get(self, *, item_id: str) -> dict[str, Any]:
        return await google_drive.drive_get(item_id=item_id, config=self._config)

    async def drive_list(
        self,
        *,
        folder_id: str | None = None,
        folder: str | None = None,
        query: str | None = None,
        order: str = "modified",
        top: int = 50,
    ) -> dict[str, Any]:
        return await google_drive.drive_list(
            folder_id=folder_id,
            folder=folder,
            query=query,
            order=order,
            top=top,
            config=self._config,
        )

    async def drive_mkdir(self, *, path: str) -> dict[str, Any]:
        return await google_drive.drive_mkdir(path=path, config=self._config)

    async def drive_move(
        self,
        *,
        item_id: str,
        dest_folder_id: str | None = None,
        dest_path: str | None = None,
        make_parents: bool = False,
    ) -> dict[str, Any]:
        return await google_drive.drive_move(
            item_id=item_id,
            dest_folder_id=dest_folder_id,
            dest_path=dest_path,
            make_parents=make_parents,
            config=self._config,
        )

    async def drive_read(self, *, item_id: str) -> dict[str, Any]:
        return await google_drive.drive_read(item_id=item_id, config=self._config)

    async def drive_rename(self, *, item_id: str, name: str) -> dict[str, Any]:
        return await google_drive.drive_rename(item_id=item_id, name=name, config=self._config)

    async def drive_upload(
        self,
        *,
        file: str,
        folder: str | None = None,
        folder_id: str | None = None,
        mime_type: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        return await google_drive.drive_upload(
            file=file,
            folder=folder,
            folder_id=folder_id,
            mime_type=mime_type,
            name=name,
            config=self._config,
        )

    @property
    def kind(self) -> ProviderKind:
        return ProviderKind.GOOGLE

    async def mail_attachments_download(
        self,
        *,
        message_id: str,
        out: str,
        attachment_id: str | None = None,
        download_all: bool = False,
    ) -> dict[str, Any]:
        return await google_mail.mail_attachments_download(
            message_id=message_id,
            out=out,
            attachment_id=attachment_id,
            download_all=download_all,
            config=self._config,
        )

    async def mail_attachments_list(self, *, message_id: str) -> dict[str, Any]:
        return await google_mail.mail_attachments_list(message_id=message_id, config=self._config)

    async def mail_cancel_send(self, *, message_id: str) -> dict[str, Any]:
        # Deliberate, not a TODO: Gmail's API has no deferred-delivery hook (issue
        # #365's ask #4 explicitly scopes this to Microsoft/Exchange), so there is
        # never anything held in an outbox to cancel here - the confirm cooldown
        # before send-draft is Gmail's whole safety net.
        raise ValueError(
            "mail cancel-send not supported for provider=google "
            "(Gmail has no deferred-delivery hold to cancel; the confirm cooldown "
            "before send-draft is the safety net for this provider)"
        )

    async def mail_canonical_draft_id(self, *, draft_id: str) -> str:
        return await google_mail_writes.mail_canonical_draft_id(
            draft_id=draft_id, config=self._config
        )

    async def mail_delete_draft(self, *, draft_id: str) -> dict[str, Any]:
        return await google_mail_writes.mail_delete_draft(draft_id=draft_id, config=self._config)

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
    ) -> dict[str, Any]:
        return await google_mail_writes.mail_draft(
            to=to,
            subject=subject,
            attach=attach,
            bcc=bcc,
            body=body,
            body_file=body_file,
            body_type=body_type,
            cc=cc,
            new_thread=new_thread,
            no_signature=no_signature,
            config=self._config,
        )

    async def mail_folders(self) -> dict[str, Any]:
        return await google_mail.mail_folders(config=self._config)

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
    ) -> dict[str, Any]:
        return await google_mail_writes.mail_forward(
            message_id=message_id,
            to=to,
            body=body,
            body_file=body_file,
            body_type=body_type,
            bcc=bcc,
            cc=cc,
            no_signature=no_signature,
            config=self._config,
        )

    async def mail_get(self, *, message_id: str, body_type: str = "text") -> dict[str, Any]:
        return await google_mail.mail_get(
            message_id=message_id, body_type=body_type, config=self._config
        )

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
    ) -> dict[str, Any]:
        if has_attachments or importance is not None:
            return self._unsupported("mail --has-attachments/--importance filters")
        return await google_mail.mail_inbox(
            top=top,
            search=search,
            sender=sender,
            since=since,
            subject=subject,
            unread=unread,
            until=until,
            config=self._config,
        )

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
    ) -> dict[str, Any]:
        if has_attachments or importance is not None:
            return self._unsupported("mail --has-attachments/--importance filters")
        return await google_mail.mail_list(
            top=top,
            folder=folder,
            orderby=orderby,
            search=search,
            sender=sender,
            since=since,
            subject=subject,
            unread=unread,
            until=until,
            config=self._config,
        )

    async def mail_new(
        self, *, state: str | None, since: datetime, top: int = 50
    ) -> dict[str, Any]:
        return await google_mail.mail_new(state=state, since=since, top=top, config=self._config)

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
    ) -> dict[str, Any]:
        return await google_mail_writes.mail_reply(
            message_id=message_id,
            body=body,
            body_file=body_file,
            body_type=body_type,
            bcc=bcc,
            cc=cc,
            reply_all=reply_all,
            no_signature=no_signature,
            config=self._config,
        )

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
    ) -> dict[str, Any]:
        return await google_mail_writes.mail_auto_reply(
            enable=enable,
            message=message,
            message_file=message_file,
            external_message=external_message,
            external_audience=external_audience,
            start=start,
            until=until,
            config=self._config,
        )

    async def mail_delete(self, *, message_ids: Sequence[str]) -> dict[str, Any]:
        return await google_mail_writes.mail_delete(message_ids=message_ids, config=self._config)

    async def mail_mark(
        self,
        *,
        message_ids: Sequence[str],
        read: bool | None = None,
        flagged: bool | None = None,
        importance: str | None = None,
    ) -> dict[str, Any]:
        return await google_mail_writes.mail_mark(
            message_ids=message_ids,
            read=read,
            flagged=flagged,
            importance=importance,
            config=self._config,
        )

    async def mail_move(self, *, message_ids: Sequence[str], to: str) -> dict[str, Any]:
        return await google_mail_writes.mail_move(
            message_ids=message_ids, to=to, config=self._config
        )

    async def mail_search(
        self,
        *,
        query: str,
        top: int = 25,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        return await google_mail.mail_search(
            query=query, top=top, since=since, until=until, config=self._config
        )

    async def mail_send_draft(self, *, draft_id: str) -> dict[str, Any]:
        return await google_mail_writes.mail_send_draft(draft_id=draft_id, config=self._config)

    async def mail_thread(
        self, *, message_id: str, full: bool = False, body_type: str = "text"
    ) -> dict[str, Any]:
        return await google_mail.mail_thread(
            message_id=message_id, full=full, body_type=body_type, config=self._config
        )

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
    ) -> dict[str, Any]:
        return await google_mail_writes.mail_update_draft(
            draft_id=draft_id,
            attach=attach,
            bcc=bcc,
            subject=subject,
            body=body,
            body_file=body_file,
            body_type=body_type,
            cc=cc,
            keep_quoted=keep_quoted,
            new_thread=new_thread,
            no_signature=no_signature,
            to=to,
            config=self._config,
        )

    async def meeting_get(self, *, event_id: str) -> dict[str, Any]:
        return self._meeting_unsupported("meeting get")

    async def meeting_transcription(self, *, event_id: str, enable: bool = False) -> dict[str, Any]:
        return self._meeting_unsupported("meeting transcription")

    async def people_resolve(
        self,
        *,
        name: str | None = None,
        email: str | None = None,
        top: int = 10,
    ) -> dict[str, Any]:
        return await google_people.people_resolve(
            name=name, email=email, top=top, config=self._config
        )

    async def probe_mail_signature(self) -> bool | None:
        # Gmail's send-as signature is not auto-inserted into API-created drafts,
        # so blumkin's [mail.signature] is the only one in play - never suppress it.
        return False

    def _meeting_unsupported(self, op: str) -> dict[str, Any]:
        # Deliberate, not a TODO: Meet REST + transcript scopes are out of scope
        # for the parity milestone (docs/DECISIONS.md D8).
        raise ValueError(
            f"{op} not supported for provider=google "
            "(Meet get/transcription is intentionally not implemented; see docs/DECISIONS.md D8)"
        )

    def _channels_unsupported(self, op: str) -> dict[str, Any]:
        raise ValueError(f"{op} is Microsoft Teams only; not supported for provider=google")

    def _unsupported(self, op: str) -> dict[str, Any]:
        raise ValueError(f"{op} not supported for provider=google yet")

# Outbound message policy

Blumkin validates composed mail and chat text against profile-scoped policy rules before saving a draft or calling a provider. Stored chat drafts are revalidated before send/edit, and mail subjects are checked when drafts are created or updated.

The initial rules reject em/en dash characters and HTML character references, and honor client-side automatic mail signatures to avoid appending a duplicate Blumkin signature.

Rules are configured under `[profiles.<name>.message_policy]` in `config.toml`:

```toml
[profiles.work.message_policy]
forbid_double_signature = true
forbid_html_in_text = true
forbid_mass_mentions = true
forbid_unicode_dashes = true
honor_client_signature_suppression = true
require_configured_mail_font = true
require_consistent_mail_format = true
require_formatting_for_structured_chat = true
require_teams_link = true
require_threaded_replies = true
```

Every rule defaults to `true`; set one to `false` to disable it for the profile. The full set is `forbid_double_signature`, `forbid_html_in_text`, `forbid_mass_mentions`, `forbid_unicode_dashes`, `honor_client_signature_suppression`, `require_configured_mail_font`, `require_consistent_mail_format`, `require_formatting_for_structured_chat`, `require_teams_link` and `require_threaded_replies`.

`forbid_html_in_text` applies to `chat draft`, `chat edit-draft`, `channel draft` and `channel edit-draft` on Microsoft (Teams) profiles with the default `--body-type text` (Google Chat profiles do not apply it). It is checked first, before any mention, team or channel lookup, and again when a stored draft is sent or edited. A text body is sent as typed, so Teams would show tags such as `<p>`, `<b>`, `<br>`, `<a href=...>` or `<ul>` to every reader; the draft is refused with a message to pass `--body-type html` to send the markup as formatting, or to remove the tags (`--body-type markdown` renders Markdown and shows raw HTML literally, so it is for a body rewritten in Markdown). `a < b` and an email-style `<name@example.com>` are not tags and pass. Every draft also prints its body type (`text` is sent as plain text, the others as HTML) so it is seen before `--yes`.

`forbid_mass_mentions` refuses `@[channel]` and `@[team]` in a `channel draft`, because they notify every member. Pass `--allow-mass-mention` on that one draft to mean it, or set the rule to `false` to allow them for the profile. The draft then lists the mass mention among who will be notified. Mass mentions do not exist in chats and are always refused there.

`forbid_unicode_dashes` rejects `—`, `–`, `&mdash;`, `&ndash;`, and numeric HTML references for those characters; use the ASCII hyphen (`-`) instead.

`honor_client_signature_suppression` prevents Blumkin from appending `[mail.signature]` when `mail.signature.client_appends_signature` is enabled or the Outlook signature probe detected a client-generated signature. A disallowed character in the configured signature is reported as a signature configuration error.

`forbid_double_signature` refuses a mail body whose last lines are already a sign-off (the configured `[mail.signature]` name, its first name, or a line of the configured signature) while Blumkin is about to append that signature. Drop the sign-off from the body, or pass `--no-signature`. It does not apply when the signature is suppressed or disabled.

`require_configured_mail_font` applies to HTML mail on every compose path (`mail draft`, `mail update-draft`, `mail reply`, `mail forward`). Every message is built in one effective font: `preferences.font_name` / `font_size` (the profile's, else the top-level table's), else the built-in default, Calibri 11pt. The body and the signature are wrapped in it, so text that declares no font renders in it. A body that declares another family or size is refused with an error that names the rule, the offending font and the effective one; the fix is to remove the font from the body, or to change the preference. A declaration equal to the effective font passes (a list counts by its first family, and `14.6667px` is `11pt`). Quoted history in a reply or forward is not rewritten and not checked. Chat and channel messages are not covered: Teams renders them in its own font and ignores a declared family, so there is nothing to enforce.

`require_consistent_mail_format` applies to HTML mail. It refuses a body that mixes font families or font sizes, and a body that fakes paragraph spacing with consecutive `<br>` tags instead of separate `<p>` paragraphs. Markdown and the default body type already render paragraphs as `<p>`. Fonts are the ones the text renders in, inherited down the HTML: unstyled text takes the `preferences.font_name` / `font_size` wrapper's font, text with no font set at all counts as the client default, so with no preference wrapper a body that sets a family on some elements and a size on others is mixed, `inherit` and `unset` keep the parent's font while `initial` and `revert` go back to the client default, `!important` is ignored, and the `font` shorthand and font lists (first family) are read. The signature is joined to the body with one blank line, is not checked against these rules (it is your own template), and is wrapped in the body's own font when the body sets one family and one size explicitly throughout, else in the preference font. HTML mail is already the default (`preferences.html_email`); `--body-type text` stays an explicit opt-out.

`require_formatting_for_structured_chat` applies to `chat draft`, `chat edit-draft` and `channel draft` on Microsoft (Teams) profiles with the default `--body-type text`. Google Chat profiles send plain text only: `--body-type markdown` and `html` are refused there and this rule is not applied. Teams shows a plain-text message with its paragraphs run together and its indentation lost, so a body with more than one blank-line-separated section and a list marker (`-`, `*`, `1.`), a `#` heading, a code fence or an indented block is refused with a message to use `--body-type markdown`. A short single-section message is never refused. `--body-type markdown` renders the body to HTML and `--body-type html` is reduced to what Teams supports (paragraphs, headings, lists, bold, italic, underline, strike, `http(s)` and `mailto` links, `pre`, `code`, `blockquote`, `br`; other tags are dropped with their text kept, `script` and `style` lose their content, and every attribute but a safe `href` is removed). The draft keeps the body type, and `chat send` and `chat edit` post it as HTML; the dash rule runs on the rendered body.

`require_teams_link` applies to `calendar update --with`: it refuses to invite attendees to an event that has no Teams link. Pass `--teams` to attach a Teams meeting in the same update, or `--no-teams` to confirm an offline meeting. All-day events and personal Microsoft accounts are exempt. It applies to Microsoft profiles only: a Google profile is not checked, because the Google provider has no equivalent check yet. `calendar create` attaches a Teams meeting by default and never notifies anyone, so the rule is enforced at the step that adds attendees.

`require_threaded_replies` steers replies towards `mail reply` and `mail forward`. A reply typed as a fresh `mail draft` does not join the original conversation: the recipient sees a new thread with no quoted original, and the recipients inherited from the original are lost. `mail draft` is refused when the subject starts with `RE:`, `FW:` or `Fwd:`, or when the mailbox already has a message with the same subject (reply and forward markers, letter case and extra spaces are ignored; other punctuation must match) sent by or to one of the draft's recipients, counting To, Cc and Bcc on the draft (a recipient typed as `Name <address>` counts by its address) and the sender, To, Cc and Bcc on the old message. Your own address never counts, so copying yourself matches nothing. The refusal names the fix: `mail reply --id ...` (`--all` for reply-all) or `mail forward --id ...`. Pass `--new-thread` on `mail draft` for a deliberate new conversation; the draft output then says so. `mail update-draft` keeps a reply or forward draft threaded: a draft counts as a reply when its subject has a marker or the provider reports `In-Reply-To` / `References` headers (a reply in another language has no English marker), and for it a subject change that changes the text, or drops the marker it had, is refused, and so is a reply marker added to a draft that is not a reply, unless `--new-thread` is passed. The mailbox lookup is read-only and bounded to 10 eligible matches (Microsoft reads one page of 50 subject matches because Graph cannot filter a search by folder, then drops drafts and junk; Gmail leaves drafts out in the query itself): it searches the subject field only, for the words of the draft's subject (punctuation is dropped so it is never read as search syntax), and compares the subject exactly afterwards, and it ignores drafts and the Drafts, Deleted Items and Junk Email folders on Microsoft (found by well-known folder id, so a localized mailbox works; a subfolder of Deleted Items is not excluded) and drafts, Trash and Spam on Google; if Graph or Gmail cannot be reached the draft goes ahead and the output carries a `thread_check` note saying the check was skipped. It applies to Microsoft and Google profiles.

`mail send-draft` does not re-fetch and revalidate a draft that may have been edited outside Blumkin; validation applies to text authored or updated through Blumkin.

Unknown keys in `[profiles.<name>.message_policy]` are rejected so misspelled rules cannot silently fall back to defaults.

The policy module is the shared extension point for future outbound composition rules.

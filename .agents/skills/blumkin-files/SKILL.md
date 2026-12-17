---
name: blumkin-files
description: >-
  Files and documents through the blumkin CLI: list, read, download, export, upload and organize drive items (Google Drive or OneDrive), read a local PDF, Word, Excel or image with OCR, and create or update a document.
---
# Blumkin files and documents

Part of the `blumkin` skill set: read the `blumkin` skill first for the cold start (binary, profiles, auth), the confirmation rule for anything that notifies someone, and the authoring style. Every command here is run as `blumkin ...` on `PATH`; add `--json` where the command takes it (`blumkin COMMAND --help` says; `secret run` and `secret copy` do not).

## Drive

- Drive (Google Drive or OneDrive): read with `blumkin drive list --folder "Name" --order name --json` (`--order` is `modified`, the default, or `name`), `drive get --id ID --json`, `drive read --id ID --json` (Google only), `drive download --id ID --out ./downloads/`, `drive export --id ID --to ./doc.pdf`; organize with `drive mkdir --path "A/B" --yes`, `drive move --id ID --to "A/B" --yes` (or `--to-id FOLDER_ID`; `--make-parents` creates the destination path when it is missing) and `drive rename`. Send a local file up with `blumkin drive upload --file ./avatar.png --folder "Profile" --yes --json` (optional `--name`, `--folder-id`, `--mime-type`; it returns the id and web link). Upload copies a file off this machine, so upload only a file the user named for that purpose and confirm the file and the destination folder with them first; blumkin refuses its own config directory and well-known credential places (`~/.ssh`, `~/.aws`, `.env` files and the like), so never try to route around that. It never replaces a file and refuses a name already taken in the folder, so on a name clash choose another `--name` or folder instead of retrying. Downloads and exports are saved as new private files (mode 0600) and never overwrite one.

## Local documents and OCR

- Local document reads: `blumkin docs read --path ./agenda.pdf --json` (or `./contract.docx`, `./report.xlsx`, or an image like `./whiteboard.png`). Use this after `drive download`, `drive export`, `mail attachments download`, or `chat attachments download` when you need the contents of a file already on disk. Do **not** `pip install` anything ad hoc.
  - PDF: optional `--pages 1-3` and `--ocr` (OCR is only for PDF, is slower, and needs the `ocr` extra plus `tesseract` and `poppler` on PATH; PDF text itself needs no extra).
  - XLSX: optional `--sheet Summary` or a 1-based sheet index.
  - Images (`.png`/`.jpg`/`.jpeg`/`.tif`/`.tiff`/`.bmp`/`.webp`): always OCR'd - there's no text layer to fall back to, so `--ocr` is implicit and cannot be passed. Only needs the `ocr` extra and `tesseract` (not `pdf`/`poppler`, which are PDF-only).
  - `--json` shape: `{ok, path, kind, pages: [{index, text, tables, sheet?}], ocr_used, injection_warning}`. `injection_warning` is `null` unless a heuristic prompt-injection scan flags the extracted text (advisory only - never blocks the read); the human formatter shows a matching `⚠️ POSSIBLE PROMPT INJECTION DETECTED` banner.
  - Safety caps: files over 25 MB are refused, and extracted output over 1 MB fails closed with a usage error.
  - Missing extras fail closed with actionable messages such as `docs read --ocr needs the ocr extra: <install command for your install method>`.

## Create and update

Documents and discovery: `blumkin docs create --title "Name" --body-file ./draft.md --json` creates a document from Markdown or plain text (add `--folder "Path"`; it notifies no one, so no `--yes`), and `blumkin docs update --id ID --body-file ./draft.md --json` re-renders a document blumkin created in place, replacing the whole body (manual edits made since are overwritten). `blumkin capabilities --json` says which service families the active profile can use now, from cached config and token scopes, without probing the provider; a family can read `true` while its API is switched off in the Google Cloud project, which then fails with a `graph_error` and a hint to enable it. `blumkin skills describe calendar.create --json` shows one skill's arguments, scopes and mutate or notify flags.

More options: `blumkin docs create --title "Name" --body "# Heading" --format markdown --json` takes the content inline and says how to parse it (`markdown` or `text`), `blumkin docs update --id ID --body "text" --format text --json` does the same on update, and `blumkin drive list --query "invoice" --top 20 --json` searches by name or text and caps the items (`--top 0` removes the cap).

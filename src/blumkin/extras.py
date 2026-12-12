"""Optional extras (`ocr`, `xlsx`): what each unlocks, whether it is present, how to add it.

`pdf` is a core dependency now (reading a PDF's text layer is the core of `receipts`), and the
`pdf` extra stays only as a no-op alias for old install lines. The install hint names the
command for how this copy was installed: `uv tool install -e '.[ocr]'` refuses a pipx install
and means nothing for a non-editable one.
"""

from __future__ import annotations

import importlib.util
import shlex
import shutil
import sys
from dataclasses import dataclass

from blumkin.install_method import (
    METHOD_EDITABLE_PIPX,
    METHOD_EDITABLE_UV,
    METHOD_PIPX,
    METHOD_SOURCE_CHECKOUT,
    METHOD_UV_TOOL,
    Install,
    detect_install,
)


@dataclass(frozen=True, slots=True)
class Extra:
    """One optional extra: its modules, its system binaries and what it unlocks."""

    binaries: tuple[str, ...]
    modules: tuple[str, ...]
    name: str
    unlocks: str


EXTRAS: tuple[Extra, ...] = (
    Extra(
        binaries=("tesseract", "pdfinfo", "pdftoppm"),
        modules=("pytesseract", "pdf2image", "PIL"),
        name="ocr",
        unlocks="reading a scanned PDF and a photo of a receipt (also needs tesseract and poppler)",
    ),
    Extra(
        binaries=(),
        modules=("onepassword",),
        name="onepassword",
        unlocks="`secret run`, `secret put`, `secret copy` and `secret list` (1Password)",
    ),
    Extra(
        binaries=(),
        modules=("openpyxl",),
        name="xlsx",
        unlocks="`docs read` on a spreadsheet",
    ),
)


def extras_report() -> list[dict[str, object]]:
    """One row per extra for `doctor`: whether its modules and binaries are present."""
    rows: list[dict[str, object]] = []
    for extra in EXTRAS:
        missing_modules = [name for name in extra.modules if not _module_present(name)]
        missing_binaries = [name for name in extra.binaries if shutil.which(name) is None]
        rows.append(
            {
                "installed": not missing_modules,
                "missing_binaries": missing_binaries,
                "missing_modules": missing_modules,
                "name": extra.name,
                "unlocks": extra.unlocks,
            }
        )
    return rows


def install_command(extras: tuple[str, ...], install: Install | None = None) -> str:
    """The command that adds ``extras`` to the way this blumkin was installed.

    A forced reinstall keeps only the extras it names, so the extras already installed ride
    along: adding `ocr` must not quietly drop `xlsx`.
    """
    found = detect_install() if install is None else install
    wanted = sorted({*extras, *_installed_extras()})
    spec = ",".join(wanted)
    checkout = str(found.checkout.path) if found.checkout is not None else "."
    if found.method == METHOD_PIPX:
        return f"pipx install --force {shlex.quote(f'blumkin[{spec}]')}"
    if found.method == METHOD_UV_TOOL:
        return f"uv tool install --force {shlex.quote(f'blumkin[{spec}]')}"
    if found.method == METHOD_EDITABLE_PIPX:
        return f"pipx install --editable --force {shlex.quote(f'{checkout}[{spec}]')}"
    if found.method == METHOD_EDITABLE_UV:
        return f"uv tool install -e {shlex.quote(f'{checkout}[{spec}]')} --force"
    if found.method == METHOD_SOURCE_CHECKOUT:
        flags = " ".join(f"--extra {name}" for name in wanted)
        return f"uv sync --project {shlex.quote(checkout)} {flags}"
    return f"pip install {shlex.quote(f'blumkin[{spec}]')}"


def missing_extra_hint(extra: str, *, needs: str) -> str:
    """`<needs> needs the <extra> extra: <command>` for the detected install method."""
    return f"{needs} needs the {extra} extra: {install_command((extra,))}"


def _module_present(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ImportError, ValueError:
        return False


def _installed_extras() -> list[str]:
    """Extras whose modules are present; `keychain` too off macOS (core there)."""
    names = [extra.name for extra in EXTRAS if all(_module_present(m) for m in extra.modules)]
    if sys.platform != "darwin" and _module_present("keyring"):
        names.append("keychain")
    return names

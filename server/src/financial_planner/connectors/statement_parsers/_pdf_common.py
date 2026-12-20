"""Shared bounded PDF text extraction for statement parsers.

Centralizes file-size/regular-file checks, page caps, character budgets, and `pdfplumber` error
handling across all PDF statement parsers so each parser stays focused on format-specific rules.
"""

from __future__ import annotations

import stat
from pathlib import Path


def extract_pdf_pages_bounded(
    path: Path,
    *,
    max_bytes: int,
    max_pages: int,
    max_chars: int | None = None,
    skip_blank_pages: bool = True,
    reject_over_max_chars: bool = False,
    require_regular_file_lstat: bool = False,
) -> list[str] | None:
    """Extract per-page text from a local PDF under strict byte, page, and character caps.

    Returns ``None`` on missing/unreadable/oversized files, missing ``pdfplumber``,
    or extraction errors.
    """
    try:
        st = path.lstat() if require_regular_file_lstat else path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
    except OSError:
        return None

    try:
        import pdfplumber  # noqa: PLC0415

        chunks: list[str] = []
        total_chars = 0
        with pdfplumber.open(str(path)) as pdf:
            for idx, page in enumerate(pdf.pages):
                if idx >= max_pages:
                    break
                page_text = page.extract_text() or ""
                if skip_blank_pages and not page_text.strip():
                    continue
                total_chars += len(page_text)
                if max_chars is not None and reject_over_max_chars and total_chars > max_chars:
                    return None
                chunks.append(page_text)
                if max_chars is not None and not reject_over_max_chars and total_chars >= max_chars:
                    break
    except Exception:  # noqa: BLE001
        return None
    return chunks


def extract_pdf_text_bounded(
    path: Path,
    *,
    max_bytes: int,
    max_pages: int,
    max_chars: int | None = None,
    join_sep: str = "\n\n",
    skip_blank_pages: bool = True,
    reject_over_max_chars: bool = False,
    require_regular_file_lstat: bool = False,
    require_non_empty: bool = True,
) -> str | None:
    """Extract joined text from a local PDF under strict byte, page, and character caps."""
    chunks = extract_pdf_pages_bounded(
        path,
        max_bytes=max_bytes,
        max_pages=max_pages,
        max_chars=max_chars,
        skip_blank_pages=skip_blank_pages,
        reject_over_max_chars=reject_over_max_chars,
        require_regular_file_lstat=require_regular_file_lstat,
    )
    if chunks is None:
        return None
    full_text = join_sep.join(chunks)
    if max_chars is not None and not reject_over_max_chars:
        full_text = full_text[:max_chars]
    if require_non_empty and not full_text.strip():
        return None
    return full_text

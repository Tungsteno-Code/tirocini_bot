"""Telegram message formatting (company-recap-first cards) and 4096-char chunking."""

from __future__ import annotations

import html
import re

from scrapers.base import is_generic_email
from storage import DraftBundle


TELEGRAM_MAX_LEN = 4096

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_CODE_RE = re.compile(r"`([^`\n]+)`")


def markdown_to_telegram_html(text: str) -> str:
    """Safely convert common Markdown (**bold**, `code`) into Telegram HTML."""
    escaped = html.escape(text or "", quote=False)
    escaped = _CODE_RE.sub(lambda m: f"<code>{m.group(1)}</code>", escaped)
    escaped = _BOLD_RE.sub(lambda m: f"<b>{m.group(1)}</b>", escaped)
    # Remove any leftover stray ** markers.
    escaped = escaped.replace("**", "")
    return escaped


def split_telegram_message(text: str, max_len: int = TELEGRAM_MAX_LEN) -> list[str]:
    """Split text cleanly into chunks within Telegram's 4096-character limit."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def _trim(value: str | None, limit: int) -> str:
    txt = (value or "").strip()
    if len(txt) <= limit:
        return txt
    return txt[: limit - 1].rstrip() + "…"


def format_approval_card(
    bundle: DraftBundle,
    *,
    dry_run: bool = True,
    from_email: str = "",
    page_index: int | None = None,
    page_total: int | None = None,
    max_len: int | None = None,
    cv_filename: str | None = None,
) -> str:
    """Format a Telegram approval card with Company Recap FIRST, then Email Draft / Form Kit."""
    score_txt = f"{bundle.score}/100" if bundle.score is not None else "n/d"
    cooldown_txt = (
        f"IN COOLDOWN fino a {bundle.company_cooldown_until[:10]}"
        if bundle.company_cooldown_until
        else "nessun invio recente"
    )
    cv_name = cv_filename or ("CV_EN.pdf" if bundle.cv_lang == "en" else "CV_IT.pdf")
    mode_badge = " [DRY_RUN]" if dry_run else ""
    page_header = (
        f"📋 Bozza {page_index + 1}/{page_total}\n"
        if page_index is not None and page_total is not None
        else ""
    )

    recap = _trim(bundle.company_recap or "non verificato", 1400)
    reason = _trim(bundle.reason_it or bundle.summary_it or "non verificato", 900)
    body = _trim(bundle.draft_body or "(bozza vuota)", 2000)

    lines = [
        f"{page_header}🏢 {bundle.company_name} — {bundle.title} (Score: {score_txt}){mode_badge}",
        f"• Tipo: {bundle.company_type} | Zona: {bundle.turin_match or 'non verificato'} ({bundle.location or 'n/d'})",
        f"• Chi è / cosa fa: {recap}",
        f"• Curricolare: {bundle.curricular_status or 'da_verificare'} | Storico DB: {cooldown_txt}",
        f"• Perché ha senso: {reason}",
        f"• Link: {bundle.canonical_url}",
    ]
    if bundle.red_flags and bundle.red_flags.strip().lower() not in {"nessuna", "none", "n/a", "-"}:
        lines.append(f"⚠️ Red flag: {_trim(bundle.red_flags, 600)}")

    if bundle.unverified_hits:
        lines.append(
            f"🛑 VALIDATOR: possibili skill fuori profilo -> {bundle.unverified_hits}"
        )

    lines.append("")
    if bundle.apply_method == "email" and bundle.to_email:
        if is_generic_email(bundle.to_email):
            lines.append(
                f"⚠️ Email generica ({bundle.to_email}): controlla sul sito se esiste un indirizzo hr@/careers@/tirocini@ prima di inviare."
            )
        lines.extend(
            [
                f"✉️ Bozza Email (tono: {bundle.tone} | allegato: {cv_name})",
                f"Da: {from_email} -> A: {bundle.to_email}",
                f"Oggetto: {bundle.draft_subject or '(vuoto)'}",
                "",
                body,
            ]
        )
    else:
        lines.extend(
            [
                f"📝 Kit Form Web (no email diretta | tono: {bundle.tone})",
                f"CV consigliato: {cv_name}",
                f"Oggetto / nota breve: {bundle.draft_subject or bundle.title}",
                "",
                body,
            ]
        )

    result = "\n".join(lines)
    if max_len is not None and len(result) > max_len:
        result = result[: max_len - 1].rstrip() + "…"
    return result

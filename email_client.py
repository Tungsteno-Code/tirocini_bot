"""Read-only IMAP watcher (multi-provider job alerts & replies) and guarded SMTP sender."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.utils import formataddr, formatdate, make_msgid, parseaddr, parsedate_to_datetime
import imaplib
import logging
from pathlib import Path
import re
import smtplib
import ssl
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

from config import Settings
from scrapers.base import (
    Listing,
    extract_contact_email,
    extract_urls,
    filter_unique_urls,
    html_to_clean_text,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InboundEmail:
    rfc_message_id: str
    in_reply_to: str | None
    references: str | None
    from_addr: str
    to_addr: str
    subject: str
    body_text: str
    body_html: str
    received_at: str


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw))).strip()
    except Exception:
        return raw.strip()


def _extract_email_parts(msg: Message, max_chars: int = 12000) -> tuple[str, str]:
    """Return (plain_text, raw_html) from a MIME message."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            disposition = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    raw_html = "\n".join(html_parts)[: max_chars * 4]
    if plain_parts:
        text = "\n\n".join(p.strip() for p in plain_parts if p.strip())
    elif raw_html:
        _, text = html_to_clean_text(raw_html, max_chars=max_chars)
    else:
        text = ""
    return text[:max_chars], raw_html


def extract_email_body_text(msg: Message, max_chars: int = 8000) -> str:
    text, _ = _extract_email_parts(msg, max_chars=max_chars)
    return text


def parse_raw_email(raw_bytes: bytes) -> InboundEmail:
    msg = message_from_bytes(raw_bytes)
    msg_id = (msg.get("Message-ID") or make_msgid(domain="local.tirocini-bot")).strip()
    date_header = msg.get("Date")
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            received_at = dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        except Exception:
            received_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    else:
        received_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    body_text, body_html = _extract_email_parts(msg)
    return InboundEmail(
        rfc_message_id=msg_id,
        in_reply_to=msg.get("In-Reply-To"),
        references=msg.get("References"),
        from_addr=_decode_mime_header(msg.get("From")),
        to_addr=_decode_mime_header(msg.get("To")),
        subject=_decode_mime_header(msg.get("Subject")),
        body_text=body_text,
        body_html=body_html,
        received_at=received_at,
    )


def _fetch_recent_emails(settings: Settings) -> list[InboundEmail]:
    """Connect via IMAP SSL with readonly=True so emails are never altered or marked read."""
    if not settings.email_enabled or not settings.gmail_app_password:
        return []

    since_date = (datetime.now(timezone.utc) - timedelta(days=settings.email_lookback_days)).strftime(
        "%d-%b-%Y"
    )
    results: list[InboundEmail] = []
    ctx = ssl.create_default_context()
    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, ssl_context=ctx) as client:
        client.login(settings.email_address, settings.gmail_app_password)
        status, _ = client.select(settings.imap_folder, readonly=True)
        if status != "OK":
            logger.warning("Unable to open IMAP folder %s in readonly mode", settings.imap_folder)
            return []
        status, data = client.search(None, "SINCE", since_date)
        if status != "OK" or not data or not data[0]:
            return []

        ids = data[0].split()[-100:]
        for num in reversed(ids):
            st, msg_data = client.fetch(num, "(RFC822)")
            if st != "OK" or not msg_data:
                continue
            for item in msg_data:
                if isinstance(item, tuple) and item[1]:
                    results.append(parse_raw_email(item[1]))
                    break
    return results


def detect_alert_provider(email_obj: InboundEmail) -> str:
    sender = email_obj.from_addr.lower()
    if "indeed" in sender:
        return "indeed"
    if "linkedin" in sender:
        return "linkedin"
    if "almalaurea" in sender:
        return "almalaurea"
    if "infojobs" in sender:
        return "infojobs"
    if "stepstone" in sender:
        return "stepstone"
    if "glassdoor" in sender:
        return "glassdoor"
    if "polito.it" in sender:
        return "polito"
    return "generic"


def is_job_alert_email(email_obj: InboundEmail, settings: Settings) -> bool:
    sender_low = email_obj.from_addr.lower()
    subject_low = email_obj.subject.lower()
    sender_match = any(tok in sender_low for tok in settings.email_alert_senders)
    subject_match = any(kw in subject_low for kw in settings.email_alert_subject_keywords)
    return sender_match or subject_match


_SKIP_URL_TOKENS = (
    "unsubscribe",
    "optout",
    "opt-out",
    "preferences",
    "settings",
    "privacy",
    "terms",
    "help.",
    "support.",
    "facebook.com",
    "twitter.com",
    "x.com/",
    "instagram.com",
    "youtube.com",
    "mailto:",
    "tel:",
    "/login",
    "/signin",
    "feedback",
    "app.link",
    "play.google.com",
    "apps.apple.com",
)

_SKIP_LINK_TEXT = {
    "unsubscribe",
    "disiscriviti",
    "annulla iscrizione",
    "gestisci avvisi",
    "gestisci alert",
    "manage alerts",
    "vedi tutte",
    "vedi tutte le offerte",
    "see all jobs",
    "show all",
    "privacy",
    "help",
    "impostazioni",
}


def _normalize_provider_job_url(url: str, provider: str) -> str:
    clean = url.strip().rstrip(".,;:)")
    parsed = urlparse(clean)
    qs = parse_qs(parsed.query)

    if provider == "linkedin":
        m = re.search(r"/jobs/view/(\d+)", parsed.path)
        if m:
            return f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
    elif provider == "indeed":
        # Extract real job key `jk` whenever present so alerts deduplicate across digests.
        jk = (qs.get("jk") or qs.get("vjk") or [None])[0]
        if jk:
            return f"https://it.indeed.com/viewjob?jk={jk}"
        # Handle redirect URLs carrying target `url=` or `dest=`.
        for key in ("url", "dest", "q"):
            if key in qs and qs[key]:
                inner = unquote(qs[key][0])
                if inner.startswith(("http://", "https://")):
                    return inner
    return clean


def _is_candidate_job_link(url: str, text: str, provider: str) -> bool:
    low_u = url.lower()
    low_t = text.strip().lower()
    if not low_u.startswith(("http://", "https://")):
        return False
    if any(tok in low_u for tok in _SKIP_URL_TOKENS):
        return False
    if low_t in _SKIP_LINK_TEXT or len(low_t) < 4:
        return False

    if provider == "linkedin":
        return "/jobs/view/" in low_u or "/comm/jobs/view/" in low_u
    if provider == "indeed":
        return any(k in low_u for k in ("viewjob", "rc/clk", "jk=", "pagead/clk", "company/"))
    if provider == "almalaurea":
        return any(k in low_u for k in ("annunc", "offert", "stage", "tirocin", "job"))
    if provider == "infojobs":
        return any(k in low_u for k in ("/offer/", "offerta", "id_offerta", "infojobs.it/"))
    if provider == "stepstone":
        return any(k in low_u for k in ("stellenangebote", "offerte", "job", "/cmp/"))
    if provider == "polito":
        return any(k in low_u for k in ("polito.it", "stage", "tirocin", "career", "opportun"))
    return True


def _extract_anchor_listings(email_obj: InboundEmail, provider: str, max_items: int = 8) -> list[Listing]:
    if not email_obj.body_html:
        return []
    soup = BeautifulSoup(email_obj.body_html, "html.parser")
    contact_email = extract_contact_email(email_obj.body_text)
    results: list[Listing] = []
    seen_urls: set[str] = set()

    for anchor in soup.select("a[href]"):
        if len(results) >= max_items:
            break
        raw_href = str(anchor.get("href") or "").strip()
        label = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True)).strip()
        if not _is_candidate_job_link(raw_href, label, provider):
            continue
        norm_url = _normalize_provider_job_url(raw_href, provider)
        if norm_url in seen_urls:
            continue
        seen_urls.add(norm_url)

        # Grab a small snippet of surrounding text from the parent block for better AI scoring.
        snippet = ""
        parent = anchor.find_parent(["tr", "li", "div", "td"])
        if parent is not None:
            snippet = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))[:600]

        results.append(
            Listing(
                source=f"email_{provider}",
                title=label[:160] or email_obj.subject or f"Offerta da {provider}",
                company="Da identificare",
                url=norm_url,
                location="Torino (da verificare)" if "torino" in f"{email_obj.subject} {snippet}".lower() else "Da verificare",
                apply_method="email" if contact_email else "form",
                contact_email=contact_email,
                raw_text=(
                    f"Fonte email: {provider} | Oggetto digest: {email_obj.subject}\n"
                    f"Da: {email_obj.from_addr}\nTitolo link: {label}\n"
                    f"Contesto riga: {snippet}\n\n{email_obj.body_text[:2000]}"
                ),
                external_id=email_obj.rfc_message_id,
            )
        )
    return results


def email_to_alert_listings(email_obj: InboundEmail, *, max_items: int = 8) -> list[Listing]:
    """Extract one or more job listings from a provider alert email (HTML-aware)."""
    provider = detect_alert_provider(email_obj)
    anchor_items = _extract_anchor_listings(email_obj, provider, max_items=max_items)
    if anchor_items:
        return anchor_items

    urls = filter_unique_urls(extract_urls(email_obj.body_text))
    filtered_urls = [
        _normalize_provider_job_url(u, provider)
        for u in urls
        if not any(skip in u.lower() for skip in _SKIP_URL_TOKENS)
    ]
    filtered_urls = filter_unique_urls(filtered_urls)
    contact_email = extract_contact_email(email_obj.body_text)

    if not filtered_urls:
        return [
            Listing(
                source=f"email_{provider}",
                title=email_obj.subject or "Alert tirocinio via email",
                company="Da identificare",
                url=f"email://{email_obj.rfc_message_id.strip('<>')}",
                location="Da verificare",
                apply_method="email" if contact_email else "unknown",
                contact_email=contact_email,
                raw_text=f"Oggetto: {email_obj.subject}\nDa: {email_obj.from_addr}\n\n{email_obj.body_text}",
                external_id=email_obj.rfc_message_id,
            )
        ]

    return [
        Listing(
            source=f"email_{provider}",
            title=email_obj.subject or f"Offerta da {provider}",
            company="Da identificare",
            url=filtered_urls[0],
            location="Da verificare",
            apply_method="email" if contact_email else "form",
            contact_email=contact_email,
            raw_text=(
                f"Fonte email: {provider}\nOggetto: {email_obj.subject}\nDa: {email_obj.from_addr}\n"
                f"Altri link trovati: {', '.join(filtered_urls[1:6])}\n\n{email_obj.body_text}"
            ),
            external_id=email_obj.rfc_message_id,
        )
    ]


def fetch_recent_inbox(settings: Settings) -> list[InboundEmail]:
    return _fetch_recent_emails(settings)


def build_application_email(
    *,
    from_name: str,
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    cv_pdf_path: Path | None = None,
    require_cv: bool = True,
    in_reply_to: str | None = None,
) -> EmailMessage:
    if require_cv:
        if cv_pdf_path is None or not cv_pdf_path.is_file():
            raise FileNotFoundError(
                f"CV PDF mancante o non trovato: {cv_pdf_path}. Invio bloccato per sicurezza."
            )

    msg = EmailMessage()
    sender_domain = parseaddr(from_addr)[1].split("@")[-1] if "@" in from_addr else "gmail.com"
    msg["Message-ID"] = make_msgid(domain=sender_domain)
    msg["Date"] = formatdate(localtime=True)
    msg["From"] = formataddr((from_name, from_addr))
    msg["To"] = to_addr
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body, subtype="plain", charset="utf-8")

    if cv_pdf_path is not None and cv_pdf_path.is_file():
        data = cv_pdf_path.read_bytes()
        if not data:
            raise ValueError(f"Il file CV è vuoto: {cv_pdf_path}. Invio bloccato.")
        msg.add_attachment(
            data,
            maintype="application",
            subtype="pdf",
            filename=cv_pdf_path.name,
        )
    return msg


def send_application_email(
    settings: Settings,
    *,
    to_addr: str,
    subject: str,
    body: str,
    cv_pdf_path: Path,
    in_reply_to: str | None = None,
) -> tuple[str, bool]:
    """Send an application email via SMTP SSL (or simulate when DRY_RUN=true).

    Returns (rfc_message_id, actually_sent). Fails closed if the CV PDF is missing.
    """
    msg = build_application_email(
        from_name=settings.email_from_name,
        from_addr=settings.email_address,
        to_addr=to_addr,
        subject=subject,
        body=body,
        cv_pdf_path=cv_pdf_path,
        require_cv=True,
        in_reply_to=in_reply_to,
    )
    if len(list(msg.iter_attachments())) < 1:
        raise RuntimeError("Nessun allegato CV presente nel messaggio. Invio bloccato.")
    message_id = str(msg["Message-ID"]).strip()

    if settings.dry_run:
        logger.info("[DRY_RUN] Simulated email %s -> %s | %s", message_id, to_addr, subject)
        return message_id, False

    if not settings.email_enabled or not settings.gmail_app_password:
        raise RuntimeError(
            "Invio reale disabilitato: imposta EMAIL_ENABLED=true e GMAIL_APP_PASSWORD nel file .env."
        )

    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=ctx, timeout=30) as smtp:
        smtp.login(settings.email_address, settings.gmail_app_password)
        smtp.send_message(msg)

    logger.info("Sent email %s -> %s | %s", message_id, to_addr, subject)
    return message_id, True

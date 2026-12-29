"""Base scraper interface and public web-page ingestion helper."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import re
from typing import Iterable

from bs4 import BeautifulSoup
import httpx


EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
IGNORED_EMAIL_PREFIXES = ("noreply@", "no-reply@", "privacy@", "dpo@", "legal@", "press@")
IGNORED_EMAIL_DOMAINS = ("sentry.io", "example.com", "w3.org", "schema.org")


@dataclass(frozen=True)
class Listing:
    source: str
    title: str
    company: str
    url: str
    location: str | None = None
    apply_method: str = "unknown"  # email | form | unknown
    contact_email: str | None = None
    raw_text: str | None = None
    external_id: str | None = None


class BaseScraper(ABC):
    name: str = "base"

    @abstractmethod
    async def fetch(self) -> list[Listing]:
        """Fetch public internship listings from this source."""


GENERIC_EMAIL_PREFIXES = ("info@", "ciao@", "hello@", "contact@", "contatti@", "admin@", "marketing@", "sales@", "commerciale@")


def is_generic_email(addr: str | None) -> bool:
    if not addr:
        return True
    return addr.strip().lower().startswith(GENERIC_EMAIL_PREFIXES)


def extract_contact_email(text: str) -> str | None:
    """Pick the most plausible recruiting/contact email from raw text."""
    candidates = EMAIL_RE.findall(text or "")
    cleaned: list[str] = []
    for addr in candidates:
        low = addr.lower()
        if low.startswith(IGNORED_EMAIL_PREFIXES):
            continue
        if any(dom in low for dom in IGNORED_EMAIL_DOMAINS):
            continue
        if low.endswith((".png", ".jpg", ".svg", ".webp", ".js", ".css")):
            continue
        if "legalmail" in low or "pec." in low or "@pec." in low or "cert." in low:
            continue
        cleaned.append(addr)

    if not cleaned:
        return None

    preferred_prefixes = (
        "tirocini",
        "stage",
        "thesisandintern",
        "internship",
        "intern",
        "career",
        "careers",
        "recruiting",
        "talent",
        "selezione",
        "selezioni",
        "risorseumane",
        "curricula",
        "curriculum",
        "candidatur",
        "jobs",
        "job@",
        "hr@",
        "hr.",
        "lavora",
        "people",
    )
    for pref in preferred_prefixes:
        for addr in cleaned:
            if addr.lower().startswith(pref):
                return addr
    # Prefer non-generic addresses over info@/ciao@ if any exist.
    for addr in cleaned:
        if not is_generic_email(addr):
            return addr
    return cleaned[0]


def html_to_clean_text(html: str, max_chars: int = 8000) -> tuple[str, str]:
    """Return (page_title, clean_text) stripped of scripts/styles/boilerplate."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for tag in soup(["script", "style", "noscript", "svg", "footer", "header"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    compact = "\n".join(line for line in lines if len(line) > 1)
    return page_title[:200], compact[:max_chars]


async def fetch_url_listing(url: str, *, timeout: float = 15.0) -> Listing:
    """Best-effort fetch of a single public posting URL (used by Telegram /add)."""
    headers = {
        "User-Agent": "TirociniBotPersonal/1.0 (+single-user research tool)",
        "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    }
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=timeout, headers=headers
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        page_title, text = html_to_clean_text(resp.text)

    contact_email = extract_contact_email(text)
    apply_method = "email" if contact_email else "form"
    return Listing(
        source="manual_url",
        title=page_title or "Offerta da verificare",
        company="Da identificare",
        url=str(resp.url),
        location="Da verificare",
        apply_method=apply_method,
        contact_email=contact_email,
        raw_text=text,
    )


def extract_urls(text: str) -> list[str]:
    return re.findall(r"https?://[^\s<>\"')\]]+", text or "")


def filter_unique_urls(urls: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        clean = u.rstrip(".,;:)")
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out

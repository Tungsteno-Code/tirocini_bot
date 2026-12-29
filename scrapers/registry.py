"""Registry of enabled public web scrapers & ATS API boards configured in sources.json."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup
import httpx

from scrapers.base import BaseScraper, Listing, extract_contact_email, html_to_clean_text, is_generic_email


logger = logging.getLogger(__name__)

_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; TirociniBotPersonal/1.0)",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
}


class ConfiguredWebPageScraper(BaseScraper):
    """Public career/listing page scraper driven by sources.json entries."""

    def __init__(self, entry: dict[str, Any]) -> None:
        self.name = str(entry.get("name", "web_page"))
        self.company = str(entry.get("company", self.name))
        self.url = str(entry["url"])
        self.link_selector = entry.get("link_selector")
        self.location = entry.get("location")
        self.contact_email = entry.get("contact_email")
        self.company_type = entry.get("company_type")
        self.notes = entry.get("notes")
        self.filter_keywords = [str(k).lower() for k in entry.get("filter_keywords", [])]
        self.exclude_keywords = [str(k).lower() for k in entry.get("exclude_keywords", [])]
        self.fetch_detail = bool(entry.get("fetch_detail", False))
        self.use_href_as_title = bool(entry.get("use_href_as_title", False))
        self.max_items = int(entry.get("max_items", 8))

    async def fetch(self) -> list[Listing]:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=15.0, headers=_HTTP_HEADERS
        ) as client:
            resp = await client.get(self.url)
            resp.raise_for_status()
            html = resp.text

            if not self.link_selector:
                _, text = html_to_clean_text(html)
                email = self.contact_email or extract_contact_email(text)
                if self.notes:
                    text = f"{self.notes}\n\n{text}"
                return [
                    Listing(
                        source=self.name,
                        title=f"Candidatura spontanea tirocinio curricolare IT — {self.company}",
                        company=self.company,
                        url=str(resp.url),
                        location=self.location or "Torino",
                        apply_method="email" if email else "form",
                        contact_email=email,
                        raw_text=text[:7500],
                    )
                ]

            soup = BeautifulSoup(html, "html.parser")
            results: list[Listing] = []
            seen_urls: set[str] = set()
            for anchor in soup.select(self.link_selector):
                if len(results) >= self.max_items:
                    break
                href = anchor.get("href")
                if not href:
                    continue
                full_url = urljoin(str(resp.url), str(href))
                if full_url in seen_urls:
                    continue

                raw_label = anchor.get_text(" ", strip=True)
                if self.use_href_as_title:
                    tail = unquote(full_url.rsplit("/", 1)[-1])
                    title = tail.replace(".pdf", "").replace("_", " ").replace("-", " ").strip()
                else:
                    title = raw_label

                haystack = f"{title} {raw_label} {full_url}".lower()
                if self.filter_keywords and not any(k in haystack for k in self.filter_keywords):
                    continue
                if self.exclude_keywords and any(k in haystack for k in self.exclude_keywords):
                    continue

                seen_urls.add(full_url)
                if not title:
                    continue

                detail_text = f"Titolo annuncio: {title}\nAzienda: {self.company}\nSorgente: {self.url}"
                if self.notes:
                    detail_text = f"{self.notes}\n{detail_text}"
                email = self.contact_email

                if self.fetch_detail and not full_url.lower().endswith(".pdf"):
                    try:
                        d_resp = await client.get(full_url)
                        if d_resp.status_code == 200:
                            _, page_txt = html_to_clean_text(d_resp.text, max_chars=5000)
                            detail_text = f"{detail_text}\n\n{page_txt}"
                            email = email or extract_contact_email(page_txt)
                    except Exception as exc:
                        logger.debug("Detail fetch skipped for %s: %s", full_url, exc)

                results.append(
                    Listing(
                        source=self.name,
                        title=title[:180],
                        company=self.company,
                        url=full_url,
                        location=self.location,
                        apply_method="email" if email else "form",
                        contact_email=email,
                        raw_text=detail_text[:7500],
                    )
                )
            return results


class AshbyBoardScraper(BaseScraper):
    """Public Ashby JSON posting API scraper (no scraping hacks or auth needed)."""

    def __init__(self, entry: dict[str, Any]) -> None:
        self.name = str(entry.get("name", "ashby_board"))
        self.company = str(entry.get("company", self.name))
        self.url = str(entry["url"])
        self.filter_keywords = [
            str(k).lower()
            for k in entry.get(
                "filter_keywords",
                ["turin", "torino", "intern", "stage", "tirocin", "software", "backend", "data", "engineer"],
            )
        ]
        self.exclude_keywords = [
            str(k).lower() for k in entry.get("exclude_keywords", ["senior", "lead", "staff", "director", "head of", "manager"])
        ]
        self.max_items = int(entry.get("max_items", 8))

    async def fetch(self) -> list[Listing]:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0, headers=_HTTP_HEADERS) as client:
            resp = await client.get(self.url)
            resp.raise_for_status()
            jobs = resp.json().get("jobs", [])

        results: list[Listing] = []
        for job in jobs:
            if len(results) >= self.max_items:
                break
            title = str(job.get("title") or "").strip()
            location = str(job.get("location") or "")
            desc = str(job.get("descriptionPlain") or job.get("descriptionHtml") or "")
            job_url = str(job.get("jobUrl") or job.get("applyUrl") or "").strip()
            if not title or not job_url:
                continue
            low_title = title.lower()
            low_all = f"{title} {location} {desc[:500]}".lower()
            # Must match Turin OR internship/stage AND not be senior/lead/manager.
            is_turin = "turin" in low_all or "torino" in low_all
            is_intern = any(k in low_title for k in ("intern", "stage", "tirocin", "trainee", "graduate"))
            if not (is_turin or is_intern):
                continue
            if any(ex in low_title for ex in self.exclude_keywords):
                continue
            results.append(
                Listing(
                    source=self.name,
                    title=title[:180],
                    company=self.company,
                    url=job_url,
                    location=location or "Torino / da verificare",
                    apply_method="form",
                    contact_email=extract_contact_email(desc),
                    raw_text=f"Azienda: {self.company}\nRuolo: {title}\nSede: {location}\n\n{desc[:5500]}",
                    external_id=str(job.get("id") or ""),
                )
            )
        return results


class I3PStartupScraper(BaseScraper):
    """Discovers ICT/AI/software startups incubated at I3P (Politecnico di Torino)."""

    def __init__(self, entry: dict[str, Any]) -> None:
        self.name = str(entry.get("name", "i3p_startups"))
        self.url = str(entry.get("url", "https://www.i3p.it/startup"))
        self.max_items = int(entry.get("max_items", 35))
        self.keywords = [
            str(k).lower()
            for k in entry.get(
                "filter_keywords",
                [
                    "artificial intelligence",
                    "ict",
                    "software",
                    "cybersecurity",
                    "cyber",
                    "data",
                    "ai",
                    "digital",
                    "iot",
                    "robotics",
                    "aerospace",
                    "cloud",
                    "saas",
                ],
            )
        ]

    async def _probe_website_for_email(self, client: httpx.AsyncClient, website_url: str) -> tuple[str | None, str]:
        """Try homepage and common /contatti or /careers subpages to find a real contact email."""
        text_acc = ""
        try:
            r = await client.get(website_url, timeout=8.0)
            if r.status_code != 200:
                return None, ""
            _, home_txt = html_to_clean_text(r.text, max_chars=2500)
            text_acc = home_txt[:1500]
            email = extract_contact_email(r.text)
            if email and not is_generic_email(email):
                return email, text_acc

            soup = BeautifulSoup(r.text, "html.parser")
            candidates: list[str] = []
            # Check dedicated career/hiring subpages first before generic contact pages.
            for a in soup.select("a[href]"):
                href = str(a.get("href") or "")
                label = (a.get_text(" ", strip=True) + " " + href).lower()
                if any(k in label for k in ("career", "lavora", "job", "hiring", "join", "entra-nel-team", "contatt", "contact", "about", "team")):
                    full = urljoin(str(r.url), href)
                    if full not in candidates and full.startswith(("http://", "https://")) and not any(s in full.lower() for s in ("linkedin.com", "facebook.com", "instagram.com")):
                        if any(k in label for k in ("career", "lavora", "job", "hiring", "join", "entra-nel-team")):
                            candidates.insert(0, full)
                        else:
                            candidates.append(full)
            best_email = email
            for sub_url in candidates[:3]:
                try:
                    sr = await client.get(sub_url, timeout=6.0)
                    if sr.status_code == 200:
                        sub_email = extract_contact_email(sr.text)
                        if sub_email and not is_generic_email(sub_email):
                            return sub_email, text_acc
                        if sub_email and not best_email:
                            best_email = sub_email
                except Exception:
                    continue
            return best_email, text_acc
        except Exception:
            return None, ""

    async def fetch(self) -> list[Listing]:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=15.0, headers=_HTTP_HEADERS
        ) as client:
            resp = await client.get(self.url)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            results: list[Listing] = []
            seen: set[str] = set()
            for anchor in soup.select("a[href^='/startup/']"):
                if len(results) >= self.max_items:
                    break
                href = str(anchor.get("href") or "")
                full_url = urljoin(str(resp.url), href)
                if full_url in seen or full_url.rstrip("/").endswith("/startup"):
                    continue
                card_text = anchor.get_text(" ", strip=True)
                low = card_text.lower()
                if not any(k in low for k in self.keywords):
                    continue
                seen.add(full_url)

                slug = href.rstrip("/").rsplit("/", 1)[-1]
                company_name = slug.replace("-", " ").title()
                detail_text = f"Startup I3P (incubatore Politecnico di Torino): {company_name}\nScheda: {card_text}"
                website_url = None
                contact_email = None
                try:
                    d_resp = await client.get(full_url, timeout=10.0)
                    if d_resp.status_code == 200:
                        d_soup = BeautifulSoup(d_resp.text, "html.parser")
                        h1 = d_soup.select_one("h1")
                        if h1:
                            company_name = h1.get_text(" ", strip=True)[:80]
                        _, page_txt = html_to_clean_text(d_resp.text, max_chars=3500)
                        detail_text = f"Startup I3P (Politecnico di Torino) — {company_name}\n\n{page_txt}"
                        contact_email = extract_contact_email(page_txt)
                        for ext in d_soup.select("a[href^='http']"):
                            eh = str(ext.get("href") or "")
                            if not any(
                                skip in eh.lower()
                                for skip in (
                                    "i3p.it",
                                    "linkedin.com",
                                    "facebook.com",
                                    "instagram.com",
                                    "twitter.com",
                                    "x.com",
                                    "youtube.com",
                                    "cookiebot",
                                    "iubenda",
                                    "polito.it",
                                    "google.com",
                                )
                            ):
                                website_url = eh
                                break
                        if website_url and not contact_email:
                            found_email, w_txt = await self._probe_website_for_email(client, website_url)
                            contact_email = found_email
                            if w_txt:
                                detail_text += f"\n\nSito ufficiale: {website_url}\n{w_txt}"
                except Exception as exc:
                    logger.debug("I3P detail fetch failed for %s: %s", full_url, exc)

                target_url = website_url or full_url
                results.append(
                    Listing(
                        source=self.name,
                        title=f"Autocandidatura tirocinio curricolare IT — {company_name}",
                        company=company_name,
                        url=target_url,
                        location="Torino (I3P — Politecnico di Torino)",
                        apply_method="email" if contact_email else "form",
                        contact_email=contact_email,
                        raw_text=detail_text[:7500],
                    )
                )
            return results


def build_scrapers(sources_config: dict[str, Any]) -> list[BaseScraper]:
    scrapers: list[BaseScraper] = []
    for entry in sources_config.get("web_pages", []):
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        if not entry.get("url"):
            logger.warning("Skipping web_pages entry without url: %s", entry)
            continue
        kind = entry.get("type")
        if kind == "i3p":
            scrapers.append(I3PStartupScraper(entry))
        elif kind == "ashby":
            scrapers.append(AshbyBoardScraper(entry))
        else:
            scrapers.append(ConfiguredWebPageScraper(entry))
    return scrapers

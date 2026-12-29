"""SQLite relational storage with anti-duplicate constraints, cooldowns, and audit log."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS companies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    normalized_name TEXT NOT NULL UNIQUE,
    domain          TEXT UNIQUE,
    website_url     TEXT,
    email_contact   TEXT,
    company_type    TEXT NOT NULL DEFAULT 'unknown',
    recap_text      TEXT,
    cooldown_until  TEXT,
    notes           TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opportunities (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id        INTEGER REFERENCES companies(id),
    source            TEXT NOT NULL,
    external_id       TEXT,
    canonical_url     TEXT NOT NULL UNIQUE,
    title             TEXT NOT NULL,
    location          TEXT,
    apply_method      TEXT NOT NULL DEFAULT 'unknown',
    contact_email     TEXT,
    raw_text          TEXT,
    score             INTEGER,
    curricular_status TEXT,
    turin_match       TEXT,
    summary_it        TEXT,
    reason_it         TEXT,
    red_flags         TEXT,
    status            TEXT NOT NULL DEFAULT 'new',
    first_seen_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id  INTEGER NOT NULL UNIQUE REFERENCES opportunities(id),
    company_id      INTEGER REFERENCES companies(id),
    status          TEXT NOT NULL DEFAULT 'draft',
    tone            TEXT NOT NULL DEFAULT 'classic',
    cv_lang         TEXT NOT NULL DEFAULT 'it',
    cv_version      TEXT,
    to_email        TEXT,
    draft_subject   TEXT,
    draft_body      TEXT,
    unverified_hits TEXT,
    sent_at         TEXT,
    follow_up_at    TEXT,
    last_update_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER REFERENCES applications(id),
    direction       TEXT NOT NULL,
    rfc_message_id  TEXT NOT NULL UNIQUE,
    in_reply_to     TEXT,
    from_addr       TEXT NOT NULL,
    to_addr         TEXT NOT NULL,
    subject         TEXT,
    body_text       TEXT,
    classification  TEXT,
    sent_or_recv_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER REFERENCES applications(id),
    old_status      TEXT,
    new_status      TEXT NOT NULL,
    source          TEXT NOT NULL,
    note            TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger         TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    found_count     INTEGER DEFAULT 0,
    new_count       INTEGER DEFAULT 0,
    drafts_created  INTEGER DEFAULT 0,
    replies_matched INTEGER DEFAULT 0,
    error           TEXT
);

CREATE TABLE IF NOT EXISTS state (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_opp_status ON opportunities(status, score DESC);
CREATE INDEX IF NOT EXISTS idx_app_status ON applications(status, follow_up_at);
CREATE INDEX IF NOT EXISTS idx_msg_reply ON messages(in_reply_to);
CREATE INDEX IF NOT EXISTS idx_companies_domain ON companies(domain);
"""

_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "refid",
    "trackingid",
}

_FREE_EMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "outlook.com",
    "outlook.it",
    "hotmail.com",
    "hotmail.it",
    "yahoo.com",
    "yahoo.it",
    "icloud.com",
    "libero.it",
    "virgilio.it",
    "tiscali.it",
    "pec.it",
    "live.com",
    "live.it",
}

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(s\.?r\.?l\.?|s\.?p\.?a\.?|s\.?a\.?s\.?|s\.?n\.?c\.?|s\.?c\.?a\.?r\.?l\.?|"
    r"ltd\.?|inc\.?|llc|gmbh|ag|corp\.?|italia|italy|group|gruppo)\b",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_company_name(name: str) -> str:
    cleaned = _LEGAL_SUFFIX_RE.sub("", name.strip().lower())
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return cleaned or name.strip().lower()


def extract_domain(url_or_email: str | None) -> str | None:
    if not url_or_email:
        return None
    raw = url_or_email.strip().lower()
    if "@" in raw and "://" not in raw:
        _, addr = parseaddr(raw)
        target = addr or raw
        if "@" not in target:
            return None
        domain = target.split("@", 1)[1].strip(".")
    else:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        domain = (parsed.hostname or "").lower().strip(".")
    if domain.startswith("www."):
        domain = domain[4:]
    if not domain or "." not in domain or domain in _FREE_EMAIL_DOMAINS:
        return None
    return domain


def canonicalize_url(url: str) -> str:
    raw = url.strip()
    if not raw:
        return raw
    if "://" not in raw:
        return raw
    parsed = urlparse(raw)
    query_items = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    query_items.sort()
    path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            "",
            urlencode(query_items),
            "",
        )
    )


@dataclass(frozen=True)
class DraftBundle:
    application_id: int
    opportunity_id: int
    company_id: int | None
    company_name: str
    company_type: str
    company_domain: str | None
    company_recap: str | None
    company_cooldown_until: str | None
    title: str
    location: str | None
    canonical_url: str
    source: str
    apply_method: str
    score: int | None
    curricular_status: str | None
    turin_match: str | None
    summary_it: str | None
    reason_it: str | None
    red_flags: str | None
    status: str
    tone: str
    cv_lang: str
    to_email: str | None
    draft_subject: str | None
    draft_body: str | None
    unverified_hits: str | None
    sent_at: str | None
    follow_up_at: str | None


class Storage:
    """Thread-safe-enough SQLite manager using WAL mode and explicit transactions."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    # --- Companies ---

    def upsert_company(
        self,
        name: str,
        *,
        domain: str | None = None,
        website_url: str | None = None,
        email_contact: str | None = None,
        company_type: str = "unknown",
        recap_text: str | None = None,
    ) -> int:
        norm = normalize_company_name(name)
        inferred_domain = domain or extract_domain(email_contact) or extract_domain(website_url)
        now = utc_now_iso()

        with self._connect() as conn:
            row = None
            if inferred_domain:
                row = conn.execute(
                    "SELECT id FROM companies WHERE domain = ?", (inferred_domain,)
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id FROM companies WHERE normalized_name = ?", (norm,)
                ).fetchone()

            if row is not None:
                company_id = int(row["id"])
                conn.execute(
                    """
                    UPDATE companies
                    SET domain = COALESCE(domain, ?),
                        website_url = COALESCE(website_url, ?),
                        email_contact = COALESCE(email_contact, ?),
                        company_type = CASE WHEN company_type = 'unknown' AND ? != 'unknown' THEN ? ELSE company_type END,
                        recap_text = COALESCE(?, recap_text)
                    WHERE id = ?
                    """,
                    (
                        inferred_domain,
                        website_url,
                        email_contact,
                        company_type,
                        company_type,
                        recap_text,
                        company_id,
                    ),
                )
                return company_id

            cur = conn.execute(
                """
                INSERT INTO companies (
                    name, normalized_name, domain, website_url, email_contact,
                    company_type, recap_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name.strip(),
                    norm,
                    inferred_domain,
                    website_url,
                    email_contact,
                    company_type or "unknown",
                    recap_text,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def update_company_profile(
        self,
        company_id: int,
        *,
        company_type: str | None = None,
        recap_text: str | None = None,
        website_url: str | None = None,
        domain: str | None = None,
    ) -> None:
        with self._connect() as conn:
            if domain:
                existing = conn.execute(
                    "SELECT id FROM companies WHERE domain = ? AND id != ?",
                    (domain, company_id),
                ).fetchone()
                if existing is not None:
                    domain = None
            conn.execute(
                """
                UPDATE companies
                SET company_type = COALESCE(?, company_type),
                    recap_text = COALESCE(?, recap_text),
                    website_url = COALESCE(?, website_url),
                    domain = COALESCE(domain, ?)
                WHERE id = ?
                """,
                (company_type, recap_text, website_url, domain, company_id),
            )

    def is_company_on_cooldown(self, company_id: int | None) -> tuple[bool, str | None]:
        if company_id is None:
            return False, None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT cooldown_until FROM companies WHERE id = ?", (company_id,)
            ).fetchone()
        if not row or not row["cooldown_until"]:
            return False, None
        cooldown_until = row["cooldown_until"]
        return cooldown_until > utc_now_iso(), cooldown_until

    def set_company_cooldown(self, company_id: int | None, days: int) -> None:
        if company_id is None or days <= 0:
            return
        until = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE companies SET cooldown_until = ? WHERE id = ?",
                (until, company_id),
            )

    # --- Opportunities ---

    def save_opportunity(
        self,
        *,
        source: str,
        title: str,
        company_name: str,
        url: str,
        location: str | None = None,
        apply_method: str = "unknown",
        contact_email: str | None = None,
        raw_text: str | None = None,
        external_id: str | None = None,
    ) -> tuple[int, bool]:
        """Insert an opportunity if its canonical URL is unseen. Returns (opp_id, is_new)."""
        canon = canonicalize_url(url)
        domain = extract_domain(contact_email) or (
            extract_domain(canon) if "linkedin." not in canon and "indeed." not in canon else None
        )
        company_id = self.upsert_company(
            company_name or "Azienda sconosciuta",
            domain=domain,
            email_contact=contact_email,
        )
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM opportunities WHERE canonical_url = ?", (canon,)
            ).fetchone()
            if existing is not None:
                return int(existing["id"]), False

            cur = conn.execute(
                """
                INSERT INTO opportunities (
                    company_id, source, external_id, canonical_url, title, location,
                    apply_method, contact_email, raw_text, status, first_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                """,
                (
                    company_id,
                    source,
                    external_id,
                    canon,
                    title.strip(),
                    location,
                    apply_method,
                    contact_email,
                    raw_text,
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid), True

    def update_opportunity_evaluation(
        self,
        opportunity_id: int,
        *,
        score: int,
        curricular_status: str,
        turin_match: str,
        summary_it: str,
        reason_it: str,
        red_flags: str,
        status: str,
        apply_method: str | None = None,
        contact_email: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE opportunities
                SET score = ?,
                    curricular_status = ?,
                    turin_match = ?,
                    summary_it = ?,
                    reason_it = ?,
                    red_flags = ?,
                    status = ?,
                    apply_method = COALESCE(?, apply_method),
                    contact_email = COALESCE(?, contact_email)
                WHERE id = ?
                """,
                (
                    score,
                    curricular_status,
                    turin_match,
                    summary_it,
                    reason_it,
                    red_flags,
                    status,
                    apply_method,
                    contact_email,
                    opportunity_id,
                ),
            )

    def get_opportunity(self, opportunity_id: int) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT o.*, c.name AS company_name, c.domain AS company_domain,
                       c.company_type, c.recap_text, c.cooldown_until
                FROM opportunities o
                LEFT JOIN companies c ON c.id = o.company_id
                WHERE o.id = ?
                """,
                (opportunity_id,),
            ).fetchone()

    def get_unscored_opportunities(self, limit: int = 20) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT o.*, c.name AS company_name, c.domain AS company_domain
                    FROM opportunities o
                    LEFT JOIN companies c ON c.id = o.company_id
                    WHERE o.status = 'new'
                    ORDER BY (o.contact_email IS NOT NULL) DESC, o.id ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            )

    # --- Applications & Events ---

    def create_application_draft(
        self,
        *,
        opportunity_id: int,
        company_id: int | None,
        tone: str,
        cv_lang: str,
        cv_version: str,
        to_email: str | None,
        draft_subject: str | None,
        draft_body: str | None,
        unverified_hits: list[str] | None = None,
    ) -> tuple[int, bool]:
        """Create a draft application (at most one per opportunity)."""
        now = utc_now_iso()
        hits_str = ", ".join(unverified_hits) if unverified_hits else None
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM applications WHERE opportunity_id = ?", (opportunity_id,)
            ).fetchone()
            if existing is not None:
                return int(existing["id"]), False

            cur = conn.execute(
                """
                INSERT INTO applications (
                    opportunity_id, company_id, status, tone, cv_lang, cv_version,
                    to_email, draft_subject, draft_body, unverified_hits, last_update_at
                ) VALUES (?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opportunity_id,
                    company_id,
                    tone,
                    cv_lang,
                    cv_version,
                    to_email,
                    draft_subject,
                    draft_body,
                    hits_str,
                    now,
                ),
            )
            app_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO events (application_id, old_status, new_status, source, note, created_at)
                VALUES (?, NULL, 'draft', 'system', 'Bozza creata', ?)
                """,
                (app_id, now),
            )
            return app_id, True

    def update_application_draft(
        self,
        application_id: int,
        *,
        tone: str | None = None,
        cv_lang: str | None = None,
        cv_version: str | None = None,
        draft_subject: str | None = None,
        draft_body: str | None = None,
        unverified_hits: list[str] | None = None,
        to_email: str | None = None,
    ) -> None:
        hits_str = ", ".join(unverified_hits) if unverified_hits else None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE applications
                SET tone = COALESCE(?, tone),
                    cv_lang = COALESCE(?, cv_lang),
                    cv_version = COALESCE(?, cv_version),
                    to_email = COALESCE(?, to_email),
                    draft_subject = COALESCE(?, draft_subject),
                    draft_body = COALESCE(?, draft_body),
                    unverified_hits = ?,
                    last_update_at = ?
                WHERE id = ?
                """,
                (
                    tone,
                    cv_lang,
                    cv_version,
                    to_email,
                    draft_subject,
                    draft_body,
                    hits_str,
                    utc_now_iso(),
                    application_id,
                ),
            )

    def transition_application_status(
        self,
        application_id: int,
        *,
        expected_from: tuple[str, ...] | None,
        new_status: str,
        source: str,
        note: str = "",
        follow_up_days: int | None = None,
        mark_sent: bool = False,
        cooldown_days: int | None = None,
    ) -> bool:
        """Atomically transition status and log an audit event."""
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, company_id FROM applications WHERE id = ?", (application_id,)
            ).fetchone()
            if row is None:
                return False
            current = row["status"]
            if expected_from is not None and current not in expected_from:
                return False

            sent_at_val = now if mark_sent else None
            follow_up_val = (
                (now_dt + timedelta(days=follow_up_days)).isoformat()
                if follow_up_days is not None and follow_up_days > 0
                else None
            )

            conn.execute(
                """
                UPDATE applications
                SET status = ?,
                    sent_at = COALESCE(?, sent_at),
                    follow_up_at = CASE WHEN ? IS NOT NULL THEN ? ELSE follow_up_at END,
                    last_update_at = ?
                WHERE id = ?
                """,
                (new_status, sent_at_val, follow_up_val, follow_up_val, now, application_id),
            )
            conn.execute(
                """
                INSERT INTO events (application_id, old_status, new_status, source, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (application_id, current, new_status, source, note, now),
            )
            if cooldown_days and row["company_id"]:
                until = (now_dt + timedelta(days=cooldown_days)).isoformat()
                conn.execute(
                    "UPDATE companies SET cooldown_until = ? WHERE id = ?",
                    (until, row["company_id"]),
                )
            return True

    def count_sent_today(self) -> int:
        day_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM applications WHERE sent_at LIKE ?",
                (f"{day_prefix}%",),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_bundle(self, application_id: int) -> DraftBundle | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT a.id AS application_id, a.opportunity_id, a.company_id,
                       COALESCE(c.name, 'Azienda sconosciuta') AS company_name,
                       COALESCE(c.company_type, 'unknown') AS company_type,
                       c.domain AS company_domain,
                       c.recap_text AS company_recap,
                       c.cooldown_until AS company_cooldown_until,
                       o.title, o.location, o.canonical_url, o.source, o.apply_method,
                       o.score, o.curricular_status, o.turin_match, o.summary_it,
                       o.reason_it, o.red_flags,
                       a.status, a.tone, a.cv_lang, a.to_email,
                       a.draft_subject, a.draft_body, a.unverified_hits,
                       a.sent_at, a.follow_up_at
                FROM applications a
                JOIN opportunities o ON o.id = a.opportunity_id
                LEFT JOIN companies c ON c.id = a.company_id
                WHERE a.id = ?
                """,
                (application_id,),
            ).fetchone()
        if row is None:
            return None
        return DraftBundle(**dict(row))

    def list_drafts(self, limit: int = 10) -> list[DraftBundle]:
        with self._connect() as conn:
            ids = [
                int(r["id"])
                for r in conn.execute(
                    """
                    SELECT id FROM applications
                    WHERE status = 'draft'
                    ORDER BY (
                        SELECT COALESCE(o.score, 0) FROM opportunities o WHERE o.id = applications.opportunity_id
                    ) DESC, last_update_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            ]
        bundles = []
        for app_id in ids:
            bundle = self.get_bundle(app_id)
            if bundle:
                bundles.append(bundle)
        return bundles

    # --- Messages & Reply matching ---

    def record_message(
        self,
        *,
        application_id: int | None,
        direction: str,
        rfc_message_id: str,
        from_addr: str,
        to_addr: str,
        subject: str | None,
        body_text: str | None,
        in_reply_to: str | None = None,
        classification: str | None = None,
        sent_or_recv_at: str | None = None,
    ) -> bool:
        """Insert a message if rfc_message_id is unseen. Returns True if inserted."""
        with self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO messages (
                        application_id, direction, rfc_message_id, in_reply_to,
                        from_addr, to_addr, subject, body_text, classification, sent_or_recv_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        application_id,
                        direction,
                        rfc_message_id.strip(),
                        in_reply_to,
                        from_addr,
                        to_addr,
                        subject,
                        body_text,
                        classification,
                        sent_or_recv_at or utc_now_iso(),
                    ),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def match_reply_to_application(
        self,
        *,
        in_reply_to: str | None,
        references: str | None,
        from_addr: str,
    ) -> int | None:
        """Match an inbound email to an application (headers first, then company domain)."""
        candidates: list[str] = []
        for header_val in (in_reply_to or "", references or ""):
            candidates.extend(re.findall(r"<[^>]+>", header_val))
            stripped = header_val.strip()
            if stripped and stripped not in candidates:
                candidates.append(stripped)

        with self._connect() as conn:
            for msg_id in candidates:
                row = conn.execute(
                    """
                    SELECT application_id FROM messages
                    WHERE rfc_message_id = ? AND application_id IS NOT NULL
                    LIMIT 1
                    """,
                    (msg_id,),
                ).fetchone()
                if row:
                    return int(row["application_id"])

            domain = extract_domain(from_addr)
            if domain:
                row = conn.execute(
                    """
                    SELECT a.id FROM applications a
                    JOIN companies c ON c.id = a.company_id
                    WHERE c.domain = ?
                      AND a.status IN ('sent', 'replied', 'interview')
                    ORDER BY a.last_update_at DESC
                    LIMIT 1
                    """,
                    (domain,),
                ).fetchone()
                if row:
                    return int(row["id"])
        return None

    # --- Queries, follow-ups, runs, state, export ---

    def get_due_follow_ups(self) -> list[DraftBundle]:
        now = utc_now_iso()
        with self._connect() as conn:
            ids = [
                int(r["id"])
                for r in conn.execute(
                    """
                    SELECT id FROM applications
                    WHERE status = 'sent'
                      AND follow_up_at IS NOT NULL
                      AND follow_up_at <= ?
                    ORDER BY follow_up_at ASC
                    """,
                    (now,),
                ).fetchall()
            ]
        return [b for b in (self.get_bundle(i) for i in ids) if b is not None]

    def get_pipeline_summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            counts = {
                row["status"]: int(row["cnt"])
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM applications GROUP BY status"
                ).fetchall()
            }
            opp_total = int(conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0])
            comp_total = int(conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0])
            last_run = conn.execute(
                "SELECT * FROM runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "application_counts": counts,
            "opportunities_total": opp_total,
            "companies_total": comp_total,
            "sent_today": self.count_sent_today(),
            "last_run": dict(last_run) if last_run else None,
        }

    def get_company_history(self, query: str) -> list[dict[str, Any]]:
        like = f"%{query.strip().lower()}%"
        with self._connect() as conn:
            companies = conn.execute(
                """
                SELECT * FROM companies
                WHERE lower(name) LIKE ? OR lower(COALESCE(domain, '')) LIKE ?
                ORDER BY id DESC LIMIT 5
                """,
                (like, like),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for comp in companies:
                apps = conn.execute(
                    """
                    SELECT a.id, a.status, a.tone, a.sent_at, a.to_email, o.title, o.canonical_url
                    FROM applications a
                    JOIN opportunities o ON o.id = a.opportunity_id
                    WHERE a.company_id = ?
                    ORDER BY a.id DESC
                    """,
                    (comp["id"],),
                ).fetchall()
                result.append(
                    {
                        "company": dict(comp),
                        "applications": [dict(a) for a in apps],
                    }
                )
        return result

    def start_run(self, trigger: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs (trigger, started_at) VALUES (?, ?)",
                (trigger, utc_now_iso()),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        found_count: int = 0,
        new_count: int = 0,
        drafts_created: int = 0,
        replies_matched: int = 0,
        error: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, found_count = ?, new_count = ?,
                    drafts_created = ?, replies_matched = ?, error = ?
                WHERE id = ?
                """,
                (
                    utc_now_iso(),
                    found_count,
                    new_count,
                    drafts_created,
                    replies_matched,
                    error,
                    run_id,
                ),
            )

    def get_state(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row and row["value"] is not None else None

    def set_state(self, key: str, value: str | None) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO state (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, utc_now_iso()),
            )

    def export_csv(self, output_path: Path | str) -> Path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.id, c.name AS azienda, c.domain AS dominio, c.company_type AS tipo,
                       o.title AS ruolo, o.location AS sede, o.score, o.curricular_status,
                       a.status AS stato, a.tone AS tono, a.to_email AS email,
                       a.sent_at AS inviata_il, a.follow_up_at AS followup_il,
                       o.canonical_url AS url
                FROM applications a
                JOIN opportunities o ON o.id = a.opportunity_id
                LEFT JOIN companies c ON c.id = a.company_id
                ORDER BY a.id DESC
                """
            ).fetchall()
        headers = [
            "id",
            "azienda",
            "dominio",
            "tipo",
            "ruolo",
            "sede",
            "score",
            "curricular_status",
            "stato",
            "tono",
            "email",
            "inviata_il",
            "followup_il",
            "url",
        ]
        with out.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            for row in rows:
                writer.writerow([row[h] for h in headers])
        return out

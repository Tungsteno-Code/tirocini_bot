"""Pipeline orchestrator (safe for manual /scan, systemd boot/timer, and --dry-run)."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import fcntl
import logging
from pathlib import Path
from typing import Iterator

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from ai_agent import AgyAgent, AgyError
from config import Settings, load_settings
from email_client import (
    email_to_alert_listings,
    fetch_recent_inbox,
    is_job_alert_email,
)
from formatting import format_approval_card, split_telegram_message
from scrapers.base import Listing, fetch_url_listing
from scrapers.registry import build_scrapers
from storage import DraftBundle, Storage, extract_domain
from validator import find_unverified_claims


logger = logging.getLogger(__name__)


@contextmanager
def file_lock(lock_path: Path) -> Iterator[bool]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        try:
            yield acquired
        finally:
            if acquired:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def approval_keyboard(
    bundle: DraftBundle,
    *,
    page_index: int | None = None,
    page_total: int | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if page_index is not None and page_total is not None and page_total > 1:
        prev_idx = (page_index - 1) % page_total
        next_idx = (page_index + 1) % page_total
        rows.append(
            [
                InlineKeyboardButton("⬅️ Prec", callback_data=f"nav:{prev_idx}"),
                InlineKeyboardButton(f"{page_index + 1}/{page_total}", callback_data=f"noop:{bundle.application_id}"),
                InlineKeyboardButton("➡️ Succ", callback_data=f"nav:{next_idx}"),
            ]
        )

    if bundle.apply_method == "email" and bundle.to_email:
        rows.append(
            [
                InlineKeyboardButton("✅ Invia", callback_data=f"send:{bundle.application_id}"),
                InlineKeyboardButton("🔄 Cambia tono", callback_data=f"tone:{bundle.application_id}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("✏️ Modifica", callback_data=f"edit:{bundle.application_id}"),
                InlineKeyboardButton("❌ Salta", callback_data=f"skip:{bundle.application_id}"),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton("🔄 Cambia tono", callback_data=f"tone:{bundle.application_id}"),
                InlineKeyboardButton("✏️ Modifica", callback_data=f"edit:{bundle.application_id}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("☑️ Segna inviata", callback_data=f"manualsent:{bundle.application_id}"),
                InlineKeyboardButton("❌ Salta", callback_data=f"skip:{bundle.application_id}"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def reply_keyboard(application_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎯 Colloquio", callback_data=f"st_interview:{application_id}"),
                InlineKeyboardButton("🙅 Rifiuto", callback_data=f"st_rejected:{application_id}"),
            ],
            [
                InlineKeyboardButton("💬 Ignora", callback_data=f"noop:{application_id}"),
            ],
        ]
    )


async def send_bundle_to_telegram(
    bot: Bot,
    chat_id: int,
    bundle: DraftBundle,
    settings: Settings,
    *,
    page_index: int | None = None,
    page_total: int | None = None,
) -> None:
    cv_name = settings.cv_en_pdf_path.name if bundle.cv_lang == "en" else settings.cv_it_pdf_path.name
    text = format_approval_card(
        bundle,
        dry_run=settings.dry_run,
        from_email=settings.email_address,
        page_index=page_index,
        page_total=page_total,
        max_len=4096 if page_index is not None else None,
        cv_filename=cv_name,
    )
    markup = approval_keyboard(bundle, page_index=page_index, page_total=page_total)
    chunks = split_telegram_message(text)
    for idx, chunk in enumerate(chunks):
        await bot.send_message(
            chat_id=chat_id,
            text=chunk,
            reply_markup=markup if idx == len(chunks) - 1 else None,
            disable_web_page_preview=True,
        )


async def send_draft_carousel(
    bot: Bot,
    chat_id: int,
    storage: Storage,
    settings: Settings,
    *,
    index: int = 0,
) -> bool:
    """Send ONE paginated draft menu (Prec / Succ) instead of flooding Telegram."""
    drafts = storage.list_drafts(limit=50)
    if not drafts:
        return False
    safe_idx = index % len(drafts)
    await send_bundle_to_telegram(
        bot,
        chat_id,
        drafts[safe_idx],
        settings,
        page_index=safe_idx,
        page_total=len(drafts),
    )
    return True


async def process_and_draft_opportunity(
    settings: Settings,
    storage: Storage,
    agent: AgyAgent,
    opportunity_id: int,
    *,
    force_draft: bool = False,
) -> DraftBundle | None:
    row = storage.get_opportunity(opportunity_id)
    if row is None:
        return None

    eval_data = await agent.evaluate_opportunity(
        title=row["title"],
        company_hint=row["company_name"] or "",
        url=row["canonical_url"],
        contact_email=row["contact_email"],
        raw_text=row["raw_text"] or "",
    )

    company_name = str(eval_data.get("company_name") or row["company_name"] or "Azienda sconosciuta").strip()
    company_domain = extract_domain(eval_data.get("company_domain") or eval_data.get("contact_email") or "")
    company_type = str(eval_data.get("company_type") or "unknown")
    company_recap = str(eval_data.get("company_recap_it") or "non verificato").strip()

    company_id = row["company_id"]
    if company_id is not None:
        storage.update_company_profile(
            int(company_id),
            company_type=company_type,
            recap_text=company_recap,
            domain=company_domain,
        )
    else:
        company_id = storage.upsert_company(
            company_name,
            domain=company_domain,
            company_type=company_type,
            recap_text=company_recap,
        )

    score = int(eval_data.get("score") or 0)
    curricular_status = str(eval_data.get("curricular_status") or "da_verificare")
    turin_match = str(eval_data.get("turin_match") or "non_verificato")
    summary_it = str(eval_data.get("summary_it") or "")
    reason_it = str(eval_data.get("reason_it") or "")
    red_flags = str(eval_data.get("red_flags") or "")
    suggested_tone = str(eval_data.get("suggested_tone") or "classic")
    cv_lang = str(eval_data.get("cv_lang") or "it")
    contact_email = (eval_data.get("contact_email") or row["contact_email"] or "").strip() or None
    apply_method = "email" if contact_email else str(eval_data.get("apply_method") or "form")

    on_cooldown, _ = storage.is_company_on_cooldown(int(company_id))
    qualifies = force_draft or (
        score >= settings.min_relevance_score
        and curricular_status != "no"
        and not on_cooldown
    )

    storage.update_opportunity_evaluation(
        opportunity_id,
        score=score,
        curricular_status=curricular_status,
        turin_match=turin_match,
        summary_it=summary_it,
        reason_it=reason_it,
        red_flags=red_flags,
        status="shortlisted" if qualifies else "skipped",
        apply_method=apply_method,
        contact_email=contact_email,
    )

    if not qualifies:
        return None

    draft = await agent.draft_application(
        company_name=company_name,
        company_recap=company_recap,
        role_title=str(eval_data.get("role_title") or row["title"]),
        opp_text=row["raw_text"] or "",
        tone=suggested_tone,
        cv_lang=cv_lang,
    )
    unverified_hits = find_unverified_claims(draft["subject"], draft["body"], settings.profile)
    cv_version = settings.cv_en_pdf_path.name if cv_lang == "en" else settings.cv_it_pdf_path.name

    app_id, created = storage.create_application_draft(
        opportunity_id=opportunity_id,
        company_id=int(company_id),
        tone=suggested_tone,
        cv_lang=cv_lang,
        cv_version=cv_version,
        to_email=contact_email,
        draft_subject=draft["subject"],
        draft_body=draft["body"],
        unverified_hits=unverified_hits,
    )
    if not created and not force_draft:
        return None
    return storage.get_bundle(app_id)


async def ingest_manual_input(
    settings: Settings,
    storage: Storage,
    agent: AgyAgent,
    raw_input: str,
) -> DraftBundle:
    """Ingest a URL or pasted posting text from Telegram `/add` and force-generate a card."""
    text = raw_input.strip()
    if text.startswith(("http://", "https://")) and " " not in text:
        try:
            listing = await fetch_url_listing(text)
        except Exception as exc:
            listing = Listing(
                source="manual_url",
                title="Annuncio da verificare (fetch fallito)",
                company="Da identificare",
                url=text,
                apply_method="unknown",
                raw_text=f"URL: {text}\nErrore fetch automatico: {exc}",
            )
    else:
        url_placeholder = f"manual://{abs(hash(text))}"
        listing = Listing(
            source="manual_text",
            title=text.splitlines()[0][:120] or "Annuncio manuale",
            company="Da identificare",
            url=url_placeholder,
            apply_method="unknown",
            raw_text=text,
        )

    opp_id, _ = storage.save_opportunity(
        source=listing.source,
        title=listing.title,
        company_name=listing.company,
        url=listing.url,
        location=listing.location,
        apply_method=listing.apply_method,
        contact_email=listing.contact_email,
        raw_text=listing.raw_text,
    )
    bundle = await process_and_draft_opportunity(
        settings, storage, agent, opp_id, force_draft=True
    )
    if bundle is None:
        raise RuntimeError("Impossibile creare la bozza per l'annuncio indicato.")
    return bundle


async def generate_drafts_batch(
    settings: Settings,
    *,
    target_drafts: int = 10,
    max_evaluations: int = 25,
    bot: Bot | None = None,
) -> dict[str, int | str | None]:
    """Evaluate queued `new` opportunities until `target_drafts` drafts are created (or cap/queue hit)."""
    lock_path = settings.db_path.parent / "scan.lock"
    with file_lock(lock_path) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}

        storage = Storage(settings.db_path)
        agent = AgyAgent(settings)
        evaluated = 0
        drafts_created = 0
        high_score_bundles: list[DraftBundle] = []
        errors: list[str] = []

        while drafts_created < target_drafts and evaluated < max_evaluations:
            batch = storage.get_unscored_opportunities(limit=min(5, max_evaluations - evaluated))
            if not batch:
                break
            for row in batch:
                if drafts_created >= target_drafts or evaluated >= max_evaluations:
                    break
                evaluated += 1
                try:
                    bundle = await process_and_draft_opportunity(
                        settings, storage, agent, int(row["id"])
                    )
                    if bundle is not None:
                        drafts_created += 1
                        if (bundle.score or 0) >= settings.high_score_alert_threshold:
                            high_score_bundles.append(bundle)
                except Exception as exc:
                    logger.exception("AI evaluation failed for opp %s", row["id"])
                    errors.append(f"opp {row['id']}: {exc}")

        remaining = len(storage.get_unscored_opportunities(limit=500))
        if bot is not None:
            lines = [
                f"✅ Generazione bozze completata",
                f"• Nuove bozze create: {drafts_created}/{target_drafts}",
                f"• Offerte valutate: {evaluated} | In coda: {remaining}",
            ]
            if high_score_bundles:
                lines.append(f"🔥 Top {settings.high_score_alert_threshold}+:")
                for hb in high_score_bundles:
                    lines.append(f"  - {hb.company_name} ({hb.score}/100)")
            if errors:
                lines.append(f"⚠️ Errori: {len(errors)} ({'; '.join(errors)[:300]})")
            await bot.send_message(chat_id=settings.allowed_user_id, text="\n".join(lines))
            if drafts_created > 0:
                await send_draft_carousel(bot, settings.allowed_user_id, storage, settings, index=0)

        return {
            "status": "ok",
            "evaluated": evaluated,
            "drafts": drafts_created,
            "remaining": remaining,
            "errors": len(errors),
        }


async def run_scan(
    settings: Settings,
    *,
    trigger: str = "manual",
    bot: Bot | None = None,
    notify_telegram: bool = True,
) -> dict[str, int | str | None]:
    """Execute one locked scan cycle: replies -> follow-ups -> alerts -> scrapers -> AI drafts."""
    lock_path = settings.db_path.parent / "scan.lock"
    with file_lock(lock_path) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}

        storage = Storage(settings.db_path)
        agent = AgyAgent(settings)
        run_id = storage.start_run(trigger)

        found_count = 0
        new_count = 0
        drafts_created = 0
        high_score_bundles: list[DraftBundle] = []
        replies_matched = 0
        errors: list[str] = []

        own_bot = False
        if notify_telegram and bot is None and settings.telegram_bot_token and settings.allowed_user_id:
            bot = Bot(token=settings.telegram_bot_token)
            own_bot = True

        try:
            # 1. Check IMAP (replies + job alerts) in read-only mode.
            if settings.email_enabled:
                try:
                    inbound_list = await asyncio.to_thread(fetch_recent_inbox, settings)
                    for mail in inbound_list:
                        matched_app_id = storage.match_reply_to_application(
                            in_reply_to=mail.in_reply_to,
                            references=mail.references,
                            from_addr=mail.from_addr,
                        )
                        if matched_app_id is not None:
                            inserted = storage.record_message(
                                application_id=matched_app_id,
                                direction="in",
                                rfc_message_id=mail.rfc_message_id,
                                in_reply_to=mail.in_reply_to,
                                from_addr=mail.from_addr,
                                to_addr=mail.to_addr,
                                subject=mail.subject,
                                body_text=mail.body_text,
                                sent_or_recv_at=mail.received_at,
                            )
                            if inserted:
                                replies_matched += 1
                                bundle = storage.get_bundle(matched_app_id)
                                if bundle and bundle.status == "sent":
                                    storage.transition_application_status(
                                        matched_app_id,
                                        expected_from=("sent",),
                                        new_status="replied",
                                        source="imap_sync",
                                        note=f"Risposta da {mail.from_addr}",
                                    )
                                try:
                                    cls_res = await agent.classify_reply(
                                        company_name=bundle.company_name if bundle else "",
                                        role_title=bundle.title if bundle else "",
                                        reply_subject=mail.subject,
                                        reply_body=mail.body_text,
                                    )
                                except AgyError as exc:
                                    cls_res = {
                                        "classification": "other",
                                        "summary_it": f"(classificazione AI non riuscita: {exc})",
                                        "suggested_reply_it": "",
                                    }
                                if bot and notify_telegram:
                                    msg = (
                                        f"📩 Nuova risposta email\n"
                                        f"🏢 {bundle.company_name if bundle else mail.from_addr} — "
                                        f"{bundle.title if bundle else ''}\n"
                                        f"Da: {mail.from_addr}\n"
                                        f"Oggetto: {mail.subject}\n"
                                        f"Classificazione AI: {cls_res['classification']}\n"
                                        f"Riassunto: {cls_res['summary_it']}\n"
                                    )
                                    if cls_res["suggested_reply_it"]:
                                        msg += f"\nBozza risposta:\n{cls_res['suggested_reply_it']}"
                                    for chunk in split_telegram_message(msg):
                                        await bot.send_message(
                                            chat_id=settings.allowed_user_id,
                                            text=chunk,
                                            reply_markup=reply_keyboard(matched_app_id),
                                        )
                        elif is_job_alert_email(mail, settings):
                            for listing in email_to_alert_listings(mail):
                                found_count += 1
                                _, is_new = storage.save_opportunity(
                                    source=listing.source,
                                    title=listing.title,
                                    company_name=listing.company,
                                    url=listing.url,
                                    location=listing.location,
                                    apply_method=listing.apply_method,
                                    contact_email=listing.contact_email,
                                    raw_text=listing.raw_text,
                                    external_id=listing.external_id,
                                )
                                if is_new:
                                    new_count += 1
                except Exception as exc:
                    logger.exception("IMAP sync failed")
                    errors.append(f"IMAP: {exc}")

            # 2. Run configured public web scrapers.
            for scraper in build_scrapers(settings.sources):
                try:
                    listings = await scraper.fetch()
                    for listing in listings:
                        found_count += 1
                        _, is_new = storage.save_opportunity(
                            source=listing.source,
                            title=listing.title,
                            company_name=listing.company,
                            url=listing.url,
                            location=listing.location,
                            apply_method=listing.apply_method,
                            contact_email=listing.contact_email,
                            raw_text=listing.raw_text,
                            external_id=listing.external_id,
                        )
                        if is_new:
                            new_count += 1
                except Exception as exc:
                    logger.exception("Scraper %s failed", scraper.name)
                    errors.append(f"Scraper {scraper.name}: {exc}")

            # 3. Evaluate unscored opportunities with agy -p and create approval cards.
            # Cap per run so Telegram stays readable (remaining stay queued in SQLite).
            unscored = storage.get_unscored_opportunities(limit=8)
            for row in unscored:
                try:
                    bundle = await process_and_draft_opportunity(
                        settings, storage, agent, int(row["id"])
                    )
                    if bundle is not None:
                        drafts_created += 1
                        if (bundle.score or 0) >= settings.high_score_alert_threshold:
                            high_score_bundles.append(bundle)
                except Exception as exc:
                    logger.exception("AI evaluation failed for opp %s", row["id"])
                    errors.append(f"AI opp {row['id']}: {exc}")

            # 4. Notify due follow-ups.
            due = storage.get_due_follow_ups()
            if due and bot and notify_telegram:
                lines = ["⏰ Follow-up in scadenza:"]
                for b in due[:10]:
                    lines.append(f"• {b.company_name} — {b.title} (inviata il {(b.sent_at or '')[:10]})")
                await bot.send_message(
                    chat_id=settings.allowed_user_id,
                    text="\n".join(lines),
                )

            err_text = "; ".join(errors) if errors else None
            storage.finish_run(
                run_id,
                found_count=found_count,
                new_count=new_count,
                drafts_created=drafts_created,
                replies_matched=replies_matched,
                error=err_text,
            )

            if bot and notify_telegram:
                # Notify immediately only for truly standout opportunities (score >= threshold, default 80+).
                if high_score_bundles:
                    lines = [f"🔥 Aziende molto interessanti trovate ({settings.high_score_alert_threshold}+):"]
                    for hb in high_score_bundles:
                        recap_short = (hb.company_recap or "non verificato").replace("\n", " ")
                        if len(recap_short) > 220:
                            recap_short = recap_short[:219].rstrip() + "…"
                        lines.append(
                            f"\n• {hb.company_name} — {hb.title} ({hb.score}/100)\n  {recap_short}"
                        )
                    lines.append("\nManda /drafts per aprire le bozze e approvarle.")
                    for chunk in split_telegram_message("\n".join(lines)):
                        await bot.send_message(
                            chat_id=settings.allowed_user_id,
                            text=chunk,
                            disable_web_page_preview=True,
                        )

                # Send short scan summary only on manual /scan (timer scans stay quiet unless 80+ / replies / follow-ups).
                if trigger == "manual":
                    summary = (
                        f"📊 Scan ({trigger}) completato\n"
                        f"• Trovate: {found_count} | Nuove: {new_count}\n"
                        f"• Nuove bozze salvate: {drafts_created} (aprile con /drafts)\n"
                        f"• Top {settings.high_score_alert_threshold}+: {len(high_score_bundles)}\n"
                        f"• Risposte abbinate: {replies_matched}"
                    )
                    if err_text:
                        summary += f"\n⚠️ Avvisi: {err_text[:500]}"
                    await bot.send_message(chat_id=settings.allowed_user_id, text=summary)

            return {
                "status": "ok",
                "found": found_count,
                "new": new_count,
                "drafts": drafts_created,
                "replies": replies_matched,
                "error": err_text,
            }
        finally:
            if own_bot and bot is not None:
                await bot.shutdown()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Run one tirocini-bot scan cycle.")
    parser.add_argument("--trigger", default="manual", choices=["manual", "boot", "timer"])
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram notifications or emails.")
    args = parser.parse_args()

    settings = load_settings(require_telegram=not args.dry_run)
    result = asyncio.run(
        run_scan(settings, trigger=args.trigger, notify_telegram=not args.dry_run)
    )
    print(result)


if __name__ == "__main__":
    main()

"""Single-user Telegram bot (long polling, paginated draft carousel, role-aligned /ai assistant)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ai_agent import AgyAgent, AgyError
from config import BASE_DIR, Settings, load_settings
from email_client import send_application_email
from formatting import format_approval_card, markdown_to_telegram_html, split_telegram_message
from runner import (
    approval_keyboard,
    generate_drafts_batch,
    ingest_manual_input,
    run_scan,
    send_bundle_to_telegram,
    send_draft_carousel,
)
from storage import Storage
from validator import find_unverified_claims


logger = logging.getLogger(__name__)


def is_authorized_update(update: Update | None, allowed_user_id: int) -> bool:
    """Strictly allow only private chats from the single configured Telegram user ID."""
    if update is None:
        return False
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None:
        return False
    return user.id == allowed_user_id and chat.type == "private"


def _cv_path_for_lang(settings: Settings, cv_lang: str) -> Path:
    return settings.cv_en_pdf_path if cv_lang == "en" else settings.cv_it_pdf_path


def _build_assistant_context(settings: Settings, storage: Storage) -> str:
    summary = storage.get_pipeline_summary()
    drafts = storage.list_drafts(limit=20)
    draft_names = [f"#{d.application_id} {d.company_name} ({d.score or 'n/d'})" for d in drafts]
    last_run = summary["last_run"]
    last_txt = (
        f"{last_run['trigger']} il {last_run['started_at'][:16]} (trovate {last_run['found_count']}, nuove {last_run['new_count']}, bozze {last_run['drafts_created']})"
        if last_run
        else "nessuno"
    )
    return (
        f"Modalità invio: {'DRY_RUN (simulato)' if settings.dry_run else 'REALE (solo dopo tap Invia)'} | "
        f"Gmail IMAP/SMTP: {'attiva' if settings.email_enabled else 'disattivata'}\n"
        f"Aziende in DB: {summary['companies_total']} | Annunci visti: {summary['opportunities_total']} | "
        f"Inviate oggi: {summary['sent_today']}/{settings.max_emails_per_day}\n"
        f"Stati candidature: {summary['application_counts']}\n"
        f"Bozze in attesa: {', '.join(draft_names) if draft_names else 'nessuna'}\n"
        f"Ultimo scan: {last_txt}"
    )


def build_application(settings: Settings) -> Application:
    storage = Storage(settings.db_path)
    agent = AgyAgent(settings)
    app = Application.builder().token(settings.telegram_bot_token).build()

    user_filter = filters.User(user_id=settings.allowed_user_id) & filters.ChatType.PRIVATE

    async def render_carousel_in_place(message, index: int) -> None:
        drafts = storage.list_drafts(limit=50)
        if not drafts:
            await message.edit_text("🎉 Nessuna bozza in attesa di approvazione.")
            return
        safe_idx = index % len(drafts)
        bundle = drafts[safe_idx]
        cv_name = _cv_path_for_lang(settings, bundle.cv_lang).name
        text = format_approval_card(
            bundle,
            dry_run=settings.dry_run,
            from_email=settings.email_address,
            page_index=safe_idx,
            page_total=len(drafts),
            max_len=4096,
            cv_filename=cv_name,
        )
        markup = approval_keyboard(bundle, page_index=safe_idx, page_total=len(drafts))
        try:
            await message.edit_text(
                text=text,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                await message.reply_text(text=text, reply_markup=markup, disable_web_page_preview=True)

    async def show_company_history(chat_target, query: str) -> None:
        matches = storage.get_company_history(query)
        if not matches:
            await chat_target.reply_text(f"Nessuna azienda trovata per '{query}'.")
            return
        blocks: list[str] = []
        for item in matches:
            c = item["company"]
            block = [
                f"🏢 {c['name']} ({c['company_type']})",
                f"• Dominio: {c['domain'] or 'n/d'}",
                f"• Recap: {c['recap_text'] or 'non verificato'}",
                f"• Cooldown fino a: {(c['cooldown_until'] or 'nessuno')[:10]}",
            ]
            if item["applications"]:
                block.append("• Candidature:")
                for a in item["applications"]:
                    block.append(f"  - #{a['id']} {a['title']} [{a['status']}] ({(a['sent_at'] or 'bozza')[:10]})")
            else:
                block.append("• Candidature: nessuna")
            blocks.append("\n".join(block))
        for chunk in split_telegram_message("\n\n".join(blocks)):
            await chat_target.reply_text(chunk, disable_web_page_preview=True)

    async def send_pipeline_summary(chat_target) -> None:
        summary = storage.get_pipeline_summary()
        counts = summary["application_counts"]
        last_run = summary["last_run"]
        lines = [
            "📊 Pipeline Tirocini",
            f"• Aziende tracciate: {summary['companies_total']}",
            f"• Annunci visti: {summary['opportunities_total']}",
            f"• Invii oggi: {summary['sent_today']}/{settings.max_emails_per_day}",
            "",
            "Stati candidature:",
        ]
        if counts:
            for status, cnt in sorted(counts.items()):
                lines.append(f"  - {status}: {cnt}")
        else:
            lines.append("  (nessuna candidatura ancora)")
        if last_run:
            lines.append(
                f"\nUltimo scan: {last_run['trigger']} — {last_run['started_at'][:16]} "
                f"(trovate: {last_run['found_count']}, nuove: {last_run['new_count']}, bozze: {last_run['drafts_created']})"
            )
        await chat_target.reply_text("\n".join(lines))

    async def handle_assistant_request(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
        conv_id = storage.get_state("telegram_conversation_id")
        ctx_summary = _build_assistant_context(settings, storage)
        try:
            res, new_conv_id = await agent.assistant_turn(
                text,
                context_summary=ctx_summary,
                conversation_id=conv_id,
            )
            if new_conv_id:
                storage.set_state("telegram_conversation_id", new_conv_id)
        except AgyError as exc:
            await update.effective_message.reply_text(f"⚠️ Errore assistente agy: {exc}")
            return

        if res["reply_it"]:
            for chunk in split_telegram_message(res["reply_it"]):
                try:
                    await update.effective_message.reply_text(
                        markdown_to_telegram_html(chunk),
                        parse_mode=ParseMode.HTML,
                    )
                except BadRequest:
                    await update.effective_message.reply_text(chunk.replace("**", ""))

        action = res["action"]
        target = res["target"]
        instruction = res["instruction"]

        if action == "run_scan":
            await run_scan(settings, trigger="manual", bot=context.bot, notify_telegram=True)
        elif action == "new_drafts":
            await generate_drafts_batch(settings, target_drafts=10, max_evaluations=25, bot=context.bot)
        elif action == "show_drafts":
            ok = await send_draft_carousel(context.bot, settings.allowed_user_id, storage, settings, index=0)
            if not ok:
                await update.effective_message.reply_text("Nessuna bozza in attesa di approvazione.")
        elif action == "show_pipeline":
            await send_pipeline_summary(update.effective_message)
        elif action == "show_company" and target:
            await show_company_history(update.effective_message, target)
        elif action == "show_followup":
            due = storage.get_due_follow_ups()
            if not due:
                await update.effective_message.reply_text("Nessun follow-up in scadenza.")
            else:
                lines = ["⏰ Follow-up in scadenza:"]
                for b in due:
                    lines.append(f"• #{b.application_id} {b.company_name} — {b.title} (inviata il {(b.sent_at or '')[:10]})")
                await update.effective_message.reply_text("\n".join(lines))
        elif action == "export_csv":
            out_path = BASE_DIR / "data" / "exports" / "pipeline.csv"
            storage.export_csv(out_path)
            with out_path.open("rb") as fh:
                await update.effective_message.reply_document(document=fh, filename="tirocini_pipeline.csv")
        elif action == "add_opportunity" and target:
            bundle = await ingest_manual_input(settings, storage, agent, target)
            await send_bundle_to_telegram(context.bot, settings.allowed_user_id, bundle, settings)
        elif action == "revise_draft" and target:
            drafts = storage.list_drafts(limit=50)
            match = next(
                (
                    (idx, d)
                    for idx, d in enumerate(drafts)
                    if target.lower() in d.company_name.lower() or target == str(d.application_id)
                ),
                None,
            )
            if match is None:
                await update.effective_message.reply_text(f"Non ho trovato nessuna bozza in attesa per '{target}'.")
                return
            idx, b = match
            opp = storage.get_opportunity(b.opportunity_id)
            draft = await agent.draft_application(
                company_name=b.company_name,
                company_recap=b.company_recap or "non verificato",
                role_title=b.title,
                opp_text=(opp["raw_text"] if opp else "") or "",
                tone=b.tone,
                cv_lang=b.cv_lang,
                user_feedback=instruction or text,
            )
            hits = find_unverified_claims(draft["subject"], draft["body"], settings.profile)
            storage.update_application_draft(
                b.application_id,
                draft_subject=draft["subject"],
                draft_body=draft["body"],
                unverified_hits=hits,
            )
            await send_draft_carousel(context.bot, settings.allowed_user_id, storage, settings, index=idx)

    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        mode = "DRY_RUN (nessuna email reale)" if settings.dry_run else "INVIO REALE ATTIVO"
        email_state = "attiva" if settings.email_enabled else "disattivata"
        first_name = (str(settings.profile.get("full_name") or "").split() or [""])[0]
        greeting = f"Ciao {first_name} 👋" if first_name else "Ciao 👋"
        await update.effective_message.reply_text(
            f"{greeting} Bot tirocini pronto.\n"
            f"• Modalità: {mode}\n"
            f"• Gmail IMAP/SMTP: {email_state}\n"
            f"• Modello agy: {settings.agy_model}\n\n"
            "Comandi:\n"
            "/ai <richiesta> — chiedimi qualsiasi cosa (o scrivi direttamente in chat)\n"
            "/drafts — menu bozze con Prec / Succ (ordinate per score)\n"
            "/newbozze — genera 10 nuove bozze dalla coda in DB\n"
            "/scan — avvia scansione adesso\n"
            "/add <url o testo> — aggiungi annuncio e crea recap + bozza\n"
            "/pipeline — riepilogo stati candidature\n"
            "/azienda <nome> — storico completo di un'azienda\n"
            "/followup — candidature oltre i giorni di attesa\n"
            "/export — esporta pipeline in CSV\n"
            "/new — resetta la conversazione con agy"
        )

    async def cmd_ai(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        raw = " ".join(context.args or []).strip()
        if not raw:
            await update.effective_message.reply_text("Uso: /ai <cosa vuoi che faccia o ti dica>")
            return
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
        await handle_assistant_request(update, context, raw)

    async def cmd_newbozze(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        await update.effective_message.reply_text(
            "⏳ Genero fino a 10 nuove bozze dalle offerte in coda (con priorità alle email HR dirette)..."
        )
        res = await generate_drafts_batch(
            settings,
            target_drafts=10,
            max_evaluations=25,
            bot=context.bot,
        )
        if res.get("status") == "skipped_locked":
            await update.effective_message.reply_text(
                "⚠️ C'è già uno scan in corso in background. Riprova tra un minuto."
            )

    async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        await update.effective_message.reply_text("⏳ Avvio scan sulle fonti di Torino e Gmail...")
        await run_scan(settings, trigger="manual", bot=context.bot, notify_telegram=True)

    async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        raw = " ".join(context.args or []).strip()
        if not raw:
            await update.effective_message.reply_text("Uso: /add <URL pubblico oppure testo dell'annuncio>")
            return
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
        try:
            bundle = await ingest_manual_input(settings, storage, agent, raw)
            await send_bundle_to_telegram(context.bot, settings.allowed_user_id, bundle, settings)
        except Exception as exc:
            logger.exception("/add failed")
            await update.effective_message.reply_text(f"❌ Errore su /add: {exc}")

    async def cmd_drafts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        ok = await send_draft_carousel(context.bot, settings.allowed_user_id, storage, settings, index=0)
        if not ok:
            await update.effective_message.reply_text("Nessuna bozza in attesa di approvazione.")

    async def cmd_pipeline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        await send_pipeline_summary(update.effective_message)

    async def cmd_azienda(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        query = " ".join(context.args or []).strip()
        if not query:
            await update.effective_message.reply_text("Uso: /azienda <nome o dominio>")
            return
        await show_company_history(update.effective_message, query)

    async def cmd_followup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        due = storage.get_due_follow_ups()
        if not due:
            await update.effective_message.reply_text("Nessun follow-up in scadenza.")
            return
        lines = ["⏰ Follow-up in scadenza:"]
        for b in due:
            lines.append(f"• #{b.application_id} {b.company_name} — {b.title} (inviata il {(b.sent_at or '')[:10]})")
        await update.effective_message.reply_text("\n".join(lines))

    async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        out_path = BASE_DIR / "data" / "exports" / "pipeline.csv"
        storage.export_csv(out_path)
        with out_path.open("rb") as fh:
            await update.effective_message.reply_document(document=fh, filename="tirocini_pipeline.csv")

    async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        storage.set_state("telegram_conversation_id", None)
        await update.effective_message.reply_text("🆕 Conversazione con agy resettata.")

    async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        query = update.callback_query
        await query.answer()
        data = query.data or ""
        if ":" not in data:
            return
        action, id_str = data.split(":", 1)
        if not id_str.isdigit():
            return

        if action == "nav":
            await render_carousel_in_place(query.message, int(id_str))
            return
        if action == "noop":
            return

        app_id = int(id_str)
        bundle = storage.get_bundle(app_id)
        if bundle is None:
            await query.message.reply_text("Candidatura non trovata.")
            return

        drafts_before = storage.list_drafts(limit=50)
        current_idx = next(
            (i for i, d in enumerate(drafts_before) if d.application_id == app_id), 0
        )

        if action == "skip":
            ok = storage.transition_application_status(
                app_id,
                expected_from=("draft", "failed"),
                new_status="skipped",
                source="bot_tap",
                note="Saltata da Telegram",
            )
            if ok:
                await query.message.reply_text(f"❌ Saltata: {bundle.company_name}")
                await render_carousel_in_place(query.message, current_idx)
            else:
                await query.message.reply_text(f"Impossibile saltare (stato attuale: {bundle.status}).")
        elif action == "manualsent":
            ok = storage.transition_application_status(
                app_id,
                expected_from=("draft",),
                new_status="sent",
                source="bot_tap",
                note="Candidatura web segnata come inviata manualmente",
                follow_up_days=settings.follow_up_days,
                mark_sent=True,
                cooldown_days=settings.company_cooldown_days,
            )
            if ok:
                await query.message.reply_text(
                    f"☑️ Segnata come inviata: {bundle.company_name} (follow-up fra {settings.follow_up_days} gg)."
                )
                await render_carousel_in_place(query.message, current_idx)
            else:
                await query.message.reply_text(f"Stato già aggiornato: {bundle.status}.")
        elif action == "tone":
            if bundle.status != "draft":
                await query.message.reply_text(f"Non modificabile (stato: {bundle.status}).")
                return
            new_tone = "classic" if bundle.tone == "ai_disclosed" else "ai_disclosed"
            opp = storage.get_opportunity(bundle.opportunity_id)
            draft = await agent.draft_application(
                company_name=bundle.company_name,
                company_recap=bundle.company_recap or "non verificato",
                role_title=bundle.title,
                opp_text=(opp["raw_text"] if opp else "") or "",
                tone=new_tone,
                cv_lang=bundle.cv_lang,
            )
            hits = find_unverified_claims(draft["subject"], draft["body"], settings.profile)
            storage.update_application_draft(
                app_id,
                tone=new_tone,
                draft_subject=draft["subject"],
                draft_body=draft["body"],
                unverified_hits=hits,
            )
            await render_carousel_in_place(query.message, current_idx)
        elif action == "edit":
            if bundle.status != "draft":
                await query.message.reply_text(f"Non modificabile (stato: {bundle.status}).")
                return
            storage.set_state("pending_edit_app_id", str(app_id))
            await query.message.reply_text(
                f"✏️ Scrivimi nel prossimo messaggio cosa vuoi cambiare nella bozza per {bundle.company_name}."
            )
        elif action == "send":
            if not bundle.to_email:
                await query.message.reply_text("Nessun indirizzo email per questa offerta (usa il kit form web).")
                return
            if storage.count_sent_today() >= settings.max_emails_per_day:
                await query.message.reply_text(
                    f"🛑 Raggiunto limite giornaliero ({settings.max_emails_per_day} email/giorno)."
                )
                return
            locked = storage.transition_application_status(
                app_id,
                expected_from=("draft",),
                new_status="sending",
                source="bot_tap",
                note="Approvata da Telegram, invio in corso",
            )
            if not locked:
                await query.message.reply_text(f"Invio già in corso o completato (stato: {bundle.status}).")
                return

            cv_path = _cv_path_for_lang(settings, bundle.cv_lang)
            try:
                msg_id, actually_sent = await asyncio.to_thread(
                    send_application_email,
                    settings,
                    to_addr=bundle.to_email,
                    subject=bundle.draft_subject or f"Candidatura tirocinio curricolare — {bundle.title}",
                    body=bundle.draft_body or "",
                    cv_pdf_path=cv_path,
                )
                if actually_sent:
                    storage.transition_application_status(
                        app_id,
                        expected_from=("sending",),
                        new_status="sent",
                        source="smtp",
                        note=f"Inviata a {bundle.to_email} ({msg_id})",
                        follow_up_days=settings.follow_up_days,
                        mark_sent=True,
                        cooldown_days=settings.company_cooldown_days,
                    )
                    storage.record_message(
                        application_id=app_id,
                        direction="out",
                        rfc_message_id=msg_id,
                        from_addr=settings.email_address,
                        to_addr=bundle.to_email,
                        subject=bundle.draft_subject,
                        body_text=bundle.draft_body,
                    )
                    await query.message.reply_text(
                        f"✅ Email inviata a {bundle.to_email} con allegato {cv_path.name}."
                    )
                    await render_carousel_in_place(query.message, current_idx)
                else:
                    storage.transition_application_status(
                        app_id,
                        expected_from=("sending",),
                        new_status="draft",
                        source="smtp",
                        note="Simulazione DRY_RUN completata (nessuna email spedita)",
                    )
                    await query.message.reply_text(
                        f"🧪 [DRY_RUN] Invio simulato verso {bundle.to_email} (allegato: {cv_path.name})."
                    )
            except Exception as exc:
                storage.transition_application_status(
                    app_id,
                    expected_from=("sending",),
                    new_status="failed",
                    source="smtp",
                    note=f"Errore SMTP: {exc}",
                )
                await query.message.reply_text(f"❌ Errore invio SMTP: {exc}")
        elif action == "st_interview":
            storage.transition_application_status(
                app_id,
                expected_from=None,
                new_status="interview",
                source="bot_tap",
                note="Segnato colloquio da Telegram",
            )
            await query.message.reply_text(f"🎯 Stato aggiornato a COLLOQUIO per {bundle.company_name}!")
        elif action == "st_rejected":
            storage.transition_application_status(
                app_id,
                expected_from=None,
                new_status="rejected",
                source="bot_tap",
                note="Segnato rifiuto da Telegram",
            )
            await query.message.reply_text(f"🙅 Stato aggiornato a RIFIUTATA per {bundle.company_name}.")

    async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, settings.allowed_user_id):
            return
        text = (update.effective_message.text or "").strip()
        if not text:
            return
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)

        pending_edit_id = storage.get_state("pending_edit_app_id")
        if pending_edit_id and pending_edit_id.isdigit():
            app_id = int(pending_edit_id)
            storage.set_state("pending_edit_app_id", None)
            bundle = storage.get_bundle(app_id)
            if bundle and bundle.status == "draft":
                opp = storage.get_opportunity(bundle.opportunity_id)
                draft = await agent.draft_application(
                    company_name=bundle.company_name,
                    company_recap=bundle.company_recap or "non verificato",
                    role_title=bundle.title,
                    opp_text=(opp["raw_text"] if opp else "") or "",
                    tone=bundle.tone,
                    cv_lang=bundle.cv_lang,
                    user_feedback=text,
                )
                hits = find_unverified_claims(draft["subject"], draft["body"], settings.profile)
                storage.update_application_draft(
                    app_id,
                    draft_subject=draft["subject"],
                    draft_body=draft["body"],
                    unverified_hits=hits,
                )
                drafts = storage.list_drafts(limit=50)
                idx = next((i for i, d in enumerate(drafts) if d.application_id == app_id), 0)
                await send_draft_carousel(context.bot, settings.allowed_user_id, storage, settings, index=idx)
                return

        await handle_assistant_request(update, context, text)

    app.add_handler(CommandHandler(["start", "help"], cmd_start, filters=user_filter))
    app.add_handler(CommandHandler("ai", cmd_ai, filters=user_filter))
    app.add_handler(CommandHandler("scan", cmd_scan, filters=user_filter))
    app.add_handler(CommandHandler("add", cmd_add, filters=user_filter))
    app.add_handler(CommandHandler("drafts", cmd_drafts, filters=user_filter))
    app.add_handler(CommandHandler("newbozze", cmd_newbozze, filters=user_filter))
    app.add_handler(CommandHandler("pipeline", cmd_pipeline, filters=user_filter))
    app.add_handler(CommandHandler("azienda", cmd_azienda, filters=user_filter))
    app.add_handler(CommandHandler("followup", cmd_followup, filters=user_filter))
    app.add_handler(CommandHandler("export", cmd_export, filters=user_filter))
    app.add_handler(CommandHandler("new", cmd_new, filters=user_filter))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(user_filter & filters.TEXT & ~filters.COMMAND, handle_text))

    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings(require_telegram=True)
    app = build_application(settings)
    logger.info(
        "Starting tirocini-bot polling (allowed_user_id=%s, dry_run=%s)",
        settings.allowed_user_id,
        settings.dry_run,
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()

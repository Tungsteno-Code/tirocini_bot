# Tirocini Bot (Torino IT — Tirocinio Curricolare)

Bot Telegram locale pensato per studenti di **Ingegneria Informatica (Politecnico di Torino)** che cercano un **tirocinio curricolare in ambito IT nel Comune di Torino**.

Gira interamente sul tuo PC sfruttando il tuo account personale **`agy`** già autenticato (`agy login`):
- raccoglie aziende/annunci reali di Torino (API ATS pubblica, `I3P Startups`, `CIM 4.0`, `CSI Piemonte`, software house locali con email HR dirette, alert email Gmail multi-gestore e `/add <url|testo>`),
- mostra sempre un **recap azienda verificato** prima della **bozza email** (corta, naturale, zero aziendalese, con validator anti-invenzioni),
- **non invia mai nulla automaticamente**: ogni email parte solo dopo il tuo tap **`✅ Invia`** su Telegram,
- verifica in modo fail-closed che il **PDF del CV sia realmente allegato** prima di spedire,
- tiene traccia su **SQLite** di aziende, candidature, cooldown, risposte IMAP (`readonly=True`) e follow-up.

> **Uso personale:** ogni persona deve usarlo sul proprio PC con il **proprio** account `agy`, il proprio bot Telegram e la propria Gmail.

## Setup rapido (5 minuti)

1. **Prerequisiti:** Linux con `python3` (`venv`), `systemd --user` e **`agy`** già installato e loggato (`agy login`).
2. **Clona e installa:**
   ```bash
   git clone <URL_REPO> ~/tirocini-bot
   cd ~/tirocini-bot
   chmod +x install.sh
   ./install.sh
   ```
3. **Crea il bot Telegram:**
   - Crea un bot con **`@BotFather`** (`/newbot`) e copia il token.
   - Recupera il tuo ID numerico con **`@userinfobot`**.
   - Inserisci `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_ID`, `CV_IT_PDF_PATH` e `CV_EN_PDF_PATH` in `.env` (lascia **`DRY_RUN=true`** per i primi test!).
4. **Personalizza il tuo profilo:**
   - Modifica `profile.json` con nome, email, telefono, università, CFU, competenze reali e lista di eventuali claim da bloccare (`forbidden_unverified_claims`).
5. **Collega Gmail (opzionale per alert e invio email):**
   - Crea una *App Password* Google a 16 caratteri: https://myaccount.google.com/apppasswords
   - Lancia `.venv/bin/python setup_gmail.py` (testa IMAP `readonly=True` + SMTP e aggiorna `.env`).
   - Attiva Job Alert verso la tua Gmail su **Indeed**, **AlmaLaurea**, **InfoJobs** o **LinkedIn** per `tirocinio informatica` a `Torino`.
6. **Avvia in automatico:**
   ```bash
   systemctl --user enable --now tirocini-bot.service tirocini-scan.timer
   ```
   *(Di default parte al login; per farlo girare anche prima del login grafico: `sudo loginctl enable-linger $USER`.)*

## Comandi Telegram

- `/ai <richiesta>` (o testo libero) — assistente allineato al ruolo e ai numeri reali del DB
- `/drafts` — menu bozze unico (`⬅️ Prec` / `➡️ Succ`), ordinato per punteggio decrescente
- `/newbozze` — genera fino a 10 nuove bozze dalla coda in SQLite (priorità alle email HR dirette)
- `/scan` — esegue subito controllo risposte IMAP, alert, scraper e valutazione nuove offerte
- `/add <url o testo>` — aggiunge un annuncio visto dal telefono e crea recap + bozza
- `/pipeline` — riepilogo numerico degli stati candidature
- `/azienda <nome>` — storico e recap di un'azienda
- `/followup` — candidature oltre i giorni di attesa senza risposta
- `/export` — esporta la pipeline in CSV
- `/new` — resetta la memoria della chat libera con `agy`

*(Gli scan automatici ogni 3 ore restano silenziosi e ti scrivono solo se trovano aziende `80+`, risposte email o follow-up in scadenza.)*

## Test e log

```bash
.venv/bin/python -m unittest discover -s tests -v
journalctl --user -u tirocini-bot.service -f
journalctl --user -u tirocini-scan.service -n 50
```

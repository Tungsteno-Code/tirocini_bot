"""Interactive 1-minute setup for Gmail App Password (tests IMAP readonly + SMTP)."""

from __future__ import annotations

import getpass
import imaplib
import os
from pathlib import Path
import re
import smtplib
import ssl
import subprocess


ENV_PATH = Path(__file__).resolve().parent / ".env"


def _set_env_key(content: str, key: str, value: str) -> str:
    pattern = rf"^{re.escape(key)}=.*$"
    line = f"{key}={value}"
    if re.search(pattern, content, flags=re.MULTILINE):
        return re.sub(pattern, line, content, flags=re.MULTILINE)
    return content.rstrip("\n") + f"\n{line}\n"


def _test_gmail(email_addr: str, app_password: str) -> None:
    ctx = ssl.create_default_context()
    print("-> Test IMAP (sola lettura)...", flush=True)
    with imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=ctx) as imap:
        imap.login(email_addr, app_password)
        st, _ = imap.select("INBOX", readonly=True)
        if st != "OK":
            raise RuntimeError("Login IMAP OK ma INBOX non leggibile.")
    print("   IMAP OK!")

    print("-> Test SMTP (solo login, nessuna email spedita)...", flush=True)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=20) as smtp:
        smtp.login(email_addr, app_password)
    print("   SMTP OK!")


def main() -> None:
    if not ENV_PATH.exists():
        raise SystemExit(f"File .env non trovato: {ENV_PATH}")

    content = ENV_PATH.read_text(encoding="utf-8")
    m = re.search(r"^EMAIL_ADDRESS=(.+)$", content, flags=re.MULTILINE)
    email_addr = m.group(1).strip() if m else ""
    if not email_addr or email_addr == "nome.cognome@gmail.com":
        email_addr = input("Indirizzo Gmail: ").strip()

    print("=== Setup rapido Gmail per tirocini-bot ===")
    print(f"Account: {email_addr}")
    print("1. Apri: https://myaccount.google.com/apppasswords")
    print("2. Crea una password per app chiamata 'tirocini-bot' (16 caratteri).")
    print("3. Incollala qui sotto (non viene mostrata né salvata in cronologia).\n")

    raw_pw = getpass.getpass("App Password Gmail: ").replace(" ", "").strip()
    if len(raw_pw) < 12:
        raise SystemExit("Password troppo corta, annullato.")

    _test_gmail(email_addr, raw_pw)

    content = _set_env_key(content, "GMAIL_APP_PASSWORD", raw_pw)
    content = _set_env_key(content, "EMAIL_ENABLED", "true")
    content = _set_env_key(
        content,
        "EMAIL_ALERT_SENDERS",
        "indeed,indeedemail,almalaurea,polito,linkedin,stepstone,infojobs,glassdoor,subito",
    )

    answer = input("\nVuoi abilitare anche l'invio reale (DRY_RUN=false)? [s/N]: ").strip().lower()
    if answer in {"s", "si", "sì", "y", "yes"}:
        content = _set_env_key(content, "DRY_RUN", "false")
        print("-> DRY_RUN=false (le email partiranno davvero solo quando premi 'Invia' su Telegram).")
    else:
        content = _set_env_key(content, "DRY_RUN", "true")
        print("-> Rimasto DRY_RUN=true (legge alert e risposte Gmail, ma non spedisce ancora email).")

    ENV_PATH.write_text(content, encoding="utf-8")
    os.chmod(ENV_PATH, 0o600)

    print("\n-> Riavvio tirocini-bot.service...")
    subprocess.run(["systemctl", "--user", "restart", "tirocini-bot.service"], check=False)
    print("Fatto! Ora manda /scan su @dammistolavoto_bot per provare la lettura email.")


if __name__ == "__main__":
    main()

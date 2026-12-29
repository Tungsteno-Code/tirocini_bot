#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

echo "-> Creazione .venv e installazione dipendenze..."
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo "-> Creato .env (da compilare con token Telegram, ALLOWED_USER_ID e percorsi CV)."
fi

if [ ! -f profile.json ]; then
  cp profile.example.json profile.json
  echo "-> Creato profile.json (da personalizzare con i tuoi dati e competenze reali)."
fi

mkdir -p "$HOME/.config/systemd/user"
sed "s|%h/tirocini-bot|${PROJECT_DIR}|g" systemd/tirocini-bot.service > "$HOME/.config/systemd/user/tirocini-bot.service"
sed "s|%h/tirocini-bot|${PROJECT_DIR}|g" systemd/tirocini-scan.service > "$HOME/.config/systemd/user/tirocini-scan.service"
cp systemd/tirocini-scan.timer "$HOME/.config/systemd/user/tirocini-scan.timer"

systemctl --user daemon-reload
echo ""
echo "Setup base completato! Prossimi passi:"
echo "  1. Compila .env (TELEGRAM_BOT_TOKEN, ALLOWED_USER_ID, CV_IT_PDF_PATH, CV_EN_PDF_PATH)"
echo "  2. Compila profile.json con nome, email, CFU, competenze reali"
echo "  3. Esegui .venv/bin/python setup_gmail.py per collegare Gmail (App Password)"
echo "  4. Avvia i servizi: systemctl --user enable --now tirocini-bot.service tirocini-scan.timer"

from __future__ import annotations

import requests
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TG_API_BASE


def tg_enviar_mensaje(texto: str, parse_mode: str = "") -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": texto[:3950],
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        requests.post(f"{TG_API_BASE}{TELEGRAM_BOT_TOKEN}/sendMessage", json=payload, timeout=15)
    except Exception:
        pass
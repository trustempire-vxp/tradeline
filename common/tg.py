"""Tiny shared helpers: Telegram send-only messages and Healthchecks pings."""
import logging
import os

import requests

log = logging.getLogger("tg")


def send(text: str) -> None:
    """Send a Telegram message. Send-only: never polls, so it doesn't clash with Freqtrade's bot."""
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        log.info("telegram not configured: %s", text)
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text, "disable_web_page_preview": True},
                      timeout=10)
    except Exception as err:  # alerts must never crash the service
        log.warning("telegram send failed: %s", err)


def ping(url_env: str, fail: bool = False) -> None:
    url = os.environ.get(url_env)
    if not url:
        return
    try:
        requests.get(url + ("/fail" if fail else ""), timeout=10)
    except Exception as err:
        log.warning("healthcheck ping failed: %s", err)

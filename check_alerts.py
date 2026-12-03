"""
JARVIS 24/7 Cloud Preis-Wächter für GitHub Actions + Telegram Bot API.
Prüft alle aktiven Krypto- & ETF-Alarme aus alerts.json und meldet Treffer per Telegram.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Europe/Berlin")
except Exception:
    TZ = None

ALERTS_FILE = Path("alerts.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}


def now_berlin() -> str:
    dt = datetime.now(TZ) if TZ else datetime.now()
    return dt.strftime("%d.%m.%Y %H:%M")


def http_json(url: str, payload: dict | None = None, timeout: int = 15) -> dict:
    if payload is not None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=raw,
            headers={**HEADERS, "Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
    else:
        req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or [""]
    for part in chunks:
        resp = http_json(url, payload={"chat_id": chat_id, "text": part})
        if not resp.get("ok"):
            raise RuntimeError(f"Telegram-Fehler: {resp}")


def fetch_crypto_prices(coin_ids: list[str]) -> dict[str, float]:
    if not coin_ids:
        return {}
    ids_str = ",".join(sorted(set(coin_ids)))
    url = f"https://api.coingecko.com/api/v3/simple/price?ids={urllib.parse.quote(ids_str)}&vs_currencies=eur"
    data = http_json(url)
    return {cid: float(info["eur"]) for cid, info in data.items() if isinstance(info, dict) and "eur" in info}


def fetch_etf_price_eur(ticker: str) -> float | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?range=5d&interval=1d"
    data = http_json(url)
    results = data.get("chart", {}).get("result") or []
    if not results:
        return None
    meta = results[0].get("meta", {})
    price = meta.get("regularMarketPrice")
    if price is None:
        return None
    price = float(price)
    if str(meta.get("currency", "EUR")).upper() == "USD":
        fx_data = http_json("https://query1.finance.yahoo.com/v8/finance/chart/EURUSD=X?range=1d&interval=1d")
        fx = float(fx_data["chart"]["result"][0]["meta"].get("regularMarketPrice") or 1.0)
        if fx > 0:
            price /= fx
    return round(price, 4)


def main() -> int:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    send_status = os.environ.get("SEND_STATUS", "false").strip().lower() == "true"

    if not token or not chat_id:
        print("FEHLER: TG_BOT_TOKEN oder TG_CHAT_ID fehlt in den GitHub Secrets.")
        return 1

    if not ALERTS_FILE.exists():
        print("Keine alerts.json gefunden.")
        return 0

    alerts = json.loads(ALERTS_FILE.read_text(encoding="utf-8"))
    active = [a for a in alerts if a.get("active", True)]
    if not active and not send_status:
        print("Keine aktiven Alarme vorhanden.")
        return 0

    crypto_ids = [a["asset_id"] for a in active if a.get("asset_type") == "crypto"]
    etf_tickers = sorted({a["asset_id"] for a in active if a.get("asset_type") == "etf"})

    crypto_prices: dict[str, float] = {}
    if crypto_ids:
        try:
            crypto_prices = fetch_crypto_prices(crypto_ids)
        except Exception as exc:
            print(f"CoinGecko-Warnung: {exc}")

    etf_prices: dict[str, float] = {}
    for ticker in etf_tickers:
        try:
            p = fetch_etf_price_eur(ticker)
            if p is not None:
                etf_prices[ticker] = p
        except Exception as exc:
            print(f"Yahoo-Warnung ({ticker}): {exc}")

    triggered = []
    changed = False
    ts = now_berlin()

    for alert in alerts:
        if not alert.get("active", True):
            continue
        cur = (
            crypto_prices.get(alert["asset_id"])
            if alert.get("asset_type") == "crypto"
            else etf_prices.get(alert["asset_id"])
        )
        if cur is None:
            continue

        target = float(alert["target_price_eur"])
        direction = alert.get("direction", "above")
        hit = (direction == "above" and cur >= target) or (direction == "below" and cur <= target)

        if hit:
            alert["active"] = False
            alert["triggered_at"] = ts
            alert["triggered_price"] = round(cur, 4)
            changed = True
            triggered.append({**alert, "current_price": cur})

    if changed:
        ALERTS_FILE.write_text(json.dumps(alerts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if triggered:
        lines = ["🚨 JARVIS 24/7 PREIS-ALARM", ""]
        for item in triggered:
            arrow = "▲ über" if item["direction"] == "above" else "▼ unter"
            lines.append(f"• {item['label']} (#{item['id']})")
            lines.append(f"  Aktuell: {item['current_price']:.2f} €")
            lines.append(f"  Ziel: {arrow} {item['target_price_eur']:.2f} €")
            if item.get("note"):
                lines.append(f"  Info: {item['note']}")
            lines.append("")
        lines.append(f"Stand: {ts} Uhr")
        send_telegram(token, chat_id, "\n".join(lines).strip())
        print(f"{len(triggered)} Alarm(e) ausgelöst und an Telegram gesendet.")

    if send_status:
        seen = {}
        for a in active:
            aid = a["asset_id"]
            if aid not in seen:
                cur = crypto_prices.get(aid) if a["asset_type"] == "crypto" else etf_prices.get(aid)
                seen[aid] = (a["label"], cur)
        lines = [f"🤖 JARVIS Cloud-Wächter aktiv ({ts} Uhr)", "", "📊 Aktuelle Live-Kurse:"]
        for label, cur in seen.values():
            price_str = f"{cur:.2f} €" if cur is not None else "n/a"
            lines.append(f"• {label}: {price_str}")
        lines.append("")
        remaining = sum(1 for a in alerts if a.get("active", True))
        lines.append(f"🔔 Aktive Alarme: {remaining} (Prüfung alle 30 Min.)")
        send_telegram(token, chat_id, "\n".join(lines))
        print("Status-Testnachricht an Telegram gesendet.")

    return 0


if __name__ == "__main__":
    sys.exit(main())

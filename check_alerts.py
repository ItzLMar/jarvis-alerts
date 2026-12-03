"""
JARVIS 24/7 Cloud Preis-Wächter für GitHub Actions + Telegram Bot API.
Prüft alle aktiven Krypto- & ETF-Alarme aus alerts.json und meldet Treffer
inklusive aktuellem Kurs, Tagestrend, Positionswert und +/- Gewinn/Verlust (GuV)
anhand von portfolio.json.
"""

import json
import os
import sys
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
PORTFOLIO_FILE = Path("portfolio.json")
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


def fetch_crypto_quotes(coin_ids: list[str]) -> dict[str, dict]:
    if not coin_ids:
        return {}
    ids_str = ",".join(sorted(set(coin_ids)))
    url = (
        f"https://api.coingecko.com/api/v3/simple/price"
        f"?ids={urllib.parse.quote(ids_str)}&vs_currencies=eur&include_24hr_change=true"
    )
    data = http_json(url)
    out = {}
    for cid, info in data.items():
        if isinstance(info, dict) and "eur" in info:
            out[cid] = {
                "price": float(info["eur"]),
                "change_pct": float(info.get("eur_24h_change") or 0.0),
            }
    return out


def fetch_etf_quote_eur(ticker: str) -> dict | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?range=5d&interval=1d"
    data = http_json(url)
    results = data.get("chart", {}).get("result") or []
    if not results:
        return None
    res = results[0]
    meta = res.get("meta", {})
    price = meta.get("regularMarketPrice")
    if price is None:
        return None
    price = float(price)

    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
    closes = (res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    valid_closes = [float(c) for c in closes if c is not None]
    if len(valid_closes) >= 2:
        prev_close = valid_closes[-2]
    prev_close = float(prev_close) if prev_close else price
    chg_pct = ((price - prev_close) / prev_close * 100.0) if prev_close else 0.0

    if str(meta.get("currency", "EUR")).upper() == "USD":
        fx_data = http_json("https://query1.finance.yahoo.com/v8/finance/chart/EURUSD=X?range=1d&interval=1d")
        fx = float(fx_data["chart"]["result"][0]["meta"].get("regularMarketPrice") or 1.0)
        if fx > 0:
            price /= fx

    return {"price": round(price, 4), "change_pct": round(chg_pct, 2)}


def load_portfolio() -> dict:
    if not PORTFOLIO_FILE.exists():
        return {}
    try:
        data = json.loads(PORTFOLIO_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def calc_position_pnl(asset_id: str, cur_price: float, portfolio: dict) -> dict | None:
    pos = portfolio.get(asset_id)
    if not pos:
        return None
    shares = float(pos.get("shares") or 0.0)
    invested = float(pos.get("invested_eur") or 0.0)
    if shares <= 0:
        return None
    value = shares * cur_price
    pnl = value - invested
    pnl_pct = (pnl / invested * 100.0) if invested > 0 else 0.0
    return {
        "shares": shares,
        "invested": invested,
        "value": value,
        "pnl": pnl,
        "pnl_pct": pnl_pct,
        "icon": "🟢" if pnl >= 0 else "🔴",
    }


def main() -> int:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    send_status = os.environ.get("SEND_STATUS", "false").strip().lower() == "true"

    if not token or not chat_id:
        print("FEHLER: TG_BOT_TOKEN oder TG_CHAT_ID fehlt in den GitHub Secrets.")
        return 1

    alerts = json.loads(ALERTS_FILE.read_text(encoding="utf-8")) if ALERTS_FILE.exists() else []
    portfolio = load_portfolio()
    active = [a for a in alerts if a.get("active", True)]

    if not active and not send_status:
        print("Keine aktiven Alarme vorhanden.")
        return 0

    crypto_ids = {a["asset_id"] for a in active if a.get("asset_type") == "crypto"}
    etf_tickers = {a["asset_id"] for a in active if a.get("asset_type") == "etf"}

    if send_status:
        for aid, pos in portfolio.items():
            if pos.get("asset_type") == "crypto":
                crypto_ids.add(aid)
            elif pos.get("asset_type") == "etf":
                etf_tickers.add(aid)

    crypto_quotes: dict[str, dict] = {}
    if crypto_ids:
        try:
            crypto_quotes = fetch_crypto_quotes(list(crypto_ids))
        except Exception as exc:
            print(f"CoinGecko-Warnung: {exc}")

    etf_quotes: dict[str, dict] = {}
    for ticker in sorted(etf_tickers):
        try:
            q = fetch_etf_quote_eur(ticker)
            if q is not None:
                etf_quotes[ticker] = q
        except Exception as exc:
            print(f"Yahoo-Warnung ({ticker}): {exc}")

    triggered = []
    changed = False
    ts = now_berlin()

    for alert in alerts:
        if not alert.get("active", True):
            continue
        q = (
            crypto_quotes.get(alert["asset_id"])
            if alert.get("asset_type") == "crypto"
            else etf_quotes.get(alert["asset_id"])
        )
        if not q:
            continue

        cur = q["price"]
        target = float(alert["target_price_eur"])
        direction = alert.get("direction", "above")
        hit = (direction == "above" and cur >= target) or (direction == "below" and cur <= target)

        if hit:
            alert["active"] = False
            alert["triggered_at"] = ts
            alert["triggered_price"] = round(cur, 4)
            changed = True
            triggered.append({**alert, "current_price": cur, "change_pct": q["change_pct"]})

    if changed:
        ALERTS_FILE.write_text(json.dumps(alerts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if triggered:
        lines = ["🚨 JARVIS 24/7 PREIS-ALARM", ""]
        for item in triggered:
            arrow = "▲ über" if item["direction"] == "above" else "▼ unter"
            period = "24h" if item.get("asset_type") == "crypto" else "Heute"
            lines.append(f"• {item['label']} (#{item['id']})")
            lines.append(f"  Kurs: {item['current_price']:.2f} € ({item['change_pct']:+.1f}% {period})")
            lines.append(f"  Ziel: {arrow} {item['target_price_eur']:.2f} €")
            pos_info = calc_position_pnl(item["asset_id"], item["current_price"], portfolio)
            if pos_info:
                lines.append(
                    f"  {pos_info['icon']} Position: {pos_info['value']:.2f} € | "
                    f"GuV: {pos_info['pnl']:+.2f} € ({pos_info['pnl_pct']:+.1f}%)"
                )
            if item.get("note"):
                lines.append(f"  Info: {item['note']}")
            lines.append("")
        lines.append(f"Stand: {ts} Uhr")
        send_telegram(token, chat_id, "\n".join(lines).strip())
        print(f"{len(triggered)} Alarm(e) ausgelöst und an Telegram gesendet.")

    if send_status:
        lines = [f"🤖 JARVIS Cloud-Portfolio ({ts} Uhr)", ""]
        total_val = 0.0
        total_inv = 0.0

        for aid, pos in portfolio.items():
            q = crypto_quotes.get(aid) if pos.get("asset_type") == "crypto" else etf_quotes.get(aid)
            label = pos.get("label", aid)
            if not q:
                lines.append(f"• {label}: Kurs n/a")
                continue
            cur = q["price"]
            chg = q["change_pct"]
            period = "24h" if pos.get("asset_type") == "crypto" else "Heute"
            info = calc_position_pnl(aid, cur, portfolio)
            if info:
                total_val += info["value"]
                total_inv += info["invested"]
                lines.append(f"{info['icon']} {label}: {cur:.2f} € ({chg:+.1f}% {period})")
                lines.append(
                    f"   Wert: {info['value']:.2f} € | GuV: {info['pnl']:+.2f} € ({info['pnl_pct']:+.1f}%)"
                )

        if total_inv > 0:
            tot_pnl = total_val - total_inv
            tot_pct = tot_pnl / total_inv * 100.0
            tot_icon = "🟢" if tot_pnl >= 0 else "🔴"
            lines.append("")
            lines.append(f"{tot_icon} GESAMT: {total_val:.2f} € (Einsatz: {total_inv:.2f} €)")
            lines.append(f"   Gesamt-GuV: {tot_pnl:+.2f} € ({tot_pct:+.1f}%)")

        remaining = sum(1 for a in alerts if a.get("active", True))
        lines.append("")
        lines.append(f"🔔 Aktive Alarme: {remaining} (Prüfung alle 30 Min.)")
        send_telegram(token, chat_id, "\n".join(lines))
        print("Portfolio-Status an Telegram gesendet.")

    return 0


if __name__ == "__main__":
    sys.exit(main())

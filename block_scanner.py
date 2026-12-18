"""ShunsineX - order block retest scanner for gold (from the Sunshine video).
Checks 5m, 15m, 30m, 1h and 4h candles. When a new block has formed it prints
it and sends it to Telegram. Each block is sent once (remembered in sent.json)."""
import json, os
import pandas as pd
import requests

SYMBOL = os.getenv("SYMBOL", "XAUUSD=X")     # Yahoo gold symbol
TIMEFRAMES = ["5m", "15m", "30m", "1h", "4h"]
MINUTES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240}
YAHOO = {"5m": ("5m", "5d"), "15m": ("15m", "10d"), "30m": ("30m", "15d"),
         "1h": ("1h", "30d"), "4h": ("1h", "60d")}   # 4h is built from 1h candles
BUFFER = 0.25          # extra stop room, share of box height
TARGETS = (2, 4)       # take-profit in multiples of risk
LOOKBACK = 20          # bars used for "broke previous low/high"
FRESH_HOURS = 3        # only report blocks confirmed within this many hours
STATE = "sent.json"
TIMEZONE = "Europe/Oslo"   # the local time shown in the Telegram message


def fetch(tf, now):
    """Closed candles for one timeframe, UTC index."""
    import yfinance as yf
    interval, period = YAHOO[tf]
    d = yf.download(SYMBOL, period=period, interval=interval, progress=False, auto_adjust=False)
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    d = d[["Open", "High", "Low", "Close"]].dropna()
    d.columns = ["open", "high", "low", "close"]
    d.index = pd.to_datetime(d.index, utc=True)
    if tf == "4h":
        d = d.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    return d[d.index + pd.Timedelta(minutes=MINUTES[tf]) <= now]


def find_block(d, i):
    """Block whose 3rd confirming candle is bar i? Returns a dict or None."""
    for side in ("sell", "buy"):
        s = d if side == "sell" else d.rename(columns={"high": "low", "low": "high"}).mul(-1)
        o, c, h, l = s.open.values, s.close.values, s.high.values, s.low.values
        b = i - 2                                   # the block candle
        if b < LOOKBACK + 2:
            continue
        ok = (c[b] > o[b] and c[b-1] < o[b-1] and c[b-2] < o[b-2]
              and c[b+1] < o[b+1] and c[b+2] < o[b+2]
              and h[b+1] <= h[b] and c[b+2] < l[b] and h[b] > l[b])
        if not ok:
            continue
        ht = h[b] - l[b]
        mid = l[b] + ht / 2
        stop = h[b] + BUFFER * ht
        risk = stop - mid
        k = 1 if side == "sell" else -1             # buy is a mirror image
        return dict(side=side, bar=d.index[b], top=max(k*h[b], k*l[b]), bottom=min(k*h[b], k*l[b]),
                    entry=k*mid, stop=k*stop,
                    targets={r: k*(mid - r*risk) for r in TARGETS},
                    broke=bool(min(l[b+1], l[b+2]) < l[b-LOOKBACK:b].min()),
                    confirmed=d.index[i] + (d.index[1] - d.index[0]))


def scan(get_candles, now, sent):
    """Return new signals (and update the sent set)."""
    out = []
    for tf in TIMEFRAMES:
        d = get_candles(tf, now)
        if len(d) < LOOKBACK + 5:
            continue
        for i in range(len(d) - 1, len(d) - 40, -1):
            sig = find_block(d, i)
            if not sig:
                continue
            closed_at = d.index[i] + pd.Timedelta(minutes=MINUTES[tf])
            if now - closed_at > pd.Timedelta(hours=FRESH_HOURS):
                break
            key = f"{tf}|{sig['side']}|{sig['bar'].isoformat()}"
            if key in sent:
                continue
            sent.append(key)
            sig.update(tf=tf, key=key)
            out.append(sig)
    return out


def message(s):
    ext = "low" if s["side"] == "sell" else "high"
    return "\n".join([
        f"{s['side'].upper()} BLOCK  {SYMBOL}  {s['tf']}",
        f"Block candle: {s['bar']:%Y-%m-%d %H:%M} UTC",
        f"Box: {s['bottom']:.2f} - {s['top']:.2f}",
        f"Limit {s['side']} at the middle: {s['entry']:.2f}",
        f"Stop: {s['stop']:.2f}",
        "Targets: " + ", ".join(f"{r}R {p:.2f}" for r, p in s["targets"].items()),
        f"Broke previous {ext}: {'yes (stronger)' if s['broke'] else 'no'}",
        "Cancel if not filled within 100 candles or if price hits the stop first.",
    ])


def send(text):
    print(text, "\n")
    tok = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not tok or not chat:
        print("TELEGRAM NOT SENT: secret missing ->",
              "TELEGRAM_TOKEN" if not tok else "", "TELEGRAM_CHAT_ID" if not chat else "")
        return
    for k in range(0, len(text), 4000):              # Telegram limit is 4096 characters
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                              data={"chat_id": chat, "text": text[k:k+4000]}, timeout=20)
            print("Telegram status:", r.status_code, "OK" if r.ok else "FAILED -> " + r.text)
        except Exception as e:
            print("TELEGRAM FAILED:", type(e).__name__)


def main():
    from zoneinfo import ZoneInfo
    now = pd.Timestamp.now(tz="UTC")
    run = os.getenv("GITHUB_RUN_NUMBER", "?")        # GitHub counts the runs for us
    local = now.tz_convert(ZoneInfo(TIMEZONE))
    head = f"Run {run}  |  Start {now:%Y-%m-%d %H:%M} UTC ({local:%H:%M} {TIMEZONE})"
    errors = []

    def safe_fetch(tf, t):
        try:
            return fetch(tf, t)
        except Exception as e:                       # one bad download must not stop the others
            errors.append(f"{tf}: {type(e).__name__}")
            return pd.DataFrame(columns=["open", "high", "low", "close"])

    sent = json.load(open(STATE)) if os.path.exists(STATE) else []
    signals = scan(safe_fetch, now, sent)
    json.dump(sent[-500:], open(STATE, "w"))
    if signals:
        result = f"Result: Found {len(signals)} setup(s)\n\n" + "\n\n".join(message(s) for s in signals)
    else:
        result = "Result: Not Found Any Setups"
    if errors:
        result += "\n\nCould not read data for: " + ", ".join(errors)
    send(head + "\n" + result)


if __name__ == "__main__":
    main()

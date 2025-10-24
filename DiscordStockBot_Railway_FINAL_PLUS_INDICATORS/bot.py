
import os
import asyncio
import logging
from typing import Dict, Any, List, Optional

import aiohttp
import discord
from discord.ext import tasks

# -------------------------------
# Environment / Config
# -------------------------------

DISCORD_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
ALPHA_KEY = os.getenv("ALPHAVANTAGE_API_KEY")
POLYGON_KEY = os.getenv("POLYGON_API_KEY")  # Optional (for options flow)

# Channel ID to post alerts to
CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "1429934034095706203"))

# Default tickers (override with env: TICKERS="QQQ,TSLA,AAPL")
DEFAULT_TICKERS = ["QQQ", "AAPL", "TSLA", "NVDA", "SPY", "MSFT", "META", "AMZN"]
TICKERS = [t.strip().upper() for t in os.getenv("TICKERS", ",".join(DEFAULT_TICKERS)).split(",") if t.strip()]

# Loop intervals
PRICE_LOOP_SECONDS = int(os.getenv("PRICE_LOOP_SECONDS", "60"))      # 1 minute
NEWS_LOOP_SECONDS  = int(os.getenv("NEWS_LOOP_SECONDS", "600"))      # 10 minutes

# Volume spike threshold (1.5 = 50% above avg)
VOLUME_SPIKE_MULTIPLIER = float(os.getenv("VOLUME_SPIKE_MULTIPLIER", "1.5"))

# -------------------------------
# Discord Client
# -------------------------------

intents = discord.Intents.default()
client = discord.Client(intents=intents)

# Keep simple caches
posted_news_ids: Dict[str, set] = {}

# -------------------------------
# Helpers
# -------------------------------

def pct(a: float, b: float) -> float:
    try:
        return (a / b - 1.0) * 100.0
    except Exception:
        return 0.0

def candle_color(open_p: float, close_p: float) -> int:
    # Green if close > open; Red otherwise
    return 0x00FF00 if close_p >= open_p else 0xFF0000

def compute_vwap(candles: List[Dict[str, float]], lookback: int = 60) -> Optional[float]:
    """
    Compute VWAP over the most recent `lookback` candles.
    Uses typical price = (high + low + close) / 3.
    Expects candles list with latest first.
    """
    if not candles:
        return None
    window = candles[:lookback] if len(candles) >= lookback else candles
    vol_sum = 0.0
    pv_sum = 0.0
    for c in window:
        tp = (c["high"] + c["low"] + c["close"]) / 3.0
        v = c["volume"]
        vol_sum += v
        pv_sum += tp * v
    if vol_sum <= 0:
        return None
    return pv_sum / vol_sum

def compute_ema(closes: List[float], period: int) -> Optional[float]:
    """
    Standard EMA using smoothing multiplier = 2/(period+1).
    Input closes should be in chronological order (oldest -> newest).
    Returns last EMA value.
    """
    if not closes or len(closes) < period:
        return None
    k = 2.0 / (period + 1.0)
    # Seed with simple moving average of first `period` closes
    ema = sum(closes[:period]) / period
    for price in closes[period:]:
        ema = price * k + ema * (1.0 - k)
    return ema

def classify_trend(price: float, vwap: Optional[float], ema9: Optional[float], ema21: Optional[float]) -> str:
    above_vwap = (vwap is not None and price >= vwap)
    above_ema9 = (ema9 is not None and price >= ema9)
    above_ema21 = (ema21 is not None and price >= ema21)

    if all([above_vwap, above_ema9, above_ema21]):
        return "🟢 Above All"
    if not any([above_vwap, above_ema9, above_ema21]):
        return "🔴 Below All"
    # Mixed
    parts = []
    if above_ema9 and above_ema21:
        parts.append("Above EMA9 & EMA21")
    elif above_ema9:
        parts.append("Above EMA9")
    elif above_ema21:
        parts.append("Above EMA21")
    if above_vwap:
        parts.append("Above VWAP")
    else:
        parts.append("Below VWAP")
    return "🟡 " + " • ".join(parts)

# -------------------------------
# Alpha Vantage Calls
# -------------------------------

async def av_intraday_1m(session: aiohttp.ClientSession, symbol: str) -> Optional[Dict[str, Any]]:
    """
    Returns dict with 'candles' (list of dicts) for 1min candles (latest first).
    """
    url = f"https://www.alphavantage.co/query?function=TIME_SERIES_INTRADAY&symbol={symbol}&interval=1min&outputsize=compact&apikey={ALPHA_KEY}"
    try:
        async with session.get(url, timeout=30) as resp:
            data = await resp.json()
            ts = data.get("Time Series (1min)")
            if not ts:
                return None
            # Convert to list (latest first)
            items = sorted(ts.items(), key=lambda x: x[0], reverse=True)
            candles = []
            for ts_str, vals in items:
                candles.append({
                    "time": ts_str,
                    "open": float(vals["1. open"]),
                    "high": float(vals["2. high"]),
                    "low":  float(vals["3. low"]),
                    "close":float(vals["4. close"]),
                    "volume": float(vals["5. volume"]),
                })
            return {"candles": candles}
    except Exception as e:
        logging.exception(f"[AlphaVantage] intraday fetch failed for {symbol}: {e}")
        return None

async def av_latest_news(session: aiohttp.ClientSession, symbol: str, max_items: int = 3) -> List[Dict[str, Any]]:
    """
    Pulls recent news headlines via Alpha Vantage NEWS_SENTIMENT.
    Note: AV rate-limits heavily; we call this less frequently.
    """
    url = f"https://www.alphavantage.co/query?function=NEWS_SENTIMENT&tickers={symbol}&limit=10&apikey={ALPHA_KEY}"
    try:
        async with session.get(url, timeout=30) as resp:
            data = await resp.json()
            feed = data.get("feed", [])
            out = []
            for item in feed[:max_items]:
                out.append({
                    "id": item.get("time_published", "") + "_" + item.get("title", "")[:24],
                    "title": item.get("title", "News"),
                    "url": item.get("url", ""),
                    "time_published": item.get("time_published", ""),
                    "summary": item.get("summary", "")[:300],
                    "sentiment": item.get("overall_sentiment_label", "Neutral"),
                    "source": item.get("source", ""),
                })
            return out
    except Exception as e:
        logging.exception(f"[AlphaVantage] news fetch failed for {symbol}: {e}")
        return []

# -------------------------------
# Volume Spike Scanner
# -------------------------------

async def check_volume_spike(session: aiohttp.ClientSession, symbol: str) -> Optional[discord.Embed]:
    data = await av_intraday_1m(session, symbol)
    if not data:
        return None

    candles = data["candles"]
    if len(candles) < 6:
        return None

    latest = candles[0]
    # Use previous 20 as average baseline excluding the latest
    hist = candles[1:21] if len(candles) > 20 else candles[1:]
    if not hist:
        return None

    avg_vol = sum(c["volume"] for c in hist) / len(hist)
    curr_vol = latest["volume"]

    if avg_vol <= 0:
        return None

    if curr_vol > avg_vol * VOLUME_SPIKE_MULTIPLIER:
        # Indicators
        vwap = compute_vwap(candles, lookback=60)
        closes = [c["close"] for c in reversed(candles[:60])]  # oldest -> newest
        ema9 = compute_ema(closes, 9)
        ema21 = compute_ema(closes, 21)
        trend = classify_trend(latest["close"], vwap, ema9, ema21)

        color = candle_color(latest["open"], latest["close"])
        e = discord.Embed(
            title=f"🔊 Volume Spike: {symbol}",
            description=(
                f"**Current Vol:** {curr_vol:,.0f}\n"
                f"**Avg (20m):** {avg_vol:,.0f}\n"
                f"**Δ:** {pct(curr_vol, avg_vol):.1f}%\n\n"
                f"**Price:** {latest['close']:.2f}  "
                f"**Candle:** {'🟢 Bullish' if color == 0x00FF00 else '🔴 Bearish'}\n"
                f"**VWAP:** {vwap:.2f} | **EMA9:** {ema9:.2f} | **EMA21:** {ema21:.2f}\n"
                f"**Trend:** {trend}"
            ),
            color=color,
        )
        e.set_footer(text=f"{symbol} • {latest['time']} UTC • Watch VWAP/EMA for confirmation")
        return e
    return None

# -------------------------------
# Polygon Options "Flow" (stub-ready)
# -------------------------------

async def scan_options_flow(session: aiohttp.ClientSession, symbol: str) -> Optional[discord.Embed]:
    """
    Starter implementation. Requires POLYGON_API_KEY and a plan that supports
    options snapshots. If key is missing or endpoint not available, returns None.
    """
    if not POLYGON_KEY:
        return None

    try:
        url = f"https://api.polygon.io/v3/snapshot/options/underlying/{symbol}?limit=10&apiKey={POLYGON_KEY}"
        async with session.get(url, timeout=30) as resp:
            data = await resp.json()
            results = data.get("results", [])
            if not results:
                return None

            # Rank by day.volume and pick a few
            top = sorted(results, key=lambda r: r.get("day", {}).get("volume", 0), reverse=True)[:3]

            lines = []
            for r in top:
                contract = r.get("ticker", "N/A")
                day = r.get("day", {})
                vol = day.get("volume", 0)
                chg = day.get("change", 0.0)
                last_bid = r.get("last_quote", {}).get("bid", 0.0)
                lines.append(f"💰 {contract} • Vol: {vol:,.0f} • Bid≈{last_bid:.2f} • Δ {chg:.2f}%")

            if lines:
                e = discord.Embed(
                    title=f"🔥 Options Activity Snapshot: {symbol}",
                    description="\n".join(lines),
                    color=0xFFD000
                )
                e.set_footer(text="Polygon snapshot • busiest contracts by day volume")
                return e

    except Exception as e:
        logging.warning(f"[Polygon] Options snapshot unavailable for {symbol}: {e}")

    return None

# -------------------------------
# Price/News Embeds
# -------------------------------

async def build_price_embed(session: aiohttp.ClientSession, symbol: str) -> Optional[discord.Embed]:
    data = await av_intraday_1m(session, symbol)
    if not data:
        return None

    candles = data["candles"]
    latest = candles[0]

    # Indicators
    vwap = compute_vwap(candles, lookback=60)
    closes = [c["close"] for c in reversed(candles[:60])]  # oldest -> newest
    ema9 = compute_ema(closes, 9)
    ema21 = compute_ema(closes, 21)
    trend = classify_trend(latest["close"], vwap, ema9, ema21)

    color = candle_color(latest["open"], latest["close"])
    e = discord.Embed(
        title=f"📈 {symbol} Price Update",
        description=(
            f"**Price:** {latest['close']:.2f}\n"
            f"**VWAP:** {vwap:.2f} | **EMA9:** {ema9:.2f} | **EMA21:** {ema21:.2f}\n"
            f"**Trend:** {trend}\n"
            f"**OHLC:** {latest['open']:.2f} / {latest['high']:.2f} / {latest['low']:.2f} / {latest['close']:.2f}\n"
            f"**Volume (last min):** {latest['volume']:,.0f}"
        ),
        color=color
    )
    e.set_footer(text=f"{symbol} • {latest['time']} UTC • Data: Alpha Vantage")
    return e

async def av_latest_news(session: aiohttp.ClientSession, symbol: str, max_items: int = 3) -> List[Dict[str, Any]]:
    """
    Pulls recent news headlines via Alpha Vantage NEWS_SENTIMENT.
    Note: AV rate-limits heavily; we call this less frequently.
    """
    url = f"https://www.alphavantage.co/query?function=NEWS_SENTIMENT&tickers={symbol}&limit=10&apikey={ALPHA_KEY}"
    try:
        async with session.get(url, timeout=30) as resp:
            data = await resp.json()
            feed = data.get("feed", [])
            out = []
            for item in feed[:max_items]:
                out.append({
                    "id": item.get("time_published", "") + "_" + item.get("title", "")[:24],
                    "title": item.get("title", "News"),
                    "url": item.get("url", ""),
                    "time_published": item.get("time_published", ""),
                    "summary": item.get("summary", "")[:300],
                    "sentiment": item.get("overall_sentiment_label", "Neutral"),
                    "source": item.get("source", ""),
                })
            return out
    except Exception as e:
        logging.exception(f"[AlphaVantage] news fetch failed for {symbol}: {e}")
        return []

async def build_news_embeds(session: aiohttp.ClientSession, symbol: str) -> List[discord.Embed]:
    embeds: List[discord.Embed] = []
    news = await av_latest_news(session, symbol, max_items=3)
    for item in news:
        if symbol not in posted_news_ids:
            posted_news_ids[symbol] = set()
        if item["id"] in posted_news_ids[symbol]:
            continue
        posted_news_ids[symbol].add(item["id"])
        e = discord.Embed(
            title=f"📰 {symbol} News: {item['title'][:240]}",
            url=item["url"] or discord.Embed.Empty,
            description=f"{item['summary']}\n\n**Sentiment:** {item['sentiment']} • **Source:** {item['source']}",
            color=0x1F8B4C if item["sentiment"] == "Positive" else (0xFF0000 if item["sentiment"] == "Negative" else 0x808080)
        )
        e.set_footer(text=f"Published: {item['time_published']}")
        embeds.append(e)
    return embeds

# -------------------------------
# Main Tasks
# -------------------------------

@tasks.loop(seconds=PRICE_LOOP_SECONDS)
async def price_and_volume_loop():
    await client.wait_until_ready()
    channel = client.get_channel(CHANNEL_ID)
    if channel is None:
        logging.error(f"Channel {CHANNEL_ID} not found. Invite bot & check permissions.")
        return

    async with aiohttp.ClientSession() as session:
        for symbol in TICKERS:
            # Price ping
            price_embed = await build_price_embed(session, symbol)
            if price_embed:
                try:
                    await channel.send(embed=price_embed)
                except Exception as e:
                    logging.warning(f"Price embed send failed: {e}")

            # Volume spike alert
            vol_embed = await check_volume_spike(session, symbol)
            if vol_embed:
                try:
                    await channel.send(embed=vol_embed)
                except Exception as e:
                    logging.warning(f"Volume embed send failed: {e}")

            # Options-flow snapshot (if POLYGON_KEY present)
            flow_embed = await scan_options_flow(session, symbol)
            if flow_embed:
                try:
                    await channel.send(embed=flow_embed)
                except Exception as e:
                    logging.warning(f"Flow embed send failed: {e}")

@tasks.loop(seconds=NEWS_LOOP_SECONDS)
async def news_loop():
    await client.wait_until_ready()
    channel = client.get_channel(CHANNEL_ID)
    if channel is None:
        return
    async with aiohttp.ClientSession() as session:
        for symbol in TICKERS:
            news_embeds = await build_news_embeds(session, symbol)
            for e in news_embeds:
                try:
                    await channel.send(embed=e)
                except Exception as ex:
                    logging.warning(f"News embed send failed: {ex}")

# -------------------------------
# Bot Lifecycle
# -------------------------------

@client.event
async def on_ready():
    logging.basicConfig(level=logging.INFO)
    logging.info(f"Logged in as {client.user} • Monitoring: {', '.join(TICKERS)} • Channel: {CHANNEL_ID}")
    if not price_and_volume_loop.is_running():
        price_and_volume_loop.start()
    if not news_loop.is_running():
        news_loop.start()

def main():
    if not DISCORD_TOKEN:
        raise SystemExit("Missing DISCORD_BOT_TOKEN in environment.")
    if not ALPHA_KEY:
        raise SystemExit("Missing ALPHAVANTAGE_API_KEY in environment.")
    client.run(DISCORD_TOKEN)

if __name__ == "__main__":
    main()

🚀 Discord Stock Bot - Railway Deployment Guide

What it does:
- 📈 Price updates every minute
- 🔊 Volume spike alerts (color-coded 🟢/🔴), now with VWAP + EMA9/EMA21
- 📰 News headlines (de-duplicated)
- 🔥 Polygon Options Flow snapshot (auto-enables when POLYGON_API_KEY is set)

Deploy on Railway (free):
1) Go to https://railway.app and log in.
2) Create a New Project → either Deploy from GitHub or create empty and use the Code tab.
3) Upload these files: bot.py, requirements.txt, .env, README.txt
4) In Variables, paste your real keys:
   - DISCORD_BOT_TOKEN
   - ALPHAVANTAGE_API_KEY
   - DISCORD_CHANNEL_ID (already 1429934034095706203, change if needed)
   - POLYGON_API_KEY (optional)
5) In Settings → Start Command:  python bot.py
6) Click Deploy, then open Logs. When you see “Logged in as …” the bot is live 24/7.

Notes:
- Alpha Vantage rate-limits. If data is missing briefly, the loop continues automatically.
- To change tickers, set env var: TICKERS=QQQ,AAPL,TSLA
- To reduce message frequency, increase PRICE_LOOP_SECONDS and NEWS_LOOP_SECONDS.

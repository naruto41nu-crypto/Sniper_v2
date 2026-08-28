"""
daily_checker.py - Cek status token yang di-trade kemarin
Jalankan setiap hari otomatis via PM2
"""
import asyncio, aiohttp, json, os, time
from datetime import datetime, timezone, timedelta
import config

LOG_FILE = '/home/ubuntu/sniper_v2/trade_log.json'
WIB = timezone(timedelta(hours=7))

async def check_token_status(session, address, entry_price):
    """Cek status token sekarang vs saat entry"""
    try:
        async with session.get(
            f"https://api.dexscreener.com/latest/dex/tokens/{address}",
            timeout=aiohttp.ClientTimeout(total=5)
        ) as r:
            data = await r.json()
            pairs = data.get("pairs") or []
            if not pairs:
                return {"status": "MATI/RUG", "price": 0, "pnl": -100}
            
            best = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
            price = float(best.get("priceUsd") or 0)
            liq = float((best.get("liquidity") or {}).get("usd") or 0)
            
            if liq < 100:
                return {"status": "MATI (liq < $100)", "price": price, "pnl": -100}
            
            pnl = (price - entry_price) / entry_price * 100 if entry_price > 0 else 0
            status = "✅ HIDUP" if pnl > -80 else "⚠️ DUMP"
            return {"status": status, "price": price, "liq": liq, "pnl": pnl}
    except:
        return {"status": "ERROR", "price": 0, "pnl": 0}

async def send_telegram(text):
    """Kirim laporan ke Telegram"""
    try:
        async with aiohttp.ClientSession() as s:
            await s.post(
                f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": config.TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
            )
    except Exception as e:
        print(f"Telegram error: {e}")

async def main():
    if not os.path.exists(LOG_FILE):
        print("No trade log found")
        return
    
    with open(LOG_FILE) as f:
        logs = json.load(f)
    
    # Filter trade dari 24-48 jam lalu
    now = time.time()
    yesterday_trades = [
        t for t in logs
        if t.get("exit_time") and 86400 <= (now - t["exit_time"]) <= 172800
    ]
    
    if not yesterday_trades:
        print("No trades from yesterday")
        return
    
    print(f"Checking {len(yesterday_trades)} trades from yesterday...")
    
    results = []
    async with aiohttp.ClientSession() as session:
        for trade in yesterday_trades:
            status = await check_token_status(
                session, trade["address"], trade["entry_price"]
            )
            results.append({**trade, **status})
            await asyncio.sleep(0.5)
    
    # Generate report
    total = len(results)
    alive = sum(1 for r in results if "HIDUP" in r.get("status", ""))
    dead = sum(1 for r in results if "MATI" in r.get("status", "") or "RUG" in r.get("status", ""))
    dump = sum(1 for r in results if "DUMP" in r.get("status", ""))
    
    text = f"📊 <b>Daily Token Check</b>\n"
    text += f"━━━━━━━━━━━━━━━━━━━━\n"
    text += f"📅 {datetime.now(WIB).strftime('%Y-%m-%d')}\n"
    text += f"🔍 Total trade: {total}\n"
    text += f"✅ Masih hidup: {alive} ({alive/total*100:.0f}%)\n"
    text += f"⚠️ Dump besar : {dump} ({dump/total*100:.0f}%)\n"
    text += f"💀 Mati/Rug   : {dead} ({dead/total*100:.0f}%)\n"
    text += f"━━━━━━━━━━━━━━━━━━━━\n"
    
    for r in results:
        exit_pnl = r.get("exit_pnl", 0)
        now_pnl = r.get("pnl", 0)
        icon = "✅" if "HIDUP" in r.get("status","") else "💀"
        text += f"{icon} {r['name'][:12]:12} | exit={exit_pnl:+.1f}% | now={now_pnl:+.1f}% | {r['status']}\n"
    
    print(text)
    await send_telegram(text)

if __name__ == "__main__":
    asyncio.run(main())

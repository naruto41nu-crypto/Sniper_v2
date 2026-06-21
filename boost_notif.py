"""
boost_notif.py — Notifikasi Telegram saat ada token boost baru di DexScreener
"""
import asyncio
import aiohttp
import logging
import time
from datetime import datetime, timedelta
import config

logger = logging.getLogger(__name__)

SEEN_BOOSTS = {}  # addr: timestamp pertama kali terdeteksi

async def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": config.TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    async with aiohttp.ClientSession() as s:
        async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
            return r.status == 200

async def fetch_boosts():
    try:
        url = "https://api.dexscreener.com/token-boosts/latest/v1"
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return []
                return await r.json()
    except Exception as e:
        logger.error(f"Fetch error: {e}")
        return []

async def main():
    logger.info("[BoostNotif] Started!")
    await send_telegram("🚀 <b>Boost Notifier Started!</b>\nMemantau token boost di DexScreener...")
    
    while True:
        try:
            boosts = await fetch_boosts()
            now = datetime.now()
            
            for b in boosts:
                if b.get("chainId") != "solana":
                    continue
                
                addr = b.get("tokenAddress", "")
                amount = b.get("amount", 0)
                
                # Filter minimum
                if amount < 30:
                    continue
                
                # Cek sosmed
                links = b.get("links", []) or []
                socials = [l.get("type") for l in links if l and l.get("type")]
                has_twitter = "twitter" in socials
                has_telegram = "telegram" in socials
                
                if not has_twitter:
                    continue
                
                # Skip kalau sudah pernah notif
                if addr in SEEN_BOOSTS:
                    continue
                
                # Hitung waktu aktif
                og = b.get("openGraph", "")
                boost_start = None
                active_str = "tidak diketahui"
                remaining_str = "tidak diketahui"
                
                if "timestamp=" in og:
                    try:
                        ts = int(og.split("timestamp=")[1].split("&")[0])
                        boost_start = datetime.fromtimestamp(ts/1000)
                        active_since = now - boost_start
                        h = int(active_since.total_seconds() // 3600)
                        m = int((active_since.total_seconds() % 3600) // 60)
                        active_str = f"{h}j {m}m yang lalu" if h > 0 else f"{m} menit yang lalu"
                        
                        duration = 24 if amount >= 100 else 12
                        expire = boost_start + timedelta(hours=duration)
                        remaining = expire - now
                        rh = int(remaining.total_seconds() // 3600)
                        rm = int((remaining.total_seconds() % 3600) // 60)
                        remaining_str = f"{rh}j {rm}m"
                    except:
                        pass
                
                # Sosmed string
                social_str = ""
                for l in links:
                    if not l:
                        continue
                    ltype = l.get("type", "website")
                    lurl = l.get("url", "")
                    if ltype == "twitter":
                        social_str += f"🐦 <a href='{lurl}'>Twitter</a>  "
                    elif ltype == "telegram":
                        social_str += f"📱 <a href='{lurl}'>Telegram</a>  "
                    elif lurl:
                        social_str += f"🌐 <a href='{lurl}'>Website</a>  "
                
                desc = b.get("description", "")[:100]
                dex_url = b.get("url", f"https://dexscreener.com/solana/{addr}")
                
                # Emoji boost level
                if amount >= 500:
                    boost_emoji = "🔥🔥🔥"
                elif amount >= 100:
                    boost_emoji = "🔥🔥"
                elif amount >= 50:
                    boost_emoji = "🔥"
                else:
                    boost_emoji = "⚡"
                
                # Fetch nama token
                token_name = addr
                try:
                    async with aiohttp.ClientSession() as s:
                        detail_url = f"https://api.dexscreener.com/latest/dex/tokens/{addr}"
                        async with s.get(detail_url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                            if r.status == 200:
                                detail = await r.json()
                                pairs = detail.get("pairs", [])
                                if pairs:
                                    token_name = pairs[0].get("baseToken", {}).get("name", addr)
                except:
                    pass
                
                text = (
                    f"{boost_emoji} <b>BOOST AKTIF!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"🪙 Token: <b>{token_name}</b>\n"
                    f"📋 <code>{addr}</code>\n"
                    f"💥 Boost Amount: <b>{amount}x</b>\n"
                    f"⏰ Aktif sejak: <b>{active_str}</b>\n"
                    f"⏳ Sisa waktu: <b>{remaining_str}</b>\n"
                    f"🔗 Sosmed: {social_str}\n"
                )
                
                if desc:
                    text += f"📝 {desc}\n"
                
                text += f"\n<a href='{dex_url}'>🔍 Lihat di DexScreener</a>"
                
                ok = await send_telegram(text)
                if ok:
                    SEEN_BOOSTS[addr] = time.time()
                    logger.info(f"[BoostNotif] Notif sent: {addr[:20]} | amount={amount}")
                
                await asyncio.sleep(0.5)
            
            # Cleanup seen boosts > 25 jam
            for addr in list(SEEN_BOOSTS.keys()):
                if time.time() - SEEN_BOOSTS[addr] > 90000:
                    del SEEN_BOOSTS[addr]
            
            await asyncio.sleep(30)
            
        except Exception as e:
            logger.error(f"[BoostNotif] Error: {e}")
            await asyncio.sleep(30)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())

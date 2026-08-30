"""
graduate_scanner.py - Monitor token yang baru graduate dari PumpFun
Poll token-boosts setiap 30 detik, filter token fresh < 15 menit
"""
import asyncio
import aiohttp
import logging
import time
from typing import Callable, Awaitable, Optional
import config

logger = logging.getLogger(__name__)

class GraduateScanner:
    def __init__(self):
        self._running = False
        self._seen = {}  # address: first_seen_time
        self._callbacks = []
        self._scan_count = 0
    
    def on_token(self, callback: Callable):
        self._callbacks.append(callback)
    
    async def _notify(self, token):
        for cb in self._callbacks:
            try:
                await cb(token)
            except Exception as e:
                logger.error(f"[GradScanner] Callback error: {e}")
    
    async def start(self):
        self._running = True
        logger.info("[GradScanner] Started! Monitoring new graduates...")
        
        async with aiohttp.ClientSession() as session:
            while self._running:
                try:
                    await self._scan(session)
                except Exception as e:
                    logger.error(f"[GradScanner] Scan error: {e}")
                await asyncio.sleep(30)  # Poll setiap 30 detik
    
    async def _scan(self, session: aiohttp.ClientSession):
        # Fetch token boosts terbaru
        async with session.get(
            "https://api.dexscreener.com/token-boosts/latest/v1",
            timeout=aiohttp.ClientTimeout(total=10)
        ) as r:
            boosts = await r.json()
        
        sol_boosts = [b for b in (boosts or []) if b.get("chainId") == "solana"]
        self._scan_count += 1
        
        now = time.time()
        new_graduates = []
        
        for b in sol_boosts:
            addr = b.get("tokenAddress", "")
            if not addr:
                continue
            
            # Skip yang sudah pernah kita proses
            if addr in self._seen:
                continue
            
            try:
                async with session.get(
                    f"https://api.dexscreener.com/latest/dex/tokens/{addr}",
                    timeout=aiohttp.ClientTimeout(total=5)
                ) as r2:
                    d = await r2.json()
                    pairs = [p for p in (d.get("pairs") or [])
                             if p.get("chainId") == "solana"]
                    if not pairs:
                        self._seen[addr] = now
                        continue
                    
                    p = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
                    age_min = (now - int(p.get("pairCreatedAt", 0) / 1000)) / 60
                    liq = float((p.get("liquidity") or {}).get("usd") or 0)
                    chg1h = float((p.get("priceChange") or {}).get("h1") or 0)
                    chg5m = float((p.get("priceChange") or {}).get("m5") or 0)
                    chg1m = float((p.get("priceChange") or {}).get("m1") or 0)
                    buys5m = int((p.get("txns") or {}).get("m5", {}).get("buys") or 0)
                    sells5m = int((p.get("txns") or {}).get("m5", {}).get("sells") or 0)
                    vol5m = float((p.get("volume") or {}).get("m5") or 0)
                    
                    name = p.get("baseToken", {}).get("name", "?")
                    symbol = p.get("baseToken", {}).get("symbol", "?")
                    pair_addr = p.get("pairAddress", "")
                    mcap = float(p.get("marketCap") or 0)
                    
                    # Mark as seen
                    self._seen[addr] = now
                    
                    # Filter graduate yang fresh dan promising
                    if age_min > 20:  # Sudah terlalu tua
                        continue
                    if liq < config.SCAN_MIN_LIQUIDITY:
                        logger.info(f"[GradScanner] {name} SKIP - liq ${liq:,.0f} < ${config.SCAN_MIN_LIQUIDITY:,.0f}")
                        continue
                    if chg1h < 30:  # Harus sudah pump significant
                        logger.info(f"[GradScanner] {name} SKIP - 1h {chg1h:+.1f}% < 30%")
                        continue
                    if buys5m < sells5m:  # Lebih banyak seller
                        logger.info(f"[GradScanner] {name} SKIP - sells {sells5m} > buys {buys5m}")
                        continue
                    if buys5m < 50:  # Tidak cukup activity
                        logger.info(f"[GradScanner] {name} SKIP - buys {buys5m} < 50")
                        continue
                    
                    # Import TokenData dari scanner
                    from scanner import TokenData
                    token_data = {
                        "baseToken": {"address": addr, "name": name, "symbol": symbol},
                        "pairAddress": pair_addr,
                        "dexId": p.get("dexId", ""),
                        "priceUsd": p.get("priceUsd", "0"),
                        "priceChange": p.get("priceChange", {}),
                        "volume": p.get("volume", {}),
                        "txns": p.get("txns", {}),
                        "liquidity": p.get("liquidity", {}),
                        "marketCap": mcap,
                        "fdv": p.get("fdv", 0),
                        "pairCreatedAt": p.get("pairCreatedAt", 0),
                        "info": p.get("info", {}),
                    }
                    
                    token = TokenData(token_data)
                    token.is_boost = False
                    token.use_boost_safety = False
                    
                    logger.info(
                        f"[GradScanner] ✅ NEW GRADUATE: {name} | "
                        f"age={age_min:.0f}m | liq=${liq:,.0f} | "
                        f"1h={chg1h:+.1f}% | buys={buys5m}"
                    )
                    new_graduates.append(token)
                    
            except Exception as e:
                logger.warning(f"[GradScanner] Error fetching {addr}: {e}")
            
            await asyncio.sleep(0.3)
        
        # Cleanup seen dict (hapus yang sudah > 2 jam)
        cutoff = now - 7200
        self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
        
        if new_graduates:
            logger.info(f"[GradScanner] {len(new_graduates)} new graduates found!")
            for token in new_graduates:
                await self._notify(token)
        
    def stop(self):
        self._running = False

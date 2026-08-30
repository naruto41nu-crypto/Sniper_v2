"""
scanner.py — DexScreener scanner untuk semua token Solana
Scan token baru dan token momentum dari DexScreener API
"""
import asyncio
import aiohttp
import logging
import time
from typing import Optional, Callable, Awaitable, List, Dict
import config

logger = logging.getLogger(__name__)

DEXSCREENER_BASE = "https://api.dexscreener.com"

class TokenData:
    def __init__(self, data: dict):
        self.address       = data.get("baseToken", {}).get("address", "")
        self.name          = data.get("baseToken", {}).get("name", "")
        self.symbol        = data.get("baseToken", {}).get("symbol", "")
        self.dex_id        = data.get("dexId", "")
        self.pair_address  = data.get("pairAddress", "")
        self.price_usd     = float(data.get("priceUsd") or 0)
        self.price_chg_1m  = float((data.get("priceChange") or {}).get("m1") or 0)
        self.price_chg_5m  = float((data.get("priceChange") or {}).get("m5") or 0)
        self.price_chg_1h  = float((data.get("priceChange") or {}).get("h1") or 0)
        self.volume_5m     = float((data.get("volume") or {}).get("m5") or 0)
        self.volume_1h     = float((data.get("volume") or {}).get("h1") or 0)
        self.txns_5m_buys  = int((data.get("txns") or {}).get("m5", {}).get("buys") or 0)
        self.txns_5m_sells = int((data.get("txns") or {}).get("m5", {}).get("sells") or 0)
        self.liquidity_usd = float((data.get("liquidity") or {}).get("usd") or 0)
        self.market_cap    = float(data.get("marketCap") or 0)
        self.fdv           = float(data.get("fdv") or 0)
        self.pair_created  = int(data.get("pairCreatedAt") or 0) / 1000  # ms to sec
        self.age_sec       = time.time() - self.pair_created if self.pair_created > 0 else 999999

        total_txns = self.txns_5m_buys + self.txns_5m_sells
        self.buy_ratio = self.txns_5m_buys / total_txns if total_txns > 0 else 0
        # 1m data untuk momentum check
        self.txns_1m_buys  = int((data.get("txns") or {}).get("m1", {}).get("buys") or 0)
        self.txns_1m_sells = int((data.get("txns") or {}).get("m1", {}).get("sells") or 0)
        self.volume_1m     = float((data.get("volume") or {}).get("m1") or 0)
        # Volume & buys acceleration
        avg_vol_1m = self.volume_5m / 5 if self.volume_5m > 0 else 0
        avg_buys_1m = self.txns_5m_buys / 5 if self.txns_5m_buys > 0 else 0
        self.volume_accel = self.volume_1m / avg_vol_1m if avg_vol_1m > 0 else 0
        self.buys_accel   = self.txns_1m_buys / avg_buys_1m if avg_buys_1m > 0 else 0
        # Sosial media dari DexScreener
        info = data.get("info") or {}
        socials = info.get("socials") or []
        websites = info.get("websites") or []
        self.has_twitter = any(s.get("type") == "twitter" for s in socials)
        self.has_telegram = any(s.get("type") == "telegram" for s in socials)
        self.has_website = len(websites) > 0
        self.has_social = self.has_twitter or self.has_telegram or self.has_website

    def __repr__(self):
        return (f"<Token {self.symbol} | ${self.price_usd:.8f} | "
                f"chg5m={self.price_chg_5m:+.1f}% | "
                f"liq=${self.liquidity_usd:,.0f} | age={self.age_sec:.0f}s>")


class DexScreenerScanner:
    def __init__(self):
        self._running   = False
        self._on_token_cb: Optional[Callable] = None
        self._seen_tokens: set = set()  # Pair addresses yang sudah diproses
        self._last_scan = 0.0
        self._scan_count = 0

    def on_token(self, callback: Callable[[TokenData], Awaitable[None]]):
        """Register callback untuk token yang memenuhi filter"""
        self._on_token_cb = callback

    async def _fetch_new_pairs(self, session: aiohttp.ClientSession) -> List[dict]:
        """Fetch token profiles terbaru dari DexScreener"""
        try:
            url = f"{DEXSCREENER_BASE}/token-profiles/latest/v1"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return []
                data = await r.json()
                return [d for d in data if d.get("chainId") == "solana"]
        except Exception as e:
            logger.warning(f"[Scanner] Fetch new pairs error: {e}")
            return []

    async def _fetch_token_detail(self, session: aiohttp.ClientSession, address: str) -> Optional[TokenData]:
        """Fetch detail token dari DexScreener"""
        try:
            url = f"{DEXSCREENER_BASE}/latest/dex/tokens/{address}"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
                pairs = data.get("pairs") or []
                # Ambil pair Solana dengan likuiditas tertinggi
                sol_pairs = [p for p in pairs if p.get("chainId") == "solana"]
                if not sol_pairs:
                    return None
                best = max(sol_pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
                return TokenData(best)
        except Exception as e:
            logger.debug(f"[Scanner] Fetch detail error {address[:8]}: {e}")
            return None

    async def _fetch_boosted_tokens(self, session: aiohttp.ClientSession) -> List[str]:
        """Fetch token yang di-boost (baru dipromote = baru lahir)"""
        try:
            url = f"{DEXSCREENER_BASE}/token-boosts/latest/v1"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return []
                data = await r.json()
                return [d.get("tokenAddress", "") for d in data
                        if d.get("chainId") == "solana" and d.get("tokenAddress")]
        except Exception as e:
            logger.debug(f"[Scanner] Fetch boosted error: {e}")
            return []

    def _apply_filter(self, token: TokenData) -> tuple[bool, str]:
        """Filter token berdasarkan kriteria"""
        # Blacklist address
        if token.address in config.BLACKLIST_ADDRS:
            return False, "Blacklist address"

        # Blacklist nama
        name_lower = token.name.lower()
        for bl in config.BLACKLIST_NAMES:
            if bl.lower() in name_lower:
                return False, f"Blacklist nama: {bl}"

        # MCap range
        if token.market_cap < config.MIN_MCAP_USD:
            return False, f"MCap terlalu kecil: ${token.market_cap:,.0f}"
        if token.market_cap > config.MAX_MCAP_USD:
            return False, f"MCap terlalu besar: ${token.market_cap:,.0f}"

        # Liquidity
        if token.liquidity_usd < config.SCAN_MIN_LIQUIDITY:
            return False, f"Liquidity terlalu kecil: ${token.liquidity_usd:,.0f}"

        # Age
        if token.age_sec < config.MIN_AGE_SEC:
            return False, f"Token terlalu baru: {token.age_sec:.0f}s"
        if token.age_sec > config.MAX_AGE_SEC:
            return False, f"Token terlalu lama: {token.age_sec:.0f}s"

        # Price change
        if token.price_chg_5m < config.MIN_PRICE_CHG_5M:
            return False, f"Price chg terlalu kecil: {token.price_chg_5m:.1f}%"
        if token.price_chg_5m > config.MAX_PRICE_CHG_5M:
            return False, f"Price chg terlalu besar: {token.price_chg_5m:.1f}%"
        if token.price_chg_1h < config.MIN_PRICE_CHG_1H:
            return False, f"chg1h lemah: {token.price_chg_1h:.1f}%"

        # Buy/sell ratio
        if token.buy_ratio < config.MIN_BUY_RATIO:
            return False, f"Buy ratio rendah: {token.buy_ratio:.0%}"

        # Min trades
        if token.txns_5m_buys < config.MIN_TRADES_5M:
            return False, f"Trades kurang: {token.txns_5m_buys}"

        # Saran 1: chg1m filter - momentum harus masih fresh
        if token.price_chg_1m < config.MIN_PRICE_CHG_1M:
            return False, f"Momentum 1m lemah: {token.price_chg_1m:.1f}%"
        if token.price_chg_1m > config.MAX_PRICE_CHG_1M:
            return False, f"Pump 1m terlalu explosive: {token.price_chg_1m:.1f}%"
        # Saran 2: Volume acceleration
        if token.volume_accel < config.MIN_VOLUME_ACCEL:
            return False, f"Volume tidak akselerasi: {token.volume_accel:.1f}x"
        # Saran 3: Buys acceleration
        if token.buys_accel < config.MIN_BUYS_ACCEL:
            return False, f"Buyer tidak akselerasi: {token.buys_accel:.1f}x"
        # Minimal 1 sosial media
        if not token.has_social:
            return False, "Tidak ada sosial media"
        return True, "OK"

    async def _scan_loop(self):
        """Main scan loop"""
        async with aiohttp.ClientSession() as session:
            while self._running:
                try:
                    now = time.time()
                    if now - self._last_scan < config.SCAN_INTERVAL_SEC:
                        await asyncio.sleep(1)
                        continue
                    self._last_scan = now

                    # Ambil token profiles terbaru
                    profiles = await self._fetch_new_pairs(session)
                    addresses = [p.get("tokenAddress", "") for p in profiles if p.get("tokenAddress")]

                    # Juga ambil boosted tokens
                    boosted = await self._fetch_boosted_tokens(session)
                    addresses = list(set(addresses + boosted))
                    self._scan_count += len(addresses)

                    logger.info(f"[Scanner] Scan {len(addresses)} token dari DexScreener")

                    # Fetch detail dan filter
                    tasks = [self._fetch_token_detail(session, addr) for addr in addresses if addr]
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    for token in results:
                        if not isinstance(token, TokenData):
                            continue
                        if not token.address or not token.pair_address:
                            continue
                        if token.pair_address in self._seen_tokens:
                            continue

                        passed, reason = self._apply_filter(token)
                        if passed:
                            self._seen_tokens.add(token.pair_address)
                            logger.info(
                                f"[Scanner] ✅ {token.name} ({token.symbol}) | "
                                f"chg5m={token.price_chg_5m:+.1f}% | "
                                f"buys={token.txns_5m_buys} | "
                                f"liq=${token.liquidity_usd:,.0f} | "
                                f"age={token.age_sec:.0f}s"
                            )
                            if self._on_token_cb:
                                asyncio.create_task(self._on_token_cb(token))
                        else:
                            logger.debug(f"[Scanner] ❌ {token.name}: {reason}")

                    # Cleanup seen tokens yang sudah lama (> 2 jam)
                    if len(self._seen_tokens) > 5000:
                        self._seen_tokens = set(list(self._seen_tokens)[-2000:])

                except Exception as e:
                    logger.error(f"[Scanner] Scan loop error: {e}")
                    await asyncio.sleep(5)

    async def start(self):
        self._running = True
        logger.info("[Scanner] DexScreener scanner started!")
        await self._scan_loop()

    def stop(self):
        self._running = False

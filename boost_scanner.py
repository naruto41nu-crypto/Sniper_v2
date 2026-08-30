"""
boost_scanner.py — Scanner khusus token yang aktif boost di DexScreener
Entry saat boost aktif, exit 10 menit
"""
import asyncio
import aiohttp
import logging
import time
from typing import Optional, Callable, Awaitable, List
from scanner import TokenData
import config

logger = logging.getLogger(__name__)

class BoostScanner:
    def __init__(self):
        self._running = False
        self._on_token_cb: Optional[Callable] = None
        self._seen_tokens: dict = {}  # addr: timestamp
        self._reject_cache: dict = {}  # addr: timestamp reject
        self._boost_traded: dict = {}  # addr: expire_time
        self._traded_file = '/home/ubuntu/sniper_v2/boost_traded.json'
        self._load_traded()
        self._scan_count = 0

    def on_token(self, callback: Callable[[TokenData], Awaitable[None]]):
        self._on_token_cb = callback

    async def _fetch_boosted(self, session: aiohttp.ClientSession) -> List[dict]:
        """Fetch token boost aktif dari DexScreener"""
        try:
            url = "https://api.dexscreener.com/token-boosts/latest/v1"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return []
                data = await r.json()
                # Filter Solana + amount >= 30 + ada twitter/telegram
                result = []
                for d in data:
                    if d.get("chainId") != "solana":
                        continue
                    amount = d.get("amount", 0)
                    if amount < config.BOOST_MIN_AMOUNT:
                        continue
                    links = d.get("links", []) or []
                    socials = [l.get("type") for l in links if l and l.get("type")]
                    if config.BOOST_REQUIRE_TWITTER and "twitter" not in socials:
                        continue
                    if config.BOOST_REQUIRE_TELEGRAM and "telegram" not in socials:
                        continue
                    d["_amount"] = amount
                    d["_socials"] = socials
                    result.append(d)
                return result
        except Exception as e:
            logger.debug(f"[BoostScanner] Fetch error: {e}")
            return []

    async def _fetch_token_detail(self, session: aiohttp.ClientSession, address: str) -> Optional[TokenData]:
        """Fetch detail token dari DexScreener"""
        try:
            url = f"https://api.dexscreener.com/latest/dex/tokens/{address}"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
                pairs = data.get("pairs") or []
                sol_pairs = [p for p in pairs if p.get("chainId") == "solana"]
                if not sol_pairs:
                    return None
                best = max(sol_pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
                return TokenData(best)
        except Exception as e:
            logger.debug(f"[BoostScanner] Detail error {address[:8]}: {e}")
            return None

    def _apply_filter(self, token: TokenData) -> tuple:
        """Filter token boost"""
        if token.address in config.BLACKLIST_ADDRS:
            return False, "Blacklist address"
        for bl in config.BLACKLIST_NAMES:
            if bl.lower() in token.name.lower():
                return False, f"Blacklist nama: {bl}"
        if token.market_cap < config.MIN_MCAP_USD:
            return False, f"MCap kecil: ${token.market_cap:,.0f}"
        if token.market_cap > config.MAX_MCAP_USD:
            return False, f"MCap besar: ${token.market_cap:,.0f}"
        if token.liquidity_usd < config.SCAN_MIN_LIQUIDITY:
            return False, f"Liquidity kecil: ${token.liquidity_usd:,.0f}"
        if token.buy_ratio < config.MIN_BUY_RATIO:
            return False, f"Buy ratio rendah: {token.buy_ratio:.2f}"
        if token.price_chg_5m < config.BOOST_MIN_PRICE_CHG:
            return False, f"Boost chg5m terlalu rendah: {token.price_chg_5m:.1f}%"
        if token.price_chg_5m > config.BOOST_MAX_PRICE_CHG:
            return False, f"Boost chg5m terlalu tinggi: {token.price_chg_5m:.1f}%"
        # Min trades 5m - token boost harusnya aktif diperdagangkan
        if token.txns_5m_buys < config.BOOST_MIN_TRADES_5M:
            return False, f"Boost trades 5m terlalu sedikit: {token.txns_5m_buys}"
        # Max age - token terlalu tua sudah lewat momentum
        if token.age_sec > config.BOOST_MAX_AGE_SEC:
            return False, f"Boost token terlalu tua: {token.age_sec//3600:.1f}j"
        # chg1h - genuine momentum
        if token.price_chg_1h < config.MIN_PRICE_CHG_1H:
            return False, f"Boost chg1h lemah: {token.price_chg_1h:.1f}%"
        # chg1m - momentum masih fresh
        if token.price_chg_1m < config.MIN_PRICE_CHG_1M:
            return False, f"Boost momentum 1m lemah: {token.price_chg_1m:.1f}%"
        if token.price_chg_1m > config.MAX_PRICE_CHG_1M:
            return False, f"Boost pump 1m explosive: {token.price_chg_1m:.1f}%"
        # Volume acceleration
        if token.volume_accel < config.MIN_VOLUME_ACCEL:
            return False, f"Boost volume tidak akselerasi: {token.volume_accel:.1f}x"
        # Buys acceleration
        if token.buys_accel < config.MIN_BUYS_ACCEL:
            return False, f"Boost buyer tidak akselerasi: {token.buys_accel:.1f}x"
        return True, "OK"

    async def start(self):
        """Mulai boost scanner loop"""
        self._running = True
        logger.info("[BoostScanner] Started!")
        async with aiohttp.ClientSession() as session:
            while self._running:
                try:
                    # Cleanup cache tiap loop
                    self._cleanup_caches()
                    boosted = await self._fetch_boosted(session)
                    self._scan_count += len(boosted)

                    for b in boosted:
                        addr = b.get("tokenAddress", "")
                        # Cek apakah boost masih aktif (belum expire)
                        now = time.time()
                        if addr in self._boost_traded:
                            if now < self._boost_traded[addr]:
                                continue  # Skip, boost belum habis
                            else:
                                del self._boost_traded[addr]
                        if not addr:
                            continue
                        if addr in config.BLACKLIST_ADDRS:
                            continue
                        # Cooldown 1 jam untuk seen tokens
                        if addr in self._seen_tokens:
                            if now - self._seen_tokens[addr] < 3600:
                                continue
                        # Reject cache cooldown 30 menit
                        if addr in self._reject_cache:
                            if now - self._reject_cache[addr] < 1800:
                                continue
                        if False:
                            continue

                        token = await self._fetch_token_detail(session, addr)
                        if not token:
                            continue

                        ok, reason = self._apply_filter(token)
                        if not ok:
                            continue

                        # Mark sebagai boost token
                        token.is_boost = True
                        token.boost_amount = b.get("_amount", 0)
                        token.boost_socials = b.get("_socials", [])

                        self._seen_tokens[addr] = time.time()
                        logger.info(
                            f"[BoostScanner] ✅ {token.name} | "
                            f"boost={token.boost_amount} | "
                            f"socials={token.boost_socials} | "
                            f"liq=${token.liquidity_usd:,.0f}"
                        )

                        # Simpan ke boost_traded SEBELUM entry
                        duration = 86400 if b.get("_amount", 0) >= 100 else 43200
                        await self._on_token_cb(token)
                        self._save_traded()

                    await asyncio.sleep(30)  # Scan tiap 30 detik

                except Exception as e:
                    logger.error(f"[BoostScanner] Loop error: {e}")
                    await asyncio.sleep(30)

    def _load_traded(self):
        """Load boost_traded dari file"""
        import json, os
        try:
            if os.path.exists(self._traded_file):
                with open(self._traded_file) as f:
                    data = json.load(f)
                now = time.time()
                # Hanya load yang belum expire
                self._boost_traded = {k:v for k,v in data.items() if v > now}
                logger.info(f"[BoostScanner] Loaded {len(self._boost_traded)} traded tokens")
        except Exception as e:
            logger.error(f"[BoostScanner] Load traded error: {e}")

    def _save_traded(self):
        """Simpan boost_traded ke file"""
        import json
        try:
            with open(self._traded_file, 'w') as f:
                json.dump(self._boost_traded, f)
        except Exception as e:
            logger.error(f"[BoostScanner] Save traded error: {e}")

    def _cleanup_caches(self):
        """Cleanup cache tiap loop"""
        now = time.time()
        # Hapus seen_tokens > 4 jam
        for addr in list(self._seen_tokens.keys()):
            if now - self._seen_tokens[addr] > 14400:
                del self._seen_tokens[addr]
        # Hapus reject_cache > 1 jam
        for addr in list(self._reject_cache.keys()):
            if now - self._reject_cache[addr] > 3600:
                del self._reject_cache[addr]
        # Hapus boost_traded expired
        for addr in list(self._boost_traded.keys()):
            if self._boost_traded[addr] < now:
                del self._boost_traded[addr]

    def stop(self):
        self._running = False

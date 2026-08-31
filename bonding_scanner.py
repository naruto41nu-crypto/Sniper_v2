"""
bonding_scanner.py - Monitor token baru di PumpFun bonding curve
Entry SEBELUM graduate ke PumpSwap
"""
import asyncio, aiohttp, json, logging, time
import config

logger = logging.getLogger(__name__)

class BondingScanner:
    def __init__(self):
        self._running = False
        self._callbacks = []
        self._seen = {}  # mint: timestamp
        self._scan_count = 0
    
    def on_token(self, callback):
        self._callbacks.append(callback)
    
    async def _notify(self, token_data):
        for cb in self._callbacks:
            try:
                await cb(token_data)
            except Exception as e:
                logger.error(f"[BondingScanner] Callback error: {e}")
    
    async def start(self):
        self._running = True
        logger.info("[BondingScanner] Started! Monitoring PumpFun bonding curve...")
        
        while self._running:
            try:
                await self._connect()
            except Exception as e:
                logger.error(f"[BondingScanner] WS error: {e}")
                await asyncio.sleep(5)
    
    async def _connect(self):
        uri = "wss://pumpportal.fun/api/data"
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(
                uri,
                timeout=aiohttp.ClientTimeout(total=30),
                heartbeat=30
            ) as ws:
                logger.info("[BondingScanner] Connected to PumpPortal!")
                
                # Subscribe new tokens
                await ws.send_str(json.dumps({"method": "subscribeNewToken"}))
                
                async for msg in ws:
                    if not self._running:
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._process(json.loads(msg.data))
                    elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                        break
    
    async def _process(self, data):
        mint = data.get("mint", "")
        if not mint or mint in self._seen:
            return
        
        self._seen[mint] = time.time()
        self._scan_count += 1
        
        name = data.get("name", "?")
        symbol = data.get("symbol", "?")
        market_cap_sol = float(data.get("marketCapSol", 0))
        twitter = data.get("twitter", "")
        telegram = data.get("telegram", "")
        website = data.get("website", "")
        
        # Filter nama kosong
        if not name or name.strip() == "" or name == "?":
            return
        # Filter sosial DISABLED - mayoritas token baru tidak punya sosial
        has_social = bool(twitter or telegram or website)
        
        # Filter 2: MCap wajar (sudah ada buyer)
        # 30 SOL = initial, lebih dari itu = ada aktivitas
        if market_cap_sol < 28:
            return
        
        # Filter 3: Nama tidak suspicious
        name_lower = name.lower()
        blacklist_words = ['test', 'rug', 'scam', 'fake']
        if any(w in name_lower for w in blacklist_words):
            return
        
        # Check Jupiter bisa route token ini
        worker_url = "https://solanakoin.naruto41-nu.workers.dev"
        try:
            async with aiohttp.ClientSession() as _s:
                _url = (f"{worker_url}/swap/v1/quote"
                        f"?inputMint=So11111111111111111111111111111111111111112"
                        f"&outputMint={mint}&amount=10000000&slippageBps=3000")
                async with _s.get(_url, timeout=aiohttp.ClientTimeout(total=5)) as _r:
                    if _r.status != 200:
                        logger.info(f"[BondingScanner] {name} SKIP - Jupiter tidak bisa route")
                        return
        except Exception:
            return
        
        logger.info(
            f"[BondingScanner] ✅ {name} (${symbol}) | "
            f"mcap={market_cap_sol:.1f} SOL | "
            f"TW={'✅' if twitter else '❌'} TG={'✅' if telegram else '❌'} WEB={'✅' if website else '❌'}"
        )
        
        # Fetch creator info dari Helius untuk funding check
        creator = data.get("traderPublicKey", "")
        
        # Build token info untuk notify
        token_info = {
            "mint": mint,
            "name": name,
            "symbol": symbol,
            "market_cap_sol": market_cap_sol,
            "twitter": twitter,
            "telegram": telegram,
            "website": website,
            "creator": creator,
            "timestamp": time.time()
        }
        
        await self._notify(token_info)
        
        # Cleanup seen (hapus yang > 1 jam)
        now = time.time()
        self._seen = {k: v for k, v in self._seen.items() if now - v < 3600}
    
    def stop(self):
        self._running = False

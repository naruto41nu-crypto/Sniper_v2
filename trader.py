"""
trader.py — Buy via Pump.fun API, Sell via Jupiter
"""
import asyncio
import aiohttp
import base64
import json
import logging
import time
from typing import Optional, Tuple
from solders.keypair import Keypair  # type: ignore
from solders.transaction import VersionedTransaction  # type: ignore
import config

logger = logging.getLogger(__name__)

SOL_MINT    = "So11111111111111111111111111111111111111112"
PUMP_BUY_API = "https://pumpportal.fun/api/trade-local"


class Trader:
    def __init__(self):
        self._keypair    = Keypair.from_base58_string(config.WALLET_PRIVATE_KEY)
        self.wallet_pubkey = str(self._keypair.pubkey())
        self._sol_price  = 0.0
        self._price_ts   = 0.0
        self._helius_idx = 0
        self.active_keys = list(config.HELIUS_API_KEYS)  # List aktif, update otomatis

    def _next_helius_key(self) -> str:
        """Ambil active key Helius, rotate dari list yang masih aktif"""
        if not self.active_keys:
            logger.error("[Trader] No active Helius keys available!")
            return ""
        key = self.active_keys[self._helius_idx % len(self.active_keys)]
        self._helius_idx += 1
        return key

    def update_active_keys(self, active_list: list):
        """Update list active keys dari check_helius.py"""
        self.active_keys = active_list
        logger.info(f"[Trader] Updated active Helius keys: {len(self.active_keys)}/{len(config.HELIUS_API_KEYS)}")

    async def get_sol_price_usd(self) -> float:
        """Ambil harga SOL dari Jupiter"""
        if time.time() - self._price_ts < 30 and self._sol_price > 0:
            return self._sol_price
        try:
            url = "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd"
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    price = data["solana"]["usd"]
                    self._sol_price = float(price)
                    self._price_ts  = time.time()
                    return self._sol_price
        except Exception as e:
            logger.warning(f"[Trader] Get SOL price error: {e}")
            return self._sol_price or 85.0

    async def get_priority_fee(self) -> int:
        try:
            key = self._next_helius_key()
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            payload = {"jsonrpc":"2.0","id":1,"method":"getPriorityFeeEstimate","params":[{"accountKeys":["JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"],"options":{"priorityLevel":"Medium"}}]}
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    fee = int(data["result"]["priorityFeeEstimate"])
                    return max(100000, min(fee, 1000000))  # Min 100k, max 1M lamports
        except Exception:
            return 100000

    async def get_tx_sol_change(self, tx_hash: str) -> float:
        """Ambil perubahan SOL wallet dari TX on-chain"""
        try:
            key = self._next_helius_key()
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getTransaction",
                "params": [tx_hash, {"encoding": "jsonParsed", "commitment": "confirmed", "maxSupportedTransactionVersion": 0}]
            }
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    data = await r.json()
                    tx = data.get("result")
                    if not tx:
                        return 0.0
                    meta = tx.get("meta", {})
                    pre = meta.get("preBalances", [])
                    post = meta.get("postBalances", [])
                    accs = tx.get("transaction", {}).get("message", {}).get("accountKeys", [])
                    for i, acc in enumerate(accs):
                        addr = acc if isinstance(acc, str) else acc.get("pubkey", "")
                        if addr == self.wallet_pubkey and i < len(pre) and i < len(post):
                            return (post[i] - pre[i]) / 1e9
                    return 0.0
        except Exception as e:
            logger.debug(f"[Trader] get_tx_sol_change error: {e}")
            return 0.0

    async def get_sol_balance(self) -> float:
        """Ambil saldo SOL dari wallet"""
        try:
            key = self._next_helius_key()
            if not key:
                logger.error("[Trader] No Helius key available for balance check")
                return 0.0
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getBalance",
                "params": [self.wallet_pubkey]
            }
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    if "result" in data:
                        return data["result"]["value"] / 1e9
                    error = data.get("error", {})
                    logger.error(f"[Trader] Get balance error: {error}")
                    return 0.0
        except Exception as e:
            logger.error(f"[Trader] Get balance error: {e}")
            return 0.0

    async def get_token_price_sol(self, token_address: str, token_balance: int) -> float:
        """Ambil harga token dalam SOL via Jupiter quote"""
        try:
            if not token_balance or token_balance <= 0:
                return 0.0
            worker_url = config.JUPITER_WORKER_URL
            SOL_MINT = "So11111111111111111111111111111111111111112"
            url = (f"{worker_url}/swap/v1/quote"
                   f"?inputMint={token_address}"
                   f"&outputMint={SOL_MINT}"
                   f"&amount={token_balance}"
                   f"&slippageBps=300"
                   f"")
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status != 200:
                        return 0.0
                    quote = await r.json()
                    if "error" in quote:
                        return 0.0
                    out_amount = int(quote.get("outAmount", 0))
                    return out_amount / 1e9  # SOL
        except Exception as e:
            logger.debug(f"[Trader] get_token_price_sol error: {e}")
            return 0.0


    async def get_token_price_usd_jupiter(self, token_address: str) -> float:
        """Ambil harga token USD via Jupiter quote (1 SOL = berapa token)"""
        try:
            worker_url = config.JUPITER_WORKER_URL
            SOL_MINT = "So11111111111111111111111111111111111111112"
            # Quote 0.01 SOL → token
            amount_lamports = 10_000_000  # 0.01 SOL
            url = (f"{worker_url}/swap/v1/quote"
                   f"?inputMint={SOL_MINT}"
                   f"&outputMint={token_address}"
                   f"&amount={amount_lamports}"
                   f"&slippageBps=300")
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status != 200:
                        return 0.0
                    quote = await r.json()
                    if "error" in quote:
                        return 0.0
                    out_amount = int(quote.get("outAmount", 0))
                    if out_amount <= 0:
                        return 0.0
                    # Konversi decimals (pump.fun = 6 decimals)
                    token_amount = out_amount / (10 ** 6)
                    if token_amount <= 0:
                        return 0.0
                    # Harga token dalam USD
                    sol_price = await self.get_sol_price_usd()
                    usd_input = 0.01 * sol_price  # 0.01 SOL dalam USD
                    price_usd = usd_input / token_amount
                    return price_usd
        except Exception as e:
            logger.debug(f"[Trader] get_token_price_usd_jupiter error: {e}")
            return 0.0


    async def check_volume_spike(self, token_address: str) -> tuple:
        """Cek volume spike per menit via Helius - return (is_spike, ratio)"""
        try:
            import time
            from datetime import datetime
            
            key = self._next_helius_key()
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            now = int(time.time())
            five_min_ago = now - 300
            
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getSignaturesForAddress",
                "params": [token_address, {"limit": 200}]
            }
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    txs = data.get("result", [])
                    recent = [tx for tx in txs if tx.get("blockTime", 0) > five_min_ago]
                    
                    if len(recent) < 10:
                        return False, 0.0
                    
                    per_minute = {}
                    for tx in recent:
                        t = tx.get("blockTime", 0)
                        minute = datetime.fromtimestamp(t).strftime("%H:%M")
                        per_minute[minute] = per_minute.get(minute, 0) + 1
                    
                    if len(per_minute) < 2:
                        return False, 0.0
                    
                    counts = list(per_minute.values())
                    last = counts[-1]
                    avg_prev = sum(counts[:-1]) / len(counts[:-1])
                    ratio = last / avg_prev if avg_prev > 0 else 0
                    
                    is_spike = ratio > 3.0
                    return is_spike, ratio
        except Exception as e:
            logger.debug(f"[Trader] check_volume_spike error: {e}")
            return False, 0.0


    async def stream_price_pumpfun(self, mint_address: str,
                                     price_callback, stop_event: asyncio.Event,
                                     sol_price_usd: float = 107.0):
        """
        Stream harga real-time via PumpPortal WebSocket untuk bonding curve token.
        Setiap ada trade → hitung price → callback.
        """
        import websockets
        while not stop_event.is_set():
            try:
                async with websockets.connect(
                    "wss://pumpportal.fun/api/data",
                    ping_interval=20,
                    ping_timeout=10,
                ) as ws:
                    # Subscribe ke trade events untuk token ini
                    await ws.send(json.dumps({
                        "method": "subscribeTokenTrade",
                        "keys": [mint_address]
                    }))
                    logger.info(f"[WS] PumpFun price stream aktif untuk {mint_address[:10]}...")
                    
                    while not stop_event.is_set():
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=30)
                            data = json.loads(msg)
                            
                            # Parse trade data
                            sol_amount = float(data.get("solAmount", 0)) / 1e9  # lamports to SOL
                            token_amount = float(data.get("tokenAmount", 0))
                            is_buy = data.get("txType") == "buy"
                            
                            if sol_amount > 0 and token_amount > 0:
                                # Kirim price dalam SOL (bukan USD)
                                # on_price_update di bot.py akan convert ke USD
                                price_sol = sol_amount / token_amount
                                await price_callback(price_sol)
                        except asyncio.TimeoutError:
                            continue
                        except Exception as e:
                            logger.warning(f"[WS] PumpFun trade error: {e}")
                            break
            except Exception as e:
                logger.warning(f"[WS] PumpFun WS error: {e}")
                if not stop_event.is_set():
                    await asyncio.sleep(2)

    async def stream_price_helius(self, pair_address: str, mint_address: str,
                                   price_callback, stop_event: asyncio.Event):
        """
        Stream harga real-time via Helius WebSocket logsSubscribe.
        Setiap ada transaksi swap baru di pair → fetch price → callback.
        
        Args:
            pair_address  : pool/pair address untuk subscribe
            mint_address  : mint token untuk parse price
            price_callback: async function(price: float) dipanggil setiap update
            stop_event    : asyncio.Event, set untuk stop stream
        """
        import websockets
        SOL_MINT = "So11111111111111111111111111111111111111112"
        WHITELIST = ("PUMP_AMM", "RAYDIUM", "PUMP_FUN", "JUPITER", "OKX_DEX_ROUTER")
        
        while not stop_event.is_set():
            key = self._next_helius_key()
            ws_url = f"wss://mainnet.helius-rpc.com/?api-key={key}"
            enhanced_url = f"https://api-mainnet.helius-rpc.com/v0/transactions?api-key={key}"
            rpc_url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            
            try:
                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=10,
                    close_timeout=5
                ) as ws:
                    # Subscribe ke logs yang mention pair address
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0", "id": 1,
                        "method": "logsSubscribe",
                        "params": [
                            {"mentions": [pair_address]},
                            {"commitment": "confirmed"}
                        ]
                    }))
                    resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                    if "error" in resp:
                        logger.warning(f"[WS] logsSubscribe error: {resp['error']}")
                        await asyncio.sleep(2)
                        continue
                    
                    logger.info(f"[WS] Price stream aktif untuk {pair_address[:8]}... sub={resp.get('result')}")
                    
                    async with aiohttp.ClientSession() as s:
                        while not stop_event.is_set():
                            try:
                                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                                if "params" not in msg:
                                    continue
                                sig = msg["params"]["result"]["value"]["signature"]
                                
                                # Fetch tx via standard RPC (tidak kena rate limit enhanced API)
                                await asyncio.sleep(0.3)
                                async with s.post(rpc_url, json={
                                    "jsonrpc": "2.0", "id": 1,
                                    "method": "getTransaction",
                                    "params": [sig, {
                                        "encoding": "jsonParsed",
                                        "maxSupportedTransactionVersion": 0
                                    }]
                                }, timeout=aiohttp.ClientTimeout(total=4)) as r:
                                    rpc_data = await r.json()
                                    tx_raw = rpc_data.get("result")
                                    if not tx_raw:
                                        continue
                                    # Convert ke format enhanced tx yang kompatibel
                                    meta = tx_raw.get("meta", {})
                                    pre_token  = meta.get("preTokenBalances", [])
                                    post_token = meta.get("postTokenBalances", [])
                                    # Build tokenTransfers dari pre/post balances
                                    tt = []
                                    for pre in pre_token:
                                        post_match = next((p for p in post_token 
                                                          if p.get("accountIndex") == pre.get("accountIndex")), None)
                                        if not post_match:
                                            continue
                                        pre_amt  = float(pre.get("uiTokenAmount", {}).get("uiAmount") or 0)
                                        post_amt = float(post_match.get("uiTokenAmount", {}).get("uiAmount") or 0)
                                        diff = pre_amt - post_amt
                                        if abs(diff) < 0.001:
                                            continue
                                        mint_addr = pre.get("mint", "")
                                        owner = pre.get("owner", "")
                                        tt.append({
                                            "mint": mint_addr,
                                            "tokenAmount": abs(diff),
                                            "fromUserAccount": owner if diff > 0 else "",
                                            "toUserAccount": owner if diff < 0 else "",
                                        })
                                    tx = {
                                        "type": "SWAP",
                                        "source": "PUMP_AMM",
                                        "tokenTransfers": tt,
                                        "timestamp": tx_raw.get("blockTime", 0),
                                        "nativeTransfers": [],
                                    }
                                    if tx.get("type") != "SWAP":
                                        continue
                                    if tx.get("source") not in WHITELIST:
                                        continue
                                    tt = tx.get("tokenTransfers", [])
                                    sol_t = [t for t in tt if t.get("mint") == SOL_MINT]
                                    tok_t = [t for t in tt if t.get("mint") == mint_address]
                                    if not sol_t or not tok_t:
                                        continue
                                    sol_main = max(sol_t, key=lambda x: x.get("tokenAmount", 0))
                                    tok_main = max(tok_t, key=lambda x: x.get("tokenAmount", 0))
                                    sol_amt = sol_main.get("tokenAmount", 0)
                                    tok_amt = tok_main.get("tokenAmount", 0)
                                    if sol_amt > 0 and tok_amt > 0:
                                        price_sol = sol_amt / tok_amt
                                        await price_callback(price_sol)
                            
                            except asyncio.TimeoutError:
                                # Tidak ada transaksi baru, normal
                                continue
                            except Exception as e:
                                logger.warning(f"[WS] Stream error: {e}")
                                break
            
            except Exception as e:
                if not stop_event.is_set():
                    logger.warning(f"[WS] WebSocket error, reconnect dalam 3s: {e}")
                    await asyncio.sleep(3)

    async def get_candles_from_helius(self, pair_address: str, mint_address: str,
                                        window_sec: int = 30, lookback_sec: int = 300) -> list:
        """
        Bangun candle OHLCV dari raw transaksi on-chain via Helius.
        pair_address : pool/pair address (untuk getSignaturesForAddress)
        mint_address : mint token yang ditrade (untuk identifikasi arah swap)
        window_sec   : ukuran tiap candle dalam detik (default 30s)
        lookback_sec : seberapa jauh ke belakang diambil (default 5 menit)
        Return: list candle [{"t":, "o":, "h":, "l":, "c":, "v":, "buys":, "sells":}, ...]
                urut dari LAMA ke BARU. List kosong kalau gagal/data tidak cukup.
        """
        SOL_MINT = "So11111111111111111111111111111111111111112"
        try:
            key = self._next_helius_key()
            if not key:
                return []
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            now = time.time()
            cutoff = now - lookback_sec

            async with aiohttp.ClientSession() as s:
                # Paginasi time-based: terus fetch sampai tx terlama
                # di batch sudah melewati cutoff, atau data habis.
                # Adaptive: token sepi = 1 batch cukup, token ramai
                # = beberapa batch, supaya window waktu selalu akurat.
                all_sigs_data = []
                before_sig = None
                max_pages = 8  # safety net cegah loop tidak wajar
                t_start = time.time()
                for page in range(max_pages):
                    if time.time() - t_start > 8:  # total timeout 8 detik
                        break
                    params = {"limit": 1000}
                    if before_sig:
                        params["before"] = before_sig
                    payload = {
                        "jsonrpc": "2.0", "id": 1,
                        "method": "getSignaturesForAddress",
                        "params": [pair_address, params]
                    }
                    async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=6)) as r:
                        data = await r.json()
                        if "error" in data:
                            logger.warning(f"[Helius] getSignatures error: {data['error']}")
                            break
                        batch = data.get("result", [])
                        if not batch:
                            break
                        all_sigs_data.extend(batch)
                        oldest_in_batch = batch[-1].get("blockTime", 0)
                        before_sig = batch[-1]["signature"]
                        if oldest_in_batch <= cutoff:
                            break  # sudah cover seluruh window waktu

                sigs = [tx["signature"] for tx in all_sigs_data
                        if tx.get("blockTime", 0) > cutoff]
                if len(sigs) < 5:
                    logger.info(f"[Helius] Tx terlalu sedikit dalam {lookback_sec}s: {len(sigs)} (dari {len(all_sigs_data)} signature di-scan)")
                    return []

                # Batch fetch enhanced transactions (max 100 per batch di Helius)
                enhanced_url = f"https://api-mainnet.helius-rpc.com/v0/transactions?api-key={key}"
                trades = []
                for i in range(0, len(sigs), 100):
                    batch = sigs[i:i+100]
                    async with s.post(enhanced_url, json={"transactions": batch},
                                       timeout=aiohttp.ClientTimeout(total=8)) as r:
                        if r.status != 200:
                            continue
                        enhanced = await r.json()
                        if not isinstance(enhanced, list):
                            continue
                        for tx in enhanced:
                            trade = self._parse_swap_tx(tx, pair_address, mint_address, SOL_MINT)
                            if trade:
                                trades.append(trade)

            if len(trades) < 5:
                logger.info(f"[Helius] Trade ter-parse terlalu sedikit: {len(trades)}")
                return []

            trades.sort(key=lambda x: x["ts"])
            candles = self._aggregate_candles(trades, window_sec)
            return candles
        except Exception as e:
            logger.warning(f"[Helius] get_candles_from_helius error: {e}")
            return []

    def _parse_swap_tx(self, tx: dict, pair_address: str, mint_address: str, sol_mint: str) -> dict:
        """Parse 1 enhanced transaction jadi trade {ts, price, sol_amount, side} atau None"""
        try:
            if tx.get("type") != "SWAP":
                return None
            # Whitelist source yang strukturnya terbukti konsisten
            # (SOL-based langsung, tokenTransfers reliable).
            # JUPITER & OKX_DEX_ROUTER: aggregator yang tetap swap
            # SOL<->token langsung untuk pool kecil (verified 100% SOL-based
            # dari sampling 20 Jun 2026). Aggregator multi-hop sungguhan
            # (DFLOW dengan token perantara, METEORA_DAMM_V2 yang
            # tokenTransfers-nya kosong di Helius) tetap di-skip karena
            # tidak reliable untuk diparse dengan heuristik sederhana ini.
            if tx.get("source") not in ("PUMP_AMM", "RAYDIUM", "PUMP_FUN",
                                          "JUPITER", "OKX_DEX_ROUTER"):
                return None

            tt = tx.get("tokenTransfers", [])
            sol_transfers = [t for t in tt if t.get("mint") == sol_mint]
            token_transfers = [t for t in tt if t.get("mint") == mint_address]
            if not sol_transfers or not token_transfers:
                return None

            # Ambil transfer SOL dengan amount TERBESAR (skip fee kecil)
            sol_main = max(sol_transfers, key=lambda t: t.get("tokenAmount", 0))
            token_main = max(token_transfers, key=lambda t: t.get("tokenAmount", 0))

            sol_amount = sol_main.get("tokenAmount", 0)
            token_amount = token_main.get("tokenAmount", 0)
            if sol_amount <= 0 or token_amount <= 0:
                return None

            price = sol_amount / token_amount

            # Tentukan arah: kalau SOL masuk KE pair_address -> BUY (trader beli token)
            #                kalau SOL keluar DARI pair_address -> SELL (trader jual token)
            if sol_main.get("toUserAccount") == pair_address:
                side = "BUY"
            elif sol_main.get("fromUserAccount") == pair_address:
                side = "SELL"
            else:
                return None  # tidak bisa tentukan arah, skip

            return {
                "ts": tx.get("timestamp", 0),
                "price": price,
                "sol_amount": sol_amount,
                "side": side,
            }
        except Exception:
            return None

    def _aggregate_candles(self, trades: list, window_sec: int) -> list:
        """Agregasi list trade jadi candle OHLCV per window_sec"""
        if not trades:
            return []
        start_ts = trades[0]["ts"]
        buckets = {}
        for tr in trades:
            bucket_idx = int((tr["ts"] - start_ts) // window_sec)
            buckets.setdefault(bucket_idx, []).append(tr)

        candles = []
        for idx in sorted(buckets.keys()):
            bucket_trades = buckets[idx]
            prices = [t["price"] for t in bucket_trades]
            vols = sum(t["sol_amount"] for t in bucket_trades)
            buys = sum(1 for t in bucket_trades if t["side"] == "BUY")
            sells = sum(1 for t in bucket_trades if t["side"] == "SELL")
            candles.append({
                "t": start_ts + idx * window_sec,
                "o": prices[0],
                "h": max(prices),
                "l": min(prices),
                "c": prices[-1],
                "v": vols,
                "buys": buys,
                "sells": sells,
            })
        return candles

    async def analyze_candle_pattern(self, candles: list) -> dict:
        """
        Analisa pattern dari candle generic (format dict {t,o,h,l,c,v,buys,sells}).
        Logic SAMA dengan get_ohlcv_analysis() lama (GeckoTerminal), supaya
        kriteria deteksi tetap konsisten - hanya sumber candle yang beda.
        """
        if len(candles) < 3:
            return {"ok": False, "reason": "Candle tidak cukup - skip untuk keamanan"}

        recent = candles[-3:][::-1]  # index 0 = terbaru (samakan urutan dgn versi lama)

        # 1. Sell ratio dari trade count
        total_buys = sum(c.get("buys", 0) for c in recent)
        total_sells = sum(c.get("sells", 0) for c in recent)
        total = total_buys + total_sells
        if total > 5:
            sell_ratio = total_sells / total
            if sell_ratio > 0.6:
                return {"ok": False, "reason": f"Sell ratio tinggi: {sell_ratio:.0%} ({total_sells}S/{total_buys}B)"}

        # 2. Upper wick check (candle terbaru = idx0)
        last = recent[0]
        if last["c"] > 0:
            upper_wick = (last["h"] - last["c"]) / last["c"] * 100
            if upper_wick > 10:
                return {"ok": False, "reason": f"Upper wick terlalu besar: {upper_wick:.1f}%"}

        for i, c in enumerate(recent):
            chg = (c["c"] - c["o"]) / c["o"] * 100 if c["o"] > 0 else 0
            color = "RED" if c["c"] < c["o"] else "GRN"
            logger.info(f"[Helius-OHLCV] idx{i} vol={c['v']:.4f} chg={chg:+.1f}% {color}")

        # 3. Consecutive red candles (2 candle terbaru)
        red_count = 0
        for c in recent[:2]:
            if c["o"] > 0 and c["c"] < c["o"]:
                red_count += 1
        if red_count >= 2:
            return {"ok": False, "reason": f"{red_count} candle merah berturut"}

        # 4. Red candle + volume spike
        for i in range(len(recent) - 1):
            curr, prev = recent[i], recent[i + 1]
            is_red = curr["c"] < curr["o"]
            prev_vol = prev["v"]
            curr_vol = curr["v"]
            if is_red and prev_vol > 0 and curr_vol / prev_vol > 3.0:
                return {"ok": False, "reason": f"Red candle + volume spike {curr_vol/prev_vol:.1f}x (sell pressure tinggi)"}

        return {"ok": True, "reason": "OHLCV OK (Helius)"}

    async def get_ohlcv_analysis(self, token_address: str) -> dict:
        """Ambil OHLCV dari GeckoTerminal dan analisa pattern"""
        try:
            async with aiohttp.ClientSession() as s:
                # Cari pool address
                pool_url = f"https://api.geckoterminal.com/api/v2/networks/solana/tokens/{token_address}/pools?limit=3"
                async with s.get(pool_url, headers={"Accept": "application/json"}, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status != 200:
                        return {"ok": False, "reason": "GeckoTerminal unavailable - skip untuk keamanan"}
                    pool_data = await r.json()
                    pools = pool_data.get("data", [])
                    if not pools:
                        return {"ok": False, "reason": "Pool tidak ditemukan - skip untuk keamanan"}
                    
                    # Pilih pool pumpswap/pump-fun
                    pool_id = None
                    for p in pools:
                        dex = p.get("relationships", {}).get("dex", {}).get("data", {}).get("id", "")
                        if dex in ["pumpswap", "pump-fun", "raydium"]:
                            pool_id = p["id"].replace("solana_", "")
                            break
                    
                    if not pool_id:
                        pool_id = pools[0]["id"].replace("solana_", "")
                
                # Ambil pool data + OHLCV paralel
                pool_data_url = f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool_id}"
                ohlcv_url = f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool_id}/ohlcv/minute?limit=6&currency=usd"
                
                pool_resp, ohlcv_resp = await asyncio.gather(
                    s.get(pool_data_url, headers={"Accept": "application/json"}),
                    s.get(ohlcv_url, headers={"Accept": "application/json"}),
                    return_exceptions=True
                )
                
                # Sell ratio check dari pool data
                if isinstance(pool_resp, Exception) or pool_resp.status != 200:
                    return {"ok": False, "reason": "GeckoTerminal pool data unavailable - skip untuk keamanan"}
                if True:
                    pool_json = await pool_resp.json()
                    txns = pool_json.get("data", {}).get("attributes", {}).get("transactions", {})
                    m5 = txns.get("m5", {})
                    buys_m5 = m5.get("buys", 0)
                    sells_m5 = m5.get("sells", 0)
                    total_m5 = buys_m5 + sells_m5
                    if total_m5 > 5:
                        sell_ratio = sells_m5 / total_m5
                        if sell_ratio > 0.6:
                            return {"ok": False, "reason": f"Sell ratio tinggi: {sell_ratio:.0%} ({sells_m5}S/{buys_m5}B)"}
                
                # OHLCV analysis
                if isinstance(ohlcv_resp, Exception) or ohlcv_resp.status != 200:
                    return {"ok": False, "reason": "GeckoTerminal OHLCV unavailable - skip untuk keamanan"}
                    
                ohlcv = await ohlcv_resp.json()
                candles = ohlcv.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
                
                if len(candles) < 3:
                    return {"ok": False, "reason": "Candle tidak cukup - skip untuk keamanan"}
                
                recent = candles[:3]  # Index 0 = terbaru di GeckoTerminal
                
                # 1. Upper wick check (candle terbaru = idx0)
                last = recent[0]
                o, h, l, c, v = last[1], last[2], last[3], last[4], last[5]
                if c > 0:
                    upper_wick = (h - c) / c * 100
                    if upper_wick > 10:
                        return {"ok": False, "reason": f"Upper wick terlalu besar: {upper_wick:.1f}%"}
                
                # Log semua candle untuk debug
                for i, c in enumerate(recent):
                    from datetime import datetime
                    t = datetime.fromtimestamp(c[0]).strftime("%H:%M")
                    o, h, l, cl, v = c[1], c[2], c[3], c[4], c[5]
                    chg = (cl-o)/o*100 if o > 0 else 0
                    color = "RED" if cl < o else "GRN"
                    logger.info(f"[OHLCV] idx{i} {t} vol=${v:.2f} chg={chg:+.1f}% {color}")
                
                # 2. Consecutive red candles (2 candle terbaru = idx0 & idx1)
                red_count = 0
                for candle in recent[:2]:
                    o2, c2 = candle[1], candle[4]
                    if o2 > 0 and c2 < o2:
                        red_count += 1
                if red_count >= 2:
                    return {"ok": False, "reason": f"{red_count} candle merah berturut"}
                
                # 3. Red candle + volume spike (Yenji pattern)
                for i in range(len(recent) - 1):
                    curr = recent[i]
                    prev = recent[i + 1]
                    is_red = curr[4] < curr[1]
                    prev_vol = prev[5]
                    curr_vol = curr[5]
                    if is_red and prev_vol > 0 and curr_vol > prev_vol * 3:
                        return {"ok": False, "reason": f"Red candle + volume spike {curr_vol/prev_vol:.1f}x (sell pressure tinggi)"}
                
                # 3. Volume declining
                vols = [c[5] for c in recent]
                if vols[-1] > 0 and vols[0] < vols[-1] * 0.3:  # Volume terbaru < 30% volume lama = declining
                    return {"ok": False, "reason": f"Volume turun drastis"}
                

                return {"ok": True, "reason": "OHLCV OK"}
                    
        except Exception as e:
            logger.warning(f"[Trader] get_ohlcv_analysis error: {e}")
            return {"ok": False, "reason": "OHLCV error - skip untuk keamanan"}

    async def get_token_balance(self, token_address: str) -> int:
        """Ambil saldo token (dalam units)"""
        try:
            key = self._next_helius_key()
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getTokenAccountsByOwner",
                "params": [
                    self.wallet_pubkey,
                    {"mint": token_address},
                    {"encoding": "jsonParsed"}
                ]
            }
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    if "result" in data:
                        accounts = data["result"]["value"]
                        if not accounts:
                            return 0
                        amount = accounts[0]["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"]
                        return int(amount)
                    error = data.get("error", {})
                    logger.error(f"[Trader] Get token balance error: {error}")
                    return 0
        except Exception as e:
            logger.error(f"[Trader] Get token balance error: {e}")
            return 0

    def _sign_transaction(self, tx_bytes: bytes) -> str:
        """Sign transaksi dengan keypair wallet"""
        try:
            logger.info(f"[Trader] Signing TX with keypair: {str(self._keypair.pubkey())}")
            tx = VersionedTransaction.from_bytes(tx_bytes)
            signed = VersionedTransaction(tx.message, [self._keypair])
            signed_b64 = base64.b64encode(bytes(signed)).decode("utf-8")
            logger.info(f"[Trader] TX signed successfully (size: {len(signed_b64)} bytes)")
            return signed_b64
        except Exception as e:
            logger.error(f"[Trader] Sign error: {e}")
            return ""

    async def _get_transaction_status(self, tx_hash: str) -> Optional[dict]:
        """Get transaction status from Helius."""
        key = self._next_helius_key()
        if not key:
            logger.error("[Trader] No Helius key available for transaction status")
            return None
        url = f"https://mainnet.helius-rpc.com/?api-key={key}"
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getSignatureStatuses",
            "params": [[tx_hash], {"searchTransactionHistory": True}]
        }
        async with aiohttp.ClientSession() as s:
            async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                data = await r.json()
                return data.get("result", {}).get("value", [None])[0]

    async def _get_transaction_details(self, tx_hash: str) -> Optional[dict]:
        """Get transaction details from Helius as fallback."""
        key = self._next_helius_key()
        if not key:
            logger.error("[Trader] No Helius key available for transaction details")
            return None
        url = f"https://mainnet.helius-rpc.com/?api-key={key}"
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTransaction",
            "params": [tx_hash, {"encoding": "jsonParsed", "commitment": "confirmed"}]
        }
        async with aiohttp.ClientSession() as s:
            async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                data = await r.json()
                return data.get("result")

    async def _confirm_transaction(self, tx_hash: str, max_attempts: int = 10, interval: float = 3.0) -> bool:
        """Confirm transaction status on Solana via Helius."""
        try:
            for attempt in range(max_attempts):
                status = await self._get_transaction_status(tx_hash)
                if status is not None:
                    err = status.get("err")
                    confirmation = status.get("confirmationStatus")
                    if err is not None:
                        logger.error(f"[Trader] TX {tx_hash} failed: {err}")
                        return False
                    if confirmation in ("confirmed", "finalized"):
                        logger.info(f"[Trader] TX {tx_hash} confirmed: {confirmation}")
                        return True
                    logger.info(f"[Trader] TX {tx_hash} status: {confirmation or 'unknown'}, retrying...")
                else:
                    logger.warning(f"[Trader] TX {tx_hash} status missing, retrying...")
                await asyncio.sleep(interval)

            logger.warning(f"[Trader] TX {tx_hash} not confirmed after {max_attempts} attempts, falling back to getTransaction")
            tx_info = await self._get_transaction_details(tx_hash)
            if tx_info is not None:
                meta = tx_info.get("meta")
                if meta is not None:
                    if meta.get("err") is None:
                        logger.info(f"[Trader] TX {tx_hash} found in getTransaction and appears successful")
                        return True
                    logger.error(f"[Trader] TX {tx_hash} getTransaction error: {meta.get('err')}")
                    return False
            logger.error(f"[Trader] TX {tx_hash} could not be confirmed after fallback")
            return False
        except Exception as e:
            logger.error(f"[Trader] Confirm TX exception: {e}")
            return False

    async def _send_via_jito(self, signed_b64: str) -> Optional[str]:
        """Kirim TX via Jito bundle dengan tip"""
        try:
            from solders.pubkey import Pubkey
            from solders.system_program import transfer, TransferParams
            from solders.message import MessageV0
            from solders.transaction import VersionedTransaction
            from solders.hash import Hash
            # Jito tip accounts (pilih salah satu)
            JITO_TIP = Pubkey.from_string("96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5")
            TIP_LAMPORTS = 10000  # 0.00001 SOL
            owner = self._keypair.pubkey()
            # Get blockhash
            key = self._next_helius_key()
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            async with aiohttp.ClientSession() as s:
                bh_payload = {"jsonrpc":"2.0","id":1,"method":"getLatestBlockhash","params":[{"commitment":"confirmed"}]}
                async with s.post(url, json=bh_payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    bh = await r.json()
                    blockhash = Hash.from_string(bh["result"]["value"]["blockhash"])
            # Buat tip TX
            tip_ix = transfer(TransferParams(from_pubkey=owner, to_pubkey=JITO_TIP, lamports=TIP_LAMPORTS))
            tip_msg = MessageV0.try_compile(owner, [tip_ix], [], blockhash)
            tip_tx = VersionedTransaction(tip_msg, [self._keypair])
            tip_b64 = base64.b64encode(bytes(tip_tx)).decode()
            # Kirim bundle: [main TX, tip TX]
            jito_url = "https://mainnet.block-engine.jito.wtf/api/v1/bundles"
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "sendBundle",
                "params": [[signed_b64, tip_b64]]
            }
            async with aiohttp.ClientSession() as s:
                async with s.post(jito_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    data = await r.json()
                    if "result" in data:
                        bundle_id = data["result"]
                        logger.info(f"[Jito] Bundle submitted: {bundle_id[:20]} | tip={TIP_LAMPORTS} lamports")
                        return bundle_id
                    logger.debug(f"[Jito] Error: {data.get('error')}")
                    return None
        except Exception as e:
            logger.debug(f"[Jito] Error: {e}")
            return None

    async def _send_to_rpc(self, session: aiohttp.ClientSession, url: str, payload: dict) -> Optional[str]:
        """Kirim TX ke satu RPC"""
        try:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                data = await r.json()
                if "result" in data:
                    return data["result"]
                return None
        except Exception as e:
            logger.debug(f"[Trader] RPC error: {e}")
            return None

    async def _send_transaction(self, signed_b64: str) -> Optional[str]:
        """Kirim TX ke multiple RPC sekaligus, lalu verifikasi konfirmasi on-chain"""
        rpcs = [
            f"https://mainnet.helius-rpc.com/?api-key={self._next_helius_key()}",
            f"https://mainnet.helius-rpc.com/?api-key={self._next_helius_key()}",
            config.RPC_URL,
        ]
        payload = {
            "jsonrpc": "2.0", "id": 1,
            "method": "sendTransaction",
            "params": [signed_b64, {
                "encoding": "base64",
                "skipPreflight": True,
                "maxRetries": 3,
                "preflightCommitment": "confirmed"
            }]
        }
        async with aiohttp.ClientSession() as s:
            results = await asyncio.gather(
                self._send_via_jito(signed_b64),
                *[self._send_to_rpc(s, url, payload) for url in rpcs],
                return_exceptions=True
            )
        tx_hash = None
        for r in results:
            if isinstance(r, str) and r:
                tx_hash = r
                break
        if not tx_hash:
            logger.error("[Trader] Semua RPC gagal submit TX")
            return None
        logger.info(f"[Trader] TX submitted: {tx_hash[:20]}, menunggu konfirmasi...")
        confirmed = await self._confirm_transaction(tx_hash)
        if confirmed:
            logger.info(f"[Trader] TX confirmed: {tx_hash[:20]}")
            return tx_hash
        logger.warning(f"[Trader] TX TIDAK confirmed (kemungkinan expired/dropped): {tx_hash[:20]}")
        return None

    async def _confirm_transaction(self, tx_hash: str, max_wait_seconds: int = 40, poll_interval: int = 2) -> bool:
        """Poll getSignatureStatuses sampai TX confirmed/finalized atau timeout"""
        url = f"https://mainnet.helius-rpc.com/?api-key={self._next_helius_key()}"
        payload = {
            "jsonrpc": "2.0", "id": 1,
            "method": "getSignatureStatuses",
            "params": [[tx_hash], {"searchTransactionHistory": True}]
        }
        elapsed = 0
        async with aiohttp.ClientSession() as s:
            while elapsed < max_wait_seconds:
                try:
                    async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                        data = await r.json()
                        value = data.get("result", {}).get("value", [None])[0]
                        if value:
                            if value.get("err"):
                                logger.warning(f"[Trader] TX error on-chain: {value['err']}")
                                return False
                            status = value.get("confirmationStatus")
                            if status in ("confirmed", "finalized"):
                                return True
                except Exception as e:
                    logger.warning(f"[Trader] Confirm check error: {e}")
                await asyncio.sleep(poll_interval)
                elapsed += poll_interval
        return False

    async def buy_token(self, token_address: str, amount_sol: float) -> Tuple[Optional[str], bool]:
        """Beli token via Pump.fun API - DISABLED, now using Jupiter"""
        logger.info(f"[Buy] Pump.fun DISABLED for {token_address[:8]}, using Jupiter instead")
        return None, False

    async def _close_token_account(self, token_address: str):
        """Close token account setelah sell untuk reclaim SOL"""
        try:
            from solders.pubkey import Pubkey
            from solders.instruction import Instruction, AccountMeta
            from solders.message import MessageV0
            from solders.transaction import VersionedTransaction
            from solders.hash import Hash
            TOKEN_PROGRAM = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
            owner = self._keypair.pubkey()
            key = self._next_helius_key()
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            # Ambil token account address dari chain
            async with aiohttp.ClientSession() as s:
                payload = {"jsonrpc":"2.0","id":1,"method":"getTokenAccountsByOwner",
                    "params":[str(owner),{"mint":token_address},{"encoding":"jsonParsed"}]}
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    accounts = data.get("result",{}).get("value",[])
                if not accounts:
                    return
                for acc in accounts:
                    amount = int(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                    if amount > 0:
                        continue  # Masih ada token, skip
                    token_acct = Pubkey.from_string(acc["pubkey"])
                    # Get blockhash
                    async with aiohttp.ClientSession() as s:
                        bh_payload = {"jsonrpc":"2.0","id":1,"method":"getLatestBlockhash","params":[{"commitment":"confirmed"}]}
                        async with s.post(url, json=bh_payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                            bh = await r.json()
                            blockhash = Hash.from_string(bh["result"]["value"]["blockhash"])
                    # CloseAccount instruction (opcode 9)
                    close_ix = Instruction(
                        program_id=TOKEN_PROGRAM,
                        accounts=[
                            AccountMeta(pubkey=token_acct, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=owner, is_signer=False, is_writable=True),
                            AccountMeta(pubkey=owner, is_signer=True, is_writable=False),
                        ],
                        data=bytes([9])
                    )
                    msg = MessageV0.try_compile(owner, [close_ix], [], blockhash)
                    tx = VersionedTransaction(msg, [self._keypair])
                    signed_b64 = base64.b64encode(bytes(tx)).decode()
                    tx_hash = await self._send_transaction(signed_b64)
                    if tx_hash:
                        logger.info(f"[Reclaim] ✅ {token_address[:8]} | TX: {tx_hash}")
                    else:
                        logger.warning(f"[Reclaim] Close gagal: {token_address[:8]}")
        except Exception as e:
            logger.error(f"[Reclaim] Error: {e}")

    async def sell_token_helius(self, token_address: str) -> Tuple[Optional[str], bool]:
        """Jual token via Jupiter quote + kirim TX via Jito + Helius RPC"""
        try:
            # Ambil balance token
            token_balance = None
            for attempt in range(3):
                token_balance = await self.get_token_balance(token_address)
                if token_balance and token_balance > 0:
                    break
                if attempt < 2:
                    await asyncio.sleep(2)
            
            if not token_balance or token_balance <= 0:
                logger.warning(f"[SellHelius] Balance 0 untuk {token_address[:8]}")
                return None, False

            logger.info(f"[SellHelius] Jupiter quote: {token_address[:8]} | {token_balance} units")
            
            worker_url = config.JUPITER_WORKER_URL
            async with aiohttp.ClientSession() as s:
                # Get quote dari Jupiter
                quote_url = (
                    f"{worker_url}/swap/v1/quote"
                    f"?inputMint={token_address}"
                    f"&outputMint={SOL_MINT}"
                    f"&amount={token_balance}"
                    f"&slippageBps={config.SELL_SLIPPAGE_BPS}"
                    f""
                )
                # Quote dengan retry
                quote = None
                for _q in range(3):
                    async with s.get(quote_url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                        if r.status == 200:
                            _data = await r.json()
                            if "error" not in _data:
                                quote = _data
                                break
                        logger.warning(f"[SellHelius] Quote attempt {_q+1} failed: HTTP {r.status}, retry...")
                        await asyncio.sleep(2)
                if not quote:
                    raise Exception("Quote gagal setelah 3x retry")

                # Swap payload TANPA prioritizationFee (minimal fee)
                swap_payload = {
                    "quoteResponse": quote,
                    "userPublicKey": self.wallet_pubkey,
                    "wrapAndUnwrapSol": True,
                    "dynamicComputeUnitLimit": True,
                        "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {"maxLamports": 100000, "priorityLevel": "high"}},
                }
                
                # Swap dengan retry cepat (2s/4s/6s) khusus transient error (429, dll)
                swap_data = None
                for _s in range(3):
                    async with s.post(
                        f"{worker_url}/swap/v1/swap",
                        json=swap_payload,
                        timeout=aiohttp.ClientTimeout(total=15)
                    ) as r:
                        if r.status == 200:
                            _sdata = await r.json()
                            if "error" not in _sdata:
                                swap_data = _sdata
                                break
                            logger.warning(f"[SellHelius] Swap attempt {_s+1} error: {_sdata['error']}, retry...")
                        else:
                            logger.warning(f"[SellHelius] Swap attempt {_s+1} failed: HTTP {r.status}, retry...")
                    await asyncio.sleep(2 * (_s + 1))
                if not swap_data:
                    raise Exception("Swap gagal setelah 3x retry")
                signed_tx = swap_data.get("swapTransaction", "")
                if not signed_tx:
                    raise Exception("No swapTransaction in response")

                # Decode dan re-sign TX
                import base64
                from solders.transaction import VersionedTransaction
                tx_bytes = base64.b64decode(signed_tx)
                tx = VersionedTransaction.from_bytes(tx_bytes)
                signed_tx_obj = VersionedTransaction(tx.message, [self._keypair])
                signed_b64 = base64.b64encode(bytes(signed_tx_obj)).decode()

                # Kirim via Jito + Helius RPC
                tx_hash = await self._send_transaction(signed_b64)
                
                if tx_hash:
                    logger.info(f"[SellHelius] ✅ {token_address[:8]} | TX: {tx_hash}")
                    return tx_hash, True
                
                logger.error(f"[SellHelius] Semua RPC gagal")
                return None, False

        except Exception as e:
            logger.error(f"[SellHelius] Error: {e}")
            return None, False

    async def sell_token_jupiter(self, token_address: str) -> Tuple[Optional[str], bool]:
        """Jual token via Jupiter (Cloudflare Worker relay)"""
        try:
            # Ambil saldo token (dengan retry jika gagal)
            token_balance = None
            for attempt in range(3):  # 3 kali retry
                token_balance = await self.get_token_balance(token_address)
                if token_balance and token_balance > 0:
                    break
                if attempt < 2:
                    logger.warning(f"[Sell] Balance attempt {attempt+1} gagal, retry...")
                    await asyncio.sleep(0.5)

            if not token_balance or token_balance <= 0:
                logger.error(f"[Sell] Saldo token tetap kosong setelah retry: {token_address[:8]}")
                return None, False

            logger.info(f"[Sell] Jupiter: {token_address[:8]} | {token_balance} units")

            worker_url = config.JUPITER_WORKER_URL

            async with aiohttp.ClientSession() as s:
                # Quote dengan retry
                async def get_sell_quote():
                    quote_url = (
                        f"{worker_url}/swap/v1/quote"
                        f"?inputMint={token_address}"
                        f"&outputMint={SOL_MINT}"
                        f"&amount={token_balance}"
                        f"&slippageBps={config.SELL_SLIPPAGE_BPS}"
                    )
                    async with s.get(quote_url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                        if r.status != 200:
                            raise Exception(f"Jupiter quote HTTP {r.status}")
                        quote = await r.json()
                        if "error" in quote:
                            raise Exception(f"Jupiter quote error: {quote['error']}")
                        return quote

                quote = await self._retry_with_backoff(get_sell_quote, max_retries=3, base_delay=1.0)

                # Swap dengan retry
                async def create_sell_swap():
                    swap_payload = {
                        "quoteResponse":            quote,
                        "userPublicKey":            self.wallet_pubkey,
                        "wrapAndUnwrapSol":         True,
                        "dynamicComputeUnitLimit":  True,
                        "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {"maxLamports": 100000, "priorityLevel": "high"}},
                        
                    }
                    async with s.post(
                        f"{worker_url}/swap/v1/swap",
                        json=swap_payload,
                        timeout=aiohttp.ClientTimeout(total=15)
                    ) as r:
                        if r.status != 200:
                            raise Exception(f"Jupiter swap HTTP {r.status}")
                        data = await r.json()
                        if "error" in data:
                            raise Exception(f"Jupiter swap error: {data['error']}")
                        tx_b64 = data.get("swapTransaction")
                        if not tx_b64:
                            raise Exception("No swap transaction returned")
                        return tx_b64

                tx_b64 = await self._retry_with_backoff(create_sell_swap, max_retries=3, base_delay=1.5)

            tx_bytes   = base64.b64decode(tx_b64)
            signed_b64 = self._sign_transaction(tx_bytes)
            if not signed_b64:
                return None, False

            tx_hash = await self._send_transaction(signed_b64)
            if tx_hash:
                logger.info(f"[Sell] ✅ Jupiter {token_address[:8]} | TX: {tx_hash}")
                # Loop cek balance tiap 3 detik max 5x
                for _check in range(5):
                    await asyncio.sleep(3)
                    _bal = await self.get_token_balance(token_address)
                    if isinstance(_bal, int) and _bal == 0:
                        logger.info(f"[Sell] ✅  Balance=0 confirmed: {token_address[:8]}")
                        await self._close_token_account(token_address)
                        return tx_hash, True
                # Verifikasi double check: sol_change>0 ATAU balance=0
                remaining, sol_chg = await asyncio.gather(
                    self.get_token_balance(token_address),
                    self.get_tx_sol_change(tx_hash),
                    return_exceptions=True
                )
                balance_ok = isinstance(remaining, int) and remaining == 0
                solchg_ok = isinstance(sol_chg, float) and sol_chg > 0.0
                if balance_ok or solchg_ok:
                    logger.info(f"[Sell] ✅  Confirmed: {token_address[:8]} | balance={remaining} sol={sol_chg}")
                    logger.info(f"[Reclaim] Mencoba close account: {token_address[:8]}")
                    await self._close_token_account(token_address)
                    return tx_hash, True
                else:
                    logger.warning(f"[Sell] Not confirmed: {token_address[:8]} | balance={remaining} sol={sol_chg}")
                    return None, False

            return None, False

        except Exception as e:
            logger.error(f"[Sell] Jupiter error: {e}")
            return None, False

    async def _validate_token_tradable(self, token_address: str) -> bool:
        """Validasi apakah token bisa diperdagangkan di Jupiter"""
        try:
            worker_url = config.JUPITER_WORKER_URL
            # Test dengan amount kecil (0.001 SOL)
            test_amount = 1000000  # 0.001 SOL in lamports

            async with aiohttp.ClientSession() as s:
                quote_url = (
                    f"{worker_url}/swap/v1/quote"
                    f"?inputMint={SOL_MINT}"
                    f"&outputMint={token_address}"
                    f"&amount={test_amount}"
                    f"&slippageBps={config.SELL_SLIPPAGE_BPS}"
                )
                async with s.get(quote_url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status == 200:
                        quote = await r.json()
                        if "error" in quote:
                            error_code = quote["error"].get("errorCode", "")
                            if error_code == "TOKEN_NOT_TRADABLE":
                                logger.warning(f"[Validation] Token {token_address[:8]} not tradable on Jupiter")
                                return False
                            else:
                                logger.warning(f"[Validation] Jupiter quote error for {token_address[:8]}: {quote['error']}")
                                return False
                        # Check if we got a valid quote
                        if "outAmount" in quote and quote.get("outAmount", "0") != "0":
                            logger.info(f"[Validation] ✅ Token {token_address[:8]} is tradable on Jupiter")
                            return True
                        else:
                            logger.warning(f"[Validation] Token {token_address[:8]} returned zero output amount")
                            return False
                    else:
                        logger.warning(f"[Validation] HTTP {r.status} for token {token_address[:8]}")
                        return False
        except Exception as e:
            logger.warning(f"[Validation] Error validating token {token_address[:8]}: {e}")
            return False

    async def _retry_with_backoff(self, func, *args, max_retries=3, base_delay=1.0, **kwargs):
        """Retry function dengan exponential backoff"""
        for attempt in range(max_retries):
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                if attempt == max_retries - 1:  # Last attempt
                    raise e

                delay = base_delay * (2 ** attempt)  # Exponential backoff
                logger.warning(f"[Retry] Attempt {attempt + 1} failed: {e}. Retrying in {delay:.1f}s...")
                await asyncio.sleep(delay)

        return None  # Should not reach here


    async def simulate_sell(self, mint_address: str, token_amount: int) -> tuple[bool, str]:
        """
        Simulasi sell token via Jupiter sebelum actual buy.
        Return: (success, reason)
        """
        try:
            key = self._next_helius_key()
            worker_url = config.JUPITER_WORKER_URL
            SOL_MINT = "So11111111111111111111111111111111111111112"
            
            async with aiohttp.ClientSession() as s:
                # Get quote: token → SOL
                quote_url = (
                    f"{worker_url}/swap/v1/quote"
                    f"?inputMint={mint_address}"
                    f"&outputMint={SOL_MINT}"
                    f"&amount={token_amount}"
                    f"&slippageBps=5000"
                )
                async with s.get(quote_url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status != 200:
                        return False, f"Quote HTTP {r.status}"
                    quote = await r.json()
                    if "error" in quote:
                        return False, f"Quote error: {quote['error']}"
                    
                    out_lamports = int(quote.get("outAmount", 0))
                    if out_lamports < 1000:  # < 0.000001 SOL output
                        return False, f"Output terlalu kecil: {out_lamports} lamports"
                
                # Build swap transaction
                swap_payload = {
                    "quoteResponse"           : quote,
                    "userPublicKey"           : self.wallet_pubkey,
                    "wrapAndUnwrapSol"        : True,
                    "dynamicComputeUnitLimit" : True,
                    "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {"maxLamports": 10000, "priorityLevel": "low"}},
                }
                async with s.post(
                    f"{worker_url}/swap/v1/swap",
                    json=swap_payload,
                    timeout=aiohttp.ClientTimeout(total=8)
                ) as r:
                    if r.status != 200:
                        return False, f"Swap build HTTP {r.status}"
                    data = await r.json()
                    if "error" in data:
                        return False, f"Swap build error: {data['error']}"
                    tx_b64 = data.get("swapTransaction")
                    if not tx_b64:
                        return False, "No swap transaction returned"
                
                # Simulate via Helius RPC
                rpc_url = f"https://mainnet.helius-rpc.com/?api-key={key}"
                async with s.post(rpc_url, json={
                    "jsonrpc": "2.0", "id": 1,
                    "method": "simulateTransaction",
                    "params": [tx_b64, {
                        "encoding"              : "base64",
                        "sigVerify"             : False,
                        "replaceRecentBlockhash": True,
                        "commitment"            : "processed",
                    }]
                }, timeout=aiohttp.ClientTimeout(total=8)) as r:
                    sim_data = await r.json()
                    result = sim_data.get("result", {}).get("value", {})
                    err = result.get("err")
                    if err:
                        return False, f"Simulasi gagal: {err}"
                    
                    logs = result.get("logs", [])
                    # Cek apakah ada error di logs
                    for log in logs:
                        if "failed" in log.lower() or "error" in log.lower():
                            return False, f"Simulasi log error: {log[:80]}"
                    
                    return True, "Simulasi sell berhasil"
                    
        except asyncio.TimeoutError:
            return False, "Timeout saat simulasi sell"
        except Exception as e:
            return False, f"Error simulasi: {e}"

    async def buy_token_jupiter(self, token_address: str, amount_sol: float) -> Tuple[Optional[str], bool]:
        """Beli token via Jupiter dengan validasi dan retry mechanism"""
        try:
            # Step 1: Validasi token tradable
            logger.info(f"[Buy] Validating token tradability: {token_address[:8]}")
            is_tradable = await self._validate_token_tradable(token_address)
            if not is_tradable:
                logger.error(f"[Buy] Token {token_address[:8]} is not tradable on Jupiter")
                return None, False

            amount_lamports = int(amount_sol * 1_000_000_000)  # SOL to lamports
            logger.info(f"[Buy] Jupiter: {token_address[:8]} | {amount_sol} SOL")

            worker_url = config.JUPITER_WORKER_URL

            async with aiohttp.ClientSession() as s:
                # Step 2: Get quote dengan retry
                async def get_quote():
                    quote_url = (
                        f"{worker_url}/swap/v1/quote"
                        f"?inputMint={SOL_MINT}"
                        f"&outputMint={token_address}"
                        f"&amount={amount_lamports}"
                        f"&slippageBps={config.SELL_SLIPPAGE_BPS}"  # 10% slippage"
                    )
                    async with s.get(quote_url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                        if r.status != 200:
                            raise Exception(f"Jupiter quote HTTP {r.status}")
                        quote = await r.json()
                        if "error" in quote:
                            raise Exception(f"Jupiter quote error: {quote['error']}")
                        return quote

                quote = await self._retry_with_backoff(get_quote, max_retries=3, base_delay=1.0)

                # Step 3: Create swap transaction dengan retry
                async def create_swap():
                    swap_payload = {
                        "quoteResponse":            quote,
                        "userPublicKey":            self.wallet_pubkey,
                        "wrapAndUnwrapSol":         True,
                        "dynamicComputeUnitLimit":  True,
                        "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {"maxLamports": 100000, "priorityLevel": "high"}},
                        
                    }
                    async with s.post(
                        f"{worker_url}/swap/v1/swap",
                        json=swap_payload,
                        timeout=aiohttp.ClientTimeout(total=15)
                    ) as r:
                        if r.status != 200:
                            raise Exception(f"Jupiter swap HTTP {r.status}")
                        data = await r.json()
                        if "error" in data:
                            raise Exception(f"Jupiter swap error: {data['error']}")
                        tx_b64 = data.get("swapTransaction")
                        if not tx_b64:
                            raise Exception("No swap transaction returned")
                        return tx_b64

                tx_b64 = await self._retry_with_backoff(create_swap, max_retries=3, base_delay=1.5)

            tx_bytes   = base64.b64decode(tx_b64)
            signed_b64 = self._sign_transaction(tx_bytes)
            if not signed_b64:
                return None, False

            # Kirim via Jito + Helius RPC
            tx_hash = await self._send_transaction(signed_b64)
            if tx_hash:
                logger.info(f"[Buy] ✅ Jupiter {token_address[:8]} | {amount_sol} SOL | TX: {tx_hash}")
                return tx_hash, True

            return None, False

        except Exception as e:
            logger.error(f"[Buy] Jupiter error: {e}")
            return None, False

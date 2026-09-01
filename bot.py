"""
bot.py — Main bot: scan DexScreener, filter, safety check, buy, monitor, sell
"""
import asyncio
import logging
import time
import json
import os
from dataclasses import dataclass, field
from typing import Dict, Optional
from enum import Enum

import config
from scanner import DexScreenerScanner, TokenData
from boost_scanner import BoostScanner
from graduate_scanner import GraduateScanner
from bonding_scanner import BondingScanner
from trader import Trader
from safety import SafetyChecker
from notifier import Notifier

# Setup logging
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(config.LOG_FILE),
    ]
)

# Setup rekap logger
rekap_handler = logging.FileHandler("rekap.log")
rekap_handler.setLevel(logging.INFO)
logging.getLogger("rekap").addHandler(rekap_handler)
logging.getLogger("rekap").setLevel(logging.INFO)
logging.getLogger("rekap").propagate = False

logger = logging.getLogger(__name__)


class ExitReason(Enum):
    TIMER       = "Timer Habis"
    STOP_LOSS   = "Stop Loss"
    SELL_PRESSURE = "Sell Pressure"
    TAKE_PROFIT   = "Take Profit"
    TOKEN_DEAD  = "Token Mati"
    MANUAL      = "Manual"


@dataclass
class TradeRecord:
    token_address: str
    token_name:    str
    entry_price:   float
    entry_sol:     float
    entry_usd:     float
    entry_time:    float
    buy_tx:        str
    slot:          int
    status:        str       = "ACTIVE"
    exit_price:    float     = 0.0
    sell_tx:       str       = ""
    exit_reason:   str       = ""
    pnl_pct:       float     = 0.0
    pnl_usd:       float     = 0.0
    sol_before:     float     = 0.0
    creator_address: str       = ""
    pair_address:   str       = ""
    is_boost:       bool      = False
    duration_min:   int       = 5


class SniperBot:
    def __init__(self):
        self.scanner  = DexScreenerScanner()
        self.boost_scanner = BoostScanner()
        self.grad_scanner   = GraduateScanner()
        self.bonding_scanner = BondingScanner()
        self.trader   = Trader()
        self.safety   = SafetyChecker()
        self.notifier = Notifier()

        self.active_trades: Dict[str, TradeRecord] = {}
        self.boost_trades: Dict[str, TradeRecord] = {}
        self.profited_tokens: Dict[str, float] = {}  # token_address: timestamp trade (semua trade)
        self._cooldown_file = '/home/ubuntu/sniper_v2/cooldown.json'
        self._load_cooldown()
        self._sell_locks: Dict[str, bool] = {}  # addr: sedang_sell
        self.pending_addrs: set = set()  # Token yang sedang diproses
        self.paused = False

        self._stats = {
            "scanned":  0,
            "filtered": 0,
            "bought":   0,
            "sold":     0,
            "pnl_usd":  0.0,
        }
        self._start_time = time.time()
        self._virtual_balance_sol = 100.0 / 73.0  # Reset fresh  # Virtual $20 untuk dry run
        self._trade_stats = {"win": 0, "loss": 0, "pnl_usd": 0.0, "pnl_sol": 0.0}
        self._ws_prices: Dict[str, dict] = {}  # token_address: {value, last_update}
        self._sol_before_trade = 0.0
        self._stats_interval = 1800  # 30 menit
        self._last_stats_send = time.time()

        self._positions_file = "/home/ubuntu/sniper_v2/positions.json"
        self._load_positions()

    # ─── Positions Persistence ────────────────────────────────────────────

    def _load_positions(self):
        if os.path.exists(self._positions_file):
            try:
                with open(self._positions_file) as f:
                    data = json.load(f)
                for addr, d in data.items():
                    rec = TradeRecord(**d)
                    elapsed = time.time() - rec.entry_time
                    # Hanya load kalau trade masih dalam durasi timer
                    if elapsed < rec.duration_min * 60:
                        self.active_trades[addr] = rec
                        # Tambah ke seen_tokens scanner agar tidak double buy
                        if hasattr(self.scanner, "_seen_tokens"):
                            self.scanner._seen_tokens.add(addr)
                        if hasattr(self.boost_scanner, "_seen_tokens"):
                            self.boost_scanner._seen_tokens[addr] = time.time()
                        logger.info(f"[Bot] Recovered: {rec.token_name} | elapsed={elapsed:.0f}s")
                    else:
                        logger.info(f"[Bot] Skip posisi lama: {rec.token_name} | elapsed={elapsed:.0f}s")
                # Reset file dengan posisi yang valid saja
                self._save_positions()
            except Exception as e:
                logger.warning(f"[Bot] Load positions error: {e}")

    def _load_cooldown(self):
        """Load cooldown dari file"""
        import json, os
        if os.path.exists(self._cooldown_file):
            try:
                with open(self._cooldown_file) as f:
                    data = json.load(f)
                # Hanya load yang masih dalam 24 jam
                now = time.time()
                self.profited_tokens = {k: v for k, v in data.items() if now - v < 86400}
                logger.info(f"[Bot] Loaded {len(self.profited_tokens)} cooldown entries")
            except Exception as e:
                logger.warning(f"[Bot] Cooldown load error: {e}")

    def _save_cooldown(self):
        """Save cooldown ke file"""
        import json
        try:
            with open(self._cooldown_file, 'w') as f:
                json.dump(self.profited_tokens, f)
        except Exception as e:
            logger.warning(f"[Bot] Cooldown save error: {e}")

    async def _check_expired_positions(self):
        """Check dan exit posisi yang sudah expired saat load"""
        expired = []
        for addr, rec in list(self.active_trades.items()):
            elapsed = time.time() - rec.entry_time
            if elapsed >= rec.duration_min * 60:
                expired.append((addr, rec))
        for addr, rec in expired:
            logger.info(f"[Bot] Force exit expired position: {rec.token_name}")
            # Ambil harga dari WS price (paling akurat, sudah realtime)
            # WS price disimpan di active_trades record
            current_price = rec.entry_price
            
            # Coba ambil dari WS price stream yang aktif
            ws_data = self._ws_prices.get(rec.token_address)
            if ws_data and ws_data.get("last_update", 0) > 0:
                current_price = ws_data.get("value", rec.entry_price)
                logger.info(f"[Bot] Timer exit {rec.token_name}: pakai WS price")
            else:
                # Fallback: DexScreener
                try:
                    async with __import__("aiohttp").ClientSession() as s:
                        url = f"https://api.dexscreener.com/latest/dex/tokens/{rec.token_address}"
                        async with s.get(url, timeout=__import__("aiohttp").ClientTimeout(total=5)) as r:
                            if r.status == 200:
                                data = await r.json()
                                pairs = [p for p in (data.get("pairs") or []) if p.get("chainId") == "solana"]
                                if pairs:
                                    best = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
                                    fetched = float(best.get("priceUsd") or 0)
                                    if fetched > 0:
                                        current_price = fetched
                                        logger.info(f"[Bot] Timer exit {rec.token_name}: pakai DexScreener price")
                except Exception as _e:
                    logger.warning(f"[Bot] Timer exit price fetch error: {_e}")
            
            pnl_pct = ((current_price - rec.entry_price) / rec.entry_price * 100) if rec.entry_price > 0 else 0.0
            logger.info(f"[Bot] Timer exit {rec.token_name}: entry={rec.entry_price:.8f} current={current_price:.8f} pnl={pnl_pct:+.2f}%")
            await self._exit_position(rec, current_price, pnl_pct, ExitReason.TIMER)

    def _resume_positions(self):
        """Resume monitoring untuk posisi aktif yang masih belum expired"""
        for rec in list(self.active_trades.values()):
            elapsed = time.time() - rec.entry_time
            if elapsed < rec.duration_min * 60:
                asyncio.create_task(self._monitor_position(rec))

    def _save_positions(self):
        try:
            data = {addr: vars(rec) for addr, rec in self.active_trades.items()}
            with open(self._positions_file, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"[Bot] Save positions error: {e}")

    def _remove_position(self, address: str):
        self.active_trades.pop(address, None)
        self.boost_trades.pop(address, None)
        self._save_positions()

    # ─── Stats & Commands ─────────────────────────────────────────────────

    async def cmd_status(self):
        uptime = (time.time() - self._start_time) / 60
        mode   = "🧪 DRY RUN" if config.DRY_RUN else "🔴 LIVE"
        text = (
            f"📊 <b>Status Bot Sniper v2</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚙️ Mode: {mode}\n"
            f"⏱️ Uptime: {uptime:.0f} menit\n"
            f"🔍 Discan: {self.scanner._scan_count}\n"
            f"✅ Lolos scan awal: {self._stats['scanned']}\n"
            f"🛡️ Lolos safety+candle: {self._stats['filtered']}\n"
            f"🟢 Buy: {self._stats['bought']}\n"
            f"🔴 Sell: {self._stats['sold']}\n"
            f"💰 PnL: ${self._stats['pnl_usd']:+.2f}\n"
            f"🎯 Posisi aktif: {len(self.active_trades)}/{config.MAX_CONCURRENT}\n"
            f"{'⏸️ PAUSED' if self.paused else '▶️ RUNNING'}"
        )
        await self.notifier.send(text)

    async def cmd_trades(self):
        if not self.active_trades:
            await self.notifier.send("📭 Tidak ada posisi aktif")
            return
        sol_price = await self.trader.get_sol_price_usd()
        text = "🗂️ <b>Trade Aktif</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        for addr, rec in self.active_trades.items():
            elapsed = (time.time() - rec.entry_time) / 60
            # Ambil harga terkini dari WS atau entry price
            ws_data = self._ws_prices.get(addr)
            current_price = ws_data.get("value", rec.entry_price) if ws_data else rec.entry_price
            pnl_pct = ((current_price - rec.entry_price) / rec.entry_price * 100) if rec.entry_price > 0 else 0
            pnl_usd = rec.entry_usd * (pnl_pct / 100)
            pnl_icon = "🟢" if pnl_pct >= 0 else "🔴"
            timer = rec.duration_min
            remaining = max(0, timer - elapsed)
            text += (
                f"🪙 {rec.token_name} | Slot {rec.slot}\n"
                f"   Entry: {rec.entry_sol:.4f} SOL (≈${rec.entry_usd:.2f})\n"
                f"   {pnl_icon} PnL: {pnl_pct:+.2f}% (≈${pnl_usd:+.2f})\n"
                f"   ⏱️ {elapsed:.1f}m / {timer}m | sisa {remaining:.1f}m\n"
            )
        await self.notifier.send(text)

    async def cmd_rekap(self):
        sol_price = await self.trader.get_sol_price_usd()
        if config.DRY_RUN:
            balance = self._virtual_balance_sol
            balance_label = "💰 Virtual Balance (DRY RUN)"
        else:
            balance = await self.trader.get_sol_balance()
            balance_label = "💰 Saldo Wallet"
        
        stats = self._trade_stats
        total = stats["win"] + stats["loss"]
        wr = stats["win"] / total * 100 if total > 0 else 0
        
        pnl_icon = "🟢" if stats["pnl_usd"] >= 0 else "🔴"
        
        text = (
            f"📊 <b>Rekap Trading</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🟢 Win  : {stats['win']} trade\n"
            f"🔴 Loss : {stats['loss']} trade\n"
            f"📈 WR   : {wr:.1f}%\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{pnl_icon} PnL SOL: {stats['pnl_sol']:+.4f} SOL\n"
            f"{pnl_icon} PnL USD: ${stats['pnl_usd']:+.2f}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{balance_label}\n"
            f"💵 {balance:.4f} SOL (≈${balance*sol_price:.2f})\n"
            f"📊 Start : $100.00 | Now: ${balance*sol_price:.2f}\n"
            f"📈 Return: {((balance*sol_price - 100) / 100 * 100):+.1f}%"
        )
        await self.notifier.send(text)

    async def cmd_balance(self):
        sol_price = await self.trader.get_sol_price_usd()
        if config.DRY_RUN:
            balance = self._virtual_balance_sol
            active_sol = sum(rec.entry_sol for rec in self.active_trades.values())
            available_sol = balance - active_sol
            await self.notifier.send(
                f"💰 <b>Virtual Balance (DRY RUN)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"💵 Total  : {balance:.4f} SOL (≈${balance*sol_price:.2f})\n"
                f"📊 Posisi : {active_sol:.4f} SOL (≈${active_sol*sol_price:.2f})\n"
                f"💧 Liquid : {available_sol:.4f} SOL (≈${available_sol*sol_price:.2f})\n"
                f"📈 Return : {((balance*sol_price - 100) / 100 * 100):+.1f}% dari $100"
            )
        else:
            balance = await self.trader.get_sol_balance()
            usd = balance * sol_price
            await self.notifier.send(
                f"💰 <b>Saldo Wallet</b>\n"
                f"SOL: {balance:.4f} SOL\n"
                f"USD: ≈${usd:.2f}"
            )

    # ─── Token Processing ─────────────────────────────────────────────────

    async def _on_token(self, token: TokenData):
        """Callback dari scanner saat ada token yang lolos filter dasar"""
        self._stats["scanned"] += 1

        if self.paused:
            return

        if token.address in self.pending_addrs:
            return
        if token.address in self.active_trades:
            return
        if token.address in self._sell_locks:
            return
        if len(self.active_trades) >= config.MAX_CONCURRENT:
            return

        # Blacklist check
        if token.address in config.BLACKLIST_ADDRS:
            return
        name_lower = token.name.lower()
        for bl in config.BLACKLIST_NAMES:
            if bl.lower() in name_lower:
                return

        self.pending_addrs.add(token.address)
        try:
            await self._process_token(token)
        finally:
            self.pending_addrs.discard(token.address)

    async def _on_bonding_token(self, token_info: dict):
        """Callback untuk token baru di bonding curve - entry langsung via Jupiter"""
        name = token_info.get("name", "?")
        mint = token_info.get("mint", "")
        creator = token_info.get("creator", "")
        market_cap_sol = token_info.get("market_cap_sol", 0)
        
        logger.info(f"[Bot] 🌱 Bonding token: {name} | mcap={market_cap_sol:.0f} SOL")
        
        # Check cooldown dan slot
        if mint in self.profited_tokens:
            return
        if len(self.active_trades) >= config.MAX_CONCURRENT:
            return
        if mint in self.pending_addrs:
            return
        
        self.pending_addrs.add(mint)
        try:
            # Funding check creator
            if creator:
                fund_check = await self.safety.check_funding_source(creator, config.HELIUS_API_KEYS)
                if not fund_check["ok"]:
                    logger.info(f"[Bot] {name} DITOLAK bonding funding: {fund_check['reason']}")
                    return
            
            # Bonding curve: Jupiter sudah bisa route, langsung build TokenData
            import time as _time
            from scanner import TokenData
            
            sol_price = await self.trader.get_sol_price_usd()
            mcap_usd = market_cap_sol * sol_price
            
            # Fetch actual price dari Jupiter (1 SOL → token)
            actual_price_usd = 0.0
            try:
                worker = config.JUPITER_WORKER_URL
                async with __import__("aiohttp").ClientSession() as _s:
                    _url = (f"{worker}/swap/v1/quote"
                            f"?inputMint=So11111111111111111111111111111111111111112"
                            f"&outputMint={mint}&amount=1000000000&slippageBps=3000")
                    async with _s.get(_url, timeout=__import__("aiohttp").ClientTimeout(total=5)) as _r:
                        if _r.status == 200:
                            _d = await _r.json()
                            out_amount = int(_d.get("outAmount", 0))
                            if out_amount > 0:
                                # 1 SOL in lamports = 1_000_000_000
                                # price per token = (1 SOL in USD) / out_amount
                                actual_price_usd = sol_price / out_amount
                                logger.info(f"[Bot] {name} Jupiter price: 1 SOL → {out_amount:,} tokens | price=${actual_price_usd:.12f}")
            except:
                actual_price_usd = mcap_usd / 1_000_000_000
            
            if actual_price_usd == 0:
                actual_price_usd = mcap_usd / 1_000_000_000
            
            logger.info(f"[Bot] {name} bonding entry! mcap={market_cap_sol:.0f} SOL price=${actual_price_usd:.8f}")
            
            token_data = {
                "baseToken": {"address": mint, "name": name, "symbol": token_info.get("symbol","?")},
                "pairAddress": "",
                "dexId": "pumpfun",
                "priceUsd": str(actual_price_usd),  # Actual price dari Jupiter
                "priceChange": {"m5": 0, "h1": 0},
                "volume": {"m5": 0},
                "txns": {"m5": {"buys": 10, "sells": 0}},
                "liquidity": {"usd": mcap_usd},
                "marketCap": mcap_usd,
                "fdv": mcap_usd,
                "pairCreatedAt": int(_time.time() * 1000),
                "info": {},
            }
            token = TokenData(token_data)
            token.is_boost = False
            token.use_boost_safety = False
            token.skip_delay = True
            
            await self._process_token(token)
        except Exception as e:
            logger.error(f"[Bot] {name} bonding error: {e}")
        finally:
            self.pending_addrs.discard(mint)


    async def _on_grad_token(self, token):
        """Callback untuk token yang baru graduate dari PumpFun"""
        logger.info(f"[Bot] 🎓 Graduate token: {token.name} | liq=${token.liquidity_usd:,.0f}")
        # Pakai pipeline normal (dengan semua filter safety)
        token.is_boost = False
        token.use_boost_safety = False
        await self._process_token(token)

    async def _on_boost_token(self, token: TokenData):
        """Callback untuk token dari boost scanner"""
        original_duration = config.TRADE_DURATION_MIN
        config.TRADE_DURATION_MIN = config.BOOST_TRADE_DURATION_MIN
        token.is_boost = getattr(token, "is_boost", True)
        token.use_boost_safety = True  # Flag pakai boost safety
        await self._process_token(token)
        config.TRADE_DURATION_MIN = original_duration

    async def _process_token(self, token: TokenData):
        """Pipeline: safety check → buy → monitor"""
        logger.info(
            f"[Bot] Processing: {token.name} | "
            f"chg5m={token.price_chg_5m:+.1f}% | "
            f"buys={token.txns_5m_buys} | "
            f"age={token.age_sec:.0f}s"
        )

        # Validasi harga token > 0
        if token.price_usd <= 0:
            logger.warning(f"[Bot] {token.name} price_usd = 0, mencoba dari Jupiter...")
            jup_price = await self.trader.get_token_price_usd_jupiter(token.address)
            if jup_price and jup_price > 0:
                token.price_usd = jup_price
                logger.info(f"[Bot] {token.name} price dari Jupiter: ${jup_price:.12f}")
            else:
                logger.warning(f"[Bot] {token.name} SKIP - tidak bisa mendapatkan harga valid")
                return

        # Safety check + candle pattern check (berlaku di semua mode)
        try:
            is_boost_tok = getattr(token, "use_boost_safety", False)
            safety_coro = (self.safety.run_boost(token.address) if is_boost_tok
                           else self.safety.run(token.address))
            safety = await safety_coro
            # Candle filter DISABLED - terlalu spesifik, bottleneck signal

            # Filter: funding source check (ganti dev wallet age)
            if safety.creator_address:
                fund_check = await self.safety.check_funding_source(
                    safety.creator_address, config.HELIUS_API_KEYS
                )
                if not fund_check["ok"]:
                    logger.info(f"[Bot] {token.name} DITOLAK funding: {fund_check['reason']}")
                    return
                logger.info(f"[Bot] {token.name} Funding OK: {fund_check['reason']}")

            # Filter tambahan: price spike check (dari candle data)

        except Exception as e:
            logger.warning(f"[Bot] Safety error {token.name}: {e}")
            return

        # Cek cooldown token (24 jam setelah trade apapun - profit maupun loss)
        # Berlaku untuk SEMUA pipeline (normal & boost)
        # import time - sudah di top level
        profit_time = self.profited_tokens.get(token.address)
        if profit_time and time.time() - profit_time < 86400:
            remaining = int((86400 - (time.time() - profit_time)) / 3600)
            logger.info(f"[Bot] {token.name} SKIP - cooldown {remaining}j setelah trade (boost={getattr(token, 'is_boost', False)})")
            return
        self._stats["filtered"] += 1

        # Cek slot
        is_boost = getattr(token, "is_boost", False)
        max_slots = config.BOOST_MAX_CONCURRENT if is_boost else config.NORMAL_MAX_CONCURRENT
        current = len(self.boost_trades) if is_boost else len(self.active_trades) - len(self.boost_trades)
        if current >= max_slots:
            slot_type = "boost" if is_boost else "normal"
            logger.info(f"[Bot] {token.name} SKIP - slot {slot_type} penuh ({current}/{max_slots})")
            return

        slot = len(self.active_trades) + 1
        sol_price = await self.trader.get_sol_price_usd()
        # Dry run pakai virtual balance untuk simulasi realistis
        if config.DRY_RUN:
            sol_balance = self._virtual_balance_sol
        else:
            sol_balance = await self.trader.get_sol_balance()
        entry_sol = sol_balance * 0.1  # 10% modal per trade
        max_entry_from_liquidity = (token.liquidity_usd * 0.01) / sol_price
        entry_sol = min(entry_sol, max_entry_from_liquidity)
        entry_usd = entry_sol * sol_price

        # BUY via Jupiter
        # Pre-entry delay: tunggu 60 detik, cek harga masih valid
        # Skip untuk bonding curve (sudah verify Jupiter sebelumnya)
        if getattr(token, 'skip_delay', False):
            logger.info(f"[Bot] {token.name} skip pre-entry delay (bonding pipeline)")
        else:
            entry_price_check = token.price_usd
            logger.info(f"[Bot] {token.name} pre-entry delay 60s | price={entry_price_check:.8f}")
            await asyncio.sleep(60)
        
        # Re-check harga setelah delay
        try:
            async with __import__("aiohttp").ClientSession() as _s:
                async with _s.get(
                    f"https://api.dexscreener.com/latest/dex/tokens/{token.address}",
                    timeout=__import__("aiohttp").ClientTimeout(total=5)
                ) as _r:
                    _d = await _r.json()
                    _pairs = [p for p in (_d.get("pairs") or []) if p.get("chainId") == "solana"]
                    if _pairs:
                        _p = max(_pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
                        current_price = float(_p.get("priceUsd") or 0)
                        if current_price > 0:
                            price_change = (current_price - entry_price_check) / entry_price_check * 100
                            if price_change < -15:
                                logger.warning(f"[Bot] {token.name} SKIP - harga dump {price_change:.1f}% selama delay")
                                return
                            if price_change > 20:
                                logger.warning(f"[Bot] {token.name} SKIP - harga sudah pump {price_change:.1f}% selama delay")
                                return
                            logger.info(f"[Bot] {token.name} price check OK setelah delay: {price_change:+.1f}%")
        except Exception as _e:
            logger.warning(f"[Bot] {token.name} price recheck error: {_e} - lanjut")
        
        if config.DRY_RUN:
            tx_hash  = f"DRY_BUY_{token.address[:8]}_{int(time.time())}"
            buy_ok   = True
            buy_price = token.price_usd
            # Kurangi virtual balance saat buy
            self._virtual_balance_sol -= entry_sol
            logger.info(f"[DryRun] Virtual balance: {self._virtual_balance_sol:.4f} SOL (${self._virtual_balance_sol*sol_price:.2f}) setelah buy {token.name}")
        else:
            # Jupiter only: ambil harga dari Jupiter (primary source)
            # Kalau token bonding curve sudah punya price, skip re-fetch
            if token.price_usd and token.price_usd > 0:
                jupiter_price = token.price_usd
                logger.info(f"[Bot] {token.name} pakai cached price: ${jupiter_price:.12f}")
            else:
                jupiter_price = await self.trader.get_token_price_usd_jupiter(token.address)
                if not jupiter_price or jupiter_price <= 0:
                    logger.warning(f"[Bot] {token.name} SKIP - Jupiter tidak memberikan harga")
                    return
                token.price_usd = jupiter_price
                logger.info(f"[Bot] {token.name} harga dari Jupiter: ${jupiter_price:.12f}")

            # Validasi pair_address masih aktif (ada tx recent dalam 60 detik)
            if token.pair_address and not config.DRY_RUN:
                try:
                    # import time as _t - sudah di top level
                    key = self.trader._next_helius_key()
                    rpc_url = f"https://mainnet.helius-rpc.com/?api-key={key}"
                    async with __import__("aiohttp").ClientSession() as _s:
                        async with _s.post(rpc_url, json={
                            "jsonrpc": "2.0", "id": 1,
                            "method": "getSignaturesForAddress",
                            "params": [token.pair_address, {"limit": 5}]
                        }, timeout=__import__("aiohttp").ClientTimeout(total=4)) as _r:
                            _data = await _r.json()
                            _sigs = _data.get("result", [])
                            if not _sigs:
                                logger.warning(f"[Bot] {token.name} SKIP - pair tidak ada transaksi sama sekali")
                                return
                            latest_ts = _sigs[0].get("blockTime", 0)
                            age_sec = time.time() - latest_ts
                            if age_sec > 120:  # Pair sepi > 2 menit
                                return
                            logger.info(f"[Bot] {token.name} pair OK: tx terakhir {age_sec:.0f}s lalu ✅")
                except Exception as _e:
                    logger.warning(f"[Bot] {token.name} pair validation error: {_e} - lanjut")
            
            # ================= PERBAIKAN: Simulate sell dengan entry size + fallback =================
            await asyncio.sleep(0.3)  # delay untuk mengurangi rate limit
            
            # Simulate sell sebelum buy - empirical proof token bisa dijual
            try:
                sol_price = await self.trader.get_sol_price_usd()
                token_price = token.price_usd
                
                # Hitung token amount berdasarkan entry size (entry_sol sudah dihitung)
                if token_price > 0 and entry_sol > 0:
                    sim_usd = entry_sol * sol_price
                    sim_token_units = int((sim_usd / token_price) * 1_000_000)
                    # Batasi agar tidak terlalu besar (max 1e12 units) untuk menghindari HTTP 422
                    if sim_token_units > 1_000_000_000_000:
                        sim_token_units = 1_000_000_000_000
                        logger.info(f"[Bot] {token.name} sim_token_units capped to {sim_token_units} (dari entry size)")
                else:
                    sim_token_units = 1_000_000  # fallback
                    logger.info(f"[Bot] {token.name} sim_token_units fallback to {sim_token_units}")
                
                # Percobaan pertama dengan amount dari entry size
                sim_ok, sim_reason = await self.trader.simulate_sell(token.address, sim_token_units)
                
                # Jika gagal karena HTTP 422 atau 429, coba sekali lagi dengan fixed kecil
                if not sim_ok and ("422" in sim_reason or "429" in sim_reason):
                    fallback_units = 1_000_000
                    logger.warning(f"[Bot] {token.name} simulasi dengan {sim_token_units} gagal ({sim_reason}), coba fallback {fallback_units}")
                    sim_ok, sim_reason = await self.trader.simulate_sell(token.address, fallback_units)
                
                if not sim_ok:
                    logger.warning(f"[Bot] {token.name} SKIP - simulasi sell gagal: {sim_reason}")
                    return
                logger.info(f"[Bot] {token.name} simulasi sell OK ✅ ({sim_reason})")
            except Exception as _e:
                logger.warning(f"[Bot] {token.name} simulasi sell error: {_e} - lanjut")
            
            self._sol_before_trade = await self.trader.get_sol_balance()
            tx_hash, buy_ok = await self.trader.buy_token_jupiter(token.address, entry_sol)
            if not buy_ok:
                logger.warning(f"[Bot] Jupiter buy gagal untuk {token.name}, skip")
                return
            # Verifikasi TX buy on-chain
            await asyncio.sleep(15)  # Helius butuh waktu index TX
            sol_change = await self.trader.get_tx_sol_change(tx_hash)
            if sol_change >= -0.001:  # Harus keluar minimal 0.001 SOL
                logger.warning(f"[Bot] Buy TX tidak confirmed on-chain: {token.name} | TX: {tx_hash[:20]}")
                return
            logger.info(f"[Bot] Buy TX confirmed: {token.name} | sol_out={sol_change:.6f} | mint={token.address} | pair={token.pair_address}")
            # Simpan trade log untuk daily checker
            try:
                import json as _json, os as _os
                _log_file = '/home/ubuntu/sniper_v2/trade_log.json'
                _logs = []
                if _os.path.exists(_log_file):
                    with open(_log_file) as _f:
                        _logs = _json.load(_f)
                _logs.append({
                    "name": token.name,
                    "address": token.address,
                    "pair": token.pair_address,
                    "entry_price": buy_price,
                    "entry_time": time.time(),
                    "entry_usd": entry_usd,
                })
                with open(_log_file, 'w') as _f:
                    _json.dump(_logs, _f, indent=2)
            except Exception as _e:
                logger.warning(f"[Bot] Trade log error: {_e}")
            buy_price = token.price_usd
            logger.info(f"[Bot] Membuat TradeRecord untuk {token.name}")

        if not buy_ok:
            logger.error(f"[Bot] Buy gagal total: {token.name}")
            return

        self._stats["bought"] += 1
        record = TradeRecord(
            token_address = token.address,
            token_name    = token.name,
            entry_price   = buy_price,
            entry_sol     = entry_sol,
            entry_usd     = entry_usd,
            entry_time    = time.time(),
            buy_tx        = tx_hash or "",
            sol_before    = self._sol_before_trade,
            creator_address = getattr(safety, "creator_address", "") if not config.DRY_RUN and "safety" in locals() else "",
            pair_address    = token.pair_address,
            is_boost      = getattr(token, "is_boost", False),
            duration_min  = config.TRADE_DURATION_MIN,
            slot          = slot,
        )
        self.active_trades[token.address] = record
        if getattr(token, "is_boost", False):
            self.boost_trades[token.address] = record
        self._save_positions()

        await self.notifier.notify_buy(
            token_name    = token.name,
            token_address = token.address,
            entry_price   = buy_price,
            entry_sol     = entry_sol,
            entry_usd     = entry_usd,
            tx_hash       = tx_hash or "",
            dry_run       = config.DRY_RUN,
        )

        # Monitor posisi
        asyncio.create_task(self._monitor_position(record))

    # ─── Position Monitor ─────────────────────────────────────────────────

    async def _monitor_position(self, record: TradeRecord):
        """Monitor posisi sampai timer habis atau exit condition terpenuhi"""
        duration_sec  = record.duration_min * 60
        check_interval = 0.5  # Cek setiap 0.5 detik (WS primary)
        await asyncio.sleep(30)  # Tunggu token account ter-index di RPC
        entry_time    = record.entry_time
        current_price = record.entry_price
        peak_price    = record.entry_price  # Track harga tertinggi
        current_tp    = config.TAKE_PROFIT_PCT  # Dynamic TP (bisa berubah)
        grace_end     = time.time() + config.GRACE_PERIOD_SECONDS

        # Tentukan mode: bonding (pakai polling Jupiter) atau graduated (pakai WS)
        use_ws = bool(record.pair_address)
        if not use_ws:
            logger.info(f"[Bot] {record.token_name} bonding token, akan polling Jupiter setiap 3 detik (skip WS)")

        # WebSocket real-time price stream (~300ms latency) - hanya jika graduated
        ws_stop = asyncio.Event()
        ws_price = {"value": current_price, "last_update": 0.0}

        async def on_price_update(price_sol: float):
            try:
                sol_usd = await self.trader.get_sol_price_usd()
                if sol_usd > 0:
                    ws_price["value"] = price_sol * sol_usd
                    ws_price["last_update"] = time.time()
                    # Simpan ke _ws_prices untuk akses dari timer exit
                    self._ws_prices[record.token_address] = {
                        "value": ws_price["value"],
                        "last_update": ws_price["last_update"]
                    }
            except Exception:
                pass

        async def _ws_stream_with_log():
            try:
                if record.pair_address:
                    await self.trader.stream_price_helius(
                        record.pair_address, record.token_address,
                        on_price_update, ws_stop
                    )
                else:
                    # Bonding curve: seharusnya tidak dipakai karena use_ws=False,
                    # tapi tetap sebagai fallback jika ada yang memanggil
                    sol_price = await self.trader.get_sol_price_usd()
                    await self.trader.stream_price_pumpfun(
                        record.token_address,
                        on_price_update, ws_stop, sol_price
                    )
            except Exception as e:
                logger.error(f"[WS] Stream error untuk {record.token_name}: {e}")

        if use_ws:
            ws_task = asyncio.create_task(_ws_stream_with_log())
            pair_info = record.pair_address[:8] if record.pair_address else "PumpFun-WS"
            logger.info(f"[WS] Price stream aktif untuk {record.token_name} | pair={pair_info}...")
        else:
            ws_task = None
            logger.info(f"[Bot] {record.token_name} skip WebSocket (bonding), gunakan polling Jupiter")

        try:
            while record.token_address in self.active_trades:
                await asyncio.sleep(check_interval)
                elapsed = time.time() - entry_time
                
                # Update current_price: WS jika graduated, polling Jupiter jika bonding
                if use_ws:
                    if ws_price["last_update"] > 0:
                        current_price = ws_price["value"]
                else:
                    # Polling Jupiter setiap 3 detik
                    if int(elapsed) % 3 == 0:
                        try:
                            jup_price = await self.trader.get_token_price_usd_jupiter(record.token_address)
                            if jup_price and jup_price > 0:
                                logger.info(f"[Bot] Jupiter polling {record.token_name}: ${jup_price:.12f}")
                                current_price = jup_price
                                ws_price["value"] = jup_price
                                ws_price["last_update"] = time.time()
                                self._ws_prices[record.token_address] = {"value": jup_price, "last_update": time.time()}
                            else:
                                logger.warning(f"[Bot] Jupiter polling {record.token_name} returned 0")
                        except Exception as e:
                            logger.debug(f"[Bot] Jupiter polling error: {e}")

                try:
                    # WS PRIMARY: pakai harga dari WebSocket (jika graduated)
                    sell_ratio = 0
                    ws_age = time.time() - ws_price.get("last_update", 0)
                    if use_ws and ws_price["last_update"] > 0:
                        current_price = ws_price["value"]
                    
                    # DexScreener FALLBACK: kalau WS tidak update > 2 detik (atau bonding polling gagal)
                    if not use_ws or ws_age > 2:
                        try:
                            async with __import__("aiohttp").ClientSession() as s:
                                url = f"https://api.dexscreener.com/latest/dex/tokens/{record.token_address}"
                                async with s.get(url, timeout=__import__("aiohttp").ClientTimeout(total=5)) as r:
                                    if r.status == 200:
                                        data = await r.json()
                                        pairs = data.get("pairs") or []
                                        sol_pairs = [p for p in pairs if p.get("chainId") == "solana"]
                                        if sol_pairs:
                                            best = max(sol_pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
                                            current_price = float(best.get("priceUsd") or current_price)
                                            txns_5m = best.get("txns", {}).get("m5", {})
                                            buys_5m  = int(txns_5m.get("buys") or 0)
                                            sells_5m = int(txns_5m.get("sells") or 0)
                                            total_txns = buys_5m + sells_5m
                                            sell_ratio = sells_5m / total_txns if total_txns > 0 else 0
                        except Exception:
                            pass
                    
                    if self._sell_locks.get(record.token_address):
                        continue

                    # Hitung PnL
                    pnl_pct = ((current_price - record.entry_price) / record.entry_price * 100
                               if record.entry_price > 0 else 0)

                    # Update peak price
                    if current_price > peak_price:
                        peak_price = current_price

                    # GRACE PERIOD: Diam 45 detik pertama (anti-wick)
                    # Emergency SL tetap aktif selama grace period
                    if time.time() < grace_end:
                        if pnl_pct <= config.STOP_LOSS_STATIS:
                            logger.info(f"[Bot] {record.token_name} EMERGENCY SL selama grace: {pnl_pct:.1f}%")
                            await self._exit_position(record, current_price, pnl_pct, ExitReason.STOP_LOSS)
                            return
                        continue

                    # SL STATIS -20% setelah grace period
                    if pnl_pct <= config.STOP_LOSS_STATIS:
                        logger.info(f"[Bot] {record.token_name} SL STATIS: {pnl_pct:.1f}%")
                        await self._exit_position(record, current_price, pnl_pct, ExitReason.STOP_LOSS)
                        return

                    # PHASE 2: DYNAMIC TP - Trailing TP dari peak
                    peak_pnl = ((peak_price - record.entry_price) / record.entry_price * 100
                                if record.entry_price > 0 else 0)
                    if peak_pnl >= config.TP_TRAILING_ACTIVATION:
                        trailing_tp = peak_pnl - config.TP_TRAILING_DISTANCE
                        current_tp = max(trailing_tp, config.TAKE_PROFIT_PCT)

                    # PHASE 1: TRAILING STOP dari peak
                    pnl_from_peak = ((current_price - peak_price) / peak_price * 100
                                     if peak_price > 0 else 0)
                    if pnl_pct >= config.TRAILING_STOP_ACTIVATION:
                        if pnl_from_peak <= -config.TRAILING_STOP_DISTANCE:
                            logger.info(f"[Bot] {record.token_name} TRAILING STOP: "
                                       f"peak={peak_pnl:+.1f}% drop={pnl_from_peak:.1f}% exit={pnl_pct:+.1f}%")
                            await self._exit_position(record, current_price, pnl_pct, ExitReason.STOP_LOSS)
                            return

                    # Stop Loss statis (fallback -99%)
                    if pnl_pct <= config.STOP_LOSS_PCT:
                        await self._exit_position(record, current_price, pnl_pct, ExitReason.STOP_LOSS)
                        return

                    # Dynamic Take Profit
                    if pnl_pct >= current_tp:
                        logger.info(f"[Bot] {record.token_name} TAKE PROFIT: "
                                   f"pnl={pnl_pct:+.1f}% tp={current_tp:.1f}% peak={peak_pnl:+.1f}%")
                        await self._exit_position(record, current_price, pnl_pct, ExitReason.TAKE_PROFIT)
                        return

                    # Creator/insider sell detection
                    if record.creator_address and elapsed > 30:
                        try:
                            from config import HELIUS_API_KEYS
                            key = HELIUS_API_KEYS[int(elapsed) % len(HELIUS_API_KEYS)]
                            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
                            payload = {
                                "jsonrpc": "2.0", "id": 1,
                                "method": "getSignaturesForAddress",
                                "params": [record.creator_address, {"limit": 5}]
                            }
                            import aiohttp as _aio
                            async with _aio.ClientSession() as _s:
                                async with _s.post(url, json=payload,
                                                   timeout=_aio.ClientTimeout(total=3)) as _r:
                                    _data = await _r.json()
                                    sigs = _data.get("result", [])
                                    if sigs:
                                        # Cek transaksi creator dalam 60 detik terakhir
                                        recent = [tx for tx in sigs
                                                  if time.time() - tx.get("blockTime", 0) < 60]
                                        if recent:
                                            # Fetch detail untuk cek apakah SELL token kita
                                            enhanced_url = f"https://api-mainnet.helius-rpc.com/v0/transactions?api-key={key}"
                                            recent_sigs = [tx["signature"] for tx in recent]
                                            async with _s.post(enhanced_url,
                                                               json={"transactions": recent_sigs},
                                                               timeout=_aio.ClientTimeout(total=4)) as _r2:
                                                txs = await _r2.json()
                                                for tx in (txs or []):
                                                    tx_type = tx.get("type", "")
                                                    tx_source = tx.get("source", "")
                                                    tt = tx.get("tokenTransfers", [])

                                                    # 1. Cek direct sell (token keluar dari creator ke pool)
                                                    for t in tt:
                                                        if (t.get("mint") == record.token_address and
                                                            t.get("fromUserAccount") == record.creator_address):
                                                            sell_amt = t.get("tokenAmount", 0)
                                                            logger.warning(
                                                                f"[Bot] 🚨 {record.token_name} CREATOR SELL DETECTED! "
                                                                f"Amount: {sell_amt:,.0f} → EXIT segera"
                                                            )
                                                            await self._exit_position(
                                                                record, current_price, pnl_pct,
                                                                ExitReason.SELL_PRESSURE
                                                            )
                                                            return

                                                    # 2. Cek TRANSFER token ke wallet lain (obfuscation sebelum dump)
                                                    if tx_type == "TRANSFER":
                                                        for t in tt:
                                                            if (t.get("mint") == record.token_address and
                                                                t.get("fromUserAccount") == record.creator_address and
                                                                t.get("tokenAmount", 0) > 0):
                                                                logger.warning(
                                                                    f"[Bot] 🚨 {record.token_name} CREATOR TRANSFER DETECTED! "
                                                                    f"Amount: {t.get('tokenAmount',0):,.0f} → EXIT segera"
                                                                )
                                                                await self._exit_position(
                                                                    record, current_price, pnl_pct,
                                                                    ExitReason.SELL_PRESSURE
                                                                )
                                                                return

                                                    # 3. Cek CLOSE_ACCOUNT dari creator (tanda creator sudah keluar)
                                                    if tx_type == "CLOSE_ACCOUNT":
                                                        native = tx.get("nativeTransfers", [])
                                                        for n in native:
                                                            if n.get("fromUserAccount") == record.creator_address:
                                                                logger.warning(
                                                                    f"[Bot] 🚨 {record.token_name} CREATOR CLOSE_ACCOUNT DETECTED! "
                                                                    f"→ EXIT segera"
                                                                )
                                                                await self._exit_position(
                                                                    record, current_price, pnl_pct,
                                                                    ExitReason.SELL_PRESSURE
                                                                )
                                                                return
                        except Exception:
                            pass  # Fail-safe: gagal deteksi → lanjut monitor normal

                except Exception as e:
                    logger.error(f"[Bot] Monitor error for {record.token_name}: {e}")
                    # Force exit on error
                    await self._exit_position(record, current_price, 0, ExitReason.MANUAL)
                    return
        finally:
            ws_stop.set()
            if ws_task and not ws_task.done():
                ws_task.cancel()
            logger.info(f"[WS] Price stream stopped: {record.token_name}")

    async def _exit_position(
        self,
        record:       TradeRecord,
        exit_price:   float,
        pnl_pct:      float,
        reason:       ExitReason,
    ):
        """Exit posisi: sell dan update stats"""
        if record.token_address not in self.active_trades:
            return

        try:
            logger.info(f"[Bot] Exit: {record.token_name} | {reason.value} | PnL:{pnl_pct:.2f}%")

            if config.DRY_RUN:
                # --- Dry Run dengan simulasi slippage via Jupiter quote ---
                sol_price_now = await self.trader.get_sol_price_usd()
                # Estimasi jumlah token (units) dari entry
                if record.entry_price > 0:
                    estimated_units = int((record.entry_sol * sol_price_now) / record.entry_price * 1_000_000)
                    # Batasi agar tidak terlalu besar (max 1e15 units)
                    if estimated_units > 1_000_000_000_000_000:
                        estimated_units = 1_000_000_000_000_000
                        logger.warning(f"[DryRun] {record.token_name} estimated units capped to {estimated_units}")
                else:
                    estimated_units = 0
                    logger.warning(f"[DryRun] {record.token_name} entry_price=0, estimated_units=0")
                
                # Coba dapatkan quote jual dari Jupiter dengan slippage 100%
                sol_return = 0.0
                if estimated_units > 0:
                    # Gunakan fungsi khusus untuk dry run dengan slippage 100%
                    sol_return = await self._get_dry_run_sell_quote(record.token_address, estimated_units)
                    if sol_return <= 0:
                        logger.warning(f"[DryRun] Jupiter quote gagal untuk {record.token_name}, pakai estimasi dengan slippage 99.5%")
                        # Estimasi realistis: harga turun 80% dari puncak karena slippage
                        estimated_slippage = 0.995  # 80% slippage
                        effective_price = exit_price * (1 - estimated_slippage)
                        pnl_pct = ((effective_price - record.entry_price) / record.entry_price * 100) if record.entry_price > 0 else 0
                        sol_return = record.entry_sol * (1 + pnl_pct / 100)
                        logger.info(f"[DryRun] Estimasi slippage: exit={exit_price:.12f} -> efektif={effective_price:.12f} (slippage {estimated_slippage*100:.0f}%)")
                    else:
                        # Hitung ulang pnl_pct berdasarkan sol_return
                        pnl_sol = sol_return - record.entry_sol
                        pnl_pct = (pnl_sol / record.entry_sol) * 100 if record.entry_sol > 0 else 0
                        logger.info(f"[DryRun] Jupiter quote sukses: {record.token_name} | sol_return={sol_return:.6f} | pnl={pnl_pct:+.2f}%")
                else:
                    # Jika estimated_units 0, pakai estimasi dengan slippage 99.5%
                    logger.warning(f"[DryRun] {record.token_name} estimated_units=0, pakai estimasi slippage 99.5%")
                    estimated_slippage = 0.995
                    effective_price = exit_price * (1 - estimated_slippage)
                    pnl_pct = ((effective_price - record.entry_price) / record.entry_price * 100) if record.entry_price > 0 else 0
                    sol_return = record.entry_sol * (1 + pnl_pct / 100)
                
                # Update virtual balance
                self._virtual_balance_sol += sol_return
                
                # Track win/loss
                if pnl_pct >= 0:
                    self._trade_stats["win"] += 1
                else:
                    self._trade_stats["loss"] += 1
                self._trade_stats["pnl_sol"] += sol_return - record.entry_sol
                self._trade_stats["pnl_usd"] += (sol_return - record.entry_sol) * sol_price_now
                
                logger.info(f"[DryRun] Virtual balance: {self._virtual_balance_sol:.4f} SOL (${self._virtual_balance_sol*sol_price_now:.2f}) setelah sell {record.token_name} ({pnl_pct:+.1f}%)")
                
                tx_hash = f"DRY_SELL_{record.token_name}_{int(time.time())}"
                sell_ok = True
            else:
                # --- Live Mode ---
                self._sell_locks[record.token_address] = True
                tx_hash, sell_ok = None, False
                attempt = 0
                while not sell_ok:
                    attempt += 1
                    remaining = await self.trader.get_token_balance(record.token_address)
                    if not remaining or remaining <= 0:
                        if attempt > 1:
                            logger.info(f"[Bot] Balance {record.token_name} sudah 0 setelah sell, selesai")
                            sell_ok = True
                            break
                        else:
                            logger.warning(f"[Bot] Balance {record.token_name} = 0 sebelum sell, retry...")
                            await asyncio.sleep(3)
                            continue
                    logger.info(f"[Bot] Sell attempt {attempt}: {record.token_name} | balance={remaining}")
                    tx_hash, sell_ok = await self.trader.sell_token_helius(record.token_address)
                    if sell_ok:
                        # Verifikasi balance = 0
                        _verified = False
                        for _c in range(8):
                            await asyncio.sleep(5)
                            _bal = await self.trader.get_token_balance(record.token_address)
                            if isinstance(_bal, int) and _bal == 0:
                                _verified = True
                                break
                        if _verified:
                            logger.info(f"[Bot] Sell berhasil attempt {attempt}: {record.token_name}")
                            break
                        else:
                            logger.warning(f"[Bot] Sell TX reverted, balance masih ada")
                            sell_ok = False
                            tx_hash = None
                    wait = min(30 * attempt, 300)
                    logger.warning(f"[Bot] Sell gagal attempt {attempt}, retry dalam {wait}s...")
                    await self.notifier.send(f"Sell gagal attempt {attempt}: {record.token_name}\nRetry dalam {wait} detik...")
                    await asyncio.sleep(wait)

            # Update stats (dilakukan di dalam dry run sudah, di live di bawah)
            if not config.DRY_RUN and tx_hash:
                await asyncio.sleep(15)
                sol_change = await self.trader.get_tx_sol_change(tx_hash)
                if sol_change > 0.0:
                    pnl_sol = sol_change - record.entry_sol
                    pnl_pct = (pnl_sol / record.entry_sol) * 100 if record.entry_sol > 0 else 0
                    logger.info(f"[Bot] Real PnL {record.token_name}: {pnl_pct:.2f}% (sol_change={sol_change:+.6f})")
                    # Track win/loss
                    if pnl_pct >= 0:
                        self._trade_stats["win"] += 1
                    else:
                        self._trade_stats["loss"] += 1
                    self._trade_stats["pnl_sol"] += pnl_sol
                    self._trade_stats["pnl_usd"] += pnl_sol * await self.trader.get_sol_price_usd()
                    if pnl_pct > 0:
                        self.profited_tokens[record.token_address] = time.time()
                        logger.info(f"[Bot] {record.token_name} masuk cooldown 24 jam (boost={record.is_boost})")

            # Cooldown untuk semua trade (profit/loss)
            self.profited_tokens[record.token_address] = time.time()
            self._save_cooldown()

            # Update trade log exit info
            try:
                import json as _json, os as _os
                _log_file = '/home/ubuntu/sniper_v2/trade_log.json'
                if _os.path.exists(_log_file):
                    with open(_log_file) as _f:
                        _logs = _json.load(_f)
                    for _t in _logs:
                        if _t.get("address") == record.token_address and "exit_time" not in _t:
                            _t["exit_time"] = time.time()
                            _t["exit_pnl"] = pnl_pct
                            _t["exit_reason"] = reason.value
                            _t["exit_price"] = exit_price
                            break
                    with open(_log_file, 'w') as _f:
                        _json.dump(_logs, _f, indent=2)
            except Exception as _e:
                logger.warning(f"[Bot] Trade log exit error: {_e}")

            pnl_usd = record.entry_usd * (pnl_pct / 100)
            self._stats["sold"]    += 1
            self._stats["pnl_usd"] += pnl_usd

            # Blacklist loss tokens
            if pnl_pct < 0 and record.token_address not in config.BLACKLIST_ADDRS:
                config.BLACKLIST_ADDRS.append(record.token_address)
                logger.info(f"[Bot] Blacklist address: {record.token_name} (loss {pnl_pct:.1f}%)")
                self._save_blacklist(record)

            await self.notifier.notify_sell(
                token_name    = record.token_name,
                token_address = record.token_address,
                pnl_pct       = pnl_pct,
                pnl_usd       = pnl_usd,
                reason        = reason.value,
                tx_hash       = tx_hash or "",
                dry_run       = config.DRY_RUN,
            )
        except Exception as e:
            logger.error(f"[Bot] Exit error for {record.token_name}: {e}")
        finally:
            self._remove_position(record.token_address)
            self._sell_locks.pop(record.token_address, None)

    async def _get_dry_run_sell_quote(self, token_address: str, token_balance: int) -> float:
        """Khusus dry run: ambil quote Jupiter dengan slippage 100% untuk simulasi realistis"""
        try:
            worker_url = config.JUPITER_WORKER_URL
            # Ambil SOL_MINT dari trader
            sol_mint = self.trader.SOL_MINT
            url = (f"{worker_url}/swap/v1/quote"
                   f"?inputMint={token_address}"
                   f"&outputMint={sol_mint}"
                   f"&amount={token_balance}"
                   f"&slippageBps=10000")  # 100% slippage untuk simulasi realistis
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status != 200:
                        logger.warning(f"[DryRun] Quote HTTP {r.status} untuk {token_address[:8]}")
                        return 0.0
                    quote = await r.json()
                    if "error" in quote:
                        logger.warning(f"[DryRun] Quote error {token_address[:8]}: {quote.get('error')}")
                        return 0.0
                    out_amount = int(quote.get("outAmount", 0))
                    if out_amount <= 0:
                        logger.warning(f"[DryRun] Quote outAmount 0 untuk {token_address[:8]}")
                        return 0.0
                    sol_out = out_amount / 1e9
                    logger.info(f"[DryRun] Quote {token_address[:8]}: {token_balance} units → {sol_out:.6f} SOL (slippage 100%)")
                    return sol_out
        except Exception as e:
            logger.warning(f"[DryRun] Quote exception {token_address[:8]}: {e}")
            return 0.0

    def _save_blacklist(self, record: TradeRecord):
        """Simpan blacklist ke file"""
        try:
            bl_file = config.BLACKLIST_FILE
            existing = {"names": [], "addresses": []}
            if os.path.exists(bl_file):
                with open(bl_file) as f:
                    existing = json.load(f)
            if record.token_name not in existing["names"]:
                existing["names"].append(record.token_name)
            if record.token_address not in existing["addresses"]:
                existing["addresses"].append(record.token_address)
            with open(bl_file, "w") as f:
                json.dump(existing, f, indent=2)
        except Exception as e:
            logger.error(f"[Bot] Save blacklist error: {e}")

    # ─── Stats Loop ───────────────────────────────────────────────────────

    async def _timer_loop(self):
        """Cek posisi expired setiap 30 detik"""
        while True:
            try:
                await self._check_expired_positions()
            except Exception as e:
                logger.error(f"[Bot] Timer loop error: {e}")
            await asyncio.sleep(30)

    async def _stats_loop(self):
        """Save stats ke file untuk dashboard"""
        import json as _json
        while True:
            try:
                stats = {
                    "scanned": self.scanner._scan_count,
                    "filtered": self._stats.get("scanned", 0),
                    "safety_passed": self._stats.get("filtered", 0),
                    "buys": self._stats.get("bought", 0),
                    "sells": self._stats.get("sold", 0),
                    "pnl_usd": self._stats.get("pnl_usd", 0),
                    "active": len(getattr(self, "_positions", {})),
                    "helius_total": len(config.HELIUS_API_KEYS),
                    "helius_active": len(getattr(self.trader, "active_keys", [])),
                    "uptime": int((time.time() - self._start_time) / 60),
                }
                with open("/home/ubuntu/sniper_v2/stats.json", "w") as f:
                    _json.dump(stats, f)
            except Exception as e:
                logger.error(f"[Stats] Error: {e}")
            await asyncio.sleep(15)

    # ─── Main ─────────────────────────────────────────────────────────────

    async def run(self):
        mode = "🧪 DRY RUN" if config.DRY_RUN else "🔴 LIVE"
        logger.info(f"[Bot] Sniper v2 started! Mode: {mode}")
        logger.info(f"[Bot] Wallet: {self.trader.wallet_pubkey}")

        await self.notifier.send(
            f"🚀 <b>Sniper Bot v2 Started!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚙️ Mode: {mode}\n"
            f"💰 Entry size: 10% saldo per trade\n"
            f"🎯 Max concurrent: {config.MAX_CONCURRENT} posisi\n"
            f"📡 Price monitor: {'Jupiter polling (bonding) / Helius WS (graduated)'}\n"
            f"🛡️ Exit: TP {config.TAKE_PROFIT_PCT:.0f}% | Creator detect | SL -99%\n"
            f"💧 Min likuiditas: ${config.SCAN_MIN_LIQUIDITY:,.0f}"
        )

        # Check expired positions after load
        await self._check_expired_positions()
        self._resume_positions()

        # Register callback scanner
        self.scanner.on_token(self._on_token)
        self.boost_scanner.on_token(self._on_boost_token)
        self.grad_scanner.on_token(self._on_grad_token)
        self.bonding_scanner.on_token(self._on_bonding_token)

        # Jalankan semua tasks bersamaan
        await asyncio.gather(
            self.scanner.start(),
            self.boost_scanner.start(),
            self.notifier.worker(),
            self.notifier.listen_commands(self),
            self._stats_loop(),
            self._timer_loop(),
            self.grad_scanner.start(),
            self.bonding_scanner.start(),
        )


if __name__ == "__main__":
    async def startup():
        logger.info("[Bot] Checking Helius keys at startup...")
        from check_helius import main as check_main
        active_keys = await check_main()
        bot = SniperBot()
        bot.trader.update_active_keys(active_keys)
        await bot.run()
    
    asyncio.run(startup())

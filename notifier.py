"""
notifier.py — Telegram notification handler
"""
import asyncio
import aiohttp
import logging
import time
from typing import Optional
import config

logger = logging.getLogger(__name__)

class Notifier:
    def __init__(self):
        self._base_url  = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}"
        self._chat_id   = config.TELEGRAM_CHAT_ID
        self._queue: asyncio.Queue = asyncio.Queue()
        self._last_send = 0.0

    async def _send(self, text: str, parse_mode: str = "HTML"):
        """Kirim pesan ke Telegram"""
        try:
            url = f"{self._base_url}/sendMessage"
            payload = {
                "chat_id":    self._chat_id,
                "text":       text,
                "parse_mode": parse_mode,
            }
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status != 200:
                        logger.warning(f"[Notifier] Send error: {r.status}")
        except Exception as e:
            logger.error(f"[Notifier] Error: {e}")

    async def send(self, text: str):
        """Queue pesan untuk dikirim"""
        await self._queue.put(text)

    async def worker(self):
        """Worker untuk kirim pesan dari queue"""
        while True:
            try:
                text = await self._queue.get()
                # Rate limit: min 1 detik antar pesan
                elapsed = time.time() - self._last_send
                if elapsed < 1.0:
                    await asyncio.sleep(1.0 - elapsed)
                await self._send(text)
                self._last_send = time.time()
                self._queue.task_done()
            except Exception as e:
                logger.error(f"[Notifier] Worker error: {e}")

    async def notify_buy(
        self,
        token_name:    str,
        token_address: str,
        entry_price:   float,
        entry_sol:     float,
        entry_usd:     float,
        tx_hash:       str,
        dry_run:       bool = False,
    ):
        mode = "🟡 [DRY RUN] " if dry_run else ""
        text = (
            f"🟢 {mode}🟣 PUMP BUY\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🪙 Token: {token_name}\n"
            f"📋 {token_address}\n"
            f"💰 Modal: {entry_sol:.4f} SOL (≈${entry_usd:.2f})\n"
            f"💵 Entry: ${entry_price:.10f}\n"
            f"🎯 TP target: ${entry_price * (1 + config.TAKE_PROFIT_PCT/100):.10f} (+{config.TAKE_PROFIT_PCT:.0f}%)\n"
            f"🔗 TX: {tx_hash}\n"
            f"📡 WS monitor: aktif"
        )
        await self.send(text)
        # Log untuk rekap
        rekaplog = logging.getLogger("rekap")
        rekaplog.info(f"BUY|{token_name}|{token_address[:8]}|{entry_price}|{entry_sol}")

    async def notify_sell(
        self,
        token_name:    str,
        token_address: str,
        pnl_pct:       float,
        pnl_usd:       float,
        reason:        str,
        tx_hash:       str,
        dry_run:       bool = False,
    ):
        icon = "🏆" if pnl_pct >= 0 else "🔴"
        mode = "🟡 [DRY RUN] " if dry_run else ""
        pnl_str = f"+{pnl_pct:.2f}%" if pnl_pct >= 0 else f"{pnl_pct:.2f}%"
        
        # Map exit reason ke deskripsi yang lebih informatif
        reason_map = {
            "Take Profit"  : "✅ Take Profit",
            "Sell Pressure": "🚨 Creator Sell/Rug Detected",
            "Stop Loss"    : "🛑 Trailing Stop (turun dari peak)",
            "Timer Habis"  : "⏰ Timer Habis (tidak mencapai TP)",
            "Token Mati"   : "💀 Token Mati",
            "Manual"       : "👤 Manual Exit",
        }
        reason_display = reason_map.get(reason, f"📌 {reason}")
        
        text = (
            f"{icon} {mode}SELL EXECUTED\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🪙 Token: {token_name}\n"
            f"📋 Address: {token_address}\n"
            f"📈 PnL: {pnl_str} (≈ ${abs(pnl_usd):.2f})\n"
            f"📌 {reason_display}\n"
            f"🔗 TX: {tx_hash}"
        )
        await self.send(text)
        # Log untuk rekap
        rekaplog = logging.getLogger("rekap")
        import time as _t
        rekaplog.info(f"SELL|{token_name}|{token_address[:8]}|{pnl_pct:.2f}|{pnl_usd:.4f}|{reason}|{tx_hash}|{_t.time():.0f}")

    async def notify_stats(
        self,
        total_buy:  int,
        total_sell: int,
        total_pnl:  float,
        uptime_min: float,
        scanned:    int,
        filtered:   int,
    ):
        pnl_icon = "🟢" if total_pnl >= 0 else "🔴"
        text = (
            f"📈 Statistik Sesi\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🔍 Token discan  : {scanned}\n"
            f"✅ Lolos filter  : {filtered}\n"
            f"🟢 Total buy     : {total_buy}\n"
            f"🔴 Total sell    : {total_sell}\n"
            f"{pnl_icon} Total PnL      : ${total_pnl:+.2f}\n"
            f"⏱️ Uptime        : {uptime_min:.0f} menit"
        )
        await self.send(text)

    async def notify_error(self, context: str, error: str):
        text = f"⚠️ ERROR [{context}]\n{error[:200]}"
        await self.send(text)

    async def listen_commands(self, bot_instance):
        """Listen command dari Telegram"""
        last_update_id = 0
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    url = f"{self._base_url}/getUpdates"
                    params = {"timeout": 30, "offset": last_update_id + 1}
                    async with session.get(
                        url, params=params,
                        timeout=aiohttp.ClientTimeout(total=35)
                    ) as r:
                        data = await r.json()

                    for update in data.get("result", []):
                        last_update_id = update["update_id"]
                        msg     = update.get("message", {})
                        text    = msg.get("text", "").strip()
                        chat_id = str(msg.get("chat", {}).get("id", ""))

                        if chat_id != str(config.TELEGRAM_CHAT_ID):
                            continue

                        if text == "/status":
                            await bot_instance.cmd_status()
                        elif text == "/trades":
                            await bot_instance.cmd_trades()
                        elif text == "/balance":
                            await bot_instance.cmd_balance()
                        elif text == "/pause":
                            bot_instance.paused = True
                            await self.send("⏸️ Bot di-pause. Tidak akan entry baru.")
                        elif text == "/resume":
                            bot_instance.paused = False
                            await self.send("▶️ Bot dilanjutkan.")
                        elif text == "/rekap":
                            await bot_instance.cmd_rekap()
                        elif text == "/help":
                            await self.send(
                                "📚 <b>Commands:</b>\n"
                                "/status - Status bot\n"
                                "/trades - Trade aktif\n"
                                "/balance - Saldo wallet\n"
                                "/rekap - Rekap win/loss & PnL\n"
                                "/pause - Pause bot\n"
                                "/resume - Resume bot\n"
                                "/help - Bantuan"
                            )

                except Exception as e:
                    logger.error(f"[Notifier] Command listener error: {e}")
                    await asyncio.sleep(5)

"""
safety.py — Pre-buy safety check via RugCheck
Check: score, mint authority, freeze authority, top holders, creator history
"""
import asyncio
import aiohttp
import logging
from dataclasses import dataclass, field
from typing import Optional
import config

logger = logging.getLogger(__name__)

RUGCHECK_BASE = "https://api.rugcheck.xyz/v1/tokens"

@dataclass
class SafetyResult:
    passed:          bool
    score:           int   = 0
    mint_disabled:   bool  = False
    freeze_disabled: bool  = False
    top10_pct:       float = 0.0
    is_honeypot:     bool  = False
    reason:          str   = ""
    creator_address: str   = ""

    def __str__(self):
        status = "✅ LULUS" if self.passed else "❌ DITOLAK"
        return (f"{status} | Score={self.score} | "
                f"Mint={'OFF' if self.mint_disabled else 'ON'} | "
                f"Freeze={'OFF' if self.freeze_disabled else 'ON'} | "
                f"Top10={self.top10_pct:.1f}%")


class SafetyChecker:
    def __init__(self):
        self.max_score      = config.RUGCHECK_MAX_SCORE
        self.max_top10      = config.MAX_TOP_HOLDER_PCT
        self.timeout        = config.SAFETY_TIMEOUT_SEC

    async def check_dev_wallet_age(self, creator_address: str, min_age_hours: float = 1.0) -> dict:
        """
        Cek umur wallet creator via Helius.
        Return: {ok: bool, age_hours: float, reason: str}
        Fail-safe: kalau gagal fetch → ok=True (boleh entry)
        """
        if not creator_address:
            return {"ok": True, "age_hours": 0, "reason": "creator_address kosong, skip check"}
        try:
            from config import HELIUS_API_KEYS
            import time as _t
            key = self._get_helius_key() if hasattr(self, '_get_helius_key') else HELIUS_API_KEYS[0]
            url = f"https://mainnet.helius-rpc.com/?api-key={key}"
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getSignaturesForAddress",
                "params": [creator_address, {"limit": 1000}]
            }
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    sigs = data.get("result", [])
                    if not sigs:
                        return {"ok": True, "age_hours": 999, "reason": "tidak ada tx, wallet kosong - lolos"}
                    oldest_ts = sigs[-1].get("blockTime", 0)
                    age_hours = (_t.time() - oldest_ts) / 3600
                    ok = age_hours >= min_age_hours
                    return {
                        "ok"       : ok,
                        "age_hours": round(age_hours, 1),
                        "tx_count" : len(sigs),
                        "reason"   : f"Wallet creator {age_hours:.1f}j ({'OK' if ok else 'FRESH < ' + str(min_age_hours) + 'j'})"
                    }
        except Exception as e:
            return {"ok": True, "age_hours": 0, "reason": f"gagal cek dev wallet: {e} - lolos"}

    async def _fetch_goplus(self, session: aiohttp.ClientSession, token_address: str) -> Optional[dict]:
        """Fetch safety data dari GoPlus sebagai fallback"""
        try:
            url = f"https://api.gopluslabs.io/api/v1/token_security/solana?contract_addresses={token_address}"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
                result = data.get("result") or {}
                result = result.get(token_address.lower()) or result.get(token_address) or {}
                if not result:
                    return None
                # Parse GoPlus data
                mint_disabled  = result.get("mintable", "1") == "0"
                freeze_disabled = result.get("freezable", "1") == "0"
                is_honeypot    = result.get("honeypot", "0") == "1"
                creator_rug    = result.get("is_blacklisted", "0") == "1"
                top10_pct      = float(result.get("top_10_holder_rate", 1.0)) * 100
                return {
                    "score":           5000 if not creator_rug else 50000,
                    "mint_disabled":   mint_disabled,
                    "freeze_disabled": freeze_disabled,
                    "top10_pct":       round(top10_pct, 2),
                    "creator_rug":     creator_rug,
                    "is_honeypot":     is_honeypot,
                    "source":          "goplus",
                }
        except Exception as e:
            logger.warning(f"[Safety] GoPlus error: {e}")
            return None

    async def _fetch_rugcheck(self, session: aiohttp.ClientSession, token_address: str) -> Optional[dict]:
        """Fetch laporan RugCheck"""
        try:
            url = f"{RUGCHECK_BASE}/{token_address}/report"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
                if r.status != 200:
                    logger.warning(f"[Safety] RugCheck HTTP {r.status} for {token_address[:8]}")
                    return None
                return await r.json()
        except asyncio.TimeoutError:
            logger.warning(f"[Safety] RugCheck timeout {token_address[:8]}")
            return None
        except Exception as e:
            logger.warning(f"[Safety] RugCheck error {token_address[:8]}: {e}")
            return None

    def _parse_rugcheck(self, data: dict) -> dict:
        """Parse data RugCheck menjadi format yang dibutuhkan"""
        risks      = data.get("risks", [])
        risk_names = [r.get("name", "").lower() for r in risks]

        # Score
        score = data.get("score", 9999)
        if isinstance(score, str):
            score = int(score) if score.isdigit() else 9999
        # Score check dilakukan di caller, bukan di sini
        # if score < config.RUGCHECK_MIN_SCORE: handle di run()

        # Mint authority
        mint_auth = data.get("mintAuthority")
        mint_disabled = mint_auth is None or mint_auth == ""

        # Freeze authority
        freeze_auth = data.get("freezeAuthority")
        freeze_disabled = freeze_auth is None or freeze_auth == ""

        # Top holders
        KNOWN_LP = {
            "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
            "Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1",
            "4wTV81gu67MDsTkbGBE1AaBKAAQSyRYeKMkTd7GE7VMS",
            "CebN5WGQ4jvEPvsVU4EoHEpgznyQHeP5eiG1oZdgeWjX",
            "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
        }
        holders = data.get("topHolders", [])
        top10_pct = sum(
            float(h.get("pct", 0))
            for h in holders[:10]
            if h.get("owner", "") not in KNOWN_LP
        )

        # Creator history rug
        creator_address = data.get("creator", "")
        is_rugged = data.get("rugged", False)
        creator_rug = is_rugged or any(
            "rug" in r.get("name", "").lower() and r.get("level") == "danger"
            for r in risks
        )

        # LP burned
        lp_burned = data.get("lp_burned", False)

        return {
            "score":          score,
            "mint_disabled":  mint_disabled,
            "freeze_disabled": freeze_disabled,
            "top10_pct":      round(top10_pct, 2),
            "creator_rug":    creator_rug,
            "lp_burned":      lp_burned,
            "risks":          risks,
        }

    async def run_boost(self, token_address: str) -> SafetyResult:
        """Safety check khusus boost token - lebih longgar"""
        async with aiohttp.ClientSession() as session:
            data = await self._fetch_rugcheck(session, token_address)
            if data is None:
                data = await self._fetch_goplus(session, token_address)
                if data is None:
                    # API down total = REJECT untuk keamanan (fail-safe,
                    # konsisten dengan run() normal - lihat fix 20 Jun 2026)
                    logger.warning(f"[Safety] Boost token - API down, REJECT untuk keamanan")
                    return SafetyResult(passed=False, score=9999, reason="Boost - Safety API down - reject untuk keamanan")
                score = data.get("score", 5000)
                mint_disabled = data.get("mint_disabled", False)
                freeze_disabled = data.get("freeze_disabled", False)
                top10_pct = data.get("top10_pct", 100.0)
                creator_rug = data.get("creator_rug", False)
                lp_burned = data.get("lp_burned", False)
                creator_address = ""
            else:
                parsed = self._parse_rugcheck(data)
                score = parsed["score"]
                mint_disabled = parsed["mint_disabled"]
                freeze_disabled = parsed["freeze_disabled"]
                top10_pct = parsed["top10_pct"]
                creator_rug = parsed["creator_rug"]
                lp_burned = parsed.get("lp_burned", False)
                creator_address = data.get("creator", "")
                is_rugged = data.get("rugged", False)
                creator_rug = is_rugged or creator_rug

            # Score check dihapus di boost - digantikan simulate sell
            # Cek creator rug
            if creator_rug:
                return SafetyResult(passed=False, score=score, reason="Creator history rug")
            # Mint/freeze check dihapus di boost - digantikan simulate sell
            # Cek top holder longgar
            if top10_pct > config.BOOST_MAX_TOP_HOLDER:
                return SafetyResult(passed=False, score=score,
                    top10_pct=top10_pct,
                    reason=f"Top holder {top10_pct:.1f}% > {config.BOOST_MAX_TOP_HOLDER}%")
            logger.info(f"[Safety] ✅ BOOST LULUS {token_address[:8]} | Top10={top10_pct:.1f}%")
            return SafetyResult(passed=True, score=score,
                mint_disabled=mint_disabled,
                freeze_disabled=freeze_disabled,
                top10_pct=top10_pct,
                reason="OK",
                creator_address=creator_address)

    async def run(self, token_address: str) -> SafetyResult:
        """Jalankan semua safety check"""
        async with aiohttp.ClientSession() as session:
            # Fetch RugCheck
            data = await self._fetch_rugcheck(session, token_address)
            if data is None:
                # Fallback ke GoPlus
                logger.warning(f"[Safety] RugCheck gagal, fallback ke GoPlus")
                data = await self._fetch_goplus(session, token_address)
                if data is None:
                    logger.warning(f"[Safety] RugCheck dan GoPlus down, REJECT token")
                    return SafetyResult(passed=False, score=9999, reason="Safety API down - reject untuk keamanan")
                # Parse GoPlus format langsung
                score           = data.get("score", 5000)
                mint_disabled   = data.get("mint_disabled", False)
                freeze_disabled = data.get("freeze_disabled", False)
                top10_pct       = data.get("top10_pct", 100.0)
                creator_rug     = data.get("creator_rug", False)
                creator_address = ""
            else:
                parsed = self._parse_rugcheck(data)
                score          = parsed["score"]
                mint_disabled  = parsed["mint_disabled"]
                freeze_disabled = parsed["freeze_disabled"]
                top10_pct      = parsed["top10_pct"]
                creator_rug    = parsed["creator_rug"]
                creator_address = data.get("creator", "")
                is_rugged = data.get("rugged", False)

            # Score check dihapus - digantikan simulate sell
            if False:  # disabled
                pass
                pass
            # Check 0: Creator history rug
            if creator_rug:
                logger.warning(f"[Safety] ❌ Creator history rug: {token_address[:8]}")
                return SafetyResult(
                    passed=False, score=score,
                    mint_disabled=mint_disabled,
                    freeze_disabled=freeze_disabled,
                    top10_pct=top10_pct,
                    reason="Creator history of rugged tokens"
                )

            # Check 1: RugCheck score
            if score > self.max_score:
                logger.warning(f"[Safety] ❌ Score gagal: {score} > {self.max_score}")
                return SafetyResult(
                    passed=False, score=score,
                    mint_disabled=mint_disabled,
                    freeze_disabled=freeze_disabled,
                    top10_pct=top10_pct,
                    reason=f"RugCheck score {score} > {self.max_score}"
                )

            # Mint check dihapus - digantikan simulate sell
            if False:  # disabled
                logger.warning(f"[Safety] ❌ Mint authority masih aktif: {token_address[:8]}")
                return SafetyResult(
                    passed=False, score=score,
                    mint_disabled=mint_disabled,
                    freeze_disabled=freeze_disabled,
                    top10_pct=top10_pct,
                    reason="Mint authority masih aktif"
                )

            # Freeze check dihapus - digantikan simulate sell
            if False:  # disabled
                logger.warning(f"[Safety] ❌ Freeze authority masih aktif: {token_address[:8]}")
                return SafetyResult(
                    passed=False, score=score,
                    mint_disabled=mint_disabled,
                    freeze_disabled=freeze_disabled,
                    top10_pct=top10_pct,
                    reason="Freeze authority masih aktif"
                )

            # Check 4: Top 10 holders
            if top10_pct <= 0:
                logger.warning(f"[Safety] ❌ Top holder data tidak tersedia: {token_address[:8]}")
                return SafetyResult(
                    passed=False, score=score,
                    mint_disabled=mint_disabled,
                    freeze_disabled=freeze_disabled,
                    top10_pct=top10_pct,
                    reason="Data top holder tidak tersedia"
                )
            if top10_pct > self.max_top10:
                logger.warning(f"[Safety] ❌ Top holder terlalu tinggi: {top10_pct:.1f}%")
                return SafetyResult(
                    passed=False, score=score,
                    mint_disabled=mint_disabled,
                    freeze_disabled=freeze_disabled,
                    top10_pct=top10_pct,
                    reason=f"Top holder {top10_pct:.1f}% > {self.max_top10}%"
                )

            # LULUS semua check
            logger.info(
                f"[Safety] ✅ LULUS {token_address[:8]} | "
                f"Score={score} | Mint={'OFF' if mint_disabled else 'ON'} | "
                f"Freeze={'OFF' if freeze_disabled else 'ON'} | "
                f"Top10={top10_pct:.1f}%"
            )
            return SafetyResult(
                passed=True,
                score=score,
                mint_disabled=mint_disabled,
                freeze_disabled=freeze_disabled,
                top10_pct=top10_pct,
                reason="OK",
                creator_address=creator_address
            )

    async def check_funding_source(self, creator_address: str, helius_keys: list) -> dict:
        """
        Check apakah funding source creator punya history rug.
        Return: {"ok": True/False, "reason": str, "funder": str}
        """
        import random
        key = random.choice(helius_keys)
        url = f"https://mainnet.helius-rpc.com/?api-key={key}"
        
        # Known CEX hot wallets - skip check
        CEX_WALLETS = {
            "5tzFkiKscfRcs3FZ49qQnzfmKPSGhGFSJaWbWnFwJLTA",  # Binance
            "AC5RDfQFmDS1deWZos921JhjEgrjbrSe9Rja9Wb3HYGi",  # OKX
            "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",  # Bybit
        }
        
        try:
            async with aiohttp.ClientSession() as s:
                # Ambil tx pertama dari creator wallet (funding tx)
                async with s.post(url, json={
                    "jsonrpc": "2.0", "id": 1,
                    "method": "getSignaturesForAddress",
                    "params": [creator_address, {"limit": 10}]
                }, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json()
                    sigs = data.get("result", [])
                
                if not sigs:
                    return {"ok": True, "reason": "No tx history", "funder": "unknown"}
                
                # Ambil tx paling lama (oldest = funding tx)
                oldest_sig = sigs[-1]["signature"]
                
                # Fetch detail tx
                async with s.post(url, json={
                    "jsonrpc": "2.0", "id": 2,
                    "method": "getTransaction",
                    "params": [oldest_sig, {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 0
                    }]
                }, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    tx_data = await r.json()
                    result = tx_data.get("result") or {}
                
                # Ambil sender (funder)
                accounts = result.get("transaction", {}).get("message", {}).get("accountKeys", [])
                funder = accounts[0].get("pubkey", "") if accounts else ""
                
                if not funder:
                    return {"ok": True, "reason": "Funder unknown", "funder": "unknown"}
                
                # Skip kalau CEX
                if funder in CEX_WALLETS:
                    return {"ok": True, "reason": f"Funded by CEX ({funder[:8]}...)", "funder": funder}
                
                # Cek apakah funder punya rug history di RugCheck
                async with s.get(
                    f"https://api.rugcheck.xyz/v1/tokens/creator/{funder}",
                    timeout=aiohttp.ClientTimeout(total=5)
                ) as r:
                    if r.status == 200:
                        rug_data = await r.json()
                        rugged_count = len([t for t in (rug_data or []) if t.get("rugged")])
                        if rugged_count > 0:
                            return {
                                "ok": False,
                                "reason": f"Funder {funder[:8]}... pernah rug {rugged_count}x",
                                "funder": funder
                            }
                
                # Cek blacklist kita
                # (akan diimplementasi nanti kalau ada blacklist funder)
                
                return {"ok": True, "reason": f"Funder OK ({funder[:8]}...)", "funder": funder}
                
        except Exception as e:
            logger.warning(f"[Safety] Funding check error: {e}")
            return {"ok": True, "reason": f"Check error - lanjut", "funder": "unknown"}

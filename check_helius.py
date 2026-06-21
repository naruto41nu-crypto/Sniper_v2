#!/usr/bin/env python3
"""
check_helius.py — Cek limit usage Helius API keys
Usage: python3 check_helius.py
"""
import asyncio
import aiohttp
import config
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

async def check_key_limit(session: aiohttp.ClientSession, key: str, idx: int) -> bool:
    """Cek apakah key masih OK (tidak rate limit)"""
    try:
        # Test dengan request sederhana: get balance dari wallet dummy atau pubkey
        test_pubkey = "11111111111111111111111111111112"  # System program, selalu ada
        url = f"https://mainnet.helius-rpc.com/?api-key={key}"
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getBalance",
            "params": [test_pubkey]
        }
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
            if r.status == 200:
                data = await r.json()
                if "result" in data:
                    return True  # OK
                error = data.get("error", {})
                if error.get("code") == -32429:
                    logger.warning(f"Key {idx+1}: Rate limit reached")
                    return False
                else:
                    logger.error(f"Key {idx+1}: Error {error}")
                    return False
            elif r.status == 429:
                logger.warning(f"Key {idx+1}: HTTP 429 - Rate limit")
                return False
            else:
                logger.error(f"Key {idx+1}: HTTP {r.status}")
                return False
    except Exception as e:
        logger.error(f"Key {idx+1}: Exception {e}")
        return False

async def main():
    keys = config.HELIUS_API_KEYS
    if not keys:
        logger.error("No Helius keys in config")
        return []

    logger.info(f"Checking {len(keys)} Helius keys...")

    active_keys = []
    async with aiohttp.ClientSession() as session:
        for i, key in enumerate(keys):
            is_ok = await check_key_limit(session, key, i)
            if is_ok:
                active_keys.append(key)
            await asyncio.sleep(0.1)  # Small delay

    total_keys = len(keys)
    active_count = len(active_keys)
    logger.info(f"Active keys: {active_count}/{total_keys}")

    if active_count == 0:
        logger.error("🚨 ALERT: All Helius keys rate limited! Bot tidak bisa trade.")
    elif active_count <= 2:
        logger.warning(f"⚠️ ALERT: Only {active_count} keys left. Segera ganti atau upgrade plan.")
    else:
        logger.info("✅ Most keys OK.")

    return active_keys

if __name__ == "__main__":
    asyncio.run(main())
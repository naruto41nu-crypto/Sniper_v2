#!/usr/bin/env python3
"""
rekap.py — Rekap semua trade dari log
Usage: python3 rekap.py
"""
import re
from collections import defaultdict

LOG_FILE = "rekap.log"

def parse_trades():
    buy_re  = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*BUY\|(.+?)\|([A-Za-z0-9]+)\|([0-9.e+-]+)\|([0-9.]+)')
    sell_re = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*SELL\|(.+?)\|([A-Za-z0-9]+)\|([+-]?[0-9.]+)\|([+-]?[0-9.]+)\|(.+)')

    open_trades = {}
    completed   = []

    try:
        with open(LOG_FILE, 'r', errors='ignore') as f:
            lines = f.readlines()
    except FileNotFoundError:
        print(f"File {LOG_FILE} tidak ditemukan!")
        return []

    for line in lines:
        m = buy_re.search(line)
        if m:
            ts, name, addr, price, sol = m.groups()
            open_trades[name] = {
                'name':      name,
                'addr':      addr,
                'buy_time':  ts,
                'entry_sol': float(sol),
                'pnl_pct':   None,
                'pnl_usd':   None,
                'reason':    None,
                'sell_time': None,
            }
            continue

        m = sell_re.search(line)
        if m:
            ts, name, addr, pnl_pct, pnl_usd, reason = m.groups()
            if name in open_trades:
                t = open_trades.pop(name)
                t['sell_time'] = ts
                t['pnl_pct']   = float(pnl_pct)
                t['pnl_usd']   = float(pnl_usd)
                t['reason']    = reason.strip()
                completed.append(t)
            else:
                completed.append({
                    'name':      name,
                    'addr':      addr,
                    'buy_time':  '?',
                    'sell_time': ts,
                    'entry_sol': 0.01361,
                    'pnl_pct':   float(pnl_pct),
                    'pnl_usd':   float(pnl_usd),
                    'reason':    reason.strip(),
                })

    return completed


def show(trades):
    if not trades:
        print("Tidak ada trade ditemukan!")
        return

    by_hour = defaultdict(list)
    for t in trades:
        h = t['buy_time'][:13] if t['buy_time'] != '?' else t['sell_time'][:13]
        by_hour[h].append(t)

    wins = losses = be = 0
    total_pnl = 0.0

    print("\n" + "=" * 105)
    print(f"{'REKAP TRADE — Sniper Bot v2':^105}")
    print("=" * 105)
    print(f"{'#':<4} {'Token':<32} {'Buy':^8} {'Sell':^8} {'SOL':^7} {'PnL%':^9} {'PnL USD':^10} {'Alasan'}")
    print("-" * 105)

    idx = 1
    for hour in sorted(by_hour.keys()):
        htr  = by_hour[hour]
        hpnl = sum(t['pnl_usd'] or 0 for t in htr)
        print(f"\n  📅 {hour}:xx  ({len(htr)} trades | PnL: ${hpnl:+.2f})")
        print(f"  {'-' * 100}")

        for t in htr:
            p   = t['pnl_pct'] or 0
            u   = t['pnl_usd'] or 0
            total_pnl += u

            if p > 0:    wins += 1;    icon = "✅"
            elif p < 0:  losses += 1;  icon = "❌"
            else:        be += 1;      icon = "⚪"

            bt = t['buy_time'][11:19]  if t['buy_time'] != '?' else '?'
            st = t['sell_time'][11:19] if t['sell_time'] else '?'
            nm = t['name'][:30]
            rs = (t['reason'] or '')[:15]

            print(f"  {icon} {idx:<3} {nm:<32} {bt:^8} {st:^8} {t['entry_sol']:^7.4f} {p:^+9.2f} ${u:^9.2f} {rs}")
            idx += 1

    total = wins + losses + be
    wr    = wins / total * 100 if total else 0

    print("\n" + "=" * 105)
    print(f"  Total  : {total} trades")
    print(f"  ✅ Win  : {wins} ({wr:.1f}%)")
    print(f"  ❌ Loss : {losses} ({losses/total*100:.1f}%)" if total else "  ❌ Loss : 0")
    print(f"  ⚪ BE   : {be}")
    print(f"  Net PnL: ${total_pnl:+.2f}")
    if total:
        print(f"  Avg    : ${total_pnl/total:+.2f}/trade")
    print("=" * 105)


if __name__ == "__main__":
    trades = parse_trades()
    show(trades)

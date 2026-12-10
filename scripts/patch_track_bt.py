#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性补丁：给 track_update.py 加「横盘突破跟踪」（幂等，重跑会跳过已插入的部分）。"""
import io
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = os.path.join(ROOT, "scripts", "track_update.py")

CONSTS = '''HORIZONS = [0, 1, 2, 3, 5, 10, 15, 21]
BT_CACHE = os.path.join(RAW, "track-breakout-bars.json")
BT_HORIZONS = list(range(0, 14))
BT_KEEP = 160
BT_COUNT = 200
'''

FUNCS = '''
# ---------------------------------------------------------------- 横盘突破跟踪
# 信号来源：data/raw/breakout.json 的 days（逐日 flat=突破横盘 / high=创历史新高）
# 追踪口径：命中当日 = T+0，往后 13 个交易日为 T+1~T+13，每列是**当日涨跌幅**；
#           总收益 = T+0 至最新可得交易日收盘相对命中前一日收盘的累计涨幅。


def load_breakout_days():
    path = os.path.join(RAW, "breakout.json")
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception:  # noqa: BLE001
        return {}, "", 0
    return (d.get("days") or {}, str(d.get("date") or ""), int(d.get("backDays") or 0))


def bt_signals(days):
    out = []
    for day in sorted(days):
        pack = days[day] or {}
        for kind in ("flat", "high"):
            for r in ((pack.get(kind) or {}).get("rows") or []):
                code = str(r.get("c") or "")
                if not (len(code) == 6 and code.isdigit()):
                    continue
                out.append({
                    "d": day, "g": kind, "c": code, "n": r.get("n") or code,
                    "bd": r.get("days"), "amp": r.get("amp"), "drift": r.get("drift"),
                    "brk": r.get("brk"), "vol": r.get("vol"), "mv": r.get("mv"),
                    "pct": r.get("pct"), "from": r.get("from"), "to": r.get("to"),
                })
    return out


def bt_fetch(code):
    for fn in (tencent_bars, sina_bars):
        try:
            bars = fn(code, BT_COUNT)
        except Exception:  # noqa: BLE001
            continue
        if bars:
            return bars
    return None


def fetch_bt_many(codes, cache):
    fetched, failed = 0, []
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {pool.submit(bt_fetch, c): c for c in codes}
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                bars = fut.result()
            except Exception:  # noqa: BLE001
                failed.append(code)
                continue
            if not bars:
                failed.append(code)
                continue
            merged = dict(cache.get(code) or {})
            merged.update(bars)
            keep = sorted(merged)[-BT_KEEP:]
            cache[code] = {d: merged[d] for d in keep}
            fetched += 1
    return fetched, failed


def bt_compute(sig, bars):
    dates = sorted(bars or {})
    empty = {"status": "no_data", "seq": [None] * len(BT_HORIZONS),
             "total": None, "lastN": None, "lastDate": "", "base": None}
    if not dates or sig["d"] not in dates:
        return empty
    i = dates.index(sig["d"])
    if i == 0:
        return empty
    base = bars[dates[i - 1]]["close"]
    if not base or base <= 0:
        return empty
    seq, lastn = [], None
    for n in BT_HORIZONS:
        j = i + n
        if j < len(dates):
            prev = bars[dates[j - 1]]["close"]
            cur = bars[dates[j]]["close"]
            if prev and prev > 0:
                seq.append(round((cur / prev - 1) * 100, 2))
                lastn = n
                continue
        seq.append(None)
    if lastn is None:
        return empty
    total = round((bars[dates[i + lastn]]["close"] / base - 1) * 100, 2)
    return {"status": "ok", "seq": seq, "total": total, "lastN": lastn,
            "lastDate": dates[i + lastn], "base": round(base, 2)}


def bt_stats(rows):
    out = {}
    for n in BT_HORIZONS:
        vals = [r["seq"][n] for r in rows if r.get("seq") and r["seq"][n] is not None]
        if vals:
            out[str(n)] = {"n": len(vals),
                           "avg": round(sum(vals) / len(vals), 2),
                           "win": round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1)}
    return out


def build_breakout_track(offline):
    days, asof, back = load_breakout_days()
    sigs = bt_signals(days)
    if not sigs:
        return None
    cache = {}
    if os.path.exists(BT_CACHE):
        try:
            with open(BT_CACHE, encoding="utf-8") as fh:
                cache = json.load(fh)
        except Exception:  # noqa: BLE001
            cache = {}
    codes = sorted({s["c"] for s in sigs})
    fetched, failed = 0, []
    if not offline:
        fetched, failed = fetch_bt_many(codes, cache)
        os.makedirs(RAW, exist_ok=True)
        tmp = BT_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, BT_CACHE)
    rows = []
    for s in sigs:
        info = bt_compute(s, cache.get(s["c"]) or {})
        r = dict(s)
        r.update(info)
        rows.append(r)
    groups = {}
    for kind, title in (("flat", "突破横盘"), ("high", "创历史新高")):
        sub = [r for r in rows if r["g"] == kind]
        sub.sort(key=lambda r: (r["d"], r["brk"] if r["brk"] is not None else (r["pct"] or 0)))
        sub.reverse()
        groups[kind] = {"key": kind, "title": title, "total": len(sub),
                        "days": len({r["d"] for r in sub}),
                        "stats": bt_stats(sub),
                        "rows": sub}
    return {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "asOf": asof, "backDays": back,
        "signalDays": len({s["d"] for s in sigs}),
        "horizons": BT_HORIZONS, "groups": groups,
        "fetched": fetched, "failed": len(failed),
        "note": "T+0 为命中当日（监测抓到）的涨跌幅，T+1~T+13 是之后每个交易日的涨跌幅；"
                "总收益 = T+0 至最新可得交易日收盘的累计涨幅（等于各日涨跌幅连乘，基准是命中前一日收盘）；"
                "价格均用腾讯前复权；停牌无成交的日子在该股序列里顺延。",
    }


def main(argv):'''

PAYLOAD_ANCHOR = "    # 写前端数据（js + json）"
PAYLOAD_ADD = '''    bt = build_breakout_track(offline)
    if bt:
        payload["breakout"] = bt

'''


def main():
    with io.open(TARGET, encoding="utf-8") as fh:
        src = fh.read()
    changed = []

    if "BT_HORIZONS" not in src:
        old = "HORIZONS = [0, 1, 2, 3, 5, 10, 15, 21]\n"
        assert old in src, "找不到 HORIZONS 常量"
        src = src.replace(old, CONSTS, 1)
        changed.append("consts")

    if "def build_breakout_track(" not in src:
        old = "def main(argv):"
        assert old in src, "找不到 main 定义"
        src = src.replace(old, FUNCS, 1)
        changed.append("funcs")

    if 'payload["breakout"] = bt' not in src:
        assert PAYLOAD_ANCHOR in src, "找不到 payload 落盘锚点"
        src = src.replace(PAYLOAD_ANCHOR, PAYLOAD_ADD + PAYLOAD_ANCHOR, 1)
        changed.append("payload")

    with io.open(TARGET, "w", encoding="utf-8") as fh:
        fh.write(src)
    print("patched:", changed or "already up to date")


if __name__ == "__main__":
    main()
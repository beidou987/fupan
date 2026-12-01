#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据跟踪：把「大数据-个股」的每日 Top10 当作信号，次日开盘买入，追踪 T+0 ~ T+21 收益。

口径
----
- 信号日 D = 榜单日期（收盘后生成）
- 买入日 B = D 之后第一个交易日；买入价 = B 开盘价（前复权）
- T+N   = B 之后第 N 个交易日收盘卖出（N=0 即 B 日收盘；A 股 T+1，当日不可卖，仅作浮动参考）
- 收益   = 收盘 / 开盘 - 1；另给扣除双边 0.12% 的净收益
- 剔除   = B 日一字板（开盘=最高=最低）视为买不进，记 no_fill；B 日无数据记 pending

产出
----
- data/raw/track-daily.json  ：日线缓存 {code: {date: {open, high, low, close}}}，保留最近 90 个交易日
- app/data-track.json / app/data-track.js ：前端可用的信号、统计与进度

用法
----
python3 scripts/track_update.py            # 增量更新（读 app/data.json + 已有缓存）
python3 scripts/track_update.py --offline  # 只用缓存重算，不联网
"""
import json
import os
import sys
import time
from datetime import datetime

import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
RAW = os.path.join(ROOT, "data", "raw")
CACHE = os.path.join(RAW, "track-daily.json")

METRICS = ["mainflow", "attack", "inflow", "fund", "hot"]
BUCKETS = [("1-3", 1, 3), ("4-6", 4, 6), ("7-10", 7, 10)]
HORIZONS = [0, 1, 2, 3, 5, 10, 15, 21]
KEEP_DAYS = 90
FEE = 0.12  # 双边费用（%）

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def get_json(url, tries=1, timeout=8):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, timeout=timeout, headers=UA)
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i + 1 < tries:
                time.sleep(1 + i)
    raise RuntimeError(str(last))


def sym_of(code):
    if code.startswith(("6", "9")):
        return "sh" + code
    if code.startswith(("0", "3")):
        return "sz" + code
    if code.startswith(("8", "4")):
        return "bj" + code
    return None


def tencent_bars(code, count=60):
    sym = sym_of(code)
    if not sym:
        raise RuntimeError("未知代码")
    d = get_json("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,%d,qfq" % (sym, count))
    node = ((d.get("data") or {}).get(sym) or {})
    rows = node.get("qfqday") or node.get("day") or []
    out = {}
    for p in rows:
        if len(p) < 5:
            continue
        out[p[0]] = {"open": float(p[1]), "close": float(p[2]), "high": float(p[3]), "low": float(p[4])}
    if not out:
        raise RuntimeError("腾讯日线为空")
    return out


def sina_bars(code, count=60):
    sym = sym_of(code)
    if not sym:
        raise RuntimeError("未知代码")
    d = get_json(
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
        "?symbol=%s&scale=240&ma=no&datalen=%d" % (sym, count)
    )
    out = {}
    for p in d or []:
        try:
            out[p["day"]] = {"open": float(p["open"]), "close": float(p["close"]),
                             "high": float(p["high"]), "low": float(p["low"])}
        except (KeyError, TypeError, ValueError):
            continue
    if not out:
        raise RuntimeError("新浪日线为空")
    return out


def fetch_bars(code):
    """腾讯前复权优先（含开盘价），新浪兜底（不复权，标 adj=none）。"""
    for fn, adj in ((tencent_bars, "qfq"), (sina_bars, "none")):
        try:
            bars = fn(code)
            return bars, adj
        except Exception:  # noqa: BLE001
            continue
    return None, None


FETCH_BUDGET = 300  # 秒；超过后余下股票跳过，避免 Actions 被上游 501 拖死


def fetch_many(codes, cache):
    """并发抓日线（8 线程），单只最多走 2 个源、每次 8s，整体最多 5 分钟。"""
    fetched, failed = 0, []
    started = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_bars, c): c for c in codes}
        for fut in as_completed(futures):
            code, bars, adj = None, None, None
            try:
                code, (bars, adj) = futures[fut], fut.result()
            except Exception:  # noqa: BLE001
                failed.append(futures[fut])
                continue
            if not bars or time.time() - started > FETCH_BUDGET:
                failed.append(code)
                continue
            merged = dict(cache.get(code) or {})
            merged.update(bars)
            keep = sorted(merged)[-KEEP_DAYS:]
            cache[code] = {d: merged[d] for d in keep}
            if adj == "none":
                cache.setdefault("_adj", {})[code] = "none"
            fetched += 1
    return fetched, failed


def collect_signals(data):
    """从 app/data.json 的 bigdata.byDate 里取个股维度各指标 Top10。"""
    sig = []
    bd = data.get("bigdata") or {}
    by = bd.get("byDate") or {}
    for day in sorted(by):
        pack = (by[day] or {}).get("stock") or {}
        for m in METRICS:
            rows = pack.get(m) or []
            for i, r in enumerate(rows, 1):
                sub = str(r.get("sub") or "")
                code = sub.split("·")[0].strip()
                if not (len(code) == 6 and code.isdigit()):
                    continue
                sig.append({
                    "d": day, "m": m, "rank": i, "code": code,
                    "name": r.get("name") or code,
                    "value": r.get("value"),
                })
    return sig


def latest_market_day(data):
    dates = data.get("dates") or []
    return dates[-1] if dates else ""


def compute(sig, bars, today, now_hm):
    """算一条信号的买入价与各持有期收益。"""
    s = bars or {}
    dates = sorted(s)
    after = [d for d in dates if d > sig["d"]]
    if not after:
        return {"status": "pending", "entryDate": "", "entry": None, "rets": {}}
    b = after[0]
    # 当日未收盘时不算作已买入
    if b == today and now_hm < "15:05":
        return {"status": "pending", "entryDate": "", "entry": None, "rets": {}}
    row = s[b]
    entry = row["open"]
    if entry <= 0:
        return {"status": "halt", "entryDate": b, "entry": None, "rets": {}}
    one_word = abs(row["high"] - row["low"]) < 1e-9 and abs(row["open"] - row["close"]) < 1e-9
    idx = dates.index(b)
    rets = {}
    for n in HORIZONS:
        j = idx + n
        if j < len(dates):
            rets[str(n)] = round((s[dates[j]]["close"] / entry - 1) * 100, 2)
    status = "no_fill" if one_word else "ok"
    return {"status": status, "entryDate": b, "entry": round(entry, 2), "rets": rets}


def agg(rows, horizon):
    vals = []
    for r in rows:
        if r["status"] != "ok":
            continue
        v = r["rets"].get(str(horizon))
        if v is None:
            continue
        vals.append(v)
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    mid = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
    win = sum(1 for v in vals if v > 0) / n * 100
    avg = sum(vals) / n
    return {"n": n, "avg": round(avg, 2), "median": round(mid, 2),
            "win": round(win, 1), "net": round(avg - FEE, 2)}


def stats_block(signals, dedup=False):
    pool = signals
    if dedup:
        seen, keep = set(), []
        for r in sorted(signals, key=lambda x: (x["d"], x["code"], x["rank"])):
            k = (r["d"], r["code"])
            if k in seen:
                continue
            seen.add(k)
            keep.append(r)
        pool = keep
    out = {}
    for h in HORIZONS:
        by_metric = {}
        for m in METRICS:
            bucket = {}
            for name, lo, hi in BUCKETS:
                rows = [r for r in pool if r["m"] == m and lo <= r["rank"] <= hi]
                a = agg(rows, h)
                if a:
                    bucket[name] = a
            by_metric[m] = bucket
        out[str(h)] = by_metric
    return out


def main(argv):
    offline = "--offline" in argv
    data_path = os.path.join(APP, "data.json")
    if not os.path.exists(data_path):
        print("缺少 app/data.json，先跑 market_update.py")
        return 1
    data = json.load(open(data_path, encoding="utf-8"))
    signals = collect_signals(data)
    if not signals:
        print("没有可用信号（bigdata.byDate 为空）")
        return 1

    cache = {}
    if os.path.exists(CACHE):
        try:
            cache = json.load(open(CACHE, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}

    codes = sorted({s["code"] for s in signals})
    today = datetime.now().strftime("%Y-%m-%d")
    now_hm = datetime.now().strftime("%H:%M")
    fetched, failed = 0, []

    if not offline:
        fetched, failed = fetch_many(codes, cache)

    # 落盘缓存
    os.makedirs(RAW, exist_ok=True)
    tmp = CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, CACHE)

    rows = []
    for s in signals:
        info = compute(s, cache.get(s["code"]) or {}, today, now_hm)
        r = dict(s)
        r.update(info)
        rows.append(r)

    # 进度
    ok_rows = [r for r in rows if r["status"] == "ok"]
    max_h = 0
    for r in ok_rows:
        for k in r["rets"]:
            max_h = max(max_h, int(k))
    progress = {
        "signalDays": len({r["d"] for r in rows}),
        "targetDays": 22,
        "maxHorizon": max_h,
        "signals": len(rows),
        "okSignals": len(ok_rows),
        "noFill": sum(1 for r in rows if r["status"] == "no_fill"),
        "pending": sum(1 for r in rows if r["status"] == "pending"),
        "stocks": len({r["code"] for r in rows}),
        "latestBar": max((max((cache.get(c) or {}).keys()) for c in codes if cache.get(c)), default=""),
    }

    payload = {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "metrics": [{"key": m["key"], "title": m["title"], "unit": m["unit"]}
                    for m in (data.get("bigdata") or {}).get("stockMetrics") or [] if m.get("available")],
        "buckets": [{"key": k, "from": lo, "to": hi} for k, lo, hi in BUCKETS],
        "horizons": HORIZONS,
        "fee": FEE,
        "stats": stats_block(rows),
        "statsDedup": stats_block(rows, dedup=True),
        "progress": progress,
        "signals": rows,
        "note": "T+0 为买入当日收盘的浮动收益，A 股 T+1 当日不可卖出；一字板视为买不进，不计入收益。",
    }

    # 写前端数据（js + json）
    js = "window.TRACK_DATA = " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n"
    for name in ("data-track.js", "data-track.json"):
        path = os.path.join(APP, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(js if name.endswith(".js") else json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp, path)

    print("信号 %d 条（%d 只股票 / %d 个信号日）｜可算 %d 条｜最新可算 T+%d"
          % (progress["signals"], progress["stocks"], progress["signalDays"],
             progress["okSignals"], progress["maxHorizon"]))
    print("一字板买不进 %d 条｜待买入 %d 条｜日线抓取 %d 只，失败 %d 只%s"
          % (progress["noFill"], progress["pending"], fetched, len(failed),
             ("（%s…）" % ",".join(failed[:6])) if failed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
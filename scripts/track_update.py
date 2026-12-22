#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据跟踪：把「大数据-个股」的每日 Top10 当作信号，次日开盘买入，追踪 T+0 ~ T+21 收益。

口径
----
- 信号日 D = 榜单日期（收盘后生成）
- 买入日 B = D 之后第一个交易日；买入价 = B 开盘价（前复权）
- T+N   = B 之后第 N 个交易日收盘卖出（N=0 即 B 日收盘；A 股 T+1，当日不可卖，仅作浮动参考）
- 收益   = 收盘 / 开盘 - 1；另给扣除双边 0.12% 的净收益
- 总盈利 = 买入价 → 最新交易日收盘的累计收益（即已能算到的最后一个 T+N）
- 流通市值 = 腾讯快照字段 44（亿元）；取不到时用 app/data.json 的涨停快照补齐
- 剔除   = B 日一字板（开盘=最高=最低）视为买不进，记 no_fill；B 日无数据记 pending

产出
----
- data/raw/track-daily.json  ：日线缓存 {code: {date: {open, high, low, close}}}，保留最近 90 个交易日
- app/data-track.json / app/data-track.js ：前端可用的信号、统计、洞察与进度

用法
----
python3 scripts/track_update.py            # 增量更新（读 app/data.json + 已有缓存）
python3 scripts/track_update.py --offline  # 只用缓存重算，不联网（市值沿用上次落盘值）
"""
import json
import os
import sys
import time
from datetime import datetime

import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

from build_insight import build_payload

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
RAW = os.path.join(ROOT, "data", "raw")
CACHE = os.path.join(RAW, "track-daily.json")
MCAP_CACHE = os.path.join(RAW, "track-mcap.json")
HIST = os.path.join(RAW, "track-insight-history.json")
SIG_ARCHIVE = os.path.join(RAW, "track-signals.json")

METRICS = ["mainflow", "attack", "inflow", "fund", "hot"]
BUCKETS = [("1-3", 1, 3), ("4-6", 4, 6), ("7-10", 7, 10)]
MCAP_BANDS = [("<50亿", 0, 50), ("50-100亿", 50, 100), ("100-300亿", 100, 300), (">300亿", 300, 1e9)]
HORIZONS = list(range(0, 22))
BT_CACHE = os.path.join(RAW, "track-breakout-bars.json")
BT_HORIZONS = list(range(0, 31))
BT_KEEP = 160
BT_COUNT = 200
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


def qq_sym(code):
    return sym_of(code)


def fetch_mcap(codes, hint):
    """流通市值（亿元）：腾讯快照字段 44 优先，缺失用 data.json 涨停快照兜底。"""
    out = {}
    for c in codes:
        v = (hint.get(c) or {}).get("floatMv")
        if v:
            out[c] = round(float(v), 1)
    todo = [c for c in codes if c not in out and qq_sym(c)]
    for i in range(0, len(todo), 40):
        batch = todo[i:i + 40]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(qq_sym(c) for c in batch),
                             timeout=8, headers=UA)
            r.encoding = "gbk"
            for line in r.text.split(";"):
                if '="' not in line:
                    continue
                body = line.split('="', 1)[1].strip().strip('"')
                f = body.split("~")
                if len(f) < 46:
                    continue
                code = f[2]
                if code in batch and f[44]:
                    try:
                        out[code] = round(float(f[44]), 1)
                    except ValueError:
                        pass
        except Exception:  # noqa: BLE001
            continue
    return out


def load_archive():
    """信号归档：{日期: {指标: {代码: {rank, name, value}}}}。

    为什么要有归档：app/data.json 的 bigdata 只保留最近 3 个交易日，数据跟踪若每天只从
    这 3 天重建信号，信号日会随窗口滚动一起消失（11-27 的信号就是这么丢的）。
    归档只追加、不删除，旧信号日永远保留，T+N 收益随日线缓存继续推进。
    """
    if os.path.exists(SIG_ARCHIVE):
        try:
            with open(SIG_ARCHIVE, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_archive(arch):
    os.makedirs(RAW, exist_ok=True)
    keep = {d: arch[d] for d in sorted(arch)[-KEEP_DAYS * 2:]}
    tmp = SIG_ARCHIVE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(keep, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, SIG_ARCHIVE)
    return keep


def collect_signals(data):
    """把 bigdata.byDate 当前窗口里的个股 Top10 并入归档，返回归档里的全部信号。"""
    arch = load_archive()
    by = (data.get("bigdata") or {}).get("byDate") or {}
    for day in sorted(by):
        pack = (by[day] or {}).get("stock") or {}
        slot = arch.setdefault(day, {})
        for m in METRICS:
            rows = pack.get(m) or []
            if not rows:
                continue
            items = slot.setdefault(m, {})
            for i, r in enumerate(rows, 1):
                sub = str(r.get("sub") or "")
                code = sub.split("·")[0].strip()
                if not (len(code) == 6 and code.isdigit()):
                    continue
                items[code] = {"rank": i, "name": r.get("name") or code,
                               "value": r.get("value")}
    arch = save_archive(arch)
    sig = []
    for day in sorted(arch):
        for m in METRICS:
            for code, it in ((arch[day] or {}).get(m) or {}).items():
                sig.append({"d": day, "m": m, "rank": int(it.get("rank") or 0),
                            "code": code, "name": it.get("name") or code,
                            "value": it.get("value")})
    sig.sort(key=lambda s: (s["d"], METRICS.index(s["m"]), s["rank"]))
    return sig


def clip_bars(bars, cutoff):
    """只保留核心 dataDate 及之前的日线，防止盘中/未来数据污染跟踪。"""
    if not cutoff:
        return dict(bars or {})
    return {d: v for d, v in (bars or {}).items() if str(d) <= str(cutoff)}


def compute(sig, bars, today, now_hm):
    """算一条信号的买入价、各持有期收益与「总盈利」（买入 → 最新收盘）。"""
    s = bars or {}
    dates = sorted(s)
    after = [d for d in dates if d > sig["d"]]
    if not after:
        return {"status": "pending", "entryDate": "", "entry": None, "rets": {},
                "totalRet": None, "totalDays": None, "lastDate": "", "retDates": {}}
    b = after[0]
    # 当日未收盘时不算作已买入
    if b == today and now_hm < "15:05":
        return {"status": "pending", "entryDate": "", "entry": None, "rets": {},
                "totalRet": None, "totalDays": None, "lastDate": "", "retDates": {}}
    row = s[b]
    entry = row["open"]
    if entry <= 0:
        return {"status": "halt", "entryDate": b, "entry": None, "rets": {},
                "totalRet": None, "totalDays": None, "lastDate": "", "retDates": {}}
    one_word = abs(row["high"] - row["low"]) < 1e-9 and abs(row["open"] - row["close"]) < 1e-9
    idx = dates.index(b)
    rets = {}
    ret_dates = {}
    for n in HORIZONS:
        j = idx + n
        if j < len(dates):
            rets[str(n)] = round((s[dates[j]]["close"] / entry - 1) * 100, 2)
            ret_dates[str(n)] = dates[j]
    status = "no_fill" if one_word else "ok"
    last_n = max(int(k) for k in rets) if rets else None
    total = rets.get(str(last_n)) if last_n is not None else None
    return {
        "status": status, "entryDate": b, "entry": round(entry, 2), "rets": rets,
        "totalRet": total, "totalDays": last_n,
        "lastDate": dates[idx + last_n] if last_n is not None else "",
        "retDates": ret_dates,
    }


def agg_vals(vals):
    if not vals:
        return None
    vals = sorted(vals)
    n = len(vals)
    mid = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
    win = sum(1 for v in vals if v > 0) / n * 100
    avg = sum(vals) / n
    return {"n": n, "avg": round(avg, 2), "median": round(mid, 2),
            "win": round(win, 1), "net": round(avg - FEE, 2)}


def agg(rows, horizon):
    vals = [r["rets"][str(horizon)] for r in rows
            if r["status"] == "ok" and r["rets"].get(str(horizon)) is not None]
    return agg_vals(vals)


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


def band_of(mcap):
    if mcap is None:
        return None
    for name, lo, hi in MCAP_BANDS:
        if lo <= mcap < hi:
            return name
    return None


def horizons_with(rows, min_n=5):
    """返回有足够样本的持有期列表（按 T+N 升序）。"""
    out = []
    for h in HORIZONS:
        a = agg(rows, h)
        if a and a["n"] >= min_n:
            out.append((h, a))
    return out


def build_insight(rows, metric_titles, latest_day):
    ok = [r for r in rows if r["status"] == "ok"]
    sample = {
        "signals": len(rows), "stocks": len({r["code"] for r in rows}),
        "days": len({r["d"] for r in rows}), "ok": len(ok),
        "maxHorizon": max([int(k) for r in ok for k in r["rets"]], default=0),
        "fee": FEE, "latestDay": latest_day,
    }
    by_horizon = {}
    for h in HORIZONS:
        a = agg(ok, h)
        if a:
            by_horizon[str(h)] = a
    by_metric = {}
    for m in METRICS:
        block = {}
        for h in HORIZONS:
            a = agg([r for r in ok if r["m"] == m], h)
            if a:
                block[str(h)] = a
        by_metric[m] = block
    by_rank = {}
    for name, lo, hi in BUCKETS:
        block = {}
        for h in HORIZONS:
            a = agg([r for r in ok if lo <= r["rank"] <= hi], h)
            if a:
                block[str(h)] = a
        by_rank[name] = block
    by_mcap = {}
    for name, _lo, _hi in MCAP_BANDS:
        block = {}
        for h in HORIZONS:
            a = agg([r for r in ok if r["band"] == name], h)
            if a:
                block[str(h)] = a
        by_mcap[name] = block

    # 同一股票同一信号日出现在多个指标榜单（重叠信号）vs 只出现一次
    seen = {}
    for r in ok:
        seen[(r["d"], r["code"])] = seen.get((r["d"], r["code"]), 0) + 1
    multi = [r for r in ok if seen.get((r["d"], r["code"]), 0) >= 2]
    single = [r for r in ok if seen.get((r["d"], r["code"]), 0) == 1]
    overlap = {}
    for tag, part in (("multi", multi), ("single", single)):
        block = {}
        for h in HORIZONS:
            a = agg(part, h)
            if a:
                block[str(h)] = a
        overlap[tag] = {"n_rows": len(part), "by": block}

    champion = {}
    for tag, cond in (("rank1", lambda r: r["rank"] == 1), ("rest", lambda r: r["rank"] > 1)):
        part = [r for r in ok if cond(r)]
        block = {}
        for h in HORIZONS:
            a = agg(part, h)
            if a:
                block[str(h)] = a
        champion[tag] = block

    # 选「表现最好」的持有期（样本 ≥5、均值最高）
    hs = horizons_with(ok)
    best_h = max(hs, key=lambda x: x[1]["avg"])[0] if hs else None

    def pick_block(block_map, min_n=4):
        if best_h is None:
            return None, None
        best_name, best_v = None, None
        for name, block in block_map.items():
            a = block.get(str(best_h))
            if not a or a["n"] < min_n:
                continue
            if best_v is None or a["avg"] > best_v["avg"]:
                best_name, best_v = name, a
        return best_name, best_v

    best_metric, best_metric_v = pick_block(by_metric)
    best_rank, best_rank_v = pick_block(by_rank)
    best_band, best_band_v = pick_block(by_mcap)

    # 买入时点：T+0（开盘买入 → 当日收盘）
    t0 = by_horizon.get("0")
    buy_timing = None
    if t0:
        buy_timing = {"n": t0["n"], "win": t0["win"], "avg": t0["avg"], "median": t0["median"]}

    conclusion, warn = [], None
    H = ("T+%d" % best_h) if best_h is not None else "—"

    def title_of(m):
        return metric_titles.get(m, m)

    if best_h is None:
        warn = "样本还太少（满 5 条同持有期收益才算一组），暂时只能看明细，给不出稳健结论。"
    else:
        best_v = dict(hs)[best_h]
        t0v = by_horizon.get("0")
        mx = sample["maxHorizon"]
        if best_h >= mx:
            tail = "样本里持有越久越高，但也只到 T+%d，不能直接外推到 T+21" % mx
        else:
            tail = "并非拿得越久越好，T+%d 之后开始回落" % mx
        conclusion.append({
            "key": "horizon",
            "text": "持有期：%s 均值 %+.2f%%、胜率 %.0f%%（n=%d），%s%s"
                    % (H, best_v["avg"], best_v["win"], best_v["n"], tail,
                       ("；T+0 只有 %+.2f%%（n=%d）" % (t0v["avg"], t0v["n"])) if t0v and best_h != 0 else ""),
            "tone": "up" if best_v["avg"] > 0 else "down",
        })
        if best_metric_v:
            ranked = sorted([(k, v) for k, v in
                             ((m, (by_metric[m] or {}).get(str(best_h))) for m in METRICS) if v and v["n"] >= 4],
                            key=lambda x: -x[1]["avg"])
            lead = ("%d 个指标里最靠前" % len(ranked)) if len(ranked) >= 3 else \
                   ("目前有 %s 样本的只有 %s" % (H, "、".join(title_of(k) for k, _ in ranked)))
            worst_m = ranked[-1] if len(ranked) > 1 else None
            conclusion.append({
                "key": "metric",
                "text": "指标：%s 信号在 %s 上均值 %+.2f%%、胜率 %.0f%%（n=%d），%s%s"
                        % (title_of(best_metric), H, best_metric_v["avg"], best_metric_v["win"],
                           best_metric_v["n"], lead,
                           ("；最弱是 %s（%+.2f%%）" % (title_of(worst_m[0]), worst_m[1]["avg"])) if worst_m else ""),
                "tone": "up" if best_metric_v["avg"] > 0 else "down",
            })
        if best_rank_v:
            conclusion.append({
                "key": "rank",
                "text": "名次：%s 名区间 %s 均值 %+.2f%%、胜率 %.0f%%（n=%d）%s"
                        % (best_rank, H, best_rank_v["avg"], best_rank_v["win"], best_rank_v["n"],
                           "，名次越靠前越有效" if best_rank == "1-3" else ""),
                "tone": "up" if best_rank_v["avg"] > 0 else "down",
            })
        if best_band_v:
            conclusion.append({
                "key": "mcap",
                "text": "市值：流通市值 %s 这一档最好，%s 均值 %+.2f%%、胜率 %.0f%%（n=%d）"
                        % (best_band, H, best_band_v["avg"], best_band_v["win"], best_band_v["n"]),
                "tone": "up" if best_band_v["avg"] > 0 else "down",
            })
        ov = overlap.get("multi", {}).get("by", {}).get(str(best_h))
        ov1 = overlap.get("single", {}).get("by", {}).get(str(best_h))
        if ov and ov1:
            conclusion.append({
                "key": "overlap",
                "text": "重叠信号：同一只股票当天同时上多个榜（%d 条）均值 %+.2f%%、胜率 %.0f%%；只上一次榜的（%d 条）%+.2f%%%s"
                        % (ov["n"], ov["avg"], ov["win"], ov1["n"], ov1["avg"],
                           "，多指标共振更值得跟" if ov["avg"] > ov1["avg"] else "，重叠并没有额外优势"),
                "tone": "up" if ov["avg"] > ov1["avg"] else "flat",
            })
        if buy_timing and buy_timing["n"] >= 10:
            conclusion.append({
                "key": "entry",
                "text": "买入：按信号次日开盘价买入，当日收盘平均 %+.2f%%、下跌占比 %.0f%%（n=%d）%s"
                        % (buy_timing["avg"], 100 - buy_timing["win"], buy_timing["n"],
                           "，开盘追高当日容易被砸，等回踩再买更划算" if buy_timing["avg"] < -0.5
                           else "，开盘直接买当日多数能站住"),
                "tone": "down" if buy_timing["avg"] < 0 else "up",
            })
        warn = ("只有 %d 个信号日、%d 条信号，能算到 %s，样本偏小；结论会随交易日快速变化，"
                "且未考虑涨跌停无法卖出、流动性、手续费之外的成本。" % (sample["days"], sample["signals"], H))

    # 当前可跟踪的候选：最新信号日里命中「最优指标 / 最优名次」的股票
    picks = []
    rank_lo, rank_hi = next(((lo, hi) for n, lo, hi in BUCKETS if n == best_rank), (0, 0))
    if best_h is not None:
        pool = [r for r in rows if r["d"] == latest_day and r["status"] in ("ok", "pending")]
        pool.sort(key=lambda r: (
            0 if r["m"] == best_metric else 1,
            0 if rank_lo <= r["rank"] <= rank_hi else 1,
            0 if r["band"] == best_band else 1,
            r["rank"]))
        for r in pool:
            if len(picks) >= 5:
                break
            if not (rank_lo <= r["rank"] <= rank_hi) and r["m"] != best_metric:
                continue
            picks.append({
                "code": r["code"], "name": r["name"], "d": r["d"], "m": r["m"],
                "rank": r["rank"], "value": r["value"], "mcap": r["mcap"], "band": r["band"],
                "status": r["status"], "entry": r["entry"], "entryDate": r["entryDate"],
                "t0": r["rets"].get("0"), "totalRet": r["totalRet"], "totalDays": r["totalDays"],
                "hit": " · ".join([x for x in [
                    "最优指标" if r["m"] == best_metric else "",
                    "最优名次" if rank_lo and rank_lo <= r["rank"] <= rank_hi else "",
                    "最优市值" if r["band"] == best_band else ""] if x]),
            })

    # 已买入但按最优持有期还没到卖点的（给出「还需持有几个交易日」）
    holding = []
    if best_h is not None and best_h > 0:
        for r in sorted([x for x in ok if x["totalDays"] is not None and x["totalDays"] < best_h],
                        key=lambda x: (x["entryDate"], x["rank"])):
            if len(holding) >= 6:
                break
            holding.append({
                "code": r["code"], "name": r["name"], "d": r["d"], "m": r["m"], "rank": r["rank"],
                "mcap": r["mcap"], "band": r["band"], "entry": r["entry"], "entryDate": r["entryDate"],
                "totalDays": r["totalDays"], "left": best_h - r["totalDays"], "totalRet": r["totalRet"],
            })

    return {
        "holding": holding,
        "sample": sample,
        "byHorizon": by_horizon,
        "byMetric": by_metric,
        "byRank": by_rank,
        "byMcap": by_mcap,
        "overlap": overlap,
        "champion": champion,
        "best": {
            "horizon": best_h, "metric": best_metric, "rank": best_rank, "mcap": best_band,
            "metricAvg": (best_metric_v or {}).get("avg"), "metricWin": (best_metric_v or {}).get("win"),
            "metricN": (best_metric_v or {}).get("n"),
        },
        "buyTiming": buy_timing,
        "picks": picks,
        "conclusion": conclusion,
        "warn": warn,
    }


# ---------------------------------------------------------------- 洞察历史归档
def slim(block):
    """只保留 n / avg / win，控制归档体积（交叉表按持有期）。"""
    out = {}
    for k, v in (block or {}).items():
        if v:
            out[k] = {"n": v.get("n"), "avg": v.get("avg"), "win": v.get("win")}
    return out


def snapshot_of(insight):
    """把当天洞察压成精简快照，供历史比较。"""
    b = insight.get("best") or {}
    h = b.get("horizon")
    hs = str(h) if h is not None else None
    by_h = slim(insight.get("byHorizon"))
    by_m = {m: slim(blk) for m, blk in (insight.get("byMetric") or {}).items()}
    by_r = {k: slim(blk) for k, blk in (insight.get("byRank") or {}).items()}
    by_mc = {k: slim(blk) for k, blk in (insight.get("byMcap") or {}).items()}
    ov = {tag: slim((v or {}).get("by")) for tag, v in (insight.get("overlap") or {}).items()}
    bt = insight.get("buyTiming") or {}

    def at_h(block):
        """按当前最优持有期取该分组的聚合值。"""
        if not hs:
            return {}
        return ((block or {}).get(hs) or {})

    avgs = {
        "horizon": by_h.get(hs, {}).get("avg"),
        "metric": at_h(by_m.get(b.get("metric"))).get("avg"),
        "rank": at_h(by_r.get(b.get("rank"))).get("avg"),
        "mcap": at_h(by_mc.get(b.get("mcap"))).get("avg"),
        "overlap": at_h(ov.get("multi")).get("avg"),
        "entry": bt.get("avg"),
    }
    wins = {
        "horizon": by_h.get(hs, {}).get("win"),
        "metric": at_h(by_m.get(b.get("metric"))).get("win"),
        "rank": at_h(by_r.get(b.get("rank"))).get("win"),
        "mcap": at_h(by_mc.get(b.get("mcap"))).get("win"),
    }
    return {
        "sample": {k: insight["sample"].get(k) for k in ("signals", "stocks", "days", "ok", "maxHorizon")},
        "best": {"horizon": h, "metric": b.get("metric"), "rank": b.get("rank"), "mcap": b.get("mcap")},
        "byHorizon": by_h, "byMetric": by_m, "byRank": by_r, "byMcap": by_mc,
        "overlap": ov,
        "buyTiming": {"n": bt.get("n"), "avg": bt.get("avg"), "win": bt.get("win")} if bt else None,
        "avgs": avgs, "wins": wins,
        "picks": [p.get("code") for p in (insight.get("picks") or [])],
        "holding": [x.get("code") for x in (insight.get("holding") or [])],
    }


def load_history():
    if os.path.exists(HIST):
        try:
            with open(HIST, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_history(snap, day):
    hist = load_history()
    hist[day] = snap
    hist = {d: hist[d] for d in sorted(hist)[-90:]}
    os.makedirs(RAW, exist_ok=True)
    tmp = HIST + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(hist, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, HIST)
    return hist


def attach_history(insight, hist, day):
    """给六条结论配「连续 N 天」与「较昨日 ±pt」，并附最近 10 天历史。"""
    keys = ("horizon", "metric", "rank", "mcap", "overlap", "entry")

    def pick(e, key):
        b = e.get("best") or {}
        if key in ("horizon", "metric", "rank", "mcap"):
            return b.get(key)
        hs = str(b.get("horizon"))
        if key == "overlap":
            m = ((e.get("overlap") or {}).get("multi") or {}).get(hs) or {}
            si = ((e.get("overlap") or {}).get("single") or {}).get(hs) or {}
            if m.get("avg") is None or si.get("avg") is None:
                return None
            return m["avg"] > si["avg"]
        v = (e.get("buyTiming") or {}).get("avg")
        return None if v is None else v > 0

    ds = sorted([d for d in hist if d <= day], reverse=True)
    streak = {}
    for k in keys:
        base = pick(hist.get(day) or {}, k)
        cnt = 0
        if base is not None:
            for d in ds:
                if pick(hist[d], k) == base:
                    cnt += 1
                else:
                    break
        streak[k] = cnt

    delta = {}
    asc = sorted([d for d in hist if d <= day])
    if len(asc) >= 2:
        prev = hist[asc[-2]].get("avgs") or {}
        cur = hist[asc[-1]].get("avgs") or {}
        for k in keys:
            a, b2 = prev.get(k), cur.get(k)
            if isinstance(a, (int, float)) and isinstance(b2, (int, float)):
                delta[k] = round(b2 - a, 2)

    rows = []
    for d in reversed(sorted(hist)[-10:]):
        e = hist[d]
        b = e.get("best") or {}
        hs = str(b.get("horizon"))
        rows.append({
            "d": d, "horizon": b.get("horizon"), "metric": b.get("metric"),
            "rank": b.get("rank"), "mcap": b.get("mcap"),
            "avg": (e.get("byHorizon") or {}).get(hs, {}).get("avg"),
            "win": (e.get("byHorizon") or {}).get(hs, {}).get("win"),
            "n": (e.get("byHorizon") or {}).get(hs, {}).get("n"),
            "picks": len(e.get("picks") or []),
        })
    insight["history"] = {"days": rows, "streak": streak, "delta": delta}
    return insight



# ---------------------------------------------------------------- 横盘突破跟踪
# 信号来源：data/raw/breakout.json 的 days（逐日 flat=突破横盘 / high=创历史新高）
# 追踪口径：命中当日 = T+0，往后 30 个交易日为 T+1~T+30，每列是**当日涨跌幅**；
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
             "seqDates": [None] * len(BT_HORIZONS),
             "total": None, "lastN": None, "lastDate": "", "base": None}
    if not dates or sig["d"] not in dates:
        return empty
    i = dates.index(sig["d"])
    if i == 0:
        return empty
    base = bars[dates[i - 1]]["close"]
    if not base or base <= 0:
        return empty
    seq, seq_dates, lastn = [], [], None
    for n in BT_HORIZONS:
        j = i + n
        if j < len(dates):
            prev = bars[dates[j - 1]]["close"]
            cur = bars[dates[j]]["close"]
            if prev and prev > 0:
                seq.append(round((cur / prev - 1) * 100, 2))
                seq_dates.append(dates[j])
                lastn = n
                continue
        seq.append(None)
        seq_dates.append(None)
    if lastn is None:
        return empty
    total = round((bars[dates[i + lastn]]["close"] / base - 1) * 100, 2)
    return {"status": "ok", "seq": seq, "seqDates": seq_dates, "total": total, "lastN": lastn,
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


def build_breakout_track(offline, cutoff=None):
    days, asof, back = load_breakout_days()
    if cutoff:
        days = {d: p for d, p in (days or {}).items() if str(d) <= str(cutoff)}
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
        info = bt_compute(s, clip_bars(cache.get(s["c"]) or {}, cutoff))
        r = dict(s)
        r.update(info)
        rows.append(r)
    groups = {}
    for kind, title in (("flat", "突破横盘"), ("high", "创历史新高")):
        sub = [r for r in rows if r["g"] == kind]
        raw_total = len(sub)
        # 同一只股票多次命中只保留最早一次：T+0 从首次命中日开始，后续 T+N 不被重复命中重置。
        firsts = {}
        for r in sub:
            cur = firsts.get(r["c"])
            if cur is None or str(r["d"]) < str(cur["d"]):
                firsts[r["c"]] = r
        sub = list(firsts.values())
        sub.sort(key=lambda r: (str(r["d"]),
                                r["brk"] if r["brk"] is not None else (r["pct"] or 0)),
                 reverse=True)
        groups[kind] = {"key": kind, "title": title,
                        "total": len(sub), "rawTotal": raw_total,
                        "days": len({r["d"] for r in sub}),
                        "stats": bt_stats(sub),
                        "rows": sub}
    return {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "asOf": min(asof, cutoff) if cutoff and asof else (cutoff or asof), "backDays": back,
        "signalDays": len({s["d"] for s in sigs}),
        "horizons": BT_HORIZONS, "groups": groups,
        "fetched": fetched, "failed": len(failed),
        "note": "同一只股票多次命中只保留最早一次（T+0 从首次命中日开始，后续 T+N 不被重复命中重置；表里一只股票一行，按 T+0 日期倒序）；T+0 为命中当日（监测抓到）的涨跌幅，T+1~T+30 是之后每个交易日的涨跌幅；"
                "总收益 = T+0 至最新可得交易日收盘的累计涨幅（等于各日涨跌幅连乘，基准是命中前一日收盘）；"
                "价格均用腾讯前复权；停牌无成交的日子在该股序列里顺延。",
    }


def main(argv):
    offline = "--offline" in argv
    data_path = os.path.join(APP, "data.json")
    if not os.path.exists(data_path):
        print("缺少 app/data.json，先跑 market_update.py")
        return 1
    data = json.load(open(data_path, encoding="utf-8"))
    cutoff = str(data.get("dataDate") or "")
    signals = collect_signals(data)
    if cutoff:
        signals = [s for s in signals if str(s.get("d")) <= cutoff]
    if not signals:
        print("没有可用信号（bigdata.byDate 为空）")
        return 1

    cache = {}
    if os.path.exists(CACHE):
        try:
            cache = json.load(open(CACHE, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}

    mcap_cache = {}
    if os.path.exists(MCAP_CACHE):
        try:
            mcap_cache = json.load(open(MCAP_CACHE, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            mcap_cache = {}

    codes = sorted({s["code"] for s in signals})
    today = datetime.now().strftime("%Y-%m-%d")
    now_hm = datetime.now().strftime("%H:%M")
    fetched, failed = 0, []

    if not offline:
        fetched, failed = fetch_many(codes, cache)
        mcap_cache.update(fetch_mcap(codes, data.get("stocks") or {}))
        os.makedirs(RAW, exist_ok=True)
        tmp = MCAP_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(mcap_cache, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, MCAP_CACHE)

    # 落盘缓存
    os.makedirs(RAW, exist_ok=True)
    tmp = CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, CACHE)

    rows = []
    for s in signals:
        info = compute(s, cache.get(s["code"]) or {}, today, now_hm)
        r = dict(s)
        r.update(info)
        mc = mcap_cache.get(s["code"])
        r["mcap"] = mc
        r["band"] = band_of(mc)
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
        "latestBar": max((max((d for d in (cache.get(c) or {}) if not cutoff or str(d) <= cutoff), default="") for c in codes if cache.get(c)), default=""),
        "mcapCovered": sum(1 for r in rows if r["mcap"] is not None),
    }

    metric_titles = {m["key"]: m["title"]
                     for m in (data.get("bigdata") or {}).get("stockMetrics") or [] if m.get("available")}
    latest_day = max({r["d"] for r in rows})
    insight = build_insight(rows, metric_titles, latest_day)
    insight_summary = insight
    hist = save_history(snapshot_of(insight), latest_day)
    attach_history(insight, hist, latest_day)

    payload = {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "metrics": [{"key": m["key"], "title": m["title"], "unit": m["unit"]}
                    for m in (data.get("bigdata") or {}).get("stockMetrics") or [] if m.get("available")],
        "buckets": [{"key": k, "from": lo, "to": hi} for k, lo, hi in BUCKETS],
        "mcapBands": [{"key": n, "from": lo, "to": (None if hi >= 1e9 else hi)} for n, lo, hi in MCAP_BANDS],
        "horizons": HORIZONS,
        "fee": FEE,
        "stats": stats_block(rows),
        "statsDedup": stats_block(rows, dedup=True),
        "progress": progress,
        "signals": rows,
        "insight": insight,
        "note": "T+0 为买入当日收盘的浮动收益，A 股 T+1 当日不可卖出；一字板视为买不进，不计入收益。"
                "流通市值取自腾讯快照（亿元），总盈利为买入价到最新收盘的累计收益。",
    }

    bt = None
    try:
        bt = build_breakout_track(offline, cutoff)
    except Exception as exc:  # noqa: BLE001
        print("横盘突破跟踪失败（保留上一版，不阻断数据跟踪）：%s" % exc)
    if bt:
        payload["breakout"] = bt
    else:
        try:
            old = json.load(open(os.path.join(APP, "data-track.json"), encoding="utf-8"))
            if old.get("breakout"):
                payload["breakout"] = old["breakout"]
                print("横盘突破跟踪沿用上一版：%s" % (old["breakout"].get("asOf") or "unknown"))
        except Exception:  # noqa: BLE001
            pass

    # 逐日洞察（放在同一份 data-track 里，随现有 workflow 的 git add 一起提交）
    try:
        daily_insight = build_payload(payload.get("breakout"))
        # 顶部“指标跟踪”的洞察要摘要，逐日视图要 byDate；两者必须共存
        merged_insight = dict(daily_insight)
        merged_insight.update(insight_summary)
        payload["insight"] = merged_insight
        print("洞察：摘要 + 逐日 Top3 已生成（%d 个信号日）" % len(merged_insight.get("dates") or []))
    except Exception as exc:
        print("洞察生成失败（保留数据跟踪摘要）：%s" % exc)

    # 兼容旧入口：只在拿到完整洞察包时同步，避免用摘要覆盖旧文件
    if payload.get("insight") and payload["insight"].get("window"):
        ins = json.dumps(payload["insight"], ensure_ascii=False, separators=(",", ":"))
        for name in ("data-insight.js", "data-insight.json"):
            path = os.path.join(APP, name)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(("window.INSIGHT_DATA = " + ins + ";\n") if name.endswith(".js") else ins)
            os.replace(tmp, path)

    # 写前端数据（js + json）
    js = "window.TRACK_DATA = " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n"
    for name in ("data-track.js", "data-track.json"):
        path = os.path.join(APP, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(js if name.endswith(".js") else json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp, path)

    print("信号 %d 条（%d 只股票 / %d 个信号日）｜可算 %d 条｜最新可算 T+%d｜市值覆盖 %d 条"
          % (progress["signals"], progress["stocks"], progress["signalDays"],
             progress["okSignals"], progress["maxHorizon"], progress["mcapCovered"]))
    print("一字板买不进 %d 条｜待买入 %d 条｜日线抓取 %d 只，失败 %d 只%s"
          % (progress["noFill"], progress["pending"], fetched, len(failed),
             ("（%s…）" % ",".join(failed[:6])) if failed else ""))
    print("洞察：最优持有期 T+%s ｜ 最优指标 %s ｜ 最优名次 %s ｜ 最优市值档 %s ｜ 候选 %d 只"
          % (insight["best"]["horizon"], insight["best"]["metric"], insight["best"]["rank"],
             insight["best"]["mcap"], len(insight["picks"])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
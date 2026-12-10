#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""横盘突破策略回测（突破横盘 / 创历史新高，近 1 年）。

口径（页面「口径」弹层同步写明）
------------------------------
- 信号：逐日按当日之前的数据重算，不使用未来信息。
  · 突破横盘：窗口 180/120/90/60 交易日取最长满足「振幅 ≤ 35% 且首尾收盘差 ≤ 15%」；
    当日收盘 ≥ 箱体最高 × 1.01 且成交量 ≥ 箱体均量 × 1.5。
  · 创历史新高：当日收盘 > 上市以来（不含当月）前复权月线最高价，上市满 12 个月。
- 买入：信号当日收盘价（前复权）等权买入；卖出：持有 N 个交易日收盘卖出。
- 持有期：1 / 3 / 5 / 10 / 13 个交易日；净收益扣双边 0.12%。
- 剔除：ST/*ST/退市、北交所与 B 股、当日成交额 < 2000 万（无法成交）。
- 不按市值筛选（历史市值不可得，用当前市值筛选会引入前视偏差），因此每日命中数
  多于线上榜单（线上另加 15–1500 亿流通市值筛选）。
- 组合净值：每个交易日等权买入当日全部命中，持有 5 个交易日，含双边 0.12% 成本；
  基准为上证指数（000001.SH）。

用法
----
python3 scripts/backtest_breakout.py --sample 300     # 小样本验证
python3 scripts/backtest_breakout.py                  # 全量（约 5–8 分钟）
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
APP = os.path.join(ROOT, "app")
OUT = os.path.join(RAW, "backtest.json")
MCAP_CACHE = os.path.join(RAW, "bt-mcap.json")

UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")}
CST = dt.timezone(dt.timedelta(hours=8))

WINDOWS = (180, 120, 90, 60)
AMP_MAX = 0.35
DRIFT_MAX = 0.15
BREAK_MIN = 1.01
VOL_RATIO = 1.5
HOLDS = (1, 3, 5, 10, 13)
MAIN_HOLD = 5
FEE = 0.12
MIN_AMOUNT = 2e7
COOLDOWN = 10          # 同一只股票同一类型信号的冷却期（交易日），避免把同一波重复计入
BACK_DAYS = 250
DAILY_COUNT = 560
MONTH_COUNT = 400
WORKERS = 18

MCAP_BANDS = (("<50亿", 0, 50), ("50-100亿", 50, 100),
              ("100-300亿", 100, 300), (">300亿", 300, 1e9))


def sym(code):
    if code[0] in "69":
        return "sh" + code
    if code[:2] in ("43", "83", "87", "92") or code[0] == "8":
        return "bj" + code
    return "sz" + code


def get_json(url, tries=2, timeout=10):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, timeout=timeout, headers=UA)
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i + 1 < tries:
                time.sleep(0.6 + i)
    raise RuntimeError(str(last))


def kline(code, period="day", count=DAILY_COUNT):
    """腾讯前复权 K 线 -> {"d": [日期], "c": [...], "h": [...], "l": [...], "v": [...]}"""
    s = sym(code)
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,%s,,,%d,qfq"
           % (s, period, count))
    js = get_json(url)
    node = (js.get("data") or {}).get(s) or {}
    rows = node.get(period) or node.get("qfq" + period) or []
    out = {"d": [], "o": [], "c": [], "h": [], "l": [], "v": []}
    for r in rows:
        if len(r) < 6:
            continue
        try:
            out["d"].append(str(r[0]))
            out["o"].append(float(r[1]))
            out["c"].append(float(r[2]))
            out["h"].append(float(r[3]))
            out["l"].append(float(r[4]))
            out["v"].append(float(r[5]))
        except (TypeError, ValueError):
            continue
    return out


def load_mcap_map(codes):
    """流通市值（亿元）：缓存 7 天内复用，否则用腾讯批量快照（字段 44）刷新。"""
    cur, ts = {}, ""
    if os.path.exists(MCAP_CACHE):
        try:
            d = json.load(open(MCAP_CACHE, encoding="utf-8"))
            cur = d.get("m") or {}
            ts = str(d.get("ts") or "")
        except Exception:  # noqa: BLE001
            pass
    fresh = False
    if ts:
        try:
            fresh = (dt.datetime.now(CST) - dt.datetime.fromisoformat(ts)).days < 7
        except Exception:  # noqa: BLE001
            fresh = False
    have = sum(1 for c in codes if cur.get(c))
    if fresh and have >= len(codes) * 0.95:
        print("流通市值用缓存 %d / %d" % (have, len(codes)), flush=True)
        return cur
    out = dict(cur)
    for i in range(0, len(codes), 40):
        batch = codes[i:i + 40]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(sym(c) for c in batch),
                             timeout=10, headers=UA)
            r.encoding = "gbk"
            for line in r.text.split(";"):
                if '="' not in line:
                    continue
                f = line.split('="', 1)[1].strip().strip('"').split("~")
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
    os.makedirs(RAW, exist_ok=True)
    with open(MCAP_CACHE, "w", encoding="utf-8") as fh:
        json.dump({"ts": dt.datetime.now(CST).isoformat(timespec="seconds"), "m": out},
                  fh, ensure_ascii=False)
    print("流通市值拉到 %d / %d" % (sum(1 for c in codes if out.get(c)), len(codes)), flush=True)
    return out


def load_universe():
    """股票池：东财资金流全市场清单（含名称与流通市值）。"""
    path = os.path.join(RAW, "flow-em.json")
    data = json.load(open(path, encoding="utf-8"))
    stocks = data.get("stocks") or {}
    out = {}
    for code, v in stocks.items():
        if not (len(code) == 6 and code.isdigit()):
            continue
        if code[0] in "48" or code[:2] in ("83", "87", "92"):
            continue                                   # 北交所
        name = str(v.get("n") or "").strip()
        if "ST" in name.upper() or "退" in name:
            continue
        try:
            mv = float(v.get("mv") or 0)
        except (TypeError, ValueError):
            mv = 0.0
        out[code] = {"n": name or code, "mv": mv}
    return out, str(data.get("date") or "")


def rolling_max(a, w):
    n = len(a)
    out = [None] * n
    dq = deque()
    for i in range(n):
        while dq and a[dq[-1]] <= a[i]:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - w:
            dq.popleft()
        if i >= w - 1:
            out[i] = a[dq[0]]
    return out


def rolling_min(a, w):
    n = len(a)
    out = [None] * n
    dq = deque()
    for i in range(n):
        while dq and a[dq[-1]] >= a[i]:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - w:
            dq.popleft()
        if i >= w - 1:
            out[i] = a[dq[0]]
    return out


def scan_one(bars, months):
    """对一只股票的每个交易日判定「突破横盘 / 创历史新高」，返回 [(i, kind, extra)]。"""
    d = bars["d"]
    n = len(d)
    if n < 70:
        return []
    c, h, l, v = bars["c"], bars["h"], bars["l"], bars["v"]

    # 前缀和求窗口均量
    pre = [0.0] * (n + 1)
    for i in range(n):
        pre[i + 1] = pre[i] + v[i]

    box = {}
    for w in WINDOWS:
        if n <= w + 1:
            continue
        rmax = rolling_max(h, w)
        rmin = rolling_min(l, w)
        rows = []
        for i in range(n):
            if i - 1 < w - 1:
                rows.append(None)
                continue
            hi = rmax[i - 1]
            lo = rmin[i - 1]
            if not hi or not lo or lo <= 0:
                rows.append(None)
                continue
            base = c[i - w - 1]
            amp = hi / lo - 1
            drift = abs(c[i - 1] / base - 1) if base > 0 else 9
            mean_v = (pre[i] - pre[i - w]) / w
            rows.append({"hi": hi, "lo": lo, "amp": amp, "drift": drift, "mv": mean_v})
        box[w] = rows

    # 月线历史最高（不含当月）
    md, mh = months["d"], months["h"]
    hist_high = {}
    best = None
    order = sorted(range(len(md)), key=lambda i: md[i])
    month_best = {}
    for i in order:
        month_best[md[i][:7]] = max(month_best.get(md[i][:7], 0.0), mh[i])
    acc = None
    for m in sorted(month_best):
        hist_high[m] = acc
        acc = month_best[m] if acc is None else max(acc, month_best[m])
    listed_months = len(month_best)

    sigs = []
    for i in range(n):
        day = d[i]
        cur = c[i]
        if cur <= 0:
            continue
        # --- 突破横盘
        picked = None
        for w in WINDOWS:
            rows = box.get(w)
            if not rows:
                continue
            r = rows[i]
            if not r:
                continue
            if r["amp"] <= AMP_MAX and r["drift"] <= DRIFT_MAX:
                picked = (w, r)
                break
        if picked:
            w, r = picked
            if cur >= r["hi"] * BREAK_MIN and r["mv"] > 0 and v[i] >= r["mv"] * VOL_RATIO:
                if cur * v[i] >= MIN_AMOUNT:
                    sigs.append((i, "flat", {"box": w, "amp": round(r["amp"] * 100, 1),
                                             "brk": round((cur / r["hi"] - 1) * 100, 2),
                                             "vol": round(v[i] / r["mv"], 2)}))
        # --- 创历史新高
        m = day[:7]
        H = hist_high.get(m)
        if H and listed_months >= 12 and cur > H and cur * v[i] >= MIN_AMOUNT:
            sigs.append((i, "high", {"histHigh": round(H, 2),
                                     "pct": round((cur / c[i - 1] - 1) * 100, 2) if i else None}))
    return sigs


def work(code, info):
    try:
        bars = kline(code, "day", DAILY_COUNT)
        if not bars["d"]:
            return code, None, "日线空"
        months = kline(code, "month", MONTH_COUNT)
        return code, (bars, months, info), None
    except Exception as exc:  # noqa: BLE001
        return code, None, str(exc)[:60]


def summarize(vals):
    if not vals:
        return None
    n = len(vals)
    s = sorted(vals)
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]
    med = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2
    return {
        "n": n,
        "avg": round(sum(vals) / n, 2),
        "med": round(med, 2),
        "win": round(len(wins) / n * 100, 1),
        "avgWin": round(sum(wins) / len(wins), 2) if wins else None,
        "avgLoss": round(sum(losses) / len(losses), 2) if losses else None,
        "best": round(max(vals), 2),
        "worst": round(min(vals), 2),
    }


def build_nav(sig_days, closes, axis, hold=MAIN_HOLD):
    """等权组合净值：每日收盘买入当日全部命中，持有 hold 个交易日后收盘卖出。"""
    idx = {d: i for i, d in enumerate(axis)}
    hold_pos = {}                    # code -> 买入的 axis 下标
    nav, navs = 1.0, []
    for t in range(len(axis)):
        day = axis[t]
        # 新买入（当日收盘）
        fresh = sig_days.get(day) or []
        for code in fresh:
            hold_pos[code] = t
        # 当日收益：持有中（含当日新买入，新买入当日不计价格收益）
        rets = []
        for code, bt in list(hold_pos.items()):
            left = t - bt
            if left > hold:
                del hold_pos[code]
                continue
            if left == 0:
                rets.append(-FEE / 100.0)          # 买入成本
                continue
            px = closes.get(code) or {}
            p1 = px.get(t)
            p0 = px.get(t - 1)
            if p1 and p0 and p0 > 0:
                rets.append(p1 / p0 - 1)
            else:
                rets.append(0.0)
        rp = sum(rets) / len(rets) if rets else 0.0
        nav *= (1 + rp)
        navs.append(round(nav, 4))
    return navs


def max_dd(navs):
    peak, mdd = 0.0, 0.0
    for v in navs:
        peak = max(peak, v)
        if peak > 0:
            mdd = min(mdd, v / peak - 1)
    return round(mdd * 100, 2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=0, help="只扫前 N 只（调试）")
    args = ap.parse_args()

    t0 = time.time()
    uni, uni_date = load_universe()
    codes = sorted(uni)
    if args.sample:
        codes = codes[:args.sample]
    print("池 %d 只（资金流快照 %s）" % (len(codes), uni_date), flush=True)
    mcap = load_mcap_map(codes)
    for c in codes:
        mv = mcap.get(c)
        if mv:
            uni[c]["mv"] = float(mv)

    # 交易日轴 & 基准：上证指数
    idx_bars = kline("000001", "day", DAILY_COUNT)
    axis = idx_bars["d"]
    bench_close = {d: c for d, c in zip(idx_bars["d"], idx_bars["c"])}
    if len(axis) < 60:
        print("指数日线不足，退出")
        return 2
    back = axis[-BACK_DAYS:] if len(axis) > BACK_DAYS else axis
    print("交易日轴 %s ~ %s（%d 天），回测窗口 %s ~ %s（%d 天）" %
          (axis[0], axis[-1], len(axis), back[0], back[-1], len(back)), flush=True)

    data, failed = {}, []
    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(work, c, uni[c]): c for c in codes}
        for fut in as_completed(futs):
            code, res, err = fut.result()
            done += 1
            if res:
                data[code] = res
            else:
                failed.append(code)
            if done % 500 == 0:
                print("  拉取 %d/%d 失败 %d（%.0fs）" %
                      (done, len(codes), len(failed), time.time() - t0), flush=True)
    print("日线/月线就绪 %d 只，失败 %d 只（%.0fs）" % (len(data), len(failed), time.time() - t0), flush=True)

    back_set = set(back)
    axis_pos = {d: i for i, d in enumerate(axis)}
    kinds = {"flat": [], "high": []}
    sig_days = {"flat": {}, "high": {}}
    missing_hold = 0
    for code, (bars, months, info) in data.items():
        d = bars["d"]
        pos = axis_pos
        sigs = scan_one(bars, months)
        if not sigs:
            continue
        sigs.sort(key=lambda x: x[0])
        last = {"flat": -99, "high": -99}
        keep = []
        for i, kind, extra in sigs:
            if i - last[kind] < COOLDOWN:
                continue
            last[kind] = i
            keep.append((i, kind, extra))
        sigs = keep
        if not sigs:
            continue
        closes_local = bars["c"]
        for i, kind, extra in sigs:
            day = d[i]
            if day not in back_set:
                continue
            gh = {axis_pos.get(d[j]) for j in range(i, min(i + max(HOLDS) + 1, len(d)))}
            rets = {}
            for h in HOLDS:
                j = i + h
                if j < len(d) and d[j] in back_set:
                    rets[str(h)] = round((closes_local[j] / closes_local[i] - 1) * 100 - FEE, 2)
                else:
                    rets[str(h)] = None
            if rets[str(MAIN_HOLD)] is None and rets[str(1)] is None:
                missing_hold += 1
            row = {"d": day, "c": code, "n": info["n"], "mv": info["mv"], "rets": rets}
            row.update(extra)
            kinds[kind].append(row)
            sig_days[kind].setdefault(day, []).append(code)

    # 收盘价映射（按 axis 下标，仅信号股，供净值曲线用）
    closes = {}
    for code, (bars, months, info) in data.items():
        m = {}
        for dd, cc in zip(bars["d"], bars["c"]):
            t = axis_pos.get(dd)
            if t is not None:
                m[t] = cc
        closes[code] = m

    out_kinds = {}
    for kind, title in (("flat", "突破横盘"), ("high", "创历史新高")):
        rows = kinds[kind]
        hz = {}
        for h in HOLDS:
            hz[str(h)] = summarize([r["rets"][str(h)] for r in rows
                                    if r["rets"][str(h)] is not None])
        by_box = {}
        for w in WINDOWS:
            sub = [r["rets"][str(MAIN_HOLD)] for r in rows
                   if r.get("box") == w and r["rets"][str(MAIN_HOLD)] is not None]
            by_box[str(w)] = summarize(sub)
        by_mcap = {}
        for label, lo, hi in MCAP_BANDS:
            sub = [r["rets"][str(MAIN_HOLD)] for r in rows
                   if lo <= (r["mv"] or 0) < hi and r["rets"][str(MAIN_HOLD)] is not None]
            by_mcap[label] = summarize(sub)
        by_month = {}
        for r in rows:
            m = r["d"][:7]
            v5 = r["rets"][str(MAIN_HOLD)]
            slot = by_month.setdefault(m, {"n": 0, "v": []})
            slot["n"] += 1
            if v5 is not None:
                slot["v"].append(v5)
        by_month = {k: {"n": v["n"], "avg5": (round(sum(v["v"]) / len(v["v"]), 2) if v["v"] else None),
                        "win5": (round(sum(1 for x in v["v"] if x > 0) / len(v["v"]) * 100, 1) if v["v"] else None)}
                    for k, v in sorted(by_month.items())}
        navs = build_nav(sig_days[kind], closes, back)
        sig_count = [len(sig_days[kind].get(dd) or []) for dd in back]
        out_kinds[kind] = {
            "key": kind, "title": title,
            "signals": len(rows),
            "signalDays": len(sig_days[kind]),
            "avgPerDay": round(len(rows) / max(1, len(sig_days[kind])), 1),
            "horizons": hz, "byBox": by_box, "byMcap": by_mcap, "byMonth": by_month,
            "nav": navs, "total": round((navs[-1] - 1) * 100, 2),
            "mdd": max_dd(navs), "daily": sig_count,
            "samples": rows[:5],
        }
        print("%s：%d 条 / %d 个信号日，5 日均值 %s，净值 %s%%（回撤 %s%%）" %
              (title, len(rows), len(sig_days[kind]),
               (hz.get(str(MAIN_HOLD)) or {}).get("avg"), out_kinds[kind]["total"],
               out_kinds[kind]["mdd"]), flush=True)

    bench_nav, base = [], None
    for dd in back:
        px = bench_close.get(dd)
        if px and base is None:
            base = px
        bench_nav.append(round(px / base, 4) if (px and base) else (bench_nav[-1] if bench_nav else 1.0))
    bench = {"dates": [dd[5:] for dd in back], "nav": bench_nav,
             "total": round((bench_nav[-1] - 1) * 100, 2),
             "mdd": max_dd(bench_nav), "name": "上证指数"}

    payload = {
        "generatedAt": dt.datetime.now(CST).isoformat(timespec="seconds"),
        "startDate": back[0], "endDate": back[-1], "days": len(back),
        "universe": len(codes), "scanned": len(data), "failed": len(failed),
        "holdDays": list(HOLDS), "mainHold": MAIN_HOLD, "fee": FEE,
        "params": {"windows": list(WINDOWS), "amp": AMP_MAX, "drift": DRIFT_MAX,
                   "breakMin": BREAK_MIN, "volRatio": VOL_RATIO, "minAmount": MIN_AMOUNT},
        "kinds": out_kinds,
        "bench": bench,
        "dates": [dd[5:] for dd in back],
        "note": "逐日按当日之前数据重算信号，同一只股票同一类型信号 10 个交易日内不重复计；当日收盘等权买入，持有 N 个交易日收盘卖出，扣双边 0.12%；"
                "不按市值筛选（历史市值不可得，避免前视偏差），因此每日命中数多于线上榜单；"
                "组合净值为等权、每 5 个交易日轮换、含成本的模拟结果，不是可成交的真实账户。",
    }
    os.makedirs(RAW, exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)
    for name in ("data-backtest.json", "data-backtest.js"):
        path = os.path.join(APP, name)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            if name.endswith(".js"):
                fh.write("window.BACKTEST_DATA=")
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                fh.write(";\n")
            else:
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(path + ".tmp", path)
    print("完成：%s（%.0fs，%d 字节）" % (OUT, time.time() - t0, os.path.getsize(OUT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
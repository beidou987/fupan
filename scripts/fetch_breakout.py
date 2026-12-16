#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""长期横盘突破 / 创历史新高扫描（大数据 · 个股维度）。

数据源：腾讯 web.ifzq.gtimg.cn 前复权日线（最近 130 交易日）与月线（上市以来）。

口径（页面「?」里同步写明）：
- 横盘箱体：以最近 N 个交易日（不含当日）为窗口，N 从 180/120/90/60 里取第一个满足
  「振幅 ≤ 35% 且首尾收盘差 ≤ 15%」的最长窗口；首尾差限制是为了不把单边下跌当横盘。
- 突破：当日收盘 ≥ 箱体最高 × 1.01，且当日成交量 ≥ 箱体期均量 × 1.5（放量突破）。
- 创历史新高：当日收盘 > 上市以来（不含本月）前复权月线最高价，上市不足 12 个月不参与。
- 过滤：ST/*ST、停牌（当日无成交）、北交所（4/8 开头，流动性弱）、流通市值 15 亿以下
  或 1500 亿以上。
- 前复权口径：所有价格都是腾讯前复权价，不同除权日之间可直接比较，但不等于当时成交价。

产物：data/raw/breakout.json（当日快照，前端按日归档读取）。
"""
import concurrent.futures as cf
import datetime as dt
import json
import os
import sys

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")}
CST = dt.timezone(dt.timedelta(hours=8))

FLAT_WINDOWS = (180, 120, 90, 60)
AMP_MAX = 0.35          # 箱体振幅上限
DRIFT_MAX = 0.15        # 首尾收盘差上限（防单边下跌）
BREAK_MIN = 0.01        # 突破幅度至少 1%
VOL_RATIO = 1.5         # 放量倍数
MIN_MV = 15.0           # 流通市值下限（亿元）
MAX_MV = 1500.0         # 流通市值上限（亿元）
TOP_N = 30
WORKERS = 10
DAILY_BARS = 260        # 要能回溯 180 日箱体 + 最近 25 个交易日
BACK_DAYS = 25          # 回溯计算的交易日数（覆盖约一个半月的日期条）


def sym(code):
    if code[0] in "69":
        return "sh" + code
    if code[:2] in ("43", "83", "87", "92") or code[0] == "8":
        return "bj" + code
    return "sz" + code


def load_pool():
    """股票池：优先用东财资金流的当日全市场清单（含名称），没有再退回快照文件。"""
    for name in ("flow-em.json",):
        path = os.path.join(RAW, name)
        try:
            data = json.load(open(path, encoding="utf-8"))
        except Exception:                                        # noqa: BLE001
            continue
        stocks = data.get("stocks") or {}
        if len(stocks) > 3000:
            return {c: (v.get("n") or "") for c, v in stocks.items()}, str(data.get("date") or "")
    return {}, ""


def snapshot(codes):
    """腾讯批量快照：名称 / 现价 / 涨跌幅 / 成交量 / 流通市值。"""
    out = {}
    for i in range(0, len(codes), 60):
        batch = codes[i:i + 60]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(sym(c) for c in batch),
                             headers=dict(UA, Referer="https://gu.qq.com/"), timeout=20)
            r.encoding = "gbk"
        except Exception as exc:                                 # noqa: BLE001
            print("    快照失败：%s" % exc)
            continue
        for line in r.text.split(";"):
            line = line.strip()
            if '="' not in line:
                continue
            f = line.split('="', 1)[1].rstrip('"').split("~")
            if len(f) < 46:
                continue

            def num(idx):
                try:
                    return float(f[idx])
                except Exception:                            # noqa: BLE001
                    return None

            out[f[2]] = {
                "n": f[1], "close": num(3), "pct": num(32),
                "volume": num(36), "floatMv": num(44),
            }
    return out


def kline(code, per, n):
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,%s,,,%d,qfq"
           % (sym(code), per, n))
    try:
        d = requests.get(url, headers=UA, timeout=20).json()
    except Exception:                                            # noqa: BLE001
        return []
    data = (d.get("data") or {}).get(sym(code)) or {}
    return data.get("qfq" + per) or data.get(per) or []


def bars_of(rows):
    """[日期, 开, 收, 高, 低, 量] → 规整的 dict 列表。"""
    out = []
    for r in rows:
        if len(r) < 6:
            continue
        try:
            out.append({
                "d": str(r[0])[:10],
                "o": float(r[1]), "c": float(r[2]),
                "h": float(r[3]), "l": float(r[4]),
                "v": float(r[5]),
            })
        except Exception:                                        # noqa: BLE001
            continue
    return out


def calc_at(code, name, snap, bars, months, i):
    """以 bars[i] 为当日算两榜；返回 (横盘突破行, 历史新高行)。

    回溯历史日时：涨跌幅用当日与前一日收盘算（不用现在的快照），
    流通市值没有历史值、沿用当前快照并在页面标注。
    """
    if i < 62:
        return None, None
    today = bars[i]
    if today["v"] <= 0:                     # 停牌 / 停市
        return None, None
    hist = bars[:i]
    close = today["c"]
    prev_c = bars[i - 1]["c"] if i > 0 else close
    pct = round((close / prev_c - 1) * 100, 2) if prev_c else 0
    mv = round((snap or {}).get("floatMv") or 0, 1)

    # ---- 横盘突破
    flat = None
    for n in FLAT_WINDOWS:
        if len(hist) < n + 1:
            continue
        win = hist[-n:]
        hi = max(b["h"] for b in win)
        lo = min(b["l"] for b in win)
        if lo <= 0:
            continue
        amp = (hi - lo) / lo
        drift = abs(win[-1]["c"] / win[0]["c"] - 1) if win[0]["c"] > 0 else 9
        if amp > AMP_MAX or drift > DRIFT_MAX:
            continue
        vol_avg = sum(b["v"] for b in win) / len(win)
        vol_ratio = today["v"] / vol_avg if vol_avg > 0 else 0
        if close < hi * (1 + BREAK_MIN) or vol_ratio < VOL_RATIO:
            continue
        flat = {
            "c": code, "n": name,
            "days": n, "amp": round(amp * 100, 1), "drift": round(drift * 100, 1),
            "hi": round(hi, 2), "lo": round(lo, 2),
            "brk": round((close / hi - 1) * 100, 2),
            "vol": round(vol_ratio, 2),
            "mv": mv, "pct": pct,
            "from": win[0]["d"], "to": win[-1]["d"],
        }
        break

    # ---- 创历史新高：超过上市以来（不含本月）的前复权月线最高价
    high_row = None
    if len(months) >= 13:
        this_month = today["d"][:7]
        past = [b for b in months if b["d"][:7] < this_month]
        if past:
            hist_high = max(b["h"] for b in past)
            if close > hist_high:
                high_row = {
                    "c": code, "n": name,
                    "hi": round(hist_high, 2),
                    "brk": round((close / hist_high - 1) * 100, 2),
                    "months": len(months),
                    "since": past[-1]["d"][:7],
                    "mv": mv, "pct": pct,
                }
    return flat, high_row


def main():
    pool, pool_date = load_pool()
    if not pool:
        print("没有股票池（data/raw/flow-em.json 缺失或过小），跳过横盘突破扫描")
        return 1
    codes = [c for c in pool
             if not (c[:2] in ("43", "83", "87", "92") or c[0] == "8")]
    print("股票池 %d 只（东财 %s），开始取快照…" % (len(codes), pool_date or "?"))
    snap = snapshot(codes)
    print("快照 %d 只" % len(snap))

    keep = []
    for c in codes:
        s = snap.get(c) or {}
        name = s.get("n") or pool.get(c) or ""
        if "ST" in name.upper() or "退" in name:
            continue
        mv = s.get("floatMv")
        if mv is None or mv < MIN_MV or mv > MAX_MV:
            continue
        keep.append(c)
    print("过滤 ST/退市/小市值后 %d 只，开始拉日线与月线…" % len(keep))

    t0 = dt.datetime.now()
    series, idxmap, names = {}, {}, {}

    def load(code):
        try:
            return code, bars_of(kline(code, "day", DAILY_BARS)), bars_of(kline(code, "month", 600))
        except Exception:                                        # noqa: BLE001
            return code, [], []

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for i, (code, bars, months) in enumerate(ex.map(load, keep), 1):
            if len(bars) >= 62:
                series[code] = (bars, months)
                idxmap[code] = {b["d"]: k for k, b in enumerate(bars)}
                names[code] = (snap.get(code) or {}).get("n") or pool.get(code) or ""
            if i % 500 == 0:
                print("  拉取 %d/%d，有效 %d，用时 %.0fs"
                      % (i, len(keep), len(series), (dt.datetime.now() - t0).total_seconds()))

    coverage = len(series) / len(keep) if keep else 0
    if coverage < 0.80:
        print("    突破扫描不完整：仅加载 %d/%d 只（%.1f%%），不写入快照，保留上一版" %
              (len(series), len(keep), coverage * 100))
        return 1
    ref = max(series.values(), key=lambda x: len(x[0]))[0] if series else []
    targets = [b["d"] for b in ref[-BACK_DAYS:]]
    days = {}
    for day in targets:
        flats, highs = [], []
        for code, (bars, months) in series.items():
            k = idxmap[code].get(day)
            if k is None:
                continue
            f, h = calc_at(code, names.get(code) or "", snap.get(code) or {}, bars, months, k)
            if f:
                flats.append(f)
            if h:
                highs.append(h)
        flats.sort(key=lambda r: (-r["days"], -r["brk"], -r["vol"]))
        highs.sort(key=lambda r: (-r["brk"], -r["mv"]))
        days[day] = {"date": day,
                     "flat": {"total": len(flats), "rows": flats[:TOP_N]},
                     "high": {"total": len(highs), "rows": highs[:TOP_N]}}
        print("  %s：横盘 %d 只 / 新高 %d 只" % (day, len(flats), len(highs)))

    now = dt.datetime.now(CST)
    last = targets[-1] if targets else now.strftime("%Y-%m-%d")
    out = {
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "date": last,
        "backDays": len(targets),
        "pool": {"total": len(pool), "scanned": len(keep), "snapshot": len(snap), "loaded": len(series)},
        "params": {"windows": list(FLAT_WINDOWS), "ampMax": AMP_MAX * 100,
                   "driftMax": DRIFT_MAX * 100, "breakMin": BREAK_MIN * 100,
                   "volRatio": VOL_RATIO, "minMv": MIN_MV, "maxMv": MAX_MV},
        "days": days,
        "flat": (days.get(last) or {}).get("flat") or {"total": 0, "rows": []},
        "high": (days.get(last) or {}).get("high") or {"total": 0, "rows": []},
    }
    os.makedirs(RAW, exist_ok=True)
    path = os.path.join(RAW, "breakout.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print("回溯 %d 个交易日，最新 %s 命中 %d/%d，用时 %.0fs → %s（%.1fKB）"
          % (len(targets), last, out["flat"]["total"], out["high"]["total"],
             (dt.datetime.now() - t0).total_seconds(), path, os.path.getsize(path) / 1024))
    flats = out["flat"]["rows"]
    highs = out["high"]["rows"]
    for r in flats[:5]:
        print("  横盘 %s %s %d日 振幅%.1f%% 突破%.2f%% 量比%.2f"
              % (r["c"], r["n"], r["days"], r["amp"], r["brk"], r["vol"]))
    for r in highs[:5]:
        print("  新高 %s %s 超历史高%.2f%%（前复权高%.2f，上市%d月）"
              % (r["c"], r["n"], r["brk"], r["hi"], r["months"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
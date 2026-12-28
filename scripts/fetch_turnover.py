#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两市成交额近一年日频数据（沪市 + 深市）。

口径：
  沪市 = 上证指数（1.000001）日成交额
  深市 = 深证综指（0.399106）日成交额（覆盖深市全部 A 股，比深证成指更接近“深市成交额”）
  两市合计 = 沪 + 深，单位亿元；不含北交所。
数据源：东方财富 push2his 日 K（f57 成交额，单位元）。
收盘门禁：北京时间 15:05 前不纳入当日，避免把盘中半日成交额写进曲线。

输出：app/data-turnover.json / app/data-turnover.js（window.TURNOVER_DATA）
校验不通过时不覆盖旧文件，退出码 1。
"""
import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
API = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
     "Referer": "https://quote.eastmoney.com/"}
IDX = [("1.000001", "sh", "上证指数"), ("0.399106", "sz", "深证综指")]
KEEP_DAYS = 250
MIN_DAYS = 200


def fetch_kline(secid):
    p = {"secid": secid, "fields1": "f1,f2,f3,f4,f5,f6",
         "fields2": "f51,f52,f53,f54,f55,f56,f57", "klt": "101", "fqt": "0",
         "end": "20500101", "lmt": "300"}
    last = None
    for attempt in range(3):
        try:
            r = requests.get(API, params=p, headers=H, timeout=25)
            r.raise_for_status()
            data = r.json().get("data") or {}
            break
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < 2:
                time.sleep(2 + attempt * 2)
    else:
        raise last
    out = {}
    for line in data.get("klines") or []:
        parts = line.split(",")
        if len(parts) < 7:
            continue
        try:
            out[parts[0]] = {"amt": float(parts[6]), "close": float(parts[2])}
        except ValueError:
            continue
    return out


SNAP = "https://push2.eastmoney.com/api/qt/stock/get"


def fetch_snap(secid):
    """收盘后单日快照：成交额(元)、收盘、昨收。K 线接口抽风时用于补当天。"""
    p = {"secid": secid, "fields": "f43,f48,f60", "ut": "fa5fd1943c7b386f172d6893dbfba10b"}
    last = None
    for attempt in range(3):
        try:
            r = requests.get(SNAP, params=p, headers=H, timeout=20)
            r.raise_for_status()
            d = r.json().get("data") or {}
            if d.get("f48") and d.get("f43") and d.get("f60"):
                return {"amt": float(d["f48"]), "close": float(d["f43"]), "prev": float(d["f60"])}
            raise ValueError("snapshot missing")
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < 2:
                time.sleep(2 + attempt * 2)
    raise last


def fetch_tencent():
    """腾讯指数快照：f37 成交额(万元)、f3 收盘、f4 昨收。东财全系不可达时兜底。"""
    r = requests.get("https://qt.gtimg.cn/q=sh000001,sz399106", timeout=25)
    r.raise_for_status()
    r.encoding = "gbk"
    out = {}
    for line in r.text.strip().split(";"):
        line = line.strip()
        if not line:
            continue
        head, _, payload = line.partition("=")
        f = payload.strip('"').split("~")
        if len(f) < 38:
            continue
        key = "sh" if "sh000001" in head else ("sz" if "sz399106" in head else "")
        if key:
            out[key] = {"amt": float(f[37]) * 1e4, "close": float(f[3]), "prev": float(f[4])}
    if "sh" not in out or "sz" not in out:
        raise ValueError("腾讯快照缺失")
    return out


def today_snap():
    """当日快照：优先东财，东财不可达时回退腾讯。"""
    try:
        return {"sh": fetch_snap(IDX[0][0]), "sz": fetch_snap(IDX[1][0]), "src": "东财快照"}
    except Exception:  # noqa: BLE001
        t = fetch_tencent()
        return {"sh": t["sh"], "sz": t["sz"], "src": "腾讯快照"}


def beijing_now():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def build():
    now = beijing_now()
    today = now.strftime("%Y-%m-%d")
    after_close = now.hour * 60 + now.minute >= 15 * 60 + 5
    try:
        sh = fetch_kline(IDX[0][0])
        sz = fetch_kline(IDX[1][0])
    except Exception as exc:  # noqa: BLE001
        print("东财日K不可用（%s），改用本地序列 + 当日快照兜底" % exc)
        sh = sz = None
    if sh is None or sz is None:
        # 修复：K 线接口整体不可达时不再直接退出（旧行为会让交易额停在旧日期），
        # 保留本地已校验序列，只用当日快照补最新一个交易日。
        path = os.path.join(APP, "data-turnover.json")
        old = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
        rows = list(old.get("days") or [])
        if len(rows) < MIN_DAYS:
            raise RuntimeError("本地序列不足 %d 天，无法兜底" % MIN_DAYS)
        src = old.get("source") or "东方财富 上证指数+深证综指 日成交额"
        if after_close and rows[-1]["d"] != today:
            snap = today_snap()
            s, z = snap["sh"]["amt"] / 1e8, snap["sz"]["amt"] / 1e8
            chg = round((snap["sh"]["close"] / snap["sh"]["prev"] - 1) * 100, 2)
            rows.append({"d": today, "sh": round(s, 1), "sz": round(z, 1),
                         "amt": round(s + z, 1), "chg": chg})
            src += "（当日：%s兜底）" % snap["src"]
        rows = rows[-KEEP_DAYS:]
        return {"updated": now.isoformat(timespec="seconds"), "unit": "亿元",
                "source": src, "asOf": rows[-1]["d"], "days": rows}
    days = sorted(set(sh) & set(sz))
    if days and days[-1] == today and not after_close:
        days = days[:-1]
    src = "东方财富 上证指数(1.000001)+深证综指(0.399106) 日成交额"
    if days and days[-1] != today and after_close:
        try:
            snap = today_snap()
            sh[today], sz[today] = snap["sh"], snap["sz"]
            days.append(today)
            if snap["src"] != "东财快照":
                src += "（当日：%s兜底）" % snap["src"]
        except Exception:  # noqa: BLE001
            pass
    rows = []
    prev_close = None
    for d in days:
        s, z = sh[d]["amt"] / 1e8, sz[d]["amt"] / 1e8
        close = sh[d]["close"]
        chg = round((close / prev_close - 1) * 100, 2) if prev_close else None
        rows.append({"d": d, "sh": round(s, 1), "sz": round(z, 1), "amt": round(s + z, 1), "chg": chg})
        prev_close = close
    rows = rows[-KEEP_DAYS:]
    return {"updated": now.isoformat(timespec="seconds"), "unit": "亿元",
            "source": src, "asOf": rows[-1]["d"] if rows else None,
            "days": rows}


def validate(pack):
    rows = pack.get("days") or []
    if len(rows) < MIN_DAYS:
        return "天数不足：%d < %d" % (len(rows), MIN_DAYS)
    last = rows[-1]
    if not (3000 <= last["amt"] <= 50000):
        return "最新两市成交额异常：%.1f 亿" % last["amt"]
    for r in rows[-5:]:
        if abs(r["amt"] - (r["sh"] + r["sz"])) > 0.2:
            return "合计与分市不一致：%s" % r["d"]
        if r["sh"] <= 0 or r["sz"] <= 0:
            return "分市成交额缺失：%s" % r["d"]
    ds = [r["d"] for r in rows]
    if ds != sorted(ds) or len(set(ds)) != len(ds):
        return "日期未排序或重复"
    return None


def write(pack):
    js = "window.TURNOVER_DATA = " + json.dumps(pack, ensure_ascii=False, separators=(",", ":")) + ";\n"
    for name, text in (("data-turnover.json", json.dumps(pack, ensure_ascii=False, indent=1)),
                       ("data-turnover.js", js)):
        path = os.path.join(APP, name)
        fd, tmp = tempfile.mkstemp(dir=APP, prefix=".turnover-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        print("写入", name, len(text), "bytes")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验当前文件")
    args = ap.parse_args()
    path = os.path.join(APP, "data-turnover.json")
    if args.check:
        if not os.path.exists(path):
            sys.exit("缺少 data-turnover.json")
        err = validate(json.load(open(path, encoding="utf-8")))
        print("校验:", err or "OK")
        sys.exit(1 if err else 0)
    try:
        pack = build()
    except Exception as exc:  # noqa: BLE001
        sys.exit("抓取失败：%s" % exc)
    err = validate(pack)
    if err:
        sys.exit("校验失败，保留旧文件：%s" % err)
    write(pack)
    print("最新 %s 两市 %.1f 亿（沪 %.1f + 深 %.1f），共 %d 个交易日" %
          (pack["asOf"], pack["days"][-1]["amt"], pack["days"][-1]["sh"],
           pack["days"][-1]["sz"], len(pack["days"])))


if __name__ == "__main__":
    main()
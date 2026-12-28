#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""复盘终端 · 每日收盘后数据更新

流程：确定最近交易日 -> 抓取 -> 构建 -> 校验 -> 原子写入 app/data.json 与 app/data.js

用法：
    python3 scripts/market_update.py                 # 在线更新到最近已收盘交易日
    python3 scripts/market_update.py --force         # 忽略收盘时间门禁
    python3 scripts/market_update.py --offline       # 不联网，复用 data/raw 现有快照重建
    python3 scripts/market_update.py --dry-run       # 只构建与校验，不写文件

失败行为：不覆盖已有数据文件，退出码非 0，并在 state/last_run.json 记录原因。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests

CST = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
APP = os.path.join(ROOT, "app")
STATE = os.path.join(ROOT, "state")
BACKUP = os.path.join(STATE, "backup")

H = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://quote.eastmoney.com/",
}
S = requests.Session()
S.headers.update(H)

TENCENT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
DEGRADED = []


def tencent_symbol(secid):
    market, code = secid.split(".", 1)
    if market == "1":
        return "sh" + code
    if market == "0":
        return "sz" + code
    return None


def tencent_kline(secid, count=60):
    """腾讯日线：返回 {YYYY-MM-DD: {close, pct, amount}}，涨跌幅按前收盘计算。"""
    sym = tencent_symbol(secid)
    if not sym:
        raise RuntimeError("腾讯行情不支持 secid=%s" % secid)
    d = get_json(TENCENT, {"param": "%s,day,,,%d,qfq" % (sym, count)})
    node = ((d.get("data") or {}).get(sym) or {})
    rows = node.get("qfqday") or node.get("day") or []
    if not rows:
        raise RuntimeError("腾讯日线为空 %s" % secid)
    series, prev = {}, None
    for p in rows:
        close = float(p[2])
        series[p[0]] = {
            "close": close,
            "pct": round((close / prev - 1) * 100, 2) if prev else 0.0,
            "amount": 0.0,
        }
        prev = close
    return series


THS_LINE = "https://d.10jqka.com.cn/v6/line/hs_%s/01/last.js"


def ths_kline_amount(code):
    """同花顺不复权日线里的成交额（元）：{YYYY-MM-DD: amount}。

    腾讯 qfq 日线只回成交量、amount 恒为 0，东财 push2his 又常断连，
    缺这一列会让「增量资金」永远算不出来，故用同花顺补。
    """
    r = requests.get(THS_LINE % code, timeout=15,
                     headers={"User-Agent": "Mozilla/5.0",
                              "Referer": "https://stockpage.10jqka.com.cn/"})
    txt = r.text
    i, j = txt.index("{"), txt.rindex("}")
    d = json.loads(txt[i:j + 1])
    out = {}
    for row in (d.get("data") or "").split(";"):
        p = row.split(",")
        if len(p) < 7:
            continue
        out["%s-%s-%s" % (p[0][:4], p[0][4:6], p[0][6:8])] = float(p[6] or 0)
    return out


INDEX_SECIDS = {
    "000001.SH": "1.000001",
    "399001.SZ": "0.399001",
    "399006.SZ": "0.399006",
}

EXCLUDE = [
    "融资融券", "深股通", "沪股通", "转债标的", "昨日涨停", "昨日连板", "昨日首板",
    "机构重仓", "基金重仓", "社保重仓", "QFII重仓", "证金持股", "预盈预增", "预亏预减",
    "高送转", "次新股", "破净股", "股权转让", "参股", "板块", "地区", "同花顺",
    "MSCI", "富时", "标普", "央视50", "上证50", "深证100", "中证500", "沪深300",
]

TOPIC_ALLOW = [
    "人工智能", "半导体概念", "华为概念", "芯片概念", "机器人概念", "光刻胶", "光刻机",
    "医疗器械概念", "光伏概念", "物联网", "电商概念", "虚拟现实", "储能概念", "算力概念",
    "大数据", "新材料", "小米概念", "新能源", "智能家居", "OLED", "电池", "锂电池概念",
    "文化传媒概念", "影视院线", "DeepSeek概念", "低空经济", "商业航天", "卫星导航",
    "创新药", "细胞免疫治疗", "量子计算", "超导概念", "固态电池", "稀土永磁",
    "有色金属概念", "煤炭概念", "电力", "核电", "军工", "无人驾驶", "汽车零部件",
    "数据要素", "信创", "网络安全", "消费电子", "短剧游戏", "游戏", "AIGC概念",
    "多模态AI", "AI智能体", "AI应用", "东数西算", "算力租赁", "CPO概念",
    "液冷服务器", "先进封装", "RISC-V芯片", "光通信", "6G概念", "5G概念",
    "云计算", "边缘计算", "数字货币", "跨境支付", "免税概念", "海南自贸", "一带一路",
]


# ---------------------------------------------------------------- 基础工具
def get_json(url, params, tries=3):
    """带指数退避的取数。5xx/超时/断连都重试，4xx 属于参数或权限问题，重试无意义。"""
    last = None
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=20)
            if r.status_code == 200:
                return r.json()
            last = "HTTP %s" % r.status_code
            if r.status_code in (400, 401, 403, 404):
                break
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        if i + 1 < tries:
            time.sleep(1.0 * (2.5 ** i))
    raise RuntimeError("%s -> %s" % (url, last))


def mmdd(date):
    return date[5:10]


def md_cn(date):
    return "%d月%d日" % (int(date[5:7]), int(date[8:10]))


def excluded(name):
    return any(k in name for k in EXCLUDE)


# ---------------------------------------------------------------- 同花顺 / 腾讯
THS_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"),
    "Referer": "https://data.10jqka.com.cn/",
}
THS_FIELDS = ("199112,10,9001,330323,330324,330325,9002,330329,133971,133970,"
              "1968584,3475914,9003,9004")


def hms(value):
    """把 unix 秒或 HHMMSS 整数统一成 HH:MM:SS。"""
    if value in (None, "", 0, "0"):
        return ""
    try:
        n = int(float(value))
    except Exception:  # noqa: BLE001
        return ""
    if n > 100000000:  # unix 秒
        return datetime.fromtimestamp(n, CST).strftime("%H:%M:%S")
    s = str(n).zfill(6)
    return "%s:%s:%s" % (s[0:2], s[2:4], s[4:6])


def ths_limit_up(compact):
    """同花顺涨停池：涨停类型、涨停原因、开板次数、封单额、换手率、流通市值、几日几板。

    单页 200 条在涨停 400+ 的日子会漏掉中低位连板股（如 11-27 实有 413 家），必须翻页拉全。
    """
    items, total, page = [], 0, 1
    while page <= 6:
        r = requests.get("https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool", params={
            "page": page, "limit": 200, "field": THS_FIELDS, "filter": "HS,GEM2STAR",
            "order_field": "330324", "order_type": 0, "date": compact,
        }, headers=THS_HEADERS, timeout=25)
        d = r.json()
        if d.get("status_code") not in (0, "0"):
            raise RuntimeError("同花顺涨停池返回 %s" % d.get("status_msg"))
        data = d.get("data") or {}
        total = int((data.get("page") or {}).get("total") or 0)
        chunk = data.get("info") or []
        items.extend(chunk)
        if not chunk or len(items) >= total or len(chunk) < 200:
            break
        page += 1
        time.sleep(0.3)
    seen, out = set(), []
    for x in items:
        code = x.get("code") or ""
        if code and code in seen:
            continue
        seen.add(code)
        out.append(x)
    return total or len(out), out


def seal_rows_of(pool, detail_map=None, day=""):
    """全部涨停股的封单明细（同花顺涨停池），一只都不筛。

    封流比 = 封单额 ÷ 流通市值 × 100，跨市值可比，是排序口径；
    封成比 = 封单额 ÷ 当日成交额 × 100，一字板成交极小、该值常远超 100%，只作参考。
    """
    detail_map = detail_map or {}
    out = []
    for x in pool:
        code, nm = x.get("code"), (x.get("name") or "").strip()
        if not code or not nm:
            continue
        amt = float(x.get("order_amount") or 0)
        vol = float(x.get("order_volume") or 0)
        fmv = float(x.get("currency_value") or 0)
        if amt <= 0 and vol <= 0:
            continue
        row = {
            "c": code,
            "n": nm,
            "vs": int(round(vol / 100)),                      # 封单量（手）
            "a": int(round(amt / 1e4)),                      # 封单额（万元）
            "mv": round(fmv / 1e8, 1),                       # 流通市值（亿元）
            "sfr": round(amt / fmv * 100, 2) if fmv > 0 else 0.0,
            "d": x.get("high_days") or "",
            "t": x.get("limit_up_type") or "",
            "o": int(x.get("open_num") or 0),
            "f": hms(x.get("first_limit_up_time")),
            "r": (x.get("reason_type") or "").strip(),
        }
        det = detail_map.get(code) or {}
        # 只有该股详情记录的正是当日，成交额才可用于封成比，避免跨日串数
        traded = float(det.get("amount") or 0) * 1e8 if det.get("date") == day else 0.0
        if amt > 0 and traded > 0:
            row["scb"] = round(amt / traded * 100, 1)
        out.append(row)
    out.sort(key=lambda r: -r["sfr"])
    return out


def ensure_breakout(day):
    """横盘突破 / 创历史新高的当日快照。

    上游要扫全市场日线与月线（约 4600 只、4-5 分钟），所以只在「当日快照还没生成、
    且已经过 15:05」时现扫一次；其余情况复用 data/raw/breakout.json。
    """
    path = os.path.join(RAW, "breakout.json")
    try:
        cur = json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        cur = {}
    if str(cur.get("date") or "") == day:
        # 空快照不能当作有效结果；覆盖率不足的盘中/断流快照也不能复用。
        flat_n = int(((cur.get("flat") or {}).get("total") or 0))
        high_n = int(((cur.get("high") or {}).get("total") or 0))
        pool = cur.get("pool") or {}
        loaded = int(pool.get("loaded") or 0)
        scanned = int(pool.get("scanned") or 0)
        covered = not scanned or loaded >= int(scanned * 0.8)
        if flat_n + high_n > 0 and covered:
            return cur
    now = datetime.now(CST)
    today = now.strftime("%Y-%m-%d")
    # 同日必须等收盘；补跑上一交易日（含周末/次日早上）不受当前时钟限制。
    if str(day) == today and now.strftime("%H:%M") < "15:05":
        return cur
    try:
        print("    横盘突破扫描中（全市场日线+月线，约 4-5 分钟）…")
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "fetch_breakout.py")],
                       timeout=1200, check=False)
        return json.load(open(path, encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print("    横盘突破扫描失败：%s" % exc)
        return cur


def ensure_backtest(latest_day):
    """横盘突破策略回测（近 1 年）。endDate 落后最新交易日就重算（每交易日一次）。

    全市场扫描约 5-8 分钟：endDate 已是最新交易日就跳过，因此每天只重算一次；
    重算失败只打印，不影响主数据落盘。旧的「不满 7 天跳过」会让回测与突破跟踪
    长期停在旧日期（表现为模块不更新），已移除。
    """
    path = os.path.join(RAW, "backtest.json")
    try:
        cur = json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        cur = {}
    if str(cur.get("endDate") or "") == str(latest_day or ""):
        return cur
    try:
        print("    回测重算中（全市场近 1 年日线，约 5-8 分钟）…")
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "backtest_breakout.py")],
                       timeout=1800, check=False)
        return json.load(open(path, encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print("    回测重算失败：%s" % exc)
        return cur


def save_bigdata_arch(by_day, keep_days=90):
    """大数据「只有当日快照」的指标按日归档，保留最近 90 个交易日。

    主力净流入 / 接力人气 / 大单净额三个指标的上游（东财数据中心资金流、同花顺热度榜）
    只提供最新交易日，隔天就取不回来了。每天收盘后把当日算出来的结果存一份，
    历史交易日直接读归档值，避免「昨天还有的榜今天变空」。
    其余指标（进攻强度、增量资金、封单总额）可由涨停池与日线重算，不进归档。
    """
    path = os.path.join(RAW, "bigdata-arch.json")
    try:
        arch = json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        arch = {}
    for day, rec in (by_day or {}).items():
        if not day or not rec:
            continue
        keep_rec = arch.get(day) or {"concept": {}, "stock": {}}
        for dim in ("concept", "stock"):
            bucket = keep_rec.setdefault(dim, {})
            for key, rows in (rec.get(dim) or {}).items():
                if rows:
                    bucket[key] = rows
        arch[day] = keep_rec
    keep = {d: arch[d] for d in sorted(arch)[-keep_days:]}
    atomic_write(path, json.dumps(keep, ensure_ascii=False, separators=(",", ":")))
    return keep


def save_seal_arch(by_day, keep_days=90):
    """涨停封单按日归档：{date: rows}，保留最近 90 个交易日。

    封单是收盘时买一位置的挂单，只有当日快照、历史不可回补，只能逐日累积。
    """
    path = os.path.join(RAW, "seal-history.json")
    try:
        arch = json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        arch = {}
    for day, rows in (by_day or {}).items():
        if rows:
            arch[day] = rows
    keep = {d: arch[d] for d in sorted(arch)[-keep_days:]}
    atomic_write(path, json.dumps(keep, ensure_ascii=False, separators=(",", ":")))
    return keep


HOT_URL = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"


def ths_hot():
    """同花顺热度榜前 100：供「接力人气」按概念内个股热度求均值。"""
    r = requests.get(HOT_URL, params={"stock_type": "a", "type": "hour", "list_type": "normal"},
                     headers=THS_HEADERS, timeout=25)
    d = r.json()
    if d.get("status_code") not in (0, "0"):
        raise RuntimeError("热度榜返回 %s" % d.get("status_msg"))
    out = {}
    for i, x in enumerate(((d.get("data") or {}).get("stock_list") or []), 1):
        code = x.get("code") or ""
        if not code:
            continue
        out[code] = {"rank": i, "rate": float(x.get("rate") or 0), "name": x.get("name") or ""}
    return out


def ths_blocks(compact):
    """同花顺题材板块：板块涨跌幅 + 当日涨停成分股（含涨停原因、首封时间、几日几板）。"""
    r = requests.get("https://data.10jqka.com.cn/dataapi/limit_up/block_top", params={
        "filter": "HS,GEM2STAR", "date": compact,
    }, headers=THS_HEADERS, timeout=25)
    d = r.json()
    if d.get("status_code") not in (0, "0"):
        raise RuntimeError("同花顺板块返回 %s" % d.get("status_msg"))
    return d.get("data") or []


def _qq_sym(code):
    if code[0] in "69":
        return "sh" + code
    if code[:2] in ("43", "83", "87", "92") or code[0] == "8":
        return "bj" + code
    return "sz" + code


def tencent_snapshot(codes):
    """腾讯批量快照（每批 60 只）：开盘/最高/最低/收盘/成交额/换手/流通市值/总市值。"""
    out = {}
    codes = [c for c in codes if c]
    for i in range(0, len(codes), 60):
        batch = codes[i:i + 60]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(_qq_sym(c) for c in batch),
                             headers={"User-Agent": H["User-Agent"], "Referer": "https://gu.qq.com/"},
                             timeout=20)
            r.encoding = "gbk"
        except Exception as exc:  # noqa: BLE001
            print("    腾讯快照失败（%s），个股开高低收留空" % exc)
            DEGRADED.append("腾讯快照不可用，个股开高低收字段留空")
            continue
        for line in r.text.split(";"):
            line = line.strip()
            if '="' not in line:
                continue
            body = line.split('="', 1)[1].rstrip('"')
            f = body.split("~")
            if len(f) < 46:
                continue

            def num(idx):
                try:
                    return float(f[idx])
                except Exception:  # noqa: BLE001
                    return None

            out[f[2]] = {
                "open": num(5), "close": num(3), "high": num(33), "low": num(34),
                "pct": num(32), "amount": round((num(37) or 0) / 1e4, 2),
                "turnover": num(38), "floatMv": num(44), "totalMv": num(45),
            }
    return out


# ---------------------------------------------------------------- 抓取
SINA_INDEX_SYMBOL = {"000001.SH": "sh000001", "399001.SZ": "sz399001", "399006.SZ": "sz399006"}


def sina_index_kline(code, count=120):
    """新浪指数日线（不复权；指数无复权问题）：返回 {YYYY-MM-DD: {close, pct}}。"""
    sym = SINA_INDEX_SYMBOL.get(code)
    if not sym:
        raise RuntimeError("新浪无该指数映射：%s" % code)
    d = get_json("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                 "CN_MarketData.getKLineData",
                 {"symbol": sym, "scale": 240, "ma": "no", "datalen": count})
    out, prev = {}, None
    for p in d or []:
        try:
            c = float(p["close"])
        except (KeyError, TypeError, ValueError):
            continue
        out[p["day"]] = {"close": round(c, 2),
                         "pct": round((c / prev - 1) * 100, 2) if prev else 0.0}
        prev = c
    if not out:
        raise RuntimeError("新浪指数日线为空")
    return out


def index_klines(beg, end):
    """指数日 K：优先东方财富，失败改腾讯。返回 ({code: {date: {close, pct}}}, 交易日序列)。"""
    try:
        out, calendar = {}, set()
        for code, secid in INDEX_SECIDS.items():
            d = get_json("https://push2his.eastmoney.com/api/qt/stock/kline/get", {
                "secid": secid, "klt": 101, "fqt": 1, "beg": beg, "end": end,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            })
            rows = ((d.get("data") or {}).get("klines")) or []
            series = {}
            for line in rows:
                p = line.split(",")
                series[p[0]] = {
                    "close": round(float(p[2]), 2),
                    "pct": round(float(p[8]), 2),
                }
                calendar.add(p[0])
            out[code] = series
        if not calendar:
            raise RuntimeError("东财指数日线为空")
        return out, sorted(calendar)
    except Exception as exc:  # noqa: BLE001
        print("    东财指数日线不可用（%s），改用腾讯行情" % exc)
        DEGRADED.append("指数日线改由腾讯行情提供")
        out, calendar = {}, set()
        try:
            for code, secid in INDEX_SECIDS.items():
                series = tencent_kline(secid, 90)
                filtered = {k: v for k, v in series.items() if beg <= k.replace("-", "") <= end}
                out[code] = filtered
                calendar |= set(filtered)
            if not calendar:
                raise RuntimeError("腾讯指数日线也为空")
            return out, sorted(calendar)
        except Exception as exc2:  # noqa: BLE001
            # 东财 push2his 断连 + 腾讯 501 同时段出现过：先试新浪，再退本地快照
            try:
                out3, cal3 = {}, set()
                for code in INDEX_SECIDS:
                    series = sina_index_kline(code, 120)
                    filtered = {k: v for k, v in series.items() if beg <= k.replace("-", "") <= end}
                    out3[code] = filtered
                    cal3 |= set(filtered)
                if not cal3:
                    raise RuntimeError("新浪指数日线在区间内为空")
                print("    腾讯指数日线不可用（%s），改由新浪行情提供" % exc2)
                DEGRADED.append("指数日线改由新浪行情提供")
                return out3, sorted(cal3)
            except Exception as exc3:  # noqa: BLE001
                print("    腾讯/新浪指数日线均不可用（%s / %s），改用本地历史快照" % (exc2, exc3))
            DEGRADED.append("指数日线沿用上次快照，指数涨跌幅可能未更新")
            snap = os.path.join(RAW, "index-klines.json")
            if not os.path.exists(snap):
                raise
            out = json.load(open(snap, encoding="utf-8"))
            calendar = set()
            for code, series in out.items():
                calendar |= {k for k in series if beg <= k.replace("-", "") <= end}
            if not calendar:
                raise
            return out, sorted(calendar)


def concept_universe():
    try:
        out = {}
        for pn in range(1, 8):
            d = get_json("https://push2.eastmoney.com/api/qt/clist/get", {
                "pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                "fid": "f3", "fs": "m:90+t:3", "fields": "f12,f14,f3",
            })
            data = d.get("data") or {}
            diff = data.get("diff") or []
            if not diff:
                break
            for x in diff:
                out[x["f14"]] = x["f12"]
            if len(out) >= (data.get("total") or 0):
                break
        if not out:
            raise RuntimeError("板块列表为空")
        return out
    except Exception as exc:  # noqa: BLE001
        path = os.path.join(RAW, "concept-universe.json")
        if not os.path.exists(path):
            raise
        print("    概念板块列表不可用（%s），沿用上次快照" % exc)
        DEGRADED.append("概念板块清单沿用上次快照")
        return json.load(open(path, encoding="utf-8"))


def zt_pool(compact):
    """东财涨停池分页拉全：pagesize 200 在涨停 400+ 的日子会漏掉中低位连板股。"""
    out, tc, page = [], 0, 0
    while page < 6:
        d = get_json("https://push2ex.eastmoney.com/getTopicZTPool", {
            "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
            "Pageindex": page, "pagesize": 200, "sort": "fbt:asc", "date": compact,
        })
        data = d.get("data") or {}
        tc = int(data.get("tc") or 0)
        chunk = data.get("pool") or []
        out.extend(chunk)
        if not chunk or len(out) >= tc or len(chunk) < 200:
            break
        page += 1
        time.sleep(0.3)
    seen, rows = set(), []
    for x in out:
        code = x.get("c")
        if code and code in seen:
            continue
        seen.add(code)
        rows.append(x)
    return tc or len(rows), rows


def stock_boards(item):
    code, market = item["c"], item.get("m", 0)
    try:
        d = get_json("https://push2.eastmoney.com/api/qt/slist/get", {
            "spt": 3, "fltt": 1, "invt": 2, "fields": "f12,f13,f14",
            "secid": "%s.%s" % (market, code), "pn": 1, "pz": 60, "po": 1, "np": 1,
        })
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("个股板块接口不可用：%s" % exc)
    return code, [x["f14"] for x in ((d.get("data") or {}).get("diff") or [])]


def kline(secid, beg, end):
    try:
        d = get_json("https://push2his.eastmoney.com/api/qt/stock/kline/get", {
            "secid": secid, "klt": 101, "fqt": 1, "beg": beg, "end": end,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        })
        out = {}
        for line in (((d.get("data") or {}).get("klines")) or []):
            p = line.split(",")
            out[p[0]] = {"close": float(p[2]), "pct": float(p[8]), "amount": float(p[6])}
        if not out:
            raise RuntimeError("东财日线为空")
        return out
    except Exception as first_err:  # noqa: BLE001
        try:
            series = tencent_kline(secid, 90)
            series = {k: v for k, v in series.items() if beg <= k.replace("-", "") <= end}
            # 腾讯 qfq 日线没有成交额（恒为 0）：用同花顺补上，否则「增量资金」永远为空
            if series and not any(v.get("amount") for v in series.values()):
                try:
                    amt = ths_kline_amount(secid.split(".", 1)[1])
                    hit = 0
                    for k, v in series.items():
                        if amt.get(k, 0) > 0:
                            v["amount"] = amt[k]
                            hit += 1
                    if not hit:
                        DEGRADED.append("个股成交额未取到（%s）" % secid)
                except Exception as exc:  # noqa: BLE001
                    print("    成交额补源失败 %s（%s）" % (secid, exc))
                    DEGRADED.append("个股成交额补源失败（%s）" % secid)
            return series
        except Exception as second_err:  # noqa: BLE001
            # 东财断连 + 腾讯 501 同时发生时不抛异常，交由上层沿用本地历史，避免整趟失败
            print("    日线双源失败 %s（东财 %s / 腾讯 %s），沿用本地历史"
                  % (secid, first_err, second_err))
            DEGRADED.append("部分个股日线沿用上次快照（%s）" % secid)
            return {}


def billboard(date):
    rows, page = [], 1
    while True:
        d = get_json("https://datacenter-web.eastmoney.com/api/data/v1/get", {
            "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW", "columns": "ALL",
            "filter": "(TRADE_DATE='%s')" % date, "pageNumber": page, "pageSize": 500,
        })
        res = d.get("result") or {}
        batch = res.get("data") or []
        rows.extend(batch)
        if page >= (res.get("pages") or 1) or not batch:
            break
        page += 1
    seen, uniq = set(), []
    for r in rows:
        code = r.get("SECURITY_CODE")
        if code in seen:
            continue
        seen.add(code)
        uniq.append({
            "code": code,
            "name": r.get("SECURITY_NAME_ABBR"),
            "net": round((r.get("BILLBOARD_NET_AMT") or 0) / 1e8, 2),
            "buy": round((r.get("BILLBOARD_BUY_AMT") or 0) / 1e8, 2),
            "sell": round((r.get("BILLBOARD_SELL_AMT") or 0) / 1e8, 2),
            "change": round(r.get("CHANGE_RATE") or 0, 2),
            "reason": r.get("EXPLANATION") or "",
        })
    uniq.sort(key=lambda x: x["net"], reverse=True)
    return {"totalNet": round(sum(x["net"] for x in uniq), 2), "rows": uniq}


# ---------------------------------------------------------------- 构建
def norm_hist_block(b):
    """同花顺原始板块 -> history.json 板块结构（stocks/c/n/pct/lbc/label）。"""
    stocks = []
    for s in (b.get("stocks") or b.get("stock_list") or []):
        stocks.append({
            "c": s.get("c") or s.get("code") or "",
            "n": s.get("n") or s.get("name") or "",
            "pct": s.get("pct") if s.get("pct") is not None else s.get("change_rate"),
            "time": s.get("time") or hms(s.get("first_limit_up_time")),
            "lbc": int(s.get("lbc") or s.get("continue_num") or 1),
            "label": s.get("label") or s.get("high") or s.get("high_days") or "",
            "type": s.get("type") or s.get("limit_up_type") or "",
            "reason": s.get("reason") or s.get("reason_type") or "",
        })
    return {"name": b.get("name") or "", "change": b.get("change"),
            "limit_up_num": b.get("limit_up_num"), "stocks": stocks}


def norm_hist_pool(p):
    """同花顺原始涨停池 -> history.json 池结构（list/c/n/pct/lbc/label/reason）。"""
    lst = []
    for s in (p.get("list") or []):
        lst.append({
            "c": s.get("c") or s.get("code") or "",
            "n": s.get("n") or s.get("name") or "",
            "pct": s.get("pct") if s.get("pct") is not None else s.get("change_rate"),
            "time": s.get("time") or hms(s.get("first_limit_up_time")),
            "lbc": int(s.get("lbc") or s.get("continue_num") or 1),
            "label": s.get("label") or s.get("high_days") or s.get("high") or "",
            "type": s.get("type") or s.get("limit_up_type") or "",
            "reason": s.get("reason") or s.get("reason_type") or "",
        })
    return {"total": p.get("total") or len(lst), "list": lst}


def build(dates, raw):
    """按给定的三个交易日构建 dataset。dates 为升序 YYYY-MM-DD。"""
    pools = {d: json.load(open(os.path.join(raw, "zt-%s.json" % d), encoding="utf-8")) for d in dates}
    boards = json.load(open(os.path.join(raw, "stock-boards.json"), encoding="utf-8"))
    universe = json.load(open(os.path.join(raw, "concept-universe.json"), encoding="utf-8"))
    stock_series = json.load(open(os.path.join(raw, "stock-klines.json"), encoding="utf-8"))
    bills = json.load(open(os.path.join(raw, "billboard.json"), encoding="utf-8"))
    board_klines = {}
    bk_path = os.path.join(raw, "board-klines.json")
    if os.path.exists(bk_path):
        board_klines = json.load(open(bk_path, encoding="utf-8"))

    d0, d1, d2 = dates

    # 题材板块：优先同花顺（板块涨跌幅 + 当日涨停成分股），缺失时回退东财聚合
    def load_opt(name):
        p = os.path.join(raw, name)
        if os.path.exists(p):
            try:
                return json.load(open(p, encoding="utf-8"))
            except Exception:  # noqa: BLE001
                return {}
        return {}

    ths_blocks_raw = load_opt("ths-blocks.json")
    ths_pools_raw = load_opt("ths-limitup.json")
    snapshots = load_opt("snapshots.json")
    news_items = load_opt("news.json")

    def bad_theme(name):
        return (not name) or excluded(name) or len(name.strip()) < 2 or name.endswith("板块")

    def theme_snapshot(d):
        """当日题材 -> {pct, count, first, lian, maxLbc, stocks[]}，来源同花顺板块涨停股。"""
        rows = {}
        for b in (ths_blocks_raw.get(d) or []):
            name = (b.get("name") or "").strip()
            if bad_theme(name):
                continue
            stocks = []
            for s in (b.get("stock_list") or []):
                if not s.get("code"):
                    continue
                lbc = int(s.get("continue_num") or 1)
                stocks.append({
                    "c": s["code"], "n": s.get("name") or s["code"],
                    "pct": round(s.get("change_rate") or 0, 2),
                    "time": hms(s.get("first_limit_up_time")),
                    "lbc": lbc,
                    "label": s.get("high") or ("首板" if lbc < 2 else "%d连板" % lbc),
                    "type": s.get("limit_up_type") or "",
                    "reason": s.get("reason_type") or "",
                })
            stocks.sort(key=lambda x: (-x["lbc"], x["time"]))
            rows[name] = {
                "pct": round((b.get("change") or 0), 2),
                "count": len(stocks) or int(b.get("limit_up_num") or 0),
                "first": sum(1 for s in stocks if s["lbc"] < 2),
                "lian": sum(1 for s in stocks if s["lbc"] >= 2),
                "maxLbc": max([s["lbc"] for s in stocks] or [0]),
                "stocks": stocks,
            }
        return rows

    ths_by_day = {d: theme_snapshot(d) for d in dates}

    if ths_by_day.get(d2):
        ranked = sorted(((n, v) for n, v in ths_by_day[d2].items() if v["count"] >= 2),
                        key=lambda kv: (-kv[1]["count"], -kv[1]["maxLbc"], kv[0]))
        top = [n for n, _ in ranked[:8]]
    else:
        # 回退：东财概念板块聚合（无当日涨停股明细）
        DEGRADED.append("同花顺题材板块不可用，题材页回退东财概念聚合（无涨停股明细）")
        agg = {}
        for d in dates:
            per = {}
            for x in pools[d]["pool"]:
                for b in boards.get(x["c"], []):
                    if b not in TOPIC_ALLOW:
                        continue
                    item = per.setdefault(b, {"count": 0, "first": 0, "lian": 0, "maxLbc": 0})
                    item["count"] += 1
                    lbc = x.get("lbc") or 1
                    item["lian" if lbc >= 2 else "first"] += 1
                    item["maxLbc"] = max(item["maxLbc"], lbc)
            agg[d] = per
        ranked = sorted(((b, v) for b, v in agg[d2].items() if v["count"] >= 2),
                        key=lambda kv: (-kv[1]["count"], -kv[1]["maxLbc"], kv[0]))
        top = [b for b, _ in ranked[:8]]
        for d in dates:
            ths_by_day[d] = {}
            for b, v in (agg.get(d) or {}).items():
                ths_by_day[d][b] = {"pct": None, "count": v["count"], "first": v["first"],
                                    "lian": v["lian"], "maxLbc": v["maxLbc"], "stocks": []}

    def em_stocks(theme, d):
        """同花顺当日未给出该题材成分股时，用东财涨停池按个股概念反推（口径标 em）。"""
        out = []
        for x in (pools.get(d) or {}).get("pool", []):
            if theme not in (boards.get(x["c"]) or []):
                continue
            lbc = int(x.get("lbc") or 1)
            out.append({
                "c": x["c"], "n": x["n"], "pct": round(x.get("zdp") or 0, 2),
                "time": hms(x.get("fbt")), "lbc": lbc,
                "label": "首板" if lbc < 2 else "%d连板" % lbc,
                "type": "", "reason": "",
            })
        out.sort(key=lambda s: (-s["lbc"], s["time"]))
        return out

    # ---- 30 个交易日矩阵：同一份同花顺板块数据，横轴为日期
    hist = load_opt("history.json")
    hist_dates = [d for d in (hist.get("dates") or []) if d and (not dates or d <= dates[-1])] or list(dates)
    hist_blocks = hist.get("blocks") or {}
    hist_pools = hist.get("pools") or {}
    # 修复：新抓取的交易日必须并入历史轴与板块/涨停池快照，否则 sectorDates /
    # ladder.dates / bigdata.histDates 会停在旧 history.json 的日期，整批被校验
    # 拒绝（表现为题材/梯队/大数据等模块长期不更新）。
    if dates:
        hist_dates = sorted(set(hist_dates) | set(dates))[-30:]
        for d in dates:
            if ths_blocks_raw.get(d):
                hist_blocks[d] = [norm_hist_block(b) for b in ths_blocks_raw[d]]
            if (ths_pools_raw.get(d) or {}).get("list"):
                hist_pools[d] = norm_hist_pool(ths_pools_raw[d])
    sector_dates = [mmdd(d) for d in hist_dates]
    if not hist_blocks:
        DEGRADED.append("历史题材数据不可用，题材页只保留最近两日")

    block_index = {}
    for d in hist_dates:
        dd = mmdd(d)
        for b in (hist_blocks.get(d) or []):
            nm = (b.get("name") or "").strip()
            if bad_theme(nm):
                continue
            st = b.get("stocks") or []
            block_index.setdefault(nm, {})[dd] = {
                "count": len(st) or int(b.get("limit_up_num") or 0),
                "pct": round(float(b.get("change") or 0), 2),
                "maxLbc": max([int(s.get("lbc") or 1) for s in st] or [0]),
            }

    recent5 = hist_dates[-5:] if len(hist_dates) >= 5 else hist_dates
    scored = []
    for nm, cells in block_index.items():
        total = sum(int((cells.get(mmdd(d)) or {}).get("count") or 0) for d in recent5)
        if total:
            scored.append((nm, total))
    scored.sort(key=lambda kv: (-kv[1], kv[0]))
    # 题材页每列要排「当日涨停数前 7」，只留 15 个会让历史列大面积留空，扩到 40 个
    top = [nm for nm, _ in scored[:40]] or list(top)

    def day_stocks(name, d):
        for b in (hist_blocks.get(d) or []):
            if (b.get("name") or "").strip() == name and b.get("stocks"):
                return b["stocks"]
        return []

    sector_rows = []
    for name in top:
        row = {"name": name, "code": universe.get(name, ""),
               "cells": dict(block_index.get(name) or {})}
        latest = row["cells"].get(mmdd(d2)) or {}
        row["stocks"] = {}
        for d in (d0, d1, d2):
            pool_d = day_stocks(name, d)
            if pool_d:
                row["stocks"][mmdd(d)] = pool_d
        cur = row["stocks"].get(mmdd(d2)) or []
        row.update({
            "pct": latest.get("pct"),
            "count": latest.get("count") or len(cur),
            "first": sum(1 for s in cur if int(s.get("lbc") or 1) < 2),
            "lian": sum(1 for s in cur if int(s.get("lbc") or 1) >= 2),
            "maxLbc": latest.get("maxLbc") or max([int(s.get("lbc") or 1) for s in cur] or [0]),
        })
        row["hasPrev"] = bool(row["cells"].get(mmdd(d1)))
        sector_rows.append(row)

    # 个股详情：合并东财涨停池（成交额/总市值）+ 同花顺（类型/原因/封单/换手）+ 腾讯快照（开高低收）
    stocks_detail = {}
    # 倒序遍历：同一只股票优先保留最新交易日的详情（含腾讯快照）
    for d in reversed(dates):
        ths_map = {}
        for s in ((ths_pools_raw.get(d) or {}).get("list") or []):
            if s.get("code"):
                ths_map[s["code"]] = s
        for x in (pools.get(d) or {}).get("pool", []):
            code = x["c"]
            if code in stocks_detail:
                continue
            t = ths_map.get(code) or {}
            # 腾讯快照只对应最新交易日；历史交易日不用快照，避免开高低收串日
            snap = (snapshots.get(code) or {}) if d == d2 else {}

            def num(a, b, scale=1.0):
                v = a if a not in (None, "") else b
                try:
                    return round(float(v) / scale, 2)
                except Exception:  # noqa: BLE001
                    return None

            stocks_detail[code] = {
                "code": code,
                "name": x.get("n") or t.get("name") or code,
                "date": d,
                "pct": round(float(x.get("zdp") or t.get("change_rate") or 0), 2),
                "price": round((x.get("p") or 0) / 1000.0, 2) if x.get("p") else t.get("latest"),
                "type": t.get("limit_up_type") or "",
                "reason": t.get("reason_type") or "",
                "first": hms(t.get("first_limit_up_time")) or hms(x.get("fbt")),
                "last": hms(t.get("last_limit_up_time")) or hms(x.get("lbt")),
                "openTimes": int(t.get("open_num") if t.get("open_num") is not None else (x.get("zbc") or 0)),
                "seal": num(t.get("order_amount"), x.get("fund"), 1e8),
                "turnover": round(float(t.get("turnover_rate") or x.get("hs") or 0), 2),
                "amount": num(x.get("amount"), (snap.get("amount") or 0) * 1e8, 1e8),
                "floatMv": num(t.get("currency_value"), x.get("ltsz") or (snap.get("floatMv") or 0) * 1e8, 1e8),
                "totalMv": num(x.get("tshare"), (snap.get("totalMv") or 0) * 1e8, 1e8),
                "open": snap.get("open"), "high": snap.get("high"),
                "low": snap.get("low"), "close": snap.get("close"),
                "days": t.get("high_days") or ("%d连板" % (x.get("lbc") or 1)
                                               if (x.get("lbc") or 1) >= 2 else "首板"),
            }

    theme_of = {}
    for name, v in ths_by_day.get(d2, {}).items():
        for s in v["stocks"]:
            theme_of.setdefault(s["c"], []).append(name)
    theme_of_names = set(theme_of.keys())          # 个股代码 → 所属题材
    theme_today = set(ths_by_day.get(d2, {}).keys())  # 当日题材板块名
    HOT_ALIAS = {
        "AI": ["人工智能", "AIGC概念", "AI应用"],
        "算力": ["数据中心(AIDC)", "算力租赁", "智算中心（AIDC）"],
        "半导体": ["芯片概念", "半导体概念", "存储芯片"],
        "机器人": ["机器人概念", "人形机器人", "减速器"],
        "军工": ["军工装备", "国防军工", "商业航天"],
        "医药": ["创新药", "医药电商", "化学制药"],
        "新能源": ["光伏概念", "储能", "固态电池"],
    }

    def is_hot_tag(tag):
        if tag in theme_today:
            return True
        for alias in HOT_ALIAS.get(tag, []):
            if alias in theme_today:
                return True
        return any(tag in n or n in tag for n in theme_today if len(n) >= 2)

    # 指数
    idx = {}
    idx_path = os.path.join(raw, "indices.json")
    if os.path.exists(idx_path):
        idx_raw = json.load(open(idx_path, encoding="utf-8"))
        for r in idx_raw.get("rows", []):
            code = r.get("thscode")
            if not code or r.get("time") not in dates:
                continue
            idx.setdefault(code, {})[r["time"]] = {
                "close": round(r["close"], 2) if r.get("close") is not None else None,
                "pct": round(r["change_ratio"], 2) if r.get("change_ratio") is not None else None,
            }
    idx_path2 = os.path.join(raw, "index-klines.json")
    if os.path.exists(idx_path2):
        for code, series in json.load(open(idx_path2, encoding="utf-8")).items():
            for d in dates:
                if d in series:
                    idx.setdefault(code, {})[d] = series[d]

    pool_by_day = {d: {x["c"]: x for x in pools[d]["pool"]} for d in dates}
    bills_map = {d: {x["code"]: x for x in (bills.get(d) or {}).get("rows", [])} for d in dates}

    stock_names = {}
    for p in pools.values():
        for x in p["pool"]:
            stock_names[x["c"]] = {"n": x["n"], "hybk": x.get("hybk") or ""}

    union = set()
    for d in dates:
        union |= set(pool_by_day[d])

    # 涨停原因按交易日归档：连板梯队「概念/原因」列优先展示同花顺官方原因，
    # 概念/行业只作为该日无原因快照时的回退，不能再把概念标签冒充涨停原因。
    reason_by_day = {}
    for d in hist_dates:
        m = {}
        for x in ((hist_pools.get(d) or {}).get("list") or []):
            code = x.get("c")
            reason = (x.get("reason") or "").strip()
            if code and reason:
                m[code] = reason
        reason_by_day[d] = m
    for d in dates:
        for x in ((ths_pools_raw.get(d) or {}).get("list") or []):
            code = x.get("code")
            reason = (x.get("reason_type") or "").strip()
            if code and reason:
                reason_by_day.setdefault(d, {}).setdefault(code, reason)

    def day_cell(code, day_pool, date):
        x = day_pool.get(code)
        if x:
            lbc = x.get("lbc") or 1
            return {"t": ("%d连板" % lbc if lbc >= 2 else "首板"), "k": "state",
                    "sub": "回封" if (x.get("zbc") or 0) > 0 else ""}
        pct = stock_series.get(code, {}).get(date, {}).get("pct")
        if pct is None:
            return {"t": "—", "k": "num", "dir": "down"}
        return {"t": "%+.2f" % pct, "k": "num", "dir": "up" if pct >= 0 else "down"}

    lian, shou, duan = [], [], []
    for code in union:
        info = stock_names.get(code) or {"n": code, "hybk": ""}
        thematic = [b for b in (boards.get(code) or []) if b in TOPIC_ALLOW]
        concept_text = thematic[0] if thematic else ""
        if info["hybk"] and info["hybk"] != concept_text:
            concept_text = (concept_text + "+" + info["hybk"]) if concept_text else info["hybk"]
        row = {"name": info["n"], "code": code,
               "side": {"t": "龙虎", "c": "green"} if code in bills_map[d2] else None,
               "concepts": concept_text or "—",
               "concept": "+".join(thematic) if thematic else "—",
               "industry": info["hybk"] or "—",
               "boards": thematic,
               "themes": theme_of.get(code, []),
               "reason": (reason_by_day.get(d2) or {}).get(code) or "",
               "reasons": {mmdd(d): (reason_by_day.get(d) or {}).get(code) or "" for d in hist_dates}}
        for d in dates:
            row["d" + mmdd(d)] = day_cell(code, pool_by_day[d], d)
        if code in pool_by_day[d2]:
            (lian if (pool_by_day[d2][code].get("lbc") or 1) >= 2 else shou).append((pool_by_day[d2][code], row))
        elif code in pool_by_day[d1]:
            duan.append((pool_by_day[d1][code], row))

    lian.sort(key=lambda kv: (-(kv[0].get("lbc") or 1), -(kv[0].get("amount") or 0)))
    shou.sort(key=lambda kv: -(kv[0].get("amount") or 0))
    duan.sort(key=lambda kv: -(kv[0].get("amount") or 0))
    max_lbc = max([(x.get("lbc") or 1) for x in pools[d2]["pool"]] or [0])

    groups = [
        {"title": "连板梯队", "stat": "%d 只 · 最高 %d 连板" % (len(lian), max_lbc), "tone": "",
         "rows": [r for _, r in lian]},
        {"title": "断板 / 炸板", "stat": "%d 只 · %s涨停未延续" % (len(duan), md_cn(d1)), "tone": "alt",
         "rows": [r for _, r in duan]},
        {"title": "首板股", "stat": "%d 只 · 首板" % len(shou), "tone": "last",
         "rows": [r for _, r in shou]},
    ]

    # ---- 30 个交易日的梯队格子：逐日回填涨停 / 断板
    ladder_dates = [mmdd(d) for d in hist_dates]
    day_index = {}
    for d in hist_dates:
        day_index[mmdd(d)] = {x["c"]: x for x in ((hist_pools.get(d) or {}).get("list") or [])}
    # 同花顺口径只含沪深+创业板/科创板，北交所涨停股不在其中，用当日东财池兜底补格子
    em_index = {}
    for d in dates:
        em_index[mmdd(d)] = {x["c"]: int(x.get("lbc") or 1)
                             for x in (pools.get(d) or {}).get("pool", [])}
    for group in groups:
        for row in group["rows"]:
            code = row.get("code")
            cells = {}
            for i, dd in enumerate(ladder_dates):
                info = (day_index.get(dd) or {}).get(code)
                em_lbc = (em_index.get(dd) or {}).get(code)
                if info:
                    lbc = int(info.get("lbc") or 1)
                    # 同花顺的 high 常是「13天8板」这类非连续口径，直接按 lbc 输出会误标成「8连板」
                    label = (info.get("label") or "").strip()
                    if not label:
                        label = "首板" if lbc < 2 else "%d连板" % lbc
                    # o = 该日连板高度（前端按选中交易日排序用），力求与格子显示的标签一致：
                    # 「N天M板」的 M 是累计板数、不是连续高度，改用东财连续板数，避免虚高排到真高标之前
                    if "天" in label and "板" in label:
                        height = int(em_lbc or 1)
                    elif label == "首板":
                        height = 1
                    elif "连板" in label:
                        height = int(label.replace("连板", "").strip() or lbc)
                    else:
                        height = lbc
                    cells[dd] = {"t": label, "o": height, "k": "state"}
                elif em_lbc:
                    cells[dd] = {"t": "首板" if em_lbc < 2 else "%d连板" % em_lbc,
                                 "o": em_lbc, "k": "state"}
                elif i and ((day_index.get(ladder_dates[i - 1]) or {}).get(code)
                            or (em_index.get(ladder_dates[i - 1]) or {}).get(code)):
                    cells[dd] = {"t": "断板", "k": "broken"}
            row["cells"] = cells

    # 消息面：真实新闻（财联社电报 / 中国政府网 / 发改委），缺失时回退盘后速览
    briefs = []
    briefs_all = []
    if news_items:
        tone_map = {"official": "brown", "cls": "red"}
        for i, it in enumerate(news_items, 1):
            tags = []
            for t in (it.get("tags") or [])[:4]:
                tags.append([t, "hot" if is_hot_tag(t) else "concept"])
            if not tags:
                tags = [[it.get("source") or "市场消息", "concept"]]
            briefs_all.append({
                "id": "b%d" % i, "rank": i,
                "hot": (it.get("score") or 0) >= 4,
                "tone": tone_map.get(it.get("kind"), "dark") if i <= 3 else "dark",
                "title": it.get("title") or "",
                "tags": tags,
                "summary": it.get("body") or "",
                "time": it.get("time") or "",
                "source": it.get("source") or "",
                "url": it.get("url") or "",
                "deep": bool(it.get("deep")),
                "col": it.get("col") or "",
                "policy": bool(it.get("policy")),
                "paper": bool(it.get("paper")),
            })
    briefs = briefs_all[:12]          # 首页消息面仍只放 12 条
    if not briefs:
        DEGRADED.append("消息面新闻源不可用，回退收盘行情速览")
        rank = 1
        for d in reversed(dates):
            sh = idx.get("000001.SH", {}).get(d, {})
            sz = idx.get("399001.SZ", {}).get(d, {})
            cy = idx.get("399006.SZ", {}).get(d, {})
            p = sh.get("pct")
            tc = pools[d]["tc"]
            briefs.append({
                "id": "b%d" % rank, "rank": rank, "hot": True,
                "tone": "red" if (p or 0) > 0 else "green",
                "title": ("%s收盘：沪指%+.2f%%，涨停 %d 家" % (md_cn(d), p, tc)) if p is not None
                         else ("%s收盘：涨停 %d 家" % (md_cn(d), tc)),
                "tags": [["上证指数", "hot"], ["收盘复盘", "concept"]],
                "summary": "沪指 %s（%s%%）· 深成指 %s（%s%%）· 创业板 %s（%s%%）· 涨停 %d 家。"
                           % (sh.get("close", "—"), ("%+.2f" % p) if p is not None else "—",
                              sz.get("close", "—"), ("%+.2f" % sz["pct"]) if sz.get("pct") is not None else "—",
                              cy.get("close", "—"), ("%+.2f" % cy["pct"]) if cy.get("pct") is not None else "—", tc),
                "time": "%s 15:00" % d, "source": "收盘复盘", "url": "",
            })
            rank += 1

    # 消息归档：按每条消息自身的日期累积，供前端按日期分组回看；保留最近 30 天、每天最多 20 条
    news_archive = {}
    prev_briefs = []
    try:
        old_path = os.path.join(APP, "data.json")
        if os.path.exists(old_path):
            with open(old_path, encoding="utf-8") as fh:
                prev = json.load(fh)
            loaded = prev.get("newsArchive") or {}
            if isinstance(loaded, dict):
                news_archive = {k: v for k, v in loaded.items() if isinstance(v, list)}
            if isinstance(prev.get("briefs"), list):
                prev_briefs = prev["briefs"]
    except Exception as exc:  # noqa: BLE001
        print("    历史消息归档读取失败：%s" % exc)

    def _news_key(text):
        return "".join(ch for ch in (text or "") if ch.isalnum())[:16]

    if not briefs_all:
        briefs_all = list(briefs)     # 降级速览也要进归档
    # 上一版 briefs 与本次抓到的全部条目都并入归档：首页只展示 12 条，
    # 但归档要留全，否则深度稿/政策稿一被挤出首页就永久丢失
    for b in list(prev_briefs) + list(briefs_all):
        day = (b.get("time") or "")[:10] or d2
        bucket = [x for x in news_archive.get(day, []) if _news_key(x.get("title")) != _news_key(b.get("title"))]
        bucket.append(b)
        # 桶内先按时间倒序，再按重要度稳定排序：热/政策/深度在前，其次是较新的
        bucket.sort(key=lambda x: (x.get("time") or ""), reverse=True)
        bucket.sort(key=lambda x: (-int(bool(x.get("hot"))), -int(bool(x.get("policy") or x.get("deep")))))
        news_archive[day] = bucket[:20]
    # 同一天内重排 id/rank，避免不同批次合并后出现重复 id
    for day in list(news_archive.keys()):
        items = news_archive[day][:20]
        news_archive[day] = [dict(x, id="b%d" % (i + 1), rank=i + 1) for i, x in enumerate(items)]
    news_archive = {k: news_archive[k] for k in sorted(news_archive.keys())[-30:]}
    print("    消息归档：%d 个日期 / %d 条" % (len(news_archive), sum(len(v) for v in news_archive.values())))

    # 涨停池完整性自检：抓取被截断时宁可显式标注，也不要静默把个股标成断板
    pool_gaps = []
    for d in dates:
        em_tc = int((pools.get(d) or {}).get("tc") or 0)
        em_n = len((pools.get(d) or {}).get("pool") or [])
        if em_tc and em_n < em_tc:
            pool_gaps.append("东财涨停池 %s 仅取回 %d/%d 家，该日断板分组可能少于实际"
                             % (md_cn(d), em_n, em_tc))
        ths_p = ths_pools_raw.get(d) or {}
        ths_n, ths_total = len(ths_p.get("list") or []), int(ths_p.get("total") or 0)
        if ths_total and ths_n < ths_total:
            pool_gaps.append("同花顺涨停池 %s 仅取回 %d/%d 家，该日历史格子可能有空缺"
                             % (md_cn(d), ths_n, ths_total))

    # ---- 大数据：概念维度 Top10
    # 「主力净流入」取同花顺概念资金流当日快照（全成分股口径，净额降序前 50）；
    # 概念全成分股接口不可得时，其余指标以当日涨停股为样本计算，口径写在问号弹层里。
    # 指标顺序：dde → 主力净流入 → 进攻强度 → 增量资金 → 涨停封单总额 → 接力人气
    hot_rank = load_opt("hot-rank.json")
    flow = load_opt("concept-flow.json") or {}
    sflow = load_opt("stock-flow.json") or {}
    # 东财数据中心资金流（主力净流入 / 大单净额）：push2 全系连不上，改走 datacenter-web 报表，
    # 由 scripts/fetch_flow_em.py 落盘。有当日数据时优先于同花顺（主力=超大单+大单口径）。
    emflow = load_opt("flow-em.json") or {}
    em_date = str(emflow.get("date") or "")[:10]
    # 只要快照日期落在本次展示窗口内就用它：东财资金流是「当日快照」，
    # 但盘后那次抓取会留在 raw 里，第二天重算历史日时不该把它丢掉（12-01 就是这样丢的）。
    em_stocks = (emflow.get("stocks") or {}) if (em_date and dates and em_date in dates) else {}
    em_boards = (emflow.get("boards") or []) if em_stocks else []
    em_ok = bool(em_stocks)
    cu_pairs = load_opt("concept-universe.json") or {}

    def norm_concept(s):
        s = re.sub(r"[（(][^）)]*[）)]", "", str(s or ""))
        s = re.sub(r"(概念|板块|指数)$", "", s)
        return re.sub(r"[\s\-—_/]", "", s).lower()

    cu_index = {}
    for _nm, _bk in cu_pairs.items():
        if isinstance(_bk, str) and _bk.startswith("BK"):
            cu_index.setdefault(norm_concept(_nm), _bk)
    for _b in em_boards:
        if _b.get("code"):
            cu_index.setdefault(norm_concept(_b.get("name")), _b["code"])
    em_board_map = {b.get("code"): b for b in em_boards if b.get("code")}

    def pick_flow(snap):
        """资金流页面只有当天快照：按抓取时点判断它对应哪个交易日。"""
        rows = [r for r in (snap.get("rows") or []) if r]
        fdate = str(snap.get("date") or "")[:10]
        if not rows or not fdate or not dates:
            return "", []
        if fdate in dates:
            return fdate, rows
        stamp = str(snap.get("fetchedAt") or "")
        try:
            mins = int(stamp[11:13]) * 60 + int(stamp[14:16])
        except (ValueError, IndexError):
            return "", []
        # 盘前抓到的仍是上一交易日收盘数据，归到最新交易日
        if mins < 9 * 60 + 30 and dates[-1] < fdate:
            return dates[-1], rows
        return "", []

    flow_date, flow_rows = pick_flow(flow)
    sflow_date, sflow_rows = pick_flow(sflow)
    BIGDATA_METRICS = [
        {"key": "mainflow", "title": "主力净流入", "unit": "亿元",
         "available": bool(flow_rows or em_boards),
         "why": "本次运行既没取到东财数据中心资金流，也没取到同花顺概念资金流（接口不可达或当日尚未收盘），下次运行补全。",
         "desc": "该概念成分股当日主力资金净额合计（流入 − 流出），正值越大说明资金越偏进攻。"
                 "优先取东财数据中心当日个股资金流按板块成分股聚合（主力＝超大单＋大单）；"
                 "东财不可达时回退同花顺概念资金流（全部委托口径），两者口径不同、不可跨源比较。"
                 "东财与同花顺都只提供最新交易日，当日收盘后由本次运行取回并归档到 data/raw/bigdata-arch.json，历史交易日显示的是当天归档下来的结果。"},
        {"key": "attack", "title": "进攻强度", "unit": "%", "available": True,
         "desc": "自建口径：封单额 ÷ 成交额 × 100，衡量封板资金相对当日换手的坚决程度，与其他平台原值不可直接比较。"},
        {"key": "inflow", "title": "增量资金", "unit": "%", "available": True,
"desc": "当日成交额相对于上一交易日的增长情况，可能反映交易活跃度的变化。"
                  "本页口径：以该概念当日涨停股为样本，比较同一批股票在两个交易日的成交额合计；"
                  "上一交易日成交额合计不足 5000 万的概念不参与，避免极小分母把倍数放大到失真。"},
        {"key": "fund", "title": "涨停封单总额", "unit": "亿元", "available": True,
         "desc": "该概念当日涨停股封单额合计，封单越大说明承接越坚决。"
                 "数据取自同花顺涨停池的封单额字段（元），汇总后换算为亿元。"},
        {"key": "hot", "title": "接力人气", "unit": "万热度", "available": True,
         "desc": "某概念中所有成分股人气排名的平均值，可能反映参与接力的情绪。"
                 "本页口径：以该概念当日涨停股为样本，取同花顺热度榜热度值求平均；热度榜只有当日快照。"},
    ]
    STOCK_METRICS = [
        {"key": "mainflow", "title": "主力净流入", "unit": "亿元",
         "available": bool(sflow_rows or em_stocks),
         "why": "本次运行未取到个股资金流（东财数据中心与同花顺均不可达，或当日尚未收盘），下次运行补全。",
         "desc": "单只股票当日主力资金净额（流入 − 流出）。优先取东财数据中心（主力＝超大单＋大单）；"
                 "东财不可达时回退同花顺个股资金流（全部委托口径，不是大单口径），两者不可跨源比较。"
                 "东财与同花顺都只提供最新交易日，当日收盘后归档，历史交易日显示当天归档值。"},
        {"key": "attack", "title": "进攻强度", "unit": "%", "available": True,
         "desc": "自建口径：封单额 ÷ 流通市值 × 100（不用成交额做分母，一字板成交额极小会被放大到几千 %），衡量该股封板资金相对流通盘的坚决程度，与其他平台原值不可直接比较。"},
        {"key": "inflow", "title": "增量资金", "unit": "%", "available": True,
"desc": "当日成交额相对于上一交易日的增长情况，可能反映交易活跃度的变化。"
                  "本页口径：当日涨停股逐只比较上一交易日成交额，剔除当日成交额不足 1 亿元、"
                  "或上一交易日成交额不足 5000 万的标的（极小分母会把倍数放大到失真）。"},
        {"key": "fund", "title": "涨停封单总额", "unit": "亿元", "available": True,
         "desc": "该股当日涨停封单金额，封单越大说明承接越坚决，取自同花顺涨停池封单额字段。"},
        {"key": "hot", "title": "接力人气", "unit": "万热度", "available": True,
         "desc": "该股在同花顺热度榜的热度值，越高说明当日关注度越高。热度榜只提供最新交易日，当日收盘后归档，历史交易日显示当天归档值。"},
        {"key": "dde", "title": "大单净额", "unit": "亿元", "available": bool(em_stocks),
         "why": "东财 push2 与通达信 DDE 原值都取不到；本页改用东财数据中心的大单流入−流出，取不到时不显示该卡片。",
         "desc": "该股当日大单净额＝大单流入 − 大单流出（东财口径，不含超大单），用来判断大资金是净买还是净卖。"
                 "它与通达信 DDE 决策系统不是同一套算法，数值不可直接对比。东财只提供最新交易日，当日收盘后归档，历史交易日显示当天归档值。"},
    ]
    bigdata = {"dates": [], "metrics": BIGDATA_METRICS, "stockMetrics": STOCK_METRICS,
               "byDate": {}, "flowDate": flow_date, "stockFlowDate": sflow_date,
               "emFlowDate": em_date if em_ok else "",
               "flowSource": ("em" if em_ok else ("ths" if flow_rows else ""))}
    # 只有当日快照、隔天取不回来的指标：主力净流入 / 接力人气 / 大单净额
    BIGDATA_ARCH_KEYS = ("mainflow", "hot", "dde")
    bigdata_arch = load_opt("bigdata-arch.json") or {}
    for day in dates:
        blocks = ths_blocks_raw.get(day) or []
        limit_map = {x.get("code"): x for x in ((ths_pools_raw.get(day) or {}).get("list") or [])}
        prev = dates[dates.index(day) - 1] if dates.index(day) > 0 else ""
        hot_day = hot_rank.get(day) or {}
        rec = {m["key"]: [] for m in BIGDATA_METRICS if m["available"]}
        for b in blocks:
            name = (b.get("name") or "").strip()
            codes = [s.get("code") for s in (b.get("stock_list") or []) if s.get("code")]
            if not name or not codes:
                continue
            fund = sum(float((limit_map.get(c) or {}).get("order_amount") or 0) for c in codes)
            amt_now = sum(float(((stock_series.get(c) or {}).get(day) or {}).get("amount") or 0)
                          for c in codes)
            amt_prev = sum(float(((stock_series.get(c) or {}).get(prev) or {}).get("amount") or 0)
                           for c in codes) if prev else 0
            rates = [float((hot_day.get(c) or {}).get("rate") or 0)
                     for c in codes if c in hot_day]
            sub = "%d 家涨停" % len(codes)
            if amt_prev >= 5e7 and amt_now > 0:
                rec["inflow"].append({"name": name, "sub": sub,
                                      "value": round((amt_now / amt_prev - 1) * 100, 2)})
            if fund > 0:
                rec["fund"].append({"name": name, "sub": sub, "value": round(fund / 1e8, 2)})
            if rates:
                rec["hot"].append({"name": name, "sub": sub,
                                   "value": round(sum(rates) / len(rates) / 1e4, 2)})
            if fund > 0 and amt_now > 0:
                rec["attack"].append({"name": name, "sub": sub,
                                      "value": round(fund / amt_now * 100, 2)})
            # 主力净流入：东财数据中心优先（按板块成分股聚合）。
            # 对不上东财板块的概念不做「涨停股样本」凑数——样本合计与成分股合计不可比，
            # 混在一张榜里会误导排序，宁可少几个概念，缺口的解释写在指标说明里。
            if day == em_date and em_boards and "mainflow" in rec:
                card = em_board_map.get(cu_index.get(norm_concept(name)) or "")
                if card and int(card.get("n") or 0) >= 3:
                    rec["mainflow"].append({"name": name, "sub": "%d 只成分股" % int(card["n"]),
                                            "value": round(float(card.get("net") or 0), 2)})
        if day == flow_date and not (day == em_date and em_boards):
            for r in flow_rows:
                try:
                    net = round(float(r.get("net")), 2)
                except (TypeError, ValueError):
                    continue
                rec.setdefault("mainflow", []).append(
                    {"name": (r.get("name") or "").strip(),
                     "sub": "%d 只成分股" % int(r.get("n") or 0), "value": net})
        # ---- 个股维度：榜单以单只股票展示
        srec = {m["key"]: [] for m in STOCK_METRICS if m["available"]}
        for x in ((ths_pools_raw.get(day) or {}).get("list") or []):
            code, nm = x.get("code"), (x.get("name") or "").strip()
            if not code or not nm:
                continue
            fund = float(x.get("order_amount") or 0)
            amt_now = float(((stock_series.get(code) or {}).get(day) or {}).get("amount") or 0)
            amt_prev = float(((stock_series.get(code) or {}).get(prev) or {}).get("amount") or 0) if prev else 0
            sub = "%s · %s" % (code, x.get("hybk") or "涨停")
            if fund > 0:
                srec["fund"].append({"name": nm, "sub": sub, "value": round(fund / 1e8, 2)})
            fmv = float(x.get("currency_value") or 0)
            if fund > 0 and fmv > 0:
                # 封单额占流通市值比例：涨停股成交额常被一字板压到极小，
                # 用成交额做分母会放大到几千 %，改用流通市值才可比
                srec["attack"].append({"name": nm, "sub": sub,
                                       "value": round(fund / fmv * 100, 2)})
            if amt_prev >= 5e7 and amt_now >= 1e8:
                srec["inflow"].append({"name": nm, "sub": sub,
                                       "value": round((amt_now / amt_prev - 1) * 100, 2)})
            rate = float((hot_day.get(code) or {}).get("rate") or 0)
            if rate > 0:
                srec["hot"].append({"name": nm, "sub": sub, "value": round(rate / 1e4, 2)})
        if day == sflow_date and not (day == em_date and em_stocks):
            for r in sflow_rows:
                try:
                    net = round(float(r.get("net")), 2)
                except (TypeError, ValueError):
                    continue
                nm = (r.get("name") or "").strip()
                if not nm:
                    continue
                srec.setdefault("mainflow", []).append(
                    {"name": nm, "sub": "%s · %s" % (r.get("code") or "", r.get("chg") or ""),
                     "value": net})
        if day == em_date and em_stocks:
            for code, v in sorted(em_stocks.items(), key=lambda kv: -kv[1]["p"])[:50]:
                srec.setdefault("mainflow", []).append(
                    {"name": v["n"], "sub": "%s · 主力净额" % code, "value": v["p"]})
                # dde 卡片：同日同股的大单（不含超大单）净额
            dde_top = [(c, v) for c, v in em_stocks.items() if v.get("d") is not None]
            dde_top.sort(key=lambda kv: -kv[1]["d"])
            for code, v in dde_top[:50]:
                srec.setdefault("dde", []).append(
                    {"name": v["n"], "sub": "%s · 大单净额" % code, "value": v["d"]})

        # 当日没取到的「只有当日快照」指标，用归档里这一天的结果补位
        arch_day = bigdata_arch.get(day) or {}
        for dim, cur in (("concept", rec), ("stock", srec)):
            for key, rows in (arch_day.get(dim) or {}).items():
                if rows and not cur.get(key):
                    cur[key] = [dict(r) for r in rows]

        out = {}
        for key, rows in rec.items():
            rows.sort(key=lambda x: -x["value"])
            out[key] = rows[:10]
        sout = {}
        for key, rows in srec.items():
            rows.sort(key=lambda x: -x["value"])
            sout[key] = rows[:10]
        bigdata["byDate"][day] = {"concept": out, "stock": sout}
        bigdata["dates"].append(day)

    # 把本次算出的当日快照写进归档，明天重算历史日时还能读回来
    arch_new = {}
    for day in bigdata["dates"]:
        block = bigdata["byDate"].get(day) or {}
        arch_new[day] = {dim: {k: v for k, v in (block.get(dim) or {}).items()
                               if k in BIGDATA_ARCH_KEYS and v}
                         for dim in ("concept", "stock")}
    bigdata["archivedDays"] = len(save_bigdata_arch(arch_new))

    # ---- 涨停封单：当日全部涨停股（不筛市值、不截前 N），按封流比降序；前端展示前 30，全量按日归档
    seal_by_day = {}
    for day in dates:
        pool = (ths_pools_raw.get(day) or {}).get("list") or []
        if pool:
            rows = seal_rows_of(pool, stocks_detail, day)
            if rows:
                seal_by_day[day] = rows
    seal_hist = save_seal_arch(seal_by_day)

    def seal_block(day):
        rows = seal_by_day.get(day) or []
        return {
            "date": day,
            "total": len(rows),
            "top": 30,
            "rows": rows,
            "stats": {
                "ge5": sum(1 for r in rows if r["sfr"] >= 5),
                "yizi": sum(1 for r in rows if "一字" in (r.get("t") or "")),
                "amount": round(sum(r["a"] for r in rows) / 1e4, 2),
            },
        }

    # 按日存全部涨停股封单：前端切到哪一天就显示哪一天，缺日显示「该日暂无数据」，
    # 不再用最新交易日的数据冒充历史日
    bigdata["sealByDate"] = {day: seal_block(day) for day in dates if seal_by_day.get(day)}
    seal_day = ""
    for day in reversed(dates):
        if seal_by_day.get(day):
            seal_day = day
            break
    bigdata["seal"] = seal_block(seal_day) if seal_day else {"date": "", "total": 0, "top": 30, "rows": [], "stats": {}}
    bigdata["seal"]["archivedDays"] = len(seal_hist)

    # ---- 横盘突破 / 创历史新高（全市场扫描，当日快照，按日归档 30 天）
    bo = ensure_breakout(d2)
    bigdata["breakout"] = {
        "date": str(bo.get("date") or ""),
        "generatedAt": str(bo.get("generatedAt") or ""),
        "pool": bo.get("pool") or {},
        "params": bo.get("params") or {},
        "flat": bo.get("flat") or {"total": 0, "rows": []},
        "high": bo.get("high") or {"total": 0, "rows": []},
    }
    bo_path = os.path.join(RAW, "breakout-archive.json")
    try:
        bo_arch = json.load(open(bo_path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        bo_arch = {}
    # 回溯日（days）一并归档：切换大数据日期时按当日看横盘突破
    for day, block in (bo.get("days") or {}).items():
        if not day or not (block.get("flat") or block.get("high")):
            continue
        bo_arch[day] = {
            "date": day,
            "params": bo.get("params") or {},
            "pool": bo.get("pool") or {},
            "flat": block.get("flat") or {"total": 0, "rows": []},
            "high": block.get("high") or {"total": 0, "rows": []},
        }
    if bigdata["breakout"]["date"] and (bigdata["breakout"]["flat"].get("rows") or bigdata["breakout"]["high"].get("rows")):
        bo_arch[bigdata["breakout"]["date"]] = bigdata["breakout"]
    bo_arch = {k: bo_arch[k] for k in sorted(bo_arch)[-30:]}
    try:
        atomic_write(bo_path, json.dumps(bo_arch, ensure_ascii=False, separators=(",", ":")))
    except Exception as exc:  # noqa: BLE001
        print("    横盘突破归档写入失败：%s" % exc)
    bigdata["breakoutByDate"] = bo_arch
    # 大数据日期条：最近 15 个交易日（覆盖约三周，能回看更早的横盘突破）
    bigdata["histDates"] = list(hist_dates)[-15:] if hist_dates else list(dates)

    now = datetime.now(CST)
    return {
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "refreshStamp": "%s 15:30" % d2,
        "dates": dates,
        "sectorDates": sector_dates,
        "indices": idx,
        "sectorRows": sector_rows,
        "stocks": stocks_detail,
        "briefs": briefs,
        "newsArchive": news_archive,
        "bigdata": bigdata,
        "billboard": bills,
        "ladder": {"dates": ladder_dates, "maxLbc": max_lbc, "groups": groups},
        "sources": [
            {"name": "东方财富", "detail": "指数日线、涨停池（成交额/总市值/连板数）、龙虎榜明细"},
            {"name": "同花顺", "detail": "题材板块与当日涨停成分股（涨停类型、涨停原因、开板次数、封单额、换手率、流通市值）"},
            {"name": "腾讯证券", "detail": "个股收盘快照（开盘/最高/最低/收盘/成交额/流通市值/总市值）"},
            {"name": "财联社 / 中国政府网 / 国家发展改革委", "detail": "消息面电报与官方要闻（标题、时间、原文链接）"},
        ],
        "gaps": [
            "板块涨跌家数与资金流接口未开通，题材页以真实首板/连板结构替代",
            "炸板池明细不可用，回封标记取自涨停池 zbc 字段",
        ] + pool_gaps,
        "dataDate": d2,
    }


# ---------------------------------------------------------------- 校验
def validate(data, dates):
    errs = []
    if len(dates) != 3:
        errs.append("交易日数量不是 3：%s" % dates)
    if not data["sectorRows"]:
        errs.append("题材板块为空")
    if len(data["sectorRows"]) < 3:
        errs.append("题材板块少于 3 个：%d" % len(data["sectorRows"]))
    idx = data["indices"]
    idx_missing = [code for code in INDEX_SECIDS
                   if not (idx.get(code) or {}).get(dates[-1], {}).get("close")]
    if idx_missing:
        # 指数只是首页涨跌卡片：三个源都取不到时记为缺口，不让整站停更
        data["gaps"].append("指数 %s 缺少 %s 收盘，指数卡片沿用上一交易日"
                            % ("、".join(idx_missing), dates[-1]))
    latest_pool_total = sum(data["ladder"]["groups"][i]["stat"].split(" ")[0] for i in [])
    total_rows = sum(len(g["rows"]) for g in data["ladder"]["groups"])
    if total_rows < 20:
        errs.append("涨停梯队个股过少：%d 行（疑似当日数据未就绪）" % total_rows)
    # 硬门禁：四个日期必须指向同一个已收盘交易日，防止盘中半成品混入主数据
    target = dates[-1]
    if str(data.get("dataDate") or "") != target:
        errs.append("dataDate 与目标交易日不一致：%s != %s" % (data.get("dataDate"), target))
    if (data.get("sectorDates") or [])[-1:] != [mmdd(target)]:
        errs.append("题材日期未对齐：%s" % ((data.get("sectorDates") or [])[-1:]))
    if ((data.get("ladder") or {}).get("dates") or [])[-1:] != [mmdd(target)]:
        errs.append("梯队日期未对齐：%s" % (((data.get("ladder") or {}).get("dates") or [])[-1:]))
    if ((data.get("bigdata") or {}).get("dates") or [])[-1:] != [target]:
        errs.append("大数据日期未对齐：%s" % (((data.get("bigdata") or {}).get("dates") or [])[-1:]))
    bo = ((data.get("bigdata") or {}).get("breakout") or {})
    bo_pool = bo.get("pool") or {}
    bo_loaded, bo_scanned = int(bo_pool.get("loaded") or 0), int(bo_pool.get("scanned") or 0)
    if bo_scanned and bo_loaded < int(bo_scanned * 0.8):
        errs.append("突破快照覆盖不足：%d/%d（低于 80%%）" % (bo_loaded, bo_scanned))
    # 龙虎榜在收盘后 17:00 才由交易所公布：15:10 那次跑不到，只降级标注，不能因此整站停更
    bill = data["billboard"].get(dates[-1]) or {}
    if len(bill.get("rows") or []) < 20:
        data["gaps"].append("龙虎榜在收盘后尚未公布，本期大数据页该日明细为空（%d 行），下次运行补全"
                            % len(bill.get("rows") or []))
    if not data["briefs"]:
        errs.append("消息面为空")
    if len(data.get("stocks") or {}) < 20:
        errs.append("个股详情过少：%d 只" % len(data.get("stocks") or {}))
    # 新闻源失败不阻断行情更新：只降级提示，避免一次抓取失败导致整站停更
    if not any((b.get("url") or "") for b in data["briefs"]):
        data["gaps"].append("消息面本次未取到新闻原文，展示的是收盘行情速览")
    return errs


# ---------------------------------------------------------------- 写盘
def atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def write_outputs(data, dry_run):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    js = "window.REAL_DATA = %s;\nwindow.DATA_META = %s;\n" % (
        payload,
        json.dumps({"dataDate": data["dataDate"], "generatedAt": data["generatedAt"]},
                   ensure_ascii=False, separators=(",", ":")),
    )
    if dry_run:
        print("[dry-run] 不写文件；data.json %d 字节，data.js %d 字节" % (len(payload), len(js)))
        return
    os.makedirs(BACKUP, exist_ok=True)
    cur = os.path.join(APP, "data.js")
    if os.path.exists(cur):
        try:
            old = json.loads(open(os.path.join(APP, "data.json"), encoding="utf-8").read())
            stamp = old.get("dataDate") or "unknown"
        except Exception:  # noqa: BLE001
            stamp = "unknown"
        shutil.copy2(cur, os.path.join(BACKUP, "data-%s.js" % stamp))
        shutil.copy2(os.path.join(APP, "data.json"), os.path.join(BACKUP, "data-%s.json" % stamp))
        # 只保留最近 10 份
        backups = sorted(os.listdir(BACKUP))
        while len(backups) > 20:
            os.remove(os.path.join(BACKUP, backups.pop(0)))
    atomic_write(os.path.join(APP, "data.json"), payload)
    atomic_write(cur, js)


def record(status, detail):
    os.makedirs(STATE, exist_ok=True)
    atomic_write(os.path.join(STATE, "last_run.json"), json.dumps({
        "at": datetime.now(CST).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "status": status,
        "detail": detail,
    }, ensure_ascii=False, indent=1))


# ---------------------------------------------------------------- 主流程
def pick_dates(calendar, now, force):
    """从指数交易日序列里取最近三个可用交易日。"""
    today = now.strftime("%Y-%m-%d")
    usable = list(calendar)
    if today in usable and not force and now.hour * 60 + now.minute < 15 * 60 + 5:
        usable.remove(today)  # 未收盘，剔除当日不完整数据
    if not usable:
        raise RuntimeError("指数日线为空，无法确定交易日")
    return usable[-3:]


def run_offline(dates):
    """复用 data/raw 重建，不联网。"""
    errs = []
    for d in dates:
        if not os.path.exists(os.path.join(RAW, "zt-%s.json" % d)):
            errs.append("缺少 zt-%s.json" % d)
    if errs:
        raise RuntimeError("离线模式缺少原始文件：" + "；".join(errs))
    return build(dates, RAW)


def run_online(dates):
    os.makedirs(RAW, exist_ok=True)
    beg = (datetime.strptime(dates[0], "%Y-%m-%d") - timedelta(days=20)).strftime("%Y%m%d")
    end = dates[-1].replace("-", "")

    print("1/8 概念板块列表")
    universe = concept_universe()
    print("    板块数 %d" % len(universe))
    atomic_write(os.path.join(RAW, "concept-universe.json"), json.dumps(universe, ensure_ascii=False))

    print("2/8 涨停池 %s" % ", ".join(dates))
    pools = {}
    for d in dates:
        tc, pool = zt_pool(d.replace("-", ""))
        # 防回退：上游某天只回部分明细时，保留已经落盘的更完整快照，避免历史越跑越少
        oldp = os.path.join(RAW, "zt-%s.json" % d)
        keep_old = False
        if os.path.exists(oldp):
            try:
                old = json.load(open(oldp, encoding="utf-8"))
                if len(old.get("pool") or []) > len(pool):
                    print("    %s 东财明细 %d 行 < 已有 %d 行，保留旧快照"
                          % (d, len(pool), len(old["pool"])))
                    DEGRADED.append("%s 东财涨停池明细沿用上次更完整的快照" % d)
                    pools[d] = old
                    keep_old = True
            except Exception:                                  # noqa: BLE001
                pass
        if not keep_old:
            pools[d] = {"tc": tc, "pool": pool}
            print("    %s 涨停 %d 家 / 明细 %d 行" % (d, tc, len(pool)))
            atomic_write(os.path.join(RAW, "zt-%s.json" % d), json.dumps(pools[d], ensure_ascii=False))

    stocks = {}
    for d, p in pools.items():
        for x in p["pool"]:
            stocks.setdefault(x["c"], {"c": x["c"], "m": x.get("m", 0), "n": x["n"]})

    print("3/8 个股所属板块 %d 只" % len(stocks))
    old_boards = {}
    bp = os.path.join(RAW, "stock-boards.json")
    if os.path.exists(bp):
        old_boards = json.load(open(bp, encoding="utf-8"))
    board_map = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(stock_boards, v): k for k, v in stocks.items()}
        for f in as_completed(futs):
            code = futs[f]
            try:
                _, names = f.result()
                board_map[code] = [n for n in names if n in universe and not excluded(n)]
                if not board_map[code] and old_boards.get(code):
                    board_map[code] = old_boards[code]
                    DEGRADED.append("部分个股概念板块沿用上次快照")
            except Exception as exc:  # noqa: BLE001
                print("    板块失败", code, exc)
                board_map[code] = []
    atomic_write(os.path.join(RAW, "stock-boards.json"), json.dumps(board_map, ensure_ascii=False))

    print("4/8 主题板块涨停聚合")
    agg = {}
    for d, p in pools.items():
        per = {}
        for x in p["pool"]:
            for b in board_map.get(x["c"], []):
                if b not in TOPIC_ALLOW:
                    continue
                item = per.setdefault(b, {"count": 0, "first": 0, "lian": 0, "maxLbc": 0})
                item["count"] += 1
                lbc = x.get("lbc") or 1
                item["lian" if lbc >= 2 else "first"] += 1
                item["maxLbc"] = max(item["maxLbc"], lbc)
        agg[d] = per
    ranked = sorted(((b, v) for b, v in agg[dates[-1]].items() if v["count"] >= 2),
                    key=lambda kv: (-kv[1]["count"], -kv[1]["maxLbc"]))
    top = [b for b, _ in ranked[:7]]
    print("    首位板块：%s" % (top or ["—"]))

    print("5/8 板块日线 %d 个" % len(top))
    old_bk = {}
    bkp = os.path.join(RAW, "board-klines.json")
    if os.path.exists(bkp):
        old_bk = json.load(open(bkp, encoding="utf-8"))
    board_series = dict(old_bk)
    for b in top:
        code = universe.get(b)
        try:
            board_series[b] = {"code": code, "series": kline("90." + code, beg, end)}
        except Exception as exc:  # noqa: BLE001
            print("    板块日线失败", b, exc)
            if b not in board_series:
                board_series[b] = {"code": code, "series": {}}
            DEGRADED.append("部分主题板块涨跌幅沿用上次快照")
    atomic_write(os.path.join(RAW, "board-klines.json"), json.dumps(board_series, ensure_ascii=False))

    print("6/8 个股日线 %d 只" % len(stocks))
    stock_series = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(kline, "%s.%s" % (v["m"], k), beg, end): k for k, v in stocks.items()}
        for f in as_completed(futs):
            code = futs[f]
            try:
                stock_series[code] = f.result()
            except Exception as exc:  # noqa: BLE001
                print("    个股日线失败", code, exc)
                stock_series[code] = {}
    # 单只股票取不到日线时，用上一次的序列补齐，避免该股在梯队/成交额上凭空消失
    sp = os.path.join(RAW, "stock-klines.json")
    if os.path.exists(sp):
        try:
            old_series = json.load(open(sp, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old_series = {}
        filled = 0
        for code, series in stock_series.items():
            if not series and old_series.get(code):
                stock_series[code] = old_series[code]
                filled += 1
        if filled:
            print("    个股日线沿用上次快照 %d 只" % filled)
    atomic_write(os.path.join(RAW, "stock-klines.json"), json.dumps(stock_series, ensure_ascii=False))

    print("7/8 龙虎榜 %s" % ", ".join(dates))
    old_bills = {}
    blp = os.path.join(RAW, "billboard.json")
    if os.path.exists(blp):
        old_bills = json.load(open(blp, encoding="utf-8"))
    bills = {}
    for d in dates:
        try:
            bills[d] = billboard(d)
            print("    %s 明细 %d 行 / 合计 %s 亿元" % (d, len(bills[d]["rows"]), bills[d]["totalNet"]))
        except Exception as exc:  # noqa: BLE001
            print("    龙虎榜失败", d, exc)
            bills[d] = old_bills.get(d) or {"totalNet": 0, "rows": []}
            if old_bills.get(d):
                DEGRADED.append("部分交易日龙虎榜沿用上次快照")
    atomic_write(os.path.join(RAW, "billboard.json"), json.dumps(bills, ensure_ascii=False))

    print("8/8 指数日线")
    idx, _ = index_klines(beg, end)
    atomic_write(os.path.join(RAW, "index-klines.json"), json.dumps(idx, ensure_ascii=False))
    # 自愈：仅往 history 里补最近 3 天不够。若中途有漏抓的交易日（连续几天没跑、或历史步骤失败），
    # 用指数日历反查 30 天内缺失日期并补抓，保证题材/梯队 30 日矩阵没有空洞；失败不影响主数据。
    try:
        hist_have = set()
        _hp = os.path.join(RAW, "history.json")
        if os.path.exists(_hp):
            hist_have = set(json.load(open(_hp, encoding="utf-8")).get("dates") or [])
        _axis = set()
        for _code, _series in idx.items():
            _axis |= set(_series.keys())
        _expected = sorted(d for d in _axis if d <= dates[-1])[-30:]
        _gaps = [d for d in _expected if d not in hist_have and d not in dates]
        if _gaps:
            print("    自愈：补抓 history 缺口 %d 天：%s" % (len(_gaps), " ".join(_gaps)))
            subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "fetch_history.py"),
                            "--merge", "--dates"] + _gaps, timeout=600, check=False)
    except Exception as exc:  # noqa: BLE001
        print("    历史缺口自检失败（不影响主数据）：%s" % exc)
    # 离线重建时优先读 index-klines.json；清掉旧的 iFinD 快照避免口径混用
    old_idx = os.path.join(RAW, "indices.json")
    if os.path.exists(old_idx):
        os.rename(old_idx, old_idx + ".ifind.bak")

    print("9/11 同花顺题材板块与涨停池")
    ths_blocks_raw, ths_pools_raw = {}, {}
    for d in dates:
        compact = d.replace("-", "")
        try:
            ths_pools_raw[d] = {"total": 0, "list": []}
            total, items = ths_limit_up(compact)
            ths_pools_raw[d] = {"total": total, "list": items}
            print("    %s 同花顺涨停 %d 家 / 明细 %d 行" % (d, total, len(items)))
        except Exception as exc:  # noqa: BLE001
            print("    同花顺涨停池失败", d, exc)
            DEGRADED.append("同花顺涨停池不可用（%s），个股细节字段减少" % d)
        try:
            ths_blocks_raw[d] = ths_blocks(compact)
            print("    %s 题材板块 %d 个" % (d, len(ths_blocks_raw[d])))
        except Exception as exc:  # noqa: BLE001
            ths_blocks_raw[d] = []
            print("    同花顺题材板块失败", d, exc)
            DEGRADED.append("同花顺题材板块不可用（%s），题材页回退东财聚合" % d)
    atomic_write(os.path.join(RAW, "ths-limitup.json"), json.dumps(ths_pools_raw, ensure_ascii=False))
    atomic_write(os.path.join(RAW, "ths-blocks.json"), json.dumps(ths_blocks_raw, ensure_ascii=False))

    # 修复：把新交易日持久化进 history.json，离线重建与下游模块共用同一日期轴
    hist_path = os.path.join(RAW, "history.json")
    hist_old = {}
    if os.path.exists(hist_path):
        try:
            hist_old = json.load(open(hist_path, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            hist_old = {}
    hd = sorted(set(hist_old.get("dates") or []) | set(dates))[-30:]
    hb = dict(hist_old.get("blocks") or {})
    hp = dict(hist_old.get("pools") or {})
    for d in dates:
        if ths_blocks_raw.get(d):
            hb[d] = [norm_hist_block(b) for b in ths_blocks_raw[d]]
        if (ths_pools_raw.get(d) or {}).get("list"):
            hp[d] = norm_hist_pool(ths_pools_raw[d])
    atomic_write(hist_path, json.dumps(
        {"generatedAt": datetime.now(CST).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
         "dates": hd, "blocks": hb, "pools": hp},
        ensure_ascii=False, separators=(",", ":")))

    # 热度榜只有「当前榜单」一个快照，因此只给最新交易日用，历史日留空由页面标注
    try:
        ths_hot_raw = {dates[-1]: ths_hot()}
        print("    热度榜 %d 只（%s）" % (len(ths_hot_raw[dates[-1]]), dates[-1]))
        atomic_write(os.path.join(RAW, "hot-rank.json"),
                     json.dumps(ths_hot_raw, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        print("    热度榜失败", exc)
        DEGRADED.append("同花顺热度榜不可用（%s），接力人气缺当日数据" % dates[-1])

    print("10/11 腾讯个股快照")
    codes = sorted({x["c"] for p in pools.values() for x in p["pool"]})
    snaps = tencent_snapshot(codes)
    print("    快照 %d / %d 只" % (len(snaps), len(codes)))
    atomic_write(os.path.join(RAW, "snapshots.json"), json.dumps(snaps, ensure_ascii=False))

    print("11/11 消息面新闻")
    theme_names = []
    for b in (ths_blocks_raw.get(dates[-1]) or []):
        nm = (b.get("name") or "").strip()
        if nm and not excluded(nm) and not nm.endswith("板块"):
            theme_names.append(nm)
    try:
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import news_sources  # noqa: E402
        got, nerrs = news_sources.collect(theme_names, limit=12)
        print("    消息 %d 条" % len(got))
        for e in nerrs:
            DEGRADED.append("消息面：" + e)
        atomic_write(os.path.join(RAW, "news.json"), json.dumps(got, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        print("    消息面抓取失败", exc)
        DEGRADED.append("消息面新闻抓取失败：%s" % exc)

    data = build(dates, RAW)
    seen = set()
    for item in DEGRADED:
        if item not in seen and item not in data["gaps"]:
            seen.add(item)
            data["gaps"].append(item)
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略收盘时间门禁")
    ap.add_argument("--offline", action="store_true", help="不联网，复用 data/raw 重建")
    ap.add_argument("--dry-run", action="store_true", help="只构建与校验，不写文件")
    ap.add_argument("--dates", nargs=3, help="指定三个交易日，如 2026-11-13 2026-11-16 2026-11-17")
    args = ap.parse_args()

    now = datetime.now(CST)
    try:
        if args.dates:
            dates = args.dates
        elif args.offline:
            cal = json.load(open(os.path.join(RAW, "index-klines.json"), encoding="utf-8")) if os.path.exists(
                os.path.join(RAW, "index-klines.json")) else {}
            if cal:
                calendar = sorted({d for s in cal.values() for d in s})
                dates = pick_dates(calendar, now, args.force)
            else:
                dates = ["2026-11-13", "2026-11-16", "2026-11-17"]
        else:
            beg = (now - timedelta(days=45)).strftime("%Y%m%d")
            end = now.strftime("%Y%m%d")
            _, calendar = index_klines(beg, end)
            dates = pick_dates(calendar, now, args.force)
        print("目标交易日：%s" % " ".join(dates))

        data = run_offline(dates) if args.offline else run_online(dates)
        errs = validate(data, dates)
        if errs:
            raise RuntimeError("数据校验未通过：" + "；".join(errs))
        write_outputs(data, args.dry_run)
        if not args.dry_run:
            ensure_backtest(data["dataDate"])
        record("ok", {"dates": dates, "dryRun": args.dry_run})
        print("完成：%s → 指标 %d 行 / 题材 %d 个 / 梯队 %d 行 / 龙虎榜 %d 行"
              % (data["dataDate"], sum(len(g["rows"]) for g in data["ladder"]["groups"]),
                 len(data["sectorRows"]), sum(len(g["rows"]) for g in data["ladder"]["groups"]),
                 len((data["billboard"].get(data["dataDate"]) or {}).get("rows") or [])))
        return 0
    except Exception as exc:  # noqa: BLE001
        record("fail", str(exc))
        print("更新失败：%s" % exc, file=sys.stderr)
        print("已保留上一版数据文件，站点仍可用旧数据。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

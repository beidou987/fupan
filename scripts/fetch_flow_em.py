#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""东财数据中心资金流当日快照（主力净流入 + 大单净额 + 概念板块聚合）。

为什么不用 push2：push2.eastmoney.com（含 82./1./push2delay 等镜像）在沙箱与 Actions
都是 TCP 连不上（curl 返回 000），而 push2 的 f62/f66/f72 正是「主力净流入 / 超大单 / 大单」。
换用 datacenter-web.eastmoney.com 的报表接口（可达，HTTP 200）：

  RPT_DMSK_TS_STOCKNEW      每交易日每只股票：PRIME_INFLOW(主力净流入)、
                            SUPERDEAL_INFLOW/OUTFLOW(超大单)、BIGDEAL_INFLOW/OUTFLOW(大单)
  RPT_F10_CORETHEME_BOARDTYPE 个股所属板块（含板块代码 BKxxxx），用来把个股主力净额
                            按板块成分股聚合成「概念主力净流入」

口径：东财「主力」= 超大单 + 大单；「大单净额」= BIGDEAL_INFLOW − BIGDEAL_OUTFLOW，
不含超大单，与通达信 DDE 原值不是同一套算法，本页只作为「大单口径」展示。

产物：
  data/raw/flow-em.json           当日个股资金流 + 板块聚合（覆盖写，只有当日有效）
  data/raw/em-board-members.json  板块成分股缓存（7 天刷新一次）

失败不阻断整趟更新：打印原因后退出 0，market_update 侧按「未取到资金流」降级。
"""
import datetime
import json
import os
import re
import sys
import time

import requests

BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
PAGE = 500
STOCK_COLS = ("SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,PRIME_INFLOW,"
              "SUPERDEAL_INFLOW,SUPERDEAL_OUTFLOW,BIGDEAL_INFLOW,BIGDEAL_OUTFLOW")
MEM_KEEP_DAYS = 7


def norm_name(s):
    """概念名归一化：去括号内容、去「概念/板块/指数」后缀、去空格与连接符。"""
    s = re.sub(r"[（(][^）)]*[）)]", "", str(s or ""))
    s = re.sub(r"(概念|板块|指数)$", "", s)
    return re.sub(r"[\s\-—_/]", "", s).lower()


def get_report(name, columns, extra=None, tries=2, timeout=20):
    params = {"reportName": name, "columns": columns, "pageSize": PAGE, "pageNumber": 1}
    if extra:
        params.update(extra)
    last = None
    for i in range(tries):
        try:
            r = requests.get(BASE, params=params, headers={"User-Agent": UA}, timeout=timeout)
            r.raise_for_status()
            d = r.json()
            if not d.get("success"):
                raise RuntimeError(d.get("message") or "success=false")
            return d.get("result") or {}
        except Exception as exc:                                  # noqa: BLE001
            last = exc
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("%s 请求失败：%s" % (name, last))


def fetch_stocks():
    """当日全部个股主力净流入 / 大单净额，单位亿元。"""
    first = get_report("RPT_DMSK_TS_STOCKNEW", STOCK_COLS,
                       {"sortColumns": "PRIME_INFLOW", "sortTypes": -1})
    pages = int(first.get("pages") or 1)
    rows = list(first.get("data") or [])
    for pn in range(2, pages + 1):
        res = get_report("RPT_DMSK_TS_STOCKNEW", STOCK_COLS,
                         {"sortColumns": "PRIME_INFLOW", "sortTypes": -1, "pageNumber": pn})
        rows.extend(res.get("data") or [])
        time.sleep(0.15)
    day = ""
    out = {}
    for x in rows:
        code = str(x.get("SECURITY_CODE") or "")
        if not code:
            continue
        day = day or str(x.get("TRADE_DATE") or "")[:10]
        prime = x.get("PRIME_INFLOW")
        big_in, big_out = x.get("BIGDEAL_INFLOW"), x.get("BIGDEAL_OUTFLOW")
        if prime is None:
            continue
        dde = None
        if big_in is not None and big_out is not None:
            dde = round((float(big_in) - float(big_out)) / 1e8, 2)
        out[code] = {"n": str(x.get("SECURITY_NAME_ABBR") or ""),
                     "p": round(float(prime) / 1e8, 2),
                     "d": dde}
    return day, out


def load_members():
    p = os.path.join(RAW, "em-board-members.json")
    if os.path.exists(p):
        try:
            d = json.load(open(p, encoding="utf-8"))
            if isinstance(d.get("boards"), dict):
                return d
        except Exception:                                          # noqa: BLE001
            pass
    return {"fetchedAt": "", "boards": {}}


def save_json(name, payload):
    os.makedirs(RAW, exist_ok=True)
    path = os.path.join(RAW, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def wants_boards():
    """需要成分股的板块：题材页 40 个板块的 BK + 题材名归一化后能对上的 BK。"""
    want = {}
    cu = {}
    p = os.path.join(RAW, "concept-universe.json")
    if os.path.exists(p):
        try:
            cu = json.load(open(p, encoding="utf-8"))
        except Exception:                                          # noqa: BLE001
            cu = {}
    idx = {}
    for name, bk in cu.items():
        if isinstance(bk, str) and bk.startswith("BK"):
            idx.setdefault(norm_name(name), bk)

    data_path = os.path.join(ROOT, "app", "data.json")
    if os.path.exists(data_path):
        try:
            d = json.load(open(data_path, encoding="utf-8"))
            for row in (d.get("sectorRows") or []):
                bk, nm = row.get("code"), row.get("name")
                if isinstance(bk, str) and bk.startswith("BK"):
                    want.setdefault(bk, nm)
        except Exception:                                          # noqa: BLE001
            pass

    for path, key in ((os.path.join(RAW, "ths-blocks.json"), None),):
        if not os.path.exists(path):
            continue
        try:
            tb = json.load(open(path, encoding="utf-8"))
        except Exception:                                          # noqa: BLE001
            continue
        for day in sorted(tb)[-2:]:
            for b in (tb.get(day) or []):
                bk = idx.get(norm_name(b.get("name")))
                if bk:
                    want.setdefault(bk, (b.get("name") or "").strip())
    return want


def refresh_members(want):
    cache = load_members()
    boards = cache.get("boards") or {}
    stamp = str(cache.get("fetchedAt") or "")
    stale = True
    if stamp:
        try:
            age = (datetime.datetime.now() - datetime.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")).days
            stale = age >= MEM_KEEP_DAYS
        except Exception:                                          # noqa: BLE001
            stale = True
    todo = [bk for bk in want if stale or bk not in boards]
    if not todo:
        return boards, 0
    for bk in todo:
        try:
            res = get_report("RPT_F10_CORETHEME_BOARDTYPE",
                             "SECURITY_CODE,NEW_BOARD_CODE,BOARD_NAME",
                             {"filter": '(NEW_BOARD_CODE="%s")' % bk})
            codes = [str(x.get("SECURITY_CODE")) for x in (res.get("data") or [])
                     if x.get("SECURITY_CODE")]
            name = want.get(bk) or ((res.get("data") or [{}])[0].get("BOARD_NAME") or "")
            if codes:
                boards[bk] = {"name": name, "codes": sorted(set(codes))}
        except Exception as exc:                                   # noqa: BLE001
            print("  板块 %s 成分股获取失败：%s" % (bk, exc))
        time.sleep(0.12)
    save_json("em-board-members.json",
              {"fetchedAt": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
               "boards": boards})
    return boards, len(todo)


def aggregate(boards, stocks):
    out = []
    for bk, item in boards.items():
        codes = item.get("codes") or []
        vals = [stocks[c]["p"] for c in codes if c in stocks]
        if len(vals) < 3:
            continue
        out.append({"code": bk, "name": item.get("name") or "",
                    "net": round(sum(vals), 2), "n": len(vals)})
    out.sort(key=lambda x: -x["net"])
    return out


def main():
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S+08:00")
    try:
        day, stocks = fetch_stocks()
    except Exception as exc:                                       # noqa: BLE001
        print("东财资金流抓取失败：%s" % exc)
        return 0
    if len(stocks) < 1000:
        print("东财资金流只取到 %d 只，放弃写入" % len(stocks))
        return 0
    want = wants_boards()
    try:
        boards, fetched = refresh_members(want)
    except Exception as exc:                                       # noqa: BLE001
        print("板块成分股刷新异常（沿用缓存）：%s" % exc)
        boards = (load_members().get("boards") or {})
        fetched = 0
    agg = aggregate(boards, stocks)
    save_json("flow-em.json", {"date": day, "fetchedAt": stamp,
                               "unit": "亿元",
                               "source": "东财数据中心·个股资金流（主力=超大单+大单）",
                               "stocks": stocks, "boards": agg})
    top_p = sorted(stocks.items(), key=lambda kv: -kv[1]["p"])[:3]
    top_b = agg[:3]
    print("东财资金流：%s，个股 %d 只，板块聚合 %d 个（本次刷新成分股 %d 个）"
          % (day, len(stocks), len(agg), fetched))
    print("  个股主力前三：" + "，".join("%s %.2f 亿" % (v["n"], v["p"]) for _, v in top_p))
    if top_b:
        print("  板块主力前三：" + "，".join("%s %.2f 亿(%d)" % (x["name"], x["net"], x["n"])
                                       for x in top_b))
    return 0


if __name__ == "__main__":
    sys.exit(main())
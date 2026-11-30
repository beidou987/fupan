#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓同花顺资金流当日快照（概念 + 个股），供大数据页的「主力净流入」使用。

为什么用浏览器：data.10jqka.com.cn/funds/* 的 ajax 接口对普通 requests 直接返回 401
（chameleon 反爬，需要 JS 生成的 v cookie）；playwright 打开页面后由页面自身取数，
再从 DOM 读表即可。

无 playwright（本地沙箱通常没有）时静默退出 0，market_update 侧按缺数据降级。
产物：data/raw/concept-flow.json、data/raw/stock-flow.json
"""
import datetime
import json
import os
import sys

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")

CONCEPT_URL = ("https://data.10jqka.com.cn/funds/gnzjl/board/all/"
               "field/je/order/desc/page/1/ajax/1/")
STOCK_URL = ("https://data.10jqka.com.cn/funds/ggzjl/"
             "field/zjjlr/order/desc/page/1/ajax/1/")

JS_CONCEPT = """() => {
  const out = [];
  document.querySelectorAll('table tr').forEach(tr => {
    const c = Array.from(tr.cells).map(td => (td.innerText || '').trim());
    if (c.length >= 8 && /^\\d+$/.test(c[0])) {
      out.push({ r: +c[0], name: c[1], n: +c[2], chg: c[4],
                 inflow: +c[5], outflow: +c[6], net: +c[7] });
    }
  });
  return out;
}"""

JS_STOCK = """() => {
  const num = (s) => {
    if (!s) return 0;
    const m = String(s).match(/-?[\\d.]+/);
    let v = parseFloat(m ? m[0] : 0);
    if (/亿/.test(s)) v *= 1e8; else if (/万/.test(s)) v *= 1e4;
    return v;
  };
  const out = [];
  document.querySelectorAll('table tr').forEach(tr => {
    const c = Array.from(tr.cells).map(td => (td.innerText || '').trim());
    if (c.length >= 10 && /^\\d{6}$/.test(c[1])) {
      out.push({ code: c[1], name: c[2], price: +c[3], chg: c[4], turn: c[5],
                 inflow: num(c[6]), outflow: num(c[7]), net: num(c[8]), amount: num(c[9]) });
    }
  });
  return out;
}"""


def save(name, payload):
    os.makedirs(RAW, exist_ok=True)
    path = os.path.join(RAW, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright 未安装，跳过资金流抓取")
        return 0
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S+08:00")
    picked = 0
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox"])
            page = browser.new_page(user_agent=UA)

            page.goto(CONCEPT_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(5000)
            rows = page.evaluate(JS_CONCEPT) or []
            rows = [r for r in rows if r.get("name") and isinstance(r.get("net"), (int, float))]
            if len(rows) >= 10:
                save("concept-flow.json", {"date": today, "fetchedAt": stamp, "unit": "亿元",
                                           "source": "同花顺概念资金流（净额降序）", "rows": rows})
                print("概念资金流：%d 行，净额第一 %s %.2f 亿" % (len(rows), rows[0]["name"], rows[0]["net"]))
                picked += 1
            else:
                print("概念资金流只取到 %d 行，放弃写入" % len(rows))

            page.goto(STOCK_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(5000)
            srows = page.evaluate(JS_STOCK) or []
            srows = [r for r in srows if r.get("code") and isinstance(r.get("net"), (int, float))]
            for r in srows:
                r["net"] = round(r["net"] / 1e8, 4)
                r["amount"] = round(r["amount"] / 1e8, 4)
                r["inflow"] = round(r["inflow"] / 1e8, 4)
                r["outflow"] = round(r["outflow"] / 1e8, 4)
            if len(srows) >= 10:
                save("stock-flow.json", {"date": today, "fetchedAt": stamp, "unit": "亿元",
                                         "source": "同花顺个股资金流（净额降序）", "rows": srows})
                print("个股资金流：%d 行，净额第一 %s %.2f 亿" % (len(srows), srows[0]["name"], srows[0]["net"]))
                picked += 1
            else:
                print("个股资金流只取到 %d 行，放弃写入" % len(srows))
            browser.close()
    except Exception as exc:                                   # noqa: BLE001
        print("资金流抓取失败：%s: %s" % (type(exc).__name__, exc))
        return 0
    print("资金流抓取完成，写入 %d 份" % picked)
    return 0


if __name__ == "__main__":
    sys.exit(main())

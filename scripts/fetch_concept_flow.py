#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓同花顺「概念资金流」当日快照（净额降序前 50），供大数据页「主力净流入」使用。

为什么用浏览器：data.10jqka.com.cn/funds/gnzjl 的 ajax 接口对普通 requests 直接返回
401（chameleon 反爬，需要 JS 生成的 v cookie）；playwright 打开页面后由页面自身完成
取数，再从 DOM 读表即可拿到数值。

无 playwright（本地沙箱通常没有）时静默退出 0，market_update 侧按缺数据降级，
不会阻断每日更新。产物：data/raw/concept-flow.json
"""
import datetime
import json
import os
import sys

URL = ("https://data.10jqka.com.cn/funds/gnzjl/board/all/"
       "field/je/order/desc/page/1/ajax/1/")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")

JS = """() => {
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


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright 未安装，跳过概念资金流抓取")
        return 0
    rows = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox"])
            page = browser.new_page(user_agent=UA)
            page.goto(URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(5000)
            rows = page.evaluate(JS) or []
            browser.close()
    except Exception as exc:                                   # noqa: BLE001
        print("概念资金流抓取失败：%s: %s" % (type(exc).__name__, exc))
        return 0
    rows = [r for r in rows if r.get("name") and isinstance(r.get("net"), (int, float))]
    if len(rows) < 10:
        print("概念资金流抓取到 %d 行，不足 10 行，放弃写入" % len(rows))
        return 0
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    payload = {
        "date": today,
        "fetchedAt": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "source": "同花顺概念资金流（净额降序）",
        "unit": "亿元",
        "rows": rows,
    }
    os.makedirs(RAW, exist_ok=True)
    path = os.path.join(RAW, "concept-flow.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    print("概念资金流：%s 写入 %d 行，净额第一 %s %.2f 亿"
          % (today, len(rows), rows[0]["name"], rows[0]["net"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
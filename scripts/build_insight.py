# -*- coding: utf-8 -*-
"""逐日生成横盘突破 / 创历史新高的洞察 Top3（确定性评分，不调用模型）。"""
import json
import os
import re
import statistics

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data/raw/breakout.json")
DATA = os.path.join(ROOT, "app/data.json")
BOARDS = os.path.join(ROOT, "data/raw/stock-boards.json")
EM_MEMBERS = os.path.join(ROOT, "data/raw/em-board-members.json")
TRACK = os.path.join(ROOT, "app/data-track.json")
BARS_PATH = os.path.join(ROOT, "data/raw/track-breakout-bars.json")
OUT_JSON = os.path.join(ROOT, "app/data-insight.json")
OUT_JS = os.path.join(ROOT, "app/data-insight.js")

GENERIC = [
    "昨日", "最近多板", "东方财富热股", "风险提示", "题材股", "连续亏损", "破发股", "高市盈率",
    "股权激励", "回购计划", "定增", "增发", "标准普尔", "融资融券", "深股通", "沪股通",
    "预盈", "预增", "预减", "中报", "摘帽", "反转股", "私募重仓", "高市净率", "低市净率",
    "昨日涨停", "近日涨停", "百日新高", "近期新高", "昨日高振幅", "昨日高换手", "昨日触板",
]


def load():
    raw = json.load(open(RAW, encoding="utf-8"))
    data = json.load(open(DATA, encoding="utf-8"))
    boards = json.load(open(BOARDS, encoding="utf-8"))
    track = json.load(open(TRACK, encoding="utf-8"))["breakout"]
    code_boards = {k: set(v) for k, v in boards.items()}
    try:
        em = json.load(open(EM_MEMBERS, encoding="utf-8")).get("boards", {})
        for b in em.values():
            name, codes = b.get("name"), b.get("codes") or []
            if not name or any(g in name for g in GENERIC):
                continue
            for c in codes:
                code_boards.setdefault(c, set()).add(name)
    except Exception:
        pass
    sectors = {x["name"]: x["cells"] for x in data.get("sectorRows") or []}
    sec_dates = data.get("sectorDates") or []
    news = data.get("newsArchive") or {}
    return raw, track, code_boards, sectors, sec_dates, news


RAW, TRACK, CODE_BOARDS, SECTORS, SEC_DATES, NEWS = load()
try:
    BARS = json.load(open(BARS_PATH, encoding="utf-8"))
except Exception:
    BARS = {}


def mm(day):
    return day[5:]


def sector_cell(name, day):
    cells = SECTORS.get(name) or {}
    d = mm(day)
    if d in cells:
        return cells[d], day
    for dd in reversed(SEC_DATES):
        if dd <= d and dd in cells:
            return cells[dd], "2026-" + dd
    return None, None


def rank_of(name, day):
    vals = []
    for n in SECTORS:
        cell, _ = sector_cell(n, day)
        if cell and isinstance(cell.get("pct"), (int, float)):
            vals.append((n, cell["pct"]))
    vals.sort(key=lambda x: -x[1])
    for i, (n, _) in enumerate(vals, 1):
        if n == name:
            return i, len(vals)
    return None, len(vals)


def news_hit(names, day):
    keys = sorted(NEWS)
    use = [k for k in keys if k <= day][-2:] + ([day] if day in NEWS else [])
    for k in sorted(set(use), reverse=True):
        for item in NEWS.get(k) or []:
            title = item.get("title") or ""
            for n in names:
                if len(n) >= 3 and n in title:
                    return {"date": k, "title": title[:60], "source": item.get("source") or ""}
    return None


def cap_score(mv):
    if mv is None:
        return 8
    if 50 <= mv <= 300:
        return 15
    if 30 <= mv < 50 or 300 < mv <= 500:
        return 10
    if 15 <= mv < 30 or 500 < mv <= 1000:
        return 6
    return 3


def cap_text(mv):
    if mv is None:
        return "流通市值未取到"
    if 50 <= mv <= 300:
        return f"流通市值 {mv:.0f} 亿，位于 50–300 亿弹性区间"
    if 300 < mv <= 1000:
        return f"流通市值 {mv:.0f} 亿，体量偏大、弹性偏弱"
    if mv > 1000:
        return f"流通市值 {mv:.0f} 亿，千亿以上，防守强但弹性有限"
    return f"流通市值 {mv:.0f} 亿，偏小、波动与流动性风险更高"


def theme_of(code, day):
    names = sorted(CODE_BOARDS.get(code, set()))
    best = None
    for n in names:
        if any(g in n for g in GENERIC):
            continue
        cell, src_day = sector_cell(n, day)
        if not cell or not isinstance(cell.get("pct"), (int, float)):
            continue
        rank, total = rank_of(n, day)
        item = {"name": n, "pct": cell["pct"], "count": cell.get("count"), "rank": rank,
                "total": total, "heatDate": src_day}
        if best is None or item["pct"] > best["pct"]:
            best = item
    return names, best


def score_flat(x, best, policy):
    brk = max(0.0, x.get("brk") or 0)
    vol = x.get("vol") or 0
    amp = x.get("amp") or 35
    days = x.get("days") or 0
    tech = min(15, brk * 3) + min(12, max(0, vol - 1) * 6) + min(10, max(0, 35 - amp) * 0.5) + min(8, days / 22.0)
    if best:
        th = min(20, max(0, (best["pct"] + 1) * 4)) + min(6, (best.get("count") or 0) / 8.0)
    else:
        th = 8 if CODE_BOARDS.get(x["c"]) else 6
    th += 8 if policy else 0
    th = min(26, th)
    pct = x.get("pct") or 0
    if 2 <= pct < 7:
        mom = 14
    elif 7 <= pct < 9.5:
        mom = 10
    elif pct >= 9.5:
        mom = 5
    elif pct > 0:
        mom = 9
    else:
        mom = 4
    if vol > 5:
        mom = max(0, mom - 3)
    total = tech + th + cap_score(x.get("mv")) + mom
    return round(total * 100.0 / 105.0, 1)


def score_high(x, best, policy):
    brk = max(0.0, x.get("brk") or 0)
    months = x.get("months") or 0
    tech = min(25, brk * 1.2) + min(10, months / 6.0)
    if best:
        th = min(20, max(0, (best["pct"] + 1) * 4)) + min(6, (best.get("count") or 0) / 8.0)
    else:
        th = 8 if CODE_BOARDS.get(x["c"]) else 6
    th += 8 if policy else 0
    th = min(30, th)
    pct = x.get("pct") or 0
    if 0 <= pct < 5:
        mom = 10
    elif 5 <= pct < 9.5:
        mom = 7
    elif pct >= 9.5:
        mom = 4
    else:
        mom = 6
    total = tech + th + cap_score(x.get("mv")) + mom
    return round(total * 100.0 / 90.0, 1)


def pick_of(kind, x, day):
    names, best = theme_of(x["c"], day)
    hit = news_hit(names, day)
    mv = x.get("mv")
    if kind == "flat":
        sc = score_flat(x, best, hit)
        reasons = [f'箱体横盘 {x.get("days")} 日、振幅 {x.get("amp"):.1f}%；{mm(day)} 突破 {x.get("brk"):+.2f}%、量比 {(x.get("vol") or 0):.1f} 倍']
    else:
        sc = score_high(x, best, hit)
        reasons = [f'创上市以来新高（上市 {x.get("months")} 个月），突破前高 {x.get("brk"):+.2f}%']
    if best:
        heat_note = "" if best["heatDate"] == day else f'（热度取 {mm(best["heatDate"])}）'
        reasons.append(f'{best["name"]} 当日板块 {best["pct"]:+.2f}%、{best.get("count") or 0} 家涨停'
                       f'，热度第 {best["rank"]}/{best["total"]}{heat_note}')
    elif names:
        reasons.append("所属 " + "、".join(names[:3]) + "，未进入当日 40 个热门板块，题材热度中性")
    if hit:
        reasons.append(f'新闻催化：{hit["title"]}（{mm(hit["date"])}）')
    reasons.append(cap_text(mv))
    pct = x.get("pct") or 0
    if pct >= 9.5:
        reasons.append("T+0 已涨停，次日溢价与回撤风险偏高，宜等回踩确认")
    elif (x.get("vol") or 0) >= 4:
        reasons.append("量比偏大，短线筹码拥挤，追高需谨慎")
    else:
        reasons.append("T+0 涨幅温和，追高风险相对较小")
    # 卡片只展示 3 条：技术 + 题材/新闻 + 市值/风险
    why = reasons[:2]
    for r in reasons[2:]:
        if r not in why:
            why.append(r)
        if len(why) >= 3:
            break
    metrics = {
        "pct": pct, "brk": x.get("brk"), "mv": mv,
        "days": x.get("days"), "amp": x.get("amp"), "vol": x.get("vol"),
        "months": x.get("months"),
    }
    return {
        "code": x["c"], "name": x["n"], "score": sc, "reasons": why, "metrics": metrics,
        "theme": best, "policy": hit, "themes": names[:4],
    }


def overall(kind, track=None):
    g = (track or TRACK)["groups"][kind]
    st = g.get("stats") or {}
    t0, t1, t13 = st.get("0") or {}, st.get("1") or {}, st.get("13") or {}
    cnt = {}
    for row in g["rows"]:
        for n in CODE_BOARDS.get(row["c"], set()):
            if n in SECTORS and not any(g in n for g in GENERIC):
                cnt[n] = cnt.get(n, 0) + 1
    themes = [{"name": k, "count": v} for k, v in sorted(cnt.items(), key=lambda kv: -kv[1])[:5]]
    mvs = [r.get("mv") for r in g["rows"] if r.get("mv")]
    med = round(statistics.median(mvs), 1) if mvs else None
    if kind == "flat":
        summary = (f'{g["days"]} 个交易日 {g["rawTotal"]} 次命中，去重后 {g["total"]} 只；'
                   f'T+0 均值 {t0.get("avg")}%（胜率 {t0.get("win")}%），T+1 均值 {t1.get("avg")}%'
                   f'（胜率 {t1.get("win")}%），T+13 均值 {t13.get("avg")}%（n{t13.get("n")}）。'
                   f'突破当天涨幅集中，次日开始回落，追高性价比低；优先看题材热度与量能配合。')
    else:
        summary = (f'{g["days"]} 个交易日 {g["rawTotal"]} 次命中，去重后 {g["total"]} 只；'
                   f'T+0 均值 {t0.get("avg")}%（胜率 {t0.get("win")}%），T+1 均值 {t1.get("avg")}%'
                   f'（胜率 {t1.get("win")}%），T+13 均值 {t13.get("avg")}%（n{t13.get("n")}）。'
                   f'创新高次日回撤更明显，适合等回踩而非当日追。')
    return {
        "total": g["total"], "rawTotal": g["rawTotal"], "days": g["days"],
        "stats": {"0": t0, "1": t1, "13": t13}, "themes": themes,
        "mcapMedian": med, "summary": summary,
    }


def post_node(day, days):
    """突破后 1–3 个交易日仍在趋势中的票（排除当日新信号）。"""
    idx = days.index(day)
    prior = days[max(0, idx - 3):idx]
    fresh = set()
    for k in ("flat", "high"):
        for x in RAW["days"][day][k]["rows"]:
            fresh.add(x["c"])
    cand = []
    for pd in prior:
        hd = idx - days.index(pd)
        for kind in ("flat", "high"):
            for x in RAW["days"][pd][kind]["rows"]:
                if x["c"] in fresh:
                    continue
                b = BARS.get(x["c"]) or {}
                cur, s0 = b.get(day), b.get(pd)
                if not cur or not s0:
                    continue
                close, basec = cur.get("close"), s0.get("close")
                hi = x.get("hi")
                if close is None or basec is None or hi is None:
                    continue
                trend = (close / basec - 1) * 100
                if close < hi * 0.995 or trend < -5:
                    continue
                base = pick_of(kind, x, pd)
                trend_score = max(0.0, min(100.0, 50 + trend * 5))
                score = round(base["score"] * 0.60 + trend_score * 0.25 + 15, 1)
                reasons = [
                    pd[5:] + " 突破（第 " + str(hd) + " 个交易日），现价 %.2f 较突破日 %+.2f%%，仍在%s %.2f 之上"
                    % (close, trend, "箱体上沿" if kind == "flat" else "前高", hi)
                ] + base["reasons"][:2]
                item = dict(base)
                item.update({
                    "score": score, "reasons": reasons, "signalDate": pd, "hDays": hd,
                    "trend": round(trend, 2), "kind": kind,
                    "kindTitle": "突破横盘" if kind == "flat" else "创历史新高",
                    "close": close,
                })
                cand.append(item)
    cand.sort(key=lambda p: -p["score"])
    for i, p in enumerate(cand, 1):
        p["rank"] = i
    theme_cnt = {}
    for p in cand:
        if p.get("theme"):
            n = p["theme"]["name"]
            theme_cnt[n] = theme_cnt.get(n, 0) + 1
    main_theme = max(theme_cnt.items(), key=lambda kv: kv[1])[0] if theme_cnt else None
    return {"n": len(cand), "picks": cand[:3], "mainTheme": main_theme}


def build_payload(track=None):
    days = sorted(RAW.get("days") or {})
    by_date = {}
    for day in reversed(days):
        node = {}
        for kind in ("flat", "high"):
            rows = RAW["days"][day][kind]["rows"]
            picks = [pick_of(kind, x, day) for x in rows]
            picks.sort(key=lambda p: -p["score"])
            for i, p in enumerate(picks, 1):
                p["rank"] = i
            top = picks[:3]
            theme_cnt = {}
            for p in picks:
                if p.get("theme"):
                    n = p["theme"]["name"]
                    theme_cnt[n] = theme_cnt.get(n, 0) + 1
            main_theme = max(theme_cnt.items(), key=lambda kv: kv[1])[0] if theme_cnt else None
            node[kind] = {"n": len(rows), "picks": top, "mainTheme": main_theme}
        node["post"] = post_node(day, days)
        by_date[day] = node
    payload = {
        "generatedAt": RAW.get("generatedAt") or "",
        "window": {"from": days[0], "to": days[-1], "days": len(days)},
        "sectorDate": (SEC_DATES[-1] if SEC_DATES else ""),
        "dates": list(reversed(days)),
        "overall": {"flat": overall("flat", track), "high": overall("high", track)},
        "byDate": by_date,
        "note": ("评分 = 技术形态（突破幅度/量比/箱体/上市月数）+ 题材热度（所属板块当日涨幅、涨停家数、排名）"
                 "+ 政策新闻匹配（公告标题命中板块名）+ 市值弹性（50–300 亿优先）+ 追高风险（涨停/量比过大扣分）。"
                 "只对当日已经触发信号的股票排序，不含未触发股票，也不是收益预测。"),
    }
    return payload


def main():
    payload = build_payload()
    txt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    open(OUT_JSON, "w", encoding="utf-8").write(txt)
    open(OUT_JS, "w", encoding="utf-8").write("window.INSIGHT_DATA = " + txt + ";\n")
    print("days", payload["window"]["days"], "bytes", len(txt))
    for day in ("2026-12-10", "2026-11-24"):
        for kind in ("flat", "high", "post"):
            node = payload["byDate"][day][kind]
            print(day, kind, node["n"], [(p["name"], p["score"]) for p in node["picks"]])


if __name__ == "__main__":
    main()
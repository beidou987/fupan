#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 app/index.html 加「数据跟踪 · 横盘突破」一级 tab + T+0~T+13 明细表（幂等）。"""
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
F = os.path.join(ROOT, "app", "index.html")

CSS_OLD = "  .tk-sec{margin-top:14px}"
CSS_NEW = """  .tk-maintabs{display:flex;gap:6px;padding:8px 0 6px}
  .tk-maintabs button{min-height:30px;padding:0 14px;border-radius:999px;font-size:12px;color:var(--muted);background:rgba(255,255,255,.05);border:1px solid transparent}
  .tk-maintabs button[aria-selected="true"]{color:#fff;background:rgba(96,84,214,.28);border-color:rgba(140,130,255,.5);font-weight:600}
  .c-day0{width:78px;flex:none;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1px;border-left:1px solid var(--line);position:sticky;left:120px;z-index:2;background:#131d31;border-right:1px solid var(--line-strong)}
  .c-day0 b{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
  .c-day0 em{font-style:normal;font-size:9.5px;color:var(--dim)}
  .tk-thead .c-day0{justify-content:center;font-size:10px;color:var(--dim)}
  .tk-mean .c-day0{background:#172135}
  .tk-sec{margin-top:14px}"""

STATE_OLD = "    var state = { day: store.get('tkDay') || 'INSIGHT' };"
STATE_NEW = ("    var state = { day: store.get('tkDay') || 'INSIGHT', tab: store.get('tkTab') || 'metric',\n"
             "      sub: store.get('tkSub') || 'flat', btAll: false };")

BT_BLOCK = r"""    /* ---------------- 横盘突破跟踪：T+0（命中当日）~ T+13 ---------------- */
    var BT_H = (T.breakout && T.breakout.horizons) || [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13];
    var BT_SHOW = 3;
    function btTab(cur) {
      return '<div class="tk-maintabs">' +
        '<button type="button" data-tk-tab="metric" aria-selected="' + (cur === 'metric') + '">指标跟踪</button>' +
        '<button type="button" data-tk-tab="bt" aria-selected="' + (cur === 'bt') + '">横盘突破</button></div>';
    }
    function btGroupHtml(B, sub, days, all, locked) {
      var G = B.groups[sub];
      var rows = G.rows;
      var use = all ? days : days.slice(0, BT_SHOW);
      var html = use.map(function (day) {
        var allRows = rows.filter(function (r) { return r.d === day; });
        var list = (locked && allRows.length > 3) ? allRows.slice(0, 3) : allRows;
        var th = '<div class="tk-tr tk-thead"><span class="c-stock">股票</span><span class="c-day0">T+0 日期</span>' +
          BT_H.map(function (n) { return '<span class="c-ret">T+' + n + '</span>'; }).join('') +
          '<span class="c-total">总收益</span></div>';
        var body = list.map(function (r, i) {
          var cells = BT_H.map(function (n) {
            var v = r.seq ? r.seq[n] : null;
            if (v == null) return '<span class="c-ret is-na">·</span>';
            return '<span class="c-ret ' + clsOf(v) + '">' + fmt(v) + '</span>';
          }).join('');
          var tot = r.total == null
            ? '<span class="c-total is-na">·</span>'
            : '<span class="c-total ' + clsOf(r.total) + '">' + fmt(r.total) +
              '<em style="font-size:9px;color:var(--dim);margin-left:2px">T+' + (r.lastN == null ? '' : r.lastN) + '</em></span>';
          return '<div class="tk-tr"><span class="c-stock"><i>' + (i + 1) + '</i><b>' + esc(r.n) + '</b><em>' + r.c + '</em></span>' +
            '<span class="c-day0"><b>' + day.slice(5) + '</b><em>' + (r.bd ? '横盘 ' + r.bd + ' 日' : '历史新高') + '</em></span>' +
            cells + tot + '</div>';
        }).join('');
        var meanCells = BT_H.map(function (n) {
          var vals = list.map(function (r) { return r.seq ? r.seq[n] : null; }).filter(function (v) { return v != null; });
          if (!vals.length) return '<span class="c-ret is-na">·</span>';
          var a = vals.reduce(function (x, y) { return x + y; }, 0) / vals.length;
          return '<span class="c-ret ' + clsOf(a) + '">' + fmt(a) + '</span>';
        }).join('');
        var tots = list.map(function (r) { return r.total; }).filter(function (v) { return v != null; });
        var totAvg = tots.length
          ? '<span class="c-total ' + clsOf(tots.reduce(function (x, y) { return x + y; }, 0) / tots.length) + '">' +
            fmt(tots.reduce(function (x, y) { return x + y; }, 0) / tots.length) + '</span>'
          : '<span class="c-total is-na">·</span>';
        var m = '<div class="tk-tr tk-mean"><span class="c-stock"><b>均值</b></span>' +
          '<span class="c-day0"><em>' + list.length + ' 只</em></span>' + meanCells + totAvg + '</div>';
        return '<section class="tk-sec"><div class="tk-sec-h">' + day + ' · ' + esc(G.title) +
          '<em>' + allRows.length + ' 只命中 · 单位 %</em></div>' +
          '<div class="tk-scroll"><div class="tk-tbl">' + th + body + m + '</div></div></section>';
      }).join('');
      if (locked) {
        html += '<div class="lock-wrap" style="margin-top:12px"><span><b>试用已结束</b> · 每个信号日只显示前 3 只</span>' +
          '<button class="lock-mini" type="button" data-lock-unlock>解锁全量</button></div>';
      }
      return html;
    }
    function openBtNote() {
      UI.openSheet('横盘突破跟踪 · 口径',
        '<div class="sheet-copy">' +
        '<p><b>T+0</b> 指监测抓到的那一天（信号日）的涨跌幅；往后 13 个交易日依次是 T+1 … T+13，每一列都是<b>该交易日当天的涨跌幅</b>。</p>' +
        '<p><b>总收益</b> = 命中前一日收盘 → 最新可得交易日收盘的累计涨幅，等于各日涨跌幅连乘；数值后的小字是已算到的 T+N。</p>' +
        '<p>价格统一取腾讯前复权；停牌无成交的日子在该股自己的交易日序列里顺延，个别行时间轴会差一两天。</p>' +
        '<p>「突破横盘」= 横盘 ≥ 3 个月且放量破箱；「创历史新高」= 收盘站上上市以来（不含当月）前复权月线最高价，阈值与大数据页同一套。</p>' +
        '<p>只做统计，不构成买卖建议。</p></div>' +
        '<div class="sheet-actions"><button class="btn ghost" type="button" data-close-sheet>关闭</button></div>');
    }
    function btView() {
      var B = T.breakout;
      var LOCK = !!(window.FUPAN_ACCESS && window.FUPAN_ACCESS.locked);
      var head = '<div class="tk-wrap">' + btTab('bt') + '<div class="tk-body">';
      if (!B || !B.groups || !B.groups.flat) {
        return head + '<p class="sheet-copy">还没有横盘突破信号。等大数据页生成当日榜单后，这里会追踪突破 / 新高之后 T+0 到 T+13 的逐日涨跌幅。</p></div></div>';
      }
      var sub = state.sub || 'flat';
      var G = B.groups[sub];
      var seen = {};
      G.rows.forEach(function (r) { seen[r.d] = 1; });
      var days = Object.keys(seen).sort().reverse();
      var s = G.stats || {};
      var html = head;
      html += '<div class="tk-days" style="padding-top:0">' +
        ['flat', 'high'].map(function (k) {
          var gk = B.groups[k];
          return '<button class="tk-day' + (sub === k ? ' is-on' : '') + '" type="button" data-tk-sub="' + k + '">' +
            esc(gk.title) + ' · ' + gk.total + '</button>';
        }).join('') +
        '<button class="tk-day is-cal" type="button" data-tk-btq>口径说明</button></div>';
      var t0 = s['0'];
      var t13 = s['13'];
      html += '<p class="field-hint" style="margin-top:4px">' + G.total + ' 条信号 · ' + days.length + ' 个信号日（' +
        days[days.length - 1].slice(5) + ' ~ ' + days[0].slice(5) + '）；T+0 是抓到当天的涨跌幅，T+1 起是之后每个交易日。' +
        '左右滑动看 T+0 到 T+13，「·」表示还没到期。</p>';
      html += '<div class="tk-meta" style="margin:6px 0 0"><span>T+0 均值 ' +
        (t0 ? fmt(t0.avg) + '% · 胜率 ' + t0.win + '%' : '—') + '</span>' +
        '<em>T+13 均值 ' + (t13 ? fmt(t13.avg) + '% · n' + t13.n : '还没到期') + '</em></div>';
      html += btGroupHtml(B, sub, days, state.btAll, LOCK);
      if (days.length > BT_SHOW && !state.btAll) {
        html += '<button class="btn ghost" type="button" data-tk-btall style="margin-top:12px">查看全部 ' +
          days.length + ' 个信号日 · ' + G.total + ' 条</button>';
      }
      html += '<p class="field-hint" style="margin-top:10px">总收益 = T+0 至最新可得交易日收盘的累计涨幅（各日涨跌幅连乘，基准为命中前一日收盘），' +
        '价格均为前复权。要看某天的完整榜单，去「大数据 · 个股 · 横盘突破」。</p>';
      return html + '</div></div>';
    }

    function render() {"""

RENDER_OLD = """    function render() {
      var day = currentDay();
      var LOCK = !!(window.FUPAN_ACCESS && window.FUPAN_ACCESS.locked);
      if (LOCK && day !== 'INSIGHT') {
        return '<div class="tk-wrap">' + headHtml(day) + '<div class="tk-body">' +"""
RENDER_NEW = """    function render() {
      if ((state.tab || 'metric') === 'bt') return btView();
      var day = currentDay();
      var LOCK = !!(window.FUPAN_ACCESS && window.FUPAN_ACCESS.locked);
      if (LOCK && day !== 'INSIGHT') {
        return '<div class="tk-wrap">' + btTab('metric') + headHtml(day) + '<div class="tk-body">' +"""

RET_OLD = """      return '<div class="tk-wrap">' + headHtml(day) + '<div class="tk-body">' + body + '</div></div>';
    }"""
RET_NEW = """      return '<div class="tk-wrap">' + btTab('metric') + headHtml(day) + '<div class="tk-body">' + body + '</div></div>';
    }"""

EV_OLD = "        var cal = e.target.closest('[data-tk-cal]');"
EV_NEW = """        var tabBtn = e.target.closest('[data-tk-tab]');
        if (tabBtn) { state.tab = tabBtn.dataset.tkTab; state.btAll = false; store.set({ tkTab: state.tab }); paint(); return; }
        var subBtn = e.target.closest('[data-tk-sub]');
        if (subBtn) { state.sub = subBtn.dataset.tkSub; state.btAll = false; store.set({ tkSub: state.sub }); paint(); return; }
        if (e.target.closest('[data-tk-btall]')) { state.btAll = true; paint(); return; }
        if (e.target.closest('[data-tk-btq]')) { openBtNote(); return; }
        var cal = e.target.closest('[data-tk-cal]');"""


def main():
    with io.open(F, encoding="utf-8") as fh:
        src = fh.read()
    if "btGroupHtml" in src:
        print("already patched")
        return 0
    steps = [
        ("css", CSS_OLD, CSS_NEW),
        ("state", STATE_OLD, STATE_NEW),
        ("btblock", "    function render() {", BT_BLOCK),
        ("render", RENDER_OLD, RENDER_NEW),
        ("ret", RET_OLD, RET_NEW),
        ("event", EV_OLD, EV_NEW),
    ]
    for name, old, new in steps:
        n = src.count(old)
        if n != 1:
            print("FAIL %s: 命中 %d 次" % (name, n))
            return 2
        src = src.replace(old, new, 1)
    # 顺序敏感：btblock 先占用了第一个 "    function render() {"，后续 RENDER_OLD 用的是完整片段，仍唯一
    with io.open(F + ".bak-bt", "w", encoding="utf-8") as fh:
        fh.write(src)
    with io.open(F, "w", encoding="utf-8") as fh:
        fh.write(src)
    print("patched ok, bytes=%d" % len(src.encode("utf-8")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据跟踪页新增第三个一级 tab「回测报告」（横盘突破策略 · 近 1 年）。"""
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
F = os.path.join(ROOT, "app", "index.html")
SW = os.path.join(ROOT, "app", "sw.js")

CSS_OLD = '  .tk-maintabs button[aria-selected="true"]{color:#fff;background:rgba(96,84,214,.28);border-color:rgba(140,130,255,.5);font-weight:600}'
CSS_NEW = CSS_OLD + """
  .bt-wrap{padding-bottom:14px}
  .bt-meta{font-size:11px;color:var(--dim);margin:6px 0 0;line-height:1.6}
  .bt-cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:10px}
  .bt-card{background:#131d31;border:1px solid var(--line);border-radius:10px;padding:9px 10px}
  .bt-card h4{margin:0 0 6px;font-size:11.5px;color:var(--muted);font-weight:600;display:flex;justify-content:space-between}
  .bt-card h4 em{font-style:normal;font-size:10px;color:var(--dim);font-weight:400}
  .bt-card b{display:block;font-size:20px;line-height:1.15;font-variant-numeric:tabular-nums}
  .bt-card span{display:block;font-size:10px;color:var(--dim);margin-top:3px}
  .bt-chart-box{position:relative;margin-top:10px;background:#131d31;border:1px solid var(--line);border-radius:10px;padding:8px 8px 4px}
  .bt-chart{display:block;width:100%;height:130px}
  .bt-legend{display:flex;flex-wrap:wrap;gap:10px;font-size:10px;color:var(--dim);padding:2px 2px 4px}
  .bt-legend i{display:inline-block;width:8px;height:2px;vertical-align:middle;margin-right:4px}
  .bt-tbl-wrap{margin-top:10px;overflow-x:auto;border:1px solid var(--line);border-radius:10px;background:#131d31}
  .bt-tbl{border-collapse:collapse;width:100%;font-size:10.5px;font-variant-numeric:tabular-nums}
  .bt-tbl th,.bt-tbl td{padding:6px 7px;text-align:right;white-space:nowrap;border-top:1px solid var(--line)}
  .bt-tbl th{color:var(--dim);font-weight:500;background:rgba(255,255,255,.03);border-top:0}
  .bt-tbl th:first-child,.bt-tbl td:first-child{text-align:left;color:var(--muted)}
  .bt-tbl tbody tr:first-child td{border-top:0}
  .bt-sec-t{margin:14px 0 0;font-size:12px;font-weight:600;color:var(--text);display:flex;align-items:baseline;gap:6px}
  .bt-sec-t em{font-style:normal;font-size:10px;color:var(--dim);font-weight:400}
  .bt-note{font-size:10.5px;color:var(--dim);line-height:1.7;margin-top:10px}
  .bt-thesis{background:linear-gradient(180deg,rgba(96,84,214,.16),rgba(96,84,214,.04));border:1px solid rgba(140,130,255,.32);
    border-radius:10px;padding:10px 11px;margin-top:10px}
  .bt-thesis p{margin:0;font-size:12px;line-height:1.65;color:#e7e3ff}
  .bt-thesis ul{margin:6px 0 0;padding-left:15px;font-size:11px;color:var(--muted);line-height:1.7}"""

BTAB_OLD = """    function btTab(cur) {
      return '<div class="tk-maintabs">' +
        '<button type="button" data-tk-tab="metric" aria-selected="' + (cur === 'metric') + '">指标跟踪</button>' +
        '<button type="button" data-tk-tab="bt" aria-selected="' + (cur === 'bt') + '">横盘突破</button></div>';
    }"""
BTAB_NEW = """    function btTab(cur) {
      var tabs = [['metric', '指标跟踪'], ['bt', '横盘突破'], ['backtest', '回测报告']];
      return '<div class="tk-maintabs">' + tabs.map(function (t) {
        return '<button type="button" data-tk-tab="' + t[0] + '" aria-selected="' + (cur === t[0]) + '">' + t[1] + '</button>';
      }).join('') + '</div>';
    }"""

RENDER_OLD = """    function render() {
      if ((state.tab || 'metric') === 'bt') return btView();"""
RENDER_NEW = """    function render() {
      if ((state.tab || 'metric') === 'bt') return btView();
      if ((state.tab || 'metric') === 'backtest') return btReportView();"""

REPORT = r"""    /* ---------------- 回测报告（横盘突破策略 · 近 1 年） ---------------- */
    var BT_RPT = window.BACKTEST_DATA || null;
    function rptLine(series) {
      var all = [], n = 0;
      series.forEach(function (s) {
        s.vals.forEach(function (v) { if (v != null) all.push(v); });
        n = Math.max(n, s.vals.length);
      });
      if (!all.length) return '';
      var lo = Math.min.apply(null, all.concat([1]));
      var hi = Math.max.apply(null, all.concat([1]));
      var span = (hi - lo) || 0.1;
      lo -= span * 0.08; hi += span * 0.08;
      var W = 320, H = 120, pL = 4, pR = 4, pT = 6, pB = 6;
      function X(i) { return pL + (W - pL - pR) * (n <= 1 ? 0 : i / (n - 1)); }
      function Y(v) { return pT + (H - pT - pB) * (1 - (v - lo) / (hi - lo)); }
      var paths = series.map(function (s) {
        var d = '', on = false;
        s.vals.forEach(function (v, i) {
          if (v == null) { on = false; return; }
          d += (on ? 'L' : 'M') + X(i).toFixed(1) + ' ' + Y(v).toFixed(1);
          on = true;
        });
        return '<path d="' + d + '" fill="none" stroke="' + s.color + '" stroke-width="1.5" stroke-linejoin="round"/>';
      }).join('');
      return '<svg class="bt-chart" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" aria-hidden="true">' +
        '<line x1="' + pL + '" y1="' + Y(1).toFixed(1) + '" x2="' + (W - pR) + '" y2="' + Y(1).toFixed(1) +
        '" stroke="rgba(255,255,255,.2)" stroke-dasharray="3 3"/>' + paths + '</svg>';
    }
    function rptCard(title, sub, sig) {
      var v = sig && sig.n ? fmt(sig.avg) + '%' : '—';
      var win = sig && sig.n ? ('胜率 ' + sig.win + '% · n' + sig.n) : '样本不足';
      return '<div class="bt-card"><h4>' + esc(title) + '<em>' + esc(sub) + '</em></h4>' +
        '<b class="' + (sig && sig.avg > 0 ? 'up' : (sig && sig.avg < 0 ? 'down' : '')) + '">' + v + '</b>' +
        '<span>' + win + '</span></div>';
    }
    function rptRows(B, keys, labelOf, fmtRow) {
      var K = B.kinds;
      return keys.map(function (k) {
        var cells = ['flat', 'high'].map(function (g) {
          var sig = ((K[g] || {})[keys === null ? '' : ''] || {});
          return fmtRow(K[g], k);
        }).join('');
        return '<tr><td>' + esc(labelOf(k)) + '</td>' + cells + '</tr>';
      }).join('');
    }
    function btReportView() {
      var B = BT_RPT;
      var head = '<div class="tk-wrap bt-wrap">' + btTab('backtest') + '<div class="tk-body">';
      if (!B || !B.kinds) {
        return head + '<p class="sheet-copy">回测数据还没生成。首次运行会在收盘后扫描全市场近一年日线，约 5–8 分钟；' +
          '生成后这里显示两类信号的收益、胜率与净值曲线。</p></div></div>';
      }
      var LOCK = !!(window.FUPAN_ACCESS && window.FUPAN_ACCESS.locked);
      var F = B.kinds.flat || {}, H = B.kinds.high || {};
      var f5 = (F.horizons || {})['5'] || {}, h5 = (H.horizons || {})['5'] || {};
      var html = head;
      html += '<p class="bt-meta">回测区间 <b>' + B.startDate + ' ~ ' + B.endDate + '</b>（' + B.days +
        ' 个交易日）· 扫描 ' + B.scanned + ' 只（池 ' + B.universe + ' 只，失败 ' + B.failed +
        '）· 基准 ' + esc((B.bench || {}).name || '上证指数') + ' ' + ((B.bench || {}).total > 0 ? '+' : '') +
        ((B.bench || {}).total) + '%<br>信号当日收盘等权买入，持有 N 个交易日收盘卖出，扣双边 ' + B.fee + '% 成本</p>';

      html += '<div class="bt-thesis"><p>近一年里，突破横盘出现 <b>' + F.signals + ' 次</b>（' + F.signalDays +
        ' 个信号日），持有 5 日平均 <b class="' + (f5.avg > 0 ? 'up' : 'down') + '">' + fmt(f5.avg || 0) + '%</b>；' +
        '创历史新高 <b>' + H.signals + ' 次</b>，5 日平均 <b class="' + (h5.avg > 0 ? 'up' : 'down') + '">' +
        fmt(h5.avg || 0) + '%</b>。</p><ul>' +
        '<li>组合净值（等权 · 每 5 日轮换 · 含成本）：突破横盘 <b>' + fmt(F.total) + '%</b>、创历史新高 <b>' +
        fmt(H.total) + '%</b>，同期上证 <b>' + fmt((B.bench || {}).total || 0) + '%</b>。</li>' +
        '<li>最大回撤：突破横盘 ' + F.mdd + '%、创历史新高 ' + H.mdd + '%、基准 ' + ((B.bench || {}).mdd || 0) + '%。</li>' +
        '<li>信号是「突破当日收盘」确认后才买入，不含盘中抢先；净值曲线是模拟结果，不等于可成交的真实账户。</li></ul></div>';

      html += '<div class="bt-cards">' +
        rptCard('突破横盘 · 5 日', '均值 / 胜率', f5) +
        rptCard('创历史新高 · 5 日', '均值 / 胜率', h5) +
        rptCard('突破横盘 · 净值', '累计', { n: 1, avg: F.total, win: 0, _nav: 1 }) +
        rptCard('创历史新高 · 净值', '累计', { n: 1, avg: H.total, win: 0, _nav: 1 }) +
        '</div>';

      var dates = B.dates || [];
      html += '<div class="bt-chart-box">' +
        '<div class="bt-legend">' +
        '<span><i style="background:#ff7a63"></i>突破横盘 ' + fmt(F.total) + '%</span>' +
        '<span><i style="background:#8b7bff"></i>创历史新高 ' + fmt(H.total) + '%</span>' +
        '<span><i style="background:#7fa8d8"></i>上证指数 ' + fmt((B.bench || {}).total || 0) + '%</span>' +
        '<span style="margin-left:auto">' + (dates[0] || '') + ' → ' + (dates[dates.length - 1] || '') + '</span></div>' +
        rptLine([
          { vals: F.nav || [], color: '#ff7a63' },
          { vals: H.nav || [], color: '#8b7bff' },
          { vals: (B.bench || {}).nav || [], color: '#7fa8d8' }
        ]) + '</div>';

      if (LOCK) {
        html += '<div class="lock-wrap" style="margin-top:12px"><span><b>试用已结束</b> · 回测明细表已收起，指标与曲线仍可看</span>' +
          '<button class="lock-mini" type="button" data-lock-unlock>解锁全量</button></div>';
        html += '<p class="bt-note">免费 7 天试用结束后，逐档统计与按月明细会收起；输入登记时的手机号与兑换码即可恢复。</p>';
        return html + '</div></div>';
      }

      var holds = B.holdDays || [1, 3, 5, 10, 13];
      html += '<h4 class="bt-sec-t">持有期 × 表现<em>净收益（已扣双边 ' + B.fee + '%），单位 %</em></h4>' +
        '<div class="bt-tbl-wrap"><table class="bt-tbl"><thead><tr><th>持有</th>' +
        '<th>横盘 n</th><th>横盘 均值</th><th>横盘 胜率</th><th>横盘 中位</th>' +
        '<th>新高 n</th><th>新高 均值</th><th>新高 胜率</th><th>新高 中位</th></tr></thead><tbody>';
      holds.forEach(function (h) {
        var a = (F.horizons || {})[String(h)] || {};
        var b = (H.horizons || {})[String(h)] || {};
        html += '<tr><td>T+' + h + '</td>' +
          '<td>' + (a.n || 0) + '</td><td class="' + (a.avg > 0 ? 'up' : 'down') + '">' + (a.n ? fmt(a.avg) : '—') + '</td>' +
          '<td>' + (a.n ? a.win + '%' : '—') + '</td><td>' + (a.n ? fmt(a.med) : '—') + '</td>' +
          '<td>' + (b.n || 0) + '</td><td class="' + (b.avg > 0 ? 'up' : 'down') + '">' + (b.n ? fmt(b.avg) : '—') + '</td>' +
          '<td>' + (b.n ? b.win + '%' : '—') + '</td><td>' + (b.n ? fmt(b.med) : '—') + '</td></tr>';
      });
      html += '</tbody></table></div>';

      html += '<h4 class="bt-sec-t">流通市值 × 5 日表现<em>市值取当前快照，仅用于分档</em></h4>' +
        '<div class="bt-tbl-wrap"><table class="bt-tbl"><thead><tr><th>市值档</th>' +
        '<th>横盘 n</th><th>横盘 均值</th><th>横盘 胜率</th><th>新高 n</th><th>新高 均值</th><th>新高 胜率</th></tr></thead><tbody>';
      var bands = ['<50亿', '50-100亿', '100-300亿', '>300亿'];
      bands.forEach(function (k) {
        var a = (F.byMcap || {})[k] || {}, b = (H.byMcap || {})[k] || {};
        html += '<tr><td>' + esc(k) + '</td>' +
          '<td>' + (a.n || 0) + '</td><td class="' + (a.avg > 0 ? 'up' : 'down') + '">' + (a.n ? fmt(a.avg) : '—') + '</td>' +
          '<td>' + (a.n ? a.win + '%' : '—') + '</td>' +
          '<td>' + (b.n || 0) + '</td><td class="' + (b.avg > 0 ? 'up' : 'down') + '">' + (b.n ? fmt(b.avg) : '—') + '</td>' +
          '<td>' + (b.n ? b.win + '%' : '—') + '</td></tr>';
      });
      html += '</tbody></table></div>';

      html += '<h4 class="bt-sec-t">箱体长度 × 5 日表现<em>仅突破横盘</em></h4>' +
        '<div class="bt-tbl-wrap"><table class="bt-tbl"><thead><tr><th>箱体</th><th>n</th><th>均值</th><th>胜率</th><th>最好</th><th>最差</th></tr></thead><tbody>';
      [180, 120, 90, 60].forEach(function (w) {
        var a = (F.byBox || {})[String(w)] || {};
        html += '<tr><td>' + w + ' 日</td><td>' + (a.n || 0) + '</td>' +
          '<td class="' + (a.avg > 0 ? 'up' : 'down') + '">' + (a.n ? fmt(a.avg) : '—') + '</td>' +
          '<td>' + (a.n ? a.win + '%' : '—') + '</td><td>' + (a.n ? fmt(a.best) : '—') + '</td>' +
          '<td>' + (a.n ? fmt(a.worst) : '—') + '</td></tr>';
      });
      html += '</tbody></table></div>';

      var months = Object.keys(F.byMonth || {}).concat(Object.keys(H.byMonth || {}));
      months = months.filter(function (m, i) { return months.indexOf(m) === i; }).sort();
      html += '<h4 class="bt-sec-t">按月表现<em>5 日净收益均值 / 胜率</em></h4>' +
        '<div class="bt-tbl-wrap"><table class="bt-tbl"><thead><tr><th>月份</th>' +
        '<th>横盘 次数</th><th>横盘 均值</th><th>横盘 胜率</th><th>新高 次数</th><th>新高 均值</th><th>新高 胜率</th></tr></thead><tbody>';
      months.forEach(function (m) {
        var a = (F.byMonth || {})[m] || {}, b = (H.byMonth || {})[m] || {};
        html += '<tr><td>' + esc(m) + '</td>' +
          '<td>' + (a.n || 0) + '</td><td class="' + (a.avg5 > 0 ? 'up' : (a.avg5 < 0 ? 'down' : '')) + '">' +
          (a.avg5 == null ? '—' : fmt(a.avg5)) + '</td><td>' + (a.win5 == null ? '—' : a.win5 + '%') + '</td>' +
          '<td>' + (b.n || 0) + '</td><td class="' + (b.avg5 > 0 ? 'up' : (b.avg5 < 0 ? 'down' : '')) + '">' +
          (b.avg5 == null ? '—' : fmt(b.avg5)) + '</td><td>' + (b.win5 == null ? '—' : b.win5 + '%') + '</td></tr>';
      });
      html += '</tbody></table></div>';

      html += '<p class="bt-note">口径：逐日按当日之前的数据重算信号，不使用未来信息；同一只股票同一类型信号 10 个交易日内不重复计。' +
        '买入用信号当日收盘价（前复权），持有 N 个交易日收盘卖出，已扣双边 ' + B.fee + '% 成本。' +
        '剔除 ST/退市/北交所与 B 股、当日成交额低于 2000 万的标的；<b>不按市值筛选</b>（历史市值不可得，用当前市值筛会引入前视偏差），' +
        '所以每日命中数多于线上榜单（线上另加 15–1500 亿流通市值条件）。' +
        '市值分档用的是<b>当前</b>市值，只作分组参考。组合净值＝每个交易日等权买入当日全部命中、持有 5 个交易日轮换，基准为上证指数；' +
        '这是模拟结果，不构成投资建议。</p>';
      return html + '</div></div>';
    }

    function render() {"""

SCRIPT_OLD = '<script src="data-track.js"></script>'
SCRIPT_NEW = '<script src="data-track.js"></script>\n<script src="data-backtest.js"></script>'


def main():
    src = io.open(F, encoding="utf-8").read()
    if "btReportView" in src:
        print("already patched")
        return 0
    steps = [("css", CSS_OLD, CSS_NEW), ("btab", BTAB_OLD, BTAB_NEW),
             ("render", RENDER_OLD, RENDER_NEW),
             ("report", "    function render() {", REPORT),
             ("script", SCRIPT_OLD, SCRIPT_NEW)]
    for name, old, new in steps:
        n = src.count(old)
        if n != 1:
            print("FAIL %s: %d 处命中" % (name, n))
            return 2
        src = src.replace(old, new, 1)
    io.open(F, "w", encoding="utf-8").write(src)

    sw = io.open(SW, encoding="utf-8").read()
    if "fupan-v63" not in sw:
        sw = sw.replace("fupan-v62", "fupan-v63", 1)
        io.open(SW, "w", encoding="utf-8").write(sw)
    print("patched ok, bytes=%d" % len(src.encode("utf-8")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
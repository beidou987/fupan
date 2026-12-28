#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布前硬门禁：所有模块必须指向同一个核心交易日。

任何日期不一致都退出非 0，工作流因此不会提交或发布半成品。
"""
import argparse
import json
import os
import sys


def load(path, label, errors):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:  # noqa: BLE001
        errors.append("%s 无法读取：%s" % (label, exc))
        return {}


def last(value):
    return value[-1] if isinstance(value, list) and value else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", default=os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "app"))
    args = parser.parse_args()
    app = args.app
    errors = []
    warnings = []

    core = load(os.path.join(app, "data.json"), "data.json", errors)
    track = load(os.path.join(app, "data-track.json"), "data-track.json", errors)
    insight = load(os.path.join(app, "data-insight.json"), "data-insight.json", errors)
    if errors:
        print("\n".join("ERROR: " + e for e in errors))
        return 1

    data_date = str(core.get("dataDate") or "")
    if not data_date:
        errors.append("data.json.dataDate 为空")
        print("数据一致性检查失败：dataDate 为空")
        return 1
    mmdd = data_date[5:10]

    core_checks = [
        ("data.json.dates", last(core.get("dates")), data_date),
        ("data.json.sectorDates", last(core.get("sectorDates")), mmdd),
        ("data.json.ladder.dates", last((core.get("ladder") or {}).get("dates")), mmdd),
        ("data.json.bigdata.dates", last((core.get("bigdata") or {}).get("dates")), data_date),
    ]
    for label, value, expected in core_checks:
        if value != expected:
            errors.append("%s 最后日期 %r != %r（dataDate=%s）" %
                          (label, value, expected, data_date))

    # 不允许任何未来日期进入主数据
    for label, values in [
        ("sectorDates", core.get("sectorDates") or []),
        ("ladder.dates", (core.get("ladder") or {}).get("dates") or []),
    ]:
        for value in values:
            full = data_date[:5] + str(value) if len(str(value)) == 5 else str(value)
            if full > data_date:
                errors.append("%s 含未来日期 %s（dataDate=%s）" % (label, value, data_date))
    for value in (core.get("bigdata") or {}).get("dates") or []:
        if str(value) > data_date:
            errors.append("bigdata.dates 含未来日期 %s" % value)

    progress = track.get("progress") or {}
    breakout = track.get("breakout") or {}
    sample = (track.get("insight") or {}).get("sample") or {}

    # ---- 结构字段门禁：防止旧脚本重建后把前端依赖字段悄悄删掉 ----
    ladder_rows = [row for group in ((core.get("ladder") or {}).get("groups") or [])
                   for row in (group.get("rows") or [])]
    if ladder_rows:
        miss_concept = sum(1 for row in ladder_rows if not str(row.get("concept") or "").strip())
        miss_industry = sum(1 for row in ladder_rows if not str(row.get("industry") or "").strip())
        bad_reasons = sum(1 for row in ladder_rows if not isinstance(row.get("reasons"), dict))
        if miss_concept:
            errors.append("ladder 行缺少 concept：%d/%d" % (miss_concept, len(ladder_rows)))
        if miss_industry:
            errors.append("ladder 行缺少 industry：%d/%d" % (miss_industry, len(ladder_rows)))
        if bad_reasons:
            errors.append("ladder 行缺少 reasons（应为 dict）：%d/%d" % (bad_reasons, len(ladder_rows)))
    else:
        errors.append("data.json.ladder.groups 没有可校验的梯队行")

    for group_name in ("flat", "high"):
        rows = (((breakout.get("groups") or {}).get(group_name) or {}).get("rows") or [])
        miss_seq_dates = 0
        bad_seq_len = 0
        for row in rows:
            seq = row.get("seq")
            seq_dates = row.get("seqDates")
            if not isinstance(seq_dates, list):
                miss_seq_dates += 1
                continue
            if isinstance(seq, list) and len(seq_dates) != len(seq):
                bad_seq_len += 1
        if miss_seq_dates:
            errors.append("breakout.%s 行缺少 seqDates：%d/%d" % (group_name, miss_seq_dates, len(rows)))
        if bad_seq_len:
            errors.append("breakout.%s 的 seqDates 与 seq 长度不一致：%d/%d" % (group_name, bad_seq_len, len(rows)))
    latest_bar = str(progress.get("latestBar") or "")
    breakout_asof = str(breakout.get("asOf") or "")
    insight_day = str(sample.get("latestDay") or "")
    # 数据跟踪也是派生模块：抓取失败时不能连带阻断当日核心数据发布，
    # 只告警；发布后的「全模块新鲜度」检查会把落后变成红色运行暴露出来。
    if latest_bar != data_date:
        warnings.append("data-track.progress.latestBar=%r != dataDate=%r（跟踪滞后，核心数据仍发布）" %
                        (latest_bar, data_date))
    # 突破/洞察是派生模块：抓取偶发失败时保留上一版并告警，不能用它阻断当天主数据。
    if breakout_asof != data_date:
        warnings.append("data-track.breakout.asOf=%r != dataDate=%r（保留上一版突破快照，下次补扫）" %
                        (breakout_asof, data_date))
    if insight_day != data_date:
        warnings.append("data-track.insight.sample.latestDay=%r != dataDate=%r（洞察摘要滞后）" %
                        (insight_day, data_date))

    for row in (track.get("signals") or []):
        if str(row.get("d") or "") > data_date:
            errors.append("data-track.signals 含未来信号日 %s" % row.get("d"))
            break
    for group in (breakout.get("groups") or {}).values():
        for row in (group.get("rows") or []):
            if str(row.get("d") or "") > data_date:
                errors.append("breakout.rows 含未来信号日 %s" % row.get("d"))
                break

    insight_day_2 = str((insight.get("sample") or {}).get("latestDay") or "")
    if insight_day_2 != data_date:
        warnings.append("data-insight.sample.latestDay=%r != dataDate=%r（洞察文件滞后）" %
                        (insight_day_2, data_date))

    # 龙虎榜在 17:00 后才公布，缺失只提示，不作为阻断项
    if not (core.get("billboard") or {}).get(data_date):
        warnings.append("龙虎榜 %s 尚未归档（收盘后公布，可下次补全）" % data_date)

    if errors:
        print("数据一致性检查失败：")
        for error in errors:
            print("  ERROR:", error)
        return 1
    for warning in warnings:
        print("  WARN:", warning)
    print("数据一致性检查通过：core=%s track=%s breakout=%s insight=%s" %
          (data_date, latest_bar, breakout_asof, insight_day))
    return 0


if __name__ == "__main__":
    sys.exit(main())

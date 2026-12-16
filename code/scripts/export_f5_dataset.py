#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
导出 F5 评测用的脱敏样例数据
============================================================
用途：把 ai_runs 与 ai_reviews 关联成一份「一行一次运行」的评测样本，
      字段与 F4 任务书中 F5 交接表一致，供下一阶段做准确率/采纳率分析。

关键约定：
- **一行 = 一次 AI 运行**（不是一次复核）。同一运行被多个 HR 复核时，
  复核记录聚合成 `humanReviews` 数组，不拆成多行、也不互相覆盖；
- `issueType` 标注这次运行的主要问题类型（NONE / AI_TIMEOUT / AI_CALL_FAILED /
  AI_OUTPUT_INVALID / LOW_CONFIDENCE …），便于按问题类型分组看准确率；
- `outputType` 区分 real_model / mock_rules / fallback_rules / failed，
  Mock 与降级结果不会被当成真实模型输出；
- 人工修改结果 `humanEditedResult` 与 AI 结果分开存放，附带差异摘要 `diff`。

用法：
    python scripts/export_f5_dataset.py
    python scripts/export_f5_dataset.py --out f5_samples.json --limit 200
    F4_DB_PATH=data/f4.db python scripts/export_f5_dataset.py

只读：脚本不写数据库，仅导出；输出中的手机号/邮箱会再次经过脱敏正则，
即使历史记录里混入了未脱敏内容也不会被带出去。
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from server import DB_PATH, mask_text  # noqa: E402  复用同一套脱敏规则，避免口径分叉

PHONE_RE = re.compile(r"1[3-9]\d{9}")


def _cols(conn, table):
    return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}


def fetch(db_path, limit):
    """一次查询取运行、一次查询取全部复核，再在内存里按 ai_run_id 聚合。"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    run_cols = _cols(conn, "ai_runs")
    extra = [c for c in ("raw_output", "normalized_output", "fallback_output",
                         "output_type", "fault_mode", "issue_type") if c in run_cols]
    select = ("r.ai_run_id, r.target_id, r.task_name, r.prompt_version, r.model_name, "
              "r.source, r.input_summary, r.input_masked, r.output_result, r.run_status, "
              "r.error_type, r.error_message, r.latency_ms, r.need_human_review, r.created_at")
    if extra:
        select += ", " + ", ".join("r." + c for c in extra)
    runs = conn.execute(
        "SELECT %s FROM ai_runs r ORDER BY r.created_at ASC LIMIT ?" % select, (limit,)).fetchall()

    rev_cols = _cols(conn, "ai_reviews")
    rselect = ("review_id, ai_run_id, target_id, decision, comment, edited_result, "
               "operator_id, operator_role, created_at")
    if "edited_diff" in rev_cols:
        rselect += ", edited_diff"
    reviews = conn.execute(
        "SELECT %s FROM ai_reviews ORDER BY created_at ASC" % rselect).fetchall()
    conn.close()

    grouped = {}
    for v in reviews:
        grouped.setdefault(v["ai_run_id"], []).append(dict(v))
    return runs, grouped


def parse_output(raw):
    try:
        return json.loads(raw) if raw else None
    except Exception:
        return None


def build(runs, grouped):
    samples = []
    for r in runs:
        keys = r.keys()
        out = parse_output(r["output_result"])
        revs = grouped.get(r["ai_run_id"], [])
        samples.append({
            # —— 定位与复现 ——
            "aiRunId": r["ai_run_id"],
            "targetId": r["target_id"],
            "taskName": r["task_name"],
            "createdAt": datetime.fromtimestamp((r["created_at"] or 0) / 1000).strftime("%Y-%m-%d %H:%M:%S"),
            # —— 输入：摘要用于人读，脱敏原文用于复现 ——
            "inputSummary": r["input_summary"],
            "inputMasked": r["input_masked"],
            # —— 输出：最终结果 + 原始/归一化/降级分开 ——
            "outputResult": out,
            "outputType": r["output_type"] if "output_type" in keys else "",
            "rawOutput": (r["raw_output"] if "raw_output" in keys else "") or "",
            "normalizedOutput": (r["normalized_output"] if "normalized_output" in keys else "") or "",
            "fallbackOutput": (r["fallback_output"] if "fallback_output" in keys else "") or "",
            "runStatus": r["run_status"],
            "errorType": r["error_type"] or "",
            "errorMessage": r["error_message"] or "",
            "faultMode": (r["fault_mode"] if "fault_mode" in keys else "") or "none",
            "issueType": (r["issue_type"] if "issue_type" in keys else "") or "NONE",
            "latencyMs": r["latency_ms"],
            "needHumanReview": bool(r["need_human_review"]),
            # —— 人工处理：聚合数组，一行一次运行 ——
            "humanReviewCount": len(revs),
            "humanReviews": [{
                "reviewId": v.get("review_id"),
                "operatorId": v.get("operator_id") or "",
                "operatorRole": v.get("operator_role") or "",
                "decision": v.get("decision") or "",
                "comment": v.get("comment") or "",
                "editedResult": v.get("edited_result") or "",
                "diff": parse_output(v.get("edited_diff")) if v.get("edited_diff") else None,
                "createdAt": datetime.fromtimestamp((v.get("created_at") or 0) / 1000).strftime("%Y-%m-%d %H:%M:%S"),
            } for v in revs],
            # —— 兼容单条视图：取最后一次复核 ——
            "humanDecision": revs[-1]["decision"] if revs else "",
            "humanComment": (revs[-1]["comment"] or "") if revs else "",
            "humanEditedResult": (revs[-1]["edited_result"] or "") if revs else "",
            # —— 版本：用于比较不同配置下的效果 ——
            "promptVersion": r["prompt_version"],
            "modelName": r["model_name"],
            "source": r["source"],                      # real / mock / fault_injected
        })
    return samples


def main(argv=None):
    ap = argparse.ArgumentParser(description="导出 F5 评测用脱敏样例数据")
    ap.add_argument("--db", default=DB_PATH, help="数据库路径（默认取 F4_DB_PATH 或 data/f4.db）")
    ap.add_argument("--out", default=os.path.join(BASE, "f5_samples.json"), help="输出文件")
    ap.add_argument("--limit", type=int, default=500, help="最多导出多少条运行记录")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.db):
        print("[FAIL] 数据库不存在：%s" % args.db)
        return 2
    runs, grouped = fetch(args.db, max(1, min(args.limit, 5000)))
    samples = build(runs, grouped)
    blob = json.dumps(samples, ensure_ascii=False, indent=1)
    # 双保险：入库时已脱敏，导出时再兜一次，避免历史脏数据流出
    blob = mask_text(blob)
    blob = PHONE_RE.sub(lambda m: m.group(0)[:3] + "****" + m.group(0)[-4:], blob)

    payload = {
        "exportedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": os.path.basename(args.db),
        "total": len(samples),
        "granularity": "一行一次 AI 运行；多个人工复核聚合在 humanReviews 数组里",
        "note": "输入已脱敏；AI 原始输出/归一化结果/降级结果分列，人工意见与修改结果单独保留，可直接用于 F5 准确率与采纳率分析。",
        "samples": json.loads(blob),
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)

    stat, issues, outs = {}, {}, {}
    for s in payload["samples"]:
        stat[s["runStatus"]] = stat.get(s["runStatus"], 0) + 1
        issues[s["issueType"]] = issues.get(s["issueType"], 0) + 1
        outs[s["outputType"] or "-"] = outs.get(s["outputType"] or "-", 0) + 1
    reviewed = sum(1 for s in payload["samples"] if s["humanReviewCount"])
    multi = sum(1 for s in payload["samples"] if s["humanReviewCount"] > 1)
    print("已导出 %d 条 → %s（一行一次运行）" % (len(payload["samples"]), args.out))
    print("运行状态分布：%s" % ("、".join("%s=%d" % kv for kv in sorted(stat.items())) or "无"))
    print("输出类型分布：%s" % ("、".join("%s=%d" % kv for kv in sorted(outs.items())) or "无"))
    print("问题类型分布：%s" % ("、".join("%s=%d" % kv for kv in sorted(issues.items())) or "无"))
    print("已复核 %d 条（其中多人复核 %d 条），采纳 %d / 不采纳 %d" % (
        reviewed, multi,
        sum(1 for s in payload["samples"] if s["humanDecision"] == "ADOPT"),
        sum(1 for s in payload["samples"] if s["humanDecision"] == "REJECT"),
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())

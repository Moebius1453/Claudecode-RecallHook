"""Hook 注入准确度与实用性统计（只读）。

结合两份数据源：
1. `mem.db` 的 `injection_log` 与会话 `.jsonl` 中的实际 `Read` 调用，计算历史注入量与真实采纳率。
2. `logs/hook_events.jsonl`（若存在），统计每次提问的终态分布（注入/沉默/去重/限频）与耗时。
"""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from memlib import db


def _session_reads(projects_root: Path, session_ids: set[str]) -> dict[str, set[str]]:
    """扫描命中会话的 jsonl，提取模型实际调用 Read 读取的文件名（lowercase）。"""
    reads: dict[str, set[str]] = {}
    if not projects_root.is_dir() or not session_ids:
        return reads
    for path in projects_root.rglob("*.jsonl"):
        sid = path.stem
        if sid not in session_ids:
            continue
        found: set[str] = set()
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if '"Read"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = obj.get("message")
                    if not isinstance(msg, dict):
                        continue
                    content = msg.get("content")
                    if not isinstance(content, list):
                        continue
                    for item in content:
                        if (
                            isinstance(item, dict)
                            and item.get("type") == "tool_use"
                            and item.get("name") == "Read"
                        ):
                            fpath = (item.get("input") or {}).get("file_path")
                            if isinstance(fpath, str) and fpath:
                                found.add(Path(fpath).name.lower())
        except OSError:
            continue
        reads[sid] = found
    return reads


def main() -> None:
    parser = argparse.ArgumentParser(description="统计 Hook 注入准确度与 Read 采纳率（只读）")
    parser.add_argument("--config", type=Path, default=db.DEFAULT_CONFIG_PATH)
    parser.add_argument(
        "--days", type=int, default=30, help="统计最近 N 天的 injection_log（默认 30）"
    )
    args = parser.parse_args()

    config = db.load_config(args.config)
    db_path = db.resolve_path(config["db"]["path"])
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    try:
        modifier = f"-{int(args.days)} days"
        rows = conn.execute(
            """
            SELECT i.ts, i.session_id, i.source, f.name, f.path
            FROM injection_log i
            JOIN files f ON f.id = i.file_id
            WHERE i.ts >= datetime('now', ?)
            ORDER BY i.id DESC
            """,
            (modifier,),
        ).fetchall()
    finally:
        conn.close()

    print(f"## 历史注入汇总（近 {args.days} 天，来自 mem.db injection_log）")
    print(f"  注入总条次：{len(rows)}")
    by_source = Counter(r[2] for r in rows)
    print(f"  通路分布：{dict(by_source)}")
    top_files = Counter(r[3] for r in rows).most_common(10)
    print("  高频注入 Top 10：")
    for name, cnt in top_files:
        print(f"    {cnt:3d}  {name}")

    pairs = {(r[1], r[3], Path(r[4]).name.lower()) for r in rows if r[1]}
    session_ids = {p[0] for p in pairs}
    projects_root = Path(
        config.get("capture", {}).get("projects_root") or (Path.home() / ".claude" / "projects")
    )
    reads = _session_reads(projects_root, session_ids)
    matched_pairs = 0
    per_file_inj: Counter[str] = Counter()
    per_file_read: Counter[str] = Counter()
    for sid, name, fname in pairs:
        per_file_inj[name] += 1
        if fname in reads.get(sid, set()):
            matched_pairs += 1
            per_file_read[name] += 1

    print(f"\n## 实用性（近 {args.days} 天注入后同会话 Read 采纳率）")
    if pairs:
        rate = matched_pairs / len(pairs) * 100
        print(f"  注入会话-文件对：{len(pairs)}（覆盖 {len(session_ids)} 个会话）")
        print(f"  随后被 Read 次数：{matched_pairs}（采纳率 {rate:.1f}%）")
        if per_file_read:
            print("  被实际 Read 最多的记忆：")
            for name, cnt in per_file_read.most_common(8):
                print(f"    {cnt:2d}/{per_file_inj[name]:<2d}  {name}")
        ignored = [
            (cnt, name)
            for name, cnt in per_file_inj.items()
            if per_file_read[name] == 0 and cnt >= 2
        ]
        if ignored:
            print("  高频注入但同会话未 Read（可能需精简或已足够）：")
            for cnt, name in sorted(ignored, reverse=True)[:8]:
                print(f"    0/{cnt:<2d}  {name}")
    else:
        print("  暂无带 session_id 的注入记录。")

    events_path = db.MAIN_DIR / "logs" / "hook_events.jsonl"
    print("\n## 全量触发审计（来自 logs/hook_events.jsonl）")
    if not events_path.exists():
        print("  尚无审计事件（新版本生效后的每次对话会自动追加）。")
        return

    outcomes: Counter[str] = Counter()
    latencies: list[float] = []
    near_miss: list[tuple[float, str, str]] = []
    with events_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            ev = json.loads(line)
            outcomes[ev.get("outcome", "unknown")] += 1
            if "latency_ms" in ev:
                latencies.append(float(ev["latency_ms"]))
            if ev.get("outcome") != "emitted":
                for cand in ev.get("candidates") or []:
                    vec_sc = (cand.get("routes") or {}).get("vector")
                    if vec_sc is not None:
                        near_miss.append((vec_sc, cand["name"], ev.get("ts", "")))

    total_ev = sum(outcomes.values())
    emitted_ev = outcomes.get("emitted", 0)
    print(
        f"  总调用：{total_ev}｜实际注入：{emitted_ev}（{(emitted_ev / total_ev * 100) if total_ev else 0:.1f}%）"
    )
    print(f"  终态分布：{dict(outcomes)}")
    if latencies:
        latencies.sort()
        avg_ms = sum(latencies) / len(latencies)
        p95_ms = latencies[int(0.95 * (len(latencies) - 1))]
        print(f"  耗时统计：平均 {avg_ms:.1f} ms｜P95 {p95_ms:.1f} ms")
    if near_miss:
        print("  未注入但有向量得分记录：")
        for sc, name, ts in near_miss[-5:]:
            print(f"    {ts}  vector={sc:.4f}  {name}")


if __name__ == "__main__":
    main()

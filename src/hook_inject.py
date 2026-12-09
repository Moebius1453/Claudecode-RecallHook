"""UserPromptSubmit hook：把 ≤5 行记忆指针挂到当轮用户消息上（04 §5）。

铁律（04 §5.3）：**任何异常都必须输出空、退出码 0**。hook 报错绝不能卡住用户输入。
所以整个 main 体包在 try/except 里，且 stdout 只允许出现那一行 JSON。

契约（从本机 claude.exe 内嵌文档核对，2026-09-15）：
    stdin  : {...会话字段, hook_event_name:"UserPromptSubmit", prompt, session_title}
    stdout : {"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":...},
              "suppressOutput":true}
suppressOutput=true → 不进 transcript 显示，但 additionalContext 仍进模型上下文。
"""

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from memlib import db, render, retrieve, store

# 用 render 的标记常量，别各写一份 —— 两边漂移会让历史重放的自检悄悄失效
MARKER = render.MARKER_OPEN


def read_payload() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def extract_prompt(payload: dict, fallback: str | None) -> str:
    if fallback:
        return fallback
    for key in ("prompt", "user_prompt", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def extract_session_id(payload: dict, fallback: str | None) -> str | None:
    """会话级去重的依据（08 §10.2-H2）。

    字段名有实证：挂临时 hook 抓过真实 stdin，见 docs/hook-payload-sample.json。
    拿不到就退化成只用时间窗，不报错 —— 旧版 harness 可能没这个字段。
    """
    if fallback:
        return fallback
    value = payload.get("session_id")
    return value if isinstance(value, str) and value.strip() else None


def open_readonly(db_path: Path) -> sqlite3.Connection:
    """只读打开。WAL 下读不被写阻塞；busy_timeout 压到 300ms，宁可放弃也不拖用户。"""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.3)
    connection.execute("PRAGMA busy_timeout=300")
    connection.execute("PRAGMA query_only=ON")
    return connection


# 置信度 -> 最小间隔的 meta 键。**三档都在** —— 高置信只是更宽松，不是不限。
GAP_KEYS = {
    "high": "inject_gap_high_min",
    "medium": "inject_gap_medium_min",
    "low": "inject_gap_low_min",
}


def rate_limit_ok(
    connection: sqlite3.Connection, session_id: str | None, confidence: str, note
) -> bool:
    """按置信度分档的最小间隔（08 §25）。**所有档都限频**。

    用户 2026-09-16 裁定："限制附带频率，除非在高可置信度下，**但是都得限制频率**"。

    动机是实测出来的：当时 **87% 的发言都会注入**，其中 37% 证据薄弱
    （向量余弦刚过 0.50 就算数，而这份语料的余弦中位数本来就是 0.587）。
    **频次本身就是噪声** —— 每轮都塞一条低置信指针，模型会不停被拉走注意力。

    只按**本会话**统计：跨会话防重复是 `recently_injected` 那个 6h 窗口的事。
    拿不到 session_id（旧 harness）就不限 —— 宁可不限，也不能因为拿不到字段就全静默。
    """
    key = GAP_KEYS.get(confidence)
    if key is None or not session_id:
        return True
    required = float(store.get_meta(connection, key, "0") or 0)
    if required <= 0:
        return True
    elapsed = store.minutes_since_last_injection(connection, session_id)
    if elapsed is None:
        return True
    if elapsed < required:
        note(f"限频：{confidence} 档要求间隔 {required:.0f} 分钟，本会话才过 {elapsed:.1f} 分钟")
        return False
    return True


def build_block(
    prompt: str,
    config: dict,
    connection: sqlite3.Connection,
    *,
    use_embedder: bool,
    no_dedup: bool,
    session_id: str | None = None,
    cwd: str | None = None,
    note=None,
) -> tuple[str, retrieve.Result, list]:
    note = note or (lambda _message: None)
    embedder = None
    if use_embedder:
        from memlib import embed

        embedder = embed.get_embedder(config)

    context = retrieve.build_context(config, connection, embedder)
    result = retrieve.retrieve(connection, prompt, context=context)

    candidates = result.candidates
    if cwd and candidates:
        cwd_tokens = {
            t.lower()
            for t in Path(cwd).parts
            if len(t) >= 3 and t not in {"Users", "Moebius", "Project", "Tookit"}
        }
        if cwd_tokens:
            candidates = sorted(
                candidates,
                key=lambda c: (
                    0
                    if any(
                        tok in c.name.lower() or tok in (c.description or "").lower()
                        for tok in cwd_tokens
                    )
                    else 1,
                    -c.score,
                ),
            )
    if not no_dedup:
        window = int(store.get_meta(connection, "dedup_window_hours", "6"))
        already = store.recently_injected(connection, window, session_id)
        candidates = [c for c in candidates if c.file_id not in already]

    note(f"候选数 retrieved={len(result.candidates)} dedup_remaining={len(candidates)}")
    block, selected = render.render_selected(candidates, config, connection)
    note(f"渲染选中 selected={len(selected)}")
    if not block:
        note(
            "终态 reason=dedup_empty"
            if result.candidates and not candidates
            else "终态 reason=render_empty"
        )
        return "", result, []

    # 限频放在**渲染之后**：先确认确实有东西要注入，再看该不该现在注入。
    # 反过来的话，被限频的那轮会白算一次渲染。
    confidence = result.confidence()
    if not no_dedup and not rate_limit_ok(connection, session_id, confidence, note):
        note("终态 reason=rate_limited")
        return "", result, []
    note(f"置信度 {confidence}")

    render.assert_within_budget(block, connection)
    return block, result, selected


def emit(block: str, raw: bool) -> None:
    if raw:
        sys.stdout.write(block + "\n")
    else:
        json.dump(
            {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": block,
                },
                "suppressOutput": True,
            },
            sys.stdout,
            ensure_ascii=False,
        )
    sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="UserPromptSubmit 记忆注入 hook。")
    parser.add_argument("--config", type=Path, default=db.DEFAULT_CONFIG_PATH)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--prompt", default=None, help="干跑用：直接给一句话，不读 stdin")
    parser.add_argument("--raw", action="store_true", help="打印注入块本体而非 hook JSON")
    parser.add_argument("--no-embed", action="store_true", help="跳过向量阶段")
    parser.add_argument("--no-log", action="store_true", help="不写 injection_log（干跑必用）")
    parser.add_argument("--session-id", default=None, help="干跑用：假装是这个会话，验会话级去重")
    parser.add_argument("--verbose", action="store_true", help="诊断信息走 stderr")
    args = parser.parse_args()

    start_ts = time.perf_counter()
    reasons: list[str] = []

    def note(message: str) -> None:
        if message.startswith("终态 reason="):
            reasons.append(message.split("=", 1)[1].split()[0])
        if args.verbose:
            print(message, file=sys.stderr)

    try:
        payload = read_payload()
        prompt = extract_prompt(payload, args.prompt)
        session_id = extract_session_id(payload, args.session_id)
        cwd = payload.get("cwd") if isinstance(payload, dict) else None
        if len(prompt.strip()) < 2:
            note("终态 reason=short_prompt")
            if not args.no_log:
                log_hook_event(
                    outcome="short_prompt",
                    session_id=session_id,
                    cwd=cwd,
                    prompt_len=len(prompt.strip()),
                    latency_ms=(time.perf_counter() - start_ts) * 1000,
                )
            return
        if MARKER in prompt:
            note("终态 reason=replayed_marker")
            if not args.no_log:
                log_hook_event(
                    outcome="replayed_marker",
                    session_id=session_id,
                    cwd=cwd,
                    prompt_len=len(prompt.strip()),
                    latency_ms=(time.perf_counter() - start_ts) * 1000,
                )
            return

        config = db.load_config(args.config)
        db_path = args.db or db.resolve_path(config["db"]["path"])
        if not Path(db_path).exists():
            note("终态 reason=missing_db")
            if not args.no_log:
                log_hook_event(
                    outcome="missing_db",
                    session_id=session_id,
                    cwd=cwd,
                    prompt_len=len(prompt.strip()),
                    latency_ms=(time.perf_counter() - start_ts) * 1000,
                )
            return

        connection = open_readonly(Path(db_path))
        try:
            block, result, selected = build_block(
                prompt,
                config,
                connection,
                use_embedder=not args.no_embed,
                no_dedup=args.no_log,
                session_id=session_id,
                cwd=cwd,
                note=note,
            )
            note(f"走过 {result.path_used}｜命中 {len(result.candidates)}｜跳过 {result.skipped}")
            if not block:
                note("无命中，沉默（04 §5.4：沉默比注入噪声好）")
                if not args.no_log:
                    log_hook_event(
                        outcome=reasons[-1] if reasons else "silent",
                        session_id=session_id,
                        cwd=cwd,
                        prompt_len=len(prompt.strip()),
                        latency_ms=(time.perf_counter() - start_ts) * 1000,
                        result=result,
                        selected=[],
                    )
                return
            emit(block, args.raw)
            note(f"终态 reason=emitted output_count={len(selected)}")
        finally:
            connection.close()

        if not args.no_log:
            log_injections(prompt, result, config, args, session_id, selected=selected)
            log_hook_event(
                outcome="emitted",
                session_id=session_id,
                cwd=cwd,
                prompt_len=len(prompt.strip()),
                latency_ms=(time.perf_counter() - start_ts) * 1000,
                result=result,
                selected=selected,
            )
    except Exception as error:  # noqa: BLE001 - hook 绝不能把异常抛给 harness
        note(f"终态 reason=error type={type(error).__name__}")
        if not args.no_log:
            log_hook_event(
                outcome="error",
                detail=type(error).__name__,
                latency_ms=(time.perf_counter() - start_ts) * 1000,
            )
        return


def log_hook_event(
    *,
    outcome: str,
    session_id: str | None = None,
    cwd: str | None = None,
    prompt_len: int = 0,
    latency_ms: float = 0.0,
    result=None,
    selected: list | None = None,
    detail: str | None = None,
) -> None:
    """记录每次 hook 触发的完整审计事件（含未命中/去重/限频），用于统计召回率与耗时。"""
    try:
        log_path = db.MAIN_DIR / "logs" / "hook_events.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "outcome": outcome,
            "session_id": session_id,
            "cwd": cwd,
            "prompt_len": prompt_len,
            "latency_ms": round(latency_ms, 1),
        }
        if detail:
            entry["detail"] = detail
        if result is not None:
            entry["path_used"] = result.path_used
            entry["skipped"] = list(result.skipped)
            entry["candidates"] = [
                {
                    "name": c.name,
                    "source": c.source,
                    "score": round(float(c.score), 4),
                    "routes": {
                        k: round(float(v), 4) for k, v in (getattr(c, "routes", {}) or {}).items()
                    },
                }
                for c in result.candidates[:5]
            ]
        if selected is not None:
            entry["selected"] = [c.name for c in selected]
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def log_injections(
    prompt: str, result, config: dict, args, session_id: str | None = None, *, selected: list
) -> None:
    """输出已经发出去了，这里纯记账；失败就算了，不影响用户。"""
    try:
        db_path = args.db or db.resolve_path(config["db"]["path"])
        connection = db.connect(db_path)
        try:
            digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            for candidate in selected:
                store.log_injection(
                    connection,
                    digest,
                    candidate.file_id,
                    candidate.source,
                    candidate.tier,
                    session_id=session_id,
                    route_ranks=result.ranks_of(candidate.file_id),
                )
            connection.commit()
        finally:
            connection.close()
    except Exception:
        pass


if __name__ == "__main__":
    main()

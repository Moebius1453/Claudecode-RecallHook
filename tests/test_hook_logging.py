"""使用临时库和检索桩，检查输出选择与记账一致，不连接模型服务。"""

import io
import json
import pathlib
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import patch

MAIN = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MAIN / "src"))

import hook_inject
from memlib import render, retrieve


def candidate(file_id, tier="warm"):
    return retrieve.Candidate(
        file_id, f"/memory/{file_id}.md", str(file_id), "测试记忆", tier, 1.0, "trigger"
    )


def run_tests():
    connection = sqlite3.connect(":memory:")
    candidates = [candidate(1), candidate(2), candidate(3, "always")]
    result = retrieve.Result("测试", "trigger", candidates, [], {2: {"trigger": 1}})
    budgets = render.Budgets(1, 60, 1000, {"warm": 1, "always": 0})
    config = {"corpus": []}
    with (
        patch.object(hook_inject.retrieve, "build_context", return_value=None),
        patch.object(hook_inject.retrieve, "retrieve", return_value=result),
        patch.object(hook_inject.store, "get_meta", return_value="6"),
        patch.object(hook_inject.store, "recently_injected", return_value={1}),
        patch.object(hook_inject, "rate_limit_ok", return_value=True) as rate,
        patch.object(render, "load_budgets", return_value=budgets),
    ):
        block, returned, selected = hook_inject.build_block(
            "测试", config, connection, use_embedder=False, no_dedup=False, session_id="session"
        )
        assert selected == [candidates[1]]
        assert "2.md" in block and "1.md" not in block
        assert returned is result and result.candidates == candidates
        writer = SimpleNamespace(commit=lambda: None, close=lambda: None)
        args = SimpleNamespace(db="unused")
        with (
            patch.object(hook_inject.db, "connect", return_value=writer),
            patch.object(hook_inject.store, "log_injection") as log,
            patch.object(render, "pick_candidates", side_effect=AssertionError("重复选择")),
        ):
            hook_inject.log_injections("测试", result, config, args, "session", selected=selected)
            assert log.call_count == 1
            assert log.call_args.args[2:5] == (2, "trigger", "warm")
            assert log.call_args.kwargs == {"session_id": "session", "route_ranks": '{"trigger":1}'}
        rate.return_value = False
        block, _, selected = hook_inject.build_block(
            "测试", config, connection, use_embedder=False, no_dedup=False
        )
        assert block == "" and selected == []
        block, _, selected = hook_inject.build_block(
            "测试", config, connection, use_embedder=False, no_dedup=True
        )
        assert selected == [candidates[0]] and "1.md" in block
        with patch.object(hook_inject.store, "recently_injected", return_value={1, 2, 3}):
            block, _, selected = hook_inject.build_block(
                "测试", config, connection, use_embedder=False, no_dedup=False
            )
            assert block == "" and selected == []
        with patch.object(hook_inject.db, "connect", side_effect=OSError("不可写")):
            hook_inject.log_injections("测试", result, config, args, selected=[candidates[1]])
    for raw in (False, True):
        output = io.StringIO()
        with patch.object(sys, "stdout", output):
            hook_inject.emit("合成输出", raw)
        assert (
            output.getvalue() == "合成输出\n"
            if raw
            else json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
            == "合成输出"
        )
    for no_log, emit_error in ((True, False), (False, False), (False, True)):
        argv = ["hook", "--prompt", "合成问题", "--no-embed"] + (["--no-log"] if no_log else [])
        events = []
        with (
            patch.object(sys, "argv", argv),
            patch.object(hook_inject, "read_payload", return_value={}),
            patch.object(hook_inject.db, "load_config", return_value={"db": {"path": "unused"}}),
            patch.object(hook_inject.db, "resolve_path", return_value=MAIN),
            patch.object(
                hook_inject, "open_readonly", return_value=SimpleNamespace(close=lambda: None)
            ),
            patch.object(
                hook_inject, "build_block", return_value=("block", result, [candidates[1]])
            ) as build,
            patch.object(
                hook_inject,
                "emit",
                side_effect=OSError("合成输出失败")
                if emit_error
                else (lambda *a, ev=events: ev.append("emit")),
            ),
            patch.object(
                hook_inject,
                "log_injections",
                side_effect=lambda *a, ev=events, **k: ev.append("log"),
            ),
            patch.object(hook_inject, "log_hook_event"),
        ):
            hook_inject.main()
            assert build.call_args.kwargs["no_dedup"] == no_log
        assert events == ([] if emit_error else ["emit"] if no_log else ["emit", "log"])
    connection.close()
    print("PASS 输出候选、预算、去重、限频、免去重和记账失败隔离")


if __name__ == "__main__":
    run_tests()

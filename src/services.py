"""本地模型服务的启停。**让服务脱离 agent 的进程树**。

## 为什么需要这个东西

2026-09-15 反复出现一个故障：agent 用 harness 的"后台任务"机制起 llama-server，
于是：

1. 服务器**永不退出** → 后台任务永远没有 completion record；
2. 会话/UI 一重启，这些任务变成孤儿，下次启动 harness 就报
   "No completion record was found for this background shell command"；
3. 伴随而来的是授权通道断掉（`AbortError: Stream closed`），
   **人没法批准、agent 的工具链也一起断**。

**服务器不是"任务"，是常驻进程。** 它必须脱离 agent 的进程树活着。

## Windows 上"脱离"没那么简单

只用 `DETACHED_PROCESS`（0x8）**不够** —— 它只让自己没有控制台，
**仍在 harness 的 Job 对象里**。Job 被拆时整棵树一起被杀（实测：
detached 起的 Qwen 在会话结束后照样没了）。

必须同时带：

| 标志 | 值 | 作用 |
|---|---|---|
| `DETACHED_PROCESS` | 0x00000008 | 不继承控制台 |
| `CREATE_NEW_PROCESS_GROUP` | 0x00000200 | 独立进程组，不受 Ctrl+C 波及 |
| `CREATE_BREAKAWAY_FROM_JOB` | 0x01000000 | **逃出 Job 对象** —— 这条才是关键 |

## 用法

    python src/services.py start      # 起两个服务（已在跑的不重起）
    python src/services.py start --only embed   # 只起嵌入（launcher 用这条）
    python src/services.py status     # 探活
    python src/services.py stop       # 只停本脚本起过的
    python src/services.py stop --all # 按名字停所有 llama-server

PID 记在 `data/services.json`。**服务不该由 agent 的会话托管** ——
要么你自己跑这条命令，要么让 agent 跑它（但别用 harness 的后台任务机制）。
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MAIN_DIR = Path(__file__).resolve().parents[1]
STATE_PATH = MAIN_DIR / "data" / "services.json"
LOG_DIR = MAIN_DIR / "logs"

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
FLAGS = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB

LLAMA = Path(r"D:\Tookit\llama\llama-server.exe")

# 名字 -> (命令行, 健康检查 URL)
# 两条嵌入路线都预置好（08 §12）；默认只起 A，换 B 改 config.toml 的 endpoint。
SERVICES = {
    "embed": (
        [
            str(LLAMA),
            "-m",
            str(
                MAIN_DIR
                / "models"
                / "Qwen3-Embedding-0.6B"
                / "Qwen3-Embedding-0.6B-Q8_0.gguf"
            ),
            "--embeddings",
            "-ngl",
            "0",
            "-c",
            "512",
            "--port",
            "8765",
            "--host",
            "127.0.0.1",
        ],
        "http://127.0.0.1:8765/health",
    ),
    "rerank": (
        [
            str(LLAMA),
            "-m",
            str(MAIN_DIR / "models" / "bge-reranker-v2-m3" / "bge-reranker-v2-m3-Q4_K_M.gguf"),
            "--reranking",
            "-ngl",
            "0",
            "-c",
            "512",
            "--port",
            "8766",
            "--host",
            "127.0.0.1",
        ],
        "http://127.0.0.1:8766/health",
    ),
    "qwen": (
        [
            str(LLAMA),
            "-m",
            r"D:\Tookit\llama\models\Qwen3-8B-IQ4_XS.gguf",
            "-ngl",
            "999",
            "-np",
            "1",
            "-c",
            "8192",
            "--port",
            "8080",
            "--host",
            "127.0.0.1",
        ],
        "http://127.0.0.1:8080/health",
    ),
}


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def alive(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except (urllib.error.URLError, OSError):
        return False


def pid_running(pid: int) -> bool:
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"(Get-Process -Id {pid} -ErrorAction SilentlyContinue) -ne $null",
        ],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip().lower() == "true"


def pick(args) -> dict:
    """`--only` 选中的服务；不给就是全部。

    存在的理由：launcher（`claudecli.bat`）只该拉 embed —— 它 CPU、轻、是记忆系统
    向量通路的依赖。qwen 占 GPU，只在跑 screen/gen_triggers 时要，不该每次开机就顶上去。
    """
    if not args.only:
        return SERVICES
    return {name: SERVICES[name] for name in args.only}


def cmd_start(args) -> int:
    state = load_state()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    chosen = pick(args)
    started = 0
    for name, (command, health) in chosen.items():
        if alive(health):
            print(f"  {name:<6} 已在跑，跳过")
            continue
        if not Path(command[0]).exists():
            print(f"  {name:<6} 跳过：找不到 {command[0]}")
            continue
        log = (LOG_DIR / f"{name}.log").open("ab")
        process = subprocess.Popen(
            command, stdout=log, stderr=log, stdin=subprocess.DEVNULL, creationflags=FLAGS
        )
        state[name] = process.pid
        started += 1
        print(f"  {name:<6} 已启动 PID {process.pid}（日志 logs/{name}.log）")
    save_state(state)

    for name, (_, health) in chosen.items():
        for _ in range(int(args.wait / 2)):
            if alive(health):
                print(f"  {name:<6} 就绪")
                break
            time.sleep(2)
        else:
            print(f"  {name:<6} {args.wait} 秒内没就绪 —— 看 logs/{name}.log")
    return 0


def cmd_status(args) -> int:
    state = load_state()
    for name, (command, health) in SERVICES.items():
        up = alive(health)
        recorded = state.get(name)
        note = ""
        if recorded and not pid_running(int(recorded)) and up:
            note = f"（本脚本记的 PID {recorded} 已不在，但端口有服务 —— 别人起的）"
        elif recorded and pid_running(int(recorded)):
            note = f"（PID {recorded}）"
        print(f"  {name:<6} {'在跑' if up else '没跑':<4} {health}{note}")
    return 0


def cmd_stop(args) -> int:
    state = load_state()
    killed = 0
    failed = False
    for name in pick(args):
        pid = state.get(name)
        if pid and pid_running(int(pid)):
            result = subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
            if result.returncode != 0 and pid_running(int(pid)):
                print(f"  {name:<6} 停止失败，保留 PID {pid}")
                failed = True
                continue
            print(f"  {name:<6} 已停 PID {pid}")
            killed += 1
        state.pop(name, None)
    save_state(state)
    if args.all:
        result = subprocess.run(
            ["taskkill", "/IM", "llama-server.exe", "/F"],
            capture_output=True,
            text=True,
            errors="replace",
        )
        print(f"  --all：{result.stdout.strip() or result.stderr.strip()}")
        killed += 1
    if not killed:
        print("  没有本脚本起过的服务在跑")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="本地模型服务启停（脱离 agent 进程树）。")
    parser.add_argument("action", choices=("start", "stop", "status"))
    parser.add_argument("--wait", type=int, default=90, help="启动后等多久就绪")
    parser.add_argument(
        "--only",
        action="append",
        choices=tuple(SERVICES),
        help="只启停指定服务（可重复）；不给就是全部",
    )
    parser.add_argument("--all", action="store_true", help="stop 时按进程名停掉所有 llama-server")
    args = parser.parse_args()
    if args.all and (args.only or args.action != "stop"):
        parser.error("--all 仅用于 stop，且不能和 --only 同用")
    sys.exit({"start": cmd_start, "stop": cmd_stop, "status": cmd_status}[args.action](args))


if __name__ == "__main__":
    main()

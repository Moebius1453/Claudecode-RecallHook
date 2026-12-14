# Claudecode-RecallHook

中文 | [English](README.en.md)

面向 Claude Code 的本地 Markdown 记忆召回工具。通过 `UserPromptSubmit` hook 检索与当前输入相关的笔记，在发送给模型前按字符预算附加文件路径与简短描述，由 Claude 按需读取原文。系统支持带 YAML frontmatter 的中英文 Markdown 笔记、触发词与字符 n-gram 及多向量混合检索（描述向量与正文 `##` 小节向量经 RRF 融合，并结合当前工作目录加权）、嵌入服务离线时的 TF-IDF 降级、记忆档位管理，以及可选的会话记录采集与候选卡筛选流程。

## 运行环境与模型

基础索引与关键词检索仅需 Python 3.11 或更新版本（依赖标准库 `tomllib`，不支持 Python 3.10）及 `requirements.txt` 中的依赖。向量检索和候选卡筛选依赖本地模型服务，`llama.cpp` 与模型文件需自行准备。

| 用途 | 推荐模型（GGUF） | 维度 / 规模 | 运行位置 | 说明 |
|---|---|---|---|---|
| 向量嵌入（主力） | `Qwen3-Embedding-0.6B-Q8_0.gguf` | 1024 维 / 0.6B | CPU（端口 `8765`） | 语义理解与口语泛化更强，约占 600-850 MB 内存 |
| 向量嵌入（轻量备选） | `bge-base-zh-v1.5` 或 `bge-small-zh-v1.5` | 768 / 512 维 | CPU（端口 `8765`） | 内存占用更低，延迟约 15-30 ms |
| 候选卡筛选与触发词（可选） | `Qwen3-8B-IQ4_XS.gguf` | 8B | GPU（端口 `8080`） | 仅在运行 `screen.py` 或 `gen_triggers.py` 时按需启动 |

说明：
- `[embed].dim` 必须与实际嵌入模型维度一致（1024 / 768 / 512）。
- 嵌入服务不可用时，索引与检索会自动降级使用触发词、n-gram、FTS 与 TF-IDF。
- `src/services.py` 面向 Windows 后台进程管理，内置了默认路径与固定端口（`8765` 嵌入、`8766` 重排、`8080` 生成）。其他平台或使用自定义路径时，可自行启动 OpenAI 兼容的 `llama-server`（或使用 `src/embed_serve_onnx.py`），再在 `config.toml` 中填写对应 endpoint。

## 快速开始

可以先只接入已有 Markdown 笔记的索引与检索，暂不启用会话采集和模型筛选。

1. 在仓库根目录将 `config.example.toml` 复制为 `config.toml`（若已有配置文件请先备份）。
2. 修改 `config.toml` 中 `[[corpus]]` 的 `path` 为你的记忆目录，并确认 `[db].path`。
   - 注意：`[db].path` 相对于仓库根目录解析，而 `[[corpus]].path` 直接交给文件系统解析。由于 Claude Code hook 会在当前工作项目目录下执行，启用 hook 前应将 `[[corpus]].path` 改为绝对路径；示例中的相对路径 `"memory"` 仅适用于从本仓库根目录运行命令。
3. 在仓库根目录执行以下命令完成建库、索引与测试查询：

```powershell
python -m pip install -r ./requirements.txt
python ./src/init_db.py
python ./src/index_docs.py
python ./src/memctl.py status
python ./src/memctl.py query 示例项目
python ./src/hook_inject.py --prompt "示例项目如何部署" --no-log --raw --verbose
```

使用说明：
- 最后一条命令不会写入注入日志，用于预览注入输出；它不代表 Claude Code 已实际接入 hook。
- `memctl.py` 打开数据库时会检查并确保 schema 完整，并非严格只读探针。
- `index_docs.py --dry-run` 会跳过写库步骤，因此摘要中的新增与更新计数会保持为 0。
- 更换嵌入模型或后端后，需同步修改 `config.toml` 的 `[embed]` 配置，并执行 `python ./src/index_docs.py --prune --reembed` 重建向量。

笔记建议包含清晰的 `description` 与少量具体触发词，例如：

```markdown
---
name: example-project
description: 示例项目的部署约束与操作入口
metadata:
  type: project
triggers: [示例项目]
---

这里记录需要跨会话保留的事实、约束与原因。
```

`metadata.type` 支持 `user`、`feedback`、`project`、`reference`（也可直接使用 `kind`：`rule`、`profile`、`project`、`know-how`）。新文件默认进入 `warm` 档；建库时会同时提取 `description` 与正文按 `##` 小节切分的片段（每段上限 300 字符）用于向量检索。

## 配置 Hook

将下列配置中的 Python 与脚本路径替换为本机绝对路径，合并到目标工作项目的 `.claude/settings.local.json` 中（无需在本仓库目录下启动 Claude Code）：

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"C:/Python312/python.exe\" \"D:/Projects/Claudecode-RecallHook/src/hook_inject.py\"",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

配置注意事项：
- 请合并到现有配置中，不要覆盖其他 hook；不要开启 `async`，因为注入内容需要附加到当前轮输入。
- `hook_inject.py` 遇到异常时会静默退出（退出码为 0），不会阻塞用户输入；排查问题时可临时在命令末尾加 `--verbose` 查看 stderr 输出，或查看 `logs/hook_events.jsonl`。
- 若使用 CC Switch 等配置切换工具，它们可能会按配置档案重写用户级 `~/.claude/settings.json`。建议将 hook 放在项目级 `.claude/settings.local.json`，或通过切换工具统一管理用户级配置，并避免在多个作用域重复注册同一 hook。

## 可选本地模型与档位维护

Windows 下可通过服务脚本管理本地 `llama-server` 进程（支持 `--only` 筛选单个服务，或用 `stop --all` 停止所有 `llama-server.exe`）：

```powershell
python ./src/services.py start --only embed
python ./src/services.py status
python ./src/services.py stop --only embed
```

日常检索不需要常驻生成模型；仅在使用 `capture.py` 采集会话后运行 `screen.py`（按会话边界切分并输出四字段 JSON 候选卡）或 `gen_triggers.py` 生成触发词时，才需要开启生成模型服务（`8080` 端口，需支持 JSON schema 约束输出）。

记忆档位说明：

| 档位 | 行为 |
|---|---|
| `always` | 由 `tier.py` 同步写入 `MEMORY.md` 的受管区块，不经 hook 逐轮注入 |
| `warm` | 按相关性检索并按预算注入指针 |
| `resting` | 仅保留有限的触发词召回入口 |
| `archived` | 不参与自动注入 |

注入预算与限频参数保存在数据库的 `meta` 表中（可通过 `memctl.py meta` 查看或调整）。默认每次 hook 最多注入 5 条指针、每行上限 60 字符、总预算 345 字符（包含语料根路径表头），并带有按会话的去重窗口与按置信度分档的最小注入间隔。

`capture.py`、`screen.py`、`gen_triggers.py` 会写入数据库，`tier.py` 在存在 `label = "memory"` 的语料配置时还会更新对应 `MEMORY.md` 的受管区块。数据库除保存缓存外还记录手工触发词、档位、候选队列与审计状态，批量操作前请先备份（仓库提供 `src/backup.py` 用于快照备份）。

## 仓库结构与许可

```text
Claudecode-RecallHook/
  README.md
  README.en.md
  LICENSE
  config.example.toml
  requirements.txt
  src/
  scripts/
  tests/
```

- `src/`：命令行入口脚本、`schema.sql` 与 `memlib/` 核心模块。
- `scripts/`：辅助统计脚本（`card-distribution.py` 查看候选卡分布，`hook-stats.py` 统计注入日志与采纳率）。
- `tests/`：离线单元测试，不依赖真实记忆文件或模型服务。
- 运行产生的 `data/`、`models/`、`logs/` 及本机 `config.toml` 默认由 Git 忽略。

本仓库基于 Apache 2.0 协议开源，详见 [LICENSE](LICENSE)。第三方模型与运行时遵循各自许可证。

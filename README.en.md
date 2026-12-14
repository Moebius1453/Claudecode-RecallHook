# Claudecode-RecallHook

[中文](README.md) | English

A local Markdown memory retrieval tool for Claude Code. A `UserPromptSubmit` hook searches notes relevant to the current prompt and injects budgeted file pointers with short descriptions so Claude can read the full source files on demand. It supports YAML-frontmatter Markdown notes (Chinese and English), multi-route retrieval (triggers, character n-grams, and multi-vector search over descriptions plus `##` section chunks, fused with RRF and weighted by working directory), TF-IDF fallback when embeddings are offline, memory tiers, and optional transcript capture and candidate screening.

## Requirements and Models

Basic indexing and keyword retrieval require Python 3.11 or later (the code uses `tomllib`, so Python 3.10 is not supported) and the packages in `requirements.txt`. Vector retrieval and candidate screening require local model servers; `llama.cpp` and model files are not bundled with this repository.

| Role | Recommended Model (GGUF) | Dim / Size | Device | Notes |
|---|---|---|---|---|
| Embedding (Primary) | `Qwen3-Embedding-0.6B-Q8_0.gguf` | 1024-dim / 0.6B | CPU (port `8765`) | Stronger semantic and colloquial recall, ~600-850 MB RAM |
| Embedding (Lightweight) | `bge-base-zh-v1.5` or `bge-small-zh-v1.5` | 768 / 512-dim | CPU (port `8765`) | Lower memory usage, ~15-30 ms latency |
| Screening & Triggers (Optional) | `Qwen3-8B-IQ4_XS.gguf` | 8B | GPU (port `8080`) | Started on demand only for `screen.py` or `gen_triggers.py` |

Notes:
- `[embed].dim` in `config.toml` must match the active embedding model dimension (1024 / 768 / 512).
- When the embedding endpoint is unavailable, indexing and retrieval fall back to triggers, n-grams, FTS, and TF-IDF.
- `src/services.py` targets Windows background process management using preset paths and fixed ports (`8765` for embed, `8766` for rerank, `8080` for qwen). On other platforms or with custom paths, start any OpenAI-compatible `llama-server` (or `src/embed_serve_onnx.py`) independently and point `config.toml` endpoints to it.

## Quick Start

You can start by indexing and retrieving existing Markdown notes without enabling transcript capture or LLM screening.

1. Copy `config.example.toml` to `config.toml` at the repository root (back up any existing `config.toml` first).
2. Set `path` under `[[corpus]]` to your notes directory and verify `[db].path`.
   - Note: `[db].path` is resolved relative to the repository root, whereas `[[corpus]].path` is passed directly to the filesystem. Because Claude Code runs hooks from the active project's working directory, set `[[corpus]].path` to an absolute path before enabling the hook; the example `"memory"` path works only when running commands from the repository root.
3. Run the following commands from the repository root:

```powershell
python -m pip install -r ./requirements.txt
python ./src/init_db.py
python ./src/index_docs.py
python ./src/memctl.py status
python ./src/memctl.py query example-project
python ./src/hook_inject.py --prompt "how to deploy example-project" --no-log --raw --verbose
```

Usage notes:
- The last command previews output without writing injection logs; it does not verify live Claude Code hook execution.
- `memctl.py` ensures the database schema when opening the database, so it is not a strict read-only probe.
- `index_docs.py --dry-run` skips database writes, so `added` and `updated` remain `0` in its summary.
- After switching embedding models or backends, update `[embed]` in `config.toml` and run `python ./src/index_docs.py --prune --reembed`.

Give each note a clear `description` and a few specific triggers:

```markdown
---
name: example-project
description: Deployment constraints and entry points for example-project
metadata:
  type: project
triggers: [example-project]
---

Record facts, constraints, and rationale to preserve across sessions.
```

`metadata.type` supports `user`, `feedback`, `project`, and `reference` (or `kind` directly: `rule`, `profile`, `project`, `know-how`). New notes start in the `warm` tier. Vector indexing embeds both `description` and `##` section chunks (up to 300 characters per chunk).

## Hook Configuration

Replace the Python and script paths below with absolute paths on your machine and merge the configuration into `.claude/settings.local.json` in the project where you run Claude Code:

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

Configuration notes:
- Merge into existing settings instead of overwriting other hooks, and do not enable `async` (context must be attached to the current turn).
- On error, `hook_inject.py` exits silently with code 0 so user input is never blocked. Append `--verbose` temporarily to inspect diagnostics on stderr, or inspect `logs/hook_events.jsonl`.
- Profile switchers such as CC Switch may overwrite user-level `~/.claude/settings.json`. Prefer project-level `.claude/settings.local.json` or manage user-level hooks inside the switcher, and avoid registering the same hook across multiple scopes.

## Optional Local Models and Tier Maintenance

On Windows, `src/services.py` manages detached `llama-server` processes (use `--only` to target specific services, or `stop --all` to stop all `llama-server.exe` processes):

```powershell
python ./src/services.py start --only embed
python ./src/services.py status
python ./src/services.py stop --only embed
```

Routine retrieval does not require the generation model to stay running. Port `8080` is only needed when running `screen.py` (which respects session boundaries and requires JSON schema `response_format` support) or `gen_triggers.py` after `capture.py`.

Memory tiers:

| Tier | Behavior |
|---|---|
| `always` | Synced into the managed block of `MEMORY.md` by `tier.py`; bypasses per-turn hook injection |
| `warm` | Retrieved by relevance within the injection budget |
| `resting` | Retained with limited trigger-based retrieval |
| `archived` | Excluded from automatic injection |

Injection budgets and rate limits are stored in the database `meta` table (viewable/editable via `memctl.py meta`). By default, each hook call injects at most 5 lines, 60 characters per line, and 345 characters total (including the corpus root header), with per-session deduplication and confidence-based rate limiting.

`capture.py`, `screen.py`, and `gen_triggers.py` write to the database, and `tier.py` updates the managed block of `MEMORY.md` when a corpus entry has `label = "memory"`. In addition to cached indices, the database holds manual triggers, tiers, candidate queues, and audit logs. Back up both your notes and `data/mem.db` before bulk operations (`src/backup.py` is included for snapshots).

## Repository Structure and License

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

- `src/`: CLI entry points, `schema.sql`, and the `memlib/` core modules.
- `scripts/`: Utility scripts (`card-distribution.py` for candidate card stats, `hook-stats.py` for injection hit/adoption stats).
- `tests/`: Offline unit tests requiring no personal memory files or model services.
- Runtime directories (`data/`, `models/`, `logs/`) and local `config.toml` are ignored by Git.

Licensed under the Apache License 2.0. See [LICENSE](LICENSE). Third-party models and runtimes are subject to their own licenses.

"""唯一 SQL 边界（I1）。其他模块一律不写 SQL。"""

import sqlite3

from .text import keyword_reject_reason, normalize_keyword

FILE_COLUMNS = (
    "id, path, name, kind, status, tier, description, desc_vector, content_hash, "
    "pinned, last_injected_at, inject_count, verified_at, inject_mode, est_tokens, "
    "body_frozen, missing_since"
)
TIER_RANK = {"always": 0, "warm": 1, "resting": 2, "archived": 3}

# 01-architecture.md §2：沉档（resting）是"仅触发词精确命中"的救生索，向量/模糊不召回。
#
# **`always` 刻意不在里面**（08 §40）。它走 `MEMORY.md` 文件本体，每会话必在 ——
# 04 §6 原话就是"再注入一条指针是纯浪费"。而 `render.pick()` 给 always 的预算
# 本来就是 0，所以放它进检索**只会造成两个后果，没一个有用**：
#   1. `Result.confidence()` 拿它算档 —— 实测「那个会话太长了」候选只有
#      `long-session-degradation`（always）一条，报 `high`，然后 pick() 把它丢掉，
#      **注入 0 行**。虚报的置信度会让 `inject_gap_high_min`（15 分钟）放宽后续注入。
#   2. 它在 RRF 里占一个名次（`TIER_RANK` 里 always=0，排最前）。
TRIGGER_TIERS = ("warm", "resting")
FUZZY_TIERS = ("warm",)


def _tier_clause(column: str, tiers: tuple[str, ...]) -> str:
    return f"{column} IN (" + ",".join(f"'{tier}'" for tier in tiers) + ")"


DEFAULT_META = {
    "warm_demotion_days": "90",
    "resting_demotion_days": "180",
    "promotion_window_days": "30",
    "promotion_min_injections": "5",
    "always_cap": "15",
    # always 区块住在 MEMORY.md 里，每会话只花一次钱（不像 hook 每轮都花），
    # 所以行可以比 injection_max_line_chars 长，跟 MEMORY.md 手写索引的体量看齐。
    "always_line_chars": "120",
    "dedup_window_hours": "6",
    "injection_max_lines": "5",
    "injection_max_line_chars": "40",
    "injection_max_chars": "120",
    "discard_retention_days": "30",
    # 只在 meta 表没有这一行时才用（正常路径永远有）。
    # 实测 2026-09-16：0.50 设在**噪声底噪以下** —— 这份语料里余弦中位就是 0.587，
    # 阈值低于中位数 = 对任何输入都返回候选（82.8% 的发言都能"召回"到东西）。
    "vector_threshold": "0.70",
    # 注入限频：按置信度分档的**最小间隔（分钟）**。**所有档都限** ——
    # 用户 2026-09-16 裁定「都得限制频率」，高置信只是更宽松，不是不限。
    # 动机：实测 87% 的发言都会注入、其中 37% 证据薄弱 —— 频次本身就是噪声。
    "inject_gap_high_min": "1",
    "inject_gap_medium_min": "30",
    "inject_gap_low_min": "120",
}


def row_to_dict(row: sqlite3.Row | tuple, columns: str = FILE_COLUMNS) -> dict:
    return dict(zip([name.strip() for name in columns.split(",")], row))


def qualified(alias: str = "f", columns: str = FILE_COLUMNS) -> str:
    """带表别名的列清单。JOIN 时必须用 —— files 和 files_fts 都有 name/description。"""
    return ", ".join(f"{alias}.{name.strip()}" for name in columns.split(","))


def get_meta(connection: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row is not None:
        return row[0]
    return DEFAULT_META.get(key, default)


def set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


# ---------- files ----------


def find_file_id(connection: sqlite3.Connection, path: str) -> int | None:
    row = connection.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()
    return row[0] if row else None


def find_file_by_name(connection: sqlite3.Connection, name: str) -> dict | None:
    row = connection.execute(
        f"SELECT {FILE_COLUMNS} FROM files WHERE name=? ORDER BY id LIMIT 1", (name,)
    ).fetchone()
    return row_to_dict(row) if row else None


def upsert_doc(
    connection: sqlite3.Connection,
    *,
    path: str,
    name: str,
    description: str,
    kind: str,
    status: str,
    verified_at: str | None,
    content_hash: str,
    initial_tier: str = "warm",
) -> tuple[int, bool, bool]:
    """返回 (file_id, 是否新建, 正文是否变化)。tier 只在新建时给初值，之后归 tier.py 管。

    `initial_tier` 由 08 §6 的 kind 映射给出。**已存在的行不改 tier** ——
    那是 tier.py 的地盘，索引乱动会把 pin 和自动升降级一起抹掉。
    """
    row = connection.execute("SELECT id, content_hash FROM files WHERE path=?", (path,)).fetchone()
    if row is None:
        cursor = connection.execute(
            "INSERT INTO files(path, name, description, kind, status, verified_at, "
            "content_hash, tier) VALUES(?,?,?,?,?,?,?,?)",
            (path, name, description, kind, status, verified_at, content_hash, initial_tier),
        )
        return int(cursor.lastrowid), True, True

    file_id, old_hash = int(row[0]), row[1]
    changed = old_hash != content_hash
    if changed:
        # 02-schema.md：全文 hash 变了就重嵌 → 清空向量，交给嵌入阶段
        connection.execute(
            "UPDATE files SET name=?, description=?, kind=?, status=?, verified_at=?, "
            "content_hash=?, desc_vector=NULL, missing_since=NULL WHERE id=?",
            (name, description, kind, status, verified_at, content_hash, file_id),
        )
    else:
        connection.execute(
            "UPDATE files SET missing_since=NULL WHERE id=? AND missing_since IS NOT NULL",
            (file_id,),
        )
    return file_id, False, changed


def mark_missing(connection: sqlite3.Connection, seen_paths: set[str]) -> int:
    """把不在 seen_paths 里的行标记 missing_since。只标记，不删行（I6）。"""
    rows = connection.execute("SELECT id, path FROM files WHERE missing_since IS NULL").fetchall()
    missing = [(int(row[0]),) for row in rows if row[1] not in seen_paths]
    if missing:
        connection.executemany("UPDATE files SET missing_since=datetime('now') WHERE id=?", missing)
    return len(missing)


def list_files(
    connection: sqlite3.Connection,
    *,
    tier: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    missing_only: bool = False,
    limit: int = 0,
) -> list[dict]:
    clauses, params = [], []
    if tier:
        clauses.append("tier=?")
        params.append(tier)
    if kind:
        clauses.append("kind=?")
        params.append(kind)
    if status:
        clauses.append("status=?")
        params.append(status)
    if missing_only:
        clauses.append("missing_since IS NOT NULL")
    sql = f"SELECT {FILE_COLUMNS} FROM files"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY tier, path"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return [row_to_dict(row) for row in connection.execute(sql, params)]


def set_tier(
    connection: sqlite3.Connection, file_id: int, new_tier: str, reason: str, actor: str = "user"
) -> str | None:
    row = connection.execute("SELECT tier FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None:
        return None
    old_tier = row[0]
    if old_tier == new_tier:
        return old_tier
    connection.execute("UPDATE files SET tier=? WHERE id=?", (new_tier, file_id))
    connection.execute(
        "INSERT INTO tier_events(file_id, old_tier, new_tier, reason, actor) VALUES(?,?,?,?,?)",
        (file_id, old_tier, new_tier, reason, actor),
    )
    return old_tier


# ---------- tier 维护（tier.py 用） ----------


def always_rows(connection: sqlite3.Connection) -> list[dict]:
    """当前 always 档、且还在盘上的文件。missing 的不进 MEMORY.md。"""
    return [
        row_to_dict(row)
        for row in connection.execute(
            f"SELECT {FILE_COLUMNS} FROM files "
            "WHERE tier='always' AND missing_since IS NULL ORDER BY path"
        )
    ]


def rows_without_tier_events(connection: sqlite3.Connection) -> list[dict]:
    """从未被 tier 系统动过的行。

    初值回填**只碰这些**：已经有 tier_events 的行是被自动规则或人工决策过的，
    拿 kind 映射去覆盖会把那些决策连同审计一起抹掉。
    """
    return [
        row_to_dict(row)
        for row in connection.execute(
            f"SELECT {FILE_COLUMNS} FROM files "
            "WHERE missing_since IS NULL "
            "AND id NOT IN (SELECT file_id FROM tier_events) "
            "ORDER BY path"
        )
    ]


def tier_event_counts(connection: sqlite3.Connection) -> int:
    return int(connection.execute("SELECT COUNT(*) FROM tier_events").fetchone()[0])


def refresh_injection_stats(connection: sqlite3.Connection, window_days: int) -> int:
    """从 injection_log 重算 `files.inject_count`（滚动窗口）与 `last_injected_at`。

    **这是 tier 规则的唯一证据来源**（01 §2）—— 不先重算，升降级就没得判。

    注意时间口径：`injection_log.ts` 的默认值是 `datetime('now')`（**UTC**），
    这里也用 `datetime('now', ...)`，两边一致。而 `tier_events.ts` 用的是
    `localtime` —— 那个不一致先记着，不影响本函数的比较。
    """
    modifier = f"-{int(window_days)} days"
    connection.execute(
        "SELECT COUNT(*) FROM files WHERE inject_count > 0 OR last_injected_at IS NOT NULL"
    ).fetchone()[0]
    connection.execute(
        "UPDATE files SET "
        "inject_count = (SELECT COUNT(*) FROM injection_log i "
        "                WHERE i.file_id = files.id AND i.ts > datetime('now', ?)), "
        "last_injected_at = (SELECT MAX(i.ts) FROM injection_log i "
        "                    WHERE i.file_id = files.id)",
        (modifier,),
    )
    after = connection.execute(
        "SELECT COUNT(*) FROM files WHERE inject_count > 0 OR last_injected_at IS NOT NULL"
    ).fetchone()[0]
    return after


def files_for_tier_review(connection: sqlite3.Connection) -> list[dict]:
    """参与升降级评审的行。缺文件的（missing_since）不参评 —— 路径都不在了，
    给它升降级没有意义。"""
    return [
        row_to_dict(row)
        for row in connection.execute(
            f"SELECT {FILE_COLUMNS} FROM files WHERE missing_since IS NULL ORDER BY path"
        )
    ]


def set_pinned(connection: sqlite3.Connection, file_id: int, pinned: bool) -> bool:
    """手动锁档开关（01 §2 的"撤销口"）。返回是否真的改了。"""
    cursor = connection.execute(
        "UPDATE files SET pinned=? WHERE id=? AND pinned<>?",
        (1 if pinned else 0, file_id, 1 if pinned else 0),
    )
    return bool(cursor.rowcount)


def log_tier_event(
    connection: sqlite3.Connection,
    file_id: int,
    old_tier: str,
    new_tier: str,
    reason: str,
    actor: str,
) -> None:
    """记一条档位审计。

    单独给 pin/unpin 用 —— 锁档**不改档位**，`set_tier` 见到 old==new 就早退、
    什么也不记。但"谁在什么时候锁了它"恰恰是最需要留痕的事（01 §2 的可审计）。
    所以这里允许 old == new：意思就是"档位没动，但状态变了"。
    """
    connection.execute(
        "INSERT INTO tier_events(file_id, old_tier, new_tier, reason, actor) VALUES(?,?,?,?,?)",
        (file_id, old_tier, new_tier, reason, actor),
    )


# ---------- triggers ----------


def replace_triggers(
    connection: sqlite3.Connection, file_id: int, keywords: list[str]
) -> list[str]:
    """用 frontmatter 覆盖该文件的触发词。**只动 source='frontmatter' 的行** ——
    memctl 手工加的（source='manual'）必须活下来，否则补触发词的活会被索引清空。"""
    accepted, rejected = [], []
    for keyword in keywords:
        reason = keyword_reject_reason(keyword)
        if reason:
            rejected.append(f"{keyword}（{reason}）")
        else:
            accepted.append(normalize_keyword(keyword))
    connection.execute("DELETE FROM triggers WHERE file_id=? AND source='frontmatter'", (file_id,))
    connection.executemany(
        "INSERT OR IGNORE INTO triggers(file_id, keyword, source) VALUES(?,?,'frontmatter')",
        [(file_id, keyword) for keyword in dict.fromkeys(accepted)],
    )
    return rejected


def add_triggers(
    connection: sqlite3.Connection, file_id: int, keywords: list[str]
) -> tuple[list[str], list[str]]:
    """手工加触发词。**能覆盖闸门的拒绝** —— 那是这个入口存在的意义。

    原来是 `INSERT OR IGNORE`，于是**手工加一个已被闸门拒掉的词根本加不上**：
    行还在（`status='rejected'`），冲突就忽略了，而调用方看到的只是"没新增"。
    实测 2026-09-17：`niri` 被查询侧具体度误判为泛化词（命中 3 条发言、
    凝聚度 0.30 —— 那 3 条一条问 Hyprland 区别、一条讲配置，彼此不像），
    想手工救回来，发现救不动。

    **一个例外：归档词（`归档：` 前缀）不能被手工复活。** 用户 2026-09-16 的
    裁定是"归档应该等同于删除"（§29）——手工加回来等于把那条裁定绕过去。
    要复活先 `memctl trigger-add` 不了，得先撤归档。
    """
    added, rejected = [], []
    # **封禁名单要单独查一次，不能只靠 ON CONFLICT。**
    # 归档是按 (file_id, keyword) 存行的，而"这个词是泛化词"是**全局判断** ——
    # 新文件身上没有那一行，冲突子句根本不触发，于是 `解析` 能加到一个全新的文件上。
    # 实测 2026-09-17 就是这么漏的。gate() 里也是独立查一次（gen_triggers），
    # 两处必须一致。
    retired = retired_keywords(connection)
    for keyword in keywords:
        reason = keyword_reject_reason(keyword)
        if reason:
            rejected.append(f"{keyword}（{reason}）")
            continue
        keyword = normalize_keyword(keyword)
        if keyword in retired:
            rejected.append(f"{keyword}（已归档，要复活先撤归档）")
            continue
        cursor = connection.execute(
            "INSERT INTO triggers(file_id, keyword, source, status, reason) "
            "VALUES(?,?,'manual','active',NULL) "
            "ON CONFLICT(file_id, keyword) DO UPDATE SET "
            "status='active', reason=NULL "
            "WHERE triggers.reason IS NULL OR triggers.reason NOT LIKE ?",
            (file_id, keyword, ARCHIVE_PREFIX + "%"),
        )
        if cursor.rowcount:
            added.append(keyword)
        else:
            rejected.append(f"{keyword}（已归档，要复活先撤归档）")
    return added, rejected


def remove_triggers(connection: sqlite3.Connection, file_id: int, keywords: list[str]) -> list[str]:
    removed = []
    for keyword in keywords:
        keyword = normalize_keyword(keyword)
        cursor = connection.execute(
            "DELETE FROM triggers WHERE file_id=? AND keyword=?", (file_id, keyword)
        )
        if cursor.rowcount:
            removed.append(keyword)
    return removed


def list_triggers(connection: sqlite3.Connection, file_id: int) -> list[str]:
    """只有 active 的才算数。"""
    return [
        row[0]
        for row in connection.execute(
            "SELECT keyword FROM triggers WHERE file_id=? AND status='active' ORDER BY keyword",
            (file_id,),
        )
    ]


def list_trigger_rows(connection: sqlite3.Connection, file_id: int) -> list[tuple[str, str, str]]:
    """返回 (keyword, source, status)。rejected 也一并给出，供复查。"""
    return [
        (row[0], row[1], row[2])
        for row in connection.execute(
            "SELECT keyword, source, status FROM triggers WHERE file_id=? "
            "ORDER BY status, source, keyword",
            (file_id,),
        )
    ]


def retire_qwen_triggers(connection: sqlite3.Connection, file_id: int, reason: str) -> int:
    """把该文件上一轮 qwen 生成的触发词全部作废（保留行，供复查）。

    没有这一步，反复生成会层层叠加，最终突破每文件上限。
    手工（manual）与 frontmatter 来源不受影响。
    """
    cursor = connection.execute(
        "UPDATE triggers SET status='rejected', reason=? "
        "WHERE file_id=? AND source='qwen' AND status='active'",
        (reason, file_id),
    )
    return cursor.rowcount


# 归档标记。**必须用前缀而不是加一个 status 值** —— SQLite 改 CHECK 约束要重建表，
# 而"归档"和"被闸门拒掉"在语义上都是 rejected，区别只在**谁下的判断、要不要永久生效**。
ARCHIVE_PREFIX = "归档："


def retire_keyword(connection: sqlite3.Connection, keyword: str, reason: str) -> int:
    """把某个触发词**整个归档**（08 §29）。用户 2026-09-16 的裁定：

    > 这些触发词的归档应该等同于删除，这样就不至于反反复复扫出来了。

    所以归档做三件事，缺一不可：
      1. `status='rejected'` —— `search_triggers` 只扫 active，等于**不被检索**；
      2. `reason` 带 `归档：` 前缀 —— `retired_keywords()` 靠它认出永久封禁名单；
      3. **不删行** —— 哪个文件曾经拿它当触发词、为什么归档，都还查得到。
         `memctl retired` 是那个"可回溯可维护"的地方。

    更新的是**所有**带这个词的行（不限文件）：泛化词的毛病是跨文件的，
    在 a 文件身上归档了、b 文件又放行，等于没归档。

    返回被影响的行数。
    """
    cursor = connection.execute(
        "UPDATE triggers SET status='rejected', reason=? WHERE keyword=?",
        (ARCHIVE_PREFIX + reason, keyword),
    )
    return cursor.rowcount


def retired_keywords(connection: sqlite3.Connection) -> set[str]:
    """永久封禁的触发词。**只认显式归档的**，不认闸门拒掉的。

    闸门拒绝有两类，不能混进来：
      - **内容类**（"无区分度的通用词"/"撞车"/"不属于本文件"）：这些是对的，
        但它们每轮都会被重新判一次，且结果稳定，不需要冻进来；
      - **名额/顺序类**（"名额已满"/"被更短的 X 覆盖"）：**它们依赖本轮上下文**，
        这轮因为超额被挤掉，下轮完全可能是对的词。冻进去就等于永久误杀。

    归档是**显式动作**，所以只认前缀，不猜。
    """
    rows = connection.execute(
        "SELECT DISTINCT keyword FROM triggers WHERE reason LIKE ?",
        (ARCHIVE_PREFIX + "%",),
    ).fetchall()
    return {row[0] for row in rows}


def retired_rows(connection: sqlite3.Connection) -> list[dict]:
    """归档明细，给 `memctl retired` 用。带上是哪个文件、什么时候。"""
    return [
        {"keyword": row[0], "file": row[1], "reason": (row[2] or "")[len(ARCHIVE_PREFIX) :]}
        for row in connection.execute(
            "SELECT t.keyword, f.name, t.reason FROM triggers t "
            "JOIN files f ON f.id=t.file_id "
            "WHERE t.reason LIKE ? ORDER BY t.keyword, f.name",
            (ARCHIVE_PREFIX + "%",),
        )
    ]


def hidden_files(connection: sqlite3.Connection) -> list[dict]:
    """**检索看不到（或半看不见）的记忆**——归档、沉档、缺失（08 §36）。

    用户 2026-09-17 的裁定：

    > 归档记忆不应该出现在检索内，除非保留一个缓存清单、并且用户明确指明再掏出来。
    > 但是那种情况你直接就能理解，不需要注入。**最多得留个清单，别你我全忘记了。**

    所以归档**留在检索之外**（这是对的，归档就该安静），但**必须留一张清单** ——
    "没人记得它存在"比"检索不到"危险得多：用户问起时我会答"没有相关记忆"。

    三类的可见度不同：

    | tier | 触发词路 | 向量路 | 说明 |
    |---|---|---|---|
    | `always` / `warm` | ✅ | ✅ | 正常 |
    | `resting`（沉档） | ✅ | ❌ | **半看不见** —— `FUZZY_TIERS` 只含 warm |
    | `archived` | ❌ | ❌ | 检索完全看不到 |
    | `missing_since` 非空 | ❌ | ❌ | 文件被删了，行还在 |

    用户明确点名时怎么办：**直接按 path 读那个 md**（用户原话"那种情况你直接就能理解，
    不需要注入"）—— 不需要把它放回检索。清单的作用是**让双方都记得它存在**，
    不是让它重新参与召回。
    """
    return [
        dict(zip(("name", "tier", "kind", "description", "path", "missing_since"), row))
        for row in connection.execute(
            "SELECT name, tier, kind, description, path, missing_since FROM files "
            "WHERE tier IN ('resting','archived') OR missing_since IS NOT NULL "
            "ORDER BY tier, name"
        )
    ]


def unretire_keyword(connection: sqlite3.Connection, keyword: str) -> int:
    """撤归档：把 `归档：` 前缀的行**恢复成 active**（08 §39）。

    **这个口子必须有。** §29 定的是"归档等同于删除" —— 而删除类操作在这套东西里
    一贯是可逆的（`preserve-refuted-conclusions`：被推翻的结论保留原文；
    `discard` 保留 30 天可抽查）。归档却一度**没有撤销口**，
    于是 `add_triggers` 里那句"要复活先撤归档"是句空话。

    实测 2026-09-17 撞上：审计工具把 `会话`/`led` 判成泛化词、归档之后，
    检索基线从 15/18 掉到 **13/18** —— 它们**正在承担真实查询**
    （"长会话是不是会变笨" / "姿态检测的 led 灯"）。没有撤销口就只能裸写 SQL。

    恢复成 `active`，`reason` 里留下归档原因备查（不删）。
    """
    cursor = connection.execute(
        "UPDATE triggers SET status='active', "
        "reason='[已撤归档] ' || coalesce(reason,'') "
        "WHERE keyword=? AND reason LIKE ? AND status='rejected'",
        (keyword, ARCHIVE_PREFIX + "%"),
    )
    return cursor.rowcount


def set_card_status(connection: sqlite3.Connection, card_ids: list[int], status: str) -> int:
    """排水时标记卡片处理结果（08 §36）。

    三个合法值，含义见 `pending_cards` 的表格。**不做级联** —— 同簇的成员卡
    由调用方自己列出来，因为"这一簇算不算一件事"是判断题，不是规则能定的。

    给 `memctl card-status` 用。以前模板让人手写 `UPDATE candidate_cards ...`，
    而现在有个模块级的规矩是"其他模块一律不写 SQL"（I1），
    让 AI 在排水会话里裸写 SQL 既不合规也容易打错 id。
    """
    if status not in ("reviewed", "written", "discarded"):
        raise ValueError(f"不认识的卡片状态：{status!r}")
    if not card_ids:
        return 0
    marks = ",".join("?" for _ in card_ids)
    cursor = connection.execute(
        f"UPDATE candidate_cards SET status=? WHERE id IN ({marks})",
        (status, *card_ids),
    )
    return cursor.rowcount


def card_turns(connection: sqlite3.Connection, card_id: int) -> list[dict]:
    """某张卡挂靠的轮次（08 §30）。

    挂靠关系是 `screen.py` 造卡时由 `mark_turns_screened` 建立的，
    所以**支撑原文一直在库里**，回填 snippet 不需要碰 jsonl。
    """
    return [
        dict(zip(("id", "session_id", "role", "ts", "text"), row))
        for row in connection.execute(
            "SELECT id, session_id, role, ts, text FROM turns WHERE card_id=? ORDER BY id",
            (card_id,),
        )
    ]


def cards_all(connection: sqlite3.Connection) -> list[dict]:
    return [
        dict(zip(("id", "topic", "classification", "snippet"), row))
        for row in connection.execute(
            "SELECT id, topic, classification, snippet FROM candidate_cards ORDER BY id"
        )
    ]


def set_card_snippet(connection: sqlite3.Connection, card_id: int, snippet: str | None) -> None:
    connection.execute("UPDATE candidate_cards SET snippet=? WHERE id=?", (snippet, card_id))


def upsert_trigger(
    connection: sqlite3.Connection,
    file_id: int,
    keyword: str,
    source: str,
    status: str,
    reason: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO triggers(file_id, keyword, source, status, reason) "
        "VALUES(?,?,?,?,?) "
        "ON CONFLICT(file_id, keyword) DO UPDATE SET "
        "status=excluded.status, reason=excluded.reason "
        "WHERE triggers.source=excluded.source",
        (file_id, keyword, source, status, reason),
    )


def trigger_counts(connection: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in connection.execute(
        "SELECT source, status, COUNT(*) FROM triggers GROUP BY source, status"
    ):
        counts[f"{row[0]}/{row[1]}"] = int(row[2])
    return counts


def rejected_triggers(
    connection: sqlite3.Connection, limit: int = 40
) -> list[tuple[str, str, str]]:
    return [
        (row[0], row[1], row[2] or "")
        for row in connection.execute(
            "SELECT f.name, t.keyword, t.reason FROM triggers t JOIN files f ON f.id=t.file_id "
            "WHERE t.status='rejected' ORDER BY f.name, t.keyword LIMIT ?",
            (limit,),
        )
    ]


def files_without_triggers(connection: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in connection.execute(
            "SELECT f.name FROM files f LEFT JOIN triggers t "
            "ON t.file_id=f.id AND t.status='active' "
            "WHERE t.keyword IS NULL AND f.missing_since IS NULL ORDER BY f.name"
        )
    ]


# ---------- see_also ----------


def replace_see_also(connection: sqlite3.Connection, file_id: int, names: list[str]) -> list[str]:
    """按 name 解析成 file_id。解析不到的返回给调用方告警，不静默丢。"""
    connection.execute("DELETE FROM see_also WHERE from_file_id=?", (file_id,))
    unresolved = []
    for name in dict.fromkeys(names):
        row = connection.execute("SELECT id FROM files WHERE name=?", (name,)).fetchone()
        if row is None:
            unresolved.append(name)
            continue
        connection.execute(
            "INSERT OR IGNORE INTO see_also(from_file_id, to_file_id) VALUES(?,?)",
            (file_id, int(row[0])),
        )
    return unresolved


# ---------- 检索 ----------


def search_triggers(connection: sqlite3.Connection, normalized_prompt: str) -> list[dict]:
    """I/§3②：子串命中，跳过 archived 与 rejected。见 08 §5-D1（不用 FTS 的理由）。

    一并带回 `utterances` / `cohesion`（查询侧具体度，08 §28）：它们是触发词行上
    的列，跟着这次查询免费回来 —— 排序和置信度分档都要用，但不额外查一次库。

    **这里的 ORDER BY 不再决定赢家。** 原来 `ORDER BY f.tier, f.path` 意味着多个
    触发词同时命中时，胜出的是字母序靠前的那个：查"铁堡号战列舰NBT解析"，
    `astrbot-timetable-plugin`（撞 `解析`）排在 `minecraft-modpack-journey`
    （命中 `铁堡`）前面。排序现在由 retrieve.strategy_trigger 按具体度做。
    """
    rows = connection.execute(
        f"SELECT {qualified()}, t.keyword, t.utterances, t.cohesion "
        f"FROM triggers t JOIN files f ON f.id=t.file_id "
        f"WHERE {_tier_clause('f.tier', TRIGGER_TIERS)} AND f.missing_since IS NULL "
        "AND t.status='active' AND instr(?, t.keyword) > 0 "
        "ORDER BY f.tier, f.path",
        (normalized_prompt,),
    ).fetchall()
    width = len(FILE_COLUMNS.split(","))
    results = []
    for row in rows:
        item = row_to_dict(row[:width])
        item["keyword"] = row[width]
        item["utterances"] = row[width + 1]
        item["cohesion"] = row[width + 2]
        results.append(item)
    return results


def search_fts(
    connection: sqlite3.Connection, match_query: str, limit: int = 20
) -> list[tuple[dict, float]]:
    if not match_query:
        return []
    rows = connection.execute(
        f"SELECT {qualified()}, bm25(files_fts) AS rank FROM files_fts "
        "JOIN files f ON f.id = files_fts.rowid "
        f"WHERE files_fts MATCH ? AND {_tier_clause('f.tier', FUZZY_TIERS)} "
        "AND f.missing_since IS NULL "
        "ORDER BY rank, f.path LIMIT ?",
        (match_query, limit),
    ).fetchall()
    width = len(FILE_COLUMNS.split(","))
    return [(row_to_dict(row[:width]), -float(row[width])) for row in rows]


def retrievable_docs(connection: sqlite3.Connection) -> list[dict]:
    """参与模糊召回的行。只含 warm —— resting 是触发词专属救生索（01 §2）。"""
    rows = connection.execute(
        f"SELECT {FILE_COLUMNS} FROM files "
        f"WHERE {_tier_clause('tier', FUZZY_TIERS)} AND missing_since IS NULL ORDER BY id"
    ).fetchall()
    return [row_to_dict(row) for row in rows]


def vectors_for(connection: sqlite3.Connection, file_ids: list[int]) -> dict[int, bytes]:
    if not file_ids:
        return {}
    marks = ",".join("?" * len(file_ids))
    rows = connection.execute(
        f"SELECT id, desc_vector FROM files WHERE id IN ({marks}) AND desc_vector IS NOT NULL",
        list(file_ids),
    ).fetchall()
    return {int(row[0]): row[1] for row in rows}


def vector_rows(connection: sqlite3.Connection) -> list[tuple[dict, bytes]]:
    rows = connection.execute(
        f"SELECT {FILE_COLUMNS} FROM files WHERE desc_vector IS NOT NULL "
        f"AND {_tier_clause('tier', FUZZY_TIERS)} AND missing_since IS NULL ORDER BY id"
    ).fetchall()
    results = []
    by_id: dict[int, dict] = {}
    for row in rows:
        item = row_to_dict(row)
        blob = item.pop("desc_vector")
        by_id[int(item["id"])] = item
        results.append((item, blob))
    if by_id:
        extra = connection.execute(
            "SELECT file_id, vector FROM file_vectors ORDER BY id"
        ).fetchall()
        for file_id, blob in extra:
            item = by_id.get(int(file_id))
            if item is not None:
                results.append((item, blob))
    return results


def replace_file_vectors(
    connection: sqlite3.Connection, file_id: int, chunks: list[tuple[str, bytes]]
) -> None:
    connection.execute("DELETE FROM file_vectors WHERE file_id=?", (file_id,))
    if chunks:
        connection.executemany(
            "INSERT INTO file_vectors(file_id, chunk_kind, vector) VALUES(?,?,?)",
            [(file_id, kind, blob) for kind, blob in chunks],
        )


def embed_text(path: str, description: str | None) -> str:
    """真正送进嵌入模型的文本。索引与重嵌都走这里，保证两侧一致。

    实测（08-interface-plan.md §5-D6）：只用 description 是 8/13，"文件名 + description"
    是 9/13 且无关查询零误召回 —— 文件名本身就是强信号（watermarks-remover-install）。
    """
    from pathlib import Path

    stem = Path(path).stem.replace("-", " ")
    return f"{stem} {description or ''}".strip()


def rows_needing_vector(connection: sqlite3.Connection, limit: int = 0) -> list[tuple[int, str]]:
    sql = (
        "SELECT id, path, description FROM files WHERE desc_vector IS NULL "
        "AND description IS NOT NULL AND description <> '' ORDER BY id"
    )
    rows = connection.execute(sql).fetchall()
    results = [(int(r[0]), embed_text(r[1], r[2])) for r in rows]
    return results[:limit] if limit else results


def set_vector(connection: sqlite3.Connection, file_id: int, blob: bytes) -> None:
    connection.execute("UPDATE files SET desc_vector=? WHERE id=?", (blob, file_id))


def set_tfidf_vector(connection: sqlite3.Connection, file_id: int, blob: bytes) -> None:
    connection.execute("UPDATE files SET tfidf_vector=? WHERE id=?", (blob, file_id))


def tfidf_rows(connection: sqlite3.Connection) -> list[tuple[dict, bytes]]:
    """兜底向量池。与 vector_rows 同口径（只含 warm），只是换一列读。"""
    width = len(FILE_COLUMNS.split(","))
    rows = connection.execute(
        f"SELECT {FILE_COLUMNS}, tfidf_vector FROM files "
        f"WHERE tfidf_vector IS NOT NULL AND {_tier_clause('tier', FUZZY_TIERS)} "
        "AND missing_since IS NULL ORDER BY id"
    ).fetchall()
    results = []
    for row in rows:
        item = row_to_dict(row[:width])
        item["tfidf_vector"] = row[width]
        results.append((item, row[width]))
    return results


def all_embed_texts(connection: sqlite3.Connection) -> list[tuple[int, str]]:
    """全库参与检索的文本，供 TF-IDF 重建 IDF 用（不受 missing/archived 影响地取全量）。"""
    rows = connection.execute(
        "SELECT id, path, description FROM files WHERE missing_since IS NULL ORDER BY id"
    ).fetchall()
    return [(int(row[0]), embed_text(row[1], row[2])) for row in rows]


def see_also_of(connection: sqlite3.Connection, file_id: int) -> list[dict]:
    rows = connection.execute(
        f"SELECT {qualified()} FROM files f JOIN see_also s ON s.to_file_id=f.id "
        "WHERE s.from_file_id=? AND f.missing_since IS NULL ORDER BY f.path",
        (file_id,),
    ).fetchall()
    return [row_to_dict(row) for row in rows]


# ---------- 注入审计 ----------


def recently_injected(
    connection: sqlite3.Connection, window_hours: int, session_id: str | None = None
) -> set[int]:
    """已注入过的 file_id，两种口径取并集（04 §5.2-⑤ + 08 §10.2-H2）：

    1. **时间窗**（默认 6h）—— 跨会话的防重复。
    2. **本会话** —— 窗口是墙上时间，一个开了一整天的会话会把它熬过去，
       于是同一个文件被反复注入。会话级口径不受时长影响。

    旧行没有 session_id（NULL），不会被第 2 条误伤。
    """
    modifier = f"-{int(window_hours)} hours"
    sql = (
        "SELECT DISTINCT file_id FROM injection_log "
        "WHERE file_id IS NOT NULL AND ts > datetime('now', ?)"
    )
    params: list = [modifier]
    if session_id:
        sql += " OR (file_id IS NOT NULL AND session_id = ?)"
        params.append(session_id)
    return {int(row[0]) for row in connection.execute(sql, params)}


def minutes_since_last_injection(connection: sqlite3.Connection, session_id: str) -> float | None:
    """本会话距上次注入过了多少分钟。从没注入过返回 None。

    限频的判据（08 §25）。**只按会话统计，不跨会话** —— 跨会话的防重复是
    `recently_injected` 那个 6h 窗口的事，两者管的是不同的东西。
    """
    row = connection.execute(
        "SELECT (julianday('now') - julianday(MAX(ts))) * 1440.0 "
        "FROM injection_log WHERE session_id = ?",
        (str(session_id),),
    ).fetchone()
    return float(row[0]) if row is not None and row[0] is not None else None


def log_injection(
    connection: sqlite3.Connection,
    prompt_hash: str,
    file_id: int,
    source: str,
    tier_at_inject: str,
    session_id: str | None = None,
    route_ranks: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO injection_log(prompt_hash, file_id, source, tier_at_inject, "
        "session_id, route_ranks) VALUES(?,?,?,?,?,?)",
        (prompt_hash, file_id, source, tier_at_inject, session_id, route_ranks),
    )


# ---------- 第 6 步：capture / screen ----------


def insert_turn(
    connection: sqlite3.Connection,
    *,
    session_id: str,
    source_path: str,
    role: str,
    ts: str,
    uuid: str,
    text: str,
    text_hash: str,
) -> int | None:
    """写一条轮次。**文本已存在就返回 None**（04 §3-③：同一句话在多个会话
    重复出现很常见，靠 sha256 去重）。不抛异常 —— 撞车是正常路径，不是错误。
    """
    cursor = connection.execute(
        "INSERT OR IGNORE INTO turns(session_id, source_path, role, ts, uuid, text, "
        "text_hash) VALUES(?,?,?,?,?,?,?)",
        (session_id, source_path, role, ts, uuid, text, text_hash),
    )
    return int(cursor.lastrowid) if cursor.rowcount else None


def pending_turns(connection: sqlite3.Connection, limit: int = 0) -> list[dict]:
    """还没被提炼的轮次，按时间顺序。screen.py 的口粮。"""
    sql = (
        "SELECT id, session_id, role, ts, text, attempts FROM turns WHERE status='new' ORDER BY id"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [
        dict(zip(("id", "session_id", "role", "ts", "text", "attempts"), row))
        for row in connection.execute(sql)
    ]


def bump_turn_attempts(connection: sqlite3.Connection, turn_ids: list[int], reason: str) -> int:
    """一批送模型失败，记一次尝试。返回这批里**最高**的尝试次数。

    调用方据此判断是否到达上限。整批一起加，因为失败是整批的失败
    （模型没吐可用 JSON），不是某一条轮次的错。
    """
    if not turn_ids:
        return 0
    marks = ",".join("?" for _ in turn_ids)
    connection.execute(
        f"UPDATE turns SET attempts=attempts+1, fail_reason=? WHERE id IN ({marks})",
        [reason[:200], *turn_ids],
    )
    row = connection.execute(
        f"SELECT MAX(attempts) FROM turns WHERE id IN ({marks})", turn_ids
    ).fetchone()
    return int(row[0] or 0)


def mark_turns_screened(
    connection: sqlite3.Connection,
    turn_ids: list[int],
    card_id: int | None,
    status: str = "screened",
) -> int:
    """逐行标记已处理（H8：不要旁路状态文件，标记就在行上）。

    顺手清掉 attempts —— 'discarded' 分两种：**筛掉**（有人看过，判为不值得记）
    和**放弃**（试了 N 次都没成）。清掉才分得清。
    """
    if not turn_ids:
        return 0
    marks = ",".join("?" for _ in turn_ids)
    cursor = connection.execute(
        f"UPDATE turns SET status=?, card_id=?, attempts=0, fail_reason=NULL WHERE id IN ({marks})",
        [status, card_id, *turn_ids],
    )
    return cursor.rowcount


def abandon_turns(connection: sqlite3.Connection, turn_ids: list[int], reason: str) -> int:
    """到重试上限，放弃这批。**保留 attempts 和 fail_reason**。

    这是唯一能区分 `discarded` 两种含义的痕迹：
      - 筛掉（有人/模型看过，判为不值得记）→ fail_reason 是 NULL
      - 放弃（试了 N 次都没成）→ fail_reason 留着当时的错误
    """
    if not turn_ids:
        return 0
    marks = ",".join("?" for _ in turn_ids)
    cursor = connection.execute(
        f"UPDATE turns SET status='discarded', fail_reason=? WHERE id IN ({marks})",
        [reason[:200], *turn_ids],
    )
    return cursor.rowcount


def turn_counts(connection: sqlite3.Connection) -> dict:
    counts = {
        row[0]: row[1]
        for row in connection.execute("SELECT status, COUNT(*) FROM turns GROUP BY status")
    }
    return {
        "new": counts.get("new", 0),
        "screened": counts.get("screened", 0),
        "discarded": counts.get("discarded", 0),
        "total": sum(counts.values()),
    }


def capture_offset(connection: sqlite3.Connection, source_path: str) -> int:
    row = connection.execute(
        "SELECT bytes_consumed FROM capture_state WHERE source_path=?", (source_path,)
    ).fetchone()
    return int(row[0]) if row else 0


def set_capture_offset(connection: sqlite3.Connection, source_path: str, offset: int) -> None:
    connection.execute(
        "INSERT INTO capture_state(source_path, bytes_consumed, last_run) "
        "VALUES(?,?, datetime('now')) "
        "ON CONFLICT(source_path) DO UPDATE SET bytes_consumed=excluded.bytes_consumed, "
        "last_run=excluded.last_run",
        (source_path, int(offset)),
    )


def canonical_cards(connection: sqlite3.Connection) -> list[dict]:
    """还没被指认为重复的卡。跨批去重的比对基准。

    两道过滤：
      - `duplicate_of IS NULL` —— 已经指向别人的卡不该再被指一次，
        否则链式指向会退化成 A→B→C。
      - `classification <> 'discard'` —— **被判为不值得记的卡不能当比对基准**，
        否则一张有价值的新卡会被标成"与某张废卡重复"，指向完全误导。
    """
    return [
        dict(zip(("id", "topic", "summary", "card_vector"), row))
        for row in connection.execute(
            "SELECT id, topic, summary, card_vector FROM candidate_cards "
            "WHERE duplicate_of IS NULL AND classification <> 'discard' "
            "ORDER BY id"
        )
    ]


def set_card_duplicate(connection: sqlite3.Connection, card_id: int, canonical_id: int) -> None:
    """标记"这张卡和那张讲的是同一件事"。**不删不隐藏**（规矩：归档而非删除）。"""
    connection.execute(
        "UPDATE candidate_cards SET duplicate_of=? WHERE id=?", (canonical_id, card_id)
    )


def all_card_rows(connection: sqlite3.Connection) -> list[dict]:
    """全部卡片，按 id 升序。**含 discard 和被标重复的** ——
    重算去重（rededup）需要看到全量才能从头重建指向关系。
    带上 `card_vector`（走向量判据时的输入，08 §19）。"""
    return [
        dict(zip(("id", "topic", "summary", "classification", "duplicate_of", "card_vector"), row))
        for row in connection.execute(
            "SELECT id, topic, summary, classification, duplicate_of, card_vector "
            "FROM candidate_cards ORDER BY id"
        )
    ]


def set_card_vector(connection: sqlite3.Connection, card_id: int, blob: bytes) -> None:
    connection.execute("UPDATE candidate_cards SET card_vector=? WHERE id=?", (blob, card_id))


def cards_needing_vector(connection: sqlite3.Connection) -> list[tuple[int, str]]:
    """有内容但还没算向量的卡 (id, 要嵌的文本)。回填用（08 §19）。"""
    return [
        (int(row[0]), f"{row[1] or ''} {row[2] or ''}".strip())
        for row in connection.execute(
            "SELECT id, topic, summary FROM candidate_cards "
            "WHERE card_vector IS NULL AND (topic <> '' OR summary <> '') "
            "ORDER BY id"
        )
    ]


def clear_card_duplicates(connection: sqlite3.Connection) -> int:
    """清掉所有 duplicate_of。**只清指针，不删任何卡**（规矩：归档而非删除）。"""
    cursor = connection.execute(
        "UPDATE candidate_cards SET duplicate_of=NULL WHERE duplicate_of IS NOT NULL"
    )
    return cursor.rowcount


def pending_cards(
    connection: sqlite3.Connection, *, include_discard: bool = False, include_written: bool = False
) -> list[dict]:
    """排水会话的口粮：还没被处理掉的候选卡。

    默认**排除 discard**（模型自己判过"不值得记"的）—— 一次排水看几百张卡已经够呛，
    没必要把"已经判过不值"的再倒一遍。要抽查误判时用 `include_discard=True`。

    **`reviewed` 也算处理完**（08 §36）。它是"看过了、不需要新写"——
    实测这一档占了排水的绝大多数：606 张卡是从**同期**的会话里提炼的，
    而记忆文件也是那些会话自己写的，所以重叠是必然的。
    schema 的 `status` 一直允许 `reviewed`，但这里原来只滤 `written`，
    于是判过"已覆盖"的卡会**永远卡在待排队列里**，每轮排水都被重新倒一遍。

    三档的分工：

    | status | 含义 | 下次还看吗 |
    |---|---|---|
    | `written` | 这次写出了新笔记 | 不看了 |
    | `reviewed` | 看过了，**已有记忆覆盖 / 不值得单独成篇** | 不看了 |
    | `discarded` | 不值得记（模型或排水会话判的） | 默认不看，抽查时才看 |

    `written` 与 `reviewed` 分开记是刻意的：将来要算"这批卡的真实命中率"
    （多少张真产出了新记忆），这两个数必须分得开。

    **实测（2026-09-17，第一个批次 12 簇）**：11 簇判 `reviewed`、1 簇 `discarded`、
    **0 簇 `written`**。原因是结构性的 —— 606 张卡是从**同期**的会话里提炼的，
    而记忆文件也是那些会话自己写的，所以重叠是必然的。别指望排水能产出大量新笔记。
    """
    columns = (
        "id, source_session, ts, topic, summary, snippet, why, classification, status, duplicate_of"
    )
    clauses = []
    if not include_written:
        # 三个终态都要滤。原来只滤 `written` —— 于是排水会话标成 `discarded` 的卡
        # 会**留在队列里反复出现**（它的 classification 还是 `fact`，躲过了下面那条
        # `classification <> 'discard'` 的过滤）。实测 2026-09-17：批次一标的 #13
        # 就是这么又冒出来的。
        clauses.append("status NOT IN ('written','reviewed','discarded')")
    if not include_discard:
        clauses.append("classification <> 'discard'")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = connection.execute(
        f"SELECT {columns} FROM candidate_cards{where} ORDER BY id"
    ).fetchall()
    keys = tuple(name.strip() for name in columns.split(","))
    return [dict(zip(keys, row)) for row in rows]


def card_clusters(
    connection: sqlite3.Connection, cards: list[dict] | None = None
) -> list[tuple[dict, list[dict]]]:
    """把卡片按"讲的是同一件事"分组：[(源头卡, [指向它的卡…]), …]。

    排水时要看的是**簇**而不是逐条 —— 同一件事被 5 个批次各提炼一次，
    该当成一条来记，不是当 5 条。这正是 `duplicate_of` 的用处（08 §17）。
    没有指向关系的卡自成一簇。
    """
    cards = cards if cards is not None else pending_cards(connection)
    by_id = {card["id"]: card for card in cards}
    clusters: dict[int, list[dict]] = {}
    for card in cards:
        # 源头不在本批（已被处理掉）就自己当源头，不能把卡弄丢
        root = card["duplicate_of"] if card["duplicate_of"] in by_id else card["id"]
        clusters.setdefault(root, []).append(card)
    result = []
    for root_id, members in clusters.items():
        members.sort(key=lambda card: card["id"])
        head = by_id.get(root_id, members[0])
        result.append((head, [m for m in members if m["id"] != root_id]))
    result.sort(key=lambda pair: pair[0]["id"])
    return result


def add_card(
    connection: sqlite3.Connection,
    *,
    source_session: str,
    ts: str | None,
    topic: str,
    summary: str,
    snippet: str | None,
    why: str | None,
    classification: str,
    source_kind: str = "text",
    noise_flags: str = "[]",
    card_vector: bytes | None = None,
) -> int:
    cursor = connection.execute(
        "INSERT INTO candidate_cards(source_session, ts, topic, summary, snippet, why, "
        "classification, source_kind, noise_flags, card_vector) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            source_session,
            ts,
            topic,
            summary,
            snippet,
            why,
            classification,
            source_kind,
            noise_flags,
            card_vector,
        ),
    )
    return int(cursor.lastrowid)


# ---------- 状态 ----------


def status(connection: sqlite3.Connection) -> dict:
    def scalar(sql: str, params=()) -> int:
        return int(connection.execute(sql, params).fetchone()[0])

    return {
        "files_total": scalar("SELECT COUNT(*) FROM files"),
        "files_missing": scalar("SELECT COUNT(*) FROM files WHERE missing_since IS NOT NULL"),
        "files_no_description": scalar(
            "SELECT COUNT(*) FROM files WHERE description IS NULL OR description=''"
        ),
        "files_no_vector": scalar(
            "SELECT COUNT(*) FROM files WHERE desc_vector IS NULL AND description <> ''"
        ),
        "files_no_trigger": scalar(
            "SELECT COUNT(*) FROM files f LEFT JOIN triggers t "
            "ON t.file_id=f.id AND t.status='active' "
            "WHERE t.keyword IS NULL AND f.missing_since IS NULL"
        ),
        "triggers_total": scalar("SELECT COUNT(*) FROM triggers WHERE status='active'"),
        "triggers_by_source": trigger_counts(connection),
        "by_tier": {
            tier: scalar("SELECT COUNT(*) FROM files WHERE tier=?", (tier,)) for tier in TIER_RANK
        },
        "by_kind": {
            row[0]: int(row[1])
            for row in connection.execute(
                "SELECT kind, COUNT(*) FROM files GROUP BY kind ORDER BY kind"
            )
        },
        "cards_new": scalar("SELECT COUNT(*) FROM candidate_cards WHERE status='new'"),
        "cards_dup": scalar("SELECT COUNT(*) FROM candidate_cards WHERE duplicate_of IS NOT NULL"),
        "turns": turn_counts(connection),
        "schema_version": get_meta(connection, "schema_version"),
        "embed_model": get_meta(connection, "embed_model"),
    }

CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'know-how'
        CHECK(kind IN ('rule','profile','project','know-how')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK(status IN ('active','waiting','resting','archived','deprecated')),
    tier TEXT NOT NULL DEFAULT 'warm'
        CHECK(tier IN ('always','warm','resting','archived')),
    description TEXT,
    desc_vector BLOB,
    content_hash TEXT,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0,1)),
    last_injected_at TEXT,
    inject_count INTEGER NOT NULL DEFAULT 0 CHECK(inject_count >= 0),
    verified_at TEXT,
    inject_mode TEXT NOT NULL DEFAULT 'pointer' CHECK(inject_mode IN ('pointer','none')),
    est_tokens INTEGER NOT NULL DEFAULT 0 CHECK(est_tokens >= 0),
    body_frozen INTEGER NOT NULL DEFAULT 0 CHECK(body_frozen IN (0,1)),
    missing_since TEXT,
    -- TF-IDF 兜底向量（特征哈希 1024 维）。embed-serve 挂掉时顶替 desc_vector。
    tfidf_vector BLOB
);

CREATE TABLE file_vectors (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    chunk_kind TEXT NOT NULL,
    vector BLOB NOT NULL
);
CREATE INDEX idx_file_vectors_file ON file_vectors(file_id);

CREATE TABLE triggers (
    file_id INTEGER NOT NULL REFERENCES files(id),
    keyword TEXT NOT NULL,
    -- frontmatter = md 是真相，索引会用 md 覆盖这一部分
    -- manual      = memctl 手工加的，索引永不动
    -- qwen        = 本地模型生成的候选
    source TEXT NOT NULL DEFAULT 'frontmatter'
        CHECK(source IN ('frontmatter','manual','qwen')),
    -- rejected 不删行：被筛掉的候选要能复查（同 04 §4 的 discard 保留策略）
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','rejected')),
    reason TEXT,
    -- 查询侧具体度（src\trigger_cohesion.py 算，从 turns 可重建）。
    -- utterances = 命中它的真实用户发言条数；cohesion = 那些发言的平均两两余弦。
    -- **只是软信号**：用来决定"多个触发词同时命中时谁赢"和"单个触发词算不算 high"，
    -- 不删任何词、不改闸门。动机见 08 §28：`解析` 这类泛化动词能一个词注入一个文件。
    utterances INTEGER,
    cohesion REAL,
    PRIMARY KEY (file_id, keyword)
);
CREATE INDEX idx_triggers_keyword ON triggers(keyword);
CREATE INDEX idx_triggers_status ON triggers(status);

CREATE TABLE see_also (
    from_file_id INTEGER NOT NULL REFERENCES files(id),
    to_file_id INTEGER NOT NULL REFERENCES files(id),
    PRIMARY KEY (from_file_id, to_file_id)
);

CREATE TABLE injection_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL DEFAULT (datetime('now')),
    prompt_hash TEXT NOT NULL,
    file_id INTEGER REFERENCES files(id),
    source TEXT CHECK(source IN ('always','trigger','ngram','fts','vector','see_also','manual')),
    tier_at_inject TEXT,
    -- 会话级去重的依据（08 §10.2-H2）。payload 的 session_id 实测存在，
    -- 见 docs/hook-payload-sample.json。旧行为 NULL。
    session_id TEXT,
    -- 每路名次的 JSON，如 {"trigger":0,"ngram":3}。不记这个就无法用证据调
    -- 1.0/0.8/0.6 的路权重和 0.50 的向量阈值（08 §10.2-H3）。
    route_ranks TEXT
);
CREATE INDEX idx_injlog_file_ts ON injection_log(file_id, ts);
CREATE INDEX idx_injlog_session ON injection_log(session_id, file_id);

CREATE TABLE tier_events (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL DEFAULT (datetime('now')),
    file_id INTEGER NOT NULL REFERENCES files(id),
    old_tier TEXT,
    new_tier TEXT NOT NULL,
    reason TEXT CHECK(reason IN ('time','frequency','pin','unpin','manual','cap_eviction')),
    actor TEXT NOT NULL CHECK(actor IN ('auto','user','agent'))
);

CREATE TABLE capture_state (
    source_path TEXT PRIMARY KEY,
    bytes_consumed INTEGER NOT NULL DEFAULT 0 CHECK(bytes_consumed >= 0),
    last_run TEXT
);

-- 轮次暂存（第 6 步 capture → screen 之间的缓冲）。
--
-- **刻意偏离 04 §0「不做：正文进 SQLite」**，理由见 08 §16-D26：
-- 那条针对的是 md 正文这个"内容真相"；这里存的是从 jsonl 派生的、可随时
-- 全量重建的中间态，且用户 规划.txt 明确要求 "sql 承担缓冲大量 token 的缓冲"。
-- 真要回退：DROP TABLE turns + 重跑 capture，jsonl 是原始真相，不丢东西。
CREATE TABLE turns (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
    ts TEXT,
    uuid TEXT,
    text TEXT NOT NULL,
    -- sha256(文本)。UNIQUE = 04 §3-③ 的"同一句话在多个会话重复出现"去重。
    text_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'new'
        CHECK(status IN ('new','screened','discarded')),
    -- 这批轮次被提炼成了哪张卡。可追溯"这张卡是从哪几句话来的"。
    card_id INTEGER REFERENCES candidate_cards(id),
    -- 送模型失败过几次。到上限就放弃并标 discarded —— 否则一批永远失败的对话
    -- 会把水位线永久卡住（参考 livingmemory 的 pending_summary.retry_count）。
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    fail_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_turns_status ON turns(status, id);
CREATE INDEX idx_turns_session ON turns(session_id, id);

CREATE TABLE candidate_cards (
    id INTEGER PRIMARY KEY,
    source_session TEXT NOT NULL,
    ts TEXT,
    topic TEXT NOT NULL,
    summary TEXT NOT NULL,
    snippet TEXT,
    why TEXT,
    classification TEXT NOT NULL CHECK(classification IN ('fact','rule','project_state','discard')),
    status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','reviewed','written','discarded')),
    discarded_until TEXT,
    card_vector BLOB,
    source_kind TEXT NOT NULL DEFAULT 'text',
    noise_flags TEXT NOT NULL DEFAULT '[]',
    -- 跨批去重（08 §17）：本卡与哪张卡讲的是同一件事。**指向先出现的那张**。
    -- 被标记的卡**不删、不隐藏**（规矩：归档而非删除），排水时按簇看而不是逐条看。
    duplicate_of INTEGER REFERENCES candidate_cards(id)
);
CREATE INDEX idx_cards_status ON candidate_cards(status);

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
INSERT INTO meta (key, value) VALUES
    ('schema_version', '13'),
    ('warm_demotion_days', '90'),
    ('resting_demotion_days', '180'),
    ('promotion_window_days', '30'),
    ('promotion_min_injections', '5'),
    ('always_cap', '15'),
    ('always_line_chars', '120'),
    ('dedup_window_hours', '6'),
    ('injection_max_lines', '5'),
    ('injection_max_line_chars', '60'),
    ('injection_max_chars', '345'),
    ('inject_warm_lines', '5'),
    ('inject_resting_lines', '2'),
    ('discard_retention_days', '30'),
    ('vector_threshold', '0.50'),
    -- 触发词具体度（v13，08 §28）。**软信号**，不是闸门。
    -- baseline：语料的平均两两余弦，由 trigger_cohesion.py 实测写入；凝聚度只有
    --   明显高于它才算"具体"。比它低 = 这个词把互不相干的发言拉到一起了。
    -- pseudocount：向 baseline 收缩的伪计数。`定位` 命中 3 条发言、凝聚度 0.721，
    --   看着很具体，其实只是样本少 —— 收缩后掉到 0.572。没有它小样本会两头骗人。
    -- decimal：delta 到多少算满分。floor：单靠触发词命中时给 high 的门槛。
    ('trigger_cohesion_baseline', '0.0'),
    ('trigger_cohesion_pseudocount', '5'),
    ('trigger_specific_delta', '0.15'),
    ('trigger_specific_floor', '0.6');

CREATE VIRTUAL TABLE files_fts USING fts5(
    name, description, content='files', content_rowid='id', tokenize='trigram'
);
CREATE VIRTUAL TABLE cards_fts USING fts5(
    topic, summary, content='candidate_cards', content_rowid='id', tokenize='trigram'
);

CREATE TRIGGER files_ai AFTER INSERT ON files BEGIN
    INSERT INTO files_fts(rowid, name, description) VALUES(new.id, new.name, new.description);
END;
CREATE TRIGGER files_ad AFTER DELETE ON files BEGIN
    INSERT INTO files_fts(files_fts, rowid, name, description)
    VALUES('delete', old.id, old.name, old.description);
END;
CREATE TRIGGER files_au AFTER UPDATE OF id, name, description ON files BEGIN
    INSERT INTO files_fts(files_fts, rowid, name, description)
    VALUES('delete', old.id, old.name, old.description);
    INSERT INTO files_fts(rowid, name, description) VALUES(new.id, new.name, new.description);
END;
CREATE TRIGGER cards_ai AFTER INSERT ON candidate_cards BEGIN
    INSERT INTO cards_fts(rowid, topic, summary) VALUES(new.id, new.topic, new.summary);
END;
CREATE TRIGGER cards_ad AFTER DELETE ON candidate_cards BEGIN
    INSERT INTO cards_fts(cards_fts, rowid, topic, summary)
    VALUES('delete', old.id, old.topic, old.summary);
END;
CREATE TRIGGER cards_au AFTER UPDATE OF id, topic, summary ON candidate_cards BEGIN
    INSERT INTO cards_fts(cards_fts, rowid, topic, summary)
    VALUES('delete', old.id, old.topic, old.summary);
    INSERT INTO cards_fts(rowid, topic, summary) VALUES(new.id, new.topic, new.summary);
END;

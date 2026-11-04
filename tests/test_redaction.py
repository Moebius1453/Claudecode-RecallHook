""

import pathlib
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import screen
from memlib import db, dedup, llm, store


def main():
    secret = "sk-SYNTHETIC0123456789"
    assert secret not in screen.redact(secret)
    safe = "MD5=0123456789abcdef0123456789abcdef D:/Synthetic/data.py python run.py"
    assert screen.redact(safe) == safe
    for text in ("password=SYNTHETIC_PASSWORD", "token=SYNTHETIC_TOKEN",
                 "13900000000", "probe@example.invalid", secret):
        cleaned = screen.redact(text)
        assert cleaned != text and screen.redact(cleaned) == cleaned
    boundary = "x" * 590 + " " + secret
    for role in ("user", "assistant"):
        snippet = screen.evidence_text([{"role": role, "text": boundary}])
        assert "sk-" not in snippet
    assert not dedup.equivalent_content(dedup.Card(1, "主题", "token=<已抹去>"),
                                        dedup.Card(2, "主题", "token=<已抹去>"))
    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory) / "test.db"
        db.ensure_schema(path)
        connection = db.connect(path)
        store.insert_turn(connection, session_id="synthetic", source_path="synthetic",
                          role="user", ts=None, uuid="synthetic", text=secret,
                          text_hash="synthetic")
        connection.commit()
        class Client:
            def chat_json_reply(self, *args, **kwargs):
                return llm.JsonReply("ok", {"classification": "fact", "topic": secret,
                                            "summary": secret, "why": secret}, "")
        embedded = []
        class Embedder:
            available = True
            dim = 2
            def embed(self, texts):
                embedded.extend(texts)
                return [[1.0, 0.0]]
        logs = []
        screen.run(connection, {"screen": {}}, Client(), embedder=Embedder(), log=logs.append)
        row = connection.execute("SELECT topic,summary,why,snippet FROM candidate_cards").fetchone()
        assert all(secret not in value for value in row)
        assert all(secret not in value for value in embedded + logs)
        assert connection.execute("SELECT text FROM turns").fetchone()[0] == secret
        connection.close()
    print("PASS 卡字段、嵌入、日志、截断边界、幂等与原始轮次不变")


if __name__ == "__main__":
    main()

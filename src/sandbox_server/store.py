"""会话和执行状态的 SQLite 存储。"""
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Session:
    session_id: str
    container_name: str
    state: str
    last_activity: float


class SessionStore:
    def __init__(self, database):
        """打开指定的 SQLite 数据库，并在首次使用时创建会话表。"""
        self.database = database
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    container_name TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    last_activity REAL NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS executions (
                    session_id TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    result TEXT,
                    PRIMARY KEY (session_id, execution_id)
                )"""
            )
            db.execute("UPDATE executions SET state = 'interrupted' WHERE state = 'running'")

    def get(self, session_id):
        """按会话 ID 读取绑定记录，查不到时返回 None。"""
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return Session(*row) if row else None

    def save(self, session):
        """新增或更新一条会话绑定记录。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                """INSERT INTO sessions (session_id, container_name, state, last_activity)
                   VALUES (:session_id, :container_name, :state, :last_activity)
                   ON CONFLICT(session_id) DO UPDATE SET
                       container_name = excluded.container_name,
                       state = excluded.state,
                       last_activity = excluded.last_activity""",
                asdict(session),
            )

    def delete(self, session_id):
        """从 SQLite 移除指定会话的绑定记录。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    def due_for_cleanup(self, cutoff, interrupted_cutoff):
        """找出待重试删除和已超过空闲期限的候选会话。"""
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute(
                """SELECT session_id FROM sessions
                   WHERE state = 'deleting' OR (state IN ('ready','creating') AND last_activity <= ?)
                       OR (state='executing' AND last_activity <= ?)""",
                (cutoff, interrupted_cutoff),
            )
            return [row[0] for row in rows]

    def get_execution(self, session_id, execution_id):
        """按会话和执行 ID 读取请求摘要、状态和已保存的结果。"""
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(
                "SELECT code_hash, state, result FROM executions WHERE session_id = ? AND execution_id = ?",
                (session_id, execution_id),
            ).fetchone()

    def begin_execution(self, session_id, execution_id, code_hash, now):
        """在调用 Docker 之前一起保存执行意图与会话状态。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT INTO executions (session_id, execution_id, code_hash, state) VALUES (?, ?, ?, 'running')",
                (session_id, execution_id, code_hash),
            )
            db.execute("UPDATE sessions SET state = 'executing', last_activity = ? WHERE session_id = ?", (now, session_id))

    def finish_execution(self, session_id, execution_id, result, session_state, now):
        """一起保存执行结果和会话的后续状态。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "UPDATE executions SET state = ?, result = ? WHERE session_id = ? AND execution_id = ?",
                (result.state, json.dumps(asdict(result)), session_id, execution_id),
            )
            if session_state is None:
                db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            else:
                db.execute(
                    "UPDATE sessions SET state = ?, last_activity = ? WHERE session_id = ?",
                    (session_state, now, session_id),
                )

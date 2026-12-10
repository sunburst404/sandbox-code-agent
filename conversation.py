"""保存对话、目录绑定与已发布产物。"""

import fcntl
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from agent_app.sandbox_contract import ARTIFACT_ID_PATTERN


class ConversationError(RuntimeError):
    """对话状态无法创建或恢复。"""


class Conversation:
    @staticmethod
    def list_ids(database: Path) -> list[str]:
        if not database.exists():
            return []
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations'").fetchone():
                return []
            return [row[0] for row in db.execute("SELECT id FROM conversations ORDER BY id")]

    def __init__(self, database: Path, conversation_id: str, *, create: bool = True):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", conversation_id):
            raise ConversationError("对话 ID 需要 1 至 64 个字符，以字母或数字开头")
        if not create and conversation_id not in self.list_ids(database):
            raise ConversationError(f"找不到对话：{conversation_id}")
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = database
        self.id = conversation_id
        self.lock = (database.parent / (database.name + "." + conversation_id + ".lock")).open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.lock.close()
            raise ConversationError("该对话正在另一个进程中使用") from error
        os.close(os.open(database, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, input_dir TEXT, output_dir TEXT, messages TEXT NOT NULL DEFAULT '[]')")
            db.execute("CREATE TABLE IF NOT EXISTS artifacts (conversation_id TEXT NOT NULL, artifact_id TEXT NOT NULL, filename TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(conversation_id, artifact_id))")
            db.execute("""CREATE TABLE IF NOT EXISTS local_artifacts (
                conversation_id TEXT NOT NULL,
                artifact_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                content BLOB NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(conversation_id, artifact_id)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS last_attempts (
                conversation_id TEXT PRIMARY KEY, state TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                conversation_id TEXT NOT NULL, run_id TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY(conversation_id, run_id)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS opensandbox_workspaces (
                conversation_id TEXT PRIMARY KEY, server TEXT NOT NULL, image TEXT NOT NULL,
                sandbox_id TEXT NOT NULL, expires_at REAL NOT NULL
            )""")
            db.execute("INSERT OR IGNORE INTO conversations(id) VALUES (?)", (self.id,))
            row = db.execute("SELECT state FROM last_attempts WHERE conversation_id = ?", (self.id,)).fetchone()
            if row:
                state = json.loads(row[0])
                if "run_id" not in state:
                    state.update(run_id=uuid4().hex, started_at=None, finished_at=None, legacy=True)
                    self._save_attempt(db, state)

    def close(self):
        self.lock.close()

    def bindings(self, input_dir=None, output_dir=None):
        """保存显式传入的目录，并返回当前对话已绑定的目录。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            for column, value in (("input_dir", input_dir), ("output_dir", output_dir)):
                if value is not None:
                    path = Path(value).expanduser().resolve()
                    if column == "input_dir" and not path.is_dir():
                        raise ConversationError(f"输入目录不存在：{path}")
                    db.execute(f"UPDATE conversations SET {column} = ? WHERE id = ?", (str(path), self.id))
            return db.execute("SELECT input_dir, output_dir FROM conversations WHERE id = ?", (self.id,)).fetchone()

    def messages(self):
        with closing(sqlite3.connect(self.database)) as db:
            return json.loads(db.execute("SELECT messages FROM conversations WHERE id = ?", (self.id,)).fetchone()[0])

    def save_messages(self, messages):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE conversations SET messages = ? WHERE id = ?", (json.dumps(messages, ensure_ascii=False), self.id))

    def add_artifact(self, artifact_id, filename):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT OR IGNORE INTO artifacts(conversation_id, artifact_id, filename) VALUES (?, ?, ?)", (self.id, artifact_id, filename))

    def artifacts(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT artifact_id, filename, created_at FROM artifacts WHERE conversation_id = ? ORDER BY rowid", (self.id,)).fetchall()

    def publish_artifact(self, filename: str, content: bytes, *, artifact_id: str | None = None) -> dict:
        """在一个事务里保存已发布产物及其字节。"""
        artifact_id = artifact_id or uuid4().hex
        with closing(sqlite3.connect(self.database)) as db, db:
            inserted = db.execute(
                "INSERT INTO local_artifacts(conversation_id, artifact_id, filename, content) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(conversation_id, artifact_id) DO NOTHING",
                (self.id, artifact_id, filename, content),
            ).rowcount
            if not inserted:
                existing = db.execute("SELECT filename, content FROM local_artifacts WHERE conversation_id = ? AND artifact_id = ?",
                                      (self.id, artifact_id)).fetchone()
                if existing != (filename, content):
                    raise ConversationError(f"产物 ID 已存在但文件内容不同：{artifact_id}")
        return {"artifact_id": artifact_id, "filename": filename, "size_bytes": len(content)}

    def local_artifacts(self) -> list[dict]:
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT artifact_id, filename, length(content) AS size_bytes, created_at
                FROM local_artifacts WHERE conversation_id = ? ORDER BY rowid""", (self.id,))
            return [dict(row) for row in rows]

    def read_local_artifact(self, artifact_id: str) -> tuple[str, bytes] | None:
        if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
            return None
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT filename, content FROM local_artifacts WHERE conversation_id = ? AND artifact_id = ?",
                              (self.id, artifact_id)).fetchone()

    def artifact_ids(self) -> set[str]:
        with closing(sqlite3.connect(self.database)) as db:
            return {row[0] for row in db.execute("""SELECT artifact_id FROM local_artifacts WHERE conversation_id = ?
                UNION SELECT artifact_id FROM artifacts WHERE conversation_id = ?""", (self.id, self.id))}

    def last_attempt(self) -> dict | None:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT state FROM last_attempts WHERE conversation_id = ?", (self.id,)).fetchone()
            return json.loads(row[0]) if row else None

    def save_attempt(self, state: dict) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            self._save_attempt(db, state)

    def _save_attempt(self, db, state: dict) -> None:
        payload = json.dumps(state, ensure_ascii=False)
        run_id = state["run_id"]
        db.execute("""INSERT INTO runs (conversation_id, run_id, state) VALUES (?, ?, ?)
            ON CONFLICT(conversation_id, run_id) DO UPDATE SET state = excluded.state""", (self.id, run_id, payload))
        latest_id, = db.execute("SELECT run_id FROM runs WHERE conversation_id = ? ORDER BY rowid DESC LIMIT 1",
                                (self.id,)).fetchone()
        if run_id == latest_id:
            db.execute("INSERT OR REPLACE INTO last_attempts(conversation_id, state) VALUES (?, ?)", (self.id, payload))

    def runs(self) -> list[dict]:
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute("SELECT state FROM runs WHERE conversation_id = ? ORDER BY rowid DESC", (self.id,))
            return [json.loads(state) for state, in rows]

    def run(self, run_id: str) -> dict | None:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT state FROM runs WHERE conversation_id = ? AND run_id = ?", (self.id, run_id)).fetchone()
            return json.loads(row[0]) if row else None

    def workspace(self, server: str, image: str) -> tuple[str, float] | None:
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("""SELECT sandbox_id, expires_at FROM opensandbox_workspaces
                WHERE conversation_id = ? AND server = ? AND image = ?""", (self.id, server, image)).fetchone()

    def workspace_details(self) -> dict | None:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("""SELECT server, image, sandbox_id, expires_at FROM opensandbox_workspaces
                WHERE conversation_id = ?""", (self.id,)).fetchone()
        if row is None:
            return None
        server, image, sandbox_id, expires_at = row
        return {"server": server, "image": image, "sandbox_id": sandbox_id,
                "expires_at": datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat(timespec="seconds"),
                "status": "expired" if expires_at <= time.time() else "retained"}

    def remove_workspace(self, server: str, sandbox_id: str) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM opensandbox_workspaces WHERE conversation_id = ? AND server = ? AND sandbox_id = ?",
                       (self.id, server, sandbox_id))

    def save_workspace(self, server: str, image: str, sandbox_id: str, expires_at: float) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""INSERT OR REPLACE INTO opensandbox_workspaces
                (conversation_id, server, image, sandbox_id, expires_at) VALUES (?, ?, ?, ?, ?)""",
                (self.id, server, image, sandbox_id, expires_at))

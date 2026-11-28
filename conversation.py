"""保存对话、目录绑定与已发布产物。"""

import fcntl
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


class ConversationError(RuntimeError):
    """对话状态无法创建或恢复。"""


class Conversation:
    def __init__(self, database: Path, conversation_id: str):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", conversation_id):
            raise ConversationError("对话 ID 需要 1 至 64 个字符，以字母或数字开头")
        database.parent.mkdir(parents=True, exist_ok=True)
        self.database = database
        self.id = conversation_id
        self.lock = (database.parent / (database.name + "." + conversation_id + ".lock")).open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.lock.close()
            raise ConversationError("该对话正在另一个进程中使用") from error
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, input_dir TEXT, output_dir TEXT, messages TEXT NOT NULL DEFAULT '[]')")
            db.execute("CREATE TABLE IF NOT EXISTS artifacts (conversation_id TEXT NOT NULL, artifact_id TEXT NOT NULL, filename TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(conversation_id, artifact_id))")
            db.execute("INSERT OR IGNORE INTO conversations(id) VALUES (?)", (self.id,))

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

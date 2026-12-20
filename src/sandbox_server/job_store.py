"""Durable task queue. Terminal status and events commit together."""
import hashlib
import json
import sqlite3
import threading
from contextlib import closing, contextmanager

from .manager import RequestError

ACTIVE = ("queued", "running", "collecting")


class JobStore:
    def __init__(self, database):
        self.database = database
        self.changed = threading.Condition()
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    request TEXT NOT NULL, status TEXT NOT NULL, answer TEXT, error TEXT,
                    model_calls INTEGER DEFAULT 0, cleanup_status TEXT DEFAULT 'pending',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP, started_at TEXT, finished_at TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS active_job ON jobs(session_id)
                    WHERE status IN ('queued','running','collecting');
                CREATE TABLE IF NOT EXISTS job_files (
                    job_id TEXT, kind TEXT, name TEXT, content BLOB, PRIMARY KEY(job_id,kind,name));
                CREATE TABLE IF NOT EXISTS job_events (
                    id INTEGER PRIMARY KEY, job_id TEXT, event TEXT, data TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE INDEX IF NOT EXISTS job_events_by_job ON job_events(job_id,id);
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def submit(self, request, files):
        job = request["job_id"]
        session = request["session_id"]
        payload = json.dumps(request, sort_keys=True, ensure_ascii=False)
        hashes = [(k, hashlib.sha256(v).hexdigest()) for k, v in sorted(files.items())]
        digest = hashlib.sha256((payload + json.dumps(hashes)).encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT fingerprint FROM jobs WHERE job_id=?", (job,)).fetchone()
            if existing:
                if existing[0] != digest:
                    raise RequestError(409, "任务 ID 已用于其他请求")
                return
            try:
                db.execute("INSERT INTO jobs(job_id,session_id,fingerprint,request,status) VALUES(?,?,?,?,'queued')",
                           (job, session, digest, payload))
            except sqlite3.IntegrityError as error:
                raise RequestError(409, "该工作区已有未结束的任务") from error
            db.executemany("INSERT INTO job_files VALUES(?,'input',?,?)", [(job, k, v) for k, v in files.items()])
            self._append(db, job, "job.queued", {})
        self.notify()

    def notify(self):
        with self.changed:
            self.changed.notify_all()

    @staticmethod
    def _append(db, job, name, data):
        db.execute("INSERT INTO job_events(job_id,event,data) VALUES(?,?,?)",
                   (job, name, json.dumps(data, ensure_ascii=False)))

    def event(self, job, name, data):
        with self.connect() as db:
            self._append(db, job, name, data)
            if name == "model.started":
                db.execute("UPDATE jobs SET model_calls=model_calls+1 WHERE job_id=?", (job,))
        self.notify()

    def events(self, job, cursor):
        with self.connect() as db:
            return db.execute("SELECT id,event,data FROM job_events WHERE job_id=? AND id>? ORDER BY id LIMIT 64",
                              (job, cursor)).fetchall()

    def pending(self, statuses):
        with self.connect() as db:
            return db.execute("SELECT job_id,session_id FROM jobs WHERE status IN (" +
                              ",".join("?" * len(statuses)) + ") ORDER BY rowid", statuses).fetchall()

    def claim(self):
        """在同一写事务中领取最早的排队任务并记录事件。"""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT job_id,session_id FROM jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            job, session = row
            db.execute("UPDATE jobs SET status='running',started_at=CURRENT_TIMESTAMP WHERE job_id=?", (job,))
            self._append(db, job, "job.running", {})
        self.notify()
        return job, session

    def load_inputs(self, job):
        with self.connect() as db:
            request = json.loads(db.execute("SELECT request FROM jobs WHERE job_id=?", (job,)).fetchone()[0])
            inputs = dict(db.execute("SELECT name,content FROM job_files WHERE job_id=? AND kind='input'", (job,)))
        return request, inputs

    def collect(self, job, answer, artifacts):
        with self.connect() as db:
            db.execute("UPDATE jobs SET status='collecting',answer=? WHERE job_id=?", (answer, job))
            self._append(db, job, "job.collecting", {})
            for name, content in artifacts.items():
                db.execute("INSERT INTO job_files VALUES(?,'artifact',?,?)", (job, name, content))
                self._append(db, job, "artifact.saved", {"filename": name})
        self.notify()

    def finish(self, job, status, cleanup, error=None):
        with self.connect() as db:
            updated = db.execute("""UPDATE jobs SET status=?,cleanup_status=?,error=?,finished_at=CURRENT_TIMESTAMP,
                                 request='{}' WHERE job_id=? AND status IN ('running','collecting')""",
                                 (status, cleanup, error, job))
            if not updated.rowcount:
                return
            db.execute("DELETE FROM job_files WHERE job_id=? AND kind='input'", (job,))
            self._append(db, job, "job." + status, {"error": error, "cleanup": cleanup})
        self.notify()

    def get(self, job):
        with self.connect() as db:
            row = db.execute("""SELECT job_id,session_id,status,answer,error,model_calls,cleanup_status,
                                created_at,started_at,finished_at FROM jobs WHERE job_id=?""", (job,)).fetchone()
            if not row:
                raise RequestError(404, "任务不存在")
            items = db.execute("SELECT name,length(content) AS size FROM job_files WHERE job_id=? AND kind='artifact'",
                               (job,))
            return dict(row, artifacts=[dict(item) for item in items])

    def recent(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT job_id,session_id,status,created_at FROM jobs ORDER BY rowid DESC LIMIT 100")]

    def artifact(self, job, name):
        with self.connect() as db:
            row = db.execute("SELECT content FROM job_files WHERE job_id=? AND kind='artifact' AND name=?", (job, name)).fetchone()
            if not row:
                raise RequestError(404, "产物不存在")
            return row[0]

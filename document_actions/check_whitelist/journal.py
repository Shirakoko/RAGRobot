"""Durable command deduplication, audit, and one-step-at-a-time recovery."""

from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import time

from .cards import CHOICE_TTL_SECONDS
from .protocol import ADD
from .sheet import Step, WritePlan


class Journal:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY, chat TEXT NOT NULL, parent TEXT, actor TEXT,
                    action TEXT NOT NULL DEFAULT 'add',
                    requested_rule TEXT, plan TEXT, stage INTEGER NOT NULL DEFAULT 0,
                    attempted INTEGER NOT NULL DEFAULT 0, hold INTEGER NOT NULL DEFAULT 0,
                    target_rule TEXT, task TEXT, owner TEXT, outcome TEXT, details TEXT,
                    reply_to TEXT, reply_text TEXT, replied INTEGER NOT NULL DEFAULT 0,
                    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT
                )
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(commands)")}
            if "action" not in columns:
                db.execute("ALTER TABLE commands ADD COLUMN action TEXT NOT NULL DEFAULT 'add'")
            if "selected_rules" not in columns:
                db.execute("ALTER TABLE commands ADD COLUMN selected_rules TEXT")
            if "rule_results" not in columns:
                db.execute("ALTER TABLE commands ADD COLUMN rule_results TEXT NOT NULL DEFAULT '[]'")
            db.execute("""
                CREATE TABLE IF NOT EXISTS rule_choices (
                    command_id TEXT PRIMARY KEY, rules TEXT NOT NULL,
                    card_id TEXT UNIQUE, expires_at INTEGER NOT NULL
                )
            """)

    @contextmanager
    def connect(self, *, timeout=5):
        db = sqlite3.connect(self.path, timeout=timeout)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def exclusive_writer(self):
        # A separate file lock leaves SQLite available for enqueueing replies.
        # Closing the handle releases the lock even if the worker crashes.
        with self.path.with_suffix(self.path.suffix + ".lock").open("a+b") as lock:
            lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("白名单运行状态已被另一个进程锁定。") from None
            yield

    def enqueue(self, id, chat, parent, actor, rule, action=ADD):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO commands(id, chat, parent, actor, requested_rule, action) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (id, chat, parent, actor, rule, action))

    def next(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM commands WHERE outcome IS NULL "
                              "ORDER BY plan IS NOT NULL DESC, rowid LIMIT 1").fetchone()

    def pending_replies(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM commands WHERE outcome IS NOT NULL AND replied = 0 "
                              "ORDER BY rowid").fetchall()

    def get(self, id):
        with self.connect() as db:
            return db.execute("SELECT * FROM commands WHERE id = ?", (id,)).fetchone()

    def mark_replied(self, id):
        with self.connect() as db:
            db.execute("UPDATE commands SET replied = 1 WHERE id = ?", (id,))

    def offer_rules(self, id, parent, task, owner, rules, fallback):
        with self.connect() as db:
            db.execute("INSERT INTO rule_choices(command_id, rules, expires_at) VALUES (?, ?, ?)",
                       (id, json.dumps(rules), int(time.time()) + CHOICE_TTL_SECONDS))
            db.execute("UPDATE commands SET outcome = 'choose', task = ?, owner = ?, reply_to = ?, "
                       "reply_text = ?, completed_at = CURRENT_TIMESTAMP WHERE id = ?", (task, owner, parent, fallback, id))

    def rules_to_offer(self, id):
        with self.connect() as db:
            row = db.execute("SELECT rules FROM rule_choices WHERE command_id = ? AND expires_at > ?",
                             (id, int(time.time()))).fetchone()
            return json.loads(row["rules"]) if row else None

    def mark_choice_sent(self, id, card_id):
        with self.connect() as db:
            db.execute("UPDATE rule_choices SET card_id = ? WHERE command_id = ?", (card_id, id))
            db.execute("UPDATE commands SET replied = 1 WHERE id = ?", (id,))

    def claim_rules(self, id, card_id, chat, actor, rules):
        # Callback deadline is 3s. Keep this transaction local and short.
        with self.connect(timeout=0.75) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT c.chat, c.parent, c.actor, c.action, c.task, c.owner, s.rules, s.card_id, s.expires_at "
                             "FROM commands c JOIN rule_choices s ON c.id = s.command_id WHERE c.id = ? AND c.outcome = 'choose'",
                             (id,)).fetchone()
            if row is None or row["card_id"] != card_id or row["chat"] != chat:
                return "invalid", None
            if row["actor"] != actor:
                return "actor", None
            if row["expires_at"] <= int(time.time()):
                return "expired", None
            offered = json.loads(row["rules"])
            if not rules or not set(rules).issubset(offered):
                return "rule", None
            rule, selected = (rules[0], None) if len(rules) == 1 else (None, json.dumps(rules))
            # The real Feishu card message ID is also the idempotency key for
            # its one allowed submission, including after restart.
            count = db.execute("INSERT OR IGNORE INTO commands"
                               "(id, chat, parent, actor, requested_rule, action, task, owner, selected_rules) "
                               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (card_id, chat, row["parent"], actor, rule, row["action"], row["task"], row["owner"], selected)).rowcount
            return ("queued" if count else "duplicate"), row

    def advance_batch(self, id, results):
        # Commit the verified result and release the staged plan together.
        with self.connect() as db:
            db.execute("UPDATE commands SET rule_results = ?, plan = NULL, stage = 0, attempted = 0 WHERE id = ?",
                       (json.dumps(results), id))

    def remember_target(self, id, rule, task, owner):
        with self.connect() as db:
            db.execute("UPDATE commands SET target_rule = ?, task = ?, owner = ? WHERE id = ?",
                       (rule, task, owner, id))

    def remember_plan(self, id, plan):
        with self.connect() as db:
            db.execute("UPDATE commands SET plan = ? WHERE id = ?", (json.dumps(asdict(plan)), id))

    @staticmethod
    def read_plan(job):
        state = json.loads(job["plan"])
        state["steps"] = tuple(Step(**step) for step in state["steps"])
        if state.get("original_entry") is not None:
            state["original_entry"] = tuple(state["original_entry"])
        return WritePlan(**state)

    def stage(self, id, index, attempted):
        with self.connect() as db:
            db.execute("UPDATE commands SET stage = ?, attempted = ? WHERE id = ?", (index, int(attempted), id))

    def finish(self, id, outcome, reply_to, reply, details=None):
        with self.connect() as db:
            db.execute("UPDATE commands SET outcome = ?, hold = ?, details = ?, reply_to = ?, "
                       "reply_text = ?, completed_at = CURRENT_TIMESTAMP WHERE id = ?",
                       (outcome, int(outcome == "blocked"), details, reply_to, reply, id))

    def held(self):
        with self.connect() as db:
            return db.execute("SELECT id, action, target_rule, task, stage, details FROM commands WHERE hold = 1 "
                              "ORDER BY rowid").fetchall()

    def release(self, id):
        # Manual reconciliation only; never resubmit the blocked command.
        with self.connect() as db:
            return db.execute("UPDATE commands SET hold = 0 WHERE id = ? AND hold = 1", (id,)).rowcount == 1

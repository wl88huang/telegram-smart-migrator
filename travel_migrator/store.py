import json
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from .model import TEST, Classification, Message, token


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def unpack(value):
    return json.loads(value)


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        try:
            self.upgrade_backup(path)
        except Exception:
            self.db.close()
            raise
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS scans (
                account INTEGER, source INTEGER, high INTEGER NOT NULL DEFAULT 0,
                ready INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(account, source)
            );
            CREATE TABLE IF NOT EXISTS messages (
                account INTEGER, source INTEGER, id INTEGER, data TEXT NOT NULL,
                classification TEXT NOT NULL, manual INTEGER DEFAULT 0,
                PRIMARY KEY(account, source, id)
            );
            CREATE TABLE IF NOT EXISTS topics (
                account INTEGER, target INTEGER, name TEXT, random INTEGER NOT NULL,
                id INTEGER, attempted INTEGER DEFAULT 0, PRIMARY KEY(account, target, name)
            );
            CREATE TABLE IF NOT EXISTS sends (
                account INTEGER, source INTEGER, target INTEGER, id INTEGER,
                random INTEGER NOT NULL, topic INTEGER, status TEXT NOT NULL, dest INTEGER,
                note TEXT DEFAULT '', result TEXT, baseline INTEGER, attempted INTEGER DEFAULT 0,
                snapshot TEXT, sent_category TEXT,
                PRIMARY KEY(account, source, target, id)
            );
            CREATE TABLE IF NOT EXISTS runs (
                account INTEGER, source INTEGER, target INTEGER, mode TEXT,
                completed INTEGER DEFAULT 0, verified INTEGER DEFAULT 0,
                PRIMARY KEY(account, source, target)
            );
            CREATE TABLE IF NOT EXISTS rules (
                account INTEGER, source INTEGER, name TEXT, terms TEXT NOT NULL DEFAULT '',
                replacement TEXT, PRIMARY KEY(account, source, name)
            );
            CREATE TABLE IF NOT EXISTS cooldown (
                account INTEGER PRIMARY KEY, until REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scan_ranges (
                account INTEGER, source INTEGER, span TEXT, high INTEGER DEFAULT 0,
                lower_bound INTEGER, upper_bound INTEGER, cursor INTEGER, scanned_at TEXT,
                PRIMARY KEY(account, source, span)
            );
            CREATE TABLE IF NOT EXISTS ocr_cache (
                account INTEGER, source INTEGER, cache_key TEXT, content TEXT NOT NULL,
                PRIMARY KEY(account, source, cache_key)
            );
            CREATE TABLE IF NOT EXISTS active_ranges (
                account INTEGER, source INTEGER, span TEXT,
                PRIMARY KEY(account, source)
            );
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT);
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS pair_topic_options (
                account INTEGER, source INTEGER, target INTEGER, mode TEXT NOT NULL, minimum INTEGER NOT NULL,
                PRIMARY KEY(account, source, target)
            );
            CREATE TABLE IF NOT EXISTS reclass_operations (
                id TEXT PRIMARY KEY, account INTEGER NOT NULL, source INTEGER NOT NULL, target INTEGER NOT NULL,
                created TEXT NOT NULL, changed TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1, data TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_reclass
                ON reclass_operations(account, source, target) WHERE active=1;
            COMMIT;
        """)

    def upgrade_backup(self, path):
        tables = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables or "reclass_operations" in tables or str(path) == ":memory:":
            return
        path = Path(path)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%fZ")
        backup = path.with_name(f"{path.stem}.pre-v1.1.1-{stamp}.sqlite")
        with backup.open("xb"):
            pass
        self.backup(backup)
        with closing(sqlite3.connect(backup)) as verified:
            if verified.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("SQLite 升級前備份驗證失敗，已停止升級。")

    def topic_options(self, scope, target_id=None):
        row = self.db.execute(
            "SELECT mode,minimum FROM pair_topic_options WHERE (account,source,target)=(?,?,?)",
            (*scope, target_id),
        ).fetchone() if target_id else None
        if row:
            return tuple(row)
        return self.setting(f"topic-mode:{scope}") or "geo-kind", int(self.setting(f"topic-min:{scope}") or "1")

    def save_topic_options(self, scope, target_id, mode, minimum):
        if mode not in {"geo-kind", "country", "city", "kind", "geo", "custom"} or not 1 <= minimum <= 1000:
            raise ValueError("分類設定無效。")
        if target_id is None:
            self.set_setting(f"topic-mode:{scope}", mode)
            self.set_setting(f"topic-min:{scope}", str(minimum))
            return
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO pair_topic_options VALUES (?,?,?,?,?)",
                            (*scope, target_id, mode, minimum))

    def scan_state(self, scope):
        row = self.db.execute("SELECT high, ready FROM scans WHERE account=? AND source=?", scope).fetchone()
        return tuple(row) if row else (0, 0)

    def scan_ready(self, scope, high, ready):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO scans VALUES (?, ?, ?, ?)", (*scope, high, ready))

    def range_state(self, scope, span):
        return self.db.execute("SELECT * FROM scan_ranges WHERE (account,source,span)=(?,?,?)",
                               (*scope, span)).fetchone()

    def start_range(self, scope, span, low, high):
        with self.db:
            self.db.execute("""
                INSERT INTO scan_ranges (account,source,span,lower_bound,upper_bound,cursor) VALUES (?,?,?,?,?,?)
                ON CONFLICT(account,source,span) DO UPDATE SET lower_bound=excluded.lower_bound,
                  upper_bound=excluded.upper_bound,cursor=excluded.cursor
            """, (*scope, span, low, high, high))

    def finish_range(self, scope, span, upper, scanned_at):
        with self.db:
            self.db.execute("""
                UPDATE scan_ranges SET high=max(high,?),cursor=NULL,scanned_at=?
                WHERE (account,source,span)=(?,?,?)
            """, (upper, scanned_at, *scope, span))
            self.db.execute("INSERT OR REPLACE INTO active_ranges VALUES (?,?,?)", (*scope, span))

    def current_range(self, scope):
        row = self.db.execute("SELECT span FROM active_ranges WHERE (account,source)=(?,?)", scope).fetchone()
        return unpack(row[0]) if row else (None, None)

    def count(self, scope):
        return self.db.execute("SELECT count(*) FROM messages WHERE (account,source)=(?,?)", scope).fetchone()[0]

    def ocr(self, scope, key):
        row = self.db.execute("SELECT content FROM ocr_cache WHERE (account,source,cache_key)=(?,?,?)",
                              (*scope, key)).fetchone()
        return row[0] if row else None

    def cache_ocr(self, scope, key, text):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO ocr_cache VALUES (?,?,?,?)", (*scope, key, text))

    def clear_ocr(self, scope):
        with self.db:
            self.db.execute("DELETE FROM ocr_cache WHERE (account,source)=(?,?)", scope)
            for row in self.db.execute("SELECT id,data FROM messages WHERE (account,source)=(?,?)", scope):
                data = unpack(row["data"])
                for key in ("OCR", "OCR裝置", "OCR版本"):
                    data["evidence"].pop(key, None)
                self.db.execute("UPDATE messages SET data=? WHERE (account,source,id)=(?,?,?)",
                                (dump(data), *scope, row["id"]))

    def ingest(self, scope, items, checkpoint=None):
        with self.db:
            self.db.executemany("""
                INSERT INTO messages (account,source,id,data,classification) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (account,source,id) DO UPDATE SET data=excluded.data,
                classification=CASE WHEN messages.manual=0 THEN excluded.classification ELSE messages.classification END
            """, ((*scope, msg.id, dump(msg.data()), dump(asdict(label))) for msg, label in items))
            if checkpoint:
                span, cursor = checkpoint
                self.db.execute("UPDATE scan_ranges SET cursor=? WHERE (account,source,span)=(?,?,?)",
                                (cursor, *scope, span))

    def message(self, scope, mid):
        row = self.db.execute("SELECT data FROM messages WHERE (account,source,id)=(?,?,?)",
                              (*scope, mid)).fetchone()
        return Message(**unpack(row["data"])) if row else None

    def items(self, scope, pair=None):
        target = pair[2] if pair else None
        rows = self.db.execute("""
            SELECT m.data, m.classification, m.manual, s.status, s.dest, s.note, s.result, s.topic, s.snapshot, s.sent_category, s.random
            FROM messages m LEFT JOIN sends s
            ON (m.account,m.source,m.id,s.target)=(s.account,s.source,s.id,?)
            WHERE m.account=? AND m.source=? ORDER BY m.id
        """, (target, *scope))
        return [(Message(**unpack(r["data"])), Classification(**unpack(r["classification"])),
                 dict(r)) for r in rows]

    def labels(self, scope, ids, label):
        with self.db:
            self.db.executemany("""
                UPDATE messages SET classification=?, manual=1 WHERE account=? AND source=? AND id=?
            """, ((dump(asdict(label)), *scope, mid) for mid in ids))

    def rules(self, scope):
        return {r["name"]: (r["terms"], r["replacement"]) for r in self.db.execute(
            "SELECT name,terms,replacement FROM rules WHERE account=? AND source=?", scope)}

    def save_rule(self, scope, name, terms, replacement=None):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO rules VALUES (?,?,?,?,?)",
                            (*scope, name, terms, replacement))

    def total_sent(self, pair):
        return self.db.execute(
            "SELECT count(*) FROM sends WHERE (account,source,target)=(?,?,?) AND status='sent'", pair,
        ).fetchone()[0]

    def topic(self, account, target, name):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO topics (account,target,name,random) VALUES (?,?,?,?)",
                            (account, target, name, token()))
        return self.db.execute("SELECT * FROM topics WHERE account=? AND target=? AND name=?",
                               (account, target, name)).fetchone()

    def topic_done(self, account, target, name, topic):
        with self.db:
            self.db.execute("UPDATE topics SET id=? WHERE account=? AND target=? AND name=?",
                            (topic, account, target, name))

    def topic_attempt(self, account, target, name, attempted):
        with self.db:
            self.db.execute("UPDATE topics SET attempted=? WHERE account=? AND target=? AND name=?",
                            (attempted, account, target, name))

    def get_run(self, pair):
        return self.db.execute("SELECT * FROM runs WHERE (account,source,target)=(?,?,?)", pair).fetchone()

    def deliveries(self, pair, ids):
        return [self.db.execute("SELECT * FROM sends WHERE (account,source,target,id)=(?,?,?,?)",
                                (*pair, mid)).fetchone() for mid in ids]

    def reserve(self, pair, messages, name, topic, baseline):
        with self.db:
            self.db.executemany("""
                INSERT INTO sends (account,source,target,id,random,topic,status,baseline,attempted,snapshot,sent_category)
                VALUES (?,?,?,?,?,?, 'uncertain', ?,?,?,?)
                ON CONFLICT(account,source,target,id) DO UPDATE SET
                  status='uncertain', topic=excluded.topic, baseline=excluded.baseline,
                  attempted=excluded.attempted,note='',result=NULL,
                  snapshot=excluded.snapshot,sent_category=excluded.sent_category
                WHERE sends.status IN ('failed', 'blocked')
            """, ((*pair, msg.id, token(), topic, baseline, int(time.time()), dump(msg.data()), name)
                  for msg in messages))
        return self.deliveries(pair, [msg.id for msg in messages])

    def outcome(self, pair, ids, status, note="", mappings=None):
        with self.db:
            for mid in ids:
                dest = mappings.get(mid) if mappings else None
                self.db.execute("""
                    INSERT INTO sends (account,source,target,id,random,status,note,dest) VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(account,source,target,id) DO UPDATE SET
                    status=excluded.status,note=excluded.note,dest=coalesce(excluded.dest,sends.dest),
                    result=NULL
                """, (*pair, mid, token(), status, note, dest))

    def clear_results(self, pair):
        with self.db:
            self.db.execute("UPDATE sends SET result=NULL WHERE (account,source,target)=(?,?,?)", pair)

    def results(self, pair, results):
        with self.db:
            self.db.executemany("UPDATE sends SET result=? WHERE (account,source,target,id)=(?,?,?,?)",
                                [(dump(result), *pair, mid) for mid, result in results.items()])

    def run(self, pair, mode):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO runs (account,source,target,mode) VALUES (?,?,?,?)",
                            (*pair, mode))
        row = self.db.execute("SELECT * FROM runs WHERE (account,source,target)=(?,?,?)", pair).fetchone()
        if row["mode"] != mode:
            raise ValueError("此來源與目的地組合曾用於另一種搬移模式。")

    def run_finished(self, pair, completed, verified):
        with self.db:
            self.db.execute("UPDATE runs SET completed=?,verified=? WHERE (account,source,target)=(?,?,?)",
                            (completed, verified, *pair))

    def mode_ok(self, pair, mode):
        for row in self.db.execute("SELECT source,target,mode FROM runs WHERE account=?", pair[:1]):
            if row["mode"] == mode:
                continue
            if set(pair[1:]) & {row["source"], row["target"]}:
                raise ValueError("測試與正式搬移需使用完全獨立的來源頻道及目的地群組。")

    def can_live(self, pair):
        self.mode_ok(pair, "live")
        return self.db.execute("""
            SELECT 1 FROM runs WHERE account=? AND mode=? AND completed=1 AND verified=1
              AND source NOT IN (?,?) AND target NOT IN (?,?)
        """, (pair[0], TEST, *pair[1:], *pair[1:])).fetchone() is not None

    def flood(self, account, seconds):
        with self.db:
            self.db.execute("""
                INSERT INTO cooldown VALUES (?,?) ON CONFLICT(account) DO UPDATE SET
                until=max(cooldown.until,excluded.until)
            """, (account, time.time() + seconds))

    def wait_until(self, account):
        row = self.db.execute("SELECT until FROM cooldown WHERE account=?", (account,)).fetchone()
        return row[0] if row else 0

    def setting(self, name):
        row = self.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return row[0] if row else ""

    def set_setting(self, name, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (name, value))

    def backup(self, path: Path):
        with closing(sqlite3.connect(path)) as destination:
            self.db.backup(destination)

"""把官方回执、事件游标与已发设路操作保存在当前实例私有目录中。"""
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import quote


def encode(item):
    return json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(item):
    return hashlib.sha256(encode(item).encode("utf-8")).hexdigest()


class Journal:
    def __init__(self, directory, start):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.directory / "official.sqlite3", timeout=20, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS calls (ordinal INTEGER PRIMARY KEY, record TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                ordinal INTEGER PRIMARY KEY, identity TEXT UNIQUE NOT NULL, payload TEXT NOT NULL,
                received_us INTEGER NOT NULL, handled INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, receipt TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS writes (
                id TEXT PRIMARY KEY, service TEXT NOT NULL, body TEXT NOT NULL,
                state TEXT NOT NULL, acknowledgement TEXT, readback TEXT, prior TEXT);
        """)
        identity = {"instance": start["instanceId"], "t0TsUs": start["t0TsUs"]}
        with self.db:
            prior = self.db.execute("SELECT value FROM metadata WHERE name='identity'").fetchone()
            if prior and json.loads(prior[0]) != identity:
                raise ValueError("回执目录已经属于另一实例")
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES('identity',?)", (encode(identity),))
        self.instance = identity["instance"]
        self.last_complete_poll = None

    def note_poll(self, complete):
        with self.lock:
            self.last_complete_poll = time.monotonic() if complete else None

    def recent_complete_poll(self):
        with self.lock:
            return self.last_complete_poll is not None and time.monotonic() - self.last_complete_poll <= 10

    def record(self, row):
        with self.lock, self.db:
            self.db.execute("INSERT INTO calls(record) VALUES(?)", (encode(row),))

    def last_call_ordinal(self):
        with self.lock:
            return self.db.execute("SELECT coalesce(max(ordinal), 0) FROM calls").fetchone()[0]

    def bound_reads(self, after, detail, path):
        return {"afterCall": after, "throughCall": self.last_call_ordinal(),
                "detailSha256": digest(detail), "pathSha256": digest(path)}

    def request_at_dispatch(self, sid, body):
        """从早期工单的原始提案找回请求约束。"""
        with self.lock:
            for (raw,) in self.db.execute("SELECT receipt FROM orders ORDER BY rowid DESC"):
                receipt = json.loads(raw)
                for action in receipt["actions"]:
                    if action.get("service") == sid and action.get("body") == body:
                        snap = action.get("admissionSnapshot", receipt["snapshot"])
                        return snap["requests"].get(sid)
        return None

    def recorded_acceptance(self, sid, body):
        """恢复在 HTTP 回包已落盘、写入状态尚未来得及更新时中断的原请求。"""
        from urllib.parse import quote
        with self.lock:
            rows = self.db.execute(
                "SELECT record FROM calls WHERE json_extract(record,'$.operation')=? ORDER BY ordinal",
                (body["requestId"],))
            for (raw,) in rows:
                call = json.loads(raw)
                reply = call.get("reply") or {}
                data = reply.get("data") or {}
                if (call.get("method") == "POST" and call.get("agent") == "b03-rc"
                        and call.get("resource") == "/services/" + quote(sid, safe="") + "/path"
                        and call.get("body") == body and reply.get("code") == 0
                        and type(reply.get("tsUs")) is int and isinstance(data, dict) and data.get("result") == "accepted" and data.get("pathId")):
                    return reply
        return None

    def opening_roster(self, observed):
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES('opening_roster',?)", (encode(sorted(observed)),))
            value = self.db.execute("SELECT value FROM metadata WHERE name='opening_roster'").fetchone()[0]
        return set(json.loads(value))

    def cursor(self):
        with self.lock:
            val = self.db.execute("SELECT value FROM metadata WHERE name='cursor'").fetchone()
        return int(val[0]) if val else 0

    def store_page(self, events, cursor):
        received = time.time_ns() // 1000
        with self.lock, self.db:
            if cursor < self.cursor():
                raise ValueError("官方事件游标倒退")
            for e in events:
                if e.get("payload", {}).get("instanceId") not in (None, self.instance):
                    raise ValueError("收到其他实例的事件")
                self.db.execute("INSERT OR IGNORE INTO events(identity,payload,received_us) VALUES(?,?,?)",
                                (digest(e), encode(e), received))
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES('cursor',?)", (str(cursor),))

    def pending(self):
        with self.lock:
            rows = self.db.execute("SELECT ordinal,payload FROM events WHERE handled=0 ORDER BY ordinal").fetchall()
        return [(r[0], json.loads(r[1])) for r in rows]

    def done(self, ordinals):
        with self.lock, self.db:
            self.db.executemany("UPDATE events SET handled=1 WHERE ordinal=?", ((x,) for x in ordinals))

    def order(self, work_id, receipt):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO orders VALUES(?,?)", (work_id, encode(receipt)))
            if receipt.get("afterReadbackSettlements"):
                from official_followup import settle
                settle(self.db, work_id, receipt["afterReadbackSettlements"])

    def confirmed_followups(self):
        from official_followup import ready
        with self.lock:
            return ready(self.db)

    def prior_path(self, operation):
        with self.lock:
            row = self.db.execute("SELECT prior FROM writes WHERE id=?", (operation,)).fetchone()
        return json.loads(row[0]) if row and row[0] else []

    def intent(self, service, body, *, prior):
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO writes(id,service,body,state,prior) VALUES(?,?,?,'intent',?)",
                            (body["requestId"], service, encode(body), encode(prior)))
            row = self.db.execute("SELECT * FROM writes WHERE id=?", (body["requestId"],)).fetchone()
            if row["service"] != service or row["body"] != encode(body):
                raise ValueError("同一 requestId 对应的设路意图发生变化")
        return dict(row)

    def mark_write(self, operation, state, *, acknowledgement=None, readback=None):
        with self.lock, self.db:
            self.db.execute("""UPDATE writes SET state=?,acknowledgement=coalesce(?,acknowledgement),
                               readback=coalesce(?,readback) WHERE id=?""",
                            (state, encode(acknowledgement) if acknowledgement is not None else None,
                             encode(readback) if readback is not None else None, operation))

    def unresolved(self):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM writes WHERE state IN ('intent','dispatched','accepted','unconfirmed') ORDER BY rowid")]

    def first_match(self, sid, since, path_id, links):
        relative = "/services/" + quote(sid, safe="") + "/path"
        with self.lock:
            records = self.db.execute("""SELECT ordinal,record FROM calls WHERE json_extract(record,'$.resource')=?
                AND json_extract(record,'$.method')='GET' AND json_extract(record,'$.reply.code')=0
                AND json_extract(record,'$.reply.tsUs')>=? ORDER BY ordinal""", (relative, since))
            for sequence, data in records:
                row = json.loads(data)["reply"]
                path = row["data"]
                segments = path.get("segments") or []
                if (path.get("serviceId") == sid and path.get("source") == "agent" and path.get("pathId") == path_id
                        and all(q.get("type") == "link" for q in segments) and [q.get("id") for q in segments] == list(links)):
                    return {"call": sequence, "tsUs": row["tsUs"]}
        return None

    def counts(self):
        with self.lock:
            return {table: self.db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                    for table in ("events", "calls", "orders", "writes")}

    def close(self):
        self.db.close()


def poll_page(client, journal, *, limit=100, max_limit=6400):
    """包含游标微秒的重叠读取。若服务端截断同刻事件，保留旧游标并显式报告。"""
    cursor = journal.cursor()
    since = max(0, cursor - 1)
    saturated = None
    while True:
        reply = client.get(f"/events?sinceTsUs={since}&limit={limit}")
        if reply["code"] != 0:
            journal.note_poll(False)
            return reply["code"]
        data = reply["data"]
        events = data["events"]
        next_cursor = data["nextSinceTsUs"]
        if not isinstance(events, list) or type(next_cursor) is not int:
            raise ValueError("事件页缺少列表或整数游标")
        stamps = [e.get("tsUs") for e in events]
        if any(type(stamp) is not int for stamp in stamps):
            raise ValueError("事件缺少整数微秒时刻")
        # 官方按产生顺序返回；并行产生的事件时钟可能交错，末条时刻可低于页内最大值。
        if stamps and max(stamps) > next_cursor and stamps[-1] != next_cursor:
            raise ValueError("事件时刻与服务端游标不符")
        if saturated is not None and len(events) <= len(saturated) and [digest(e) for e in events] == saturated:
            raise RuntimeError("同刻事件页被固定上限截断，保留原游标以便重试")
        if not events:
            journal.store_page([], max(cursor, next_cursor))
            journal.note_poll(True)
            return 0
        if len(events) >= limit:
            journal.note_poll(False)
            # 先完整保存已送达的事件，游标只推进到官方续页位置之前的时刻。
            # 边界上的同刻事件和乱序尾部可以重读，日志按内容身份去重。
            earlier = [stamp for stamp in stamps if stamp < next_cursor]
            if earlier and max(earlier) > cursor:
                journal.store_page(events, max(earlier))
                return 0
            if limit >= max_limit:
                raise RuntimeError("同一微秒的事件超过可证明完整的单页长度")
            saturated = [digest(e) for e in events]
            limit = min(2 * limit, max_limit)
            continue
        journal.store_page(events, max(cursor, next_cursor))
        journal.note_poll(True)
        return 0

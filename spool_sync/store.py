"""SQLite state: which prints are already deducted (the journal) and which alerts were sent."""
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
create table if not exists meta (k text primary key, v text);
create table if not exists handled (
    task_id integer primary key,
    at text not null,          -- when spool-sync handled it (UTC ISO)
    status integer,            -- Bambu task status: 2 finished, 3 failed/aborted
    title text,
    spool_id integer,
    grams real,                -- deducted (0 when nothing was deducted)
    before integer,
    after integer,
    note text
);
create table if not exists alerts (key text primary key, sent_at real not null);
-- last seen state of every spool, and every change seen (answers "what did I set there?")
create table if not exists spool_snap (
    spool_id integer primary key, net integer, in_printer integer, depleted integer, updated_at integer
);
create table if not exists spool_hist (
    seen_at text not null, spool_id integer, net integer, in_printer integer, depleted integer,
    updated_at integer, source text      -- 'cloud' = seen changed, 'deduct' / 'restore' = written by us
);
-- what the printer itself reported over MQTT (external slot vt_tray, print state), to line up with spool_hist
create table if not exists events (at text not null, serial text, kind text, detail text);
"""
# added later: the whole spool object, and which of its fields changed (inPrinter does not bump updatedAt)
MIGRATIONS = ("alter table spool_snap add column raw text", "alter table spool_hist add column raw text",
              "alter table spool_hist add column changes text")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def diff(old, new):
    """'field a→b, …' for the fields that differ between two dicts."""
    keys = list(new) + [k for k in old if k not in new]
    return ", ".join(f"{k} {old.get(k)!r}→{new.get(k)!r}" for k in keys if old.get(k) != new.get(k))


class Store:
    def __init__(self, path: Path, any_thread=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=not any_thread)  # MQTT callbacks: paho's thread
        self.db.executescript(SCHEMA)
        cols = {(tbl, r[1]) for tbl in ("spool_snap", "spool_hist")
                for r in self.db.execute(f"pragma table_info({tbl})")}
        for m in MIGRATIONS:
            tbl, col = m.split()[2], m.split()[5]
            if (tbl, col) not in cols:
                self.db.execute(m)
        self.db.commit()

    # cursor: prints that started before it are never touched (history stays as it is)
    def since(self):
        row = self.db.execute("select v from meta where k='since'").fetchone()
        return row[0] if row else None

    def set_since(self, iso):
        with self.db:
            self.db.execute("insert or replace into meta values ('since', ?)", (iso,))

    def is_handled(self, task_id):
        return self.db.execute("select 1 from handled where task_id=?", (task_id,)).fetchone() is not None

    def add_handled(self, task_id, status, title, spool_id, grams, before, after, note=""):
        with self.db:
            self.db.execute("insert into handled values (?,?,?,?,?,?,?,?,?)", (
                task_id, now_iso(),
                status, title, spool_id, grams, before, after, note))

    def journal(self, n):
        return self.db.execute(
            "select at, task_id, status, title, spool_id, grams, before, after, note "
            "from handled order by at desc limit ?", (n,)).fetchall()

    # alerts: send once, or again after `every` seconds while the problem lasts
    def alert_due(self, key, every=None):
        row = self.db.execute("select sent_at from alerts where key=?", (key,)).fetchone()
        return row is None or (every is not None and time.time() - row[0] >= every)

    def alert_sent(self, key):
        with self.db:
            self.db.execute("insert or replace into alerts values (?, ?)", (key, time.time()))

    def alert_clear(self, key):
        with self.db:
            self.db.execute("delete from alerts where key=?", (key,))

    def alert_exists(self, key):
        return self.db.execute("select 1 from alerts where key=?", (key,)).fetchone() is not None

    # spool snapshots
    def snap(self, spool_id):
        row = self.db.execute("select net, in_printer, depleted, updated_at, raw from spool_snap where spool_id=?",
                              (spool_id,)).fetchone()
        if not row:
            return None
        d = dict(zip(("net", "in_printer", "depleted", "updated_at", "raw"), row))
        d["raw"] = json.loads(d["raw"]) if d["raw"] else None
        return d

    def save_snap(self, s, source="cloud"):
        """Remember spool s; log it to spool_hist (with the changed fields) when anything in it changed."""
        cur = (int(s.get("netWeight") or 0), int(bool(s.get("inPrinter"))), int(bool(s.get("depleted"))),
               int(s.get("updatedAt") or 0))
        prev = self.snap(s["id"])
        old = (prev["net"], prev["in_printer"], prev["depleted"], prev["updated_at"]) if prev else None
        if prev and prev["raw"] is not None:
            changed = prev["raw"] != s
        else:  # first sight, or a snapshot from before raw was kept
            changed = old != cur
        raw = json.dumps(s, ensure_ascii=False, sort_keys=True)
        with self.db:
            self.db.execute("insert or replace into spool_snap values (?,?,?,?,?,?)", (s["id"], *cur, raw))
            if changed:
                changes = diff(prev["raw"], s) if prev and prev["raw"] is not None else ("new" if not prev else "")
                self.db.execute("insert into spool_hist values (?,?,?,?,?,?,?,?,?)",
                                (now_iso(), s["id"], *cur, source, raw, changes))

    def history(self, spool_id=None, n=30):
        q = "select seen_at, spool_id, net, in_printer, depleted, updated_at, source, changes from spool_hist"
        args = ()
        if spool_id:
            q, args = q + " where spool_id=?", (spool_id,)
        return self.db.execute(q + " order by rowid desc limit ?", (*args, n)).fetchall()

    def loaded_at(self, serial, when):
        """Ids of the spools Filament Manager had in printer `serial` as of the last pass at or before `when`
        (UTC ISO), or None when the service has no record that old. Rows from before raw was kept carry no
        devId and count for any printer."""
        rows = self.db.execute(
            "select h.spool_id, h.in_printer, h.raw from spool_hist h join ("
            "  select spool_id, max(rowid) r from spool_hist where seen_at <= ? group by spool_id"
            ") last on h.rowid = last.r", (when,)).fetchall()
        if not rows:
            return None
        return [sid for sid, inp, raw in rows
                if inp and (raw is None or json.loads(raw).get("devId") == serial)]

    # printer events from MQTT
    def add_event(self, serial, kind, detail):
        with self.db:
            self.db.execute("insert into events values (?,?,?,?)", (now_iso(), serial, kind, detail))

    def events(self, n=30):
        return self.db.execute("select at, serial, kind, detail from events order by rowid desc limit ?",
                               (n,)).fetchall()

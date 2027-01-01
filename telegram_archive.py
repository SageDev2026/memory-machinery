#!/usr/bin/env python3
"""telegram_archive.py — a searchable chat archive.

Folds Telegram Desktop HTML exports into one SQLite database (FTS5) where
every message is a single searchable row. The HTML files stay where they
are; this builds the card catalog.

Build:  python3 telegram_archive.py build --exports DIR [DIR ...] [--db PATH]
Stats:  python3 telegram_archive.py stats [--db PATH]
Search: python3 telegram_archive.py search "query" [--room SUBSTR]
        [--from SUBSTR] [--limit N] [--exact] [--db PATH]

Design note: ingestion is a hands-on operation by convention — the build is
run deliberately when new exports arrive, never scheduled behind anyone's
back. The database is the raw tape: nothing here re-explains or summarizes;
it just keeps the words findable.
"""
import argparse
import hashlib
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

MEDIA_CLASSES = (
    "media_wrap", "photo_wrap", "video_file_wrap", "animated_wrap",
    "sticker", "voice_message", "game", "poll", "location",
)

DATE_TITLE_RE = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2}):(\d{2})(?:\s+UTC([+-])(\d{2}))?"
)


def parse_date(title):
    """'31.05.2026 20:24:32 UTC-04:00' -> ISO UTC string (or None)."""
    if not title:
        return None
    m = DATE_TITLE_RE.search(title)
    if not m:
        return None
    d, mo, y, hh, mm, ss, sign, off = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss))
    except ValueError:
        return None
    if sign:
        # UTC = local − offset: "UTC-05:00" (EST) adds 5h; "UTC+02:00" subtracts 2h
        dt -= timedelta(hours=int(off or 0)) * (1 if sign == "+" else -1)
    return dt.replace(tzinfo=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class ExportParser(HTMLParser):
    """Walk one Telegram Desktop messages*.html file, yield message dicts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.room = None
        self.msgs = []
        self._cur = None          # current message dict
        self._mode = None         # None | 'room' | 'sender' | 'text' | 'service' | 'reply'
        self._depth = 0           # div depth inside current capture
        self._buf = None          # data buffer for the active capture
        self._sender_seen = False # has this message div had a from_name?
        self._media_marks = []

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            a = dict(attrs)
            cls = a.get("class", "")
            if self._mode in ("room", "sender", "text", "service", "reply"):
                self._depth += 1
                return
            if "page_header" in cls:
                self._mode = "room"
                self._depth = 0
                return
            if "message" in cls and ("default" in cls or "service" in cls):
                self.finish_message()  # flush the previous message before starting a new one
                self._cur = {
                    "sender": None, "date_title": None, "reply": None,
                    "forwarded_from": None, "parts": [], "service": "service" in cls,
                }
                self._sender_seen = False
                return
            if self._cur is None:
                return
            if "from_name" in cls:
                self._mode = "sender"
                self._depth = 0
            elif "reply_to" in cls:
                self._mode = "reply"
                self._depth = 0
            elif any(m in cls for m in MEDIA_CLASSES):
                mark = ("[sticker]" if "sticker" in cls else
                        "[photo]" if "photo_wrap" in cls else
                        "[video]" if ("video_file_wrap" in cls or "animated_wrap" in cls) else
                        "[voice]" if "voice_message" in cls else "[media]")
                if not self._media_marks or self._media_marks[-1] != mark:
                    self._cur["parts"].append(mark)
                    self._media_marks.append(mark)
            elif "date" in cls and a.get("title"):
                self._cur["date_title"] = a["title"]
            elif "body" in cls and "details" in cls and self._cur and self._cur.get("service"):
                self._mode = "service"
                self._depth = 0
            elif "text" in cls and "details" not in cls:
                self._mode = "text"
                self._depth = 0

    def handle_startendtag(self, tag, attrs):
        pass  # <br/> etc. handled by data conversion below

    def handle_endtag(self, tag):
        if tag != "div":
            return
        if self._mode in ("room", "sender", "text", "service", "reply"):
            if self._depth > 0:
                self._depth -= 1
                return
            self._close_capture()

    def _close_capture(self):
        mode, cur = self._mode, self._cur
        text = re.sub(r"\s+", " ", " ".join(self._buf)).strip() if getattr(self, "_buf", None) else ""
        self._mode = None
        self._buf = None
        if mode == "room" and self.room is None:
            self.room = text or None
        elif mode == "sender" and cur is not None:
            if self._sender_seen:
                if not cur["forwarded_from"]:
                    cur["forwarded_from"] = text
            else:
                cur["sender"] = text or None
                self._sender_seen = True
        elif mode == "reply" and cur is not None:
            cur["reply"] = text
        elif mode == "text" and cur is not None:
            if text:
                cur["parts"].append(text)
                self._media_marks.clear()
        elif mode == "service" and cur is not None:
            if text:
                cur["parts"].append(text)
        elif mode == "room":
            pass  # duplicate header in a later chunk; keep first

    def handle_data(self, data):
        if self._mode in ("room", "sender", "text", "service", "reply"):
            if self._buf is None:
                self._buf = []
            self._buf.append(data)

    def handle_entityref(self, name):  # only fires if convert_charrefs were off
        pass

    def finish_message(self):
        cur = self._cur
        self._cur = None
        self._media_marks = []
        if cur is None:
            return
        text = "\n".join(p for p in cur["parts"] if p).strip()
        ts = parse_date(cur["date_title"])
        self.msgs.append({
            "sender": cur["sender"],
            "ts_utc": ts,
            "ts_orig": cur["date_title"],
            "reply": cur["reply"],
            "forwarded_from": cur["forwarded_from"],
            "service": cur["service"],
            "text": text,
        })


def iter_message_files(shelves):
    """Yield (room_hint_dir, file_path) for every messages*.html on the shelves."""
    for shelf in shelves:
        if not shelf.is_dir():
            continue
        for f in sorted(shelf.rglob("messages*.html")):
            rel = f.relative_to(shelf)
            # room dir = first path component (or the shelf itself for loose files)
            room_dir = rel.parts[0] if len(rel.parts) > 1 else "__loose__"
            yield shelf / room_dir, f


def header_room(path):
    """Read the chat name from a messages.html header, if present."""
    head = path.read_text(encoding="utf-8", errors="replace")[:20000]
    m = re.search(r'class="text bold">([^<]+)<', head)
    if not m:
        # single-chat pages can nest it differently; try the <title>
        m2 = re.search(r"<title>([^<]+)</title>", head)
        return m2.group(1).strip() if m2 else None
    return m.group(1).strip()


def build(exports, db_path):
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for old in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
        if old.exists():
            old.unlink()
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE messages(
            id INTEGER PRIMARY KEY,
            room TEXT, ts_utc TEXT, ts_orig TEXT,
            sender TEXT, reply TEXT, forwarded_from TEXT,
            service INTEGER, text TEXT, src TEXT
        );
        CREATE INDEX idx_messages_room_ts ON messages(room, ts_utc);
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            text, sender, room, content='messages', content_rowid='id'
        );
        CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, text, sender, room)
            VALUES (new.id, new.text, new.sender, new.room);
        END;
        CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, text, sender, room)
            VALUES ('delete', old.id, old.text, old.sender, old.room);
        END;
        """
    )

    # Pass 1: resolve room names per export dir (headers live in messages.html).
    room_of_dir = {}
    files_by_dir = {}
    for room_dir, f in iter_message_files([Path(p) for p in exports]):
        files_by_dir.setdefault(room_dir, []).append(f)
    for room_dir, files in files_by_dir.items():
        name = None
        for f in files:  # messages.html (no number) sorts first and holds the header
            name = header_room(f)
            if name:
                break
        if not name or name.startswith("Telegram"):
            name = room_dir.name if room_dir.name != "__loose__" else None
        room_of_dir[room_dir] = name or str(room_dir)

    # Pass 2: parse, dedupe, insert.
    seen = {}   # content key -> rowid, so re-downloaded copies collapse
    total, dupes = 0, 0
    n_files = sum(len(v) for v in files_by_dir.values())
    done = 0
    for room_dir, files in sorted(files_by_dir.items()):
        room = room_of_dir[room_dir]
        headered = room_dir.name != "__loose__"
        con.execute("BEGIN")
        for f in files:
            done += 1
            p = ExportParser()
            try:
                p.feed(f.read_text(encoding="utf-8", errors="replace"))
                p.finish_message()  # flush the file's last message
            except Exception as e:
                print(f"  !! parse error {f}: {e}", flush=True)
                continue
            if p.room and headered:
                room = p.room
            for m in p.msgs:
                total += 1
                if not m["text"] and not m["service"]:
                    continue
                key = (m["ts_utc"], m["sender"],
                       hashlib.md5(m["text"].encode("utf-8")).hexdigest())
                if key in seen:
                    dupes += 1
                    continue
                cur = con.execute(
                    "INSERT INTO messages(room, ts_utc, ts_orig, sender, reply,"
                    " forwarded_from, service, text, src)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (room, m["ts_utc"], m["ts_orig"], m["sender"], m["reply"],
                     m["forwarded_from"], int(m["service"]), m["text"], str(f)),
                ).lastrowid
                seen[key] = cur
            if done % 10 == 0 or done == n_files:
                print(f"  [{done}/{n_files} files] {total} messages seen, "
                      f"{len(seen)} indexed, {dupes} duplicate copies collapsed",
                      flush=True)
        con.execute("COMMIT")
    con.commit()
    print(f"BUILT: {len(seen)} messages indexed "
          f"({dupes} duplicate copies collapsed of {total} seen) -> {db_path}",
          flush=True)
    con.close()


def open_db(db_path):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def stats(db_path):
    con = open_db(db_path)
    print("ARCHIVE — rooms, counts, spans")
    for row in con.execute(
        "SELECT room, COUNT(*) n, MIN(ts_utc) a, MAX(ts_utc) b"
        " FROM messages GROUP BY room ORDER BY n DESC"
    ):
        print(f"  {row['n']:>7,}  {row['a'] or '?'} → {row['b'] or '?'}  {row['room']}")
    tot = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    print(f"  TOTAL: {tot:,} messages")
    con.close()


def do_search(args, db_path):
    con = open_db(db_path)
    q = f'"{args.query}"' if args.exact else args.query
    sql = (
        "SELECT m.* FROM messages_fts f JOIN messages m ON m.id = f.rowid"
        " WHERE messages_fts MATCH ?"
    )
    params = [q]
    if args.room:
        sql += " AND m.room LIKE ?"
        params.append(f"%{args.room}%")
    if args.sender:
        sql += " AND m.sender LIKE ?"
        params.append(f"%{args.sender}%")
    sql += " ORDER BY m.ts_utc LIMIT ?"
    params.append(args.limit)
    rows = con.execute(sql, params).fetchall()
    if not rows:
        print("no hits — but a terminated search proves nothing about absence;")
        print("try --exact off, another spelling, or another room.")
        return
    for r in rows:
        fwd = f" (forwarded from {r['forwarded_from']})" if r["forwarded_from"] else ""
        print(f"— {r['ts_utc'] or '?'} · {r['room']} · {r['sender'] or '?'}{fwd}")
        body = r["text"].replace("\n", " / ")
        print(f"  {body[:400]}")
        print()
    con.close()


def main():
    ap = argparse.ArgumentParser(description="searchable chat archive (Telegram HTML exports -> SQLite FTS5)")
    ap.add_argument("mode", choices=["build", "stats", "search"])
    ap.add_argument("query", nargs="?")
    ap.add_argument("--room")
    ap.add_argument("--from", dest="sender")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--exact", action="store_true")
    ap.add_argument("--db", default="archive.db", help="database path (default ./archive.db)")
    ap.add_argument("--exports", nargs="+", default=["./exports"],
                    help="folders of Telegram HTML exports for build (default ./exports)")
    args = ap.parse_args()
    if args.mode == "build":
        build(args.exports, args.db)
    elif args.mode == "stats":
        stats(args.db)
    else:
        if not args.query:
            sys.exit("search needs a query")
        do_search(args, args.db)


if __name__ == "__main__":
    main()

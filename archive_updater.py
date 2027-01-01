#!/usr/bin/env python3
"""archive_updater.py — keep the chat archive current with AI assistant transcripts.

Folds assistant-session transcripts (Claude Code .jsonl files) into the same
SQLite `messages` table telegram_archive.py builds — so desk conversations
become searchable family/project history alongside chat exports.

User + assistant TEXT blocks only; tool-call noise is skipped (words, not
machinery). Incremental: file manifest + content-hash dedupe.

Cron-safe by design: ingestion is carry-only — it makes no decisions, banks
nothing, and speaks as no one. Run it deliberately, or on a schedule you own.

Usage:
  python3 archive_updater.py --roots DIR [DIR ...] [--db PATH] [--manifest PATH]
"""
import argparse
import hashlib
import json
import os
import sqlite3
import time


def load_manifest(path):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def save_manifest(path, m):
    with open(path, "w") as f:
        json.dump(m, f, indent=1)


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS ingest_seen (
        content_hash TEXT PRIMARY KEY, ingested_at TEXT)""")
    db.commit()


def extract_text_blocks(line):
    try:
        obj = json.loads(line)
    except Exception:
        return
    msg = obj.get("message") or {}
    role = msg.get("role")
    ts = (obj.get("timestamp") or msg.get("timestamp") or "")[:19]
    content = msg.get("content")
    texts = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text", "").strip()
                if t and not t.startswith("<"):  # skip system-reminder payloads
                    texts.append(t)
    for t in texts:
        yield role, ts, t


def main():
    ap = argparse.ArgumentParser(description="fold assistant transcripts into the chat archive")
    ap.add_argument("--roots", nargs="+", required=True,
                    help="folders of .jsonl session transcripts")
    ap.add_argument("--db", default="archive.db")
    ap.add_argument("--manifest", default="ingest_manifest.json")
    ap.add_argument("--assistant-name", default="assistant",
                    help="sender label for assistant rows (default: assistant)")
    ap.add_argument("--user-name", default="user",
                    help="sender label for user rows (default: user)")
    args = ap.parse_args()

    db = sqlite3.connect(args.db)
    ensure_schema(db)
    manifest = load_manifest(args.manifest)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    total_new = 0

    for root in args.roots:
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            print(f"  (missing: {root})")
            continue
        label = os.path.basename(root.rstrip("/")) or "assistant"
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.endswith(".jsonl"):
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    st = os.stat(path)
                except Exception:
                    continue
                sig = f"{st.st_size}:{int(st.st_mtime)}"
                if manifest.get(path) == sig:
                    continue
                session = fn.replace(".jsonl", "")[:40]
                room = f"transcript:{label} · {session}"
                added = 0
                with open(path, "r", errors="ignore") as f:
                    for line in f:
                        for role, ts, text in extract_text_blocks(line):
                            if len(text) < 3:
                                continue
                            if role == "assistant":
                                speaker = args.assistant_name
                            elif role == "user":
                                speaker = args.user_name
                            else:
                                continue
                            ch = hashlib.sha1(
                                f"{room}|{speaker}|{ts}|{text}".encode()).hexdigest()
                            seen = db.execute(
                                "SELECT 1 FROM ingest_seen WHERE content_hash=?",
                                (ch,)).fetchone()
                            if seen:
                                continue
                            db.execute(
                                "INSERT INTO messages(room, ts_utc, ts_orig, sender, "
                                "reply, forwarded_from, service, text, src) "
                                "VALUES (?,?,?,?,NULL,NULL,0,?,?)",
                                (room, ts, ts, speaker, text[:4000], "assistant-jsonl"))
                            db.execute(
                                "INSERT OR IGNORE INTO ingest_seen(content_hash, ingested_at) "
                                "VALUES (?,?)", (ch, now))
                            added += 1
                manifest[path] = sig
                total_new += added
                print(f"  {room}: +{added}")

    db.commit()
    save_manifest(args.manifest, manifest)
    print(f"DONE: {total_new} new rows folded into the archive.")


if __name__ == "__main__":
    main()

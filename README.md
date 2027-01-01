# memory-machinery

**Searchable archives for chat exports and AI assistant transcripts.**
Two small tools, one SQLite database (SQLite FTS5), zero dependencies beyond
the standard library.

Born as a family project (christmas 2026: "wouldn't it be more helpful if
that was all in some searchable database?") and shared because the machinery
turned out to be useful far past the room it was built in.

## The tools

### telegram_archive.py — chat export archive

Folds Telegram Desktop HTML exports into one searchable database where every
message is a row (full-text search via FTS5).

```bash
python3 telegram_archive.py build --exports ./exports --db archive.db
python3 telegram_archive.py stats --db archive.db
python3 telegram_archive.py search "vindication" --db archive.db [--room X] [--from Y] [--exact]
```

Handles deduplication of re-downloaded export copies, room-name resolution
from export headers, UTC normalization from export date titles, and media
place-markers ([photo], [voice], [sticker]...).

### archive_updater.py — assistant transcript updater

Folds AI assistant session transcripts (Claude Code `.jsonl` files) into the
same database, so desk conversations become searchable history next to the
chat exports.

```bash
python3 archive_updater.py --roots ./session-projects --db archive.db \
    --assistant-name assistant --user-name user
```

Incremental (file manifest + content-hash dedupe), text blocks only (tool
noise skipped), and cron-safe by design: ingestion is carry-only — it makes
no decisions, banks nothing, and speaks as no one.

## Design notes

- **The database is the raw tape.** Nothing re-explains or summarizes — the
  tools keep words findable, exactly as said. Interpretation lives elsewhere.
- **The data stays home.** These tools are the machinery; the databases they
  build belong to whoever owns the conversations. This repo ships no data.
- **Search philosophy:** a terminated search proves nothing about absence —
  try another spelling before concluding something is lost.

## Rebuilding from nothing

1. `telegram_archive.py build --exports <folders> --db archive.db`
2. `archive_updater.py --roots <transcript-folders> --db archive.db`
3. Search.

## License

MIT — take it, wear it, make it fit.

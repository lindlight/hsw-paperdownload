"""Retention for web search records. Never remove files or edit the document catalog."""
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import date

from settings import digest
from .catalog import checksum, reference


LINKS = ("s2_pdf", "epmc_links", "oa_pdf_url", "pdf_hint_url")


def stamp_links(paper, day):
    for key in LINKS:
        if paper.get(key):
            paper.setdefault("link_dates", {}).setdefault(key, day)


def expire_links(paper, days, day):
    """Each provider has its own clock. Reading or copying a hit never renews it."""
    stamp_links(paper, day)
    timestamps = paper.get("link_dates", {})
    expired = 0
    for key in LINKS:
        if not days or not paper.get(key):
            continue
        if (date.fromisoformat(day) - date.fromisoformat(timestamps[key])).days >= days:
            paper.pop(key)
            timestamps.pop(key)
            if key == "pdf_hint_url":
                paper.pop("pdf_hint", None)
            expired += 1
    if not timestamps:
        paper.pop("link_dates", None)
    return expired


def sweep_links(db, days, day, *, apply=True, schema="main"):
    if not days:
        return 0
    count = 0
    changes = []
    for wid, raw, pdf in db.execute(f"SELECT id,paper,pdf FROM {schema}.records WHERE paper IS NOT NULL"):
        paper = json.loads(raw)
        before = dict(paper.get("link_dates", {}))
        expired = expire_links(paper, days, day)
        count += expired
        if apply and (expired or before != paper.get("link_dates", {})):
            if pdf in ("ready", "failed") and not any(paper.get(k) for k in ("available", "pmc_pdf", "pdf_hint")):
                pdf = "missing"
            changes.append((json.dumps(paper, ensure_ascii=False), pdf, wid))
    if changes:
        db.executemany(f"UPDATE {schema}.records SET paper=?,pdf=? WHERE id=?", changes)
    return count


def touch(db, qid, now=None):
    db.execute("CREATE TABLE IF NOT EXISTS query_activity(id TEXT PRIMARY KEY, touched INTEGER NOT NULL)")
    db.execute("INSERT OR REPLACE INTO query_activity VALUES(?,?)",
               (qid, int(time.time()) if now is None else now))


def legacy_safe(root, folder, owner, db):
    """Skip a task if its old PDF is the only known copy or its owner can't access the archive."""
    pdf = folder / "pdf"
    if pdf.is_symlink():
        return False
    for path in pdf.glob("*.pdf"):
        row = db.execute("SELECT paper FROM task.records WHERE id=?", (path.stem,)).fetchone()
        if not row or not row[0] or path.is_symlink():
            return False
        base = root / "literature"
        with closing(sqlite3.connect((base / "library.sqlite").as_uri() + "?mode=ro", uri=True)) as catalog:
            found = catalog.execute("SELECT sha FROM documents WHERE owner=? AND ref=?",
                                    (owner, reference(json.loads(row[0])))).fetchone()
        if not found or checksum(path) != found[0]:
            return False
        archived = base / "pdf" / found[0][:2] / (found[0] + ".pdf")
        if archived.is_symlink() or not archived.is_file() or checksum(archived) != found[0]:
            return False
    return True


def maintain(root, cfg, public, *, apply=False, now=None, delete_id=None):
    """Sweep expired queries or remove exactly one registered query in a transaction."""
    now = int(time.time()) if now is None else now
    day = date.fromtimestamp(now).isoformat()
    profile = "public" if public else "local"
    policy = cfg["cache"][profile]
    stats = dict(profile=profile, apply=apply, queries=0, expired=0, links=0, skipped=0)
    root = root.resolve()
    usage = root / "usage.sqlite"
    if not usage.is_file() or usage.is_symlink():
        return stats
    mode = "rw" if apply else "ro"
    original = digest(cfg["research"]["name"].strip())[:16]
    with closing(sqlite3.connect(usage.as_uri() + "?mode=" + mode, uri=True, timeout=3)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "queries" not in tables:
            return stats
        length = 56 if public else 24
        if delete_id is not None:
            ages = {}
            ids = [r[0] for r in db.execute("SELECT id FROM queries WHERE id=? AND length(id)=?",
                                            (delete_id, length))]
        else:
            ages = dict(db.execute("SELECT id,touched FROM query_activity")) if "query_activity" in tables else {}
            ids = [r[0] for r in db.execute("SELECT id FROM queries WHERE length(id)=?", (length,))]
        for qid in ids:
            if not re.fullmatch("[a-f0-9]+", qid):
                continue
            stats["queries"] += 1
            folder = root / digest("检索 · " + qid)[:16]
            path = folder / "library.sqlite"
            if folder.name == original or folder.is_symlink() or path.is_symlink():
                stats["skipped"] += 1
                continue
            # Legacy rows have no reliable last-use date. Grant a full interval on upgrade.
            expired = delete_id is not None or bool(
                policy["history_days"] and now - ages.get(qid, now) >= policy["history_days"] * 86400)
            attached = False
            try:
                if path.is_file():
                    db.execute("ATTACH DATABASE ? AS task", (path.as_uri() + "?mode=" + mode,))
                    attached = True
                elif folder.exists():
                    stats["skipped"] += 1
                    continue
                with db:
                    if apply:
                        db.execute("BEGIN IMMEDIATE")
                    if expired:
                        if attached and not legacy_safe(root, folder, qid[:-24], db):
                            if delete_id is not None:
                                raise ValueError("无法确认旧版 PDF 已安全入库，已保留此记录。请先核对文献库。")
                            stats["skipped"] += 1
                            continue
                        if apply:
                            if attached:
                                for table in ("records", "state", "history"):
                                    db.execute("DELETE FROM task." + table)
                            db.execute("DELETE FROM queries WHERE id=?", (qid,))
                            if "query_activity" in tables:
                                db.execute("DELETE FROM query_activity WHERE id=?", (qid,))
                        stats["expired"] += 1
                    else:
                        if apply and qid not in ages:
                            touch(db, qid, now)
                        if attached:
                            stats["links"] += sweep_links(db, policy["link_days"], day, apply=apply, schema="task")
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                if delete_id is not None:
                    raise
                stats["skipped"] += 1
            finally:
                if attached:
                    db.execute("DETACH DATABASE task")
    return stats

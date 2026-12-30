"""Persistent document catalog shared by searches on one installation."""

import csv
import hashlib
import json
import shutil
import re
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import providers
from batch_export import pdf_name
from settings import digest
from . import sources

# Append one transaction per release that changes storage. Keep older readers compatible.
MIGRATIONS = ("""
CREATE TABLE documents(
  id INTEGER PRIMARY KEY, owner TEXT NOT NULL, ref TEXT NOT NULL, paper TEXT NOT NULL,
  origin TEXT NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL, shared INTEGER NOT NULL,
  added TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(owner, ref)
);
CREATE INDEX public_doi ON documents(ref) WHERE shared=1;
CREATE TABLE supplements(
  owner TEXT NOT NULL, ref TEXT NOT NULL, name TEXT NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL,
  PRIMARY KEY(owner,ref,name)
);
""",)
_init = threading.Lock()
WID = re.compile(r"(?:W|PMC|L)[0-9]+")
FIELDS = "id title title_parts doi abstract authors journal year date pmid pmcid epmc_ref s2_id openalex_id preprint"


def readonly(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10))


def snapshot(root, version):
    """SQLite online backups include committed WAL pages. Never move the inputs."""
    dest = root / "backups" / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + f"-v{version}")
    for path in [root / "usage.sqlite", *root.glob("*/library.sqlite")]:
        if not path.is_file() or path.is_symlink() or path.parent.is_symlink() or not path.stat().st_size:
            continue
        target = dest / path.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        with readonly(path) as src, closing(sqlite3.connect(target)) as out:
            src.backup(out)
            if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("文献库备份校验失败，未升级")


def reference(p):
    return sources.doi(p.get("doi")) or "id:" + p["id"]


def upload_paper(filename):
    # Reverse the first Windows-safe separator only. Later underscores belong to the suffix.
    match = re.fullmatch(r'(10\.\d{4,9})_([^\s\x00-\x1f<>:"/\\|?*]+)\.pdf', filename, re.I)
    doi = sources.doi(match[1] + "/" + match[2]) if match else ""
    if not doi or re.search(r"(?:__main|__si\d+|\.pdf)$", doi):
        raise ValueError("请按 DOI 命名，例如 10.1021_acs.nanolett.4c02228.pdf")
    return dict(id=sources.identifier("doi", doi), doi=doi, title=doi)


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@lru_cache(maxsize=4096)
def checked_digest(path, mtime_ns, size):
    # Do not hash unchanged PDFs again on every /state poll.
    return checksum(path)


class Catalog:
    def __init__(self, root, owner=""):
        self.base = Path(root) / "literature"
        self.base.mkdir(parents=True, exist_ok=True)
        self.owner = owner
        self.db = sqlite3.connect(self.base / "library.sqlite", timeout=15)
        self.db.row_factory = sqlite3.Row
        try:
            with _init:
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if version > len(MIGRATIONS):
                    raise ValueError("文献库版本高于程序版本，请检查部署版本")
                if version < len(MIGRATIONS):
                    snapshot(self.base.parent, version)
                    with self.db:
                        self.db.executescript("BEGIN IMMEDIATE;\n" + "\n".join(MIGRATIONS[version:]) +
                                              f"\nPRAGMA user_version={len(MIGRATIONS)};")
        except Exception:
            self.close()
            raise

    def close(self):
        self.db.close()

    def path(self, row, supplement=False):
        sub = "supplementary" if supplement else "pdf"
        name = row["sha"] + ("" if supplement else ".pdf")
        return self.base / sub / name[:2] / name

    def intact(self, row, supplement=False, verify=False):
        path = self.path(row, supplement)
        try:
            stat = path.stat()
            return (path.is_file() and not path.is_symlink() and stat.st_size == row["size"]
                    and (not verify or checked_digest(path, stat.st_mtime_ns, stat.st_size) == row["sha"]))
        except OSError:
            return False

    def find(self, ref, *, verify=False):
        rows = self.db.execute("""SELECT * FROM documents WHERE ref=? AND (owner=? OR shared=1)
                                  ORDER BY owner=? DESC, id""", (ref, self.owner, self.owner))
        return next((r for r in rows if self.intact(r, verify=verify)), None)

    def store(self, paper, source, origin, *, legacy=False, attachment=None):
        """Provider downloads have been validated before rename. Revalidate legacy PDFs."""
        ref = reference(paper)
        if not WID.fullmatch(paper["id"]) or not source.is_file() or source.is_symlink() or not source.stat().st_size:
            raise ValueError("文件缺失或无效")
        if attachment:
            row = self.db.execute("SELECT * FROM supplements WHERE owner=? AND ref=? AND name=?",
                                  (self.owner, ref, attachment)).fetchone()
        else:
            row = self.db.execute("SELECT * FROM documents WHERE owner=? AND ref=?", (self.owner, ref)).fetchone()
        if row and self.intact(row, bool(attachment), verify=True):
            return False
        if legacy and (not attachment or source.suffix.lower() == ".pdf"):
            providers.validate_pdf(source)
        sha = checksum(source)
        size = source.stat().st_size
        blob = dict(sha=sha, size=size)
        path = self.path(blob, bool(attachment))
        if not self.intact(blob, bool(attachment), verify=True):
            path.parent.mkdir(parents=True, exist_ok=True)
            # An independent copy prevents later edits of a legacy file from changing the archive.
            if legacy:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".part") as tmp:
                    temp = Path(tmp.name)
                try:
                    shutil.copyfile(source, temp)
                    if checksum(temp) != sha:
                        raise ValueError("导入时源文件发生变化")
                    temp.replace(path)
                finally:
                    temp.unlink(missing_ok=True)
            else:
                source.replace(path)
        with self.db:
            if attachment:
                self.db.execute("INSERT OR REPLACE INTO supplements VALUES(?,?,?,?,?)",
                                (self.owner, ref, attachment, sha, size))
            else:
                info = {k: paper[k] for k in FIELDS.split() if k in paper}
                info.update(doi=sources.doi(paper.get("doi")), available=bool(paper.get("available")))
                info.setdefault("abstract", "")
                info.setdefault("authors", [])
                shared = bool(self.owner and origin == "ChemCrow · PMC" and info["doi"])
                inserted = self.db.execute("""INSERT INTO documents(owner,ref,paper,origin,sha,size,shared)
                                   VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner,ref) DO UPDATE SET
                                   paper=excluded.paper, origin=excluded.origin, sha=excluded.sha,
                                   size=excluded.size, shared=excluded.shared
                                   WHERE documents.sha=?""",
                                (self.owner, ref, json.dumps(info, ensure_ascii=False), origin or "未记录",
                                 sha, size, shared, row["sha"] if row else None))
                return bool(inserted.rowcount)
        return True

    def claim_public(self, row):
        if row["shared"] and row["owner"] != self.owner:
            with self.db:
                self.db.execute("""INSERT OR IGNORE INTO documents(owner,ref,paper,origin,sha,size,shared)
                                   VALUES(?,?,?,?,?,?,0)""",
                                (self.owner, row["ref"], row["paper"], row["origin"], row["sha"], row["size"]))

    def page(self, term, offset):
        where = """owner=? AND (instr(lower(json_extract(paper,'$.doi')),?)
                   OR instr(lower(json_extract(paper,'$.title')),?))"""
        term = term.strip()
        args = (self.owner, sources.doi(term) or term.lower(), term.lower())
        total = self.db.execute("SELECT count(*) FROM documents WHERE " + where, args).fetchone()[0]
        items = []
        for row in self.db.execute("SELECT * FROM documents WHERE " + where + " ORDER BY id DESC LIMIT 25 OFFSET ?",
                                   (*args, offset)):
            info = json.loads(row["paper"])
            files = self.db.execute("SELECT name FROM supplements WHERE owner=? AND ref=? ORDER BY name",
                                    (self.owner, row["ref"]))
            items.append(dict(key=row["id"], title=info["title"], doi=info["doi"],
                              available=self.intact(row, verify=True),
                              attachments=[r[0] for r in files]))
        return dict(total=total, items=items)

    def filename(self, key):
        row = self.db.execute("SELECT paper FROM documents WHERE owner=? AND id=?", (self.owner, key)).fetchone()
        return pdf_name(json.loads(row["paper"]), set()) if row else None

    def open_item(self, key, name):
        row = self.db.execute("SELECT * FROM documents WHERE owner=? AND id=?", (self.owner, key)).fetchone()
        if row and name:
            row = self.db.execute("SELECT * FROM supplements WHERE owner=? AND ref=? AND name=?",
                                  (self.owner, row["ref"], name)).fetchone()
        if row and self.intact(row, bool(name), verify=True):
            return self.path(row, bool(name))


def history_files(root, original):
    folders = {digest(original.strip())[:16]: ""}
    usage = root / "usage.sqlite"
    if usage.is_file():
        with readonly(usage) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='queries'").fetchone():
                for qid, in db.execute("SELECT id FROM queries"):
                    if re.fullmatch(r"[0-9a-f]{24}(?:[0-9a-f]{32})?", qid):
                        folders[digest("检索 · " + qid)[:16]] = qid[:-24]
    for folder, owner in folders.items():
        directory = root / folder
        path = directory / "library.sqlite"
        if not path.is_file() or directory.is_symlink() or path.is_symlink() or (directory / "pdf").is_symlink():
            continue
        with readonly(path) as db:
            records = db.execute("SELECT id,doi,paper FROM records WHERE pdf='saved' AND paper IS NOT NULL").fetchall()
        for wid, doi, data in records:
            if not WID.fullmatch(wid):
                continue
            paper = json.loads(data)
            if paper.get("id") == wid and sources.doi(paper.get("doi")) == sources.doi(doi):
                yield owner, paper, directory / "pdf" / (wid + ".pdf"), paper.get("pdf_source"), None


def manifest_files(folder):
    """Only trust explicit main/SI roles in a local completion.csv, never review subfolders."""
    with (folder / "completion.csv").open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            doi = sources.doi(row["doi"])
            if not doi:
                continue
            paper = dict(doi=doi, id=sources.identifier("doi", doi), title=doi)
            main = row["main_file"]
            if main and Path(main).name == main and main.lower().endswith("__main.pdf"):
                yield "", paper, folder / main, "本机归档", None
            for name in row["si_files"].split("|"):
                if name and Path(name).name == name and re.fullmatch(r".+__si\d+\.[A-Za-z0-9]+", name):
                    yield "", paper, folder / name, "本机归档", name


def import_files(root, files):
    counts = dict(imported=0, supplements=0, existing=0, skipped=0)
    with closing(Catalog(root)) as catalog:
        for owner, paper, source, origin, name in files:
            catalog.owner = owner
            try:
                inserted = catalog.store(paper, source, origin, legacy=True, attachment=name)
                counts[("supplements" if name else "imported") if inserted else "existing"] += 1
            except (OSError, ValueError, providers.ApiError) as exc:
                counts["skipped"] += 1
                print("跳过历史文件", source.name, type(exc).__name__, flush=True)
    return counts

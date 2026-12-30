"""Offline tests for the persistent, per-installation PDF catalog."""
import csv
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pymupdf

import app
from batch_export import Batch
from chemcrow_tools.catalog import Catalog, history_files, import_files, manifest_files
from library import Library
from settings import config, digest

DOI = "10.1234/abc"


def paper(wid):
    return dict(id=wid, doi=DOI, title="Platinum", authors=["Smith"], abstract="Study",
                available=True, journal="Nano", year=2024, date="2024-02-01")


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("requests.request", side_effect=AssertionError("unexpected network")))
        with pymupdf.open() as doc:
            doc.new_page()
            self.pdf = doc.tobytes()

    def lib(self, name, owner=""):
        cfg = config()
        cfg["research"].update(name=name, question="https://doi.org/10.1234/ABC")
        cfg["owner"] = owner
        cfg["fulltext"]["multi_source"] = False
        cfg["limits"].update(pdf_per_run=2, openalex_per_day=10, openalex_per_run=2)
        return self.enterContext(Library(cfg, self.root, log=lambda _: None))

    def add(self, lib, wid):
        with lib.db:
            lib.ingest(paper(wid), {"route": "keyword"})
        lib.decide(wid, "include", score=90)

    def test_cross_query_reuse_including_changed_id_and_zip(self):
        first = self.lib("first")
        self.add(first, "W10")
        with patch("providers.download", side_effect=lambda wid, path, limit: path.write_bytes(self.pdf)) as fetch:
            first.run("download", ["W10"])
            self.assertEqual(list(first.pdf_dir.iterdir()), [])
            later = self.lib("later")
            self.add(later, "PMC12")
            self.assertEqual(later.results()[0]["pdf"], "saved")
            later.limits.update(pdf_per_run=0, openalex_per_day=0)
            later.download(["PMC12"])
            self.assertFalse(later.pdf_candidates())
            fetch.assert_called_once()
        data = io.BytesIO()
        batch = Batch(later, ["PMC12"])
        with zipfile.ZipFile(data, "w") as out:
            batch.archive(out)
        with zipfile.ZipFile(data) as z:
            self.assertEqual(z.read(batch.folder + "/10.1234_abc.pdf"), self.pdf)
        with first.db:
            first.db.execute("DELETE FROM records")
        exact = self.lib("exact")
        with patch("chemcrow_tools.doi_lookup.lookup", side_effect=AssertionError("should be offline")):
            exact.run("ask")
        hit, = exact.results()
        self.assertNotIn("score", hit)
        self.assertTrue(hit["in_library"])
        self.assertEqual(exact.file_path(hit["id"]), later.file_path("PMC12"))
        self.assertEqual(exact.catalog.page("sMiTh", 0)["total"], 1)

    def test_migrate_history_with_backup_and_scope(self):
        owner = "a" * 32
        qid = owner + "b" * 24
        cfg = app.query_config(qid, "test")
        self.assertEqual(cfg["owner"], owner)
        d = self.root / digest(cfg["research"]["name"])[:16]
        (d / "pdf").mkdir(parents=True)
        source = d / "pdf" / "W1.pdf"
        source.write_bytes(self.pdf)
        with closing(sqlite3.connect(self.root / "usage.sqlite")) as db, db:
            db.execute("CREATE TABLE queries(id TEXT)")
            db.execute("INSERT INTO queries VALUES(?)", (qid,))
        with closing(sqlite3.connect(d / "library.sqlite")) as db, db:
            db.execute("CREATE TABLE records(id TEXT,doi TEXT,paper TEXT,pdf TEXT)")
            db.execute("INSERT INTO records VALUES(?,?,?,'saved')", ("W1", DOI, json.dumps(paper("W1"))))
        self.assertEqual(import_files(self.root, history_files(self.root, "old"))["imported"], 1)
        self.assertEqual(import_files(self.root, history_files(self.root, "old"))["existing"], 1)
        self.assertEqual(len(list((self.root / "backups").rglob("*.sqlite"))), 2)
        self.assertEqual(source.read_bytes(), self.pdf)
        source.unlink()
        with closing(Catalog(self.root, owner)) as c:
            self.assertEqual(c.open_item(1, "").read_bytes(), self.pdf)
        with closing(Catalog(self.root, "c" * 32)) as other:
            self.assertIsNone(other.find(DOI))
            self.assertIsNone(other.open_item(1, ""))
            self.assertEqual(other.page("", 0)["total"], 0)

    def test_public_pmc_reusable_without_history_disclosure(self):
        src = self.root / "pmc.pdf"
        src.write_bytes(self.pdf)
        with closing(Catalog(self.root, "a"*32)) as c:
            c.store(paper("W1"), src, "ChemCrow · PMC", legacy=True)
        other = self.lib("other", "b"*32)
        self.assertEqual(other.catalog.page("", 0)["total"], 0)
        other.run("ask")
        self.assertEqual(other.catalog.page("", 0)["total"], 1)
        self.assertIsNone(other.catalog.open_item(1, ""))
        self.assertEqual(len(list(self.root.rglob("pdf/*/*.pdf"))), 1)

    def test_corruption_and_repair(self):
        lib = self.lib("one")
        self.add(lib, "W1")
        src = self.root / "example.pdf"
        src.write_bytes(b"<html>")
        with self.assertRaises(app.ApiError):
            lib.catalog.store(paper("W1"), src, "legacy", legacy=True)
        src.write_bytes(self.pdf)
        lib.catalog.store(paper("W1"), src, "legacy", legacy=True)
        path = lib.file_path("W1")
        path.write_bytes(b"!" * len(self.pdf))
        self.assertEqual(lib.results()[0]["pdf"], "ready")
        lib.catalog.store(paper("W1"), src, "legacy", legacy=True)
        self.assertEqual(lib.catalog.open_item(1, "").read_bytes(), self.pdf)
        path.unlink()
        self.assertIsNone(lib.catalog.open_item(1, ""))

    def test_manifest_separates_attachments(self):
        (self.root / "sample__main.pdf").write_bytes(self.pdf)
        (self.root / "sample__si1.cif").write_bytes(b"data")
        with (self.root / "completion.csv").open("w", newline="") as f:
            csv.writer(f).writerows([["doi", "main_file", "si_files"],
                                     [DOI, "sample__main.pdf", "sample__si1.cif|../bad__si2.pdf"]])
        counts = import_files(self.root, manifest_files(self.root))
        self.assertEqual((counts["imported"], counts["supplements"]), (1, 1))
        with closing(Catalog(self.root)) as c:
            self.assertEqual(c.open_item(1, "sample__si1.cif").read_bytes(), b"data")
            self.assertIsNone(c.open_item(1, "../sample__si1.cif"))
            self.assertEqual(c.open_item(1, "").read_bytes(), self.pdf)

    def test_pdf_http_routes_require_visible_query_or_owned_item(self):
        owner = "d" * 32
        qid = owner + "e" * 24
        lib = self.lib("检索 · " + qid, owner)
        self.add(lib, "W7")
        src = self.root / "legacy.pdf"
        src.write_bytes(self.pdf)
        lib.catalog.store(paper("W7"), src, "OpenAlex", legacy=True)

        def get(path, scope):
            handler = MagicMock()
            handler.path = path
            handler.scope.return_value = scope
            handler.wfile = io.BytesIO()
            with patch("app.DATA", self.root), patch("app.recent_queries", return_value={qid: DOI} if scope == owner else {}), \
                 patch("app.Library", side_effect=lambda cfg: Library(cfg, self.root)):
                app.Handler.do_GET(handler)
            return handler

        for route in ("/library/1", "/pdf/W7.pdf?id=" + qid):
            self.assertEqual(get(route, owner).wfile.getvalue(), self.pdf)
            get(route, "f" * 32).send_error.assert_called_once_with(404)
        get("/pdf/W8.pdf?id=" + qid, owner).send_error.assert_called_once_with(404)

    def test_legacy_sici_suffix(self):
        doi = "10.1002/(sici)1234;2-#"
        self.assertEqual(app.doi_lookup.parse(doi)["dois"], [doi])
        self.assertEqual(app.doi_lookup.parse(doi[:-1] + "%23")["dois"], [doi])
        self.assertEqual(app.doi_lookup.parse(DOI + "#section")["dois"], [DOI])

    def test_migration_rollback(self):
        Catalog(self.root).close()
        with patch("chemcrow_tools.catalog.MIGRATIONS", ("", "CREATE TABLE tmp(x); INVALID SQL;")):
            with self.assertRaises(sqlite3.OperationalError):
                Catalog(self.root)
        with closing(Catalog(self.root)) as c:
            self.assertEqual(c.db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertFalse(c.db.execute("SELECT 1 FROM sqlite_master WHERE name='tmp'").fetchone())
        self.assertTrue(list((self.root / "backups").rglob("library.sqlite")))

"""Offline tests for the persistent, per-installation PDF catalog."""
import csv
import io
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from unittest.mock import MagicMock, patch

import pymupdf

import app
from batch_export import Batch
from chemcrow_tools import doi_lookup, retention
from chemcrow_tools.catalog import Catalog, history_files, import_files, manifest_files
from library import Library
from settings import config, digest, validate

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
        self.assertEqual(exact.catalog.page("sMiTh", 0)["total"], 0)
        self.assertEqual(exact.catalog.page("pLaTin", 0)["total"], 1)
        self.assertEqual(exact.catalog.page("https://doi.org/10.1234/ABC", 0)["total"], 1)

    def upload(self, body, filename="10.1234_abc.pdf", owner="a"*32,
               length=None, origin="http://example.test", free=50*1024**3, preview=False, shared=True):
        handler = object.__new__(app.Handler)
        handler.path = "/library/prepare" if preview else "/library/upload"
        handler.server = SimpleNamespace(public_host="example.test")
        handler.scope = lambda: owner
        handler.headers = Message()
        for key, value in {"Host": "example.test", "Origin": origin, "Content-Type": "application/pdf",
                           "Content-Length": str(len(body) if length is None else length),
                           "X-Paper-Name": quote(filename)}.items():
            handler.headers[key] = value
        if shared:
            handler.headers["X-Paper-Visibility"] = "shared"
        if preview:
            handler.headers["X-Paper-Size"] = handler.headers["Content-Length"]
            handler.headers.replace_header("Content-Length", "0")
        handler.rfile = io.BytesIO(body)
        handler.respond = lambda data, code=200: (code, data)
        handler.send_error = lambda code: (code, {})
        with patch("app.DATA", self.root), patch("app.shutil.disk_usage",
                return_value=SimpleNamespace(total=100*1024**3, free=free)):
            return handler.do_POST()

    def test_upload_normalized_doi_shared_duplicate_and_reuse(self):
        code, result = self.upload(self.pdf, "10.1234_ABC.PDF")
        self.assertEqual((code, result["doi"]), (201, DOI))
        self.assertEqual(self.upload(self.pdf)[0], 409)
        lib = self.lib("uploaded", "a"*32)
        item, = lib.catalog.page("ABC", 0)["items"]
        self.assertEqual(set(item), {"key", "doi", "title", "available"})
        self.assertEqual(item["title"], DOI)
        self.assertEqual(lib.catalog.filename(item["key"]), "10.1234_abc.pdf")
        self.assertEqual(lib.catalog.open_item(item["key"]).read_bytes(), self.pdf)
        lib.run("ask")
        self.assertTrue(lib.results()[0]["in_library"])
        reader = self.lib("another reader", "b"*32)
        other = reader.catalog
        self.assertEqual(other.page(DOI, 0)["items"], [item])
        self.assertEqual(other.open_item(item["key"]).read_bytes(), self.pdf)
        with patch("chemcrow_tools.doi_lookup.lookup", side_effect=AssertionError("unexpected lookup")):
            reader.run("ask")
        self.assertEqual(reader.results()[0]["pdf"], "saved")
        self.assertEqual(reader.counts["openalex"], 0)
        self.assertEqual(reader.file_path(reader.results()[0]["id"]).read_bytes(), self.pdf)
        self.assertEqual(self.upload(self.pdf, owner="b"*32)[0], 409)
        self.assertEqual(other.db.execute("SELECT count(*) FROM documents").fetchone()[0], 1)
        self.assertEqual(len(list(self.root.rglob("pdf/*/*.pdf"))), 1)

    def test_no_implicit_sharing_from_old_clients_or_old_private_uploads(self):
        for preview in (True, False):
            self.assertEqual(self.upload(self.pdf, shared=False, preview=preview)[0], 400)
        src = self.root / "old.pdf"
        src.write_bytes(self.pdf)
        with closing(Catalog(self.root, "a"*32)) as old:
            old.store(paper("W1"), src, "手动上传", legacy=True)
            self.assertEqual(old.page("", 0)["total"], 1)
        with closing(Catalog(self.root, "b"*32)) as other:
            self.assertIsNone(other.find(DOI))
            self.assertIsNone(other.open_item(1))
            self.assertIsNone(other.filename(1))
            self.assertEqual(other.page("", 0)["total"], 0)
            self.assertEqual(self.upload(self.pdf)[0], 201)
            self.assertEqual(other.page("", 0)["total"], 1)
            self.assertIsNone(other.open_item(1))
            self.assertEqual(other.open_item(2).read_bytes(), self.pdf)

    def test_server_download_persists_before_delivery_and_survives_history_deletion(self):
        scope = "a" * 32
        qid = scope + "1" * 24
        writer = self.register(qid, 1000)
        reader = self.lib("other browser", "b" * 32)
        self.add(writer, "W1")
        with patch("providers.download", side_effect=lambda wid, path, mb: path.write_bytes(self.pdf)) as fetch:
            writer.run("download", ["W1"])
            fetch.assert_called_once()
        entry, = reader.catalog.page(DOI, 0)["items"]
        self.assertEqual(reader.catalog.open_item(entry["key"]).read_bytes(), self.pdf)
        self.assertEqual(writer.file_path("W1"), reader.catalog.open_item(entry["key"]))
        info = json.loads(reader.catalog.find(DOI)["paper"])
        self.assertFalse({"reason", "score", "question", "evidence"} & info.keys())
        self.assertEqual(self.upload(self.pdf, preview=True)[0], 409)
        with patch.object(app, "DATA", self.root):
            self.assertFalse(app.recent_queries("b" * 32))
            app.change({"action":"delete", "id":qid}, scope)
        with patch.object(doi_lookup, "lookup", side_effect=AssertionError("already in catalog")), \
             patch("providers.download", side_effect=AssertionError("already downloaded")):
            reader.run("ask")
            reader.run("download", ["W1"])
        self.assertEqual(reader.results()[0]["sources"], [{"route":"catalog"}])
        self.assertEqual(reader.file_path("W1").read_bytes(), self.pdf)
        self.assertEqual(len(list(self.root.rglob("pdf/*/*.pdf"))), 1)

    def test_public_batch_shares_each_pdf_but_never_delivers_failed_store(self):
        writer = self.lib("batch", "a" * 32)
        reader = self.lib("reader", "b" * 32)
        self.add(writer, "W1")
        with writer.db:
            writer.ingest(dict(paper("W2"), doi=""), {"route":"keyword"})
        writer.decide("W2", "include")
        with patch("providers.download", side_effect=lambda wid, path, mb: path.write_bytes(self.pdf)):
            writer.run("download", ["W1", "W2"])
        self.assertEqual(reader.catalog.page("", 0)["total"], 2)
        self.assertTrue(reader.catalog.find("id:W2", verify=True))
        archive = Batch(writer, ["W1", "W2"])
        self.assertEqual(len(archive.pdfs), 2)
        for path in archive.pdfs.values():
            self.assertTrue(path.is_relative_to(reader.catalog.base / "pdf"))
            self.assertEqual(path.read_bytes(), self.pdf)
        with writer.db:
            writer.ingest(dict(paper("W3"), doi="10.1234/missing"), {"route":"keyword"})
        writer.decide("W3", "include")
        with patch("providers.download", side_effect=lambda wid, path, mb: path.write_bytes(self.pdf)), \
             patch.object(writer.catalog, "store", side_effect=OSError("disk full")):
            writer.run("download", ["W3"])
        self.assertEqual(writer.downloadable_results()["W3"]["pdf"], "failed")
        self.assertFalse(Batch(writer, ["W3"]).pdfs)
        self.assertIsNone(reader.catalog.find("10.1234/missing"))

    def test_prepare_skips_invalid_and_duplicate_before_transfer(self):
        self.assertEqual(self.upload(b"", filename="bad", length=10**8, preview=True)[0], 400)
        self.assertEqual(self.upload(b"", length=10**8, preview=True)[0], 200)
        self.assertEqual(self.upload(self.pdf)[0], 201)
        self.assertEqual(self.upload(b"", length=10**8, preview=True)[0], 409)
        self.assertEqual(self.upload(b"", owner="b"*32, length=10**8, preview=True)[0], 409)

    def test_upload_rejects_bad_files_and_continues(self):
        for body, opts in [(b"", {}), (b"not a pdf", {}), (self.pdf, {"length": len(self.pdf)+1}),
                           (self.pdf, {"filename":"bad.pdf"}), (self.pdf, {"filename":"10.1234_abc - title.pdf"}),
                           (self.pdf, {"filename":"10.1234_abc__si1.pdf"}),
                           (self.pdf, {"filename":"../10.1234_abc.pdf"})]:
            self.assertEqual(self.upload(body, **opts)[0], 400)
        self.assertEqual(self.upload(self.pdf, origin="http://other.test")[0], 403)
        self.assertEqual(self.upload(self.pdf)[0], 201)
        self.assertFalse(list((self.root/"literature").glob("tmp*")))

    def test_upload_preserves_disk_reserve_and_shared_capacity(self):
        self.assertEqual(self.upload(self.pdf, free=15*1024**3)[0], 507)
        self.assertEqual(self.upload(self.pdf, length=21*1024**3)[0], 507)
        self.assertEqual(self.upload(self.pdf, length=20*1024**3)[1]["error"], "上传中断，请重新选择 PDF")
        self.assertEqual(self.upload(self.pdf)[0], 201)
        self.assertEqual(self.upload(self.pdf, "10.1234_other.pdf", owner="b"*32, length=20*1024**3)[0], 507)

    def test_names_preserve_suffix_and_existing_metadata(self):
        self.assertEqual(app.upload_paper("10.1234_foo_bar.pdf")["doi"], "10.1234/foo_bar")
        src = self.root / "paper.pdf"
        src.write_bytes(self.pdf)
        with closing(Catalog(self.root, "a"*32)) as catalog:
            catalog.store(paper("W1"), src, "OpenAlex", legacy=True)
            self.assertEqual(self.upload(self.pdf)[0], 201)
            self.assertEqual(catalog.page("", 0)["total"], 1)
            self.assertEqual(catalog.page(DOI, 0)["items"][0]["title"], "Platinum")

    def test_upload_streams_beyond_download_limit(self):
        # Padding after the header is a PDF comment, leaving the trailer intact.
        data = self.pdf.replace(b"%%EOF", b"%" + b"x"*1024**2 + b"\n%%EOF")
        with patch("app.config", return_value={"limits":{"pdf_mb":1}}):
            self.assertEqual(self.upload(data)[0], 201)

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
            self.assertEqual(c.open_item(1).read_bytes(), self.pdf)
        with closing(Catalog(self.root, "c" * 32)) as other:
            self.assertIsNone(other.find(DOI))
            self.assertIsNone(other.open_item(1))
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
        self.assertIsNone(other.catalog.open_item(1))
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
        # Simulate a filesystem that assigns both writes the same modification time.
        stamp = path.stat().st_mtime_ns
        path.write_bytes(b"!" * len(self.pdf))
        os.utime(path, ns=(stamp, stamp))
        self.assertEqual(lib.results()[0]["pdf"], "ready")
        lib.catalog.store(paper("W1"), src, "legacy", legacy=True)
        self.assertEqual(lib.catalog.open_item(1).read_bytes(), self.pdf)
        path.unlink()
        self.assertIsNone(lib.catalog.open_item(1))

    def test_manifest_imports_main_pdf_only(self):
        (self.root / "sample__main.pdf").write_bytes(self.pdf)
        (self.root / "sample__si1.cif").write_bytes(b"data")
        with (self.root / "completion.csv").open("w", newline="") as f:
            csv.writer(f).writerows([["doi", "main_file", "si_files"],
                                     [DOI, "sample__main.pdf", "sample__si1.cif|../bad__si2.pdf"]])
        counts = import_files(self.root, manifest_files(self.root))
        self.assertEqual(counts["imported"], 1)
        self.assertFalse((self.root/"literature"/"supplementary").exists())
        self.assertEqual((self.root/"sample__si1.cif").read_bytes(), b"data")
        with closing(Catalog(self.root)) as c:
            self.assertEqual(c.open_item(1).read_bytes(), self.pdf)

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
            response = get(route, owner)
            self.assertEqual(response.wfile.getvalue(), self.pdf)
            self.assertEqual(response.headers_for.call_args.kwargs["inline"], "10.1234_abc.pdf")
            get(route, "f" * 32).send_error.assert_called_once_with(404)
        get("/library/1?attachment=x.pdf", owner).send_error.assert_called_once_with(404)
        get("/pdf/W8.pdf?id=" + qid, owner).send_error.assert_called_once_with(404)

    def test_legacy_sici_suffix(self):
        doi = "10.1002/(sici)1234;2-#"
        self.assertEqual(doi_lookup.parse(doi)["dois"], [doi])
        self.assertEqual(doi_lookup.parse(doi[:-1] + "%23")["dois"], [doi])
        self.assertEqual(doi_lookup.parse(DOI + "#section")["dois"], [DOI])

    def register(self, qid, touched=None):
        with closing(sqlite3.connect(self.root / "usage.sqlite")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS queries(id TEXT PRIMARY KEY,question TEXT)")
            db.execute("INSERT INTO queries VALUES(?,?)", (qid, "test"))
            if touched is not None:
                retention.touch(db, qid, touched)
        return self.lib("检索 · " + qid, qid[:-24])

    def test_cache_upgrade_defaults(self):
        cfg = config()
        cfg.pop("cache", None)
        policies = validate(cfg)["cache"]
        self.assertEqual(policies["local"], dict(auto_cleanup=False, history_days=0, link_days=30))
        self.assertEqual(policies["public"], dict(auto_cleanup=True, history_days=30, link_days=7))
        for key, value in (("history_days",-1), ("link_days",True), ("auto_cleanup","false")):
            with self.assertRaises(ValueError):
                validate(dict(cfg, cache={"public":{key:value}}))

    def test_delete_history_only_selected_attempt_and_its_cache(self):
        scope = "a" * 32
        qid, other = scope + "1" * 24, scope + "2" * 24
        target = self.register(qid, 1000)
        sibling = self.register(other, 1000)
        self.add(target, "W1")
        self.add(sibling, "W2")
        target.put("summary", {"status":"已完成"})
        target.put(target.plan_key, {"terms":["test"]})
        target.put("pages:test", {"keyword":2})
        with target.db:
            target.db.execute("INSERT INTO history VALUES('2026','ask','{}')")
        target.reserve("openalex")
        source = self.root / "saved.pdf"
        source.write_bytes(self.pdf)
        target.catalog.store(paper("W1"), source, "OpenAlex", legacy=True)
        task = app.FollowUp(["semantic"])
        with patch.object(app, "DATA", self.root), patch.object(app, "checks", {qid:task}), \
             patch.object(app, "job", {"id":qid, "message":"old"}):
            self.assertEqual(app.change({"action":"delete", "id":qid}, scope), qid)
            self.assertEqual(app.recent_queries(scope), {other:"test"})
            self.assertEqual(app.job, {})
            with self.assertRaises(ValueError):
                app.state(qid, scope)
            self.assertTrue(task.cancel.is_set())
            target.recovery_cancel = task.cancel
            target.store_round([([paper("W3")], {"route":"semantic"})], None, None, 0, {}, "pages:test")
            target.put(target.window_key, "2026-01-01", cancel=task.cancel)
        for table in ("records", "state", "history"):
            self.assertEqual(target.db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
        self.assertEqual(target.usage.execute("SELECT id FROM query_activity").fetchall(), [(other,)])
        self.assertEqual(target.used(), 1)
        self.assertEqual(target.catalog.open_item(1).read_bytes(), self.pdf)
        self.assertEqual(sibling.results()[0]["id"], "W2")

    def test_delete_history_rejects_foreign_invalid_and_original_ids(self):
        qid = "b" * 56
        lib = self.register(qid, 1000)
        self.add(lib, "W1")
        with patch.object(app, "DATA", self.root):
            for scope, key in (("a"*32, qid), ("", qid), ("", "original"), ("", None), ("", "../data")):
                with self.assertRaisesRegex(ValueError, "不存在"):
                    app.change({"action":"delete", "id":key}, scope)
            self.assertIn(qid, app.recent_queries(qid[:-24]))
            self.assertEqual(lib.totals(), (1, 1, 0))

    def test_delete_history_legacy_pdf_protection_and_transaction_rollback(self):
        qid = "c" * 24
        lib = self.register(qid)
        self.add(lib, "W1")
        lib.put("summary", {"status":"已完成"})
        legacy = lib.pdf_dir / "W1.pdf"
        legacy.write_bytes(self.pdf)
        with patch.object(app, "DATA", self.root):
            with self.assertRaisesRegex(ValueError, "入库"):
                app.change({"action":"delete", "id":qid})
            lib.catalog.store(paper("W1"), legacy, "OpenAlex", legacy=True)
            with lib.db:
                lib.db.execute("""CREATE TRIGGER block_delete BEFORE DELETE ON state
                                  BEGIN SELECT RAISE(ABORT,'busy'); END""")
            with self.assertRaisesRegex(ValueError, "无法清除"):
                app.change({"action":"delete", "id":qid})
            self.assertIn(qid, app.recent_queries())
            self.assertEqual(lib.totals(), (1, 1, 0))
            with lib.db:
                lib.db.execute("DROP TRIGGER block_delete")
            app.change({"action":"delete", "id":qid})
            self.assertFalse(app.recent_queries())
            self.assertEqual(legacy.read_bytes(), self.pdf)
            self.assertEqual(lib.catalog.open_item(1).read_bytes(), self.pdf)

    def test_cleanup_preserves_catalog_usage_and_local_history(self):
        lib = self.register("a"*56, 1000)
        local = self.register("b"*24, 1000)
        self.add(lib, "W1")
        self.add(local, "W2")
        lib.put("targets", {"count":1})
        with lib.db:
            lib.db.execute("INSERT INTO history VALUES('2025','ask','{}')")
        with lib.usage:
            lib.usage.execute("INSERT INTO usage VALUES('2025-03-01', 7)")
        src = self.root / "main.pdf"
        src.write_bytes(self.pdf)
        lib.catalog.store(paper("W1"), src, "OpenAlex", legacy=True)
        end = 1000 + 30*86400
        self.assertEqual(retention.maintain(self.root, config(), True, now=end-1)["expired"],0)
        self.assertEqual(retention.maintain(self.root, config(), True, now=end)["expired"],1)
        self.assertEqual(len(lib.records()),1)
        stats = retention.maintain(self.root, config(), True, now=end, apply=True)
        self.assertEqual((stats["expired"],stats["skipped"]), (1,0))
        for table in ("records","state","history"):
            self.assertEqual(lib.db.execute("SELECT count(*) FROM "+table).fetchone()[0],0)
        self.assertEqual(lib.usage.execute("SELECT id FROM queries").fetchall(),[("b"*24,)])
        self.assertEqual(lib.usage.execute("SELECT n FROM usage").fetchone()[0],7)
        self.assertEqual(lib.catalog.open_item(1).read_bytes(), self.pdf)
        self.assertEqual(len(local.results()),1)
        self.assertEqual(retention.maintain(self.root, config(), False, now=end*10)["expired"],0)

    def test_grace_renewal_and_unarchived_pdf_protection(self):
        qid = "d"*56
        lib = self.register(qid)
        self.add(lib,"W1")
        def sweep(day):
            return retention.maintain(self.root,config(),True,now=day*86400,apply=True)
        self.assertEqual(sweep(100)["expired"],0)
        with lib.usage:
            retention.touch(lib.usage,qid,120*86400)
        self.assertEqual(sweep(130)["expired"],0)
        legacy = lib.pdf_dir / "W1.pdf"
        legacy.write_bytes(self.pdf)
        self.assertEqual(sweep(150)["skipped"],1)
        self.assertTrue(lib.records())
        lib.catalog.store(paper("W1"),legacy,"OpenAlex",legacy=True)
        self.assertEqual(sweep(151)["expired"],1)
        self.assertEqual(legacy.read_bytes(),self.pdf)
        self.assertEqual(lib.catalog.open_item(1).read_bytes(),self.pdf)

    def test_link_expiration_keeps_metadata_and_restores_lookup(self):
        lib = self.register("e"*56, 0)
        cfg = config()
        cfg["cache"]["public"]["history_days"] = 0
        lib.multi_source = True
        item = dict(paper("W1"),available=False,pdf_hint="Europe PMC",pdf_hint_url="https://example.org/1",
                    s2_pdf="https://example.org/2",epmc_links=["https://example.org/1"],
                    oa_pdf_url="https://example.org/3")
        with patch("library.today",return_value="2025-01-01"):
            lib.ingest(item, {"route":"keyword"})
            lib.decide("W1","include",score=98)
        self.assertEqual(lib.results()[0]["pdf"],"ready")
        from datetime import datetime
        def sweep(day, apply):
            return retention.maintain(self.root,cfg,True,now=datetime(2025,1,day).timestamp(),apply=apply)
        self.assertEqual(sweep(7,True)["links"],0)
        self.assertEqual(sweep(8,False)["links"],4)
        self.assertEqual(lib.results()[0]["pdf"],"ready")
        self.assertEqual(sweep(8,True)["links"],4)
        result = lib.results()[0]
        self.assertEqual((result["pdf"],result["score"],result["doi"]),("lookup",98,DOI))
        self.assertFalse(set(retention.LINKS).intersection(result))
        self.assertNotIn("pdf_hint",result)

    def test_local_link_expiry_on_reopen_without_history_cleanup(self):
        cfg = config()
        cfg["fulltext"]["multi_source"] = True
        with patch("library.today",return_value="2025-03-01"), Library(cfg,self.root) as lib:
            lib.ingest(dict(paper("W1"),available=False,s2_pdf="https://example.org/source"),{})
            lib.decide("W1","include")
        for day, present in (("2025-03-30",True),("2025-03-31",False)):
            with patch("library.today",return_value=day), Library(cfg,self.root) as lib:
                self.assertEqual("s2_pdf" in lib.results()[0],present)

    def test_migration_rollback(self):
        Catalog(self.root).close()
        with patch("chemcrow_tools.catalog.MIGRATIONS", ("", "CREATE TABLE tmp(x); INVALID SQL;")):
            with self.assertRaises(sqlite3.OperationalError):
                Catalog(self.root)
        with closing(Catalog(self.root)) as c:
            self.assertEqual(c.db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertFalse(c.db.execute("SELECT 1 FROM sqlite_master WHERE name='tmp'").fetchone())
        self.assertTrue(list((self.root / "backups").rglob("library.sqlite")))

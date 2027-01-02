"""Regression cases for managed files. Use only disposable, synthetic captures."""

import hashlib
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest, TestCase
from unittest.mock import patch

from tests.fixtures import EXAMPLE, PREFIX, frame

if find_spec("mcp") is None:
    raise SkipTest("Install the mcp extra for import tests")

from httpcatcher_parser.mcp.body_store import EXTERNAL_THRESHOLD
from httpcatcher_parser.mcp.database import open_database
from httpcatcher_parser.mcp.detail_fetcher import DetailFetcher
from httpcatcher_parser.mcp.imports import import_file, remove_managed_file
from httpcatcher_parser.mcp.indexer import Indexer
from httpcatcher_parser.mcp.tools import Import, ServerOptions, execute


class LifecycleTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.file = self.sessions / "sample"
        self.file.write_bytes(EXAMPLE)
        self.db = self.enterContext(open_database(self.root / "index.db", create=True))
        self.config = ServerOptions(import_roots=(self.sessions,))

    def submit(self, path, **kwargs):
        return execute(self.db, Import(file_path=str(path), **kwargs), self.config)

    def test_move_requires_explicit_confirmation_and_preserves_ids(self):
        self.submit(self.file)
        dest = self.file.rename(self.sessions / "renamed")
        self.assertEqual(self.submit(dest)["reason"], "duplicate")
        self.assertEqual(self.submit(dest, force_reindex=True)["reason"], "duplicate")
        self.assertEqual(self.submit(dest, relocate_from=1)["reason"], "relocated")
        self.assertEqual(self.db.execute("SELECT id FROM requests").fetchall()[0][0], 1)
        self.assertEqual(
            self.db.execute("SELECT file_path FROM session_files").fetchone()[0], str(dest)
        )
        self.assertEqual(
            self.db.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='session_files'"
            ).fetchone()[0],
            1,
        )

    def test_refuse_relocation_if_old_file_exists_or_digest_changed(self):
        self.submit(self.file)
        dest = self.sessions / "copy"
        dest.write_bytes(EXAMPLE)
        with self.assertRaises(ValueError):
            self.submit(dest, relocate_from=1)
        self.file.unlink()
        dest.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
        with self.assertRaises(ValueError):
            self.submit(dest, relocate_from=1)
        self.assertEqual(
            self.db.execute("SELECT file_path FROM session_files").fetchone()[0], str(self.file)
        )

    def test_restore_deleted_copy_keeps_ids_and_source_stamp(self):
        self.submit(self.file)
        src = self.root / "original"
        src.write_bytes(EXAMPLE)
        self.file.unlink()
        result = import_file(self.db, src, self.file)
        self.assertEqual(result["file_id"], 1)
        self.assertEqual(self.file.read_bytes(), EXAMPLE)
        self.assertEqual(self.db.execute("SELECT id FROM requests").fetchone()[0], 1)

    def test_refuse_removal_of_new_contents(self):
        self.submit(self.file)
        self.file.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
        with self.assertRaises(OSError):
            remove_managed_file(self.db, "1")
        self.assertIn(b"HEAD", self.file.read_bytes())
        self.assertEqual(self.db.execute("SELECT count(*) FROM requests").fetchone()[0], 1)

    def test_remove_claims_name_before_database_commit(self):
        self.submit(self.file)

        def new_delivery():
            self.assertFalse(self.file.exists())
            self.file.write_bytes(b"next delivery")
            return 1

        self.db.create_function("deliver", 0, new_delivery)
        self.db.execute(
            "CREATE TRIGGER delivery AFTER DELETE ON session_files BEGIN SELECT deliver(); END"
        )
        self.assertEqual(remove_managed_file(self.db, "1"), 1)
        self.assertEqual(self.file.read_bytes(), b"next delivery")
        with open_database(self.root / "index.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM requests").fetchone()[0], 0)

    def test_failed_delete_restores_original(self):
        import sqlite3

        self.submit(self.file)
        self.db.execute(
            "CREATE TRIGGER refuse BEFORE DELETE ON session_files BEGIN SELECT RAISE(ABORT,'abort'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            remove_managed_file(self.db, "1")
        self.assertEqual(self.file.read_bytes(), EXAMPLE)
        self.assertEqual(self.submit(self.file)["reason"], "unchanged")

    def test_concurrent_append_before_commit_rolls_back(self):
        self.file.unlink()
        src = self.root / "source"
        src.write_bytes(EXAMPLE)
        with src.open("ab") as writer:

            def append():
                writer.write(b"more")
                writer.flush()
                return 1

            self.db.create_function("append_data", 0, append)
            self.db.execute(
                "CREATE TRIGGER append AFTER INSERT ON requests BEGIN SELECT append_data(); END"
            )
            with self.assertRaises(OSError):
                import_file(self.db, src, self.file, move=True)
        self.assertTrue(src.read_bytes().endswith(b"more"))
        self.assertFalse(self.file.exists())
        self.assertEqual(self.db.execute("SELECT count(*) FROM requests").fetchone()[0], 0)

    def test_late_append_reports_committed_copy(self):
        self.file.unlink()
        src = self.root / "source"
        src.write_bytes(EXAMPLE)
        real = Indexer.index_file
        with src.open("ab") as writer:

            def late(*args, **kwargs):
                result = real(*args, **kwargs)
                writer.write(b"more")
                writer.flush()
                return result

            with (
                patch.object(Indexer, "index_file", late),
                self.assertRaisesRegex(OSError, "committed"),
            ):
                import_file(self.db, src, self.file, move=True)
        self.assertEqual(src.read_bytes(), EXAMPLE + b"more")
        self.assertEqual(self.file.read_bytes(), EXAMPLE)
        self.assertEqual(self.db.execute("SELECT count(*) FROM requests").fetchone()[0], 1)

    def test_repeated_slices_hash_verified_replacement_once(self):
        data = PREFIX + frame(7, b"z" * EXTERNAL_THRESHOLD)
        self.file.write_bytes(data)
        self.submit(self.file)
        self.file.unlink()
        self.file.write_bytes(data)
        with patch("hashlib.file_digest", wraps=hashlib.file_digest) as digest:
            for i in [1, 2]:
                d = DetailFetcher(self.db).get_request_details(1, body_offset=i, body_limit=1)
                self.assertEqual(d["response"]["body"], b"z")
            self.assertEqual(digest.call_count, 1)
        self.file.write_bytes(data[:-1] + b"x")
        with self.assertRaises(OSError):
            DetailFetcher(self.db).get_request_details(1, body_limit=1)

    def test_move_does_not_remove_a_replacement_destination(self):
        self.file.unlink()
        src = self.root / "source"
        src.write_bytes(EXAMPLE)

        def replace_copy(*args, **kwargs):
            tmp = self.root / "delivery"
            tmp.write_bytes(b"new")
            tmp.replace(self.file)
            raise OSError("failed import")

        with patch.object(Indexer, "index_file", replace_copy), self.assertRaises(OSError):
            import_file(self.db, src, self.file, move=True)
        self.assertEqual(self.file.read_bytes(), b"new")
        self.assertEqual(src.read_bytes(), EXAMPLE)

    def test_delete_link_removes_only_the_link(self):
        target = self.file.rename(self.root / "original")
        import_file(self.db, target, self.file, link=True)
        self.assertEqual(remove_managed_file(self.db, "1"), 1)
        self.assertFalse(self.file.is_symlink())
        self.assertEqual(target.read_bytes(), EXAMPLE)

    def test_relocation_cannot_move_an_entry_outside_the_roots(self):
        external = self.file.rename(self.root / "outside")
        Indexer(self.db).index_file(external)
        external.rename(self.file)
        with self.assertRaisesRegex(ValueError, "outside"):
            self.submit(self.file, relocate_from=1)
        self.assertEqual(
            self.db.execute("SELECT file_path FROM session_files").fetchone()[0], str(external)
        )

    def test_duplicates_skip_decoding_and_cannot_consume_ids(self):
        indexer = Indexer(self.db)
        indexer.index_file(self.file)
        other = self.root / "other"
        other.write_bytes(EXAMPLE)
        with patch("httpcatcher_parser.mcp.indexer._read_frames", side_effect=AssertionError):
            self.assertEqual(indexer.index_file(other)["reason"], "duplicate")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            indexer.index_file(other, reject_duplicate=True)
        other.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
        self.assertEqual(indexer.index_file(other)["file_id"], 2)

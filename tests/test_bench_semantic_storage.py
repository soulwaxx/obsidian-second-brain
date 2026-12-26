"""Storage prototype invariants; no runtime or real vault access."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import bench_semantic_storage as B


class StorageTests(unittest.TestCase):
    def test_roundtrip_bounded_recall_and_coexistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / 'vault'
            vault.mkdir()
            pages = B.fixture(vault, 45)
            json_path = root / 'chunks.json'
            json_path.write_text(json.dumps(pages))
            original = json_path.read_bytes()
            with closing(sqlite3.connect(root / 'chunks.sqlite')) as db, db:
                B.publish(db, pages, 'one')
                paths = list(pages)
                selected = paths[:39] + ['wiki/missing.md']
                loaded = B.read_sqlite(db, selected)
                self.assertEqual(loaded, B.read_json(json_path, selected))
                self.assertEqual(len(loaded), 39)
                with self.assertRaises(ValueError):
                    B.read_sqlite(db, paths)
                self.assertNotIn(paths[40], loaded)
                for target in (paths[0], paths[40]):
                    query = pages[target][0]['vector']
                    a = [p for p, *_ in B.scored(vault, loaded, query)]
                    b = [p for p, *_ in B.scored(vault, B.read_json(json_path, selected), query)]
                    self.assertEqual(a, b)
                    self.assertEqual(target in a, target == paths[0])
                self.assertEqual(json_path.read_bytes(), original)

    def test_transaction_failure_and_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / 'vault'
            vault.mkdir()
            pages = B.fixture(vault, 3)
            path = root / 'chunks.sqlite'
            with closing(sqlite3.connect(path)) as writer, writer, closing(sqlite3.connect(path)) as reader, reader:
                B.publish(writer, pages, 'one')
                changed = dict(list(pages.items())[:1])
                writer.execute('BEGIN')
                writer.execute('DELETE FROM chunks')
                writer.execute("UPDATE marker SET generation='incomplete'")
                self.assertEqual(reader.execute('SELECT generation FROM marker').fetchone()[0], 'one')
                self.assertEqual(B.read_sqlite(reader, list(pages)), pages)
                writer.rollback()
                with self.assertRaises(RuntimeError):
                    B.publish(writer, changed, 'two', fail=True)
                self.assertEqual(reader.execute('SELECT generation FROM marker').fetchone()[0], 'one')
                self.assertEqual(B.read_sqlite(reader, list(pages)), pages)
                B.publish(writer, changed, 'two')
                self.assertEqual(reader.execute('SELECT generation FROM marker').fetchone()[0], 'two')
                self.assertEqual(B.read_sqlite(reader, list(pages)), changed)
            path.unlink()
            with closing(sqlite3.connect(path)) as db, db:
                B.publish(db, pages, 'rebuilt')
                self.assertEqual(B.read_sqlite(db, list(pages)), pages)

    def test_benchmark_contract(self):
        report = B.run(count=45, repeats=1)
        self.assertTrue(all(q['rankingsEqual'] for q in report['queries']))
        self.assertEqual(report['queries'][-1]['full']['recall@10'], 1)
        self.assertEqual(report['queries'][-1]['bounded']['recall@10'], 0)


if __name__ == '__main__':
    unittest.main()

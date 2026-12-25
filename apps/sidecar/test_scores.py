"""Saved scores: the small form keeps what is read later, and old files become small without changing a result."""
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import numpy as np
from scipy.special import softmax

import scores
from storage import CatalogError, connect, initialize


def table(seed, windows=6, classes=50):
    """Scores spread over nine decades, as a softmax over thousands of classes gives."""
    return (10 ** np.random.default_rng(seed).uniform(-9, 0, (windows, classes))).astype(np.float32)


LABELS = np.array([f'Genus species{i}' for i in range(50)])


class Scores(unittest.TestCase):
    def test_small_form_keeps_every_score_from_the_floor_up(self):
        with tempfile.TemporaryDirectory() as temp:
            root, original = Path(temp), table(1)
            for job in ('1', '2'):
                (root / 'analyses' / job).mkdir(parents=True)
                scores.write(root / 'analyses' / job / '7-kinglet-xs.npz', original, LABELS)
            kept, labels = scores.read(root / 'analyses/1/7-kinglet-xs.npz')
            self.assertEqual(labels.tolist(), LABELS.tolist())
            shown = original >= scores.FLOOR
            self.assertTrue(shown.any() and (~shown).any())
            np.testing.assert_allclose(kept[shown], original[shown], rtol=5e-4)
            self.assertFalse(kept[~shown].any())
            # The names are kept once for both jobs, and the scores as 16-bit floats.
            self.assertEqual(len(list((root / 'analyses').glob('labels-*.npz'))), 1)
            with np.load(root / 'analyses/1/7-kinglet-xs.npz') as saved:
                self.assertEqual(saved['scores'].dtype, np.float16)
            (root / 'analyses/2/8-kinglet-xs.npz').write_bytes(b'not a zip')
            with self.assertRaises(CatalogError):
                scores.read(root / 'analyses/2/8-kinglet-xs.npz')

    def test_old_files_are_rewritten_once(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            initialize(root)
            folder = root / 'analyses/1'
            folder.mkdir(parents=True)
            dense, logits = table(2), np.random.default_rng(3).normal(0, 4, (6, 50)).astype(np.float32)
            np.savez_compressed(folder / '1-kinglet-xs.npz', scores=dense, labels=LABELS)
            np.savez_compressed(folder / '1-perch.npz', logits=logits, labels=LABELS)
            # BirdNET 2.4 before 0.3: one row per detection. Left as it is.
            np.savez_compressed(folder / '2-birdnet.npz', start_s=np.array([0.]), end_s=np.array([3.]),
                                labels=LABELS[:1], scores=np.array([.9]))
            scores.write(folder / '3-kinglet-xs.npz', dense, LABELS)
            np.savez_compressed(root / 'elsewhere.npz', scores=dense, labels=LABELS)  # not in the app's own folder
            (root / 'window-batches').mkdir()
            stale = [folder / '1-kinglet-xs.npz.0123.windows.npz', root / 'window-batches/0123.npz']
            for file in stale:
                file.write_bytes(b'')
            paths = ['1-kinglet-xs.npz', '1-perch.npz', '2-birdnet.npz', '3-kinglet-xs.npz', 'missing.npz']
            with connect(root) as db:
                db.execute('PRAGMA foreign_keys=OFF')
                for i, name in enumerate(paths, 1):
                    db.execute("INSERT INTO analyses VALUES(?,1,?,'kinglet-xs','{\"model\":1}',?)", (i, i, str(folder / name)))
                db.execute("INSERT INTO analyses VALUES(6,1,6,'kinglet-xs','{}',?)", (str(root / 'elsewhere.npz'),))
            untouched = {name: (folder / name).read_bytes() for name in ('2-birdnet.npz', '3-kinglet-xs.npz')}
            elsewhere = (root / 'elsewhere.npz').read_bytes()

            def state():
                with connect(root) as db:
                    return (db.execute('SELECT version FROM result_revision').fetchone()[0],
                            [tuple(r) for r in db.execute('SELECT * FROM analyses ORDER BY id')])

            before = state()
            self.assertEqual(scores.compact(root), 2)
            self.assertTrue(np.array_equal(scores.read(folder / '1-kinglet-xs.npz')[0], scores.pack(dense).astype(np.float32)))
            self.assertTrue(np.array_equal(scores.read(folder / '1-perch.npz')[0],
                                           scores.pack(softmax(logits.astype(np.float64), axis=1)).astype(np.float32)))
            self.assertLess((folder / '1-kinglet-xs.npz').stat().st_size, 2000)
            self.assertIsNone(scores.read(folder / '2-birdnet.npz'))
            self.assertEqual({name: (folder / name).read_bytes() for name in untouched}, untouched)
            self.assertEqual((root / 'elsewhere.npz').read_bytes(), elsewhere)
            self.assertFalse(any(file.exists() for file in stale))
            # What sessions and reports are compared with (the analyses' rows) is the same; pages are built once more.
            after = state()
            self.assertEqual((after[0], after[1]), (before[0] + 1, before[1]))
            self.assertEqual(scores.compact(root), 0)
            self.assertEqual(state(), after)
            # A file added later by an older copy of the data is picked up from where the last pass ended.
            np.savez_compressed(folder / '9-kinglet-xs.npz', scores=dense, labels=LABELS)
            with connect(root) as db:
                db.execute('PRAGMA foreign_keys=OFF')
                db.execute("INSERT INTO analyses VALUES(7,1,7,'kinglet-xs','{}',?)", (str(folder / '9-kinglet-xs.npz'),))
            self.assertEqual(scores.compact(root), 1)
            # A pass cut short after its last file leaves a note; the next start clears what the old files left.
            np.savez_compressed(folder / '10-kinglet-xs.npz', scores=dense, labels=LABELS)
            with connect(root) as db:
                db.execute('PRAGMA foreign_keys=OFF')
                db.execute("INSERT INTO analyses VALUES(8,1,8,'kinglet-xs','{}',?)", (str(folder / '10-kinglet-xs.npz'),))
            stale[1].write_bytes(b'')
            write = scores.write

            def cut(*args):
                write(*args)
                raise KeyboardInterrupt

            with patch('scores.write', cut), self.assertRaises(KeyboardInterrupt):
                scores.compact(root)
            self.assertTrue(stale[1].exists())
            self.assertEqual(scores.compact(root), 0)
            self.assertFalse(stale[1].exists())


if __name__ == '__main__':
    unittest.main()

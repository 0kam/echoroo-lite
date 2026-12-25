"""One recording's scores from one AI, kept small.

Every class the AI knows is kept, so the species to show are chosen when the results are read, with whatever list
fits the region, and never when they are saved. A score under FLOOR is kept as 0 and the rest as 16-bit floats (at
most 0.05% off): about 1% of the full 32-bit table. The class names are the same for every recording of a model, so
they are kept once, in `analyses/labels-<hash>.npz`, and each file names its list.

Files saved before 0.5 hold the full table with its names (Perch: logits) and are read as before. `compact` rewrites
them behind the running app.
"""
import hashlib
import logging
import os
import time
import zipfile
from functools import lru_cache
from itertools import chain
from pathlib import Path
from uuid import uuid4

import numpy as np

from storage import CatalogError, connect

log = logging.getLogger(__name__)
FLOOR = 1e-3


def pack(scores):
    """Probabilities as they are kept: 0 under FLOOR, 16-bit floats."""
    scores = np.asarray(scores)
    return np.where(scores >= FLOOR, scores, 0).astype(np.float16)


def _replace(path, save):
    """Write a file whole or not at all: a reader never sees half of it, and stopping the app loses nothing."""
    temporary = path.with_name(f'{path.name}.{uuid4().hex}.tmp')
    try:
        with temporary.open('wb') as stream:
            save(stream)
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows refuses while another thread is reading the file; those reads last milliseconds.
                if attempt == 4:
                    raise
                time.sleep(.2)
    finally:
        temporary.unlink(missing_ok=True)


def write(path, scores, labels):
    """Save one recording's probabilities, (windows, classes), with the names of the classes."""
    path, labels = Path(path), np.asarray(labels).astype(str)
    name = hashlib.sha256('\n'.join(labels).encode()).hexdigest()[:16]
    shared = path.parent.parent / f'labels-{name}.npz'
    if not shared.exists():
        _replace(shared, lambda stream: np.savez_compressed(stream, labels=labels))
    _replace(path, lambda stream: np.savez_compressed(stream, scores=pack(scores), labels_file=name, floor=FLOOR))


@lru_cache(maxsize=8)
def _labels(path):
    with np.load(path, allow_pickle=False) as saved:
        labels = saved['labels']
    labels.flags.writeable = False  # shared by every reader
    return labels


def _read(path):
    path = Path(path)
    try:
        with np.load(path, allow_pickle=False) as saved:
            if 'labels_file' in saved.files:
                scores, compact = saved['scores'].astype(np.float32), True
                try:
                    labels = _labels(str(path.parent.parent / f"labels-{saved['labels_file'].item()}.npz"))
                except OSError:
                    raise CatalogError('invalid_scores') from None
            elif 'start_s' in saved.files:
                return None
            else:
                labels, compact = saved['labels'], False
                if 'logits' in saved.files:
                    from scipy.special import softmax
                    # Perch V2 was trained with a softmax head: normalize over ALL classes before any are left out.
                    # Source: https://www.kaggle.com/models/google/bird-vocalization-classifier
                    scores = saved['logits']
                    if scores.ndim == 2 and np.isfinite(scores).all():
                        scores = softmax(scores.astype(np.float64), axis=1).astype(np.float32)
                else:
                    scores = saved['scores']
    except (ValueError, KeyError, EOFError, zipfile.BadZipFile):
        raise CatalogError('invalid_scores') from None
    if (scores.ndim != 2 or labels.ndim != 1 or scores.shape[1] != len(labels) or not len(labels)
            or not np.isfinite(scores).all() or np.any((scores < 0) | (scores > 1))):
        raise CatalogError('invalid_scores')
    return scores, labels, compact


def read(path):
    """One saved analysis as (probabilities (windows, classes), class names), whichever version saved it.
    None for BirdNET 2.4 results saved before 0.3, which hold one row per detection instead."""
    found = _read(path)
    return found and found[:2]


def compact(root):
    """Rewrite the score files saved before 0.5 in the small form, oldest first; returns how many were rewritten.
    Each file is replaced whole, so stopping at any point loses nothing and the next start goes on from there."""
    root = Path(root)
    folder = (root / 'analyses').resolve()
    with connect(root) as db:
        db.execute('CREATE TABLE IF NOT EXISTS compact_scores (id INTEGER PRIMARY KEY CHECK(id=1),'
                   ' through INTEGER NOT NULL, stale INTEGER NOT NULL)')
        db.execute('INSERT OR IGNORE INTO compact_scores VALUES(1,0,0)')
        through, stale = db.execute('SELECT through,stale FROM compact_scores').fetchone()
        rows = db.execute('SELECT id,scores_path FROM analyses WHERE id>? ORDER BY id', (through,)).fetchall()
    done = freed = 0

    def mark():
        with connect(root) as db:
            db.execute('UPDATE compact_scores SET through=?,stale=?', (through, stale))

    try:
        for count, row in enumerate(rows, 1):
            path = Path(row['scores_path'])
            try:
                # Only files this app made in its own folder are ever rewritten.
                found = _read(path) if path.resolve().is_relative_to(folder) else None
                if found and not found[2]:
                    if not stale:
                        # Noted before the first file changes, so a pass that is cut short still gets tidied up.
                        stale = 1; mark()
                    before = path.stat().st_size
                    write(path, *found[:2])
                    done += 1; freed += before - path.stat().st_size
            except (OSError, CatalogError):
                # ponytail: a file that is missing, unreadable or held open stays as it is and still reads the old
                # way; keep a list to try again if such files turn out to be common.
                pass
            through = row['id']
            if count % 64 == 0:
                mark()
    finally:
        mark()
    if stale:
        with connect(root) as db:
            # Pages kept from the old files are built again from the new ones, once.
            db.execute('UPDATE result_revision SET version=version+1 WHERE id=1')
        # What was worked out from the old files is named after their size and date, so it is never found again.
        # Files still being written (*.tmp) are left to their writers.
        for kept in chain(folder.glob('*/*.windows.npz'), *((root / 'window-batches').glob(p) for p in ('*.npz', '*.json.z'))):
            try:
                kept.unlink()
            except OSError:
                pass
        stale = 0; mark()
        log.info('Rewrote %d score files in the small form, freeing %.1f GB', done, freed / 1e9)
    return done

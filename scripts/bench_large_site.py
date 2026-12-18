#!/usr/bin/env python3
"""Build one large synthetic site and time the sidecar's result endpoints in-process (FastAPI TestClient).

Example: .venv/bin/python scripts/bench_large_site.py /tmp/large-site --source .local-data/v03check/data --models poc/models
OUT must be outside the repository: 1,000 five-minute recordings take about 3.4 GB, 10,000 about 34 GB.
An existing OUT is measured again as it is (its earlier marks, search and checks stay); use a new OUT for a clean run.
Recordings are sparse silent WAVs. Scores and embeddings are real Kinglet-B outputs of the SOURCE catalogue's
5-minute recordings, resampled by time of day, with 40% of the detected Japan species' columns swapped per quarter
of the period to widen the species list. Timings go to OUT/results.json (median of the repeats).
"""
import argparse
import json
import multiprocessing as mp
import os
import sqlite3
import statistics
import struct
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'apps/sidecar'))
RATE, ENGINE, DS = 48000, 'kinglet-b', 1
parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('out', type=Path)
parser.add_argument('--source', type=Path, required=True, help='Catalogue (data folder) with Kinglet-B analyses of 5-minute recordings')
parser.add_argument('--models', type=Path, required=True)
parser.add_argument('--recordings', type=int, default=1000)
parser.add_argument('--seconds', type=int, default=300)
args = parser.parse_args()
OUT, root = args.out.resolve(), args.out.resolve() / 'data'
SECONDS, W = args.seconds, args.seconds // 5


def load_source():
    import sqlite_vec
    src = sqlite3.connect(f'file:{args.source.resolve()}/echoroo.sqlite?immutable=1', uri=True); src.row_factory = sqlite3.Row
    src.enable_load_extension(True); sqlite_vec.load(src)
    rows = src.execute('''SELECT a.*, r.recorded_at FROM analyses a JOIN recordings r ON r.id=a.recording_id
        WHERE a.engine=? ORDER BY a.recording_id''', (ENGINE,)).fetchall()
    meta = json.loads(rows[0]['metadata']); meta.pop('channel_index', None)
    scores, embeddings, slots = [], [], {}
    for i, r in enumerate(rows):
        with np.load(r['scores_path']) as z:
            scores.append(z['scores']); labels = z['labels']
        embeddings.append(np.stack([np.frombuffer(x[0], '<f4') for x in src.execute(
            'SELECT v.embedding FROM segments s JOIN vectors v ON v.rowid=s.id WHERE s.analysis_id=? ORDER BY s.start_s', (r['id'],))]))
        local = datetime.fromisoformat(r['recorded_at']) + timedelta(hours=9)
        slots.setdefault(local.hour * 2 + local.minute // 30, []).append(i)
    return rows, meta, np.stack(scores), np.stack(embeddings), labels, slots


def wav(path):
    data = SECONDS * RATE * 2
    with open(path, 'wb') as f:
        f.write(b'RIFF' + struct.pack('<I', 36 + data) + b'WAVEfmt ' + struct.pack('<IHHIIHH', 16, 1, 1, RATE, RATE * 2, 2, 16)
                + b'data' + struct.pack('<I', data))
        f.truncate(44 + data)      # sparse silence: a valid file of the full length, no disk use


def work(task):
    from taxa import display
    path, s, w, q = task
    scores = SOURCE[2][s, w:w + W][:, PERMS[q]]
    np.savez_compressed(path, scores=scores, labels=SOURCE[4])
    return display(scores, [str(x) for x in SOURCE[4]], allowed=JAPAN, seconds=SECONDS)[0]


def build():
    global SOURCE, PERMS, JAPAN
    import analysis
    from fastapi.testclient import TestClient
    from server import create_app
    from storage import connect
    rng = np.random.default_rng(1)
    SOURCE = rows, meta, scores, embeddings, labels, slots = load_source()
    JAPAN = np.isin(labels, meta['species'])
    hitcols = np.flatnonzero(JAPAN & (scores.reshape(-1, scores.shape[2]) >= .1).any(0))
    others = np.setdiff1d(np.flatnonzero(JAPAN), hitcols)

    def permutation():
        p = np.arange(len(labels))
        for c in hitcols:
            if rng.random() < .4:
                o = rng.choice(others); p[[c, o]] = p[[o, c]]
        return p
    PERMS = [permutation() for _ in range(4)]
    root.mkdir(parents=True)
    (root / 'models.json').write_text(json.dumps({'main': ENGINE, 'extra': [], 'confirmed': True, 'directory': str(args.models.resolve())}))
    folder = OUT / 'audio'; folder.mkdir()
    step = 15 if SECONDS == 300 else 10
    timing, t = {}, time.perf_counter()
    for i in range(args.recordings):
        wav(folder / f"A_{(datetime(2025, 4, 1) + timedelta(minutes=step * i)):%Y%m%d_%H%M%S}.wav")
    timing['write_wavs'] = time.perf_counter() - t
    with TestClient(create_app(root, args.models, 'test'), headers={'Authorization': 'Bearer test'}) as client:
        body = dict(folder=str(folder), site_name='Site A', dataset_name='Data A', timezone='Asia/Tokyo', latitude=35.42, longitude=138.73)
        for k in range(3):
            t = time.perf_counter(); r = client.post('/imports/preview', json=body); assert r.status_code == 200, r.text
            timing[f'POST imports/preview #{k}'] = time.perf_counter() - t
        t = time.perf_counter(); r = client.post('/imports', json=body); assert r.status_code == 200, r.text
        timing['POST imports'] = time.perf_counter() - t
    t = time.perf_counter()
    with connect(root) as db:
        job = db.execute("INSERT INTO jobs(dataset_id,status,total,stage) VALUES(?,'complete',?,'finished')", (DS, args.recordings)).lastrowid
        records = [dict(r) for r in db.execute('SELECT * FROM recordings WHERE dataset_id=? ORDER BY id', (DS,))]
    out = root / 'analyses' / str(job); out.mkdir(parents=True)
    tasks = []
    for i, r in enumerate(records):
        local = datetime.fromisoformat(r['original_time'])
        s = int(rng.choice(slots[local.hour * 2 + local.minute // 30])); w = int(rng.integers(0, 60 // W)) * W
        tasks.append((str(out / f"{r['id']}-{ENGINE}.npz"), s, w, 4 * i // len(records)))
    with mp.get_context('fork').Pool(8) as pool:
        candidates = pool.map(work, tasks, chunksize=32)
    timing['write_scores'] = time.perf_counter() - t
    t = time.perf_counter()
    save, np.savez_compressed = np.savez_compressed, lambda *a, **k: None      # the score files are already there
    noise = np.random.default_rng(ord('A'))
    with connect(root) as db:
        for r, (_, s, w, _), found in zip(records, tasks, candidates):
            vectors = embeddings[s, w:w + W] + noise.normal(0, .02, (W, 1536)).astype('<f4') * np.abs(embeddings[s, w:w + W]).mean()
            analysis.save(root, job, r, ENGINE, meta, {}, found, vectors, db=db)
    np.savez_compressed = save
    timing['save_rows'] = time.perf_counter() - t
    print(json.dumps(timing, indent=1), flush=True)
    return timing


def bench(results):
    from fastapi.testclient import TestClient
    from server import create_app
    from storage import connect

    def run(label, fn, repeat=1):
        times, size = [], None
        for _ in range(repeat):
            t = time.perf_counter(); out = fn(); times.append(time.perf_counter() - t)
            if hasattr(out, 'status_code'):
                assert out.status_code == 200, (label, out.status_code, out.text[:300])
                size = len(out.content)
        results[label] = {'ms': [round(x * 1000, 1) for x in times], 'median_ms': round(statistics.median(times) * 1000, 1), 'bytes': size}
        (OUT / 'results.json').write_text(json.dumps(results, indent=1))
        print(f"{label:58s} median {results[label]['median_ms']:>10.1f} ms  first {times[0] * 1000:>10.1f}  n={repeat}", flush=True)
        return out

    with TestClient(create_app(root, args.models, 'test'), headers={'Authorization': 'Bearer test'}) as c:
        get = lambda url: (lambda: c.get(url))
        # What analysis.run does in its 'preparing_results' stage.
        import results_workflow, rollups
        run('prepare: overview() first ever', lambda: results_workflow.overview(root, DS))
        run('prepare: rollups.scan()', lambda: rollups.scan(root, DS))
        ov = c.get(f'/datasets/{DS}/overview').json()
        count = lambda r: max(m.get('candidate_windows') or 0 for m in r['models'])
        counted = [r for r in ov['species'] if r['models'] and count(r) > 0]
        print('species rows', len(ov['species']), 'with candidates', len(counted), 'records', ov['records'], 'period', ov['start_date'], ov['end_date'])
        dates = f"start_date={ov['start_date']}&end_date={ov['end_date']}"
        sid = lambda r: r['species']['id']

        def mark(row, species, on=True):
            r = c.post('/presence/marks', json=dict(dataset_id=DS, species_id=species, recording_id=row['recording_id'],
                                                   start_s=row['start_s'], end_s=row['end_s'], run_id=None, marked=on))
            assert r.status_code == 200, r.text
        # A user who listened: 15 species x up to 20 "this is its call" marks.
        for i, r in enumerate(counted[2:17]):
            url = f"/datasets/{DS}/species/{sid(r)}/presence?source=ai"
            p = run(f'presence?source=ai first visit #{i}', get(url)) if i < 3 else c.get(url)
            for row in p.json()['rows'][:20]:
                mark(row, sid(r))
        common, mid, rare = counted[0], counted[len(counted) // 2], counted[-1]
        run('GET /sites/states', get('/sites/states'), 5)
        run('GET /catalog', get('/catalog'), 5)
        run('GET /datasets/1/recordings', get(f'/datasets/{DS}/recordings'), 5)
        run('GET overview (warm)', get(f'/datasets/{DS}/overview'), 7)
        run('GET overview?dates (warm)', get(f'/datasets/{DS}/overview?{dates}'), 5)
        toggle = c.get(f"/datasets/{DS}/species/{sid(counted[1])}/presence?source=ai").json()['rows'][0]
        state = [False]

        def flip():
            state[0] = not state[0]; mark(toggle, sid(counted[1]), state[0])
        run('GET overview after one new label (incl. the 1 POST)', lambda: (flip(), c.get(f'/datasets/{DS}/overview'))[1], 5)
        run('GET exports', get(f'/datasets/{DS}/exports'), 5)
        run('GET heard/records?limit=1', get(f'/datasets/{DS}/heard/records?limit=1'), 5)
        run('GET rollups (species list page)', get(f'/datasets/{DS}/rollups?{dates}'), 5)
        families = c.get(f'/datasets/{DS}/rollups?{dates}').json()['families']
        if families and families[0]['family']:
            run('GET rollups/{family}', get(f"/datasets/{DS}/rollups/{families[0]['family']['scientific_name']}?{dates}"), 5)
        for name, r in (('common', common), ('mid', mid), ('rare', rare)):
            run(f'GET species/{name} first visit', get(f"/datasets/{DS}/species/{sid(r)}"))
            run(f'GET species/{name} (warm)', get(f"/datasets/{DS}/species/{sid(r)}"), 7)
            run(f'GET species/{name}/presence?source=ai first', get(f"/datasets/{DS}/species/{sid(r)}/presence?source=ai"))
            run(f'GET species/{name}/presence?source=ai (warm)', get(f"/datasets/{DS}/species/{sid(r)}/presence?source=ai"), 5)
        run('GET species/common after one new label (incl. POST)', lambda: (flip(), c.get(f"/datasets/{DS}/species/{sid(common)}"))[1], 5)
        run('GET species/{id}/examples', get(f"/species/{sid(common)}/examples?dataset_id={DS}"), 5)
        cell = next(iter(c.get(f"/datasets/{DS}/species/{sid(common)}").json()['report']['evidence']), None)
        if cell:
            run('GET species/common?cell_date&hour (warm)', get(f"/datasets/{DS}/species/{sid(common)}?cell_date={cell['date']}&hour={cell['hour']}"), 5)
        run('GET heard', get(f'/datasets/{DS}/heard'), 5)
        run('GET heard/records?limit=50', get(f'/datasets/{DS}/heard/records?order=new&limit=50'), 5)
        run('GET heard/records?species_id', get(f"/datasets/{DS}/heard/records?species_id={sid(counted[2])}&limit=50"), 5)
        run('GET heard/species?q=', get(f'/datasets/{DS}/heard/species?q='), 5)
        run('GET species?q=Parus', get('/species?q=Parus'), 5)
        run('GET reports/options', get(f'/reports/options?dataset_id={DS}'), 5)
        run('GET reports', get(f'/reports?dataset_id={DS}'), 5)
        rec = c.get(f'/datasets/{DS}/recordings').json()[100]['id']
        run('GET recordings/{id}/results', get(f'/recordings/{rec}/results'), 5)
        run('GET sources/recording/{id}/spectrogram 15s', get(f'/sources/recording/{rec}/spectrogram?start_s=0&end_s=15'), 5)

        # Search: the scan only, with one saved embedding as the reference (no model, no audio decode).
        import search_runs
        with connect(root) as db:
            vec = np.frombuffer(db.execute('SELECT v.embedding FROM segments s JOIN vectors v ON v.rowid=s.id ORDER BY s.id LIMIT 1 OFFSET 777').fetchone()[0], '<f4').copy()
        sha = ov['models'][0]['model_sha256']
        search_runs.query_embeddings = lambda models, row, start, end, loaded=None, cancel=None, engine='perch': (
            [vec], {'start_s': start, 'end_s': end, 'windows': [], 'engine': engine, 'model_sha256': sha})
        search_runs.load_onnx = lambda models, engine: (None, sha)
        rec = c.get(f'/datasets/{DS}/recordings').json()[5]['id']
        target = sid(counted[3])
        body = dict(dataset_id=DS, species_id=target, clips=[dict(source_kind='recording', source_id=rec, start_s=0, end_s=5)], replace=True)
        run('POST search-runs (scan only; no model/embedding)', lambda: c.post('/search-runs', json=body), 3)
        run('GET presence?source=search', get(f"/datasets/{DS}/species/{target}/presence?source=search"), 5)
        run('GET species/{id}/search-examples', get(f"/datasets/{DS}/species/{target}/search-examples"), 5)
        run('GET heard-examples', get(f"/datasets/{DS}/species/{target}/heard-examples"), 5)
        run('GET overview after search (rebuild)', get(f'/datasets/{DS}/overview'), 1)

        def explore():
            job = c.post('/explore', json={'dataset_id': DS}); assert job.status_code == 200, job.text
            while True:
                with connect(root) as db:
                    row = db.execute('SELECT status,error,stage FROM jobs WHERE id=?', (job.json()['id'],)).fetchone()
                if row['status'] not in ('queued', 'running'):
                    assert row['status'] == 'complete', dict(row); return
                time.sleep(.2)
        if c.get(f'/explore?dataset={DS}').json()['status'] != 'ready':
            run('POST explore build job (sound map)', explore)
        run('GET explore?dataset (status+root node)', get(f'/explore?dataset={DS}&node=0'), 5)
        run('GET explore/points (binary)', get(f'/explore/points?dataset={DS}'), 5)
        run('GET explore/nodes/0/segments', get(f'/explore/nodes/0/segments?dataset={DS}&offset=0'), 5)
        run('GET explore/recorded?node=0', get(f'/explore/recorded?dataset={DS}&node=0'), 5)
        run('GET explore/points/{pos}', get(f'/explore/points/1234?dataset={DS}'), 5)
        run('GET explore/entries/species (common)', get(f"/explore/entries/species?dataset={DS}&species_id={sid(counted[0])}"), 5)
        run('GET explore/entries/examples', get(f"/explore/entries/examples?dataset={DS}&species_id={sid(counted[2])}"), 5)
        run('GET explore/entries/unsure', get(f'/explore/entries/unsure?dataset={DS}'), 5)
        run('GET heard/species?q=&detections=true', get(f'/datasets/{DS}/heard/species?q=&detections=true'), 3)
        run('GET explore/picked', get(f'/explore/picked?dataset={DS}'), 5)

        folder = tempfile.mkdtemp(dir=OUT)

        def export(ids):
            def go():
                o = c.get(f'/datasets/{DS}/overview?{dates}').json()
                return c.post('/workflow-exports', json=dict(dataset_id=DS, start_date=o['start_date'], end_date=o['end_date'],
                              revision=o['revision'], species_ids=ids, folder=folder, locale='ja'))
            return go
        run('POST workflow-exports 1 species (incl. overview GET)', export([sid(counted[2])]), 2)
        run('POST workflow-exports 10 species', export([sid(r) for r in counted[:10]]), 2)
        run('GET exports (after)', get(f'/datasets/{DS}/exports'), 5)

        r = counted[4]
        v = run('POST validations (start check, common species)', lambda: c.post('/validations', json=dict(dataset_id=DS, species_id=sid(r),
                start_date=ov['start_date'], end_date=ov['end_date'], model=r['models'][0]['engine'])))
        run('GET validations/{id}', get(f"/validations/{v.json()['id']}"), 5)
        run('GET overview after starting a check', get(f'/datasets/{DS}/overview'), 1)
        run('GET overview (warm, final state)', get(f'/datasets/{DS}/overview'), 5)


if __name__ == '__main__':
    if Path(__file__).resolve().parents[1] in OUT.parents or OUT == Path(__file__).resolve().parents[1]:
        sys.exit('OUT must be outside the repository')
    results = {}
    if not (root / 'echoroo.sqlite').exists():
        results['build'] = build()
    bench(results)

"""The real-audio PoC pipeline, with per-recording persistence."""
import csv
import hashlib
import json
import logging
import math
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from contextlib import contextmanager, nullcontext, ExitStack
from pathlib import Path

import numpy as np

from audio import read_samples, resample
from models import REGISTRY, available, default_threshold, enabled_engines, main_engine, window_s, configure_birdnet, file_sha256

from species import birdnet_species_mapping
from taxa import display, in_japan
from storage import CatalogError, checked_source, connect

log = logging.getLogger(__name__)


_warmup_thread = None
_warmup_lock = threading.Lock()


def warm_imports():
    try:
        os.environ['ORT_DISABLE_TELEMETRY'] = '1'
        from scipy import signal, special, optimize
        import onnxruntime
        onnxruntime.disable_telemetry_events()
        signal.resample_poly(np.zeros(48, dtype=np.float32), 2, 3)
        signal.resample(np.zeros(32, dtype=np.float32), 48)
        special.softmax(np.zeros((1, 2), dtype=np.float32), axis=1)
    except Exception:
        log.exception('Preloading the analysis libraries failed')


def start_warmup():
    global _warmup_thread
    with _warmup_lock:
        if _warmup_thread is None:
            _warmup_thread = threading.Thread(target=warm_imports, name='analysis-imports', daemon=True)
            _warmup_thread.start()
    return _warmup_thread


def digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_onnx(models, engine):
    # Disable the non-Windows uploader before ORT initializes (also avoids its shutdown race).
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    import onnxruntime as ort
    ort.disable_telemetry_events()
    path = Path(models) / REGISTRY[engine]['files'][0]
    if not path.is_file():
        raise CatalogError("models_missing")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 8
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    if engine.startswith('kinglet-'):
        session = KingletSession(session, Path(models) / REGISTRY[engine]['files'][1])
    return session, file_sha256(path)


def kinglet_head(path):
    """W (classes, d), b and the scientific names of a Kinglet head: the whole Perch vocabulary."""
    if not Path(path).is_file():
        raise CatalogError("models_missing")
    with np.load(path, allow_pickle=False) as head:
        return head['W'].astype(np.float32), head['b'].astype(np.float32), [str(n) for n in head['labels']]


class KingletSession:
    """A Kinglet 0.4 trunk with its head: "logits" over every class and the unit-length "embedding".

    The trunk gives "embedding" and "feature"; logits = feature @ W.T + b. The raw embedding is several times as
    long as a Perch one and varies between windows, so it is always scaled to unit length (as Kinglet itself does).
    """

    def __init__(self, session, head):
        self.session = session
        self.weights, self.bias, _ = kinglet_head(head)

    def run(self, outputs, feeds):
        embedding, feature = self.session.run(['embedding', 'feature'], feeds)
        result = dict(logits=feature @ self.weights.T + self.bias if 'logits' in outputs else None,
                      embedding=embedding / np.maximum(np.linalg.norm(embedding, axis=1, keepdims=True), 1e-30))
        return [result[name] for name in outputs]


def load_perch(models):
    return load_onnx(models, 'perch')


def perch_labels(models):
    path = Path(models) / "perch-labels/assets/labels.csv"
    if not path.is_file():
        raise CatalogError("models_missing")
    with path.open(newline="", encoding="utf-8") as stream:
        return [row[0] for row in list(csv.reader(stream))[1:]]


def perch_label_index(labels, scientific_name):
    mapped = birdnet_species_mapping().get(scientific_name)
    for candidate in (scientific_name, mapped):
        if candidate in labels:
            return labels.index(candidate)
    raise CatalogError("species_not_in_model")


def birdnet_available(models):
    return available(models, 'birdnet')


def plan(root, models, records, site, redo=()):
    """Freeze missing recording/engine pairs before starting the worker."""
    if not available(models, main_engine(root)):
        raise CatalogError('models_missing')
    return pending_pairs(root, models, records, site, redo)


# Analyses saved before 0.3 kept only some classes: BirdNET 2.4 the site's species, Kinglet 0.2.0 Japan's 317 species.
# The user is asked once whether to analyse them again. Old BirdNET results stay in use until then; old Kinglet results
# come from another model file, so they already count as unanalysed and the answer only decides when that starts.
UPGRADABLE = ('birdnet', 'kinglet-b', 'kinglet-s', 'kinglet-xs')


def redo_engines(root):
    """Engines whose pre-0.3 analyses the user chose to do again; until then they count as missing."""
    from models import settings
    return tuple(engine for engine, answer in settings(root).get('upgrade_answers', {}).items()
                 if answer == 'redo' and engine in UPGRADABLE)


def upgrade_status(root, models):
    """Per shown AI with pre-0.3 analyses left, over every site: recordings, their length, sites and the answer."""
    from models import settings
    answers = settings(root).get('upgrade_answers', {})
    with connect(root) as db:
        sites = [r[0] for r in db.execute('SELECT MIN(id) FROM datasets GROUP BY site_id')]
        records = {dataset: [dict(r) for r in db.execute('SELECT id,seconds FROM site_recordings WHERE scope_id=?', (dataset,))]
                   for dataset in sites}
    found = {}
    for dataset, rows in records.items():
        lengths = {r['id']: r['seconds'] for r in rows}
        for engine, ids in partial_analyses(root, rows, ids=True).items():
            if engine not in enabled_engines(root, models):
                continue
            entry = found.setdefault(engine, dict(engine=engine, answer=answers.get(engine), sites=0, recordings=0,
                                                  seconds=0., datasets=[]))
            entry['sites'] += 1
            entry['recordings'] += len(ids)
            entry['seconds'] += sum(lengths[i] for i in ids)
            entry['datasets'].append(dataset)
    return list(found.values())


def pending_pairs(root, models, records, site, redo=()):
    """The same read-only missing-pair calculation for jobs and time estimates. Engines in `redo`, and those the
    user chose to do again, also count analyses that kept only some classes as missing."""
    redo = {*redo, *redo_engines(root)}
    engines = enabled_engines(root, models)
    if not engines or not records:
        return {}
    hashes = {engine: file_sha256(Path(models) / REGISTRY[engine]['files'][0]) for engine in engines}
    classes = {engine: file_sha256(Path(models) / REGISTRY[engine]['files'][1])
               for engine in engines if engine not in ('perch', 'birdnet')}
    with connect(root) as db:
        latest = {(r['recording_id'], r['engine']): r for r in db.execute('''SELECT a.*,
            e.analysis_id IS NOT NULL AS embedded FROM analyses a LEFT JOIN
            (SELECT s.analysis_id FROM vectors v JOIN segments s ON s.id=v.rowid GROUP BY s.analysis_id) e
            ON e.analysis_id=a.id WHERE recording_id IN (SELECT value FROM json_each(?)) AND
            id IN (SELECT MAX(id) FROM analyses GROUP BY recording_id,engine)''',
            (json.dumps([r['id'] for r in records]),))}
        changed = bool(db.execute('SELECT 1 FROM changed_locations WHERE site_id=?', (site.get('id'),)).fetchone())
    pending = {}
    for record in records:
        missing = []
        for engine in engines:
            row = latest.get((record['id'], engine))
            meta = json.loads(row['metadata']) if row else {}
            matches = row is not None and Path(row['scores_path']).is_file() and meta.get('model_sha256') == hashes[engine]
            if matches and REGISTRY[engine]['main_capable']:
                matches = bool(row['embedded'])
            if engine in classes:
                matches &= meta.get('classes_sha256') == classes[engine]
            if engine == 'birdnet':
                if changed or any(key in meta for key in ('latitude', 'longitude')):
                    matches &= all(meta.get(key) == site[key] for key in ('latitude', 'longitude'))
            if matches and engine in redo and engine in UPGRADABLE:
                matches = bool(meta.get('all_classes'))
            if not matches:
                missing.append(engine)
        if missing:
            pending[record['id']] = missing
    return pending


def load_dense(models, engine):
    detector, sha = load_onnx(models, engine)
    path = Path(models) / REGISTRY[engine]['files'][1]
    v3 = engine == 'birdnet-v3'
    count = REGISTRY[engine]['species_count']
    if v3:
        with path.open(newline='', encoding='utf-8-sig') as stream:
            rows = list(csv.DictReader(stream, delimiter=';'))
        names = [r['sci_name'] for r in rows]
        if [int(r['idx']) for r in rows] != list(range(count)):
            raise CatalogError('invalid_scores')
    else:
        names = kinglet_head(path)[2]
    if len(names) != count or len(set(names)) != count:
        raise CatalogError('invalid_scores')
    # Every model answers over its whole vocabulary; the Japan checklist species are the ones shown.
    allowed = [n for n, keep in zip(names, in_japan(names)) if keep]
    meta = dict(all_classes=True, model=REGISTRY[engine]['name'], model_sha256=sha,
                classes_sha256=digest(path), window_s=window_s(engine),
                score_type=REGISTRY[engine]['score_type'], species=allowed,
                stored_top_k=None, display_top_k=5, last_window='zero_pad',
                resampling='scipy.resample_poly')
    if v3:
        meta['candidate_filter'] = candidate_filter()
    return detector, names, meta


def infer_onnx(detector, engine, audio, count, cancel=None):
    """Shared real inference/windowing path for analysis and the local benchmark."""
    vectors, batches = [], []
    batch_size = 1 if engine == 'perch' else 32
    for start in range(0, len(audio), batch_size * 160000):
        if cancel and cancel.is_set():
            raise CatalogError('cancelled')
        chunk = audio[start:start + batch_size * 160000]
        waveform = np.pad(chunk, (0, -len(chunk) % 160000)).reshape(-1, 160000).astype(np.float32)
        if engine == 'perch':
            embedding, scores = detector.run(['embedding', 'label'], {'inputs': waveform})
        elif engine == 'birdnet-v3':
            scores, = detector.run(['predictions'], {'input': np.clip(waveform, -1, 1)})
            embedding = None
            if np.any((scores < 0) | (scores > 1)):
                raise CatalogError('invalid_scores')
        else:
            logits, embedding = detector.run(['logits', 'embedding'], {'waveform': np.clip(waveform, -1, 1)})
            if logits.shape != (len(waveform), count):
                raise CatalogError('invalid_scores')
            # Kinglet 0.4: a softmax over the whole Perch vocabulary, whose non-bird classes take the background.
            probabilities = np.exp(logits - logits.max(axis=1, keepdims=True))
            scores = probabilities / probabilities.sum(axis=1, keepdims=True)
        if scores.shape != (len(waveform), count) or not np.isfinite(scores).all():
            raise CatalogError('invalid_scores')
        if embedding is not None:
            if (embedding.shape != (len(waveform), 1536) or not np.isfinite(embedding).all()
                    or np.any(np.linalg.norm(embedding, axis=1) == 0)):
                raise CatalogError('invalid_scores')
            vectors.extend(embedding)
        batches.append(scores)
    return np.concatenate(batches).astype(np.float32), vectors or None


@contextmanager
def prefetch_audio(records):
    """One batch ahead, including the next recording, with the original polyphase phase."""
    remaining = iter(records)
    size = 32 * 160000
    future = task = None

    def prepare(record, start):
        rate = record['sample_rate']
        frames = round(record['seconds'] * rate)
        total = (frames * 32000 + rate - 1) // rate
        # Whole-second offsets preserve filter phase; context exceeds the default FIR support.
        edge = max(1, math.ceil(11 / min(rate, 32000)))
        first = max(0, start // 32000 - edge)
        last = (start + size) // 32000 + edge
        try:
            native, rate, _ = read_samples(checked_source(record), start=first * rate, stop=min(frames, last * rate))
        except (OSError, RuntimeError):
            raise CatalogError('unreadable_audio') from None
        converted = resample(native, rate)
        offset = start - first * 32000
        return converted[offset:offset + min(size, total - start)]

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='analysis-audio') as pool:
        class Audio:
            def __init__(self, record):
                self.record = record
                rate = record['sample_rate']
                self.total = (round(record['seconds'] * rate) * 32000 + rate - 1) // rate

            def __len__(self):
                return self.total

            def __getitem__(self, part):
                nonlocal future, task
                if task != (self.record, part.start) or part.stop != part.start + size:
                    raise ValueError('Prefetched audio requires sequential batches of 32 windows')
                result = future.result()
                future = None
                if part.stop < self.total:
                    task = (self.record, part.stop)
                else:
                    following = next(remaining, None)
                    task = (following, 0) if following is not None else None
                if task is not None:
                    future = pool.submit(prepare, *task)
                return result

        def read(record):
            nonlocal future, task
            if future is None:
                task = (next(remaining), 0)
                future = pool.submit(prepare, *task)
            return Audio(record)

        try:
            yield read
        finally:
            if future is not None:
                future.cancel()


def partial_analyses(root, records, ids=False):
    """{engine: recordings} whose newest analysis kept only some classes, for the "analyze again?" question; with
    `ids`, the recordings themselves."""
    with connect(root) as db:
        rows = db.execute(f'''SELECT engine,metadata,recording_id FROM analyses WHERE recording_id IN (SELECT value FROM json_each(?))
            AND engine IN ({",".join("?" * len(UPGRADABLE))})
            AND id IN (SELECT MAX(id) FROM analyses GROUP BY recording_id,engine)''',
            (json.dumps([r['id'] for r in records]), *UPGRADABLE)).fetchall()
    found = {}
    for row in rows:
        if not json.loads(row['metadata']).get('all_classes'):
            found.setdefault(row['engine'], []).append(row['recording_id'])
    return found if ids else {engine: len(recordings) for engine, recordings in found.items()}


def birdnet_dense(result, seconds):
    """BirdNET 2.4's all-class sigmoid scores of one recording as (3-s windows, classes), and the class names."""
    ids, probs = np.asarray(result.species_ids)[0], np.asarray(result.species_probs)[0]
    names = np.asarray(result.species_list).astype(str)
    windows = min(ids.shape[0], max(1, math.ceil(seconds / 3 - 1e-9)))
    if ids.ndim != 2 or ids.shape[1] != len(names) or probs.shape != ids.shape:
        raise CatalogError("invalid_scores")
    scores = np.zeros((windows, len(names)), dtype=np.float32)
    scores[np.arange(windows)[:, None], ids[:windows].astype(np.int64)] = probs[:windows]
    if not np.isfinite(scores).all() or np.any((scores < 0) | (scores > 1)):
        raise CatalogError("invalid_scores")
    return scores, names


@lru_cache(maxsize=1)
def candidate_filter():
    path = Path(__file__).parent / "data/japan-birds.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"source": data["sources"], "sha256": digest(path), "species": data["species"]}


def species_mapping_sha256():
    return digest(Path(__file__).parent / "data/japan-birds.json")


def save(root, job, recording, engine, meta, scores, candidates, embeddings=None, db=None):
    output = Path(root) / "analyses" / str(job)
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"{recording['id']}-{engine}.npz"
    np.savez_compressed(path, **scores)
    with (connect(root) if db is None else db) as db:
        aid = db.execute("INSERT INTO analyses(job_id,recording_id,engine,metadata,scores_path) VALUES(?,?,?,?,?)",
                         (job, recording["id"], engine, json.dumps({**meta, "channel_index": 0}), str(path))).lastrowid
        db.executemany("INSERT INTO candidates(analysis_id,start_s,end_s,label,score) VALUES(?,?,?,?,?)",
                       ((aid, *row) for row in candidates))
        if embeddings is not None and len(embeddings):
            vectors = np.asarray(embeddings, dtype='<f4')
            width = window_s(engine)
            first = db.execute('INSERT INTO segments(analysis_id,start_s,end_s) VALUES(?,0,?)',
                               (aid, min(width, recording['seconds']))).lastrowid
            db.executemany('INSERT INTO segments(id,analysis_id,start_s,end_s) VALUES(?,?,?,?)',
                ((first+i, aid, i*width, min((i+1)*width, recording['seconds'])) for i in range(1, len(vectors))))
            db.executemany('INSERT INTO vectors(rowid,embedding) VALUES(?,?)',
                           ((first+i, vector.tobytes()) for i, vector in enumerate(vectors)))


@contextmanager
def prepare_models(models, engines, site, progress=None):
    """Load once and keep inference sessions alive across recording jobs."""
    models = Path(models)
    progress = progress or (lambda stage, done: None)
    labels_path = models / "perch-labels/assets/labels.csv"
    use_birdnet = 'birdnet' in engines
    progress("loading_models", 0)
    acoustic = bird_meta = species = None
    if use_birdnet:
        configure_birdnet(models)
        import birdnet
        from birdnet.acoustic.models.v2_4.tf import AcousticTFDownloaderV2_4
        from birdnet.geo.models.v2_4.tf import GeoTFDownloaderV2_4
        if not (AcousticTFDownloaderV2_4._check_acoustic_model_available("fp32")
                and GeoTFDownloaderV2_4._check_geo_model_available()):
            raise CatalogError("models_missing")
        acoustic = birdnet.load("acoustic", "2.4", "tf", library="litert")
        geo = birdnet.load("geo", "2.4", "tf", library="litert")
        progress("loading_geo", 0)
        # ponytail: year-round geo until seasonal filtering is specified and checked.
        species = geo.predict(site["latitude"], site["longitude"], week=None,
                              min_confidence=0.03).to_structured_array()["species_name"].tolist()
        mapped = birdnet_species_mapping()
        species = [label for label in species if str(label).partition('_')[0] in mapped]
        if not species:
            raise CatalogError("no_geo_species")
        bird_meta = {"model": "BirdNET 2.4 FP32 LiteRT", "model_sha256": digest(acoustic.model_path),
                     "geo_sha256": digest(geo.model_path), "latitude": site["latitude"],
                     "longitude": site["longitude"], "week": None, "geo_threshold": 0.03,
                     "species": species, "species_mapping_sha256": species_mapping_sha256(),
                     "all_classes": True,
                     "score_type": "sigmoid_uncalibrated", "window_s": 3,
                     "stored_threshold": 0, "stored_top_k": None, "display_top_k": 5,
                     "display_threshold": default_threshold('birdnet')}
    session = None
    if 'perch' in engines:
        progress("loading_perch", 0)
        session, model_sha = load_perch(models)
        labels = perch_labels(models)
        perch_meta = {"model": "Perch V2 no_dft", "model_sha256": model_sha,
                      "labels_sha256": digest(labels_path), "window_s": 5,
                      "score_type": "logit", "stored_top_k": None, "display_top_k": 5,
                      "candidate_filter": candidate_filter(),
                      "resampling": "scipy.resample_poly", "last_window": "zero_pad"}
    detectors = {}
    if session is not None:
        detectors['perch'] = (session, labels, perch_meta)
    for engine in REGISTRY:
        if engine in engines and engine not in ('perch', 'birdnet'):
            progress('loading_' + engine, 0)
            detectors[engine] = load_dense(models, engine)
    if use_birdnet:
        progress("loading_birdnet", 0)
    bird_context = acoustic.predict_session(n_workers=1, batch_size=1, top_k=None, max_n_files=1,
        default_confidence_threshold=0) if acoustic else nullcontext()
    # Reuse BirdNET's public session when this edition includes it.
    with bird_context as bird_session:
        if bird_session is not None:
            detectors['birdnet'] = (bird_session, None, bird_meta)
        yield detectors


def run(root, models, job, records, site, cancel, pending=None, loaded=None):
    job_db = None
    def progress(stage, done):
        with (connect(root) if job_db is None else job_db) as db:
            db.execute("UPDATE jobs SET status='running',stage=?,done=? WHERE id=?", (stage, done, job))

    try:
        with ExitStack() as resources:
            # Model acquisition is an explicit setup step, never a hidden job download.
            models = Path(models)
            pending = plan(root, models, records, site) if pending is None else pending
            engines = {engine for pairs in pending.values() for engine in pairs}
            with connect(root) as db:
                db.execute('UPDATE jobs SET total=? WHERE id=?', (sum(map(len, pending.values())), job))
            done = 0
            model_context = prepare_models(models, engines, site, progress) if loaded is None else nullcontext(loaded)
            with model_context as detectors:
                # Open after model workers start; keep each progress/save transaction independent.
                job_db = resources.enter_context(connect(root))
                included_labels = {engine:np.flatnonzero(np.isin(names, meta['species']))
                    for engine, (_, names, meta) in detectors.items() if engine not in ('perch', 'birdnet')}
                # Other engine sets retain their shared whole-recording decode and original batches.
                reader = (resources.enter_context(prefetch_audio([r for r in records if pending.get(r['id'])]))
                          if len(engines) == 1 and all(engine.startswith('kinglet-') for engine in engines) else None)
                for record in records:
                    if cancel.is_set():
                        break
                    pairs = pending.get(record['id'], [])
                    if not pairs:
                        continue
                    path = checked_source(record)
                    audio = None
                    try:
                        if reader:
                            native, rate = reader(record), 32000
                        else:
                            native, rate, _ = read_samples(path)
                    except (OSError, RuntimeError):
                        raise CatalogError('unreadable_audio') from None
                    if any(engine != 'birdnet' for engine in pairs):
                        audio = resample(native, rate)
                    if 'birdnet' in pairs:
                        bird_session, _, bird_meta = detectors['birdnet']
                        progress("birdnet", done)
                        # BirdNET retains its native duration and per-window 48-kHz conversion.
                        result = bird_session.run_arrays((native, rate))
                        if len(result.unprocessable_inputs):
                            raise CatalogError("unreadable_audio")
                        # Every class is kept; the site's species are chosen when the results are shown.
                        scores, names = birdnet_dense(result, record["seconds"])
                        candidates, _ = display(scores, names, allowed=np.isin(names, bird_meta["species"]),
                                                score_type="sigmoid", threshold=default_threshold('birdnet'),
                                                window_s=3, seconds=record["seconds"])
                        checked_source(record)
                        save(root, job, record, "birdnet", bird_meta, {"scores": scores, "labels": names},
                             candidates, db=job_db)
                        done += 1
                    del native
                    if cancel.is_set():
                        break
                    if not any(engine != 'birdnet' for engine in pairs):
                        continue
                    for engine in pairs:
                        if engine == 'birdnet' or cancel.is_set():
                            continue
                        progress(engine, done)
                        detector, names, meta = detectors[engine]
                        scores, vectors = infer_onnx(detector, engine, audio, len(names), cancel)
                        candidates = []
                        if engine != 'perch':
                            included = included_labels[engine]
                            mask = np.zeros(len(names), dtype=bool); mask[included] = True
                            candidates, _ = display(scores, names, allowed=mask, seconds=record['seconds'])
                        checked_source(record)
                        save(root, job, record, engine, meta,
                             {'logits' if engine == 'perch' else 'scores': scores, 'labels': np.array(names)},
                             candidates, vectors, db=job_db)
                        done += 1
                        progress(engine, done)
            if not cancel.is_set():
                progress('preparing_results', done)
                with job_db as db:
                    dataset_id = db.execute('SELECT dataset_id FROM jobs WHERE id=?', (job,)).fetchone()[0]
                from results_workflow import overview
                overview(root, dataset_id)
                import rollups
                rollups.scan(root, dataset_id)
            with job_db as db:
                db.execute("UPDATE jobs SET status=?,stage='finished' WHERE id=?",
                           ("cancelled" if cancel.is_set() else "complete", job))
    except Exception as error:
        if isinstance(error, CatalogError) and str(error) == 'cancelled':
            with connect(root) as db:
                db.execute("UPDATE jobs SET status='cancelled',stage='finished' WHERE id=?", (job,))
            return
        log.exception('Analysis job %s failed', job)
        with connect(root) as db:
            db.execute("UPDATE jobs SET status='failed',error=? WHERE id=?",
                       (str(error) if isinstance(error, CatalogError) else "analysis_failed", job))

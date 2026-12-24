"""Loopback-only desktop sidecar. Run with --data and --models."""
import argparse
import json
import logging
import multiprocessing
import re
import secrets
import socket
import sys
import threading
from datetime import date
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from storage import SCHEMA_VERSION, CatalogError, checked_source, connect, initialize, no_seconds, preview_folder
from species import decorate_candidates, initialize_species, list_species, save_species
import models as model_registry
from models import Engine, SpeciesEngine, ValidationEngine

log = logging.getLogger(__name__)


class SiteEdit(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class DatasetEdit(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)


class DeleteRequest(BaseModel):
    dataset_id: int | None = None
    revision: str = Field(min_length=64, max_length=64)


class PreviewRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    folder: str
    site_id: int | None = None
    timezone: str


class ImportRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    folder: str
    site_id: int | None = None
    site_name: str = Field(min_length=1, max_length=200)
    dataset_name: str = Field(min_length=1, max_length=200)
    timezone: str
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class JobRequest(BaseModel):
    dataset_id: int
    recording_id: int | None = None
    redo: list[str] = []  # engines whose partial (pre-0.3) analyses are done again


class ExploreRequest(BaseModel):
    dataset_id: int


ScientificName = Annotated[str, Field(min_length=1, max_length=200)]


class PickedEdit(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    dataset_id: int = Field(ge=1)
    recording_id: int = Field(ge=1)
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)
    sound_type: Literal['', 'song', 'call']
    quality: Literal['', 'A', 'B', 'C', 'D', 'E']
    others: bool

    @model_validator(mode='after')
    def valid_interval(self):
        if self.end_s <= self.start_s:
            raise ValueError('invalid interval')
        return self


class PickedExportRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    dataset_id: int = Field(ge=1)
    folder: str = Field(min_length=1)


class PickedSearchRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    dataset_id: int = Field(ge=1)
    species: ScientificName


class ModelSelection(BaseModel):
    main: str
    extra: list[str]


class ModelBenchmarkRequest(BaseModel):
    engine: str | None = None


class SpeciesRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    scientific_name: str = Field(min_length=1, max_length=200)
    # A missing language keeps its saved name; an empty one removes it.
    ja: str | None = Field(default=None, max_length=200)
    en: str | None = Field(default=None, max_length=200)


class ReferenceRequest(BaseModel):
    path: str = Field(min_length=1)


class SearchRequest(BaseModel):
    dataset_id: int
    start_date: date | None = None
    end_date: date | None = None
    source_kind: Literal["recording", "reference"]
    source_id: int
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)
    limit: int = Field(default=30, ge=1, le=100)


class ClipRequest(BaseModel):
    source_kind: Literal['recording', 'reference']
    source_id: int
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)


class SearchRunRequest(BaseModel):
    dataset_id: int
    species_id: str
    start_date: date | None = None
    end_date: date | None = None
    clips: list[ClipRequest] = Field(min_length=1, max_length=20)
    # Make the species' search at this site again, in place of the current one (examples added on the search page).
    replace: bool = False


class MapClip(ClipRequest):
    dataset_id: int = Field(ge=1)
    species_id: str


class ExampleRef(BaseModel):
    kind: Literal['named', 'confirmed', 'unverified']
    origin: Literal['quiz', 'xeno-canto', 'search-reference', 'presence', 'validation']
    id: int | Annotated[str, Field(max_length=100)]


# The examples the reviewer could listen to when answering; stored for reproducibility.
ExamplesSnapshot = Annotated[list[ExampleRef] | None, Field(max_length=50)]


class ExamplesRequest(BaseModel):
    dataset_id: int
    validation_id: int | None = None


class XCKeyRequest(BaseModel):
    key: str = Field(max_length=500, pattern=r'^\S*$')


class DetectionReportRequest(BaseModel):
    dataset_id: int
    engine: Engine
    model_sha256: str
    threshold: float = Field(ge=0, le=1, allow_inf_nan=False)
    start_date: date
    end_date: date
    species_id: str | None = None
    base_report_id: int | None = None


class ScopeRequest(BaseModel):
    dataset_id: int
    species_id: str
    start_date: date
    end_date: date


class ValidationRequest(ScopeRequest):
    model: ValidationEngine
    model_id: int | None = Field(default=None, ge=1)


class ValidationAnswer(BaseModel):
    item_id: int
    verdict: Literal['target', 'other', 'unknown']
    version: int | None = Field(default=None, ge=0)
    examples_snapshot: ExamplesSnapshot = None


class PresenceMark(BaseModel):
    dataset_id: int
    species_id: str
    recording_id: int
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)
    run_id: int | None = None
    marked: bool


class PresenceMiss(ScopeRequest):
    source: Literal['ai', 'search']
    listened: int = Field(ge=1, le=1000)


class RollupAnswer(BaseModel):
    dataset_id: int
    recording_id: int
    start_s: float
    end_s: float
    family: str
    kind: Literal['species', 'family', 'not_bird', 'unknown'] | None
    species_id: str | None = None

    @model_validator(mode='after')
    def species_named(self):
        if (self.kind == 'species') != (self.species_id is not None):
            raise ValueError('species_id goes with kind "species"')
        return self


class HeardFix(BaseModel):
    dataset_id: int
    ids: list[int] = Field(min_length=1, max_length=2000)
    action: Literal['present', 'absent', 'unknown', 'other', 'add', 'no_bird', 'delete']
    species_id: str | None = None

    @model_validator(mode='after')
    def species_named(self):
        if (self.action in ('other', 'add')) != (self.species_id is not None):
            raise ValueError('species_id goes with "other" and "add"')
        return self


class MapAnswer(BaseModel):
    dataset_id: int
    recording_id: int
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)
    species_id: str | None = None
    verdict: Literal['present', 'absent', 'unknown', 'withdraw', 'no_bird', 'complete', 'incomplete']

    @model_validator(mode='after')
    def species_named(self):
        if (self.verdict in ('no_bird', 'complete', 'incomplete')) != (self.species_id is None):
            raise ValueError('species_id goes with the verdicts about a species')
        return self


class ModelSharing(BaseModel):
    dataset_id: int = Field(ge=1)
    species_id: str
    all_sites: bool


class ToFolder(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    folder: str = Field(min_length=1)
    hide_site: bool = False


class ModelChoice(BaseModel):
    model_id: int = Field(ge=1)


class ModelUse(BaseModel):
    dataset_id: int = Field(ge=1)
    start_date: date | None = None
    end_date: date | None = None


class FromFile(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    dataset_id: int = Field(ge=1)
    path: str = Field(min_length=1)
    species_id: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    inspect: bool = False


class OtherSpecies(BaseModel):
    dataset_id: int
    recording_id: int
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)
    of: str
    species_id: str
    screen: Literal['validation', 'training', 'species_mark']
    on: bool


class PresenceMissDelete(BaseModel):
    dataset_id: int
    species_id: str


class ModelLabel(BaseModel):
    segment_id: int
    label: Literal['target', 'other', 'unknown'] | None


class EvidenceSelection(BaseModel):
    recording_id: int
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)


class ReportExportRequest(BaseModel):
    folder: str
    svg: str | None = Field(default=None, max_length=10_000_000)
    png: str | None = Field(default=None, max_length=24_000_000)
    audio: list[EvidenceSelection] = Field(default_factory=list, max_length=200)


class WorkflowExportRequest(BaseModel):
    dataset_id: int
    start_date: date
    end_date: date
    revision: str
    species_ids: list[str] = Field(min_length=1,max_length=1000)
    folder: str
    locale: Literal['ja','en'] = 'en'


class QuizSelection(BaseModel):
    clip_ids: list[int] = Field(min_length=1, max_length=2000)
    count: int = Field(default=10, ge=1, le=50)


class QuizSetRequest(QuizSelection):
    name: str = Field(min_length=1, max_length=200)
    model_config = ConfigDict(str_strip_whitespace=True)


class QuizCredit(BaseModel):
    recordist: str = Field(default='', max_length=200)
    source_url: str = Field(default='', max_length=1000)
    license: str = Field(default='', max_length=1000)


class QuizClipRequest(ClipRequest):
    species_id: str
    sound_type: Literal['song', 'call', 'other'] = 'other'
    note: str = Field(default='', max_length=2000)
    credit: QuizCredit = Field(default_factory=QuizCredit)


class QuizAnswerRequest(BaseModel):
    position: int = Field(ge=0)
    species_id: str | None = None


class QuizEnabledRequest(BaseModel):
    enabled: bool


def create_app(root, models, token):
    model_registry.configure_birdnet(models)
    import audio
    audio.index_dir = Path(root) / "mp3-index"
    # Why the catalog cannot be opened, or None. Data made by a newer app needs an app update, never a deletion.
    incompatible = None
    if initialize(root):
        initialize_species(root)
        model_registry.configure(root, models)
    else:
        with connect(root) as db:
            newer = db.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION
        incompatible = "data_newer" if newer else "data_incompatible"
    cancel = threading.Event()
    operation_cancel = threading.Event()
    lock = threading.Lock()
    folder_scan = {'progress': None, 'kept': {}}  # the running folder scan's {done, total}; the last preview's rows
    worker = None
    gate = threading.Condition()
    requests = 0
    managing = False

    def request_lease():
        nonlocal requests
        with gate:
            gate.wait_for(lambda: not managing)
            requests += 1
        try:
            yield
        finally:
            with gate:
                requests -= 1

    @contextmanager
    def management_change():
        nonlocal managing
        with gate:
            if requests != 1 or (worker and worker.is_alive()):
                raise CatalogError('management_busy')
            managing = True
        try:
            yield
        finally:
            with gate:
                managing = False
                gate.notify_all()

    @asynccontextmanager
    async def lifespan(app):
        from analysis import start_warmup
        start_warmup()
        yield
        cancel.set()
        operation_cancel.set()
        if worker:
            # BirdNET closes its own workers before returning from predict.
            worker.join()

    def authorize(request: Request):
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
        # Audio uses the same short-lived session token; access logging is disabled.
        if request.url.path.endswith(("/audio", "/image")):
            supplied = request.query_params.get("token", supplied)
        if not secrets.compare_digest(supplied, token):
            raise HTTPException(401, "unauthorized")

    def require_compatible(request: Request):
        if incompatible and request.url.path != "/health":
            raise CatalogError(incompatible)

    app = FastAPI(lifespan=lifespan, dependencies=[Depends(authorize), Depends(require_compatible), Depends(request_lease)],
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(CatalogError)
    async def catalog_error(request, error):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        # Where and why only: the values may be long, and the page shows just "check the input".
        log.warning('Request %s %s refused: %s', request.method, request.url.path,
                    '; '.join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()))
        return JSONResponse({"detail": "invalid_input"}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, error):
        # An unknown address or method means the page and the service are out of step; leave a trace of it.
        if error.status_code in (404, 405):
            log.warning('Request %s %s answered %s', request.method, request.url.path, error.status_code)
        return JSONResponse({"detail": error.detail}, status_code=error.status_code, headers=error.headers)

    @app.exception_handler(Exception)
    async def unexpected_error(request, error):
        log.error('Request %s failed', request.url.path, exc_info=error)
        return JSONResponse({"detail": "unknown_error"}, status_code=500)

    @app.get("/health")
    def health():
        from analysis import birdnet_available
        return {"status": incompatible or "ok", "data_folder": str(root),
                "birdnet": birdnet_available(models), "models": model_registry.enabled_engines(root, models),
                "detail": incompatible}

    @app.get('/models')
    def detection_models():
        return model_registry.list_models(root, models)

    @app.put('/models')
    def select_models(body: ModelSelection):
        with lock:
            return model_registry.set_selection(root, models, body.main, body.extra)

    @app.post('/models/benchmark')
    def benchmark_models(body: ModelBenchmarkRequest | None = None):
        if not lock.acquire(blocking=False):
            raise HTTPException(409, 'job_busy')
        try:
            if worker and worker.is_alive():
                raise HTTPException(409, 'job_busy')
            from model_benchmark import benchmark
            return benchmark(root, models, body.engine if body else None)
        finally:
            lock.release()

    @app.get('/datasets/{dataset_id}/overview')
    def dataset_overview(dataset_id: int, start_date: date | None = None, end_date: date | None = None):
        from results_workflow import overview
        return overview(root,dataset_id,start_date.isoformat() if start_date else None,end_date.isoformat() if end_date else None)

    @app.post('/explore')
    def explore_start(body: ExploreRequest):
        nonlocal worker
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409, 'job_busy')
            from explore import _context, build
            analyses = _context(root, body.dataset_id)[3]
            with connect(root) as db:
                job = db.execute("INSERT INTO jobs(dataset_id,status,total,stage) VALUES(?,'queued',?,'explore_checking')",
                                 (body.dataset_id, len(analyses))).lastrowid
            operation_cancel.clear()
            def work():
                try:
                    build(root, body.dataset_id, job, operation_cancel)
                except Exception as error:
                    # build records the translated failure or cancellation on the job; the log keeps why.
                    if not (isinstance(error, CatalogError) and str(error) == 'cancelled'):
                        log.exception('Sound map build %s failed', job)
            worker = threading.Thread(target=work)
            worker.start()
        return {'id': job}

    @app.get('/explore')
    def explore_status(dataset: int = Query(ge=1), node: int = Query(default=0, ge=0)):
        from explore import status
        try:
            return status(root, dataset, node)
        except CatalogError as error:
            if str(error) == 'not_found':
                raise HTTPException(404, 'not_found') from None
            raise

    @app.get('/explore/entries/{entry}')
    def explore_entry(entry: Literal['species', 'examples', 'unsure'], dataset: int = Query(ge=1), species_id: str | None = None):
        import map_entries
        if entry == 'unsure':
            return map_entries.unsure(root, dataset)
        if species_id is None:
            raise CatalogError('invalid_input')
        return (map_entries.by_species if entry == 'species' else map_entries.by_examples)(root, dataset, species_id)

    @app.post('/explore/entries/clip')
    def explore_clip(body: MapClip):
        import map_entries
        # Listening to the clip runs the AI, as a search does: not while a job is running.
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409, 'job_busy')
            return map_entries.by_clip(root, models, body.dataset_id, body.species_id, body.source_kind, body.source_id, body.start_s, body.end_s)

    @app.get('/explore/recorded')
    def explore_recorded(dataset: int = Query(ge=1), node: int = Query(ge=0)):
        import map_entries
        return map_entries.recorded(root, dataset, node)

    @app.get('/explore/points')
    def explore_points(dataset: int = Query(ge=1)):
        from explore import points_file
        return FileResponse(points_file(root, dataset), media_type='application/octet-stream')

    @app.get('/explore/points/{position}')
    def explore_point(position: int, dataset: int = Query(ge=1)):
        from explore import point_segment
        try:
            return point_segment(root, dataset, position)
        except CatalogError as error:
            if str(error) == 'not_found':
                raise HTTPException(404, 'not_found') from None
            raise

    @app.get('/explore/points/{position}/group')
    def explore_point_group(position: int, dataset: int = Query(ge=1), node: int = Query(ge=0)):
        from explore import point_group
        return point_group(root, dataset, node, position)

    # POST carries `first`, the positions listed before the others: too many for a URL.
    @app.get('/explore/nodes/{node}/segments')
    @app.post('/explore/nodes/{node}/segments')
    def explore_node_segments(node: int, dataset: int = Query(ge=1),
                              offset: int = Query(default=0, ge=0),
                              near: int | None = Query(default=None, ge=0),
                              first: list[int] = Body(default=[], embed=True)):
        from explore import node_segments
        try:
            return node_segments(root, dataset, node, offset, near, first)
        except CatalogError as error:
            if str(error) == 'not_found':
                raise HTTPException(404, 'not_found') from None
            raise

    def picked_result(function, *args):
        try:
            return function(*args)
        except CatalogError as error:
            if str(error) == 'not_found':
                raise HTTPException(404, 'not_found') from None
            raise

    @app.get('/explore/picked')
    def picked_list(dataset: int = Query(ge=1)):
        from picked import list_picked
        return picked_result(list_picked, root, dataset)

    @app.put('/explore/picked')
    def picked_put(body: PickedEdit):
        from picked import put
        return picked_result(put, root, body)

    @app.delete('/explore/picked')
    def picked_delete(dataset: int = Query(ge=1), recording_id: int = Query(ge=1),
                      start_s: float = Query(ge=0, allow_inf_nan=False),
                      end_s: float = Query(gt=0, allow_inf_nan=False)):
        from picked import delete
        if end_s <= start_s:
            raise HTTPException(422, 'invalid_input')
        return picked_result(delete, root, dataset, recording_id, start_s, end_s)

    @app.post('/explore/picked/search')
    def picked_search(body: PickedSearchRequest):
        from picked import search_examples
        return picked_result(search_examples, root, body.dataset_id, body.species)

    @app.post('/explore/picked/export')
    def picked_export(body: PickedExportRequest):
        from picked import export
        with lock:
            return picked_result(export, root, body)

    @app.get('/datasets/{dataset_id}/species/{species_id}')
    def species_overview(dataset_id: int, species_id: str, start_date: date | None = None, end_date: date | None = None,
                         engine: SpeciesEngine = 'auto',
                         model_id: int | None = Query(default=None,ge=1),
                         cell_date: date | None = None, hour: int | None = Query(default=None,ge=0,le=23)):
        from results_workflow import species_result
        return species_result(root,dataset_id,species_id,start_date.isoformat() if start_date else None,
            end_date.isoformat() if end_date else None,engine,cell_date.isoformat() if cell_date else None,hour,model_id)

    @app.get('/datasets/{dataset_id}/exports')
    def workflow_exports(dataset_id: int):
        with connect(root) as db:
            rows=db.execute('SELECT id,path,created_at,snapshot FROM workflow_exports WHERE dataset_id IN (SELECT id FROM datasets WHERE site_id=(SELECT site_id FROM datasets WHERE id=?)) ORDER BY id DESC',(dataset_id,))
            result=[]
            for row in rows:
                snap=json.loads(row['snapshot'])
                if not all(model_registry.result_visible(root, r) for r in snap['results']):
                    continue
                result.append({'id':row['id'],'path':row['path'],'created_at':row['created_at'],'results':snap['results'],
                    'format':snap.get('format'),'folder_path':snap.get('folder_path'),
                    'species':snap.get('selected_species',[]),'start_date':snap.get('start_date'),'end_date':snap.get('end_date')})
            return result

    @app.post('/workflow-exports')
    def workflow_export(body: WorkflowExportRequest):
        from workflow_export import export
        with lock:
            operation_cancel.clear()
            try:return export(root,body,operation_cancel)
            except OSError:raise CatalogError('report_write_failed') from None

    @app.post('/workflow-exports/{export_id}/open')
    def workflow_export_open(export_id: int,kind: Literal['document','folder']='document'):
        from workflow_export import open_export
        return open_export(root,export_id,kind)

    @app.get('/datasets/{dataset_id}/species/{species_id}/presence')
    def presence_list(dataset_id: int, species_id: str, source: Literal['ai', 'search'] = 'ai',
                      start_date: date | None = None, end_date: date | None = None):
        from presence import candidates
        return candidates(root, dataset_id, species_id, source, start_date.isoformat() if start_date else None,
                          end_date.isoformat() if end_date else None)

    @app.get('/datasets/{dataset_id}/rollups')
    def rollup_summary(dataset_id: int, start_date: date | None = None, end_date: date | None = None):
        import rollups
        return rollups.summary(root, dataset_id, start_date.isoformat() if start_date else None,
                               end_date.isoformat() if end_date else None)

    @app.get('/datasets/{dataset_id}/rollups/{family}')
    def rollup_family(dataset_id: int, family: str, start_date: date | None = None, end_date: date | None = None):
        import rollups
        return rollups.family_sounds(root, dataset_id, family, start_date.isoformat() if start_date else None,
                                     end_date.isoformat() if end_date else None)

    @app.post('/rollups/answers')
    def rollup_answer(body: RollupAnswer):
        import rollups
        return rollups.answer(root, body)

    @app.get('/datasets/{dataset_id}/heard')
    def heard_summary(dataset_id: int, species_id: str | None = None):
        import heard
        return heard.summary(root, dataset_id, species_id)

    @app.get('/datasets/{dataset_id}/heard/records')
    def heard_records(dataset_id: int, species_id: str | None = None, verdict: Literal['present', 'absent', 'unknown'] | None = None,
                      screen: str | None = None, day: date | None = None, order: Literal['new', 'old', 'time'] = 'new',
                      offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=500)):
        import heard
        return heard.records(root, dataset_id, species_id, verdict, screen, day.isoformat() if day else None, order, offset, limit)

    @app.get('/datasets/{dataset_id}/heard/sound')
    def heard_sound(dataset_id: int, recording_id: int, start_s: float, end_s: float, blank: bool = False):
        import heard
        return heard.sound(root, dataset_id, recording_id, start_s, end_s, blank)

    @app.post('/heard/fix')
    def heard_fix(body: HeardFix):
        import heard
        return heard.fix(root, body)

    @app.get('/datasets/{dataset_id}/heard/others')
    def heard_others(dataset_id: int, recording_id: int, start_s: float, end_s: float, of: str):
        import heard
        return heard.others(root, dataset_id, recording_id, start_s, end_s, of)

    @app.post('/heard/others')
    def heard_set_other(body: OtherSpecies):
        import heard
        return heard.set_other(root, body)

    @app.post('/heard/map-answer')
    def heard_map_answer(body: MapAnswer):
        import heard
        return heard.map_answer(root, body)

    @app.get('/datasets/{dataset_id}/heard/species')
    def heard_pick_species(dataset_id: int, q: str = '', detections: bool = False):
        import heard
        found = heard.pick_species(root, q, dataset_id)
        if detections:
            # For the sound map's "by species" way in: how many of the map's sounds the AI detected each choice in.
            import map_entries
            counts = map_entries.detections(root, dataset_id, [(row['scientific_name'], 'family' if rows is found['families'] else 'species')
                                                               for rows in (found['species'], found['families']) for row in rows])
            for rows in (found['species'], found['families']):
                for row in rows:
                    row['detected'] = counts.get(row['scientific_name'])
        return found

    @app.get('/datasets/{dataset_id}/species/{species_id}/heard-examples')
    def heard_examples(dataset_id: int, species_id: str):
        import heard
        return heard.search_examples(root, dataset_id, species_id)

    @app.get('/datasets/{dataset_id}/species/{species_id}/search-examples')
    def search_examples(dataset_id: int, species_id: str):
        from search_runs import examples
        return examples(root, dataset_id, species_id)

    @app.post('/presence/marks')
    def presence_mark(body: PresenceMark):
        from presence import set_mark
        return set_mark(root, body)

    @app.post('/presence/misses')
    def presence_miss(body: PresenceMiss):
        from presence import record_miss
        return record_miss(root, body)

    @app.post('/presence/misses/delete')
    def presence_miss_delete(body: PresenceMissDelete):
        from presence import delete_misses
        return delete_misses(root, body)

    @app.get('/datasets/{dataset_id}/species/{species_id}/custom-model')
    def custom_model_readiness(dataset_id: int, species_id: str, start_date: date | None = None, end_date: date | None = None,
                               batch: bool = False, skip: list[int] = Query(default=[], max_length=2000)):
        from custom_models import readiness
        from results_workflow import context
        ctx = context(root, dataset_id, start_date.isoformat() if start_date else None, end_date.isoformat() if end_date else None)
        return readiness(root, ctx, species_id, batch, skip)

    @app.get('/datasets/{dataset_id}/species/{species_id}/test-sounds')
    def species_test_sounds(dataset_id: int, species_id: str, start_date: date | None = None, end_date: date | None = None):
        import test_sounds
        from results_workflow import context
        ctx = context(root, dataset_id, start_date.isoformat() if start_date else None, end_date.isoformat() if end_date else None)
        return test_sounds.report(root, ctx, species_id)

    @app.post('/datasets/{dataset_id}/species/{species_id}/test-phase')
    def species_test_phase(dataset_id: int, species_id: str):
        import test_sounds
        from results_workflow import context
        return test_sounds.freeze(root, context(root, dataset_id), species_id)

    @app.post('/datasets/{dataset_id}/species/{species_id}/labels')
    def custom_model_label(dataset_id: int, species_id: str, body: ModelLabel):
        from custom_models import set_label
        return set_label(root, dataset_id, species_id, body.segment_id, body.label)

    @app.post('/custom-models')
    def custom_model_create(body: ScopeRequest):
        from custom_models import create
        from results_workflow import context
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409,'job_busy')
            operation_cancel.clear()
            return create(root, context(root, body.dataset_id, body.start_date.isoformat(), body.end_date.isoformat()),
                          body.species_id, operation_cancel)

    @app.post('/custom-models/sharing')
    def custom_model_sharing(body: ModelSharing):
        import sharing
        return sharing.set_all_sites(root, body.dataset_id, body.species_id, body.all_sites)

    @app.post('/custom-models/import')
    def custom_model_import(body: FromFile):
        import sharing
        from results_workflow import context
        if body.inspect:
            try:  # how the file's AI does on this site's test sounds, when the site has been analysed
                here = context(root, body.dataset_id, body.start_date.isoformat() if body.start_date else None, body.end_date.isoformat() if body.end_date else None)
            except CatalogError:
                here = None
            return sharing.inspect(root, body.path, here)
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409, 'job_busy')
            ctx = context(root, body.dataset_id, body.start_date.isoformat() if body.start_date else None, body.end_date.isoformat() if body.end_date else None)
            return sharing.import_model(root, ctx, body.path, body.species_id)

    @app.get('/datasets/{dataset_id}/species/{species_id}/ai-versions')
    def species_ai_versions(dataset_id: int, species_id: str, start_date: date | None = None, end_date: date | None = None):
        import sharing
        from results_workflow import context
        return sharing.versions(root, context(root, dataset_id, start_date.isoformat() if start_date else None, end_date.isoformat() if end_date else None), species_id)

    @app.post('/datasets/{dataset_id}/species/{species_id}/ai-versions/set-aside')
    def species_ai_set_aside(dataset_id: int, species_id: str, body: ModelChoice):
        import sharing
        from results_workflow import context
        return sharing.set_aside(root, context(root, dataset_id), species_id, body.model_id)

    @app.post('/custom-models/{model_id}/use')
    def custom_model_use(model_id: int, body: ModelUse):
        import sharing
        from results_workflow import context
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409, 'job_busy')
            return sharing.use(root, context(root, body.dataset_id, body.start_date.isoformat() if body.start_date else None,
                                             body.end_date.isoformat() if body.end_date else None), model_id)

    @app.post('/custom-models/{model_id}/export')
    def custom_model_export(model_id: int, body: ToFolder):
        import sharing
        return sharing.export_model(root, model_id, body.folder, body.hide_site)

    @app.post('/datasets/{dataset_id}/heard/export')
    def heard_export(dataset_id: int, body: ToFolder):
        import sharing
        return sharing.export_heard(root, dataset_id, body.folder)

    @app.post('/datasets/{dataset_id}/heard/import')
    def heard_import(dataset_id: int, body: FromFile):
        import sharing
        with lock:
            return sharing.import_heard(root, dataset_id, body.path)

    @app.get('/custom-models/{model_id}')
    def custom_model_detail(model_id: int):
        from custom_models import get_model
        return get_model(root,model_id)

    @app.post('/custom-models/{model_id}/delete')
    def custom_model_delete(model_id: int):
        from custom_models import delete_model
        with management_change():
            return delete_model(root,model_id)

    @app.post('/validations')
    def validation_start(body: ValidationRequest):
        from validation import start_session
        if (body.model == 'custom') != (body.model_id is not None):
            raise CatalogError('invalid_input')
        with lock:
            return start_session(root,body)

    @app.get('/validations/{session_id}')
    def validation_view(session_id: int, item_id: int | None = None):
        from validation import view_session
        return view_session(root,session_id,item_id=item_id)

    @app.post('/validations/{session_id}/extend')
    def validation_extend(session_id: int):
        from validation import extend
        with lock:
            return extend(root,session_id)

    @app.post('/validations/{session_id}/answers')
    def validation_answer(session_id: int,body: ValidationAnswer):
        from validation import answer
        with lock:
            return answer(root,session_id,body.item_id,body.verdict,body.version,
                          [r.model_dump() for r in body.examples_snapshot] if body.examples_snapshot is not None else None)

    @app.post('/validations/{session_id}/delete')
    def validation_delete(session_id: int):
        from validation import delete_check
        with lock:
            return delete_check(root,session_id)

    @app.get("/catalog")
    def catalog():
        # No lock: it answers while a folder scan holds it, with that scan's progress.
        with connect(root) as db:
            return {"sites": [dict(r) for r in db.execute("SELECT * FROM sites")],
                    "datasets": [dict(r) for r in db.execute("SELECT * FROM datasets ORDER BY id DESC")],
                    "jobs": [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 20")],
                    "scan": folder_scan['progress']}

    @app.get('/sites/states')
    def sites_states():
        from management import site_states
        return site_states(root)

    @app.get('/sites/{site_id}/management')
    def site_management(site_id: int):
        from management import site_details
        return site_details(root, site_id)

    @app.post('/sites/{site_id}/edit')
    def site_edit(site_id: int, body: SiteEdit):
        from management import edit_site
        with management_change():
            return edit_site(root, site_id, body)

    @app.post('/sites/{site_id}/datasets/{dataset_id}/edit')
    def dataset_edit(site_id: int, dataset_id: int, body: DatasetEdit):
        from management import edit_dataset
        with management_change():
            return edit_dataset(root, site_id, dataset_id, body.name)

    @app.get('/sites/{site_id}/delete-preview')
    def delete_preview(site_id: int, dataset_id: int | None = None):
        from management import preview_delete
        return preview_delete(root, site_id, dataset_id)

    @app.post('/sites/{site_id}/delete')
    def delete_site_data(site_id: int, body: DeleteRequest):
        from management import delete
        with management_change():
            return delete(root, site_id, body.dataset_id, body.revision)

    @app.get("/species")
    def species(q: str = ""):
        return list_species(root, q)

    @app.get('/species/{species_id}')
    def get_species(species_id: str):
        from species import names_for
        with connect(root) as db:
            row=db.execute('SELECT * FROM species WHERE id=?',(species_id,)).fetchone()
            if row is None:
                raise CatalogError('not_found')
            from species import ebird_codes
            return {**names_for(row), 'ebird_code': ebird_codes().get(row['scientific_name'])}

    @app.get('/species/{species_id}/examples')
    def species_examples(species_id: str, dataset_id: int, validation_id: int | None = None):
        from examples import examples
        from quiz import initialize_quiz
        with lock:
            initialize_quiz(root)
        return examples(root, species_id, dataset_id, validation_id)

    @app.post('/species/{species_id}/examples/xeno-canto')
    def species_examples_xc(species_id: str, body: ExamplesRequest):
        from examples import examples, fetch_xeno_canto
        with lock:
            fetch_xeno_canto(root, species_id)
        return examples(root, species_id, body.dataset_id, body.validation_id)

    @app.post("/species")
    def update_species(body: SpeciesRequest):
        return save_species(root, body.scientific_name, body.model_dump(include={"ja", "en"}, exclude_none=True))

    @app.get("/references")
    def references():
        from audio import source
        with connect(root) as db:
            ids = [r[0] for r in db.execute('SELECT id FROM audio_references WHERE id NOT IN (SELECT reference_id FROM quiz_clips) ORDER BY id DESC')]
        return [source(root, 'reference', rid) for rid in ids]

    @app.get('/quiz/library')
    def quiz_library():
        from quiz import initialize_quiz, library
        with lock:
            initialize_quiz(root)
        return library(root)

    @app.post('/quiz/clips')
    def quiz_clip(body: QuizClipRequest):
        from quiz import add_clip
        with lock:
            return add_clip(root, body)

    @app.post('/quiz/clips/{clip_id}/enabled')
    def quiz_enabled(clip_id: int, body: QuizEnabledRequest):
        with connect(root) as db:
            if not db.execute('UPDATE quiz_clips SET enabled=? WHERE id=?', (int(body.enabled), clip_id)).rowcount:
                raise CatalogError('not_found')
        return {'enabled': body.enabled}

    @app.post('/quiz/sets')
    def quiz_set(body: QuizSetRequest):
        from quiz import save_set
        return save_set(root, body)

    @app.post('/quiz/sessions')
    def quiz_start(body: QuizSelection):
        from quiz import start_session
        return start_session(root, body)

    @app.get('/quiz/sessions/{session_id}')
    def quiz_session(session_id: int):
        from quiz import session_view
        return session_view(root, session_id)

    @app.post('/quiz/sessions/{session_id}/answers')
    def quiz_answer(session_id: int, body: QuizAnswerRequest):
        from quiz import answer_question
        return answer_question(root, session_id, body)

    @app.get('/quiz/sessions/{session_id}/questions/{position}/audio')
    def quiz_audio(session_id: int, position: int):
        from quiz import question_audio
        path = question_audio(root, session_id, position)
        return FileResponse(path, media_type='audio/mpeg' if path.suffix == '.mp3' else 'audio/wav')

    @app.get('/quiz/sessions/{session_id}/questions/{position}/spectrogram')
    def quiz_spectrogram(session_id: int, position: int,
                         start_s: float = Query(ge=0, allow_inf_nan=False),
                         end_s: float = Query(gt=0, allow_inf_nan=False),
                         scale: Literal['mel', 'linear'] = 'mel'):
        from quiz import question_source
        from audio import spectrogram
        return spectrogram(question_source(root, session_id, position), start_s, end_s, scale=scale)

    @app.post("/references")
    def reference(body: ReferenceRequest):
        from audio import add_reference
        return add_reference(root, body.path)

    @app.get('/xeno-canto/key')
    def xc_key_status():
        from xeno_canto import key_status
        return key_status(root)

    @app.post('/xeno-canto/key')
    def xc_key_save(body: XCKeyRequest):
        from xeno_canto import save_key
        return save_key(root, body.key)

    @app.get('/xeno-canto/search')
    def xc_search(species_id: str, country: str = Query(default='', max_length=100),
                  quality: Literal['', 'A', 'B', 'C', 'D', 'E'] = '', page: int = Query(default=1, ge=1)):
        from xeno_canto import search
        with connect(root) as db:
            row = db.execute('SELECT scientific_name FROM species WHERE id=?', (species_id,)).fetchone()
        if row is None:
            raise CatalogError('not_found')
        return search(root, row[0], country.strip(), quality, page)

    @app.post('/xeno-canto/{xc_id}/import')
    def xc_import(xc_id: int):
        from xeno_canto import import_recording
        with lock:
            return import_recording(root, xc_id)

    def audio_response(row, kind, request):
        from audio import playback_wav
        path = checked_source(row)
        if kind == "recording" and (wav := playback_wav(path)):
            size, chunks = wav
            start, end = 0, size
            headers = {"Accept-Ranges": "bytes"}
            span = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", request.headers.get("range", ""))
            if span and any(span.groups()):
                left, right = span.groups()
                start = int(left) if left else max(0, size - int(right))
                if left and right:
                    end = min(size, int(right) + 1)
                if start >= end:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
                headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
            headers["Content-Length"] = str(end - start)
            return StreamingResponse(chunks(start, end), 206 if "Content-Range" in headers else 200,
                                     headers, media_type="audio/wav")
        media = {".wav": "audio/wav", ".flac": "audio/flac", ".mp3": "audio/mpeg"}
        return FileResponse(path, media_type=media.get(path.suffix.lower(), "application/octet-stream"))

    @app.get("/sources/{kind}/{source_id}/audio")
    def source_audio(kind: Literal["recording", "reference"], source_id: int, request: Request):
        from audio import source
        return audio_response(source(root, kind, source_id), kind, request)

    @app.get("/sources/{kind}/{source_id}/spectrogram")
    def source_spectrogram(kind: Literal["recording", "reference"], source_id: int,
                           start_s: float = Query(ge=0, allow_inf_nan=False),
                           end_s: float = Query(gt=0, allow_inf_nan=False), detail: bool = False,
                           scale: Literal['mel', 'linear'] = 'mel'):
        from audio import source, spectrogram
        return spectrogram(source(root, kind, source_id), start_s, end_s,
                           max_columns=8000 if detail else 1000, scale=scale)

    @app.post("/search")
    def similarity_search(body: SearchRequest):
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409, "job_busy")
            from search import search
            operation_cancel.clear()
            return search(root, models, body, operation_cancel)

    @app.post('/search-runs')
    def saved_search(body: SearchRunRequest):
        from search_runs import create_run
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409, 'job_busy')
            operation_cancel.clear()
            return create_run(root, models, body, operation_cancel)

    @app.get('/search-runs/{run_id}/delete-preview')
    def search_delete_preview(run_id: int):
        from search_runs import delete_preview
        return delete_preview(root, run_id)

    @app.post('/search-runs/{run_id}/delete')
    def search_delete(run_id: int):
        from search_runs import delete_run
        with management_change():
            return delete_run(root, run_id)

    @app.get('/reports/options')
    def report_options(dataset_id: int):
        from reports import options
        return options(root, dataset_id)

    @app.get('/reports')
    def saved_reports(dataset_id: int):
        from reports import list_reports
        return list_reports(root, dataset_id)

    @app.post('/reports/detection')
    def detection_report(body: DetectionReportRequest):
        from reports import detection
        return detection(root, body)

    @app.get('/reports/{report_id}')
    def report(report_id: int, cell_date: date | None = None, hour: int | None = Query(default=None, ge=0, le=23)):
        from reports import get_report
        return get_report(root, report_id, cell_date.isoformat() if cell_date else None, hour)

    @app.post('/reports/{report_id}/export')
    def report_export(report_id: int, body: ReportExportRequest):
        from reports import export_report
        with lock:
            operation_cancel.clear()
            return export_report(root, report_id, body.folder, body.svg, body.png, body.audio, operation_cancel)

    def inspect(body, operation=None, reuse=False):
        """Look at the folder, showing progress in /catalog's `scan`. The last preview's rows are kept (one folder and
        zone) so that registering right after it only compares each file's size and modification time."""
        zone = body.timezone
        if body.site_id is not None:
            with connect(root) as db:
                row = db.execute("SELECT timezone FROM sites WHERE id=?", (body.site_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "not_found")
            zone = row[0]
        key = (str(Path(body.folder).expanduser().resolve()), zone)
        try:
            found = preview_folder(root, body.folder, zone, operation, lambda done, total: folder_scan.update(progress={'done': done, 'total': total}),
                                   folder_scan['kept'].get(key) if reuse else None)
        finally:
            folder_scan['progress'] = None
        folder_scan['kept'] = {} if reuse else {key: {record[0]: record for record in found[0]}}
        return found

    @app.post("/imports/preview")
    def preview(body: PreviewRequest):
        # Only the folder and time zone matter here, so the folder can be checked before the site is named.
        with lock:
            operation_cancel.clear()
            records, skipped = inspect(body, operation_cancel)
            starts = [r[3] for r in records]
            return {"count": len(records), "seconds": sum(r[4] for r in records),
                    "first": min(starts, default=None), "last": max(starts, default=None), "skipped": skipped,
                    "no_seconds": sum(no_seconds(r[0]) for r in records)}

    @app.post("/imports")
    def import_folder(body: ImportRequest):
        with lock:
            operation_cancel.clear()
            records, skipped = inspect(body, operation_cancel, reuse=True)
            if not records:
                raise CatalogError("no_audio")
            with connect(root) as db:
                if operation_cancel.is_set():raise CatalogError('cancelled')
                site_id = body.site_id
                if site_id is None:
                    site_id = db.execute("INSERT INTO sites(name,timezone,latitude,longitude) VALUES(?,?,?,?)",
                                         (body.site_name.strip(), body.timezone, body.latitude, body.longitude)).lastrowid
                dataset = db.execute("INSERT INTO datasets(site_id,name,folder) VALUES(?,?,?)",
                                     (site_id, body.dataset_name.strip(), str(Path(body.folder).resolve()))).lastrowid
                def rows():
                    for record in records:
                        if operation_cancel.is_set():raise CatalogError('cancelled')
                        yield dataset,*record
                db.executemany("""INSERT INTO recordings(dataset_id,path,original_time,timezone,recorded_at,
                    seconds,sample_rate,size,mtime_ns) VALUES(?,?,?,?,?,?,?,?,?)""",rows())
            return {"dataset_id": dataset, "count": len(records), "skipped": skipped}

    @app.post('/operations/cancel')
    def cancel_operation():
        operation_cancel.set()
        return {'status':'cancelling'}

    @app.get("/datasets/{dataset}/recordings")
    def recordings(dataset: int):
        with connect(root) as db:
            return [dict(r) for r in db.execute("SELECT * FROM site_recordings WHERE scope_id=? ORDER BY recorded_at", (dataset,))]

    @app.get("/recordings/{recording}/audio")
    def audio(recording: int, request: Request):
        with connect(root) as db:
            row = db.execute("SELECT * FROM recordings WHERE id=?", (recording,)).fetchone()
        if row is None:
            raise HTTPException(404, "not_found")
        return audio_response(row, "recording", request)

    @app.get("/recordings/{recording}/results")
    def results(recording: int):
        with connect(root) as db:
            analyses = db.execute("""SELECT * FROM analyses WHERE id IN
                (SELECT MAX(id) FROM analyses WHERE recording_id=? GROUP BY engine)""", (recording,)).fetchall()
            output = []
            for analysis in analyses:
                if analysis['engine'] not in model_registry.selected_engines(root):
                    continue
                meta = json.loads(analysis["metadata"])
                record = db.execute("""SELECT r.seconds,r.recorded_at,s.timezone,s.latitude,s.longitude FROM recordings r
                    JOIN datasets d ON d.id=r.dataset_id JOIN sites s ON s.id=d.site_id WHERE r.id=?""", (recording,)).fetchone()
                from region import usual_at
                seconds, usual = record["seconds"], usual_at(root, record, record)[0]
                rollups = []
                if analysis["engine"] == "perch":
                    from predictions import perch_display
                    candidate_filter = meta.get("candidate_filter")
                    candidates, rollups, display = perch_display(analysis["scores_path"], seconds, analysis["id"], candidate_filter, usual)
                    meta = {**meta, **display}
                else:
                    candidates = [dict(r) for r in db.execute(
                        "SELECT * FROM candidates WHERE analysis_id=? ORDER BY score DESC LIMIT 100", (analysis["id"],))]
                    if meta.get("all_classes"):
                        from predictions import dense_rollups
                        rollups = dense_rollups(analysis["scores_path"], seconds, analysis["engine"], meta.get("window_s", 5), usual)
                output.append({**dict(analysis), "metadata": meta, "rollups": rollups[:100],
                               "candidates": decorate_candidates(db, analysis["engine"], candidates)})
            return output

    class UpgradeAnswer(BaseModel):
        engine: str
        answer: Literal['redo', 'keep']

    @app.get("/analysis-upgrade")
    def upgrade_status():
        from analysis import upgrade_status
        return [{key: value for key, value in entry.items() if key != 'datasets'} for entry in upgrade_status(root, models)]

    @app.post("/analysis-upgrade")
    def upgrade_answer(body: UpgradeAnswer):
        """Remember the answer. "redo" starts the analysis of every site with old results, one site after another;
        whatever is left (another analysis is running, or this one is stopped) waits as unanalysed recordings."""
        from analysis import upgrade_status
        from models import answer_upgrade
        try:
            answer_upgrade(root, body.engine, body.answer)
        except ValueError:
            raise HTTPException(422, "unknown_engine") from None
        started = []
        if body.answer == 'redo':
            datasets = [d for entry in upgrade_status(root, models) if entry['engine'] == body.engine for d in entry['datasets']]
            try:
                started = launch(datasets)
            except (HTTPException, CatalogError):
                pass
        return {"engine": body.engine, "answer": body.answer, "jobs": started}

    def launch(datasets, recording_id=None, redo=()):
        """Queue one analysis job per dataset's site and run them in turn; returns the job ids."""
        nonlocal worker
        from analysis import plan
        with lock:
            if worker and worker.is_alive():
                raise HTTPException(409, "job_busy")
            plans = []
            for dataset_id in datasets:
                with connect(root) as db:
                    site = db.execute("SELECT s.* FROM sites s JOIN datasets d ON s.id=d.site_id WHERE d.id=?",
                                      (dataset_id,)).fetchone()
                    records = [dict(r) for r in db.execute(
                        "SELECT * FROM site_recordings WHERE scope_id=? AND (? IS NULL OR id=?) ORDER BY recorded_at",
                        (dataset_id, recording_id, recording_id))]
                if not site or not records:
                    continue
                pending = plan(root, models, records, dict(site), tuple(redo))
                records = [record for record in records if record['id'] in pending]
                if records:
                    plans.append((dataset_id, records, dict(site), pending))
            if not plans:
                raise CatalogError('no_audio')
            with connect(root) as db:
                jobs = [db.execute("INSERT INTO jobs(dataset_id,status,total) VALUES(?,'queued',?)",
                                   (dataset_id, sum(map(len, pending.values())))).lastrowid
                        for dataset_id, _, _, pending in plans]
            cancel.clear()

            def work():
                from analysis import run
                for job, (_, records, site, pending) in zip(jobs, plans):
                    if cancel.is_set():
                        with connect(root) as db:
                            db.execute("UPDATE jobs SET status='cancelled',stage='finished' WHERE id=?", (job,))
                        continue
                    try:
                        run(root, models, job, records, site, cancel, pending)
                    except Exception:
                        log.exception('Analysis job %s failed', job)
                        with connect(root) as db:
                            db.execute("UPDATE jobs SET status='failed',error='analysis_failed' WHERE id=?", (job,))
            worker = threading.Thread(target=work)
            worker.start()
        return jobs

    @app.post("/jobs")
    def start(body: JobRequest):
        return {"id": launch([body.dataset_id], body.recording_id, body.redo)[0]}

    @app.post("/jobs/cancel")
    def stop():
        cancel.set()
        return {"status": "cancelling"}

    return CORSMiddleware(app, allow_origins=["http://localhost:1420", "http://127.0.0.1:1420",
                                              "tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"],
                          allow_methods=["GET", "POST", "PUT", "DELETE"], allow_headers=["Authorization", "Content-Type"])


def keep_log(root):
    """Errors also go to a small rotating file in the data folder: a packaged app's stderr is not visible."""
    from logging.handlers import RotatingFileHandler
    handler = RotatingFileHandler(Path(root) / 'sidecar.log', maxBytes=1_000_000, backupCount=1, encoding='utf-8')
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(message)s',
                        handlers=[handler, logging.StreamHandler()], force=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--parent-stdin", action="store_true")
    parser.add_argument("--diagnostics", action="store_true", help="Dump Python stacks every minute for stalled-process diagnosis")
    args = parser.parse_args()
    if args.diagnostics:
        import faulthandler
        faulthandler.dump_traceback_later(60, repeat=True)
    from filelock import FileLock, Timeout
    args.data.mkdir(parents=True, exist_ok=True)
    # Before anything can fail: the desktop app hides stderr, so the log is the only record of why it did not start.
    keep_log(args.data)
    lock = FileLock(args.data / ".lock", timeout=0)
    try:
        held = lock.acquire()
    except Timeout:
        log.error('Startup: another Echoroo Lite process is using the data folder %s', args.data)
        raise
    with held:
        token = secrets.token_urlsafe(32)
        try:
            app = create_app(args.data.resolve(), args.models.resolve(), token)
        except Exception:
            log.exception('Startup: the data folder %s could not be opened', args.data)
            raise
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(128)
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
            print(json.dumps({"url": f"http://127.0.0.1:{sock.getsockname()[1]}", "token": token}), flush=True)
            if args.parent_stdin:
                def watch_parent():
                    if sys.platform == "win32":
                        import _winapi
                        import msvcrt
                        import time
                        # A pending ReadFile on inherited stdin can stall spawned Python
                        # initialization (python/cpython#78961). Only peek for our stop byte.
                        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
                        try:
                            while not _winapi.PeekNamedPipe(handle)[0]:
                                time.sleep(0.1)
                        except BrokenPipeError:
                            pass  # The desktop exited without sending its stop byte.
                    else:
                        sys.stdin.readline()
                    server.should_exit = True
                threading.Thread(target=watch_parent, daemon=True).start()
            server.run(sockets=[sock])


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()

"""Run catalog checks, or --real-recording PATH for the real M0 smoke test."""
import argparse
import io
import json
import math
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

from server import create_app
from storage import SCHEMA_VERSION, CatalogError, connect, initialize, no_seconds, preview_folder, recording_time
from predictions import perch_candidates

ROOT = Path(__file__).resolve().parents[2]


class SidecarCheck(unittest.TestCase):
    def test_fresh_database_gets_the_current_schema_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertTrue(initialize(root))
            with connect(root) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_incompatible_database_starts_but_only_health_is_available(self):
        # Data from a newer app is reported separately: the UI then offers an app update, never a deletion.
        for version, reason in ((0, "data_incompatible"), (SCHEMA_VERSION + 1, "data_newer")):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                with closing(sqlite3.connect(root / "echoroo.sqlite")) as db:
                    with db:
                        db.execute("CREATE TABLE old_data (id INTEGER PRIMARY KEY)")
                        db.execute(f"PRAGMA user_version={version}")
                headers = {"Authorization": "Bearer test-token", "Origin": "http://localhost:1420"}
                with TestClient(create_app(root, ROOT / "poc/models", "test-token"), headers=headers) as client:
                    health = client.get("/health")
                    self.assertEqual(health.status_code, 200)
                    self.assertEqual(health.json()["status"], reason)
                    self.assertEqual(health.json()["detail"], reason)
                    self.assertEqual(health.json()["data_folder"], str(root))
                    response = client.get("/catalog")
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {"detail": reason})

    def test_unexpected_endpoint_error_is_json_with_cors(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            headers = {"Authorization": "Bearer test-token", "Origin": "http://localhost:1420"}
            app = create_app(root, ROOT / "poc/models", "test-token")
            errors = io.StringIO()
            with redirect_stderr(errors), patch("server.list_species", side_effect=RuntimeError("test failure")):
                with TestClient(app, headers=headers, raise_server_exceptions=False) as client:
                    response = client.get("/species", params={"q": "test"})
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json(), {"detail": "unknown_error"})
            self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:1420")
            self.assertIn("RuntimeError: test failure", errors.getvalue())

    def test_cancelled_import_preview_stops_before_inspection(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);initialize(root);sf.write(root/'20240808_060000.wav',np.zeros(1000),1000)
            stopped=threading.Event();stopped.set()
            with self.assertRaisesRegex(CatalogError,'cancelled'):
                preview_folder(root,root,'Asia/Tokyo',stopped)
            with connect(root) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM recordings').fetchone()[0],0)

    def test_name_relevance_and_complete_perch_score_projection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with TestClient(create_app(root, ROOT / "poc/models", "test-token"),
                            headers={"Authorization": "Bearer test-token"}) as client:
                for query, name in [("ウグイス", "Horornis diphone"), ("キバシリ", "Certhia familiaris"),
                                    ("CERTHIA FAMILIARIS", "Certhia familiaris")]:
                    self.assertEqual(client.get("/species", params={"q": query}).json()[0]["scientific_name"], name)
                for i in range(60):
                    client.post("/species", json={"scientific_name": f"A test {i:02}", "en": f"Needle longer {i}"})
                client.post("/species", json={"scientific_name": "Z test", "en": "Needle"})
                client.post("/species", json={"scientific_name": "B test", "en": "A Needle"})
                found = client.get("/species", params={"q": "needle"}).json()
                self.assertEqual(len(found), 50)
                self.assertEqual(found[0]["scientific_name"], "Z test")
                self.assertTrue(found[1]["common_names"]["en"].startswith("Needle"))
            labels = np.array([f"Foreign {i}" for i in range(6)] + ["Horornis diphone", "Certhia familiaris"])
            logits = np.array([[1000, 999, 998, 997, 996, 995, 994, -1000], [-1000] * 6 + [0, 0]], dtype=np.float32)
            archive = root / "scores.npz"
            np.savez_compressed(archive, logits=logits, labels=labels)
            original = archive.read_bytes()
            candidates, meta = perch_candidates(archive, 7, 1, {"species": ["Horornis diphone", "Certhia familiaris"]})
            self.assertEqual(meta["display_species_count"], 2)
            self.assertEqual(len(candidates), 4)
            self.assertTrue(all(0 <= c["score"] <= 1 and math.isfinite(c["score"]) for c in candidates))
            self.assertEqual(candidates[0]["score"], 0.5)
            self.assertEqual((candidates[0]["start_s"], candidates[0]["end_s"]), (5, 7))
            # Recover an allowed Japanese species that was below the unfiltered top 5.
            recovered = next(c for c in candidates if c["label"] == "Horornis diphone" and c["start_s"] == 0)
            self.assertAlmostEqual(recovered["score"], math.exp(-6) / sum(math.exp(-i) for i in range(7)))
            self.assertEqual(perch_candidates(archive, 7, 1, {"species": []})[0], [])
            missing, status = perch_candidates(archive, 7, 1, None)
            self.assertEqual((missing, status["display_candidate_filter"]), ([], "unavailable"))
            self.assertEqual(archive.read_bytes(), original)

    def test_species_names_preserve_identity_and_original_predictions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # Exercise addition to an existing catalog schema, without reanalysis.
            app = create_app(root, ROOT / "poc/models", "test-token")
            with TestClient(app, headers={"Authorization": "Bearer test-token"}) as client:
                found = client.get("/species", params={"q": "キバシリ"}).json()
                treecreeper = next(s for s in found if s["scientific_name"] == "Certhia familiaris")
                self.assertEqual(treecreeper["common_names"]["en"].casefold(), "eurasian treecreeper")
                original_id = treecreeper["id"]
                updated = client.post("/species", json={"scientific_name": "Certhia familiaris", "ja": "試験用の一般名"}).json()
                self.assertEqual(updated["id"], original_id)
                self.assertEqual(updated["common_names"]["ja"], "試験用の一般名")
                self.assertEqual(updated["name_sources"]["ja"], "user")
                archive = root / "perch.npz"
                np.savez_compressed(archive, logits=np.array([[0.5, 0.4, 0.4]]),
                                    labels=np.array(["Certhia familiaris", "Abavorana luctuosa", "Bowed_string_instrument"]))
                with connect(root) as db:
                    db.execute("INSERT INTO sites VALUES(1,'Test','Asia/Tokyo',35,138)")
                    db.execute("INSERT INTO datasets VALUES(1,1,'Test','/test')")
                    db.execute("INSERT INTO recordings VALUES(1,1,'/test.wav','2024-08-08T06:00:00','Asia/Tokyo','2024-08-07T21:00:00+00:00',3,24000,144044,0)")
                    db.execute("INSERT INTO jobs(id,dataset_id,status,total) VALUES(1,1,'complete',2)")
                    for aid, engine, label in [(1, "birdnet", "Certhia familiaris_Eurasian Treecreeper"), (2, "perch", "Certhia familiaris")]:
                        meta = {"species": [label]} if engine == "birdnet" else {"score_type": "logit", "candidate_filter": {"species": ["Certhia familiaris"]}}
                        db.execute("INSERT INTO analyses VALUES(?,1,1,?,?,?)", (aid, engine, json.dumps(meta), str(archive)))
                        db.execute("INSERT INTO candidates(analysis_id,start_s,end_s,label,score) VALUES(?,0,3,?,0.5)", (aid, label))
                    for label in ["Abavorana luctuosa", "Bowed_string_instrument"]:
                        db.execute("INSERT INTO candidates(analysis_id,start_s,end_s,label,score) VALUES(2,0,3,?,0.4)", (label,))
                client.put("/models", json={"main":"perch","extra":["birdnet"]})
                results = client.get("/recordings/1/results").json()
                for result in results:
                    candidate = result["candidates"][0]
                    self.assertEqual(candidate["species_id"], original_id)
                    self.assertEqual(candidate["common_names"]["ja"], "試験用の一般名")
                filtered = next(r for r in results if r["engine"] == "perch")
                self.assertEqual(filtered["metadata"]["display_candidate_filter"], "applied")
                self.assertEqual(len(filtered["candidates"]), 1)
                perch = filtered
                self.assertEqual(perch["candidates"][0]["raw_score"], 0.5)
                self.assertAlmostEqual(perch["candidates"][0]["score"], math.exp(0.5) / (math.exp(0.5) + 2 * math.exp(0.4)))
                reset = client.post("/species", json={"scientific_name": "Certhia familiaris", "ja": ""}).json()
                self.assertEqual(reset["id"], original_id)
                self.assertEqual(reset["common_names"]["ja"], "キバシリ")
                self.assertEqual(reset["name_sources"]["ja"], "bundled")
                custom = client.post("/species", json={"scientific_name": "Example species", "en": "Test species"}).json()
                self.assertEqual(custom["name_sources"]["en"], "user")
                self.assertEqual(client.post("/species", json={"scientific_name": "   "}).status_code, 422)
            with TestClient(create_app(root, ROOT / "poc/models", "test-token"), headers={"Authorization": "Bearer test-token"}) as client:
                self.assertEqual(client.get("/species", params={"q": "Example species"}).json()[0]["id"], custom["id"])
                candidate = client.get("/recordings/1/results").json()[0]["candidates"][0]
                self.assertEqual(candidate["label"], "Certhia familiaris_Eurasian Treecreeper")
                self.assertEqual(candidate["score"], 0.5)
                self.assertEqual(candidate["species_id"], original_id)

    def test_perch_only_analysis_uses_japan_candidates(self):
        inputs_seen = []
        class Session:
            def run(self, outputs, inputs):
                inputs_seen.append(inputs['inputs'])
                return np.ones((1, 1536), dtype=np.float32), np.array([[2, 1]], dtype=np.float32)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            models = root / "models"
            (models / "perch").mkdir(parents=True)
            (models / "perch/perch_v2_no_dft.onnx").write_bytes(b"test")
            (models / "perch-labels/assets").mkdir(parents=True)
            (models / "perch-labels/assets/labels.csv").write_text(
                "inat2024_fsd50k\nHorornis diphone\nAbavorana luctuosa\n", encoding="utf-8")
            audio = root / "SMOKE_20240808_060000.wav"
            sf.write(audio, np.tile([.25, -.25], (160000, 1)), 32000)
            data = root / "data"
            with TestClient(create_app(data, models, "test"), headers={"Authorization": "Bearer test"}) as client:
                imported = client.post("/imports", json={"folder": str(root), "site_name": "Test", "dataset_name": "Test",
                    "timezone": "Asia/Tokyo", "latitude": 35, "longitude": 138}).json()
                record = client.get(f"/datasets/{imported['dataset_id']}/recordings").json()[0]
                with connect(data) as db:
                    job = db.execute("INSERT INTO jobs(dataset_id,status,total) VALUES(?,'queued',1)",
                                     (imported["dataset_id"],)).lastrowid
                from analysis import run
                with patch("analysis.load_perch", return_value=(Session(), "perch-sha")):
                    run(data, models, job, [record], {"latitude": 35, "longitude": 138}, threading.Event())
                self.assertEqual(client.get("/catalog").json()["jobs"][0]["status"], "complete")
                self.assertEqual(len(inputs_seen), 1)
                np.testing.assert_array_equal(inputs_seen[0], np.full((1, 160000), .25))
                results = client.get(f"/recordings/{record['id']}/results").json()
                self.assertEqual([result["engine"] for result in results], ["perch"])
                self.assertEqual(results[0]["metadata"]["channel_index"], 0)
                self.assertEqual({row["label"] for row in results[0]["candidates"]}, {"Horornis diphone"})

    def test_multichannel_recordings_use_only_the_first_channel(self):
        from audio import read_interval, spectrogram
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / "audio"
            folder.mkdir()
            rate = 24000
            tone = np.sin(2 * np.pi * 1000 * np.arange(12 * rate) / rate) * .25
            for ext, channels in (("wav", 2), ("flac", 4), ("mp3", 2)):
                sf.write(folder / f"20240808_06000{channels}.{ext}", np.column_stack([tone, -tone] * (channels // 2)), rate)
            sf.write(folder / "20240808_060005.wav", np.empty((0, 2)), rate)
            body = dict(folder=str(folder), site_name="Test", dataset_name="Test", timezone="Asia/Tokyo", latitude=35, longitude=138)
            with TestClient(create_app(root / "data", root, "test"), headers={"Authorization": "Bearer test"}) as client:
                preview = client.post("/imports/preview", json=body).json()
                self.assertEqual((preview["count"], preview["seconds"]), (3, 36))
                self.assertEqual([item["code"] for item in preview["skipped"]], ["empty_audio"])
                self.assertEqual(client.post("/imports", json=body).json()["count"], 3)
                self.assertEqual(client.get("/recordings/999/audio").status_code, 404)
                for row in client.get("/datasets/1/recordings").json():
                    with self.subTest(path=row["path"]):
                        decoded, _ = sf.read(row["path"], dtype="float32")
                        samples, info = read_interval(row, 9.5, 10.5, native_rate=True)
                        self.assertEqual((info["source_channels"], info["channel_index"]), (decoded.shape[1], 0))
                        np.testing.assert_allclose(samples, decoded[228000:252000, 0], rtol=0, atol=1e-6)
                        self.assertGreater(spectrogram(row, .5, 1.5)["db_max"], -40)
                        url = f"/sources/recording/{row['id']}/audio"
                        response = client.get(url)
                        tail = client.get(f"/recordings/{row['id']}/audio", headers={"Range": "bytes=-16"})
                        self.assertEqual(tail.content, response.content[-16:])
                        played, played_rate = sf.read(io.BytesIO(response.content), dtype="float32")
                        self.assertEqual(played_rate, rate)
                        np.testing.assert_allclose(played, decoded[:, 0], rtol=0, atol=1e-6)
                        for span in (slice(0, 2), slice(39, 52), slice(70001, 140003), slice(1010001, None)):
                            partial = client.get(url, headers={"Range": f"bytes={span.start}-{span.stop - 1 if span.stop else ''}"})
                            self.assertEqual(partial.status_code, 206)
                            self.assertEqual(partial.content, response.content[span])
                        self.assertEqual(client.get(url, headers={"Range": "bytes=9999999-"}).status_code, 416)

    def test_folder_scan_progress_and_registering_after_a_preview(self):
        import storage
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); folder = root / "audio"; folder.mkdir()
            for second in range(4):
                sf.write(folder / f"20240808_06000{second}.wav", np.zeros(1000), 1000)
            body = dict(folder=str(folder), site_name="Test", dataset_name="Test", timezone="Asia/Tokyo", latitude=35, longitude=138)
            with TestClient(create_app(root / "data", root, "test"), headers={"Authorization": "Bearer test"}) as client:
                seen, one = [], threading.Lock()
                inspect = storage.inspect_audio
                def watched(path, zone):
                    with one:  # the files are read several at a time
                        seen.append(client.get("/catalog").json()["scan"])  # answers while the scan holds the lock
                    return inspect(path, zone)
                with patch("storage.inspect_audio", side_effect=watched):
                    self.assertEqual(client.post("/imports/preview", json=body).json()["count"], 4)
                self.assertEqual([scan["total"] for scan in seen], [4] * 4)
                self.assertTrue(all(0 <= scan["done"] <= 4 for scan in seen))
                self.assertIsNone(client.get("/catalog").json()["scan"])
                # Registering right after: only a changed or new file is read again; a removed one is left out.
                sf.write(folder / "20240808_060001.wav", np.zeros(3000), 1000)
                (folder / "20240808_060002.wav").unlink()
                sf.write(folder / "20240808_060009.wav", np.zeros(2000), 1000)
                with patch("storage.inspect_audio", wraps=inspect) as read:
                    self.assertEqual(client.post("/imports", json=body).json()["count"], 4)
                self.assertEqual(sorted(Path(call.args[0]).name for call in read.call_args_list), ["20240808_060001.wav", "20240808_060009.wav"])
                self.assertEqual({Path(r["path"]).name: r["seconds"] for r in client.get("/datasets/1/recordings").json()},
                                 {"20240808_060000.wav": 1, "20240808_060001.wav": 3, "20240808_060003.wav": 1, "20240808_060009.wav": 2})

    def test_import_time_auth_duplicate_and_source_integrity(self):
        self.assertEqual(recording_time("rec_20240808_060000.wav", "Asia/Tokyo")[1], "2024-08-07T21:00:00+00:00")
        for name in ["20240808-060000.wav", "20240808T060000.wav", "20240808060000.wav",
                     "2024-08-08_06-00-00.wav", "2024-08-08T060000.wav", "2024-08-08 06-00-00.wav",
                     "REC_2024-08-08_06-00-00_001.wav", "2MA04037_20240808_060000_001.wav",
                     "site12_20240808_060000_A.flac", "20230101_000000_copy_20240808_060000.wav"]:
            self.assertEqual(recording_time(name, "Asia/Tokyo"), ("2024-08-08T06:00:00", "2024-08-07T21:00:00+00:00"), name)
        for name in ["20240808_0600.wav", "2024-08-08_06-00.wav", "rec_202408080600_001.wav"]:
            self.assertEqual(recording_time(name, "Asia/Tokyo"), ("2024-08-08T06:00:00", "2024-08-07T21:00:00+00:00"), name)
            self.assertTrue(no_seconds(name), name)
        self.assertFalse(no_seconds("20240808_060000.wav"))
        for name in ["rec_20240808_06000.wav", "rec_20240808_0660.wav", "rec_20241308_060000.wav", "rec_120240808_060000.wav", "rec_2024080_060000.wav", "notime.wav"]:
            with self.assertRaisesRegex(CatalogError, "filename_time"):
                recording_time(name, "Asia/Tokyo")
        for stamp, code in [("20241103_013000", "ambiguous_time"), ("20240310_023000", "nonexistent_time")]:
            with self.assertRaisesRegex(CatalogError, code):
                recording_time(f"rec_{stamp}.wav", "America/New_York")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / "audio"
            folder.mkdir()
            path = folder / "rec_20240808_060000.wav"
            sf.write(path, np.zeros(24000), 24000)
            sf.write(folder / "invalid.wav", np.zeros(24000), 24000)
            app = create_app(root / "data", ROOT / "poc/models", "test-token")
            with TestClient(app) as client:
                self.assertEqual(client.get("/catalog").status_code, 401)
                client.headers["Authorization"] = "Bearer test-token"
                body = dict(folder=str(folder), site_name="Test", dataset_name="August", timezone="Asia/Tokyo", latitude=35, longitude=138)
                preview = client.post("/imports/preview", json=body).json()
                self.assertEqual(preview["count"], 1)
                self.assertEqual(preview["no_seconds"], 0)
                self.assertEqual(preview["first"], preview["last"])
                # The folder can be checked before the site is named.
                self.assertEqual(client.post("/imports/preview", json={"folder": str(folder), "timezone": "Asia/Tokyo"}).json()["count"], 1)
                self.assertEqual(preview["skipped"][0]["code"], "filename_time")
                imported = client.post("/imports", json=body)
                self.assertEqual(imported.status_code, 200, imported.text)
                recordings = client.get(f"/datasets/{imported.json()['dataset_id']}/recordings").json()
                self.assertEqual(recordings[0]["recorded_at"], "2024-08-07T21:00:00+00:00")
                self.assertEqual(client.post("/imports/preview", json=body).json()["count"], 0)
                other_folder=root/'other-site';other_folder.mkdir()
                copy=other_folder/path.name;copy.write_bytes(path.read_bytes())
                other=client.post('/imports',json={**body,'folder':str(other_folder),'site_name':'Other site'})
                self.assertEqual(other.status_code,200,other.text)
                other_records=client.get(f"/datasets/{other.json()['dataset_id']}/recordings").json()
                self.assertEqual(other_records[0]['path'],str(copy.resolve()))
                self.assertEqual(len(client.get('/catalog').json()['sites']),2)
                mp3_folder=root/'mp3';mp3_folder.mkdir()
                sf.write(mp3_folder/'REC_2024-08-09_06-00-00_001.mp3',np.zeros(24000),24000,format='MP3')
                mp3_preview=client.post('/imports/preview',json={**body,'folder':str(mp3_folder)}).json()
                self.assertEqual((mp3_preview['count'],mp3_preview['first']),(1,'2024-08-08T21:00:00+00:00'))
                self.assertEqual(client.get(f"/recordings/{recordings[0]['id']}/audio", headers={"Range": "bytes=0-43"}).status_code, 206)
                sf.write(path, np.zeros(48000), 24000)
                self.assertEqual(client.get(f"/recordings/{recordings[0]['id']}/audio").json()["detail"], "source_changed")
                self.assertEqual(client.post("/imports/preview", json={**body, "timezone": "invalid"}).status_code, 400)


def real_smoke(path):
    data = ROOT / ".local-data/m0-smoke"
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        # Import the resolved original file; do not duplicate the field recording.
        (folder / path.name).symlink_to(path.resolve())
        app = create_app(data, ROOT / "poc/models", "smoke-token")
        started = time.perf_counter()
        with TestClient(app, headers={"Authorization": "Bearer smoke-token"}) as client:
            body = dict(folder=str(folder), site_name="試験地点", dataset_name="2024年8月・実音源試験", timezone="Asia/Tokyo",
                        latitude=35.49152777777778, longitude=138.20491666666666)
            imported = client.post("/imports", json=body)
            if imported.status_code == 200:
                dataset = imported.json()["dataset_id"]
            else:
                assert imported.json().get("detail") == "no_audio", imported.text
                dataset = client.get("/catalog").json()["datasets"][0]["id"]
            record = client.get(f"/datasets/{dataset}/recordings").json()[0]
            response = client.post("/jobs", json={"dataset_id": dataset, "recording_id": record["id"]})
            assert response.status_code == 200, response.text
            while True:
                job = client.get("/catalog").json()["jobs"][0]
                if job["status"] not in {"queued", "running"}:
                    break
                assert time.perf_counter() - started < 240, job
                time.sleep(1)
            assert job["status"] == "complete", job
            results = client.get(f"/recordings/{record['id']}/results").json()
            assert {r["engine"] for r in results} == {m['id'] for m in client.get('/models').json()['models'] if m['enabled'] and m['available']}, results
            for result in results:
                assert result["candidates"], result["engine"]
                with np.load(result["scores_path"], allow_pickle=False) as stored:
                    if result["engine"] == "perch":
                        assert stored["logits"].shape == (int(np.ceil(record["seconds"] / 5)), 14795)
                        assert np.isfinite(stored["logits"]).all()
                        allowed = set(result["metadata"]["candidate_filter"]["species"])
                        assert all(c["label"] in allowed and 0 <= c["score"] <= 1 for c in result["candidates"])
                        assert result["metadata"]["display_candidate_filter"] == "applied"
                    else:
                        assert np.isfinite(stored["scores"]).all()
                        assert len(set(stored["labels"])) == len(result["metadata"]["species"])
            with connect(data) as db:
                count = db.execute("SELECT count(*) FROM segments WHERE analysis_id=?", (next(r["id"] for r in results if r["engine"] == "perch"),)).fetchone()[0]
                assert count == int(np.ceil(record["seconds"] / 5)), count
                vector = db.execute("SELECT rowid,embedding FROM vectors LIMIT 1").fetchone()
                match = db.execute("SELECT rowid,distance FROM vectors WHERE embedding MATCH ? AND k=1 ORDER BY distance", (vector["embedding"],)).fetchone()
                assert abs(match["distance"]) < 1e-5, dict(match)
            analysis_seconds = time.perf_counter() - started
            searched = time.perf_counter()
            response = client.post('/search', json=dict(dataset_id=dataset, source_kind='recording',
                source_id=record['id'], start_s=678, end_s=681, limit=30))
            assert response.status_code == 200, response.text
            search = response.json()
            assert len(search['hits']) == 30 and search['searched_recordings'] == 1
            assert all(-1 <= h['similarity'] <= 1 and not (h['start_s'] < 681 and h['end_s'] > 678) for h in search['hits'])
            assert search['hits'] == sorted(search['hits'], key=lambda h: (-h['similarity'], h['segment_id']))
            assert search['query']['windows'][0]['padding_s'] == 2
            assert client.get(f"/sources/recording/{record['id']}/spectrogram?start_s=670&end_s=700").status_code == 200
            print(json.dumps({"job": job, "recording_seconds": record["seconds"], "wall_seconds": round(analysis_seconds, 2),
                              "search_seconds": round(time.perf_counter() - searched, 2),
                              "search_top": [{k: h[k] for k in ('start_s', 'end_s', 'similarity')} for h in search['hits'][:3]],
                              "vectors": count, "candidates_displayed": {r["engine"]: len(r["candidates"]) for r in results}}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--real-recording", type=Path)
    args = parser.parse_args()
    if args.real_recording:
        real_smoke(args.real_recording)
    else:
        unittest.main(argv=[__file__])

"""Sound-map pick storage, editing, and export checks."""
import csv
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

from models import REGISTRY, main_identity
from picked import XC_FIELDS
from server import create_app
from species import initialize_species
from storage import SCHEMA_VERSION, connect, initialize


class PickedCheck(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.root = base / 'data'
        self.models = base / 'models'
        for relative in REGISTRY['perch']['files']:
            path = self.models / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'test model' if path.suffix == '.onnx' else b'label')
        self.app = create_app(self.root, self.models, 'test')
        self.client = TestClient(self.app, headers={'Authorization': 'Bearer test'})
        self.client.__enter__()
        self.source = base / 'source.wav'
        samples = np.linspace(-.2, .2, 12 * 8000, dtype=np.float32)
        sf.write(self.source, np.column_stack([samples, -samples]), 8000, subtype='PCM_24')
        self.other_source = base / 'other.wav'
        sf.write(self.other_source, np.zeros(12 * 8000, dtype=np.float32), 8000)
        with connect(self.root) as db:
            db.execute("INSERT INTO sites VALUES(1,'Fuji','Asia/Tokyo',35.12345,138.98765)")
            db.execute("INSERT INTO sites VALUES(2,'Other','UTC',1,2)")
            db.execute("INSERT INTO datasets VALUES(1,1,'Data','unused')")
            db.execute("INSERT INTO datasets VALUES(2,2,'Other data','unused')")
            for rid, dataset, path, recorded_at in (
                    (1, 1, self.source, '2024-01-01T15:30:00+00:00'),
                    (2, 2, self.other_source, '2024-01-01T15:30:00+00:00')):
                stat = path.stat()
                db.execute('''INSERT INTO recordings VALUES(?,?,?,'2024-01-02T00:30:00',
                    'Asia/Tokyo',?,12,8000,?,?)''',
                    (rid, dataset, str(path), recorded_at, stat.st_size, stat.st_mtime_ns))
            job = db.execute("INSERT INTO jobs(dataset_id,status,total) VALUES(1,'complete',1)").lastrowid
            analysis = db.execute("INSERT INTO analyses VALUES(NULL,?,1,'perch','{}','unused')", (job,)).lastrowid
            segment_ids = []
            for start, end in ((0, 5), (5, 10), (10, 12)):
                segment_ids.append(db.execute('INSERT INTO segments VALUES(NULL,?,?,?)',
                                              (analysis, start, end)).lastrowid)
            engine, model_sha = main_identity(self.root)
            run = db.execute("INSERT INTO explore_runs(site_id,engine,model_sha,params) VALUES(1,?,?,?)",
                (engine, model_sha, json.dumps({'segment_count': 3}))).lastrowid
            db.executemany('INSERT INTO explore_points VALUES(?,?,?,?,?,?)',
                ((run, position, segment, 0, 0, '[]') for position, segment in enumerate(segment_ids)))
            db.execute("INSERT INTO explore_nodes VALUES(?,0,NULL,'',0,0,3,?,0,'[]')", (run, segment_ids[0]))

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def put(self, start=0, end=5, **changes):
        body = {'dataset_id': 1, 'recording_id': 1, 'start_s': start, 'end_s': end, 'sound_type': '', 'quality': '', 'others': False}
        body.update(changes)
        return self.client.put('/explore/picked', json=body)

    def hear(self, name, start=0, end=5, verdict='present'):
        """Answer on the sound map: `name` was heard in the sound (or not); None: no bird sound."""
        with connect(self.root) as db:
            taxon = name and db.execute('SELECT id FROM species WHERE scientific_name=?', (name,)).fetchone()[0]
        response = self.client.post('/heard/map-answer', json={'dataset_id': 1, 'recording_id': 1, 'start_s': start, 'end_s': end,
            **({'species_id': taxon, 'verdict': verdict} if name else {'verdict': 'no_bird'})})
        self.assertEqual(response.status_code, 200, response.text)

    def test_v5_upgrade_keeps_explore_rows_and_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertTrue(initialize(root))
            initialize_species(root)
            old_file = root / 'explore' / 'points-old.bin'
            old_file.parent.mkdir(); old_file.write_bytes(b'old')
            with connect(root) as db:
                db.execute("INSERT INTO sites VALUES(1,'Kept','Asia/Tokyo',35,138)")
                db.execute("INSERT INTO datasets VALUES(1,1,'Kept','unused')")
                db.execute("INSERT INTO recordings VALUES(1,1,'/old.wav','2024-01-01','Asia/Tokyo',"
                           "'2023-12-31T15:00:00+00:00',5,8000,1,1)")
                job = db.execute("INSERT INTO jobs(dataset_id,status,total) VALUES(1,'complete',1)").lastrowid
                analysis = db.execute("INSERT INTO analyses VALUES(NULL,?,1,'perch','{}','unused')", (job,)).lastrowid
                segment = db.execute('INSERT INTO segments VALUES(NULL,?,0,5)', (analysis,)).lastrowid
                run = db.execute("INSERT INTO explore_runs(site_id,engine,model_sha,params) VALUES(1,'perch','old',?)",
                                 (json.dumps({'points_file': old_file.name}),)).lastrowid
                db.execute("INSERT INTO explore_points VALUES(?,0,?,0,0,'[]')", (run, segment))
                db.execute("INSERT INTO explore_nodes VALUES(?,0,NULL,'',0,0,1,?,0,'[]')", (run, segment))
                db.execute('DROP TABLE picked_sounds')
                db.execute('PRAGMA user_version=5')
            self.assertTrue(initialize(root))
            with connect(root) as db:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM explore_runs').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM explore_points').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM explore_nodes').fetchone()[0], 1)
                self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='picked_sounds'").fetchone())
            self.assertEqual(old_file.read_bytes(), b'old')

    def test_put_get_delete_validation_and_site_membership(self):
        with connect(self.root) as db:
            known = dict(db.execute("SELECT scientific_name,id FROM species WHERE scientific_name IN "
                                    "('Horornis diphone','Parus cinereus')"))
        # A ticked sound with no answer has no species, and ticking records no answer.
        self.assertEqual((self.put().json()['species'], self.put().json()['background']), (None, []))
        with connect(self.root) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM labels').fetchone()[0], 0)
        # Its species are the answers now recorded on the sound: the species heard first, then the others.
        # "Not heard", an answer taken back and "no bird sound" name no species.
        self.hear('Zosterops japonicus', verdict='absent')
        self.hear('Horornis diphone'); self.hear('Parus cinereus')
        response = self.put(sound_type='song', quality='A', others=True)
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()
        self.assertEqual(item['species'], {'id': known['Horornis diphone'], 'scientific_name': 'Horornis diphone', 'own': True})
        self.assertEqual(item['background'], [{'id': known['Parus cinereus'], 'scientific_name': 'Parus cinereus', 'own': True}])
        self.assertTrue(item['others'])
        self.hear('Horornis diphone', verdict='absent')
        self.assertEqual(self.put().json()['species']['scientific_name'], 'Parus cinereus')
        self.hear(None)
        self.assertEqual(self.put().json()['species'], None)
        self.hear('Horornis diphone'); self.hear('Parus cinereus')
        item = self.put(sound_type='song', quality='A', others=True).json()
        self.assertEqual((item['species']['scientific_name'], [b['scientific_name'] for b in item['background']]),
                         ('Horornis diphone', ['Parus cinereus']))
        # The range that will be exported comes with each sound, so the list page plays exactly that.
        self.assertEqual((item['clip_start_s'], item['clip_end_s']), (0, 7.5))
        self.assertEqual(self.client.get('/explore/picked', params={'dataset': 1}).json()['items'], [item])
        invalid = self.put(start=5, end=5)
        self.assertEqual((invalid.status_code, invalid.json()), (422, {'detail': 'invalid_input'}))
        foreign = {'dataset_id': 1, 'recording_id': 2, 'start_s': 0, 'end_s': 5, 'sound_type': '', 'quality': '', 'others': False}
        missing = self.client.put('/explore/picked', json=foreign)
        self.assertEqual((missing.status_code, missing.json()), (404, {'detail': 'not_found'}))
        answers = lambda: [r['species']['scientific_name'] for r in self.client.get('/datasets/1/heard/sound', params={
            'recording_id': 1, 'start_s': 0, 'end_s': 5}).json()['now'] if r['verdict'] == 'present']
        before = answers()
        deleted = self.client.delete('/explore/picked', params={
            'dataset': 1, 'recording_id': 1, 'start_s': 0, 'end_s': 5})
        self.assertEqual(deleted.json(), {'deleted': True})
        self.assertEqual(self.client.delete('/explore/picked', params={
            'dataset': 1, 'recording_id': 1, 'start_s': 0, 'end_s': 5}).json(), {'deleted': False})
        # Unticking takes back the species heard in the sound.
        self.assertEqual((len(before), answers()), (2, []))

    def test_search_examples_of_one_species(self):
        for start, end, species in ((3, 8, 'Horornis diphone'), (0, 5, 'Horornis diphone'), (10, 12, None)):
            self.assertEqual(self.put(start, end).status_code, 200)
            if species:
                self.hear(species, start, end)
        search = lambda name: self.client.post('/explore/picked/search', json={'dataset_id': 1, 'species': name})
        found = search('Horornis diphone').json()
        with connect(self.root) as db:
            known = db.execute("SELECT id FROM species WHERE scientific_name='Horornis diphone'").fetchone()[0]
        self.assertEqual(found['species']['id'], known)
        self.assertFalse(found['search_exists'])
        # The interval heard on the map, not the exported margin, as a reference to the site's recording.
        self.assertEqual([(c['source']['kind'], c['source']['id'], c['source']['seconds'], c['start_s'], c['end_s'])
                          for c in found['clips']], [('recording', 1, 12, 0, 5), ('recording', 1, 12, 3, 8)])
        with connect(self.root) as db:
            engine, model_sha = main_identity(self.root)
            db.execute('INSERT INTO search_runs(dataset_id,species_id,snapshot) VALUES(1,?,?)',
                       (known, json.dumps({'engine': engine, 'model_sha256': model_sha})))
        self.assertTrue(search('Horornis diphone').json()['search_exists'])
        self.assertEqual(search('Zosterops japonicus').status_code, 404)
        self.assertEqual(self.client.post('/explore/picked/search', json={'dataset_id': 2, 'species': 'Horornis diphone'}).status_code, 404)

    def test_export_zip_metadata_audio_manifest_and_errors(self):
        output = Path(self.temporary.name) / 'output'; output.mkdir()
        empty = self.client.post('/explore/picked/export', json={'dataset_id': 1, 'folder': str(output)})
        self.assertEqual((empty.status_code, empty.json()), (400, {'detail': 'nothing_picked'}))
        absent = self.client.post('/explore/picked/export', json={
            'dataset_id': 1, 'folder': str(output / 'missing')})
        self.assertEqual((absent.status_code, absent.json()), (400, {'detail': 'folder_missing'}))
        for name in ('Horornis diphone', 'Parus cinereus', 'Zosterops japonicus'):
            self.hear(name)
        self.assertEqual(self.put(sound_type='call', quality='B', others=True).status_code, 200)
        # A ticked sound with no answer is exported as "unknown"; so is one with no bird sound.
        self.assertEqual(self.put(5, 10).status_code, 200)
        self.assertEqual(self.put(10, 12).status_code, 200)
        answer = lambda start, end: self.client.post('/heard/map-answer', json={
            'dataset_id': 1, 'recording_id': 1, 'start_s': start, 'end_s': end, 'verdict': 'complete'})
        self.assertEqual(answer(10, 12).status_code, 200)
        response = self.client.post('/explore/picked/export', json={'dataset_id': 1, 'folder': str(output)})
        self.assertEqual(response.status_code, 200, response.text)
        path = Path(response.json()['path'])
        self.assertEqual(response.json()['count'], 3)
        self.assertEqual([item.resolve() for item in output.glob('*.zip')], [path.resolve()])
        # Nothing but the species heard: said in the remarks of the next export, and the "other species" mark gives way.
        self.assertEqual(answer(0, 5).status_code, 200)
        with zipfile.ZipFile(self.client.post('/explore/picked/export', json={'dataset_id': 1, 'folder': str(output / '..')}).json()['path']) as archive:
            self.assertTrue(next(csv.DictReader(io.StringIO(archive.read('metadata.csv').decode('utf-8-sig'))))['remarks'].endswith(
                'unchecked context. Nothing else was heard in the checked part.'))
            self.assertEqual([item['complete'] for item in json.loads(archive.read('manifest.json'))['items']], [True, False, True])
        with zipfile.ZipFile(path) as archive:
            metadata_bytes = archive.read('metadata.csv')
            self.assertTrue(metadata_bytes.startswith(b'\xef\xbb\xbf'))
            reader = csv.DictReader(io.StringIO(metadata_bytes.decode('utf-8-sig')))
            self.assertEqual(tuple(reader.fieldnames), XC_FIELDS)
            row, blank, none = reader
            self.assertTrue(row['filename'].endswith('_Horornis_diphone.wav') and blank['filename'].endswith('_unknown.wav') and none['filename'].endswith('_unknown.wav'))
            self.assertEqual((blank['genus'], blank['species'], blank['background species']), ('', '', ''))
            self.assertTrue(none['remarks'].endswith(' No bird sound was heard in the checked part.'))
            self.assertEqual((row['recording date'], row['time of day']), ('2024-01-02', '00:30'))
            self.assertEqual((row['latitude'], row['longitude'], row['country'], row['location name']),
                             ('35.1234', '138.9877', 'Japan', 'Fuji'))
            self.assertEqual((row['genus'], row['species'], row['subspecies']),
                             ('Horornis', 'diphone', ''))
            self.assertEqual(row['background species'], 'Parus cinereus,Zosterops japonicus')
            self.assertEqual((row['sound type(s)'], row['quality']), ('call', 'B'))
            self.assertEqual(row['remarks'], 'Selected by listening on the Echoroo Lite sound map. '
                             'This clip is 0\u20137.5 s of the source recording; checked by listening: '
                             '0\u20135 s of this clip; the rest is unchecked context.')
            audio_name = 'audio/' + row['filename']
            with sf.SoundFile(io.BytesIO(archive.read(audio_name))) as sound:
                self.assertEqual((sound.samplerate, sound.frames, sound.subtype), (8000, 60000, 'PCM_24'))
                np.testing.assert_array_equal(sound.read(), sf.read(self.source, frames=60000)[0][:, 0])
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['schema'], 'echoroo_picked_sounds_v2')
            self.assertEqual(manifest['site'], {'name': 'Fuji', 'timezone': 'Asia/Tokyo',
                                                'latitude': 35.12345, 'longitude': 138.98765})
            self.assertEqual(manifest['items'][0]['filename'], row['filename'])
            self.assertEqual(manifest['items'][0]['channel_index'], 0)
            self.assertEqual(manifest['items'][0]['background'], ['Parus cinereus', 'Zosterops japonicus'])
            self.assertEqual([manifest['items'][0][key] for key in ('start_s', 'end_s', 'clip_start_s', 'clip_end_s')],
                             [0, 5, 0, 7.5])
            for filename, details in manifest['files'].items():
                content = archive.read(filename)
                self.assertEqual(details, {'sha256': hashlib.sha256(content).hexdigest(), 'bytes': len(content)})
        with connect(self.root) as db:
            self.assertIsNotNone(db.execute('SELECT exported_at FROM picked_sounds').fetchone()[0])
        # Correcting a label after export keeps the mark: the sound has been handed out once already.
        self.assertIsNotNone(self.put(quality='A').json()['exported_at'])

    def test_export_adds_margin_inside_the_recording(self):
        # The source is 12 s long: one sound with both margins, one cut at the start, one cut at the end.
        expected = {(3, 8): (0.5, 10.5, '2.5\u20137.5'), (0, 5): (0, 7.5, '0\u20135'), (10, 12): (7.5, 12, '2.5\u20134.5')}
        for start, end in expected:
            self.assertEqual(self.put(start, end).status_code, 200)
        listed = self.client.get('/explore/picked', params={'dataset': 1}).json()['items']
        self.assertEqual({(item['start_s'], item['end_s']): (item['clip_start_s'], item['clip_end_s'])
                          for item in listed}, {key: value[:2] for key, value in expected.items()})
        output = Path(self.temporary.name) / 'output'; output.mkdir()
        response = self.client.post('/explore/picked/export', json={'dataset_id': 1, 'folder': str(output)})
        self.assertEqual(response.status_code, 200, response.text)
        with zipfile.ZipFile(response.json()['path']) as archive:
            remarks = {row['filename']: row['remarks'] for row in csv.DictReader(
                io.StringIO(archive.read('metadata.csv').decode('utf-8-sig')))}
            items = json.loads(archive.read('manifest.json'))['items']
            # File names carry the local time at which each clip starts.
            self.assertEqual([item['filename'] for item in items], [
                '20240102_003000_unknown.wav', '20240102_003000_unknown_2.wav', '20240102_003007_unknown.wav'])
            for item in items:
                first, last, checked = expected[item['start_s'], item['end_s']]
                self.assertEqual((item['clip_start_s'], item['clip_end_s']), (first, last))
                with sf.SoundFile(io.BytesIO(archive.read('audio/' + item['filename']))) as sound:
                    self.assertEqual(sound.frames, (last - first) * 8000)
                self.assertEqual(remarks[item['filename']], 'Selected by listening on the Echoroo Lite sound map. '
                                 f'This clip is {first:g}\u2013{last:g} s of the source recording; checked by listening: '
                                 f'{checked} s of this clip; the rest is unchecked context.')
            readme = archive.read('README.txt').decode('utf-8')
            self.assertIn('前後 2.5 秒', readme)
            self.assertIn('2.5 s before and after', readme)


if __name__ == '__main__':
    unittest.main()

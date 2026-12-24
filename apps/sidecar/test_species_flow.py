"""Presence marks, one search per species, growing a species AI (with or without a search), and the search deletion cascade."""
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

from server import create_app
from storage import connect

E0, E1 = np.eye(2, 1536, dtype='<f4')


class Session:
    def run(self, outputs, feed):
        return [E0[None]]


@contextmanager
def site():
    """Six days of 90-second recordings with Perch embeddings and scores every 5 seconds."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        audio = root / 'audio'
        audio.mkdir()
        for day in range(1, 7):
            sf.write(audio / f'2024080{day}_060000.wav', np.full(90 * 1000, .1, dtype=np.float32), 1000)
        with TestClient(create_app(root, root, 'test'), headers={'Authorization': 'Bearer test'}) as client:
            client.post('/imports', json=dict(folder=str(audio), site_name='Site', dataset_name='Data', timezone='Asia/Tokyo', latitude=35, longitude=138))
            species = client.get('/species?q=ウグイス').json()[0]
            label = 'Horornis diphone_Japanese Bush Warbler'
            with connect(root) as db:
                job = db.execute("INSERT INTO jobs(dataset_id,status,total) VALUES(1,'done',6)").lastrowid
                for rid in range(1, 7):
                    probs = np.tile([.3, .2, .2], 6)
                    path = root / f'perch-{rid}.npz'
                    np.savez(path, labels=['Horornis diphone', 'Other'], logits=np.log(np.column_stack([probs, 1 - probs])))
                    analysis = db.execute("INSERT INTO analyses(job_id,recording_id,engine,metadata,scores_path) VALUES(?,?,'perch',?,?)",
                        (job, rid, json.dumps({'model_sha256': 'perch-sha', 'candidate_filter': {'species': [label]}}), str(path))).lastrowid
                    for index in range(18):
                        segment = db.execute('INSERT INTO segments(analysis_id,start_s,end_s) VALUES(?,?,?)', (analysis, index * 5, index * 5 + 5)).lastrowid
                        # Repeated separable examples for the small custom classifier.
                        vector = (E0 if index % 6 == 0 else E1) + np.eye(1, 1536, 10 + rid, dtype='<f4')[0] * .05
                        db.execute('INSERT INTO vectors(rowid,embedding) VALUES(?,?)', (segment, vector.tobytes()))
            yield root, client, species


def no_tests(root, sid, site_id=1):
    """Grow without test sounds, as a species grown before test sounds came first: these checks are about the
    material itself (see test_test_sounds.py)."""
    with connect(root) as db:
        db.execute("INSERT INTO test_phases(site_id,species_id,state) VALUES(?,?,'skipped')", (site_id, sid))


class SpeciesFlowCheck(unittest.TestCase):
    def test_presence_list_merges_overlapping_native_windows(self):
        from presence import merge_candidates
        source={'id':1,'kind':'recording','path':'sound.wav','seconds':30}
        rows=[
            {'recording_id':1,'start_s':0,'end_s':3,'marked':False,'models':[{'engine':'birdnet'}],'source':source,'local_time':'a','run_id':None,'score':None},
            {'recording_id':1,'start_s':0,'end_s':5,'marked':True,'models':[{'engine':'perch'}],'source':source,'local_time':'a','run_id':None,'score':None},
            {'recording_id':1,'start_s':5,'end_s':10,'marked':False,'models':[{'engine':'perch'}],'source':source,'local_time':'b','run_id':None,'score':None},
        ]
        merged=merge_candidates(rows)
        self.assertEqual([(row['start_s'],row['end_s'],row['marked']) for row in merged],[(0,5,True),(5,10,False)])
        self.assertEqual([model['engine'] for model in merged[0]['models']],['birdnet','perch'])

    def test_custom_feature_engine_and_hiding_incompatible_models(self):
        for engine in ('perch','kinglet-s'):
            with self.subTest(engine=engine), site() as (root,client,species):
                sid=species['id']
                no_tests(root, sid)
                with connect(root) as db:
                    db.execute('UPDATE analyses SET engine=?',(engine,))
                data=json.loads((root/'models.json').read_text())
                data.update(main=engine,extra=[])
                (root/'models.json').write_text(json.dumps(data))
                clip=dict(source_kind='recording',source_id=1,start_s=0,end_s=5)
                with patch('search_runs.load_perch',return_value=(Session(),'perch-sha')), \
                        patch('search_runs.load_onnx',return_value=(Session(),'perch-sha')):
                    run=client.post('/search-runs',json=dict(dataset_id=1,species_id=sid,clips=[clip])).json()
                with connect(root) as db:
                    for label,condition in [('target','>.99'),('other','<.5')]:
                        ids=[r[0] for r in db.execute('SELECT segment_id FROM search_hits WHERE run_id=? AND similarity'+condition+' LIMIT 10',(run['id'],))]
                        for segment in ids:
                            client.post(f'/datasets/1/species/{sid}/labels',json={'segment_id':segment,'label':label})
                scope=dict(dataset_id=1,species_id=sid,start_date='2024-08-01',end_date='2024-08-06')
                response=client.post('/custom-models',json=scope)
                self.assertEqual(response.status_code,200,response.text)
                model=response.json()
                self.assertEqual(model['feature']['engine'],engine)
                self.assertEqual(model['feature']['spec'],f'{engine}_embedding_1536_l2_v1')
                self.assertTrue(model['applicable'])
                data['main']='kinglet-xs'
                (root/'models.json').write_text(json.dumps(data))
                self.assertFalse(client.get(f"/custom-models/{model['id']}").json()['applicable'])
                detail=client.get(f'/datasets/1/species/{sid}',params=scope)
                self.assertEqual(detail.status_code,200,detail.text)
                self.assertFalse(any(c['engine']=='custom' for c in detail.json()['checks']))
                data['main']=engine
                (root/'models.json').write_text(json.dumps(data))
                self.assertTrue(client.get(f"/custom-models/{model['id']}").json()['applicable'])

    def test_presence_search_custom_model_and_deletion(self):
        with site() as (root, client, species):
            sid = species['id']
            no_tests(root, sid)
            scope = {'dataset_id': 1, 'species_id': sid, 'start_date': '2024-08-01', 'end_date': '2024-08-06'}
            clip = {'source_kind': 'recording', 'source_id': 1, 'start_s': 0, 'end_s': 5}
            search = {'dataset_id': 1, 'species_id': sid, 'clips': [clip]}
            with patch('search_runs.load_perch', return_value=(Session(), 'perch-sha')), patch('search.load_perch', return_value=(Session(), 'perch-sha')):
                run = client.post('/search-runs', json=search)
                self.assertEqual(run.status_code, 200, run.text)
                run = run.json()
                self.assertEqual(client.post('/search-runs', json=search).json()['detail'], 'search_exists')
            # The search list: 5-second hits by similarity; its own reference interval is excluded.
            listed = client.get(f'/datasets/1/species/{sid}/presence', params={'source': 'search', **{k: scope[k] for k in ('start_date', 'end_date')}}).json()
            rows = listed['rows']
            self.assertEqual((listed['run_id'], len(rows)), (run['id'], 100))  # 107 hits, capped at the list size
            self.assertTrue(listed['ai_covers'])
            # A species no AI here lists: the AI tab says why it is empty.
            other = client.post('/species', json={'scientific_name': 'Nullus testus'}).json()
            self.assertFalse(client.get(f"/datasets/1/species/{other['id']}/presence", params={k: scope[k] for k in ('start_date', 'end_date')}).json()['ai_covers'])
            self.assertEqual([r['score'] for r in rows], sorted((r['score'] for r in rows), reverse=True))
            self.assertTrue(all(r['end_s'] - r['start_s'] == 5 for r in rows))
            mark = lambda row, marked: client.post('/presence/marks', json={'dataset_id': 1, 'species_id': sid, 'recording_id': row['recording_id'],
                'start_s': row['start_s'], 'end_s': row['end_s'], 'run_id': run['id'], 'marked': marked})
            self.assertEqual(mark(rows[0], True).json(), {'marked': True})
            mark(rows[1], True)
            mark(rows[1], False)
            presence = client.get(f'/datasets/1/species/{sid}', params=scope).json()['presence']
            self.assertEqual((presence['status'], len(presence['evidence'])), ('confirmed', 1))
            self.assertEqual(presence['evidence'][0]['origin'], 'mark')
            self.assertEqual(client.post('/presence/marks', json={'dataset_id': 1, 'species_id': sid, 'recording_id': 1, 'start_s': 0, 'end_s': 7,
                'run_id': None, 'marked': True}).json()['detail'], 'invalid_interval')
            mark(rows[0], False)
            self.assertEqual(client.post('/presence/misses', json={**scope, 'source': 'search', 'listened': 8}).json(), {'listened': 8})
            presence = client.get(f'/datasets/1/species/{sid}', params=scope).json()['presence']
            self.assertEqual((presence['status'], presence['miss']['listened']), ('not_found', 8))
            # Taking the record back returns the species to "not yet listened to".
            client.post('/presence/misses', json={**scope, 'source': 'ai', 'listened': 10})
            self.assertEqual(client.post('/presence/misses/delete', json={'dataset_id': 1, 'species_id': sid}).json(), {'deleted': 2})
            self.assertEqual(client.get(f'/datasets/1/species/{sid}', params=scope).json()['presence']['status'], 'unchecked')
            client.post('/presence/misses', json={**scope, 'source': 'search', 'listened': 8})
            mark(rows[0], True)
            self.assertEqual(client.get(f'/datasets/1/species/{sid}', params=scope).json()['presence']['status'], 'confirmed')
            # The AI list interleaves each model's ranking and says which model flagged a sound.
            ai = client.get(f'/datasets/1/species/{sid}/presence', params={'source': 'ai', **{k: scope[k] for k in ('start_date', 'end_date')}}).json()
            self.assertTrue(ai['rows'] and all(r['end_s'] - r['start_s'] == 5 and r['models'][0]['engine'] == 'perch' for r in ai['rows']))
            # Species-AI material: the "this is its call" mark already counts as voice; 20 answers with three of each are needed.
            url, dates = f'/datasets/1/species/{sid}/custom-model', {k: scope[k] for k in ('start_date', 'end_date')}
            label = lambda segment, value: client.post(f'/datasets/1/species/{sid}/labels', json={'segment_id': segment, 'label': value})
            ready = client.get(url, params=dates).json()
            self.assertEqual((ready['examples']['positive_5s'], ready['examples']['other_answers'], ready['batch'], ready['model']), (1, 1, None, None))
            self.assertEqual((ready['can_train'], ready['needed'], ready['reasons']),
                             (False, 19, ['custom_more_answers_needed', 'custom_positive_examples_needed', 'custom_negative_examples_needed']))
            # Before a species AI: the batch is drawn from the layers of the search ranking (107 hits: the best 30, the
            # next 23, the lower half), 4 / 3 / 3 while both kinds are short; the same state draws the same batch.
            with connect(root) as db:
                ranked = [r[0] for r in db.execute('SELECT segment_id FROM search_hits WHERE run_id=? ORDER BY similarity DESC,segment_id', (run['id'],))]
            first = client.get(url, params={**dates, 'batch': True}).json()
            picked = [row['segment_id'] for row in first['batch']]
            self.assertEqual((first['source'], len(set(picked))), ('search', 10))
            self.assertEqual(picked, [row['segment_id'] for row in client.get(url, params={**dates, 'batch': True}).json()['batch']])
            ranks = [ranked.index(segment) for segment in picked]
            self.assertEqual(([sum(low <= rank < high for rank in ranks) for low, high in ((1, 30), (30, 53), (53, 107))], ranks), ([4, 3, 3], sorted(ranks)))  # rank 0 is the marked sound
            self.assertTrue(all(row['label'] is None and row['local_time'] and row['score'] is not None for row in first['batch']))
            self.assertFalse(set(picked) & {row['segment_id'] for row in client.get(url, params={**dates, 'batch': True, 'skip': picked}).json()['batch']})
            self.assertEqual(label(ranked[0] + 10 ** 6, 'target').json()['detail'], 'not_found')
            voice = [s for s in ranked[:6] if s != ranked[0]][:3]
            with connect(root) as db:
                silent = [r[0] for r in db.execute('SELECT h.segment_id FROM search_hits h WHERE h.run_id=? AND h.similarity<.5 ORDER BY h.segment_id LIMIT 3', (run['id'],))]
            for segment in voice:
                label(segment, 'target')
            for segment in silent:
                label(segment, 'other')
            label(silent[0], None)
            self.assertEqual(client.get(url, params=dates).json()['examples']['negative_5s'], 2)
            label(silent[0], 'other')
            label(voice[0], 'other')
            label(voice[0], 'target')  # a changed answer keeps its place in the list
            ready = client.get(url, params={**dates, 'batch': True}).json()
            self.assertEqual((ready['can_train'], ready['examples']['positive_5s'], ready['examples']['negative_5s'], ready['needed']), (False, 4, 3, 13))
            self.assertEqual(ready['reasons'], ['custom_more_answers_needed'])
            self.assertEqual(client.post('/custom-models', json=scope).json()['detail'], 'custom_more_answers_needed')
            self.assertEqual([row['segment_id'] for row in ready['answered']], [silent[0], silent[2], silent[1], voice[2], voice[1], voice[0]])
            self.assertFalse({row['segment_id'] for row in ready['batch']} & {*voice, *silent, ranked[0]})
            with connect(root) as db:
                more = [r[0] for r in db.execute('SELECT segment_id FROM search_hits WHERE run_id=? AND similarity<.5 AND segment_id NOT IN (SELECT value FROM json_each(?)) ORDER BY segment_id LIMIT 13',
                                                (run['id'], json.dumps(silent)))]
            for segment in more:
                label(segment, 'other')
            ready = client.get(url, params=dates).json()
            self.assertEqual((ready['can_train'], ready['needed'], ready['reasons']), (True, 0, []))
            model = client.post('/custom-models', json=scope)
            self.assertEqual(model.status_code, 200, model.text)
            model = model.json()
            self.assertEqual((model['applicable'], model['run_id'], model['round'], model['training']['positive_5s'], model['inference']['scored_5s']), (True, run['id'], 1, 4, 108))
            detail = client.get(f'/datasets/1/species/{sid}', params={**scope, 'engine': 'custom', 'model_id': model['id']}).json()
            self.assertEqual(detail['selected'], f"custom:{model['id']}")
            self.assertEqual(detail['report']['threshold'], .5)
            self.assertEqual(detail['report']['summaries'][0]['eligible_windows'], 108)
            ai = client.get(f'/datasets/1/species/{sid}/presence', params={'source': 'ai', **{k: scope[k] for k in ('start_date', 'end_date')}}).json()
            self.assertEqual({m['engine'] for r in ai['rows'] for m in r['models']}, {'perch', 'custom'})
            # The custom model is checked like any other model, without the windows it learned from.
            check = client.post('/validations', json={**scope, 'model': 'custom', 'model_id': model['id']})
            self.assertEqual(check.status_code, 200, check.text)
            check = check.json()
            with connect(root) as db:
                training = {(e['recording_id'], e['start_s'], e['end_s']) for e in json.loads(db.execute('SELECT snapshot FROM custom_models').fetchone()[0])['training']['examples']}
                items = {tuple(r) for r in db.execute('SELECT recording_id,start_s,end_s FROM validation_items WHERE session_id=?', (check['id'],))}
            self.assertFalse(items & training)
            heard = lambda question: 'target' if question['start_s'] % 30 == 0 else 'other'
            while check['question']:
                check = client.post(f"/validations/{check['id']}/answers", json={'item_id': check['question']['id'], 'verdict': heard(check['question'])}).json()
            self.assertIn(check['status'], ('decided', 'undecided'))
            reported = client.get(f'/datasets/1/species/{sid}', params={**scope, 'engine': 'custom', 'model_id': model['id']}).json()['report']
            summary = reported['summaries'][0]
            self.assertEqual((summary['density'], summary['window_s'], summary['model_sha256']),
                             (check['results']['custom']['density'], 5, model['artifact_sha256']))
            self.assertEqual(summary['validation_status'], check['status'])
            perch_check = client.post('/validations', json={**scope, 'model': 'perch'}).json()
            with connect(root) as db:
                custom_windows = {tuple(r) for r in db.execute('SELECT recording_id,start_s,end_s FROM validation_items WHERE session_id=?',(check['id'],))}
                perch_windows = {tuple(r) for r in db.execute('SELECT recording_id,start_s,end_s FROM validation_items WHERE session_id=?',(perch_check['id'],))}
                # Any screen's answer on the same window counts: the other check's and the species-AI page's.
                labelled = {tuple(r) for r in db.execute("SELECT recording_id,start_s,end_s FROM labels WHERE taxon_id=? AND verdict!='unknown'", (sid,))}
            self.assertGreater(len(labelled & perch_windows), len(custom_windows & perch_windows))
            self.assertEqual(perch_check['counts']['answered'], len(labelled & perch_windows))
            self.assertGreater(perch_check['counts']['answered'], 0)
            client.post(f"/validations/{perch_check['id']}/delete")
            self.assertEqual(client.get(f"/validations/{check['id']}").json()['status'],check['status'])
            # Answers given in the check of the species AI itself are test sounds, never material (2026-11-27); the
            # page has the check as its third step.
            ready = client.get(url, params=dates).json()
            with connect(root) as db:
                pieces = {(r[0], {'present': 'target', 'absent': 'other'}[r[1]]) for r in db.execute('''SELECT s.id,a.verdict FROM segments s
                    JOIN analyses n ON n.id=s.analysis_id JOIN validation_items i
                    ON i.recording_id=n.recording_id AND s.start_s=i.start_s AND s.end_s=i.end_s JOIN labels a
                    ON a.recording_id=i.recording_id AND a.start_s=i.start_s AND a.end_s=i.end_s WHERE i.session_id=? AND a.source='validation'
                    AND a.verdict IN ('present','absent') AND NOT EXISTS (SELECT 1 FROM labels t WHERE t.source='training'
                    AND t.recording_id=a.recording_id AND t.start_s=a.start_s AND t.end_s=a.end_s)''', (check['id'],))}
            self.assertTrue({'target', 'other'} <= {verdict for _, verdict in pieces})
            self.assertEqual((ready['examples']['other_answers'], ready['examples']['positive_5s']), (1, 4))
            self.assertEqual((ready['check']['id'], ready['check']['status']), (check['id'], check['status']))
            # Making it again replaces it in place; its finished check no longer applies and a new one starts.
            label(silent[1], 'target')
            again = client.post('/custom-models', json=scope)
            self.assertEqual(again.status_code, 200, again.text)
            again = again.json()
            self.assertEqual((again['id'], again['round'], again['applicable']), (model['id'], 2, True))
            self.assertNotEqual(again['artifact_sha256'], model['artifact_sha256'])
            self.assertEqual((again['training']['positive_from_checks'], again['training']['negative_from_checks']), (0, 0))
            self.assertEqual(client.get(url, params=dates).json()['check']['status'], 'stale')
            with connect(root) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM custom_models').fetchone()[0], 1)
            self.assertEqual([p.name for p in (root / 'custom-models').iterdir()], [str(model['id'])])
            stale = client.get(f"/validations/{check['id']}").json()
            self.assertEqual((stale['applicable'], stale['status'], stale['model_reason']), (False, 'stale', 'custom_model_rebuilt'))
            detail = client.get(f'/datasets/1/species/{sid}', params={**scope, 'engine': 'custom', 'model_id': model['id']}).json()
            self.assertEqual(next(c for c in detail['checks'] if c['engine'] == 'custom')['validation']['model_reason'], 'custom_model_rebuilt')
            self.assertIn('check', {e['origin'] for e in detail['presence']['evidence']})  # its "heard" answers still count
            # A new check starts with the two top groups first, or is refused when every high-scoring sound is training material.
            fresh = client.post('/validations', json={**scope, 'model': 'custom', 'model_id': model['id']}).json()
            self.assertIn(fresh.get('detail') or fresh['method'], ('validation_no_top_group', 'detection_top_bin_v2'))
            with_model = client.get(url, params={**dates, 'batch': True}).json()
            self.assertEqual((with_model['source'], len(with_model['batch'])), ('custom', 10))
            self.assertFalse({row['segment_id'] for row in with_model['batch']} & {*voice, *silent, ranked[0], *(segment for segment, _ in pieces)})
            # Deleting the search removes its marks and the species AI last made with it, with that AI's checks; labels stay.
            preview = client.get(f"/search-runs/{run['id']}/delete-preview").json()
            self.assertEqual({k: preview[k] for k in ('marks', 'custom_models', 'checks')}, {'marks': 1, 'custom_models': 1, 'checks': 1 + ('id' in fresh)})
            self.assertNotIn('labels', preview)
            self.assertEqual(client.post(f"/search-runs/{run['id']}/delete").status_code, 200)
            with connect(root) as db:
                counts = [db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in
                          ('search_runs', 'search_hits', "labels WHERE source='species_mark'", 'custom_models', 'validation_sessions',
                           "labels WHERE source='validation'", 'presence_misses')]
                self.assertEqual(db.execute("SELECT COUNT(*) FROM labels WHERE source='training'").fetchone()[0], 19)
            self.assertEqual(counts, [0] * 7)
            self.assertFalse((root / 'custom-models' / str(model['id'])).exists())
            # The kept "voice" answers are still sounds a person confirmed.
            presence = client.get(f'/datasets/1/species/{sid}', params=scope).json()['presence']
            self.assertEqual((presence['status'], [e['origin'] for e in presence['evidence']]), ('confirmed', ['label'] * 4))
            with patch('search_runs.load_perch', return_value=(Session(), 'perch-sha')), patch('search.load_perch', return_value=(Session(), 'perch-sha')):
                self.assertEqual(client.post('/search-runs', json=search).status_code, 200)


class AnotherCallCheck(unittest.TestCase):
    def test_examples_join_batches_and_a_search_made_again_keeps_what_was_built(self):
        with site() as (root, client, species):
            sid = species['id']
            no_tests(root, sid)
            scope = {'dataset_id': 1, 'species_id': sid, 'start_date': '2024-08-01', 'end_date': '2024-08-06'}
            clips = [{'source_kind': 'recording', 'source_id': rid, 'start_s': 0, 'end_s': 5} for rid in (1, 2, 3)]
            search = {'dataset_id': 1, 'species_id': sid, 'clips': clips[:2]}
            url = f'/datasets/1/species/{sid}/search-examples'
            self.assertEqual(client.get(url).json(), {'exists': False, 'clips': [], 'missing': 0})
            with patch('search_runs.load_perch', return_value=(Session(), 'perch-sha')), patch('search.load_perch', return_value=(Session(), 'perch-sha')):
                run = client.post('/search-runs', json=search).json()
                with connect(root) as db:
                    # The stand-in session embeds every example alike; say the last recording's other sounds are nearest to the second example.
                    db.execute('UPDATE search_hits SET reference_index=1 WHERE similarity<.5 AND segment_id>90')
                    best = lambda taken: [db.execute('''SELECT segment_id FROM search_hits WHERE reference_index=? AND segment_id NOT IN (SELECT value FROM json_each(?))
                        ORDER BY similarity DESC,segment_id''', (lane, json.dumps(taken))).fetchone()[0] for lane in (0, 1)]
                    # 4 "voice" and 16 "no voice" answers: the AI scores the second example's sounds low.
                    answers = {**dict.fromkeys((7, 13, 25, 31), 'target'), **dict.fromkeys(range(40, 56), 'other')}
                    expected = best(list(answers))
                self.assertEqual(client.post('/presence/marks', json={'dataset_id': 1, 'species_id': sid, 'recording_id': 4, 'start_s': 30, 'end_s': 35,
                    'run_id': run['id'], 'marked': True}).json(), {'marked': True})
                for segment, value in answers.items():
                    client.post(f'/datasets/1/species/{sid}/labels', json={'segment_id': segment, 'label': value})
                model = client.post('/custom-models', json=scope)
                self.assertEqual(model.status_code, 200, model.text)
                ready = client.get(f'/datasets/1/species/{sid}/custom-model', params={'start_date': scope['start_date'], 'end_date': scope['end_date'], 'batch': True}).json()
                rows = {row['segment_id']: row['score'] for row in ready['batch']}
                self.assertEqual((ready['source'], ready['by_example'], len(rows), set(expected) <= set(rows)), ('custom', True, 10, True))
                self.assertLess(rows[expected[1]], .5)  # shown with the AI's score, low as it is
                # The search page lists the current examples as clips it can search with again.
                kept = client.get(url).json()
                self.assertEqual((kept['exists'], kept['missing'], [(c['source']['kind'], c['source']['id'], c['start_s'], c['end_s']) for c in kept['clips']]),
                                 (True, 0, [('recording', 1, 0, 5), ('recording', 2, 0, 5)]))
                self.assertTrue(all(c['source']['path'] and c['source']['seconds'] == 90 for c in kept['clips']))
                # Made again with one more example: the marks and the species AI move to it, and the earlier search goes.
                self.assertEqual(client.post('/search-runs', json={**search, 'clips': clips}).json()['detail'], 'search_exists')
                again = client.post('/search-runs', json={**search, 'clips': clips, 'replace': True, 'start_date': '2024-08-02'})
                self.assertEqual(again.status_code, 200, again.text)
                again = again.json()
            self.assertEqual((len(again['snapshot']['references']), again['snapshot']['start_date']), (3, None))  # the days of the earlier search
            with connect(root) as db:
                self.assertEqual([r[0] for r in db.execute('SELECT id FROM search_runs')], [again['id']])
                self.assertEqual({r[0] for r in db.execute('SELECT run_id FROM search_hits')}, {again['id']})
                self.assertEqual(db.execute("SELECT json_extract(source_ref,'$.run_id') FROM labels WHERE source='species_mark'").fetchone()[0], again['id'])
                self.assertEqual(tuple(db.execute("SELECT run_id,json_extract(snapshot,'$.run_id') FROM custom_models").fetchone()), (again['id'],) * 2)
            ready = client.get(f'/datasets/1/species/{sid}/custom-model', params={'start_date': scope['start_date'], 'end_date': scope['end_date'], 'batch': True}).json()
            self.assertEqual((ready['examples']['positive_5s'], ready['model']['applicable'], ready['source']), (5, True, 'custom'))
            # An example whose file is gone is left out and counted.
            (root / 'audio' / '20240802_060000.wav').unlink()
            kept = client.get(url).json()
            self.assertEqual((kept['missing'], [c['source']['id'] for c in kept['clips']]), (1, [1, 3]))


class GrowWithoutSearchCheck(unittest.TestCase):
    def test_voice_answers_are_presence_evidence(self):
        with site() as (root, client, species):
            sid = species['id']
            dates = {'start_date': '2024-08-01', 'end_date': '2024-08-06'}
            presence = lambda **period: client.get(f'/datasets/1/species/{sid}', params={**dates, **period}).json()['presence']
            label = lambda segment, value: client.post(f'/datasets/1/species/{sid}/labels', json={'segment_id': segment, 'label': value})
            mark = lambda marked: client.post('/presence/marks', json={'dataset_id': 1, 'species_id': sid, 'recording_id': 1, 'start_s': 0,
                                                                       'end_s': 5, 'run_id': None, 'marked': marked})
            examples = lambda: client.get(f'/datasets/1/species/{sid}/custom-model', params=dates).json()['examples']
            self.assertEqual(presence()['status'], 'unchecked')
            label(1, 'target')  # recording 1 (1 August), 0-5 s
            label(2, 'other')   # "no voice" is not evidence
            found = presence()
            self.assertEqual((found['status'], [(e['origin'], e['recording_id'], e['start_s'], e['end_s']) for e in found['evidence']]),
                             ('confirmed', [('label', 1, 0, 5)]))
            overview = client.get('/datasets/1/overview', params=dates).json()
            self.assertEqual(next(r for r in overview['species'] if r['species']['id'] == sid)['presence']['status'], 'confirmed')
            self.assertEqual(presence(start_date='2024-08-02')['status'], 'unchecked')  # outside the period
            # The same sound marked as well is one evidence sound, and one piece of training material.
            before = examples()
            mark(True)
            self.assertEqual([e['origin'] for e in presence()['evidence']], ['mark'])
            self.assertEqual(examples(), before)
            mark(False)
            label(1, None)  # the answer taken back
            self.assertEqual(presence()['status'], 'unchecked')

    def test_builtin_batches_materials_and_rebuild(self):
        # The check draws its sounds at random; about one draw in twenty leaves this small site without the
        # answers the steps below need, so the draw is fixed.
        with site() as (root, client, species), patch('validation.secrets.randbits', return_value=1):
            sid = species['id']
            no_tests(root, sid)
            dates = {'start_date': '2024-08-01', 'end_date': '2024-08-06'}
            scope = {'dataset_id': 1, 'species_id': sid, **dates}
            url = f'/datasets/1/species/{sid}/custom-model'
            label = lambda segment, value: client.post(f'/datasets/1/species/{sid}/labels', json={'segment_id': segment, 'label': value})
            # No search: the main AI's score ranks the batch (36 sounds at 0.3, then 72 at 0.2): 4 of the best 30, 3 of the lower half.
            first = client.get(url, params={**dates, 'batch': True}).json()
            self.assertEqual((first['source'], first['engine'], len(first['batch'])), ('builtin', 'perch', 10))
            self.assertEqual(first['batch'], client.get(url, params={**dates, 'batch': True}).json()['batch'])
            # A sound answered "cannot tell" is not offered again, though the page no longer passes it as skipped.
            unsure = first['batch'][0]['segment_id']
            label(unsure, 'unknown')
            self.assertNotIn(unsure, [row['segment_id'] for row in client.get(url, params={**dates, 'batch': True}).json()['batch']])
            label(unsure, None)
            # Without dates in the link, the page still learns the period to make the AI for.
            self.assertEqual({k: client.get(url).json()[k] for k in dates}, dates)
            self.assertTrue(all(abs(row['score'] - .3) < 1e-6 for row in first['batch'][:4]))
            self.assertGreaterEqual(sum(row['score'] < .25 for row in first['batch']), 3)
            # A species the built-in AIs do not list, without a search, has nothing to rank by.
            crow = client.get('/species?q=ハシブトガラス').json()[0]['id']
            none = client.get(f'/datasets/1/species/{crow}/custom-model', params={**dates, 'batch': True}).json()
            self.assertEqual((none['source'], none['batch']), (None, []))
            # Materials without a search: a "this is its call" mark and check answers ("heard" = voice).
            self.assertEqual(client.post('/presence/marks', json={'dataset_id': 1, 'species_id': sid, 'recording_id': 2, 'start_s': 0,
                                                                  'end_s': 5, 'run_id': None, 'marked': True}).json(), {'marked': True})
            check = client.post('/validations', json={**scope, 'model': 'perch'}).json()
            while check['question']:
                verdict = 'target' if check['question']['start_s'] % 30 == 0 else 'other'
                check = client.post(f"/validations/{check['id']}/answers", json={'item_id': check['question']['id'], 'verdict': verdict}).json()
            with connect(root) as db:
                heard = {tuple(r) for r in db.execute("SELECT recording_id,start_s FROM labels WHERE source='validation' AND verdict='present'")} | {(2, 0.0)}
                not_heard = {tuple(r) for r in db.execute("SELECT recording_id,start_s FROM labels WHERE source='validation' AND verdict='absent'")} - heard
            ready = client.get(url, params={**dates, 'batch': True}).json()
            self.assertEqual((ready['examples']['positive_5s'], ready['examples']['negative_5s'], ready['examples']['other_answers']),
                             (len(heard), len(not_heard), len(heard) + len(not_heard)))
            self.assertTrue(ready['can_train'] and not ready['answered'])
            self.assertFalse({(row['recording_id'], row['start_s']) for row in ready['batch']} & (heard | not_heard))
            model = client.post('/custom-models', json=scope)
            self.assertEqual(model.status_code, 200, model.text)
            model = model.json()
            self.assertEqual((model['run_id'], model['round'], model['training']['positive_from_presence']), (None, 1, 1))
            # The first AI has no round record yet; whether its scores were calibrated is kept with it.
            self.assertEqual(model['growth'], {'rounds': [], 'state': 'growing'})
            self.assertIsInstance(model['training']['calibrated'], bool)
            # Nothing new since it was made: making it again is refused, so its round and check stay.
            ready = client.get(url, params=dates).json()
            self.assertEqual((ready['can_train'], ready['reasons'], ready['needed']), (False, ['custom_no_new_answers'], 0))
            self.assertEqual(client.post('/custom-models', json=scope).json()['detail'], 'custom_no_new_answers')
            self.assertEqual(client.get(f"/custom-models/{model['id']}").json()['round'], 1)
            # With a species AI: its scores rank the batch; rounds never repeat and answered sounds never return.
            rounds = [client.get(url, params={**dates, 'batch': True}).json()]
            rounds.append(client.get(url, params={**dates, 'batch': True, 'skip': [row['segment_id'] for row in rounds[0]['batch']]}).json())
            self.assertEqual({r['source'] for r in rounds}, {'custom'})
            picked = [[row['segment_id'] for row in r['batch']] for r in rounds]
            self.assertEqual(len(set(picked[0])), 10)
            self.assertFalse(set(picked[0]) & set(picked[1]))
            label(picked[0][0], 'other')
            again = client.get(url, params={**dates, 'batch': True}).json()
            self.assertNotIn(picked[0][0], [row['segment_id'] for row in again['batch']])
            self.assertEqual([row['segment_id'] for row in again['answered']], [picked[0][0]])
            custom = client.post('/validations', json={**scope, 'model': 'custom', 'model_id': model['id']}).json()
            rebuilt = client.post('/custom-models', json=scope).json()
            self.assertEqual((rebuilt['id'], rebuilt['round']), (model['id'], 2))
            self.assertEqual(client.get(f"/validations/{custom['id']}").json()['model_reason'], 'custom_model_rebuilt')
            fresh = client.post('/validations', json={**scope, 'model': 'custom', 'model_id': model['id']})
            self.assertEqual(fresh.status_code, 200, fresh.text)
            self.assertNotEqual(fresh.json()['id'], custom['id'])
            # A search made later did not make this AI, so deleting it neither warns about the AI nor deletes it.
            with patch('search_runs.load_perch', return_value=(Session(), 'perch-sha')):
                run = client.post('/search-runs', json={'dataset_id': 1, 'species_id': sid,
                    'clips': [{'source_kind': 'recording', 'source_id': 1, 'start_s': 0, 'end_s': 5}]}).json()
            # Nor about marks: the "this is its call" mark above was not made on this search's results.
            preview = client.get(f"/search-runs/{run['id']}/delete-preview").json()
            self.assertEqual((preview['custom_models'], preview['marks']), (0, 0))
            self.assertEqual(client.post(f"/search-runs/{run['id']}/delete").status_code, 200)
            self.assertTrue(client.get(f"/custom-models/{model['id']}").json()['applicable'])
            self.assertEqual(len(client.get(url, params=dates).json()['answered']), 1)
            # Each making again adds a round record. One new answer is too few to tell whether the top two were voice.
            from custom_models import score_windows
            high = lambda: {w['segment_id'] for w in score_windows(root, model['id']) if w['score'] >= .5}
            self.assertEqual([(r['round'], r['top_voice']) for r in rebuilt['growth']['rounds']], [(2, None)])
            for number in (3, 4):
                was, top = high(), client.get(url, params={**dates, 'batch': True}).json()['batch'][:2]
                for row in top:
                    label(row['segment_id'], 'other')
                grown = client.post('/custom-models', json=scope).json()['growth']
                now = high()
                self.assertEqual(grown['rounds'][-1], {'round': number, 'top_voice': 0,
                                                       'overlap': len(was & now) / len(was | now) if was and now else None})
            # Twice no voice among the highest-scoring answers: the page and the species page are told so.
            self.assertEqual((len(grown['rounds']), grown['state']), (3, 'no_voice'))
            self.assertEqual(client.get(url, params=dates).json()['model']['growth'], grown)
            detail = client.get(f'/datasets/1/species/{sid}', params={**scope, 'engine': 'custom', 'model_id': model['id']}).json()
            self.assertEqual(next(c for c in detail['checks'] if c['engine'] == 'custom')['growth'], 'no_voice')
            # An AI saved before round records existed has no history, and gets its first record when made again.
            with connect(root) as db:
                snapshot = json.loads(db.execute('SELECT snapshot FROM custom_models').fetchone()[0])
                del snapshot['rounds'], snapshot['training']['calibrated']
                db.execute('UPDATE custom_models SET snapshot=?', (json.dumps(snapshot),))
            old = client.get(url, params={**dates, 'batch': True}).json()
            self.assertEqual((old['model']['growth'], old['model']['applicable'], old['source']), ({'rounds': [], 'state': 'growing'}, True, 'custom'))
            label(old['batch'][0]['segment_id'], 'other')
            self.assertEqual([r['round'] for r in client.post('/custom-models', json=scope).json()['growth']['rounds']], [5])

    def test_0_2_0_catalogue_keeps_labels_and_models(self):
        from storage import SCHEMA_VERSION, columns, initialize
        with site() as (root, client, species):
            sid = species['id']
            with patch('search_runs.load_perch', return_value=(Session(), 'perch-sha')):
                run = client.post('/search-runs', json={'dataset_id': 1, 'species_id': sid,
                    'clips': [{'source_kind': 'recording', 'source_id': 1, 'start_s': 0, 'end_s': 5}]}).json()
            with connect(root) as db:
                # The 0.2.0 (schema 6) definitions of the two changed tables.
                db.executescript('''DROP TABLE IF EXISTS model_labels; DROP TABLE custom_models;
                    CREATE TABLE model_labels (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES search_runs,
                        segment_id INTEGER NOT NULL REFERENCES segments,
                        label TEXT NOT NULL CHECK(label IN ('target','other')), UNIQUE(run_id,segment_id));
                    CREATE TABLE custom_models (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, dataset_id INTEGER NOT NULL REFERENCES datasets,
                        species_id TEXT NOT NULL REFERENCES species, run_id INTEGER NOT NULL REFERENCES search_runs,
                        snapshot TEXT NOT NULL, artifact_path TEXT NOT NULL, artifact_sha256 TEXT NOT NULL,
                        scores_path TEXT NOT NULL, scores_sha256 TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);''')
                db.executemany('INSERT INTO model_labels(run_id,segment_id,label) VALUES(?,?,?)', [(run['id'], 1, 'target'), (run['id'], 2, 'other')])
                db.execute('''INSERT INTO custom_models(id,dataset_id,species_id,run_id,snapshot,artifact_path,artifact_sha256,scores_path,scores_sha256)
                    VALUES(5,1,?,?,'{"a":1}','m','x','s','y')''', (sid, run['id']))
                db.execute("UPDATE sqlite_sequence SET seq=7 WHERE name='custom_models'")  # models 6 and 7 were deleted
                db.execute('PRAGMA user_version=6')
            self.assertTrue(initialize(root))
            with connect(root) as db:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)
                self.assertEqual([tuple(r) for r in db.execute('''SELECT l.taxon_id,s.id,l.verdict FROM labels l JOIN segments s
                    ON s.start_s=l.start_s AND s.end_s=l.end_s JOIN analyses a ON a.id=s.analysis_id AND a.recording_id=l.recording_id
                    WHERE l.source='training' ORDER BY l.id''')], [(sid, 1, 'present'), (sid, 2, 'absent')])
                self.assertEqual(tuple(db.execute('SELECT id,run_id,snapshot,artifact_sha256 FROM custom_models').fetchone()), (5, run['id'], '{"a":1}', 'x'))
                self.assertEqual((columns(db, 'custom_models')['run_id'], columns(db, 'model_labels_v6'), columns(db, 'custom_models_v6')), (0, {}, {}))
                new = db.execute('''INSERT INTO custom_models(dataset_id,species_id,run_id,snapshot,artifact_path,artifact_sha256,scores_path,scores_sha256)
                    VALUES(1,?,NULL,'{}','','','','')''', (sid,)).lastrowid
                self.assertEqual(new, 8)
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertTrue(initialize(root))  # opening again changes nothing
            with connect(root) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM labels WHERE source='training'").fetchone()[0], 2)
                db.execute('DELETE FROM custom_models')  # the stand-in rows have no real snapshot
            ready = client.get(f'/datasets/1/species/{sid}/custom-model').json()
            self.assertEqual((ready['examples']['positive_5s'], ready['examples']['negative_5s']), (1, 1))


class BatchChoiceCheck(unittest.TestCase):
    def test_species_ai_batch(self):
        from custom_models import boundary_score, model_picks
        from scipy.special import expit
        # Bunched scores as measured on real data (max about 0.75, median about 0.28): 0.5 is not the boundary.
        rng = np.random.default_rng(0)
        scores = np.clip(expit(rng.normal(-1, .35, 5000)), 0, .76)
        scored = [(segment, float(score)) for segment, score in enumerate(scores)]
        by_score = sorted(scored, key=lambda p: -p[1])
        # Answers: "voice" on sounds ranked about 100-150, "no voice" below rank 300, and one mislabelled each way.
        known = {**{by_score[r][0]: 'target' for r in range(100, 150, 5)}, **{by_score[r][0]: 'other' for r in range(300, 4000, 300)},
                 by_score[3000][0]: 'target', by_score[20][0]: 'other', by_score[5][0]: None}
        cut = boundary_score([(dict(scored)[s], label) for s, label in known.items() if label])
        self.assertTrue(by_score[300][1] < cut < by_score[145][1] < .5)  # in the gap, ignoring the two wrong answers
        rng = lambda seed=0: np.random.default_rng(seed)
        picks = model_picks(scored, known, rng())
        self.assertEqual(picks, model_picks(reversed(scored), known, rng()))  # the same state draws the same batch
        chosen = {segment for segment, _ in picks}
        self.assertEqual(len(chosen), 10)
        self.assertFalse(chosen & set(known))
        self.assertEqual([score for _, score in picks], sorted((score for _, score in picks), reverse=True))
        free = [p for p in by_score if p[0] not in known]
        # The two highest unanswered, and two drawn from the lower half: not always the same extremes.
        self.assertEqual(set(picks[:2]), set(free[:2]))
        self.assertTrue(set(picks[-2:]) <= set(free[len(free) // 2:]))
        self.assertFalse(set(picks[:-2]) & set(free[len(free) // 2:]))
        self.assertNotEqual(picks[-2:], model_picks(scored, known, rng(1))[-2:])
        self.assertNotEqual(set(picks[-2:]), set(free[-2:]))
        # Six from the 24 ranks centred on the boundary rank, spread out rather than side by side.
        rest = [p for p in free[2:] if p not in picks[-2:]]
        rank = sum(score >= cut for _, score in rest)
        middle = sorted(picks[2:-2])
        self.assertTrue(set(middle) <= set(rest[rank - 12:rank + 12]))
        self.assertGreater(middle[-1][0] - middle[0][0], 2500)
        # The next round repeats nothing; a plateau of equal scores is still spread.
        self.assertFalse(chosen & {segment for segment, _ in model_picks(scored, {**known, **dict.fromkeys(chosen)}, rng())})
        flat = [segment for segment, _ in model_picks([(segment, .5) for segment in range(1000)], {}, rng())]
        self.assertEqual((flat[:5], len(set(flat)), sum(segment >= 500 for segment in flat)), ([0, 1, 85, 251, 417], 10, 5))
        self.assertEqual(model_picks(scored[:4], {}, rng()), sorted(scored[:4], key=lambda p: -p[1]))

    def test_examples_in_species_ai_batch(self):
        from custom_models import example_picks, model_picks
        rng = lambda: np.random.default_rng(0)
        scored = [(segment, 1 - segment / 1000) for segment in range(1000)]
        score = dict(scored)
        # Two examples, most similar first: the AI scores the second one's sounds low (a rarer call of the species).
        hits = [(segment, 0) for segment in range(50)] + [(segment, 1) for segment in range(900, 950)]
        first = example_picks(hits, {}, score)
        self.assertEqual(first, [0, 900])
        picks = model_picks(scored, {}, rng(), first)
        self.assertEqual(picks, model_picks(reversed(scored), {}, rng(), first))
        chosen = [segment for segment, _ in picks]
        # In the batch whatever their score, with the AI's score; beside them the two highest of the others.
        self.assertEqual((len(set(chosen)), chosen, chosen[:3], score[900]), (10, sorted(chosen), [0, 1, 2], dict(picks)[900]))
        self.assertNotIn(900, {s for s, _ in model_picks(scored, {}, rng())})
        # Answered, passed over or in a test recording (None), or without a score: the example's next sound instead.
        known = {0: 'target', 900: 'other', 901: None, 902: None}
        self.assertEqual(example_picks(hits, known, {k: v for k, v in score.items() if k != 903}), [1, 904])
        self.assertFalse(set(known) & {s for s, _ in model_picks(scored, known, rng(), [1, 904])})
        # An example with nothing left gives nothing; no search gives the batch as before.
        self.assertEqual(example_picks(hits, dict.fromkeys(range(900, 950)), score), [0])
        self.assertEqual(model_picks(scored, known, rng(), example_picks([], known, score)), model_picks(scored, known, rng()))
        # More examples than the batch has room for: the six with the fewest answered sounds, so the others come next.
        many = [(lane * 100 + i, lane) for lane in range(8) for i in range(10)]
        first = example_picks(many, {}, score)
        self.assertEqual(first, [0, 100, 200, 300, 400, 500])
        answered = dict.fromkeys(first, 'other')
        turn = example_picks(many, answered, score)
        self.assertEqual(turn, [600, 700, 1, 101, 201, 301])
        picks = [s for s, _ in model_picks(scored, answered, rng(), turn)]
        self.assertEqual((len(set(picks)), set(turn) <= set(picks), picks[:3]), (10, True, [1, 2, 3]))
        # Few sounds left: all of them, once.
        self.assertEqual([s for s, _ in model_picks(scored[:8], {}, rng(), [5])], list(range(8)))

    def test_calibration(self):
        import custom_models
        from custom_models import _calibrated_fit, _fit
        rng = np.random.default_rng(1)
        y = np.r_[np.ones(7), np.zeros(23)]
        x = rng.normal(size=(30, 1536))
        x[:, 0] += 40 * y
        x = (x / np.linalg.norm(x, axis=1, keepdims=True)).astype(np.float32)
        plain = _fit(x, y)
        seen = []
        with patch('custom_models._platt', side_effect=lambda f, y: seen.append(f.copy()) or (2.0, -.5)):
            weights, intercept, calibrated = _calibrated_fit(x, y)
        # The saved weights give the calibrated probability in one product.
        self.assertTrue(calibrated)
        np.testing.assert_allclose(x @ weights + intercept, 2 * (x @ plain[0] + plain[1]) - .5, atol=1e-5)
        # Held-out scores: the i-th example of each kind is scored by the AI made without fold i mod 5.
        fold = np.r_[np.arange(7) % 5, np.arange(23) % 5]
        w, b = _fit(x[fold != 1], y[fold != 1])
        np.testing.assert_allclose(seen[0][fold == 1], x[fold == 1] @ w + b, atol=1e-6)
        # The real sigmoid keeps the order, and the same answers give the same AI.
        first, again = _calibrated_fit(x, y), _calibrated_fit(x, y)
        self.assertTrue(first[2] and np.array_equal(first[0], again[0]) and first[1] == again[1])
        self.assertEqual(list(np.argsort(x @ first[0])), list(np.argsort(x @ plain[0])))
        self.assertTrue(((x @ first[0] + first[1] > 0) == (y == 1)).all())
        # Not calibrated: a slope that would reverse the order, or a kind with fewer than 3 examples.
        with patch('custom_models._platt', return_value=(0.0, 0.0)):
            flat = _calibrated_fit(x, y)
        few = _calibrated_fit(x[5:], y[5:])
        for (weights, intercept, calibrated), expected in ((flat, plain), (few, _fit(x[5:], y[5:]))):
            self.assertTrue(not calibrated and np.array_equal(weights, expected[0]) and intercept == expected[1])

    def test_growth_state(self):
        from custom_models import growth_state
        r = lambda overlap, top: {'round': 2, 'overlap': overlap, 'top_voice': top}
        same, silent, moved = r(.95, 2), r(.95, 0), r(.5, 1)
        self.assertEqual(growth_state([], 5), 'growing')  # also an AI saved before round records
        self.assertEqual(growth_state([same], 5), 'growing')
        self.assertEqual(growth_state([moved, same, same], 5), 'settled')
        self.assertEqual(growth_state([same, r(.89, 2)], 5), 'growing')
        self.assertEqual(growth_state([same, r(.9, 1)], 5), 'growing')
        self.assertEqual(growth_state([same, r(None, 2)], 5), 'growing')
        self.assertEqual(growth_state([silent, silent], 3), 'no_voice')
        self.assertEqual(growth_state([silent, silent], 2), 'growing')  # too few voice answers to say so
        self.assertEqual(growth_state([silent, r(.95, None)], 5), 'growing')
        self.assertEqual(growth_state([moved] * 7, 5), 'growing')
        self.assertEqual(growth_state([moved] * 8, 5), 'unsettled')
        self.assertEqual(growth_state([moved] * 6 + [same, same], 5), 'settled')  # the earlier states come first
        self.assertEqual(growth_state([moved] * 6 + [silent, silent], 5), 'no_voice')

    def test_boundary_score(self):
        from custom_models import boundary_score
        self.assertAlmostEqual(boundary_score([(.6, 'target'), (.7, 'target'), (.2, 'other'), (.3, 'other')]), .45)  # the gap
        self.assertIsNone(boundary_score([(.6, 'target'), (.7, 'target')]))
        # One wrong "no voice" among high scores does not move it; balanced over the kinds.
        self.assertAlmostEqual(boundary_score([(.6, 'target'), (.62, 'target'), (.64, 'target'), (.63, 'other'), (.3, 'other'), (.31, 'other')]), .455)

    def test_batch_before_species_ai(self):
        from custom_models import _rng, layered_picks
        ranked = [(1000 + rank, 1 - rank / 10000) for rank in range(10000)]  # layers: ranks 0-99, 100-4999, 5000-9999
        layers = lambda picks, edges=(0, 100, 5000, 10000): [sum(low <= segment - 1000 < high for segment, _ in picks) for low, high in zip(edges, edges[1:])]
        draw = lambda known, voice, silent, seed=0, ranked=ranked: layered_picks(ranked, known, voice, silent, _rng(seed))
        # The mix follows what is still short; the batch is listed best first.
        for short, mix in (((True, True), [4, 3, 3]), ((True, False), [6, 4, 0]), ((False, True), [0, 4, 6]), ((False, False), [4, 3, 3])):
            picks = draw({}, *short)
            self.assertEqual((layers(picks), len(set(picks)), picks), (mix, 10, sorted(picks, key=lambda p: -p[1])))
        # The same state draws the same batch, another state another, and not simply the best of each layer.
        self.assertEqual(draw({}, True, True), draw({}, True, True))
        self.assertNotEqual(draw({}, True, True), draw({}, True, True, seed=1))
        self.assertEqual(_rng('a', [1, 2]).random(), _rng('a', [1, 2]).random())
        self.assertNotEqual([segment for segment, _ in draw({}, True, True)[:4]], [1000, 1001, 1002, 1003])
        # Answered sounds and sounds passed over (None) are never drawn.
        known = {**{1000 + rank: 'target' for rank in range(0, 100, 2)}, **dict.fromkeys(range(1100, 3000)), **{1000 + rank: 'other' for rank in range(5000, 9000)}}
        for seed in range(5):
            picks = draw(known, True, True, seed)
            self.assertEqual((layers(picks), {segment for segment, _ in picks} & set(known)), ([4, 3, 3], set()))
        # A layer that runs out is filled from its neighbour, then from the third; the middle from the side asked more of.
        no_top, no_upper = dict.fromkeys(range(1000, 1100)), dict.fromkeys(range(1000, 6000))
        self.assertEqual(layers(draw(no_top, True, False)), [0, 10, 0])
        self.assertEqual(layers(draw(no_upper, True, False)), [0, 0, 10])
        self.assertEqual(layers(draw(dict.fromkeys(range(1004, 11000)), False, True)), [4, 0, 0])  # fewer than 10 left: all of them
        self.assertEqual(draw(dict.fromkeys(range(1000, 11000)), True, True), [])
        # The top layer holds at least 30 sounds, and never reaches into the lower half: 40 sounds are 20 top and 20 low.
        self.assertEqual(layers(draw({}, True, False, ranked=ranked[:1000]), (0, 30, 500, 1000)), [6, 4, 0])
        self.assertEqual(layers(draw({}, True, False, ranked=ranked[:40]), (0, 20, 20, 40)), [10, 0, 0])
        self.assertEqual(layers(draw({}, False, True, ranked=ranked[:40]), (0, 20, 20, 40)), [0, 0, 10])

    def test_batch_gives_each_search_example_its_share(self):
        from custom_models import _rng, layered_picks
        ranked = [(rank, 1 - rank / 10000) for rank in range(10000)]  # top layer: ranks 0-99
        draw = lambda lanes, known=None, short=(True, False), seed=0: layered_picks(ranked, known or {}, *short, _rng(seed), lanes)
        top = lambda picks, lanes, example: sum(segment < 100 and lanes[segment] == example for segment, _ in picks)
        # Two examples, the second with only 10 of the 100 top sounds: each still gets half of the top quota (6, or 4).
        two = {segment: int(segment % 10 == 0) for segment, _ in ranked}
        for seed in range(5):
            self.assertEqual([top(draw(two, seed=seed), two, example) for example in (0, 1)], [3, 3])
            self.assertEqual([top(draw(two, short=(True, True), seed=seed), two, example) for example in (0, 1)], [2, 2])
        self.assertEqual(draw(two), draw(two))
        # Three examples and a quota of 4: the extra sound goes to the example with the fewest answers in the top layer.
        three = {segment: segment % 3 for segment, _ in ranked}
        self.assertEqual([top(draw(three, {1: 'target', 2: 'other'}, (True, True)), three, example) for example in range(3)], [2, 1, 1])
        self.assertEqual([top(draw(three, {0: 'target', 1: 'target'}, (True, True)), three, example) for example in range(3)], [1, 1, 2])
        # An example with nothing left in the top layer passes its share on.
        self.assertEqual([top(draw(two, dict.fromkeys(range(0, 100, 10))), two, example) for example in (0, 1)], [6, 0])
        # An example with no sound in the top layer at all (its hits rank lower) plays with its own best sounds.
        minor = {segment: int(segment >= 2000 and segment % 2 == 0) for segment, _ in ranked}
        picks = [segment for segment, _ in draw(minor)]
        self.assertEqual((sum(segment < 100 for segment in picks), sorted(set(picks) & {2000, 2002, 2004, 2006, 2008, 2010}) != [], len(set(picks))), (3, True, 10))
        self.assertEqual(sum(segment in (2000, 2002, 2004, 2006, 2008, 2010) for segment in picks), 3)
        # One example is the plain draw.
        self.assertEqual(draw(dict.fromkeys(range(10000), 0)), draw(None))

    def test_builtin_batch_draws_from_scores_of_zero_too(self):
        """With built-in scores most sounds score 0.00: they fill the middle and low layers, the scored ones the top."""
        from custom_models import _rng, layered_picks
        ranked = [(segment, score) for segment, score in enumerate([.9 - i * .004 for i in range(200)] + [0.0] * 8000)]
        self.assertEqual([score > 0 for _, score in layered_picks(ranked, {}, True, False, _rng(0))], [True] * 6 + [False] * 4)
        self.assertEqual({score for _, score in layered_picks(ranked, {}, False, True, _rng(0))}, {0.0})

    def test_a_common_species_soon_brings_sounds_without_its_voice(self):
        """The case that led to the layers: a voice in the best 3,000 of 8,700 sounds. The first ten hold both kinds,
        and the test sounds (10 "voice", 20 "no voice") are complete within 60 answers."""
        from custom_models import _rng, layered_picks
        from test_sounds import HEARD, NOT_HEARD
        ranked = [(rank, 1 - rank / 8700) for rank in range(8700)]
        known = {}
        count = lambda label: sum(value == label for value in known.values())
        for batch in range(1, 7):
            for segment, _ in layered_picks(ranked, known, count('target') < HEARD, count('other') < NOT_HEARD, _rng(sorted(known))):
                known[segment] = 'target' if segment < 3000 else 'other'
            if batch == 1:
                self.assertTrue(count('target') >= 4 and count('other') >= 3)
        self.assertTrue(count('target') >= HEARD and count('other') >= NOT_HEARD, (count('target'), count('other')))


if __name__ == '__main__':
    unittest.main()

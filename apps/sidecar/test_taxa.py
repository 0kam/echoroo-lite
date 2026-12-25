"""Every AI goes through one display flow: only Japan species are shown."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from analysis import birdnet_dense
from predictions import perch_candidates
from taxa import display, family_names, family_of, in_japan


class TaxaCheck(unittest.TestCase):
    def test_families(self):
        self.assertEqual(family_of('Parus cinereus'), 'Paridae')
        self.assertEqual(family_of('Parus minor_Japanese Tit'), 'Paridae')  # BirdNET label, other name
        self.assertEqual(family_of('Anarhynchus alexandrinus'), 'Charadriidae')  # renamed genus, by hand
        self.assertEqual(family_of('Dryocopus javensis'), 'Picidae')
        self.assertIsNone(family_of('Acheta domesticus'))  # a cricket has no bird family
        self.assertEqual(family_names('Picidae'), {'scientific_name': 'Picidae', 'ja': 'キツツキ科'})
        self.assertEqual(family_names('Furnariidae'), {'scientific_name': 'Furnariidae', 'ja': 'カマドドリ科'})  # not in Japan
        self.assertEqual(family_names('Pellorneidae'), {'scientific_name': 'Pellorneidae'})  # no Japanese name yet
        self.assertEqual(list(in_japan(['Parus minor_Japanese Tit', 'Phoebastria albatrus', 'Picus canus',
                                        'Dryocopus pileatus'])), [True, True, True, False])

    def test_each_window_shows_its_best_japan_species(self):
        labels = ['Dendrocopos major', 'Dryocopus pileatus', 'Picus canus', 'Acheta domesticus']
        scores = np.array([[.15, .3, .25, .3], [.6, .2, .05, .15]])
        self.assertEqual(display(scores, labels, threshold=.1, seconds=8),
                         [(0, 5, 'Picus canus', .25), (0, 5, 'Dendrocopos major', .15), (5, 8, 'Dendrocopos major', .6)])

    def test_perch_candidates_are_the_allowed_species(self):
        labels = np.array(['Horornis diphone', 'Dryocopus pileatus', 'Picus canus', 'Some frog'])
        logits = np.array([[0, 3, 1, 0], [3, 0, 0, 0]], dtype=np.float32)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'scores.npz'
            np.savez_compressed(path, logits=logits, labels=labels)
            candidates, meta = perch_candidates(path, 10, 7, {'species': ['Horornis diphone', 'Picus canus']})
        self.assertEqual(meta['display_species_count'], 2)
        self.assertEqual(len(candidates), 4)

    def test_birdnet_result_becomes_one_row_per_window(self):
        result = SimpleNamespace(species_list=np.array(['A a_A', 'B b_B', 'C c_C']),
                                 species_ids=np.array([[[2, 0, 1], [1, 2, 0], [0, 1, 2]]], dtype=np.uint16),
                                 species_probs=np.array([[[.3, .1, .2], [.5, .6, .4], [0, 0, 0]]], dtype=np.float32))
        scores, names = birdnet_dense(result, 5.5)  # two 3-s windows; the padded third is dropped
        self.assertEqual(list(names), ['A a_A', 'B b_B', 'C c_C'])
        np.testing.assert_allclose(scores, [[.1, .2, .3], [.4, .5, .6]])

    def test_reports_read_all_class_birdnet(self):
        from reports import read_classification_windows
        labels = np.array(['Parus minor_Japanese Tit', 'Dryocopus pileatus_Pileated Woodpecker'])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'b.npz'
            np.savez_compressed(path, scores=np.array([[.7, .1], [.2, .9]], dtype=np.float32), labels=labels)
            result = read_classification_windows({'scores_path': str(path), 'engine': 'birdnet'}, 6,
                                                 ['Parus minor_Japanese Tit'])
        self.assertEqual(list(result[0]), ['Parus cinereus'])  # filed under the app's name for the species
        self.assertEqual(list(result[1]), [0, 3])
        np.testing.assert_allclose(result[2].ravel(), [.7, .2])


if __name__ == '__main__':
    unittest.main()

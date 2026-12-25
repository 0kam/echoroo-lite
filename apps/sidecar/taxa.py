"""One display flow for every AI: keep all-class scores and show only Japan-checklist species.

Families come from data/families.json (scripts/build_families.py). A class without a family is not a bird (insects,
frogs, mammals, noise).
"""
import json
from functools import lru_cache
from pathlib import Path

import numpy as np

DATA = Path(__file__).parent / 'data'


@lru_cache(maxsize=1)
def _families():
    data = json.loads((DATA / 'families.json').read_text(encoding='utf-8'))
    genus = {}
    for name, family in data['species'].items():
        genus.setdefault(name.split()[0], set()).add(family)
    return data['species'], {g: next(iter(f)) for g, f in genus.items() if len(f) == 1}, data['families']


def family_of(name):
    """Scientific family name of a class, or None for a non-bird class. "Genus species_Common name" labels work."""
    species, genus, _ = _families()
    name = str(name).partition('_')[0].strip()
    return species.get(name) or (genus.get(name.split()[0]) if ' ' in name else None)


def families():
    """Scientific names of every bird family."""
    return sorted(set(_families()[0].values()) | set(_families()[2]))


def family_names(family):
    return {'scientific_name': family, **_families()[2].get(family, {})}


@lru_cache(maxsize=1)
def japan_names():
    """Every name a Japan-checklist species has in any model: the Perch name, the checklist name and BirdNET's."""
    data = json.loads((DATA / 'japan-birds.json').read_text(encoding='utf-8'))
    names = set(data['species']) | {row['scientific_name'] for row in data.get('unmatched', ())}
    for row in data['mappings']:
        names.update(filter(None, (row.get('scientific_name'), row.get('perch_scientific_name'),
                                   row.get('birdnet_scientific_name'))))
    return frozenset(names)


def in_japan(labels):
    """Boolean mask of the classes that are Japan-checklist species."""
    japan = japan_names()
    return np.array([str(label).partition('_')[0] in japan for label in labels], dtype=bool)


def display(scores, labels, *, allowed=None, threshold=None, window_s=5, seconds=None):
    """Candidates of one recording's all-class scores: each window's five best classes, as (start_s, end_s, label, score).

    `scores` is (windows, classes) of probabilities. `allowed` masks the classes that may be shown as species (default:
    the Japan checklist).
    """
    labels = tuple(str(label) for label in labels)
    scores = np.asarray(scores)
    shown = np.flatnonzero(in_japan(labels) if allowed is None else np.asarray(allowed, dtype=bool))
    candidates = []
    for window, row in enumerate(scores):
        start = window * window_s
        end = start + window_s if seconds is None else min(start + window_s, seconds)
        for index in shown[np.argsort(-row[shown], kind='stable')[:5]]:
            if threshold is None or row[index] >= threshold:
                candidates.append((start, end, labels[index], float(row[index])))
    return candidates

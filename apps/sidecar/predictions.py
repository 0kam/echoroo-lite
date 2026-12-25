"""Turn saved all-class scores into display candidates (one flow for every AI, see taxa.py)."""
import numpy as np

from scores import read
from taxa import display


def perch_candidates(path, seconds, analysis_id, candidate_filter):
    """Candidates (top 5 of the allowed species per window) and display metadata of a Perch analysis."""
    scores, labels = read(path)
    allowed = np.isin(labels, list((candidate_filter or {}).get("species", [])))
    candidates = [{"analysis_id": analysis_id, "start_s": start, "end_s": end, "label": label, "score": score}
                  for start, end, label, score in display(scores, labels, allowed=allowed, seconds=seconds)]
    candidates.sort(key=lambda row: -row["score"])
    return candidates[:100], {"display_score_type": "softmax_uncalibrated",
        "display_candidate_filter": "applied" if candidate_filter else "unavailable",
        "display_species_count": int(allowed.sum()), "normalization_classes": len(labels)}

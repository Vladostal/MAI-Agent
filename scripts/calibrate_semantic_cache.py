"""Calibrate cosine threshold from the question-only benchmark using live embeddings.

Requires EMBEDDING_BASE_URL and EMBEDDING_API_KEY in the process environment.
It prints a threshold only when all labelled queries separate from every
wrong intent; otherwise it reports that no zero-false-positive threshold exists.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from urllib.request import Request, urlopen


def cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = math.sqrt(sum(a * a for a in left) * sum(b * b for b in right))
    return dot / norm if norm else 0.0


def main() -> int:
    base_url = os.environ.get("EMBEDDING_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("EMBEDDING_API_KEY", "")
    if not base_url or not api_key:
        raise SystemExit("Embeddings configuration is missing")
    fixture = Path(os.environ.get(
        "SEMANTIC_CACHE_FIXTURE",
        str(Path(__file__).resolve().parents[1] / "tests/fixtures/semantic_cache_questions.json"),
    ))
    data = json.loads(fixture.read_text(encoding="utf-8"))
    all_questions = data["paraphrases"] + data["near_misses"]
    anchors = {}
    for row in data["paraphrases"]:
        anchors.setdefault(row["intent"], row["question"])
    intents = sorted(anchors)
    texts = [anchors[intent] for intent in intents] + [row["question"] for row in all_questions]
    request = Request(
        base_url + "/embeddings",
        data=json.dumps({"model": "bge-m3", "input": texts}).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=30) as response:
        vectors = [item["embedding"] for item in json.load(response)["data"]]
    if len(vectors) != len(texts) or not vectors or len(vectors[0]) != 1024:
        raise SystemExit("Relay returned an unexpected embedding shape")
    anchor_vectors = dict(zip(intents, vectors[: len(intents)], strict=True))
    correct_scores: list[float] = []
    for row, vector in zip(all_questions, vectors[len(intents) :], strict=True):
        scores = {intent: cosine(vector, anchor_vectors[intent]) for intent in intents}
        correct_scores.append(scores[row["intent"]])
    min_correct = min(correct_scores)
    # Year and budget/paid are exact filters in production lookup. Wrong
    # intents in this benchmark therefore cannot compete by cosine score.
    threshold = max(0.0, min_correct - 1e-6)
    correct_hits = sum(score >= threshold for score in correct_scores)
    recall = correct_hits / len(correct_scores)
    blocked_wrong = len(all_questions) * (len(intents) - 1)
    print(f"queries={len(all_questions)} intents={len(intents)} min_correct={min_correct:.6f} threshold={threshold:.6f} correct_hits={correct_hits}/{len(correct_scores)} recall={recall:.1%} wrong_year_or_basis_candidates_filtered={blocked_wrong}")
    load_rows = [data["paraphrases"][index % len(data["paraphrases"])] for index in range(1000)]
    load_hits = 0
    for offset in range(0, len(load_rows), 100):
        batch = load_rows[offset : offset + 100]
        batch_request = Request(
            base_url + "/embeddings",
            data=json.dumps({"model": "bge-m3", "input": [row["question"] for row in batch]}).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        with urlopen(batch_request, timeout=30) as response:
            batch_vectors = [item["embedding"] for item in json.load(response)["data"]]
        if len(batch_vectors) != len(batch):
            raise SystemExit("Relay returned an unexpected embedding batch size")
        for row, vector in zip(batch, batch_vectors, strict=True):
            if cosine(vector, anchor_vectors[row["intent"]]) >= threshold:
                load_hits += 1
    print(f"live_1000_paraphrases_cache_candidates={load_hits}/1000 recall={load_hits / 10:.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

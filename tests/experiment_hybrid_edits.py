"""Manual comparison of hybrid ranking for pages without current vectors (issue #145, A54).

Offline by default, with word-hash vectors. Pass --ollama-model NAME to use an installed local model.
Queries come from the synthetic pages themselves, so they favor word matches; this is not live quality evidence.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import random
import re
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source

R = load_source("hybrid_edits_retrieval", str(ROOT / "scripts/retrieval.py"))
I = R._index_module
C = load_source("hybrid_edits_chunks", str(ROOT / "scripts/semantic-chunks.py"))
FIXTURE = ROOT / "tests/fixtures/review-volume"
ENDPOINT = "http://127.0.0.1:11434"


def word_hash(texts, *_):
    vectors = []
    for text in texts:
        vector = [0.0] * 64
        for word in I.whole_tokens(text):
            digest = hashlib.sha256(word.encode()).digest()
            vector[digest[0] % 64] += 1 if digest[1] % 2 else -1
        vectors.append(vector if any(vector) else [1.0] * 64)
    return vectors


def first_sentence(text):
    heading = re.search(r"(?m)^# (.+)$", text)
    body = text[heading.end():].strip()
    return heading[1], re.split(r"(?<=[.!?])\s", body)[0][:200]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ollama-model")
    model = parser.parse_args().ollama_model
    if model:
        embed = lambda texts: C.embeddings(texts, C.local_endpoint(ENDPOINT), model, 60)
    else:
        embed = word_hash
    rng = random.Random(54)
    with tempfile.TemporaryDirectory() as directory:
        vault = Path(directory).resolve()
        texts = json.loads((FIXTURE / "pages.json").read_text(encoding="utf-8"))
        pages = {}
        for name, text in texts.items():
            path = vault / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            source = I.projection.read_source(path)
            spans = [(start, min(start + 1000, len(source))) for start in range(0, len(source), 1000)]
            digest = hashlib.sha256(source.encode()).hexdigest()
            pages[name] = [{"start": left, "end": right, "source": source, "pageHash": digest, "vector": vector}
                           for (left, right), vector in zip(spans, embed([source[a:b] for a, b in spans]))]
        I.build(vault)
        data = I.load_index(I.state_file(vault, R.DEFAULT_INDEX))
        queries = []
        for name, text in texts.items():
            title, sentence = first_sentence(text)
            queries += [("title", name, title), ("sentence", name, sentence)]
        for row in json.loads((FIXTURE / "labels.json").read_text(encoding="utf-8")):
            if row["label"] == "useful":
                for source, target in (row["pages"], row["pages"][::-1]):
                    queries.append(("related", target, first_sentence(texts[source])[1]))
        ranks, seconds = {}, {"before": [], "after": []}
        for kind, target, query in queries:
            lexical = [item for group in I.query_groups(data, query) for item in group]
            vector = embed([query])[0]
            half = set(rng.sample([name for name in texts if name != target], len(texts) // 2))
            for state, edited in (("complete cache", set()), ("target edited", {target}),
                                  ("half of the others edited", half), ("target and half edited", half | {target})):
                scored = set()
                semantic = R.score_semantic_pages({name: chunks for name, chunks in pages.items() if name not in edited},
                                                  vector, vault, scored=scored)
                for rule, known in (("before", None), ("after", scored)):
                    started = time.perf_counter()
                    order = R.fuse_ranks(lexical, semantic, known)[0]
                    seconds[rule].append(time.perf_counter() - started)
                    ranks.setdefault((kind, state, rule), []).append(order.index(target) + 1 if target in order else math.inf)
    print(f"{len(texts)} pages, {len(queries)} queries, vectors: {model or 'offline word hash'}")
    for (kind, state, rule), values in ranks.items():
        print(f"{kind:9} {state:26} {rule:7} MRR {statistics.mean(1 / value for value in values):.3f}"
              f"  first {sum(value == 1 for value in values)}/{len(values)}  top 3 {sum(value <= 3 for value in values)}/{len(values)}")
    for rule, values in seconds.items():
        print(f"fusion {rule}: median {statistics.median(values) * 1e6:.0f} us")


if __name__ == "__main__":
    main()

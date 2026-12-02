"""Section chunking and exact cosine retrieval over vectors stored in SQLite."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import tomllib
from collections import Counter
from contextlib import closing
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
CORPUS = PACKAGE / "corpus"
INDEX = PACKAGE.parent / ".reference-runtime" / "vectors.sqlite3"
EMBEDDING_VERSION = "hash-word-char-v1"


def embed(text: str) -> dict[str, float]:
    """Normalized sparse lexical embedding with word and subword features."""
    vector: Counter[str] = Counter()
    for word in re.findall(r"[a-zа-я0-9]+", text.lower().replace("ё", "е")):
        if len(word) < 3:
            continue
        features = [(word, 2)] + [(word[i:i + 3], 1) for i in range(len(word) - 2)]
        for feature, weight in features:
            bucket = int.from_bytes(hashlib.blake2s(feature.encode(), digest_size=4).digest())
            vector[str(bucket % 4096)] += weight if bucket & 4096 else -weight
    norm = math.sqrt(sum(x * x for x in vector.values())) or 1
    return {key: value / norm for key, value in vector.items() if value}


def chunk_documents(folder: Path) -> list[dict]:
    chunks = []
    for path in sorted(folder.glob("*.md")):
        _, header, body = path.read_text(encoding="utf-8").split("---", 2)
        metadata = tomllib.loads(header)
        for section in re.split(r"^## ", body, flags=re.MULTILINE)[1:]:
            title, _, passage = section.partition("\n")
            fragment_id, topic, keywords = (part.strip() for part in title.split("|"))
            chunks.append({
                "id": fragment_id, "topic": topic, "keywords": keywords,
                "text": passage.strip(), "superseded": False, **metadata,
            })
    if not chunks or len({chunk["id"] for chunk in chunks}) != len(chunks):
        raise ValueError("Corpus must have nonempty, unique fragments")
    return chunks


def fingerprint(folder: Path) -> str:
    digest = hashlib.sha256(EMBEDDING_VERSION.encode())
    for path in sorted(folder.glob("*.md")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def build_index(path: Path = INDEX, folder: Path = CORPUS) -> int:
    chunks = chunk_documents(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS fragments (id TEXT PRIMARY KEY, payload TEXT, vector TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS build (revision TEXT)")
        db.execute("DELETE FROM fragments")
        db.execute("DELETE FROM build")
        db.executemany("INSERT INTO fragments VALUES (?, ?, ?)", [
            (c["id"], json.dumps(c, ensure_ascii=False), json.dumps(embed(c["keywords"] + " " + c["text"])))
            for c in chunks
        ])
        db.execute("INSERT INTO build VALUES (?)", (fingerprint(folder),))
    return len(chunks)


def ensure_index(path: Path = INDEX, folder: Path = CORPUS) -> None:
    if path.exists():
        try:
            with closing(sqlite3.connect(path)) as db:
                if db.execute("SELECT revision FROM build").fetchone() == (fingerprint(folder),):
                    return
        except sqlite3.OperationalError:
            pass
    build_index(path, folder)


def search(query: str, threshold: float, top_k: int, path: Path = INDEX) -> list[dict]:
    query_vector = embed(query)

    def cosine(vector: str) -> float:
        return sum(query_vector.get(key, 0) * value for key, value in json.loads(vector).items())

    with closing(sqlite3.connect(path)) as db:
        db.create_function("cosine", 1, cosine, deterministic=True)
        rows = db.execute(
            "SELECT payload, cosine(vector) AS similarity FROM fragments "
            "WHERE similarity >= ? ORDER BY similarity DESC, id LIMIT ?",
            (threshold, top_k),
        ).fetchall()
    return [dict(json.loads(payload), score=score, origin="RAG") for payload, score in rows]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["build_index", "search"])
    parser.add_argument("query", nargs="?", default="")
    parser.add_argument("--threshold", type=float, default=0.15)
    parser.add_argument("--top-k", type=int, default=5)
    options = parser.parse_args()
    if options.command == "build_index":
        print(f"Фрагментов в индексе: {build_index()}")
    else:
        ensure_index()
        print(json.dumps(search(options.query, options.threshold, options.top_k), ensure_ascii=False, indent=2))

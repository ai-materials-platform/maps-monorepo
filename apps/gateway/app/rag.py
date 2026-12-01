"""RAG: 문서 조각 나누기, 색인 저장·불러오기, 코사인 유사도 검색. 규모가 작아 메모리에서 numpy로 충분하다.

색인은 조각마다 원본 문서(doc, docs 폴더 기준 경로)·문서 내용 해시(doc_hash)·색인 시각(indexed_at)을 기록한다.
update()는 해시가 같은 문서의 벡터를 재사용하고 바뀐·새 문서만 임베딩한다.
"""
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

REQUIRED_META = ("title", "source", "license")
SKIP_FILES = {"SOURCES.md"}


@dataclass(frozen=True)
class Chunk:
    text: str
    source: str
    title: str
    doc: str = ""          # 예전 형식 색인(해시 없음)을 읽을 수 있게 기본값을 둔다
    doc_hash: str = ""
    indexed_at: str = ""


def parse_doc(text: str, path: str) -> tuple[dict, str]:
    """맨 앞 '---' 블록의 key: value 머리와 본문. title/source/license가 다 있어야 한다."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---" or "---" not in (l.strip() for l in lines[1:]):
        raise ValueError(f"{path}: 문서 머리(---)가 없습니다")
    end = next(i for i, l in enumerate(lines[1:], 1) if l.strip() == "---")
    meta = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.strip()
    missing = [k for k in REQUIRED_META if not meta.get(k)]
    if missing:
        raise ValueError(f"{path}: 문서 머리에 {', '.join(missing)} 가 없습니다")
    return {k: meta[k] for k in REQUIRED_META}, "\n".join(lines[end + 1:]).strip()


def chunk_text(body: str, size: int = 500, overlap: int = 100) -> list[str]:
    """문단 경계를 우선해 (size - overlap)자 이하 조각으로 묶고, 앞 조각 끝 overlap자를 다음 조각 앞에 붙인다."""
    step = size - overlap
    paras = [p.strip() for p in body.split("\n\n") if p.strip()]
    slices = [p[i:i + step] for p in paras for i in range(0, len(p), step)]
    pieces: list[str] = []
    for s in slices:
        if pieces and len(pieces[-1]) + 2 + len(s) <= step:
            pieces[-1] += "\n\n" + s
        else:
            pieces.append(s)
    return [p if i == 0 else pieces[i - 1][-overlap:] + p for i, p in enumerate(pieces)]


class Index:
    def __init__(self, vectors, chunks: list[Chunk]):
        v = np.asarray(vectors, dtype=np.float32)
        norms = np.linalg.norm(v, axis=1, keepdims=True) if v.size else np.ones((0, 1), np.float32)
        self.vectors = v / np.where(norms == 0, 1, norms)
        self.chunks = list(chunks)

    @classmethod
    def empty(cls) -> "Index":
        return cls(np.zeros((0, 0), np.float32), [])

    def search(self, qvec, k: int, min_score: float) -> list[Chunk]:
        if not self.chunks:
            return []
        q = np.asarray(qvec, dtype=np.float32)
        q = q / (np.linalg.norm(q) or 1)
        scores = self.vectors @ q
        order = np.argsort(-scores)[:k]
        return [self.chunks[i] for i in order if scores[i] >= min_score]

    def save(self, directory: Path) -> None:
        directory = Path(directory)
        np.savez(directory / "index.npz", vectors=self.vectors)
        (directory / "chunks.json").write_text(
            json.dumps([asdict(c) for c in self.chunks], ensure_ascii=False, indent=0), encoding="utf-8")

    @classmethod
    def load(cls, directory: Path) -> "Index":
        directory = Path(directory)
        vectors = np.load(directory / "index.npz")["vectors"]
        chunks = [Chunk(**c) for c in json.loads((directory / "chunks.json").read_text(encoding="utf-8"))]
        return cls(vectors, chunks)


def doc_hashes(docs_dir: Path) -> dict[str, str]:
    """docs 폴더의 문서(docs 기준 경로) → 파일 내용 sha256."""
    docs_dir = Path(docs_dir)
    return {p.relative_to(docs_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(docs_dir.rglob("*.md")) if p.name not in SKIP_FILES}


def diff(docs_dir: Path, index: Index) -> dict[str, list[str]]:
    """임베딩 없이 docs와 색인의 문서 해시만 비교한다. 해시 없는 예전 색인의 문서는 모두 '변경'으로 본다."""
    current = doc_hashes(docs_dir)
    indexed = {c.doc: c.doc_hash for c in index.chunks if c.doc_hash}
    legacy = any(not c.doc_hash for c in index.chunks)
    return {
        "added": [d for d in current if d not in indexed and not legacy],
        "changed": [d for d in current if (d in indexed and indexed[d] != current[d]) or (d not in indexed and legacy)],
        "removed": [d for d in indexed if d not in current],
        "reused": [d for d in current if indexed.get(d) == current[d]],
    }


def update(docs_dir: Path, embed: Callable[[list[str]], list[list[float]]], previous: Index, size: int = 500,
           overlap: int = 100, batch: int = 32) -> tuple[Index, dict[str, int]]:
    """previous 색인에서 해시가 같은 문서의 조각·벡터는 그대로 두고, 바뀐·새 문서만 임베딩한다. 삭제된 문서의 조각은 뺀다.

    shortcut: 임베딩 모델을 바꿔도 해시가 같으면 옛 벡터를 재사용한다 — 모델을 바꿀 땐 rag/index.npz를 지우고 다시 만든다.
    """
    docs_dir = Path(docs_dir)
    d = diff(docs_dir, previous)
    hashes = doc_hashes(docs_dir)
    kept = {doc: [] for doc in d["reused"]}
    for chunk, vec in zip(previous.chunks, previous.vectors):
        if chunk.doc in kept and chunk.doc_hash:
            kept[chunk.doc].append((chunk, vec))
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows: list[tuple[Chunk, object]] = []                         # (조각, 벡터 또는 None = 새로 임베딩)
    for doc, h in hashes.items():
        if doc in kept:
            rows += kept[doc]
            continue
        meta, body = parse_doc((docs_dir / doc).read_text(encoding="utf-8"), str(docs_dir / doc))
        rows += [(Chunk(t, meta["source"], meta["title"], doc, h, stamp), None) for t in chunk_text(body, size, overlap)]
    todo = [i for i, (_, v) in enumerate(rows) if v is None]
    fresh: list[list[float]] = []
    for i in range(0, len(todo), batch):
        fresh += embed([rows[j][0].text for j in todo[i:i + batch]])
    for j, vec in zip(todo, fresh):
        rows[j] = (rows[j][0], vec)
    vectors = [np.asarray(v, dtype=np.float32) for _, v in rows]
    if len({v.shape for v in vectors}) > 1:
        raise ValueError("새 임베딩과 기존 색인의 차원이 다릅니다. 임베딩 모델을 바꿨다면 rag/index.npz를 지우고 다시 만드세요.")
    index = Index(np.stack(vectors) if vectors else np.zeros((0, 0), np.float32), [c for c, _ in rows])
    return index, {k: len(v) for k, v in d.items()}


def build(docs_dir: Path, embed: Callable[[list[str]], list[list[float]]], size: int = 500,
          overlap: int = 100, batch: int = 32) -> Index:
    """docs 전체를 새로 색인한다."""
    return update(docs_dir, embed, Index.empty(), size, overlap, batch)[0]

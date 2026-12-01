"""RAG 지식 최신성: 바뀐 문서만 다시 색인, 삭제 반영, --check, 예전 형식 색인 호환."""
import json

import numpy as np

from app.rag import Index, diff, update
from rag.build_index import main as build_index_main


def doc(title: str, body: str) -> str:
    return f"---\ntitle: {title}\nsource: test/{title}.md\nlicense: team\n---\n{body}"


def write_docs(d, **docs):
    d.mkdir(exist_ok=True)
    for name, text in docs.items():
        (d / f"{name}.md").write_text(text, encoding="utf-8")


class RecordingEmbed:
    def __init__(self):
        self.texts = []

    def __call__(self, texts):
        self.texts += texts
        return [[1.0, float(len(t))] for t in texts]


def test_only_changed_doc_is_reembedded(tmp_path):
    docs = tmp_path / "docs"
    write_docs(docs, a=doc("a", "가 문서 본문"), b=doc("b", "나 문서 본문"))
    first = RecordingEmbed()
    idx, stats = update(docs, first, Index.empty())
    assert stats == {"added": 2, "changed": 0, "removed": 0, "reused": 0}
    assert sorted(first.texts) == ["가 문서 본문", "나 문서 본문"]
    assert all(c.doc_hash and c.indexed_at for c in idx.chunks)

    write_docs(docs, b=doc("b", "나 문서 고친 본문"))
    second = RecordingEmbed()
    idx2, stats2 = update(docs, second, idx)
    assert second.texts == ["나 문서 고친 본문"]                       # 고친 문서만 임베딩
    assert stats2 == {"added": 0, "changed": 1, "removed": 0, "reused": 1}
    a_old = next(c for c in idx.chunks if c.doc == "a.md")
    a_new = next(c for c in idx2.chunks if c.doc == "a.md")
    assert a_new == a_old                                              # 재사용 조각은 색인 시각까지 그대로
    assert idx2.search([1.0, float(len("가 문서 본문"))], k=1, min_score=0.99)[0].text == "가 문서 본문"


def test_deleted_doc_chunks_are_removed(tmp_path):
    docs = tmp_path / "docs"
    write_docs(docs, a=doc("a", "가"), b=doc("b", "나"))
    idx, _ = update(docs, RecordingEmbed(), Index.empty())
    (docs / "b.md").unlink()
    embed = RecordingEmbed()
    idx2, stats = update(docs, embed, idx)
    assert stats == {"added": 0, "changed": 0, "removed": 1, "reused": 1}
    assert [c.doc for c in idx2.chunks] == ["a.md"] and embed.texts == []
    assert idx2.vectors.shape[0] == len(idx2.chunks)


def test_check_returns_0_when_fresh_and_1_when_stale(tmp_path, capsys):
    rag_dir = tmp_path
    docs = rag_dir / "docs"
    write_docs(docs, a=doc("a", "가"))
    idx, _ = update(docs, RecordingEmbed(), Index.empty())
    idx.save(rag_dir)
    assert build_index_main(["--check"], rag_dir=rag_dir) == 0
    write_docs(docs, a=doc("a", "가 고침"), c=doc("c", "다"))
    assert build_index_main(["--check"], rag_dir=rag_dir) == 1
    out = capsys.readouterr().out
    assert "변경 a.md" in out and "추가 c.md" in out


def test_old_format_index_loads_and_is_treated_as_changed(tmp_path):
    # 예전 chunks.json: 문서 해시·색인 시각이 없다
    np.savez(tmp_path / "index.npz", vectors=np.array([[1.0, 0.0]], dtype=np.float32))
    (tmp_path / "chunks.json").write_text(json.dumps([{"text": "옛 조각", "source": "s", "title": "t"}], ensure_ascii=False), encoding="utf-8")
    old = Index.load(tmp_path)
    assert old.chunks[0].text == "옛 조각" and old.chunks[0].doc_hash == ""
    assert old.search([1.0, 0.0], k=1, min_score=0.9)[0].text == "옛 조각"   # 검색은 그대로

    docs = tmp_path / "docs"
    write_docs(docs, a=doc("a", "가"))
    assert diff(docs, old)["changed"] == ["a.md"]
    embed = RecordingEmbed()
    idx, stats = update(docs, embed, old)
    assert stats == {"added": 0, "changed": 1, "removed": 0, "reused": 0}
    assert [c.text for c in idx.chunks] == ["가"]                       # 해시 없는 옛 조각은 버리고 새로 색인

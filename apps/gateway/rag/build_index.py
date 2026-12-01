"""rag/docs/**/*.md → rag/index.npz + rag/chunks.json (임베딩 모델 호출, 비용 몇 센트).

기존 색인이 있으면 내용이 바뀐 문서와 새 문서만 임베딩하고, 그대로인 문서는 벡터를 재사용하고, 삭제된 문서의 조각은 뺀다.

실행: cd apps/gateway && python rag/build_index.py
      python rag/build_index.py --check   # 임베딩 없이 색인이 최신인지만 확인. 최신이 아니면 바뀐 문서를 출력하고 종료 코드 1
필요한 환경변수(--check 제외): UPSTREAM_BASE_URL, UPSTREAM_API_KEY, EMBED_MODEL
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.rag import Index, diff, update  # noqa: E402

LABELS = {"added": "추가", "changed": "변경", "removed": "삭제"}


def load_or_empty(rag_dir: Path) -> Index:
    return Index.load(rag_dir) if (rag_dir / "index.npz").exists() and (rag_dir / "chunks.json").exists() else Index.empty()


def main(argv: list[str] | None = None, rag_dir: Path = ROOT / "rag") -> int:
    argv = sys.argv[1:] if argv is None else argv
    previous = load_or_empty(rag_dir)
    if "--check" in argv:
        stale = [(LABELS[k], doc) for k, docs in diff(rag_dir / "docs", previous).items() if k in LABELS for doc in docs]
        for label, doc in stale:
            print(f"{label} {doc}")
        print("색인이 최신이 아닙니다. python rag/build_index.py 로 다시 만드세요." if stale else "ok - 색인이 최신입니다")
        return 1 if stale else 0

    missing = [k for k in ("UPSTREAM_BASE_URL", "UPSTREAM_API_KEY", "EMBED_MODEL") if not os.environ.get(k)]
    if missing:
        print(f"환경변수가 없습니다: {', '.join(missing)}", file=sys.stderr)
        return 2
    from app.upstream import HttpUpstream  # noqa: PLC0415
    up = HttpUpstream(os.environ["UPSTREAM_BASE_URL"], os.environ["UPSTREAM_API_KEY"])
    index, stats = update(rag_dir / "docs", lambda texts: up.embed(os.environ["EMBED_MODEL"], texts), previous)
    index.save(rag_dir)
    print(f"추가 {stats['added']} / 변경 {stats['changed']} / 삭제 {stats['removed']} / 재사용 {stats['reused']}")
    print(f"ok - {len(index.chunks)} chunks from {len({c.doc for c in index.chunks})} docs")
    return 0


if __name__ == "__main__":
    sys.exit(main())

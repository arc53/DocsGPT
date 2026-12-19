"""App code asks a store's capabilities, never its name (M00 S6).

Outside ``docsgpt/vectorstore/``, no code compares ``VECTOR_STORE`` (or any
value) with a store's name: what differs between stores is declared on the
store (``BaseVectorStore.capabilities`` and the store's methods).
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "docsgpt"
STORES = r"(?:faiss|pgvector|qdrant|milvus|elasticsearch|mongodb|oceanbase)"
PATTERNS = [
    re.compile(r"VECTOR_STORE\b[^\n]*?(?:==|!=|\bnot\s+in\b|\bin\b)"),
    re.compile(rf"(?:==|!=)\s*[\"']{STORES}[\"']", re.IGNORECASE),
    re.compile(rf"[\"']{STORES}[\"']\s*(?:==|!=)", re.IGNORECASE),
    re.compile(rf"\bin\s*[\(\[\{{][^\n]*?[\"']{STORES}[\"']", re.IGNORECASE),
]


def _offences():
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        relative = path.relative_to(ROOT)
        if relative.parts[0] == "vectorstore":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            code = line.split("#", 1)[0]
            if any(pattern.search(code) for pattern in PATTERNS):
                found.append(f"docsgpt/{relative}:{number}: {line.strip()}")
    return found


@pytest.mark.unit
def test_no_store_name_comparison_outside_vectorstore():
    assert _offences() == []


@pytest.mark.unit
@pytest.mark.parametrize("line", [
    'if settings.VECTOR_STORE == "faiss":',
    "if settings.VECTOR_STORE != 'pgvector':",
    'restart=settings.VECTOR_STORE == "faiss"',
    'if store_kind != "pgvector":',
    'if store_type not in ("pgvector", "faiss"):',
    'handler = a if store_type == "pgvector" else b',
])
def test_the_scan_catches_a_comparison(line):
    assert any(pattern.search(line) for pattern in PATTERNS)


@pytest.mark.unit
@pytest.mark.parametrize("line", [
    "store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, source_id, key)",
    '"milvus": ("pymilvus",),',
    'logger.info("VECTOR_STORE=%s", settings.VECTOR_STORE)',
])
def test_the_scan_leaves_other_uses_alone(line):
    assert not any(pattern.search(line) for pattern in PATTERNS)

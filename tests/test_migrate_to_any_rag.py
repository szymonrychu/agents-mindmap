import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("migrate", ROOT / "scripts/migrate_to_any_rag.py")
migrate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrate)

FIXTURE = Path(__file__).parent / "fixtures" / "migrate"


@pytest.fixture
def out(tmp_path):
    migrate.transform(FIXTURE, tmp_path)
    return tmp_path


def docs_of(out):
    return {(d["collection"], d["path"]): d for d in migrate._read_jsonl(out / "documents.jsonl")}


def test_node_document_path_body_and_meta(out):
    d = docs_of(out)[("mm-alpha", "research/n-11-caf-child-co.md")]
    assert d["content"] == (
        "# Café: Child & Co!\n\nchild notes\n\n## Growth areas\n\n"
        "- [open] look into x\n- [taken] study y (T-42)\n"
    )
    assert d["meta"] == {
        "map": "m-1",
        "map_kind": "research",
        "map_title": "Research Map",
        "status": "growing",
        "created_by": "session:s1",
        "updated_at": "2026-01-03T00:00:00+00:00",
        "parent": "n-10",
        "t-5": "researched_by",
        "s-9": "informs,cites",
    }
    assert d["internal_meta"] == {"mindmap_node": "n-11"}


def test_map_description_and_map_links_make_index(out):
    docs = docs_of(out)
    idx = docs[("mm-alpha", "research/_index.md")]
    assert idx["content"] == "# Research Map\n\nAbout things.\n"
    assert idx["meta"] == {"map": "m-1", "map_kind": "research", "map_title": "Research Map"}
    linked = docs[("mm-beta", "links-only/_index.md")]
    assert linked["meta"]["s-1"] == "informs"
    assert ("mm-beta", "kb/_index.md") not in docs


def test_edges_become_links_across_collections(out):
    links = migrate._read_jsonl(out / "links.jsonl")
    assert links == [
        {
            "from": {"collection": "mm-alpha", "path": "research/n-11-caf-child-co.md"},
            "to": {"collection": "mm-alpha", "path": "research/n-10-root-topic.md"},
            "relation": "builds_on",
        },
        {
            "from": {"collection": "mm-alpha", "path": "research/n-11-caf-child-co.md"},
            "to": {"collection": "mm-beta", "path": "kb/n-20-beta-node.md"},
            "relation": "see_also",
        },
    ]


TOKEN = "s3cr3t-token-value"


class FakeRag:
    def __init__(self, existing=()):
        self.existing = set(existing)
        self.calls = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == f"Bearer {TOKEN}"
        assert req.headers["x-any-rag-tenant"] == "agents"
        self.calls.append((req.method, req.url.path, req.content))
        if req.method == "GET" and req.url.path == "/api/v1/collections":
            return httpx.Response(200, json=[{"name": n} for n in self.existing])
        if req.method == "POST" and req.url.path == "/api/v1/collections":
            return httpx.Response(201, json={})
        if req.url.path.endswith("/documents"):
            n = len(re.findall(rb'name="file"', req.content))
            return httpx.Response(202, json={"job_ids": [f"j{len(self.calls)}-{n}"]})
        if req.url.path.startswith("/api/v1/jobs/"):
            return httpx.Response(200, json={"status": "done"})
        return httpx.Response(204)

    def client(self):
        return httpx.Client(
            base_url="https://rag.test",
            transport=httpx.MockTransport(self),
            headers={"Authorization": f"Bearer {TOKEN}", "X-Any-Rag-Tenant": "agents"},
        )


def test_ingest_creates_only_missing_collections_and_links_last(out, capsys):
    rag = FakeRag(existing=["mm-alpha"])
    assert migrate.ingest(out, rag.client(), poll_s=0) == 0
    posts = [(m, p) for m, p, _ in rag.calls if m == "POST"]
    created = [c for m, p, c in rag.calls if (m, p) == ("POST", "/api/v1/collections")]
    assert [json.loads(c) for c in created] == [{"name": "mm-beta", "embedder": "qwen3"}]
    assert posts[-2:] == [("POST", "/api/v1/links")] * 2
    assert all(p != "/api/v1/links" for _, p in posts[:-2])
    body = next(c for m, p, c in rag.calls if p == "/api/v1/collections/mm-alpha/documents")
    assert b'filename="research/n-11-caf-child-co.md"' in body
    assert b'name="meta"\r\n\r\nparent=n-10' in body
    assert TOKEN not in capsys.readouterr().out


def test_ingest_splits_batches_at_the_size_cap(out):
    rag = FakeRag(existing=["mm-alpha", "mm-beta"])
    migrate.ingest(out, rag.client(), max_batch=1500, poll_s=0)
    doc_posts = [c for m, p, c in rag.calls if p == "/api/v1/collections/mm-alpha/documents"]
    assert len(doc_posts) == 3
    assert all(len(c) < 1500 for c in doc_posts)


def test_ingest_reports_failed_job_and_skips_links(out, capsys):
    rag = FakeRag(existing=["mm-alpha", "mm-beta"])
    base = rag.__call__

    def failing(req):
        if req.url.path.startswith("/api/v1/jobs/"):
            return httpx.Response(200, json={"status": "dead", "last_error": "boom"})
        return base(req)

    client = httpx.Client(
        base_url="https://rag.test",
        transport=httpx.MockTransport(failing),
        headers={"Authorization": f"Bearer {TOKEN}", "X-Any-Rag-Tenant": "agents"},
    )
    assert migrate.ingest(out, client, poll_s=0) == 1
    assert "dead: boom" in capsys.readouterr().err
    assert all(p != "/api/v1/links" for _, p, _ in rag.calls)


def test_counts(out):
    assert migrate.counts(out) == {"mm-alpha": 3, "mm-beta": 2, "links": 2}

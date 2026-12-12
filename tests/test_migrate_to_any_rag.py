import importlib.util
import json
import re
import shutil
import subprocess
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
        "ref.s-9": "informs,cites",
        "ref.t-5": "researched_by",
    }
    assert d["internal_meta"] == {"mindmap_node": "n-11"}


def test_map_description_and_map_links_make_index(out):
    docs = docs_of(out)
    idx = docs[("mm-alpha", "research/_index.md")]
    assert idx["content"] == "# Research Map\n\nAbout things.\n"
    assert idx["meta"] == {"map": "m-1", "map_kind": "research", "map_title": "Research Map"}
    linked = docs[("mm-beta", "links-only/_index.md")]
    assert linked["meta"]["ref.s-1"] == "informs"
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
    err = capsys.readouterr().err
    assert "boom" not in err
    assert re.search(r"job \S+ dead$", err.splitlines()[0])
    assert all(p != "/api/v1/links" for _, p, _ in rag.calls)


def test_counts(out):
    assert migrate.counts(out) == {"mm-alpha": 3, "mm-beta": 2, "links": 2}


@pytest.mark.parametrize(
    ("case", "dropped"),
    [("keys", 12), ("value", 1)],
)
def test_meta_caps_drop_keys_and_report_per_path(tmp_path, capsys, case, dropped):
    src = tmp_path / "src"
    shutil.copytree(FIXTURE, src)
    if case == "keys":
        extra = [
            {"id": 100 + i, "map_id": 1, "node_id": 10, "ref_key": f"k{i:02d}", "relation": "r"}
            for i in range(70)
        ]
    else:
        extra = [{"id": 100, "map_id": 1, "node_id": 10, "ref_key": "big", "relation": "x" * 3000}]
    links = json.loads((src / "links.json").read_text()) + extra
    (src / "links.json").write_text(json.dumps(links))
    out = tmp_path / "out"
    migrate.transform(src, out)
    d = docs_of(out)[("mm-alpha", "research/n-10-root-topic.md")]
    assert len(d["meta"]) <= 64
    assert all(len(v.encode()) <= 2048 for v in d["meta"].values())
    assert list(d["meta"])[:6] == [
        "map",
        "map_kind",
        "map_title",
        "status",
        "created_by",
        "updated_at",
    ]
    err = capsys.readouterr().err
    assert f"research/n-10-root-topic.md: dropped {dropped} meta keys" in err
    assert "xxxx" not in err


def test_ingest_skips_link_when_either_end_is_filtered(out):
    rag = FakeRag(existing=["mm-alpha", "mm-beta"])
    migrate.ingest(out, rag.client(), prefix="mm-alpha", poll_s=0)
    posts = [p for m, p, _ in rag.calls if m == "POST" and p == "/api/v1/links"]
    assert len(posts) == 1


def test_ingest_link_accepts_only_204(out):
    rag = FakeRag(existing=["mm-alpha", "mm-beta"])

    def odd(req):
        if req.url.path == "/api/v1/links":
            return httpx.Response(201, json={})
        return rag(req)

    client = httpx.Client(
        base_url="https://rag.test",
        transport=httpx.MockTransport(odd),
        headers={"Authorization": f"Bearer {TOKEN}", "X-Any-Rag-Tenant": "agents"},
    )
    with pytest.raises(SystemExit):
        migrate.ingest(out, client, poll_s=0)


def test_stuck_job_times_out_and_other_jobs_are_still_polled(out, capsys):
    rag = FakeRag(existing=["mm-alpha", "mm-beta"])
    polled: list[str] = []

    def stuck_first(req):
        if req.url.path.startswith("/api/v1/jobs/"):
            jid = req.url.path.rsplit("/", 1)[1]
            polled.append(jid)
            return httpx.Response(200, json={"status": "done" if jid != stuck[0] else "running"})
        resp = rag(req)
        if req.url.path.endswith("/documents") and not stuck:
            stuck.append(resp.json()["job_ids"][0])
        return resp

    stuck: list[str] = []
    client = httpx.Client(
        base_url="https://rag.test",
        transport=httpx.MockTransport(stuck_first),
        headers={"Authorization": f"Bearer {TOKEN}", "X-Any-Rag-Tenant": "agents"},
    )
    assert migrate.ingest(out, client, max_batch=1500, poll_s=0.001, job_timeout_s=0.05) == 1
    err = capsys.readouterr().err
    assert f"job {stuck[0]} timed out" in err
    assert len(set(polled)) >= 3
    assert any(j != stuck[0] for j in polled)
    assert all(m != "POST" or p != "/api/v1/links" for m, p, _ in rag.calls)


def test_dry_run_needs_no_token_and_prints_none(out, monkeypatch, capsys):
    monkeypatch.setenv("ANY_RAG_TOKEN", TOKEN)
    args = ["ingest", "--in", str(out), "--url", "https://rag.test", "--tenant", "agents"]
    assert migrate.main([*args, "--dry-run"]) == 0
    monkeypatch.delenv("ANY_RAG_TOKEN")
    assert migrate.main([*args, "--dry-run"]) == 0
    cap = capsys.readouterr()
    assert TOKEN not in cap.out + cap.err


def test_export_runs_through_psql_prefix_only(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(migrate.subprocess, "run", fake_run)
    assert (
        migrate.main(["export", "--psql", "kubectl exec p -- psql -U u", "--out", str(tmp_path)])
        == 0
    )
    assert calls and all(c[:6] == ["kubectl", "exec", "p", "--", "psql", "-U"] for c in calls)
    with pytest.raises(SystemExit):
        migrate.main(["export", "--dsn-env", "X", "--out", str(tmp_path)])

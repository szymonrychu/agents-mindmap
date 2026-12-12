"""Migrate agents-mindmap data into any-rag (S-369).

Subcommands: export (read-only SELECTs from Postgres), transform (JSON tables to markdown
documents and links), ingest (push to any-rag), counts (verification). Directions are exported
only; they are not transformed or ingested.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path

import httpx

MAX_BATCH_BYTES = 20 * 1024 * 1024
META_KEY_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
META_MAX_KEYS = 64
META_MAX_VALUE = 2048
DEFAULT_JOB_TIMEOUT_S = 600.0

TABLE_QUERIES = {
    "maps": "SELECT id, project, slug, kind, title, description, status, created_by, updated_at "
    "FROM maps ORDER BY id",
    "nodes": "SELECT id, map_id, project, parent_id, topic, notes, status, created_by, "
    "updated_at FROM nodes ORDER BY id",
    "growth_areas": "SELECT id, node_id, text, status, task_key, position FROM growth_areas "
    "ORDER BY node_id, position, id",
    "edges": "SELECT id, src_node_id, dst_node_id, kind FROM edges ORDER BY id",
    "links": "SELECT id, map_id, node_id, ref_key, relation FROM links ORDER BY id",
    "directions": "SELECT id, map_id, node_id, text, origin, status, resolution, created_by, "
    "created_at FROM directions ORDER BY id",
}


# ---------------------------------------------------------------- export


def export_tables(psql: list[str], out: Path) -> dict[str, int]:
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    for name, query in TABLE_QUERIES.items():
        sql = f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({query}) t"
        proc = subprocess.run(
            [*psql, "-At", "-c", sql], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            raise SystemExit(f"export of {name} failed: psql exit {proc.returncode}")
        rows = json.loads(proc.stdout)
        (out / f"{name}.json").write_text(json.dumps(rows, indent=1))
        counts[name] = len(rows)
    return counts


# ------------------------------------------------------------- transform


def slugify(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower().encode("ascii", "ignore").decode()).strip("-")
    return s[:limit].strip("-")


def _ref_meta(links: list[dict]) -> dict[str, str]:
    """Join relations per lowercased ref key; keys are `ref.<key>`, sorted for stable order."""
    refs: dict[str, list[str]] = {}
    for link in links:
        key = f"ref.{link['ref_key'].lower()}"
        rels = refs.setdefault(key, [])
        if link["relation"] not in rels:
            rels.append(link["relation"])
    return {k: ",".join(v) for k, v in sorted(refs.items())}


def _limit_meta(meta: dict[str, str], path: str) -> dict[str, str]:
    """Enforce key syntax, value size and key count; report drops (never values) on stderr."""
    kept: dict[str, str] = {}
    dropped = 0
    for k, v in meta.items():
        if (
            len(kept) >= META_MAX_KEYS
            or not META_KEY_RE.match(k)
            or len(v.encode()) > META_MAX_VALUE
        ):
            dropped += 1
        else:
            kept[k] = v
    if dropped:
        print(f"{path}: dropped {dropped} meta keys", file=sys.stderr)
    return kept


def _node_body(node: dict, areas: list[dict]) -> str:
    parts = [f"# {node['topic']}", "", node["notes"]]
    if areas:
        lines = [
            f"- [{a['status']}] {a['text']}" + (f" ({a['task_key']})" if a.get("task_key") else "")
            for a in areas
        ]
        parts += ["", "## Growth areas", "", *lines]
    return "\n".join(parts).rstrip() + "\n"


def _load(src: Path, name: str) -> list[dict]:
    return json.loads((src / f"{name}.json").read_text())


def transform(src: Path, out: Path) -> tuple[int, int]:
    maps = {m["id"]: m for m in _load(src, "maps")}
    nodes = _load(src, "nodes")
    areas: dict[int, list[dict]] = {}
    for a in _load(src, "growth_areas"):
        areas.setdefault(a["node_id"], []).append(a)
    links: dict[int | None, list[dict]] = {}
    map_links: dict[int, list[dict]] = {}
    for link in _load(src, "links"):
        if link["node_id"] is None:
            map_links.setdefault(link["map_id"], []).append(link)
        else:
            links.setdefault(link["node_id"], []).append(link)

    docs = []
    ref_of: dict[int, dict[str, str]] = {}
    for n in nodes:
        m = maps[n["map_id"]]
        coll = f"mm-{n['project']}"
        path = f"{m['slug']}/n-{n['id']}-{slugify(n['topic']) or 'node'}.md"
        ref_of[n["id"]] = {"collection": coll, "path": path}
        meta = {
            "map": f"m-{m['id']}",
            "map_kind": m["kind"],
            "map_title": m["title"],
            "status": n["status"],
            "created_by": n["created_by"],
            "updated_at": n["updated_at"],
        }
        if n["parent_id"] is not None:
            meta["parent"] = f"n-{n['parent_id']}"
        meta.update(_ref_meta(links.get(n["id"], [])))
        docs.append(
            {
                "collection": coll,
                "path": path,
                "content": _node_body(n, areas.get(n["id"], [])),
                "meta": _limit_meta(meta, path),
                "internal_meta": {"mindmap_node": f"n-{n['id']}"},
            }
        )
    for m in maps.values():
        if not m["description"] and m["id"] not in map_links:
            continue
        body = f"# {m['title']}\n\n{m['description']}".rstrip() + "\n"
        meta = {"map": f"m-{m['id']}", "map_kind": m["kind"], "map_title": m["title"]}
        meta.update(_ref_meta(map_links.get(m["id"], [])))
        docs.append(
            {
                "collection": f"mm-{m['project']}",
                "path": f"{m['slug']}/_index.md",
                "content": body,
                "meta": _limit_meta(meta, f"{m['slug']}/_index.md"),
                "internal_meta": {},
            }
        )
    edges = [
        {"from": ref_of[e["src_node_id"]], "to": ref_of[e["dst_node_id"]], "relation": e["kind"]}
        for e in _load(src, "edges")
        if e["src_node_id"] in ref_of and e["dst_node_id"] in ref_of
    ]
    out.mkdir(parents=True, exist_ok=True)
    (out / "documents.jsonl").write_text("".join(json.dumps(d) + "\n" for d in docs))
    (out / "links.jsonl").write_text("".join(json.dumps(e) + "\n" for e in edges))
    return len(docs), len(edges)


# ---------------------------------------------------------------- ingest


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _doc_part(boundary: str, doc: dict) -> bytes:
    def field(name: str, value: str) -> bytes:
        return (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode()

    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="{doc["path"]}"\r\nContent-Type: text/markdown\r\n\r\n'
    ).encode()
    out = head + doc["content"].encode() + b"\r\n"
    for k, v in doc["meta"].items():
        out += field("meta", f"{k}={v}")
    for k, v in doc["internal_meta"].items():
        out += field("internal_meta", f"{k}={v}")
    return out


def batches(docs: list[dict], cap: int) -> list[list[dict]]:
    out: list[list[dict]] = []
    cur: list[dict] = []
    size = 0
    for d in docs:
        n = len(_doc_part("x" * 40, d))
        if cur and size + n > cap:
            out.append(cur)
            cur, size = [], 0
        cur.append(d)
        size += n
    if cur:
        out.append(cur)
    return out


def _check(resp: httpx.Response, what: str, ok: tuple[int, ...]) -> None:
    if resp.status_code not in ok:
        raise SystemExit(f"{what} failed: HTTP {resp.status_code}")


def _wait_jobs(
    client: httpx.Client, job_ids: list[str], poll_s: float, timeout_s: float
) -> list[str]:
    failures = []
    for jid in job_ids:
        deadline = time.monotonic() + timeout_s
        while True:
            resp = client.get(f"/api/v1/jobs/{jid}")
            _check(resp, f"job {jid} status", (200,))
            status = resp.json()["status"]
            if status == "done":
                break
            if status in ("failed", "dead"):
                failures.append(f"job {jid} {status}")
                break
            if time.monotonic() > deadline:
                failures.append(f"job {jid} timed out")
                break
            time.sleep(poll_s)
    return failures


def _ensure_collections(client: httpx.Client, wanted: set[str]) -> None:
    resp = client.get("/api/v1/collections")
    _check(resp, "list collections", (200,))
    existing = {c["name"] for c in resp.json()}
    for c in sorted(wanted - existing):
        resp = client.post("/api/v1/collections", json={"name": c, "embedder": "qwen3"})
        _check(resp, f"create collection {c}", (201, 409))
        print(f"created collection {c}")


def _send_documents(
    client: httpx.Client, by_coll: dict[str, list[dict]], max_batch: int
) -> list[str]:
    job_ids: list[str] = []
    for c, ds in sorted(by_coll.items()):
        for batch in batches(ds, max_batch):
            boundary = secrets.token_hex(16)
            body = b"".join(_doc_part(boundary, d) for d in batch) + f"--{boundary}--\r\n".encode()
            resp = client.post(
                f"/api/v1/collections/{c}/documents",
                content=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            _check(resp, f"ingest into {c}", (202,))
            job_ids += resp.json().get("job_ids", [])
            print(f"{c}: sent {len(batch)} documents")
    return job_ids


def ingest(
    src: Path,
    client: httpx.Client | None,
    prefix: str = "mm-",
    dry_run: bool = False,
    max_batch: int = MAX_BATCH_BYTES,
    poll_s: float = 2.0,
    job_timeout_s: float = DEFAULT_JOB_TIMEOUT_S,
) -> int:
    docs = [d for d in _read_jsonl(src / "documents.jsonl") if d["collection"].startswith(prefix)]
    links = _read_jsonl(src / "links.jsonl")
    by_coll: dict[str, list[dict]] = {}
    for d in docs:
        by_coll.setdefault(d["collection"], []).append(d)
    if dry_run:
        for c, ds in sorted(by_coll.items()):
            print(f"{c}: {len(ds)} documents in {len(batches(ds, max_batch))} batches")
        print(f"links: {len(links)}")
        return 0

    assert client is not None
    _ensure_collections(client, set(by_coll))
    job_ids = _send_documents(client, by_coll, max_batch)
    failures = _wait_jobs(client, job_ids, poll_s, job_timeout_s)
    for f in failures:
        print(f, file=sys.stderr)
    if failures:
        return 1
    sent = 0
    for link in links:
        if not (
            link["from"]["collection"].startswith(prefix)
            and link["to"]["collection"].startswith(prefix)
        ):
            continue
        resp = client.post("/api/v1/links", json=link)
        _check(resp, "create link", (204,))
        sent += 1
    print(f"links: {sent} sent")
    return 0


# ---------------------------------------------------------------- counts


def counts(src: Path) -> dict[str, int]:
    per: dict[str, int] = {}
    for d in _read_jsonl(src / "documents.jsonl"):
        per[d["collection"]] = per.get(d["collection"], 0) + 1
    per["links"] = len(_read_jsonl(src / "links.jsonl"))
    return per


# ------------------------------------------------------------------- cli


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument(
        "--psql",
        required=True,
        help="command prefix that runs psql, e.g. 'kubectl exec ... -- psql'",
    )
    e.add_argument("--out", required=True, type=Path)
    t = sub.add_parser("transform")
    t.add_argument("--in", dest="src", required=True, type=Path)
    t.add_argument("--out", required=True, type=Path)
    i = sub.add_parser("ingest")
    i.add_argument("--in", dest="src", required=True, type=Path)
    i.add_argument("--url", required=True)
    i.add_argument("--tenant", required=True)
    i.add_argument("--token-env", default="ANY_RAG_TOKEN")
    i.add_argument("--collection-prefix", default="mm-")
    i.add_argument("--job-timeout", type=float, default=DEFAULT_JOB_TIMEOUT_S)
    i.add_argument("--dry-run", action="store_true")
    c = sub.add_parser("counts")
    c.add_argument("--in", dest="src", required=True, type=Path)
    a = p.parse_args(argv)

    if a.cmd == "export":
        for name, n in export_tables(shlex.split(a.psql), a.out).items():
            print(f"{name}: {n}")
    elif a.cmd == "transform":
        nd, ne = transform(a.src, a.out)
        print(f"documents: {nd}, links: {ne}")
    elif a.cmd == "counts":
        for k, v in sorted(counts(a.src).items()):
            print(f"{k}: {v}")
    elif a.dry_run:
        return ingest(a.src, None, a.collection_prefix, dry_run=True)
    else:
        token = os.environ.get(a.token_env)
        if not token:
            raise SystemExit(f"env {a.token_env} is not set")
        headers = {"Authorization": f"Bearer {token}", "X-Any-Rag-Tenant": a.tenant}
        with httpx.Client(base_url=a.url, headers=headers, timeout=120) as client:
            return ingest(
                a.src, client, a.collection_prefix, a.dry_run, job_timeout_s=a.job_timeout
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())

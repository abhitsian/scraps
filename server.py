"""
Scraps server — lightweight inbox for parked snippets.

GET  /                     → index.html
GET  /api/items            → list all parked items with metadata
GET  /api/item/<filename>  → full content of one item
POST /api/open/<filename>  → move to coauthor-sessions, hand off to coauthor
POST /api/archive/<filename> → move to archive/
GET  /healthz              → ok
"""
from __future__ import annotations

import json
import os
import re
import shutil
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from flask import Flask, jsonify, request, send_from_directory

ROOT = Path(__file__).parent.resolve()
ITEMS = ROOT / "items"
WORKING = ROOT / "working"
ARCHIVE = ROOT / "archive"
COAUTHOR_SESSIONS = Path.home() / "coauthor-sessions"
COAUTHOR_BASE = "http://localhost:3847"
AUTO_ARCHIVE_DAYS = 30

for d in (ITEMS, WORKING, ARCHIVE, COAUTHOR_SESSIONS):
    d.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, static_folder=str(ROOT), static_url_path="")


def parse_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    match = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.DOTALL)
    if not match:
        return {}, text
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        meta = {}
    return meta, match.group(2)


def read_item(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)
    stat = path.stat()
    created = meta.get("created") or datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
    return {
        "filename": path.name,
        "title": meta.get("title") or path.stem,
        "slug": meta.get("slug") or path.stem,
        "tags": meta.get("tags") or [],
        "created": str(created),
        "source": meta.get("source") or "",
        "status": meta.get("status") or "parked",
        "preview": body.strip()[:280],
        "body": body.strip(),
        "size": stat.st_size,
    }


def auto_archive_stale():
    cutoff = datetime.now(tz=timezone.utc) - timedelta(days=AUTO_ARCHIVE_DAYS)
    for path in ITEMS.glob("*.md"):
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        if mtime < cutoff:
            shutil.move(str(path), ARCHIVE / path.name)


@app.route("/")
def index():
    return send_from_directory(str(ROOT), "index.html")


@app.route("/api/items")
def list_items():
    auto_archive_stale()
    scope = request.args.get("scope", "items")
    folder = {"items": ITEMS, "working": WORKING, "archive": ARCHIVE}.get(scope, ITEMS)
    items = [read_item(p) for p in sorted(folder.glob("*.md"), reverse=True)]
    return jsonify({"scope": scope, "count": len(items), "items": items})


@app.route("/api/item/<filename>")
def get_item(filename):
    for folder in (ITEMS, WORKING, ARCHIVE):
        path = folder / filename
        if path.exists():
            return jsonify(read_item(path))
    return jsonify({"error": "not found"}), 404


def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", (text or "").lower()).strip()
    text = re.sub(r"[\s_-]+", "-", text)
    return text[:50] or "scrap"


@app.route("/api/items/create", methods=["POST"])
def create_item():
    data = request.get_json(force=True, silent=True) or {}
    title = (data.get("title") or "").strip()
    content = (data.get("content") or "").strip()
    tags = data.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    if not content:
        return jsonify({"error": "content required"}), 400
    if not title:
        title = content.splitlines()[0][:80]

    now = datetime.now()
    timestamp = now.strftime("%Y-%m-%d-%H%M")
    iso = now.isoformat(timespec="seconds")
    slug = slugify(title)
    filename = f"{timestamp}-{slug}.md"
    path = ITEMS / filename
    n = 1
    while path.exists():
        n += 1
        filename = f"{timestamp}-{slug}-{n}.md"
        path = ITEMS / filename

    tags_yaml = "[" + ", ".join(tags) + "]" if tags else "[]"
    body = (
        f"---\n"
        f"title: {title}\n"
        f"slug: {slug}\n"
        f"tags: {tags_yaml}\n"
        f"created: {iso}\n"
        f"source: manual entry via scraps UI\n"
        f"status: parked\n"
        f"---\n\n"
        f"{content}\n"
    )
    path.write_text(body, encoding="utf-8")
    return jsonify({"created": filename, "path": str(path)})


@app.route("/api/open/<filename>", methods=["POST"])
def open_in_coauthor(filename):
    src = ITEMS / filename
    if not src.exists():
        return jsonify({"error": "not found in items"}), 404

    dest_dir = COAUTHOR_SESSIONS / "scraps"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    shutil.move(str(src), str(dest))

    # mirror a marker in working/ so the user knows it moved out of inbox
    marker = WORKING / filename
    marker.write_text(
        f"# Moved to coauthor\n\nThis scrap moved to:\n`{dest}`\n\nOpen in coauthor at {COAUTHOR_BASE}.\n",
        encoding="utf-8",
    )

    coauthor_ok = False
    try:
        req = urllib.request.Request(
            f"{COAUTHOR_BASE}/api/add-directory",
            data=json.dumps({"dir": str(dest_dir)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as r:
            coauthor_ok = r.status == 200
    except Exception:
        coauthor_ok = False

    return jsonify({
        "moved_to": str(dest),
        "coauthor_running": coauthor_ok,
        "coauthor_url": COAUTHOR_BASE if coauthor_ok else None,
        "hint": "coauthor not running — start it with `node ~/coauthor/server.js ~/coauthor-sessions/scraps`" if not coauthor_ok else None,
    })


@app.route("/api/item/<filename>/update", methods=["POST"])
def update_item(filename):
    src = None
    for folder in (ITEMS, WORKING, ARCHIVE):
        if (folder / filename).exists():
            src = folder / filename
            break
    if src is None:
        return jsonify({"error": "not found"}), 404

    data = request.get_json(force=True, silent=True) or {}
    new_title = data.get("title")
    new_content = data.get("content")
    new_tags = data.get("tags")
    if isinstance(new_tags, str):
        new_tags = [t.strip() for t in new_tags.split(",") if t.strip()]

    raw = src.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)
    if new_title is not None:
        meta["title"] = new_title.strip() or meta.get("title") or src.stem
    if new_tags is not None:
        meta["tags"] = new_tags
    if new_content is not None:
        body = new_content.strip()
    meta["last_edited"] = datetime.now().isoformat(timespec="seconds")

    meta_lines = ["---"]
    for k in ("title", "slug", "tags", "created", "last_edited", "source", "status"):
        if k in meta and meta[k] is not None:
            v = meta[k]
            if isinstance(v, list):
                v = "[" + ", ".join(str(x) for x in v) + "]"
            meta_lines.append(f"{k}: {v}")
    for k, v in meta.items():
        if k in ("title", "slug", "tags", "created", "last_edited", "source", "status"):
            continue
        meta_lines.append(f"{k}: {v}")
    meta_lines.append("---")
    src.write_text("\n".join(meta_lines) + "\n\n" + body + "\n", encoding="utf-8")
    return jsonify({"updated": filename})


@app.route("/api/archive/<filename>", methods=["POST"])
def archive_item(filename):
    for src_folder in (ITEMS, WORKING):
        src = src_folder / filename
        if src.exists():
            shutil.move(str(src), ARCHIVE / filename)
            return jsonify({"archived": filename})
    return jsonify({"error": "not found"}), 404


@app.route("/api/restore/<filename>", methods=["POST"])
def restore_item(filename):
    src = ARCHIVE / filename
    if not src.exists():
        return jsonify({"error": "not found"}), 404
    shutil.move(str(src), ITEMS / filename)
    return jsonify({"restored": filename})


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 4747))
    app.run(host="127.0.0.1", port=port, debug=False)

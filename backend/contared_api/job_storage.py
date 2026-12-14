"""Optional private Supabase persistence for direct jobs; local files are a cache.

Objects are immutable and content addressed. The small manifest is published last,
so an interrupted upload never publishes a partially uploaded job. This adapter is
intended for one backend process/thread on Render Free, not distributed writers.
"""
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from uuid import UUID

from django.conf import settings
from rest_framework.exceptions import APIException

MAX_FILE = 32 * 1024 * 1024
MAX_TOTAL = 240 * 1024 * 1024
MAX_MANIFEST = 256 * 1024
MAX_FILES = 300


class StorageUnavailable(APIException):
    status_code = 503
    default_code = "private_storage_unavailable"
    default_detail = "No se pudo comprobar el respaldo privado. No se confirmó el guardado; reintentá en un momento."


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def enabled():
    return getattr(settings, "DIRECT_JOB_STORAGE", "local") == "supabase"


def _prefix(country, company, job):
    if country not in ("GT", "SV"):
        raise StorageUnavailable()
    try:
        return f"direct-jobs/v1/{country}/{UUID(str(company))}/{UUID(str(job))}"
    except (ValueError, TypeError, AttributeError):
        raise StorageUnavailable() from None


def _request(method, object_key, *, data=None, missing=False, limit=MAX_FILE):
    base = settings.SUPABASE_URL.rstrip("/")
    key = settings.SUPABASE_SERVICE_ROLE_KEY
    bucket = getattr(settings, "DIRECT_JOB_STORAGE_BUCKET", "contared-documentos")
    parsed = urlsplit(base)
    if not key or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment or not re.fullmatch(r"[a-zA-Z0-9_-]+", bucket):
        raise StorageUnavailable()
    url = base + "/storage/v1/object/" + quote(bucket, safe="") + "/" + quote(object_key, safe="/")
    headers = {"apikey": key, "Authorization": "Bearer " + key}
    if data is not None:
        headers.update({"Content-Type": "application/octet-stream", "x-upsert": "true"})
    try:
        with build_opener(NoRedirect()).open(Request(url, data=data, method=method, headers=headers), timeout=30) as response:
            content = response.read(limit + 1)
            if len(content) > limit:
                raise StorageUnavailable()
            return content
    except HTTPError as exc:
        # Supabase versions may use 400 for a missing object. Never hide missing
        # buckets, denied access or authentication failures behind a local fallback.
        if missing and exc.code in (400, 404):
            try:
                error = json.loads(exc.read(4096))
            except (ValueError, OSError):
                error = {}
            if error.get("code") == "NoSuchKey" or str(error.get("message", "")).casefold() in ("object not found", "the resource was not found"):
                return None
        raise StorageUnavailable() from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise StorageUnavailable() from None


def _parts(job_dir):
    root = Path(settings.DIRECT_RECONCILIATION_STORAGE_DIR).resolve()
    path = Path(job_dir).resolve()
    try:
        parts = path.relative_to(root).parts
        if len(parts) != 4:
            return None
        country, company, owner, job = parts
        UUID(owner)
        return country, company, owner, job, _prefix(country, company, job)
    except (ValueError, TypeError):
        return None


def _valid_name(name):
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name or ":" in name:
        return False
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ("", ".", "..") for part in name.split("/")):
        return False
    return name == "metadata.json" or (path.parts[0] in ("originales", "propuestas_ia") and not name.endswith((".lock", ".tmp")))


def _manifest(raw, prefix, country, company, job):
    try:
        value = json.loads(raw)
        files = value["files"]
        if value["version"] != 1 or value["country"] != country or value["company"] != company or value["job"] != job or not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
            raise ValueError()
        UUID(value["owner"])
        names = set(); total = 0
        for item in files:
            name, digest, size = item["name"], item["sha256"], item["size"]
            if not _valid_name(name) or name in names or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) or type(size) is not int or not 0 <= size <= MAX_FILE:
                raise ValueError()
            total += size; names.add(name)
        if "metadata.json" not in names or total > MAX_TOTAL:
            raise ValueError()
        return value
    except (ValueError, KeyError, TypeError, AttributeError):
        raise StorageUnavailable() from None


def persist(job_dir):
    if not enabled(): return
    parts = _parts(job_dir)
    if not parts: raise StorageUnavailable()
    country, company, owner, job, prefix = parts
    path = Path(job_dir)
    metadata_path = path / "metadata.json"
    if not metadata_path.is_file(): return
    try:
        metadata = json.loads(metadata_path.read_bytes())
        if metadata.get("empresa_id") != company or metadata.get("pais_codigo") != country or metadata.get("id") != job:
            raise StorageUnavailable()
        old = _request("GET", prefix + "/manifest.json", missing=True, limit=MAX_MANIFEST)
        known = {f["sha256"] for f in _manifest(old, prefix, country, company, job)["files"]} if old else set()
        files = []; total = 0
        for source in sorted(path.rglob("*")):
            if source.is_symlink(): raise StorageUnavailable()
            if not source.is_file(): continue
            name = source.relative_to(path).as_posix()
            if not _valid_name(name): continue
            if source.stat().st_size > MAX_FILE: raise StorageUnavailable()
            data = source.read_bytes(); total += len(data)
            if total > MAX_TOTAL or len(files) >= MAX_FILES: raise StorageUnavailable()
            digest = hashlib.sha256(data).hexdigest()
            files.append({"name": name, "sha256": digest, "size": len(data)})
            if digest not in known:
                _request("POST", prefix + "/objects/" + digest, data=data, limit=4096)
                known.add(digest)
        manifest = {"version": 1, "country": country, "company": company, "owner": owner, "job": job, "files": files}
        data = json.dumps(manifest, ensure_ascii=False).encode()
        if len(data) > MAX_MANIFEST: raise StorageUnavailable()
        _request("POST", prefix + "/manifest.json", data=data, limit=4096)
    except (OSError, ValueError):
        raise StorageUnavailable() from None


def persist_for_file(path):
    if not enabled(): return
    root = Path(settings.DIRECT_RECONCILIATION_STORAGE_DIR).resolve()
    try:
        relative = Path(path).resolve().relative_to(root)
    except ValueError:
        return
    if len(relative.parts) >= 5:
        persist(root.joinpath(*relative.parts[:4]))


def restore(scope, job_id, destination):
    if not enabled(): return False
    prefix = _prefix(scope["country_code"], scope["company_id"], job_id)
    raw = _request("GET", prefix + "/manifest.json", missing=True, limit=MAX_MANIFEST)
    if raw is None: return False
    manifest = _manifest(raw, prefix, scope["country_code"], str(scope["company_id"]), str(job_id))
    destination = Path(destination)
    destination_parts = _parts(destination)
    if not destination_parts or destination_parts[0] != scope["country_code"] or destination_parts[1] != str(scope["company_id"]) or destination_parts[3] != str(job_id):
        raise StorageUnavailable()
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with TemporaryDirectory(prefix="restore-", dir=destination.parent) as staging:
            stage = Path(staging) / "job"; stage.mkdir()
            for item in manifest["files"]:
                data = _request("GET", prefix + "/objects/" + item["sha256"])
                if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
                    raise StorageUnavailable()
                target = stage / item["name"]; target.parent.mkdir(parents=True, exist_ok=True); target.write_bytes(data)
            metadata = json.loads((stage / "metadata.json").read_bytes())
            if metadata.get("id") != str(job_id) or metadata.get("empresa_id") != str(scope["company_id"]) or metadata.get("pais_codigo") != scope["country_code"]:
                raise StorageUnavailable()
            if destination.exists():
                # Never overwrite an existing local job or mix two snapshots.
                return (destination / "metadata.json").is_file()
            stage.replace(destination)
        return True
    except (OSError, ValueError):
        raise StorageUnavailable() from None


def remove(job_dir):
    if not enabled(): return
    parts = _parts(job_dir)
    if not parts: raise StorageUnavailable()
    # Delete the discoverable manifest, so the job cannot be restored. Immutable
    # objects are retained as unreferenced backups for separate retention cleanup.
    raw = _request("GET", parts[-1] + "/manifest.json", missing=True, limit=MAX_MANIFEST)
    if raw is not None:
        _request("DELETE", parts[-1] + "/manifest.json", limit=4096)

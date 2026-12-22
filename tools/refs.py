"""Reference source fetcher, text extractor, lockfile manager, and raw-text search.

Uses Python 3.11+ standard library only, plus optional system `git` and `pdftotext`.
Downloaded artifacts live under `raw/` (gitignored); provenance hashes live in
`sources.lock.toml` (tracked in git).
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import http.client
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _refs_extract import (
    ARCHIVE_EXTENSIONS,
    MAX_REPO_TEXT_BYTES,
    TEXT_REPO_EXTENSIONS,
    USER_AGENT,
    _detect_extension,
    _download_bytes,
    _extract_docs_from_tree,
    _extract_git_texts,
    _extract_local_manual,
    _extract_pdf_to_text,
    _hash_directory,
    _is_garbled_pdf_text,
    _safe_filename,
    html_to_text,
)
from _refs_query import (
    dump_lockfile,
    extract_links_from_raw,
    load_lockfile,
    probe_download_links,
    refs_coverage,
    refs_status,
    save_lockfile,
    search_raw_texts,
    verify_source_urls,
)

__all__ = [
    "ARCHIVE_EXTENSIONS",
    "MAX_REPO_TEXT_BYTES",
    "TEXT_REPO_EXTENSIONS",
    "USER_AGENT",
    "VALID_FETCH_TYPES",
    "_extract_local_manual",
    "_is_garbled_pdf_text",
    "dump_lockfile",
    "extract_links_from_raw",
    "fetch_source",
    "html_to_text",
    "load_lockfile",
    "probe_download_links",
    "refs_coverage",
    "refs_status",
    "save_lockfile",
    "search_raw_texts",
    "verify_source_urls",
]

VALID_FETCH_TYPES = frozenset(
    {
        "git",
        "pdf",
        "html",
        "html-pdf-index",
        "installer-extract",
        "confluence-public",
        "manual-local",
    }
)
MIN_CONFLUENCE_PAGE_CHARS = 60


@dataclass(frozen=True)
class _FetchContext:
    root: Path
    source_id: str
    fetch_type: str
    raw_dir: Path
    text_dir: Path
    now_iso: str
    force: bool
    reextract: bool
    timeout: int


def _cached_result(ctx: _FetchContext, urls: list[str]) -> dict[str, Any] | None:
    if not (ctx.raw_dir.exists() and ctx.text_dir.exists()):
        return None
    digest, text_count, text_bytes = _hash_directory(ctx.text_dir)
    _, raw_count, _ = _hash_directory(ctx.raw_dir)
    if raw_count <= 0 or text_count <= 0:
        return None
    return {
        "fetch_type": ctx.fetch_type,
        "status": "fetched",
        "fetched_at": ctx.now_iso,
        "raw_files": raw_count,
        "text_files": text_count,
        "text_bytes": text_bytes,
        "sha256": digest,
        "urls": urls,
    }


def _fetch_local_entry(
    ctx: _FetchContext,
    local_dir: Path,
    meta: dict[str, Any],
    *,
    empty_status: str,
) -> dict[str, Any]:
    raw_count, text_count = _extract_local_manual(local_dir, ctx.text_dir)
    digest, _, text_bytes = _hash_directory(ctx.text_dir)
    return {
        "fetch_type": ctx.fetch_type,
        "status": "local-present" if raw_count > 0 else empty_status,
        "fetched_at": ctx.now_iso,
        "raw_files": raw_count,
        "text_files": text_count,
        "text_bytes": text_bytes,
        "sha256": digest,
        "urls": [str(meta.get("url", ""))],
    }


def _fetch_git_source(ctx: _FetchContext, repo_url: str) -> dict[str, Any]:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise RuntimeError("git is required to fetch git reference sources")

    valid_repo = False
    if ctx.raw_dir.exists() and (ctx.raw_dir / ".git").exists():
        chk = subprocess.run(  # noqa: S603
            [git_bin, "-C", str(ctx.raw_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        valid_repo = chk.returncode == 0

    if valid_repo:
        if ctx.force:
            subprocess.run(  # noqa: S603
                [git_bin, "-C", str(ctx.raw_dir), "pull", "--ff-only"],
                capture_output=True,
                text=True,
                check=True,
            )
    else:
        if ctx.raw_dir.exists():
            shutil.rmtree(ctx.raw_dir)
        ctx.raw_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(  # noqa: S603
            [
                git_bin,
                "clone",
                "--depth",
                "1",
                "--filter=blob:none",
                "--no-checkout",
                repo_url,
                str(ctx.raw_dir),
            ],
            capture_output=True,
            text=True,
            timeout=max(ctx.timeout * 3, 60),
            check=True,
        )
        subprocess.run(  # noqa: S603
            [
                git_bin,
                "-C",
                str(ctx.raw_dir),
                "sparse-checkout",
                "set",
                "--no-cone",
                "*.md",
                "*.markdown",
                "*.txt",
                "*.rst",
                "*.adoc",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        subprocess.run(  # noqa: S603
            [git_bin, "-C", str(ctx.raw_dir), "checkout"],
            capture_output=True,
            text=True,
            timeout=max(ctx.timeout * 3, 60),
            check=True,
        )

    commit_proc = subprocess.run(  # noqa: S603
        [git_bin, "-C", str(ctx.raw_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    git_commit = commit_proc.stdout.strip()
    text_count = _extract_git_texts(ctx.raw_dir, ctx.text_dir)
    _, raw_count, _ = _hash_directory(ctx.raw_dir)
    digest, _, text_bytes = _hash_directory(ctx.text_dir)
    return {
        "fetch_type": "git",
        "status": "fetched",
        "fetched_at": ctx.now_iso,
        "raw_files": raw_count,
        "text_files": text_count,
        "text_bytes": text_bytes,
        "sha256": digest,
        "git_commit": git_commit,
        "urls": [repo_url],
    }


def _stage_installer_archives(
    ctx: _FetchContext,
    urls: list[str],
    unpack_dir: Path,
) -> tuple[list[str], int]:
    existing_raws = (
        sorted(p for p in ctx.raw_dir.iterdir() if p.is_file()) if ctx.raw_dir.exists() else []
    )
    if ctx.reextract and existing_raws and not ctx.force:
        for fpath in existing_raws:
            shutil.copy2(fpath, unpack_dir / fpath.name)
        return urls, len(existing_raws)

    if ctx.raw_dir.exists():
        shutil.rmtree(ctx.raw_dir)
    ctx.raw_dir.mkdir(parents=True, exist_ok=True)
    fetched_urls: list[str] = []
    for idx, url in enumerate(urls, start=1):
        data, _ = _download_bytes(url, timeout=max(ctx.timeout, 180))
        fetched_urls.append(url)
        detected_ext = _detect_extension(data)
        fname = _safe_filename(url, detected_ext, idx)
        if Path(fname).suffix.lower() not in ARCHIVE_EXTENSIONS and detected_ext:
            fname = f"{Path(fname).stem}_{idx:02d}{detected_ext}"
        elif (ctx.raw_dir / fname).exists():
            fname = f"{Path(fname).stem}_{idx:02d}{Path(fname).suffix}"
        fpath = ctx.raw_dir / fname
        fpath.write_bytes(data)
        shutil.copy2(fpath, unpack_dir / fname)
    return fetched_urls, len(fetched_urls)


def _fetch_installer_source(ctx: _FetchContext, urls: list[str]) -> dict[str, Any]:
    if not ctx.force and not ctx.reextract:
        cached = _cached_result(ctx, urls)
        if cached is not None:
            return cached

    unpack_dir = ctx.root / "raw" / "_unpack" / ctx.source_id
    if unpack_dir.exists():
        shutil.rmtree(unpack_dir)
    unpack_dir.mkdir(parents=True, exist_ok=True)

    try:
        fetched_urls, raw_count = _stage_installer_archives(ctx, urls, unpack_dir)
        text_count = _extract_docs_from_tree(unpack_dir, ctx.text_dir)
    finally:
        if unpack_dir.exists():
            shutil.rmtree(unpack_dir)

    if text_count == 0:
        raise RuntimeError(
            f"{ctx.source_id}: downloaded {raw_count} archive(s), but extracted 0 doc files "
            "(installer format may require `innoextract` or custom unpacker)"
        )
    digest, _, text_bytes = _hash_directory(ctx.text_dir)
    return {
        "fetch_type": "installer-extract",
        "status": "fetched",
        "fetched_at": ctx.now_iso,
        "raw_files": raw_count,
        "text_files": text_count,
        "text_bytes": text_bytes,
        "sha256": digest,
        "urls": fetched_urls,
    }


def _write_confluence_batch(
    payload: dict[str, Any],
    origin: str,
    fallback_url: str,
    text_dir: Path,
) -> tuple[int, str | None]:
    written = 0
    for item in payload.get("results", []):
        pid = str(item.get("id", "")).strip()
        title = str(item.get("title", "")).strip()
        storage = item.get("body", {}).get("storage", {}).get("value", "")
        cleaned = html_to_text(storage)
        if len(cleaned.strip()) < MIN_CONFLUENCE_PAGE_CHARS:
            continue
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", title).strip("_")[:80] or pid
        out_file = text_dir / f"{pid}_{slug}.txt"
        web_ui = item.get("_links", {}).get("webui", "")
        src_link = f"{origin}/wiki{web_ui}" if web_ui else fallback_url
        out_file.write_text(
            f"TITLE: {title}\nSOURCE_URL: {src_link}\n\n{cleaned}",
            encoding="utf-8",
        )
        written += 1

    nxt_rel = payload.get("_links", {}).get("next")
    if not nxt_rel:
        return written, None
    next_url = urllib.parse.urljoin(origin + "/wiki/", nxt_rel.lstrip("/"))
    if "/wiki/rest/" not in next_url and nxt_rel.startswith("/rest/"):
        next_url = f"{origin}/wiki{nxt_rel}"
    return written, next_url


def _fetch_confluence_source(ctx: _FetchContext, urls: list[str]) -> dict[str, Any]:
    if not ctx.force:
        cached = _cached_result(ctx, urls)
        if cached is not None:
            return cached

    if ctx.raw_dir.exists():
        shutil.rmtree(ctx.raw_dir)
    if ctx.text_dir.exists():
        shutil.rmtree(ctx.text_dir)
    ctx.raw_dir.mkdir(parents=True, exist_ok=True)
    ctx.text_dir.mkdir(parents=True, exist_ok=True)

    base_api = urls[0]
    parsed = urllib.parse.urlparse(base_api)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    next_url: str | None = base_api
    raw_count = 0
    text_count = 0
    fetched_urls: list[str] = []
    max_batches = 6  # up to ~300 pages

    for batch_idx in range(1, max_batches + 1):
        if next_url is None:
            break
        data, _ = _download_bytes(next_url, timeout=max(ctx.timeout, 30))
        fetched_urls.append(next_url)
        (ctx.raw_dir / f"batch_{batch_idx:02d}.json").write_bytes(data)
        raw_count += 1
        payload = json.loads(data.decode("utf-8", errors="replace"))
        batch_written, next_url = _write_confluence_batch(payload, origin, next_url, ctx.text_dir)
        text_count += batch_written

    if text_count == 0:
        raise RuntimeError(f"{ctx.source_id}: Confluence API returned 0 readable pages")
    digest, _, text_bytes = _hash_directory(ctx.text_dir)
    return {
        "fetch_type": "confluence-public",
        "status": "fetched",
        "fetched_at": ctx.now_iso,
        "raw_files": raw_count,
        "text_files": text_count,
        "text_bytes": text_bytes,
        "sha256": digest,
        "urls": fetched_urls[:1],
    }


def _fetch_single_web_url(
    ctx: _FetchContext,
    idx: int,
    url: str,
) -> tuple[str | None, int, int, str | None]:
    try:
        data, _ = _download_bytes(url, timeout=ctx.timeout)
        if ctx.fetch_type == "pdf":
            fname = _safe_filename(url, ".pdf", idx)
            if "?" in url:
                q_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", urllib.parse.urlparse(url).query).strip(
                    "_"
                )
                if q_slug:
                    fname = f"{idx:02d}_{q_slug}.pdf"
            pdf_path = ctx.raw_dir / fname
            pdf_path.write_bytes(data)
            txt_path = ctx.text_dir / Path(fname).with_suffix(".txt")
            t_ok = 1 if _extract_pdf_to_text(pdf_path, txt_path) else 0
            return url, 1, t_ok, None
        if ctx.fetch_type == "html-pdf-index":
            page_html = data.decode("utf-8", errors="replace")
            pdf_matches = re.findall(
                r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
                page_html,
                flags=re.IGNORECASE,
            )
            if not pdf_matches:
                return None, 0, 0, f"no PDF link found on {url}"
            pdf_url = urllib.parse.urljoin(url, pdf_matches[0])
            pdf_bytes, _ = _download_bytes(pdf_url, timeout=max(ctx.timeout, 30))
            fname = _safe_filename(pdf_url, ".pdf", idx)
            pdf_path = ctx.raw_dir / fname
            pdf_path.write_bytes(pdf_bytes)
            txt_path = ctx.text_dir / Path(fname).with_suffix(".txt")
            t_ok = 1 if _extract_pdf_to_text(pdf_path, txt_path) else 0
            return pdf_url, 1, t_ok, None
        # html
        fname = _safe_filename(url, ".html", idx)
        if "?" in url:
            q_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", urllib.parse.urlparse(url).query).strip("_")
            if q_slug:
                fname = f"{Path(fname).stem}_{q_slug}.html"
        html_path = ctx.raw_dir / fname
        html_path.write_bytes(data)
        txt_path = ctx.text_dir / Path(fname).with_suffix(".txt")
        txt_path.write_text(
            f"SOURCE_URL: {url}\n\n" + html_to_text(data.decode("utf-8", errors="replace")),
            encoding="utf-8",
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        http.client.HTTPException,
        urllib.error.URLError,
        subprocess.SubprocessError,
    ) as exc:
        return None, 0, 0, f"{url}: {exc}"
    else:
        return url, 1, 1, None


def _fetch_web_source(ctx: _FetchContext, urls: list[str]) -> dict[str, Any]:
    if not ctx.force:
        cached = _cached_result(ctx, urls)
        if cached is not None:
            return cached

    if ctx.raw_dir.exists():
        shutil.rmtree(ctx.raw_dir)
    if ctx.text_dir.exists():
        shutil.rmtree(ctx.text_dir)
    ctx.raw_dir.mkdir(parents=True, exist_ok=True)
    ctx.text_dir.mkdir(parents=True, exist_ok=True)

    raw_count = 0
    text_count = 0
    fetched_urls: list[str] = []
    errors: list[str] = []

    indexed_urls = list(enumerate(urls, start=1))
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(6, max(1, len(indexed_urls)))
    ) as pool:
        results = pool.map(
            lambda item: _fetch_single_web_url(ctx, item[0], item[1]),
            indexed_urls,
        )
        for res_url, r_inc, t_inc, err in results:
            if res_url is not None:
                fetched_urls.append(res_url)
            raw_count += r_inc
            text_count += t_inc
            if err is not None:
                errors.append(err)

    if raw_count == 0:
        raise RuntimeError("; ".join(errors) if errors else "no files downloaded")
    if errors:
        print(
            f"  [WARN] {ctx.source_id}: {len(errors)}/{len(urls)} URL(s) skipped: {errors[0]}",
            file=sys.stderr,
        )

    digest, _, text_bytes = _hash_directory(ctx.text_dir)
    return {
        "fetch_type": ctx.fetch_type,
        "status": "fetched" if not errors else "partial",
        "fetched_at": ctx.now_iso,
        "raw_files": raw_count,
        "text_files": text_count,
        "text_bytes": text_bytes,
        "sha256": digest,
        "urls": fetched_urls,
    }


def fetch_source(  # noqa: PLR0913
    root: Path,
    source_id: str,
    meta: dict[str, Any],
    *,
    force: bool = False,
    reextract: bool = False,
    timeout: int = 30,
) -> dict[str, Any]:
    fetch_type = str(meta.get("fetch_type", "manual-local")).strip()
    if fetch_type not in VALID_FETCH_TYPES:
        raise ValueError(f"{source_id}: unsupported fetch_type '{fetch_type}'")

    ctx = _FetchContext(
        root=root,
        source_id=source_id,
        fetch_type=fetch_type,
        raw_dir=root / "raw" / source_id,
        text_dir=root / "raw" / "_text" / source_id,
        now_iso=dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        force=force,
        reextract=reextract,
        timeout=timeout,
    )
    local_dir = root / "raw" / "local" / source_id

    if fetch_type == "manual-local":
        return _fetch_local_entry(ctx, local_dir, meta, empty_status="manual-local")

    # Allow manual local override for any source if the user dropped files into raw/local/<id>/
    if local_dir.exists() and any(p.is_file() for p in local_dir.rglob("*")):
        return _fetch_local_entry(ctx, local_dir, meta, empty_status="local-present")

    urls = [str(u) for u in meta.get("fetch_urls", [])]
    if not urls and meta.get("url"):
        urls = [str(meta["url"])]
    if not urls:
        raise ValueError(f"{source_id}: no fetch URL configured for fetch_type '{fetch_type}'")

    if fetch_type == "git":
        return _fetch_git_source(ctx, urls[0])
    if fetch_type == "installer-extract":
        return _fetch_installer_source(ctx, urls)
    if fetch_type == "confluence-public":
        return _fetch_confluence_source(ctx, urls)
    return _fetch_web_source(ctx, urls)

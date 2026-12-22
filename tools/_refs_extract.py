"""Low-level reference download, archive unpacking, PDF/OCR, and HTML text extraction."""

from __future__ import annotations

import concurrent.futures
import hashlib
import html.parser
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "engine-calibration-kb/1.0 (+local-reference-fetcher)"
TEXT_REPO_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc"})
ARCHIVE_EXTENSIONS = frozenset({".exe", ".msi", ".zip", ".7z", ".cab", ".chm"})
MAX_REPO_TEXT_BYTES = 2 * 1024 * 1024  # 2 MB per markdown/text file
MAX_NON_PDF_EXTRACT_BYTES = 15 * 1024 * 1024
MIN_TEXT_FILE_BYTES = 10
MIN_PDF_TEXT_BYTES = 100
MIN_HTML_TEXT_CHARS = 80
SCANNED_PDF_MIN_BYTES = 200_000
SCANNED_PDF_MAX_TEXT_BYTES = 500
OCR_HIGH_DPI_MAX_BYTES = 15_000_000
OCR_HIGH_DPI = 220
OCR_STANDARD_DPI = 150
GARBLED_MIN_TEXT_LEN = 2000
GARBLED_MIN_NON_WS = 1000
GARBLED_MAX_PUNCT_RATIO = 0.18
GARBLED_MIN_ALPHA_RATIO = 0.45
GARBLED_MIN_TOKENS = 200
GARBLED_MIN_CLEAN_WORD_RATIO = 0.25
ALLOWED_URL_SCHEMES = frozenset({"http", "https"})


class _HTMLTextExtractor(html.parser.HTMLParser):
    """Strip scripts/styles/nav and convert HTML into clean readable plain text."""

    SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "iframe"})
    BLOCK_TAGS = frozenset(
        {
            "p",
            "div",
            "section",
            "article",
            "main",
            "br",
            "li",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "pre",
            "blockquote",
            "dt",
            "dd",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in self.BLOCK_TAGS:
            self._chunks.append("\n")
            if t in ("h1", "h2", "h3", "h4"):
                self._chunks.append("#" * int(t[1]) + " ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in self.BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        out: list[str] = []
        blank_run = 0
        for ln in lines:
            if not ln:
                blank_run += 1
                if blank_run <= 1:
                    out.append("")
            else:
                blank_run = 0
                out.append(ln)
        return "\n".join(out).strip() + "\n"


def html_to_text(html_content: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(html_content)
    parser.close()
    return parser.get_text()


def _detect_extension(data: bytes, fallback: str = "") -> str:
    head = data[:16]
    signatures = (
        (b"%PDF-", ".pdf"),
        (b"MZ", ".exe"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", ".msi"),
        (b"PK\x03\x04", ".zip"),
        (b"MSCF", ".cab"),
        (b"ITSF", ".chm"),
        (b"7z\xbc\xaf\x27\x1c", ".7z"),
    )
    for prefix, ext in signatures:
        if head.startswith(prefix):
            return ext
    return fallback


def _safe_filename(url: str, fallback_ext: str, idx: int) -> str:
    parsed = urllib.parse.urlparse(url)
    leaf = Path(parsed.path.rstrip("/")).name or f"page_{idx:02d}"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", leaf).strip("_") or f"page_{idx:02d}"
    if fallback_ext and not stem.lower().endswith(fallback_ext.lower()):
        stem = f"{stem}{fallback_ext}"
    return stem


def _hash_directory(directory: Path) -> tuple[str, int, int]:
    """Deterministic SHA-256 over all files in a directory (excluding .git)."""
    if not directory.exists():
        return "", 0, 0
    h = hashlib.sha256()
    file_count = 0
    total_bytes = 0
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        if ".git" in path.parts:
            continue
        rel = path.relative_to(directory).as_posix()
        data = path.read_bytes()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).digest())
        h.update(b"\n")
        file_count += 1
        total_bytes += len(data)
    return h.hexdigest() if file_count > 0 else "", file_count, total_bytes


def _validate_http_url(url: str) -> None:
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        raise ValueError(f"Unsupported URL scheme '{scheme}' for {url}")


def _download_bytes(url: str, timeout: int = 30) -> tuple[bytes, str]:
    _validate_http_url(url)
    curl = shutil.which("curl")
    if curl is not None:
        proc = subprocess.run(  # noqa: S603
            [
                curl,
                "-fsSL",
                "--connect-timeout",
                str(min(timeout, 8)),
                "--max-time",
                str(timeout),
                "-A",
                USER_AGENT,
                url,
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout, ""
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"curl failed ({proc.returncode}) for {url}: {err}")

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        ctype = str(resp.headers.get("Content-Type", ""))
        payload = bytes(resp.read())
        return payload, ctype


def _ocr_pdf_to_text(pdf_path: Path, txt_path: Path, *, dpi: int = OCR_STANDARD_DPI) -> bool:
    pdftoppm = shutil.which("pdftoppm")
    tesseract = shutil.which("tesseract")
    if pdftoppm is None or tesseract is None:
        return False

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        prefix = tmp_dir / "page"
        render = subprocess.run(  # noqa: S603
            [pdftoppm, "-gray", "-r", str(dpi), "-png", str(pdf_path), str(prefix)],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if render.returncode != 0:
            return False
        pages = sorted(tmp_dir.glob("page-*.png"))
        if not pages:
            return False

        ocr_env = dict(os.environ, OMP_THREAD_LIMIT="1")

        def _ocr_page(page_path: Path) -> tuple[str, str]:
            proc = subprocess.run(  # noqa: S603
                [tesseract, str(page_path), "stdout", "--oem", "1", "--psm", "3", "-l", "eng"],
                capture_output=True,
                text=True,
                env=ocr_env,
                timeout=60,
                check=False,
            )
            return page_path.stem, proc.stdout.strip() if proc.returncode == 0 else ""

        workers = min(os.cpu_count() or 4, 8)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_ocr_page, pages))

        chunks = [f"--- {name.upper()} ---\n{text}" for name, text in results if text]
        if not chunks:
            return False
        txt_path.parent.mkdir(parents=True, exist_ok=True)
        txt_path.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
        return True


def _is_garbled_pdf_text(text: str) -> bool:
    """Detect broken ToUnicode PDF font encodings (e.g. scrambled symbols in body pages)."""
    if len(text) < GARBLED_MIN_TEXT_LEN:
        return False
    # Inspect the middle body to skip clean cover/copyright pages
    start = len(text) // 4
    end = (len(text) * 3) // 4
    sample = text[start:end]
    non_ws = [ch for ch in sample if not ch.isspace()]
    if len(non_ws) < GARBLED_MIN_NON_WS:
        return False
    alpha = sum(1 for ch in non_ws if ch.isalpha())
    punct_noise = sum(1 for ch in non_ws if not ch.isalnum() and ch not in ".,-:/()%")
    if punct_noise / len(non_ws) > GARBLED_MAX_PUNCT_RATIO:
        return True
    if alpha / len(non_ws) < GARBLED_MIN_ALPHA_RATIO:
        return True
    # Check ratio of normal >=3-letter alphabetic words vs all whitespace tokens
    tokens = sample.split()
    if len(tokens) > GARBLED_MIN_TOKENS:
        clean_words = sum(
            1
            for tok in tokens
            if re.fullmatch(r"[A-Za-z\u00c0-\u024f\u0400-\u04ff]{3,}[.,;:!?)]?", tok)
        )
        if clean_words / len(tokens) < GARBLED_MIN_CLEAN_WORD_RATIO:
            return True
    return False


def _extract_pdf_to_text(pdf_path: Path, txt_path: Path) -> bool:
    pdftotext = shutil.which("pdftotext")
    if pdftotext is None:
        return False
    txt_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(  # noqa: S603
        [pdftotext, "-layout", str(pdf_path), str(txt_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not txt_path.exists():
        return False

    # Fall back to local OCR for scanned PDFs or broken ToUnicode font maps
    pdf_size = pdf_path.stat().st_size
    needs_ocr = (
        txt_path.stat().st_size < SCANNED_PDF_MAX_TEXT_BYTES and pdf_size > SCANNED_PDF_MIN_BYTES
    )
    if not needs_ocr and pdf_size > SCANNED_PDF_MIN_BYTES:
        extracted = txt_path.read_text(encoding="utf-8", errors="ignore")
        needs_ocr = _is_garbled_pdf_text(extracted)
    if needs_ocr:
        dpi = OCR_HIGH_DPI if pdf_size < OCR_HIGH_DPI_MAX_BYTES else OCR_STANDARD_DPI
        _ocr_pdf_to_text(pdf_path, txt_path, dpi=dpi)
    return True


def _extract_git_texts(raw_dir: Path, text_dir: Path) -> int:
    if text_dir.exists():
        shutil.rmtree(text_dir)
    text_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    for path in sorted(p for p in raw_dir.rglob("*") if p.is_file()):
        if ".git" in path.parts:
            continue
        if path.suffix.lower() not in TEXT_REPO_EXTENSIONS:
            continue
        if path.stat().st_size > MAX_REPO_TEXT_BYTES:
            continue
        rel = path.relative_to(raw_dir)
        dest = text_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        count += 1
    return count


def _run_extractor(cmd: list[str], out_dir: Path, *, timeout: int, require_zero: bool) -> bool:
    proc = subprocess.run(  # noqa: S603
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if require_zero and proc.returncode != 0:
        return False
    return any(out_dir.iterdir())


def _unpack_archive(archive_path: Path, out_dir: Path) -> bool:
    """Unpack EXE/MSI/ZIP/CAB/CHM into out_dir using available system extractors."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = archive_path.suffix.lower()

    if ext == ".exe":
        inno = shutil.which("innoextract")
        if inno is not None and _run_extractor(
            [inno, "-s", "-d", str(out_dir), str(archive_path)],
            out_dir,
            timeout=120,
            require_zero=True,
        ):
            return True

    if ext == ".cab":
        cabex = shutil.which("cabextract")
        if cabex is not None and _run_extractor(
            [cabex, "-q", "-d", str(out_dir), str(archive_path)],
            out_dir,
            timeout=120,
            require_zero=True,
        ):
            return True

    sevenz = shutil.which("7z") or shutil.which("7zz")
    if sevenz is not None and _run_extractor(
        [sevenz, "x", "-y", "-bd", f"-o{out_dir}", str(archive_path)],
        out_dir,
        timeout=180,
        require_zero=False,
    ):
        return True

    if ext == ".zip":
        unzip = shutil.which("unzip")
        if unzip is not None and _run_extractor(
            [unzip, "-qo", str(archive_path), "-d", str(out_dir)],
            out_dir,
            timeout=120,
            require_zero=True,
        ):
            return True

    return False


def _unpack_nested_archives(src_dir: Path, work_root: Path, *, max_depth: int) -> None:
    frontier = [src_dir]
    visited_archives: set[Path] = set()

    for depth in range(max_depth):
        next_frontier: list[Path] = []
        for folder in frontier:
            for item in sorted(p for p in folder.rglob("*") if p.is_file()):
                if "_nested_unpack" in item.parts and depth == 0:
                    continue
                if item.suffix.lower() in ARCHIVE_EXTENSIONS and item not in visited_archives:
                    visited_archives.add(item)
                    dest = work_root / f"d{depth}_{item.stem}"
                    if _unpack_archive(item, dest):
                        next_frontier.append(dest)
        if not next_frontier:
            break
        frontier = next_frontier


def _extract_single_doc(path: Path, rel_str: str, text_dir: Path) -> bool:
    ext = path.suffix.lower()
    file_size = path.stat().st_size
    if file_size > MAX_NON_PDF_EXTRACT_BYTES and ext != ".pdf":
        return False

    extracted = False
    if ext == ".pdf":
        dest = text_dir / Path(rel_str).with_suffix(".txt")
        extracted = _extract_pdf_to_text(path, dest) and dest.stat().st_size > MIN_PDF_TEXT_BYTES
    elif ext in (".html", ".htm"):
        raw_html = path.read_text(encoding="utf-8", errors="replace")
        cleaned = html_to_text(raw_html)
        if len(cleaned.strip()) >= MIN_HTML_TEXT_CHARS:
            dest = text_dir / Path(rel_str).with_suffix(".txt")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(cleaned, encoding="utf-8")
            extracted = True
    elif (
        ext in TEXT_REPO_EXTENSIONS
        and not path.name.lower().startswith(("eula", "license", "notice"))
        and MIN_TEXT_FILE_BYTES <= file_size <= MAX_REPO_TEXT_BYTES
    ):
        dest = text_dir / rel_str
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        extracted = True

    return extracted


def _extract_docs_from_tree(src_dir: Path, text_dir: Path, *, max_depth: int = 3) -> int:
    """Recursively unpack nested CHM/CAB/MSI/ZIP and extract PDF/HTML/MD/TXT docs."""
    work_root = src_dir / "_nested_unpack"
    _unpack_nested_archives(src_dir, work_root, max_depth=max_depth)

    if text_dir.exists():
        shutil.rmtree(text_dir)
    text_dir.mkdir(parents=True, exist_ok=True)

    text_count = 0
    seen_rel: set[str] = set()
    for path in sorted(p for p in src_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(src_dir)
        rel_str = rel.as_posix().replace("_nested_unpack/", "")
        if rel_str in seen_rel:
            continue
        if _extract_single_doc(path, rel_str, text_dir):
            seen_rel.add(rel_str)
            text_count += 1

    if work_root.exists():
        shutil.rmtree(work_root)
    return text_count


def _extract_local_manual(local_dir: Path, text_dir: Path) -> tuple[int, int]:
    if text_dir.exists():
        shutil.rmtree(text_dir)
    if not local_dir.exists():
        return 0, 0
    raw_files = sum(1 for p in local_dir.rglob("*") if p.is_file())
    if raw_files == 0:
        return 0, 0
    # Copy to temp unpack dir so local_dir stays untouched when unpacking EXE/CHM/ZIP
    unpack_tmp = local_dir.parent.parent / "_unpack" / f"local_{local_dir.name}"
    if unpack_tmp.exists():
        shutil.rmtree(unpack_tmp)
    shutil.copytree(local_dir, unpack_tmp)
    try:
        text_files = _extract_docs_from_tree(unpack_tmp, text_dir)
    finally:
        if unpack_tmp.exists():
            shutil.rmtree(unpack_tmp)
    return raw_files, text_files

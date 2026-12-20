"""Media helpers for Shiel.

proxy_image: fetches a remote image for the page (so the page's CSP can stay
             img-src 'self', and the user's IP/cookies never reach image hosts).
             Uses the SSRF-pinned opener from tools.py, accepts only real raster
             images (checked by decoding them), can shrink them for thumbnails,
             and caches the result on disk.
ingest:      turns an uploaded file into something the model can use: images are
             checked and re-encoded, PDFs / Word files / text are converted to text.
"""
import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from xml.etree import ElementTree

from PIL import Image, ImageOps
from pypdf import PdfReader

from shiel.chat import tools

MAX_IMAGE_DOWNLOAD = 12 * 1024 * 1024
MAX_UPLOAD = 25 * 1024 * 1024
MAX_DOCX_XML = 20 * 1024 * 1024  # inflated size of word/document.xml
MAX_DOCX_TOTAL = 200 * 1024 * 1024  # declared inflated size of the whole archive
CACHE_MAX_AGE_S = 7 * 86400
IMAGE_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
MODEL_IMAGE_SIDE = 1536
MAX_PIXELS = 40_000_000           # refuse images that would take hundreds of MB to decode
DOWNLOAD_DEADLINE_S = 20
Image.MAX_IMAGE_PIXELS = MAX_PIXELS

TEXT_EXT = {
    "txt", "md", "markdown", "rst", "csv", "tsv", "json", "jsonl", "yaml", "yml", "toml", "ini", "cfg", "conf",
    "log", "xml", "html", "htm", "css", "scss", "js", "mjs", "cjs", "ts", "tsx", "jsx", "py", "rb", "php", "java",
    "kt", "swift", "go", "rs", "c", "h", "cc", "cpp", "hpp", "m", "mm", "cs", "sh", "bash", "zsh", "fish", "sql",
    "r", "lua", "pl", "dart", "scala", "vue", "svelte", "tex", "bib", "srt", "vtt", "env", "gitignore", "dockerfile",
}


class MediaError(Exception):
    pass


# ---------------------------------------------------------------- image proxy
class ImageProxy:
    def __init__(self, cache_dir):
        self.dir = cache_dir
        os.makedirs(self.dir, mode=0o700, exist_ok=True)

    def get(self, url, width=None):
        """Returns (mime, bytes) for a public image URL, optionally shrunk to `width` px wide."""
        url = (url or "").strip()
        if urllib.parse.urlsplit(url).scheme not in ("http", "https") or len(url) > 4000:
            raise MediaError("not a web image address")
        width = max(64, min(1600, int(width))) if width else None
        key = hashlib.sha256(f"{url}|{width or 0}".encode()).hexdigest()
        path = os.path.join(self.dir, key)
        try:
            with open(path + ".json") as f:
                mime = json.load(f)["mime"]
            with open(path, "rb") as f:
                return mime, f.read()
        except (OSError, ValueError, KeyError):
            pass
        data = self._download(url)
        mime, data = _checked_image(data, width)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        with open(path + ".json", "w") as f:
            json.dump({"mime": mime, "url": url}, f)
        return mime, data

    @staticmethod
    def _download(url):
        req = urllib.request.Request(url, headers={
            "User-Agent": tools.UA, "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8",
            "Referer": f"{urllib.parse.urlsplit(url).scheme}://{urllib.parse.urlsplit(url).netloc}/"})
        deadline = time.monotonic() + DOWNLOAD_DEADLINE_S
        try:
            with tools._OPENER.open(req, timeout=15) as r:
                chunks, size = [], 0
                while size <= MAX_IMAGE_DOWNLOAD:
                    if time.monotonic() > deadline:
                        raise MediaError("image host took too long")
                    chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                data = b"".join(chunks)
        except (tools.ToolError, MediaError) as e:
            raise MediaError(str(e))
        except urllib.error.HTTPError as e:
            raise MediaError(f"image host answered {e.code}")
        except Exception as e:
            raise MediaError(f"could not load image: {type(e).__name__}")
        if len(data) > MAX_IMAGE_DOWNLOAD:
            raise MediaError("image is too large")
        return data

    def prune(self):
        now = time.time()
        for name in os.listdir(self.dir):
            p = os.path.join(self.dir, name)
            try:
                if now - os.path.getmtime(p) > CACHE_MAX_AGE_S:
                    os.remove(p)
            except OSError:
                pass


def _checked_image(data, width=None):
    """Decodes the bytes as an image (so nothing else, e.g. SVG/HTML, is ever served),
    optionally shrinks it, and returns (mime, bytes)."""
    try:
        im = Image.open(io.BytesIO(data))
        fmt = im.format
        if im.width * im.height > MAX_PIXELS:
            raise MediaError("image is too large")
        im.load()
    except MediaError:
        raise
    except Exception:
        raise MediaError("not an image")
    if fmt not in IMAGE_FORMATS:
        # e.g. ICO/AVIF/BMP/TIFF: re-encode to something every browser shows (PNG keeps transparency)
        if im.mode in ("RGBA", "LA", "P", "PA"):
            return "image/png", _encode(im.convert("RGBA"), width, "PNG")
        return "image/jpeg", _encode(im, width, "JPEG")
    animated = getattr(im, "is_animated", False)
    if width and im.width > width and not animated:
        return ("image/png", _encode(im, width, "PNG")) if fmt == "PNG" and im.mode in ("RGBA", "LA", "P") \
            else ("image/jpeg", _encode(im, width, "JPEG"))
    return IMAGE_FORMATS[fmt], data


def _encode(im, width, fmt, max_side=None):
    im = ImageOps.exif_transpose(im)
    if width and im.width > width:
        im = im.resize((width, max(1, round(im.height * width / im.width))), Image.LANCZOS)
    if max_side and max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    if fmt == "JPEG" and im.mode not in ("RGB", "L"):
        bg = Image.new("RGB", im.size, (255, 255, 255))
        im = im.convert("RGBA")
        bg.paste(im, mask=im.split()[-1])
        im = bg
    out = io.BytesIO()
    im.save(out, fmt, quality=86, optimize=True)
    return out.getvalue()


# ---------------------------------------------------------------- uploads
def _ext(name):
    base = os.path.basename(name or "").lower()
    if "." not in base:
        return base  # e.g. "dockerfile"
    return base.rsplit(".", 1)[1]


def _docx_text(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        # The upload cap covers the compressed size only, so bound what is inflated.
        # Headers can lie, so also stop reading the real stream at the limit.
        if sum(i.file_size for i in z.infolist()) > MAX_DOCX_TOTAL:
            raise MediaError("this Word file is too large to read")
        with z.open("word/document.xml") as f:
            xml = f.read(MAX_DOCX_XML + 1)
    if len(xml) > MAX_DOCX_XML:
        raise MediaError("this Word file is too large to read")
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ElementTree.fromstring(xml)
    paras = []
    for p in root.iter(ns + "p"):
        parts = []
        for node in p.iter():
            if node.tag == ns + "t" and node.text:
                parts.append(node.text)
            elif node.tag == ns + "tab":
                parts.append("\t")
            elif node.tag in (ns + "br", ns + "cr"):
                parts.append("\n")
        paras.append("".join(parts))
    return "\n".join(paras).strip()


def _decode_text(data):
    """Returns (text, fallback_encoding_or_None). Raises MediaError for binary data.

    A BOM decides UTF-16/UTF-8. Without one, UTF-8 is tried, then GB18030 (only when
    it decodes strictly to text with CJK characters, since it accepts many Latin-1
    byte pairs), then Windows-1252 / Latin-1. UTF-16 is never guessed without a BOM.
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), None
        except UnicodeDecodeError:
            pass
    if b"\x00" in data[:4096]:
        raise MediaError("this looks like a binary file, not text")
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        pass
    try:
        text = data.decode("gb18030")
        if any("\u4e00" <= c <= "\u9fff" for c in text):
            return text, "GB18030"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252"), "Windows-1252"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "Latin-1"


def ingest(name, mime, data):
    """Returns (kind, mime, bytes_to_store, text_or_None, meta) for an upload."""
    if len(data) > MAX_UPLOAD:
        raise MediaError(f"files can be up to {MAX_UPLOAD // (1024 * 1024)} MB")
    name = (os.path.basename(name or "file") or "file")[:200]
    ext = _ext(name)
    mime = (mime or "").split(";")[0].strip().lower()
    head = data[:8]

    if mime.startswith("image/") or ext in ("jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "avif", "bmp", "tif", "tiff"):
        try:
            im = Image.open(io.BytesIO(data))
            if im.width * im.height > MAX_PIXELS:
                raise MediaError("this image has too many pixels; try a smaller one")
            im.load()
        except MediaError:
            raise
        except Exception:
            raise MediaError("this image format can't be read here; try a JPEG or PNG")
        w, h = im.size
        out = _encode(im, None, "JPEG", max_side=MODEL_IMAGE_SIDE)
        return "image", "image/jpeg", out, None, {"w": w, "h": h}

    if mime == "application/pdf" or ext == "pdf" or head.startswith(b"%PDF-"):
        try:
            reader = PdfReader(io.BytesIO(data))
            pages = []
            for i, p in enumerate(reader.pages):
                if i >= 600:
                    pages.append(f"[the rest of the {len(reader.pages)} pages were not read]")
                    break
                pages.append(f"[page {i + 1}]\n{(p.extract_text() or '').strip()}")
        except Exception:
            raise MediaError("this PDF can't be read")
        text = "\n\n".join(pages).strip()
        chars = sum(len(p) for p in pages) - 10 * len(pages)
        meta = {"pages": len(pages)}
        if chars < 20 * max(1, len(pages)):
            meta["note"] = "This PDF has little or no text layer (it may be scanned), so only its text could be read."
        return "document", "application/pdf", data, text, meta

    if ext == "docx" or mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        try:
            text = _docx_text(data)
        except MediaError:
            raise
        except Exception:
            raise MediaError("this Word file can't be read")
        return "document", mime or "application/octet-stream", data, text, {}

    if mime.startswith("text/") or ext in TEXT_EXT or mime in ("application/json", "application/xml",
                                                                "application/javascript", "application/x-sh"):
        text, enc = _decode_text(data)
        meta = {"lines": text.count("\n") + 1}
        if enc:
            meta["note"] = f"Not valid UTF-8; read as {enc}, so some characters may be wrong."
        return "document", mime or "text/plain", data, text, meta

    if mime.startswith("audio/"):
        raise MediaError("audio isn't supported yet: the model can't listen to sound")
    if mime.startswith("video/"):
        raise MediaError("videos are read in the browser as still frames; this browser couldn't do that")
    raise MediaError(f"can't read {ext or mime or 'this'} files yet (images, PDF, Word and text files work)")

"""内容指纹：精确哈希、内容定义分块（CDC）+ KMV 草图、ZIP 容器文本指纹。"""
from __future__ import annotations

import hashlib
import heapq
import html
import json
import os
import random
import re
import shutil
import struct
import subprocess
import warnings
import zipfile
import zlib
from collections import defaultdict

# ------------------------------------------------------------------ 可选加速/增强包（惰性加载）
# 全部为可选依赖：存在则启用，不存在自动退回纯标准库实现。
# 采用惰性导入：避免仅做版本号/启动 CLI 时把 PyMuPDF 等重型包加载进来。
import importlib.util as _ilu

_xxhash = None
_pymupdf = None
_pypdf = None
_PILImage = None
_loaded = {"xxhash": False, "pdf": False, "pil": False}


def _load_xxhash():
    global _xxhash
    if _loaded["xxhash"]:
        return _xxhash
    _loaded["xxhash"] = True
    try:
        import xxhash as _m
        _xxhash = _m
    except Exception:  # noqa: BLE001
        _xxhash = None
    return _xxhash


def _load_pdf():
    """加载 PDF 文本抽取后端：优先 PyMuPDF，其次 pypdf。"""
    global _pymupdf, _pypdf
    if _loaded["pdf"]:
        return
    _loaded["pdf"] = True
    try:
        import pymupdf as _m
        _pymupdf = _m
    except Exception:  # noqa: BLE001
        try:
            import fitz as _m
            _pymupdf = _m
        except Exception:  # noqa: BLE001
            _pymupdf = None
    try:
        import pypdf as _m
        _pypdf = _m
    except Exception:  # noqa: BLE001
        _pypdf = None


def _load_pil():
    global _PILImage
    if _loaded["pil"]:
        return _PILImage
    _loaded["pil"] = True
    try:
        from PIL import Image as _m
        _PILImage = _m
    except Exception:  # noqa: BLE001
        _PILImage = None
    return _PILImage


def _module_available(name: str) -> bool:
    try:
        return _ilu.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False

HASH_BYTES = 16
QUICK_WINDOW = 64 * 1024
READ_BLOCK = 1 << 20
K_SKETCH = 256

_MASK64 = (1 << 64) - 1
_rnd = random.Random(0xD0F1A5)
GEAR = tuple(_rnd.getrandbits(64) for _ in range(256))

MODE_CDC_SMALL = "cdc-s"
MODE_CDC = "cdc"
MODE_BLOCK = "blk"
BLOCK_SIZE = 64 * 1024
CDC_SMALL_MAX = 256 * 1024
CDC_MAX = 4 * 1024 * 1024


# ------------------------------------------------------------------ exact

HASH_ALGOS = ("b2-128", "xxh3-128")
PDF_MAX_PAGES = 2000
PDF_MAX_CHARS = 32 * 1024 * 1024
IMG_MAX_BYTES = 64 * 1024 * 1024
IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp", ".tif", ".tiff"})
VIDEO_EXTS = frozenset({".mp4", ".mkv", ".mov", ".avi", ".wmv", ".flv", ".webm",
                        ".m4v", ".ts", ".m2ts", ".mpg", ".mpeg", ".3gp", ".rmvb", ".rm"})
# 可用内置解析器直接读文件头取时长的 ISO BMFF 容器（MP4/MOV/M4V/3GP）
MP4_DURATION_EXTS = frozenset({".mp4", ".mov", ".m4v", ".3gp", ".3g2"})
_ffprobe_cache = {"checked": False, "path": None}


def find_ffprobe():
    """定位 ffprobe（PATH 优先，其次 scoop 常见安装位置）；不依赖 Python 包。"""
    if _ffprobe_cache["checked"]:
        return _ffprobe_cache["path"]
    _ffprobe_cache["checked"] = True
    p = shutil.which("ffprobe")
    if not p:
        home = os.path.expanduser("~")
        for cand in (os.path.join(home, "scoop", "shims", "ffprobe.exe"),
                     os.path.join(home, "scoop", "apps", "ffmpeg", "current", "bin", "ffprobe.exe")):
            if os.path.isfile(cand):
                p = cand
                break
    _ffprobe_cache["path"] = p
    return p


def _mp4_moov_duration(data: bytes):
    """从 moov box 内容中找 mvhd，返回时长（秒）；失败返回 None。"""
    pos, n = 0, len(data)
    while pos + 8 <= n:
        sz = int.from_bytes(data[pos:pos + 4], "big")
        typ = data[pos + 4:pos + 8]
        hl = 8
        if sz == 1:
            if pos + 16 > n:
                break
            sz = int.from_bytes(data[pos + 8:pos + 16], "big")
            hl = 16
        elif sz == 0:
            sz = n - pos
        if sz < hl or pos + sz > n:
            break
        if typ == b"mvhd":
            body = data[pos + hl:pos + sz]
            if len(body) < 20:
                return None
            version = body[0]
            if version == 1:
                if len(body) < 32:
                    return None
                timescale = int.from_bytes(body[20:24], "big")
                duration = int.from_bytes(body[24:32], "big")
            else:
                timescale = int.from_bytes(body[12:16], "big")
                duration = int.from_bytes(body[16:20], "big")
            if timescale <= 0:
                return None
            d = duration / timescale
            return d if d > 0 else None
        pos += sz
    return None


def _mp4_duration(path: str):
    """不依赖外部工具读取 MP4/MOV 时长：只读顶层 box 头并跳过 mdat，仅在 moov 处读取。"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            pos = 0
            for _ in range(256):
                if pos + 8 > size:
                    break
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                bsize = int.from_bytes(hdr[:4], "big")
                btype = hdr[4:8]
                hl = 8
                if bsize == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    bsize = int.from_bytes(ext, "big")
                    hl = 16
                elif bsize == 0:
                    bsize = size - pos
                if bsize < hl:
                    break
                if btype == b"moov":
                    moov = f.read(min(bsize - hl, 64 * 1024 * 1024))
                    return _mp4_moov_duration(moov)
                pos += bsize
    except OSError:
        return None
    return None


def video_duration(path: str, ext: str):
    """返回视频时长（秒）或 None。

    优先内置 MP4/MOV 解析（只读 box 头，不开子进程、不读 mdat）；
    其他容器（或解析失败，如加密/分片 MP4）退回 ffprobe（若系统有）。
    """
    d = None
    if ext in MP4_DURATION_EXTS:
        d = _mp4_duration(path)
    if (d is None or d <= 0) and find_ffprobe() is not None:
        vm = probe_video(path)
        if vm:
            d = vm.get("dur")
    return d if (d and d > 0) else None


def probe_video(path: str):
    """用 ffprobe 读取首个视频流的元数据；返回 {dur,w,h,codec,fps} 或 None。"""
    ff = find_ffprobe()
    if not ff:
        return None
    cmd = [ff, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "format=duration:stream=codec_name,width,height,avg_frame_rate,duration",
           "-of", "json", path]
    try:
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run(cmd, capture_output=True, timeout=20, **kwargs)
        if out.returncode != 0:
            return None
        data = json.loads(out.stdout.decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001 - 损坏/超时/非视频
        return None
    streams = data.get("streams") or []
    if not streams:
        return None
    st = streams[0]
    try:
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
    except (TypeError, ValueError):
        return None
    dur = 0.0
    for src in ((data.get("format") or {}).get("duration"), st.get("duration")):
        try:
            d = float(src)
            if d > 0:
                dur = d
                break
        except (TypeError, ValueError):
            pass
    if w <= 0 or h <= 0 or dur <= 0:
        return None
    fps = 0.0
    fr = st.get("avg_frame_rate") or ""
    try:
        if "/" in fr:
            a, b = fr.split("/", 1)
            fps = float(a) / float(b) if float(b) else 0.0
        elif fr:
            fps = float(fr)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return {"dur": round(dur, 3), "w": w, "h": h,
            "codec": str(st.get("codec_name") or ""), "fps": round(fps, 3)}


def capabilities() -> dict:
    """探测可选依赖是否可用（不触发它们的实际导入）。"""
    has_pdf = _module_available("pymupdf") or _module_available("fitz") or _module_available("pypdf")
    if _module_available("pymupdf") or _module_available("fitz"):
        backend = "pymupdf"
    elif _module_available("pypdf"):
        backend = "pypdf"
    else:
        backend = None
    return {
        "hash": hash_algo(),
        "xxhash": _load_xxhash() is not None,
        "pdf_text": has_pdf,
        "pdf_backend": backend,
        "image_hash": _module_available("PIL"),
        "video_probe": find_ffprobe() is not None,
    }


def hash_algo() -> str:
    return "xxh3-128" if _load_xxhash() is not None else "b2-128"


def _hasher(algo: str):
    _load_xxhash()
    if algo == "xxh3-128":
        if _xxhash is None:
            raise RuntimeError("当前环境未安装 xxhash，无法计算/复算 xxh3-128 哈希；请改用 b2-128")
        return _xxhash.xxh3_128()
    if algo == "b2-128":
        return hashlib.blake2b(digest_size=HASH_BYTES)
    raise ValueError(f"未知哈希算法：{algo}")


def _quick_hex(path: str, size: int, algo: str) -> str:
    """首尾各 64KB + 文件大小；size ≤ 128KB 时等价于全文指纹。"""
    h = _hasher(algo)
    h.update(struct.pack("<Q", size))
    with open(path, "rb") as f:
        h.update(f.read(QUICK_WINDOW))
        if size > 2 * QUICK_WINDOW:
            f.seek(-QUICK_WINDOW, os.SEEK_END)
            h.update(f.read(QUICK_WINDOW))
        elif size > QUICK_WINDOW:
            h.update(f.read())
    return h.hexdigest()


def _full_hex(path: str, algo: str) -> str:
    h = _hasher(algo)
    with open(path, "rb") as f:
        while True:
            b = f.read(READ_BLOCK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# 哈希令牌格式： "<algo>:<hex>"（全文） / "q:<algo>:<hex>"（首尾指纹）
# 兼容旧版 plan：裸 32 位十六进制视为 b2-128 全文；"q:" + 裸十六进制视为 b2-128 首尾指纹。

def quick_token(path: str, size: int, algo: str | None = None) -> str:
    algo = algo or hash_algo()
    return f"q:{algo}:{_quick_hex(path, size, algo)}"


def full_token(path: str, algo: str | None = None) -> str:
    algo = algo or hash_algo()
    return f"{algo}:{_full_hex(path, algo)}"


def parse_hash_token(tok: str):
    quick = False
    if tok.startswith("q:"):
        quick, tok = True, tok[2:]
    if ":" in tok:
        algo, hexv = tok.split(":", 1)
    else:
        algo, hexv = "b2-128", tok
    return quick, algo, hexv


def verify_token(path: str, size: int, token: str):
    """按 plan 中记录的哈希令牌复算并比对，返回 (ok, reason)。"""
    quick, algo, expect = parse_hash_token(token)
    try:
        got = _quick_hex(path, size, algo) if quick else _full_hex(path, algo)
    except Exception as e:  # noqa: BLE001
        return False, f"哈希复算失败：{e}"
    if got == expect:
        return True, "ok"
    return False, "内容哈希与计划不一致（文件在扫描后被修改）"


# ------------------------------------------------------------------ fuzzy CDC

def chunk_params(size: int):
    """(mode, min, avg, max) —— avg 必须是 2 的幂。"""
    if size <= CDC_SMALL_MAX:
        return (MODE_CDC_SMALL, 64, 512, 4096)
    if size <= CDC_MAX:
        return (MODE_CDC, 512, 4096, 32768)
    # 超大文件走定长 64KB 分块（C 级速度；对插入敏感，报告里会说明）
    return (MODE_BLOCK, BLOCK_SIZE, BLOCK_SIZE, BLOCK_SIZE)


def _digest8(data) -> int:
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "little")


def _block_chunk_hashes(path: str, bs: int) -> list[int]:
    out: list[int] = []
    with open(path, "rb") as f:
        while True:
            b = f.read(bs)
            if not b:
                break
            out.append(_digest8(b))
    return out


def _cdc_chunk_hashes(path: str, min_size: int, avg_size: int, max_size: int) -> list[int]:
    mask = avg_size - 1
    gear = GEAR
    out: list[int] = []
    buf = bytearray()
    with open(path, "rb") as f:
        while True:
            data = f.read(READ_BLOCK)
            if not data:
                break
            h = 0
            n = len(data)
            start = 0
            blen = len(buf)
            for i in range(n):
                h = ((h << 1) + gear[data[i]]) & _MASK64
                clen = blen + (i - start + 1)
                if (clen >= min_size and (h & mask) == 0) or clen >= max_size:
                    if buf:
                        buf += data[start:i + 1]
                        out.append(_digest8(buf))
                        buf.clear()
                    else:
                        out.append(_digest8(data[start:i + 1]))
                    start = i + 1
                    h = 0
                    blen = 0
            if start < n:
                buf += data[start:]
    if buf:
        out.append(_digest8(buf))
    return out


def chunk_hashes(path: str, size: int):
    mode, min_size, avg_size, max_size = chunk_params(size)
    if mode == MODE_BLOCK:
        return mode, _block_chunk_hashes(path, BLOCK_SIZE)
    return mode, _cdc_chunk_hashes(path, min_size, avg_size, max_size)


def make_sketch(hashes, k: int = K_SKETCH):
    """KMV 草图：保留最小的 k 个哈希值。返回 (sorted_tuple, 去重总数, 是否完整保留)。"""
    uniq = set(hashes)
    n = len(uniq)
    if n <= k:
        return tuple(sorted(uniq)), n, True
    return tuple(heapq.nsmallest(k, uniq)), n, False


def sketch_jaccard(sa, sb, k: int = K_SKETCH) -> float:
    """由两个 KMV 草图估计 Jaccard 相似度。"""
    A = set(sa)
    B = set(sb)
    if not A and not B:
        return 1.0
    if not A or not B:
        return 0.0
    U = A | B
    if len(U) <= k:
        return len(A & B) / len(U)
    top = heapq.nsmallest(k, U)
    c = 0
    for h in top:
        if h in A and h in B:
            c += 1
    return c / k


def overlap_estimate(j: float, n_a: int, n_b: int) -> float:
    """由 Jaccard 反推“较小一侧被覆盖比例” ≈ |A∩B| / min(|A|,|B|)。"""
    if n_a <= 0 or n_b <= 0:
        return 0.0
    inter = j * (n_a + n_b) / (1.0 + j)
    return max(0.0, min(1.0, inter / min(n_a, n_b)))


# ------------------------------------------------------------------ ZIP 容器文本

ZIP_TEXT_EXTS = frozenset({
    ".docx", ".docm", ".dotx", ".xlsx", ".xlsm", ".pptx", ".pptm",
    ".odt", ".ods", ".odp", ".vsdx",
})

_XML_NOISE_PREFIX = (
    "[content_types].xml", "docprops/", "word/styles", "word/settings",
    "word/webfonts", "word/theme/", "word/fonttable", "word/numbering",
    "word/websettings", "xl/styles", "xl/theme/", "xl/calcchain",
    "ppt/theme/", "ppt/presp", "ppt/viewprops", "ppt/tablestyles",
    "meta-inf/", "meta.xml", "settings.xml", "styles.xml", "manifest.xml",
)
_TAG_RE = re.compile(r"<[^>]*>")
_WS_RE = re.compile(r"\s+")
TEXT_SHINGLE = 5


def extract_zip_text(path: str) -> str | None:
    """抽取 OOXML/ODF 内的可见文本（去标签、反转义、压缩空白）。"""
    try:
        with zipfile.ZipFile(path) as z:
            names = sorted(
                n for n in z.namelist()
                if n.lower().endswith(".xml") and not n.lower().startswith(_XML_NOISE_PREFIX)
            )
            if not names:
                return None
            parts = []
            total = 0
            for n in names:
                try:
                    raw = z.read(n)
                except Exception:
                    continue
                if len(raw) > 64 * 1024 * 1024:
                    raw = raw[:64 * 1024 * 1024]
                txt = _TAG_RE.sub(" ", raw.decode("utf-8", "ignore"))
                txt = html.unescape(txt)
                parts.append(txt)
                total += len(txt)
                if total > 32 * 1024 * 1024:
                    break
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, EOFError):
        return None
    text = _WS_RE.sub(" ", " ".join(parts)).strip()
    return text or None


def text_fingerprint(text: str, k: int = K_SKETCH):
    """返回 (text_hash_hex, sketch_tuple, n_shingles, complete)。"""
    tb = text.encode("utf-8", "ignore")
    n = len(tb)
    th = hashlib.blake2b(tb, digest_size=HASH_BYTES).hexdigest()
    if n == 0:
        return th, (), 0, True
    if n < TEXT_SHINGLE:
        vals = {zlib.crc32(tb)}
    else:
        step = 1 if n <= 60_000 else (2 if n <= 150_000 else 4)
        vals = {zlib.crc32(tb[i:i + TEXT_SHINGLE]) for i in range(0, n - TEXT_SHINGLE + 1, step)}
    sk, total, complete = make_sketch(vals, k)
    return th, sk, total, complete


# ------------------------------------------------------------------ PDF 文本（可选）

def extract_pdf_text(path: str) -> str | None:
    """抽取 PDF 正文文本；优先 PyMuPDF，退回 pypdf；均不可用或失败返回 None。"""
    _load_pdf()
    if _pymupdf is not None:
        try:
            with _pymupdf.open(path) as doc:
                if getattr(doc, "needs_pass", False):
                    return None
                n = min(doc.page_count, PDF_MAX_PAGES)
                parts = []
                total = 0
                for i in range(n):
                    t = doc.load_page(i).get_text("text") or ""
                    parts.append(t)
                    total += len(t)
                    if total >= PDF_MAX_CHARS:
                        break
            text = _WS_RE.sub(" ", " ".join(parts)).strip()
            if text:
                return text
        except Exception:  # noqa: BLE001 - 损坏/加密 PDF 直接放弃
            pass
    if _pypdf is not None:
        try:
            reader = _pypdf.PdfReader(path)
            if reader.is_encrypted:
                return None
            parts = []
            total = 0
            for pg in reader.pages[:PDF_MAX_PAGES]:
                t = pg.extract_text() or ""
                parts.append(t)
                total += len(t)
                if total >= PDF_MAX_CHARS:
                    break
            text = _WS_RE.sub(" ", " ".join(parts)).strip()
            return text or None
        except Exception:  # noqa: BLE001
            return None
    return None


def extract_text(path: str, ext: str) -> str | None:
    """按扩展名抽取文档正文文本（ZIP 容器 / PDF）。"""
    if ext in ZIP_TEXT_EXTS:
        return extract_zip_text(path)
    if ext == ".pdf":
        return extract_pdf_text(path)
    return None


# ------------------------------------------------------------------ 图片感知哈希（可选，Pillow）

def image_dhash(path: str, size: int):
    """返回 (64-bit dHash, width, height) 或 None。

    退化保护：过小图片、近似纯色/低对比度图片不参与比较（避免误报为视觉相近）。
    """
    _load_pil()
    if _PILImage is None or size <= 0 or size > IMG_MAX_BYTES:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with _PILImage.open(path) as im:
                try:
                    im.draft("RGB", (64, 64))   # JPEG 缩略解码，提速
                except Exception:  # noqa: BLE001
                    pass
                w, h = im.size
                if min(w, h) < 64:
                    return None
                g = im.convert("L").resize((9, 8), _PILImage.Resampling.LANCZOS)
                raw = g.tobytes()
    except Exception:  # noqa: BLE001 - 损坏/伪造图片
        return None
    if len(raw) != 72:
        return None
    if max(raw) - min(raw) < 12:   # 极低对比度：dHash 会退化为常数
        return None
    bits = 0
    for r in range(8):
        base = r * 9
        for c in range(8):
            bits = (bits << 1) | (1 if raw[base + c] > raw[base + c + 1] else 0)
    return bits, w, h

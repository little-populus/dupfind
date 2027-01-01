#!/usr/bin/env python3
"""simfind.py —— 相似照片 / 相似视频扫描（只读，不改动任何文件）

与 dedup.py（精确去重 + 名称/大小/时长筛查）互补：本脚本对图片和视频做“感知指纹”比对，
识别压缩、缩放、转码、换容器、轻微编辑后的同一素材，并聚成相似组。

依赖（均已在 scoop Python 3.14 中具备，无需新装）：
  - Python 3.10+、Pillow、numpy
  - ffmpeg / ffprobe 命令行（scoop 已装；用于视频抽帧/元数据与图片解码兜底）
可选：pillow-heif（仅当需要解码 iPhone HEIC/HEIF 照片时；未安装则 HEIC 计入失败并提示）

用法：
  python simfind.py "D:\\媒体目录"
  python simfind.py "D:\\媒体目录" -o "D:\\sim_out" --jobs 24 --video-frames 5
输出：<out>/sim_report.md、sim_groups.csv、sim_plan.json；默认 <root>/.simfind/<时间戳>/
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import fnmatch
import hashlib
import json
import math
import os
import shutil
import stat as _stat
import struct
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

try:
    import numpy as np
    from PIL import Image, ImageOps
    _IMPORT_ERR = None
except Exception as _e:  # noqa: BLE001
    np = None
    Image = None
    ImageOps = None
    _IMPORT_ERR = str(_e)

try:  # 可选：HEIC 支持
    from pillow_heif import register_heif_opener as _reg_heif
    _reg_heif()
except Exception:  # noqa: BLE001
    pass

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif",
              ".heic", ".heif", ".avif"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".wmv", ".flv", ".webm", ".m4v",
              ".ts", ".m2ts", ".mpg", ".mpeg", ".3gp", ".rmvb", ".rm", ".mts"}
MP4_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2"}
MASK64 = (1 << 64) - 1

# 与 dedup 的默认排除保持一致（同一批目录、同样的临时/锁文件/回收站规则），
# 另外排除两个工具自己的报告目录与隔离目录，保证“先 dedup 后 simfind”互不干扰。
DEFAULT_EXCLUDE_DIRS = {
    ".git", ".svn", ".hg", ".workbuddy", ".dupfind", ".dupfind_quarantine", ".simfind", ".simfind_quarantine",
    "__pycache__", "node_modules", ".venv", "venv", "$recycle.bin",
    "system volume information", ".trash", ".trashes", "#recycle", "lost+found",
}
DEFAULT_EXCLUDE_GLOBS = [
    "~$*", "~wrl*.tmp", ".~lock.*#", "*.crdownload", "*.part",
    "thumbs.db", "desktop.ini", ".ds_store",
]


def _glob(name: str, pat: str) -> bool:
    """大小写不敏感的通配符匹配（与 dedup 一致，Windows 语义）。"""
    return fnmatch.fnmatchcase(name.casefold(), pat.casefold())


def _is_hidden(name: str, st) -> bool:
    """与 dedup 一致：点文件或 Windows 隐藏属性。"""
    if name.startswith("."):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x2)   # FILE_ATTRIBUTE_HIDDEN


# ------------------------------------------------------------------ tools

def find_tool(name: str):
    p = shutil.which(name)
    if p:
        return p
    home = os.path.expanduser("~")
    for cand in (os.path.join(home, "scoop", "shims", name + ".exe"),
                 os.path.join(home, "scoop", "apps", "ffmpeg", "current", "bin", name + ".exe")):
        if os.path.isfile(cand):
            return cand
    return None


def _run_no_window(cmd, timeout):
    kw = {"capture_output": True, "timeout": timeout}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kw)


# ------------------------------------------------------------------ hashing

_DCT32 = None


def _dct_matrix():
    global _DCT32
    if _DCT32 is None:
        n = 32
        k = np.arange(n, dtype=np.float32)[:, None]
        i = np.arange(n, dtype=np.float32)[None, :]
        c = np.cos(np.pi * (2 * i + 1) * k / (2 * n)) * math.sqrt(2.0 / n)
        c[0, :] *= 1.0 / math.sqrt(2.0)
        _DCT32 = c.astype(np.float32)
    return _DCT32


def hashes_from_gray(gray):
    """输入 PIL 'L' 图像，返回 (dHash 64bit, pHash 64bit, low_variance)。"""
    g9 = gray.resize((9, 8), Image.Resampling.LANCZOS)
    px = g9.tobytes()
    bits = 0
    xs = []
    for r in range(8):
        base = r * 9
        for c in range(8):
            a = px[base + c]
            b = px[base + c + 1]
            bits = (bits << 1) | (1 if a > b else 0)
    vals = np.frombuffer(px, dtype=np.uint8)
    lowvar = (int(vals.max()) - int(vals.min())) < 12
    g32 = np.asarray(gray.resize((32, 32), Image.Resampling.BILINEAR), dtype=np.float32)
    c = _dct_matrix()
    dct = c @ g32 @ c.T
    low = dct[:8, :8].reshape(-1)
    med = float(np.median(low[1:]))
    ph = 0
    for v in low:
        ph = (ph << 1) | (1 if float(v) > med else 0)
    if not lowvar and float(np.std(g32)) < 3.0:
        lowvar = True
    return bits, ph, bool(lowvar)


def _ffmpeg_frame(ffmpeg: str, path: str, t=None):
    """解一帧为 64×64 灰度原始字节（4096），失败返回 None。"""
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-threads", "1"]
    if t is not None:
        cmd += ["-ss", f"{t:.3f}"]
    cmd += ["-i", path, "-an", "-sn", "-frames:v", "1",
            "-vf", "scale=64:64:flags=bilinear,format=gray", "-f", "rawvideo", "-"]
    try:
        r = _run_no_window(cmd, 25)
    except Exception:  # noqa: BLE001
        return None
    if r.returncode == 0 and len(r.stdout) >= 4096:
        return r.stdout[:4096]
    return None


def image_fp(path: str, ext: str, ffmpeg: str | None):
    try:
        with Image.open(path) as im:
            ow, oh = im.size
            orient = 1
            try:
                orient = int(im.getexif().get(274, 1) or 1)
            except Exception:  # noqa: BLE001
                pass
            if orient in (5, 6, 7, 8):
                dw, dh = oh, ow
            else:
                dw, dh = ow, oh
            try:
                im.draft("RGB", (256, 256))   # JPEG 缩略解码：只解 1/2~1/8，快很多
            except Exception:  # noqa: BLE001
                pass
            try:
                im2 = ImageOps.exif_transpose(im)
            except Exception:  # noqa: BLE001
                im2 = im
            gray = im2.convert("RGB").convert("L")
            dh_, ph_, lowvar = hashes_from_gray(gray)
            return {"ok": True, "dhash": dh_, "phash": ph_, "w": dw, "h": dh,
                    "lowvar": lowvar, "engine": "pillow"}
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    if ffmpeg:
        raw = _ffmpeg_frame(ffmpeg, path, None)
        if raw is not None:
            try:
                gray = Image.frombytes("L", (64, 64), raw)
                dh_, ph_, lowvar = hashes_from_gray(gray)
                return {"ok": True, "dhash": dh_, "phash": ph_, "w": 0, "h": 0,
                        "lowvar": lowvar, "engine": "ffmpeg"}
            except Exception as e:  # noqa: BLE001
                err += f" | ffmpeg: {e}"
    return {"ok": False, "error": err[:300]}


def _mp4_info(path: str):
    """内置解析 MP4/MOV：只读顶层 box 头，跳过 mdat，解析 moov 内 mvhd(时长) 与 tkhd(宽高)。"""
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
                    data = f.read(min(bsize - hl, 64 * 1024 * 1024))
                    return _parse_moov(data)
                pos += bsize
    except OSError:
        return None
    return None


def _iter_boxes(data, start=0, end=None):
    if end is None:
        end = len(data)
    p = start
    while p + 8 <= end:
        sz = int.from_bytes(data[p:p + 4], "big")
        typ = data[p + 4:p + 8]
        hl = 8
        if sz == 1:
            if p + 16 > end:
                break
            sz = int.from_bytes(data[p + 8:p + 16], "big")
            hl = 16
        elif sz == 0:
            sz = end - p
        if sz < hl or p + sz > end:
            break
        yield typ, p + hl, p + sz
        p += sz


def _parse_moov(data):
    dur = None
    w = h = 0
    for typ, body0, body1 in _iter_boxes(data):
        if typ == b"mvhd":
            b = data[body0:body1]
            if len(b) >= 20 and b[0] == 1:
                if len(b) < 32:
                    continue
                ts = int.from_bytes(b[20:24], "big")
                du = int.from_bytes(b[24:32], "big")
            elif len(b) >= 20:
                ts = int.from_bytes(b[12:16], "big")
                du = int.from_bytes(b[16:20], "big")
            else:
                continue
            if ts > 0 and du > 0:
                dur = du / ts
        elif typ == b"trak":
            for t2, b0, b1 in _iter_boxes(data, body0, body1):
                if t2 == b"tkhd":
                    b = data[b0:b1]
                    ver = b[0] if b else 0
                    off = 76 if ver == 0 else 88
                    if len(b) >= off + 8:
                        tw = int.from_bytes(b[off:off + 4], "big") / 65536.0
                        th = int.from_bytes(b[off + 4:off + 8], "big") / 65536.0
                        if tw * th > w * h:
                            w, h = int(round(tw)), int(round(th))
    if dur is None and w == 0 and h == 0:
        return None
    return {"dur": dur, "w": w, "h": h}


def probe_video_meta(path: str, ffprobe: str | None):
    if not ffprobe:
        return None
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "format=duration:stream=width,height,duration",
           "-of", "json", path]
    try:
        r = _run_no_window(cmd, 20)
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout.decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001
        return None
    st = (data.get("streams") or [{}])[0]
    dur = 0.0
    for src in ((data.get("format") or {}).get("duration"), st.get("duration")):
        try:
            v = float(src)
            if v > 0:
                dur = v
                break
        except (TypeError, ValueError):
            pass
    w = int(st.get("width") or 0)
    h = int(st.get("height") or 0)
    if dur <= 0:
        return None
    return {"dur": dur, "w": w, "h": h}


_CTX = {"ffmpeg": None, "ffprobe": None, "video_frames": 5}


def _init_worker(ffmpeg, ffprobe, video_frames):
    _CTX.update(ffmpeg=ffmpeg, ffprobe=ffprobe, video_frames=video_frames)


def video_fp(path: str, ext: str, ffmpeg: str | None, ffprobe: str | None, k: int):
    if not ffmpeg:
        return {"ok": False, "error": "缺少 ffmpeg"}
    dur = None
    w = h = 0
    if ext in MP4_EXTS:
        info = _mp4_info(path)
        if info:
            dur = info.get("dur")
            w, h = info.get("w", 0), info.get("h", 0)
    if dur is None or dur <= 0:
        vm = probe_video_meta(path, ffprobe)
        if vm:
            dur = dur or vm["dur"]
            w = w or vm["w"]
            h = h or vm["h"]
    if not dur or dur <= 0:
        return {"ok": False, "error": "无法读取时长"}
    fracs = [(i + 0.5) / k for i in range(k)]
    frames = []
    for f in fracs:
        t = dur * f
        if t > dur - 0.03:
            t = max(0.0, dur - 0.05)
        raw = _ffmpeg_frame(ffmpeg, path, t)
        if raw is None:
            continue
        try:
            gray = Image.frombytes("L", (64, 64), raw)
            d_, p_, lowvar = hashes_from_gray(gray)
        except Exception:  # noqa: BLE001
            continue
        if lowvar:               # 黑帧/纯色帧不参与帧指纹匹配
            continue
        frames.append([d_, p_])
    if not frames:
        return {"ok": False, "error": "抽帧失败（无可用画面）"}
    return {"ok": True, "dur": round(float(dur), 3), "w": w or 0, "h": h or 0,
            "frames": frames, "engine": "ffmpeg"}


def _fp_task(task):
    idx, path, ext, kind = task
    try:
        if kind == "img":
            res = image_fp(path, ext, _CTX["ffmpeg"])
        else:
            res = video_fp(path, ext, _CTX["ffmpeg"], _CTX["ffprobe"], _CTX["video_frames"])
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return idx, res


# ------------------------------------------------------------------ indexing

def _lsh_pairs(items, stride: int, max_pairs: int = 6_000_000, bucket_cap: int = 260,
               rotations=(0, 4, 8, 12), width: int = 16, bands: int = 4):
    """旋转分段 LSH 召回候选对。

    items: [(entity_id, 64bit_hash)]，同一 entity 可出现多次（视频多帧）。
    返回 (pair_set, truncated_buckets, capped)。pair = a*stride+b (a<b)。
    """
    out: set[int] = set()
    trunc = 0
    capped = False
    mask = (1 << width) - 1
    for rot in rotations:
        tables = [defaultdict(list) for _ in range(bands)]
        for ent, h in items:
            hh = ((h >> rot) | ((h & ((1 << rot) - 1)) << (64 - rot))) & MASK64 if rot else h
            for b in range(bands):
                tables[b][(hh >> (b * width)) & mask].append(ent)
        for tb in tables:
            for bucket in tb.values():
                if len(bucket) < 2:
                    continue
                uniq = sorted(set(bucket))
                m = len(uniq)
                if m < 2:
                    continue
                if m > bucket_cap:
                    trunc += 1
                    for j in range(1, m):
                        bj = uniq[j]
                        for i in range(min(bucket_cap, j)):
                            ai = uniq[i]
                            if ai == bj:
                                continue
                            key = ai * stride + bj if ai < bj else bj * stride + ai
                            out.add(key)
                        if len(out) >= max_pairs:
                            return out, trunc, True
                else:
                    for i in range(m):
                        ai = uniq[i]
                        for j in range(i + 1, m):
                            bj = uniq[j]
                            if ai == bj:
                                continue
                            key = ai * stride + bj if ai < bj else bj * stride + ai
                            out.add(key)
            if len(out) >= max_pairs:
                return out, trunc, True
    return out, trunc, False


class DSU:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, x):
        p = self.p
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def _frame_match(x, y, fdh: int, fph: int) -> bool:
    return ((x[0] ^ y[0]).bit_count() <= fdh) and ((x[1] ^ y[1]).bit_count() <= fph)


def _img_is_tight(a, args, fa, fb) -> bool:
    """两张图是否属于“同一张图的不同版本”（缩放/压缩/调色/转格式），而非“同场景不同拍摄”。

    紧阈值比相似阈值严格得多，并要求宽高比几乎一致（排除裁剪/改比例）。
    """
    if not (fa.get("ok") and fb.get("ok")):
        return False
    hd = (fa["dhash"] ^ fb["dhash"]).bit_count()
    hp = (fa["phash"] ^ fb["phash"]).bit_count()
    if hd > args.img_tight_dhash or hp > args.img_tight_phash:
        return False
    if fa.get("w") and fa.get("h") and fb.get("w") and fb.get("h"):
        ar_a = fa["w"] / fa["h"]
        ar_b = fb["w"] / fb["h"]
        if abs(math.log(ar_a / ar_b)) > args.img_tight_aspect:
            return False
    return True


def _video_pair_scores(fa, fb, fdh, fph):
    A, B = fa["frames"], fb["frames"]
    if not A or not B:
        return 0.0, 0.0
    ma = sum(1 for x in A if any(_frame_match(x, y, fdh, fph) for y in B)) / len(A)
    mb = sum(1 for y in B if any(_frame_match(x, y, fdh, fph) for x in A)) / len(B)
    return round(ma, 3), round(mb, 3)


# ------------------------------------------------------------------ scan

def human_size(n: int) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{int(v)} B" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{n} B"


def _md(s: str) -> str:
    return "`" + str(s).replace("`", "'").replace("|", "\\|") + "`"


def cmd_scan(args) -> int:
    if _IMPORT_ERR:
        print(f"缺少依赖：{_IMPORT_ERR}\n请用 scoop 的 Python 3.14 运行，或 pip install pillow numpy", file=sys.stderr)
        return 2
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print(f"错误：目录不存在：{root}", file=sys.stderr)
        return 2
    outdir = os.path.abspath(args.out) if args.out else os.path.join(root, ".simfind", time.strftime("%Y%m%d-%H%M%S"))
    ffmpeg = find_tool("ffmpeg")
    ffprobe = find_tool("ffprobe")
    cpu = os.cpu_count() or 4
    workers = args.workers if args.workers > 0 else max(1, min(24, cpu))
    timings = {}
    t_all = time.perf_counter()
    last = [t_all]

    def mark(name):
        now = time.perf_counter()
        timings[name] = round(now - last[0], 3)
        last[0] = now

    # ---- 枚举（与 dedup 相同的排除/隐藏/链接规则，保证同一批目录下两工具看到同一批文件）
    entries = []
    errors = []
    skip_zero = 0
    skip_hidden_n = 0
    excl_dirs = set() if args.no_default_excludes else set(DEFAULT_EXCLUDE_DIRS)
    excl_dirs |= {d.casefold() for d in (args.exclude_dir or [])}
    excl_globs = ([] if args.no_default_excludes else list(DEFAULT_EXCLUDE_GLOBS)) + list(args.exclude_glob or [])
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                ents = sorted(it, key=lambda e: e.name.casefold())
        except OSError as e:
            errors.append((d, f"{type(e).__name__}: {e}"))
            continue
        subdirs = []
        for ent in ents:
            name = ent.name
            try:
                is_sym = ent.is_symlink() or (hasattr(ent, "is_junction") and ent.is_junction())
                is_dir = ent.is_dir(follow_symlinks=False)
            except OSError as e:
                errors.append((ent.path, str(e)))
                continue
            if is_sym:
                continue
            if is_dir:
                if name.casefold() in excl_dirs or any(_glob(name, pat) for pat in excl_globs):
                    continue
                subdirs.append(ent.path)
                continue
            if any(_glob(name, pat) for pat in excl_globs):
                continue
            ext = os.path.splitext(name)[1].casefold()
            kind = "img" if ext in IMAGE_EXTS else ("vid" if ext in VIDEO_EXTS else None)
            if kind is None:
                continue
            try:
                st = os.stat(ent.path, follow_symlinks=False)
            except OSError as e:
                errors.append((ent.path, str(e)))
                continue
            if not _stat.S_ISREG(st.st_mode):
                continue
            if st.st_size == 0:
                skip_zero += 1
                continue
            if args.skip_hidden and _is_hidden(name, st):
                skip_hidden_n += 1
                continue
            rel = os.path.relpath(ent.path, root)
            entries.append({"idx": len(entries), "path": ent.path, "rel": rel,
                            "depth": rel.count(os.sep), "ext": ext, "kind": kind, "size": st.st_size,
                            "mtime_ns": st.st_mtime_ns, "quick": None})
        stack.extend(reversed(subdirs))
    n = len(entries)
    img_ids = [e["idx"] for e in entries if e["kind"] == "img"]
    vid_ids = [e["idx"] for e in entries if e["kind"] == "vid"]
    mark("enumerate")

    # ---- 精确快速指纹（仅对同大小文件读取首尾 64KB）
    by_size = defaultdict(list)
    for e in entries:
        by_size[e["size"]].append(e["idx"])
    multi = [i for g in by_size.values() if len(g) >= 2 for i in g]

    def _quick(e):
        h = hashlib.blake2b(digest_size=16)
        h.update(struct.pack("<Q", e["size"]))
        try:
            with open(e["path"], "rb") as f:
                h.update(f.read(65536))
                if e["size"] > 131072:
                    f.seek(-65536, os.SEEK_END)
                    h.update(f.read(65536))
                elif e["size"] > 65536:
                    h.update(f.read())
        except OSError:
            return None
        return h.hexdigest()

    if multi:
        tjobs = min(16, max(1, cpu))
        if tjobs > 1 and len(multi) >= 16:
            with ThreadPoolExecutor(max_workers=tjobs) as ex:
                list(ex.map(lambda i: entries[i].__setitem__("quick", _quick(entries[i])), multi))
        else:
            for i in multi:
                entries[i]["quick"] = _quick(entries[i])
    exact_groups = []
    ek = defaultdict(list)
    for i in multi:
        q = entries[i]["quick"]
        if q:
            ek[(entries[i]["size"], q)].append(i)
    for g in ek.values():
        if len(g) >= 2:
            exact_groups.append(g)
    mark("quick_exact")

    # ---- 感知指纹（多进程）
    tasks = [(e["idx"], e["path"], e["ext"], e["kind"]) for e in entries]
    fps = {}
    pool_note = None
    _init_worker(ffmpeg, ffprobe, args.video_frames)
    if workers > 1 and len(tasks) >= 8:
        try:
            import multiprocessing as mp
            ctx = mp.get_context("spawn") if os.name == "nt" else None
            chunk = max(1, len(tasks) // (workers * 8))
            with ProcessPoolExecutor(max_workers=min(workers, len(tasks)), mp_context=ctx,
                                     initializer=_init_worker,
                                     initargs=(ffmpeg, ffprobe, args.video_frames)) as ex:
                for idx, res in ex.map(_fp_task, tasks, chunksize=chunk):
                    fps[idx] = res
        except Exception as e:  # noqa: BLE001
            pool_note = f"进程池不可用，回退串行：{type(e).__name__}: {e}"
    for t in tasks:
        if t[0] not in fps:
            idx, res = _fp_task(t)
            fps[idx] = res
    mark("fingerprint")

    # ---- 匹配
    dsu = DSU(n)
    dtight = DSU(n)      # 图片“同图变体”紧连通（可清理副本据此判断）
    # 精确组先并起来
    exact_member = set()
    for g in exact_groups:
        for i in g:
            exact_member.add(i)
        for i in g[1:]:
            dsu.union(g[0], i)
    stats = {
        "images": len(img_ids), "videos": len(vid_ids), "files_total": n,
        "bytes_total": sum(e["size"] for e in entries),
        "img_ok": 0, "img_fail": 0, "img_lowvar": 0,
        "vid_ok": 0, "vid_fail": 0, "video_frames": 0,
        "exact_groups": len(exact_groups),
        "img_candidates": 0, "img_pairs_matched": 0, "img_tight_pairs": 0,
        "vid_candidates": 0, "vid_pairs_matched": 0,
        "redundant_files": 0, "redundant_bytes": 0, "similar_only_files": 0,
        "lsh_truncated_buckets": 0, "lsh_capped": False,
        "zero_skipped": skip_zero, "hidden_skipped": skip_hidden_n, "errors": len(errors),
    }
    for i in img_ids:
        r = fps.get(i, {})
        if r.get("ok"):
            stats["img_ok"] += 1
            if r.get("lowvar"):
                stats["img_lowvar"] += 1
        else:
            stats["img_fail"] += 1
    for i in vid_ids:
        r = fps.get(i, {})
        if r.get("ok"):
            stats["vid_ok"] += 1
            stats["video_frames"] += len(r.get("frames", []))
        else:
            stats["vid_fail"] += 1

    # 图片：dHash + pHash 两套 LSH 召回
    dh_items, ph_items = [], []
    for i in img_ids:
        r = fps.get(i, {})
        if r.get("ok") and not r.get("lowvar"):
            dh_items.append((i, r["dhash"]))
            ph_items.append((i, r["phash"]))
    cap = args.max_candidates
    cands = set()
    if dh_items:
        p1, tr1, c1 = _lsh_pairs(dh_items, n, max_pairs=cap)
        p2, tr2, c2 = _lsh_pairs(ph_items, n, max_pairs=cap)
        cands = p1 | p2
        stats["lsh_truncated_buckets"] += tr1 + tr2
        stats["lsh_capped"] = stats["lsh_capped"] or c1 or c2
    stats["img_candidates"] = len(cands)
    for key in cands:
        a, b = divmod(key, n)
        ra, rb = fps[a], fps[b]
        hd = (ra["dhash"] ^ rb["dhash"]).bit_count()
        hp = (ra["phash"] ^ rb["phash"]).bit_count()
        if hd > args.img_dhash or hp > args.img_phash:
            continue
        # 宽高比差异过大（严格裁剪/拼接）不算同图
        if ra.get("w") and ra.get("h") and rb.get("w") and rb.get("h"):
            ar_a = ra["w"] / ra["h"]
            ar_b = rb["w"] / rb["h"]
            if abs(math.log(ar_a / ar_b)) > args.aspect_tol:
                continue
        dsu.union(a, b)
        if _img_is_tight(a, args, ra, rb):
            dtight.union(a, b)
            stats["img_tight_pairs"] += 1
        stats["img_pairs_matched"] += 1
    mark("image_match")

    # 视频：帧 dHash LSH 召回 + 时长同桶/相邻桶候选
    frame_items = []
    for i in vid_ids:
        r = fps.get(i, {})
        if r.get("ok"):
            for fr in r["frames"]:
                frame_items.append((i, fr[0]))
    vcands = set()
    if frame_items:
        p3, tr3, c3 = _lsh_pairs(frame_items, n, max_pairs=cap)
        vcands |= p3
        stats["lsh_truncated_buckets"] += tr3
        stats["lsh_capped"] = stats["lsh_capped"] or c3
    dbuckets = defaultdict(list)
    for i in vid_ids:
        r = fps.get(i, {})
        if r.get("ok"):
            dbuckets[int(r["dur"] * 2)].append(i)
    for db, ids in dbuckets.items():
        nbr = ids + dbuckets.get(db + 1, [])
        if 2 <= len(nbr) <= 250:
            for x in range(len(nbr)):
                for y in range(x + 1, len(nbr)):
                    a, b = nbr[x], nbr[y]
                    if a != b:
                        vcands.add(a * n + b if a < b else b * n + a)
    stats["vid_candidates"] = len(vcands)
    for key in vcands:
        a, b = divmod(key, n)
        ra, rb = fps.get(a, {}), fps.get(b, {})
        if not (ra.get("ok") and rb.get("ok")):
            continue
        ma, mb = _video_pair_scores(ra, rb, args.frame_dhash, args.frame_phash)
        # 相似：双向都 ≥ video_ratio；被覆盖：任一方向 ≥ video_covered（短片被长片/完整版覆盖）
        if (ma >= args.video_ratio and mb >= args.video_ratio) or max(ma, mb) >= args.video_covered:
            dsu.union(a, b)
            stats["vid_pairs_matched"] += 1
    mark("video_match")

    # ---- 分组 & 保留 / 清理判定
    # 质量排序：图片按 分辨率像素 → 大小 → 目录更深 → 更早修改；
    # 视频按 时长更长（完整版）→ 分辨率像素 → 大小 → 目录更深 → 更早修改。
    def qkey(i):
        e = entries[i]
        r = fps.get(i, {})
        px = (r.get("w", 0) or 0) * (r.get("h", 0) or 0)
        if e["kind"] == "vid":
            return (round(float(r.get("dur") or 0.0), 2), px, e["size"],
                    e.get("depth", 0), -e["mtime_ns"], e["rel"])
        return (0.0, px, e["size"], e.get("depth", 0), -e["mtime_ns"], e["rel"])

    def _v_cov(fi, fa):
        """fi 的帧被 fa 覆盖的比例（fi 的帧中能在 fa 找到匹配帧）。"""
        try:
            return _video_pair_scores(fi, fa, args.frame_dhash, args.frame_phash)[0]
        except Exception:  # noqa: BLE001
            return 0.0

    groups = defaultdict(list)
    for e in entries:
        groups[dsu.find(e["idx"])].append(e["idx"])
    out_groups = []
    for g in groups.values():
        if len(g) < 2:
            continue
        g = sorted(g)
        kinds = {entries[i]["kind"] for i in g}
        kind = "mixed" if len(kinds) > 1 else next(iter(kinds))
        order = sorted(g, key=qkey, reverse=True)
        best = order[0]

        # 每个成员三种处置之一：
        #   keeper     —— 组内最优、建议保留
        #   redundant  —— 可清理副本（同图变体 / 被更优视频覆盖 / 字节一致）
        #   keep       —— 相似但保留（不同拍摄/姿势、节选等，无法判为冗余）
        action = {best: ("keeper", best, "")}
        accepted = [best]
        seen_quick = {}
        if entries[best]["quick"] is not None:
            seen_quick[(entries[best]["size"], entries[best]["quick"])] = best
        for i in order[1:]:
            e = entries[i]
            r = fps.get(i, {})
            if e["quick"] is not None:
                kq = (e["size"], e["quick"])
                if kq in seen_quick:
                    action[i] = ("redundant", seen_quick[kq], "字节一致（快速指纹相同）")
                    continue
            if e["kind"] == "img":
                if r.get("ok"):
                    hit = None
                    for a in accepted:
                        if (entries[a]["kind"] == "img" and fps.get(a, {}).get("ok")
                                and dtight.find(i) == dtight.find(a)):
                            hit = a
                            break
                    if hit is not None:
                        rk = fps[hit]
                        hd = (r["dhash"] ^ rk["dhash"]).bit_count()
                        hp = (r["phash"] ^ rk["phash"]).bit_count()
                        action[i] = ("redundant", hit,
                                     f"同图变体（dHash {hd}/64≤{args.img_tight_dhash}，pHash {hp}/64≤{args.img_tight_phash}）")
                        continue
                action[i] = ("keep", i, "相似但超出“同图变体”紧阈值（可能不同拍摄/姿势/构图），保留")
                accepted.append(i)
            else:
                if r.get("ok"):
                    hit, cov_hit = None, 0.0
                    for a in accepted:
                        if entries[a]["kind"] != "vid" or not fps.get(a, {}).get("ok"):
                            continue
                        cov = _v_cov(r, fps[a])
                        if cov >= args.video_covered:
                            hit, cov_hit = a, cov
                            break
                    if hit is not None:
                        action[i] = ("redundant", hit,
                                     f"被覆盖 {cov_hit:.0%}（≥{args.video_covered:.0%}）")
                        continue
                action[i] = ("keep", i, f"相似但未被更优视频覆盖 ≥{args.video_covered:.0%}（不同剪辑/节选），保留")
                accepted.append(i)

        cq = Counter()
        for i in g:
            q = entries[i]["quick"]
            if q:
                cq[(entries[i]["size"], q)] += 1
        max_exact = max(cq.values(), default=0)
        is_exact = max_exact >= 2

        members = []
        n_red = 0
        for i in g:
            e = entries[i]
            r = fps.get(i, {})
            act, ref, why = action[i]
            if act == "redundant":
                n_red += 1
            ref_i = ref if act == "redundant" else best
            rr = fps.get(ref_i, {})
            diff = ""
            if e["kind"] == "img":
                if r.get("ok") and rr.get("ok"):
                    hd = (r["dhash"] ^ rr["dhash"]).bit_count()
                    hp = (r["phash"] ^ rr["phash"]).bit_count()
                    diff = f"dHash {hd}/64, pHash {hp}/64"
            else:
                if r.get("ok") and rr.get("ok"):
                    ma, mb = _video_pair_scores(r, rr, args.frame_dhash, args.frame_phash)
                    diff = f"帧匹配 {min(ma, mb):.0%}/{max(ma, mb):.0%}"
                elif r.get("ok"):
                    diff = f"时长 {r['dur']:.1f}s"
            members.append({
                "idx": i, "keeper": i == best, "action": act,
                "ref": entries[ref]["rel"] if act == "redundant" else None,
                "reason": why, "diff": diff,
            })
        members.sort(key=lambda m: (0 if m["action"] == "keeper" else (1 if m["action"] == "redundant" else 2),
                                    entries[m["idx"]]["rel"].casefold()))
        n_keep = len(g) - n_red
        if n_red and n_keep:
            relation = "重复+相似" if is_exact else "同图变体+相似"
        elif n_red:
            relation = "重复" if is_exact else "同图变体"
        else:
            relation = "相似"
        out_groups.append({
            "gid": "", "kind": kind, "relation": relation, "exact": is_exact,
            "keeper": best, "members": members,
            "redundant": n_red, "kept": n_keep,
            "score": max((entries[i]["size"] for i in g), default=0),
        })
    # 排序：有可清理副本的组优先，再按组内最大文件大小
    out_groups.sort(key=lambda g: (0 if g["redundant"] else 1, -g["score"], entries[g["keeper"]]["rel"].casefold()))
    for k, g in enumerate(out_groups, 1):
        g["gid"] = f"G{k:03d}"
    stats["groups"] = len(out_groups)
    stats["exact_result_groups"] = sum(1 for g in out_groups if g["exact"])
    stats["similar_only_groups"] = sum(1 for g in out_groups if not g["exact"])
    stats["redundant_groups"] = sum(1 for g in out_groups if g["redundant"])
    stats["redundant_files"] = sum(g["redundant"] for g in out_groups)
    stats["redundant_bytes"] = sum(
        entries[m["idx"]]["size"] for g in out_groups for m in g["members"] if m["action"] == "redundant")
    stats["similar_only_files"] = sum(
        1 for g in out_groups for m in g["members"] if m["action"] == "keep")
    stats["grouped_files"] = sum(len(g["members"]) for g in out_groups)
    mark("grouping")
    timings["total"] = round(time.perf_counter() - t_all, 3)
    stats["timings"] = timings

    write_outputs(args, root, outdir, entries, fps, out_groups, stats, errors, pool_note,
                  ffmpeg is not None, ffprobe is not None, workers)
    # 控制台摘要
    print(f"扫描完成：图片 {stats['images']}（成功 {stats['img_ok']}，失败 {stats['img_fail']}，低对比跳过 {stats['img_lowvar']}），"
          f"视频 {stats['videos']}（成功 {stats['vid_ok']}，失败 {stats['vid_fail']}，抽帧 {stats['video_frames']}）；"
          f"共 {human_size(stats['bytes_total'])}，用时 {timings['total']:.1f}s，进程 {workers}")
    print(f"  相似/重复组：{stats['groups']} 组（重复 {stats['exact_result_groups']}，仅相似 {stats['similar_only_groups']}），涉及 {stats['grouped_files']} 个文件")
    print(f"  可清理冗余副本：{stats.get('redundant_files', 0)} 个（约 {human_size(stats.get('redundant_bytes', 0))}）；"
          f"仅相似保留：{stats.get('similar_only_files', 0)} 个")
    print(f"  候选对：图片 {stats['img_candidates']}（命中 {stats['img_pairs_matched']}）；视频 {stats['vid_candidates']}（命中 {stats['vid_pairs_matched']}）")
    print(f"  耗时：枚举 {timings.get('enumerate', 0):.2f}s / 快速指纹 {timings.get('quick_exact', 0):.2f}s / "
          f"感知指纹 {timings.get('fingerprint', 0):.2f}s / 图片匹配 {timings.get('image_match', 0):.2f}s / 视频匹配 {timings.get('video_match', 0):.2f}s / 分组 {timings.get('grouping', 0):.2f}s")
    if pool_note:
        print(f"  警告：{pool_note}", file=sys.stderr)
    if stats["lsh_capped"] or stats["lsh_truncated_buckets"]:
        print(f"  警告：候选对达到上限/存在超大分桶被截断（截断桶 {stats['lsh_truncated_buckets']}），可调大 --max-candidates", file=sys.stderr)
    print(f"报告目录：{outdir}")
    for fn in ("sim_report.md", "sim_groups.csv", "sim_plan.json"):
        print(f"  - {os.path.join(outdir, fn)}")
    if stats.get("redundant_files"):
        print("")
        print("清理参考（本脚本只报告；确认“建议清理清单”后先预览、再加 --apply --yes 真正删除）：")
        print(f'  python simfind.py clean --plan "{os.path.join(outdir, "sim_plan.json")}"')
        print(f'  python simfind.py clean --plan "{os.path.join(outdir, "sim_plan.json")}" --apply --yes')
    return 0


# ------------------------------------------------------------------ output

def write_outputs(args, root, outdir, entries, fps, groups, stats, errors, pool_note, has_ff, has_ffp, workers):
    os.makedirs(outdir, exist_ok=True)
    ts = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
    plan = {
        "tool": "simfind", "schema": 1, "generated_at": ts, "root": root,
        "options": {
            "image_dhash": args.img_dhash, "image_phash": args.img_phash,
            "image_tight_dhash": args.img_tight_dhash, "image_tight_phash": args.img_tight_phash,
            "image_tight_aspect": args.img_tight_aspect,
            "video_frame_dhash": args.frame_dhash, "video_frame_phash": args.frame_phash,
            "video_frames": args.video_frames, "video_ratio": args.video_ratio,
            "video_covered": args.video_covered,
            "aspect_tol": args.aspect_tol, "workers": workers,
        },
        "summary": stats,
        "groups": [],
        "cleanup": [],
        "failed": [{"path": entries[i]["rel"], "kind": entries[i]["kind"],
                    "error": fps.get(i, {}).get("error", "")}
                   for i in sorted(fps) if not fps[i].get("ok")],
        "errors": [{"path": p, "error": e} for p, e in errors],
    }
    snap = {}
    for g in groups:
        ms = []
        for m in g["members"]:
            e = entries[m["idx"]]
            r = fps.get(m["idx"], {})
            snap[e["rel"]] = [e["size"], e["mtime_ns"]]
            ms.append({
                "rel": e["rel"], "kind": e["kind"], "size": e["size"],
                "mtime_ns": e["mtime_ns"], "keeper": m["keeper"],
                "action": m["action"], "reason": m["reason"], "ref": m["ref"],
                "diff": m["diff"],
                "width": r.get("w", 0), "height": r.get("h", 0), "duration": r.get("dur"),
                "dhash": f"{r.get('dhash', 0):016x}" if r.get("ok") and e["kind"] == "img" else "",
                "phash": f"{r.get('phash', 0):016x}" if r.get("ok") and e["kind"] == "img" else "",
                "frames": len(r.get("frames", [])) if e["kind"] == "vid" else 0,
            })
            if m["action"] == "redundant":
                plan["cleanup"].append({
                    "rel": e["rel"], "size": e["size"], "kind": e["kind"],
                    "group": g["gid"], "replace_by": m["ref"], "reason": m["reason"],
                })
        plan["groups"].append({
            "id": g["gid"], "kind": g["kind"], "relation": g["relation"],
            "keeper": entries[g["keeper"]]["rel"], "members": ms,
            "redundant": g.get("redundant", 0), "kept": g.get("kept", 0),
        })

    plan["snapshot"] = snap
    with open(os.path.join(outdir, "sim_plan.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)

    # CSV：每行一个成员，action ∈ keeper / redundant(可清理) / keep(相似保留)
    with open(os.path.join(outdir, "sim_groups.csv"), "w", newline="", encoding="utf-8-sig") as f:
        wr = csv.writer(f)
        wr.writerow(["group_id", "relation", "kind", "action", "rel_path", "size_bytes",
                     "width", "height", "duration_s", "dhash", "phash", "frames",
                     "diff_vs_ref", "reason", "replace_by"])
        for g in plan["groups"]:
            for m in g["members"]:
                wr.writerow([g["id"], g["relation"], g["kind"], m["action"],
                             m["rel"], m["size"], m["width"], m["height"],
                             "" if m["duration"] is None else f"{m['duration']:.2f}",
                             m["dhash"], m["phash"], m["frames"], m["diff"],
                             m["reason"], m["ref"] or ""])

    # Markdown
    w = []
    w.append("# 相似照片 / 视频扫描报告")
    w.append("")
    w.append(f"- 扫描根目录：{_md(root)}")
    w.append(f"- 生成时间：{ts}")
    w.append(f"- 文件：图片 {stats['images']}（成功 {stats['img_ok']}，失败 {stats['img_fail']}，低对比跳过 {stats['img_lowvar']}）；"
             f"视频 {stats['videos']}（成功 {stats['vid_ok']}，失败 {stats['vid_fail']}，抽帧 {stats['video_frames']}）；合计 {human_size(stats['bytes_total'])}")
    w.append(f"- 环境：CPU {os.cpu_count()} 逻辑核，进程 {workers}；Pillow+numpy 图片指纹；ffmpeg 视频抽帧（{args.video_frames} 帧/视频）；"
             f"精确快速指纹 {len([e for e in entries if e.get('quick')])} 个文件；"
             f"排除规则与 dedup 一致（隐藏文件跳过 {stats.get('hidden_skipped', 0)} 个；空文件跳过 {stats.get('zero_skipped', 0)} 个）")
    w.append(f"- 耗时：总计 {stats['timings'].get('total', 0):.2f}s（枚举 {stats['timings'].get('enumerate', 0):.2f}s / "
             f"快速指纹 {stats['timings'].get('quick_exact', 0):.2f}s / 感知指纹 {stats['timings'].get('fingerprint', 0):.2f}s / "
             f"图片匹配 {stats['timings'].get('image_match', 0):.2f}s / 视频匹配 {stats['timings'].get('video_match', 0):.2f}s）")
    w.append("")
    w.append("## 摘要")
    w.append("")
    w.append(f"- 相似/重复组：**{stats['groups']}** 组，涉及 **{stats['grouped_files']}** 个文件")
    w.append(f"- **可清理冗余副本：{stats.get('redundant_files', 0)} 个（约 {human_size(stats.get('redundant_bytes', 0))}）**"
             f"——同图变体（缩放/压缩/调色）或被更优视频覆盖（≥ {args.video_covered:.0%}）；见“建议清理清单”")
    w.append(f"- 仅相似、建议保留：{stats.get('similar_only_files', 0)} 个（不同拍摄姿势/场景、节选等，无法判为同一素材）")
    w.append(f"- 候选对：图片 {stats['img_candidates']}（通过 {stats['img_pairs_matched']}，其中同图紧匹配 {stats.get('img_tight_pairs', 0)}）；"
             f"视频 {stats['vid_candidates']}（通过 {stats['vid_pairs_matched']}）")
    w.append(f"- 判定：图片相似 dHash≤{args.img_dhash} 且 pHash≤{args.img_phash}；“同图变体（可清理）”要求更严的 dHash≤{args.img_tight_dhash} 且 pHash≤{args.img_tight_phash} 且宽高比差 ≤ {args.img_tight_aspect:.2f}；"
             f"视频抽 {args.video_frames} 帧，帧指纹 dHash≤{args.frame_dhash} 且 pHash≤{args.frame_phash}，相似要求双向帧匹配率 ≥ {args.video_ratio:.0%}，"
             f"“被覆盖可清理”要求某视频的帧 ≥ {args.video_covered:.0%} 能被更优视频找到")
    w.append("- 保留件选择：图片按 **分辨率像素 → 文件大小 → 目录更深 → 更早修改**；视频按 **时长更长 → 分辨率像素 → 大小 → 目录更深 → 更早修改**。")
    w.append("- 本报告只做**识别与建议**，不删除、不移动任何文件。确认“建议清理清单”后可执行："
             "`python simfind.py clean --plan <本报告目录>/sim_plan.json`（预览），"
             "确认无误再加 `--apply --yes` 真正删除（删除前逐个复核指纹/覆盖率与扫描快照）。")
    if pool_note:
        w.append(f"- 运行警告：{pool_note}")
    w.append("")
    w.append("## 建议清理清单（冗余副本）")
    w.append("")
    if not plan["cleanup"]:
        w.append("_未发现可判为冗余的副本（其余相似项均为“相似但保留”）。_")
        w.append("")
    else:
        w.append("| 组 | 可清理文件 | 大小 | 保留件（更优） | 原因 |")
        w.append("|---|---|---:|---|---|")
        for c in plan["cleanup"]:
            w.append(f"| {c['group']} | {_md(c['rel'])} | {human_size(c['size'])} | {_md(c['replace_by'])} | {c['reason']} |")
        w.append("")
    w.append("## 相似组列表")
    w.append("")
    if not groups:
        w.append("_未发现相似或重复的图片/视频。_")
        w.append("")
    limit = args.max_groups_md
    badge = {"keeper": "**建议保留**", "redundant": "可清理", "keep": "相似保留"}
    for g in plan["groups"][:limit]:
        kind_txt = {"img": "图片", "vid": "视频", "mixed": "混合"}[g["kind"]]
        w.append(f"### {g['id']} · {kind_txt} · {g['relation']} · {len(g['members'])} 个文件"
                 f"（可清理 {g.get('redundant', 0)}）")
        w.append("")
        w.append("| 处置 | 文件 | 大小 | 尺寸 / 时长 | 与参照件差异 | 说明 |")
        w.append("|---|---|---:|---|---|---|")
        for m in g["members"]:
            if m["kind"] == "img":
                dims = f"{m['width']}×{m['height']}" if m["width"] else "—"
            else:
                dims = f"{m['duration']:.1f}s" if m["duration"] is not None else "—"
            w.append(f"| {badge.get(m['action'], m['action'])} | {_md(m['rel'])} | {human_size(m['size'])} | "
                     f"{dims} | {m['diff'] or '—'} | {m['reason'] or '—'} |")
        w.append("")
    if len(plan["groups"]) > limit:
        w.append(f"_另有 {len(plan['groups']) - limit} 组未在报告中展开，完整列表见 sim_groups.csv 与 sim_plan.json。_")
        w.append("")
    fails = plan["failed"]
    if fails:
        w.append("## 无法解析的文件")
        w.append("")
        w.append(f"共 {len(fails)} 个（明细见 sim_plan.json 的 failed）。常见原因：HEIC 需安装 pillow-heif；损坏/加密文件；无可用视频帧。")
        w.append("")
        for f in fails[:30]:
            w.append(f"- {_md(f['path'])}：{f['error']}")
        if len(fails) > 30:
            w.append(f"- … 另有 {len(fails) - 30} 个")
        w.append("")
    w.append("## 局限与说明")
    w.append("")
    w.append("- 图片：相似阈值用于“同场景/连拍/裁剪/调色”；只有同时满足更严的“同图变体”阈值（dHash≤%d、pHash≤%d、宽高比几乎相同）才判为可清理的同一张图的不同版本（缩放/压缩/调色）；不同姿势/构图只标“相似保留”。"
             % (args.img_tight_dhash, args.img_tight_phash))
    w.append("- 图片保留件优先分辨率像素数（删除低分辨率副本），其次文件大小、目录更深（分类更完善）、更早修改。")
    w.append("- 视频：抽帧相似度决定是否同组；“被覆盖 ≥ %d%%”才判为可清理副本，保留件优先时长更长（完整版），其次分辨率、大小、目录更深。" % round(args.video_covered * 100))
    w.append("- 视频按时间比例抽帧（10%%…90%%），不做音频指纹、不做逐帧全量解码；剪掉中段/片头后可能仍判相似（保留件更长，被剪短的会被标可清理，请人工确认）。")
    w.append("- 结果仅供人工确认；删除前请自行复核（可先看 sim_groups.csv 的 action 列）。")
    w.append("")
    with open(os.path.join(outdir, "sim_report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(w))


# ------------------------------------------------------------------ clean

def _blake_full(path: str) -> str:
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _snap_reason(snap: dict, root: str, rel: str) -> str | None:
    ent = snap.get(rel) if snap else None
    if not ent:
        return None
    p = os.path.join(root, rel)
    try:
        st = os.stat(p)
    except OSError as e:
        return f"文件不存在或无法访问（{e}）"
    if st.st_size != ent[0] or st.st_mtime_ns != ent[1]:
        return "扫描后已修改（快照不匹配），请重新运行 simfind"
    return None


def _verify_clean_item(c: dict, root: str, snap: dict, opts: dict, ffmpeg, ffprobe,
                       img_ns, vid_ns) -> tuple[bool, str]:
    """删除前复核一条可清理记录：快照未变 + 重新验证同图/覆盖/字节一致。"""
    rel, keeper = c["rel"], c["replace_by"]
    if not keeper:
        return False, "缺少对应保留件，跳过后请重新运行 simfind"
    for rr in (rel, keeper):
        why = _snap_reason(snap, root, rr)
        if why:
            return False, f"{rr}：{why}"
    p1 = os.path.join(root, rel)
    p2 = os.path.join(root, keeper)
    if not (os.path.isfile(p1) and os.path.isfile(p2)):
        return False, "文件不存在（可能已处理），请重新运行 simfind"
    reason = c.get("reason", "")
    if "字节一致" in reason:
        try:
            if _blake_full(p1) != _blake_full(p2):
                return False, "全文哈希已不一致"
        except OSError as e:
            return False, f"读取失败：{e}"
        return True, "ok"
    if c.get("kind") == "img":
        fa = image_fp(p1, os.path.splitext(rel)[1].casefold(), ffmpeg)
        fb = image_fp(p2, os.path.splitext(keeper)[1].casefold(), ffmpeg)
        if not (fa.get("ok") and fb.get("ok")):
            return False, "图片指纹重算失败"
        if _img_is_tight(None, img_ns, fa, fb):
            return True, "ok"
        return False, "重算指纹后不再满足“同图变体”紧阈值"
    fa = video_fp(p1, os.path.splitext(rel)[1].casefold(), ffmpeg, ffprobe, vid_ns.video_frames)
    fb = video_fp(p2, os.path.splitext(keeper)[1].casefold(), ffmpeg, ffprobe, vid_ns.video_frames)
    if not (fa.get("ok") and fb.get("ok")):
        return False, "视频抽帧重算失败"
    cov = _video_pair_scores(fa, fb, vid_ns.frame_dhash, vid_ns.frame_phash)[0]
    if cov >= vid_ns.video_covered:
        return True, "ok"
    return False, f"重算覆盖率为 {cov:.0%}，低于阈值 {vid_ns.video_covered:.0%}"


def cmd_clean(args) -> int:
    """按 sim_plan.json 的 cleanup 删除冗余副本：默认只预览；--apply --yes 才真正删除（不可恢复）。"""
    try:
        with open(args.plan, "r", encoding="utf-8") as f:
            plan = json.load(f)
    except OSError as e:
        print(f"错误：无法读取 plan：{e}", file=sys.stderr)
        return 2
    root = plan.get("root") or ""
    if not os.path.isdir(root):
        print(f"错误：扫描根目录不存在：{root}", file=sys.stderr)
        return 2
    cleanup = plan.get("cleanup", [])
    if not cleanup:
        print("没有可清理的冗余副本（sim_plan.json 的 cleanup 为空）。")
        return 0
    total = sum(int(c.get("size", 0)) for c in cleanup)
    if not (args.apply and args.yes):
        print(f"预览（未改动任何文件）：将永久删除 {len(cleanup)} 个可清理副本，约释放 {human_size(total)}（不可恢复）")
        for c in cleanup[:80]:
            print(f"  {c['rel']}  ← 保留 {c['replace_by']}  [{c['reason']}]")
        if len(cleanup) > 80:
            print(f"  ... 另有 {len(cleanup) - 80} 个（完整见 sim_plan.json 的 cleanup / sim_groups.csv 的 action=redundant）")
        print("删除前会逐个复核：扫描快照未变 + 重新验证同图紧阈值 / 帧覆盖率 / 全文哈希，不通过的跳过。")
        print("确认无误后追加 --apply --yes 才会真正删除。")
        return 0

    opts = plan.get("options", {})
    img_ns = argparse.Namespace(
        img_tight_dhash=int(opts.get("image_tight_dhash", 4)),
        img_tight_phash=int(opts.get("image_tight_phash", 6)),
        img_tight_aspect=float(opts.get("image_tight_aspect", 0.05)),
    )
    vid_ns = argparse.Namespace(
        video_frames=int(opts.get("video_frames", 5)),
        frame_dhash=int(opts.get("video_frame_dhash", 12)),
        frame_phash=int(opts.get("video_frame_phash", 16)),
        video_covered=float(opts.get("video_covered", 0.8)),
    )
    ffmpeg, ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")
    snap = plan.get("snapshot", {})
    cpu = os.cpu_count() or 4
    workers = args.workers if args.workers > 0 else max(1, min(16, cpu))

    def work(c):
        try:
            ok, why = _verify_clean_item(c, root, snap, opts, ffmpeg, ffprobe, img_ns, vid_ns)
        except Exception as e:  # noqa: BLE001
            ok, why = False, f"{type(e).__name__}: {e}"
        return c, ok, why

    verified = []
    if workers > 1 and len(cleanup) >= 4:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(work, cleanup))
    else:
        results = [work(c) for c in cleanup]

    ts = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
    log_dir = os.path.join(root, ".simfind")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"deleted-{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
    log = {"tool": "simfind", "mode": "delete", "created_at": ts, "root": root, "entries": []}
    deleted = skipped = 0
    freed = 0
    for c, ok, why in results:
        if not ok:
            skipped += 1
            print(f"  跳过：{c['rel']}（{why}）")
            continue
        p = os.path.join(root, c["rel"])
        try:
            sz = os.path.getsize(p)
            os.unlink(p)
        except OSError as e:
            skipped += 1
            print(f"  跳过：{c['rel']}（删除失败：{e}）")
            continue
        log["entries"].append({"rel": c["rel"], "size": sz, "replace_by": c["replace_by"],
                               "kind": c.get("kind"), "reason": c.get("reason"),
                               "deleted_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds")})
        deleted += 1
        freed += sz
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=2)
    print(f"已永久删除 {deleted} 个可清理副本，释放 {human_size(freed)}；跳过 {skipped} 个")
    print(f"删除日志：{log_path}")
    print("删除不可恢复；如需撤销只能从备份/回收站恢复。建议随后重新运行 simfind 复核。")
    return 0 if skipped == 0 else 1


def build_clean_parser():
    p = argparse.ArgumentParser(
        prog="simfind.py clean",
        description="按 sim_plan.json 的 cleanup 清单删除可清理副本（默认只预览；删除前逐个复核指纹与快照）",
    )
    p.add_argument("--plan", required=True, help="simfind 生成的 sim_plan.json 路径")
    p.add_argument("--apply", action="store_true", help="真正执行删除（必须与 --yes 同时给出）")
    p.add_argument("--yes", action="store_true", help="确认删除（不可恢复）")
    p.add_argument("--workers", type=int, default=0, help="复核并发线程数（默认 min(16, CPU)）")
    return p


def build_parser():
    p = argparse.ArgumentParser(
        prog="simfind.py",
        description="相似照片/视频扫描（只读）：感知哈希 + 视频抽帧指纹 + LSH 召回 + 聚类分组",
    )
    p.add_argument("root", help="要扫描的目录")
    p.add_argument("-o", "--out", default=None, help="报告输出目录（默认 <root>/.simfind/<时间戳>）")
    p.add_argument("--workers", "--jobs", dest="workers", type=int, default=0,
                   help="指纹计算进程数（与 dedup 的 --workers 同名同义：默认 min(24, CPU)；1=串行）")
    p.add_argument("--skip-hidden", action="store_true", help="跳过隐藏文件/点文件（与 dedup 同选项）")
    p.add_argument("--no-default-excludes", action="store_true",
                   help="不启用默认排除（.git/.dupfind/.simfind/~$* 等，与 dedup 同选项）")
    p.add_argument("--exclude-dir", action="append", default=[], help="额外排除的目录名（可重复）")
    p.add_argument("--exclude-glob", action="append", default=[], help="额外排除的文件/目录名通配符（可重复）")
    p.add_argument("--video-frames", type=int, default=5, help="每个视频抽帧数（默认 5）")
    p.add_argument("--img-dhash", type=int, default=10, help="图片 dHash 汉明距离阈值（默认 10/64）")
    p.add_argument("--img-phash", type=int, default=12, help="图片 pHash 汉明距离阈值（默认 12/64）")
    p.add_argument("--frame-dhash", type=int, default=12, help="视频帧 dHash 匹配阈值（默认 12/64）")
    p.add_argument("--frame-phash", type=int, default=16, help="视频帧 pHash 匹配阈值（默认 16/64）")
    p.add_argument("--video-ratio", type=float, default=0.6, help="视频相似要求的双向帧匹配率下限（默认 0.6）")
    p.add_argument("--video-covered", type=float, default=0.8,
                   help="视频“被覆盖”阈值：某视频的帧 ≥ 该比例能在更优视频中找到 → 判为冗余副本可清理（默认 0.8）")
    p.add_argument("--img-tight-dhash", type=int, default=4,
                   help="图片“同图变体（可清理）”紧阈值：dHash 汉明距离 ≤ 该值（默认 4；更严，避免把姿势略变的连拍当同图）")
    p.add_argument("--img-tight-phash", type=int, default=6,
                   help="图片“同图变体（可清理）”紧阈值：pHash 汉明距离 ≤ 该值（默认 6）")
    p.add_argument("--img-tight-aspect", type=float, default=0.05,
                   help="图片“同图变体”的宽高比 log 差容限（默认 0.05，超过则只算相似不判同图）")
    p.add_argument("--aspect-tol", type=float, default=0.30, help="图片宽高比 log 差容忍（默认 0.30）")
    p.add_argument("--max-candidates", type=int, default=6_000_000, help="LSH 候选对上限（默认 600 万）")
    p.add_argument("--max-groups-md", type=int, default=500, help="报告 Markdown 最多展开的组数（默认 500）")
    return p


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "clean":
        args = build_clean_parser().parse_args(argv[1:])
        return cmd_clean(args)
    args = build_parser().parse_args(argv)
    return cmd_scan(args)


if __name__ == "__main__":
    sys.exit(main())

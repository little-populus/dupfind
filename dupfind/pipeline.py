"""扫描流水线：枚举 → 精确去重聚类 → 名称相似 → 内容模糊证据 → 关系判定。"""
from __future__ import annotations

import fnmatch
import os
import re
import stat
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import combinations
from typing import Optional

from . import content as ct
from . import namematch as nm

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".svn", ".hg", ".workbuddy", ".dupfind", ".dupfind_quarantine",
    ".simfind", ".simfind_quarantine",
    "__pycache__", "node_modules", ".venv", "venv", "$recycle.bin",
    "system volume information", ".trash", ".trashes", "#recycle", "lost+found",
}
DEFAULT_EXCLUDE_GLOBS = [
    "~$*", "~wrl*.tmp", ".~lock.*#", "*.crdownload", "*.part",
    "thumbs.db", "desktop.ini", ".ds_store",
]

# 关系标签
LBL_RESAVED = "RESAVED"            # 字节不同、抽取文本完全一致（如重新保存过的 docx）
LBL_NEAR = "NEAR_VERSION"          # 内容高度重叠（分块或文本层面）
LBL_PARTIAL = "PARTIAL_OVERLAP"    # 内容中度重叠，需人工审阅
LBL_NAME_KEY = "NAME_COLLISION"    # 规范化文件名相同但内容不同
LBL_NAME_SIM = "NAME_SIMILAR"      # 文件名相近但内容不同
LBL_SUSPECT_HIGH = "SUSPECT_HIGH"            # 名称高度相似 + 字节数一致（未哈希）：几乎确定，默认报告输出
LBL_SUSPECT_LIKELY = "SUSPECT_LIKELY"        # 名称较近(≥name_sim) + 字节数一致（未哈希）：疑似，默认报告输出
LBL_SUSPECT_POTENTIAL = "SUSPECT_POTENTIAL"  # 仅字节数一致但名称不相似 / 仅视频元数据一致：潜在，默认报告隐藏

_LABEL_RANK = {LBL_SUSPECT_POTENTIAL: 1, LBL_NAME_SIM: 2, LBL_NAME_KEY: 2,
               LBL_SUSPECT_LIKELY: 3, LBL_SUSPECT_HIGH: 4, LBL_PARTIAL: 4,
               LBL_NEAR: 5, LBL_RESAVED: 6}

_BACKUP_DIR_EXACT = {"old", "bak", "copy", "dup", "backup", "copies", "archive", "trash"}
_BACKUP_DIR_SUB = ("backup", "备份", "归档", "副本", "回收站", "历史版本", "archive")


@dataclass
class FileRec:
    idx: int
    path: str
    rel: str
    size: int
    mtime_ns: int
    depth: int
    ext: str
    stem: str
    name_key: str
    name_raw: str
    clean_name: bool
    dev: int
    ino: int
    nlink: int
    is_hidden: bool
    quick: Optional[str] = None
    full: Optional[str] = None
    chunk_mode: Optional[str] = None
    chunk_sketch: Optional[tuple] = None
    chunk_n: int = 0
    chunk_complete: bool = True
    text_hash: Optional[str] = None
    text_sketch: Optional[tuple] = None
    text_n: int = 0
    text_complete: bool = True
    dhash: Optional[int] = None
    img_w: int = 0
    img_h: int = 0
    vmeta: Optional[dict] = None      # ffprobe 视频元数据 {dur,w,h,codec,fps}
    dur: Optional[float] = None       # 视频时长（秒）：内置 MP4 解析或 ffprobe
    fast_path: bool = False           # 快速通道：视频/大文件不做任何哈希与内容分析，只按“名称+大小”归类
    error: Optional[str] = None


@dataclass
class ScanOptions:
    name_sim: float = 0.72
    near_jaccard: float = 0.60
    near_overlap: float = 0.80
    partial_jaccard: float = 0.30
    partial_overlap: float = 0.50
    resave_text_jaccard: float = 0.70
    img_near_hamming: int = 8       # 图片 dHash 汉明距离 ≤ 8（相似度 ≥ 0.875）→ 判为视觉同源
    img_partial_hamming: int = 16   # 汉明距离 ≤ 16 → 需人工确认
    hash_algo: str = "auto"         # auto | b2-128 | xxh3-128
    size_review: str = "all"        # all | off —— 未哈希文件的“高度疑似/疑似/潜在一致”筛查
    include_keep: bool = False      # 默认报告只输出“可删除/高置信”项；True 才附加输出“建议保留/低优先级”项
    suspect_high_name_sim: float = 0.85   # “名称高度相似”阈值（归一化名称相同按 1.0 计）
    skip_hash_min: int = 64 * 1024 * 1024  # 非视频文件 ≥ 该大小走快速通道（不哈希）；0 = 不按大小跳过
    video_fast: bool = True         # 视频扩展名一律走快速通道（不哈希、不分块），只做名称+大小归类
    video_duration: str = "auto"    # auto（默认）：候选视频读取时长（MP4 内置解析，其他/失败用 ffprobe）；off 关闭
    video_dur_tol: float = 0.05     # 时长“严格一致”的容差（秒）：仅容忍容器取整误差，不再有相对容差
    video_probe: str = "off"        # off（默认）| auto：ffprobe 读取所有视频时长/分辨率/编码
    video_max_bucket: int = 40      # 同元数据桶内最多两两配对数量
    chunk_max_size: int = 64 * 1024 * 1024   # 其余候选文件的内容分块上限
    fuzzy_scope: str = "candidates"   # off | candidates | all
    max_fuzzy_size: int = 1 << 30
    shortlist_size: int = 150
    max_name_pairs: int = 300_000
    jobs: int = 0       # 精确哈希的线程数；0 = 自动（min(16, CPU)）
    workers: int = 0    # 内容模糊分析的进程数；0 = 自动（候选足够多时按 CPU 启动），1 = 关闭多进程，N = 指定
    skip_hidden: bool = False
    no_default_excludes: bool = False
    extra_exclude_dirs: tuple = ()
    extra_exclude_globs: tuple = ()
    k_sketch: int = 256


@dataclass
class Edge:
    a: int
    b: int
    label: str
    name_sim: float = 0.0
    key_eq: bool = False
    same_ext: bool = True
    jaccard: Optional[float] = None
    overlap: Optional[float] = None
    text_jaccard: Optional[float] = None
    text_equal: bool = False
    image_sim: Optional[float] = None
    video_match: bool = False
    video_note: str = ""
    duration_eq: Optional[bool] = None
    dur_note: str = ""


@dataclass
class ExactCluster:
    cid: str
    hash: str
    size: int
    members: list
    keeper: int
    redundant: list
    hardlinked: list
    keeper_reasons: list


@dataclass
class ReviewGroup:
    gid: str
    kind: str
    items: list
    edges: list
    keeper: int = -1


@dataclass
class ScanResult:
    root: str
    files: list
    options: ScanOptions
    exact: list
    resaved: list
    near: list
    partial: list
    suspect_high: list
    suspect_likely: list
    suspect_potential: list
    name_groups: list
    empty: list
    skipped: list
    errors: list
    stats: dict


# ------------------------------------------------------------------ utils

def _glob(name: str, pat: str) -> bool:
    return fnmatch.fnmatchcase(name.casefold(), pat.casefold())


def _in_backup_dir(rel: str) -> bool:
    d = os.path.dirname(rel)
    if not d:
        return False
    for part in re.split(r"[\\/]+", d):
        p = part.casefold()
        if p in _BACKUP_DIR_EXACT:
            return True
        if any(tok in p for tok in _BACKUP_DIR_SUB):
            return True
    return False


class _DSU:
    def __init__(self, ids):
        self.p = {i: i for i in ids}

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


# ------------------------------------------------------------------ enumerate

def enumerate_files(root: str, opts: ScanOptions):
    files: list[FileRec] = []
    skipped: list[tuple[str, str]] = []
    errors: list[tuple[str, str]] = []
    excl_dirs = set() if opts.no_default_excludes else set(DEFAULT_EXCLUDE_DIRS)
    excl_dirs |= {d.casefold() for d in opts.extra_exclude_dirs}
    globs = ([] if opts.no_default_excludes else list(DEFAULT_EXCLUDE_GLOBS)) + list(opts.extra_exclude_globs)

    stack = [(root, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name.casefold())
        except OSError as e:
            errors.append((d, f"{type(e).__name__}: {e}"))
            continue
        subdirs = []
        for ent in entries:
            name = ent.name
            try:
                is_sym = ent.is_symlink() or (hasattr(ent, "is_junction") and ent.is_junction())
                is_dir = ent.is_dir(follow_symlinks=False)
            except OSError as e:
                errors.append((ent.path, str(e)))
                continue
            if is_sym:
                skipped.append((ent.path, "符号链接/联接点"))
                continue
            if is_dir:
                if name.casefold() in excl_dirs:
                    skipped.append((ent.path, "排除目录"))
                    continue
                if any(_glob(name, pat) for pat in globs):
                    skipped.append((ent.path, "排除规则"))
                    continue
                subdirs.append((ent.path, depth + 1))
                continue
            if any(_glob(name, pat) for pat in globs):
                skipped.append((ent.path, "临时/锁定/系统文件规则"))
                continue
            try:
                # DirEntry.stat 在 Windows 上拿不到真实的 ino/nlink，必须对路径完整 stat
                st = os.stat(ent.path, follow_symlinks=False)
            except OSError as e:
                errors.append((ent.path, str(e)))
                continue
            if not stat.S_ISREG(st.st_mode):
                skipped.append((ent.path, "非普通文件"))
                continue
            hidden_attr = bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 2))
            hidden = name.startswith(".") or hidden_attr
            if hidden and opts.skip_hidden:
                skipped.append((ent.path, "隐藏文件"))
                continue
            ext = os.path.splitext(name)[1].casefold()
            stem = name[:-len(ext)] if ext else name
            files.append(FileRec(
                idx=len(files), path=ent.path, rel=os.path.relpath(ent.path, root),
                size=st.st_size, mtime_ns=st.st_mtime_ns, depth=depth, ext=ext, stem=stem,
                name_key=nm.normalize_stem(stem), name_raw=name,
                clean_name=nm.name_is_canonical(stem),
                dev=getattr(st, "st_dev", 0), ino=getattr(st, "st_ino", 0),
                nlink=getattr(st, "st_nlink", 1), is_hidden=hidden,
            ))
        # 倒序压栈，保证按名称顺序深度优先遍历
        stack.extend(reversed(subdirs))
    return files, skipped, errors


# ------------------------------------------------------------------ keeper

def choose_keeper(members: list[FileRec]):
    """挑选“最应该保留”的那一份，返回 (keeper_rec, reasons)。

    保留原则：**目录层级更深者优先保留**——层级越深说明分类越完善，浅层（尤其根目录）
    的副本才是应清理的那一份。仅当层级相同时，再比较文件名规范度、修改时间、备份/隐藏等信号。
    """
    order = sorted(members, key=lambda r: (r.mtime_ns, r.rel.casefold()))
    rank = {r.idx: i for i, r in enumerate(order)}
    best = None
    best_key = None
    best_reasons = None
    for r in members:
        score = 0
        reasons = []
        # 主判据：目录层级（不进入 score，直接作为排序主键，见下方 key）
        reasons.append([r.depth, f"目录层级 {r.depth} 层：越深分类越完善，优先保留（浅层副本优先清理）"])
        if r.clean_name:
            score += 40
            reasons.append([40, "文件名规范：无副本/版本/序号等噪声标记"])
        else:
            reasons.append([0, "文件名含副本/版本/序号等噪声标记"])
        rk = rank[r.idx]
        if rk == 0:
            score += 12
            reasons.append([12, "修改时间最早，更可能是原始件"])
        elif rk == 1:
            score += 6
            reasons.append([6, "修改时间次早"])
        if r.ext in (".bak", ".old", ".tmp", ".orig", ".backup"):
            score -= 30
            reasons.append([-30, "备份/临时扩展名"])
        if _in_backup_dir(r.rel):
            score -= 20
            reasons.append([-20, "位于备份/归档类目录"])
        if r.is_hidden:
            score -= 15
            reasons.append([-15, "隐藏文件"])
        key = (r.depth, score, -len(r.rel))
        if best_key is None or key > best_key or (key == best_key and r.rel.casefold() < best.rel.casefold()):
            best_key, best, best_reasons = key, r, reasons
    return best, best_reasons


# ------------------------------------------------------------------ helpers

def _run(recs, fn, jobs: int):
    if not recs:
        return
    def work(r):
        if r.error:
            return
        try:
            fn(r)
        except Exception as e:  # noqa: BLE001 - 记录到文件级错误
            r.error = f"{type(e).__name__}: {e}"
    if jobs <= 1 or len(recs) < 4:
        for r in recs:
            work(r)
        return
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        list(ex.map(work, recs))


def _lsh_pairs(recs, k: int, bands: int = 64, rows: int = 4, bucket_cap: int = 100):
    """对完整的 KMV 草图做 one-permutation 式分段 banding，召回内容相近的候选对。"""
    out: set[tuple[int, int]] = set()
    for b in range(bands):
        lo, hi = b * rows, (b + 1) * rows
        buckets: dict[tuple, list[int]] = defaultdict(list)
        for r in recs:
            sk = r.chunk_sketch
            if not sk or len(sk) < k or r.chunk_mode is None:
                continue
            buckets[(r.chunk_mode, tuple(sk[lo:hi]))].append(r.idx)
        for ids in buckets.values():
            if 1 < len(ids) <= bucket_cap:
                for a, c in combinations(ids, 2):
                    out.add((a, c) if a < c else (c, a))
    return out


def _classify(size_a: int, size_b: int, name_sim: float, key_eq: bool,
              jac, ov, tj, teq, img, vmatch: bool, same_ext: bool,
              unverified: bool, dur_eq, opts: ScanOptions,
              is_video: bool = False) -> Optional[str]:
    """判定一对文件的关系。

    unverified=True 表示至少一方走了快速通道（视频/大文件，未做任何哈希）：
    此时才允许输出“高度疑似 / 疑似 / 潜在一致”启发式结论；若双方都已哈希，
    哈希不同即证明内容不同，绝不标成“疑似一致”。

    快速通道且字节数**严格相等**时才进入多维判断（名称相似度 + 视频时长严格一致）：
      名称：同名或 ≥0.85 记 2 分；0.72~0.85 记 1 分；否则 0 分
      时长（仅视频）：严格一致（|Δ| ≤ video_dur_tol，默认 0.05s）记 1 分；
                     **明确不一致则全程不进入疑似**（长度不同即不是同一段视频）；
                     视频时长未知（读取失败/一方缺失）时最高只到“疑似”，不能判高度疑似
      ≥2 分 → 高度疑似 HIGH；1 分 → 疑似 LIKELY；0 分 → 潜在 POTENTIAL（默认隐藏）
    """
    if teq and same_ext:
        return LBL_RESAVED          # 同格式重存；跨格式（如 docx↔pdf）正文一致归入“同源版本”
    if tj is not None and tj >= opts.resave_text_jaccard:
        return LBL_NEAR
    if jac is not None and (jac >= opts.near_jaccard or (ov is not None and ov >= opts.near_overlap)):
        return LBL_NEAR
    if img is not None and img >= 1.0 - opts.img_near_hamming / 64.0:
        return LBL_NEAR
    size_eq = size_a == size_b
    high_name = key_eq or name_sim >= opts.suspect_high_name_sim
    partial = ((jac is not None and jac >= opts.partial_jaccard)
               or (ov is not None and ov >= opts.partial_overlap)
               or (tj is not None and tj >= 0.5)
               or (img is not None and img >= 1.0 - opts.img_partial_hamming / 64.0))
    if partial:
        return LBL_PARTIAL
    if not unverified:
        # 双方都做过哈希/内容指纹：哈希不同即内容不同，只按名称关系归类，不进“疑似一致”
        if key_eq:
            return LBL_NAME_KEY
        if name_sim >= opts.name_sim:
            return LBL_NAME_SIM
        return None
    # 时长严格不一致：长度不同即不是同一段视频，不进入任何“疑似一致”类别
    if size_eq and dur_eq is not False and opts.size_review != "off":
        name_pts = 2 if high_name else (1 if name_sim >= opts.name_sim else 0)
        if is_video and dur_eq is None:
            score = min(1, name_pts)        # 视频长度无法确认：封顶“疑似”
        else:
            score = name_pts + (1 if dur_eq else 0)
        if score >= 2:
            return LBL_SUSPECT_HIGH
        if score == 1:
            return LBL_SUSPECT_LIKELY
    if vmatch:
        return LBL_SUSPECT_POTENTIAL if opts.size_review != "off" else None
    if key_eq:
        return LBL_NAME_KEY
    if name_sim >= opts.name_sim:
        return LBL_NAME_SIM
    if size_eq and dur_eq is not False and opts.size_review != "off":
        return LBL_SUSPECT_POTENTIAL
    return None


def _edge_strength(e: Edge):
    content = max(x for x in (e.jaccard or 0.0, e.overlap or 0.0, e.text_jaccard or 0.0,
                              e.image_sim or 0.0, 0.5 if e.video_match else 0.0,
                              0.25 if e.duration_eq else 0.0))
    return (_LABEL_RANK[e.label], content, e.name_sim)


def _video_meta_match(va: dict, vb: dict, tol: float = 0.05):
    """判断两段视频是否“时长严格一致 + 分辨率相同或同宽高比（缩放/转码）”。返回 (bool, 说明)。

    tol 仅容忍容器取整误差（默认 0.05 秒），不再有百分比相对容差：相差 1 秒即不算一致。
    """
    da, db = va.get("dur", 0) or 0, vb.get("dur", 0) or 0
    wa, ha = va.get("w", 0) or 0, va.get("h", 0) or 0
    wb, hb = vb.get("w", 0) or 0, vb.get("h", 0) or 0
    if min(da, db, wa, ha, wb, hb) <= 0:
        return False, ""
    if abs(da - db) > tol:
        return False, ""
    same_res = (wa, ha) == (wb, hb)
    if not same_res:
        aa, ab = wa / ha, wb / hb
        if abs(aa - ab) > 0.02 * max(aa, ab):
            return False, ""
    dur_txt = f"{min(da, db):.1f}s" if abs(da - db) < 0.05 else f"{da:.1f}s/{db:.1f}s"
    res_txt = f"{wa}×{ha}" if same_res else f"{wa}×{ha}→{wb}×{hb}"
    codec = va.get("codec") or vb.get("codec") or ""
    return True, f"{dur_txt} {res_txt}" + (f" {codec}" if codec else "")


def _build_groups(edge_list, labels, dsu, prefix, kind, files):
    by_root: dict[int, list[Edge]] = defaultdict(list)
    for e in edge_list:
        if e.label in labels:
            by_root[dsu.find(e.a)].append(e)
    ordered = sorted(by_root.values(), key=lambda es: min(files[e.a].rel.casefold() for e in es))
    groups = []
    for n, es in enumerate(ordered, 1):
        items = sorted({x for e in es for x in (e.a, e.b)})
        groups.append(ReviewGroup(
            gid=f"{prefix}{n:03d}", kind=kind, items=items,
            edges=sorted(es, key=lambda e: (files[e.a].rel.casefold(), files[e.b].rel.casefold())),
        ))
    return groups


# ------------------------------------------------------------------ 内容分析（可多进程）

def _analyze_candidate(task):
    """在子进程或主进程中分析单个候选文件：分块草图 + 文档文本指纹 + 图片 dHash + 视频元数据。

    顶层函数，供 ProcessPoolExecutor 在子进程中调用（Windows spawn 需要可导入）。
    task = (idx, path, size, ext, k, want_chunks, want_text, want_image, want_video, want_duration)
    """
    idx, path, size, ext, k, want_chunks, want_text, want_image, want_video, want_duration = task
    out = {"idx": idx}
    if want_chunks:
        try:
            mode, hashes = ct.chunk_hashes(path, size)
            sk, cnt, complete = ct.make_sketch(hashes, k)
        except Exception as e:  # noqa: BLE001 - 文件级错误随结果返回
            out.update(ok=False, error=f"{type(e).__name__}: {e}")
            return out
        out.update(ok=True, mode=mode, sketch=sk, n=cnt, complete=complete)
    else:
        out["ok"] = True
    if want_text:
        try:
            txt = ct.extract_text(path, ext)
            if txt:
                th, tsk, tn, tc = ct.text_fingerprint(txt, k)
                out.update(text_hash=th, text_sketch=tsk, text_n=tn, text_complete=tc)
        except Exception:  # noqa: BLE001 - 文本抽取失败不影响主流程
            pass
    if want_image:
        try:
            got = ct.image_dhash(path, size)
            if got:
                out.update(dhash=got[0], img_w=got[1], img_h=got[2])
        except Exception:  # noqa: BLE001
            pass
    if want_video or want_duration:
        if want_video:
            try:
                vm = ct.probe_video(path)
                if vm:
                    out["vmeta"] = vm
                    if vm.get("dur"):
                        out["dur"] = vm["dur"]
            except Exception:  # noqa: BLE001
                pass
        if want_duration and "dur" not in out:
            try:
                d = ct.video_duration(path, ext)
                if d:
                    out["dur"] = d
            except Exception:  # noqa: BLE001
                pass
    return out


def _analyze_all(tasks, workers: int):
    """并行分析候选文件；返回 (results_by_idx, note)。

    进程池不可用（受限环境、交互式解释器未加 __main__ 保护等）时自动回退串行，
    已完成的子任务不会重复计算，最终结果与并行一致（按 idx 对齐）。
    """
    done: dict[int, dict] = {}
    note = None
    if workers > 1 and len(tasks) >= 2:
        try:
            import multiprocessing as mp
            ctx = mp.get_context("spawn") if os.name == "nt" else None
            chunk = max(1, len(tasks) // (workers * 8))
            with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
                for res in ex.map(_analyze_candidate, tasks, chunksize=chunk):
                    done[res["idx"]] = res
        except Exception as e:  # noqa: BLE001
            note = f"进程池不可用，已回退串行：{type(e).__name__}: {e}"
    for t in tasks:
        if t[0] not in done:
            done[t[0]] = _analyze_candidate(t)
    return done, note


# ------------------------------------------------------------------ 名称评分（可多进程）

_NAME_KEYS = None
_NAME_MIN_SIM = 0.72


def _name_score_init(keys, min_sim):
    global _NAME_KEYS, _NAME_MIN_SIM
    _NAME_KEYS = keys
    _NAME_MIN_SIM = min_sim


def _name_score_chunk(pairs):
    keys = _NAME_KEYS
    ms = _NAME_MIN_SIM
    out = []
    for i, j in pairs:
        sim = nm.name_similarity(keys[i], keys[j], ms)
        if sim >= ms:
            out.append((i, j, sim))
    return out


def _score_name_pairs(pairs, key_table, min_sim: float, workers: int):
    """对需要编辑距离的名称候选并行打分；返回 (scored, note)。"""
    if not pairs:
        return [], None
    if workers > 1 and len(pairs) >= 2000:
        try:
            import multiprocessing as mp
            ctx = mp.get_context("spawn") if os.name == "nt" else None
            size = max(1, (len(pairs) + workers * 4 - 1) // (workers * 4))
            chunks = [pairs[k:k + size] for k in range(0, len(pairs), size)]
            scored = []
            with ProcessPoolExecutor(max_workers=workers, mp_context=ctx,
                                      initializer=_name_score_init,
                                      initargs=(key_table, min_sim)) as ex:
                for part in ex.map(_name_score_chunk, chunks):
                    scored.extend(part)
            scored.sort(key=lambda x: (x[0], x[1]))
            return scored, None
        except Exception as e:  # noqa: BLE001 - 回退串行
            note = f"名称评分进程池不可用，已回退串行：{type(e).__name__}: {e}"
    else:
        note = None
    out = []
    for i, j in pairs:
        sim = nm.name_similarity(key_table[i], key_table[j], min_sim)
        if sim >= min_sim:
            out.append((i, j, sim))
    return out, note


# ------------------------------------------------------------------ main scan

def run_scan(root: str, opts: ScanOptions) -> ScanResult:
    t_start = time.perf_counter()
    timings: dict[str, float] = {}
    _last = [t_start]

    def mark(name: str):
        now = time.perf_counter()
        timings[name] = now - _last[0]
        _last[0] = now

    warnings: list[str] = []
    root = os.path.abspath(root)
    files, skipped, errors = enumerate_files(root, opts)
    n = len(files)
    k = opts.k_sketch
    jobs = opts.jobs or min(16, os.cpu_count() or 4)
    if opts.workers and opts.workers > 1:
        worker_budget = opts.workers
    elif opts.workers == 1:
        worker_budget = 1
    else:
        worker_budget = max(1, min(24, os.cpu_count() or 4))
    mark("enumerate")   # 递归覆盖任意层级的子目录
    algo = ct.hash_algo() if opts.hash_algo in ("", "auto") else opts.hash_algo
    if algo not in ct.HASH_ALGOS:
        raise ValueError(f"未知哈希算法：{algo}")
    if algo == "xxh3-128" and not ct.capabilities()["xxhash"]:
        raise RuntimeError("指定了 xxh3-128，但当前 Python 环境未安装 xxhash")

    # ---- 0. 空文件与快速通道标记（视频/大文件不做任何哈希，只按名称+大小归类）
    empty = [r.idx for r in files if r.size == 0]
    for r in files:
        if r.size > 0 and ((opts.video_fast and r.ext in ct.VIDEO_EXTS)
                           or (opts.skip_hash_min > 0 and r.size >= opts.skip_hash_min)):
            r.fast_path = True

    # ---- 1. 精确去重：大小 → 首尾指纹 → 全文哈希（仅非快速通道文件）
    by_size: dict[int, list[FileRec]] = defaultdict(list)
    for r in files:
        if r.size > 0:
            by_size[r.size].append(r)

    multi = [r for g in by_size.values() if len(g) >= 2 for r in g if not r.fast_path]
    _run(multi, lambda r: setattr(r, "quick", ct.quick_token(r.path, r.size, algo)), jobs)
    by_q: dict[tuple, list[FileRec]] = defaultdict(list)
    for r in multi:
        if r.quick and not r.error:
            by_q[(r.size, r.quick)].append(r)

    need_full = [r for g in by_q.values() if len(g) >= 2 for r in g]
    for r in need_full:
        if r.size <= 2 * ct.QUICK_WINDOW and r.quick and not r.error:
            r.full = r.quick   # 小文件：首尾指纹已覆盖全文，直接复用带算法标签的令牌
    _run([r for r in need_full if r.full is None],
         lambda r: setattr(r, "full", ct.full_token(r.path, algo)), jobs)

    by_full: dict[tuple, list[FileRec]] = defaultdict(list)
    for r in need_full:
        if r.full and not r.error:
            by_full[(r.size, r.full)].append(r)

    exact: list[ExactCluster] = []
    rep_of = list(range(n))
    for (size, h), members in sorted(by_full.items(), key=lambda kv: min(m.rel.casefold() for m in kv[1])):
        if len(members) < 2:
            continue
        keeper, reasons = choose_keeper(members)
        inode_counts = Counter((m.dev, m.ino) for m in members)
        redundant, hardlinked = [], []
        for m in sorted((x for x in members if x.idx != keeper.idx), key=lambda x: x.rel.casefold()):
            linked = m.nlink > 1 and m.ino != 0 and inode_counts[(m.dev, m.ino)] > 1
            (hardlinked if linked else redundant).append(m.idx)
        cid = f"D{len(exact) + 1:03d}"
        exact.append(ExactCluster(
            cid=cid, hash=h, size=size, members=[m.idx for m in members],
            keeper=keeper.idx, redundant=redundant, hardlinked=hardlinked,
            keeper_reasons=reasons,
        ))
        for m in members:
            rep_of[m.idx] = keeper.idx

    mark("exact_hash")

    # ---- 2. 文件名相似候选（两阶段：主进程廉价剪枝 → 多进程编辑距离评分）
    name_items = [(r.idx, r.name_key) for r in files if r.size > 0 and r.name_key and not r.error]
    auto_pairs, need_dp, name_truncated = nm.collect_name_candidates(
        name_items, opts.name_sim, opts.max_name_pairs, stride=n)
    if opts.workers == 1 or len(need_dp) < 2000:
        name_workers = 1
    elif opts.workers and opts.workers > 1:
        name_workers = worker_budget
    else:
        name_workers = worker_budget if len(need_dp) >= 4000 else 1
    scored, name_note = _score_name_pairs(need_dp, [r.name_key for r in files], opts.name_sim, name_workers)
    if name_note:
        warnings.append(name_note)
    name_pairs = list(auto_pairs) + [(i, j, s, False) for (i, j, s) in scored]
    name_pairs.sort(key=lambda x: (x[0], x[1]))
    name_candidates_total = len(name_pairs)
    if len(name_pairs) > opts.max_name_pairs:
        name_pairs = name_pairs[:opts.max_name_pairs]
        name_truncated = True
    name_ev: dict[tuple[int, int], tuple[float, bool]] = {}
    for i, j, sim, key_eq in name_pairs:
        name_ev[(i, j)] = (sim, key_eq)
    mark("name_candidates")

    # ---- 3. 需要做内容模糊分析的候选文件
    cand: set[int] = set()
    if opts.fuzzy_scope != "off":
        for i, j, _s, _e in name_pairs:
            cand.add(i)
            cand.add(j)
        if opts.fuzzy_scope == "candidates":
            for group in by_size.values():
                if 2 <= len(group) <= opts.shortlist_size:
                    for r in group:
                        if r.size <= opts.max_fuzzy_size and not r.error and r.idx not in cand:
                            cand.add(r.idx)
        else:  # all
            cand = {r.idx for r in files if 0 < r.size <= opts.max_fuzzy_size and not r.error}
    cand_recs = [files[i] for i in sorted(cand) if not files[i].error]

    # ---- 3.5 内容模糊分析（多进程并行；候选不足时自动串行）
    text_exts = ct.ZIP_TEXT_EXTS | {".pdf"}
    video_probe_on = (opts.video_probe != "off") and (ct.find_ffprobe() is not None)
    duration_on = opts.video_duration != "off"
    tasks: list[tuple] = []
    task_idx: set[int] = set()
    for r in cand_recs:
        want_chunks = (not r.fast_path) and r.size <= opts.chunk_max_size
        want_text = (not r.fast_path) and r.ext in text_exts
        want_image = (not r.fast_path) and r.ext in ct.IMAGE_EXTS
        is_video = r.ext in ct.VIDEO_EXTS
        want_video = video_probe_on and is_video
        want_duration = duration_on and is_video
        if want_chunks or want_text or want_image or want_video or want_duration:
            tasks.append((r.idx, r.path, r.size, r.ext, k, want_chunks, want_text,
                          want_image, want_video, want_duration))
            task_idx.add(r.idx)
    if video_probe_on:
        # 开启完整视频元数据时读取所有视频（用于跨大小/跨名称的“潜在一致”线索）
        for r in files:
            if r.idx not in task_idx and not r.error and r.size > 0 and r.ext in ct.VIDEO_EXTS:
                tasks.append((r.idx, r.path, r.size, r.ext, k, False, False, False, True, False))
                task_idx.add(r.idx)
    n_task = len(tasks)
    task_bytes = sum(files[t[0]].size for t in tasks)
    if opts.workers == 1:
        workers = 1
    elif opts.workers and opts.workers > 1:
        workers = min(worker_budget, max(1, n_task))
    else:
        workers = worker_budget if (n_task >= 200 or task_bytes >= 16 * 1024 * 1024) else 1
    results, pool_note = _analyze_all(tasks, workers)
    mark("content_analysis")
    if pool_note:
        warnings.append(pool_note)
        workers_used = 1
    else:
        workers_used = workers if n_task >= 2 else 1
    for t in tasks:
        r = files[t[0]]
        res = results.get(r.idx)
        if res is None:
            continue
        if not res.get("ok"):
            r.error = res.get("error", "内容分析失败")
            continue
        if "mode" in res:
            r.chunk_mode = res["mode"]
            r.chunk_sketch = res["sketch"]
            r.chunk_n = res["n"]
            r.chunk_complete = res["complete"]
        if "text_hash" in res:
            r.text_hash = res["text_hash"]
            r.text_sketch = res["text_sketch"]
            r.text_n = res["text_n"]
            r.text_complete = res["text_complete"]
        if "dhash" in res:
            r.dhash = res["dhash"]
            r.img_w = res["img_w"]
            r.img_h = res["img_h"]
        if "vmeta" in res:
            r.vmeta = res["vmeta"]
        if "dur" in res:
            r.dur = res["dur"]

    # ---- 3.6 视频元数据配对：时长接近 + 宽高比一致（分辨率相同或等比缩放），不要求同名/同大小
    meta_pairs: set[tuple[int, int]] = set()
    videos = [r for r in files if r.vmeta and not r.error]
    if video_probe_on and len(videos) >= 2:
        vbuckets: dict[tuple, list[int]] = defaultdict(list)
        for r in videos:
            vm = r.vmeta
            dur = vm.get("dur", 0) or 0
            w, h = vm.get("w", 0) or 0, vm.get("h", 0) or 0
            if dur <= 0 or w <= 0 or h <= 0:
                continue
            # 时长严格一致（0.1s 精度取整后再分桶），不再跨相邻桶配对
            vbuckets[(round(w / h, 2), int(round(dur * 10)))].append(r.idx)
        for ids in vbuckets.values():
            ids = sorted(ids)
            if 2 <= len(ids) <= opts.video_max_bucket:
                for a, b in combinations(ids, 2):
                    meta_pairs.add((a, b))

    # ---- 4. 待评估的文件对
    pairs: set[tuple[int, int]] = set()
    if opts.fuzzy_scope != "off":
        for i, j, _s, _e in name_pairs:
            pairs.add((i, j))
        for group in by_size.values():
            if 2 <= len(group) <= opts.shortlist_size:
                ids = [r.idx for r in group if r.idx in cand and not r.error]
                for a, b in combinations(ids, 2):
                    pairs.add((a, b))
        if opts.fuzzy_scope == "all":
            pairs |= _lsh_pairs(cand_recs, k)
    else:
        for i, j, _s, _e in name_pairs:
            if not files[i].error and not files[j].error and files[i].size > 0 and files[j].size > 0:
                pairs.add((i, j))
    pairs |= meta_pairs

    # ---- 5. 关系判定（折叠到“逻辑代表”层面）
    edges: dict[tuple[int, int], Edge] = {}
    for (i, j) in pairs:
        ra, rb = files[i], files[j]
        if ra.error or rb.error:
            continue
        if ra.full and rb.full and ra.full == rb.full:
            continue  # 字节完全一致，已由精确簇覆盖
        ea, eb = rep_of[i], rep_of[j]
        if ea == eb:
            continue
        A, B = files[ea], files[eb]

        sim_i, key_i = name_ev.get((i, j), (0.0, False))
        sim_e, key_e = name_ev.get((ea, eb), (0.0, False))
        name_sim = max(sim_i, sim_e)
        # 归一化名称相同可直接由代表件判定（大分组只生成链式相邻对，不能只依赖 name_ev）
        key_eq = key_i or key_e or (bool(A.name_key) and A.name_key == B.name_key)
        if key_eq:
            name_sim = 1.0

        jac = ov = tj = img = None
        teq = False
        if (ra.chunk_sketch is not None and rb.chunk_sketch is not None
                and ra.chunk_mode == rb.chunk_mode):
            jac = ct.sketch_jaccard(ra.chunk_sketch, rb.chunk_sketch, k)
            ov = ct.overlap_estimate(jac, ra.chunk_n, rb.chunk_n)
        if ra.text_hash and rb.text_hash:
            if ra.text_hash == rb.text_hash:
                tj, teq = 1.0, True
            else:
                tj = ct.sketch_jaccard(ra.text_sketch, rb.text_sketch, k)
        if ra.dhash is not None and rb.dhash is not None:
            img = 1.0 - (ra.dhash ^ rb.dhash).bit_count() / 64.0
        vmatch, vnote = False, ""
        if A.vmeta and B.vmeta:
            vmatch, vnote = _video_meta_match(A.vmeta, B.vmeta, opts.video_dur_tol)
        # 时长：**严格一致**（仅容忍 video_dur_tol，默认 0.05 秒的容器取整误差）才算相等
        dur_eq, dur_note = None, ""
        if A.dur and B.dur:
            dur_eq = abs(A.dur - B.dur) <= opts.video_dur_tol
            if dur_eq:
                dur_note = f"{A.dur:.1f}s"
            else:
                dur_note = f"{A.dur:.1f}s ≠ {B.dur:.1f}s"

        same_ext = (A.ext == B.ext)
        unverified = bool(A.fast_path or B.fast_path)
        is_video = (A.ext in ct.VIDEO_EXTS) and (B.ext in ct.VIDEO_EXTS)
        label = _classify(A.size, B.size, name_sim, key_eq, jac, ov, tj, teq, img, vmatch,
                          same_ext, unverified, dur_eq, opts, is_video)
        if label is None:
            continue
        ev = Edge(a=ea, b=eb, label=label, name_sim=round(name_sim, 3), key_eq=key_eq,
                  same_ext=same_ext, jaccard=jac, overlap=ov,
                  text_jaccard=tj, text_equal=teq, image_sim=img,
                  video_match=vmatch, video_note=vnote,
                  duration_eq=dur_eq, dur_note=dur_note)
        key = (ea, eb) if ea < eb else (eb, ea)
        old = edges.get(key)
        if old is None or _edge_strength(ev) > _edge_strength(old):
            edges[key] = ev

    edge_list = list(edges.values())
    mark("pair_scoring")

    # ---- 6. 审核类分组
    reps = [r.idx for r in files if rep_of[r.idx] == r.idx and not r.error]
    dsu_resaved = _DSU(reps)
    for e in edge_list:
        if e.label == LBL_RESAVED:
            dsu_resaved.union(e.a, e.b)
    resaved = _build_groups(edge_list, {LBL_RESAVED}, dsu_resaved, "R", "resaved", files)
    for g in resaved:
        # 若用户显式选择合并重存文档，需要给出“保留哪一份”
        k, _ = choose_keeper([files[i] for i in g.items])
        g.keeper = k.idx

    # 把“文本一致的重存副本”折叠到其保留件：避免版本族/近名组里混入逻辑上同一文档的多个物理副本
    fold: dict[int, int] = {}
    for g in resaved:
        for i in g.items:
            if i != g.keeper:
                fold[i] = g.keeper

    def _folded_edges(labels):
        out: dict[tuple[int, int], Edge] = {}
        for e in edge_list:
            if e.label not in labels:
                continue
            a, b = fold.get(e.a, e.a), fold.get(e.b, e.b)
            if a == b:
                continue
            ne = Edge(a=min(a, b), b=max(a, b), label=e.label, name_sim=e.name_sim,
                      key_eq=e.key_eq, same_ext=e.same_ext, jaccard=e.jaccard,
                      overlap=e.overlap, text_jaccard=e.text_jaccard,
                      text_equal=e.text_equal, image_sim=e.image_sim,
                      video_match=e.video_match, video_note=e.video_note,
                      duration_eq=e.duration_eq, dur_note=e.dur_note)
            key = (ne.a, ne.b)
            old = out.get(key)
            if old is None or _edge_strength(ne) > _edge_strength(old):
                out[key] = ne
        return list(out.values())

    near_edges = _folded_edges({LBL_NEAR})
    name_edges = _folded_edges({LBL_NAME_KEY, LBL_NAME_SIM})
    partial = sorted(
        _folded_edges({LBL_PARTIAL}),
        key=lambda e: (files[e.a].rel.casefold(), files[e.b].rel.casefold()),
    )
    dsu_near, dsu_name = _DSU(reps), _DSU(reps)
    for e in near_edges:
        dsu_near.union(e.a, e.b)
    for e in name_edges:
        dsu_name.union(e.a, e.b)
    near = _build_groups(near_edges, {LBL_NEAR}, dsu_near, "N", "near", files)
    name_groups = _build_groups(name_edges, {LBL_NAME_KEY, LBL_NAME_SIM}, dsu_name, "M", "name", files)

    # ---- 7. 两层启发式疑似（仅针对未做哈希的快速通道文件；全部保留）
    # 第一层：名称高度相似 + 字节数一致 → 几乎可确定
    # 第二层：字节数一致但名称不相似（或视频元数据一致）→ 潜在一致，低优先级
    suspect_edges = _folded_edges({LBL_SUSPECT_HIGH, LBL_SUSPECT_LIKELY, LBL_SUSPECT_POTENTIAL})
    suspect_high = sorted(
        (e for e in suspect_edges if e.label == LBL_SUSPECT_HIGH),
        key=lambda e: (-int(e.video_match), -e.name_sim,
                       files[e.a].rel.casefold(), files[e.b].rel.casefold()),
    )
    suspect_likely = sorted(
        (e for e in suspect_edges if e.label == LBL_SUSPECT_LIKELY),
        key=lambda e: (-int(e.video_match), -e.name_sim,
                       files[e.a].rel.casefold(), files[e.b].rel.casefold()),
    )
    suspect_potential = sorted(
        (e for e in suspect_edges if e.label == LBL_SUSPECT_POTENTIAL),
        key=lambda e: (-int(e.video_match), -int(e.name_sim >= 0.45), -e.name_sim,
                       files[e.a].rel.casefold(), files[e.b].rel.casefold()),
    )

    mark("grouping")
    timings["total"] = time.perf_counter() - t_start
    redundant_all = [m for c in exact for m in c.redundant]
    stats = {
        "files_scanned": n,
        "dirs_scanned": max(1, len({os.path.dirname(r.rel) for r in files})),
        "max_depth": max((r.depth for r in files), default=0),
        "cpu_count": os.cpu_count() or 0,
        "threads": jobs,
        "workers": workers_used,
        "timings": {kk: round(vv, 3) for kk, vv in timings.items()},
        "warnings": warnings,
        "total_bytes": sum(r.size for r in files),
        "empty_files": len(empty),
        "exact_groups_total": len(exact),
        "exact_clusters": sum(1 for c in exact if c.redundant),
        "redundant_files": len(redundant_all),
        "reclaimable_bytes": sum(files[m].size for m in redundant_all),
        "hardlinked_skipped": sum(len(c.hardlinked) for c in exact),
        "resaved_groups": len(resaved),
        "resaved_redundant_if_merged": sum(len(g.items) - 1 for g in resaved),
        "resaved_bytes_if_merged": sum(
            sum(files[i].size for i in g.items) - max(files[i].size for i in g.items) for g in resaved),
        "near_groups": len(near),
        "partial_pairs": len(partial),
        "name_groups": len(name_groups),
        "suspect_high_pairs": len(suspect_high),
        "suspect_likely_pairs": len(suspect_likely),
        "suspect_potential_pairs": len(suspect_potential),
        "suspect_video_pairs": sum(1 for e in suspect_high + suspect_likely + suspect_potential if e.video_match),
        "fast_path_files": sum(1 for r in files if r.fast_path),
        "videos_probed": sum(1 for r in files if r.vmeta is not None),
        "durations_probed": sum(1 for r in files if r.dur is not None),
        "video_meta_pairs": len(meta_pairs),
        "candidates_chunked": sum(1 for r in cand_recs if r.chunk_sketch is not None),
        "text_fingerprints": sum(1 for r in cand_recs if r.text_hash is not None),
        "image_hashes": sum(1 for r in cand_recs if r.dhash is not None),
        "hash_algo": algo,
        "capabilities": ct.capabilities(),
        "name_pairs": len(name_pairs),
        "name_candidates_total": name_candidates_total,
        "name_dp_scored": len(need_dp),
        "name_pairs_truncated": bool(name_truncated),
        "pairs_evaluated": len(pairs),
        "files_with_errors": sum(1 for r in files if r.error),
        "skipped_entries": len(skipped),
    }

    # skipped / errors 转成相对路径展示
    def _rel(p):
        try:
            return os.path.relpath(p, root)
        except ValueError:
            return p

    return ScanResult(
        root=root, files=files, options=opts, exact=exact, resaved=resaved,
        near=near, partial=partial, suspect_high=suspect_high, suspect_likely=suspect_likely,
        suspect_potential=suspect_potential, name_groups=name_groups, empty=empty,
        skipped=[(_rel(p), why) for p, why in skipped],
        errors=[(_rel(p), why) for p, why in errors] + [(r.rel, r.error) for r in files if r.error],
        stats=stats,
    )

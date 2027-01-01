"""文件名归一化与相似度。

目标：把 “报告 - 副本 (1).docx / 报告_v2.docx / 报告final.docx” 归到同一个
name_key（“报告”），同时不把带语义的数字（如年份 2023）误当噪声剥掉。
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from itertools import combinations

# 作为完整 token 出现时视为纯噪声的词（比较前统一 casefold）
NOISE_TOKENS = frozenset({
    "副本", "拷贝", "复件", "复制", "备份", "副本文件", "副本1", "副本2",
    "copy", "copie", "dup", "duplicate", "backup", "bak", "new", "final",
    "fin", "ok", "done", "修改版", "修改", "终稿", "定稿", "最终", "最终版",
    "完整版", "新版", "旧版", "旧", "新", "temp", "tmp", "old", "备用", "share",
})

# v1 / v1.2 / ver3 / rev2 / 第3版 / 3版 / 末尾 1~2 位序号
_VERSION_TOKEN_RE = re.compile(
    r"^(?:(?:v|ver|version|rev|r)\d+(?:[._-]\d+)*|第?[0-9一二三四五六七八九十]+版|[0-9]{1,2})$"
)

# 括号内纯噪声：(1) （12） [2] 【副本】 (copy) (final) ...
_BRACKET_NOISE_RE = re.compile(
    r"[\(\[\{【〔]\s*(?:\d{1,3}|[a-z]{1,8}|副本|拷贝|复件|备份|新|最终|final|copy|backup|bak)\s*[\)\]\}】〕]"
)

_SEP_RE = re.compile(r"[_\-–—\.、,，;；+~·\s]+")

# 中文没有词边界：拷贝/版本标记常直接粘在主体名后，如 “报告副本”“报告终稿”
_CN_GLUED_SUFFIX_RE = re.compile(
    r"(?:副本|拷贝|复件|备份|修改版|最终版|终稿|定稿|完整版|新版|旧版"
    r"|第?[0-9一二三四五六七八九十]+版|(?<![0-9])[0-9]{1,2})$"
)
_COPY_PREFIX_RE = re.compile(r"^(?:副本|拷贝|复件|备份|copy)")
_TRAIL_SEP_RE = re.compile(r"[\s_\-\.]+$")


def _nfkc_casefold(s: str) -> str:
    return unicodedata.normalize("NFKC", s).casefold().replace("\u3000", " ")


def _strip_brackets_noise(s: str) -> str:
    return _BRACKET_NOISE_RE.sub(" ", s)


def normalize_stem(stem: str) -> str:
    """返回用于分组的规范化名称（无扩展名）。"""
    s = _nfkc_casefold(stem).strip()
    s = _strip_brackets_noise(s)
    s = _SEP_RE.sub(" ", s).strip()
    if not s:
        return ""
    tokens = s.split(" ")
    while len(tokens) > 1 and (tokens[-1] in NOISE_TOKENS or _VERSION_TOKEN_RE.match(tokens[-1])):
        tokens.pop()
    while len(tokens) > 1 and (tokens[0] in NOISE_TOKENS or _VERSION_TOKEN_RE.match(tokens[0])):
        tokens.pop(0)
    s = " ".join(tokens)
    for _ in range(8):
        prev = s
        s = _CN_GLUED_SUFFIX_RE.sub("", s)
        s = _COPY_PREFIX_RE.sub("", s)
        s = _TRAIL_SEP_RE.sub("", s).strip()
        if not s:
            s = prev
            break
        if s == prev:
            break
    return s or prev


def name_is_canonical(stem: str) -> bool:
    """文件名本身是否“干净”（不含副本/版本/序号噪声），用于挑选保留件。"""
    raw = _SEP_RE.sub(" ", _nfkc_casefold(stem)).strip()
    return normalize_stem(stem) == raw


# ---------------------------------------------------------------- similarity

def _levenshtein(a: str, b: str, max_dist: int) -> int:
    """带上限的编辑距离；超过 max_dist 返回 max_dist + 1。"""
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    inf = max_dist + 1
    prev = [min(j, inf) for j in range(lb + 1)]
    for i in range(1, la + 1):
        cur = [inf] * (lb + 1)
        if i <= max_dist:
            cur[0] = i
        ai = a[i - 1]
        lo = max(1, i - max_dist)
        hi = min(lb, i + max_dist)
        row_min = inf
        for j in range(lo, hi + 1):
            cost = 0 if ai == b[j - 1] else 1
            v = prev[j] + 1
            t = cur[j - 1] + 1
            if t < v:
                v = t
            t = prev[j - 1] + cost
            if t < v:
                v = t
            cur[j] = v
            if v < row_min:
                row_min = v
        if row_min > max_dist:
            return inf
        prev = cur
    return prev[lb]


def _contained(short: str, long_: str) -> bool:
    """short 是否为 long_ 的子串，或 token 集合的真子集（“报告” ⊂ “报告终稿”）。"""
    if len(short) >= 2 and short in long_:
        return True
    ts, tl = set(short.split(" ")), set(long_.split(" "))
    return bool(ts) and ts < tl


def _containment_score(a: str, b: str) -> float:
    """一个名称是否整体包含于另一个（“报告” ⊂ “报告终稿”）。"""
    if a == b:
        return 1.0
    if len(a) > len(b):
        a, b = b, a
    if len(a) >= 2 and a in b:
        return 0.72 + 0.24 * (len(a) / len(b))
    ta = set(a.split(" "))
    tb = set(b.split(" "))
    if ta and ta < tb:
        return 0.72 + 0.24 * (len(ta) / len(tb))
    return 0.0


def name_similarity(a_key: str, b_key: str, min_sim: float = 0.0) -> float:
    """归一化名称相似度 ∈ [0,1]；低于 min_sim 直接返回 0。"""
    if not a_key or not b_key:
        return 0.0
    if a_key == b_key:
        return 1.0
    best = _containment_score(a_key, b_key)
    m = max(len(a_key), len(b_key))
    max_dist = int(m * (1.0 - min_sim))
    d = _levenshtein(a_key, b_key, max_dist)
    ratio = 0.0 if d > max_dist else 1.0 - d / m
    out = max(ratio, best)
    return out if out >= min_sim else 0.0


def _bigrams(k: str) -> set[str]:
    if len(k) < 2:
        return {k}
    return {k[i:i + 2] for i in range(len(k) - 1)}


def collect_name_candidates(items, min_sim: float, max_pairs: int = 300_000,
                            block_cap: int = 200, stride: int | None = None,
                            max_candidates: int = 3_000_000):
    """第一阶段：生成名称候选对，尽量用廉价判据完成剪枝与判定。

    返回 (auto, need_dp, truncated)：
      auto:     [(i, j, sim, key_eq)] —— 归一化 key 相同或整体包含，无需编缉距离
      need_dp:  [(i, j)]              —— 需计算有界编缉距离（交给 score_name_pairs，可并行）
      truncated: 是否因分组上限/候选总量上限被截断
    max_pairs 预算在评分后由调用方执行（候选未必都达到阈值）。
    """
    by_key: dict[str, list[int]] = defaultdict(list)
    for idx, key in items:
        if key:
            by_key[key].append(idx)

    auto: list[tuple[int, int, float, bool]] = []
    for ids in by_key.values():
        if len(ids) < 2:
            continue
        if len(ids) <= 40:
            for a, b in combinations(ids, 2):
                auto.append((a, b, 1.0, True))
        else:
            # 同一 key 的大分组只保留链式相邻对：连接性不变，配对量从 O(m²) 降到 O(m)
            # （内容层面的比较仍会由“同大小分组”独立补足）
            for k in range(len(ids) - 1):
                auto.append((ids[k], ids[k + 1], 1.0, True))

    keyed = [(idx, key) for idx, key in items if key]
    grams = [_bigrams(k) for _, k in keyed]
    index: dict[str, list[int]] = defaultdict(list)
    for pos, gs in enumerate(grams):
        for g in gs:
            index[g].append(pos)

    if stride is None:
        stride = max((idx for idx, _ in keyed), default=0) + 1
    done: set[int] = set()
    need_dp: list[tuple[int, int]] = []
    truncated = False
    for poss in index.values():
        if len(poss) < 2:
            continue
        if len(poss) > block_cap:
            poss = poss[:block_cap]
            truncated = True
        n = len(poss)
        for x in range(n):
            pi = poss[x]
            ia, ka = keyed[pi]
            la = len(ka)
            ga = grams[pi]
            for y in range(x + 1, n):
                pj = poss[y]
                ib, kb = keyed[pj]
                if ka == kb:
                    continue
                lb = len(kb)
                m = la if la >= lb else lb
                # 1) 长度差剪枝：长度差超出编辑距离阈值时，仅放行“整体包含”的同族名称
                if abs(la - lb) > m * (1.0 - min_sim) + 1:
                    if la <= lb:
                        short, long_ = ka, kb
                    else:
                        short, long_ = kb, ka
                    if not _contained(short, long_):
                        continue
                # 2) 编辑距离必要条件：d 次编辑最多破坏 2d 个 bigram，
                #    因此共享 bigram 数必须 ≥ (较短长度 - 1) - 2d
                dmax = int(m * (1.0 - min_sim))
                need_shared = (la if la < lb else lb) - 1 - 2 * dmax
                if need_shared > 0:
                    shared = len(ga & grams[pj])
                    if shared < need_shared:
                        continue
                # 3) 通过廉价筛选后再去重（缩小 done 集合规模），整数键降低内存与哈希开销
                if ia < ib:
                    pk = ia * stride + ib
                    pair_i, pair_j = ia, ib
                else:
                    pk = ib * stride + ia
                    pair_i, pair_j = ib, ia
                if pk in done:
                    continue
                done.add(pk)
                # 4) 整体包含关系可直接给出包含度分数，无需再跑 DP
                sim_c = _containment_score(ka, kb)
                if sim_c >= min_sim:
                    auto.append((pair_i, pair_j, sim_c, False))
                else:
                    need_dp.append((pair_i, pair_j))
                if len(auto) + len(need_dp) >= max_candidates:
                    return auto, need_dp, True
    return auto, need_dp, truncated


def similar_name_pairs(items, min_sim: float, max_pairs: int = 300_000,
                       block_cap: int = 200):
    """单进程便捷接口（测试/小规模使用）：返回 (pairs, truncated)。

    pairs: list[(i, j, sim, key_eq)]，i < j。
    大规模场景请用 collect_name_candidates + 并行的 score 步骤（见 pipeline._score_name_pairs）。
    """
    auto, need_dp, truncated = collect_name_candidates(items, min_sim, max_pairs, block_cap)
    out = list(auto)
    key_of = {idx: key for idx, key in items}
    for i, j in need_dp:
        sim = name_similarity(key_of[i], key_of[j], min_sim)
        if sim >= min_sim:
            out.append((i, j, sim, False))
    out.sort(key=lambda x: (x[0], x[1]))
    if len(out) > max_pairs:
        out = out[:max_pairs]
        truncated = True
    return out, truncated

"""报告输出：plan.json / report.md / files.csv。

默认（简洁模式）：report.md 与 files.csv 只输出“期望删除 / 高置信可去重”的类别
（字节完全一致、文本一致可合并、快速通道“名称相近 + 字节数一致”的高度疑似/疑似）；
“建议保留 / 低优先级”类别（同源版本、部分重叠、名称冲突、仅大小一致的潜在项）默认隐藏，
加 `--include-keep`（ScanOptions.include_keep=True）才输出。plan.json 始终保留全部结构化数据。
"""
from __future__ import annotations

import csv
import datetime as _dt
import json
import os

from . import __version__
from . import content as ct
from . import namematch as nm
from .pipeline import (
    ExactCluster, ScanResult, Edge, choose_keeper,
    LBL_RESAVED, LBL_NEAR, LBL_PARTIAL, LBL_NAME_KEY, LBL_NAME_SIM,
    LBL_SUSPECT_HIGH, LBL_SUSPECT_LIKELY, LBL_SUSPECT_POTENTIAL,
)

LABEL_TEXT = {
    LBL_RESAVED: "文本一致、字节不同（疑似重新保存）",
    LBL_NEAR: "内容高度重叠（疑似同源版本）",
    LBL_PARTIAL: "内容部分重叠（需人工确认）",
    LBL_NAME_KEY: "归一化文件名相同但内容不同",
    LBL_NAME_SIM: "文件名相近但内容不同",
    LBL_SUSPECT_HIGH: "高度疑似一致（名称高度相似 + 字节数严格一致 + 视频时长严格一致/非视频，未哈希）",
    LBL_SUSPECT_LIKELY: "疑似一致（名称较近或时长一致，字节数严格一致，未哈希）",
    LBL_SUSPECT_POTENTIAL: "潜在一致（仅字节数一致 / 视频元数据一致，未哈希）",
}


def human_size(n: int) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{int(v)} B" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{n} B"


def _p(x) -> str:
    return "—" if x is None else f"{x:.2f}"


def _md(name: str) -> str:
    return "`" + str(name).replace("`", "'").replace("|", "\\|") + "`"


def _vmeta_txt(vm: dict) -> str:
    codec = vm.get("codec") or ""
    return f"{vm.get('dur', 0):.1f}s {vm.get('w', 0)}×{vm.get('h', 0)}" + (f" {codec}" if codec else "")


def _edge_dict(e: Edge, files) -> dict:
    return {
        "a": files[e.a].rel,
        "b": files[e.b].rel,
        "label": e.label,
        "name_sim": round(e.name_sim, 3),
        "key_eq": e.key_eq,
        "same_ext": e.same_ext,
        "jaccard": None if e.jaccard is None else round(e.jaccard, 3),
        "overlap": None if e.overlap is None else round(e.overlap, 3),
        "text_jaccard": None if e.text_jaccard is None else round(e.text_jaccard, 3),
        "text_equal": e.text_equal,
        "image_sim": None if e.image_sim is None else round(e.image_sim, 3),
        "video_match": e.video_match,
        "video_note": e.video_note,
        "duration_eq": e.duration_eq,
        "duration_note": e.dur_note,
    }


def _suspect_dict(e: Edge, files) -> dict:
    d = _edge_dict(e, files)
    k, _ = choose_keeper([files[e.a], files[e.b]])
    keeper_rel = k.rel if k else files[e.a].rel
    d["size_equal"] = files[e.a].size == files[e.b].size
    d["suggested_keeper"] = keeper_rel
    d["redundant_hint"] = files[e.b].rel if keeper_rel == files[e.a].rel else files[e.a].rel
    return d


def _exact_dict(c: ExactCluster, files) -> dict:
    keeper = files[c.keeper]
    ev = []
    for m in c.redundant:
        r = files[m]
        same_key = bool(r.name_key) and r.name_key == keeper.name_key
        sim = nm.name_similarity(keeper.name_key, r.name_key, 0.0) if (keeper.name_key and r.name_key) else 0.0
        ev.append({
            "file": r.rel,
            "name_sim": round(max(sim, 1.0 if same_key else 0.0), 3),
            "key_eq": same_key,
            "same_ext": r.ext == keeper.ext,
            "proof": f"size+{ct.parse_hash_token(c.hash)[1]} 完全一致",
        })
    return {
        "id": c.cid,
        "hash": c.hash,
        "size": c.size,
        "keeper": keeper.rel,
        "keeper_reasons": [[pts, txt] for pts, txt in c.keeper_reasons],
        "redundant": [files[m].rel for m in c.redundant],
        "hardlinked": [files[m].rel for m in c.hardlinked],
        "members": [files[m].rel for m in c.members],
        "actionable": bool(c.redundant),
        "evidence": ev,
    }


def _group_dict(g, files) -> dict:
    d = {
        "id": g.gid,
        "kind": g.kind,
        "items": [files[i].rel for i in g.items],
        "edges": [_edge_dict(e, files) for e in g.edges],
    }
    if g.keeper >= 0:
        d["keeper"] = files[g.keeper].rel
        d["redundant"] = [files[i].rel for i in g.items if i != g.keeper]
    return d


def _plan_snapshot(result: ScanResult) -> dict:
    """记录“可执行文件”在扫描时的 (size, mtime_ns) 快照。

    之后执行删除/隔离前会逐个比对：扫描后文件被修改（或删除）过的，快照不匹配即跳过，
    并提示重新扫描——保存下来的扫描结果只有在文件未被改动时才有效。
    """
    files = result.files
    snap: dict[str, list] = {}

    def add(idx: int):
        r = files[idx]
        snap[r.rel] = [r.size, r.mtime_ns]

    for c in result.exact:
        for m in c.members:
            add(m)
    for g in result.resaved:
        for i in g.items:
            add(i)
    for e in result.suspect_high:
        add(e.a)
        add(e.b)
    return snap


def build_plan(result: ScanResult) -> dict:
    files = result.files
    return {
        "tool": "dupfind",
        "schema": 1,
        "version": __version__,
        "generated_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "root": result.root,
        "options": {
            "name_sim": result.options.name_sim,
            "near_jaccard": result.options.near_jaccard,
            "near_overlap": result.options.near_overlap,
            "partial_jaccard": result.options.partial_jaccard,
            "partial_overlap": result.options.partial_overlap,
            "resave_text_jaccard": result.options.resave_text_jaccard,
            "fuzzy_scope": result.options.fuzzy_scope,
            "shortlist_size": result.options.shortlist_size,
            "k_sketch": result.options.k_sketch,
            "hash_algo": result.options.hash_algo,
            "size_review": result.options.size_review,
            "include_keep": result.options.include_keep,
            "suspect_high_name_sim": result.options.suspect_high_name_sim,
            "skip_hash_min": result.options.skip_hash_min,
            "video_fast": result.options.video_fast,
            "video_duration": result.options.video_duration,
            "video_probe": result.options.video_probe,
            "chunk_max_size": result.options.chunk_max_size,
        },
        "summary": result.stats,
        "exact_clusters": [_exact_dict(c, files) for c in result.exact],
        "resaved_groups": [_group_dict(g, files) for g in result.resaved],
        "suspect_high_pairs": [_suspect_dict(e, files) for e in result.suspect_high],
        "suspect_likely_pairs": [_suspect_dict(e, files) for e in result.suspect_likely],
        # 以下为“建议保留 / 低优先级”数据：plan.json 始终完整保留，report.md/csv 默认隐藏
        "suspect_potential_pairs": [_suspect_dict(e, files) for e in result.suspect_potential],
        "near_groups": [_group_dict(g, files) for g in result.near],
        "partial_pairs": [_edge_dict(e, files) for e in result.partial],
        "name_groups": [_group_dict(g, files) for g in result.name_groups],
        "empty_files": [files[i].rel for i in result.empty],
        "skipped": [{"path": p, "reason": why} for p, why in result.skipped],
        "errors": [{"path": p, "error": why} for p, why in result.errors],
        # 执行前的“文件未变动”快照：{相对路径: [size, mtime_ns]}
        "snapshot": _plan_snapshot(result),
    }


# ------------------------------------------------------------------ markdown

_EDGE_HEADER = [
    "| 文件 A | 文件 B | 名称相似度 | 分块 Jaccard | 覆盖率 | 文本相似度 | 图像相似度 | 结论 |",
    "|---|---|---:|---:|---:|---:|---:|---|",
]


def _edge_rows(edges, files) -> list[str]:
    rows = []
    for e in edges:
        rows.append(
            f"| {_md(files[e.a].rel)} | {_md(files[e.b].rel)} | {_p(e.name_sim)} | "
            f"{_p(e.jaccard)} | {_p(e.overlap)} | {_p(e.text_jaccard)} | {_p(e.image_sim)} | "
            f"{LABEL_TEXT.get(e.label, e.label)} |"
        )
    return rows


def _suspect_rows(edges, files, limit=500) -> list[str]:
    rows = ["| 文件 A | 文件 B | 名称相似度 | 时长 | 大小 | 视频元数据 | 建议保留 |",
            "|---|---|---:|---|---:|---|---|"]
    for e in edges[:limit]:
        fa, fb = files[e.a], files[e.b]
        k, _ = choose_keeper([fa, fb])
        rows.append(
            f"| {_md(fa.rel)} | {_md(fb.rel)} | {e.name_sim:.2f} | {e.dur_note or '—'} | "
            f"{human_size(fa.size)} | {e.video_note or '—'} | {_md(k.rel if k else fa.rel)} |"
        )
    if len(edges) > limit:
        rows.append("")
        rows.append(f"_另有 {len(edges) - limit} 对未展开，完整列表见 files.csv 与 plan.json。_")
    return rows


def render_markdown(result: ScanResult, plan: dict) -> str:
    s = result.stats
    files = result.files
    o = result.options
    inc = bool(o.include_keep)
    out: list[str] = []
    w = out.append
    sec = [0]

    def h2(title: str):
        sec[0] += 1
        w(f"## {sec[0]}. {title}")
        w("")

    # 默认隐藏（“建议保留 / 低优先级”）的统计
    hidden = {
        "near": len(result.near),
        "partial": len(result.partial),
        "name": len(result.name_groups),
        "potential": len(result.suspect_potential),
    }
    hidden_total = sum(hidden.values())

    w("# 重复文件扫描报告")
    w("")
    w(f"- 扫描根目录：{_md(result.root)}")
    w(f"- 生成时间：{plan['generated_at']}")
    w(f"- 文件总数：{s['files_scanned']}（合计 {human_size(s['total_bytes'])}），"
      f"目录 {s.get('dirs_scanned', 1)} 个 / 最深 {s.get('max_depth', 0)} 层；"
      f"快速通道（视频/大文件，不哈希）{s.get('fast_path_files', 0)} 个")
    w(f"- 输出模式：{'完整（--include-keep）' if inc else '简洁（默认，仅列出可删除/高置信候选）'}")
    w("")

    # ---------------- 摘要
    w("## 结论摘要")
    w("")
    w("| 类别 | 数量 | 说明 |")
    w("|---|---:|---|")
    w(f"| ① 字节完全一致（可直接删除 / 隔离） | {s['exact_clusters']} 组 / {s['redundant_files']} 个冗余副本 | "
      f"可释放 {human_size(s['reclaimable_bytes'])}；哈希已确认，`--mode delete` 直接删除，默认模式移入隔离区可还原 |")
    w(f"| ② 文本一致、字节不同（可合并） | {s['resaved_groups']} 组 | 需加 `--include-resaved` 才隔离，潜在可释放 {human_size(s['resaved_bytes_if_merged'])} |")
    w(f"| ③ 高度疑似一致（名称高度相似 + 大小一致 + 时长严格一致） | {len(result.suspect_high)} 对 | 快速通道未哈希；`apply --include-suspect-high` 先逐对**全文哈希校验**，一致才删除/隔离 |")
    w(f"| ④ 疑似一致（名称较近 + 大小一致） | {len(result.suspect_likely)} 对 | 快速通道未哈希，建议人工确认 |")
    if inc:
        w(f"| ⑤ 疑似同源版本（内容高度重叠） | {hidden['near']} 组 | 建议保留，仅提示版本关系 |")
        w(f"| ⑥ 内容部分重叠 | {hidden['partial']} 对 | 建议保留，需人工确认 |")
        w(f"| ⑦ 同名/近名但内容不同 | {hidden['name']} 组 | 建议保留，禁止按名去重 |")
        w(f"| ⑧ 潜在一致（仅大小一致 / 视频元数据一致） | {hidden['potential']} 对 | 低优先级，建议保留，仅供抽查 |")
    else:
        w("")
        w(f"**已隐藏 {hidden_total} 项“建议保留 / 低优先级”结果**（疑似同源版本 {hidden['near']} 组、部分重叠 {hidden['partial']} 对、"
          f"同名/近名冲突 {hidden['name']} 组、潜在一致 {hidden['potential']} 对）；默认不输出，需要时加 `--include-keep` 重新生成报告。"
          "（`plan.json` 始终保留全部结构化数据）")
    w("")
    w(f"空文件 {s['empty_files']} 个（不参与去重）；硬链接 {s['hardlinked_skipped']} 个（不移除）；"
      f"读取错误 {s['files_with_errors']} 个；跳过条目 {s['skipped_entries']} 个。")
    w("")

    # ---------------- 1 精确重复
    actionable = [c for c in result.exact if c.redundant]
    h2(f"字节完全一致：可去重（{len(actionable)} 组，可释放 {human_size(s['reclaimable_bytes'])}）")
    w(f"判定：大小相同 + 全文件 {s.get('hash_algo', ct.hash_algo())} 哈希一致（小文件用已覆盖全文的首尾指纹）。与文件名无关。")
    w("")
    if not actionable:
        w("_未发现字节完全一致的副本。_")
        w("")
    for c in actionable:
        keeper = files[c.keeper]
        w(f"### {c.cid} · 保留 {_md(keeper.rel)}（{human_size(c.size)}）")
        w("")
        w("保留依据：" + "；".join(f"{pts:+d} {txt}" if pts else txt for pts, txt in c.keeper_reasons))
        w("")
        w("| 待隔离副本 | 大小 | 与保留件名称相似度 | 说明 |")
        w("|---|---:|---:|---|")
        for m in c.redundant:
            r = files[m]
            same_key = bool(r.name_key) and r.name_key == keeper.name_key
            sim = nm.name_similarity(keeper.name_key, r.name_key, 0.0) if (keeper.name_key and r.name_key) else 0.0
            sim = max(sim, 1.0 if same_key else 0.0)
            note = "规范化名称相同" if same_key else ("名称不同，靠哈希识别" if sim < o.name_sim else "名称相近，且哈希一致")
            w(f"| {_md(r.rel)} | {human_size(r.size)} | {sim:.2f} | {note} |")
        if c.hardlinked:
            w("")
            w("未列入去重（硬链接，移除不释放空间）：" + "、".join(_md(files[m].rel) for m in c.hardlinked))
        w("")
    link_only = [c for c in result.exact if not c.redundant]
    if link_only:
        w(f"另有 {len(link_only)} 组内容完全一致但全部是硬链接（同一 inode 的多个目录项），无需移除：")
        w("")
        for c in link_only:
            w(f"- {c.cid}：" + "、".join(_md(files[m].rel) for m in c.members))
        w("")

    # ---------------- 2 重存可合并
    h2(f"文本一致、字节不同：可选合并（{s['resaved_groups']} 组）")
    w("从 Office/ODF 容器（或 PDF）抽取的正文完全相同且扩展名相同，但字节不同（通常是元数据/压缩/保存时间变化）。"
      "默认不处理；确认可加 `--include-resaved` 合并。")
    w("")
    if not result.resaved:
        w("_未发现。_")
        w("")
    for g in result.resaved:
        w(f"### {g.gid}")
        w("")
        for i in g.items:
            mark = "（建议保留）" if i == g.keeper else "（可选合并）"
            w(f"- {_md(files[i].rel)}（{human_size(files[i].size)}）{mark}")
        w("")
        out.extend(_EDGE_HEADER)
        out.extend(_edge_rows(g.edges, files))
        w("")

    # ---------------- 3 快速通道：名称相近 + 大小一致（+ 时长维度）
    h2(f"快速通道疑似一致：名称 × 字节数 × 视频时长（未哈希；高置信 {len(result.suspect_high)} 对 / 疑似 {len(result.suspect_likely)} 对）")
    w("视频与 ≥ `--skip-hash-mb` 的大文件不做哈希，按三个维度打分（**以下全部保留**）："
      "**字节数必须严格相等**（整数逐字节比较）且 **视频时长必须严格一致**（仅容忍 0.05 秒容器取整误差，"
      "不再有百分比容差；相差 1 秒即判为不同）；在此基础上：名称同名或 ≥ 0.85 记 2 分、0.72~0.85 记 1 分、否则 0 分，时长严格一致再 +1 分。"
      "≥ 2 分 → 3.1 高度疑似（`apply --include-suspect-high` 全文校验后可隔离）；1 分 → 3.2 疑似（人工确认）；0 分 → 潜在一致（默认隐藏，`--include-keep` 查看）。"
      "**时长不一致的同大小视频不再出现在任何疑似类别中**（长度不同即不是同一段视频）；视频时长读取失败时最多只能到 3.2。")
    w("")
    w(f"### 3.1 高度疑似一致：字节数严格一致 + 时长严格一致 +（名称高度相似（≥ {o.suspect_high_name_sim:.2f} 或同名），或名称较近）—— 几乎可确定，{len(result.suspect_high)} 对")
    w("")
    if not result.suspect_high:
        w("_未发现。_")
        w("")
    else:
        out.extend(_suspect_rows(result.suspect_high, files))
        w("")
    w(f"### 3.2 疑似一致：字节数严格一致 + 时长严格一致（或时长未知）+ 名称较近（{o.name_sim:.2f}~{o.suspect_high_name_sim:.2f}），或异名但时长严格一致 —— 建议人工确认，{len(result.suspect_likely)} 对")
    w("")
    if not result.suspect_likely:
        w("_未发现。_")
        w("")
    else:
        out.extend(_suspect_rows(result.suspect_likely, files))
        w("")

    # ---------------- 可选：建议保留 / 低优先级
    if inc:
        h2(f"疑似同源版本：内容高度重叠（建议保留；{s['near_groups']} 组）")
        if not result.near:
            w("_未发现。_")
            w("")
        for g in result.near:
            w(f"### {g.gid}")
            w("")
            w("涉及文件：" + "、".join(f"{_md(files[i].rel)}（{human_size(files[i].size)}）" for i in g.items))
            w("")
            out.extend(_EDGE_HEADER)
            out.extend(_edge_rows(g.edges, files))
            w("")

        h2(f"内容部分重叠（建议保留；{s['partial_pairs']} 对）")
        if not result.partial:
            w("_未发现。_")
            w("")
        else:
            out.extend(_EDGE_HEADER)
            out.extend(_edge_rows(result.partial, files))
            w("")

        h2(f"同名/近名但内容不同（建议保留；{s['name_groups']} 组）")
        if not result.name_groups:
            w("_未发现。_")
            w("")
        for g in result.name_groups:
            w(f"### {g.gid}")
            w("")
            for i in g.items:
                r = files[i]
                w(f"- {_md(r.rel)}（{human_size(r.size)}，归一化名称：{_md(r.name_key)}）")
            w("")
            out.extend(_EDGE_HEADER)
            out.extend(_edge_rows(g.edges, files))
            w("")

        h2(f"潜在一致：仅字节数一致但名称不相似 / 视频元数据一致（低优先级，建议保留；{len(result.suspect_potential)} 对）")
        w("仅字节数相同或元数据一致，**未做内容校验，不代表内容相同**，仅供空闲时抽查。")
        w("")
        if not result.suspect_potential:
            w("_未发现。_")
            w("")
        else:
            out.extend(_suspect_rows(result.suspect_potential, files))
            w("")

    # ---------------- 其他信息
    h2("其他信息")
    if result.empty:
        w(f"- 空文件（{len(result.empty)} 个，彼此字节相同但通常不应合并）："
          + "、".join(_md(files[i].rel) for i in result.empty[:100])
          + ("…" if len(result.empty) > 100 else ""))
    w(f"- 快速通道（视频/大文件，不读内容不哈希）：{s.get('fast_path_files', 0)} 个文件；"
      f"其余 {s['files_scanned'] - s.get('fast_path_files', 0)} 个文件正常参与精确哈希与内容分析")
    w(f"- 视频时长读取：{s.get('durations_probed', 0)} 个视频（{'开' if o.video_duration != 'off' else '关'}；MP4/MOV 内置解析仅读文件头，其他容器用 ffprobe）；"
      f"完整元数据探测：{s.get('videos_probed', 0)} 个（{'开' if o.video_probe != 'off' else '关'}）；"
      f"文本指纹 {s.get('text_fingerprints', 0)} 个、图片 dHash {s.get('image_hashes', 0)} 个；"
      f"名称相似对 {s['name_pairs']} 个（其中 {s.get('name_dp_scored', 0)} 个进入编辑距离评分）"
      + ("（**已触达预算上限被截断**，可调大 `--max-name-pairs`）" if s['name_pairs_truncated'] else ""))
    tm = s.get("timings") or {}
    if tm:
        w(f"- 并行与耗时：CPU {s.get('cpu_count', 0)} 逻辑核；哈希线程 {s.get('threads', 1)}；"
          f"内容分析进程 {s.get('workers', 1)}；总耗时 {tm.get('total', 0):.2f}s（枚举 {tm.get('enumerate', 0):.2f}s / "
          f"精确哈希 {tm.get('exact_hash', 0):.2f}s / 名称候选 {tm.get('name_candidates', 0):.2f}s / "
          f"内容分析 {tm.get('content_analysis', 0):.2f}s / 成对评分 {tm.get('pair_scoring', 0):.2f}s / "
          f"分组 {tm.get('grouping', 0):.2f}s）")
    for wmsg in s.get("warnings") or []:
        w(f"- 运行警告：{wmsg}")
    if result.skipped:
        reasons: dict[str, int] = {}
        for _, why in result.skipped:
            reasons[why] = reasons.get(why, 0) + 1
        w("- 跳过的条目：" + "；".join(f"{k} {v} 项" for k, v in sorted(reasons.items())))
    if result.errors:
        w(f"- 读取错误 {len(result.errors)} 项：")
        for p, why in result.errors[:20]:
            w(f"  - {_md(p)}：{why}")
    w("")

    # ---------------- 如何执行
    h2("如何执行与恢复")
    w("扫描本身**不改动任何文件**。确认报告后按下面两步走：")
    w("")
    w("**删除参考（`--mode delete`，不可恢复）**：")
    w("")
    w(f"- 直接删除：**{s['redundant_files']} 个**字节完全一致的冗余副本（扫描时全文件哈希已确认，约可释放 {human_size(s['reclaimable_bytes'])}）；执行前只做 size+mtime 快照校验，不再重算哈希（要更严谨可加 `--verify-exact` 再算一次哈希）。")
    w(f"- 校验后删除：**{len(result.suspect_high)} 对**高度疑似一致（未哈希，只按“名称×大小×严格时长”判定）——执行时逐对先做**全文哈希**（此时剩余文件已很少，成本可接受），只有字节真正一致才删除浅层的那一份，不一致则跳过并记录。")
    w("")
    w("```bash")
    w("# 第一步：预览删除清单（不加 --apply --yes 不改动任何文件）")
    w("python dedup.py apply --plan <本报告目录>/plan.json --mode delete --include-suspect-high")
    w("# 第二步：确认后执行删除（精确副本直接删；高度疑似对先全文哈希，一致才删）")
    w("python dedup.py apply --plan <本报告目录>/plan.json --mode delete --include-suspect-high --apply --yes")
    w("```")
    w("")
    w("**保守模式（默认 `--mode quarantine`，可还原）**：把冗余副本移入隔离区而非删除，很适合先跑一遍观察：")
    w("")
    w("```bash")
    w("python dedup.py apply --plan <本报告目录>/plan.json --apply --yes")
    w("# 可选：同时处理 ② 文本一致文档（--include-resaved）、③ 高度疑似一致（--include-suspect-high，先全文哈希再移动）")
    w("python dedup.py apply --plan <本报告目录>/plan.json --include-suspect-high --apply --yes")
    w("# 隔离目录默认在扫描根目录上一级：.dupfind_quarantine/<时间戳>/files/...；还原：")
    w("python dedup.py restore --manifest <隔离目录>/manifest.json --apply --yes")
    w("```")
    w("")
    w("**只扫描、暂不删除时**：报告目录（`report.md` / `files.csv` / `plan.json`）就是保存下来的扫描结果；`plan.json` 内含每个待处理文件扫描时的 `size + mtime_ns` 快照。之后执行前逐个核对快照，**文件在扫描后被改动或删除的自动跳过**并提示重新扫描——因此保存的扫描结果只在文件未被修改时有效。")
    w("")

    # ---------------- 判定口径
    h2("判定口径与已知局限")
    w("- **默认报告只列可删除/高置信候选**：① 字节完全一致 ② 文本一致可合并 ③/④ 快速通道“名称相近 + 字节数一致”。"
      "其余（同源版本、部分重叠、同名冲突、仅大小一致的潜在项）属“建议保留/低优先级”，默认隐藏，加 `--include-keep` 才输出。")
    w("- **自动去重只认字节**：大小 + 全文件哈希一致。视频与 ≥ `--skip-hash-mb` 的大文件默认不做任何哈希，不会被自动去重（`--hash-videos` / `--skip-hash-mb` 可调整）。")
    w("- **多维判断（严格版）**：快速通道文件要求**字节数严格相等**且 **视频时长严格一致**（`|Δ| ≤ video_dur_tol`，默认 0.05s；无百分比容差）后才进入打分——名称高度相似(≥0.85 或同名) 记 2 分，名称较近(≥0.72) 记 1 分，时长严格一致 +1 分；≥2 分 → 高度疑似（3.1），1 分 → 疑似（3.2），0 分 → 潜在一致（默认隐藏）。时长不一致的同大小视频直接排除（不进任何疑似类别）；视频时长无法读取时最高只判 3.2；非视频快速通道文件没有时长维度，按名称 2/1/0 分归类。")
    w("- **视频时长**：MP4/MOV/M4V/3GP 用内置解析器直接读 `moov/mvhd`（只读文件头、跳过 mdat、不开子进程），其他容器或解析失败时退回 ffprobe（若系统有）；`--video-duration off` 可关闭，`--video-dur-tol` 调整严格容差（默认 0.05 秒）。时长一致但大小不同仅归入潜在一致（默认隐藏）；时长不一致且大小一致不入疑似。")
    w("- **哈希算法**：默认自动选择（有 xxhash 用 xxh3-128，否则 blake2b-128）；plan 哈希令牌带算法标签，`apply` 按标签复算，可跨解释器校验。")
    w("- **名称只用于提示与选保留件**，从不单独作为删除依据；3.1 的“几乎可确定”仍须依赖 `--include-suspect-high` 的全文校验后才会移动。固定时长录制（`VID_0001`/`VID_0002` 同时长同大小）可能误报，切勿跳过校验。")
    w("- **保留件选择：目录层级更深者优先**——层级越深代表分类越完善，浅层/根目录的副本才是被隔离的一方；同层级再比较文件名规范度、修改时间、备份/隐藏等信号（报告“保留依据”中给出逐项分值）。")
    w("- **文本抽取**：ZIP 容器内置；PDF 文本需 PyMuPDF 或 pypdf；旧版 `.doc/.xls` 不抽文本。图片 dHash 需 Pillow（汉明 ≤ 8 视觉同源、≤ 16 人工确认；纯色/低对比度/过小图片跳过）。")
    w("- **可选增强**：`--video-probe auto` 用 ffprobe 读取视频时长/分辨率/编码，仅补充“潜在一致”线索（默认关闭）；>4MB 且 ≤64MB 文件的内容分块为 64KB 定长，仅作版本提示。")
    w("- 名称模糊召回依赖字符 bigram 倒排与长度差/共享 bigram 剪枝；极短或完全不同前缀的名称不会被配对，但也不会被删除。")
    w("")
    return "\n".join(out)


# ------------------------------------------------------------------ CSV

def write_csv(result: ScanResult, path: str):
    files = result.files
    inc = bool(result.options.include_keep)
    header = ["category", "group_id", "role", "label", "rel_path", "size_bytes",
              "name_key", "name_sim", "jaccard", "overlap", "text_jaccard", "image_sim",
              "video_meta", "video_duration", "counterpart", "note"]
    rows = []

    def member(cat, gid, role, label, idx, counterpart, note):
        r = files[idx]
        return [cat, gid, role, label, r.rel, r.size, r.name_key,
                "", "", "", "", "", (r.vmeta and _vmeta_txt(r.vmeta)) or "",
                (f"{r.dur:.1f}s" if r.dur else ""), counterpart, note]

    def edge_row(cat, gid, e, note):
        return [cat, gid, "edge", e.label, f"{files[e.a].rel} <> {files[e.b].rel}", "",
                "", f"{e.name_sim:.3f}", _p(e.jaccard), _p(e.overlap),
                _p(e.text_jaccard), _p(e.image_sim), e.video_note or "", e.dur_note or "", "", note]

    # ---- 默认输出（可删除 / 高置信候选）
    for c in result.exact:
        for m in c.redundant:
            r = files[m]
            sim = nm.name_similarity(files[c.keeper].name_key, r.name_key, 0.0) \
                if (files[c.keeper].name_key and r.name_key) else 0.0
            rows.append(["exact", c.cid, "redundant", "EXACT", r.rel, r.size, r.name_key,
                         f"{sim:.3f}", "", "", "", "", "", files[c.keeper].rel, "字节一致，可隔离"])
        rows.append(member("exact", c.cid, "keeper", "EXACT", c.keeper, "", "建议保留"))
        for m in c.hardlinked:
            rows.append(member("exact", c.cid, "hardlink", "EXACT", m, files[c.keeper].rel, "硬链接，不移除"))
    for g in result.resaved:
        for i in g.items:
            rows.append(member("resaved", g.gid, "member", "RESAVED", i, "", "文本一致、字节不同；默认保留，可选合并"))
        for e in g.edges:
            rows.append(edge_row("resaved", g.gid, e, "证据"))
    for cat, label, edges, note_kind in (
        ("suspect_high", "SUSPECT_HIGH", result.suspect_high, "高度疑似一致"),
        ("suspect_likely", "SUSPECT_LIKELY", result.suspect_likely, "疑似一致（名称较近+大小一致）"),
    ):
        for e in edges:
            fa, fb = files[e.a], files[e.b]
            k, _ = choose_keeper([fa, fb])
            dpart = f"；时长 {e.dur_note}" if e.dur_note else ""
            note = f"{note_kind}（名称相似 {e.name_sim:.2f} + 字节数一致 {fa.size}{dpart}）；保留；建议保留 {k.rel if k else fa.rel}"
            rows.append(edge_row(cat, "", e, note))

    # ---- 可选输出（建议保留 / 低优先级）
    if inc:
        for g in result.near:
            for i in g.items:
                rows.append(member("near", g.gid, "member", "NEAR_VERSION", i, "", "疑似同源版本；保留"))
            for e in g.edges:
                rows.append(edge_row("near", g.gid, e, "证据"))
        for e in result.partial:
            rows.append(edge_row("partial", "", e, "内容部分重叠；保留"))
        for g in result.name_groups:
            for i in g.items:
                rows.append(member("name", g.gid, "member", "NAME_CLASH", i, "", "名称相近但内容不同；保留"))
            for e in g.edges:
                rows.append(edge_row("name", g.gid, e, "证据"))
        for e in result.suspect_potential:
            fa, fb = files[e.a], files[e.b]
            bits = []
            if e.video_match:
                bits.append("视频元数据一致")
            if fa.size == fb.size:
                bits.append(f"字节数一致({fa.size})")
            if e.name_sim >= 0.45:
                bits.append(f"名称略近({e.name_sim:.2f})")
            rows.append(edge_row("suspect_potential", "", e, "潜在一致（" + "；".join(bits) + "）；保留，低优先级"))
        for i in result.empty:
            rows.append(member("empty", "", "member", "EMPTY", i, "", "空文件；不参与去重"))
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        wr = csv.writer(f)
        wr.writerow(header)
        wr.writerows(rows)


def write_reports(result: ScanResult, outdir: str) -> dict:
    os.makedirs(outdir, exist_ok=True)
    plan = build_plan(result)
    paths = {
        "plan": os.path.join(outdir, "plan.json"),
        "markdown": os.path.join(outdir, "report.md"),
        "csv": os.path.join(outdir, "files.csv"),
    }
    with open(paths["plan"], "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    with open(paths["markdown"], "w", encoding="utf-8") as f:
        f.write(render_markdown(result, plan))
    write_csv(result, paths["csv"])
    return paths

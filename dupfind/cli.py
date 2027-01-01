"""命令行入口：scan（只读）/ apply（隔离或硬链接）/ restore（还原）。"""
from __future__ import annotations

import argparse
import os
import sys
import time

from . import __version__
from . import apply as ap
from .pipeline import ScanOptions, run_scan
from .report import human_size, write_reports


def _ts() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def cmd_scan(args) -> int:
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print(f"错误：目录不存在：{root}", file=sys.stderr)
        return 2
    outdir = os.path.abspath(args.out) if args.out else os.path.join(root, ".dupfind", _ts())
    opts = ScanOptions(
        name_sim=args.name_sim,
        near_jaccard=args.near_jaccard,
        near_overlap=args.near_overlap,
        partial_jaccard=args.partial_jaccard,
        partial_overlap=args.partial_overlap,
        resave_text_jaccard=args.resave_text_jaccard,
        hash_algo=args.hash_algo,
        size_review=args.size_review,
        include_keep=args.include_keep,
        suspect_high_name_sim=args.suspect_high_name_sim,
        skip_hash_min=int(args.skip_hash_mb * 1024 * 1024) if args.skip_hash_mb > 0 else 0,
        video_fast=not args.hash_videos,
        video_duration=args.video_duration,
        video_dur_tol=args.video_dur_tol,
        video_probe=args.video_probe,
        chunk_max_size=int(args.chunk_max_mb * 1024 * 1024),
        fuzzy_scope=args.fuzzy_scope,
        shortlist_size=args.shortlist_size,
        max_name_pairs=args.max_name_pairs,
        jobs=args.jobs,
        workers=args.workers,
        skip_hidden=args.skip_hidden,
        no_default_excludes=args.no_default_excludes,
        extra_exclude_dirs=tuple(args.exclude_dir or ()),
        extra_exclude_globs=tuple(args.exclude_glob or ()),
    )
    t0 = time.time()
    res = run_scan(root, opts)
    paths = write_reports(res, outdir)
    s = res.stats
    dt = time.time() - t0

    print(f"扫描完成：{s['files_scanned']} 个文件 / {s.get('dirs_scanned', 1)} 个目录（最深 {s.get('max_depth', 0)} 层，{human_size(s['total_bytes'])}），用时 {dt:.1f}s")
    cap = s["capabilities"]
    txt = "docx/xlsx/pptx/odt" + (f" + PDF({cap['pdf_backend']})" if cap["pdf_text"] else "（PDF 未启用文本比对，缺 PyMuPDF/pypdf）")
    print(f"  环境：CPU {s.get('cpu_count', 0)} 逻辑核；哈希线程 {s.get('threads', 1)}；内容分析进程 {s.get('workers', 1)}；"
          f"哈希 {s['hash_algo']}；文本指纹 {txt}；图片 dHash {'开' if cap['image_hash'] else '关（缺 Pillow）'}；"
          f"视频时长 {'开' if opts.video_duration != 'off' else '关'}；视频元数据(ffprobe) {'开' if cap.get('video_probe') and opts.video_probe != 'off' else '关'}")
    tm = s.get("timings") or {}
    if tm:
        print("  耗时：" + " / ".join(
            f"{label} {tm.get(key, 0.0):.2f}s" for key, label in (
                ("enumerate", "枚举"), ("exact_hash", "精确哈希"), ("name_candidates", "名称候选"),
                ("content_analysis", "内容分析"), ("pair_scoring", "成对评分"), ("grouping", "分组"))))
    for wmsg in s.get("warnings", []):
        print(f"  警告：{wmsg}", file=sys.stderr)
    print(f"  ① 字节完全一致（可安全去重）：{s['exact_clusters']} 组 / {s['redundant_files']} 个冗余副本，可释放 {human_size(s['reclaimable_bytes'])}")
    print(f"  ② 文本一致但字节不同（可合并）  ：{s['resaved_groups']} 组，加 --include-resaved 可释放 {human_size(s['resaved_bytes_if_merged'])}")
    print(f"  ③ 高度疑似一致（名称高度相似/名近+严格同时长，且字节数严格一致，未哈希）：{s['suspect_high_pairs']} 对（保留；可用 apply --include-suspect-high 校验后隔离）")
    print(f"  ④ 疑似一致（名较近或时长严格一致，且字节数严格一致，未哈希）：{s['suspect_likely_pairs']} 对（保留，建议人工确认）")
    hidden = (s['near_groups'], s['partial_pairs'], s['name_groups'], s['suspect_potential_pairs'])
    if args.include_keep:
        print(f"  ⑤ 疑似同源版本（保留）          ：{s['near_groups']} 组")
        print(f"  ⑥ 内容部分重叠（保留）          ：{s['partial_pairs']} 对")
        print(f"  ⑦ 同名/近名但内容不同（保留）  ：{s['name_groups']} 组")
        print(f"  ⑧ 潜在一致（仅同大小/视频元数据，保留）：{s['suspect_potential_pairs']} 对（低优先级）")
    else:
        print(f"  （已隐藏建议保留/低优先级：同源版本 {hidden[0]} 组、部分重叠 {hidden[1]} 对、名称冲突 {hidden[2]} 组、潜在一致 {hidden[3]} 对；加 --include-keep 输出）")
    print(f"  快速通道（视频/大文件，不读内容不哈希）：{s['fast_path_files']} 个；空文件 {s['empty_files']} 个；"
          f"硬链接 {s['hardlinked_skipped']} 个；读取错误 {s['files_with_errors']} 个；跳过 {s['skipped_entries']} 项")
    if s["name_pairs_truncated"]:
        print("  注意：名称候选对数量触达上限被截断，可调大 --max-name-pairs", file=sys.stderr)
    print("")
    print(f"报告目录：{outdir}")
    print(f"  - {paths['markdown']}")
    print(f"  - {paths['csv']}")
    print(f"  - {paths['plan']}")
    if s["redundant_files"] or s["suspect_high_pairs"]:
        print("")
        print("删除参考（扫描未改动任何文件；先预览，确认无误再加 --apply --yes 执行）：")
        print(f"  A. 直接删除（推荐流程）：精确副本 {s['redundant_files']} 个由哈希确认直接删；"
              f"高度疑似一致 {s['suspect_high_pairs']} 对先全文哈希、一致才删（不可恢复）")
        print(f'     python dedup.py apply --plan "{paths["plan"]}" --mode delete --include-suspect-high')
        print(f'     python dedup.py apply --plan "{paths["plan"]}" --mode delete --include-suspect-high --apply --yes')
        print(f'  B. 保守隔离（可还原，默认模式）：只处理精确副本')
        print(f'     python dedup.py apply --plan "{paths["plan"]}"')
        print(f'     python dedup.py apply --plan "{paths["plan"]}" --apply --yes')
        print("  不执行删除时无需其他操作：报告即保存的扫描结果（plan.json 含文件大小/修改时间快照，")
        print("  之后文件若有改动，执行时会自动跳过并提示重新扫描）。")
    return 0


def cmd_apply(args) -> int:
    execute = bool(args.apply and args.yes)
    stats = ap.apply_plan(
        args.plan, mode=args.mode, include_resaved=args.include_resaved,
        include_suspect_high=args.include_suspect_high,
        quarantine=args.quarantine, execute=execute, verify_exact=args.verify_exact,
    )
    if not execute:
        extra = f"（其中高度疑似一致对 {stats['planned_suspect_files']} 个，执行时将逐一全文哈希校验）" if stats.get("planned_suspect_files") else ""
        if args.mode == "delete":
            print(f"预览（未改动任何文件）：删除模式将永久删除 {stats['planned_files']} 个文件{extra}"
                  f"，约释放 {human_size(stats['planned_bytes'])}（不可恢复）")
            print("  精确副本：直接删除（哈希已确认；执行前仅核对 size+mtime 快照"
                  + ("，并复算哈希（--verify-exact）" if args.verify_exact else "") + "）")
            if stats.get("planned_suspect_files"):
                print("  高度疑似一致：逐对先做全文哈希，字节一致才删除浅层的那一份")
            print("  文件在扫描后被修改过的会自动跳过并提示重新扫描")
        else:
            print(f"预览（未改动任何文件）：计划处理 {stats['planned_files']} 个文件{extra}"
                  f"，精确副本可释放 {human_size(stats['planned_bytes'])}")
        for it in stats.get("preview", []):
            print(f"  [{it['cluster']}] {it['rel']}  ← 保留 {it['keeper']}")
        if stats["planned_files"] > len(stats.get("preview", [])):
            print(f"  ... 另有 {stats['planned_files'] - len(stats.get('preview', []))} 个")
        print("")
        print("确认无误后追加 --apply --yes 才会真正执行。")
        return 0
    if stats["mode"] == "delete":
        print(f"已永久删除 {stats['deleted']} 个文件，释放 {human_size(stats['bytes_freed_after_confirm'])}")
        print(f"删除日志：{stats['delete_log']}")
        if stats["skipped"]:
            print(f"  跳过 {len(stats['skipped'])} 个（详见下方原因；被修改/校验不一致/全文哈希不同的一律未删除）")
        print("本次去重结束。删除不可恢复；如希望保留可还原性，请使用默认的 quarantine 模式。")
    elif stats["mode"] == "quarantine":
        print(f"已移入隔离区 {stats['moved']} 个文件，释放 {human_size(stats['bytes_freed_after_confirm'])}")
        print(f"隔离目录：{stats['quarantine_dir']}")
        print(f"清单：{stats['manifest']}")
        print(f"还原：python dedup.py restore --manifest \"{stats['manifest']}\" --apply --yes")
    else:
        print(f"已改为硬链接 {stats['linked']} 个文件，释放 {human_size(stats['bytes_freed_after_confirm'])}")
        print(f"日志：{stats['manifest']}")
    for s in stats["skipped"][:30]:
        print(f"  跳过：{s['rel']}（{s['reason']}）")
    for e in stats["errors"][:30]:
        print(f"  失败：{e['rel']}（{e['error']}）")
    if len(stats["skipped"]) > 30 or len(stats["errors"]) > 30:
        print(f"  ... 共跳过 {len(stats['skipped'])} 个、失败 {len(stats['errors'])} 个")
    did_nothing = (stats["planned_files"] > 0 and stats["moved"] == 0 and stats["linked"] == 0
                   and stats.get("deleted", 0) == 0 and bool(stats["skipped"]))
    if did_nothing:
        print("  注意：没有任何文件被处理（全部被跳过），请查看上面的跳过原因。", file=sys.stderr)
    return 0 if (not stats["errors"] and not did_nothing) else 1


def cmd_restore(args) -> int:
    execute = bool(args.apply and args.yes)
    stats = ap.restore_manifest(args.manifest, execute=execute)
    if not execute:
        print(f"预览（未改动任何文件）：清单共 {stats['total']} 个文件，可还原 {stats.get('would_restore', 0)} 个")
        print("确认后追加 --apply --yes 才会真正执行。")
        return 0
    print(f"已还原 {stats['restored']} / {stats['total']} 个文件")
    for s in stats["skipped"][:30]:
        print(f"  跳过：{s['rel']}（{s['reason']}）")
    for e in stats["errors"][:30]:
        print(f"  失败：{e['rel']}（{e['error']}）")
    return 0 if not stats["errors"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dedup.py",
        description="保守型重复文件审计与去重工具：只对字节完全一致的文件动手，相近文件仅报告。",
    )
    p.add_argument("--version", action="version", version=f"dupfind {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scan", help="只读扫描目录，生成报告（不改动任何文件）")
    sp.add_argument("root", help="要扫描的目录")
    sp.add_argument("-o", "--out", default=None, help="报告输出目录（默认 <root>/.dupfind/<时间戳>）")
    sp.add_argument("--name-sim", type=float, default=0.72, help="文件名相似度阈值（默认 0.72）")
    sp.add_argument("--near-jaccard", type=float, default=0.60, help="分块 Jaccard ≥ 阈值判为同源版本（默认 0.60）")
    sp.add_argument("--near-overlap", type=float, default=0.80, help="较小一侧覆盖率 ≥ 阈值判为同源版本（默认 0.80）")
    sp.add_argument("--partial-jaccard", type=float, default=0.30, help="中度重叠下限 Jaccard（默认 0.30）")
    sp.add_argument("--partial-overlap", type=float, default=0.50, help="中度重叠下限覆盖率（默认 0.50）")
    sp.add_argument("--resave-text-jaccard", type=float, default=0.70, help="容器文本相似度 ≥ 阈值判为文本同源（默认 0.70）")
    sp.add_argument("--hash-algo", choices=["auto", "b2-128", "xxh3-128"], default="auto",
                    help="精确哈希算法：auto 有 xxhash 时用 xxh3-128，否则 blake2b-128；令牌带算法标签，apply 可按标签复算")
    sp.add_argument("--size-review", choices=["all", "off"], default="all",
                    help="未哈希快速通道文件的大小一致筛查（默认 all；全部保留，不删除）；off 关闭")
    sp.add_argument("--include-keep", action="store_true",
                    help="报告中额外输出“建议保留/低优先级”类别（同源版本、部分重叠、同名冲突、仅大小一致的潜在项）；默认只输出可删除/高置信候选")
    sp.add_argument("--suspect-high-name-sim", type=float, default=0.85,
                    help="“名称高度相似”阈值：未哈希文件名称相似度 ≥ 该值且字节数一致 → 高度疑似一致（默认 0.85）")
    sp.add_argument("--skip-hash-mb", type=float, default=64.0,
                    help="非视频文件 ≥ 该大小走快速通道（不哈希，只按名称+大小归类；默认 64MB；0 表示不按大小跳过）")
    sp.add_argument("--hash-videos", action="store_true",
                    help="默认视频扩展名走快速通道不哈希；加此参数则视频也参与哈希/内容分析（较慢）")
    sp.add_argument("--video-dur-tol", type=float, default=0.05,
                    help="视频时长“严格一致”的容差秒数，仅容忍容器取整误差（默认 0.05；不再有百分比容差，相差 1 秒即算不一致）")
    sp.add_argument("--video-duration", choices=["auto", "off"], default="auto",
                    help="auto（默认）：为候选视频读取时长（MP4/MOV 内置读文件头，其他容器用 ffprobe），作为“名称×大小×时长”多维判断的一维；off 关闭")
    sp.add_argument("--video-probe", choices=["auto", "off"], default="off",
                    help="off（默认）：不读完整元数据；auto：用 ffprobe 读取所有视频时长/分辨率/编码作为辅助线索（需系统有 ffprobe）")
    sp.add_argument("--chunk-max-mb", type=float, default=64.0,
                    help="非快速通道文件中超过该大小的不做内容分块模糊比对（默认 64MB）")
    sp.add_argument("--fuzzy-scope", choices=["off", "candidates", "all"], default="candidates",
                    help="内容模糊分析范围：off 关闭；candidates 仅名称/等大小候选（默认）；all 全部文件 + LSH 召回")
    sp.add_argument("--shortlist-size", type=int, default=150, help="同大小分组内做两两模糊比较的最大规模（默认 150）")
    sp.add_argument("--max-name-pairs", type=int, default=300_000, help="名称相似对预算上限（默认 300000，按评分后的对计数，超出即截断并在报告中提示）")
    sp.add_argument("--jobs", type=int, default=0, help="精确哈希并发线程数（默认自动，最多 16）")
    sp.add_argument("--workers", type=int, default=0,
                    help="内容模糊分析进程数：0 自动（候选≥200 个或≥16MB 时按 CPU 启动，最多 24）；1 关闭多进程；N 强制 N 进程")
    sp.add_argument("--skip-hidden", action="store_true", help="跳过隐藏文件/点文件")
    sp.add_argument("--no-default-excludes", action="store_true", help="不启用默认排除（.git、~$* 等）")
    sp.add_argument("--exclude-dir", action="append", default=[], help="额外排除的目录名（可重复）")
    sp.add_argument("--exclude-glob", action="append", default=[], help="额外排除的文件名通配符（可重复）")
    sp.set_defaults(func=cmd_scan)

    ap_ = sub.add_parser("apply", help="按 plan.json 处理冗余副本（默认只预览，需 --apply --yes 才执行）")
    ap_.add_argument("--plan", required=True, help="scan 生成的 plan.json 路径")
    ap_.add_argument("--mode", choices=["quarantine", "hardlink", "delete"], default="quarantine",
                     help="quarantine：移动到隔离目录（可还原，默认）；hardlink：用硬链接替换冗余副本；delete：永久删除（不可恢复；精确副本直接删，高度疑似对先全文哈希一致才删）")
    ap_.add_argument("--verify-exact", action="store_true",
                     help="delete 模式下对精确副本也在删除前复算一次全文件哈希（默认只核对 size+mtime 快照，不重读文件）")
    ap_.add_argument("--include-resaved", action="store_true", help="同时合并“文本一致但字节不同”的文档（默认不处理）")
    ap_.add_argument("--include-suspect-high", action="store_true",
                     help="把“高度疑似一致（名称高度相似/名近+时长严格一致，字节数严格一致，未哈希）”也纳入：处理前逐对做全文哈希校验，字节完全一致才删除/隔离，不一致则跳过")
    ap_.add_argument("--quarantine", default=None, help="隔离目录（默认 <root 的上级>/.dupfind_quarantine/<时间戳>）")
    ap_.add_argument("--apply", action="store_true", help="真正执行（必须与 --yes 同时给出）")
    ap_.add_argument("--yes", action="store_true", help="确认执行")
    ap_.set_defaults(func=cmd_apply)

    rp = sub.add_parser("restore", help="按隔离清单还原文件（默认只预览，需 --apply --yes 才执行）")
    rp.add_argument("--manifest", required=True, help="隔离目录下的 manifest.json")
    rp.add_argument("--apply", action="store_true", help="真正执行（必须与 --yes 同时给出）")
    rp.add_argument("--yes", action="store_true", help="确认执行")
    rp.set_defaults(func=cmd_restore)
    return p


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)

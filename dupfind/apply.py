"""执行层：处理冗余副本——移入隔离区（可还原）/ 改为硬链接 / 永久删除。

三种模式：
  quarantine（默认）：可逆移动，写 manifest，支持 restore。
  hardlink：同内容共享同一份数据，文件名全部保留。
  delete：永久删除（不可恢复），写删除日志；其中“高度疑似一致”对必须先做全文哈希校验，
          字节一致才删；执行前还会按 plan 中的 size+mtime 快照核对文件是否被改过。
所有模式在动手前都会核对扫描快照：文件在扫描后被修改/删除的跳过并提示重新扫描。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import time

from . import content as ct


def _long(p: str) -> str:
    if os.name == "nt" and len(p) >= 240 and not p.startswith("\\\\?\\"):
        return "\\\\?\\" + os.path.abspath(p)
    return p


def _atomic_write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(_long(tmp), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(_long(tmp), _long(path))


def _verify_bytes(path: str, size: int, planned_hash: str) -> tuple[bool, str]:
    """按 plan 记录的哈希令牌复算（带算法标签，可跨 Python 环境验证）。"""
    try:
        st = os.stat(_long(path))
    except OSError as e:
        return False, f"无法访问：{e}"
    if st.st_size != size:
        return False, f"大小已变化（计划 {size}，当前 {st.st_size}）"
    return ct.verify_token(_long(path), size, planned_hash)


def _verify_resaved(keeper_abs: str, dup_abs: str) -> tuple[bool, str]:
    try:
        t1 = ct.extract_text(_long(keeper_abs), os.path.splitext(keeper_abs)[1].casefold())
        t2 = ct.extract_text(_long(dup_abs), os.path.splitext(dup_abs)[1].casefold())
    except Exception as e:  # noqa: BLE001
        return False, f"文本抽取失败：{e}"
    if not t1 or not t2:
        return False, "无法抽取正文文本（当前环境可能缺少 PDF/容器解析依赖）"
    if t1 != t2:
        return False, "正文文本已不一致"
    return True, "ok"


def _stale_reason(plan: dict, root: str, rel: str) -> str | None:
    """核对文件是否仍与扫描时一致（size + mtime_ns 快照）。

    返回 None 表示一致（或旧版 plan 无快照）；否则返回跳过原因。
    """
    snap = plan.get("snapshot")
    if not snap:
        return None
    ent = snap.get(rel)
    if ent is None:
        return None
    try:
        exp_size, exp_mtime = int(ent[0]), int(ent[1])
    except (TypeError, ValueError, IndexError):
        return None
    p = _long(os.path.join(root, rel))
    try:
        st = os.stat(p)
    except OSError as e:
        return f"文件不存在或无法访问（{e}），请重新扫描"
    if st.st_size != exp_size or st.st_mtime_ns != exp_mtime:
        return ("扫描后已修改（快照不匹配：计划 size=%d mtime_ns=%d，当前 size=%d mtime_ns=%d），"
                "保存的扫描结果已失效，请重新扫描" % (exp_size, exp_mtime, st.st_size, st.st_mtime_ns))
    return None


def _pair_staleness(plan: dict, root: str, rel: str, keeper: str) -> str | None:
    """待处理文件与对应保留件都要与扫描时一致，否则跳过（避免误删唯一完好副本）。"""
    return _stale_reason(plan, root, keeper) or _stale_reason(plan, root, rel)


def _pick_quarantine_dir(root: str, explicit: str | None) -> str:
    if explicit:
        return os.path.abspath(explicit)
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    parent = os.path.dirname(os.path.abspath(root).rstrip("\\/"))
    cand = os.path.join(parent, ".dupfind_quarantine", ts)
    try:
        os.makedirs(cand, exist_ok=True)
    except OSError:
        cand = os.path.join(root, ".dupfind", "quarantine", ts)
        os.makedirs(cand, exist_ok=True)
    # 避免同一秒重复执行冲突
    n = 1
    base = cand
    while os.path.exists(os.path.join(cand, "manifest.json")):
        cand = f"{base}-{n}"
        n += 1
    os.makedirs(cand, exist_ok=True)
    return cand


def _collect_tasks(plan: dict, include_resaved: bool, include_suspect_high: bool = False):
    """返回 (tasks, resaved_tasks, suspect_tasks)。"""
    tasks = []
    for c in plan.get("exact_clusters", []):
        for rel in c.get("redundant", []):
            tasks.append({
                "cluster": c["id"], "keeper": c["keeper"], "rel": rel,
                "size": c["size"], "hash": c["hash"],
            })
    resaved = []
    if include_resaved:
        for g in plan.get("resaved_groups", []):
            keeper = g.get("keeper") or (g["items"][0] if g.get("items") else None)
            for rel in g.get("items", []):
                if rel == keeper:
                    continue
                resaved.append({"cluster": g["id"], "keeper": keeper, "rel": rel, "kind": "resaved"})
    suspect = []
    if include_suspect_high:
        for pos, s in enumerate(plan.get("suspect_high_pairs", []), 1):
            a, b = s.get("a"), s.get("b")
            if not a or not b:
                continue
            keeper = s.get("suggested_keeper") or a
            if keeper not in (a, b):
                keeper = a
            rel = b if keeper == a else a
            suspect.append({"cluster": f"S{pos:04d}", "keeper": keeper, "rel": rel,
                            "a": a, "b": b, "kind": "suspect_high"})
    return tasks, resaved, suspect


def apply_plan(plan_path: str, *, mode: str = "quarantine", include_resaved: bool = False,
               include_suspect_high: bool = False, quarantine: str | None = None,
               execute: bool = False, verify_exact: bool = False) -> dict:
    with open(_long(plan_path), "r", encoding="utf-8") as f:
        plan = json.load(f)
    root = plan["root"]
    if not os.path.isdir(root):
        raise SystemExit(f"扫描根目录不存在：{root}")
    if execute and mode not in ("quarantine", "hardlink", "delete"):
        raise SystemExit(f"未知模式：{mode}")
    tasks, resaved, suspect = _collect_tasks(plan, include_resaved, include_suspect_high)
    suspect_preview = []
    for s in suspect:
        try:
            sz = os.path.getsize(_long(os.path.join(root, s["rel"])))
        except OSError:
            sz = 0
        suspect_preview.append({"rel": s["rel"], "keeper": s["keeper"], "cluster": s["cluster"], "size": sz})
    stats = {
        "mode": mode, "root": root, "planned_files": len(tasks) + len(resaved) + len(suspect),
        "planned_bytes": sum(t["size"] for t in tasks) + sum(s["size"] for s in suspect_preview),
        "planned_suspect_files": len(suspect),
        "moved": 0, "bytes_freed_after_confirm": 0, "linked": 0, "deleted": 0,
        "skipped": [], "errors": [], "quarantine_dir": None,
        "manifest": None, "delete_log": None, "execute": bool(execute),
    }

    if not execute:
        stats["preview"] = [
            {"rel": t["rel"], "keeper": t["keeper"], "cluster": t["cluster"], "size": t["size"]}
            for t in (tasks + [{"rel": r["rel"], "keeper": r["keeper"], "cluster": r["cluster"], "size": 0}
                               for r in resaved] + suspect_preview)
        ][:50]
        return stats

    ts = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
    if mode == "quarantine":
        qdir = _pick_quarantine_dir(root, quarantine)
        os.makedirs(os.path.join(qdir, "files"), exist_ok=True)
        manifest = {
            "tool": "dupfind", "schema": 1, "mode": "quarantine", "created_at": ts,
            "root": root, "quarantine_dir": qdir, "entries": [],
        }
        mpath = os.path.join(qdir, "manifest.json")
        _atomic_write_json(mpath, manifest)
        stats["quarantine_dir"], stats["manifest"] = qdir, mpath
        for n, t in enumerate(tasks, 1):
            src = os.path.join(root, t["rel"])
            stale = _pair_staleness(plan, root, t["rel"], t["keeper"])
            if stale:
                stats["skipped"].append({"rel": t["rel"], "reason": stale})
                continue
            ok, why = _verify_bytes(src, t["size"], t["hash"])
            if not ok:
                stats["skipped"].append({"rel": t["rel"], "reason": why})
                continue
            dst_rel = os.path.join("files", t["rel"])
            dst = os.path.join(qdir, dst_rel)
            try:
                os.makedirs(_long(os.path.dirname(dst)), exist_ok=True)
                try:
                    os.replace(_long(src), _long(dst))
                except OSError:
                    shutil.move(_long(src), _long(dst))
            except OSError as e:
                stats["errors"].append({"rel": t["rel"], "error": f"{type(e).__name__}: {e}"})
                continue
            manifest["entries"].append({
                "rel": t["rel"], "quarantine_rel": dst_rel, "cluster": t["cluster"],
                "hash": t["hash"], "size": t["size"], "keeper": t["keeper"],
            })
            stats["moved"] += 1
            stats["bytes_freed_after_confirm"] += t["size"]
            if len(manifest["entries"]) <= 200 or n % 25 == 0:
                _atomic_write_json(mpath, manifest)
        for r in resaved:
            keeper_abs = os.path.join(root, r["keeper"])
            src = os.path.join(root, r["rel"])
            stale = _pair_staleness(plan, root, r["rel"], r["keeper"])
            if stale:
                stats["skipped"].append({"rel": r["rel"], "reason": stale})
                continue
            ok, why = _verify_resaved(keeper_abs, src)
            if not ok:
                stats["skipped"].append({"rel": r["rel"], "reason": why})
                continue
            size = os.path.getsize(_long(src))
            dst_rel = os.path.join("files", r["rel"])
            dst = os.path.join(qdir, dst_rel)
            try:
                os.makedirs(_long(os.path.dirname(dst)), exist_ok=True)
                try:
                    os.replace(_long(src), _long(dst))
                except OSError:
                    shutil.move(_long(src), _long(dst))
            except OSError as e:
                stats["errors"].append({"rel": r["rel"], "error": f"{type(e).__name__}: {e}"})
                continue
            manifest["entries"].append({
                "rel": r["rel"], "quarantine_rel": dst_rel, "cluster": r["cluster"],
                "hash": None, "size": size, "keeper": r["keeper"], "kind": "resaved",
            })
            stats["moved"] += 1
            stats["bytes_freed_after_confirm"] += size
        # ---- 高度疑似一致（未哈希对）：先全文哈希校验，字节一致才移动 ----
        for s in suspect:
            keeper_abs = os.path.join(root, s["keeper"])
            src = os.path.join(root, s["rel"])
            stale = _pair_staleness(plan, root, s["rel"], s["keeper"])
            if stale:
                stats["skipped"].append({"rel": s["rel"], "reason": stale})
                continue
            if not (os.path.isfile(_long(keeper_abs)) and os.path.isfile(_long(src))):
                stats["skipped"].append({"rel": s["rel"], "reason": "疑似一致对中有文件不存在（可能已处理或已移动）"})
                continue
            try:
                if os.path.getsize(_long(keeper_abs)) != os.path.getsize(_long(src)):
                    stats["skipped"].append({"rel": s["rel"], "reason": "全文校验不一致（大小已不同），未移动"})
                    continue
                tok_k = ct.full_token(_long(keeper_abs))
                tok_s = ct.full_token(_long(src))
            except Exception as e:  # noqa: BLE001
                stats["skipped"].append({"rel": s["rel"], "reason": f"全文校验失败：{type(e).__name__}: {e}"})
                continue
            if tok_k != tok_s:
                stats["skipped"].append({"rel": s["rel"], "reason": "全文校验不一致（仅名称/大小相似，实际内容不同），未移动"})
                continue
            size = os.path.getsize(_long(src))
            dst_rel = os.path.join("files", s["rel"])
            dst = os.path.join(qdir, dst_rel)
            try:
                os.makedirs(_long(os.path.dirname(dst)), exist_ok=True)
                try:
                    os.replace(_long(src), _long(dst))
                except OSError:
                    shutil.move(_long(src), _long(dst))
            except OSError as e:
                stats["errors"].append({"rel": s["rel"], "error": f"{type(e).__name__}: {e}"})
                continue
            manifest["entries"].append({
                "rel": s["rel"], "quarantine_rel": dst_rel, "cluster": s["cluster"],
                "hash": tok_s, "size": size, "keeper": s["keeper"], "kind": "suspect_high",
            })
            stats["moved"] += 1
            stats["bytes_freed_after_confirm"] += size
        _atomic_write_json(mpath, manifest)
        return stats

    if mode == "delete":
        # 永久删除：精确副本（哈希已确认）直接删；“高度疑似一致”对先全文哈希，一致才删
        log_dir = os.path.join(root, ".dupfind")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"deleted-{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        log = {"tool": "dupfind", "schema": 1, "mode": "delete", "created_at": ts,
               "root": root, "entries": []}
        stats["delete_log"] = log_path

        def _unlink(rel, **meta):
            src = os.path.join(root, rel)
            try:
                size = os.path.getsize(_long(src))
            except OSError as e:
                stats["errors"].append({"rel": rel, "error": f"{type(e).__name__}: {e}"})
                return False
            try:
                os.unlink(_long(src))
            except OSError as e:
                stats["errors"].append({"rel": rel, "error": f"{type(e).__name__}: {e}"})
                return False
            log["entries"].append({"rel": rel, "size": size,
                                   "deleted_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                                   **meta})
            stats["deleted"] += 1
            stats["bytes_freed_after_confirm"] += size
            if len(log["entries"]) % 50 == 0:
                _atomic_write_json(log_path, log)
            return True

        # 1) 精确副本：扫描时已全文件哈希确认 → 直接删除（只核对快照，不重读内容；
        #    --verify-exact 时再复算一次哈希，更保守）
        for t in tasks:
            stale = _pair_staleness(plan, root, t["rel"], t["keeper"])
            if stale:
                stats["skipped"].append({"rel": t["rel"], "reason": stale})
                continue
            if verify_exact:
                ok, why = _verify_bytes(os.path.join(root, t["rel"]), t["size"], t["hash"])
                if not ok:
                    stats["skipped"].append({"rel": t["rel"], "reason": why})
                    continue
            _unlink(t["rel"], keeper=t["keeper"], cluster=t["cluster"], hash=t["hash"], kind="exact")

        # 2) 文本一致的重存文档（可选）
        for r in resaved:
            stale = _pair_staleness(plan, root, r["rel"], r["keeper"])
            if stale:
                stats["skipped"].append({"rel": r["rel"], "reason": stale})
                continue
            ok, why = _verify_resaved(os.path.join(root, r["keeper"]), os.path.join(root, r["rel"]))
            if not ok:
                stats["skipped"].append({"rel": r["rel"], "reason": why})
                continue
            _unlink(r["rel"], keeper=r["keeper"], cluster=r["cluster"], hash=None, kind="resaved")

        # 3) 高度疑似一致：剩余量小，删除前逐对做全文哈希，字节一致才删
        for s in suspect:
            keeper_abs = os.path.join(root, s["keeper"])
            src = os.path.join(root, s["rel"])
            stale = _pair_staleness(plan, root, s["rel"], s["keeper"])
            if stale:
                stats["skipped"].append({"rel": s["rel"], "reason": stale})
                continue
            if not (os.path.isfile(_long(keeper_abs)) and os.path.isfile(_long(src))):
                stats["skipped"].append({"rel": s["rel"], "reason": "疑似一致对中有文件不存在（可能已处理或已移动）"})
                continue
            try:
                if os.path.getsize(_long(keeper_abs)) != os.path.getsize(_long(src)):
                    stats["skipped"].append({"rel": s["rel"], "reason": "全文校验不一致（大小已不同），未删除"})
                    continue
                tok_k = ct.full_token(_long(keeper_abs))
                tok_s = ct.full_token(_long(src))
            except Exception as e:  # noqa: BLE001
                stats["skipped"].append({"rel": s["rel"], "reason": f"全文校验失败：{type(e).__name__}: {e}"})
                continue
            if tok_k != tok_s:
                stats["skipped"].append({"rel": s["rel"],
                                         "reason": "全文校验不一致（仅名称/大小/时长相似，实际内容不同），未删除"})
                continue
            _unlink(s["rel"], keeper=s["keeper"], cluster=s["cluster"], hash=tok_s, kind="suspect_high")

        _atomic_write_json(log_path, log)
        return stats

    # ---- hardlink 模式
    log_path = os.path.join(root, ".dupfind", f"hardlink-{int(time.time())}.json")
    os.makedirs(os.path.join(root, ".dupfind"), exist_ok=True)
    log = {"tool": "dupfind", "mode": "hardlink", "created_at": ts, "root": root, "entries": []}
    stats["manifest"] = log_path
    for t in tasks:
        src = os.path.join(root, t["rel"])
        keeper_abs = os.path.join(root, t["keeper"])
        stale = _pair_staleness(plan, root, t["rel"], t["keeper"])
        if stale:
            stats["skipped"].append({"rel": t["rel"], "reason": stale})
            continue
        ok, why = _verify_bytes(src, t["size"], t["hash"])
        if not ok:
            stats["skipped"].append({"rel": t["rel"], "reason": why})
            continue
        ok2, why2 = _verify_bytes(keeper_abs, t["size"], t["hash"])
        if not ok2:
            stats["skipped"].append({"rel": t["rel"], "reason": f"保留件校验失败：{why2}"})
            continue
        tmp = src + ".dupfind_linktmp"
        try:
            try:
                os.unlink(_long(tmp))
            except OSError:
                pass
            os.link(_long(keeper_abs), _long(tmp))
            os.replace(_long(tmp), _long(src))
        except OSError as e:
            try:
                os.unlink(_long(tmp))
            except OSError:
                pass
            stats["errors"].append({"rel": t["rel"], "error": f"硬链接失败（可能跨卷或文件系统不支持）：{e}"})
            continue
        log["entries"].append({"rel": t["rel"], "keeper": t["keeper"], "cluster": t["cluster"], "hash": t["hash"]})
        stats["linked"] += 1
        stats["bytes_freed_after_confirm"] += t["size"]
    _atomic_write_json(log_path, log)
    return stats


def restore_manifest(manifest_path: str, *, execute: bool = False) -> dict:
    with open(_long(manifest_path), "r", encoding="utf-8") as f:
        m = json.load(f)
    if m.get("mode") != "quarantine":
        raise SystemExit("该 manifest 不是隔离模式生成，无法还原（硬链接模式无需还原，内容未变）。")
    qdir = m["quarantine_dir"]
    root = m["root"]
    entries = m.get("entries", [])
    stats = {"total": len(entries), "restored": 0, "skipped": [], "errors": [], "execute": bool(execute)}
    if not execute:
        pending = [e for e in entries if not os.path.exists(_long(os.path.join(root, e["rel"])))]
        stats["would_restore"] = len(pending)
        return stats
    for e in entries:
        src = os.path.join(qdir, e["quarantine_rel"])
        dst = os.path.join(root, e["rel"])
        if not os.path.exists(_long(src)):
            stats["skipped"].append({"rel": e["rel"], "reason": "隔离区中找不到该文件"})
            continue
        if os.path.exists(_long(dst)):
            stats["skipped"].append({"rel": e["rel"], "reason": "原位置已存在同名文件"})
            continue
        try:
            os.makedirs(_long(os.path.dirname(dst)), exist_ok=True)
            try:
                os.replace(_long(src), _long(dst))
            except OSError:
                shutil.move(_long(src), _long(dst))
        except OSError as ex:
            stats["errors"].append({"rel": e["rel"], "error": f"{type(ex).__name__}: {ex}"})
            continue
        stats["restored"] += 1
    # 清理隔离区空目录（只删空目录，不删文件）
    files_dir = os.path.join(qdir, "files")
    if os.path.isdir(files_dir):
        for dirpath, dirnames, filenames in os.walk(files_dir, topdown=False):
            if dirpath == files_dir:
                continue
            try:
                if not os.listdir(dirpath):
                    os.rmdir(dirpath)
            except OSError:
                pass
    return stats

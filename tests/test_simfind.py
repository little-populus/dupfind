"""simfind.py 自测：合成图片/视频（含缩放、重编码、换容器、精确副本、无关项）。"""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _run(*args):
    return subprocess.run([sys.executable, os.path.join(PROJ, "simfind.py"), *args],
                          capture_output=True, text=True, encoding="utf-8", cwd=PROJ)


def test_deps():
    try:
        import numpy  # noqa: F401
        import PIL  # noqa: F401
    except Exception as e:  # noqa: BLE001
        print(f"  [skip] simfind 测试需要 Pillow/numpy：{e}")
        return False
    return True


def build_fixture(root):
    from PIL import Image, ImageDraw, ImageEnhance
    ff = shutil.which("ffmpeg")
    if not ff:
        for c in (os.path.expanduser("~/scoop/shims/ffmpeg.exe"),
                  os.path.expanduser("~/scoop/apps/ffmpeg/current/bin/ffmpeg.exe")):
            if os.path.isfile(c):
                ff = c
                break
    img_dir = os.path.join(root, "images")
    vid_dir = os.path.join(root, "videos")
    os.makedirs(img_dir)
    os.makedirs(vid_dir)
    rnd = random.Random(7)

    # --- 基础照片（渐变 + 彩色几何块）
    w, h = 1200, 900
    base = Image.new("RGB", (w, h), (235, 230, 220))
    d = ImageDraw.Draw(base)
    for y in range(h):
        d.line([(0, y), (w, y)], fill=(int(60 + 120 * y / h), int(90 + 90 * y / h), int(180 - 60 * y / h)))
    for _ in range(60):
        x0, y0 = rnd.randint(0, w - 120), rnd.randint(0, h - 120)
        box = [x0, y0, x0 + rnd.randint(40, 160), y0 + rnd.randint(30, 140)]
        if rnd.random() < 0.5:
            d.rectangle(box, fill=(rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(0, 255)))
        else:
            d.ellipse(box, fill=(rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(0, 255)))
    d.rectangle([420, 300, 780, 520], fill=(250, 250, 240), outline=(20, 20, 20), width=8)
    p = os.path.join(img_dir, "photo.jpg")
    base.save(p, quality=92)
    shutil.copyfile(p, os.path.join(img_dir, "photo (1).jpg"))                 # 精确副本
    # 深层归档副本：证明“建议保留”优先选目录层级更深的那一份（分类更完善）
    deep_dir = os.path.join(root, "archive", "2026", "旅行")
    os.makedirs(deep_dir)
    shutil.copyfile(p, os.path.join(deep_dir, "photo.jpg"))
    base.resize((600, 450), Image.Resampling.LANCZOS).save(os.path.join(img_dir, "photo_small.jpg"), quality=70)
    base.save(os.path.join(img_dir, "photo_q40.jpg"), quality=40)
    base.save(os.path.join(img_dir, "photo.webp"), quality=80)
    ImageEnhance.Brightness(base).enhance(1.15).save(os.path.join(img_dir, "photo_bright.jpg"), quality=85)

    # --- 无关照片
    other = Image.new("RGB", (1000, 750), (30, 30, 40))
    d2 = ImageDraw.Draw(other)
    for _ in range(70):
        x0, y0 = rnd.randint(0, 900), rnd.randint(0, 650)
        d2.polygon([(x0, y0), (x0 + 80, y0 + 40), (x0 + 30, y0 + 90)],
                   fill=(rnd.randint(0, 255), rnd.randint(0, 200), rnd.randint(0, 255)))
    other.save(os.path.join(img_dir, "other.png"))
    d2.rectangle([0, 0, 1000, 750], fill=(200, 60, 60))
    other.save(os.path.join(img_dir, "other_red.jpg"), quality=85)

    # --- 低对比度纯色图（不应互相误判为相似）
    Image.new("RGB", (400, 300), (250, 250, 250)).save(os.path.join(img_dir, "white.png"))
    Image.new("RGB", (400, 300), (30, 60, 160)).save(os.path.join(img_dir, "blue.png"))

    # --- 视频
    if ff:
        def run_ff(args):
            return subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *args],
                                  capture_output=True, text=True).returncode == 0

        v0 = os.path.join(vid_dir, "vid.mp4")
        ok = run_ff(["-f", "lavfi", "-i", "testsrc2=duration=4:size=320x240:rate=15",
                     "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", v0])
        if ok:
            shutil.copyfile(v0, os.path.join(vid_dir, "vid copy.mp4"))
            run_ff(["-i", v0, "-vf", "scale=160:120", "-c:v", "libx264", "-preset", "ultrafast",
                    "-crf", "32", "-pix_fmt", "yuv420p", os.path.join(vid_dir, "vid_small.mp4")])
            run_ff(["-i", v0, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
                    "-pix_fmt", "yuv420p", os.path.join(vid_dir, "vid_reencode.mkv")])
            run_ff(["-f", "lavfi", "-i", "smptebars=duration=4:size=320x240:rate=15",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    os.path.join(vid_dir, "bars.mp4")])
            # 同一静态画面的 2 秒节选：被 4 秒版 100% 覆盖 → 应判为“可清理副本”（保留更长的）
            run_ff(["-f", "lavfi", "-i", "smptebars=duration=2:size=320x240:rate=15",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    os.path.join(vid_dir, "bars_short.mp4")])
    return ff is not None


def test_clean_cmd():
    """simfind clean：默认只预览；--apply --yes 才删；删前复核指纹/覆盖/快照；被改动的跳过。"""
    if not test_deps():
        return
    with tempfile.TemporaryDirectory(prefix="simfind_clean_") as tmp:
        root = os.path.join(tmp, "media")
        build_fixture(root)
        out = os.path.join(tmp, "out")
        r = _run(root, "-o", out, "--workers", "4")
        _check(r.returncode == 0, f"scan 失败：{r.stderr}")
        plan_path = os.path.join(out, "sim_plan.json")
        plan = json.load(open(plan_path, encoding="utf-8"))
        _check(plan.get("snapshot"), "sim_plan.json 应包含文件快照")
        cleanup = plan.get("cleanup", [])
        _check(len(cleanup) >= 5, f"cleanup 过少：{len(cleanup)}")

        def snapshot_tree():
            res = set()
            for d, _sub, fs in os.walk(root):
                if ".simfind" in d.replace("\\", "/").split("/"):
                    continue
                for f in fs:
                    res.add(os.path.relpath(os.path.join(d, f), root).replace("\\", "/"))
            return res

        before = snapshot_tree()
        r = _run("clean", "--plan", plan_path)
        _check(r.returncode == 0 and "预览" in r.stdout and "未改动" in r.stdout, f"clean 预览异常：{r.stdout}{r.stderr}")
        _check(snapshot_tree() == before, "clean 预览不得改动任何文件")

        # 改动其中一个可清理文件（追加字节）→ 删除时应跳过并提示重新运行 simfind
        changed_rel = next(c["rel"] for c in cleanup if c["rel"].replace("\\", "/").endswith("photo_q40.jpg"))
        with open(os.path.join(root, changed_rel), "ab") as f:
            f.write(b"tampered")
        r = _run("clean", "--plan", plan_path, "--apply", "--yes", "--workers", "4")
        _check(r.returncode == 1, f"有跳过项时应返回 1：{r.stdout}")
        _check("扫描后已修改" in r.stdout, f"应提示扫描后已修改：{r.stdout}")
        _check(os.path.exists(os.path.join(root, changed_rel)), "被改动的文件不得删除")
        after = snapshot_tree()
        # 其余可清理副本应被删除
        for c in cleanup:
            p = os.path.join(root, c["rel"])
            if c["rel"] == changed_rel:
                _check(os.path.exists(p), f"被改动文件应存在：{c['rel']}")
            else:
                _check(not os.path.exists(p), f"可清理副本应被删除：{c['rel']}")
        # keeper / 无关文件必须保留
        for keep in ("archive/2026/旅行/photo.jpg", "videos/vid.mp4", "videos/bars.mp4",
                     "images/other.png", "images/white.png"):
            _check(os.path.exists(os.path.join(root, keep)), f"不得删除保留件：{keep}")
        logs = [f for f in os.listdir(os.path.join(root, ".simfind")) if f.startswith("deleted-")]
        _check(len(logs) == 1, f"应写删除日志：{logs}")
        log = json.load(open(os.path.join(root, ".simfind", logs[0]), encoding="utf-8"))
        _check(len(log["entries"]) == len(cleanup) - 1, f"删除日志条数异常：{len(log['entries'])} / {len(cleanup)}")
    print("  [ok] clean 清理（预览不改文件 / 删前复核 / 被改动跳过 / 日志）")


def test_end_to_end():
    if not test_deps():
        return
    with tempfile.TemporaryDirectory(prefix="simfind_test_") as tmp:
        root = os.path.join(tmp, "media")
        has_video = build_fixture(root)
        out = os.path.join(tmp, "out")
        r = _run(root, "-o", out, "--jobs", "4")
        _check(r.returncode == 0, f"simfind 失败：\n{r.stdout}\n{r.stderr}")
        for fn in ("sim_report.md", "sim_groups.csv", "sim_plan.json"):
            _check(os.path.exists(os.path.join(out, fn)), f"缺少输出文件 {fn}")
        plan = json.load(open(os.path.join(out, "sim_plan.json"), encoding="utf-8"))
        names = lambda g: {os.path.basename(m["rel"]) for m in g["members"]}
        groups = plan["groups"]

        def find_group(sub):
            hits = [g for g in groups if sub <= names(g)]
            return hits[0] if hits else None

        g_img = find_group({"photo.jpg", "photo (1).jpg", "photo_small.jpg", "photo_q40.jpg"})
        _check(g_img is not None, f"图片相似组未命中：{[(g['id'], sorted(names(g))) for g in groups]}")
        _check({"photo.webp", "photo_bright.jpg"} <= names(g_img),
               f"图片相似组缺少 webp/bright：{sorted(names(g_img))}")
        _check(g_img["keeper"] and any(m["keeper"] for m in g_img["members"]), "图片组缺少建议保留件")
        keeper_rel = g_img["keeper"].replace("\\", "/")
        _check(keeper_rel == "archive/2026/旅行/photo.jpg",
               f"建议保留件应优先更深目录（archive/2026/旅行/photo.jpg），实际 {keeper_rel}")
        # 处置动作：低分辨率副本判“可清理”；同图变体（webp/q40/提亮）判“可清理”；保留件为 keeper
        act = {os.path.basename(m["rel"]): m["action"] for m in g_img["members"]}
        _check(act.get("photo_small.jpg") == "redundant", f"低分辨率副本应标可清理：{act}")
        _check(act.get("photo_q40.jpg") == "redundant" and act.get("photo.webp") == "redundant",
               f"同图变体（压缩/换格式）应标可清理：{act}")
        _check(plan["summary"]["redundant_files"] >= 6 and plan["cleanup"],
               f"应输出可清理清单：{plan['summary'].get('redundant_files')}")
        clean_names = {os.path.basename(c["rel"]) for c in plan["cleanup"]}
        _check("photo_small.jpg" in clean_names, f"清理清单应含低分辨率副本：{clean_names}")

        g_other = find_group({"other.png"}) or find_group({"other_red.jpg"})
        _check(g_other is None, f"无关图片组被误并：{[sorted(names(g)) for g in groups]}")
        for g in groups:
            ns = names(g)
            _check(not ({"white.png", "blue.png"} <= ns), "纯色低对比图片不应被相似匹配")
            _check(not ({"other.png", "other_red.jpg"} <= ns), "完全不同的图片不应同组")

        if has_video:
            g_vid = find_group({"vid.mp4", "vid copy.mp4"})
            _check(g_vid is not None, f"视频组未命中：{[(g['id'], sorted(names(g))) for g in groups]}")
            _check({"vid_small.mp4", "vid_reencode.mkv"} <= names(g_vid),
                   f"视频组缺少转码/换容器版本：{sorted(names(g_vid))}")
            vact = {os.path.basename(m["rel"]): m["action"] for m in g_vid["members"]}
            _check(vact.get("vid.mp4") == "keeper", f"视频保留件应为最高分辨率/最大者 vid.mp4：{vact}")
            _check(vact.get("vid_small.mp4") == "redundant", f"低分辨率视频应标可清理：{vact}")
            _check(vact.get("vid_reencode.mkv") == "redundant", f"换容器版本应标可清理：{vact}")
            _check("bars.mp4" not in names(g_vid), "无关视频 bars.mp4 被误并到 vid 组")
            # 被更长版本 100% 覆盖的节选视频：更长的判 keeper，短的判可清理
            g_bars = find_group({"bars.mp4", "bars_short.mp4"})
            _check(g_bars is not None, f"bars 组未命中：{[(g['id'], sorted(names(g))) for g in groups]}")
            _check(os.path.basename(g_bars["keeper"]) == "bars.mp4",
                   f"应保留更长的 bars.mp4，实际 {g_bars['keeper']}")
            bmap = {os.path.basename(m["rel"]): m for m in g_bars["members"]}
            _check(bmap["bars_short.mp4"]["action"] == "redundant"
                   and "被覆盖" in bmap["bars_short.mp4"]["reason"],
                   f"短节选应判被覆盖可清理：{bmap['bars_short.mp4']}")
        print("  [ok] 相似图片/视频检测（缩放/重编码/换容器/精确副本/无关项排除、可清理判定）")

        # ---- 紧阈值调严：只剩“同图变体”可清理，轻微差异（提亮版）降为“相似保留”
        out2 = os.path.join(tmp, "out_tight")
        r2 = _run(root, "-o", out2, "--workers", "4", "--img-tight-dhash", "0", "--img-tight-phash", "0")
        _check(r2.returncode == 0, f"tight 运行失败：{r2.stdout}{r2.stderr}")
        plan2 = json.load(open(os.path.join(out2, "sim_plan.json"), encoding="utf-8"))
        g2 = [g for g in plan2["groups"] if {"photo.jpg", "photo_bright.jpg"} <= names(g)][0]
        act2 = {os.path.basename(m["rel"]): m["action"] for m in g2["members"]}
        _check(act2.get("photo_bright.jpg") == "keep",
               f"相似但超出紧阈值应标 keep（相似保留，不可自动清理）：{act2}")
        _check(act2.get("photo_q40.jpg") == "redundant", f"指纹相同的压缩版仍应可清理：{act2}")
        _check("相似" in g2["relation"] and plan2["summary"]["similar_only_files"] >= 1,
               f"应记为相似保留：{g2['relation']} / {plan2['summary'].get('similar_only_files')}")


if __name__ == "__main__":
    print(f"运行 simfind 自测（Python {sys.version.split()[0]}）…")
    test_end_to_end()
    test_clean_cmd()
    print("simfind 测试通过。")

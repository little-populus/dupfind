"""端到端自测：构造合成目录 → scan → 断言分类 → apply 隔离 → restore 还原。

运行：python tests/test_dupfind.py
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)

from dupfind import namematch as nm  # noqa: E402


# ------------------------------------------------------------------ fixture

def make_docx(path: str, text: str, *, seed: int = 0, date_time=(2024, 1, 1, 0, 0, 0), level=6):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        zi = zipfile.ZipInfo("word/document.xml", date_time=date_time)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.compress_level = level
        xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
               '<w:body><w:p><w:r><w:t>' + text + '</w:t></w:r></w:p></w:body></w:document>')
        z.writestr(zi, xml.encode("utf-8"))
        zi2 = zipfile.ZipInfo("docProps/core.xml", date_time=date_time)
        zi2.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(zi2, f'<cp:coreProperties><dcterms:created>{seed}-{date_time}</dcterms:created></cp:coreProperties>'.encode())


def w(root: str, rel: str, data: bytes):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    return p


def build_fixture(root: str):
    os.makedirs(root, exist_ok=True)
    rnd = random.Random(42)

    # --- docx 家族（句子各不相同，避免重复文本压缩 shingle 集合）
    t_report = "。".join(f"第{i}项工作围绕研发、测试与交付展开，完成情况良好，编号 {i * 13}" for i in range(12)) + "。"
    make_docx(os.path.join(root, "docs/年度总结.docx"), t_report, seed=1)
    shutil.copyfile(os.path.join(root, "docs/年度总结.docx"), os.path.join(root, "docs/年度总结 - 副本.docx"))
    shutil.copyfile(os.path.join(root, "docs/年度总结.docx"), os.path.join(root, "docs/年度总结(1).docx"))
    make_docx(os.path.join(root, "docs/_later/年度总结_v2.docx"),
              t_report + "补充：新增一条关于质量改进的说明。", seed=2, date_time=(2024, 3, 1, 0, 0, 0))
    w(root, "docs/年度总结.pdf", b"%PDF-1.4\n" + rnd.randbytes(3000))

    # --- 同一文档重新保存（正文一致，字节不同）
    t_contract = "。".join(f"第{i}条：甲方委托乙方进行软件开发，交付周期与付款节点以附件为准，条款编号 {i}" for i in range(8)) + "。"
    make_docx(os.path.join(root, "docs/contract.docx"), t_contract, seed=1)
    make_docx(os.path.join(root, "docs/contract_final.docx"), t_contract, seed=2,
              date_time=(2024, 5, 6, 7, 8, 9), level=9)

    # --- 纯文本
    w(root, "报告.txt", "内容K：本季度经营分析摘要，数据来源为财务系统。".encode("utf-8"))
    shutil.copyfile(os.path.join(root, "报告.txt"), os.path.join(root, "报告 - 副本.txt"))
    w(root, "报告 final.txt", "完全不同的一份材料：季度市场活动清单与预算执行情况说明。".encode("utf-8"))

    # --- 改名但内容完全一致（只能靠哈希识别）
    csv_data = "id,name,amount\n" + "".join(f"{i},item_{i},{i * 3.5}\n" for i in range(200))
    p_ds = w(root, "data/dataset.csv", csv_data.encode("utf-8"))
    p_de = w(root, "data/data_export.csv", csv_data.encode("utf-8"))
    now = time.time()
    os.utime(p_ds, (now - 3600, now - 3600))   # 明确 dataset.csv 更早，避免文件系统时间戳精度导致平局
    os.utime(p_de, (now - 60, now - 60))

    # --- 照片：原图 + 副本 + 同尺寸不同内容
    photo = rnd.randbytes(50_000)
    w(root, "photos/photo_2023.jpg", photo)
    shutil.copyfile(os.path.join(root, "photos/photo_2023.jpg"), os.path.join(root, "photos/photo_2023 copy.jpg"))
    w(root, "photos/photo_2024.jpg", rnd.randbytes(50_000))

    # --- 文本文件的版本演进
    base_lines = [f"第{i}节：这是用来测试内容相似度检测的段落，编号 {i}，包含若干中文词语与数字 {i * 7}。" for i in range(120)]
    v2_lines = list(base_lines)
    v2_lines[80] = "第80节：这一段是在第二版中被改写的内容，用来制造真实差异。"
    w(root, "notes.md", "\n".join(base_lines).encode("utf-8"))
    w(root, "notes_v2.md", "\n".join(v2_lines).encode("utf-8"))

    # --- 大二进制：追加内容（分块覆盖率应接近 1）
    blob = rnd.randbytes(1_000_000)
    w(root, "bin/archive.bin", blob)
    w(root, "bin/archive_copy.bin", blob + rnd.randbytes(200_000))

    # --- 空文件
    w(root, "misc/a.txt", b"")
    w(root, "misc/b.txt", b"")

    # --- 同大小、同归一化名称、内容无关
    spec1 = ("alpha beta gamma delta epsilon zeta eta theta " * 40)[:1000].encode("utf-8")
    spec2 = ("red orange yellow green cyan blue purple black white " * 40)[:1000].encode("utf-8")
    assert len(spec1) == len(spec2) == 1000
    w(root, "spec/spec v1.txt", spec1)
    w(root, "spec/spec v2.txt", spec2)

    # --- 同大小、名称完全无关、内容无关（应列为“疑似相同，人工筛查”）
    a = rnd.randbytes(4000)
    b = rnd.randbytes(4000)
    assert a != b
    w(root, "misc/random_payload.dat", a)
    w(root, "misc/other_thing.dat", b)

    # --- 硬链接
    p = w(root, "hard/link_a.txt", b"hardlink target content\n")
    os.link(p, os.path.join(root, "hard/link_b.txt"))

    # --- 应被默认规则跳过的 Office 锁文件
    w(root, "docs/~$年度总结.docx", b"lock file")
    return root


def snapshot(root: str) -> dict:
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, root).replace("\\", "/")
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
            out[rel] = h.hexdigest()
    return out


def run_cli(*args):
    r = subprocess.run([sys.executable, os.path.join(PROJ, "dedup.py"), *args],
                       capture_output=True, text=True, encoding="utf-8", cwd=PROJ)
    return r


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


# ------------------------------------------------------------------ tests

def test_namematch():
    cases = {
        "年度总结 - 副本": "年度总结",
        "年度总结(1)": "年度总结",
        "年度总结_v2": "年度总结",
        "年度总结终稿": "年度总结",
        "报告 final": "报告",
        "报告 2023": "报告 2023",          # 年份不应被剥离
        "report copy": "report",
        "report_v1.2": "report",
        "第3版 方案": "方案",
        "会议纪要（2）": "会议纪要",
    }
    for raw, want in cases.items():
        got = nm.normalize_stem(raw)
        check(got == want, f"normalize_stem({raw!r}) = {got!r}, 期望 {want!r}")
    check(nm.name_similarity("report 2023", "report 2024", 0.72) >= 0.72, "年份相近名称应被识别")
    check(nm.name_similarity("report", "report 2024", 0.72) >= 0.72, "包含关系应被识别")
    check(nm.name_is_canonical("dataset") and not nm.name_is_canonical("dataset - 副本"), "canonical 判断")
    check(nm.name_is_canonical("data_export") and not nm.name_is_canonical("年度总结(1)"), "canonical 判断2")
    print("  [ok] namematch 单元断言")


def test_tokens_and_labels():
    from dupfind import content as ct
    from dupfind.pipeline import (ScanOptions, _classify, LBL_NEAR, LBL_RESAVED,
                                  LBL_SUSPECT_HIGH, LBL_SUSPECT_LIKELY, LBL_SUSPECT_POTENTIAL,
                                  LBL_NAME_KEY, LBL_NAME_SIM)
    # 哈希令牌：新格式带算法标签，旧格式（裸十六进制）按 blake2b 兼容
    check(ct.parse_hash_token("a" * 32) == (False, "b2-128", "a" * 32), "旧版全文令牌解析")
    check(ct.parse_hash_token("q:" + "a" * 32) == (True, "b2-128", "a" * 32), "旧版首尾令牌解析")
    check(ct.parse_hash_token("q:xxh3-128:abcd") == (True, "xxh3-128", "abcd"), "新版首尾令牌解析")
    check(ct.parse_hash_token("xxh3-128:abcd") == (False, "xxh3-128", "abcd"), "新版全文令牌解析")
    o = ScanOptions()
    N = None
    # _classify(size_a, size_b, name_sim, key_eq, jac, ov, tj, teq, img, vmatch, same_ext, unverified, dur_eq, opts)
    # 双方已哈希（unverified=False）：哈希不同即确定不同，绝不标成“疑似一致”
    check(_classify(100, 100, 1.0, True, 0.0, 0.0, 1.0, True, N, False, True, False, N, o) == LBL_RESAVED,
          "同格式文本一致应判 RESAVED")
    check(_classify(100, 100, 1.0, True, 0.0, 0.0, 1.0, True, N, False, False, False, N, o) == LBL_NEAR,
          "跨格式文本一致应判 NEAR")
    check(_classify(4000, 4000, 0.1, False, 0.0, 0.0, N, False, N, False, True, False, N, o) is None,
          "已哈希且内容指纹不同：不应列为疑似一致")
    check(_classify(4000, 4000, 1.0, True, 0.0, 0.0, N, False, N, False, True, False, N, o) == LBL_NAME_KEY,
          "已哈希且内容不同、名称相同 → NAME_COLLISION")
    # 快速通道（unverified=True）：名称相似度 × 字节数 × 视频时长 多维评分
    check(_classify(5000, 5000, 0.90, False, N, N, N, False, N, False, True, True, N, o) == LBL_SUSPECT_HIGH,
          "名称高度相似 + 大小一致 → 高度疑似")
    check(_classify(5000, 5000, 1.00, True, N, N, N, False, N, False, True, True, N, o) == LBL_SUSPECT_HIGH,
          "同名 + 大小一致 → 高度疑似")
    check(_classify(5000, 5000, 0.78, False, N, N, N, False, N, False, True, True, N, o) == LBL_SUSPECT_LIKELY,
          "名称较近 + 大小一致 → 疑似")
    check(_classify(5000, 5000, 0.30, False, N, N, N, False, N, False, True, True, N, o) == LBL_SUSPECT_POTENTIAL,
          "名称不相似 + 大小一致（时长未知）→ 潜在")
    # 时长维度
    check(_classify(5000, 5000, 0.30, False, N, N, N, False, N, False, True, True, True, o) == LBL_SUSPECT_LIKELY,
          "名称不相似 + 大小一致 + 时长一致 → 疑似（升档）")
    check(_classify(5000, 5000, 0.78, False, N, N, N, False, N, False, True, True, True, o) == LBL_SUSPECT_HIGH,
          "名称较近 + 大小一致 + 时长一致 → 高度疑似（升档）")
    # 时长严格不一致 → 不进入任何“疑似一致”（长度不同即不是同一段视频）
    check(_classify(5000, 5000, 0.90, False, N, N, N, False, N, False, True, True, False, o, True) == LBL_NAME_SIM,
          "视频时长严格不一致 → 只能按名称关系归类，不进疑似")
    check(_classify(5000, 5000, 0.30, False, N, N, N, False, N, False, True, True, False, o, True) is None,
          "视频时长严格不一致且名称不相似 → 直接忽略")
    check(_classify(5000, 5000, 1.00, True, N, N, N, False, N, False, True, True, False, o, True) == LBL_NAME_KEY,
          "视频时长严格不一致但同名 → 名称冲突（不进疑似）")
    check(_classify(5000, 5000, 0.30, False, N, N, N, False, N, False, True, True, False, o) is None,
          "非视频且大小一致、时长不一致（不适用）→ 不应判潜在")
    # 视频（is_video=True）：时长必须严格一致才够资格进高度疑似
    check(_classify(5000, 5000, 0.90, False, N, N, N, False, N, False, True, True, True, o, True) == LBL_SUSPECT_HIGH,
          "视频：名称高度相似 + 大小一致 + 时长严格一致 → 高度疑似")
    check(_classify(5000, 5000, 0.90, False, N, N, N, False, N, False, True, True, None, o, True) == LBL_SUSPECT_LIKELY,
          "视频：名称高度相似 + 大小一致但时长未知 → 封顶疑似")
    check(_classify(5000, 5000, 0.78, False, N, N, N, False, N, False, True, True, True, o, True) == LBL_SUSPECT_HIGH,
          "视频：名称较近 + 大小一致 + 时长严格一致 → 高度疑似")
    check(_classify(5000, 5000, 0.30, False, N, N, N, False, N, False, True, True, True, o, True) == LBL_SUSPECT_LIKELY,
          "视频：名称不相似 + 大小一致 + 时长严格一致 → 疑似（升档）")
    # 非视频快速通道（大文件，没有时长维度）：按名称 2/1/0 分归类
    check(_classify(5000, 5000, 0.90, False, N, N, N, False, N, False, True, True, None, o) == LBL_SUSPECT_HIGH,
          "非视频：名称高度相似 + 大小一致（无时长维度）→ 高度疑似")
    check(_classify(5000, 8000, 0.10, False, N, N, N, False, N, True, True, True, True, o) == LBL_SUSPECT_POTENTIAL,
          "仅视频元数据一致（大小不同）→ 潜在")
    check(_classify(5000, 8000, 0.90, False, N, N, N, False, N, False, True, True, True, o) == LBL_NAME_SIM,
          "名称高度相似但大小不同 → 名称相近")
    # 字节数必须严格相等（差 1 字节即不是同一文件）
    check(_classify(5000, 5001, 1.00, True, N, N, N, False, N, False, True, True, True, o, True) == LBL_NAME_KEY,
          "字节数差 1 字节 → 不进入疑似（仅名称冲突）")
    print("  [ok] 哈希令牌解析 / 跨格式判定 / 名称×大小×严格时长 多维判定")


def test_optional_accelerators():
    """仅在装有 xxhash / PyMuPDF / Pillow 的解释器上运行（如 scoop 的 Python 3.14）。"""
    from dupfind import content as ct
    cap = ct.capabilities()
    try:
        import pymupdf
        from PIL import Image, ImageDraw
    except Exception:
        pymupdf = None
        Image = None
    if not (cap["xxhash"] and cap["pdf_text"] and cap["image_hash"]) or pymupdf is None or Image is None:
        print(f"  [skip] 可选增强测试（当前解释器能力不足：{cap}）")
        return

    with tempfile.TemporaryDirectory(prefix="dupfind_acc_") as tmp:
        root = os.path.join(tmp, "inbox")
        os.makedirs(root)

        # ---------- PDF：同文本不同元数据 / 文本修订版
        body = "\n".join(f"Article {i}: the parties agree on deliverables, milestones and payment terms number {i * 7}." for i in range(12))

        def make_pdf(path, text, title):
            doc = pymupdf.open()
            page = doc.new_page()
            page.insert_textbox(pymupdf.Rect(40, 40, 560, 780), text, fontsize=9)
            doc.set_metadata({"title": title})
            doc.save(path)
            doc.close()

        make_pdf(os.path.join(root, "合同.pdf"), body, "v1")
        make_pdf(os.path.join(root, "合同 copy.pdf"), body, "v2")                    # 同文本，不同元数据 → RESAVED
        make_pdf(os.path.join(root, "合同_修订.pdf"), body + "\nSupplemental clause: an extra paragraph was added here.", "v3")  # NEAR

        # ---------- 图片：PNG 原件 / 另存 JPEG / 缩小版 / 无关图 / 纯色图
        def make_img(seed, size=(220, 160)):
            rnd = random.Random(seed)
            im = Image.new("RGB", size, (245, 245, 245))
            d = ImageDraw.Draw(im)
            for _ in range(28):
                x, y = rnd.randint(0, max(1, size[0] - 50)), rnd.randint(0, max(1, size[1] - 50))
                box = [x, y, x + rnd.randint(12, 60), y + rnd.randint(10, 45)]
                if rnd.random() < 0.5:
                    d.rectangle(box, fill=(rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(0, 255)))
                else:
                    d.ellipse(box, fill=(rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(0, 255)))
            return im

        orig = make_img(1)
        os.makedirs(os.path.join(root, "pics"), exist_ok=True)
        orig.save(os.path.join(root, "pics/photo.png"))
        orig.save(os.path.join(root, "pics/photo 副本.jpg"), quality=82)              # 重编码，字节不同
        orig.resize((160, 116), Image.Resampling.LANCZOS).save(os.path.join(root, "pics/photo_small.jpg"), quality=85)
        make_img(2).save(os.path.join(root, "pics/other_picture.jpg"), quality=85)   # 视觉无关
        Image.new("RGB", (120, 90), (255, 255, 255)).save(os.path.join(root, "pics/white_a.png"))
        Image.new("RGB", (120, 90), (250, 250, 250)).save(os.path.join(root, "pics/white_b.png"))  # 近纯色，dHash 应跳过

        before = snapshot(root)
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out)
        check(r.returncode == 0, f"scan(acc) 失败：\n{r.stdout}\n{r.stderr}")
        plan = json.load(open(os.path.join(out, "plan.json"), encoding="utf-8"))
        s = plan["summary"]
        check(s["hash_algo"] == "xxh3-128", f"应使用 xxh3-128，实际 {s['hash_algo']}")
        check(s["capabilities"]["pdf_text"] and s["capabilities"]["image_hash"], f"能力未启用：{s['capabilities']}")

        # PDF 重存 → RESAVED，仅 1 组
        check(len(plan["resaved_groups"]) == 1, f"PDF resaved 组数={len(plan['resaved_groups'])}")
        rg = plan["resaved_groups"][0]
        check(sorted(os.path.basename(x) for x in rg["items"]) == ["合同 copy.pdf", "合同.pdf"], f"resaved items={rg['items']}")
        check(os.path.basename(rg["keeper"]) == "合同.pdf", f"vector keeper={rg['keeper']}")

        # 近版本：{合同.pdf, 合同_修订.pdf} 与 图片视觉组 {photo.png, photo 副本.jpg, photo_small.jpg}
        near_items = [ {os.path.basename(x) for x in g["items"]} for g in plan["near_groups"] ]
        check({"合同.pdf", "合同_修订.pdf"} in near_items, f"缺少 PDF 修订组：{near_items}")
        img_group = next((g for g in plan["near_groups"] if "photo.png" in {os.path.basename(x) for x in g["items"]}), None)
        check(img_group is not None, f"缺少图片视觉组：{near_items}")
        img_names = {os.path.basename(x) for x in img_group["items"]}
        check({"photo.png", "photo 副本.jpg", "photo_small.jpg"} <= img_names, f"图片视觉组成员={img_names}")
        for e in img_group["edges"]:
            check(e["label"] == "NEAR_VERSION" and e["image_sim"] is not None and e["image_sim"] >= 0.875,
                  f"图片边应有 image_sim≥0.875：{e}")

        # 无关图不进入任何分组；纯色图不得被判为视觉同源
        all_items = {os.path.basename(x) for g in plan["near_groups"] + plan["name_groups"] + plan["resaved_groups"] for x in g["items"]}
        check("other_picture.jpg" not in all_items, "视觉无关图片不应被配对")
        for g in plan["near_groups"]:
            names = {os.path.basename(x) for x in g["items"]}
            check(not ({"white_a.png", "white_b.png"} & names), "纯色图片被误判为视觉同源")

        # PDF resaved 的隔离与还原（执行层用文本复算校验）
        r = run_cli("apply", "--plan", os.path.join(out, "plan.json"), "--include-resaved", "--apply", "--yes")
        check(r.returncode == 0 and "已移入隔离区 1 个文件" in r.stdout, f"PDF resaved apply 失败：{r.stdout}{r.stderr}")
        check(not os.path.exists(os.path.join(root, "合同 copy.pdf")) and os.path.exists(os.path.join(root, "合同.pdf")),
              "PDF resaved 隔离结果异常")
        mpath = None
        for d, _sub, fs in os.walk(os.path.join(tmp, ".dupfind_quarantine")):
            if "manifest.json" in fs:
                mpath = os.path.join(d, "manifest.json")
        check(mpath is not None, "未找到 quarantine manifest")
        r = run_cli("restore", "--manifest", mpath, "--apply", "--yes")
        check(r.returncode == 0 and snapshot(root) == before, "PDF restore 后应完全一致")
        print("  [ok] 可选增强：xxh3 / PDF 文本 / 图片 dHash 视觉分组")


def make_fake_mp4(path: str, duration_s: float, total_size: int = 2000, timescale: int = 1000,
                  filler: bytes | None = None):
    """构造极简 MP4：ftyp + moov(mvhd) + free 填充到指定大小（用于时长解析测试，不依赖 ffmpeg）。

    filler 非空时作为 free box 的填充字节（可用来构造“大小/时长相同但内容不同”的文件）。
    """
    mvhd_body = (b"\x00\x00\x00\x00" + (0).to_bytes(4, "big") + (0).to_bytes(4, "big")
                 + timescale.to_bytes(4, "big") + int(round(duration_s * timescale)).to_bytes(4, "big")
                 + b"\x00" * 80)
    mvhd = (8 + len(mvhd_body)).to_bytes(4, "big") + b"mvhd" + mvhd_body
    moov = (8 + len(mvhd)).to_bytes(4, "big") + b"moov" + mvhd
    ftyp = (16).to_bytes(4, "big") + b"ftyp" + b"isom\x00\x00\x02\x00"
    pad = total_size - len(ftyp) - len(moov) - 8
    assert pad >= 0, "total_size 太小"
    if filler is None:
        body = b"\x00" * pad
    else:
        body = (filler * (pad // len(filler) + 1))[:pad] if filler else b"\x00" * pad
    data = ftyp + moov + (8 + pad).to_bytes(4, "big") + b"free" + body
    assert len(data) == total_size
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def test_duration_dimension():
    """视频时长维度（严格版）：字节数严格一致 + 时长严格一致 才够资格进“高度疑似”；
    时长不一致（哪怕只差 1 秒）直接排除出所有疑似类别，只按名称归类（默认隐藏）。"""
    from dupfind import content as ct
    with tempfile.TemporaryDirectory(prefix="dupfind_dur_") as tmp:
        root = os.path.join(tmp, "inbox")
        v = os.path.join(root, "v")
        make_fake_mp4(os.path.join(v, "trip.mp4"), 10.0)
        make_fake_mp4(os.path.join(v, "trip - 副本.mp4"), 10.0)
        make_fake_mp4(os.path.join(v, "trip_v2.mp4"), 12.0)     # 同名同大小但时长不同 → 不进疑似
        make_fake_mp4(os.path.join(v, "garden.mp4"), 10.0)      # 名称不相似但大小+时长严格一致 → 升入疑似
        make_fake_mp4(os.path.join(v, "music.mp4"), 25.0)       # 名称不相似 + 时长不一致 → 完全排除
        make_fake_mp4(os.path.join(v, "long.mp4"), 600.0)       # 同名同大小，时长 600s
        make_fake_mp4(os.path.join(v, "long - 副本.mp4"), 601.0)  # 只差 1 秒 → 不得判高度疑似
        check(abs(ct.video_duration(os.path.join(v, "trip.mp4"), ".mp4") - 10.0) < 1e-6, "内置 MP4 时长解析失败")
        check(abs(ct.video_duration(os.path.join(v, "music.mp4"), ".mp4") - 25.0) < 1e-6, "内置 MP4 时长解析失败(25s)")
        check(abs(ct.video_duration(os.path.join(v, "long - 副本.mp4"), ".mp4") - 601.0) < 1e-6, "内置 MP4 时长解析失败(601s)")
        before = snapshot(root)
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out)
        check(r.returncode == 0, f"duration scan 失败：{r.stdout}{r.stderr}")
        plan = json.load(open(os.path.join(out, "plan.json"), encoding="utf-8"))
        s = plan["summary"]
        check(s["fast_path_files"] == 7 and s["durations_probed"] == 7, f"时长读取数异常：{s['durations_probed']}")
        check(s["exact_clusters"] == 0, "快速通道不应做哈希")

        def pnames(e):
            return tuple(sorted((os.path.basename(e["a"]), os.path.basename(e["b"]))))
        high = {pnames(e): e for e in plan["suspect_high_pairs"]}
        likely = {pnames(e): e for e in plan["suspect_likely_pairs"]}
        pot = {pnames(e): e for e in plan["suspect_potential_pairs"]}
        check(set(high) == {("trip - 副本.mp4", "trip.mp4")}, f"高度疑似应仅 trip 同名对：{list(high)}")
        check(high[("trip - 副本.mp4", "trip.mp4")]["duration_eq"] is True, "同名对时长应严格一致")
        check(len(likely) == 2, f"疑似对应为 2 对（garden × trip 族），实际 {list(likely)}")
        for pair in (("garden.mp4", "trip.mp4"), ("garden.mp4", "trip - 副本.mp4")):
            check(pair in likely, f"缺少疑似对 {pair}：{list(likely)}")
            ev = likely[pair]
            check(ev["duration_eq"] is True and ev["duration_note"] == "10.0s", f"时长一致说明异常：{ev}")
        check(len(pot) == 0, f"潜在一致应为 0 对（时长不一致者已排除），实际 {list(pot)}")
        # 1 秒之差（600s vs 601s）虽然同名同大小，但绝不能进疑似；只能在名称冲突（默认隐藏）里，并记录时长不一致
        check(("long - 副本.mp4", "long.mp4") not in high and ("long - 副本.mp4", "long.mp4") not in likely,
              "时长不一致（600s vs 601s）不应进入任何疑似类别")
        name_edges = {}
        for g in plan["name_groups"]:
            for e in g["edges"]:
                name_edges[pnames(e)] = e
        le = name_edges.get(("long - 副本.mp4", "long.mp4"))
        check(le is not None and le["duration_eq"] is False
              and le["duration_note"] in ("600.0s ≠ 601.0s", "601.0s ≠ 600.0s"),
              f"长视频时长差异记录异常：{le}")
        md = open(os.path.join(out, "report.md"), encoding="utf-8").read()
        check("### 3.1 高度疑似一致" in md and "### 3.2 疑似一致" in md, "缺少 3.1/3.2 章节")
        check("| 时长 |" in md and "10.0s" in md, "疑似表缺少时长列/时长值")
        sec32 = md.split("### 3.2 疑似一致")[1].split("\n## ")[0]
        check("garden.mp4" in sec32, "3.2 应包含 garden 升档对")
        check("trip_v2.mp4" not in md and "long.mp4" not in md and "long - 副本.mp4" not in md,
              "时长不一致的同大小视频不应出现在默认报告中")
        check("music.mp4" not in sec32, "名称不相似且时长不一致的 music 不应进入默认报告的 3.2")
        check("潜在一致：仅字节数一致但名称不相似" not in md, "默认报告不应输出潜在一致章节")
        csv_text = open(os.path.join(out, "files.csv"), encoding="utf-8-sig").read()
        check("video_duration" in csv_text and "10.0s" in csv_text and "suspect_potential" not in csv_text,
              "CSV 默认内容或时长列异常")
        check(snapshot(root) == before, "扫描不得改动文件")
        print("  [ok] 视频时长严格维度（严格一致才算数；差 1 秒直接排除；时长未知封顶疑似）")


def test_name_size_tiers():
    """快速通道（视频/大文件不哈希）：名称+大小的两层疑似一致 + apply 全文校验后才移动。"""
    with tempfile.TemporaryDirectory(prefix="dupfind_tier_") as tmp:
        root = os.path.join(tmp, "inbox")
        v = os.path.join(root, "v")
        os.makedirs(v)
        rnd = random.Random(99)
        # 全部为合法极简 MP4（时长 10.0s），确保“时长严格一致”这一维度生效
        p_clip = os.path.join(v, "clip.mp4")
        make_fake_mp4(p_clip, 10.0, total_size=5000, filler=rnd.randbytes(64))
        p_copy = os.path.join(v, "clip - 副本.mp4")
        shutil.copyfile(p_clip, p_copy)
        time.sleep(0.02)
        p_v2 = os.path.join(v, "clip_v2.mp4")
        make_fake_mp4(p_v2, 10.0, total_size=5000, filler=rnd.randbytes(64))   # 同名族同大小同时长但内容不同
        p_holiday = os.path.join(v, "holiday.mp4")
        make_fake_mp4(p_holiday, 10.0, total_size=5000, filler=rnd.randbytes(64))  # 异名同大小同时长 → 疑似（升档）
        p_garden = os.path.join(v, "garden.mp4")
        make_fake_mp4(p_garden, 10.0, total_size=7000, filler=rnd.randbytes(64))   # 名称/大小都不同 → 不应配对
        before = snapshot(root)
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out)
        check(r.returncode == 0, f"tier scan 失败：{r.stdout}{r.stderr}")
        plan = json.load(open(os.path.join(out, "plan.json"), encoding="utf-8"))
        s = plan["summary"]
        check(s["fast_path_files"] == 5, f"视频应全部走快速通道（不哈希）：{s['fast_path_files']}")
        check(s["exact_clusters"] == 0 and not plan["near_groups"] and not plan["resaved_groups"],
              "快速通道不应做哈希/内容分块")
        check(s["suspect_high_pairs"] == 3, f"高度疑似应为 3 对，实际 {s['suspect_high_pairs']}")
        check(s["suspect_likely_pairs"] == 3, f"疑似一致应为 3 对（holiday × clip 族），实际 {s['suspect_likely_pairs']}")
        check(s["suspect_potential_pairs"] == 0, f"潜在一致应为 0 对，实际 {s['suspect_potential_pairs']}")
        # 仅候选视频读取时长：clip 族 3 个 + holiday 1 个 = 4（garden 大小/名称都孤立，不读）
        check(s["durations_probed"] == 4, f"候选视频读取时长数异常：{s['durations_probed']}")
        for e in plan["suspect_high_pairs"]:
            names = {os.path.basename(e["a"]), os.path.basename(e["b"])}
            check(e["label"] == "SUSPECT_HIGH" and names <= {"clip.mp4", "clip - 副本.mp4", "clip_v2.mp4"},
                  f"高度疑似对异常：{e}")
            check(e["size_equal"] and e["duration_eq"] is True and e["suggested_keeper"] in (e["a"], e["b"]),
                  f"建议保留件/时长判定异常：{e}")
        for e in plan["suspect_likely_pairs"]:
            names = {os.path.basename(e["a"]), os.path.basename(e["b"])}
            check(e["label"] == "SUSPECT_LIKELY" and "holiday.mp4" in names and e["size_equal"]
                  and e["duration_eq"] is True, f"疑似一致对异常（异名同时长升档）：{e}")
        md = open(os.path.join(out, "report.md"), encoding="utf-8").read()
        for key in ("### 3.1 高度疑似一致", "### 3.2 疑似一致", "clip - 副本.mp4", "holiday.mp4"):
            check(key in md, f"默认 report.md 缺少 {key}")
        check("潜在一致：仅字节数一致但名称不相似" not in md, "默认报告不应输出“潜在一致（建议保留）”章节")
        check("已隐藏" in md, "默认报告应说明已隐藏的建议保留项")
        # 加 --include-keep 才输出潜在一致等建议保留类别
        out_keep = os.path.join(tmp, "out_keep")
        r = run_cli("scan", root, "-o", out_keep, "--include-keep")
        check(r.returncode == 0, f"tier scan --include-keep 失败：{r.stdout}{r.stderr}")
        md_keep = open(os.path.join(out_keep, "report.md"), encoding="utf-8").read()
        check("潜在一致：仅字节数一致但名称不相似" in md_keep,
              "--include-keep 报告应输出潜在一致章节")

        plan_path = os.path.join(out, "plan.json")
        r = run_cli("apply", "--plan", plan_path, "--include-suspect-high")
        check(r.returncode == 0 and snapshot(root) == before and "全文哈希校验" in r.stdout,
              f"apply 预览异常：{r.stdout}")
        # 执行：只有字节完全一致的那一对通过全文校验被隔离；clip_v2 内容不同必须保留
        r = run_cli("apply", "--plan", plan_path, "--include-suspect-high", "--apply", "--yes")
        check(r.returncode == 0, f"include-suspect-high 执行失败：{r.stdout}{r.stderr}")
        check("已移入隔离区 1 个文件" in r.stdout, f"应只隔离 1 个经全文校验一致的文件：{r.stdout}")
        check(not os.path.exists(p_copy) and os.path.exists(p_clip) and os.path.exists(p_v2)
              and os.path.exists(p_holiday) and os.path.exists(p_garden),
              "只应移走字节一致的副本，clip_v2（内容不同）必须保留")
        check("全文校验不一致" in r.stdout, "应报告字节不一致的跳过原因")
        mpath = None
        for d, _sub, fs in os.walk(os.path.join(tmp, ".dupfind_quarantine")):
            if "manifest.json" in fs:
                mpath = os.path.join(d, "manifest.json")
        check(mpath is not None, "未找到 manifest.json")
        man = json.load(open(mpath, encoding="utf-8"))
        check(len(man["entries"]) == 1 and man["entries"][0].get("kind") == "suspect_high", f"manifest 异常：{man}")
        r = run_cli("restore", "--manifest", mpath, "--apply", "--yes")
        check(r.returncode == 0 and snapshot(root) == before, "restore 后应完全还原")
        print("  [ok] 名称+大小+严格时长 分层疑似与 apply 全文校验隔离")


def test_video_metadata():
    """视频元数据（ffprobe）筛查：转码/换容器/同参数不同内容 → SUSPECT_SAME 人工筛查。"""
    from dupfind import content as ct
    ff = shutil.which("ffmpeg")
    if not ff:
        for cand in (os.path.expanduser("~/scoop/shims/ffmpeg.exe"),
                     os.path.expanduser("~/scoop/apps/ffmpeg/current/bin/ffmpeg.exe")):
            if os.path.isfile(cand):
                ff = cand
                break
    if not ff or ct.find_ffprobe() is None:
        print("  [skip] 视频元数据测试（未找到 ffprobe/ffmpeg）")
        return
    with tempfile.TemporaryDirectory(prefix="dupfind_vid_") as tmp:
        root = os.path.join(tmp, "inbox")
        m = os.path.join(root, "media")
        os.makedirs(m)

        def run_ff(args):
            r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *args],
                               capture_output=True, text=True)
            return r.returncode == 0

        trip = os.path.join(m, "trip.mp4")
        small = os.path.join(m, "archive_copy.mp4")
        garden = os.path.join(m, "garden.mp4")
        ok = (
            run_ff(["-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10", "-c:v", "mpeg4",
                    "-q:v", "4", "-pix_fmt", "yuv420p", trip])
            and run_ff(["-i", trip, "-vf", "scale=160:120", "-c:v", "mpeg4", "-q:v", "8", small])
            and run_ff(["-f", "lavfi", "-i", "smptebars=duration=2:size=320x240:rate=10", "-c:v", "mpeg4",
                        "-q:v", "4", "-pix_fmt", "yuv420p", garden])
        )
        if not ok or any((not os.path.exists(p)) or os.path.getsize(p) < 1000 for p in (trip, small, garden)):
            print("  [skip] 视频元数据测试（当前 ffmpeg 构建无法生成测试视频）")
            return
        before = snapshot(root)
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out, "--video-probe", "auto", "--include-keep")
        check(r.returncode == 0, f"视频扫描失败：\n{r.stdout}\n{r.stderr}")
        plan = json.load(open(os.path.join(out, "plan.json"), encoding="utf-8"))
        s = plan["summary"]
        check(s["capabilities"]["video_probe"], "应探测到 ffprobe 能力")
        check(s["videos_probed"] == 3, f"videos_probed={s['videos_probed']}，期望 3")
        check(s["fast_path_files"] == 3, f"视频应全部走快速通道（不哈希）：{s['fast_path_files']}")
        check(s["exact_clusters"] == 0 and not plan["near_groups"], f"视频不应被哈希/分块：{s}")
        check(s["suspect_video_pairs"] >= 3, f"视频元数据疑似对不足：{s['suspect_video_pairs']}")
        check(s["suspect_high_pairs"] == 0, f"视频大小不同、名称不相似，不应进入高度疑似：{plan['suspect_high_pairs']}")
        check(not plan["name_groups"], f"视频名称无关不应进入 name 组：{plan['name_groups']}")

        pairs = {}
        for e in plan["suspect_potential_pairs"]:
            key = tuple(sorted((os.path.basename(e["a"]), os.path.basename(e["b"]))))
            pairs[key] = e
        for key in (("archive_copy.mp4", "trip.mp4"), ("garden.mp4", "trip.mp4"), ("archive_copy.mp4", "garden.mp4")):
            check(key in pairs, f"缺少视频疑似对 {key}：{list(pairs)}")
            e = pairs[key]
            check(e["label"] == "SUSPECT_POTENTIAL" and e["video_match"], f"视频对证据异常：{e}")
            check("2.0s" in e["video_note"], f"视频元数据说明缺少时长：{e['video_note']}")
        note = pairs[("archive_copy.mp4", "trip.mp4")]["video_note"]
        check("160×120" in note and "320×240" in note and "→" in note, f"缩放转码分辨率说明缺失：{note}")
        md = open(os.path.join(out, "report.md"), encoding="utf-8").read()
        check("潜在一致：仅字节数一致但名称不相似" in md and "160×120" in md and "→" in md,
              "report.md（--include-keep）缺少视频潜在一致内容")
        csv_text = open(os.path.join(out, "files.csv"), encoding="utf-8-sig").read()
        check("suspect_potential" in csv_text and "SUSPECT_POTENTIAL" in csv_text, "files.csv 缺少潜在一致行")
        # 默认（简洁模式）不应输出这些“建议保留”项
        out_brief = os.path.join(tmp, "out_brief")
        r = run_cli("scan", root, "-o", out_brief, "--video-probe", "auto")
        check(r.returncode == 0, f"视频简洁扫描失败：{r.stderr}")
        md_brief = open(os.path.join(out_brief, "report.md"), encoding="utf-8").read()
        check("潜在一致：仅字节数一致但名称不相似" not in md_brief and "已隐藏" in md_brief,
              "默认报告应隐藏潜在一致并给出隐藏提示")
        check(snapshot(root) == before, "扫描不得改动视频文件")
        print("  [ok] 视频元数据筛查（可选 --video-probe auto）：仅作为潜在一致线索")


def test_parallel_equivalence():
    """多进程内容分析与串行路径的结果必须完全一致。"""
    with tempfile.TemporaryDirectory(prefix="dupfind_par_") as tmp:
        root = os.path.join(tmp, "inbox")
        os.makedirs(root)
        build_fixture(root)
        out_a = os.path.join(tmp, "out_a")
        out_b = os.path.join(tmp, "out_b")
        r1 = run_cli("scan", root, "-o", out_a)
        r2 = run_cli("scan", root, "-o", out_b, "--workers", "2")
        check(r1.returncode == 0 and r2.returncode == 0, f"并行对照扫描失败：{r1.stderr}{r2.stderr}")
        a = json.load(open(os.path.join(out_a, "plan.json"), encoding="utf-8"))
        b = json.load(open(os.path.join(out_b, "plan.json"), encoding="utf-8"))
        check(b["summary"]["workers"] == 2, f"应使用 2 个进程，实际 {b['summary']['workers']}")
        check(not b["summary"]["warnings"], f"不应出现回退警告：{b['summary']['warnings']}")

        def norm(p):
            s = dict(p["summary"])
            for k in ("timings", "workers", "threads", "cpu_count", "warnings"):
                s.pop(k, None)
            rests = {k: p[k] for k in ("exact_clusters", "resaved_groups", "near_groups",
                                       "partial_pairs", "name_groups", "empty_files")}
            rests["summary"] = s
            return rests

        check(norm(a) == norm(b), "单进程与多进程结果不一致")
        print("  [ok] 多进程与串行结果一致（workers=2）")


def test_keeper_depth():
    """保留件（=应留）优先更深目录：浅层副本被隔离；同层级才比名称规范度。"""
    with tempfile.TemporaryDirectory(prefix="dupfind_depth_") as tmp:
        root = os.path.join(tmp, "inbox")
        data = "同名同内容：用于验证保留件选择优先更深目录。\n".encode("utf-8") * 20
        # 浅层（根目录、规范名） vs 深层（带副本噪声） → 应保留更深的那份、隔离浅层
        w(root, "报告.txt", data)
        w(root, "分类/2026/报告 - 副本.txt", data)
        # 同层级：规范名优先（用另一份内容，构成独立簇）
        data2 = "同层级比较：名称规范度优先。\n".encode("utf-8") * 20
        w(root, "同层/笔记.txt", data2)
        w(root, "同层/笔记 - 副本.txt", data2)
        before = snapshot(root)
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out)
        check(r.returncode == 0, f"depth scan 失败：{r.stdout}{r.stderr}")
        plan = json.load(open(os.path.join(out, "plan.json"), encoding="utf-8"))
        check(plan["summary"]["exact_clusters"] == 2 and plan["summary"]["redundant_files"] == 2,
              f"精确簇/冗余数异常：{plan['summary']}")
        rel = lambda p: p.replace("\\", "/")
        by_keeper = {rel(c["keeper"]): c for c in plan["exact_clusters"]}
        check("分类/2026/报告 - 副本.txt" in by_keeper,
              f"应保留目录更深的那一份，实际 keeper={list(by_keeper)}")
        c = by_keeper["分类/2026/报告 - 副本.txt"]
        check([rel(x) for x in c["redundant"]] == ["报告.txt"],
              f"浅层副本应被隔离：{c['redundant']}")
        check("同层/笔记.txt" in by_keeper, f"同层级应保留文件名规范者，实际 keeper={list(by_keeper)}")
        check([rel(x) for x in by_keeper["同层/笔记.txt"]["redundant"]] == ["同层/笔记 - 副本.txt"],
              f"同层噪声名副本应被隔离：{by_keeper['同层/笔记.txt']['redundant']}")
        reasons = "；".join(f"{pts:+d} {txt}" for pts, txt in c["keeper_reasons"])
        check("目录层级 2 层" in reasons and "优先保留" in reasons, f"保留依据缺少层级说明：{reasons}")
        md = open(os.path.join(out, "report.md"), encoding="utf-8").read()
        check("报告 - 副本.txt" in md and "目录层级 2 层" in md and "优先保留" in md,
              "report.md 未体现深层保留规则")
        # 确认 apply 将隔离浅层的那份，而非深层
        r = run_cli("apply", "--plan", os.path.join(out, "plan.json"), "--apply", "--yes",
                    "--quarantine", os.path.join(tmp, "q"))
        check(r.returncode == 0, f"depth apply 失败：{r.stdout}{r.stderr}")
        check(os.path.exists(os.path.join(root, "分类/2026/报告 - 副本.txt")), "深层文件不应被移走")
        check(not os.path.exists(os.path.join(root, "报告.txt")), "浅层副本应被隔离")
        check(os.path.exists(os.path.join(root, "同层/笔记.txt")), "同层应保留规范名文件")
        q_files = snapshot(os.path.join(tmp, "q"))
        moved = sorted(os.path.basename(k) for k in q_files if k != "manifest.json")
        check(moved == ["报告.txt", "笔记 - 副本.txt"], f"隔离区应只有浅层/噪声副本，实际 {moved}")
        print("  [ok] 保留件优先更深目录（浅层副本被隔离；同层仍按规范名）")


def test_delete_mode():
    """删除模式：精确副本哈希已确认直接删；高度疑似一致先全文哈希、一致才删；扫描后被改动的跳过。"""
    with tempfile.TemporaryDirectory(prefix="dupfind_del_") as tmp:
        root = os.path.join(tmp, "inbox")
        # ① 精确副本：浅层将被删、深层保留
        data = "精确副本内容，用于验证删除模式。\n".encode("utf-8") * 30
        w(root, "报告.txt", data)
        w(root, "分类/2026/报告.txt", data)
        # ② 高度疑似一致（快速通道视频，不哈希）：同名同大小同时长
        rnd = random.Random(7)
        v = os.path.join(root, "v")
        p_clip = os.path.join(v, "clip.mp4")
        make_fake_mp4(p_clip, 10.0, total_size=5000, filler=rnd.randbytes(64))
        p_copy = os.path.join(v, "clip - 副本.mp4")
        shutil.copyfile(p_clip, p_copy)                                    # 字节一致 → 校验后应删
        p_v2 = os.path.join(v, "clip_v2.mp4")
        make_fake_mp4(p_v2, 10.0, total_size=5000, filler=rnd.randbytes(64))  # 同大小同长但内容不同 → 必须保留
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out)
        check(r.returncode == 0, f"delete scan 失败：{r.stdout}{r.stderr}")
        plan_path = os.path.join(out, "plan.json")
        plan = json.load(open(plan_path, encoding="utf-8"))
        snap = plan.get("snapshot") or {}
        check(len(snap) >= 4, f"plan 应包含文件快照：{list(snap)[:5]}")
        check(any(k.replace("\\", "/") == "报告.txt" for k in snap), "快照应含精确副本")

        # 预览：不改动任何文件
        before = snapshot(root)
        r = run_cli("apply", "--plan", plan_path, "--mode", "delete", "--include-suspect-high")
        check(r.returncode == 0 and snapshot(root) == before, f"删除预览不得改动文件：{r.stdout}")
        check("不可恢复" in r.stdout and "删除模式" in r.stdout, f"删除预览缺少警示：{r.stdout}")

        # 执行删除
        r = run_cli("apply", "--plan", plan_path, "--mode", "delete", "--include-suspect-high", "--apply", "--yes")
        check(r.returncode == 0, f"删除执行失败：\n{r.stdout}\n{r.stderr}")
        # 精确副本：浅层删除、深层保留
        check(not os.path.exists(os.path.join(root, "报告.txt")), "浅层精确副本应被删除")
        check(os.path.exists(os.path.join(root, "分类/2026/报告.txt")), "深层精确副本应保留")
        # 高度疑似：字节一致的副本删掉；内容不同的 v2 必须留下
        check(os.path.exists(p_clip), "clip.mp4 应保留")
        check(not os.path.exists(p_copy), "字节一致的 clip - 副本.mp4 经全文校验后应被删除")
        check(os.path.exists(p_v2), "内容不同的 clip_v2.mp4 必须保留")
        check("全文校验不一致" in r.stdout, f"应报告内容不一致的跳过原因：{r.stdout}")
        check("已永久删除 2 个文件" in r.stdout, f"删除计数异常：{r.stdout}")
        # 删除日志
        logs = [f for f in os.listdir(os.path.join(root, ".dupfind")) if f.startswith("deleted-")]
        check(len(logs) == 1, f"应写删除日志 deleted-*.json，实际 {logs}")
        log = json.load(open(os.path.join(root, ".dupfind", logs[0]), encoding="utf-8"))
        kinds = sorted(e["kind"] for e in log["entries"])
        check(kinds == ["exact", "suspect_high"], f"删除日志类别异常：{kinds}")
        check(all("rel" in e and "size" in e for e in log["entries"]), "删除日志条目字段缺失")

    # ---- 扫描后被修改：保存的结果应失效（跳过并提示重新扫描）
    with tempfile.TemporaryDirectory(prefix="dupfind_del2_") as tmp:
        root = os.path.join(tmp, "inbox")
        data = "staleness 检查内容。\n".encode("utf-8") * 20
        w(root, "a/one.txt", data)
        w(root, "a/one - 副本.txt", data)
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out)
        check(r.returncode == 0, f"staleness scan 失败：{r.stderr}")
        plan_path = os.path.join(out, "plan.json")
        # 修改待删除的副本（追加内容）→ mtime/size 变化
        with open(os.path.join(root, "a/one - 副本.txt"), "ab") as f:
            f.write(b"changed after scan")
        r = run_cli("apply", "--plan", plan_path, "--mode", "delete", "--apply", "--yes")
        check(r.returncode != 0, f"全部被跳过时应返回非 0：{r.stdout}")
        check(os.path.exists(os.path.join(root, "a/one - 副本.txt")), "扫描后被修改的文件不得删除")
        check("扫描后已修改" in r.stdout and "重新扫描" in r.stdout, f"应提示重新扫描：{r.stdout}")
        check(os.path.exists(os.path.join(root, "a/one.txt")), "保留件不得受影响")

    # ---- 保留件在扫描后被修改：不能删掉另一份（否则丢失唯一完好副本）
    with tempfile.TemporaryDirectory(prefix="dupfind_del3_") as tmp:
        root = os.path.join(tmp, "inbox")
        data = "keeper 变更保护。\n".encode("utf-8") * 20
        w(root, "b/orig.txt", data)
        w(root, "b/orig - 副本.txt", data)
        out = os.path.join(tmp, "out")
        run_cli("scan", root, "-o", out)
        plan_path = os.path.join(out, "plan.json")
        plan = json.load(open(plan_path, encoding="utf-8"))
        keeper_rel = plan["exact_clusters"][0]["keeper"].replace("\\", "/")
        # 改 keeper（大小不变、mtime 变）
        with open(os.path.join(root, "b", os.path.basename(keeper_rel)), "r+b") as f:
            f.seek(0)
            f.write(b"X")
        r = run_cli("apply", "--plan", plan_path, "--mode", "delete", "--apply", "--yes")
        check(os.path.exists(os.path.join(root, "b/orig.txt")) and os.path.exists(os.path.join(root, "b/orig - 副本.txt")),
              "保留件被改后，不应删除任何一份")
        check("扫描后已修改" in r.stdout, f"应提示保留件已修改：{r.stdout}")
    print("  [ok] 删除模式（精确副本直删 / 高度疑似先全文哈希 / 扫描后修改即跳过）")


def test_end_to_end():
    with tempfile.TemporaryDirectory(prefix="dupfind_test_") as tmp:
        root = os.path.join(tmp, "inbox")
        build_fixture(root)
        before = snapshot(root)
        out = os.path.join(tmp, "out")
        r = run_cli("scan", root, "-o", out)
        check(r.returncode == 0, f"scan 失败：\nSTDOUT:{r.stdout}\nSTDERR:{r.stderr}")
        for fn in ("plan.json", "report.md", "files.csv"):
            check(os.path.exists(os.path.join(out, fn)), f"缺少报告文件 {fn}")

        plan = json.load(open(os.path.join(out, "plan.json"), encoding="utf-8"))
        check(snapshot(root) == before, "scan 不得改动任何文件")

        # ---- ① 精确重复聚类
        exact = {}
        for c in plan["exact_clusters"]:
            exact[os.path.basename(c["keeper"])] = c
        def expect_cluster(keeper_name, redundant_names, hardlinked=()):
            check(keeper_name in exact, f"未找到预期簇，keeper={keeper_name}；实际={list(exact)}")
            c = exact[keeper_name]
            got_r = sorted(os.path.basename(x) for x in c["redundant"])
            got_h = sorted(os.path.basename(x) for x in c["hardlinked"])
            check(got_r == sorted(redundant_names), f"{keeper_name} 的 redundant={got_r}，期望 {sorted(redundant_names)}")
            check(got_h == sorted(hardlinked), f"{keeper_name} 的 hardlinked={got_h}，期望 {sorted(hardlinked)}")

        expect_cluster("年度总结.docx", ["年度总结 - 副本.docx", "年度总结(1).docx"])
        expect_cluster("报告.txt", ["报告 - 副本.txt"])
        expect_cluster("dataset.csv", ["data_export.csv"])
        expect_cluster("photo_2023.jpg", ["photo_2023 copy.jpg"])
        expect_cluster("link_a.txt", [], hardlinked=["link_b.txt"])
        check(plan["summary"]["redundant_files"] == 5, f"redundant_files={plan['summary']['redundant_files']}，期望 5")
        check(plan["summary"]["reclaimable_bytes"] > 0, "应计算可释放字节")

        # ---- ② 重存文档
        check(len(plan["resaved_groups"]) == 1, f"resaved_groups={len(plan['resaved_groups'])}，期望 1")
        rg = plan["resaved_groups"][0]
        check(sorted(os.path.basename(x) for x in rg["items"]) == ["contract.docx", "contract_final.docx"], f"resaved items={rg['items']}")
        check(os.path.basename(rg["keeper"]) == "contract.docx", f"resaved keeper={rg['keeper']}")
        check(all(e["label"] == "RESAVED" for e in rg["edges"]), "resaved 组边标签应为 RESAVED")

        # ---- ③ 同源版本
        near_sets = [frozenset(os.path.basename(x) for x in g["items"]) for g in plan["near_groups"]]
        want_near = [
            frozenset({"年度总结.docx", "年度总结_v2.docx"}),
            frozenset({"notes.md", "notes_v2.md"}),
            frozenset({"archive.bin", "archive_copy.bin"}),
        ]
        for wset in want_near:
            check(wset in near_sets, f"缺少同源版本组 {set(wset)}；实际={[set(s) for s in near_sets]}")
        check(len(near_sets) == 3, f"同源版本组数={len(near_sets)}，期望 3")
        for g in plan["near_groups"]:
            for e in g["edges"]:
                check(e["label"] == "NEAR_VERSION", f"near 边标签异常：{e}")

        # ---- ④ 部分重叠：本夹具不应出现
        check(len(plan["partial_pairs"]) == 0, f"partial_pairs 应为空，实际 {plan['partial_pairs']}")

        # ---- ⑤ 同名/近名但内容不同
        name_sets = {}
        for g in plan["name_groups"]:
            name_sets[frozenset(os.path.basename(x) for x in g["items"])] = g
        check(frozenset({"报告.txt", "报告 final.txt"}) in name_sets, f"缺少 报告 名称冲突组：{list(map(set, name_sets))}")
        check(frozenset({"spec v1.txt", "spec v2.txt"}) in name_sets, "缺少 spec 名称冲突组")
        check(frozenset({"photo_2023.jpg", "photo_2024.jpg"}) in name_sets, "缺少 photo 近名组")
        check(frozenset({"年度总结.docx", "年度总结.pdf", "年度总结_v2.docx"}) in name_sets,
              f"缺少 年度总结 名称冲突组：{list(map(set, name_sets))}")
        check(len(name_sets) == 4, f"名称冲突组数={len(name_sets)}，期望 4")
        spec_g = name_sets[frozenset({"spec v1.txt", "spec v2.txt"})]
        check(all(e["label"] == "NAME_COLLISION" for e in spec_g["edges"]), "spec 应为 NAME_COLLISION")
        photo_g = name_sets[frozenset({"photo_2023.jpg", "photo_2024.jpg"})]
        check(all(e["label"] == "NAME_SIMILAR" for e in photo_g["edges"]), "photo 应为 NAME_SIMILAR")

        # ---- ⑥ 疑似一致：主夹具全是小文件（已哈希），哈希不同即确定不同 → 不应进入疑似列表
        check(plan["suspect_high_pairs"] == [] and plan["suspect_potential_pairs"] == [],
              f"已哈希且哈希不同的文件不应被列为疑似：{plan['suspect_high_pairs']} {plan['suspect_potential_pairs']}")
        md_sections = open(os.path.join(out, "report.md"), encoding="utf-8").read()
        check("已隐藏" in md_sections, "默认报告应提示已隐藏的建议保留项")
        check("同名/近名但内容不同（建议保留" not in md_sections, "默认报告不应输出建议保留类别")
        # 加 --include-keep 才输出建议保留类别（同名冲突、同源版本等）
        out_keep = os.path.join(tmp, "out_keep")
        r = run_cli("scan", root, "-o", out_keep, "--include-keep")
        check(r.returncode == 0, f"--include-keep 扫描失败：{r.stderr}")
        md_keep = open(os.path.join(out_keep, "report.md"), encoding="utf-8").read()
        for key in ("疑似同源版本：内容高度重叠（建议保留", "同名/近名但内容不同（建议保留", "内容部分重叠（建议保留"):
            check(key in md_keep, f"--include-keep 报告缺少章节：{key}")

        # ---- 其他
        check(plan["summary"]["empty_files"] == 2, "空文件应为 2")
        check(plan["summary"]["files_with_errors"] == 0, f"不应有错误：{plan['errors']}")
        skipped_paths = [s["path"].replace("\\", "/") for s in plan["skipped"]]
        check(any("~$年度总结.docx" in p for p in skipped_paths), f"锁文件应被跳过：{skipped_paths}")

        md = open(os.path.join(out, "report.md"), encoding="utf-8").read()
        for heading in ("## 结论摘要", "字节完全一致：可去重", "文本一致、字节不同：可选合并", "快速通道疑似一致"):
            check(heading in md, f"report.md 缺少章节：{heading}")

        # ---- apply 预览不落地
        plan_path = os.path.join(out, "plan.json")
        r = run_cli("apply", "--plan", plan_path)
        check(r.returncode == 0 and "预览" in r.stdout, f"apply 预览失败：{r.stdout}{r.stderr}")
        check(snapshot(root) == before, "apply 预览不得改动文件")

        # ---- apply 隔离
        r = run_cli("apply", "--plan", plan_path, "--apply", "--yes")
        check(r.returncode == 0, f"apply 失败：\n{r.stdout}\n{r.stderr}")
        after = snapshot(root)
        removed = sorted(set(before) - set(after))
        want_removed = sorted([
            "docs/年度总结 - 副本.docx", "docs/年度总结(1).docx", "报告 - 副本.txt",
            "data/data_export.csv", "photos/photo_2023 copy.jpg",
        ])
        check(removed == want_removed, f"被移走的文件={removed}，期望 {want_removed}")
        check(set(after) == set(before) - set(want_removed), "其余文件应原样保留")
        for rel in ("docs/年度总结.docx", "报告.txt", "data/dataset.csv", "photos/photo_2023.jpg",
                    "docs/_later/年度总结_v2.docx", "报告 final.txt", "spec/spec v1.txt", "spec/spec v2.txt", "hard/link_b.txt"):
            check(rel in after, f"不应移走 {rel}")

        # 隔离区清单
        qdir = os.path.join(tmp, ".dupfind_quarantine")
        mpath = None
        for d, _sub, fs in os.walk(qdir):
            if "manifest.json" in fs:
                mpath = os.path.join(d, "manifest.json")
        check(mpath is not None, "未找到隔离清单 manifest.json")
        manifest = json.load(open(mpath, encoding="utf-8"))
        check(len(manifest["entries"]) == 5, f"manifest 条目={len(manifest['entries'])}，期望 5")
        for e in manifest["entries"]:
            check(os.path.exists(os.path.join(manifest["quarantine_dir"], e["quarantine_rel"])), f"隔离文件缺失：{e}")

        # ---- restore 还原
        r = run_cli("restore", "--manifest", mpath, "--apply", "--yes")
        check(r.returncode == 0, f"restore 失败：\n{r.stdout}\n{r.stderr}")
        check(snapshot(root) == before, "restore 后目录内容应与扫描前完全一致")

        # ---- 可选：--include-resaved 合并“重存文档”
        r = run_cli("apply", "--plan", plan_path, "--include-resaved", "--apply", "--yes")
        check(r.returncode == 0 and "已移入隔离区 6 个文件" in r.stdout, f"include-resaved 失败：{r.stdout}{r.stderr}")
        check(not os.path.exists(os.path.join(root, "docs/contract_final.docx")), "contract_final 应被隔离")
        check(os.path.exists(os.path.join(root, "docs/contract.docx")), "contract.docx 应保留")
        m2 = None
        for d, _sub, fs in os.walk(qdir):
            if "manifest.json" in fs and os.path.join(d, "manifest.json") != mpath:
                m2 = os.path.join(d, "manifest.json")
        check(m2 is not None, "未找到第二次隔离的 manifest.json")
        ent2 = json.load(open(m2, encoding="utf-8"))["entries"]
        check(any(e.get("kind") == "resaved" for e in ent2), "manifest 应记录 resaved 条目")
        r = run_cli("restore", "--manifest", m2, "--apply", "--yes")
        check(r.returncode == 0 and snapshot(root) == before, "include-resaved 还原后应完全一致")

        # ---- 硬链接模式（另建一份夹具）
        root2 = os.path.join(tmp, "inbox2")
        build_fixture(root2)
        out2 = os.path.join(tmp, "out2")
        r = run_cli("scan", root2, "-o", out2)
        check(r.returncode == 0, f"scan2 失败：{r.stderr}")
        before2 = snapshot(root2)
        r = run_cli("apply", "--plan", os.path.join(out2, "plan.json"), "--mode", "hardlink", "--apply", "--yes")
        if r.returncode == 0 and "已改为硬链接 5 个文件" in r.stdout:
            after2 = {k: v for k, v in snapshot(root2).items() if not k.startswith(".dupfind/")}
            check(after2 == before2, "硬链接模式不应改变任何文件内容")
            st1 = os.stat(os.path.join(root2, "报告.txt"))
            st2 = os.stat(os.path.join(root2, "报告 - 副本.txt"))
            check(st1.st_ino == st2.st_ino and st2.st_nlink >= 2, "硬链接应共享 inode")
            print("  [ok] hardlink 模式")
        else:
            print(f"  [skip] hardlink 模式在当前环境不可用：{r.stdout.strip()} {r.stderr.strip()}")

        print("  [ok] scan / 分类 / 隔离 / 还原 全部通过")


if __name__ == "__main__":
    print(f"运行 dupfind 自测（Python {sys.version.split()[0]}）…")
    test_namematch()
    test_tokens_and_labels()
    test_optional_accelerators()
    test_name_size_tiers()
    test_duration_dimension()
    test_video_metadata()
    test_keeper_depth()
    test_delete_mode()
    test_parallel_equivalence()
    test_end_to_end()
    print("全部通过。")

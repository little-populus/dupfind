# dupfind —— 重复 / 相似媒体审计与清理工具

面向“大目录里散落大量副本、改名版、转码版、缩放图”的场景，提供两个**只读优先、带安全复核**的命令行工具：

| 工具 | 定位 | 判定依据 | 是否改文件 |
|---|---|---|---|
| `dedup.py` | **精确去重 + 快速疑似筛查**（文档/任意文件/视频） | 全文件哈希；快速通道按“文件名相似度 × 字节数 × 严格视频时长” | 扫描只读；`apply` 可删除 / 隔离 / 硬链接 |
| `simfind.py` | **相似照片 / 视频比对**（压缩、缩放、转码、换容器、调色后的同一素材） | 64 位感知哈希（dHash + pHash）+ 视频抽帧双向覆盖率 | 扫描只读；`clean` 可删除可清理副本 |

推荐流程：**先 `dedup.py` 去掉字节一致的重复 → 再 `simfind.py` 找出相似/低清/转码版本 → 按需清理**。

- `dedup.py` 的核心只用 Python 标准库实现（Python 3.10+）；若解释器里有可选增强包（`xxhash`、`PyMuPDF`/`pypdf`、`Pillow`）会自动启用，缺失则无感退回标准库。
- `simfind.py` 需要 `Pillow`、`numpy` 与 `ffmpeg`/`ffprobe`；iPhone HEIC 照片另需可选包 `pillow-heif`。
- 所有“删除”都是**永久删除**且不可恢复，必须显式加 `--apply --yes`；默认预览不改动任何文件。

---

## 1. 环境准备与安装

### 1.1 最低要求

| 组件 | 用途 | 要求 |
|---|---|---|
| Python | 两个脚本的运行环境 | **3.10 及以上**（在 3.13、3.14 上验证） |
| `Pillow` + `numpy` | `simfind.py` 图片指纹（dHash / pHash） | 必需（仅运行 `dedup.py` 时不需要） |
| `ffmpeg` / `ffprobe` | `simfind.py` 视频抽帧；`dedup.py` 非 MP4 容器时长回退、可选 `--video-probe auto` | 必需（抽帧需 `ffmpeg`；`ffprobe` 用于元数据） |
| `pillow-heif` | 解码 iPhone `.heic/.heif` 照片 | 可选，只有要扫描 HEIC 时需要 |
| `xxhash` | `dedup.py` 精确哈希加速（xxh3-128） | 可选（缺省用内置 blake2b-128） |
| `PyMuPDF` 或 `pypdf` | `dedup.py` PDF 正文抽取 | 可选（缺失时 PDF 只做字节级比对） |

磁盘与内存：扫描不复制文件；`dedup.py` 多进程默认最多 24 个 worker（未处理 PDF/图片时每个 20–30 MB），`simfind.py` 同理。机械硬盘建议 `--workers 4~8`。

### 1.2 Windows（推荐 scoop，一次性装齐）

```powershell
# 1) 若尚未安装 scoop（已安装可跳过）——见 https://scoop.sh
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
irm get.scoop.sh | iex

# 2) 安装 Python、ffmpeg、git
scoop install python ffmpeg git

# 3) 装 simfind 的依赖（Pillow / numpy 通常在 Python 包里，如缺可手动安装）
python -m pip install pillow numpy

# 4) 可选增强（按需）
python -m pip install pillow-heif          # iPhone HEIC/HEIF
python -m pip install xxhash pymupdf pypdf # dedup 加速与 PDF 文本比对

# 5) 验证
python --version
ffmpeg -version
ffprobe -version
python -c "import PIL, numpy; print('Pillow', PIL.__version__, 'numpy', numpy.__version__)"
```

> 若 scoop 的 `python` 未进 PATH（或想明确指定解释器），直接用完整路径：
> `C:\Users\<用户名>\scoop\apps\python314\current\python.exe`
> 本仓库文档中用变量 `$PY` 代表解释器路径、`$DIR` 代表待扫描目录。

若你机器上已有 **python.org 官方安装包 / winget / Microsoft Store 的 Python 3.11+**，也可以直接用它；`ffmpeg` 可用：

```powershell
winget install Gyan.FFmpeg          # 或 scoop install ffmpeg
# 或到 https://www.gyan.dev/ffmpeg/builds/ 下载 release 包，解压后把 bin 目录加入 PATH
```

### 1.3 macOS / Linux

```bash
# macOS（Homebrew）
brew install python ffmpeg
python3 -m pip install pillow numpy
python3 -m pip install pillow-heif xxhash pymupdf pypdf   # 可选

# Debian / Ubuntu
sudo apt update
sudo apt install -y python3 python3-pip ffmpeg
python3 -m pip install pillow numpy
python3 -m pip install pillow-heif xxhash pymupdf pypdf   # 可选
```

### 1.4 克隆仓库并验证

```powershell
git clone https://github.com/<你的账号>/<仓库名>.git
cd <仓库名>

# 用哪个解释器就把它设成 $PY（PowerShell 示例）
$PY = "C:\Users\<用户名>\scoop\apps\python314\current\python.exe"

# 自测（dedup 测试在纯标准库解释器也能跑；simfind 测试需 Pillow/numpy/ffmpeg）
& $PY tests/test_dupfind.py
& $PY tests/test_simfind.py
```

两个自测脚本全部输出“全部通过 / 测试通过”即环境可用。测试只在临时目录里生成夹具，不会触碰你的真实文件。

### 1.5 依赖安装速查（requirements.txt）

仓库根目录的 `requirements.txt` 列出了 `simfind.py` 的必需包与可选增强包（注释形式）；`dedup.py` 本身**不需要安装任何包**。

```powershell
# 只装 simfind 必需依赖
& $PY -m pip install pillow numpy
# 全部可选增强
& $PY -m pip install pillow-heif xxhash pymupdf pypdf
```

### 1.6 常见安装问题

| 现象 | 处理方法 |
|---|---|
| `python` 命令找不到 / 版本不对 | 用完整路径指定解释器（如 `...\scoop\apps\python314\current\python.exe`），不要依赖 PATH 里可能存在的多个 Python |
| `simfind.py` 启动报“缺少依赖” | 该解释器缺 `Pillow`/`numpy`：用同一解释器执行 `-m pip install pillow numpy`（注意 pip 与运行解释器必须是同一个） |
| `ffmpeg` 不在 PATH | 先 `scoop install ffmpeg` 或把 ffmpeg `bin` 目录加入 PATH；`simfind.py` 也会尝试 scoop 默认安装路径 |
| HEIC 文件全部计入“无法解析” | 安装 `pillow-heif` 后重跑 `simfind.py`（脚本会自动注册 HEIC 解码器） |
| PowerShell 提示“无法加载脚本 / 禁止运行” | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`；或直接用 `$PY` 可执行文件运行，不经过脚本 |
| 企业网络装包失败 | 加国内镜像：`-m pip install pillow numpy -i https://pypi.tuna.tsinghua.edu.cn/simple`，或离线下载 `.whl` 后 `pip install <文件>.whl` |
| 想撤销可选包 | `& $PY -m pip uninstall pillow-heif xxhash pymupdf pypdf` |

---

## 2. 快速开始（五步）

以下 PowerShell 示例假设：

```powershell
cd <仓库目录>
$PY  = "C:\Users\<用户名>\scoop\apps\python314\current\python.exe"
$DIR = "D:\你的路径\videos"      # 改成实际待整理根目录
```

### 第 1 步：只读扫描（`dedup`）

```powershell
& $PY dedup.py scan $DIR
```

报告保存在 `$DIR\.dupfind\<时间戳>\`：`report.md`、`files.csv`、`plan.json`。扫描不改动任何文件。

### 第 2 步：看报告

- `report.md`：默认只列“可处理/高置信”项（① 字节完全一致、② 文本一致可重组、③④ 快速通道高度疑似/疑似）。
- `files.csv`：可用 Excel 筛选。
- 需要看建议保留类别（同源版本、部分重叠、同名冲突、潜在一致）：重扫加 `--include-keep`。

### 第 3 步：预览删除（不改动）

```powershell
$PLAN = "$DIR\.dupfind\<时间戳>\plan.json"     # 换成本次实际路径
& $PY dedup.py apply --plan $PLAN --mode delete --include-suspect-high
```

### 第 4 步：执行删除（不可恢复）

```powershell
& $PY dedup.py apply --plan $PLAN --mode delete --include-suspect-high --apply --yes
```

- 精确副本：扫描时全文件哈希已确认，直接删除（只核对 `size+mtime` 快照；`--verify-exact` 可要求删前再算一次哈希）。
- 高度疑似一致：删前逐对做**全文哈希**，字节一致才删除层级更浅的那份；不一致跳过并提示。
- 不想删除或希望可还原：改用默认隔离模式（见 4.4）。

### 第 5 步：对同一目录跑相似比对并清理

```powershell
& $PY simfind.py $DIR
# 报告在 $DIR\.simfind\<时间戳>\：sim_report.md / sim_groups.csv / sim_plan.json

$SPLAN = "$DIR\.simfind\<时间戳>\sim_plan.json"
& $PY simfind.py clean --plan $SPLAN                  # 预览（不改动）
& $PY simfind.py clean --plan $SPLAN --apply --yes    # 确认后删除“可清理”副本
```

---

## 3. 目录结构

```
dedup.py                  精确去重 / 快速疑似筛查启动器
dupfind/
  namematch.py            文件名归一化、编辑距离/包含度、bigram 倒排候选
  content.py              精确哈希、Gear-CDC、KMV 草图、ZIP/PDF 文本抽取、图片 dHash
  pipeline.py             枚举 → 精确聚类 → 候选生成 → 关系判定 → 分组
  report.py               plan.json / report.md / files.csv 与快照
  apply.py                隔离、硬链接、删除、还原（哈希复核 + 快照校验）
  cli.py                  命令行入口
simfind.py                相似照片/视频扫描 + clean 清理
tests/test_dupfind.py     dedup 自测
tests/test_simfind.py     simfind 自测
requirements.txt          simfind 必需依赖（注释列出可选增强）
```

---

## 4. `dedup.py` 详细说明

### 4.1 判定矩阵

| 类别 | 判定依据 | 处置 |
|---|---|---|
| ① 字节完全一致 `EXACT` | 非快速通道文件：大小相同 + 全文件 128 位哈希一致 | **可自动去重**：保留 1 份，其余删除或移入隔离区 |
| ② 文本一致、字节不同 `RESAVED` | 同格式文档（docx/xlsx/pptx/odt，装有 PDF 解析时含 PDF）抽取正文完全相同 | 默认只报告；加 `--include-resaved` 才合并 |
| ③ 内容高度重叠 `NEAR_VERSION` | CDC 分块 Jaccard ≥ 0.60，或较小一侧覆盖率 ≥ 0.80，或文本相似度 ≥ 0.70，或图片 dHash 汉明 ≤ 8 | 全部保留（仅 `--include-keep` 显示） |
| ④ 内容部分重叠 `PARTIAL_OVERLAP` | Jaccard ≥ 0.30 或覆盖率 ≥ 0.50 或文本相似度 ≥ 0.50 或图片汉明 ≤ 16 | 全部保留（仅 `--include-keep` 显示） |
| ⑤ 同名/近名不同内容 `NAME_COLLISION` / `NAME_SIMILAR` | 归一化名称相同，或编辑距离/包含度 ≥ 0.72，且内容不同 | 全部保留（默认隐藏；按名去重最易误删的一类） |
| ⑥ 高度疑似一致 `SUSPECT_HIGH` | **快速通道（未哈希）**：字节数严格相等 + 视频时长严格一致（`|Δ| ≤ 0.05s`）+ 得分 ≥ 2（名称同名或 ≥0.85 记 2 分；名称 0.72~0.85 或时长严格一致 各 1 分） | 默认报告 3.1 节；`apply --include-suspect-high` 先全文哈希、一致才删/隔离 |
| ⑦ 疑似一致 `SUSPECT_LIKELY` | **快速通道**：字节数严格相等 + 得分 = 1（名称较近，或异名但时长严格一致）；视频时长未知时最高只到此类 | 默认报告 3.2 节，建议人工确认 |
| ⑧ 潜在一致 `SUSPECT_POTENTIAL` | **快速通道**：字节数严格相等但得分为 0（名称不相似且无时长支持）；或 `--video-probe auto` 时仅分辨率/宽高比一致 | 仅 `--include-keep` 显示，抽查 |

补充规则：

- **视频/大文件快速通道（默认）**：视频扩展名（`--hash-videos` 关闭）与 ≥ `--skip-hash-mb`（默认 64MB）的文件**不读内容、不做哈希**，只按“名称 × 字节数 × 严格时长”判断；因此视频默认不会进入第 ① 类精确去重。
- **时长必须严格一致**：比较 `|Δ| ≤ --video-dur-tol`（默认 0.05 秒，仅容忍容器取整误差，无百分比容差）。例如 600s 与 601s 即使同名同大小也直接排除出疑似，只在 `--include-keep` 的名称冲突里注明 `600.0s ≠ 601.0s`。
- 走哈希通道的小文件若哈希不同即证明不同，不会进入第 ⑥/⑦/⑧ 类。
- 硬链接（同 inode）与 0 字节文件单独标注，不进入去重计划。

### 4.2 扫描命令与参数

```powershell
& $PY dedup.py scan $DIR [-o OUTDIR] [选项]
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `-o, --out` | `<root>/.dupfind/<时间戳>` | 报告输出目录 |
| `--include-keep` | 关 | 报告/CSV 附带“建议保留/低优先级”类别 |
| `--name-sim` | 0.72 | 文件名相似度阈值 |
| `--suspect-high-name-sim` | 0.85 | 快速通道“名称高度相似”阈值 |
| `--skip-hash-mb` | 64 | 非视频文件 ≥ 该大小走快速通道（不哈希）；0 = 不按大小跳过 |
| `--hash-videos` | 关 | 让视频也参与哈希/内容分析（慢） |
| `--video-dur-tol` | 0.05 | 视频时长“严格一致”的容差秒数 |
| `--video-duration` | auto | auto：候选视频读取时长（MP4 内置，其他 ffprobe）；off 关闭 |
| `--video-probe` | off | auto：用 ffprobe 读取全部视频时长/分辨率/编码，补充潜在一致线索 |
| `--size-review` | all | 快速通道疑似筛查开关（all/off） |
| `--hash-algo` | auto | auto / b2-128 / xxh3-128；plan 令牌带算法标签可跨环境复算 |
| `--fuzzy-scope` | candidates | off / candidates / all（内容分块模糊比对范围） |
| `--chunk-max-mb` | 64 | 超过该大小不做内容分块 |
| `--max-name-pairs` | 300000 | 名称相似对预算上限 |
| `--jobs` | 0（自动，≤16） | 精确哈希线程数 |
| `--workers` | 0（自动，≤24） | 内容分析进程数；1 = 串行 |
| `--skip-hidden` / `--no-default-excludes` / `--exclude-dir` / `--exclude-glob` | — | 排除规则（默认跳过 `.git`、`.dupfind`、`.simfind`、`node_modules`、`~$*`、`*.part`、`Thumbs.db` 等） |

`apply` 额外参数：`--plan`、`--mode {quarantine,hardlink,delete}`、`--include-resaved`、`--include-suspect-high`、`--verify-exact`（delete 模式下精确副本也复算哈希）、`--apply`、`--yes`、`--quarantine DIR`。
`restore` 参数：`--manifest PATH`、`--apply`、`--yes`。

退出码：`0` 正常；`1` 有单项失败或 apply 全部被跳过；`2` 参数/目录错误。

### 4.3 报告解读

- `report.md` 默认段落：**结论摘要**、1. 字节完全一致（可去重）、2. 文本一致字节不同（可选合并）、3.1 高度疑似一致、3.2 疑似一致、其他信息、如何执行与恢复、判定口径与已知局限。
- 报告末尾给出两种路线：**A. 直接删除**（精确直删 + 高度疑似先全文哈希）与 **B. 保守隔离**（可还原）。
- `files.csv` 默认只含可处理类别；`plan.json` 始终含全量数据（`exact_clusters`、`resaved_groups`、`suspect_high_pairs`、`suspect_likely_pairs`、`suspect_potential_pairs`、`near_groups`、`partial_pairs`、`name_groups`、`snapshot` 等）。

### 4.4 处理命令（`apply` / `restore`）

```powershell
# 预览（不改动）
& $PY dedup.py apply --plan $PLAN

# A. 删除模式（不可恢复；精确副本直接删，高度疑似先全文哈希）
& $PY dedup.py apply --plan $PLAN --mode delete --include-suspect-high --apply --yes
#    只删精确副本：去掉 --include-suspect-high；要求精确副本删前也复算哈希：加 --verify-exact

# B. 隔离模式（默认，可还原）
& $PY dedup.py apply --plan $PLAN --include-suspect-high --apply --yes
#    隔离目录默认在 <root 上级>/.dupfind_quarantine/<时间戳>/files/...
& $PY dedup.py restore --manifest "<隔离目录>\manifest.json" --apply --yes

# C. 硬链接模式（保留全部文件名，共享同一份数据）
& $PY dedup.py apply --plan $PLAN --mode hardlink --apply --yes

# 可选：合并“文本一致、字节不同”的文档
& $PY dedup.py apply --plan $PLAN --include-resaved --apply --yes
```

| 模式 | 可还原 | 说明 |
|---|---|---|
| `delete` | 否 | 精确副本直删（哈希已在扫描确认，仅核对快照；`--verify-exact` 可复算）；高度疑似先逐对全文哈希一致才删；写删除日志 `<root>/.dupfind/deleted-<ts>.json` |
| `quarantine`（默认） | 是 | 移入隔离区并写 `manifest.json`，`restore` 逆操作；路径冲突跳过不覆盖 |
| `hardlink` | 不需要 | `os.link` + `os.replace`，内容不变；不支持跨卷/非 NTFS 时记录失败 |

**快照与失效保护**：`plan.json` 的 `snapshot` 记录每个待处理文件及其保留件的 `size + mtime_ns`。执行前逐个核对，**扫描后被修改或删除的文件自动跳过并提示“请重新扫描”**；保留件被改动时也不会删另一份，避免丢失唯一完好副本。因此“只扫描、不删除”保存的计划，仅在文件未被改动时有效。

### 4.5 保留件规则

- **精确重复簇**：目录层级更深者优先保留（分类更完善，浅层/根目录副本先清理）；同层级再比文件名规范（+40）、修改时间最早（+12/+6）、备份扩展名（−30）、备份目录（−20）、隐藏文件（−15）。
- **快速通道疑似对 / 重存文档**：同一套 `choose_keeper`，报告中给出“保留依据”逐项分值。

### 4.6 算法要点

- **枚举**：`os.scandir` 递归（任意深度、跨目录全局比较；不跟随符号链接），记录 size/mtime/depth/dev/ino/nlink。
- **精确哈希**：按大小分组 → 同大小才读盘（首尾各 64KB 指纹 → 全文件 blake2b-128 或 xxh3-128）。只有 `(size, full_hash)` 一致才判同一文件，与文件名无关。
- **名称相似**：NFKC + casefold → 去 `(1)`、`副本`、`copy`、`v2`、`final` 等噪声 token（保留 `报告 2023` 这类有语义数字）→ 编辑距离/包含度 ≥ 0.72 → bigram 倒排召回候选。
- **内容模糊证据**：Gear-CDC 分块 + KMV 草图估 Jaccard/覆盖率；ZIP 容器抽 XML 正文、可选抽 PDF 正文；图片可选 dHash。只用于提示“同源版本/部分重叠”，不用于自动删除。
- **视频时长**：MP4/MOV/M4V/3GP 内置解析 `moov/mvhd`（只读文件头、跳过 mdat）；其他容器回退 `ffprobe`。默认只给候选视频读时长。

### 4.7 性能参考（32 逻辑核 / NVMe / xxhash）

- 10,000 文件 / 954MB / 504 目录 / 最深 4 层：自动 24 进程约 **15–17 秒**（串行约 145 秒）；其中精确哈希约 1 秒、内容模糊分析约 9 秒。
- 小文件（无 PDF/图片）目录几秒可完成；机械盘建议 `--workers 4~8`。

---

## 5. `simfind.py` 详细说明

### 5.1 它识别什么

识别**同一素材的感知变体**：缩放、重压缩、换格式（jpg/webp/png）、轻微调色、视频转码/缩放/换容器/节选；并把每组成员分成三种处置：

| 处置 `action` | 含义 | 是否进入清理 |
|---|---|---|
| `keeper` | 组内最优，建议保留 | 否 |
| `redundant` | 可清理副本：① 快速指纹字节一致；② 图片同图变体（紧阈值）；③ 视频被更优视频覆盖 ≥ 阈值 | **是**（`clean` 只处理这一类） |
| `keep` | 相似但保留：不同拍摄/姿势/构图、未被足够覆盖的节选等 | 否 |

### 5.2 判定规则

**图片**

- 相似阈值（同组）：`dHash ≤ 10` 且 `pHash ≤ 12`，且 `|ln(宽高比A / 宽高比B)| ≤ 0.30`。
- 同图变体（可清理 `redundant`）：更严的 `dHash ≤ 4` 且 `pHash ≤ 6`，且宽高比 log 差 ≤ 0.05 —— 只有“同一张图的不同版本（缩放/压缩/调色/转格式）”才判可清理；姿势/构图略有不同的大概率通不过紧阈值 → 只标 `keep`。
- 低对比/纯色图片（9×8 灰度极差 < 12 或 32×32 标准差 < 3）跳过相似匹配。
- 保留件排序：**分辨率像素 → 文件大小 → 目录更深 → 更早修改**（低分辨率副本会被判可清理）。

**视频**

- 抽帧：默认 5 帧，取时间比例 10%/30%/50%/70%/90%；每帧解成 64×64 灰度算 dHash + pHash，纯色/黑帧丢弃。
- 帧匹配：`dHash ≤ 12` 且 `pHash ≤ 16`。
- 相似同组：双向帧覆盖率均 ≥ 60%（`--video-ratio`）；**或**任一方向覆盖率 ≥ 80%（`--video-covered`，短片被长版覆盖也同组）。
- 可清理 `redundant`：组内按 **时长更长 → 分辨率像素 → 大小 → 目录更深 → 更早修改** 排出更优视频；某成员自身的帧有 ≥ `--video-covered`（默认 80%）能在更优视频中找到匹配帧 → 判“被覆盖 X%”可清理；否则 `keep`。
- 不做音频指纹、不做逐帧全量解码；静态/重复画面视频可能被多帧判相似。

**候选召回**：64 位哈希做旋转 16-bit 分段 LSH（4 旋转 × 4 段）；视频另加 0.5s 时长桶及相邻桶候选；所有候选最终用精确汉明距离/帧覆盖率复核。

### 5.3 扫描命令与参数

```powershell
& $PY simfind.py $DIR [-o OUTDIR] [选项]
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `-o, --out` | `<root>/.simfind/<时间戳>` | 报告目录 |
| `--workers`（别名 `--jobs`） | 0（自动 min(24,CPU)） | 指纹计算进程数；1=串行 |
| `--video-frames` | 5 | 每个视频抽帧数 |
| `--img-dhash` / `--img-phash` | 10 / 12 | 图片相似汉明阈值（64 位） |
| `--img-tight-dhash` / `--img-tight-phash` | 4 / 6 | 图片“同图变体可清理”紧阈值 |
| `--img-tight-aspect` | 0.05 | 同图变体宽高比 log 差容限 |
| `--frame-dhash` / `--frame-phash` | 12 / 16 | 视频帧匹配阈值 |
| `--video-ratio` | 0.6 | 视频相似要求的双向覆盖率下限 |
| `--video-covered` | 0.8 | 视频“被覆盖可清理”阈值 |
| `--aspect-tol` | 0.30 | 图片相似宽高比 log 容差 |
| `--max-candidates` | 6000000 | LSH 候选对上限 |
| `--max-groups-md` | 500 | 报告最多展开组数 |
| `--skip-hidden` / `--no-default-excludes` / `--exclude-dir` / `--exclude-glob` | — | 与 dedup 同名的排除规则 |

### 5.4 输出与清理

扫描输出（`$DIR\.simfind\<时间戳>\`）：

- `sim_report.md`：摘要、**建议清理清单（冗余副本）**（可清理文件 / 保留件 / 原因）、相似组列表（每成员带处置、与参照件差异）。
- `sim_groups.csv`：每行一个成员，列含 `action`（keeper/redundant/keep）、`reason`、`replace_by`；筛 `action=redundant` 即待清理清单。
- `sim_plan.json`：`cleanup` 列表、`groups`、`snapshot`（文件 `size+mtime_ns` 快照）、`options`、`summary`。

清理（永久删除，不可恢复）：

```powershell
& $PY simfind.py clean --plan $SPLAN                 # 预览（不改动）
& $PY simfind.py clean --plan $SPLAN --apply --yes   # 确认后删除
# 可选 --workers N 加快视频复核
```

删除前逐条复核，任一不通过即跳过（有跳过时返回码 1）：

1. 待删文件与 `replace_by` 保留件的 `size + mtime_ns` 快照均未变化（扫描后改过 → 提示重新运行 simfind）；
2. “字节一致”类：重算双方全文件 BLAKE2b 必须一致；
3. 图片同图变体：重算 dHash/pHash/宽高比仍须满足紧阈值；
4. 视频被覆盖：重抽帧复核覆盖率仍须 ≥ `--video-covered`。

删除日志：`<root>/.simfind/deleted-<时间戳>.json`。`keeper`、`keep` 与无关文件不会被触碰。

### 5.5 局限提示

- 感知哈希为启发式：大幅裁剪、旋转、加边框、拼接、多张不同照片的拼图可能失效；`--img-tight-*` 是“能否清理”的唯一闸门，连拍照片请抽查清理清单。
- LSH 只负责召回候选：汉明距离很小（0–4）时基本必中，贴近阈值（8–12）时召回下降，极端相似可能漏配；可放宽阈值或调大 `--max-candidates` 再跑。
- 视频按时间比例抽帧（默认 5 点），剪掉中段但首尾保留可能仍判相似（保留件更长，被剪短者会被标可清理，请人工确认）。

---

## 6. 推荐工作流

```text
[原始目录]
   │  1) dedup scan（只读）→ 看 report.md
   │  2) dedup apply --mode delete --include-suspect-high（精确直删 + 高度疑似先哈希）
   ▼
[剩余文件]
   │  3) simfind scan（只读）→ 看 sim_report.md 的“建议清理清单”
   │  4) simfind clean --apply --yes（同图变体 / 被覆盖视频 / 字节一致副本）
   ▼
[整理完成]
```

- 若想先保守观察：第 2 步改用默认 `quarantine` 模式（可 `restore`），或先只 `clean` 一部分看效果。
- 两个工具互相排除对方的报告/隔离目录（`.dupfind`、`.dupfind_quarantine`、`.simfind`、`.simfind_quarantine`），互不干扰。
- **扫描后到执行前不要改动目录内文件**：两个工具的 `plan.json` 均含 `snapshot`，被改动的文件会被跳过并要求重扫。

---

## 7. 常见问题（FAQ）

| 问题 | 答案 |
|---|---|
| 扫描会删除或移动文件吗？ | 不会。`scan` 纯只读；`apply`/`clean` 不加 `--apply --yes` 只打印预览 |
| 删错了能恢复吗？ | `delete` / `clean` 不能；只有 `dedup apply` 默认 `quarantine` 模式可 `restore` |
| 为什么视频不进第 ① 类精确去重？ | 视频默认走快速通道（不读内容不哈希），只做名称+大小+严格时长筛查；需要时加 `--hash-videos` |
| 为什么两个同名同大小但时长差 1 秒的视频没被列为高度疑似？ | 时长要求严格一致（`|Δ| ≤ 0.05s`），长度不同即不进入疑似 |
| 为什么有些相似图片没被找出来？ | 超出 LSH 召回范围、未过相似阈值、或宽高比差距过大；可调 `--img-dhash/--img-phash`、`--aspect-tol`、`--max-candidates` |
| 为什么一张图被标“可清理”，另一张相似却没标？ | 只有同时满足紧阈值（dHash≤4、pHash≤6、宽高比≤0.05）才判同图变体；超出者标 `keep`（相似保留） |
| 执行时提示“扫描后已修改…请重新扫描” | 保存的计划已过期，重新运行 scan/simfind 生成新 plan 后再执行 |
| HEIC 照片显示“无法解析” | 安装 `pillow-heif` 后重跑 simfind |
| 报告太长看不完 | 默认报告已过滤；`files.csv` 按列筛选；`plan.json` 给程序用 |
| 支持 macOS / Linux 吗？ | 支持，Python 3.10+，路径分隔符自动处理；多进程用标准库 |
| 内存占用大吗？ | 24 worker 通常 <1GB；大目录可降 `--workers`；机械盘建议 4~8 |

---

## 8. 测试

```powershell
& $PY tests/test_dupfind.py
& $PY tests/test_simfind.py
```

- `test_dupfind.py` 在**纯标准库解释器**上应通过（可选增强项自动 skip 并提示）；在装有 `xxhash`/`PyMuPDF`/`Pillow` 的解释器上会额外跑增强用例。覆盖：精确副本/改名副本、重存 docx、文本/二进制版本演进、追加型二进制、同名不同内容、严格时长（差 1 秒直接排除）、保留件深层优先、删除模式（精确直删/高度疑似全文哈希/扫描后修改跳过）、隔离与还原（逐文件 SHA-256 还原）、硬链接、并行与串行一致性、视频元数据线索。
- `test_simfind.py` 覆盖：图片缩放/压缩/webp/提亮分组、低分辨率副本可清理、同图变体 vs 相似保留（`--img-tight-dhash 0` 时提亮版降为 `keep`）、视频精确副本/转码/换容器、静态画面 4s 与 2s 节选（长版保留、短版被覆盖可清理）、无关图片/视频不误并、`clean` 预览不改文件、删前复核、篡改后跳过、删除日志。

---

## 9. 许可与免责声明

- 本仓库未附带特定开源许可证文件；上传到 GitHub 时可按需自行添加（如 MIT / Apache-2.0）。
- 所有“可清理/疑似一致”均为启发式判定，不保证 100% 准确；**执行删除前请先预览清单并抽查**，重要数据请做好备份。因误删造成的损失由使用者自行承担。

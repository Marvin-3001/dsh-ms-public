# dsh-ms

厂商质谱原始数据到 mzML 的转换，以及在 mzML 上取数：TIC、按保留时间读谱、按离子取 EIC、
读 `chromatogramList`（MRM/SRM 与 SIM 的 transition 就在那里）、全部扫描 × 全部峰的时间切片概览与
选区落盘，以及把已经算好的曲线画成图。作为一组工具提供给
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)。

输入按**文件内容**识别，不靠扩展名（Thermo 与 Waters 都用 `.raw`，Agilent 与 Bruker 都用 `.d`）。
当前支持 **安捷伦 MassHunter `.d`**、**Thermo `.raw`**，以及已有的 mzML。

核心约定：**大数组一律落盘 CSV，只把摘要和文件路径回传给模型。** 一张质谱可能有数千个峰，
序列化成 JSON 就是几十 KB；完整峰表、TIC 曲线、扫描表与 EIC 曲线都写文件，模型只看到点数、
范围、apex 和 CSV 路径。

本仓库**不发布到 npm**，只以 git 仓库的形式分发（见"安装"）。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `ms_probe` | 不转换就读元数据：机型/序列号/电离/分析器/软件/样品/采集时间、文件自报的级数与 centroid 声明；安捷伦 `.d` 另给设备清单、进样信息与方法参数。对 `.d`/`.raw` 还回报这台机器能不能转换、用的是哪份 msconvert。`metadataDepth=summary`（默认）只给常用字段，`full` 展开设备与源文件；样品与方法路径默认脱敏。**建议第一步调用** |
| `ms_convert` | 用你安装的 msconvert 转成带索引的 mzML，并用**厂商侧**谱数核对。安捷伦 `.d` 另在 mzML 旁写 `<stem>.method.json`（mzML 不携带 LC 方法，只归档 mzML 会把梯度/柱温丢掉） |
| `ms_tic` | 提取 TIC 曲线并落盘 CSV，返回点数、RT 范围、apex 与最强点 |
| `ms_chromatogram` | 读 `chromatogramList`：`action=list` 列出每条色谱的 type / Q1 / Q3 / 碰撞能量 / 点数 / RT 范围 / apex，`action=get` 取一条的完整曲线。**MRM/SRM 与 SIM 的 transition 只在这里** |
| `ms_spectrum` | 读取指定保留时间的质谱：`scanMode` 取 `nearest`/`apex`/`window`，完整峰表落盘 CSV；文件记了母离子就一并回报 |
| `ms_scans` | 逐扫描表：ms level、峰数、逐谱 TIC、母离子、扫描条件（filter string / 注入时间 / 分辨率 / 扫描窗口）与单点 MS2 的 transition 身份 |
| `ms_peaks` | 全部扫描 × 全部峰的**概览**（默认，只读：时间切片、最强峰、持久离子清单、逐谱 centroid/profile 判定）与**选区导出**（`action=export`，按 RT / m/z / 阈值 / 目标离子把选中的峰写成固定 5 列长表，可 gzip、可按扫描分卷） |
| `ms_eic` | 一个离子的 EIC：一个 m/z 窗口沿保留时间的曲线，落 9 列 CSV + 查询快照 |
| `ms_plot` | 把**已经算好的** TIC 或一张质谱画成图（png 默认，可选 svg/pdf），落盘 sidecar。数值取自 `ms_tic`/`ms_spectrum` 调的同一批函数，**不重算**；图片不会被任何工具读回来当数据 |

转换完整性的判据来自厂商自己，不是我们转出来的 mzML：安捷伦读 `AcqData/MSTS.xml` 的
`NumOfScans`，其他厂商用 ProteoWizard 的 `msaccess -x spectrum_table` 逐谱清单。谱数偏少直接报错。

**"产物是空的"本身也是一个判定**，不是"没核对"：

| 谱数 | 色谱图数 | 结果 |
|---|---|---|
| 0 | 0 | **报错** `NO_DATA_PRODUCED` |
| 0 | >0 | **成功**：MRM/SRM 与 SIM 的产物本来就只有色谱图，`warnings` 里指向 `ms_chromatogram` |
| 0 | 读不出来 | 成功 + 一条"判断不了"的 warning（不拿未知当 0） |

本次请求**明确要了谱**（`srmAsSpectra` / `simAsSpectra` / `keepMsLevels`）而产物里 0 张谱时，报
`SPECTRA_REQUESTED_BUT_NONE` 并点名那个参数——本来只有色谱的数据不要开这些开关。

## 准备清单

| # | 需要什么 | 谁提供 / 用途 |
|---|---|---|
| 1 | **Windows**（已验平台） | 插件只在此平台验证过；解释器探测已处理 POSIX 路径，但未验证。`npm test` 的 Python 部分只适用于 Windows |
| 2 | **Node.js 22.19+ 或 24+** | 插件本体；`package.json` 的 `engines` |
| 3 | **Python 3.11 + pymzML** | 读 mzML。装在插件自身的 `.venv` 里，见"安装 → 2. Python 环境" |
| 4 | **ProteoWizard：`msconvert`** | 你自己安装。**只有转换厂商原始数据需要**；读取已有 mzML 不需要 |
| 5 | **ProteoWizard：`msaccess`** | 与 `msconvert` 同目录分发，用于取厂商侧谱图基准。取不到基准时转换仍会进行，但会明确报告"未校验" |
| 6 | **DeepSeek Harness**（`dsh`）与一个 profile | 你的环境 |

`msconvert` 与 `msaccess` 由你自己安装，本插件不打包、不下载它们。官方下载页：
<https://proteowizard.sourceforge.io/download.html>

**没有 msconvert 时**（它是唯一的转换路径，本插件不做离线解码）：

| 输入 | 还能做什么 |
|---|---|
| 安捷伦 `.d` | `ms_probe` 读元数据（扫描数、RT 范围、采集状态、设备清单、样品与进样信息；电离/分析器只有类别提示） |
| Thermo `.raw` | **无**——它的 `ms_probe` 元数据也来自 `msaccess`，与 msconvert 同一个安装包 |
| 已有 `.mzML` | 全部读取类工具（不需要转换） |

`ms_probe` 对 `.d`/`.raw` 的返回里带一个 `conversion` 块，直接说明能不能转、用的是哪份 msconvert、
不能转时为什么——不必等到调 `ms_spectrum` 才发现缺工具。

## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <本仓库目录>
```

一条命令做两件事：把依赖写进 profile 的 `package.json`，并在本包声明了 `dsh.bundle.patch` 时
把包名追加进 `dsh.profile.bundles`。**新增 bundle 需要重启 `dsh web` 才会生效。**

装完先核对（不必重启）：

```powershell
dsh --profile <profile> --dump-config | Select-String -Pattern 'id: ms' -Context 0,12
```

两种情况下要手工补齐，一条命令不够：

1. **这个依赖已经在 profile 的 `package.json` 里**（例如之前 `link` 过）。此时 `add` 不会把它
   补进 `bundles`，需要手工把 `dsh-ms` 追加进去；只加了依赖、没入列，`dsh` 启动会报
   `cannot resolve profile bundle "dsh-ms"`。
2. **完全手工安装**：加依赖 `"dsh-ms": "link:<本仓库目录>"` **并且**把 `dsh-ms` 追加进
   `dsh.profile.bundles`，然后跑一次 `dsh plugin install`；两件事缺一不可。

### 2. 准备 Python 环境

插件默认使用**自身目录下的 `.venv`**，不需要往系统解释器里装任何东西。
`requirements.txt` 钉住 `pymzml`（及其依赖 `numpy`、`regex`）与绘图用的 `matplotlib` 的精确版本：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

（非 Windows 按 POSIX 写法 `python3 -m venv .venv && ./.venv/bin/python -m pip install -r requirements.txt`，
未在本仓库验证。）

## 配置

配置来自本包的 `cordis.patch.yml`；也可以在 profile 的 `cordis.patch.yml` 里用 `- id: ms` 覆盖：

```yaml
- id: ms
  config:
    pythonPath: <本仓库目录>/.venv/Scripts/python.exe
    outputDir: <某个目录>/output/dsh-ms
```

**profile 里的 patch 会整块替换该行的 `config`**，所以仍然需要的键都要写全。

| 键 | 默认 | 说明 |
|---|---|---|
| `pythonPath` | 自动探测 `<插件>/.venv` | 必须装有 pymzML；**显式给出且路径不存在时装配阶段直接报错**。探测不到时退回 PATH 上的 `python` |
| `outputDir` | 调用方会话工作区的 `output/dsh-ms` | 本插件的产物根，见下 |
| `msconvertPath` | 空 | 显式指定 msconvert；留空则依次查 `MSCONVERT_PATH`、`PATH`、ProteoWizard 安装目录 |
| `graceMs` | `5000` | 终止 Python worker 进程树的宽限期（毫秒） |
| `requestTimeoutMs` | `2400000` | 单次请求上限，刻意大于 msconvert 自身的 1800 s 超时 |

`msconvertPath` 与 `MSCONVERT_PATH` 是**声明**：给了却不存在会直接报错，**不会**改用机器上别的
msconvert——否则一个版本 pin 会被悄悄换掉。找不到时的报错会列出查过哪些位置。装好了却仍找不到
（例如装在 `D:\Tools\ProteoWizard`）就用 `msconvertPath` 指过去。

`outputDir` 的取值优先级，从高到低：

```
工具调用传入的参数  >  profile 里固定的值  >  <会话工作区>/output/dsh-ms  >  worker 工作目录下的 output/dsh-ms
```

传进来的 `outputDir` **就是本插件的产物根**：插件不会再往下加一层自己的名字；相对路径按会话工作区解析。

**转换参数是逐次调用的工具参数，不在配置里**，它们出现在每一个可能触发转换的工具上
（`ms_probe` 只有 `msconvertPath` 与它自己的元数据参数），
因为任何一次读取都可能因为需要转换而用到它们。完整说明见工具 schema，这里只写不可省的五条：

- **`msLevel` 只决定哪些级数被做峰检测（质心化），不决定哪些谱被写出**（默认 `1-`）。未被覆盖的
  级数会以**未质心化（profile）**的形式留在 mzML 里，谱数一张不少，但每谱的"峰"变成密集采样点。
- **`keepMsLevels` 才是"只保留这些级数的谱"**：传 `2` 就真的丢掉 MS1。它会让谱数变少，因此完整性
  校验改按逐级基准比对；给不出逐级基准时降级为一条写明原因的警告，既不会误报"转换被截断"，
  也不会说成"已核对通过"。**要"只做 MS2"就用它，别用 `msLevel=2`。**
- **`peakPicking`** 取 `vendor`（厂商 DLL 质心化，默认）、`cwt`（ProteoWizard 的小波算法）或
  布尔式同义写法 `true`（`vendor` 必须是过滤器链第一项，插件已固定这个顺序）。**`none` 表示不质心化**：整条
  `peakPicking` 过滤器都不加，派生 CSV 同步变大，而库检索与候选判定期望质心峰。用 `none` 时
  **不要**再给 `msLevel`（它那时没有任何作用，插件会直接报错而不是悄悄忽略）。
- **`thresholdMode` 与 `thresholdValue` 必须成对**给出，否则当场报错；`thresholdOrientation`
  默认 `most-intense`，插件总是显式发送。
- **`simAsSpectra` / `srmAsSpectra` 只对 Thermo 有意义**：SIM 与 SRM/PRM 在 `.raw` 里以**色谱**形式
  存放，不开这两个开关，转出来的 mzML 里根本没有这些谱（默认都是 `false`）。

## 支持哪些输入

| 输入 | 支持 | 识别依据 |
|---|---|---|
| 安捷伦 MassHunter `.d`（目录） | ✅ 转换 + 读取 | 目录内有 `AcqData/` |
| Thermo `.raw`（单文件） | ✅ 转换 + 读取 | 文件头 `0x01A1` + UTF-16LE `Finnigan` |
| mzML / mzML.gz | ✅ 直接读取 | 扩展名是 `.mzML`/`.mzML.gz`，**或**文件头是 XML / gzip 魔数（不要求扩展名） |
| Bruker Compass `.d`、Sciex `.wiff`、Waters MassLynx `.raw`（目录） | ❌ 暂不支持 | 能认出是哪一家，并在报错里说明 |

暂不支持的格式报 `UNSUPPORTED_INPUT`，消息里带上"识别成了什么、依据是什么、当前支持什么"。

## 使用

```
ms_probe     source=C:\data\sample.d
ms_convert   source=C:\data\sample.d
ms_tic       source=C:\data\sample.d   sourceKind=spectra   topN=5
ms_spectrum  source=C:\data\sample.d   retentionTimeMin=1.25   scanMode=apex   mzMin=100   mzMax=1000
ms_scans     source=C:\data\sample.d   stride=10

# 先看一屏：哪一段、哪些 m/z 值得放大（只读；不写大文件）
ms_peaks     source=C:\data\sample.d
# 再按概览给出的切片地址落盘：固定 5 列长表，只写这一段
ms_peaks     source=C:\data\sample.d   action=export   rtMin=7   rtMax=12   mzMin=150   mzMax=500   minRelativePercent=1
# 已知目标离子（窄带取并集）或大表按扫描边界分卷
ms_peaks     source=C:\data\sample.d   action=export   targetsMz=[100.05,459.0922]   targetsPpm=10   maxRowsPerFile=200000

ms_probe     source=D:\thermo\sample.raw
ms_convert   source=D:\thermo\sample.raw
ms_spectrum  source=D:\thermo\sample.raw   retentionTimeMin=6.74   scanMode=apex   mzMin=100   mzMax=600

# 只要 MS2 谱（真的丢掉 MS1，而不是"只对 MS2 做峰检测"）
ms_convert   source=C:\data\sample.d   keepMsLevels=2

# 一个离子的 EIC：高分辨数据用 ppm，标称质量数据用 tolDa
ms_eic       source=C:\data\sample.d   mz=100.05   ppm=10      readMsLevel=1   label=ion_a
ms_eic       source=D:\thermo\sample.raw   mz=144.9825   tolDa=0.01   readMsLevel=2

# MRM/SRM：transition 在 chromatogramList 里，不在谱图里
ms_chromatogram   source=C:\data\mrm.mzML   action=list
ms_chromatogram   source=C:\data\mrm.mzML   action=get   chromatogramId=SRM SIC 87,46
```

`mzMin`/`mzMax` 按你数据实际所在的区间给，插件对任何区间都没有预设。`ms_tic` 的 `mzMin`/`mzMax`
**只在 `sourceKind=spectra` 时参与计算**：`chromatogram` 取的是仪器自带的 TIC，那是一条已经算好的
曲线，没有按 m/z 窗口重新求和这回事。

**EIC 的几条口径**：

- **一次只算一个离子。** 多离子 = 多次调用；只要 `readMsLevel`/`rtMin`/`rtMax`/`stride` 一致，
  返回的 `rtAxisDigest` 就相同、各 CSV 的 `retentionTimeMin` 逐点相同，可以直接叠图或逐点比值；
  摘要不同就**别**做逐点运算（脚本应先比对摘要，而不是插值对齐——插值会造出没测过的点）。
- `ppm` 的默认值 10 **不适用于标称质量 / 单位分辨数据**（例如 GC-EI）：那里请给 `tolDa`（0.3–0.5）。
- 文件里有多于一种 ms level 时**必须**用 `readMsLevel` 指定一级，否则拒答（`MSLEVEL_AMBIGUOUS`，
  消息里列出各级的谱数与 RT 范围）。**没有"全部级数"这一档**：把 MS1 与 MS2 加进同一条曲线
  没有物理含义。
- 9 列里 `windowPeakCount` 与 `scanPeakCount` 是**两个不同的零**：前者为 0 且后者 > 0 是
  "测了，但窗口内没有峰"；后者为 0 是"这张谱没有数据点"。
- `combine` 决定一个扫描点里窗口框住多个峰时怎么算：`sum`（默认）相加，`max` 取最高峰。
- 每份 CSV 旁有 `<同名>.query.json`，记实际窗口、容差与级数来源、`rtAxisDigest` 及复算办法。
- 空曲线不是错误：报 `no_peaks_in_window`；多数扫描窗口为空且窗前最近峰远超容差时另报一条诊断，
  提醒"该换容差"而不是"没检出"。

**MRM/SRM 与"0 张谱"的文件**：每条 transition 就是一条色谱，谱图里只剩一个点，`spectrumList` 是空的、
`chromatogramList` 才是全部内容——这是**完整**的产物，不是坏文件。

| 你想做的 | 用哪个 |
|---|---|
| 看有哪些 transition（Q1 / Q3 / 碰撞能量） | `ms_chromatogram` 的 `action=list` |
| 取某条 transition 的曲线 | `ms_chromatogram` 的 `action=get` |
| 取 TIC | `ms_tic`（`sourceKind="chromatogram"`） |
| 逐张谱、EIC | 这两个在这类文件上会**明确拒答**（`NO_SPECTRA`），消息里指向 `ms_chromatogram` |

0 张谱只对"谱类读取"是拒答理由，`ms_probe` / `ms_tic` / `ms_chromatogram` 照常工作
（`ms_probe` 给 `spectrumCount=0`、`chromatogramCount=N` 与 `dataKind="chromatogram-only"`）。
**不同色谱的强度不是一个量**（检测器计数 / 泵压 / 流速），结果里的 `intensityUnit` 就是它，
不要跨色谱相加或比较。

Thermo `.raw` 上，`ms_probe` 在"厂商摘要里没有 MS1 谱**且**保留时间范围是 0–0"时会报
`acquisitionMode="SRM/MRM (no MS1 recorded)"` 并在 `warnings` 里指向色谱图路线。那是一条**推断**，
措辞留了余地；确实要谱图得显式传 `srmAsSpectra=true`，产物会大一个数量级以上。

不装插件也能用同一套逻辑：

```powershell
$env:PYTHONPATH = "$PWD\python"
& .\.venv\Scripts\python.exe -m ms_reader probe    C:\data\sample.d
& .\.venv\Scripts\python.exe -m ms_reader convert  C:\data\sample.d
& .\.venv\Scripts\python.exe -m ms_reader tic      C:\data\sample.d --source-kind spectra --top-n 5
& .\.venv\Scripts\python.exe -m ms_reader chromatogram C:\data\mrm.mzML --mode list
& .\.venv\Scripts\python.exe -m ms_reader spectrum C:\data\sample.d --rt 1.25 --mode apex --mz-min 100 --mz-max 1000
& .\.venv\Scripts\python.exe -m ms_reader scans    C:\data\sample.d --stride 10
& .\.venv\Scripts\python.exe -m ms_reader eic      C:\data\sample.d --mz 100.05 --ppm 10 --scan-ms-level 1 --label ion_a
```

CLI 的 `--help` 是参数的完整清单。`--no-csv` 可以不落盘（只回摘要），`--shallow` 让 `probe` 对 mzML
只做浅层概况，`--no-compare` 关掉 TIC 两来源的对照。

## 产物

```
<outputDir>/
├─ <上一级目录名>_<文件名>.mzML                # 转换产物
├─ <同名>.mzML.source.json                    # 来源指纹：路径、mtime、体积、格式、过滤器、校验结论
├─ <stem>.method.json                         # 仅安捷伦 .d：方法快照（ms_probe 的 method 块）
└─ <mzML 名不含扩展名>_<路径摘要>/             # 该 mzML 的派生 CSV
   ├─ tic_<来源>_<查询签名>.csv
   ├─ chromatograms_catalog.csv               # 色谱目录（一条色谱一行）
   ├─ chromatogram_<id>_<查询签名>.csv
   ├─ chromatogram_<id>_<查询签名>.query.json
   ├─ spectrum_rt<保留时间>min_<scanMode>_<查询签名>.csv
   ├─ scans_<查询签名>.csv
   ├─ eic_<曲线名>_<查询签名>.csv
   └─ eic_<曲线名>_<查询签名>.query.json
```

| 文件 | 列 |
|---|---|
| `peaks_*.csv` | `scanIndex,retentionTimeMin,msLevel,mz,intensity`（5 列，行序按扫描、不重排） |
| `eic_*.csv` | 9 列，前 5 列是常量 |
| `scans_*.csv` | 恒定 16 列；缺的字段是**空**，不是 0 |
| `chromatogram_*.csv` | `retentionTimeMin,intensity` |

文件名里的两个"签名"是身份：**派生目录名**由该 mzML 的路径决定，**CSV 的查询签名**覆盖所有决定
CSV 内容的参数。同一查询重复调用会**覆盖自己**（幂等），不同查询各自成文件。
`ms_peaks` 的概览另落一份 `peaks_overview_*.json` 快照（概览本身不写大表）。

**sidecar（`.mzML.source.json`）是"这份 mzML 属于谁"的身份凭据，不只是缓存优化：**

- 属于本次源数据、源 mtime 未变、**转换选项逐项一致**时直接复用，并采信其校验结论，不再重跑基准。
- 缺失、损坏或属于别的源数据时，**既不当作缓存、也不覆盖它**：改道到带路径哈希的新路径，并在
  `warnings` 里说明。**想让插件直接读一份现成的 mzML，把它作为 `source` 传进来即可**，不必放到缓存路径上。
- 改了转换参数不会"像是没生效"：选项不一致就重新转换，并在 `warnings` 里写明差异。
- **转换期间写的是临时名 `<name>.partial.mzML`，全部校验通过之后才原子改名**——所以"最终名存在"
  等价于"这是一份校验通过的产物"。
- msconvert 自己打印的 warning 原样进 `warnings` 并记进 sidecar，下次复用时回放；这类警告不改变
  退出码、也不阻止写文件，所以"退出码 0 + 文件存在"看不出问题，`warnings` 才是那个信号。

**两个会丢东西的取舍：**

- **换转换选项重转会覆盖同名 mzML，并连带覆盖同名的派生 CSV**（CSV 名字只带查询签名，不带转换
  选项），而两次的峰数可以差两个数量级。要同时留两份，就给第二次换一个 `outputDir`。
- **完整峰表永远只落盘，不内联**：峰数不超过 `maxInlinePeaks`（默认 200）时才整表内联，超过就只回
  `topN` 个并给出 `omittedPeaks`。工具返回值有 7000 字符的渲染上限：先改用紧凑 JSON，仍超就
  **整键丢弃**并明说省了哪些键——模型拿到的永远是合法 JSON。

落盘 CSV 的数值格式按列定：`mz` 用定点小数（默认 5 位），`intensity` 与 TIC 用有效数字（它们跨
数个数量级，定点会把小的非零强度写成 0），`retentionTimeMin` 保留 6 位小数。对话里内联的峰是
**有界的视图**，要用于计算请以 `csvPath` 为准。

## 已知限制

- **插件通过自身子进程写文件，不经过 `dsh` 的文件沙箱**。worker 是普通子进程，写哪里由 Python
  决定，所以 `outputDir` 的语义（而不是沙箱策略）才是控制点。
- **不做同位素识别，也不做定量**：`ms_peaks` 的 CSV 没有峰面积、没有基线、未归一化、未扣空白，
  它只回答"有哪些峰"。
- **`ms_peaks` 的概览不扣背景**：按"≥90% 扫描出现"取到的持久离子只**列出来**，不参与扣除。
  持续性 ≠ 背景——按"持续出现"扣背景会把真信号删掉。
- **只有 `ms_peaks` 检查逐谱 centroid/profile 声明**：其他读取工具仍按文件里写出的点读取。
  `ms_peaks` 默认拒答逐谱声明为 profile（或 mixed）的文件；`allowProfile=true` 时照读，但返回与
  sidecar 都标 `rowsAreProfilePoints=true`（那些行是采样点，不是质心峰）。
- **`ms_peaks` 的"每扫描峰数顶格"是检测，不是归因**：众数峰数占比极高时给一条 warning；原因是
  厂商导出上限、msconvert 截断还是别的，要自己查，工具不替你下结论。
- **`ms_peaks` 的概览与导出是两次调用**：概览只回摘要，要数据必须再给 `action=export` 与选区。
  多级文件省略 `readMsLevel` 时概览只回级数清单，导出直接拒答——不猜级数。
- **`ms_peaks` 的 5 列不带母离子/电荷/碰撞能**：MS2 的碎片不能直接从这张表归属母离子；要归属请按
  `scanIndex` 连接 `ms_scans` 的 `precursorMz` / `precursorCharge` / `collisionEnergy`。
- **`ms_scans` 的 `stride` 在 MRM 数据上不是均匀降采样**：方法是按 transition 轮转调度的，成片漏掉
  与否取决于 stride 与周期是否互质。做 per-transition 定量时用 `stride=1`；要降采样请先按
  `transitionId` 分组、再在每组内各自抽样。
- **`ms_eic` 不按碰撞能量过滤，也不给峰面积**：CE 梯度的数据里，同一级数的多张谱仍混在一条曲线上
  （要按 CE 分开，用 `ms_scans` 的 `collisionEnergy` 列事后过滤）。容差是调用方的判断：插件不会
  "按仪器自动选默认"。
- **级数标注缺失会被记成 MS1**：没有 `MS:1000511` 的谱在建立索引时按 MS1 处理，条数写进 `warnings`；
  `ms_eic` 另外回 `scanLevelVerified: false` 与一条诊断——曲线照出，但"级数是缺省来的"写在明面上。
- **`ms_plot` 只画已经算好的数组**：不做峰面积、不做基线、不平滑、不做峰检测；图片也**不会**被任何
  后续工具读回来当数据。样式自由度被刻意收窄（`preset` 三档 + 白名单 `style`，**未知键直接报错**），
  白名单之外的画法请自己读 CSV 画。依赖 `matplotlib`：没装时只有这一个工具报
  `PLOT_BACKEND_MISSING`。中文标签需要系统里有 CJK 字体，否则显示为方框——sidecar 里的
  `figure.fontFile` 记录实际命中的字体。**PNG 字节不保证跨版本一致**，"同一份数据得到同一张图"
  由 `<图>.plot.json` 兑现，没有 sidecar 的图无法复核。
- **`ms_chromatogram` 只报文件里有的东西**：没有 `id="TIC"` 的色谱时不会拿各条 SIC 求和冒充 TIC，
  缺 Q1/Q3 就留空。它的一次调用要遍历整个文件一次（pymzML 的迭代把谱与色谱混在一起），
  所以只在你调用时才付这份代价。
- **`ms_eic` 的空曲线不是错误**，窗口内一个峰都没有时报 `no_peaks_in_window`；`stride > 1`、
  点数过少、窗口内框住多个峰也各有诊断。
- **不读厂商原始数据的二进制**：安捷伦 `.d` 的元数据取自旁挂 XML，`.raw` 一律交给 ProteoWizard；
  格式识别只读文件头，不做部分解析——部分解析会产出一份并非仪器测量的结果，而下游无从分辨。
- **没有 msaccess 的机器上，`.d` 的电离方式与分析器仍然读不到**：旁挂 XML 里没有这两项，此时只给
  一个标注为推断的 `analyzerHint`；`.d` 的其余元数据不受影响。
- **mzML 的机型识别要用本地 pymzML 的 obo 缓存**：缓存里没有该版本时插件**不会联网下载**，只退回
  按名称匹配。机型没读出来时会说明是"文件没写这个元素"还是"元素在但读不出"。
- **安捷伦 `.d` 的 `runDurationS` 只在 `Contents.xml` v4 及以后存在**：v3 文件里该键**不出现**并附一条
  warning；**不会**拿 `rtEndMin - rtStartMin` 顶替——那是扫描覆盖范围，不是采集时长。
- **只归档 mzML 会丢方法**：LC 方法（梯度、柱温、进样）只在厂商 `.d` 里，`ms_convert` 会写
  `<stem>.method.json`；没有方法快照时，报告里要明说这一项缺失。
- **路径默认脱敏**：`sample` / `sourceFiles` 里的绝对路径换成本文件名占位（`<redacted:method.m>`）。
  **工作流路径不脱**（`source` / `path` / `outputDir` / `cachedMzml.path`），否则下一步没法接；
  要原文就传 `redactPaths=false`——只在你自己的机器上排查时用，别把原文贴进论文。
- **`mzRange` 是扫描窗口的并集，不是峰的范围**：它不抽样（多时间段的数据不会漏掉后一段）；
  文件没写窗口、或某一档写成 `0–0` 时该键**不出现**（`0–0` 是"这里没有窗口"，不是"窗口是 0"）。
- **失败转换留下的残留物不会被自动删除**：插件只**报告**不**修复**——那份文件不是它写的（没有
  sidecar），删掉等于对别人的文件动手。能保证的是它自己不再生产这种残留物，并改道绕开 + 一条
  warning 点名它。要清掉就手工删 `outputDir` 里那份没有 `.source.json` 的 `.mzML`。
- **`keepMsLevels` 请求了厂商基准里没有的级数时**（例如全 MS1 数据传 `keepMsLevels=2`），产物是
  没有任何谱的空 mzML，这种情况会单独报出来，而不是当成校验通过。
- **sidecar 被删除后不会"尽力复用"**：插件无法确认目标路径上的 mzML 属于谁，于是重新转换。
- **`acquisition` 的展开程度由 `metadataDepth` 决定**：`summary`（默认）只给常用字段与设备/样品
  字段的计数，要设备清单与全部样品字段请传 `full`；两者都有上限，被截断时给出 `*Omitted` 计数。

## 参与开发


## 许可与合规

本仓库代码以 MIT 许可发布（见 [LICENSE](LICENSE)）。**该许可只覆盖本仓库代码**，不覆盖下列
第三方产品——它们是各自权利人授权许可的产品，本仓库**不包含也不分发**，须由使用者自行取得并授权：

- **ProteoWizard**（`msconvert` / `msaccess`，含它随附的厂商读取器组件）；
- **厂商采集软件**（如 Agilent MassHunter、Thermo Xcalibur）；
- **任何仪器数据**，包括用上述软件转换所得的 mzML。

本插件只是驱动你自己安装的 ProteoWizard 并读取你自己的数据：**它不分发它所驱动的那个安装**。

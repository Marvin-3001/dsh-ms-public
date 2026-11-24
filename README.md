# dsh-ms

厂商质谱原始数据到 mzML 的转换、TIC 提取、按保留时间读取质谱、按离子提取色谱（EIC）、
读取 mzML 的 `chromatogramList`（MRM/SRM 与 SIM 的 transition 就在那里）、
全部扫描 × 全部峰的时间切片概览与选区落盘，以及把 TIC / 谱图画成图片，作为九个工具提供给
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)。

当前支持 **安捷伦 MassHunter `.d`** 与 **Thermo `.raw`**；输入格式按**内容**识别，
不靠扩展名（Thermo 与 Waters 都用 `.raw`，而 Agilent 与 Bruker 都用 `.d`）。

核心约定：**大数组一律落盘 CSV，只把摘要和文件路径回传给模型。** 一张质谱可能有数千个峰，
序列化成 JSON 就是几十 KB，而前 20 个峰不到 400 B，所以完整峰表、TIC 曲线、扫描表与 EIC 曲线都写文件，
模型只看到点数、范围、apex 和 CSV 路径。

本仓库**不发布到 npm**，只以 git 仓库的形式分发：把仓库目录链接进 DSH profile 即可（见"安装"）。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `ms_probe` | 不转换就读元数据，**所有输入都返回同一个 `acquisition` 块**（机型、序列号、电离、分析器、检测器、软件、样品、采集时间、文件自报的 `fileContent`（centroid/profile、`msLevelsDeclared`）、`provenance`）。安捷伦 `.d`：扫描数、RT 起止、时长、采集状态，外加 `Devices.xml` 的设备清单（序列号/固件/驱动，LC-MS 数据里还带 LC 模块）与 `sequence.xml` 的进样信息（`sequenceStatus` 显式给出 `absent`/`empty`/`parsed`/`unparsable`；进样体积与样品类型归一化成 `injectionVolumeUl`/`sampleType`，没有 `sequence.xml` 时退回 `sample_info.xml`），**外加 `method` 块**（LC 泵/柱温/进样器、方法报告里的 MS 参数与方法身份、MS1 扫描范围与扫描速率，见「已知限制」）；电离/分析器由 `msaccess metadata` 补上。Thermo `.raw`：`msaccess run_summary` 的机型/序列号/采集时间/MS1 谱数/RT 范围/点数分位，加 `msaccess metadata` 的电离、分析器、样品名、软件、文件内容；**没有 MS1 谱且时间轴为 0–0 时报 `acquisitionMode`（SRM/MRM，无 MS1 记录）并指向色谱图路线**。mzML：**文件头元数据**（机型/序列号/电离/分析器/软件/样品/时间戳/源文件/数据加工）+ 谱图数、**色谱图数**、峰数统计、**`mzRange`（扫描窗口并集）**与 apex，`dataKind` 区分 `spectra` / `chromatogram-only` / `empty`。`metadataDepth=summary`（默认）只给常用字段与设备/源文件/样品字段的**计数**，`full` 才展开（仍有上限并报 `*Omitted`）；`levels=true` 另给 `spectrumCounts`（Thermo 要数秒，默认关）。对 `.d` / `.raw` 还会回报 `conversion` 块：这台机器能不能转换、用的是哪一份 msconvert、不能转时为什么。**建议第一步调用**：它给出的厂商侧谱数是后面转换核对结果的参照。样品/方法路径默认脱敏成 `<redacted:文件名>`（`redactPaths=false` 可关，见「已知限制」） |
| `ms_convert` | 需要本机装有 msconvert。调用它把厂商原始数据转成带索引的 mzML，并用**厂商侧**的谱图数核对结果；同时数出产物里**谱与色谱图各多少**（`verification.product`）：0/0 报错，只有色谱图的产物按"0 谱 + N 色谱图"如实回报。已有 mzML 仅在**转换选项逐项一致**时复用，不一致会重转并在 `warnings` 里说明。对安捷伦 `.d` 还会在 mzML 旁边落一份 **`<stem>.method.json`**（内容就是 `ms_probe` 的 `method` 块）并在结果里给 `methodJsonPath`——mzML 不携带 LC 方法，只归档 mzML 会把梯度/柱温丢掉 |
| `ms_tic` | 提取 TIC 曲线并落盘 CSV，返回点数、RT 范围、apex 与最强点 |
| `ms_chromatogram` | 读 mzML 的 `chromatogramList`：`list` 列出每条色谱的 `type` / `Q1` / `Q3` / 碰撞能量 / 点数 / RT 范围 / apex，`get` 取其中一条的完整曲线落盘 CSV + sidecar。**MRM/SRM 与 SIM 的 transition 只在这里**——那种数据的"谱"只有一个点，`ms_spectrum` / `ms_eic` 读不出东西 |
| `ms_spectrum` | 读取指定保留时间的质谱：`nearest` / `apex` / `window` 三种选点方式，完整峰表落盘 CSV；文件记了母离子就一并回报。`readMsLevel` 只读指定级数——省略时不限级，但 `window` 若跨级会拒答（`MSLEVEL_MIXED_WINDOW`） |
| `ms_scans` | 枚举每个保留时间点的 ms level、峰数、逐谱 TIC、**逐谱母离子信息**、**扫描条件**（filter string / 注入时间 / 分辨率 / 扫描窗口）与**单点 MS2 的 transition 身份**（`basePeakMz` / `transitionId`），完整表格落盘 CSV |
| `ms_peaks` | 全部扫描 × 全部峰的**概览**与**选区导出**。默认 `action=overview` 只读：一遍流式遍历后给一屏时间切片（每段峰数、TIC apex/mean、最强峰及其跨扫描出现次数），附**持久离子列表（只报告、不扣除）**与**逐谱 centroid/profile 判定**，并落一份约 30 KB 的 `peaks_overview_*.json` 快照；概览不写大文件。`action=export` 按 `rtMin`/`rtMax`、`mzMin`/`mzMax`、`minIntensity`/`minRelativePercent` 或 `targetsMz` 把选中的峰流式写成固定 5 列 CSV（`scanIndex,retentionTimeMin,msLevel,mz,intensity`；行序按扫描、不重排），可选 gzip 与按扫描边界分卷，`coverage.peaksTotal` 在跳过扫描时为 `null`。多级文件省略 `readMsLevel` 时概览只给级数清单、导出拒答；逐谱声明 profile 的文件默认拒答（`allowProfile=true` 放行并标 `rowsAreProfilePoints`） |
| `ms_eic` | 提取**一个**离子的 EIC：一个 m/z 窗口沿保留时间的曲线，落盘 9 列自描述 CSV + 查询 sidecar。容差用 `ppm`（默认 10）或 `tolDa`；`readMsLevel` 指定只看哪一级的谱；空曲线会带上"窗前最近峰有多远"的诊断 |
| `ms_plot` | 把**已经算好的** TIC 或一张质谱画成图片（`png` 默认，可选 `svg`/`pdf`），落盘 `<图>.plot.json` sidecar。谱图可用 `readMsLevel` 指定级数。数值取自 `ms_tic` / `ms_spectrum` 调的同一批函数，**不重算**；呈现由 `preset`（`default`/`compact`/`publication`）+ 白名单 `style` 决定，未知键**报错**而不是忽略；退化输入（0 点、全零强度）报错，不产空白图。需要装 `matplotlib`，没装时**只有这一个工具不可用** |

`ms_peaks` 的切片峰数、TIC 与 top 峰都按**同一组过滤后的峰**计算（top 的强度是
**切片内该 m/z 簇的强度和**，不是单谱峰高）；`peaks.read` 是过滤前的解码总数，
两者不等就说明 `minIntensity` / `minRelativePercent` 起了作用。

转换完整性的判据一律来自厂商自己，而不是我们转出来的 mzML：安捷伦读 `AcqData/MSTS.xml` 的
`NumOfScans`；其他厂商用 ProteoWizard 自带的 `msaccess -x spectrum_table` 逐谱清单。
谱图数偏少会直接报错，不会静默通过。

**"产物是空的"本身也是一个判定**，不是一种"没核对"的状态。转换完成后会同时数两类条目
（谱与色谱图），写进 `verification.product`：

| 谱数 | 色谱图数 | 结果 |
|---|---|---|
| 0 | 0 | **报错** `NO_DATA_PRODUCED`：这次转换没有产出任何谱或色谱图 |
| 0 | >0 | **成功**——MRM/SRM 与 SIM 的产物本来就只有色谱图；标题写 `0 spectra, N chromatograms`，`warnings` 里指向 `ms_chromatogram` |
| 0 | 读不出来 | 成功 + 一条"判断不了"的 warning：不拿未知当 0 |
| >0 / 读不出来 | 任意 | 走上面的完整性校验（含"无法核对"那一支） |

如果本次请求**明确要了谱**（`srmAsSpectra` / `simAsSpectra` / `keepMsLevels`）而产物里 0 张谱，
报 `SPECTRA_REQUESTED_BUT_NONE` 并点名那个参数——本来只有色谱的数据不要开这些开关。
**若厂商侧的逐级基准里根本没有你请求保留的级数**（例如一份只有 MS1 的 `.raw` 传
`keepMsLevels=2`），报错文案会**点名基准**（`msLevel=2` 与厂商侧的逐级基准），而不是只说"开关与
采集类型不符"——真实转换总会带一条 TIC 色谱图，所以这条才是 `keepMsLevels` 在真数据上的常见落点。
**复用已有 mzML 时也要过这一关**：缓存里如果是 0 谱 0 色谱图，它不会被安静复用。

**逐谱元数据（母离子）。** 文件里记了母离子的谱（通常是 MS2），`ms_spectrum` 会多出一个
`precursor` 对象，`ms_scans` 的每条记录与 `scans_*.csv` 也带上它：`mz`、`intensity`（母离子
强度）、`charge`、`collisionEnergy`、`polarity`，另有 `isolationWindow`（`targetMz` 与上下偏移，
文件没记就不出现）与 `selectedIonCount`（一个窗口选了多个离子时，例如 DIA）。四条口径：

- **缺的字段不出现，不是 0。** `scans_*.csv` 里对应的单元格为**空**——空表示"该谱没有这项信息"
  （MS1 / EI 本来就没有母离子），与"强度是 0"是两件事。
- `scans_*.csv` **恒定 16 列**，不会因为某份数据全是 MS1 就退回 5 列。后 4 列是**扫描条件**
  （`filterString` / `ionInjectionTime` / `resolvingPower` / `scanWindow`），文件没记录就是空单元格。
  `scanWindow` 写成 `lower-upper`（例如 `50-600`），缺一端就只写一端。
- `window` 模式把多张谱合并成一张时，只有各谱的母离子信息**完全一致**才给出；不一致就不给、
  并在 `warnings` 里说明。挑一个来代表合并谱，会让人以为那是测出来的那一个。
- **最后两列是单点 MS2 的 transition 身份**：`basePeakMz` 是该记录**所选峰集**里最强峰的 m/z
  （与同行的 `peakCount`/`tic` 同一视图；空谱留空，不是 0）；`transitionId`（形如 `136>94@12`）
  只在"未过滤峰数 = 1、该峰通过 m/z 过滤、MS2、且 Q1 与碰撞能量都记录在文件里"时才出现，其余留空。
  它是从峰表推出的**形状**、不是方法表里的 transition；`:g` 只保留 6 位有效数字，
  所以**去重与连接请用 `(precursorMz, basePeakMz, collisionEnergy)` 三列数值**，别用这个标签。
  `ms_scans` 的摘要另给 `transitionCount`（去重后的条数），但它**只在 `stride=1` 时出现**：
  按轮转调度的 transition 上，`stride=2` 不一定覆盖全部 transition，而
  换别的 stride 也可能仍覆盖全部——成片漏掉与否取决于 stride 与轮转周期是否互质
  （覆盖情况取决于 stride 与轮转周期的最大公约数）。所以"换个 stride 还是
  同样的条数"不能当成"抽样无害"的证据。

## MRM/SRM 与"0 张谱"的文件

MRM/SRM（以及只写成色谱的 SIM）数据里，**每条 transition 就是一条色谱**，谱图里只剩一个点。
所以那份 mzML 的 `spectrumList` 是空的，`chromatogramList` 才是全部内容——这是**完整**的产物，
不是坏文件。

| 你想做的 | 用哪个 |
|---|---|
| 看有哪些 transition（Q1 / Q3 / 碰撞能量） | `ms_chromatogram` 的 `action="list"`（完整目录落 `chromatograms_catalog.csv`） |
| 取某条 transition 的曲线 | `ms_chromatogram` 的 `action="get"`（`chromatogramId` 精确匹配，或 `chromatogramIndex`） |
| 取 TIC | `ms_tic`（`sourceKind="chromatogram"`） |
| 逐张谱、EIC | 这两个在这类文件上会**明确拒答**（`NO_SPECTRA`），消息里指向 `ms_chromatogram` |

三条口径：

- **0 张谱只对"谱类读取"是拒答理由。** `ms_probe` / `ms_tic` / `ms_chromatogram` 照常工作；
  `ms_probe` 会给出 `spectrumCount=0`、`chromatogramCount=N` 与 `dataKind="chromatogram-only"`。
- **`chromatogramCount` 是数出来的，不是猜的。** `ms_probe` 与 `ms_chromatogram` 都会数（前者数一次
  文件字节：耗时随文件大小增长）；只有 CLI 的 `--shallow` 不数，此时它是
  `null`（= 没数），**不是 0**。判据以文件里 `chromatogramList` 的 `count` 属性为准，没有该属性
  才退回数开标签。
- **不同色谱的强度不是一个量。** 每条色谱的强度数组自带单位：MS 数据是
  `number of detector counts`，泵压是 `pascal`，流速是 `microliters per minute`。结果里的
  `intensityUnit` 就是它，**不要跨色谱相加或比较强度**。

`list` 默认只内联 20 条（工具的渲染有约 7000 字符上限），完整表总在 CSV 里；
`entriesOmitted` 说明有多少条只出现在 CSV 中。

**转换之前就该知道是这类数据。** Thermo `.raw` 上，`ms_probe` 在"厂商摘要里没有 MS1 谱
（`ms1Count` 为 `null` 或 0）**且**保留时间范围是 0–0"时报
`acquisitionMode="SRM/MRM (no MS1 recorded)"`，并在 `warnings` 里说明：优先走色谱图路线
（`ms_chromatogram` 取曲线、`ms_tic` 取 TIC）；确实要谱图得显式传 `srmAsSpectra=true`，
产物会大一个数量级以上。

那是一条**推断**，不是厂商字段，所以措辞与取值都留了余地：`ms1Count=null` 也可能只是
这一版 `msaccess` 没填这个字段（`null` 是"字段为空"，不是 0），文案里因此带一句"也可能只是
这份数据没有记录 MS1"。反过来说，正常的全扫描不会被这条判据命中——
这类全扫描数据仍然只报 MS1 数，不出现 `acquisitionMode`。
**默认值不受影响**：`srmAsSpectra` 保持 `false`，默认转换仍是那份只有色谱图的产物。

## 准备清单

| # | 需要什么 | 谁提供 / 用途 |
|---|---|---|
| 1 | **Node.js 22.19+ 或 24+** | 插件本体；`package.json` 的 `engines` |
| 2 | **Python 3.11 + pymzML** | 读 mzML。装在插件自身的 `.venv` 里，见"安装 → 2. 准备 Python 环境" |
| 3 | **ProteoWizard：`msconvert`** | 你自己安装。**只有转换厂商原始数据需要**；读取已有 mzML 不需要 |
| 4 | **ProteoWizard：`msaccess`** | 与 `msconvert` 同目录分发，用于取厂商侧谱图基准。取不到基准时转换仍会进行，但会明确报告"未校验" |
| 5 | **DeepSeek Harness**（`dsh`）| 你的环境 |

**`msconvert`由用户自己安装**：官方下载页
<https://proteowizard.sourceforge.io/download.html>。


## 没有 msconvert 时

msconvert 是**唯一**的转换路径：本插件不做离线解码，也不自己合成 mzML。没有它时：

| 输入 | 还能做什么 | 做不了什么 |
|---|---|---|
| 安捷伦 `.d` | `ms_probe` 读元数据（扫描数、RT 范围、采集状态、设备清单与序列号、样品与进样信息；电离/分析器只有 `Devices.xml` 的类别提示） | 任何"峰"：`ms_convert`、`ms_spectrum`、`ms_tic`、`ms_eic`、`ms_scans`、`ms_chromatogram` |
| Thermo `.raw` | **无**——它的 `ms_probe` 元数据也来自 `msaccess`，与 msconvert 同一个安装包 | 同上 |
| 已有 `.mzML` | 全部读取类工具 | 不需要转换，因此也不需要 msconvert |

`ms_probe` 对 `.d` / `.raw` 的返回里带一个 `conversion` 块，直接说明这台机器能不能转、
用的是哪一份 msconvert、不能转时是为什么——不必等到调 `ms_spectrum` 才发现缺工具。
第一次调用任一工具时，日志里也会出现一行说明（只在拿不到 msconvert 时出现）。

**它从哪里找 msconvert**，按顺序：

1. 你显式给的 `msconvertPath`（工具参数或插件配置）；
2. 环境变量 `MSCONVERT_PATH`；
3. `PATH`；
4. 标准安装目录：Windows 上是 `%LOCALAPPDATA%\Apps`、`Program Files`、
   `Program Files (x86)` 下的 `ProteoWizard*`。

第 1、2 项是**声明**：给了却不存在会直接报错，**不会**改用机器上别的 msconvert——否则
一个版本 pin 会被悄悄换掉。找不到时的报错会列出查过哪些位置，并说明怎么指路。

**装好了却仍找不到**（例如装在 `D:\Tools\ProteoWizard`）时，用 `msconvertPath` 指过去：

```yaml
- id: ms
  config:
    msconvertPath: D:\Tools\ProteoWizard\msconvert.exe
```

`msconvert` 与 `msaccess` 由你自己安装，本插件不打包、不下载它们。


## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <本仓库目录>
```

或手工在 `~/.dsh/profiles/<profile>/package.json` 里加依赖
`"dsh-ms": "link:<本仓库目录>"`，并把 `dsh-ms` 追加进 `dsh.profile.bundles`。

**新增 bundle 需要重启 `dsh web` 才会生效。**

### 2. 准备 Python 环境

插件默认使用**自身目录下的 `.venv`**，不需要往系统解释器里装任何东西。
`requirements.txt` 钉住 `pymzml` 及其传递依赖 `numpy`、`regex` 的精确版本：

```powershell
# Windows
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

```bash
# macOS / Linux
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

## 配置

配置来自本包的 `cordis.patch.yml`。也可以在 profile 的 `cordis.patch.yml` 里用
`- id: ms` 覆盖：

```yaml
- id: ms
  config:
    pythonPath: <本仓库目录>/.venv/Scripts/python.exe
    outputDir: <某个在仓库之外的目录>/output/dsh-ms
```

**注意：profile 里的 patch 会整块替换该行的 `config`，所以要把仍然需要的键都写全。**

| 键 | 默认 | 说明 |
|---|---|---|
| `pythonPath` | 自动探测 `<plugin>/.venv` | 必须装有 pymzML；**显式给出且路径不存在时装配阶段直接报错**。探测不到时退回 PATH 上的 `python`（非 Windows 为 `python3`），并记一条日志 |
| `outputDir` | 调用方会话工作区的 `output/dsh-ms` | 见下 |
| `msconvertPath` | 空 | 显式指定 msconvert；留空则依次查 `MSCONVERT_PATH`、`PATH`、ProteoWizard 安装目录（`%LOCALAPPDATA%\Apps`、`Program Files`、`Program Files (x86)`） |
| `graceMs` | `5000` | 终止 Python worker 进程树的宽限期 |
| `requestTimeoutMs` | `2400000` | 单次请求上限，刻意大于 msconvert 自身的 1800 s 超时 |

`outputDir` 的取值优先级，共**四档**：

```
工具调用传入的参数  >  profile 里固定的值  >  <会话工作区>/output/dsh-ms  >  worker 工作目录下的 output/dsh-ms
```

**产物布局。** 一个工作区里所有插件共用一个总根 `<会话工作区>/output/`，本插件在它下面占
`output/dsh-ms`。传进来的 `outputDir`（无论来自参数、profile 还是会话工作区）**就是本插件的
产物根**：插件不会再往下加一层自己的名字。传相对路径时按会话工作区解析。
每个工具也都能接收 `outputDir` 参数临时改写。

`msconvert` 相关的参数（`peakPicking`、`msLevel`、`keepMsLevels`、
`thresholdMode`/`thresholdValue`/`thresholdOrientation`、`simAsSpectra`、`srmAsSpectra`、
`timeoutS`）是逐次调用的工具参数，不在这里配置。**它们出现在每一个可能触发转换的工具上**
（`ms_probe` 只有 `msconvertPath` 与它自己的 `metadataDepth`/`levels`/`deep`/`timeoutS`），
因为任何一次读取都可能因为需要转换而用到它们。

要点（每个参数的完整说明见工具 schema）：

* `msLevel` 用 msconvert 的 int_set 语法，默认 `1-`。它决定**哪些级数被做峰检测（质心化）**，
  **不决定哪些谱被写出**——未被覆盖的级数会以**未质心化（profile）**的形式留在 mzML 里，
  于是谱数一张不少，而每谱的"峰"变成密集的采样点、体积可能涨一个数量级。
* `keepMsLevels` 才是"**只保留**这些级数的谱"（msconvert 的谱表过滤器）：传 `2` 就真的丢掉 MS1。
  它会让谱图数变少，因此完整性校验改按级数比对：厂商侧给了逐级基准（目前只有 Thermo 的
  `msaccess spectrum_table` 提供）就按你请求的级数比对，给不出时**降级为一条写明原因的警告**，
  既不会误报成"转换被截断"，也不会说成"已核对通过"。**要"只做 MS2"就用它，别用 `msLevel=2`。**
* `peakPicking` 取 `vendor`（厂商 DLL 质心化，默认）、`cwt`（ProteoWizard 自己的小波算法），
  也接受 msconvert 的布尔式写法 `true`。msconvert 要求 `vendor` 必须是过滤器链的第一项，
  插件已经固定这个顺序。**`none` 表示不质心化**：整条 `peakPicking` 过滤器都不加，
  mzML 里保留 profile 原始点。代价要认：逐谱"峰"变成密集采样点（峰数与文件体积都会明显增大，与 `ms_convert`
  自己报的 `sizeMb` 同口径），派生 CSV 同步变大，
  而库检索与候选判定期望质心峰。用 `none` 时**不要**同时给 `msLevel`——它只决定哪些级数
  被质心化，那时没有任何作用，插件会直接报错而不是悄悄忽略。
* `thresholdMode` 与 `thresholdValue` 必须**成对**给出，否则当场报错；`thresholdOrientation`
  默认 `most-intense`，插件**总是显式发送**它。
* `simAsSpectra` / `srmAsSpectra` **只对 Thermo 有意义**：SIM 与 SRM/PRM 在 `.raw` 里是以
  **色谱**形式存放的，不开这两个开关，转出来的 mzML 里**根本没有这些谱**（默认都是 false）。

## 支持哪些输入

| 输入 | 支持 | 识别依据 |
|---|---|---|
| 安捷伦 MassHunter `.d`（目录） | ✅ 转换 + 读取 | 目录内有 `AcqData/` |
| Thermo `.raw`（单文件） | ✅ 转换 + 读取 | 文件头 `0x01A1` + UTF-16LE `Finnigan` |
| mzML / mzML.gz | ✅ 直接读取 | 扩展名是 `.mzML`/`.mzML.gz`，**或**文件头是 XML / gzip 魔数（不要求扩展名） |
| Bruker Compass `.d`、Sciex `.wiff`、Waters MassLynx `.raw`（目录） | ❌ 暂不支持 | 能认出是哪一家，并在报错里说明 |

暂不支持的格式会报 `UNSUPPORTED_INPUT`，消息里带上"识别成了什么、依据是什么、当前支持什么"。

## 使用

工具调用（节选，`source` 可以是厂商原始数据或已有 `.mzML`）：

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

# 比较多个离子：每个离子调用一次，过滤参数保持一致，rtAxisDigest 相同即可逐点比较
ms_eic       source=C:\data\sample.d   mz=100.05   ppm=10   readMsLevel=1   label=ion_a
ms_eic       source=C:\data\sample.d   mz=101.07   ppm=10   readMsLevel=1   label=ion_b

# MRM/SRM：transition 在 chromatogramList 里，不在谱图里
ms_chromatogram   source=C:\data\mrm.mzML   action=list
ms_chromatogram   source=C:\data\mrm.mzML   action=get   chromatogramId=SRM SIC 87,46
```

`mzMin`/`mzMax` 按你数据实际所在的区间给，插件对任何区间都没有预设。

`ms_tic` 的 `mzMin`/`mzMax` **只在 `sourceKind=spectra` 时参与计算**：
`sourceKind=chromatogram` 取的是仪器自带的 TIC，那是一条已经算好的曲线，没有按 m/z 窗口
重新求和这回事。要按 m/z 窗口统计就用 `sourceKind=spectra`。

**`ms_eic` 一次只算一个离子。** 多离子 = 多次调用；只要 `readMsLevel`/`rtMin`/`rtMax`/`stride`
一致，返回的 `rtAxisDigest` 就相同、各 CSV 的 `retentionTimeMin` 逐点相同，可以直接叠图或逐点
比值；摘要不同就**别**做逐点运算（脚本应先比对摘要，而不是插值对齐——插值会造出没测过的点）。

- `ppm` 的默认值 10 **不适用于标称质量 / 单位分辨数据**（例如 GC-EI）：那里的峰间距远大于
  10 ppm 对应的窗口宽度，结果是框不住任何峰。这类数据请给 `tolDa`（例如 0.3–0.5）。
- 文件里有多于一种 ms level 时**必须**用 `readMsLevel` 指定一级，否则拒答（`MSLEVEL_AMBIGUOUS`，
  消息里列出各级的谱数与 RT 范围）。**没有"全部级数"这一档**：把 MS1 与 MS2 加进同一条曲线
  没有物理含义（MS1 里的 m/z 是母离子，MS2 里同一个 m/z 是碎片）。
- CSV 固定 9 列，其中 `windowPeakCount` 与 `scanPeakCount` 是**两个不同的零**：
  `scanPeakCount = 0` 是"这张谱没有数据点（未测）"，`windowPeakCount = 0` 且 `scanPeakCount > 0`
  是"测了，但窗口内没有峰"。
- 落盘同时写 `<同名>.query.json` 查询快照（实际窗口、容差来源、级数来源、`rtAxisDigest` 与它的
  复算办法）：一份 `eic_*.csv` 因此能自证它对应哪个离子、哪个窗口。
- `combine` 决定一个扫描点里窗口框住多个峰时怎么算：`sum`（默认，经典 EIC 定义）把它们相加，
  `max` 取最高峰。宽窗口下两者是两条不同的曲线，各跑一次可以自查是不是框进了外来峰。

不装插件也能用同一套逻辑：

```powershell
$env:PYTHONPATH = "$PWD\python"
& .\.venv\Scripts\python.exe -m ms_reader probe    C:\data\sample.d
& .\.venv\Scripts\python.exe -m ms_reader convert  C:\data\sample.d
& .\.venv\Scripts\python.exe -m ms_reader tic      C:\data\sample.d --source-kind spectra --top-n 5
& .\.venv\Scripts\python.exe -m ms_reader chromatogram C:\data\mrm.mzML --mode list
& .\.venv\Scripts\python.exe -m ms_reader chromatogram C:\data\mrm.mzML --mode get --id "SRM SIC 87,46"
& .\.venv\Scripts\python.exe -m ms_reader spectrum C:\data\sample.d --rt 1.25 --mode apex --mz-min 100 --mz-max 1000
& .\.venv\Scripts\python.exe -m ms_reader scans    C:\data\sample.d --stride 10
& .\.venv\Scripts\python.exe -m ms_reader eic      C:\data\sample.d --mz 100.05 --ppm 10 --scan-ms-level 1 --label ion_a

& .\.venv\Scripts\python.exe -m ms_reader convert  D:\thermo\sample.raw --sim-as-spectra --srm-as-spectra
& .\.venv\Scripts\python.exe -m ms_reader convert  C:\data\sample.d --keep-ms-levels 2
```

CLI 的 `--help` 是参数的完整清单。`--no-csv` 可以不落盘（只回摘要），`--shallow` 让
`probe` 对 mzML 只做浅层概况，`--no-compare` 关掉 TIC 两来源的对照。

## 输出目录

```
<会话工作区>/output/
└─ dsh-ms/
   ├─ <上一级目录名>_<文件名>.mzML                # 转换产物
   ├─ <同名>.mzML.source.json                    # 来源指纹：路径、mtime、体积、格式、过滤器、校验结论
   └─ <mzML 文件名不含扩展名>_<路径摘要>/          # 该 mzML 的派生 CSV
      ├─ tic_<来源>_<查询签名>.csv
      ├─ chromatograms_catalog.csv                     # 色谱目录（一条色谱一行，列序固定）
      ├─ chromatogram_<id>_<查询签名>.csv               # 一条色谱的曲线（时间×强度两列）
      ├─ chromatogram_<id>_<查询签名>.query.json        # 它的查询快照
      ├─ spectrum_rt<保留时间>min_<scanMode>_<查询签名>.csv
      ├─ scans_<查询签名>.csv
      ├─ eic_<曲线名>_<查询签名>.csv                  # EIC 曲线（9 列，前 5 列是常量）
      └─ eic_<曲线名>_<查询签名>.query.json            # 它的查询快照
```

文件名里的两个"签名"是身份，不是装饰：**派生目录名**由该 mzML 的路径决定，**CSV 的查询签名**
覆盖所有决定 CSV 内容的参数（选点方式、窗口、m/z 区间、强度阈值、归一化、原始请求的保留时间）。
同一查询重复调用会**覆盖自己**（幂等），不同查询各自成文件，不会互相覆盖。

**sidecar（`.mzML.source.json`）是"这份 mzML 属于谁"的身份凭据，不只是缓存优化。**

- 只要 sidecar 属于本次源数据，插件就把它当作本样品的缓存：sidecar 新鲜（源 mtime 未变）
  且**转换选项逐项一致**时直接复用，并采信 sidecar 里记录的校验结论，不再重跑厂商侧基准。
- sidecar **缺失、损坏或记录的是别的源数据**时，插件**既不把那个文件当作缓存、也不覆盖它**：
  改道到带路径哈希的新路径，并在 `warnings` 里说明。**想让插件直接读一份现成的 mzML，
  把它作为 `source` 传进来即可**，不必放到缓存路径上。
- 改了转换参数不会"像是没生效"：选项不一致就重新转换，并在 `warnings` 里写明差异。
- **msconvert 自己打印的 warning 不会丢。** 它原样进 `warnings`（按出现顺序去重，最多逐条列出
  10 条，其余只报条数），并记进 sidecar 的 `msconvertWarnings`；下次复用同一份产物时**原样回放**。
  这类警告**不改变退出码、也不阻止写文件**——例如过滤器顺序被破坏时，msconvert 只警告、照常产出，
  所以"退出码 0 + 文件存在"这两个判据看不出问题，`warnings` 才是那个信号。
- **转换期间写的是临时名 `<name>.partial.mzML`，全部校验通过之后才原子改名到最终名。**
  所以"最终名存在"等价于"这是一份校验通过的产物"：转换失败（超时、起不来、退出码非 0、
  谱图数被截断）**不会**在最终名上留下半截 mzML。被强制结束（断电、任务被杀）时最多留下一个
  `.partial.mzML`，而缓存判定读的是最终名，因此它不会被当成缓存；下一次转换会覆盖它。
- **"不覆盖"只针对无主的最终名，不针对哈希名。** 目标路径上一份认不出归属的 mzML 会被**改道**
  绕开（原文件一字不动）；但如果本次算出来的路径**本身就是带哈希的那个**（说明它按来源指纹
  属于这份源数据），插件会直接写它——否则同一份源数据每次重转都会再攒一个新名字。
  转换失败留下的那种残留物只可能出现在最终名上，所以它永远走"改道"这一支，不会被反复覆盖。

## 已知限制

- **插件通过自身子进程写文件，不经过 `dsh` 的文件沙箱**。worker 是普通子进程，写哪里由 Python
  决定，所以 `outputDir` 的语义（而不是沙箱策略）才是控制点。
- **不做同位素识别**。需要时新增工具并复用 `python/ms_reader/` 的读取层，而不是塞进现有工具。
- **`ms_peaks` 的概览不扣背景**：按"≥90% 扫描出现"取到的持久离子只**列出来**，不参与扣除。
  真实数据里持续出现的峰不一定是背景；
  按"持续出现"扣背景可能删掉真信号。**持续性 ≠ 背景。**
- **只有 `ms_peaks` 检查逐谱 centroid/profile 声明**：`ms_spectrum` / `ms_scans` / `ms_eic` 仍按
  文件里写出的点读取，不判定、不拒答。`ms_peaks` 默认拒答逐谱声明为 profile（或 mixed）的文件；
  `allowProfile=true` 时照读，但返回值与 sidecar 都标 `rowsAreProfilePoints=true`（那些行是采样点，
  不是质心峰）。文件头的 `fileContent` 不作判据——它可能同时声明 centroid 与 profile。
- **`ms_peaks` 的"每扫描峰数顶格"是检测，不是归因**：多数扫描恰好达到同一峰数上限时会给 warning。
  这个上限可能来自厂商质心化/导出端，不是
  msconvert 截的；**缺的峰不在这份 `.d` 的峰表里**，要恢复得从 profile 用 `cwt` 重质心
  （插件目前没有暴露 `peakSpace`/`snr`，只能走 msconvert 命令行）。其他厂商/文件不套用这个结论：
  工具只检测"众数 = 6000 且占比 ≥90%"这个形状，原因要自己查。
- **`ms_peaks` 的概览与导出是两次调用**：概览只回摘要；要数据必须再给 `action=export` 与选区。
  多级文件省略 `readMsLevel` 时概览只回级数清单（要先指定一级才有切片），导出直接拒答——
  与 `ms_eic` 的规则一致，不猜级数。
- **`ms_peaks` 的 CSV 是 5 列、无峰面积、无基线、未归一化、未扣空白**：它只回答"有哪些峰"，
  不是定量结果；行序按 `scanIndex` 升序、扫描内保持文件原始顺序。
- **`ms_peaks` 的 5 列不带母离子/电荷/碰撞能**：MS2 的碎片不能直接从这张表归属母离子；
  要归属请按 `scanIndex` 连接 `ms_scans` 的 `precursorMz` / `precursorCharge` /
  `collisionEnergy`（`ms_scans` 没有 m/z 数组，连接是唯一路径）。后续版本可能加
  `includePrecursor` 可选列。
- **绘图只有 `ms_plot` 一个入口，它只画已经算好的数组**：不做峰面积、不做基线、不平滑、不做峰检测；
  图片也**不会**被任何后续工具读回来当数据（要数据用 CSV）。它的样式自由度被刻意收窄：
  `preset` 三档 + 白名单 `style`（`figsize` / `fontSize` / `lineWidth` / `xLimits` / `yLimits` /
  `colorPrimary` 等），**未知键直接报错**——静默忽略会让人以为样式生效了。白名单之外的画法请自己读 CSV 画。
- **`ms_plot` 依赖 `matplotlib`**（`requirements.txt` 里已钉版本）。没装时只有这一个工具报
  `PLOT_BACKEND_MISSING`，其余八个工具照常。图里的英文标签用 DejaVu；**中文需要本机有 CJK 字体**，
  否则显示为方框——sidecar 里的 `figure.fontFile` 记录实际命中的字体文件，用来区分"字体没命中"与别的问题。
  默认配置目录放在 `<outputDir>/_mplconfig`（`MPLCONFIGDIR` 可覆盖），不去写用户目录。
- **PNG 的字节不保证跨版本一致**，所以"同一份数据重跑得到同一张图"是由 `<图>.plot.json` 兑现的：
  它记录源 mzML、全部查询与呈现参数、数组长度与极值、轴范围、被 `xLimits`/`yLimits` 裁掉的点数、
  实际字体与 matplotlib/numpy/Python 版本。**没有 sidecar 的图无法复核。**
- **`ms_scans` 的 `stride` 在 MRM 数据上不是均匀降采样。** 方法是按 transition 轮转调度的，
  `stride=2` 不一定覆盖全部 transition，换别的 stride 也可能仍覆盖全部——
  成片漏掉的判据是 `gcd(stride, 周期长度)`，不是"抽得稀就一定差"。做 per-transition 定量时用
  `stride=1`；要降采样请先按 `transitionId` 分组、再在每组内各自抽样。
- **`ms_chromatogram` 只报文件里有的东西，不替它补**：`chromatogramList` 里没有 `id="TIC"`
  的色谱时不会拿各条 SIC 求和冒充 TIC；某条色谱缺 Q1/Q3 就留空，不做推断。曲线的缓存上限是
  5,000,000 点，超过之后不再缓存、`get` 会为该条再读一遍文件（结果不变，只是慢），这条会写进
  `warnings`。
- **`ms_chromatogram` 的一次调用要遍历整个文件一次。** 耗时随文件大小增长。
  它会把谱也解析一遍再丢掉（pymzML 的迭代把两类对象混在
  一起）。所以它只在被调用时才做，probe 不会替它付这份代价。
- **`ms_eic` 不给峰面积、不做基线、不平滑、不绘图**，也**不按碰撞能量过滤**：一份 CE 梯度的
  数据里，同一级数的多张谱仍混在一条曲线上（要按 CE 分开，用 `ms_scans` 的 `collisionEnergy`
  列事后过滤）。
- **`ms_eic` 的容差是调用方的判断，插件不替你挑**：默认 10 ppm 只是高分辨数据的一个常见起点。
  插件不会"按仪器自动选默认"——mzML 里未必有机型，而同一台仪器不同方法的容差本来就不同。
- **级数标注缺失会被记成 MS1**：mzML 里没有 `MS:1000511` 的谱在建立索引时按 MS1 处理，条数会
  写进 `warnings`；`ms_eic` 另外回 `scanLevelVerified: false` 与一条 `scan_level_unverified`
  诊断（曲线照出，但"这条曲线的级数是缺省来的"写在明面上）。
- **`ms_eic` 的空曲线不是错误**：窗口内一个峰都没有时报 `no_peaks_in_window`；**多数**（≥一半）有
  数据点的谱窗口为空、且窗前最近峰超过容差 2 倍时另报 `window_much_narrower_than_peak_spacing`
  （带空窗口比例与最近峰距离），提醒"该换容差"而不是"没检出"——默认 10 ppm 容差在一份单位分辨
  GC-EI 数据上可能让多数扫描窗口为空、最近峰中位很远，但仍有少数点恰好命中，
  所以只按"全空"判断会让这条诊断沉默。`stride > 1`、点数少于 5、窗口内框住多个峰也各有诊断。
- **不读厂商原始数据的二进制**。安捷伦 `.d` 的元数据取自旁挂 XML；`.raw` 一律交给
  ProteoWizard。格式识别只读文件头，不做部分解析——部分解析会产出一份并非仪器实测的结果，
  而下游无从分辨。
- **安捷伦 `.d` 的 `runDurationS` 只在 `Contents.xml` v4 及以后存在。** v3 文件里没有
  `TotalRunDuration` 这个元素，此时该键**不出现**并附一条 warning；**不会**拿
  `rtEndMin - rtStartMin` 顶替——那是扫描覆盖范围，不是采集时长。
- **没有 msaccess 的机器上，`.d` 的电离方式与分析器仍然读不到。** 旁挂 XML 里没有这两项
  （`Devices.xml` 只写仪器类别），所以此时 `ionization`/`analyzers` 不出现，只给一个标注为推断的
  `analyzerHint`（取自设备的 `Name`，如 `SingleQuadrupole`）。`.d` 的其余元数据不受影响。
- **mzML 的机型识别要用本机 pymzML 的 obo 缓存**（判断 accession 是否属于机型子树）。缓存里
  没有该版本时插件**不会联网下载**，只退回按名称匹配。机型没读出来时会说明是哪一种：文件里
  **没有** `instrumentConfiguration`（"文件没写这个元素"），还是元素在、但里面没有可识别的机型
  参数（"读不出"）；整个 `acquisition` 读不到时同样按这两类分开说。
- **`acquisition` 的展开程度由 `metadataDepth` 决定**：`summary`（默认）只报设备数与样品字段数，
  要设备清单/全部样品字段请传 `full`；两者都有上限，被截断时给出 `*Omitted` 计数。
- **方法参数在 `AcqData/<方法名>.m/` 里，不在 `AcqData/` 顶层**：读 `BinPump_1.xml`（流速、梯度、
  停时、压力限）、`TCC_1.xml`（柱温）、`ALS_1.xml`（进样体积/模式、洗针、抽排速度）。
  `method.status` 明说 `parsed` / `partial` / `missing` / `unsupported` / `unparsed`——
  GC 的那套方法文件（`acqmeth.txt` 等）不是这一套，报 `unsupported`；`<Timetable />` 是空表时
  给 `gradientStatus="absent"`，不写成"梯度为空"。
- **`metadataDepth=summary` 只给 `method.summary`**（流速、梯度首末、柱温、进样体积、极性、
  碰撞能、MS1 扫描范围与扫描速率、文件数；GC 数据另给 `ionSource`），完整梯度表与文件哈希要 `full`。
  `ms_probe` 的标题也会带 `m/z 50..1000` 这样的范围（一位小数，精确值在载荷里）；`full` 深度没有
  `summary` 块，标题改从 `method.ms.experiments[].scan` 取，所以换深度不会丢这一项。
  **多个扫描段说法不一致的字段不进摘要**：摘要只能给一个值，"取第一个"会在多段方法上说出一句
  不成立的话；那种情况到 `full` 里看分段——扫描范围不一致时摘要改给 `scanRangeMzBySegment`
  （每段一条，只列该段真声明了的键）。碰撞能分 `collisionEnergyV`（扫描段）与
  `msmsCollisionEnergyV`（MS/MS 侧固定值）两个键，不合并。
- **mzML 的 `mzRange` 是扫描窗口的并集，不是峰的范围**。它来自建索引那一遍读到的
  `scanWindow` 上下界，所以**不抽样**（多时间段的数据不会漏掉后一段）；文件没写窗口、
  或某一档写成 `0–0` 时该键**不出现**——`0–0` 是"这里没有窗口"，不是"窗口是 0"。
  想看某个保留时间上峰实际落在哪，用 `ms_spectrum` 的 `rawMzMin`/`rawMzMax`。
- **进样体积有三个来源**：`sequence.xml` → `sample_info.xml` → 方法里的自动进样器。
  取值按这个顺序，`provenance["sample.injectionVolumeUl"]` 指明实际用了哪一个；三处**不一致**时
  `sample.injectionVolumeConflict` 把每个来源的值都列出来，不挑一个装作没看见。
- **方法报告（`AcqData/AcqMethod.xml`）单独记**：`method.ms`（实验类型、电离方式、质心阈值、
  源参数、`experiments[]`）与 `method.identity`（方法名/版本/预计时长/创建与修改时间），
  `method.msStatus` 用同一套五态说明这一半读没读到。**`experiments[]` 是按"模式 × 时间段 ×
  扫描段"给的**：AutoMS2 的 MS 与 MS/MS 范围、固定碰撞能、母离子选择都在各自的段里，
  不会被压成一句 `collisionEnergy: 0`；文件里没有碰撞能那一行时就不给这个键。
- **方法报告里的完整 `MethodPath` 不回传**：`sample.Method` 里已经有一份完整路径，
  再抄一次只是重复内部路径；`method.identity.name` 只给文件名。
- **GC 的数据另外读 `qqqacqmethod.xml`**：只取 `ionSource`（如 `EI`）、`msInstrument`、
  `tuneFile`，放在 `method.gc`，`method.gcStatus` 说读没读到。**不读柱箱程序、进样口、运行时长**：
  那份文件里的 `stopTime=1`（`ByChromatographTime`）与 GC 方法报告里的"运行时间 34 min"不是一回事，
  混用会被当成运行时长；GC 的方法参数留到单独一轮。没有这个文件时 `gcStatus="missing"`、不报警告。
- **方法文件的身份由插件自己算**：`method.provenance` 给每个文件的尺寸与 sha256——
  它们不出现在 mzML 或 `msaccess` 的 `sourceFiles` 里，所以"方法就是这一份"只能由这里证明。
  不记文件 mtime：那是文件的修改时间，不是方法的（方法的创建/修改时间在方法报告里）。
- **方法文件会补进 `sourceFiles`**：`full` 下这些条目带 `"source": "method-dir"`（与厂商声明的
  源文件区分），同名条目（`AcqMethod.xml` 常被 `msaccess` 列过）不重复；厂商列表的 8 条上限不算它们。
  `summary` 里厂商侧仍是 `sourceFilesCount`，方法文件另给 `methodFileCount`——两类文件来源不同，
  不混成一个数。
- **只归档 mzML 会丢方法**：`ms_convert` 对安捷伦 `.d` 会写 `<stem>.method.json`（内容为 `method` 块，
  含方法文件哈希），Data Availability 写"mzML + method.json"即可；没有方法快照时报告里要明说。
- **路径默认脱敏**：`sample` / `sampleFields` 里的本机路径、`sourceFilesLocation` 与
  `sourceFiles[].location` 换成本文件名占位（`D:\...\method.m` → `<redacted:method.m>`），方法快照里的
  `source` 同理。**工作流路径不脱**（`path` / `outputDir` / `cachedMzml.path` / `methodJsonPath`），
  否则下一步没法接；要原文就传 `redactPaths=false`——只在本机排查时用，别把原文贴进论文。
- **`ConfigurationXml` 不会被整块回传**：那段转义配置里同时有序列号、固件与内网 IP，插件只按
  白名单取压力单位与定量环/注射器体积，取完即丢。
- **`fileContent.msLevelsDeclared` 是文件自报的级数，不是逐谱统计**：它来自厂商写的
  `MS1 spectrum` / `MSn spectrum`，其中 `MSn` 只表示"≥2 级"，所以记成 `2`；真实几级看转换后的
  `msLevels` / `ms_scans`。`.d` 的 `measurementType` 为 `unknown` 时，`measurementTypeCode`
  给出原始枚举值（`0` 是文件自己写的 Unknown，不等于"没读到"）。
- **sidecar 被删除后不会"尽力复用"**：插件无法确认目标路径上的 mzML 属于谁，于是重新转换。
  这是刻意的取舍，见"输出目录"。
- **失败转换留下的残留物不会被自动删除。** 插件只**报告**不**修复**：那份文件是本插件
  **没写过**的东西（没有 sidecar），删掉它等于对别人的文件动手。插件能保证的是**自己**不再
  生产这种残留物（见"输出目录"的临时名一条），能对**已有**残留物做的只是改道绕开 + 一条
  warning 点名它。要清掉就手工删 `outputDir` 里那份没有 `.source.json` 的 `.mzML`。
- **换转换选项重转会覆盖同名 mzML，并连带覆盖同名的派生 CSV。** mzML 的名字只由"上一级目录名
  + 文件名"决定；派生 CSV 的名字只带查询签名，**不带** mzML 的转换选项。所以同一份源数据先用
  `peakPicking=vendor`、再用 `peakPicking=none`（或反过来）读同一个保留时间，两次的
  `spectrum_rt…csv` 会落在同一个路径上、后一次覆盖前一次——而两次的峰数可以差两个数量级。
  要同时留两份，就给第二次换一个 `outputDir`。
- **完整峰表永远只落盘，不内联**。峰数不超过 `maxInlinePeaks`（默认 200）时才整表内联；
  超过就只回 `topN` 个并给出 `omittedPeaks`。工具返回值有 7000 字符的渲染上限：
  美化版放不下时会先改用**紧凑 JSON** 再比一次；紧凑版也超了会**整键丢弃**（不是切字符串），
  并明说省了哪些键（`omitted N key(s): …`）——所以模型拿到的永远是**合法 JSON**。
- **`sourceFiles` 只在位置一致时才合并位置**：真实 `.d` 的八条源文件都指向同一个 `AcqData/`，
  此时逐条的 `location` 被提成一条 `acquisition.sourceFilesLocation`；位置不一致时保留逐条，
  因为那说明它们真的在不同目录。
- **落盘 CSV 的数值格式按列定**：`mz` 用定点小数（默认 5 位，绝对误差 ≤ 5e-6 Da），
  所以大质荷比不会再被有效数字截断；`intensity` 与 TIC 用**有效数字**，因为它们跨 6–7 个
  数量级，定点小数会把小的非零强度写成 0；`retentionTimeMin` 保留 6 位小数（约 60 µs）。
  对话里内联的 `allPeaks` / `topPeaks` 另按 6 位小数回传，那是**有界的视图**——
  要用于计算请以 `csvPath` 为准。
- **`keepMsLevels` 请求了厂商基准里没有的级数时**（例如一份全 MS1 的数据传 `keepMsLevels=2`），
  产物是**没有任何谱的空 mzML**，这种情况会单独报出来，而不是当成校验通过。
- **凡是会触发转换的工具，都把 msconvert 的警告带进 `warnings`**
  （`ms_convert`、`ms_tic`、`ms_chromatogram`、`ms_spectrum`、`ms_eic`、`ms_scans`）：
  同一个转换结果换个工具读，看到的警告一致。

## 参与开发


## 许可

本仓库的代码以 MIT 许可发布（见 [LICENSE](LICENSE)）。**该许可只覆盖本仓库的源代码**，不覆盖下列
第三方产品——它们是各自权利人授权许可的产品，本仓库**不包含也不分发**，须由使用者自行取得并授权：

- **ProteoWizard**（`msconvert` / `msaccess`，含它随附的厂商读取器组件）；
- **厂商采集软件**（如 Agilent MassHunter、Thermo Xcalibur）；
- **任何仪器数据**，包括用上述软件转换所得的 mzML。

本插件只是驱动你自己安装的 ProteoWizard 并读取你自己的数据：**它不分发它所驱动的那个安装**。

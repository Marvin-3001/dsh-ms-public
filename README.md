# dsh-ms

厂商质谱原始数据到 mzML 的转换、TIC 提取与按保留时间读取质谱，作为五个工具提供给
[DeepSeek Harness](https://github.com/deepseek-ai)。

当前支持 **安捷伦 MassHunter `.d`** 与 **Thermo `.raw`**；输入格式按**内容**识别，
不靠扩展名（Thermo 与 Waters 都用 `.raw`，而 Agilent 与 Bruker 都用 `.d`）。

核心约定：**大数组一律落盘 CSV，只把摘要和文件路径回传给模型。** 一张质谱可能有数千个峰，
序列化成 JSON 就是几十 KB，而前 20 个峰不到 400 B，所以完整峰表、TIC 曲线、扫描表都写文件，
模型只看到点数、范围、apex 和 CSV 路径。

设计与实现细节（边界、创建路线、踩坑、实测依据、内部约定）**不在本仓库内**，位于工作区
`docs/dsh-ms/dsh-ms-dev-notes.md`。本文只写"拿到这个插件要装、要用"所需的内容。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `ms_probe` | 不转换就读元数据。安捷伦 `.d`：扫描数、RT 起止、时长、采集状态、机型、样品名。Thermo `.raw`：机型、序列号、采集时间、MS1 谱数、RT 范围、profile 每谱点数。mzML：谱图数、峰数统计与 apex。**建议第一步调用**：它给出的厂商侧谱数是后面转换核对结果的参照 |
| `ms_convert` | 调用本机 msconvert 把厂商原始数据转成带索引的 mzML，并用**厂商侧**的谱图数核对结果；已有 mzML 仅在**转换选项逐项一致**时复用，不一致会重转并在 `warnings` 里说明 |
| `ms_tic` | 提取 TIC 曲线并落盘 CSV，返回点数、RT 范围、apex 与最强点 |
| `ms_spectrum` | 读取指定保留时间的质谱：`nearest` / `apex` / `window` 三种选点方式，完整峰表落盘 CSV |
| `ms_scans` | 枚举每个保留时间点的 ms level、峰数、逐谱 TIC，完整表格落盘 CSV |

转换完整性的判据一律来自厂商自己，而不是我们转出来的 mzML：安捷伦读 `AcqData/MSTS.xml`
的 `NumOfScans`；其他厂商用 ProteoWizard 自带的 `msaccess -x spectrum_table` 逐谱清单
（逐谱带 `msLevel`，所以对含 MS2 的数据也是**总**谱数）。谱图数偏少会直接报错。

## 准备清单

| # | 需要什么 | 谁提供 / 用途 |
|---|---|---|
| 1 | **Node.js 22.19+ 或 24+** | 插件本体；`package.json` 的 `engines` |
| 2 | **Python 3.11 + pymzML** | 读 mzML。装在插件自身的 `.venv` 里，见"安装 → 2. 准备 Python 环境"。`numpy`、`regex` 由 pymzML 自行拉取 |
| 3 | **ProteoWizard：`msconvert`** | 你自己安装。**只有转换厂商原始数据需要**；读取已有 mzML 不需要 |
| 4 | **ProteoWizard：`msaccess`** | 与 `msconvert` 同目录分发，用于取厂商侧谱图基准。取不到基准时转换仍会进行，但会明确报告"未校验" |
| 5 | **DeepSeek Harness**（`dsh`）以及一个 profile | 你的环境 |

## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <本仓库目录>
```

或手工在 `~/.dsh/profiles/<profile>/package.json` 里加依赖
`"dsh-ms": "link:<本仓库目录>"`，并把 `dsh-ms` 追加进 `dsh.profile.bundles`。

**新增 bundle 需要重启 `dsh web` 才会生效。**

### 2. 准备 Python 环境

插件默认使用**自身目录下的 `.venv`**，不需要往系统解释器里装任何东西。依赖版本全部写在
本仓库的 `requirements.txt` 里，它是本插件 `.venv` 在 CPython 3.11.9 / Windows 上
`python -m pip freeze` 的**原样输出**（`pymzml` + 它自己拉来的 `numpy`、`regex`）：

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

**一律写成 `<解释器> -m pip`，不要用 `.venv\Scripts\pip.exe`，也不要用 `activate`。**
解释器本体按自身所在目录向上找 `pyvenv.cfg`，环境被移动过也照常工作；而 `pip.exe` 与
`activate.bat` 把创建时的绝对路径写死在文件里，环境一旦移动就会失效，且 `pip.exe` 是
**静默失败**（`exit 1`、无任何输出）。

清单钉的是**冻结环境**（CPython 3.11.9 / Windows）。换 Python 版本时部分版本可能没有对应
wheel，此时应重装后**重新冻结整个清单**，而不是逐行改版本号——`pymzml` 的依赖版本会随安装
当天的索引漂移，只钉 `pymzml` 一行等于没有钉住 `numpy` 与 `regex`。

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
| `pythonPath` | 自动探测 `<plugin>/.venv` | 必须装有 pymzML；**显式给出且路径不存在时装配阶段直接报错**。自动探测还会向上找一级 `<plugin>/../.dsh-ms-venv`（兼容 venv 移入包内之前的旧布局），都没有则退回 PATH 上的 `python`，并记一条日志 |
| `outputDir` | 调用方会话工作区的 `output/dsh-ms` | 见下 |
| `msconvertPath` | 空 | 显式指定 msconvert；留空则依次查 `MSCONVERT_PATH`、`PATH`、ProteoWizard 安装目录（`%LOCALAPPDATA%\Apps`、`Program Files`、`Program Files (x86)`） |
| `graceMs` | `5000` | 终止 Python worker 进程树的宽限期 |
| `requestTimeoutMs` | `2400000` | 单次请求上限，刻意大于 msconvert 自身的 1800 s 超时 |

`outputDir` 的取值优先级，共**四档**：

```
工具调用传入的参数  >  profile 里固定的值  >  <会话工作区>/output/dsh-ms  >  worker 工作目录下的 output/dsh-ms
```

**统一布局。** 一个工作区里所有插件的产物共用**一个总根** `<会话工作区>/output/`，每个插件在它下面
占一个与插件同名的子目录：本插件是 `output/dsh-ms`，`dsh-nist` 与 `dsh-gate` 分别是
`output/dsh-nist`、`output/dsh-gate`。所以默认情况下，在哪个工作区发起对话，转换产物就落在哪个
工作区的 `output/dsh-ms/` 下。

传进来的 `outputDir`（无论来自参数、profile 还是会话工作区）**就是本插件的产物根**：插件不会再
往下加一层自己的名字，也不会去猜别的插件的目录。传相对路径时按会话工作区解析。
每个工具也都能接收 `outputDir` 参数临时改写。

**第四档只在"这次调用不属于任何会话"时才生效**（例如直接驱动 Python worker）。此时插件不发送
`outputDir`，由 Python 侧取 `Path.cwd()`，而 worker 是以 `<plugin>/python` 为工作目录启动的，
于是落到 `<plugin>/python/output/dsh-ms`。正常在会话里调用不会走到这一档。

`msconvert` 相关的参数（`peakPicking`、`msLevel`、`keepMsLevels`、`thresholdMode`/`thresholdValue`/`thresholdOrientation`、
`simAsSpectra`、`srmAsSpectra`、`timeoutS`）是逐次调用的工具参数，不在这里配置。
**它们出现在每一个可能触发转换的工具上**（`ms_probe` 只有 `msconvertPath`），因为任何一次读取
都可能因为需要转换而用到它们。

* `msLevel` 用 msconvert 的 int_set 语法，默认 `1-` 表示所有水平。它决定**哪些级数被做峰检测
  （质心化）**，**不决定哪些谱被写出**——未被覆盖的级数会以**未质心化（profile）**的形式留在
  mzML 里，于是谱数一张不少，而每谱的"峰"变成密集的采样点、体积可能涨一个数量级，且
  `warnings` 是空的。具体量级取决于数据与选项。
* `keepMsLevels` 才是"**只保留**这些级数的谱"（msconvert 的谱表过滤器 `msLevel <set>`，
  与上面那个 `peakPicking … msLevel=` 是两个不同的东西）：传 `2` 就真的丢掉 MS1。
  **它会让谱图数变少**，因此完整性校验改按级数比对：厂商侧给了逐级基准（目前只有 Thermo 的
  `msaccess spectrum_table` 提供 `byMsLevel`）就按你请求的级数比对；给不出（安捷伦的 `MSTS.xml`
  只报总数）时**降级为一条写明原因的警告**（`checked: false`、`matches: null`），既不会误报成
  "转换被截断"，也不会说成"已核对通过"。要"只做 MS2"就用它，别用 `msLevel=2`。
* `peakPicking` 取 `vendor`（厂商 DLL 质心化，默认）或 `cwt`（ProteoWizard 自己的小波算法）。
  msconvert 要求 `vendor` 必须是过滤器链的第一项，插件已经固定这个顺序（谱表过滤器排在它之后）；`true` 是旧写法，仅为兼容保留。
* `thresholdMode` 与 `thresholdValue` 必须**成对**给出，否则当场报错。`thresholdOrientation`
  默认 `most-intense`，插件**总是显式发送**它——缺这一项 msconvert 会以退出码 0 静默不产出文件。
* `simAsSpectra` / `srmAsSpectra` **只对 Thermo 有意义**：SIM 与 SRM/PRM 在 `.raw` 里是以
  **色谱**形式存放的，不开这两个开关，转出来的 mzML 里**根本没有这些谱**（默认都是 false）。

## 支持哪些输入

| 输入 | 支持 | 识别依据 |
|---|---|---|
| 安捷伦 MassHunter `.d`（目录） | ✅ 转换 + 读取 | 目录内有 `AcqData/` |
| Thermo `.raw`（单文件） | ✅ 转换 + 读取 | 文件头 `0x01A1` + UTF-16LE `Finnigan` |
| mzML / mzML.gz | ✅ 直接读取 | 扩展名是 `.mzML`/`.mzML.gz`，**或**文件头是 XML / gzip 魔数（不要求扩展名） |
| Bruker Compass `.d`、Sciex `.wiff`、Waters MassLynx `.raw`（目录） | ❌ 暂不支持 | 能认出是哪一家，并在报错里说明 |

暂不支持的格式会报 `UNSUPPORTED_INPUT`，消息里带上"识别成了什么、依据是什么、当前支持什么"，
而不是笼统的一句不支持。

## 使用

工具调用（节选，`source` 可以是厂商原始数据或已有 `.mzML`）：

```
ms_probe     source=C:\data\sample.d
ms_convert   source=C:\data\sample.d
ms_tic       source=C:\data\sample.d   sourceKind=spectra   topN=5
ms_spectrum  source=C:\data\sample.d   retentionTimeMin=1.25   mode=apex   mzMin=100   mzMax=1000
ms_scans     source=C:\data\sample.d   stride=10

ms_probe     source=D:\thermo\01.raw
ms_convert   source=D:\thermo\01.raw
ms_spectrum  source=D:\thermo\01.raw   retentionTimeMin=6.74   mode=apex   mzMin=100   mzMax=600

# 只要 MS2 谱（真的丢掉 MS1，而不是"只对 MS2 做峰检测"）
ms_convert   source=C:\data\sample.d   keepMsLevels=2
```

`mzMin`/`mzMax` 按你数据实际所在的区间给，插件对任何区间都没有预设。先跑 `ms_scans`
或读一张谱看范围，比猜要快。

`ms_tic` 的 `mzMin`/`mzMax` **只在 `sourceKind=spectra` 时参与计算**：
`sourceKind=chromatogram` 取的是仪器自带的 TIC，那是一条已经算好的曲线，没有按 m/z 窗口
重新求和这回事。此时这两个参数不生效（它们仍会进入 CSV 的查询签名，所以用不同窗口调用
`chromatogram` 会各写一份内容相同的文件）。要按 m/z 窗口统计就用 `sourceKind=spectra`。

不装插件也能用同一套逻辑：

```powershell
$env:PYTHONPATH = "$PWD\python"
& .\.venv\Scripts\python.exe -m ms_reader probe    C:\data\sample.d
& .\.venv\Scripts\python.exe -m ms_reader convert  C:\data\sample.d
& .\.venv\Scripts\python.exe -m ms_reader tic      C:\data\sample.d --source-kind spectra --top-n 5
& .\.venv\Scripts\python.exe -m ms_reader spectrum C:\data\sample.d --rt 1.25 --mode apex --mz-min 100 --mz-max 1000
& .\.venv\Scripts\python.exe -m ms_reader scans    C:\data\sample.d --stride 10

& .\.venv\Scripts\python.exe -m ms_reader probe    D:\thermo\01.raw
& .\.venv\Scripts\python.exe -m ms_reader convert  D:\thermo\01.raw --sim-as-spectra --srm-as-spectra
& .\.venv\Scripts\python.exe -m ms_reader convert  C:\data\sample.d --keep-ms-levels 2
```

CLI 的 `--help` 是参数的完整清单。`--no-csv` 可以不落盘（只回摘要），`--shallow` 让
`probe` 对 mzML 只做浅层概况，`--no-compare` 关掉 TIC 两来源的对照。

## 输出布局

```
<会话工作区>/output/                              # 一个工作区里所有插件产物的总根
└─ dsh-ms/                                       # 本插件的目录（dsh-nist / dsh-gate 各占一个同级目录）
   ├─ <上一级目录名>_<文件名>.mzML                # 转换产物
   ├─ <同名>.mzML.source.json                    # 来源指纹：路径、mtime、体积、格式、过滤器、校验结论
   └─ <mzML 文件名不含扩展名>_<路径摘要>/          # 该 mzML 的派生 CSV
      ├─ tic_<来源>_<查询签名>.csv
      ├─ spectrum_rt<保留时间>min_<mode>_<查询签名>.csv
      └─ scans_<查询签名>.csv
```

**文件名里的两个"签名"是身份，不是装饰。**

- **派生目录名** = 该 mzML 的**文件名（不含扩展名）** + 该 mzML **绝对路径**的 sha1 前 8 位。
  摘要算的是 mzML 自己的路径（[`paths.derived_dir`](python/ms_reader/paths.py)），不是原始源数据的名字：
  同一个源转两次（例如分别用 `vendor` / `cwt`）会得到两份**完全同名**的 mzML，只有各自路径不同，
  于是各自的 CSV 目录也不同、不会互相覆盖。撞名改道后的 mzML 带哈希后缀，那个哈希会一并进目录名。
  （mzML 的命名规则见下：撞名时追加**源绝对路径**的 sha1 前 8 位——那是另一处摘要。）
- **CSV 的查询签名**：覆盖所有**决定 CSV 内容**的参数（`mode`、`windowMin`、`mzMin`/`mzMax`、
  `minIntensity`、`normalize`、合并参数、以及**原始请求的保留时间**；TIC 与扫描表同理）。
  同一查询重复调用会**覆盖自己**（幂等），不同查询各自成文件，不会互相覆盖。
  只影响对话内摘要的参数（`topN`、`maxInlinePeaks`、`writeCsv`）不进签名。
  `mz_min=100` 与 `100.0` 会规范化成同一个签名，不因调用方写整数还是小数而分叉。

**sidecar（`.mzML.source.json`）是"这份 mzML 属于谁"的身份凭据，不只是缓存优化。**
插件在转换前先算目标路径，只有当它**已经存在、且旁边没有一份指向本次源数据的 sidecar**
（缺失、损坏，或记录的是别的源数据）时才追加路径哈希改道，并在 `warnings` 里说明——
这种情况插件**既不把那个文件当作缓存、也不覆盖它**。反过来，只要 sidecar 属于本次源数据，
插件就把它当作本样品的缓存：sidecar 新鲜（源 mtime 未变）且**转换选项逐项一致**时直接复用，
并采信 sidecar 里记录的校验结论，不再重跑厂商侧基准（Thermo 上一次要数秒）。

**sidecar 写失败不是无所谓的**：下一次调用会因"无法确认归属"而重新转换，这次写失败会在
`warnings` 里报出来。

## 排错

**为什么我手工放在 `output/dsh-ms/` 里的 mzML 没被复用？**
那份文件旁边没有本插件写的 sidecar（或它记录的是别的源数据），所以插件**无法确认它属于这次的源**。
同一采集方法的两次运行谱图数**天然相同**，按"谱数相等"判定会把另一个样品的数据当作本样品的
缓存交出去，而且返回 `status: "reused"`、`verification.matches: true`，看不出异常。现在的做法是
不复用、也不覆盖它，改道到带哈希的路径并在 `warnings` 里说明。
**想让插件直接读一份现成的 mzML，把它作为 `source` 传进来即可**，不必放到缓存路径上。

**找不到 msconvert**
装 ProteoWizard，或用环境变量 `MSCONVERT_PATH`、或配置 `msconvertPath` 指定。
显式给出的路径不存在时会直接报错，不会偷偷换用别的 msconvert。

**筛选之后没有任何峰**
警告里会带上该扫描点真实的 m/z 范围。筛空说明你给的窗口和这份数据实际的区间不重合
（不同仪器、不同采集方法差别很大，插件不对任何区间做预设）。照警告里的真实范围改窗口即可。

**谱图数与厂商侧不一致**
偏少说明转换被截断，会直接报错而不是静默通过；偏多通常是计数口径差异，以警告给出。
**唯一的例外是 `keepMsLevels`**：谱数变少是你要的结果，所以厂商侧给了逐级基准就按你请求的级数
比对，给不出就降级为一条写明原因的警告（`checked: false`、`matches: null`）。
**如果厂商侧的逐级基准里没有你请求的级数**（例如一份全 MS1 的数据传 `keepMsLevels=2`），
产物会是**没有任何谱的空 mzML**——`0 == 0` 在数字上"对得上"，所以这种情况会单独报出来，
而不是当成校验通过。

**改了转换参数却像是没生效**
不会。复用要求缓存 mzML 的转换选项与本次请求**逐项一致**（`peakPicking`、阈值、`msLevel`、
`keepMsLevels`、`simAsSpectra`/`srmAsSpectra`），不一致就重新转换，并在 `warnings` 里写明
「已有 mzML 的转换选项与本次请求不一致（缓存：…；本次：…）」。
复用的返回体里 `filters` 回传的是**记录的真实过滤器**，不再是空列表。
更早版本写的 sidecar 若缺少这两个字段，选项比对必然不等，于是重转——**结果按"不确定"处理，
但走的是"选项不一致"这条路径**。

**要"只做 MS2"，该传哪个参数？**
传 `keepMsLevels=2`（谱表过滤器，真的丢掉 MS1），**不要**传 `msLevel=2`——后者只决定对哪些级数
做峰检测，MS1 会以未质心化的 profile 形式留在文件里。两者的区别见"配置"一节。

**Thermo：SIM / SRM 的谱不见了**
这是 Thermo 数据本身的组织方式：SIM 与 SRM/PRM 以**色谱**存放，不是谱。
转换时加 `simAsSpectra=true` / `srmAsSpectra=true` 才会写成谱图。默认关闭是为了不改变
其它数据的转换结果，所以含 SIM/SRM 的文件需要显式打开。
这两个开关也参与复用判据：在"默认转出来的"缓存旁边加上 `simAsSpectra=true` 会**触发重转**，
而不是复用那份不含 SIM 谱的缓存。

**Thermo：retention time 的单位**
`.raw` 与 `msaccess` 的 RT 是**秒**，mzML 里是**分钟**。`ms_probe` 对 Thermo 会同时给出
`rtStartS`/`rtEndS` 与 `rtStartMin`/`rtEndMin`，避免误读；读取质谱用的 `retentionTimeMin`
一律是分钟。

**报「找不到 msaccess」**
它和 `msconvert` 一起分发，正常情况下就在同一目录（插件先找 `msconvert` 的同级目录，
再查 `PATH`）。若被单独删除，转换仍会继续，只是完整性校验会退化为"未校验"并在 `warnings` 里说明。

**文件被占用或删不掉**
pymzML 的 `Reader` 会先打开文件再解析，解析失败时容易漏掉句柄并把文件锁住。
本插件在交给 pymzML 之前先判断文件开头是否像 mzML（不像就报 `NOT_MZML` 并带上文件头片段），
并在正常路径与"没有读到任何谱"的错误路径上关闭底层 `FileInterface`。

**报「当前解释器没有安装 pymzML」**
`pythonPath` 指到了没有 pymzML 的解释器，通常是 `PATH` 上的系统 `python`。
把包装进插件目录的 `.venv`，或把配置指向正确的解释器。

**重启后工具没出现**
确认 profile 的 `bundles` 里有 `dsh-ms`、profile 的 `node_modules/dsh-ms` 链接存在，
并已真正重启 `dsh web`。

## 已知限制

- **Windows 上的 `.venv` 布局是默认路径**。非 Windows 上插件会去找 `.venv/bin/python3`，
  可以工作，但仓库里的 `requirements.txt` 冻结自 Windows，且 `package.json` 的
  `test:python` 脚本写的是 Windows 路径——跨平台使用请显式配 `pythonPath`。
- **插件通过自身子进程写文件，不经过 `dsh` 的文件沙箱**。worker 是普通子进程，写哪里由 Python
  决定，所以 `outputDir` 的语义（而不是沙箱策略）才是控制点。
- **不做同位素识别，也不做任何绘图**。需要这两件事时应新增工具并复用
  `python/ms_reader/` 的读取层，而不是塞进现有五个工具。
- **不读厂商原始数据的二进制**。安捷伦 `.d` 的元数据取自旁挂 XML；`.raw` 一律交给
  ProteoWizard。格式识别只读文件头，不做部分解析——部分解析会产出一份并非仪器实测的结果，
  而下游无从分辨。
- **sidecar 被删除后不会"尽力复用"**：插件无法确认目标路径上的 mzML 属于谁，于是重新转换。
  这是刻意的取舍，见"输出布局"。
- **完整峰表永远只落盘，不内联**。峰数不超过 `maxInlinePeaks`（默认 200）时才整表内联；
  超过就只回 `topN` 个并给出 `omittedPeaks`。工具返回值有 7000 字符的渲染上限，
  超出部分截断并指向 `csvPath`。
- **`ms_probe` 对两种输入的返回体形状不同**：厂商原始数据会额外回 `cachedMzml` 与 `outputDir`，
  mzML 输入不回。另外 `deep` 只对 mzML 生效。
- **`ms_scans` 目前不把转换警告并进返回**（`ms_tic` 与 `ms_spectrum` 会并）。同一个转换结果换个
  工具读会少几条警告。
- **工具描述与代码注释用英文，本文档用中文**。英文是给模型的指令与 JSDoc 的惯例，
  中文是给使用者的说明；两者刻意分开，不是疏漏。

## 开发与测试

```powershell
# Python：纯逻辑 + worker 协议 + 格式识别 + 转换层
& .\.venv\Scripts\python.exe -m unittest discover -s tests\python -p "test_*.py"

# Node：插件层，用桩 context 与真实 worker 载荷 fixture 驱动注册与 render
node tests\plugin.test.mjs
```

**Node 测试不要写成 `node --test`。** 受限沙箱下 `node --test` 为每个测试文件 spawn 子进程，
而管道 stdio 会被拒绝（EPERM）；`tests/plugin.test.mjs` 在进程内跑，不受影响。

两套测试都不需要 ProteoWizard、不需要厂商原始数据，任何机器上结果一致。`tests/fixtures/`
里是真实 worker 载荷的逐字记录（含采集当时的机器绝对路径，**有意保留**：测试只用它驱动
`render`，不对路径做断言，换机器照样通过）。

需要真实数据的用例按文件存在性跳过；指向自己的数据即可复跑。
**2026-10 起有 1 项会 skip**（`test_pymzml_support.LiveFileTests`）：它要一份真实 mzML，
只认 `<会话工作区>/output/dsh-ms/` 下的产物——迁移前的 `output/` 已清理，
所以工作区里没有现成产物时它会跳过（skip 原因里会写明找过哪些路径）。
放一份 mzML 进去即可恢复。

设计与实现细节见《dsh-ms 开发与维护笔记》—— 该文档**不在本插件仓库内**，位于工作区
`docs/dsh-ms/dsh-ms-dev-notes.md`。

## 许可

本仓库的代码以 MIT 许可发布（见 [LICENSE](LICENSE)）。本插件**不包含也不分发** ProteoWizard、
厂商采集软件或任何仪器数据：它只是驱动你自己安装的 `msconvert` / `msaccess`，并读取你自己的数据。

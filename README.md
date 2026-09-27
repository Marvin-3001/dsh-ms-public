# dsh-ms

厂商质谱原始数据到 mzML 的转换、TIC 提取与按保留时间读取质谱，作为五个工具提供给
DeepSeek Harness。

当前支持 **安捷伦 MassHunter `.d`** 与 **Thermo `.raw`**；输入格式按**内容**识别，
不靠扩展名（Thermo 与 Waters 都用 `.raw`，而 Agilent 与 Bruker 都用 `.d`）。

核心约定：**大数组一律落盘 CSV，只把摘要和文件路径回传给模型。** 一张质谱可能有数千个峰，
序列化成 JSON 就是几十 KB，而前 20 个峰不到 400 B，所以完整峰表、TIC 曲线、扫描表都写文件，
模型只看到点数、范围、apex 和 CSV 路径。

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

## 依赖

| 依赖 | 用途 | 说明 |
|---|---|---|
| Node.js 22.19+ 或 24+ | 插件本体 | `package.json` 的 `engines` |
| Python 3.11 + pymzML | 读 mzML | `numpy` 等由 pymzML 自行拉取 |
| ProteoWizard（`msconvert`） | 厂商原始数据 → mzML | 只有转换需要；读取已有 mzML 不需要 |
| ProteoWizard（`msaccess`） | 取厂商侧谱图基准 | 与 `msconvert` 同目录分发；取不到基准时转换仍会进行，但会明确报告"未校验" |

## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <this-directory>
```

或手工在 `~/.dsh/profiles/<profile>/package.json` 里加依赖
`"dsh-ms": "link:<this-directory>"`，并把 `dsh-ms` 追加进 `dsh.profile.bundles`。

**新增 bundle 需要重启 `dsh web` 才会生效。**

### 2. 准备 Python 环境

插件默认使用**自身目录下的 `.venv`**，不需要往系统解释器里装任何东西：

```powershell
# Windows
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install "pymzml==2.6.0"   # 2.6.0 是实测版本，其他版本通常也行
```

```bash
# macOS / Linux
python3 -m venv .venv
./.venv/bin/python -m pip install "pymzml==2.6.0"
```

若解释器在别处，用配置键 `pythonPath` 指定；该路径不存在时插件会在装配阶段直接报错，
不会退化成"运行后才失败"。

<details>
<summary>离线安装（索引不可达时）</summary>

`tools/build_wheelhouse.py` 可以只靠 pip 的本地 HTTP 缓存重建 wheel：缓存里的 blob 按哈希
存放、原始文件名已丢失，脚本读取每个 wheel 内部 `WHEEL` 记录的 Tag 把合法文件名拼回来，
并过滤掉与当前解释器不匹配的轮子。

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe tools\build_wheelhouse.py build\wheelhouse
& .\.venv\Scripts\python.exe -m pip install --no-index --find-links build\wheelhouse pymzml==2.6.0
```

</details>

## 配置

配置来自本包的 `cordis.patch.yml`。也可以在 profile 的 `cordis.patch.yml` 里用
`- id: ms` 覆盖：

```yaml
- id: ms
  config:
    pythonPath: <plugin>/.venv/Scripts/python.exe
    outputDir: <somewhere>/output
```

**注意：profile 里的 patch 会整块替换该行的 `config`，所以要把仍然需要的键都写全。**

| 键 | 默认 | 说明 |
|---|---|---|
| `pythonPath` | 自动探测 `<plugin>/.venv` | 必须装有 pymzML；找到的路径不存在时装配阶段直接报错 |
| `outputDir` | 调用方会话工作区的 `output` 子目录 | 见下 |
| `msconvertPath` | 空 | 显式指定 msconvert；留空则依次查 `MSCONVERT_PATH`、`PATH`、ProteoWizard 安装目录 |
| `graceMs` | `5000` | 终止 Python worker 进程树的宽限期 |
| `requestTimeoutMs` | `2400000` | 单次请求上限，刻意大于 msconvert 自身的 1800 s 超时 |

`outputDir` 的取值优先级：**工具调用传入的参数 → profile 里固定的值 → 调用方会话的工作区**。
所以默认情况下，在哪个工作区发起对话，转换产物就落在哪个工作区的 `output` 下；
传相对路径时按会话工作区解析。每个工具也都能接收 `outputDir` 参数临时改写。

`msconvert` 相关的参数（`peakPicking`、`msLevel`、`keepMsLevels`、`thresholdMode`/`thresholdValue`/`thresholdOrientation`、
`simAsSpectra`、`srmAsSpectra`、`timeoutS`）是逐次调用的工具参数，不在这里配置。

* `msLevel` 用 msconvert 的 int_set 语法，默认 `1-` 表示所有水平。它决定**哪些级数被做峰检测
  （质心化）**，**不决定哪些谱被写出**——未被覆盖的级数会以**未质心化（profile）**的形式留在
  mzML 里。未质心化的级数会以 profile 形式保留，
  峰数与文件体积都会明显增大，而 `warnings` 可能是空的。
* `keepMsLevels` 才是"**只保留**这些级数的谱"（msconvert 的谱表过滤器 `msLevel <set>`，
  与上面那个 `peakPicking … msLevel=` 是两个不同的东西）：传 `2` 就真的丢掉 MS1。
  只保留指定级数时，谱图数会减少。
  **它会让谱图数变少**，因此完整性校验改按级数比对：厂商侧给了逐级基准（Thermo 的
  `msaccess spectrum_table`）就按你请求的级数比对；给不出（安捷伦的 `MSTS.xml` 只报总数）时
  **降级为一条写明原因的警告**（`checked: false`、`matches: null`），既不会误报成"转换被截断"，
  也不会说成"已核对通过"。要"只做 MS2"就用它，别用 `msLevel=2`。
* `peakPicking` 取 `vendor`（厂商 DLL 质心化，默认）或 `cwt`（ProteoWizard 自己的小波算法）。
  msconvert 要求 `vendor` 必须是过滤器链的第一项，插件已经固定这个顺序（谱表过滤器排在它之后）；`true` 是旧写法，仅为兼容保留。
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

## 输出布局

```
output/
├─ <上一级目录名>_<文件名>.mzML          # 转换产物
├─ <同名>.mzML.source.json               # 来源指纹：路径、mtime、体积、格式、过滤器、校验结论
└─ <文件名>_<路径摘要>/                   # 该源数据的派生 CSV（摘要 = 源绝对路径 sha1 前 8 位）
   ├─ tic_<来源>_<查询签名>.csv
   ├─ spectrum_rt<保留时间>min_<mode>_<查询签名>.csv
   └─ scans_<查询签名>.csv
```

**文件名里的两个"签名"是身份，不是装饰。**

- **派生目录的路径摘要**：mzML 的命名只由「源数据上一级目录名 + 文件名」决定，所以
  **同一个源转两次到不同 outputDir**（例如分别用 `vendor` / `cwt` 峰检测）会得到
  **完全同名**的 mzML。派生目录若只按文件名归并，这两份数据的 CSV 就会互相覆盖，
  而返回给调用方的 `csvPath` 看起来毫无异常。摘要取源绝对路径的 sha1 前 8 位，
  是入参的纯函数：同一份 mzML 永远得到同一个目录，删掉目录再算还是它。
- **CSV 的查询签名**：覆盖所有**决定 CSV 内容**的参数（`mode`、`windowMin`、`mzMin`/`mzMax`、
  `minIntensity`、`normalize`、合并参数、以及**原始请求的保留时间**；TIC 与扫描表同理）。
  同一查询重复调用会**覆盖自己**（幂等），不同查询各自成文件，不会互相覆盖。
  只影响对话内摘要的参数（`topN`、`maxInlinePeaks`）不进签名。

同名 mzML 的冲突在「旁边**没有可用** sidecar（缺失、损坏，或指向别的源数据）」时追加路径哈希。
**sidecar 是"这份 mzML 属于谁"的身份凭据，不只是缓存优化**：没有它就无从确认目标路径上那个
文件是不是本样品的产物，所以这种情况插件**既不把它当作缓存、也不覆盖它**，而是改道到带哈希的
路径并在 `warnings` 里说明。拥有 sidecar 时按本样品的缓存处理，复用时做完整性校验，校验不通过会
自动重转；sidecar 新鲜时直接采信它记录的校验结论，不再重跑厂商侧基准（Thermo 上一次要数秒）。
反过来说，**sidecar 写失败不再是无所谓的**：下一次调用会因"无法确认归属"而重新转换，
这次写失败会在 `warnings` 里报出来。

## 排错

**为什么我手工放在 `output/` 里的 mzML 没被复用？**
那份文件旁边没有本插件写的 sidecar（或它记录的是别的源数据），所以插件**无法确认它属于这次的源**。
同一采集方法的两次运行谱图数**可能相同**，按"谱数相等"判定会把
另一个样品的数据当作本样品的缓存交出去，而且返回 `status: "reused"`、`verification.matches: true`，
看不出异常。现在的做法是不复用、也不覆盖它，改道到带哈希的路径并在 `warnings` 里说明。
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
比对，给不出就降级为一条写明原因的警告（`checked: false`、`matches: null`），
既不误报成"转换被截断"，也不说成"已核对通过"。
自动复用缓存前也会做同样的校验，不一致就重新转换，而不是把可疑的 mzML 交出去。

**改了转换参数却像是没生效**
不会。复用要求缓存 mzML 的转换选项与本次请求**逐项一致**（`peakPicking`、阈值、`msLevel`、
`keepMsLevels`、`simAsSpectra`/`srmAsSpectra`），不一致就重新转换，并在 `warnings` 里写明
「已有 mzML 的转换选项与本次请求不一致（缓存：…；本次：…）」。
复用的返回体里 `filters` 回传的是**记录的真实过滤器**，不再是空列表。
更早版本写的 sidecar 若缺少这两个字段，一律按"不确定"处理并重转。

**要"只做 MS2"，该传哪个参数？**
传 `keepMsLevels=2`（谱表过滤器，真的丢掉 MS1），**不要**传 `msLevel=2`——后者只决定对哪些级数
做峰检测，MS1 会以未质心化的 profile 形式留在文件里（体积会显著增大，且可能没有警告）。
两者的区别见"配置"一节。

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
它和 `msconvert` 一起分发，正常情况下就在同一目录。若被单独删除，
转换仍会继续，只是完整性校验会退化为"未校验"并在 `warnings` 里说明。

**文件被占用或删不掉**
pymzML 的 `Reader` 会先打开文件再解析，解析失败时容易漏掉句柄并把文件锁住。
本插件在交给 pymzML 之前先判断文件开头是否像 mzML，并在所有路径上显式关闭底层句柄。

**报「当前解释器没有安装 pymzML」**
`pythonPath` 指到了没有 pymzML 的解释器，通常是 `PATH` 上的系统 `python`。
把包装进插件目录的 `.venv`，或把配置指向正确的解释器。

**重启后工具没出现**
确认 profile 的 `bundles` 里有 `dsh-ms`、profile 的 `node_modules/dsh-ms` 链接存在，
并已真正重启 `dsh web`。

## 许可

MIT

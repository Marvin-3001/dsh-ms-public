# dsh-ms

Agilent `.d` 数据到 mzML 的转换、TIC 提取与按保留时间读取质谱，作为五个工具提供给
DeepSeek Harness。

核心约定：**大数组一律落盘 CSV，只把摘要和文件路径回传给模型。** 一张质谱可能有数千个峰，
序列化成 JSON 就是几十 KB，而前 20 个峰不到 400 B，所以完整峰表、TIC 曲线、扫描表都写文件，
模型只看到点数、范围、apex 和 CSV 路径。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `ms_probe` | 不转换就读 `.d` 元数据：扫描数、RT 起止、时长、采集状态、机型、样品名；对 mzML 则给出谱图数、峰数统计与 apex。**建议第一步调用**，它返回的扫描数是后面转换核对结果的参照 |
| `ms_convert` | 调用本机 msconvert 把 `.d` 转成带索引的 mzML，并用 `.d` 自带的扫描数核对结果；已有 mzML 默认复用 |
| `ms_tic` | 提取 TIC 曲线并落盘 CSV，返回点数、RT 范围、apex 与最强点 |
| `ms_spectrum` | 读取指定保留时间的质谱：`nearest` / `apex` / `window` 三种选点方式，完整峰表落盘 CSV |
| `ms_scans` | 枚举每个保留时间点的 ms level、峰数、逐谱 TIC，完整表格落盘 CSV |

## 依赖

| 依赖 | 用途 | 说明 |
|---|---|---|
| Node.js 22.19+ 或 24+ | 插件本体 | `package.json` 的 `engines` |
| Python 3.11 + pymzML | 读 mzML | `numpy` 等由 pymzML 自行拉取 |
| ProteoWizard（`msconvert`） | `.d` → mzML | 只有转换需要；读取已有 mzML 不需要 |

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

`msconvert` 相关的参数（`peakPicking`、`msLevel`、`thresholdMode`/`thresholdValue`/`thresholdOrientation`、
`timeoutS`）是逐次调用的工具参数，不在这里配置。`msLevel` 用 msconvert 的 int_set 语法，
默认 `1-` 表示所有水平；只做 MS2 时传 `2`。

## 使用

工具调用（节选，`source` 可以是 `.d` 目录或已有 `.mzML`）：

```
ms_probe     source=C:\data\sample.d
ms_convert   source=C:\data\sample.d
ms_tic       source=C:\data\sample.d   sourceKind=spectra   topN=5
ms_spectrum  source=C:\data\sample.d   retentionTimeMin=1.25   mode=apex   mzMin=100   mzMax=1000
ms_scans     source=C:\data\sample.d   stride=10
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
```

## 输出布局

```
output/
├─ <上一级目录名>_<文件名>.mzML          # 转换产物
├─ <同名>.mzML.source.json               # 来源指纹：路径、mtime、体积、过滤器、校验结论
└─ <文件名>/                             # 该源数据的派生 CSV
   ├─ tic_chromatogram.csv | tic_spectra.csv
   ├─ spectrum_rt<保留时间>min.csv
   └─ scans.csv
```

同名冲突只在「同名的 mzML 旁边有 sidecar 且指向别的源数据」时才追加路径哈希；
其余情况按同一样品的缓存处理，复用时做完整性校验，校验不通过会自动重转。

## 排错

**找不到 msconvert**
装 ProteoWizard，或用环境变量 `MSCONVERT_PATH`、或配置 `msconvertPath` 指定。
显式给出的路径不存在时会直接报错，不会偷偷换用别的 msconvert。

**筛选之后没有任何峰**
警告里会带上该扫描点真实的 m/z 范围。筛空说明你给的窗口和这份数据实际的区间不重合
（不同仪器、不同采集方法差别很大，插件不对任何区间做预设）。照警告里的真实范围改窗口即可。

**谱图数与 `.d` 声明的扫描数不一致**
谱图数偏少说明转换被截断，会直接报错而不是静默通过；偏多通常是计数口径差异，以警告给出。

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

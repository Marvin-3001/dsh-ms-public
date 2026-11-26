---
name: ms-analysis
description: Analyze mass-spectrometry data with this plugin's tools under an explicit execution tier — T1 plugin-only (no code), T2 scripts in this plugin's own Python venv, T3 a missing package installed only after the user approves. Load before ms_probe / ms_convert / ms_tic / ms_chromatogram / ms_peaks / ms_spectrum / ms_scans / ms_eic / ms_plot, or when asked for peak detection, statistics, clustering or custom figures.
---

<!-- tier-preamble:begin -->
## 执行层级（三个插件共用同一份，逐字相同）

- **T1 保守**：只用插件工具，不写代码。派生数值（RSD、比值、聚类、峰面积）一律不做。
- **T2 就地**：用本插件自带 venv 写脚本；脚本与派生产物放工作区里新建的目录
  （如 `work/<批次>/`），不要放进 `output/`（那是插件产物的根）。
  不安装任何东西、不联网、不新建 venv。
- **T3 提权**：缺库时先说明包名/用途/落点，等用户批准；装到工作区的隔离目录，**绝不改进插件 venv**。

定层：用户点名就用；没说从 T1 开始。第一次遇到 T1 做不到的事，停下来问一句"按 T2 继续吗"。
只升不降。报告第一段写：层级、数据清单、调用序列（工具名 + 关键参数）。

升级到 T3 之前必须停：说明缺什么、为什么需要、装到哪；批准前不要重试 `pip`，也不要换包试探。
<!-- tier-preamble:end -->

## 本插件：转换与读取

本 skill 只约束本插件的九个工具；用户或项目另有约定时，以它们的为准。
本插件不做公式、判定、谱库；出现那些工具时，先加载它们各自的 skill，再调用。

**T1 能做**：`ms_probe` 看元数据 → `ms_convert` 转 mzML → `ms_tic` / `ms_chromatogram` / `ms_spectrum` / `ms_scans` / `ms_peaks` / `ms_eic` / `ms_plot` 取数与作图。
整份峰表用 `ms_peaks action=export`，**省略 `rtMin` / `rtMax` / `mzMin` / `mzMax` 就是整份文件**（固定 5 列）；一条曲线用 `ms_eic`，不要用 `ms_spectrum` 循环拼。
MRM/SRM/SIM 走 chromatogramList（`ms_chromatogram`），不走 `ms_spectrum`。

**T1 做不到**：峰检测与积分、跨针聚类/对齐、RSD 与比值、多面板图 → 升 T2。
**T1 边界**：T1 只描述单份文件；跨文件的相同/不同、共有/独有、比值都留给 T2。T1 回答只复述工具直接返回的原始数字；任何百分比/倍数都要落到 T2 脚本。报告第一段写"T1 取数 → T2 分析"，不要只写终态。

**T2 环境**：解释器 = 本插件自带 venv（`<插件目录>/.venv/Scripts/python.exe`）。
找插件目录：`cordis_inspect_query(host, Config, listConfigs, {"name": "dsh-ms"})` → 取 `entries[].id` → **仍用 `listConfigs`**，传 `{"entry": "<id>"}` → `packageDir`。
第一次只返回 `id/status`，不带 `packageDir`；`status: absent` 也要查第二次；**Config provider 没有 `getConfig`**。拿不到就停下来问用户，别用 checkout 路径代替。
可用库：numpy、matplotlib、pymzml。要 import 读取层：`PYTHONPATH=<packageDir>/python`，`from ms_reader import ...`。
**解析 mzML 用 `ms_reader`，不要自己 base64+zlib**；需要 pandas / scipy 就是 T3。

**产物**：`<stem>.mzML`、`<stem>.mzML.source.json`、`<stem>.method.json`（安捷伦）、派生 CSV 与 sidecar。
单谱 CSV 是两列 `mz,intensity`；**整份峰表是 5 列，不是两列峰表**。

**不做**：基线、积分、聚类、同位素识别、结构鉴定。

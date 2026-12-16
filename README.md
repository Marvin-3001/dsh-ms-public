# dsh-ms

`dsh-ms` 为 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 提供质谱数据转换与读取工具，
涵盖厂商原始数据到 mzML 的转换，以及 TIC、按保留时间读取谱图、EIC、`chromatogramList`、全扫描峰概览与选区导出、绘图等功能。

输入格式按**文件内容**识别，不依赖扩展名，支持安捷伦 MassHunter `.d`、Thermo `.raw` 与现有
mzML。大数组均写入 CSV 文件，工具仅返回摘要与文件路径。

## 环境要求

- **Windows**：当前验证平台。
- **DeepSeek Harness**：DSH 0.2.0-rc.2 及以上。
- **Python 3.11**：使用 `requirements.txt` 中的依赖，详见下方安装步骤。
- **ProteoWizard**：仅转换厂商原始数据时需要，须自行安装。`msconvert` 用于转换；`msaccess`
  与其同目录分发，用于获取厂商侧谱数作为校验基准。读取现有 mzML 不需要 ProteoWizard。
  可从 [ProteoWizard 下载页](https://proteowizard.sourceforge.io/download.html) 获取。

## 安装

下载或克隆本仓库，并在 DSH 插件面板中将仓库目录添加为本地插件。

插件默认使用仓库根目录下的 `.venv` 作为 Python 环境。在仓库根目录执行：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 工具

| 工具 | 功能 |
|---|---|
| `ms_probe` | 无需转换即可读取元数据（仪器型号、电离方式、样品、方法等），并报告当前环境是否具备转换条件 |
| `ms_convert` | 调用本机已安装的 `msconvert` 转换为带索引的 mzML，并与厂商侧谱数核对 |
| `ms_tic` | 提取 TIC 曲线并写入 CSV 文件 |
| `ms_chromatogram` | 读取 `chromatogramList`；MRM/SRM 与 SIM 的 transition 位于此处 |
| `ms_spectrum` | 读取指定保留时间的质谱图 |
| `ms_scans` | 生成逐扫描表，包含 MS 级数、峰数、母离子与扫描条件 |
| `ms_peaks` | 生成全扫描 × 全峰概览，并按选区导出 |
| `ms_eic` | 提取单个离子的 EIC |
| `ms_plot` | 将已计算的 TIC 曲线或质谱图绘制为图片 |

## 配置

配置定义在包内的 `cordis.patch.yml` 中。在 profile 的 `cordis.patch.yml` 中使用 `- id: ms`
覆盖时，**会整体替换该条目的 `config`**，因此仍需使用的键必须全部写出。

| 键 | 说明 |
|---|---|
| `pythonPath` | Python 解释器路径。默认使用本仓库的 `.venv`；未找到时回退到 `PATH` 中的 `python`。显式指定且路径不存在时，插件加载阶段会报错 |
| `outputDir` | 输出根目录。默认是调用会话工作区的 `output/dsh-ms`；传入的值即作为输出根目录，插件不会再追加子目录 |
| `msconvertPath` | `msconvert` 可执行文件路径。留空时依次检查 `MSCONVERT_PATH`、`PATH` 及 ProteoWizard 默认安装目录 |

其余配置项（`graceMs`、`requestTimeoutMs`）见 `cordis.patch.yml` 中的注释。转换相关参数
（`msLevel`、`keepMsLevels`、`peakPicking`、`threshold*`、`simAsSpectra`、`srmAsSpectra`、
`timeoutS`）为每次工具调用的参数，详见各工具的参数定义。

> [!WARNING]
> 转换依赖本机安装的 ProteoWizard（`msconvert`），本插件不下载或分发该软件。转换完整性以
> 厂商侧谱数为基准核对；无法取得基准时，结果会明确标注为“未校验”。

## 许可

本仓库代码采用 MIT 许可证（见 [LICENSE](LICENSE)）。该许可证仅适用于本仓库代码，不包含也不
分发 ProteoWizard、厂商采集软件或任何仪器数据。

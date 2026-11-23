/**
 * The model-facing tools this plugin contributes.
 *
 * Each tool is thin: it validates what the schema DSL cannot express, delegates to
 * the Python worker, and renders the canonical value compactly. Every tool that
 * could return thousands of numbers writes them to a CSV and returns the path
 * plus a bounded summary, because one spectrum can carry thousands of peaks — tens
 * of kilobytes of JSON — while its top-20 peaks are a few hundred bytes.
 *
 * @module dsh-ms/tools
 */

import { isAbsolute, join, resolve } from 'node:path'

import { defineTool } from '@deepseek-ai/dsh-tools'

/** Registered name of the metadata probe tool. */
export const PROBE_TOOL_NAME = 'ms_probe'

/** Registered name of the conversion tool. */
export const CONVERT_TOOL_NAME = 'ms_convert'

/** Registered name of the TIC tool. */
export const TIC_TOOL_NAME = 'ms_tic'

/** Registered name of the chromatogram-list tool. */
export const CHROMATOGRAM_TOOL_NAME = 'ms_chromatogram'

/** Registered name of the spectrum tool. */
export const SPECTRUM_TOOL_NAME = 'ms_spectrum'

/** Registered name of the scan enumeration tool. */
export const SCANS_TOOL_NAME = 'ms_scans'

/** Registered name of the extracted-ion chromatogram tool. */
export const EIC_TOOL_NAME = 'ms_eic'

/** Registered name of the peak overview / region export tool. */
export const PEAKS_TOOL_NAME = 'ms_peaks'

/** Registered name of the plotting tool. */
export const PLOT_TOOL_NAME = 'ms_plot'

/** Cap on the rendered JSON so one call cannot flood the model's context. */
const MAX_RENDER_CHARS = 7000

/**
 * Where this plugin's artifacts land: `<session workspace>/output/dsh-ms`.
 *
 * The value a caller passes as `outputDir` IS this plugin's artifact root; the plugin never
 * appends its own name a second time, and it never writes outside the directory it was given.
 */
const OUTPUT_ROOT_NAME = 'output'
const OUTPUT_SUBDIR = 'dsh-ms'

/**
 * This plugin's default output directory inside one session workspace.
 * @param {string} workspace - the session workspace.
 * @returns {string} an absolute directory (not guaranteed to exist).
 */
function pluginOutputDir(workspace) {
  return join(workspace, OUTPUT_ROOT_NAME, OUTPUT_SUBDIR)
}

/**
 * Reject the empty and whitespace-only paths the parameter schema cannot express.
 * @param {string} value - the candidate path.
 * @param {string} tool - the tool name, for the message.
 * @returns {string} the trimmed path.
 */
function requirePath(value, tool) {
  const trimmed = value.trim()
  if (trimmed.length === 0) {
    throw new Error(`${tool} needs a non-empty path.`)
  }
  return trimmed
}

/**
 * Drop whole keys (or array tails) until the value fits, so the model always gets **valid JSON**.
 *
 * Slicing the serialized text instead would cut inside a string: the model then cannot parse the
 * result at all, and every key after the cut silently disappears. Dropping whole keys keeps the
 * payload parseable and lets the caller name exactly what was left out.
 *
 * @param {unknown} value - the canonical value.
 * @param {number} limit - the compact-JSON budget for the body.
 * @returns {{value: unknown, omitted: string[]}} the shrunk value and the dropped keys/indices.
 */
function shrinkToFit(value, limit) {
  if (JSON.stringify(value).length <= limit) {
    return { value, omitted: [] }
  }
  if (Array.isArray(value)) {
    const kept = value.slice()
    const omitted = []
    while (kept.length > 0 && JSON.stringify(kept).length > limit) {
      kept.pop()
      omitted.push(`[${kept.length}]`)
    }
    return { value: kept, omitted }
  }
  if (value && typeof value === 'object') {
    const kept = { ...value }
    const omitted = []
    const bySize = Object.entries(kept)
      .map(([key, entry]) => [key, JSON.stringify(entry)?.length ?? 0])
      .sort((a, b) => b[1] - a[1])
    for (const [key] of bySize) {
      if (JSON.stringify(kept).length <= limit) break
      delete kept[key]
      omitted.push(key)
    }
    return { value: kept, omitted }
  }
  return { value: null, omitted: ['(value)'] }
}

/**
 * Render one worker value as a headline plus bounded JSON.
 * @param {string} headline - one line summarizing the result.
 * @param {unknown} value - the canonical value.
 * @returns {Array<{type: 'text', text: string}>} one text content block.
 */
function renderValue(headline, value) {
  const pretty = JSON.stringify(value, null, 2)
  if (pretty.length <= MAX_RENDER_CHARS) {
    return [{ type: 'text', text: `${headline}\n${pretty}` }]
  }
  // 美化版放不下时先试**紧凑**版：缩进只是排版，不该让一份本来就放得下的载荷被截断。
  const compact = JSON.stringify(value)
  if (compact.length <= MAX_RENDER_CHARS) {
    return [{ type: 'text', text: `${headline}\n${compact}` }]
  }
  const { value: kept, omitted } = shrinkToFit(value, MAX_RENDER_CHARS)
  const note = `... truncated (${compact.length} chars total); omitted ${omitted.length} key(s): `
    + `${omitted.join(', ')}. Narrow the request to see the rest.`
  return [{ type: 'text', text: `${headline}\n${JSON.stringify(kept)}\n${note}` }]
}

/** Shared parameter: which file to work on. */
const SOURCE_PARAMETER = {
  type: 'string',
  required: true,
  description:
    'Absolute path to a vendor raw file (an Agilent .d data directory, or a Thermo .raw file) or an '
      + 'existing .mzML file. The format is detected from the content, not the extension — both Thermo '
      + 'and Waters use ".raw", so a wrong guess here would be silent. Vendor raw data is converted on '
      + 'demand and the mzML is cached.',
}

/** Shared parameter: where to put mzML and CSV output. */
const OUTPUT_DIR_PARAMETER = {
  type: 'string',
  description:
    "Directory for the mzML and derived CSV files. Defaults to the calling session's workspace, "
      + 'under output/dsh-ms, so files land in the workspace the conversation belongs to; a '
      + 'relative path is resolved against that workspace. Pass an absolute path to put them '
      + 'somewhere else.',
}

/**
 * The calling session's workspace directory, when the call has one.
 * @param {object} exec - the tool execution identity.
 * @returns {string|undefined} the session workspace, or undefined outside a session.
 */
function sessionWorkspace(exec) {
  const cwd = exec?.agent?.session?.header?.cwd
  return typeof cwd === 'string' && cwd.length > 0 ? cwd : undefined
}

/**
 * Resolve where one call should write, if the caller named a directory.
 * @param {string} value - the caller's `outputDir`.
 * @param {object} exec - the tool execution identity.
 * @returns {string} an absolute directory, or the value unchanged when it cannot be anchored.
 */
function anchorToWorkspace(value, exec) {
  const workspace = sessionWorkspace(exec)
  if (workspace !== undefined && !isAbsolute(value)) return resolve(workspace, value)
  return value
}

/**
 * Decide the output directory argument for one call.
 *
 * Precedence: an explicit call argument, then a directory the deployment pinned in
 * plugin config, then `<session workspace>/output/dsh-ms`. The last fallback is to send
 * nothing at all, which leaves the worker's own default in charge — that is
 * `<its working directory>/output/dsh-ms`, and it only happens when a call runs outside
 * any session.
 *
 * @param {Record<string, unknown>} args - validated tool arguments.
 * @param {object} exec - the tool execution identity.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned directory.
 * @returns {Record<string, string>} the argument fragment to forward, possibly empty.
 */
function outputDirArg(args, exec, configuredOutputDir) {
  if (typeof args.outputDir === 'string') {
    return { outputDir: anchorToWorkspace(args.outputDir, exec) }
  }
  if (configuredOutputDir !== undefined) return { outputDir: configuredOutputDir }
  const workspace = sessionWorkspace(exec)
  return workspace === undefined ? {} : { outputDir: pluginOutputDir(workspace) }
}

/** Shared conversion parameters, reused by every tool that may convert. */
const CONVERSION_PARAMETERS = {
  peakPicking: {
    type: 'string',
    enum: ['vendor', 'cwt', 'true', 'none'],
    description:
      "How peaks are picked: 'vendor' uses the vendor DLL centroiding (the instrument's own notion of a "
      + "peak), 'cwt' uses ProteoWizard's wavelet algorithm (no vendor DLL involved). Default 'vendor'. "
      + "'true' is a legacy alias kept for compatibility; msconvert documents only vendor and cwt. The "
      + 'vendor algorithm must be the first filter, which this plugin always arranges. '
      + "'none' skips peak picking entirely and keeps the profile points as they were acquired: the "
      + 'mzML and every derived CSV can grow by an order of magnitude, and the library search and '
      + "candidate judging downstream expect centroided peaks. With 'none' the `msLevel` parameter is "
      + 'refused rather than ignored — it only chooses which levels get centroided.',
  },
  thresholdMode: {
    type: 'string',
    enum: ['absolute', 'relative'],
    description:
      'Optional intensity threshold. Must be given together with thresholdValue. Use it when vendor '
      + 'picking returns more peaks per scan than you need.',
  },
  thresholdValue: {
    type: 'number',
    description: 'Threshold intensity, paired with thresholdMode.',
  },
  thresholdOrientation: {
    type: 'string',
    enum: ['most-intense', 'least-intense'],
    description:
      "Threshold direction. Default 'most-intense'. Always sent explicitly because msconvert "
      + 'silently writes no file at all when this token is missing.',
  },
  msLevel: {
    type: 'string',
    description:
      "Which ms levels get PEAK PICKING (centroiding), as an msconvert int_set: '1-' for every level "
      + "(the default), '2' for MS2 only, '2-' for MS2 and above. This does NOT decide which spectra "
      + 'are written: levels it does not cover are still written, left UNCENTROIDED (profile), so the '
      + "file can grow by an order of magnitude (measured: 56 spectra kept, 0.67 MB -> 23.57 MB). "
      + 'To actually drop levels, use keepMsLevels. With peakPicking=\'none\' this parameter is '
      + 'refused, since nothing is being centroided.',
  },
  keepMsLevels: {
    type: 'string',
    description:
      'Keep ONLY spectra at these ms levels, as an msconvert int_set (e.g. "2" for MS2 only, "1,2", '
      + '"2-"). This is a spectrum-list filter, distinct from msLevel: msLevel only chooses what gets '
      + 'centroided, while this really removes spectra. Because the spectrum count drops, the '
      + 'completeness check cannot compare against the vendor TOTAL: when the vendor gives no per-level '
      + 'baseline the conversion is reported as unverified (with a warning naming this parameter) '
      + 'rather than as a truncated conversion. Omit to keep every level.',
  },
  simAsSpectra: {
    type: 'boolean',
    description:
      'Thermo only. Selected-ion-monitoring data is stored as chromatograms, so without this it is '
      + 'absent from the mzML entirely. Default false. Turn it on when the raw file contains SIM scans.',
  },
  srmAsSpectra: {
    type: 'boolean',
    description:
      'Thermo only, same as simAsSpectra but for SRM/PRM transitions. Default false.',
  },
  msconvertPath: {
    type: 'string',
    description: 'Explicit msconvert executable. Omit to search PATH, MSCONVERT_PATH, and ProteoWizard installs.',
  },
  timeoutS: {
    type: 'number',
    description: 'Conversion timeout in seconds. Default 1800.',
  },
}

/**
 * Pull conversion parameters out of validated arguments.
 * @param {Record<string, unknown>} args - validated tool arguments.
 * @returns {Record<string, unknown>} worker-ready conversion options.
 */
function conversionArgs(args) {
  const mapped = {}
  for (const key of Object.keys(CONVERSION_PARAMETERS)) {
    if (args[key] !== undefined) mapped[key] = args[key]
  }
  return mapped
}

/**
 * The MS1 scan range a probe payload declares, or null when it declares none.
 *
 * Two shapes carry the same fact: `summary` depth keeps it flattened as
 * `method.summary.scanRangeMz`, `full` depth keeps the per-segment list
 * (`method.ms.experiments[].scan.rangeMz`). Both are read so the headline does not
 * silently lose the range when the caller asks for `full`.
 *
 * A per-segment list whose segments disagree yields **null**, not the first one: the
 * headline cannot show per-segment values, and a single number taken from one segment
 * would state something that is not true of the acquisition.
 *
 * @param {Record<string, any>} value - the probe result.
 * @returns {number[] | null} `[low, high]`, or null.
 */
function declaredScanRange(value) {
  const flattened = value.method?.summary?.scanRangeMz
  if (Array.isArray(flattened) && flattened.length === 2) return flattened
  const experiments = value.method?.ms?.experiments
  if (!Array.isArray(experiments)) return null
  const ranges = experiments
    .map((item) => item?.scan?.rangeMz)
    .filter((item) => Array.isArray(item) && item.length === 2)
  if (ranges.length === 0) return null
  const [first] = ranges
  const agree = ranges.every((item) => item[0] === first[0] && item[1] === first[1])
  return agree ? first : null
}

/**
 * One phrase for "what m/z range this acquisition covers" (empty when it declares none).
 *
 * The method states the requested range; an mzML states the union of its scan windows.
 * Rounded to one decimal on purpose: the headline is a glance, and the exact value stays
 * in the payload (`method.summary.scanRangeMz` / `mzRange`).
 *
 * @param {Record<string, any>} value - the probe result.
 * @returns {string} e.g. "m/z 50..1000", or ''.
 */
function mzRangeLabel(value) {
  const range = declaredScanRange(value) ?? value.mzRange
  if (!Array.isArray(range) || range.length !== 2) return ''
  const [low, high] = range
  if (!Number.isFinite(low) || !Number.isFinite(high)) return ''
  const round = (amount) => Math.round(amount * 10) / 10
  return `m/z ${round(low)}..${round(high)}`
}

/**
 * One-line summary of a probe payload, which differs by source kind.
 * @param {Record<string, any>} value - the probe result.
 * @returns {string} a headline for the rendered text.
 */
function probeHeadline(value) {
  const acquisition = value.acquisition ?? {}
  const model = acquisition.instrumentModel
  const ionization = Array.isArray(acquisition.ionization) ? acquisition.ionization[0] : null
  // 机型 + 电离方式：两者都有才写成 "Model (ionization)"，缺一个就只写有的那个。
  const identity = model ? `${model}${ionization ? ` (${ionization})` : ''}` : ''
  const range = mzRangeLabel(value)
  if (value.kind === 'agilent-d') {
    const parts = [
      `${value.name}: ${value.scans ?? '?'} scans, ${value.rtStartMin ?? '?'}..${value.rtEndMin ?? '?'} min`,
      `status ${value.acqStatus}`,
    ]
    if (identity) parts.push(identity)
    if (range) parts.push(range)
    parts.push(`${value.sizeMb} MB`)
    return parts.join(', ')
  }
  if (value.kind === 'thermo-raw') {
    // 厂商摘要里没有 MS1、时间轴又是 0–0 时，`ms1Count ?? '?'` 会渲染成 "? MS1 spectra"——
    // 读起来像"没读到"，而真实情况是这份数据本来就没有 MS1。此时改报推断出的采集模式。
    const content = value.acquisitionMode
      ? value.acquisitionMode
      : `${value.ms1Count ?? '?'} MS1 spectra`
    // 与另外两支共用 `acquisition`：平铺的 `model`/`serialNumber` 只在旧载荷里才有，
    // 收旧键（D6）时这条不能跟着失效；电离也一并带上，否则同一台仪器在标题里少一项。
    const modelLabel = identity || value.model || ''
    const serial = acquisition.instrumentSerial ?? value.serialNumber ?? '?'
    const vendor = acquisition.vendor ?? value.vendor ?? 'Thermo'
    return `${value.name}: ${vendor} ${modelLabel} `
      + `(serial ${serial}), ${content}, `
      + `${value.rtStartMin ?? '?'}..${value.rtEndMin ?? '?'} min, ${value.sizeMb} MB`
  }
  // mzML：0 张谱是一种**正常**形状（MRM/SIM 的产物只有 chromatogramList），
  // 所以标题必须同时给出两个计数，别让"0 spectra"独自读起来像坏文件。
  const chromatograms = value.chromatogramCount === undefined || value.chromatogramCount === null
    ? 'chromatograms not counted'
    : `${value.chromatogramCount} chromatogram${value.chromatogramCount === 1 ? '' : 's'}`
  if (value.spectrumCount === 0) {
    const kind = value.dataKind === 'chromatogram-only'
      ? ' (chromatogram-only mzML)'
      : value.dataKind === 'empty'
        ? ' (no spectra, no chromatograms)'
        : ''
    return `0 spectra, ${chromatograms}${kind}, ${value.sizeMb} MB`
  }
  return `${value.spectrumCount} spectra, ${chromatograms}, `
    + `${value.rtStartMin}..${value.rtEndMin} min${range ? `, ${range}` : ''}`
    + `${identity ? `, ${identity}` : ''}`
}

/**
 * Build the metadata probe tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function probeTool(bridge, configuredOutputDir) {
  return defineTool({
    name: PROBE_TOOL_NAME,
    description:
      'Report what a vendor raw acquisition contains WITHOUT converting it. Every input type returns '
      + 'an `acquisition` block with whatever the file itself records: instrument model, serial number, '
      + 'ionization, analyzers, detector, software, sample, acquisition time, the file content the vendor '
      + 'declared (`centroid`/`profile` and `msLevelsDeclared`, so "does this contain MS2" is answerable '
      + 'before conversion), and for mzML the source files (a directory they all share is reported once '
      + 'as `sourceFilesLocation`) and the data-processing steps. Agilent .d: '
      + 'scan count, retention-time range, acquisition status, `sequenceStatus` (absent/empty/parsed/'
      + 'unparsable) with the injection volume and sample type normalized to `injectionVolumeUl`/'
      + '`sampleType` (falling back to sample_info.xml when sequence.xml is missing), the device '
      + 'list (serial, firmware, and for LC-MS the LC modules too), and a `method` block: LC flow and '
      + 'gradient, stop time, column temperature, autosampler settings, the sha256 of every method file '
      + 'under `AcqData/<method name>.m/` (`method.status` is parsed/partial/missing/unsupported/'
      + 'unparsed, so "the method could not be read" never looks like "there is no method"), and the '
      + 'method report — `method.ms` with `experiments[]` (one per acquisition mode and time segment, '
      + 'each with its own scan range, MS/MS range and collision energy) plus `method.identity`; '
      + '`method.summary` carries the MS1 scan range and scan rate — as a single value only when every '
      + 'segment agrees on it, otherwise as `scanRangeMzBySegment`; '
      + '`method.msStatus` says whether that half was read. GC data instead carries a `gc` block '
      + '(ion source, MS instrument and tune file from the GC method; `method.gcStatus`). Thermo .raw: '
      + 'instrument model, serial number, acquisition timestamp, MS1 spectrum count, the retention-time '
      + 'range, and the profile points per scan. A Thermo summary that reports no MS1 spectra together '
      + 'with a 0–0 retention-time range is reported as an SRM/MRM acquisition: the result then carries '
      + '`acquisitionMode` and a warning pointing at the chromatogram route (`ms_chromatogram` / '
      + '`ms_tic`), because such an acquisition writes every transition as a chromatogram and leaves '
      + 'one-peak spectra. For a .mzML file it reports the file header metadata plus spectrum count, RT '
      + 'range, peak-count statistics, the m/z range covered by the scan windows, and the apex. Either '
      + 'way it also says whether a cached mzML '
      + 'already exists. For Agilent .d and Thermo .raw the result also carries a conversion block: '
      + 'whether this machine can convert at all, which msconvert it would use, and why not when it '
      + 'cannot — so a machine without msconvert is visible before any peak is requested. Reading this '
      + 'metadata needs no msconvert for an Agilent .d; Thermo .raw needs msaccess. Call this first: the '
      + 'vendor-side spectrum count it returns is the reference the conversion result is checked against.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      metadataDepth: {
        type: 'string',
        enum: ['summary', 'full'],
        description:
          'How much of the acquisition metadata to return. "summary" (default) keeps the identifying '
          + 'fields and reports device / source-file / sample-field counts; the method summary it keeps '
          + 'carries flow, gradient, column temperature, injection volume, polarity, collision energy, '
          + 'and the MS1 scan range and scan rate. "full" expands the device list and all sample fields '
          + '(still bounded, with an omitted count).',
      },
      levels: {
        type: 'boolean',
        description:
          'Also report `spectrumCounts` (per MS level). For Thermo this runs an extra vendor-side pass '
          + 'that costs several seconds on a large file, so it is off by default; mzML and Agilent take '
          + 'it from the index / the time-segment table.',
      },
      deep: {
        type: 'boolean',
        description:
          'mzML only: read a sample of the spectra for peak counts and the apex (default true). Set '
          + 'false for an index-only summary when only the header metadata is needed.',
      },
      redactPaths: {
        type: 'boolean',
        description:
          'Replace local paths in the sample-data fields (`sample` / `sampleFields` / '
          + '`sourceFilesLocation`) with `<redacted:file name>` (default true), so a result can be '
          + 'quoted or published. Workflow paths (`path` / `outputDir` / `cachedMzml.path`) are left '
          + 'intact because the next tool call needs them. Set false only when debugging on this machine.',
      },
      msconvertPath: CONVERSION_PARAMETERS.msconvertPath,
      timeoutS: {
        type: 'number',
        description:
          'Timeout in seconds for the vendor-side metadata calls (msaccess). Defaults to the '
          + 'deployment setting.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => renderValue(probeHeadline(value), value),
    },
    execute: (args, exec) => bridge.probe(
      {
        source: requirePath(args.source, PROBE_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.metadataDepth === undefined ? {} : { metadataDepth: args.metadataDepth },
        ...args.levels === undefined ? {} : { levels: args.levels },
        ...args.deep === undefined ? {} : { deep: args.deep },
        ...args.redactPaths === undefined ? {} : { redactPaths: args.redactPaths },
        ...args.timeoutS === undefined ? {} : { timeoutS: args.timeoutS },
        ...args.msconvertPath === undefined ? {} : { msconvertPath: args.msconvertPath },
      },
      exec.signal,
    ),
  })
}

/**
 * Build the conversion tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function convertTool(bridge, configuredOutputDir) {
  return defineTool({
    name: CONVERT_TOOL_NAME,
    description:
      'Convert vendor raw data into an indexed mzML that Python can read, using the local ProteoWizard '
      + 'msconvert. Requires msconvert on this machine: it is located from the explicit path, '
      + 'MSCONVERT_PATH, PATH, or a standard ProteoWizard install directory. A path given explicitly must '
      + 'exist — it is never silently replaced by another copy, so a pinned version either works or fails. '
      + 'Accepts an Agilent .d directory or a Thermo .raw file; the format is detected from '
      + 'the content. Reports the output path, size, elapsed time, the exact command, and a verification '
      + 'block that compares the mzML spectrum count against the VENDOR-SIDE count — MSTS.xml for Agilent, '
      + 'msaccess spectrum_table for everything else — so a truncated conversion is reported instead of '
      + 'silently accepted. The verification block also counts what the product actually contains '
      + '(spectra AND chromatograms): a product with neither is an error (NO_DATA_PRODUCED); a '
      + 'chromatogram-only product is legal for MRM/SIM and is reported as "0 spectra, N chromatograms" '
      + 'rather than as an empty file; and asking for spectra (srmAsSpectra / simAsSpectra / keepMsLevels) '
      + 'while the product has none is an error naming that switch (SPECTRA_REQUESTED_BUT_NONE). When the '
      + 'vendor-side per-level baseline shows that the requested ms level does not exist in the data at '
      + 'all, that error quotes the baseline (the requested level plus the levels the vendor reported) '
      + 'instead of only the generic advice about the switch. An '
      + 'existing mzML is reused only when it was made with the SAME conversion '
      + 'options; changing peakPicking, a threshold, msLevel or a SIM/SRM switch forces a fresh conversion '
      + 'and says so in warnings, because a cached file made with other options is not the answer to this '
      + 'request. Set overwrite=true to force a fresh conversion regardless. For an Agilent .d it also '
      + 'writes `<stem>.method.json` beside the mzML and reports `methodJsonPath`: mzML carries no LC '
      + 'method, so that snapshot is what keeps the gradient / column / autosampler record with the '
      + 'converted file.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      overwrite: {
        type: 'boolean',
        description:
          'Re-convert even when a cached mzML exists. Default false. Not needed merely because a '
          + 'conversion option changed: a mismatch with the cache already triggers a fresh conversion.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const verification = value.verification ?? {}
        // checked === false 时**不要**报 "expected vs found"：那是"没核对"，不是"少了几张"。
        // 实测踩点：keepMsLevels 让谱数有意变少（56 -> 45）时，标题写着
        // "scans expected 56, found 45"，读起来像转换被截断——与 warnings 和
        // verification.checked 自相矛盾。厂商侧给不出基准时同理。
        const completeness = verification.checked === false
          ? '; completeness not checked'
          : `; scans expected ${verification.expectedScans}, found ${verification.actualScans}`
        // 0 张谱是**要写在标题上**的：MRM/SIM 的产物是合法的，但只有"0 谱 + N 色谱图"
        // 两个数一起出现，读者才不会把它当成空文件。
        const product = verification.product ?? {}
        const productNote = product.spectra !== 0
          ? ''
          : `; 0 spectra, ${product.chromatograms === undefined || product.chromatograms === null
            ? 'chromatogram count unknown'
            : `${product.chromatograms} chromatogram${product.chromatograms === 1 ? '' : 's'}`}`
        return renderValue(
          value.status === 'converted'
            ? `Converted to ${value.mzmlPath} (${value.sizeMb} MB in ${value.elapsedS}s${completeness}${productNote})`
            : `mzML at ${value.mzmlPath} (${value.status}${productNote})`,
          value,
        )
      },
    },
    execute: (args, exec) => bridge.convert(
      {
        source: requirePath(args.source, CONVERT_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.overwrite === undefined ? {} : { overwrite: args.overwrite },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Build the TIC tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function ticTool(bridge, configuredOutputDir) {
  return defineTool({
    name: TIC_TOOL_NAME,
    description:
      'Extract the total-ion-current curve and write the full curve to CSV. Returns the point count, RT '
      + "range, apex RT and intensity, the strongest points, and the CSV path. The mzML carries two "
      + "different TICs — the instrument's own chromatogram and the sum of the exported peak lists — and "
      + 'they can differ by more than an order of magnitude, so the response reports both (ticComparison) '
      + "and you choose with sourceKind: 'chromatogram' to match the instrument software, 'spectra' to "
      + 'match the peak tables you will read next.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      sourceKind: {
        type: 'string',
        enum: ['chromatogram', 'spectra'],
        description: "Which TIC to use. Default 'chromatogram' (the vendor TIC stored in the mzML).",
      },
      mzMin: {
        type: 'number',
        description: "Only sum signal above this m/z when sourceKind is 'spectra'.",
      },
      mzMax: {
        type: 'number',
        description: "Only sum signal below this m/z when sourceKind is 'spectra'.",
      },
      compare: {
        type: 'boolean',
        description: 'Include the comparison of both TIC sources. Default true.',
      },
      topN: {
        type: 'integer',
        description: 'How many of the most intense points to return inline. Default 10.',
      },
      writeCsv: {
        type: 'boolean',
        description: 'Write the full curve to CSV. Default true.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => renderValue(
        `TIC (${value.source}): ${value.pointCount} points, ${value.rtStartMin}..${value.rtEndMin} min, `
        + `apex ${value.apexRetentionTimeMin} min`,
        value,
      ),
    },
    execute: (args, exec) => bridge.tic(
      {
        source: requirePath(args.source, TIC_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.sourceKind === undefined ? {} : { sourceKind: args.sourceKind },
        ...args.mzMin === undefined ? {} : { mzMin: args.mzMin },
        ...args.mzMax === undefined ? {} : { mzMax: args.mzMax },
        ...args.compare === undefined ? {} : { compare: args.compare },
        ...args.topN === undefined ? {} : { topN: args.topN },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Build the chromatogram tool.
 *
 * MRM/SRM and SIM acquisitions write each transition as one chromatogram, so a
 * spectrum holds a single point; the transition dimension (Q1/Q3/CE) lives here
 * and nowhere else. This tool is also the reason a mzML with zero spectra is
 * still readable: such a file is complete, it just has no spectrumList.
 *
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function chromatogramTool(bridge, configuredOutputDir) {
  return defineTool({
    name: CHROMATOGRAM_TOOL_NAME,
    description:
      'Read the mzML chromatogramList — the route MRM/SRM and SIM data actually use. Each entry is one '
      + 'chromatogram with its own Q1 (precursor), Q3 (product) and collision energy when the file records '
      + 'them, plus the intensity unit of its y axis. mode="list" (the default) returns a bounded '
      + 'catalogue and writes the complete table to CSV; mode="get" writes one curve to CSV and returns '
      + 'its metadata plus the strongest points. Use this instead of ms_spectrum/ms_eic when the file has '
      + 'zero spectra: a chromatogram-only mzML is complete, its transitions are simply not spectra. Do '
      + 'NOT add intensities across chromatograms — they can be different physical quantities (MS data is '
      + 'detector counts, a pump trace is pascal).',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      mode: {
        type: 'string',
        enum: ['list', 'get'],
        description: "What to do: 'list' (default) returns the catalogue, 'get' returns one curve.",
      },
      chromatogramId: {
        type: 'string',
        description:
          "Which chromatogram to read (mode='get'), by its exact id — for example 'SRM SIC 87,46'. "
          + 'The match is exact, not fuzzy: two transitions of the same precursor differ only in Q3.',
      },
      chromatogramIndex: {
        type: 'integer',
        description:
          "Which chromatogram to read (mode='get'), by its 0-based index. Give either this or "
          + 'chromatogramId, not both.',
      },
      limit: {
        type: 'integer',
        description:
          'How many catalogue entries to return inline (mode=list). Default 20 — the rendered payload is '
          + 'capped at ~7000 characters, so a larger list is truncated mid-JSON. The complete table is '
          + 'always in the CSV, and entriesOmitted says how many were held back.',
      },
      topN: {
        type: 'integer',
        description:
          'How many of the strongest points to return inline (mode=get). Default 5; the complete curve '
          + 'is always in the CSV.',
      },
      writeCsv: {
        type: 'boolean',
        description: 'Write the catalogue or the curve to CSV. Default true.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => (value.mode === 'get'
        ? renderValue(
          `Chromatogram '${value.id}' (${value.type ?? 'untyped'}): ${value.points} points, `
            + `${value.rtStartMin}..${value.rtEndMin} min, apex ${value.apexRetentionTimeMin} min`,
          value,
        )
        : renderValue(
          `Chromatograms: ${value.chromatogramCount} total in a file with ${value.spectrumCount} spectra`
            + `, ${Array.isArray(value.entries) ? value.entries.length : 0} shown`,
          value,
        )),
    },
    execute: (args, exec) => bridge.chromatogram(
      {
        source: requirePath(args.source, CHROMATOGRAM_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.mode === undefined ? {} : { mode: args.mode },
        ...args.chromatogramId === undefined ? {} : { chromatogramId: args.chromatogramId },
        ...args.chromatogramIndex === undefined ? {} : { chromatogramIndex: args.chromatogramIndex },
        ...args.limit === undefined ? {} : { limit: args.limit },
        ...args.topN === undefined ? {} : { topN: args.topN },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Build the extracted-ion chromatogram tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function eicTool(bridge, configuredOutputDir) {
  return defineTool({
    name: EIC_TOOL_NAME,
    description:
      'Extract the extracted-ion chromatogram (EIC) of ONE ion: the intensity inside one m/z window at '
      + 'every retention time, written to a 9-column CSV plus a query sidecar. Give the center as `mz` '
      + 'and the window as either `ppm` (default 10, for high-resolution data) or `tolDa` (absolute, for '
      + 'nominal-mass/unit-resolution data). Only one ms level contributes to the curve: name it with '
      + '`scanMsLevel` when the file holds more than one, otherwise the call is refused instead of '
      + 'summing MS1 with MS2. An empty curve comes back with a finding that reports how far the nearest '
      + 'peak is, so "the window is wrong" is never reported as "nothing was detected". The returned '
      + '`rtAxisDigest` identifies the retention-time axis: calling this once per ion with the same '
      + '`scanMsLevel`/`rtMin`/`rtMax`/`stride` yields the same digest and the curves are then directly '
      + 'comparable point by point (never align two different digests by interpolation). No peak areas, '
      + 'no baselines, no plotting.',
    parameters: {
      source: SOURCE_PARAMETER,
      mz: {
        type: 'number',
        required: true,
        description: 'Center m/z of the ion, in Th.',
      },
      outputDir: OUTPUT_DIR_PARAMETER,
      ppm: {
        type: 'number',
        description:
          'Relative tolerance in ppm: the window is mz +/- mz*ppm*1e-6. Default 10. Do not use the '
          + 'default on nominal-mass/unit-resolution data (for example GC-EI): there a 10 ppm window is '
          + 'far narrower than the spacing between peaks, so it catches nothing — measured on a real '
          + 'GC-EI file, 1-200 ppm all gave the identical curve and 93.6% of the scans had no peak in '
          + 'the window. Give `tolDa` instead on such data.',
      },
      tolDa: {
        type: 'number',
        description:
          'Absolute tolerance in Da: the window is mz +/- tolDa. Overrides the default ppm. Give either '
          + 'ppm or tolDa, never both.',
      },
      label: {
        type: 'string',
        description:
          'Name of this curve, used in the CSV, the sidecar and the file name. Defaults to the m/z, '
          + 'for example "mz100.05".',
      },
      scanMsLevel: {
        type: 'integer',
        description:
          'Which ms level contributes, as an integer level (1 = MS1, 2 = MS2). This is NOT the '
          + 'conversion parameter of the same family: it centroids nothing and takes no int_set such as '
          + '"2-". Omit it and the level is chosen automatically when the file has exactly one; if the '
          + 'file has several levels the call is refused rather than summing them. 0 and negative values '
          + 'are refused — there is no "all levels" mode.',
      },
      combine: {
        type: 'string',
        enum: ['sum', 'max'],
        description:
          "How one scan's intensity is reduced when the window holds several peaks: 'sum' adds them "
          + "(the classic EIC definition, default), 'max' takes the tallest one. The two differ only "
          + 'when a scan has more than one peak inside the window; running both is a way to check '
          + 'whether a wide window is pulling in foreign peaks.',
      },
      rtMin: {
        type: 'number',
        description: 'Keep only scans at or after this retention time (minutes, inclusive).',
      },
      rtMax: {
        type: 'number',
        description: 'Keep only scans at or before this retention time (minutes, inclusive).',
      },
      stride: {
        type: 'integer',
        description:
          'Take every Nth scan of those that pass the filters. Default 1. A value above 1 decimates '
          + 'the curve and is reported as a finding, because the apex can then fall between the kept '
          + 'points.',
      },
      topN: {
        type: 'integer',
        description:
          'How many of the strongest points to return inline. Default 5; the complete curve is always '
          + 'in the CSV.',
      },
      writeCsv: {
        type: 'boolean',
        description: 'Write the full curve and its query sidecar. Default true.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const query = value.query ?? {}
        const apex = value.apexRetentionTimeMin == null
          ? 'no point above zero (see findings)'
          : `apex ${value.apexRetentionTimeMin} min`
        return renderValue(
          `EIC ${query.label} (m/z ${query.mz}, msLevel ${query.scanMsLevel}): `
          + `${value.pointCount} points, ${value.rtStartMin}..${value.rtEndMin} min, ${apex}, `
          + `${(value.findings ?? []).length} finding(s)`,
          value,
        )
      },
    },
    execute: (args, exec) => bridge.eic(
      {
        source: requirePath(args.source, EIC_TOOL_NAME),
        mz: args.mz,
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.ppm === undefined ? {} : { ppm: args.ppm },
        ...args.tolDa === undefined ? {} : { tolDa: args.tolDa },
        ...args.label === undefined ? {} : { label: args.label },
        ...args.scanMsLevel === undefined ? {} : { scanMsLevel: args.scanMsLevel },
        ...args.combine === undefined ? {} : { combine: args.combine },
        ...args.rtMin === undefined ? {} : { rtMin: args.rtMin },
        ...args.rtMax === undefined ? {} : { rtMax: args.rtMax },
        ...args.stride === undefined ? {} : { stride: args.stride },
        ...args.topN === undefined ? {} : { topN: args.topN },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Build the spectrum tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function spectrumTool(bridge, configuredOutputDir) {
  return defineTool({
    name: SPECTRUM_TOOL_NAME,
    description:
      'Read the mass spectrum at a given retention time: m/z and intensity pairs, with the peak count, '
      + 'base peak, the strongest peaks, and the complete peak list written to CSV. When the file records '
      + 'a precursor for that scan (normally MS2) the response also carries a `precursor` object with mz, '
      + 'intensity, charge, collisionEnergy, polarity, and the isolation window when the file has one; '
      + 'absent fields are omitted rather than set to 0. Selection modes: '
      + "'nearest' takes the closest scan, 'apex' takes the most intense scan within windowMin (steadier "
      + "than a hand-picked RT), and 'window' merges every scan in the window into one spectrum. Pass "
      + 'mzMin/mzMax to match the range your data actually lives in — if the filter empties the spectrum '
      + 'the warning reports the real m/z range, which is usually the fastest way to spot a wrong window.',
    parameters: {
      source: SOURCE_PARAMETER,
      retentionTimeMin: {
        type: 'number',
        required: true,
        description: 'Target retention time in minutes.',
      },
      outputDir: OUTPUT_DIR_PARAMETER,
      mode: {
        type: 'string',
        enum: ['nearest', 'apex', 'window'],
        description: "Scan selection: 'nearest' (default), 'apex', or 'window'.",
      },
      windowMin: {
        type: 'number',
        description: 'Half-width of the search or merge window in minutes. Default 0.05.',
      },
      merge: {
        type: 'string',
        enum: ['sum', 'mean'],
        description: "How 'window' mode combines peaks at the same m/z. Default 'sum'.",
      },
      mergeTolerance: {
        type: 'number',
        description: 'm/z span treated as one peak when merging, in Da. Default 0.01.',
      },
      mzMin: {
        type: 'number',
        description: 'Keep only peaks at or above this m/z.',
      },
      mzMax: {
        type: 'number',
        description: 'Keep only peaks at or below this m/z.',
      },
      minIntensity: {
        type: 'number',
        description: 'Drop peaks weaker than this absolute intensity.',
      },
      normalize: {
        type: 'boolean',
        description: 'Scale intensities so the base peak within the selected range is 100. Default false.',
      },
      topN: {
        type: 'integer',
        description: 'How many of the strongest peaks to return inline. Default 20.',
      },
      maxInlinePeaks: {
        type: 'integer',
        description:
          'Inline the whole peak list when it has at most this many peaks. Default 200; the full list is '
          + 'always in the CSV.',
      },
      writeCsv: {
        type: 'boolean',
        description: 'Write the full peak list to CSV. Default true.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => renderValue(
        `Spectrum at ${value.usedRetentionTimeMin} min (${value.mode}): ${value.peakCount} peaks, `
        + `base m/z ${value.basePeakMz} @ ${value.basePeakIntensity}`,
        value,
      ),
    },
    execute: (args, exec) => bridge.spectrum(
      {
        source: requirePath(args.source, SPECTRUM_TOOL_NAME),
        retentionTimeMin: args.retentionTimeMin,
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.mode === undefined ? {} : { mode: args.mode },
        ...args.windowMin === undefined ? {} : { windowMin: args.windowMin },
        ...args.merge === undefined ? {} : { merge: args.merge },
        ...args.mergeTolerance === undefined ? {} : { mergeTolerance: args.mergeTolerance },
        ...args.mzMin === undefined ? {} : { mzMin: args.mzMin },
        ...args.mzMax === undefined ? {} : { mzMax: args.mzMax },
        ...args.minIntensity === undefined ? {} : { minIntensity: args.minIntensity },
        ...args.normalize === undefined ? {} : { normalize: args.normalize },
        ...args.topN === undefined ? {} : { topN: args.topN },
        ...args.maxInlinePeaks === undefined ? {} : { maxInlinePeaks: args.maxInlinePeaks },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Build the scan enumeration tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function scansTool(bridge, configuredOutputDir) {
  return defineTool({
    name: SCANS_TOOL_NAME,
    description:
      'Enumerate every retention time in the run with its ms level, peak count, summed intensity, '
      + 'per-scan precursor (mz, charge, intensity, collisionEnergy, polarity) when the file records one, '
      + 'and write the complete table to CSV. The scans CSV has a fixed 12 columns; a scan with no '
      + 'precursor (MS1/EI) leaves those cells empty, which means "not recorded", not 0. The last two '
      + 'columns carry the transition identity of single-point MS2 data: basePeakMz is the m/z of the '
      + 'most intense peak in the selected range (empty for an empty scan), and transitionId (e.g. '
      + '"136>94@12") is filled only when the unfiltered spectrum has exactly one peak, that peak '
      + 'survives the m/z filter, the level is MS2, and both Q1 and the collision energy are recorded. '
      + 'That is the shape MRM/SRM data has, but it is inferred from the peak list — not a transition '
      + 'read from a method table. Use it to find candidate retention times (and empty scans) before '
      + 'reading individual spectra, or to confirm that a feature really spans several consecutive '
      + 'scans. Records are downsampled in the response when the run is long; the CSV always holds all '
      + 'of them.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      stride: {
        type: 'integer',
        description:
          'Read every Nth scan. Default 1 (every scan). On MRM/SRM data this is NOT a uniform '
          + 'downsample: the method schedules transitions round-robin, so a stride that shares a factor '
          + 'with the cycle length visits only part of them (measured: 46 transitions, stride=2 keeps '
          + '23, while stride=3 and 5 still reach all 46). For per-transition work use stride=1.',
      },
      mzMin: {
        type: 'number',
        description: 'Count only peaks at or above this m/z.',
      },
      mzMax: {
        type: 'number',
        description: 'Count only peaks at or below this m/z.',
      },
      maxRecordsInline: {
        type: 'integer',
        description: 'Cap on records returned inline. Default 200; the CSV holds every record.',
      },
      writeCsv: {
        type: 'boolean',
        description: 'Write the full table to CSV. Default true.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => renderValue(
        `Scans: ${value.scanCount} total, ${value.sampledScans} sampled, peak count median `
        + `${value.peakCountMedian}, apex ${value.apexRetentionTimeMin} min`
        // transitionCount 只在 stride=1 时才有（抽样去重会偏小），没有就不喊。
        + (value.transitionCount === undefined ? '' : `, ${value.transitionCount} transitions`),
        value,
      ),
    },
    execute: (args, exec) => bridge.scans(
      {
        source: requirePath(args.source, SCANS_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.stride === undefined ? {} : { stride: args.stride },
        ...args.mzMin === undefined ? {} : { mzMin: args.mzMin },
        ...args.mzMax === undefined ? {} : { mzMax: args.mzMax },
        ...args.maxRecordsInline === undefined ? {} : { maxRecordsInline: args.maxRecordsInline },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Format a large number compactly for the one-screen overview.
 * @param {unknown} value - the number to format.
 * @returns {string} the compact text.
 */
function compactNumber(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return String(value)
  const abs = Math.abs(number)
  if (abs >= 1e9) return `${(number / 1e9).toFixed(2)}B`
  if (abs >= 1e6) return `${(number / 1e6).toFixed(2)}M`
  if (abs >= 1e3) return `${(number / 1e3).toFixed(1)}k`
  return Number.isInteger(number) ? String(number) : number.toFixed(2)
}

/**
 * Format a two-value RT range.
 * @param {unknown} range - `[low, high]` in minutes.
 * @returns {string} `low-high` rounded to 4 decimals.
 */
function formatRtRange(range) {
  if (!Array.isArray(range) || range.length < 2) return '?'
  return `${Number(range[0]).toFixed(4)}-${Number(range[1]).toFixed(4)}`
}

/**
 * Render the peak overview as a compact table instead of dumping its JSON.
 *
 * Dumping the JSON does not fit: a real 23-slice overview is ~12.8k chars, and the
 * generic `renderValue` would drop the largest key (`slices`) to stay under 7000 —
 * leaving the model with the headline and no slices at all. So the overview gets its
 * own renderer: one line per slice, and the full payload stays in `overviewPath`.
 *
 * @param {Record<string, unknown>} value - the worker's overview payload.
 * @returns {string} bounded text for the model.
 */
function renderPeaksOverview(value) {
  const head = []
  const level = value.scanMsLevel
  const levelText = level === null || level === undefined
    ? 'multiple ms levels: choose scanMsLevel'
    : `MS${level}`
  const slices = Array.isArray(value.slices) ? value.slices : []
  const analyzed = value.scansInWindow === undefined ? value.scanCount : value.scansInWindow
  const multipleLevels = Array.isArray(value.levels) && value.levels.length > 1
  head.push(
    `Peaks overview: ${analyzed} scans (${levelText}`
    + (multipleLevels && levelText.startsWith('MS') ? ` of ${value.scanCount} total` : '')
    + ')'
    + (value.sliceCount === undefined ? '' : `, ${value.sliceCount} slices x ${value.sliceMin} min`)
    + (value.peaks ? `, ${value.peaks.total} peaks` : '')
    + (value.peaks?.capSuspected === true ? '; cap suspected' : ''),
  )
  if (Array.isArray(value.levels) && value.levels.length) {
    head.push(
      `levels: ${value.levels.map((entry) => (
        `MS${entry.level} ${entry.scans} scans ${formatRtRange(entry.rtRangeMin)}`
      )).join(' | ')}`,
    )
  }
  if (value.peaks) {
    const peaks = value.peaks
    head.push(
      `peaks: ${peaks.total} total (min ${peaks.perScan.min} / median ${peaks.perScan.median} / max `
      + `${peaks.perScan.max}), ${(Number(peaks.atMaxShare) * 100).toFixed(1)}% at `
      + `${peaks.perScan.max}/scan`,
    )
  }
  if (value.centroid && typeof value.centroid === 'object') {
    const centroid = value.centroid
    const declared = centroid.fileDeclares
    const also = declared && declared.centroid === true && declared.profile === true
      ? '; file also declares profile'
      : ''
    head.push(
      `centroid: ${centroid.state} (${centroid.scansCentroid}/${centroid.scans} scans)${also}`,
    )
  }
  if (value.conversion && typeof value.conversion === 'object') {
    const conversion = value.conversion
    const verification = conversion.verification && typeof conversion.verification === 'object'
      ? conversion.verification
      : null
    head.push(
      `conversion: ${conversion.status}`
      + (conversion.elapsedS === undefined || conversion.elapsedS === null
        ? '' : ` (${Number(conversion.elapsedS).toFixed(1)} s)`)
      + (verification && verification.matches === true && verification.actualScans !== undefined
        ? `, ${verification.actualScans} scans verified`
        : ''),
    )
  }
  if (Array.isArray(value.mzRange)) {
    head.push(
      `mz ${Number(value.mzRange[0]).toFixed(4)}-${Number(value.mzRange[1]).toFixed(4)}`
      + (Array.isArray(value.rtRangeMin) ? ` | rt ${formatRtRange(value.rtRangeMin)}` : ''),
    )
  }
  if (value.background && Array.isArray(value.background.top) && value.background.top.length) {
    head.push('persistent ions (reported, never subtracted):')
    for (const ion of value.background.top) {
      head.push(
        `  ${Number(ion.mz).toFixed(4)}  present ${ion.scansPresent}  mean ${compactNumber(ion.meanIntensity)}`,
      )
    }
  }
  if (value.slicesOmitted !== undefined) {
    head.push(`slices omitted: ${value.slicesOmitted}`)
  }
  if (value.hint !== undefined) {
    head.push(`hint: ${value.hint}`)
  }

  const sliceLines = slices.map((slice) => {
    const tops = (Array.isArray(slice.top) ? slice.top : [])
      .map((peak) => `${Number(peak.mz).toFixed(4)}:${compactNumber(peak.intensity)}(${peak.scansPresent})`)
      .join(' ')
    const apex = slice.ticApex && typeof slice.ticApex === 'object'
      ? compactNumber(slice.ticApex.intensity)
      : '0'
    return `${formatRtRange(slice.rtMin)} | ${slice.scans} scans | ${slice.peaks} peaks | tic ${apex}`
      + (tops ? ` | ${tops}` : '')
  })

  const tail = []
  if (Array.isArray(value.warnings) && value.warnings.length) {
    tail.push(`warnings: ${value.warnings.slice(0, 4).map((item) => String(item)).join(' | ')}`)
  }
  if (value.overviewPath !== undefined) {
    tail.push(`overviewPath: ${value.overviewPath}`)
  }

  const fixed = [...head, ...tail].join('\n').length
  let budget = MAX_RENDER_CHARS - fixed - 80
  const kept = []
  for (const line of sliceLines) {
    if (budget <= 0) break
    kept.push(line)
    budget -= line.length + 1
  }
  const body = []
  if (sliceLines.length) body.push('slices:')
  body.push(...kept)
  if (kept.length < sliceLines.length) {
    body.push(`... ${sliceLines.length - kept.length} slice(s) omitted; full payload in overviewPath`)
  }
  return [...head, ...body, ...tail].join('\n')
}

/**
 * Build the peak-overview / region-export tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function peaksTool(bridge, configuredOutputDir) {
  return defineTool({
    name: PEAKS_TOOL_NAME,
    description:
      'Summarise every peak in the run by time slice, or export a chosen region as a 5-column CSV. '
      + "Default mode='overview' reads only and returns one screen: per-slice peak counts, TIC and the "
      + 'strongest peaks, a persistent-ion list, and a per-spectrum centroid/profile verdict. Use it '
      + "first, then call again with mode='export' and rtMin/rtMax/mzMin/mzMax (or targetsMz) to write "
      + 'the peaks you picked. Export writes scanIndex, retentionTimeMin, msLevel, mz, intensity; rows '
      + 'stay in scan order and are never re-sorted. `scanMsLevel` is the READ-level filter (integer, '
      + '1 = MS1, 2 = MS2) and is NOT the conversion parameter `msLevel` (a string int_set). With '
      + 'several ms levels and no `scanMsLevel`, overview returns the level inventory and no slices, '
      + 'and export refuses instead of guessing. Profile data (per-spectrum MS:1000128) is refused '
      + 'unless allowProfile=true, and the rows are then labelled as sample points. Persistent ions '
      + 'are reported, never subtracted: an ion seen in most scans can still be the strongest real '
      + 'signal, so the overview never removes background for you. All counts, TIC values and top '
      + 'peaks use the same filtered peak set; `peaks.read` is the decoded total before filters.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      mode: {
        type: 'string',
        enum: ['overview', 'export'],
        description:
          "Which operation: 'overview' (default) reads and returns a one-screen summary without "
          + "writing a large file; 'export' writes the selected peaks to CSV.",
      },
      scanMsLevel: {
        type: 'integer',
        description:
          'Which ms level contributes, as an integer level (1 = MS1, 2 = MS2). This is NOT the '
          + 'conversion parameter of the same family: it centroids nothing and takes no int_set such '
          + 'as "2-". Omit it and the level is chosen automatically when the file has exactly one; if '
          + 'the file has several levels, overview returns only the level inventory and export is '
          + 'refused rather than guessing. 0 and negative values are refused — there is no "all levels" '
          + 'mode.',
      },
      rtMin: {
        type: 'number',
        description:
          'Keep scans at or after this retention time (minutes, inclusive). For overview it narrows '
          + 'the slices; for export it is the scan-level filter and the window is not decoded outside it.',
      },
      rtMax: {
        type: 'number',
        description: 'Keep scans at or before this retention time (minutes, inclusive).',
      },
      mzMin: {
        type: 'number',
        description: 'Keep peaks at or above this m/z (both modes).',
      },
      mzMax: {
        type: 'number',
        description: 'Keep peaks at or below this m/z (both modes).',
      },
      minIntensity: {
        type: 'number',
        description: 'Drop peaks weaker than this absolute intensity (counts; both modes).',
      },
      minRelativePercent: {
        type: 'number',
        description:
          "Drop peaks below this percentage of each scan's own base peak (0–100; both modes). "
          + 'Relative thresholds travel across instruments better than absolute counts.',
      },
      sliceMin: {
        type: 'number',
        description:
          'Overview only: slice width in minutes. Omit to let it pick a round width that fits '
          + 'maxSlices. Giving a width that would exceed maxSlices is refused, not silently widened.',
      },
      maxSlices: {
        type: 'integer',
        description: 'Overview only: cap on the number of slices (default 24).',
      },
      topPeaks: {
        type: 'integer',
        description:
          'Overview only: how many strongest peaks to return per slice (default 5), clustered within '
          + 'overviewPpm. Same-ion peaks are merged; the list is not binned to a coarse grid.',
      },
      overviewPpm: {
        type: 'number',
        description:
          'Overview only: m/z tolerance for merging the same ion across scans (default 10 ppm).',
      },
      targetsMz: {
        type: 'array',
        items: { type: 'number' },
        description:
          'Export only: target m/z values. Each becomes a narrow window using targetsPpm or '
          + 'targetsTolDa; peaks outside every window are dropped.',
      },
      targetsPpm: {
        type: 'number',
        description: 'Export only: relative tolerance for targetsMz. Default 10 ppm.',
      },
      targetsTolDa: {
        type: 'number',
        description: 'Export only: absolute tolerance for targetsMz, in Da. Never give both.',
      },
      compress: {
        type: 'boolean',
        description: 'Export only: write .csv.gz instead of .csv (default false).',
      },
      maxRowsPerFile: {
        type: 'integer',
        description:
          'Export only: split at scan boundaries into parts of at most this many rows (0 = no split, '
          + 'default). A scan is never cut in half.',
      },
      writeCsv: {
        type: 'boolean',
        description:
          'Export only: write the table (default true). false computes the counts and region summary '
          + 'without writing, so peaksWritten is 0. Overview ignores it and always writes its small '
          + 'JSON snapshot (overviewPath).',
      },
      allowProfile: {
        type: 'boolean',
        description:
          'Accept a file whose spectra declare profile (MS:1000128) instead of refusing it. The rows '
          + 'are then sample points, not centroid peaks; the result says rowsAreProfilePoints=true.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => value.mode === 'export'
        ? renderValue(
          `Peaks export: ${value.rowCount} rows / ${value.scansDecoded} scans`
          + (value.partCount === undefined || value.partCount <= 1
            ? '' : `, ${value.partCount} parts`)
          + (value.writeCsv === false
            ? ' (writeCsv=false)'
            : value.csvPath === undefined ? '' : ` -> ${value.csvPath}`),
          value,
        )
        : [{ type: 'text', text: renderPeaksOverview(value) }],
    },
    execute: (args, exec) => bridge.peaks(
      {
        source: requirePath(args.source, PEAKS_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.mode === undefined ? {} : { mode: args.mode },
        ...args.scanMsLevel === undefined ? {} : { scanMsLevel: args.scanMsLevel },
        ...args.rtMin === undefined ? {} : { rtMin: args.rtMin },
        ...args.rtMax === undefined ? {} : { rtMax: args.rtMax },
        ...args.mzMin === undefined ? {} : { mzMin: args.mzMin },
        ...args.mzMax === undefined ? {} : { mzMax: args.mzMax },
        ...args.minIntensity === undefined ? {} : { minIntensity: args.minIntensity },
        ...args.minRelativePercent === undefined
          ? {} : { minRelativePercent: args.minRelativePercent },
        ...args.sliceMin === undefined ? {} : { sliceMin: args.sliceMin },
        ...args.maxSlices === undefined ? {} : { maxSlices: args.maxSlices },
        ...args.topPeaks === undefined ? {} : { topPeaks: args.topPeaks },
        ...args.overviewPpm === undefined ? {} : { overviewPpm: args.overviewPpm },
        ...args.targetsMz === undefined ? {} : { targetsMz: args.targetsMz },
        ...args.targetsPpm === undefined ? {} : { targetsPpm: args.targetsPpm },
        ...args.targetsTolDa === undefined ? {} : { targetsTolDa: args.targetsTolDa },
        ...args.compress === undefined ? {} : { compress: args.compress },
        ...args.maxRowsPerFile === undefined ? {} : { maxRowsPerFile: args.maxRowsPerFile },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...args.allowProfile === undefined ? {} : { allowProfile: args.allowProfile },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Build the plotting tool.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object} a registry-ready tool definition.
 */
export function plotTool(bridge, configuredOutputDir) {
  return defineTool({
    name: PLOT_TOOL_NAME,
    description:
      'Render exactly one already-computed curve as an image: a TIC (`kind="tic"`) or one mass '
      + 'spectrum (`kind="spectrum"`). The numbers on the figure come from the SAME reader functions '
      + 'as ms_tic / ms_spectrum, so a figure and its CSV can never disagree; nothing is re-integrated, '
      + 're-smoothed or peak-detected here. Writes an image (png by default; svg / pdf optional) plus a '
      + '`<image>.plot.json` sidecar recording the source mzML, every query parameter, the array extents, '
      + 'the axis limits, the resolved font file and the matplotlib version — PNG bytes are not stable '
      + 'across versions, so that sidecar is what makes "same data, same figure" checkable. Presentation '
      + 'is `preset` (default / compact / publication) plus a `style` object that may override only the '
      + 'documented whitelist keys (figsize, fontSize, lineWidth, xLimits, yLimits, colorPrimary, …); an '
      + 'unknown key is an error, never silently ignored. Data selection reuses the data tools\' own names '
      + '(mzMin / mzMax / minIntensity / mode / windowMin / merge / normalize), so one query means the same '
      + 'thing in both tools. Degenerate input (0 points, all-zero intensity) is an error rather than a '
      + 'blank image. It does NOT compute peak areas, baselines, smoothing or identifications, and the '
      + 'image is never read back as data — use the CSV for that.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      kind: {
        type: 'string',
        enum: ['tic', 'spectrum'],
        required: true,
        description:
          'Which curve to draw. "tic" needs no retention time (optionally narrow it with mzMin/mzMax on '
          + 'sourceKind="spectra"); "spectrum" requires retentionTimeMin.',
      },
      format: {
        type: 'string',
        enum: ['png', 'svg', 'pdf'],
        description:
          'Output format. Default "png" — that is the one a host UI can preview inline; svg / pdf are '
          + 'for publication and further editing.',
      },
      dpi: {
        type: 'integer',
        description:
          'Raster resolution, 50–600. Omitted means "whatever the preset says": 150 for default and '
          + 'compact, 300 for publication.',
      },
      preset: {
        type: 'string',
        enum: ['default', 'compact', 'publication'],
        description:
          'One of three fixed figure styles (size, fonts, line widths, grid, spines). Default "default". '
          + 'Presets exist so figures look the same across calls; use `style` for one-off overrides.',
      },
      style: {
        type: 'object',
        additionalProperties: true,
        description:
          'Presentation overrides, whitelist only: figsize, fontFamily, fontSize, titleSize, labelSize, '
          + 'tickSize, lineWidth, stemWidth, grid, gridStyle, spineTop, spineRight, xLimits, yLimits, '
          + 'colorPrimary. An unknown key is rejected (never ignored), so a typo cannot leave you thinking '
          + 'the style took effect. Anything outside this list: write your own script against the CSV.',
      },
      grid: {
        type: 'boolean',
        description: 'Draw grid lines. Omitted means the preset decides.',
      },
      title: { type: 'string', description: 'Figure title. Omitted means a generated English one.' },
      xLabel: { type: 'string', description: 'x axis label. Omitted means a label by kind.' },
      yLabel: { type: 'string', description: 'y axis label. Omitted means a label by kind.' },
      sourceKind: {
        type: 'string',
        enum: ['chromatogram', 'spectra'],
        description:
          'TIC only: which of the two TIC sources to draw. Default "chromatogram" (the instrument\'s own '
          + 'TIC). They are not interchangeable — in a measured batch the peak-table TIC carried only '
          + '9.5–15% of the instrument TIC — so they are never drawn in one figure.',
      },
      mzMin: {
        type: 'number',
        description:
          'Lower m/z bound. For a spectrum it filters peaks; for a TIC it only works with '
          + 'sourceKind="spectra" (the instrument chromatogram cannot be re-summed by m/z).',
      },
      mzMax: {
        type: 'number',
        description: 'Upper m/z bound (same semantics as mzMin).',
      },
      logY: {
        type: 'boolean',
        description:
          'TIC only: logarithmic intensity axis. Requires every intensity to be > 0 — zeros would be '
          + 'dropped silently, so they are refused instead.',
      },
      markRetentionTimeMin: {
        type: 'array',
        items: { type: 'number' },
        description: 'TIC only: retention times to mark with a dashed vertical line and a label.',
      },
      retentionTimeMin: {
        type: 'number',
        description: 'Required when kind="spectrum": which scan to draw.',
      },
      mode: {
        type: 'string',
        enum: ['nearest', 'apex', 'window'],
        description: 'Scan selection for kind="spectrum". Default "nearest".',
      },
      windowMin: {
        type: 'number',
        description: 'Half-width in minutes for mode="apex" / "window". Default 0.05.',
      },
      merge: {
        type: 'string',
        enum: ['sum', 'mean'],
        description: 'How mode="window" combines peaks at the same m/z. Default "sum".',
      },
      mergeTolerance: {
        type: 'number',
        description: 'm/z span treated as one peak in mode="window", in Da. Default 0.01.',
      },
      minIntensity: {
        type: 'number',
        description: 'Spectrum only: drop peaks weaker than this absolute intensity before drawing.',
      },
      normalize: {
        type: 'boolean',
        description:
          'Spectrum only: draw intensity as percent of the base peak. Default false (counts).',
      },
      labelPeaks: {
        type: 'array',
        items: { type: 'number' },
        description:
          'Spectrum only: m/z values to annotate (the nearest peak gets a label), e.g. an adduct family.',
      },
      writeCsv: {
        type: 'boolean',
        description:
          'Also write the underlying table as CSV (same file name the data tool would use for this '
          + 'query). Default true, so one call yields image + data + sidecar.',
      },
      ...CONVERSION_PARAMETERS,
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => renderValue(
        `ms_plot: ${value.kind} ${String(value.format).toUpperCase()} `
        + `${value.widthPx}x${value.heightPx} px (${value.dpi} dpi, preset ${value.preset}), `
        + (value.kind === 'tic'
          ? `${value.data?.pointCount} points, apex ${value.data?.apexRetentionTimeMin} min`
          : `${value.data?.peakCount} peaks, base peak ${
            typeof value.data?.basePeakMz === 'number'
              ? value.data.basePeakMz.toFixed(4)
              : value.data?.basePeakMz
          }`)
        + ` -> ${value.path}`,
        value,
      ),
    },
    execute: (args, exec) => bridge.plot(
      {
        source: requirePath(args.source, PLOT_TOOL_NAME),
        kind: args.kind,
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.format === undefined ? {} : { format: args.format },
        ...args.dpi === undefined ? {} : { dpi: args.dpi },
        ...args.preset === undefined ? {} : { preset: args.preset },
        ...args.style === undefined ? {} : { style: args.style },
        ...args.grid === undefined ? {} : { grid: args.grid },
        ...args.title === undefined ? {} : { title: args.title },
        ...args.xLabel === undefined ? {} : { xLabel: args.xLabel },
        ...args.yLabel === undefined ? {} : { yLabel: args.yLabel },
        ...args.sourceKind === undefined ? {} : { sourceKind: args.sourceKind },
        ...args.mzMin === undefined ? {} : { mzMin: args.mzMin },
        ...args.mzMax === undefined ? {} : { mzMax: args.mzMax },
        ...args.logY === undefined ? {} : { logY: args.logY },
        ...args.markRetentionTimeMin === undefined
          ? {} : { markRetentionTimeMin: args.markRetentionTimeMin },
        ...args.retentionTimeMin === undefined
          ? {} : { retentionTimeMin: args.retentionTimeMin },
        ...args.mode === undefined ? {} : { mode: args.mode },
        ...args.windowMin === undefined ? {} : { windowMin: args.windowMin },
        ...args.merge === undefined ? {} : { merge: args.merge },
        ...args.mergeTolerance === undefined ? {} : { mergeTolerance: args.mergeTolerance },
        ...args.minIntensity === undefined ? {} : { minIntensity: args.minIntensity },
        ...args.normalize === undefined ? {} : { normalize: args.normalize },
        ...args.labelPeaks === undefined ? {} : { labelPeaks: args.labelPeaks },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...conversionArgs(args),
      },
      exec.signal,
    ),
  })
}

/**
 * Build every tool this plugin registers.
 * @param {import('./bridge.js').MsBridge} bridge - the worker handle.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory, if any.
 * @returns {object[]} registry-ready tool definitions, in recommended call order.
 */
export function buildTools(bridge, configuredOutputDir) {
  return [
    probeTool(bridge, configuredOutputDir),
    convertTool(bridge, configuredOutputDir),
    ticTool(bridge, configuredOutputDir),
    chromatogramTool(bridge, configuredOutputDir),
    spectrumTool(bridge, configuredOutputDir),
    scansTool(bridge, configuredOutputDir),
    peaksTool(bridge, configuredOutputDir),
    eicTool(bridge, configuredOutputDir),
    plotTool(bridge, configuredOutputDir),
  ]
}

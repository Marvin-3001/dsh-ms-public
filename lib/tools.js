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
    'Absolute path to an Agilent .d, a Thermo .raw, or an .mzML; the format is detected from '
      + 'content, not extension.',
}

/** Shared parameter: where to put mzML and CSV output. */
const OUTPUT_DIR_PARAMETER = {
  type: 'string',
  description:
    'Where the mzML and CSVs go. Defaults to <session workspace>/output/dsh-ms; relative paths '
      + 'resolve there.',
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

/**
 * The full conversion parameter descriptions.
 *
 * Only `ms_convert` carries these, because only `ms_convert` chooses a conversion policy. Every
 * other tool that may convert accepts the same ten parameters with a one-line description
 * (`CONVERSION_PARAMETERS` below): the same 2,461 characters of prose in seven tools told the
 * model the same thing seven times and drowned out each tool's own trigger sentence.
 */
const CONVERSION_PARAMETERS_DETAILED = {
  peakPicking: {
    type: 'string',
    enum: ['vendor', 'cwt', 'true', 'none'],
    description:
      "'vendor' (default) = instrument centroiding; 'cwt' = wavelet; 'true' = alias of 'vendor'; "
      + "'none' keeps profile points.",
  },
  thresholdMode: {
    type: 'string',
    enum: ['absolute', 'relative'],
    description: 'Optional threshold, paired with thresholdValue; use when picking returns too many peaks.',
  },
  thresholdValue: {
    type: 'number',
    description: 'Threshold intensity, paired with thresholdMode.',
  },
  thresholdOrientation: {
    type: 'string',
    enum: ['most-intense', 'least-intense'],
    description: "Threshold direction. Default 'most-intense'.",
  },
  msLevel: {
    type: 'string',
    description:
      "Levels to centroid, an int_set: '1-' (default) all, '2' MS2 only, '2-' MS2 and up. This does "
      + 'NOT decide which spectra are written; use keepMsLevels to drop them.',
  },
  keepMsLevels: {
    type: 'string',
    description:
      "Keep ONLY these levels (e.g. '2', '1,2'); really removes spectra, so completeness becomes "
      + 'unverified.',
  },
  simAsSpectra: {
    type: 'boolean',
    description: 'Thermo: write SIM chromatograms as spectra. Default false.',
  },
  srmAsSpectra: {
    type: 'boolean',
    description: 'Thermo: write SRM/PRM transitions as spectra. Default false.',
  },
  msconvertPath: {
    type: 'string',
    description: 'Explicit msconvert executable; omit to search PATH and standard installs.',
  },
  timeoutS: {
    type: 'number',
    description: 'Conversion timeout in seconds. Default 1800.',
  },
}

/**
 * One-line descriptions for the same ten parameters, carried by every tool but `ms_convert`.
 *
 * Each line still says what the parameter does in one clause; the full semantics live on the
 * tool that owns the conversion policy, in the same plugin.
 */
const CONVERSION_BRIEF_DESCRIPTIONS = {
  peakPicking: "Peak picking; see ms_convert. 'none' keeps profile points.",
  thresholdMode: 'Vendor peak threshold; see ms_convert.',
  thresholdValue: 'Threshold intensity; see ms_convert.',
  thresholdOrientation: "Threshold direction; see ms_convert. Default 'most-intense'.",
  msLevel: 'Conversion option, a string int_set (e.g. "1-", "2"); see ms_convert.',
  keepMsLevels: 'Keep only these levels; see ms_convert. Drops spectra.',
  simAsSpectra: 'Thermo SIM as spectra; see ms_convert.',
  srmAsSpectra: 'Thermo SRM as spectra; see ms_convert.',
  msconvertPath: 'Explicit msconvert; see ms_convert.',
  timeoutS: 'Conversion timeout (s); see ms_convert.',
}

/** Shared conversion parameters in their brief form, reused by every tool that may convert. */
const CONVERSION_PARAMETERS = Object.fromEntries(
  Object.entries(CONVERSION_PARAMETERS_DETAILED).map(([name, spec]) => [
    name,
    { ...spec, description: CONVERSION_BRIEF_DESCRIPTIONS[name] ?? spec.description },
  ]),
)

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
 * Run one tool body, first rejecting a parameter name that was renamed.
 *
 * The parameter root is an open object, so `defineTool` accepts undeclared keys; without this
 * guard a call that still says `scanMsLevel` would be answered as if no level had been named.
 * @param {Record<string, unknown>} args - validated tool arguments.
 * @param {() => object} run - the tool body to run when the arguments are current.
 * @returns {object} whatever the body returns.
 */
function guardRenamed(args, run) {
  if (Object.hasOwn(args, 'scanMsLevel')) {
    throw new Error(
      'scanMsLevel was renamed to readMsLevel; this call was rejected rather than silently '
      + 'reading another ms level.',
    )
  }
  return run()
}

/**
 * Reject parameter names that were renamed, returning `{}` so it can be spread as the first
 * property of a tool's argument object.
 *
 * The parameter root is an open object, so `defineTool` accepts undeclared keys; without this a
 * call that still says `mode` would silently take the default instead of failing loudly.
 * @param {Record<string, unknown>} args - validated tool arguments.
 * @param {Record<string, string>} renames - old name to new name.
 * @returns {Record<string, never>} an empty fragment, for spreading.
 */
function rejectRenamed(args, renames) {
  for (const [oldName, newName] of Object.entries(renames)) {
    if (Object.hasOwn(args, oldName)) {
      throw new Error(
        `${oldName} was renamed to ${newName}; this call was rejected rather than silently `
        + 'taking the default.',
      )
    }
  }
  return {}
}

/** Pre-rename names: `mode` split into a scan selector and an action selector. */
const MODE_RENAME = { mode: 'scanMode' }
const ACTION_RENAME = { mode: 'action' }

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
      'Call this first on any new file: report what it contains without converting — spectrum and '
      + 'chromatogram counts, acquisition metadata, and whether an mzML is already cached. For vendor '
      + 'raw it also says whether this machine can convert at all. It returns no peaks: for those use '
      + 'ms_scans, ms_peaks or ms_spectrum.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      metadataDepth: {
        type: 'string',
        enum: ['summary', 'full'],
        description:
          'How much metadata: "summary" (default) keeps identifying fields and counts, "full" adds '
          + 'devices and sample fields.',
      },
      levels: {
        type: 'boolean',
        description:
          'Also report per-level `spectrumCounts`; for Thermo this costs several seconds on a large '
          + 'file. Default false.',
      },
      deep: {
        type: 'boolean',
        description:
          'mzML only: sample the spectra for peak counts and the apex. Default true; false is '
          + 'header-only.',
      },
      redactPaths: {
        type: 'boolean',
        description:
          'Replace sample-data paths with `<redacted:file name>` (default true); workflow paths stay '
          + 'intact.',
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
      'Convert a vendor raw file to an indexed mzML with local msconvert, and verify the product '
      + 'against the vendor-side count. Use it for an explicit conversion policy, or to build the file '
      + 'later calls reuse. A cached mzML is reused only with identical options — reading tools convert '
      + 'on demand with defaults, so pass the same options here and there. Do not run msconvert '
      + 'yourself.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      overwrite: {
        type: 'boolean',
        description:
          'Re-convert even when a cached mzML exists. Default false; changed options already force a '
          + 're-conversion.',
      },
      ...CONVERSION_PARAMETERS_DETAILED,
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
      'Extract the total-ion-current curve and write the full curve to CSV. The two sources are not '
      + "interchangeable: 'chromatogram' (the instrument's own TIC, default) and 'spectra' (the sum of "
      + 'peak lists) differ by up to 10x. For peaks use ms_peaks; for MRM/SRM transitions use '
      + 'ms_chromatogram.',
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
      'Read the mzML chromatogramList — the route MRM/SRM and SIM data actually use. action="list" '
      + 'catalogues transitions (Q1, Q3, collision energy); action="get" writes one curve. A file with '
      + 'no chromatograms is normal, not an error: check with ms_probe, and use ms_tic or ms_spectrum '
      + 'for spectral data.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      action: {
        type: 'string',
        enum: ['list', 'get'],
        description: "What to do: 'list' (default) returns the catalogue, 'get' returns one curve.",
      },
      chromatogramId: {
        type: 'string',
        description:
          "Exact chromatogram id for action='get', e.g. 'SRM SIC 87,46'; two transitions of one "
          + 'precursor differ only in Q3.',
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
          'Inline entries (mode=list), default 20; the payload is capped near 7000 characters. The '
          + 'CSV has all of them.',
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
      render: (_args, value) => (value.action === 'get'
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
        ...rejectRenamed(args, ACTION_RENAME),
        source: requirePath(args.source, CHROMATOGRAM_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.action === undefined ? {} : { action: args.action },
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
      "Extract one ion's extracted-ion chromatogram: intensity inside one m/z window at every "
      + 'retention time, written to a 9-column CSV plus a query sidecar. One ion per call; compare '
      + 'curves only when their rtAxisDigest matches.',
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
          'Relative tolerance in ppm: the window is mz +/- mz*ppm*1e-6. Default 10; on nominal-mass '
          + 'data use `tolDa`.',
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
      readMsLevel: {
        type: 'integer',
        description:
          'Read level (1 = MS1, 2 = MS2); NOT the conversion parameter, takes no int_set.',
      },
      combine: {
        type: 'string',
        enum: ['sum', 'max'],
        description:
          "'sum' (default) adds the peaks inside the window, 'max' takes the tallest.",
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
          'Take every Nth scan. Default 1; a value above 1 decimates the curve and is reported as a '
          + 'finding.',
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
      // 同一个工具里两个"级数"参数：这个（string int_set）只作用于转换，读哪一级用 readMsLevel。
      msLevel: {
        ...CONVERSION_PARAMETERS.msLevel,
        description:
          'Conversion option, a string int_set (e.g. "1-"). To read ONE level use `readMsLevel` '
          + '(integer).',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const query = value.query ?? {}
        const apex = value.apexRetentionTimeMin == null
          ? 'no point above zero (see findings)'
          : `apex ${value.apexRetentionTimeMin} min`
        return renderValue(
          `EIC ${query.label} (m/z ${query.mz}, msLevel ${query.readMsLevel}): `
          + `${value.pointCount} points, ${value.rtStartMin}..${value.rtEndMin} min, ${apex}, `
          + `${(value.findings ?? []).length} finding(s)`,
          value,
        )
      },
    },
    execute: (args, exec) => guardRenamed(args, () => bridge.eic(
      {
        source: requirePath(args.source, EIC_TOOL_NAME),
        mz: args.mz,
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.ppm === undefined ? {} : { ppm: args.ppm },
        ...args.tolDa === undefined ? {} : { tolDa: args.tolDa },
        ...args.label === undefined ? {} : { label: args.label },
        ...args.readMsLevel === undefined ? {} : { readMsLevel: args.readMsLevel },
        ...args.combine === undefined ? {} : { combine: args.combine },
        ...args.rtMin === undefined ? {} : { rtMin: args.rtMin },
        ...args.rtMax === undefined ? {} : { rtMax: args.rtMax },
        ...args.stride === undefined ? {} : { stride: args.stride },
        ...args.topN === undefined ? {} : { topN: args.topN },
        ...args.writeCsv === undefined ? {} : { writeCsv: args.writeCsv },
        ...conversionArgs(args),
      },
      exec.signal,
    )),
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
      'Read one mass spectrum at a retention time: peaks, base peak, strongest N, the full list in '
      + 'CSV, and the recorded precursor when there is one. scanMode="nearest" (default), "apex", or '
      + '"window". Pass readMsLevel to pin a level on mixed data; window mode refuses to merge across '
      + 'levels. For every peak across the run use ms_peaks; to draw the spectrum use ms_plot.',
    parameters: {
      source: SOURCE_PARAMETER,
      retentionTimeMin: {
        type: 'number',
        required: true,
        description: 'Target retention time in minutes.',
      },
      outputDir: OUTPUT_DIR_PARAMETER,
      scanMode: {
        type: 'string',
        enum: ['nearest', 'apex', 'window'],
        description: "Scan selection: 'nearest' (default), 'apex', or 'window'.",
      },
      readMsLevel: {
        type: 'integer',
        description:
          'Read only this level (1 = MS1, 2 = MS2). Omitted: any level; window mode then refuses '
          + 'a cross-level window.',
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
        `Spectrum at ${value.usedRetentionTimeMin} min (${value.scanMode}): ${value.peakCount} peaks, `
        + `base m/z ${value.basePeakMz} @ ${value.basePeakIntensity}`,
        value,
      ),
    },
    execute: (args, exec) => bridge.spectrum(
      {
        ...rejectRenamed(args, MODE_RENAME),
        source: requirePath(args.source, SPECTRUM_TOOL_NAME),
        retentionTimeMin: args.retentionTimeMin,
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.scanMode === undefined ? {} : { scanMode: args.scanMode },
        ...args.readMsLevel === undefined ? {} : { readMsLevel: args.readMsLevel },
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
      'Enumerate every retention time with its ms level, peak count, summed intensity and recorded '
      + 'precursor; the full table goes to CSV. Use it to find candidate retention times or empty scans '
      + 'before ms_spectrum. For peak-level detail use ms_peaks.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      stride: {
        type: 'integer',
        description:
          'Read every Nth scan. Default 1. On MRM/SRM a stride sharing a factor with the cycle skips '
          + 'transitions.',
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
  const level = value.readMsLevel
  const levelText = level === null || level === undefined
    ? 'multiple ms levels: choose readMsLevel'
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
      'Summarise every peak by time slice (action="overview": one screen, no big file), then export a '
      + 'chosen region or target m/z window to CSV (action="export"). Use it first for untargeted '
      + 'questions; for one retention time use ms_spectrum, for a curve use ms_tic. Persistent ions '
      + 'are reported, never subtracted.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      action: {
        type: 'string',
        enum: ['overview', 'export'],
        description:
          "'overview' (default) returns a one-screen summary; 'export' writes the selected peaks to "
          + 'CSV.',
      },
      readMsLevel: {
        type: 'integer',
        description:
          'Read level (1 = MS1, 2 = MS2). This is NOT the conversion parameter: it takes no int_set; '
          + 'export refuses without it.',
      },
      rtMin: {
        type: 'number',
        description:
          'Keep scans at or after this minute (inclusive); for export it also bounds the decoded '
          + 'window.',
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
          "Drop peaks below this percentage of each scan's own base peak (0-100).",
      },
      sliceMin: {
        type: 'number',
        description:
          'Overview only: slice width in minutes; omit to pick one. Too many slices is refused, not '
          + 'silently widened.',
      },
      maxSlices: {
        type: 'integer',
        description: 'Overview only: cap on the number of slices (default 24).',
      },
      topPeaks: {
        type: 'integer',
        description:
          'Overview only: strongest peaks per slice (default 5), clustered within overviewPpm.',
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
          'Export only: target m/z values; each becomes a narrow window (targetsPpm / targetsTolDa).',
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
          'Export only: split into parts of at most this many rows (0 = no split); never cuts a '
          + 'scan.',
      },
      writeCsv: {
        type: 'boolean',
        description:
          'Export only: write the table (default true); overview always writes its snapshot.',
      },
      allowProfile: {
        type: 'boolean',
        description:
          'Accept per-spectrum profile data instead of refusing it; rows are then sample points, not '
          + 'peaks.',
      },
      ...CONVERSION_PARAMETERS,
      // 同一个工具里两个"级数"参数：这个（string int_set）只作用于转换，读哪一级用 readMsLevel。
      msLevel: {
        ...CONVERSION_PARAMETERS.msLevel,
        description:
          'Conversion option, a string int_set (e.g. "1-"). To read ONE level use `readMsLevel` '
          + '(integer).',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => value.action === 'export'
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
    execute: (args, exec) => guardRenamed(args, () => bridge.peaks(
      {
        ...rejectRenamed(args, ACTION_RENAME),
        source: requirePath(args.source, PEAKS_TOOL_NAME),
        ...outputDirArg(args, exec, configuredOutputDir),
        ...args.action === undefined ? {} : { action: args.action },
        ...args.readMsLevel === undefined ? {} : { readMsLevel: args.readMsLevel },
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
    )),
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
      'Render exactly one already-computed curve as an image (a TIC or one spectrum) plus a sidecar '
      + 'recording the query. It does NOT compute peak areas, baselines, smoothing or identifications, '
      + 'and the image is never read back as data: take the numbers from the CSV.',
    parameters: {
      source: SOURCE_PARAMETER,
      outputDir: OUTPUT_DIR_PARAMETER,
      kind: {
        type: 'string',
        enum: ['tic', 'spectrum'],
        required: true,
        description:
          '"tic" needs no retention time; "spectrum" requires retentionTimeMin.',
      },
      format: {
        type: 'string',
        enum: ['png', 'svg', 'pdf'],
        description:
          'Default "png" (previewable in a host UI); svg / pdf for publication.',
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
          'Figure style: default / compact / publication. Use `style` for one-off overrides.',
      },
      style: {
        type: 'object',
        additionalProperties: true,
        description:
          'Presentation overrides, whitelist only: figsize, fontSize, grid, xLimits, yLimits. An '
          + 'unknown key is rejected.',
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
          'TIC only: "chromatogram" (default, instrument TIC) or "spectra" (peak-list sum).',
      },
      mzMin: {
        type: 'number',
        description:
          'Lower m/z bound; for a TIC it only works with sourceKind="spectra".',
      },
      mzMax: {
        type: 'number',
        description: 'Upper m/z bound (same semantics as mzMin).',
      },
      logY: {
        type: 'boolean',
        description:
          'TIC only: logarithmic intensity axis; requires every intensity to be above zero.',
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
      scanMode: {
        type: 'string',
        enum: ['nearest', 'apex', 'window'],
        description: 'Scan selection for kind="spectrum". Default "nearest".',
      },
      readMsLevel: {
        type: 'integer',
        description:
          'kind="spectrum" only: read this level (1 = MS1, 2 = MS2). Omitted: any level; window '
          + 'mode then refuses a cross-level window.',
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
          'Also write the table as CSV (default true), so one call yields image + data + sidecar.',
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
        ...rejectRenamed(args, MODE_RENAME),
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
        ...args.scanMode === undefined ? {} : { scanMode: args.scanMode },
        ...args.readMsLevel === undefined ? {} : { readMsLevel: args.readMsLevel },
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

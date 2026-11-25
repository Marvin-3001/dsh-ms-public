/**
 * Registration and rendering tests for the dsh-ms plugin.
 *
 * These run without the harness and without spawning anything: the plugin's
 * `apply` is driven with a stub context, and every tool's `render` is exercised
 * against real outputs captured from the Python worker, so a change in the
 * worker's payload shape that the renderer does not expect fails here rather
 * than in a live session.
 *
 * Run with: node tests/plugin.test.mjs
 */

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { apply, inject, name } from '../lib/index.js'
import { buildTools } from '../lib/tools.js'

const here = dirname(fileURLToPath(import.meta.url))

/** The nine tools this plugin must contribute, in registration order. */
const EXPECTED_TOOLS = [
  'ms_probe',
  'ms_convert',
  'ms_tic',
  'ms_chromatogram',
  'ms_spectrum',
  'ms_scans',
  'ms_peaks',
  'ms_eic',
  'ms_plot',
]

/**
 * Load one captured Python payload.
 * @param {string} fixture - fixture file name without extension.
 * @returns {Record<string, unknown>} the parsed payload.
 */
function fixture(fixtureName) {
  return JSON.parse(readFileSync(join(here, 'fixtures', `${fixtureName}.json`), 'utf8'))
}

/**
 * Run the plugin's `apply` against a recording stub context.
 * @returns {{tools: object[], spawns: object[], diagnostics: string[]}} what apply did.
 */
function registerPlugin() {
  const tools = []
  const spawns = []
  const diagnostics = []
  const ctx = {
    logger: () => ({ info: (message) => diagnostics.push(message) }),
    tools: { register: (definition) => tools.push(definition) },
    subprocess: { spawn: (spec) => { spawns.push(spec); throw new Error('not spawned in this test') } },
    effect: (factory) => { factory() },
    inject: (_deps, callback) => callback({
      effect: (factory) => factory(),
      skills: { register: () => () => {} },
    }),
  }
  apply(ctx, {})
  return { tools, spawns, diagnostics }
}

test('plugin identity and injected services', () => {
  assert.equal(name, 'dsh-ms')
  assert.deepEqual(inject, ['tools', 'subprocess'])
})

test('apply registers exactly the nine spectrum tools', () => {
  const { tools, diagnostics } = registerPlugin()
  assert.deepEqual(tools.map((tool) => tool.name), EXPECTED_TOOLS)
  assert.match(diagnostics.join('\n'), /registered 9 tools/)
})

test('every definition is complete and declares a JSON output schema', () => {
  const { tools } = registerPlugin()
  for (const tool of tools) {
    assert.equal(typeof tool.description, 'string', `${tool.name} needs a description`)
    assert.ok(tool.description.length > 80, `${tool.name}'s description is too thin`)
    assert.equal(typeof tool.execute, 'function', `${tool.name} needs execute`)
    assert.equal(typeof tool.output.render, 'function', `${tool.name} needs render`)
    // The author-facing `{ type: 'json' }` root compiles to an annotation-only,
    // unconstrained schema: these tools return rich payloads whose shape varies
    // with the request (probe vs. spectrum), so the schema deliberately does not
    // pin fields. `render` is what keeps the model-facing text bounded.
    assert.deepEqual(tool.output.schema, {}, `${tool.name} output schema should be unconstrained`)
    // `defineTool` compiles the author spec into a JSON Schema object.
    assert.equal(tool.parameters.type, 'object', `${tool.name} parameters must be a compiled object schema`)
    assert.ok(Object.keys(tool.parameters.properties).length > 0, `${tool.name} needs parameters`)
    assert.ok('source' in tool.parameters.properties, `${tool.name} must take a source path`)
    assert.ok(
      tool.parameters.required.includes('source'),
      `${tool.name} must require a source path`,
    )
  }
})

test('only ms_spectrum requires a retention time; ms_plot takes one per kind', () => {
  const { tools } = registerPlugin()
  const withRetentionTime = tools.filter(
    (tool) => 'retentionTimeMin' in tool.parameters.properties,
  )
  assert.deepEqual(withRetentionTime.map((tool) => tool.name), ['ms_spectrum', 'ms_plot'])
  const spectrum = withRetentionTime.find((tool) => tool.name === 'ms_spectrum')
  const plot = withRetentionTime.find((tool) => tool.name === 'ms_plot')
  assert.deepEqual(spectrum.parameters.required, ['source', 'retentionTimeMin'])
  // ms_plot 的保留时间是**按 kind 条件必填**：schema 层不设 required，缺了由 worker
  // 报 PLOT_MISSING_RETENTION_TIME（把"哪一张谱"这件事说清楚，而不是一句 schema 错）。
  assert.ok(!plot.parameters.required.includes('retentionTimeMin'))
  assert.ok(plot.parameters.required.includes('kind'))
})

test('ms_plot takes a kind, a closed format enum and a whitelist-only style object', () => {
  const { tools } = registerPlugin()
  const plot = tools.find((tool) => tool.name === 'ms_plot')
  const properties = plot.parameters.properties
  assert.deepEqual(properties.kind.enum, ['tic', 'spectrum'])
  assert.deepEqual(properties.format.enum, ['png', 'svg', 'pdf'])
  assert.deepEqual(properties.preset.enum, ['default', 'compact', 'publication'])
  // style 是"白名单式自由度"：对象放行，但合法键写在描述里，未知键由 worker 报错。
  assert.equal(properties.style.type, 'object')
  assert.match(properties.style.description, /whitelist only/)
  assert.match(properties.style.description, /unknown key is rejected/)
  // 数据选择的参数名沿用数据工具，避免"同一个概念两套词"。
  for (const shared of ['mzMin', 'mzMax', 'minIntensity', 'scanMode', 'windowMin', 'merge', 'normalize']) {
    assert.ok(shared in properties, `ms_plot should accept ${shared}`)
  }
  // 标注类参数是数组，元素为数字。
  assert.equal(properties.markRetentionTimeMin.type, 'array')
  assert.equal(properties.labelPeaks.items.type, 'number')
  // 它明确不做峰面积/基线/平滑，也不把图当数据源——措辞必须在描述里。
  assert.match(plot.description, /does NOT compute peak areas/)
  assert.match(plot.description, /never read back as data/)
})

test('ms_plot render names the file, the size and the apex', () => {
  const { tools } = registerPlugin()
  const plot = tools.find((tool) => tool.name === 'ms_plot')
  const rendered = plot.output.render(
    { kind: 'tic' },
    {
      kind: 'tic',
      format: 'png',
      widthPx: 1500,
      heightPx: 540,
      dpi: 150,
      preset: 'default',
      path: 'C:\\out\\tic_00000000.png',
      data: { pointCount: 1374, apexRetentionTimeMin: 17.5114 },
    },
  )
  const text = rendered.map((part) => part.text).join('\n')
  assert.match(text, /ms_plot: tic PNG 1500x540/)
  assert.match(text, /1374 points, apex 17\.5114 min/)
  assert.match(text, /tic_00000000\.png/)
})

test('ms_spectrum and ms_plot take a read level so a mixed file can be pinned', () => {
  // 三个取谱入口都要能指定级数：eic/peaks 早就有，spectrum/plot 于本次补上。
  const { tools } = registerPlugin()
  const byName = new Map(tools.map((tool) => [tool.name, tool]))
  for (const name of ['ms_spectrum', 'ms_plot']) {
    const properties = byName.get(name).parameters.properties
    assert.equal(properties.readMsLevel.type, 'integer', `${name} needs an integer readMsLevel`)
    assert.match(properties.readMsLevel.description, /MS1/)
  }
  // 转换层的 msLevel 仍是 string int_set：两个名字并存，不能互相顶掉。
  assert.equal(byName.get('ms_spectrum').parameters.properties.msLevel.type, 'string')
})

test('constrained parameters carry enums so the model cannot invent values', () => {
  const { tools } = registerPlugin()
  const byName = new Map(tools.map((tool) => [tool.name, tool]))
  const properties = (toolName) => byName.get(toolName).parameters.properties
  assert.deepEqual(properties('ms_spectrum').scanMode.enum, ['nearest', 'apex', 'window'])
  assert.deepEqual(properties('ms_convert').peakPicking.enum, ['vendor', 'cwt', 'true', 'none'])
  assert.deepEqual(
    properties('ms_convert').thresholdOrientation.enum,
    ['most-intense', 'least-intense'],
  )
  assert.deepEqual(properties('ms_tic').sourceKind.enum, ['chromatogram', 'spectra'])
  assert.deepEqual(properties('ms_eic').combine.enum, ['sum', 'max'])
})

test('ms_eic takes one ion, and refuses to invent an ms level', () => {
  const { tools } = registerPlugin()
  const eic = tools.find((tool) => tool.name === 'ms_eic')
  const properties = eic.parameters.properties
  assert.deepEqual(eic.parameters.required, ['source', 'mz'])
  assert.equal(properties.mz.type, 'number')
  assert.equal(properties.readMsLevel.type, 'integer')
  // 读取用的级数是整数；转换用的 msLevel 是 int_set 字符串。两个名字并存时，类型与措辞
  // 必须各说各的，否则整数会被转发给 msconvert，或字符串被当成读级。
  assert.match(properties.readMsLevel.description, /integer/)
  assert.equal(properties.msLevel.type, 'string')
  assert.match(properties.msLevel.description, /string int_set/)
  // 默认 10 ppm 在标称质量数据上会框不住任何峰：参数描述里必须说。
  assert.match(properties.ppm.description, /Default 10/)
  assert.match(properties.ppm.description, /tolDa/)
  // 没有 retentionTimeMin：EIC 是全曲线，不是某一张谱。
  assert.ok(!('retentionTimeMin' in properties))
})

test('ms_peaks defaults to a read-only overview and keeps readMsLevel apart from msLevel', () => {
  const { tools } = registerPlugin()
  const peaks = tools.find((tool) => tool.name === 'ms_peaks')
  const properties = peaks.parameters.properties
  assert.deepEqual(properties.action.enum, ['overview', 'export'])
  assert.equal(properties.readMsLevel.type, 'integer')
  assert.match(properties.readMsLevel.description, /integer/)
  assert.match(properties.msLevel.description, /string int_set/)
  // 同一个 objects 里必须同时存在两个不同的 `msLevel`：读层的 integer 叫 readMsLevel，
  // 转换层的 int_set 仍叫 msLevel（string）。名字撞了就会把整数转发给 msconvert。
  assert.equal(properties.msLevel.type, 'string')
  assert.equal(properties.targetsMz.type, 'array')
  assert.equal(properties.targetsMz.items.type, 'number')
  assert.equal(properties.allowProfile.type, 'boolean')
  assert.equal(properties.maxRowsPerFile.type, 'integer')
  // 默认操作在 worker 里（overview），schema 不把 action 设成 required。
  assert.ok(!peaks.parameters.required.includes('action'))
  assert.match(peaks.description, /never subtracted/)
})

test('Thermo-only conversion switches are exposed on the converting tools', () => {
  const { tools } = registerPlugin()
  const byName = new Map(tools.map((tool) => [tool.name, tool]))
  for (const toolName of ['ms_convert', 'ms_tic', 'ms_spectrum', 'ms_scans', 'ms_peaks', 'ms_eic']) {
    const properties = byName.get(toolName).parameters.properties
    assert.equal(properties.simAsSpectra.type, 'boolean', `${toolName} needs simAsSpectra`)
    assert.equal(properties.srmAsSpectra.type, 'boolean', `${toolName} needs srmAsSpectra`)
  }
})

test('every tool that can convert exposes the same conversion knobs', () => {
  const { tools } = registerPlugin()
  for (const tool of tools) {
    const shared = ['ms_convert', 'ms_tic', 'ms_spectrum', 'ms_scans', 'ms_peaks', 'ms_eic', 'ms_plot']
    if (!shared.includes(tool.name)) continue
    for (const knob of ['peakPicking', 'thresholdMode', 'thresholdValue', 'thresholdOrientation', 'keepMsLevels', 'msconvertPath', 'timeoutS']) {
      assert.ok(knob in tool.parameters.properties, `${tool.name} is missing ${knob}`)
    }
  }
})

test('the schema distinguishes peak-picking levels from keeping levels', () => {
  // msLevel 与 keepMsLevels 是两个不同的东西（一个决定质心化范围，一个真的丢掉谱）。
  // 这条守着 schema 层的措辞：别把它们说成一回事，也别让哪个掉队。
  const { tools } = registerPlugin()
  const byName = new Map(tools.map((tool) => [tool.name, tool]))
  const properties = byName.get('ms_convert').parameters.properties
  assert.equal(properties.keepMsLevels.type, 'string')
  assert.match(properties.msLevel.description, /does NOT decide which spectra are written/)
  assert.match(properties.msLevel.description, /use keepMsLevels/)
  assert.match(properties.keepMsLevels.description, /really removes spectra/)
})

test('a call still naming the pre-rename scanMsLevel is rejected rather than ignored', async () => {
  // 参数根是开放对象，未声明的键能穿过 `defineTool` 的校验；改名后旧键若被静默丢弃，
  // 多级文件会落到"自动选级"或另一条拒绝路径上——先在这里把旧键变成明确错误。
  const { tools } = registerPlugin()
  const byName = new Map(tools.map((tool) => [tool.name, tool]))
  const stale = [
    ['ms_eic', { source: 'sample.mzML', mz: 100.05, scanMsLevel: 1 }],
    ['ms_peaks', { source: 'sample.mzML', scanMsLevel: 1 }],
  ]
  for (const [name, args] of stale) {
    await assert.rejects(
      () => byName.get(name).execute(args, {}),
      /scanMsLevel was renamed to readMsLevel/,
      `${name} must reject the pre-rename argument`,
    )
  }
})

test('render summarizes an EIC and points at the CSV and the sidecar', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_eic')
  const blocks = tool.output.render({ source: 'x.d' }, fixture('eic'))

  assert.match(blocks[0].text, /EIC mz100\.05 \(m\/z 100\.05, msLevel 1\)/)
  assert.match(blocks[0].text, /12 points, 1\.1\.\.1\.65 min, apex 1\.32 min/)
  assert.match(blocks[0].text, /1 finding\(s\)/)
  assert.match(blocks[0].text, /eic_mz100\.05_1a2b3c4d\.csv/)
})

test('render says an all-zero curve has no apex instead of printing one', () => {
  // apex 为 null 是"整条曲线没有任何非零点"的真实表示；渲染成"apex 0.0 min"会凭空造一个峰。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_eic')
  const payload = { ...fixture('eic'), apexRetentionTimeMin: null, maxIntensity: 0 }
  const blocks = tool.output.render({ source: 'x.d' }, payload)
  // 只看标题行：正文是 JSON，里面本来就有 apexRetentionTimeMin 这个键。
  const headline = blocks[0].text.split('\n')[0]

  assert.match(headline, /no point above zero \(see findings\)/)
  assert.doesNotMatch(headline, /apex/)
})

test('probe headline reports a chromatogram-only mzML as such', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const value = {
    kind: 'mzml',
    spectrumCount: 0,
    chromatogramCount: 47,
    dataKind: 'chromatogram-only',
    rtStartMin: null,
    rtEndMin: null,
    sizeMb: 0.29,
    warnings: [],
  }
  const headline = tool.output.render({ source: 'x.mzML' }, value)[0].text.split('\n')[0]

  // 两个计数都要出现：只写 "0 spectra" 会被读成坏文件。
  assert.match(headline, /0 spectra/)
  assert.match(headline, /47 chromatograms/)
  assert.match(headline, /chromatogram-only/)
  assert.doesNotMatch(headline, /null/)
})

test('probe headline says a chromatogram count it did not take is unknown', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const value = {
    kind: 'mzml',
    spectrumCount: 3,
    chromatogramCount: null,
    dataKind: 'spectra',
    rtStartMin: 1.0,
    rtEndMin: 2.0,
    sizeMb: 1.0,
    warnings: [],
  }
  const headline = tool.output.render({ source: 'x.mzML' }, value)[0].text.split('\n')[0]

  assert.match(headline, /3 spectra/)
  assert.match(headline, /not counted/)
  assert.doesNotMatch(headline, /null/)
})

test('render reports a chromatogram-only conversion product instead of "0 scans"', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_convert')
  const value = {
    ...fixture('convert'),
    verification: {
      checked: false,
      expectedScans: null,
      actualScans: 0,
      product: { spectra: 0, chromatograms: 47, spectraCounted: true, chromatogramsCounted: true },
    },
  }
  const headline = tool.output.render({ source: 'x.d' }, value)[0].text.split('\n')[0]

  // 两个数必须一起出现：只有 "0 spectra" 会被读成空文件。
  assert.match(headline, /0 spectra, 47 chromatograms/)
  assert.doesNotMatch(headline, /scans expected/)
})

test('render says the chromatogram count is unknown when it was not counted', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_convert')
  const value = {
    ...fixture('convert'),
    verification: {
      checked: false,
      expectedScans: null,
      actualScans: 0,
      product: { spectra: 0, chromatograms: null, spectraCounted: true, chromatogramsCounted: false },
    },
  }
  const headline = tool.output.render({ source: 'x.d' }, value)[0].text.split('\n')[0]

  assert.match(headline, /0 spectra, chromatogram count unknown/)
  assert.doesNotMatch(headline, /null/)
})

test('render leaves a normal conversion headline alone', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_convert')
  const value = {
    ...fixture('convert'),
    verification: {
      checked: false,
      expectedScans: null,
      actualScans: 3877,
      product: { spectra: 3877, chromatograms: 1, spectraCounted: true, chromatogramsCounted: true },
    },
  }
  const headline = tool.output.render({ source: 'x.d' }, value)[0].text.split('\n')[0]

  assert.doesNotMatch(headline, /0 spectra/)
  assert.doesNotMatch(headline, /chromatograms/)
})

test('render turns the real probe payload into readable text', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const blocks = tool.output.render({ source: 'x.d' }, fixture('probe'))
  assert.equal(blocks.length, 1)
  assert.equal(blocks[0].type, 'text')
  assert.match(blocks[0].text, /sample\.d: 87 scans/)
  assert.match(blocks[0].text, /"acqStatus": "complete"/)
})

test('render summarizes a Thermo raw probe without confusing the two kinds', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const value = fixture('probe_thermo')
  const blocks = tool.output.render({ source: 'sample.raw' }, value)

  // 机型/电离/序列号都从 `acquisition` 取（平铺旧键只在旧载荷里才有）。
  assert.match(blocks[0].text, /Test Orbitrap \(electrospray ionization\)/)
  assert.match(blocks[0].text, /Thermo Fisher Scientific/)
  assert.match(blocks[0].text, /42 MS1 spectra/)
  assert.match(blocks[0].text, /SN0000000/)
  // Thermo 的字段名与安捷伦不同，渲染不应退化成 "undefined"。
  assert.doesNotMatch(blocks[0].text, /undefined/)
  assert.ok(blocks[0].text.length < 7000, 'rendered Thermo probe must stay bounded')
})

test('a Thermo payload without acquisition still renders from the flat keys', () => {
  // D6 之前平铺键还在：没有 `acquisition` 的旧载荷/旧档案必须照旧可读。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const blocks = tool.output.render({ source: 'sample.raw' }, fixture('probe_thermo_mrm'))

  assert.match(blocks[0].text, /Test Triple Quad/)
  assert.match(blocks[0].text, /SN0000000/)
  assert.doesNotMatch(blocks[0].text, /undefined/)
})

test('a full-depth probe payload keeps its device list out of the headline', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const base = fixture('probe')
  const value = {
    ...base,
    acquisition: {
      ...base.acquisition,
      devices: [
        { role: 'ms', name: 'QTOF', model: 'G6546A', serial: 'SN0000000' },
        { role: 'auxiliary', name: 'BinPump', model: 'G7112B', serial: 'SN0000001' },
        { role: 'auxiliary', name: 'TCC', model: 'G7116A', serial: 'SN0000002' },
      ],
      sampleFields: { 'Sample Position': 'P1-A1', 'Inj Vol (µl)': '5' },
      sourceFiles: [{ name: 'AcqMethod.xml' }, { name: 'MSScan.bin' }],
    },
  }
  const blocks = tool.output.render({ source: 'x.d' }, value)
  const headline = blocks[0].text.split('\n')[0]

  assert.match(headline, /QTOF \(microelectrospray\)/)
  // 仅换成 full 深度不该把设备清单塞进标题。
  assert.doesNotMatch(headline, /BinPump/)
  assert.ok(blocks[0].text.length < 7000, 'full-depth probe payload must stay bounded')
})

test('the probe headline states the MS1 scan range, in both metadata depths', () => {
  // 扫描范围决定"这份数据能看见什么"（20–150 与 50–1000 是两批数据），而它此前只在
  // full 里：标题与摘要都必须能看到。summary 深度是压平的单值，full 深度只剩逐段列表——
  // 两种形状都要认，否则换个 metadataDepth 标题就把这条丢了。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const base = fixture('probe')

  const renderHeadline = (value) => tool.output.render({ source: 'x.d' }, value)[0].text.split('\n')[0]

  const summaryHeadline = renderHeadline({
    ...base,
    method: { status: 'parsed', summary: { scanRangeMz: [50, 1000], scanRateHz: 1 } },
  })
  assert.match(summaryHeadline, /m\/z 50\.\.1000/)

  const fullHeadline = renderHeadline({
    ...base,
    method: {
      status: 'parsed',
      ms: { experiments: [{ scan: { rangeMz: [50, 1000], scanRateHz: 1 } }] },
    },
  })
  assert.match(fullHeadline, /m\/z 50\.\.1000/)
})

test('the probe headline omits a scan range the segments disagree on', () => {
  // 标题只能给一个值：两段扫的不是一个范围时不写（逐段清单在载荷里），不取第一个。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const value = {
    ...fixture('probe'),
    method: {
      status: 'parsed',
      ms: {
        experiments: [
          { timeSegment: 1, scan: { rangeMz: [20, 150] } },
          { timeSegment: 2, scan: { rangeMz: [50, 1000] } },
        ],
      },
    },
  }
  const headline = tool.output.render({ source: 'x.d' }, value)[0].text.split('\n')[0]

  assert.doesNotMatch(headline, /m\/z/)
})

test('the probe headline states the mzML scan-window range', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const value = {
    kind: 'mzml',
    spectrumCount: 1374,
    chromatogramCount: 3,
    dataKind: 'spectra',
    rtStartMin: 0.0401,
    rtEndMin: 22.9952,
    sizeMb: 120.04,
    mzRange: [49.999871318067, 999.589459928848],
    warnings: [],
  }
  const headline = tool.output.render({ source: 'x.mzML' }, value)[0].text.split('\n')[0]

  // 标题给一位小数就够；精确值留在载荷里。
  assert.match(headline, /m\/z 50\.\.999\.6/)
})

test('render reports an SRM/MRM Thermo probe as a mode, not as "? MS1 spectra"', () => {
  // 没有 MS1、时间轴 0–0 时，`ms1Count ?? '?'` 会渲染成 "? MS1 spectra"，读起来像
  // "没读到"——而真实情况是这份数据本来就没有 MS1，谱图里只剩单点。标题必须改报采集模式。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const blocks = tool.output.render({ source: 'sample.raw' }, fixture('probe_thermo_mrm'))

  assert.match(blocks[0].text, /SRM\/MRM \(no MS1 recorded\)/)
  assert.doesNotMatch(blocks[0].text, /\? MS1 spectra/)
  assert.match(blocks[0].text, /Test Triple Quad/)
  assert.match(blocks[0].text, /SN0000000/)
  assert.doesNotMatch(blocks[0].text, /undefined/)
  assert.ok(blocks[0].text.length < 7000, 'rendered Thermo probe must stay bounded')
})

test('probe headline names the model and the ionization it read', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const value = {
    ...fixture('probe'),
    acquisition: {
      instrumentModel: 'SingleQuadrupole',
      ionization: ['electron ionization'],
      analyzers: ['quadrupole'],
    },
  }
  const blocks = tool.output.render({ source: 'x.d' }, value)

  assert.match(blocks[0].text, /SingleQuadrupole \(electron ionization\)/)
  assert.match(blocks[0].text, /sample\.d: 87 scans/)
})

test('probe exposes the metadata depth, levels and deep switches', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const properties = tool.parameters.properties

  // 这三个开关在 worker 里早就有实现，只差 schema 暴露——A7 要求三层同步。
  assert.deepEqual(properties.metadataDepth?.enum, ['summary', 'full'])
  assert.equal(properties.levels?.type, 'boolean')
  assert.equal(properties.deep?.type, 'boolean')
  assert.equal(properties.timeoutS?.type, 'number')
})

test('render reports the conversion verification outcome', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_convert')
  const blocks = tool.output.render({ source: 'x.d' }, fixture('convert'))
  assert.match(blocks[0].text, /scans expected 87, found 87/)
  assert.match(blocks[0].text, /Converted to /)
})

test('render does not present an unchecked completeness as a shortfall', () => {
  // keepMsLevels 让谱数有意变少（56 -> 45）时，标题若照旧写 "expected 56, found 45"，
  // 读起来像转换被截断，与 warnings、verification.checked 自相矛盾。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_convert')
  const blocks = tool.output.render({ source: 'x.d' }, {
    status: 'converted',
    mzmlPath: 'out.mzML',
    sizeMb: 0.41,
    elapsedS: 0.7,
    verification: { checked: false, expectedScans: 56, actualScans: 45, matches: null },
  })

  assert.match(blocks[0].text, /completeness not checked/)
  assert.doesNotMatch(blocks[0].text, /found 45/)
})

test('render distinguishes a reused mzML from a fresh conversion', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_convert')
  const blocks = tool.output.render({ source: 'x.d' }, fixture('convert_reused'))
  assert.match(blocks[0].text, /\(reused\)/)
  assert.doesNotMatch(blocks[0].text, /scans expected/)
})

test('render summarizes TIC without dumping the curve', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_tic')
  const value = fixture('tic')
  const blocks = tool.output.render({ source: 'x.d' }, value)
  assert.match(blocks[0].text, /TIC \(chromatogram\): 87 points/)
  assert.match(blocks[0].text, /ticComparison/)
  // 完整的 87 点曲线不应出现在渲染结果里。
  assert.ok(blocks[0].text.length < 7000, 'rendered TIC text must stay bounded')
  assert.equal(value.pointCount, 87)
})

test('render summarizes a chromatogram catalogue without dumping every entry', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_chromatogram')
  const value = fixture('chromatogram_list')
  const blocks = tool.output.render({ source: 'x.mzML' }, value)
  // 0 张谱 + 47 条色谱图：标题必须把这两个数都说出来，否则读者会以为文件是空的。
  assert.match(blocks[0].text, /Chromatograms: 47 total in a file with 0 spectra/)
  assert.match(blocks[0].text, /entriesOmitted/)
  assert.ok(blocks[0].text.length < 7000, 'rendered catalogue text must stay bounded')
  assert.equal(value.entries.length, 6)
})

test('render summarizes one chromatogram and keeps its transition identity', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_chromatogram')
  const value = fixture('chromatogram_get')
  const blocks = tool.output.render({ source: 'x.mzML' }, value)
  assert.match(blocks[0].text, /Chromatogram 'SRM SIC 87,46' \(SRM\): 248 points/)
  assert.match(blocks[0].text, /"q1": 87/)
  assert.match(blocks[0].text, /"q3": 46/)
  assert.match(blocks[0].text, /csvQueryPath/)
})

test('a full catalogue payload is truncated by the renderer, not passed through', () => {
  // 一条目录项约 250 字符；40 条就会顶到 7000 字符的渲染上限。这里钉住的是
  // "顶到了会截断"，而不是"默认值刚好不截断"——默认 limit=20 的理由就在这条上。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_chromatogram')
  const base = fixture('chromatogram_list')
  const entries = Array.from({ length: 40 }, (_, index) => ({
    ...base.entries[1],
    index,
    id: `SRM SIC 100,${index}`,
  }))
  const blocks = tool.output.render({ source: 'x.mzML' }, { ...base, entries, entriesOmitted: 7 })
  // renderValue 把正文截到 7000 字符再加一行说明，所以上界是"7000 + 标题 + 说明"。
  assert.ok(blocks[0].text.length < 7400, `the renderer must bound a 40-entry payload, got ${blocks[0].text.length}`)
  assert.match(blocks[0].text, /truncated/)
})

test('a payload that overflows only because of indentation is sent compact', () => {
  // 美化版超 7000 而紧凑版放得下时，缩进不该让载荷被截断。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_probe')
  const rows = Array.from({ length: 200 }, (_, index) => ({ rt: index, level: 1 }))
  const blocks = tool.output.render(
    { source: 'x' },
    { kind: 'mzml', name: 'x.mzML', rows },
  )
  const text = blocks[0].text

  assert.doesNotMatch(text, /truncated/)
  // 紧凑渲染的判据：数组里直接跟对象，没有换行缩进。
  assert.match(text, /"rows":\[\{"rt":0,"level":1\}/)
  assert.ok(text.length < 7000, `compact rendering must stay bounded, got ${text.length}`)
})

test('an oversized payload is bounded by dropping whole keys, and stays valid JSON', () => {
  // 切字符串会产出非法 JSON：模型既解析不了、也看不出少了什么。丢整键则两件事都能做。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_chromatogram')
  const base = fixture('chromatogram_list')
  const entries = Array.from({ length: 40 }, (_, index) => ({
    ...base.entries[1],
    index,
    id: `SRM SIC 100,${index}`,
  }))
  const blocks = tool.output.render({ source: 'x.mzML' }, { ...base, entries, entriesOmitted: 7 })
  const text = blocks[0].text
  const marker = '\n... truncated'

  assert.ok(text.includes(marker), 'the truncation must be declared')
  const body = text.slice(text.indexOf('\n') + 1, text.indexOf(marker))
  const parsed = JSON.parse(body) // 非法 JSON 会在这里抛
  assert.equal(parsed.entries, undefined)
  // 其余键原样保留：被丢的只有那一个，且要点名。
  assert.equal(parsed.entriesOmitted, 7)
  assert.match(text, /omitted 1 key\(s\): entries/)
})

test('render summarizes a spectrum and points at the CSV', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_spectrum')
  const value = fixture('spectrum')
  const blocks = tool.output.render({ source: 'x.d' }, value)
  assert.match(blocks[0].text, /Spectrum at 0\.11335 min \(apex\): 6000 peaks/)
  assert.match(blocks[0].text, /csvPath/)
  assert.ok(blocks[0].text.length < 7000, 'rendered spectrum text must stay bounded')
  // 6000 个峰不应被内联。
  assert.equal(value.allPeaks, undefined)
  assert.ok(Number(value.omittedPeaks) > 5000)
})

test('render reports which m/z range the data actually occupies', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_spectrum')
  const value = fixture('spectrum')
  const blocks = tool.output.render({ source: 'x.d' }, value)
  assert.match(blocks[0].text, /"rawMzMin": 1500\.105/)
  assert.match(blocks[0].text, /"rawMzMax": 2099\.011/)
})

test('render summarizes the scan table and stays bounded', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_scans')
  const value = fixture('scans')
  const blocks = tool.output.render({ source: 'x.d' }, value)
  assert.match(blocks[0].text, /apex .* min/)
  assert.match(blocks[0].text, /recordsOmitted/)
  // 这份载荷没有 transitionCount（抽样或非 MRM）：标题里不该凭空出现 transitions。
  assert.doesNotMatch(blocks[0].text.split('\n')[0], /transitions/)
  assert.ok(blocks[0].text.length < 7000, 'rendered scans text must stay bounded')
})

test('render shows the transition count when the worker counted it', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_scans')
  const value = { ...fixture('scans'), transitionCount: 46 }
  const headline = tool.output.render({ source: 'x.mzML' }, value)[0].text.split('\n')[0]

  assert.match(headline, /46 transitions/)
})

test('render names the slice layout and the suspected per-scan cap', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_peaks')
  const value = fixture('peaks_overview')
  const blocks = tool.output.render({ source: 'x.mzML' }, value)
  const headline = blocks[0].text.split('\n')[0]

  assert.match(headline, /Peaks overview: 1374 scans \(MS1\)/)
  assert.match(headline, /23 slices x 1 min/)
  assert.match(headline, /cap suspected/)
  // 概览必须把切片真正送出去：通用 renderValue 会把 12.8k 的 `slices` 整键删掉，
  // 模型只剩标题。这条钉住"切片行还在"。
  assert.match(blocks[0].text, /365\.1050/)
  assert.match(blocks[0].text, /^slices:$/m)
  assert.doesNotMatch(blocks[0].text, /omitted 1 key/)
  // 概览必须把「背景只报告、不扣除」写在返回里，而不是只在 README。
  assert.match(blocks[0].text, /reported, never subtracted/)
})

test('render points a peaks export at the CSV and the row count', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_peaks')
  const value = fixture('peaks_export')
  const headline = tool.output.render({ source: 'x.mzML' }, value)[0].text.split('\n')[0]

  assert.match(headline, /Peaks export: 241086 rows \/ 299 scans/)
  assert.match(headline, /peaks_76f6dae1\.csv/)
})

test('render counts the parts when an export was split', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_peaks')
  const value = {
    ...fixture('peaks_export'),
    partCount: 3,
    parts: [{ part: 1, rows: 2 }],
    writeCsv: true,
  }
  delete value.csvPath
  const headline = tool.output.render({ source: 'x.mzML' }, value)[0].text.split('\n')[0]

  assert.match(headline, /3 parts/)
  assert.doesNotMatch(headline, /writeCsv=false/)
})

test('render counts the analyzed level, not the whole file, when a level was chosen', () => {
  // 现场：`.d` 有 56 张谱、其中 MS1 只有 11 张；传 readMsLevel=1 后标题写成
  // "56 scans (MS1)"，把总谱数说成了这一级的谱数。标题必须用 scansInWindow。
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_peaks')
  const value = {
    ...fixture('peaks_overview'),
    scanCount: 56,
    scansInWindow: 11,
    readMsLevel: 1,
    scanLevelSource: 'explicit',
    levels: [
      { level: 1, scans: 11, rtRangeMin: [0.0455, 0.8966] },
      { level: 2, scans: 45, rtRangeMin: [0.0962, 0.981] },
    ],
  }
  const headline = tool.output.render({ source: 'x.d' }, value)[0].text.split('\n')[0]

  assert.match(headline, /Peaks overview: 11 scans \(MS1 of 56 total\)/)
})

test('render reports the conversion on a vendor-raw overview', () => {
  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_peaks')
  const value = {
    ...fixture('peaks_overview'),
    conversion: {
      status: 'converted',
      elapsedS: 1.2,
      verification: { matches: true, actualScans: 56 },
    },
  }
  const text = tool.output.render({ source: 'x.d' }, value)[0].text

  assert.match(text, /conversion: converted \(1\.2 s\), 56 scans verified/)
})

test('render explains a multi-level overview and asks for readMsLevel', () => {  const { tools } = registerPlugin()
  const tool = tools.find((entry) => entry.name === 'ms_peaks')
  const value = {
    action: 'overview',
    scanCount: 2,
    readMsLevel: null,
    scanLevelSource: 'ambiguous',
    levels: [
      { level: 1, scans: 1, rtRangeMin: [0.1, 0.1] },
      { level: 2, scans: 1, rtRangeMin: [1.2, 1.2] },
    ],
    slices: null,
    slicesOmitted: 'MULTIPLE_MS_LEVELS',
    hint: '先用 readMsLevel 指定一级',
    warnings: [],
  }
  const text = tool.output.render({ source: 'x.mzML' }, value)[0].text

  assert.match(text.split('\n')[0], /multiple ms levels: choose readMsLevel/)
  assert.match(text, /MS1 1 scans/)
  assert.match(text, /slices omitted: MULTIPLE_MS_LEVELS/)
  assert.match(text, /hint:/)
})

test('ms_peaks forwards readMsLevel as a read filter, never as the conversion msLevel', async () => {
  const bridge = recordingBridge()
  const tool = buildTools(bridge, undefined).find((entry) => entry.name === 'ms_peaks')
  await tool.execute(
    { source: 'C:/data/sample.mzML', action: 'export', readMsLevel: 2, targetsMz: [100.05] },
    inSession(WORKSPACE),
  )
  const args = bridge.calls[0].args
  assert.equal(args.readMsLevel, 2)
  assert.equal('msLevel' in args, false)
  assert.deepEqual(args.targetsMz, [100.05])
  assert.equal(args.action, 'export')
  // 会话内默认落到 <workspace>/output/dsh-ms。
  assert.equal(args.outputDir, join(WORKSPACE, 'output', 'dsh-ms'))
})

test('ms_peaks omits action when the caller did not choose one', async () => {
  const bridge = recordingBridge()
  const tool = buildTools(bridge, undefined).find((entry) => entry.name === 'ms_peaks')
  await tool.execute({ source: 'C:/data/sample.mzML' }, inSession(WORKSPACE))
  assert.equal('action' in bridge.calls[0].args, false)
})

test('a call still naming the pre-rename mode argument is rejected, not defaulted', async () => {
  // 参数根开放：旧键会被静默丢弃，然后走默认值（spectrum→nearest、peaks→overview）。
  // 那会让"我要 apex / 我要 export"变成一次看起来成功的错误结果。
  const bridge = recordingBridge()
  const build = (name) => buildTools(bridge, undefined).find((entry) => entry.name === name)
  await assert.rejects(
    () => build('ms_spectrum').execute(
      { source: 'C:/data/sample.mzML', retentionTimeMin: 1.0, mode: 'apex' },
      inSession(WORKSPACE),
    ),
    /mode was renamed to scanMode/,
  )
  await assert.rejects(
    () => build('ms_peaks').execute(
      { source: 'C:/data/sample.mzML', mode: 'export' },
      inSession(WORKSPACE),
    ),
    /mode was renamed to action/,
  )
  assert.equal(bridge.calls.length, 0, 'a stale argument must not reach the worker')
})

test('every renderer stays within the context budget on real payloads', () => {
  const { tools } = registerPlugin()
  const payloads = {
    ms_probe: 'probe',
    ms_convert: 'convert',
    ms_tic: 'tic',
    ms_chromatogram: 'chromatogram_list',
    ms_spectrum: 'spectrum',
    ms_scans: 'scans',
    ms_peaks: 'peaks_overview',
    ms_eic: 'eic',
    ms_plot: 'plot',
  }
  for (const tool of tools) {
    const blocks = tool.output.render({ source: 'x.d' }, fixture(payloads[tool.name]))
    const text = blocks[0].text
    assert.ok(text.length > 0, `${tool.name} rendered nothing`)
    assert.ok(text.length <= 7100, `${tool.name} rendered ${text.length} chars, over budget`)
  }
})

test('a nonexistent configured interpreter fails at composition, not at first call', () => {
  const ctx = {
    logger: () => ({ info: () => {} }),
    tools: { register: () => {} },
    subprocess: { spawn: () => { throw new Error('unused') } },
    effect: () => {},
  }
  assert.throws(
    () => apply(ctx, { pythonPath: 'Z:/definitely/not/here/python.exe' }),
    /does not exist/,
  )
})

/**
 * A bridge stub that records the arguments of every worker call.
 * @returns {{calls: object[], probe: Function, convert: Function, tic: Function,
 *   chromatogram: Function, spectrum: Function, scans: Function, peaks: Function,
 *   eic: Function, plot: Function}} the recorded calls and the nine worker entry points.
 */
function recordingBridge() {
  const calls = []
  const record = (op) => (args) => {
    calls.push({ op, args })
    return Promise.resolve({})
  }
  return {
    calls,
    probe: record('probe'),
    convert: record('convert'),
    tic: record('tic'),
    chromatogram: record('chromatogram'),
    spectrum: record('spectrum'),
    scans: record('scans'),
    peaks: record('peaks'),
    eic: record('eic'),
    plot: record('plot'),
  }
}

/**
 * An execution identity as the harness hands it to a tool inside a session.
 * @param {string|undefined} cwd - the calling session's workspace.
 * @returns {object} a minimal ToolRunContext.
 */
function inSession(cwd) {
  return { signal: undefined, agent: cwd === undefined ? undefined : { session: { header: { cwd } } } }
}

/** The workspace a conversion is expected to land in for the tests below. */
const WORKSPACE = 'E:/work/project'

test('converted output defaults to the calling session workspace, not the plugin', async () => {
  const bridge = recordingBridge()
  const tools = buildTools(bridge, undefined)
  for (const tool of tools) {
    const args = tool.name === 'ms_spectrum'
      ? { source: 'C:/data/sample.d', retentionTimeMin: 0.1 }
      : tool.name === 'ms_eic'
        ? { source: 'C:/data/sample.d', mz: 100.05 }
        : tool.name === 'ms_chromatogram'
          ? { source: 'C:/data/sample.d', chromatogramId: 'TIC' }
          : tool.name === 'ms_plot'
            ? { source: 'C:/data/sample.d', kind: 'tic' }
            : { source: 'C:/data/sample.d' }
    await tool.execute(args, inSession(WORKSPACE))
  }
  assert.equal(bridge.calls.length, EXPECTED_TOOLS.length)
  for (const call of bridge.calls) {
    assert.equal(
      call.args.outputDir,
      join(WORKSPACE, 'output', 'dsh-ms'),
      `${call.op} must write into the session workspace, under output/dsh-ms`,
    )
  }
})

test('an explicit outputDir wins, and a relative one anchors to the workspace', async () => {
  const bridge = recordingBridge()
  const probe = buildTools(bridge, undefined).find((tool) => tool.name === 'ms_probe')
  await probe.execute({ source: 'C:/data/sample.d', outputDir: 'D:/elsewhere' }, inSession(WORKSPACE))
  await probe.execute({ source: 'C:/data/sample.d', outputDir: 'derived' }, inSession(WORKSPACE))
  assert.equal(bridge.calls[0].args.outputDir, 'D:/elsewhere')
  assert.equal(bridge.calls[1].args.outputDir, join(WORKSPACE, 'derived'))
})

test('a deployment-pinned outputDir outranks the session workspace', async () => {
  const bridge = recordingBridge()
  const probe = buildTools(bridge, 'P:/pinned').find((tool) => tool.name === 'ms_probe')
  await probe.execute({ source: 'C:/data/sample.d' }, inSession(WORKSPACE))
  assert.equal(bridge.calls[0].args.outputDir, 'P:/pinned')
})

test('outside a session no outputDir is sent, leaving the worker default in charge', async () => {
  const bridge = recordingBridge()
  const probe = buildTools(bridge, undefined).find((tool) => tool.name === 'ms_probe')
  await probe.execute({ source: 'C:/data/sample.d' }, inSession(undefined))
  assert.equal('outputDir' in bridge.calls[0].args, false)
})

test('the probe forwards the redactPaths switch to the worker', async () => {
  // 缺陷现场：schema 里写了 `redactPaths`，但 `execute` 的显式白名单漏了它——
  // 工具层传 false 仍然脱敏，而单看 schema 完全正常。
  const bridge = recordingBridge()
  const probe = buildTools(bridge, undefined).find((tool) => tool.name === 'ms_probe')
  await probe.execute({ source: 'C:/data/sample.d' }, inSession(WORKSPACE))
  await probe.execute(
    { source: 'C:/data/sample.d', redactPaths: false },
    inSession(WORKSPACE),
  )

  // 不传就不发键：worker 自己的默认是 true，与"显式传 true"不是同一件事。
  assert.equal('redactPaths' in bridge.calls[0].args, false)
  assert.equal(bridge.calls[1].args.redactPaths, false)
})

/**
 * Vendor mass-spectrometry raw conversion and mzML reading tools.
 *
 * Supports Agilent MassHunter `.d` directories and Thermo `.raw` files; the
 * format is detected from the file content rather than the extension, because
 * Thermo and Waters both use `.raw`.
 *
 * The plugin owns one resident Python worker and contributes eight tools that
 * delegate to it. Every deployment-varying value — interpreter, msconvert path,
 * output directory, termination grace, request deadline — arrives through plugin
 * config, so the bundle patch is the single place a deployment changes them.
 *
 * This plugin deliberately contains no isotope logic. The one plotting tool
 * (ms_plot) renders only what the data tools already computed; it never becomes
 * a second source of numbers.
 *
 * @module dsh-ms
 */

import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { MsBridge, defaultPythonPath } from './bridge.js'
import { registerSkill } from './skill.js'
import { buildTools } from './tools.js'

export const name = 'dsh-ms'
export const inject = ['tools', 'subprocess']

/** Default bound on one worker request: comfortably above msconvert's own 30-minute timeout. */
const DEFAULT_REQUEST_TIMEOUT_MS = 2_400_000

/** Default grace period for terminating the worker's process tree. */
const DEFAULT_GRACE_MS = 5000

/**
 * Build the worker handle and register the spectrum tools.
 * @param {object} ctx - registrant context carrying the tool registry and the process seam.
 * @param {object} [config] - this deployment's interpreter, paths, and deadlines.
 */
export function apply(ctx, config = {}) {
  const logger = typeof ctx.logger === 'function' ? ctx.logger('dsh-ms') : undefined
  const onDiagnostic = (message) => { logger?.info(message) }

  const configuredPath = typeof config.pythonPath === 'string' && config.pythonPath.trim() !== ''
    ? config.pythonPath
    : undefined
  if (configuredPath !== undefined && !existsSync(configuredPath)) {
    // Fail at composition rather than at the first call: a wrong interpreter path
    // would otherwise look like "the spectrum worker failed to start".
    throw new Error(
      `dsh-ms: pythonPath '${configuredPath}' does not exist. Point it at the interpreter that has `
      + 'pymzML installed, which is normally <plugin>/.venv/Scripts/python.exe.',
    )
  }

  const pythonPath = configuredPath ?? defaultPythonPath()
  if (configuredPath === undefined && !existsSync(pythonPath)) {
    onDiagnostic(
      `dsh-ms: no dedicated venv found, so '${pythonPath}' from PATH will be used; it must have pymzML `
      + 'installed or every mzML read will fail.',
    )
  }

  // Values every request inherits unless the tool call overrides them.
  const defaults = {}
  if (typeof config.outputDir === 'string' && config.outputDir.trim() !== '') {
    defaults.outputDir = config.outputDir
  }
  if (typeof config.msconvertPath === 'string' && config.msconvertPath.trim() !== '') {
    defaults.msconvertPath = config.msconvertPath
  }

  const bridge = new MsBridge({
    pythonDir: join(dirname(fileURLToPath(import.meta.url)), '..', 'python'),
    graceMs: config.graceMs ?? DEFAULT_GRACE_MS,
    requestTimeoutMs: config.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS,
    pythonPath,
    ...Object.keys(defaults).length === 0 ? {} : { defaults },
    spawn: (spec) => ctx.subprocess.spawn({
      argv: spec.argv,
      cwd: spec.cwd,
      graceMs: spec.graceMs,
      stdio: { stdin: 'pipe', stdout: 'pipe', stderr: 'pipe' },
    }),
    onDiagnostic,
  })

  const tools = buildTools(bridge, defaults.outputDir)
  for (const tool of tools) {
    ctx.tools.register(tool)
  }
  onDiagnostic(`dsh-ms: registered ${tools.length} tools using interpreter '${pythonPath}'`)
  registerSkill(ctx)
  ctx.effect(() => () => bridge.dispose())
}

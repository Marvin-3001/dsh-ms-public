/**
 * Owns the resident Python worker that does the real work: locating msconvert,
 * converting `.d` to mzML, reading TIC, and reading spectra at a retention time.
 *
 * The wire protocol is line-delimited JSON, one request object per line and
 * exactly one response object per line, matching the `ms_bridge` worker. Requests
 * are serialized: the worker reads stdin line by line, so interleaving two
 * requests would be a protocol error.
 *
 * @module dsh-ms/bridge
 */

import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** A worker line larger than this means the worker is not speaking the protocol. */
const MAX_LINE_BYTES = 4 << 20

/** Retained stderr lines used to explain an unexpected worker exit. */
const STDERR_TAIL_LINES = 20

/** Shared no-op, used to settle the serialization queue. */
function noop() {}

/** A worker failure carrying a machine-readable code the caller may branch on. */
export class MsWorkerError extends Error {
  /**
   * @param {string} code - machine-readable failure code.
   * @param {string} message - human-readable explanation, safe to surface to the model.
   */
  constructor(code, message) {
    super(message)
    this.name = 'MsWorkerError'
    this.code = code
  }
}

/**
 * Split a byte stream into complete lines.
 * @param {import('node:stream').Readable} stream - the readable to consume.
 * @param {(line: string) => void} onLine - called once per non-empty line.
 * @param {() => void} onOversized - called when a line exceeds the cap.
 */
function readLines(stream, onLine, onOversized) {
  let buffer = ''
  stream.setEncoding('utf8')
  stream.on('data', (chunk) => {
    buffer += chunk
    for (;;) {
      const index = buffer.indexOf('\n')
      if (index < 0) break
      const line = buffer.slice(0, index).trim()
      buffer = buffer.slice(index + 1)
      if (line.length > 0) onLine(line)
    }
    if (buffer.length > MAX_LINE_BYTES) {
      buffer = ''
      onOversized()
    }
  })
}

/**
 * Default interpreter: the dedicated venv that ships inside this package.
 *
 * The plugin keeps pymzML out of whatever `python` happens to be on PATH, so the
 * deployment does not have to install anything into its own interpreter.
 * @returns {string} the interpreter path this package would use by default.
 */
export function defaultPythonPath() {
  const venv = join(dirname(fileURLToPath(import.meta.url)), '..', '.venv')
  const candidates = process.platform === 'win32'
    ? [join(venv, 'Scripts', 'python.exe')]
    : [join(venv, 'bin', 'python3'), join(venv, 'bin', 'python')]
  for (const candidate of candidates) {
    if (existsSync(candidate)) return candidate
  }
  // Fall back to PATH so a deployment that installed pymzML itself still works.
  return process.platform === 'win32' ? 'python' : 'python3'
}

/**
 * The plugin's handle on the Python worker.
 *
 * One instance owns at most one live process. A crashed or overdue worker is
 * killed and replaced by the next request.
 */
export class MsBridge {
  /** @type {object} */
  #options
  /** @type {object|undefined} */
  #worker
  /** @type {Promise<void>|undefined} */
  #starting
  /** @type {Map<number, object>} */
  #pending = new Map()
  #nextId = 1
  /** @type {string[]} */
  #stderr = []
  /** @type {Promise<unknown>} */
  #queue = Promise.resolve()
  #disposed = false

  /**
   * @param {object} options - interpreter, paths, deadlines, spawner, diagnostics.
   * @param {string} options.pythonDir - directory holding the `ms_bridge` package.
   * @param {number} options.graceMs - termination grace for the process tree.
   * @param {number} options.requestTimeoutMs - bound on one worker request.
   * @param {(spec: object) => object} options.spawn - spawns the worker process.
   * @param {string} [options.pythonPath] - interpreter to run.
   * @param {Record<string, unknown>} [options.defaults] - deployment defaults merged under every
   *   request's arguments, so config can pin `outputDir` or `msconvertPath` without the model
   *   having to repeat it.
   * @param {(message: string) => void} [options.onDiagnostic] - operator log sink.
   */
  constructor(options) {
    this.#options = options
  }

  /** @returns {string} the interpreter this bridge will run. */
  get pythonPath() {
    return this.#options.pythonPath ?? defaultPythonPath()
  }

  /**
   * Read `.d` metadata without converting anything.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the metadata payload.
   */
  probe(args, signal) {
    return this.#enqueue(() => this.#call('probe', args, signal))
  }

  /**
   * Convert a `.d` directory to mzML and verify the result.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the conversion report.
   */
  convert(args, signal) {
    return this.#enqueue(() => this.#call('convert', args, signal))
  }

  /**
   * Extract the TIC curve.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the TIC summary.
   */
  tic(args, signal) {
    return this.#enqueue(() => this.#call('tic', args, signal))
  }

  /**
   * List the mzML `chromatogramList`, or read one of its curves.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the catalogue or the curve summary.
   */
  chromatogram(args, signal) {
    return this.#enqueue(() => this.#call('chromatogram', args, signal))
  }

  /**
   * Extract the chromatogram of one m/z window (an EIC).
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the EIC summary.
   */
  eic(args, signal) {
    return this.#enqueue(() => this.#call('eic', args, signal))
  }

  /**
   * Read the spectrum at one retention time.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the spectrum summary.
   */
  spectrum(args, signal) {
    return this.#enqueue(() => this.#call('spectrum', args, signal))
  }

  /**
   * Render one TIC or one spectrum to an image and archive a sidecar beside it.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the plot summary.
   */
  plot(args, signal) {
    return this.#enqueue(() => this.#call('plot', args, signal))
  }

  /**
   * Enumerate every retention time with its peak count and TIC.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the scan overview.
   */
  scans(args, signal) {
    return this.#enqueue(() => this.#call('scans', args, signal))
  }

  /**
   * Summarise every peak by time slice, or export a region as a long table.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the overview or export summary.
   */
  peaks(args, signal) {
    return this.#enqueue(() => this.#call('peaks', args, signal))
  }

  /** Terminate the worker and reject anything in flight. Idempotent. */
  async dispose() {
    this.#disposed = true
    await this.#kill('the plugin was disposed')
  }

  /**
   * Serialize one unit of work behind everything already queued.
   * @template T
   * @param {() => Promise<T>} work - the work to run.
   * @returns {Promise<T>} the work's result.
   */
  #enqueue(work) {
    const run = this.#queue.then(work, work)
    this.#queue = run.then(noop, noop)
    return run
  }

  /**
   * Send one request to a live worker.
   * @param {string} op - the worker operation name.
   * @param {Record<string, unknown>} args - JSON arguments for that operation.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the decoded canonical value.
   */
  async #call(op, args, signal) {
    if (signal?.aborted === true) {
      throw new MsWorkerError('ABORTED', `'${op}' was cancelled before it started`)
    }
    const worker = await this.#ensureWorker()
    const merged = this.#options.defaults === undefined
      ? args
      : { ...this.#options.defaults, ...args }
    const value = await this.#exchange(worker, op, merged, signal)
    return /** @type {Record<string, unknown>} */ (value)
  }

  /**
   * Return the live worker, starting one when none is running.
   * @returns {Promise<object>} the live worker handle.
   */
  async #ensureWorker() {
    if (this.#disposed) {
      throw new MsWorkerError('DISPOSED', 'the spectrum worker is no longer available')
    }
    if (this.#worker) return this.#worker
    const inFlight = this.#starting
    if (inFlight) {
      await inFlight
      return this.#requireWorker()
    }
    const attempt = this.#start()
    this.#starting = attempt
    try {
      await attempt
    } finally {
      this.#starting = undefined
    }
    return this.#requireWorker()
  }

  /** @returns {object} the live worker handle. */
  #requireWorker() {
    const worker = this.#worker
    if (!worker) {
      throw new MsWorkerError('WORKER_UNAVAILABLE', 'the spectrum worker is not running')
    }
    return worker
  }

  /** Start the worker and complete the protocol handshake. */
  async #start() {
    const interpreter = this.pythonPath
    await this.#spawnAndHandshake(interpreter)
  }

  /**
   * Spawn the interpreter and confirm it answers `ping`.
   * @param {string} interpreter - the interpreter executable to run.
   */
  async #spawnAndHandshake(interpreter) {
    const worker = this.#options.spawn({
      argv: [interpreter, '-u', '-m', 'ms_bridge'],
      cwd: this.#options.pythonDir,
      graceMs: this.#options.graceMs,
    })
    if (worker.pid === -1) {
      throw new MsWorkerError('SPAWN_FAILED', `spawning '${interpreter}' failed`)
    }
    this.#worker = worker
    this.#stderr = []
    if (worker.stdout) {
      readLines(worker.stdout, (line) => this.#onLine(worker, line), () => this.#onOversizedLine(worker))
    }
    if (worker.stderr) {
      readLines(worker.stderr, (line) => this.#pushStderr(line), noop)
    }
    void worker.done.then(
      (outcome) => this.#onExit(worker, `exited with code ${outcome.exitCode === null ? 'null' : String(outcome.exitCode)}`),
      (error) => this.#onExit(worker, `failed: ${error instanceof Error ? error.message : String(error)}`),
    )

    const hello = await this.#exchange(worker, 'ping', {})
    this.#options.onDiagnostic?.(
      `spectrum worker ready: pymzML ${String(hello.pymzmlVersion)} (interpreter '${interpreter}')`,
    )
    // 本机能不能转厂商原始数据：只在"拿不到 msconvert"时说一句（方案 D2=甲）。
    // 放在握手时而不是插件装载时，是为了保住 worker 的懒启动：为一行日志常驻
    // 拉起一个 Python 进程不划算。第一次调用任何工具时这句话就会进日志。
    const msconvert = hello?.msconvert
    if (msconvert && msconvert.available === false) {
      this.#options.onDiagnostic?.(
        `dsh-ms: msconvert unavailable (${String(msconvert.status)}); vendor raw data cannot be `
        + 'converted (ms_probe still reads Agilent .d metadata)',
      )
    }
  }

  /**
   * Write one request frame and await its response.
   * @param {object} worker - the worker to send to.
   * @param {string} op - the worker operation name.
   * @param {Record<string, unknown>} args - JSON arguments for that operation.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<unknown>} the decoded canonical value.
   */
  #exchange(worker, op, args, signal) {
    const stdin = worker.stdin
    if (!stdin) {
      return Promise.reject(new MsWorkerError('WORKER_NOT_RUNNING', 'the spectrum worker has no stdin'))
    }
    const id = this.#nextId
    this.#nextId += 1
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.#settle(id, new MsWorkerError(
          'TIMEOUT',
          `the spectrum worker did not answer '${op}' within ${this.#options.requestTimeoutMs} ms`,
        ))
        void this.#kill(`'${op}' exceeded its deadline`)
      }, this.#options.requestTimeoutMs)
      const onAbort = () => {
        this.#settle(id, new MsWorkerError('ABORTED', `'${op}' was cancelled`))
        void this.#kill(`'${op}' was cancelled`)
      }
      if (signal) signal.addEventListener('abort', onAbort, { once: true })
      this.#pending.set(id, {
        resolve,
        reject,
        timer,
        cleanup: () => signal?.removeEventListener('abort', onAbort),
      })
      stdin.write(`${JSON.stringify({ id, op, args })}\n`, (error) => {
        if (error) {
          this.#settle(id, new MsWorkerError('WRITE_FAILED', `writing to the spectrum worker failed: ${error.message}`))
        }
      })
    })
  }

  /**
   * Resolve or reject one pending request and release its resources.
   * @param {number} id - the request id.
   * @param {Error} [error] - the failure to reject with; omitted to resolve.
   * @param {unknown} [value] - the value to resolve with.
   */
  #settle(id, error, value) {
    const pending = this.#pending.get(id)
    if (!pending) return
    this.#pending.delete(id)
    clearTimeout(pending.timer)
    pending.cleanup()
    if (error) pending.reject(error)
    else pending.resolve(value)
  }

  /**
   * Handle one response line from the worker.
   * @param {object} worker - the worker that produced it.
   * @param {string} line - the raw line.
   */
  #onLine(worker, line) {
    let frame
    try {
      frame = JSON.parse(line)
    } catch {
      this.#kill('the worker wrote a line that is not JSON')
      return
    }
    if (frame === null || typeof frame !== 'object' || typeof frame.id !== 'number') {
      this.#kill('the worker wrote a frame without a request id')
      return
    }
    if (frame.ok === true) {
      this.#settle(frame.id, undefined, frame.value)
      return
    }
    const error = frame.error ?? {}
    this.#settle(frame.id, new MsWorkerError(
      typeof error.code === 'string' ? error.code : 'WORKER_ERROR',
      typeof error.message === 'string' ? error.message : 'the spectrum worker reported a failure',
    ))
  }

  /**
   * Kill a worker whose output cannot be trusted to stay in sync with requests.
   * @param {object} worker - the offending worker.
   */
  #onOversizedLine(worker) {
    void this.#kill('the worker wrote an oversized line, so the protocol is out of sync')
  }

  /**
   * Record one stderr line, keeping only the tail.
   * @param {string} line - the stderr line.
   */
  #pushStderr(line) {
    this.#stderr.push(line)
    if (this.#stderr.length > STDERR_TAIL_LINES) this.#stderr.shift()
  }

  /**
   * React to the worker exiting: fail everything pending and forget it.
   * @param {object} worker - the worker that exited.
   * @param {string} reason - why it exited.
   */
  #onExit(worker, reason) {
    if (this.#worker === worker) this.#worker = undefined
    const detail = this.#stderr.length > 0 ? `; stderr tail: ${this.#stderr.join(' | ')}` : ''
    const error = new MsWorkerError('WORKER_EXITED', `the spectrum worker ${reason}${detail}`)
    for (const id of [...this.#pending.keys()]) this.#settle(id, error)
  }

  /**
   * Terminate the current worker, if any.
   * @param {string} reason - why it is being killed, for the diagnostic log.
   * @returns {Promise<void>} resolves once the process tree has exited.
   */
  async #kill(reason) {
    const worker = this.#worker
    this.#worker = undefined
    if (!worker) return
    const error = new MsWorkerError('WORKER_RESTARTED', `the spectrum worker was restarted because ${reason}`)
    for (const id of [...this.#pending.keys()]) this.#settle(id, error)
    try {
      worker.terminate()
      await worker.waitForExit()
    } catch {
      // Termination is best-effort; the next request starts a fresh worker.
    }
  }
}

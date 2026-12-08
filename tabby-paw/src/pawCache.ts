/**
 * Paw's clipboard-image pipeline for Tabby, kept free of Angular and Electron imports so
 * it can be exercised directly.
 *
 * Configuration comes from `~/.config/paw/config.json` -- the same file the tmux script
 * and the iTerm2 plugin read. Tabby used to keep its own camelCase copy in Tabby's
 * settings, which meant the cache quota simply did not apply to anything Tabby wrote.
 *
 * Deleting from the cache is not implemented here and must not be: quota-driven bulk
 * deletion lives only in paw_cache.py. This module hands it the job and gets out of the
 * way.
 */
import { spawn, spawnSync } from 'child_process'
import { randomBytes } from 'crypto'
import * as fs from 'fs'
import * as os from 'os'
import * as path from 'path'

export const DEFAULT_SAVE_DIRECTORY = '~/.config/paw/images'
// Tabby keeps its historical `clipboard_` prefix. R21 requires reading the same
// config.json as the other writers, not the same default name -- and adopting the shared
// default would newly let a Tabby paste and a tmux paste in the same second collide on
// one filename and silently overwrite each other. paw_cache.py owns both spellings.
export const DEFAULT_FILENAME_FORMAT = 'clipboard_%Y%m%d_%H%M%S'
export const DEFAULT_OUTPUT_FORMAT = '{path}'
// Must equal paw_cache.py's DEFAULT_MAX_CACHE_BYTES; a static test asserts they agree.
export const DEFAULT_MAX_CACHE_BYTES = 1073741824

const PYTHON_CANDIDATES = ['python3', '/usr/bin/python3']
const QUOTA_FIELDS = ['allowed', 'enforced', 'size', 'max', 'reason_code', 'reason']
const DANGEROUS_FRAGMENTS = ['/', '..', '\n', '\0']
const CLEANUP_STATUS_NOTES: { [code: number]: string } = {
    3: 'another cleanup is already running',
    4: 'stopped at its per-run deletion cap; the cache is still above target',
    6: 'deleted nothing because its audit log is unavailable',
}

let resolvedPython: string | null = null

export interface PasteConfig {
    saveDirectory: string
    filenameFormat: string
    outputFormat: string
    /** The configured limit, or null when it cannot be trusted and must be asked for. */
    maxCacheBytes: number | null
    invalid: boolean
}

export interface QuotaDecision {
    allowed: boolean
    enforced: boolean
    size: number
    max: number
    reason_code: string
    reason: string
}

export function pawDirectory (): string {
    return path.join(os.homedir(), '.config', 'paw')
}

export function cacheScriptPath (): string {
    return path.join(pawDirectory(), 'paw_cache.py')
}

export function expandHome (target: string): string {
    return target.startsWith('~') ? path.join(os.homedir(), target.slice(1)) : target
}

/** Control characters would let a pasted filename forge log lines. */
function sanitiseForLog (message: string): string {
    return message.replace(/[\x00-\x1f\x7f]/g, character =>
        '\\x' + character.charCodeAt(0).toString(16).padStart(2, '0'))
}

export function appendLog (message: string): void {
    const stamp = new Date().toISOString().replace('T', ' ').slice(0, 19)
    try {
        fs.mkdirSync(pawDirectory(), { recursive: true })
        fs.appendFileSync(
            path.join(pawDirectory(), 'paw.log'),
            `${stamp} [tabby-paw] ${sanitiseForLog(message)}\n`,
        )
    } catch {
        // The log is best-effort; losing it must not cost the user their paste.
    }
}

/**
 * A wrong-typed field is an invalid config, not a silent substitution: K17 says such a
 * config still saves, but the user has to be told, so the caller records `invalid`.
 */
function readString (source: any, key: string, fallback: string, problems: string[]): string {
    const value = source[key]
    if (value === undefined) {
        return fallback
    }
    if (typeof value === 'string') {
        return value
    }
    const kind = value === null ? 'null' : Array.isArray(value) ? 'an array' : typeof value
    problems.push(`paste_image.${key} is ${kind}`)
    return fallback
}

export function loadPasteConfig (): PasteConfig {
    const defaults: PasteConfig = {
        saveDirectory: DEFAULT_SAVE_DIRECTORY,
        filenameFormat: DEFAULT_FILENAME_FORMAT,
        outputFormat: DEFAULT_OUTPUT_FORMAT,
        maxCacheBytes: DEFAULT_MAX_CACHE_BYTES,
        invalid: false,
    }
    const configPath = path.join(pawDirectory(), 'config.json')
    let document: any
    try {
        if (!fs.existsSync(configPath)) {
            return defaults
        }
        document = JSON.parse(fs.readFileSync(configPath, 'utf8'))
    } catch (error) {
        appendLog(`Paw config is unreadable (${error}); using defaults`)
        return { ...defaults, invalid: true }
    }
    if (!document || typeof document !== 'object' || Array.isArray(document)) {
        appendLog('Paw config is not an object; using defaults')
        return { ...defaults, invalid: true }
    }
    const section = document.paste_image
    if (section === undefined) {
        return defaults
    }
    if (!section || typeof section !== 'object' || Array.isArray(section)) {
        appendLog('Paw config paste_image is not an object; using defaults')
        return { ...defaults, invalid: true }
    }
    const problems: string[] = []
    const configuredMax = section.max_cache_bytes === undefined
        ? DEFAULT_MAX_CACHE_BYTES
        : section.max_cache_bytes
    // Not trustworthy means "ask paw_cache.py", never "guess": a writer that assumed the
    // default here could skip a call the component would have refused.
    const trustedMax = typeof configuredMax === 'number' && Number.isInteger(configuredMax)
        && configuredMax > 0 ? configuredMax : null
    if (trustedMax === null) {
        problems.push('paste_image.max_cache_bytes is not a positive integer')
    }
    if (section.cleanup_enabled !== undefined && typeof section.cleanup_enabled !== 'boolean') {
        problems.push('paste_image.cleanup_enabled is not a boolean')
    }
    const config = {
        saveDirectory: readString(section, 'save_directory', defaults.saveDirectory, problems),
        filenameFormat: readString(section, 'filename_format', defaults.filenameFormat, problems),
        outputFormat: readString(section, 'output_format', defaults.outputFormat, problems),
        maxCacheBytes: trustedMax,
        invalid: problems.length > 0,
    }
    for (const problem of problems) {
        appendLog(`Paw config is invalid: ${problem}; using the default`)
    }
    return config
}

export function isDangerous (value: string): boolean {
    return DANGEROUS_FRAGMENTS.some(fragment => value.indexOf(fragment) !== -1)
}

function pad (value: number): string {
    return String(value).padStart(2, '0')
}

function formatToken (token: string, when: Date): string | null {
    switch (token) {
        case 'Y': return String(when.getFullYear())
        case 'm': return pad(when.getMonth() + 1)
        case 'd': return pad(when.getDate())
        case 'H': return pad(when.getHours())
        case 'M': return pad(when.getMinutes())
        case 'S': return pad(when.getSeconds())
        default: return null
    }
}

/**
 * Expand the shared strftime subset. An unsupported directive falls back to the built-in
 * format rather than being written literally: paw_cache.py derives its ownership pattern
 * from the same subset (K13), so a name it cannot derive would never be reclaimed.
 */
export function expandFilenameFormat (format: string, when: Date): { name: string, usedFallback: boolean } {
    const pieces: string[] = []
    for (let index = 0; index < format.length; index++) {
        const character = format[index]
        if (character !== '%') {
            pieces.push(character)
            continue
        }
        const replacement = index + 1 < format.length ? formatToken(format[index + 1], when) : null
        if (replacement === null) {
            return { name: expandFilenameFormat(DEFAULT_FILENAME_FORMAT, when).name, usedFallback: true }
        }
        pieces.push(replacement)
        index++
    }
    return { name: pieces.join(''), usedFallback: false }
}

/** `String.replace` treats `$&` and friends specially, which a file path must not trip. */
function substitute (template: string, token: string, value: string): string {
    return template.split(token).join(value)
}

export function formatOutput (template: string, filepath: string, filename: string, directory: string): string {
    let output = substitute(template, '{path}', filepath)
    output = substitute(output, '{filename}', filename)
    return substitute(output, '{dir}', directory)
}

function usableQuotaPayload (payload: any, status: number): payload is QuotaDecision {
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
        return false
    }
    const keys = Object.keys(payload).sort()
    if (keys.join(',') !== QUOTA_FIELDS.slice().sort().join(',')) {
        return false
    }
    if (typeof payload.allowed !== 'boolean' || typeof payload.enforced !== 'boolean') {
        return false
    }
    if (!Number.isInteger(payload.size) || !Number.isInteger(payload.max)) {
        return false
    }
    if (typeof payload.reason_code !== 'string' || typeof payload.reason !== 'string') {
        return false
    }
    // Only exit code 5 refuses a save. A payload that contradicts its own exit code is an
    // integration fault, not a verdict Paw may act on.
    return payload.allowed === (status !== 5)
}

/**
 * Ask paw_cache.py whether an image of this size may be saved.
 *
 * Returns null when it cannot answer -- a missing or broken cache component means the
 * quota is simply not in force, never that the user loses their paste.
 */
export function checkQuota (size: number): QuotaDecision | null {
    const script = cacheScriptPath()
    if (!fs.existsSync(script)) {
        return null
    }
    const candidates = resolvedPython ? [resolvedPython] : PYTHON_CANDIDATES
    for (const candidate of candidates) {
        const result = spawnSync(
            candidate,
            [script, 'check-quota', '--size', String(size), '--json'],
            { encoding: 'utf8', timeout: 10000 },
        )
        if (result.error && (result.error as any).code === 'ENOENT') {
            continue
        }
        if (result.error) {
            appendLog(`Cache quota check failed: ${result.error}`)
            return null
        }
        resolvedPython = candidate
        let payload: any
        try {
            payload = JSON.parse(result.stdout)
        } catch (error) {
            appendLog('Cache quota check returned output that is not JSON')
            return null
        }
        if (!usableQuotaPayload(payload, result.status === null ? -1 : result.status)) {
            appendLog(`Cache quota check returned an unusable answer (status ${result.status})`)
            return null
        }
        return payload
    }
    appendLog('Cache quota check skipped: no python3 interpreter was found')
    return null
}

/**
 * Create a file this run exclusively owns, then write it.
 *
 * A successful `wx` open is what establishes ownership, and ownership is what makes a
 * later delete safe. A name that already exists therefore has to be retried under a new
 * name -- reporting the collision and then deleting the colliding path would be deleting
 * somebody else's file. Mode 0600 keeps the cache private.
 *
 * Also: single files, never a directory. Reclaiming a directory would require a recursive
 * delete, and this module must not contain one.
 */
function defaultTempName (prefix: string): string {
    return `${prefix}${process.pid}-${randomBytes(6).toString('hex')}`
}

export function writeOwnedFile (
    directory: string,
    prefix: string,
    data: Buffer,
    what: string,
    nameFor: (prefix: string) => string = defaultTempName,
): string | null {
    for (let attempt = 0; attempt < 8; attempt++) {
        const candidate = path.join(directory, nameFor(prefix))
        let handle: number
        try {
            handle = fs.openSync(candidate, 'wx', 0o600)
        } catch (error) {
            if ((error as any).code === 'EEXIST') {
                continue
            }
            appendLog(`Cannot create the ${what}: ${error}`)
            return null
        }
        try {
            try {
                fs.writeFileSync(handle, data)
            } finally {
                fs.closeSync(handle)
            }
        } catch (error) {
            appendLog(`Cannot write the ${what}: ${error}`)
            // Safe to remove: the open above proved this name belongs to this run.
            removeTransactionFile(candidate, what)
            return null
        }
        return candidate
    }
    appendLog(`Cannot create the ${what}: no free name was available`)
    return null
}

function removeTransactionFile (target: string, what: string): void {
    try {
        // Exactly the one file this run created, and only ever a path returned by
        // writeOwnedFile(). Never a directory, never a pattern.
        fs.unlinkSync(target)
    } catch (error) {
        if ((error as any).code !== 'ENOENT') {
            appendLog(`Could not remove the ${what}: ${error}`)
        }
    }
}

/**
 * May this size be saved without asking paw_cache.py? (K18)
 *
 * Exported so the differential test can observe the writer's own rule rather than a copy
 * of it: a copy drifts together with the thing it is meant to police.
 */
export function quotaShortcutApplies (size: number, config: PasteConfig): boolean {
    return config.maxCacheBytes !== null && size <= config.maxCacheBytes
}

/** Cleanup children this process started, so a caller can wait for them to finish. */
export const pendingCleanups: any[] = []

/**
 * Hand the disk budget back to paw_cache.py without blocking the paste.
 *
 * The exclude file names the image just published so the cleaner cannot delete it
 * (K11/S8), and it is reclaimed only once the detached child has exited -- removing it
 * straight after spawn would race the child to its own argument.
 */
export function triggerCacheCleanup (basename: string): void {
    const script = cacheScriptPath()
    if (!fs.existsSync(script)) {
        appendLog('Paw cache component is not installed; skipping cleanup')
        return
    }
    // Assigned straight from writeOwnedFile, with no forwarding wrapper: a wrapper that
    // takes a string parameter would let any path reach the delete helper, which is the
    // hole the ownership gate exists to close.
    const excludeFile = writeOwnedFile(
        os.tmpdir(),
        'paw-exclude-',
        Buffer.concat([Buffer.from(basename, 'utf8'), Buffer.from([0])]),
        'cache exclude file',
    )
    if (!excludeFile) {
        return
    }
    let reclaimed = false
    const reclaim = () => {
        if (!reclaimed) {
            reclaimed = true
            removeTransactionFile(excludeFile, 'cache exclude file')
        }
    }
    const forget = (child: any) => {
        const index = pendingCleanups.indexOf(child)
        if (index >= 0) {
            pendingCleanups.splice(index, 1)
        }
    }
    try {
        // checkQuota normally memoises the working interpreter first, but cleanup must not
        // depend on that call order: fall back to the first candidate and let the `error`
        // handler reclaim the exclude file if it is not there.
        const child = spawn(
            resolvedPython || PYTHON_CANDIDATES[0],
            [script, 'clean', '--exclude-file', excludeFile],
            { detached: true, stdio: 'ignore' },
        )
        pendingCleanups.push(child)
        child.on('error', error => {
            appendLog(`Cache cleanup could not start: ${error}`)
            reclaim()
            forget(child)
        })
        child.on('exit', code => {
            if (code) {
                appendLog(`Cache cleanup ${CLEANUP_STATUS_NOTES[code] || `failed with status ${code}`}`)
            }
            reclaim()
            forget(child)
        })
        child.unref()
    } catch (error) {
        appendLog(`Cache cleanup could not start: ${error}`)
        reclaim()
    }
}

/**
 * Save clipboard PNG bytes and return the text to send, or null to defer to Tabby's own
 * paste. Nothing is written unless the name is safe and the quota allows it.
 */
export function saveClipboardImage (imageData: Buffer, when: Date): string | null {
    const config = loadPasteConfig()
    if (config.invalid) {
        appendLog('Paw config is invalid; paste image settings fell back to defaults')
    }
    if (isDangerous(config.filenameFormat)) {
        appendLog('Invalid filename_format; refusing image write')
        return null
    }
    const expanded = expandFilenameFormat(config.filenameFormat, when)
    if (expanded.usedFallback) {
        appendLog('Unsupported filename_format directive; using the built-in format')
    }
    if (isDangerous(expanded.name)) {
        appendLog('Invalid generated filename; refusing image write')
        return null
    }

    const filename = `${expanded.name}.png`
    const saveDirectory = expandHome(config.saveDirectory)
    const filepath = path.join(saveDirectory, filename)
    const output = formatOutput(config.outputFormat, filepath, filename, saveDirectory)
    if (output.indexOf('\n') !== -1) {
        appendLog('Refusing to send text containing a newline')
        return null
    }

    // Of the five K17 rows, only single-file-over-quota refuses, and it requires
    // size > max. Below the configured limit every row saves, so the paste pays no
    // subprocess to find that out. The component still owns every refusal.
    const decision = quotaShortcutApplies(imageData.length, config)
        ? null
        : checkQuota(imageData.length)
    if (decision && decision.reason_code === 'invalid-config') {
        appendLog(`Paw config is invalid (${decision.reason}); the cache quota is not enforced`)
    }
    if (decision && !decision.allowed) {
        appendLog(`Refusing to save image: ${decision.reason} (size=${decision.size} max=${decision.max})`)
        return null
    }

    try {
        fs.mkdirSync(saveDirectory, { recursive: true })
    } catch (error) {
        appendLog(`Failed to save image: ${error}`)
        return null
    }
    const staged = writeOwnedFile(saveDirectory, '.paw-tmp-', imageData, 'staged image')
    if (!staged) {
        return null
    }
    try {
        // Publish by rename so a cleaner scanning concurrently never sees a half-written
        // PNG, which it would classify as unowned and then never reclaim.
        fs.renameSync(staged, filepath)
    } catch (error) {
        appendLog(`Failed to save image: ${error}`)
        removeTransactionFile(staged, 'staged image')
        return null
    }

    triggerCacheCleanup(filename)
    return output
}

/** macOS puts a file's icon on the clipboard as an image when the file itself is copied. */
export function clipboardHasFileUrl (formats: string[]): boolean {
    return formats.some(format =>
        format.indexOf('file-url') !== -1 || format.indexOf('NSFilenames') !== -1
        // Electron can expose macOS file URLs under the standard URI-list name instead.
        // Tabby 1.0.238 reports Finder copies as text/plain,text/uri-list.
        || format === 'text/uri-list')
}

export function readClipboardImage (clipboard: any): Buffer | null {
    try {
        const image = clipboard.readImage()
        if (image && !image.isEmpty()) {
            return image.toPNG()
        }
    } catch (error) {
        appendLog(`Could not read the clipboard image: ${error}`)
    }
    return null
}

/**
 * The pasteboard's format names, or null when they cannot be read.
 */
export function clipboardFormats (clipboard: any): string[] | null {
    if (!clipboard) {
        return null
    }
    try {
        return clipboard.availableFormats() || []
    } catch (error) {
        appendLog(`Could not inspect the clipboard: ${error}`)
        return null
    }
}

/**
 * Decide what Cmd+V should insert once files have been ruled out: the path of a clipboard
 * image, or null to run Tabby's own paste. pawPaste rules files out first. Finder puts a copied
 * file's icon on the clipboard too, and that icon is only saved when no path of that file is
 * usable, just as the tmux path does.
 */
export function pasteDecision (clipboard: any, when: Date): string | null {
    if (!clipboard) {
        return null
    }
    const imageData = readClipboardImage(clipboard)
    if (!imageData) {
        return null
    }
    return saveClipboardImage(imageData, when)
}

/**
 * Test seam: the memoised interpreter must not leak between cases, and a test needs a way
 * to make the cleanup child genuinely fail to start.
 */
export function setPythonForTesting (interpreter: string | null): void {
    resolvedPython = interpreter
}

export function resetPythonForTesting (): void {
    resolvedPython = null
}

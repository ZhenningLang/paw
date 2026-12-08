import { test } from 'node:test'
import { spawnSync } from 'child_process'
import * as assert from 'node:assert/strict'
import * as fs from 'fs'
import * as os from 'os'
import * as path from 'path'

import * as paw from '../src/pawCache'

const PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])

// Captured before any test redirects TMPDIR, so sandboxes are siblings rather than
// nesting one inside the previous one's temp directory.
const SYSTEM_TMP = os.tmpdir()

// A stand-in for paw_cache.py: answers check-quota from a canned payload and records what
// `clean` was actually handed, so the cross-language contract is exercised against a real
// child process.
const FAKE_CACHE = `import os
import sys
import time

arguments = sys.argv[1:]
if arguments and arguments[0] == "check-quota":
    with open(RECORD + ".quota", "w") as handle:
        handle.write(" ".join(arguments))
    sys.stdout.write(QUOTA_STDOUT)
    raise SystemExit(QUOTA_EXIT)

while BARRIER and os.path.exists(BARRIER):
    time.sleep(0.005)

payload = b""
if "--exclude-file" in arguments:
    with open(arguments[arguments.index("--exclude-file") + 1], "rb") as handle:
        payload = handle.read()
with open(RECORD, "wb") as handle:
    handle.write("\\0".join(arguments).encode("utf-8") + b"\\n")
    handle.write(payload)
raise SystemExit(CLEAN_EXIT)
`

interface Sandbox {
    home: string
    record: string
    barrier: string
}

// Every sandbox this run created, so the final sweep can prove none of them still holds
// an exclude file and then reclaim them. Leaving them behind is what made the top-level
// leak gate blind: it only ever looked at the shared temp directory's own entries.
const SANDBOXES: string[] = []

function sandbox (): Sandbox {
    const home = fs.mkdtempSync(path.join(SYSTEM_TMP, 'paw-tabby-test-'))
    SANDBOXES.push(home)
    process.env.HOME = home
    // Exclude files land in os.tmpdir(); without this they accumulate in the shared
    // system temp directory and the "nothing leaked" assertions look at the wrong place.
    const temp = path.join(home, 'tmp')
    fs.mkdirSync(temp, { recursive: true })
    process.env.TMPDIR = temp
    paw.resetPythonForTesting()
    fs.mkdirSync(path.join(home, '.config', 'paw'), { recursive: true })
    return { home, record: path.join(home, 'record'), barrier: path.join(home, 'barrier') }
}

function writeConfig (box: Sandbox, document: string): void {
    fs.writeFileSync(path.join(box.home, '.config', 'paw', 'config.json'), document)
}

function writeFakeCache (box: Sandbox, options: {
    quotaStdout?: string
    quotaExit?: number
    cleanExit?: number
    useBarrier?: boolean
} = {}): void {
    const header = [
        `QUOTA_STDOUT = ${JSON.stringify(options.quotaStdout || '')}`,
        `QUOTA_EXIT = ${options.quotaExit || 0}`,
        `CLEAN_EXIT = ${options.cleanExit || 0}`,
        `RECORD = ${JSON.stringify(box.record)}`,
        `BARRIER = ${options.useBarrier ? JSON.stringify(box.barrier) : 'None'}`,
        '',
    ].join('\n')
    fs.writeFileSync(path.join(box.home, '.config', 'paw', 'paw_cache.py'), header + FAKE_CACHE)
}

function quotaJson (overrides: Partial<paw.QuotaDecision> = {}): string {
    return JSON.stringify({
        allowed: true,
        enforced: true,
        size: 8,
        max: 4096,
        reason_code: 'within-cache-limit',
        reason: 'size is within the cache limit',
        ...overrides,
    })
}

function readLog (box: Sandbox): string {
    const logPath = path.join(box.home, '.config', 'paw', 'paw.log')
    return fs.existsSync(logPath) ? fs.readFileSync(logPath, 'utf8') : ''
}

function imagesIn (box: Sandbox): string[] {
    const directory = path.join(box.home, '.config', 'paw', 'images')
    return fs.existsSync(directory) ? fs.readdirSync(directory).sort() : []
}

/** Bounded wait that reports rather than throws, so callers can still clean up. */
async function settle (predicate: () => boolean): Promise<boolean> {
    for (let attempt = 0; attempt < 1000; attempt++) {
        if (predicate()) {
            return true
        }
        await new Promise(resolve => setTimeout(resolve, 10))
    }
    return false
}

async function waitFor (predicate: () => boolean, what: string): Promise<void> {
    for (let attempt = 0; attempt < 1000; attempt++) {
        if (predicate()) {
            return
        }
        await new Promise(resolve => setTimeout(resolve, 10))
    }
    assert.fail(`timed out waiting for ${what}`)
}

function excludeTemps (): string[] {
    return fs.readdirSync(os.tmpdir()).filter(name => name.startsWith('paw-exclude'))
}

/** Every `paw-exclude*` under `root`, at any depth. */
function excludeFilesUnder (root: string): string[] {
    const found: string[] = []
    const walk = (directory: string) => {
        for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
            const full = path.join(directory, entry.name)
            if (entry.isDirectory()) {
                walk(full)
            } else if (entry.name.startsWith('paw-exclude')) {
                found.push(full)
            }
        }
    }
    walk(root)
    return found
}

const WHEN = new Date(2026, 0, 2, 3, 4, 5)

test('config comes from the shared snake_case file', () => {
    const box = sandbox()
    assert.deepEqual(paw.loadPasteConfig(), {
        saveDirectory: paw.DEFAULT_SAVE_DIRECTORY,
        filenameFormat: paw.DEFAULT_FILENAME_FORMAT,
        outputFormat: paw.DEFAULT_OUTPUT_FORMAT,
        maxCacheBytes: paw.DEFAULT_MAX_CACHE_BYTES,
        invalid: false,
    })

    writeConfig(box, JSON.stringify({
        paste_image: {
            save_directory: '~/shots',
            filename_format: 'paw_%Y%m%d',
            output_format: '![]({path})',
        },
    }))
    assert.deepEqual(paw.loadPasteConfig(), {
        saveDirectory: '~/shots',
        filenameFormat: 'paw_%Y%m%d',
        outputFormat: '![]({path})',
        maxCacheBytes: paw.DEFAULT_MAX_CACHE_BYTES,
        invalid: false,
    })
})

test('a camelCase Tabby-style config is not consumed', () => {
    const box = sandbox()
    writeConfig(box, JSON.stringify({ paw: { pasteImage: { saveDirectory: '~/wrong' } } }))
    assert.equal(paw.loadPasteConfig().saveDirectory, paw.DEFAULT_SAVE_DIRECTORY)
})

test('a broken config is reported and falls back instead of failing silently', () => {
    for (const document of ['{not json}', '[]', JSON.stringify({ paste_image: [] })]) {
        const box = sandbox()
        writeConfig(box, document)
        const config = paw.loadPasteConfig()
        assert.equal(config.invalid, true)
        assert.equal(config.saveDirectory, paw.DEFAULT_SAVE_DIRECTORY)
        assert.match(readLog(box), /Paw config/)
    }
})

test('a wrong-typed field is reported, defaulted, and still saves', () => {
    const cases: Array<[string, string]> = [
        ['save_directory', '[]'],
        ['save_directory', '7'],
        ['filename_format', '7'],
        ['output_format', 'null'],
        ['output_format', '{"a":1}'],
        ['cleanup_enabled', '"yes"'],
        ['max_cache_bytes', '"4096"'],
        ['max_cache_bytes', '0'],
    ]
    for (const [field, raw] of cases) {
        const box = sandbox()
        writeConfig(box, `{"paste_image": {"${field}": ${raw}}}`)
        writeFakeCache(box, { quotaStdout: quotaJson() })

        const config = paw.loadPasteConfig()
        assert.equal(config.invalid, true, `${field}=${raw}`)
        assert.match(readLog(box), new RegExp(`Paw config is invalid.*${field}`), `${field}=${raw}`)

        // K17: an invalid config still saves.
        assert.notEqual(paw.saveClipboardImage(PNG, WHEN), null, `${field}=${raw}`)
        assert.equal(imagesIn(box).length, 1, `${field}=${raw}`)
    }
})

test('an untrusted limit is never replaced by the default', () => {
    for (const raw of ['"4096"', '0', '-1', 'null', 'true', '1.5']) {
        const box = sandbox()
        writeConfig(box, `{"paste_image": {"max_cache_bytes": ${raw}}}`)
        // null means "ask paw_cache.py"; assuming the default would let the writer skip a
        // call the component would have refused.
        assert.equal(paw.loadPasteConfig().maxCacheBytes, null, raw)
    }
})

test('the shared strftime subset expands, and anything else falls back', () => {
    assert.deepEqual(paw.expandFilenameFormat('%Y%m%d_%H%M%S', WHEN), {
        name: '20260102_030405',
        usedFallback: false,
    })
    assert.deepEqual(paw.expandFilenameFormat('paw_%Y-%m-%d', WHEN), {
        name: 'paw_2026-01-02',
        usedFallback: false,
    })
    for (const format of ['%x', '%D', 'trailing%']) {
        const expanded = paw.expandFilenameFormat(format, WHEN)
        assert.equal(expanded.usedFallback, true, format)
        assert.equal(expanded.name, 'clipboard_20260102_030405', format)
    }
})

test('dangerous filename formats are refused before anything is written', () => {
    for (const format of ['nested/%Y', '../%Y', 'line\n%Y', 'nul\0%Y']) {
        const box = sandbox()
        writeConfig(box, JSON.stringify({ paste_image: { filename_format: format } }))
        writeFakeCache(box, { quotaStdout: quotaJson() })

        assert.equal(paw.saveClipboardImage(PNG, WHEN), null, format)
        assert.deepEqual(imagesIn(box), [])
        assert.equal(fs.existsSync(box.record), false)
        assert.match(readLog(box), /refusing image write/)
    }
    assert.equal(paw.isDangerous('clipboard_20260102_030405'), false)
    assert.equal(paw.isDangerous('a/b'), true)
})

test('output substitution does not treat a path as a replacement pattern', () => {
    assert.equal(paw.formatOutput('{path}', '/tmp/$&x/a.png', 'a.png', '/tmp/$&x'), '/tmp/$&x/a.png')
    assert.equal(
        paw.formatOutput('{dir}|{filename}|{path}', '/d/a.png', 'a.png', '/d'),
        '/d|a.png|/d/a.png',
    )
})

test('an output template containing a newline is refused', () => {
    const box = sandbox()
    writeConfig(box, JSON.stringify({ paste_image: { output_format: '{path}\nwhoami' } }))
    writeFakeCache(box, { quotaStdout: quotaJson() })

    assert.equal(paw.saveClipboardImage(PNG, WHEN), null)
    assert.deepEqual(imagesIn(box), [])
    assert.match(readLog(box), /newline/)
})

test('a published image is excluded from the cleanup it triggers', async () => {
    const box = sandbox()
    writeFakeCache(box, { quotaStdout: quotaJson(), useBarrier: true })
    fs.writeFileSync(box.barrier, 'held')

    const before = excludeTemps()
    const output = paw.saveClipboardImage(PNG, WHEN)

    assert.equal(output, path.join(box.home, '.config', 'paw', 'images', 'clipboard_20260102_030405.png'))
    assert.deepEqual(imagesIn(box), ['clipboard_20260102_030405.png'])

    // The child is still blocked, so its exclude file must not have been reclaimed yet.
    const added = excludeTemps().filter(name => before.indexOf(name) === -1)
    assert.equal(added.length, 1)
    const excludeFile = path.join(os.tmpdir(), added[0])
    assert.ok(fs.statSync(excludeFile).isFile(), 'the exclude must be a file, not a directory')
    assert.equal(fs.statSync(excludeFile).mode & 0o777, 0o600)

    fs.unlinkSync(box.barrier)
    await waitFor(() => fs.existsSync(box.record), 'the cleaner to record its arguments')
    await waitFor(() => !fs.existsSync(excludeFile), 'the exclude file to be reclaimed')

    const recorded = fs.readFileSync(box.record)
    const separator = recorded.indexOf(0x0a)
    assert.deepEqual(recorded.slice(0, separator).toString().split('\0'), [
        'clean', '--exclude-file', excludeFile,
    ])
    assert.deepEqual(recorded.slice(separator + 1), Buffer.from('clipboard_20260102_030405.png\0'))
})

test('an oversized image is never written and never sent', () => {
    const box = sandbox()
    const images = path.join(box.home, '.config', 'paw', 'images')
    fs.mkdirSync(images, { recursive: true })
    const neighbour = path.join(images, '20250101_000000.png')
    fs.writeFileSync(neighbour, 'keep')
    writeConfig(box, JSON.stringify({ paste_image: { max_cache_bytes: 4 } }))
    writeFakeCache(box, {
        quotaStdout: quotaJson({
            allowed: false, size: 8, max: 4, reason_code: 'single-file-over-quota', reason: 'too big',
        }),
        quotaExit: 5,
    })

    assert.equal(paw.saveClipboardImage(PNG, WHEN), null)
    assert.deepEqual(imagesIn(box), ['20250101_000000.png'])
    assert.equal(fs.readFileSync(neighbour, 'utf8'), 'keep')
    assert.equal(fs.existsSync(box.record), false)
    assert.match(readLog(box), /Refusing to save image: too big \(size=8 max=4\)/)
})

test('every non-refusing verdict still publishes', async () => {
    const rows: Array<[Partial<paw.QuotaDecision>, number, boolean]> = [
        [{ reason_code: 'within-cache-limit' }, 0, false],
        [{ enforced: false, reason_code: 'cleanup-disabled' }, 0, false],
        [{ enforced: false, reason_code: 'boundary-not-cache-root' }, 2, false],
        [{ enforced: false, reason_code: 'invalid-config', reason: 'max must be positive' }, 2, true],
    ]
    for (const [overrides, exit, expectConfigWarning] of rows) {
        const box = sandbox()
        writeConfig(box, JSON.stringify({ paste_image: { max_cache_bytes: 4 } }))
        writeFakeCache(box, { quotaStdout: quotaJson(overrides), quotaExit: exit })

        assert.notEqual(paw.saveClipboardImage(PNG, WHEN), null, JSON.stringify(overrides))
        assert.deepEqual(imagesIn(box), ['clipboard_20260102_030405.png'])
        await waitFor(() => fs.existsSync(box.record), 'the cleaner to run')
        const log = readLog(box)
        assert.doesNotMatch(log, /Refusing to save image/)
        assert.equal(/the cache quota is not enforced/.test(log), expectConfigWarning)
    }
})

test('integration faults never masquerade as a quota refusal', async () => {
    const rows: Array<[string, string, number]> = [
        ['no-output', '', 0],
        ['malformed-json', 'not json', 0],
        ['missing-field', JSON.stringify({ allowed: true, size: 8, max: 4096 }), 0],
        ['wrong-type', quotaJson({ allowed: 'true' as any }), 0],
        ['contradicts-exit-code', quotaJson(), 5],
    ]
    for (const [label, stdout, exit] of rows) {
        const box = sandbox()
        writeConfig(box, JSON.stringify({ paste_image: { max_cache_bytes: 4 } }))
        writeFakeCache(box, { quotaStdout: stdout, quotaExit: exit })

        assert.notEqual(paw.saveClipboardImage(PNG, WHEN), null, label)
        assert.deepEqual(imagesIn(box), ['clipboard_20260102_030405.png'], label)
        await waitFor(() => fs.existsSync(box.record), `the cleaner to run for ${label}`)
        assert.doesNotMatch(readLog(box), /Refusing to save image/)
        assert.match(readLog(box), /Cache quota check/)
    }
})

test('a missing cache component keeps the pre-cache behaviour', () => {
    const box = sandbox()
    const before = excludeTemps()

    assert.notEqual(paw.saveClipboardImage(PNG, WHEN), null)
    assert.deepEqual(imagesIn(box), ['clipboard_20260102_030405.png'])
    assert.deepEqual(excludeTemps().filter(name => before.indexOf(name) === -1), [])
    assert.match(readLog(box), /cache component is not installed/)
})

test('a cleanup whose interpreter is missing reclaims its exclude file and says so', async () => {
    const box = sandbox()
    writeFakeCache(box)
    const before = excludeTemps()
    // A real spawn `error` event: the interpreter genuinely does not exist. Deleting the
    // error handler makes this time out rather than pass.
    paw.setPythonForTesting(path.join(box.home, 'no-such-python3'))

    paw.triggerCacheCleanup('clipboard_20260102_030405.png')

    await waitFor(
        () => excludeTemps().filter(name => before.indexOf(name) === -1).length === 0,
        'the exclude file to be reclaimed',
    )
    await waitFor(() => /Cache cleanup could not start/.test(readLog(box)), 'the error to be logged')
    assert.equal(fs.existsSync(box.record), false, 'no cleaner should have run')
    paw.resetPythonForTesting()
})

test('cleanup exit codes are reported without touching the published image', async () => {
    for (const [exitCode, note] of [[3, 'already running'], [4, 'deletion cap'], [6, 'audit log'], [1, 'status 1']] as Array<[number, string]>) {
        const box = sandbox()
        writeFakeCache(box, { quotaStdout: quotaJson(), cleanExit: exitCode })

        const output = paw.saveClipboardImage(PNG, WHEN)

        assert.notEqual(output, null)
        await waitFor(() => readLog(box).indexOf(note) !== -1, `the ${exitCode} note`)
        assert.deepEqual(imagesIn(box), ['clipboard_20260102_030405.png'])
    }
})

test('the real cache component keeps the image Tabby just published', async () => {
    const box = sandbox()
    // The genuine paw_cache.py, not a stub: this is the one that actually deletes.
    fs.copyFileSync(
        path.join(__dirname, '..', '..', '..', 'paw_cache.py'),
        path.join(box.home, '.config', 'paw', 'paw_cache.py'),
    )
    const images = path.join(box.home, '.config', 'paw', 'images')
    fs.mkdirSync(images, { recursive: true })
    // Backdated deliberately. paw_cache.py never deletes a file younger than
    // MIN_DELETE_AGE_SECONDS, so a cache written this instant is the case that must
    // survive -- it would make this fixture prove nothing about deletion at all.
    const aged = new Date(Date.now() - 86400 * 1000)
    for (let index = 1; index <= 12; index++) {
        const fixture = path.join(images, `20250101_0000${String(index).padStart(2, '0')}.png`)
        fs.writeFileSync(fixture, Buffer.concat([PNG, Buffer.alloc(8000)]))
        fs.utimesSync(fixture, aged, aged)
    }
    fs.writeFileSync(path.join(images, 'keep-me.txt'), 'unowned')
    writeConfig(box, JSON.stringify({
        paste_image: { max_cache_bytes: 40000, cleanup_enabled: true },
    }))

    // The new file sorts oldest, so only an honoured exclude can save it.
    const before = excludeTemps()
    const output = paw.saveClipboardImage(PNG, new Date(2020, 0, 1, 0, 0, 0))

    assert.equal(output, path.join(images, 'clipboard_20200101_000000.png'))
    await waitFor(
        () => fs.readdirSync(images).filter(name => name.endsWith('.png')).length < 13,
        'the cleaner to delete something',
    )
    await waitFor(
        () => excludeTemps().filter(name => before.indexOf(name) === -1).length === 0,
        'the exclude file to be reclaimed',
    )
    const survivors = fs.readdirSync(images)
    assert.ok(survivors.indexOf('clipboard_20200101_000000.png') !== -1, 'the new image was deleted')
    assert.ok(survivors.indexOf('keep-me.txt') !== -1, 'an unowned file was deleted')
})

test('an image under the configured limit costs no quota subprocess', async () => {
    const box = sandbox()
    writeConfig(box, JSON.stringify({ paste_image: { max_cache_bytes: 4096 } }))
    writeFakeCache(box, { quotaStdout: quotaJson() })

    const output = paw.saveClipboardImage(PNG, WHEN)

    assert.notEqual(output, null)
    // Only a refusal needs the component, and a refusal needs size > max.
    assert.equal(fs.existsSync(box.record + '.quota'), false, 'check-quota should not have run')
    await waitFor(() => fs.existsSync(box.record), 'the cleaner to still run')
})

test('an image at or above the configured limit does consult the component', () => {
    const box = sandbox()
    writeConfig(box, JSON.stringify({ paste_image: { max_cache_bytes: 4 } }))
    writeFakeCache(box, { quotaStdout: quotaJson() })

    paw.saveClipboardImage(PNG, WHEN)

    assert.equal(fs.existsSync(box.record + '.quota'), true, 'check-quota must run above the limit')
})

test('an untrustworthy configured limit always consults the component', () => {
    for (const value of ['"4096"', '0', '-1', 'null']) {
        const box = sandbox()
        writeConfig(box, `{"paste_image": {"max_cache_bytes": ${value}}}`)
        writeFakeCache(box, { quotaStdout: quotaJson() })

        assert.equal(paw.loadPasteConfig().maxCacheBytes, null, value)
        paw.saveClipboardImage(PNG, WHEN)
        assert.equal(fs.existsSync(box.record + '.quota'), true, value)
    }
})

test('a colliding name is never deleted; the create simply fails', () => {
    const box = sandbox()
    const images = path.join(box.home, '.config', 'paw', 'images')
    fs.mkdirSync(images, { recursive: true })
    const victim = path.join(images, '.paw-tmp-collides')
    fs.writeFileSync(victim, 'IMPORTANT USER DATA')

    // A fixed name makes the collision deterministic; with the real generator a
    // collision needs the same pid and the same six random bytes.
    const result = paw.writeOwnedFile(images, '.paw-tmp-', PNG, 'staged image', () => '.paw-tmp-collides')

    // `wx` failing means the name is somebody else's, so this run must not delete it.
    assert.equal(result, null, 'a colliding name must not be adopted')
    assert.equal(fs.readFileSync(victim, 'utf8'), 'IMPORTANT USER DATA', 'a pre-existing file was deleted')
    assert.deepEqual(fs.readdirSync(images), ['.paw-tmp-collides'])
})

test('a colliding name outside the cache root is also left alone', () => {
    const box = sandbox()
    const documents = path.join(box.home, 'Documents')
    fs.mkdirSync(documents, { recursive: true })
    const victim = path.join(documents, '.paw-tmp-collides')
    fs.writeFileSync(victim, 'IMPORTANT USER DATA')

    // The writer does no K3 boundary check -- that is the cleaner's job -- so an
    // unowned delete here would land wherever save_directory points.
    paw.writeOwnedFile(documents, '.paw-tmp-', PNG, 'staged image', () => '.paw-tmp-collides')

    assert.equal(fs.readFileSync(victim, 'utf8'), 'IMPORTANT USER DATA')
})

test('a name this run did create is reclaimed when the save fails', () => {
    const box = sandbox()
    const images = path.join(box.home, '.config', 'paw', 'images')
    fs.mkdirSync(images, { recursive: true })
    fs.mkdirSync(path.join(images, 'clipboard_20260102_030405.png'))
    writeFakeCache(box, { quotaStdout: quotaJson() })

    assert.equal(paw.saveClipboardImage(PNG, WHEN), null)

    assert.deepEqual(
        fs.readdirSync(images).filter(name => name.startsWith('.paw-tmp-')),
        [],
        'a staging file this run created was left behind',
    )
})

test('a published image is private to the user', () => {
    const box = sandbox()
    writeFakeCache(box, { quotaStdout: quotaJson() })

    const output = paw.saveClipboardImage(PNG, WHEN)

    assert.notEqual(output, null)
    // README documents 0600 for the cache; Node's writeFileSync would have given 0644.
    assert.equal(fs.statSync(output as string).mode & 0o777, 0o600)
})

test('a failed publish leaves no staging file behind', () => {
    const box = sandbox()
    const images = path.join(box.home, '.config', 'paw', 'images')
    fs.mkdirSync(images, { recursive: true })
    // A directory at the final name makes renameSync fail after staging succeeded.
    fs.mkdirSync(path.join(images, 'clipboard_20260102_030405.png'))
    writeFakeCache(box, { quotaStdout: quotaJson() })

    assert.equal(paw.saveClipboardImage(PNG, WHEN), null)

    assert.deepEqual(
        fs.readdirSync(images).filter(name => name.startsWith('.paw-tmp-')),
        [],
        'a staging file was left behind',
    )
    assert.match(readLog(box), /Failed to save image/)
})

// The image decision on its own: pawPaste deals with files before it gets here. A file URL is
// not an exclusion; Finder's icon is what remains when no path of that file is usable.
test('once files are ruled out, a Finder icon still takes the image path', () => {
    const box = sandbox()
    writeFakeCache(box, { quotaStdout: quotaJson() })
    let readImageCalls = 0
    const clipboard = {
        availableFormats: () => ['public.utf8-plain-text', 'public.file-url'],
        readImage: () => {
            readImageCalls++
            return { isEmpty: () => false, toPNG: () => PNG }
        },
    }

    assert.equal(
        paw.pasteDecision(clipboard, WHEN),
        path.join(box.home, '.config', 'paw', 'images', 'clipboard_20260102_030405.png'),
    )
    assert.equal(readImageCalls, 1)
    assert.deepEqual(imagesIn(box), ['clipboard_20260102_030405.png'])
})

test('a plain image without a file URL still takes the image path', () => {
    const box = sandbox()
    writeFakeCache(box, { quotaStdout: quotaJson() })
    const clipboard = {
        availableFormats: () => ['public.png'],
        readImage: () => ({ isEmpty: () => false, toPNG: () => PNG }),
    }

    assert.equal(
        paw.pasteDecision(clipboard, WHEN),
        path.join(box.home, '.config', 'paw', 'images', 'clipboard_20260102_030405.png'),
    )
    assert.deepEqual(imagesIn(box), ['clipboard_20260102_030405.png'])
})

test('an empty clipboard image defers to the native paste', () => {
    const box = sandbox()
    const clipboard = {
        availableFormats: () => ['public.utf8-plain-text'],
        readImage: () => ({ isEmpty: () => true, toPNG: () => PNG }),
    }

    assert.equal(paw.pasteDecision(clipboard, WHEN), null)
    assert.deepEqual(imagesIn(box), [])
})

test('file URL detection covers macOS pasteboard and Electron spellings', () => {
    assert.equal(paw.clipboardHasFileUrl(['public.file-url']), true)
    assert.equal(paw.clipboardHasFileUrl(['NSFilenamesPboardType']), true)
    // Observed from Electron in Tabby 1.0.238 for files copied in Finder.
    assert.equal(paw.clipboardHasFileUrl(['text/plain', 'text/uri-list']), true)
    assert.equal(paw.clipboardHasFileUrl(['public.png', 'public.utf8-plain-text']), false)
})

test('control characters cannot forge log lines', () => {
    const box = sandbox()
    paw.appendLog('first\nSTOLEN LINE')
    const log = readLog(box)
    assert.equal(log.trim().split('\n').length, 1)
    assert.match(log, /first\\x0aSTOLEN LINE/)
})

// Runs last: node:test executes top-level tests in declaration order.
// The same one-directional invariant the Python suite checks for tmux/iTerm2. Tabby is
// checked here because this suite can run the real paw_cache.py directly.
const CONFIG_FORMS: Array<[string, string | null]> = [
    ['absent', null],
    ['empty-section', '{"paste_image": {}}'],
    ['explicit-default', '{"paste_image": {"max_cache_bytes": 1073741824}}'],
    ['small-limit', '{"paste_image": {"max_cache_bytes": 1000}}'],
    ['limit-of-one', '{"paste_image": {"max_cache_bytes": 1}}'],
    ['limit-as-string', '{"paste_image": {"max_cache_bytes": "1000"}}'],
    ['limit-zero', '{"paste_image": {"max_cache_bytes": 0}}'],
    ['limit-negative', '{"paste_image": {"max_cache_bytes": -1}}'],
    ['cleanup-disabled', '{"paste_image": {"max_cache_bytes": 1000, "cleanup_enabled": false}}'],
    ['cleanup-not-bool', '{"paste_image": {"max_cache_bytes": 1000, "cleanup_enabled": "no"}}'],
    ['limit-true', '{"paste_image": {"max_cache_bytes": true}}'],
    ['custom-directory', '{"paste_image": {"max_cache_bytes": 1000, "save_directory": "~/Documents"}}'],
    ['section-not-object', '{"paste_image": []}'],
    ['broken-json', '{not json}'],
]

// Mirrors the Python suite's PROBE_SIZES: fast keeps the pairs that cross a boundary,
// full adds the interior points.
const PROBE_SIZES = process.env.VERIFY_TIER === 'fast'
    ? [0, 1000, 1001, 1073741825]
    : [0, 1, 2, 999, 1000, 1001, 1073741824, 1073741825]

test('Tabby is never more permissive than the cache component', () => {
    const realCache = path.join(__dirname, '..', '..', '..', 'paw_cache.py')
    for (const [label, document] of CONFIG_FORMS) {
        for (const size of PROBE_SIZES) {
            const box = sandbox()
            fs.copyFileSync(realCache, path.join(box.home, '.config', 'paw', 'paw_cache.py'))
            if (document !== null) {
                writeConfig(box, document)
            }

            const component = spawnSync(
                'python3',
                [path.join(box.home, '.config', 'paw', 'paw_cache.py'),
                    'check-quota', '--size', String(size), '--json'],
                { encoding: 'utf8' },
            )
            const componentAllows = JSON.parse(component.stdout).allowed
            assert.equal(componentAllows, component.status !== 5, 'K17 rc/allowed disagreement')

            // The writer's own rule, not a copy of it: quotaShortcutApplies is the exact
            // predicate saveClipboardImage uses, so an off-by-one there shows up here.
            const writerAllows =
                paw.quotaShortcutApplies(size, paw.loadPasteConfig()) || componentAllows

            assert.ok(
                !(writerAllows && !componentAllows),
                `Tabby allowed ${size} bytes under config ${label} while the component refuses it`,
            )
        }
    }
})

test('no sandbox is left holding an exclude file', async () => {
    // Wait, collect, then ALWAYS reclaim, then assert. A bounded wait that threw would
    // skip the reclaim and poison the next run's leak gate with stale evidence -- which
    // is exactly what the reclaim exists to prevent.
    let survivors: string[] = []
    try {
        await settle(() => SANDBOXES.every(home => excludeFilesUnder(home).length === 0))
        survivors = SANDBOXES.flatMap(home => excludeFilesUnder(home))
    } finally {
        for (const home of SANDBOXES) {
            fs.rmSync(home, { recursive: true, force: true })
        }
    }
    assert.deepEqual(survivors, [], 'exclude files survived a sandbox')
})

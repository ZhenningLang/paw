import { test } from 'node:test'
import { spawn, spawnSync, SpawnSyncReturns } from 'child_process'
import { randomBytes } from 'crypto'
import * as assert from 'node:assert/strict'
import * as fs from 'fs'
import * as os from 'os'
import * as path from 'path'

import * as paw from '../src/clipboardFiles'

const ROOT = path.join(__dirname, '..', '..', '..')
const TMUX_SCRIPT = path.join(ROOT, 'paw-tmux-paste.sh')
const OSASCRIPT = '/usr/bin/osascript'

/** Every bash on this machine that can read the tmux script. macOS's /bin/bash is 3.2. */
const BASHES = ['/opt/homebrew/bin/bash', '/usr/local/bin/bash', '/bin/bash'].filter(bash => fs.existsSync(bash))

// Every sandbox this run created, so the final sweep can reclaim them.
const SANDBOXES: string[] = []

// Paw logs to ~/.config/paw/paw.log, so every test that can log first gets a HOME of its own.
function sandbox (): string {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'paw-tabby-files-test-'))
    SANDBOXES.push(home)
    process.env.HOME = home
    return home
}

function readLog (home: string): string {
    const logPath = path.join(home, '.config', 'paw', 'paw.log')
    return fs.existsSync(logPath) ? fs.readFileSync(logPath, 'utf8') : ''
}

/** Paw's own shell functions, read from the tmux script in a shell whose HOME is a sandbox. */
function tmuxBash (bash: string, script: string, args: string[] = []): SpawnSyncReturns<string> {
    return spawnSync(bash, ['-c', script, '_', TMUX_SCRIPT, ...args], {
        encoding: 'utf8',
        env: { ...process.env, HOME: sandbox(), PAW_TMUX_PASTE_SOURCE_ONLY: '1' },
    })
}

/** PAW_CLIPBOARD_FILES_JXA as the script's text holds it: the heredoc, every line with its newline. */
function listerFromTheScriptText (): string {
    const script = fs.readFileSync(TMUX_SCRIPT, 'utf8')
    const opener = "IFS= read -r -d '' PAW_CLIPBOARD_FILES_JXA <<'JXA' || true\n"
    const start = script.indexOf(opener)
    assert.notEqual(start, -1, 'paw-tmux-paste.sh no longer assigns PAW_CLIPBOARD_FILES_JXA this way')
    assert.equal(script.indexOf(opener, start + 1), -1, 'the assignment is in the script twice')
    const end = script.indexOf('\nJXA\n', start)
    assert.notEqual(end, -1, 'the heredoc is never closed')
    return script.slice(start + opener.length, end + 1)
}

test('the lister is the tmux script\'s, byte for byte', { skip: BASHES.length ? false : 'needs bash' }, () => {
    assert.equal(paw.CLIPBOARD_FILES_JXA, listerFromTheScriptText())

    // What bash itself hands osascript, so the text above is not just what looks like it.
    for (const bash of BASHES) {
        const fromBash = tmuxBash(bash, 'source "$1"; printf "%s" "$PAW_CLIPBOARD_FILES_JXA"')
        assert.equal(fromBash.status, 0, fromBash.stderr)
        assert.equal(fromBash.stdout, paw.CLIPBOARD_FILES_JXA, bash)
    }
})

test('the file limit is the one written in the lister', () => {
    assert.match(paw.CLIPBOARD_FILES_JXA, new RegExp(`^var MAX_FILES = ${paw.MAX_CLIPBOARD_FILES};$`, 'm'))
})

test('a path is typed bare when a shell needs no quotes, single-quoted otherwise', () => {
    // The form Finder produces when a file is dragged into a terminal.
    assert.equal(paw.shellQuote('/Users/me/notes.txt'), '/Users/me/notes.txt')
    assert.equal(paw.shellQuote('/Users/me/Desktop/'), '/Users/me/Desktop/')
    assert.equal(paw.shellQuote('/Users/me/v1.2,a=b+c@d%e:f-g_h'), '/Users/me/v1.2,a=b+c@d%e:f-g_h')
    assert.equal(paw.shellQuote('/Users/me/two words.txt'), "'/Users/me/two words.txt'")
    assert.equal(paw.shellQuote("/Users/me/it's.txt"), "'/Users/me/it'\\''s.txt'")
    assert.equal(paw.shellQuote("/Users/me/it's 'odd'.txt"), "'/Users/me/it'\\''s '\\''odd'\\''.txt'")
    assert.equal(paw.shellQuote('/Users/me/中文 名.txt'), "'/Users/me/中文 名.txt'")
})

test('Tabby quotes a path exactly as the tmux script does', { skip: BASHES.length ? false : 'needs bash' }, () => {
    // No apostrophe here: paw-tmux-paste.sh's shell_quote gets that wrong, under bash 3.2 and
    // under bash 5 alike (the T4 report has both). The tests around this one hold the form a
    // shell reads back unchanged, which is where the tmux script needs to be brought in line.
    const names = [
        'notes.txt', 'v1.2,a=b+c@d%e:f-g_h', 'two words.txt', '中文 名.txt',
        'semi;colon', 'a$b', 'a`b', 'a!b', 'a~b', 'a#b', 'a*b', 'a?b', 'a[b]', 'a{b}', 'a\\b', 'a|b', 'a&b',
        'a>b', 'a<b', 'a(b)', 'a\tb', '.hidden', 'trailing ', 'iné',
    ]
    const paths = names.map(name => `/Users/me/${name}`)

    // The script's own shell_quote, once for every path; NUL separates the answers.
    for (const bash of BASHES) {
        const fromTmux = tmuxBash(
            bash,
            'source "$1"; shift; for p in "$@"; do shell_quote "$p"; printf "\\0"; done',
            paths,
        )
        assert.equal(fromTmux.status, 0, fromTmux.stderr)
        assert.deepEqual(paths.map(path => paw.shellQuote(path)), fromTmux.stdout.split('\0').slice(0, -1), bash)
    }
})

test('a shell reads a quoted path back unchanged, apostrophes included', { skip: BASHES.length ? false : 'needs bash' }, () => {
    sandbox()
    const names = [
        'notes.txt', 'two words.txt', "it's.txt", "it's 'odd'.txt", 'l\'iné', '中文 名.txt', 'semi;colon', 'a$b',
        'a`b', 'a!b', 'a~b', 'a#b', 'a*b', 'a?b', 'a[b]', 'a{b}', 'a\\b', 'a|b', 'a&b', 'a>b', 'a<b', 'a(b)',
        'a\tb', '.hidden', 'trailing ',
    ]
    for (const bash of BASHES) {
        for (const name of names) {
            const path = `/Users/me/${name}`
            // The quoted path is the whole command line, so the shell parses it as a word.
            const read = spawnSync(bash, ['-c', 'printf "%s" ' + paw.shellQuote(path)], { encoding: 'utf8' })
            assert.equal(read.status, 0, `${bash} ${name}: ${read.stderr}`)
            assert.equal(read.stdout, path, `${bash} ${name}`)
        }
    }
})

test('the lister\'s answer is a count, then one path per line', () => {
    assert.deepEqual(paw.parseClipboardFiles('2\n/tmp/plain.txt\n/tmp/folder/\n'), {
        total: 2,
        paths: ['/tmp/plain.txt', '/tmp/folder/'],
    })
    // The count says how many the clipboard holds; only the first MAX are listed.
    const hundred = Array.from({ length: paw.MAX_CLIPBOARD_FILES }, (_, index) => `/tmp/f${index}.txt`)
    assert.deepEqual(
        paw.parseClipboardFiles(`103\n${hundred.join('\n')}\n`),
        { total: 103, paths: hundred },
    )
    // A trailing blank line is not a path, and a trailing blank in a name is part of it.
    assert.deepEqual(paw.parseClipboardFiles('1\n/tmp/trailing \n\n'), { total: 1, paths: ['/tmp/trailing '] })
})

test('anything that is not a count and paths is not a file list', () => {
    for (const answer of [
        '', '0', '0\n', '\n', 'garbage', 'garbage\n/tmp/plain.txt\n', '1', '-1\n/tmp/plain.txt\n',
        '1a\n/tmp/plain.txt\n', '1234567890\n/tmp/plain.txt\n', '2\n', '2\n\n\n',
    ]) {
        assert.equal(paw.parseClipboardFiles(answer), null, JSON.stringify(answer))
    }
})

/** An osascript that answers as told and records how it was called. */
function scriptedOsascript (answer: { error?: any, stdout?: string, stderr?: string }) {
    const calls: Array<{ file: string, args: string[], options: any }> = []
    const run: paw.ExecFileLike = (file, args, options, callback) => {
        calls.push({ file, args, options })
        callback(answer.error || null, answer.stdout || '', answer.stderr || '')
    }
    return { calls, run }
}

test('the lister is one osascript call with the tmux script as its JavaScript', async () => {
    const home = sandbox()
    const osascript = scriptedOsascript({ stdout: '1\n/tmp/two words.txt\n' })

    assert.deepEqual(await paw.readClipboardFiles(osascript.run), { total: 1, paths: ['/tmp/two words.txt'] })

    assert.equal(osascript.calls.length, 1)
    assert.equal(osascript.calls[0].file, OSASCRIPT)
    assert.deepEqual(osascript.calls[0].args, ['-l', 'JavaScript', '-e', paw.CLIPBOARD_FILES_JXA])
    // A hung osascript must not hold the paste for good.
    assert.ok(osascript.calls[0].options.timeout >= 1000)
    assert.equal(readLog(home), '', 'a plain answer is nothing to log')
})

test('a lister that fails costs a log line and nothing else', async () => {
    const home = sandbox()
    // A lister that throws instead of answering is one more way to fail.
    await paw.readClipboardFiles(() => { throw new Error('osascript could not be started') })
    assert.match(readLog(home), /Clipboard file lister failed \(Error: osascript could not be started\); deferring to the native paste/)

    const rows: Array<[any, string, RegExp]> = [
        // What Node reports for a non-zero exit: the message carries the whole command line.
        [{
            code: 1, killed: false, signal: null,
            message: 'Command failed: /usr/bin/osascript -l JavaScript -e ObjC.import("AppKit"); ...',
        }, 'execution error: Error: -2700\n', /Clipboard file lister failed \(exit 1: execution error: Error: -2700\); deferring to the native paste/],
        [{ code: null, killed: true, signal: 'SIGTERM' }, '', /Clipboard file lister failed \(no answer within \d+ ms\); deferring to the native paste/],
        [{ code: 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER', killed: true, signal: 'SIGTERM' }, '', /more output than a file list can have/],
        [{ code: 'ENOENT', killed: false, signal: null }, '', /Clipboard file lister failed \(exit ENOENT\); deferring to the native paste/],
    ]
    for (const [error, stderr, expected] of rows) {
        const logStart = readLog(home).length
        assert.equal(await paw.readClipboardFiles(scriptedOsascript({ error, stderr }).run), null)
        const logged = readLog(home).slice(logStart)
        assert.match(logged, expected)
        // The lister itself is too long for a log line, and says nothing about what went wrong.
        assert.doesNotMatch(logged, /ObjC\.import/)
    }
})

// The writer tests/paw-clipboard-files.test.sh uses: one pasteboard item per argument, an
// argument that is not an absolute path becoming a plain-text item instead.
const PUT_ON_PASTEBOARD = `ObjC.import("AppKit");
function run(argv) {
  var pb = $.NSPasteboard.pasteboardWithName(argv[0]);
  pb.clearContents;
  var arr = $.NSMutableArray.alloc.init;
  for (var i = 1; i < argv.length; i++) {
    var item = $.NSPasteboardItem.alloc.init;
    if (argv[i].charAt(0) === "/") {
      item.setStringForType($.NSURL.fileURLWithPath(argv[i]).absoluteString, "public.file-url");
    } else {
      item.setStringForType(argv[i], "public.utf8-plain-text");
    }
    arr.addObject(item);
  }
  pb.writeObjects(arr);
  // The items hand their data to the pasteboard server lazily. Read them back and wait a
  // moment before this process exits, or a lister started right after can find them empty.
  var written = pb.pasteboardItems;
  for (var j = 0; j < written.count; j++) written.objectAtIndex(j).stringForType("public.file-url");
  delay(0.3);
  return "";
}`

const RELEASE_PASTEBOARD = `ObjC.import("AppKit");
function run(argv) {
  var pb = $.NSPasteboard.pasteboardWithName(argv[0]);
  try { pb.releaseGlobally; } catch (e) { pb.clearContents; }
  return "";
}`

function osascript (source: string, args: string[]): Promise<{ status: number | null, stderr: string }> {
    return new Promise(resolve => {
        const child = spawn(OSASCRIPT, ['-l', 'JavaScript', '-', ...args])
        let stderr = ''
        child.stderr.on('data', chunk => { stderr += chunk })
        child.on('error', error => resolve({ status: null, stderr: String(error) }))
        child.on('close', status => resolve({ status, stderr }))
        child.stdin.end(source)
    })
}

const ON_MACOS = process.platform === 'darwin' && fs.existsSync(OSASCRIPT)

// The general pasteboard -- whatever the user last copied -- is neither read nor written here.
// PAW_PASTEBOARD_NAME is the lister's own test hook and routes it to a private pasteboard.
test(
    'through the real osascript, the lister lists what was put on a private pasteboard',
    { skip: ON_MACOS ? false : 'needs /usr/bin/osascript' },
    async () => {
        const home = sandbox()
        const files = path.join(home, 'files')
        fs.mkdirSync(path.join(files, 'folder'), { recursive: true })
        for (const name of ['plain.txt', 'two words.txt']) {
            fs.writeFileSync(path.join(files, name), '')
        }
        const pasteboard = `paw-tabby-test-${process.pid}-${randomBytes(4).toString('hex')}`
        process.env.PAW_PASTEBOARD_NAME = pasteboard
        try {
            // gone.txt is not created: a file that no longer exists is left out of the count.
            const put = await osascript(PUT_ON_PASTEBOARD, [
                pasteboard,
                path.join(files, 'plain.txt'),
                path.join(files, 'gone.txt'),
                path.join(files, 'two words.txt'),
                path.join(files, 'folder'),
            ])
            assert.equal(put.status, 0, put.stderr)

            assert.deepEqual(await paw.readClipboardFiles(), {
                total: 3,
                paths: [
                    path.join(files, 'plain.txt'),
                    path.join(files, 'two words.txt'),
                    path.join(files, 'folder') + '/',
                ],
            })

            const putText = await osascript(PUT_ON_PASTEBOARD, [pasteboard, 'plain text, not a file'])
            assert.equal(putText.status, 0, putText.stderr)
            assert.equal(await paw.readClipboardFiles(), null)
            assert.equal(readLog(home), '', 'an ordinary clipboard is nothing to log')
        } finally {
            delete process.env.PAW_PASTEBOARD_NAME
            await osascript(RELEASE_PASTEBOARD, [pasteboard])
        }
    },
)

// Runs last: node:test executes top-level tests in declaration order.
test('no sandbox is left behind', () => {
    for (const home of SANDBOXES) {
        fs.rmSync(home, { recursive: true, force: true })
    }
})

import { test } from 'node:test'
import * as assert from 'node:assert/strict'
import * as fs from 'fs'
import * as os from 'os'
import * as path from 'path'

import { ClipboardFiles } from '../src/clipboardFiles'
import { pawPaste, pasteWithTabby } from '../src/pawPaste'

const WHEN = new Date(2026, 0, 2, 3, 4, 5)
const PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
const FILE_URL = ['public.file-url']
const ON_THE_CLIPBOARD = 'TEXT THAT IS ON THE CLIPBOARD'
// What Tabby's own paste types for that text while the setting is on and the program has
// bracketed paste enabled: Tabby brackets every paste, not only a multi-line one.
const NATIVE_PASTE = '\x1b[200~' + ON_THE_CLIPBOARD + '\x1b[201~'
const bracketed = (text: string): string => '\x1b[200~' + text + '\x1b[201~'
const TYPED_LIST = '- /tmp/plain.txt\r- /tmp/two words.txt\r- /tmp/folder/'
const TYPED_TWO = '- /tmp/a\r- /tmp/b'
const THREE_FILES: ClipboardFiles = { total: 3, paths: ['/tmp/plain.txt', '/tmp/two words.txt', '/tmp/folder/'] }
const TWO_FILES: ClipboardFiles = { total: 2, paths: ['/tmp/a', '/tmp/b'] }

// Every sandbox this run created, so the final sweep can reclaim them.
const SANDBOXES: string[] = []

// Paw logs to ~/.config/paw/paw.log and saves images under it, so every test first gets a
// HOME of its own.
function sandbox (): string {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'paw-tabby-paste-test-'))
    SANDBOXES.push(home)
    process.env.HOME = home
    return home
}

function readLog (home: string): string {
    const logPath = path.join(home, '.config', 'paw', 'paw.log')
    return fs.existsSync(logPath) ? fs.readFileSync(logPath, 'utf8') : ''
}

function imagesIn (home: string): string[] {
    const directory = path.join(home, '.config', 'paw', 'images')
    return fs.existsSync(directory) ? fs.readdirSync(directory).sort() : []
}

/** Tabby's terminal settings that its paste() consults, at the defaults Tabby ships with. */
const TABBY_TERMINAL_DEFAULTS = {
    bracketedPaste: true,
    warnOnMultilinePaste: true,
    replaceNewlinesWithSpacesOnPaste: false,
    trimWhitespaceOnPaste: true,
}

interface FakeTabby {
    /** sendInput, config, frontend and platform as Tabby's paste() sees them. */
    tab: any
    /** The platform the tab really has; it must be back in place after every paste. */
    platform: any
    /** What the user answers the next confirmation with: Tabby's 0 is Paste, 1 is Cancel. */
    answer: number
    /** Everything that reached the terminal, in order. */
    sent: string[]
    /** The confirmations Tabby showed. */
    dialogs: any[]
    /** How often the real platform was asked for the clipboard's text. */
    clipboardReads: () => number
}

/**
 * A terminal tab with Tabby 1.0.238's paste(), reduced to what it does with text: read the
 * clipboard through the platform, CR for LF, ask before several lines unless the alternate
 * screen is up, bracketed paste when the setting is on and the program enabled it, sendInput.
 *
 * Reduced from builtin-plugins/tabby-terminal/src/api/baseTerminalTab.component.ts. It shows
 * what Paw hands Tabby's paste; the manual checklist in the backlog report covers the real one.
 */
function fakeTabby (options: {
    /** Whether the program in the terminal enabled bracketed paste. */
    bracketedPasteMode?: boolean
    alternateScreen?: boolean
    settings?: Partial<typeof TABBY_TERMINAL_DEFAULTS>
} = {}): FakeTabby {
    let clipboardReads = 0
    const state = { answer: 0, sent: [] as string[], dialogs: [] as any[] }
    const tab: any = {
        config: { store: { terminal: { ...TABBY_TERMINAL_DEFAULTS, ...options.settings } } },
        frontend: { supportsBracketedPaste: () => options.bracketedPasteMode !== false },
        alternateScreenActive: options.alternateScreen === true,
        platform: {
            readClipboard: () => {
                clipboardReads++
                return ON_THE_CLIPBOARD
            },
            showMessageBox: async (box: any) => {
                state.dialogs.push(box)
                return { response: state.answer }
            },
        },
        sendInput: (data: string) => { state.sent.push(data) },
    }
    tab.paste = async () => {
        let data = tab.platform.readClipboard()
        data = data.split('\n').join('\r')
        if (data.includes('\r') && !tab.alternateScreenActive && tab.config.store.terminal.warnOnMultilinePaste) {
            if ((await tab.platform.showMessageBox({ detail: data.slice(0, 1000) })).response === 1) {
                return
            }
        }
        if (tab.config.store.terminal.bracketedPaste && tab.frontend.supportsBracketedPaste()) {
            data = bracketed(data)
        }
        tab.sendInput(data)
    }
    return {
        tab,
        platform: tab.platform,
        get answer () { return state.answer },
        set answer (value: number) { state.answer = value },
        get sent () { return state.sent },
        get dialogs () { return state.dialogs },
        clipboardReads: () => clipboardReads,
    }
}

/** Electron's clipboard as Paw sees it: its formats, and an image only when told so. */
function clipboard (formats: string[], holdsImage = false): any {
    const clip: any = {
        readImageCalls: 0,
        availableFormats: () => formats,
        readImage: () => {
            clip.readImageCalls++
            return { isEmpty: () => !holdsImage, toPNG: () => PNG }
        },
    }
    return clip
}

/** One Cmd+V: how often Paw asked the lister, and how often it called Tabby's own paste. */
async function run (fake: FakeTabby, clip: any, files: ClipboardFiles | null) {
    const calls = { lister: 0, tabbyPaste: 0 }
    await pawPaste(fake.tab, {
        clipboard: clip,
        when: WHEN,
        listFiles: async () => {
            calls.lister++
            return files
        },
        nativePaste: async () => {
            calls.tabbyPaste++
            await fake.tab.paste()
        },
    })
    return calls
}

test('one Finder file is typed as its shell-quoted path, straight to the terminal', async () => {
    const home = sandbox()
    const fake = fakeTabby()
    const clip = clipboard(FILE_URL, true) // Finder adds the file's icon as an image

    const calls = await run(fake, clip, { total: 1, paths: ['/Users/me/two words.txt'] })

    assert.deepEqual(fake.sent, ["'/Users/me/two words.txt'"])
    // A single line is typed as it is: Tabby's own paste is not involved.
    assert.equal(calls.tabbyPaste, 0)
    assert.equal(fake.clipboardReads(), 0)
    assert.equal(clip.readImageCalls, 0, "the file's icon must not become an image paste")
    assert.ok(readLog(home).endsWith("[tabby-paw] Pasted file path: '/Users/me/two words.txt'\n"))
})

test('a lone folder is typed as its path, slash and all', async () => {
    const fake = fakeTabby()
    await run(fake, clipboard(FILE_URL), { total: 1, paths: ['/Users/me/Desktop/'] })
    assert.deepEqual(fake.sent, ['/Users/me/Desktop/'])
})

test("several Finder files go in as one list through Tabby's own paste", async () => {
    const home = sandbox()
    // An AI CLI's full screen: no confirmation, and the program enabled bracketed paste.
    const fake = fakeTabby({ alternateScreen: true, bracketedPasteMode: true })

    const calls = await run(fake, clipboard(FILE_URL, true), THREE_FILES)

    assert.deepEqual(fake.sent, [bracketed(TYPED_LIST)])
    assert.equal(calls.tabbyPaste, 1)
    // The list is what Tabby's paste read, not the clipboard's own text.
    assert.equal(fake.clipboardReads(), 0)
    assert.equal(fake.tab.platform, fake.platform, 'the tab has its platform back')
    assert.ok(readLog(home).endsWith(
        '[tabby-paw] Pasted 3 file paths as a list: - /tmp/plain.txt | - /tmp/two words.txt | - /tmp/folder/\n',
    ))
})

test("the multi-line confirmation is Tabby's, and a cancelled one types nothing", async () => {
    const fake = fakeTabby() // an ordinary shell screen, Tabby's default settings
    fake.answer = 1

    await run(fake, clipboard(FILE_URL), TWO_FILES)

    assert.equal(fake.dialogs.length, 1)
    assert.equal(fake.dialogs[0].detail, TYPED_TWO)
    assert.deepEqual(fake.sent, [])

    fake.answer = 0
    await run(fake, clipboard(FILE_URL), TWO_FILES)
    assert.deepEqual(fake.sent, [bracketed(TYPED_TWO)])
})

test("Paw adds no brackets of its own: Tabby's setting and the program's mode decide", async () => {
    // In both cases Tabby's own paste sends a list unbracketed; Paw hands it the same text.
    const settingOff = fakeTabby({ alternateScreen: true, settings: { bracketedPaste: false } })
    await run(settingOff, clipboard(FILE_URL), TWO_FILES)
    assert.deepEqual(settingOff.sent, [TYPED_TWO])

    const programDidNotEnableIt = fakeTabby({ alternateScreen: true, bracketedPasteMode: false })
    await run(programDidNotEnableIt, clipboard(FILE_URL), TWO_FILES)
    assert.deepEqual(programDidNotEnableIt.sent, [TYPED_TWO])
})

test("the platform is put back, even when Tabby's paste throws", async () => {
    const fake = fakeTabby()
    let handed: any
    await assert.rejects(pawPaste(fake.tab, {
        clipboard: clipboard(FILE_URL),
        when: WHEN,
        listFiles: async () => TWO_FILES,
        nativePaste: async () => {
            handed = fake.tab.platform // what Tabby's paste finds while it runs
            throw new Error('Tabby could not show its confirmation')
        },
    }), /could not show its confirmation/)

    assert.notEqual(handed, fake.platform)
    assert.equal(handed.readClipboard(), '- /tmp/a\n- /tmp/b')
    assert.equal(handed.showMessageBox, fake.platform.showMessageBox, 'everything else is still the real service')
    assert.equal(fake.tab.platform, fake.platform)
})

test('a paste that starts during another one\'s confirmation still ends on the real platform', async () => {
    const fake = fakeTabby()
    const tab = fake.tab
    const paste = tab.paste.bind(tab)
    let release: () => void = () => {}
    const secondDialogWaits = new Promise<void>(resolve => { release = resolve })
    let dialogs = 0
    fake.platform.showMessageBox = async () => {
        if (++dialogs === 2) {
            await secondDialogWaits
        }
        return { response: 0 }
    }

    const first = pasteWithTabby(tab, paste, '- one')
    const second = pasteWithTabby(tab, paste, '- two') // finds the first paste's stand-in installed

    assert.equal(await first, true)
    // The first paste has returned while the second still waits: the platform is already back.
    assert.equal(tab.platform, fake.platform)
    release()
    assert.equal(await second, true)

    assert.equal(tab.platform, fake.platform, 'not the stand-in the first paste left behind')
    assert.deepEqual(fake.sent, [bracketed('- one'), bracketed('- two')])
    assert.equal(fake.clipboardReads(), 0)
})

test('a Tabby that cannot be handed text never has the list typed line by line', async () => {
    const home = sandbox()
    const tabs: Array<[string, any]> = [
        ['no platform', {}],
        ['a null platform', { platform: null }],
        ['a platform without the read', { platform: {} }],
        ['a platform whose read is not a function', { platform: { readClipboard: true } }],
    ]
    for (const [label, tab] of tabs) {
        const sent: string[] = []
        tab.sendInput = (data: string) => { sent.push(data) }
        let native = 0
        await pawPaste(tab, {
            clipboard: clipboard(FILE_URL),
            when: WHEN,
            listFiles: async () => TWO_FILES,
            nativePaste: async () => { native++ },
        })
        assert.deepEqual(sent, [], label)
        assert.equal(native, 1, label)
    }
    assert.match(readLog(home), /Could not hand the file list to Tabby's paste; deferring to the native paste/)
})

test('with no usable Finder path, Tabby follows tmux to the image and text paths', async () => {
    for (const [label, files] of [
        ['the lister failed', null],
        ['the copied file was deleted', { total: 0, paths: [] }],
    ] as Array<[string, ClipboardFiles | null]>) {
        const home = sandbox()
        const fake = fakeTabby()
        // Finder puts the file's icon on the clipboard as an image.
        const clip = clipboard(FILE_URL, true)

        const calls = await run(fake, clip, files)

        assert.equal(calls.tabbyPaste, 0, label)
        assert.deepEqual(fake.sent, [
            path.join(home, '.config', 'paw', 'images', 'clipboard_20260102_030405.png'),
        ], label)
        assert.equal(fake.clipboardReads(), 0, label)
        assert.equal(clip.readImageCalls, 1, label)
        assert.deepEqual(imagesIn(home), ['clipboard_20260102_030405.png'], label)
        assert.match(
            readLog(home),
            /No usable file paths on the clipboard; going on to the image and text paths/,
            label,
        )
    }

    // If the clipboard has no image either, Tabby's own paste is what is left.
    const home = sandbox()
    const noImage = fakeTabby()
    const noImageClip = clipboard(FILE_URL, false)
    const calls = await run(noImage, noImageClip, null)
    assert.equal(calls.tabbyPaste, 1)
    assert.deepEqual(noImage.sent, [NATIVE_PASTE])
    assert.equal(noImage.clipboardReads(), 1)
    assert.equal(noImageClip.readImageCalls, 1)
    assert.deepEqual(imagesIn(home), [])
})

test("Electron's text/uri-list still takes the file lister", async () => {
    // The exact formats Electron reported in Tabby 1.0.238 for several Finder files.
    const fake = fakeTabby({ alternateScreen: true })
    const calls = await run(fake, clipboard(['text/plain', 'text/uri-list']), THREE_FILES)

    assert.deepEqual(calls, { lister: 1, tabbyPaste: 1 })
    assert.deepEqual(fake.sent, [bracketed(TYPED_LIST)])
    assert.equal(fake.clipboardReads(), 0)
})

test('the lister runs only when the clipboard holds a file URL', async () => {
    const home = sandbox()

    const text = fakeTabby()
    const textCalls = await run(text, clipboard(['public.utf8-plain-text']), null)
    assert.deepEqual(textCalls, { lister: 0, tabbyPaste: 1 })
    assert.deepEqual(text.sent, [NATIVE_PASTE])

    // An image is still saved and its path typed, exactly as before files were handled.
    const image = fakeTabby()
    const imageCalls = await run(image, clipboard(['public.png'], true), null)
    assert.deepEqual(imageCalls, { lister: 0, tabbyPaste: 0 })
    assert.deepEqual(image.sent, [
        path.join(home, '.config', 'paw', 'images', 'clipboard_20260102_030405.png'),
    ])
    assert.deepEqual(imagesIn(home), ['clipboard_20260102_030405.png'])
})

test("without Electron's clipboard nothing is guessed", async () => {
    const home = sandbox()

    const missing = fakeTabby()
    const missingCalls = await run(missing, null, null)
    assert.deepEqual(missingCalls, { lister: 0, tabbyPaste: 1 })
    assert.deepEqual(missing.sent, [NATIVE_PASTE])

    const broken = clipboard(FILE_URL, true)
    broken.availableFormats = () => { throw new Error('clipboard is gone') }
    const brokenCalls = await run(fakeTabby(), broken, null)
    assert.deepEqual(brokenCalls, { lister: 0, tabbyPaste: 1 })
    assert.match(readLog(home), /Could not inspect the clipboard: Error: clipboard is gone/)
})

test('more files than the lister lists are announced in the log', async () => {
    const home = sandbox()
    const fake = fakeTabby({ alternateScreen: true })
    const hundred = Array.from({ length: 100 }, (_, index) => '/tmp/f' + index + '.txt')

    await run(fake, clipboard(FILE_URL), { total: 103, paths: hundred })

    assert.equal(fake.sent.length, 1)
    assert.equal(fake.sent[0].split('\r').length, 100)
    assert.match(readLog(home), /Clipboard holds 103 files; pasting the first 100\n/)
    assert.match(readLog(home), /Pasted 100 file paths as a list: - \/tmp\/f0\.txt \| - \/tmp\/f1\.txt \| /)
})

test('a path with a line break in it is not typed', async () => {
    const home = sandbox()
    const fake = fakeTabby()
    const calls = await run(fake, clipboard(FILE_URL), { total: 1, paths: ['/tmp/two\nlines.txt'] })

    assert.equal(calls.tabbyPaste, 1)
    assert.deepEqual(fake.sent, [NATIVE_PASTE])
    assert.match(readLog(home), /Refusing to send a file path containing a line break; deferring to the native paste/)
})

// Runs last: node:test executes top-level tests in declaration order.
test('no sandbox is left behind', () => {
    for (const home of SANDBOXES) {
        fs.rmSync(home, { recursive: true, force: true })
    }
})

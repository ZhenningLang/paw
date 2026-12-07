/**
 * What Cmd+V does in a Tabby terminal, in the order the tmux path uses: Finder files first,
 * then an image, then Tabby's own paste of whatever the clipboard holds.
 *
 * Free of Angular and Electron imports, and taking the tab as a plain object, so that both
 * routes a file paste can take are exercised directly (tests/pawPaste.test.ts).
 */
import { appendLog, clipboardFormats, clipboardHasFileUrl, pasteDecision } from './pawCache'
import { ClipboardFiles, shellQuote } from './clipboardFiles'

export interface PasteDeps {
    /** Electron's clipboard, or null when none is available. */
    clipboard: any
    when: Date
    /** Every Finder path on the clipboard, or null when that could not be learned. */
    listFiles: () => Promise<ClipboardFiles | null>
    /** Tabby's own paste of the clipboard, as it was before Paw replaced it. */
    nativePaste: () => Promise<void>
}

/** Marks a stand-in platform and holds the real one it stands in for. */
const REAL_PLATFORM = Symbol('paw real platform')

/**
 * Let Tabby's own paste() carry text Paw produced.
 *
 * Tabby's paste() (1.0.238, and upstream master when this was written) takes no argument: it
 * reads the clipboard itself, through `this.platform.readClipboard()`. So for the length of
 * this one call the tab is given a stand-in platform whose readClipboard() answers with the
 * text. Tabby's paste then does to it what it does to any clipboard text: asks before several
 * lines, and brackets the paste when the setting is on and the program has enabled bracketed
 * paste. Nothing is typed as keystrokes, line by line.
 *
 * Returns false, having sent nothing, when the tab has no clipboard read to stand in for. That
 * is a Tabby with different internals, and typing the list ourselves is the one thing that
 * must not happen there.
 */
export async function pasteWithTabby (tab: any, paste: () => Promise<void>, text: string): Promise<boolean> {
    const installed = tab?.platform
    if (!installed || typeof installed.readClipboard !== 'function') {
        return false
    }
    // A paste still waiting for its answer to the confirmation has its stand-in installed, so
    // a second paste finds a stand-in where the platform should be. Both restore the real one.
    const real = installed[REAL_PLATFORM] ?? installed
    const standIn: any = Object.create(real)
    standIn.readClipboard = () => text
    standIn[REAL_PLATFORM] = real
    tab.platform = standIn
    try {
        await paste()
    } finally {
        tab.platform = real
    }
    return true
}

/**
 * One Finder path, typed as a shell needs it; several as a Markdown list, one per line, the
 * way Hermes Desktop shows one block per file.
 */
async function pasteFiles (tab: any, files: ClipboardFiles, nativePaste: () => Promise<void>): Promise<void> {
    const paths = files.paths
    if (files.total > paths.length) {
        appendLog(`Clipboard holds ${files.total} files; pasting the first ${paths.length}`)
    }
    if (paths.length === 1) {
        const line = shellQuote(paths[0])
        // The lister leaves out such a path. Should one get here anyway, sendInput would type
        // what follows the line break as a command of its own.
        if (/[\n\r]/.test(line)) {
            appendLog('Refusing to send a file path containing a line break; deferring to the native paste')
            return nativePaste()
        }
        appendLog(`Pasted file path: ${line}`)
        tab.sendInput(line)
        return
    }
    // The list has newlines, so it goes through Tabby's own paste and its bracketed paste,
    // never sendInput.
    const list = paths.map(path => `- ${path}`).join('\n')
    if (!(await pasteWithTabby(tab, nativePaste, list))) {
        appendLog("Could not hand the file list to Tabby's paste; deferring to the native paste")
        return nativePaste()
    }
    // Tabby does not say whether its confirmation was answered, only that its paste returned.
    appendLog(`Pasted ${paths.length} file paths as a list: ${list.split('\n').join(' | ')}`)
}

/** Run Cmd+V for one terminal tab. */
export async function pawPaste (tab: any, deps: PasteDeps): Promise<void> {
    const formats = clipboardFormats(deps.clipboard)
    if (!formats) {
        return deps.nativePaste()
    }
    if (clipboardHasFileUrl(formats)) {
        // Must come before the image path, because Finder also puts the file icon as an image
        // into the clipboard: a path is typed as long as there is a usable one.
        const files = await deps.listFiles()
        if (files && files.paths.length > 0) {
            return pasteFiles(tab, files, deps.nativePaste)
        }
        // None is usable, say because the file was deleted after it was copied: the tmux path
        // goes on to whatever else the clipboard holds, and so does this one.
        appendLog('No usable file paths on the clipboard; going on to the image and text paths')
    }
    const output = pasteDecision(deps.clipboard, deps.when)
    if (output) {
        tab.sendInput(output)
        return
    }
    await deps.nativePaste()
}

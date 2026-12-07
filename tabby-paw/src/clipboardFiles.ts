/**
 * Every file URL on the clipboard, for Paw's Tabby path.
 *
 * Electron's `clipboard.readBuffer('public.file-url')` only ever names the first of several
 * files copied in Finder, so the list is read the way the tmux path reads it: one osascript
 * call running the same JavaScript. One lister for every paste path is what keeps "which
 * files are on the clipboard" from having two answers.
 *
 * Free of Angular and Electron imports so it can be exercised directly.
 */
import { execFile } from 'child_process'

import { appendLog } from './pawCache'

/** At most this many Finder paths are typed in one paste. The lister applies the cap itself. */
export const MAX_CLIPBOARD_FILES = 100

/**
 * Every file URL on the clipboard, for one osascript call.
 *
 * Must stay byte for byte equal to PAW_CLIPBOARD_FILES_JXA in paw-tmux-paste.sh -- what bash
 * hands osascript, heredoc newlines included; a static test asserts they agree. The answer
 * starts with a line holding how many usable file URLs the clipboard holds, followed by up to
 * MAX_CLIPBOARD_FILES of them, one per line, a folder's path ending in a slash. A file that no
 * longer exists, or whose path cannot be typed as one line, is not usable and is left out.
 * Nothing but file URLs is read from the clipboard.
 *
 * String.raw keeps the backslashes exactly as the shell script has them.
 */
export const CLIPBOARD_FILES_JXA = String.raw`ObjC.import("AppKit");
var MAX_FILES = 100;
// Tests point this at a private pasteboard by exporting PAW_PASTEBOARD_NAME; nothing else sets it.
var named = ObjC.unwrap($.NSProcessInfo.processInfo.environment.objectForKey("PAW_PASTEBOARD_NAME"));
var pasteboard = named ? $.NSPasteboard.pasteboardWithName(named) : $.NSPasteboard.generalPasteboard;
var items = pasteboard.pasteboardItems, paths = [], total = 0;
for (var i = 0; items && i < items.count; i++) {
  var s = items.objectAtIndex(i).stringForType("public.file-url");
  if (!s || s.isNil()) continue;
  var u = $.NSURL.URLWithString(s);
  if (!u || u.isNil() || !u.isFileURL) continue;
  var p = ObjC.unwrap(u.path);
  if (typeof p !== "string" || p.charAt(0) !== "/" || /[\n\r]/.test(p)) continue;
  if (!$.NSFileManager.defaultManager.fileExistsAtPath(p)) continue;
  total++;
  if (paths.length < MAX_FILES) paths.push(u.hasDirectoryPath ? p + "/" : p);
}
total + "\n" + paths.join("\n");
`

/** What the lister answers, once read. */
export interface ClipboardFiles {
    /** How many usable file URLs the clipboard holds; can be more than `paths.length`. */
    total: number
    /** Up to MAX_CLIPBOARD_FILES of them, in clipboard order. */
    paths: string[]
}

/** How long the lister has to answer before Paw stops waiting and pastes natively. */
export const LISTER_TIMEOUT_MS = 5000

const MAX_COUNT_DIGITS = 9

export type ExecFileLike = (
    file: string,
    args: string[],
    options: { timeout?: number, encoding?: 'utf8', maxBuffer?: number },
    callback: (error: any | null, stdout: string, stderr: string) => void,
) => unknown

/**
 * Read the lister's answer: a count line, then one path per line. Null when there are none,
 * or when the answer does not have that shape, which leaves the caller pasting natively.
 */
export function parseClipboardFiles (answer: string): ClipboardFiles | null {
    // What `$(...)` hands the tmux script: CRLF reads as LF, and the trailing newlines are
    // gone.
    const text = answer.replace(/\r\n/g, '\n').replace(/\n+$/, '')
    const lineBreak = text.indexOf('\n')
    const count = lineBreak === -1 ? text : text.slice(0, lineBreak)
    // A count too long to compare is not a count.
    if (count.length > MAX_COUNT_DIGITS || !/^[0-9]+$/.test(count) || Number(count) === 0 || lineBreak === -1) {
        return null
    }
    const paths = text.slice(lineBreak + 1).split('\n').filter(line => line !== '')
    return paths.length ? { total: Number(count), paths } : null
}

/**
 * One path as a shell needs it: bare when it needs no quoting, single-quoted otherwise, which
 * is the form Finder produces when a file is dragged into a terminal.
 */
export function shellQuote (path: string): string {
    if (/^\/[A-Za-z0-9_\/.@%+=,:-]+$/.test(path)) {
        return path
    }
    return `'${path.split("'").join("'\\''")}'`
}

/**
 * Every Finder path on the clipboard, or null when that could not be learned. A failing or
 * silent lister costs the user a native paste, never their paste.
 *
 * Tests point the lister at a private pasteboard through PAW_PASTEBOARD_NAME in the
 * environment, which the child inherits.
 */
export function readClipboardFiles (run: ExecFileLike = execFile): Promise<ClipboardFiles | null> {
    return new Promise(resolve => {
        const failed = (reason: string) => {
            appendLog(`Clipboard file lister failed (${reason}); deferring to the native paste`)
            resolve(null)
        }
        try {
            run(
                '/usr/bin/osascript',
                ['-l', 'JavaScript', '-e', CLIPBOARD_FILES_JXA],
                { timeout: LISTER_TIMEOUT_MS, encoding: 'utf8', maxBuffer: 1024 * 1024 },
                (error, stdout, stderr) => {
                    if (error) {
                        failed(listerFailure(error, stderr || ''))
                        return
                    }
                    resolve(parseClipboardFiles(stdout || ''))
                },
            )
        } catch (error) {
            failed(String(error))
        }
    })
}

/** Why osascript gave nothing usable, in one short line; never its command line, which carries the whole lister. */
function listerFailure (error: any, stderr: string): string {
    if (error.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') {
        return 'more output than a file list can have'
    }
    if (error.killed) {
        return `no answer within ${LISTER_TIMEOUT_MS} ms`
    }
    if (error.signal) {
        return `killed by ${error.signal}`
    }
    const reason = `exit ${error.code ?? error.message ?? '?'}`
    const detail = stderr.split('\n').find(line => line.trim() !== '')
    return detail ? `${reason}: ${detail.slice(0, 200)}` : reason
}

import { Injectable } from '@angular/core'
import { HotkeysService } from 'tabby-core'
import { TerminalDecorator, BaseTerminalTabComponent } from 'tabby-terminal'

import { appendLog } from './pawCache'
import { readClipboardFiles } from './clipboardFiles'
import { pawPaste } from './pawPaste'

function electronClipboard (): any {
    try {
        return require('@electron/remote').clipboard
    } catch {
        // @electron/remote not available
    }
    try {
        return require('electron').clipboard
    } catch {
        // fallback not available either
    }
    appendLog('No Electron clipboard is available; deferring to the native paste')
    return null
}

@Injectable()
export class PawTerminalDecorator extends TerminalDecorator {
    constructor (
        private hotkeys: HotkeysService,
    ) {
        super()
    }

    attach (tab: BaseTerminalTabComponent<any>): void {
        this.subscribeUntilDetached(tab, this.hotkeys.hotkey$.subscribe(hotkey => {
            if (hotkey === 'paw:terminal-undo') {
                tab.sendInput(Buffer.from([0x1f]).toString())
            }
        }))

        // Every way into a paste -- the hotkey, the context menu, a middle click -- ends in
        // tab.paste, so this one override covers them all.
        const origPaste = tab.paste.bind(tab)
        tab.paste = async () => {
            await pawPaste(tab, {
                clipboard: electronClipboard(),
                when: new Date(),
                listFiles: readClipboardFiles,
                nativePaste: origPaste,
            })
        }
    }
}

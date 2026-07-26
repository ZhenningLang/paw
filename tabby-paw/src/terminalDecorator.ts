import { Injectable } from '@angular/core'
import { HotkeysService } from 'tabby-core'
import { TerminalDecorator, BaseTerminalTabComponent } from 'tabby-terminal'

import { appendLog, pasteDecision } from './pawCache'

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

        const origPaste = tab.paste.bind(tab)
        tab.paste = async () => {
            const output = pasteDecision(electronClipboard(), new Date())
            if (output) {
                tab.sendInput(output)
                return
            }
            await origPaste()
        }
    }
}

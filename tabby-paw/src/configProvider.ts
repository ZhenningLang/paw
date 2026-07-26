import { Injectable } from '@angular/core'
import { ConfigProvider } from 'tabby-core'

@Injectable()
export class PawConfigProvider extends ConfigProvider {
    // Paste-image settings deliberately live in ~/.config/paw/config.json, shared with the
    // tmux script and the iTerm2 plugin. A second writable copy here would silently
    // exempt everything Tabby writes from the cache quota.
    defaults = {
        hotkeys: {
            'paw:terminal-undo': ['⌘-Z'],
        },
    }
}

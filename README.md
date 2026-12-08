<p align="center">
  <img src="logo.svg" width="128" height="128" alt="Paw">
</p>

<h1 align="center">Paw</h1>
<p align="center">终端文本增强插件 — 中文分词跳转 · 图片粘贴 · Cmd+Z 撤销</p>
<p align="center">Terminal enhancement for macOS — Chinese word segmentation · clipboard image paste · Cmd+Z undo</p>
<p align="center">
  <strong>iTerm2 · Tabby · Ghostty · tmux</strong>
</p>

---

## 功能

| 功能 | 按键 | 实现层 | 终端要求 |
|------|------|--------|----------|
| 中文分词跳转 | Option+←/→ | zsh widget + jieba daemon | 任意终端 (zsh) |
| 中文分词删除 | Option+Delete | zsh widget + jieba daemon | 任意终端 (zsh) |
| 剪贴板图片粘贴 | Cmd+V | iTerm2 Python 插件 / Tabby 插件 | iTerm2 / Tabby |
| 剪贴板图片粘贴 | Ctrl+V / Cmd+V | tmux 按键绑定 + shell 脚本 | 任意终端 + tmux |
| 剪贴板文件粘贴（Finder 里复制的文件、文件夹，一次多个也行） | Ctrl+V / Cmd+V | tmux 按键绑定 + shell 脚本 | 任意终端 + tmux |
| 剪贴板文件粘贴（同上） | Cmd+V | iTerm2 Python 插件 | iTerm2 |
| 剪贴板文件粘贴（同上） | Cmd+V | Tabby 插件 | Tabby |
| Cmd+Z 撤销 | Cmd+Z | iTerm2 plist 键映射 / Tabby 插件 | iTerm2 / Tabby |

### 中文分词跳转

在终端命令行中按 Option+Arrow 可以按中文词语跳转光标，而非逐字移动。基于 jieba 分词，常驻 daemon 通过 Unix socket 响应。

### 图片粘贴

按 Cmd+V 时自动检测剪贴板中是否有图片，有则保存为文件并粘贴路径，无则正常粘贴文本。适用于 AI 编程助手、Markdown 编辑等场景。

支持三种终端环境：
- **iTerm2**：通过 Python API 插件拦截 Cmd+V
- **Tabby**：通过 Electron 插件拦截粘贴
- **tmux（推荐）**：通过 tmux 按键绑定 + shell 脚本，适用于任意终端（Ghostty、Alacritty 等）

在 iTerm2 和 tmux 里，**文件**和**长文本**也走这条路：

- 在 Finder 里复制若干文件或文件夹再粘贴，它们的路径会**全部**发到终端里，每行一个，组成一个 Markdown 列表（对应 Hermes Desktop 里一个文件一块）。只复制一个时发的是路径本身，带空格等字符的路径加单引号，和把文件从 Finder 拖进终端一样。
- 多行内容（多个文件的列表、多行文字）按一次 bracketed paste 送入，shell 会把整块放进输入区，不会一行一行执行。iTerm2 里这是 paw 显式包上粘贴标记实现的（`async_send_text` 本身只是逐字输入）；没开 bracketed paste 的程序（如 macOS 自带的 bash 3.2）不认这层包装，仍会逐行执行。
- 复制的文字较长时照常粘贴。tmux 只接受几十 KB 以内的单个命令参数，所以文字是经标准输入送进缓冲区的，再长也不会失败（实测 1 MB）。

## 安装

```bash
npm install -g github:ZhenningLang/paw
```

或手动安装：

```bash
git clone https://github.com/ZhenningLang/paw.git
cd paw
./install.sh
```

安装完成后运行 `paw` 管理功能。

### 前置条件

- macOS
- zsh（分词功能）
- iTerm2 + Python API 已启用，或 Tabby（图片粘贴 / Cmd+Z 功能），或 tmux（图片粘贴）
- [pngpaste](https://github.com/jcsalterego/pngpaste)：`brew install pngpaste`（图片粘贴必需）
- (可选) Node.js + npm（构建 Tabby 插件）

### 启用 iTerm2 Python API

Settings (Cmd+,) → General → Magic → 勾选 **Enable Python API** → 重启 iTerm2

### Tabby 插件

安装脚本会自动检测 Tabby 并安装 `tabby-paw` 插件到 `~/Library/Application Support/tabby/plugins/`。也可通过 `paw` 交互式界面启停。安装后重启 Tabby 生效。

Tabby 插件提供：
- **Cmd+Z** → 发送 undo 控制字符 (0x1f)
- **Cmd+V** → 剪贴板里是 Finder 复制的文件或文件夹时贴出路径，规则同 tmux：一个按 shell 规则加引号，多个是每行一个的 Markdown 列表；是图片时保存后粘贴路径；否则照常粘贴

### tmux 图片粘贴

适用于 Ghostty、Alacritty 等没有插件系统的终端。通过 `paw` CLI 启用后，在 tmux 中按 Ctrl+V 即可粘贴图片路径或普通文本。

启用方式：运行 `paw`，选择 "tmux image paste" 启用。会自动安装脚本并配置 `~/.tmux.conf`。

如果使用 Ghostty 并希望 Cmd+V 触发，在 Ghostty 配置中添加：

```
keybind = cmd+v=text:\x16
```

这会将 Cmd+V 映射为 Ctrl+V，从而被 tmux 拦截处理。

## 使用

### CLI 管理工具

```bash
paw              # 交互式主界面（查看状态、启停功能）
paw status       # 非交互式状态查看（含图片缓存用量与清理状态）
paw diagnose     # 诊断 + 自动修复
paw daemon start|stop|restart|status

paw cache status            # 图片缓存三栏用量（managed / 未识别 / 跳过）
paw cache clean --dry-run   # 列出「将会删除」的清单，不实际删除
```

### 配置文件

`~/.config/paw/config.json`：

```json
{
    "paste_image": {
        "save_directory": "~/.config/paw/images",
        "filename_format": "%Y%m%d_%H%M%S",
        "output_format": "{path}",
        "max_cache_bytes": 1073741824,
        "cleanup_enabled": true
    }
}
```

| 选项 | 说明 | 默认值 |
|------|------|--------|
| `save_directory` | 图片保存目录 | `~/.config/paw/images` |
| `filename_format` | 文件名时间格式 (strftime) | `%Y%m%d_%H%M%S` |
| `output_format` | 输出模板，变量：`{path}` `{filename}` `{dir}` | `{path}` |
| `max_cache_bytes` | 图片缓存磁盘上限（字节） | `1073741824`（1 GiB） |
| `cleanup_enabled` | 是否自动清理缓存 | `true` |

三条粘贴路径（iTerm2 / Tabby / tmux）读同一份 `config.json`，所以配额在哪个终端里粘贴都一样生效。

> 在 Finder 里复制**文件**再粘贴时，三条路径都不会把文件图标存成 PNG，贴出来的内容也相同：**所有**文件和文件夹的路径都会发到终端里（多个时是每行一个的 Markdown 列表，单个时按 shell 规则加引号）。Tabby 的多个文件列表经它自带的粘贴送入，开着「Warn on multi-line paste」会先弹确认框。

### 图片缓存自动清理

**默认开启。** 每次成功保存图片后，Paw 会调用 `paw_cache.py` 做一次清理：缓存超过 `max_cache_bytes` 时，按文件名时间戳从旧到新删除，删到上限的 **80% 水位线**为止（1 GiB 上限即删到约 819 MiB）。iTerm2 与 Tabby 把清理放到后台子进程；tmux 在没有 `setsid` 的系统上先把路径发给终端、再同步跑清理，所以你看到路径的时间不受清理影响。

**刚粘贴的图片不会被删。** 两道保护：调用清理时会把本次的文件名排除掉；此外**修改时间在 60 秒以内的图片一律不删**，无论是哪条粘贴路径触发的清理。后者覆盖了「你在 iTerm2 里粘了一张、同一秒 tmux 那边也粘了一张」这种并发情况——单靠排除名单只能保护发起清理的那一方自己。

代价是：60 秒内连续粘贴的图片暂时不参与回收，所以缓存可能短时间略微超过上限，下一次清理会补上。

删除范围严格限定在 `~/.config/paw/images/` 内、且同时满足以下全部条件的文件：文件名匹配 Paw 的命名格式、内容是合法 PNG、是普通文件、硬链接数为 1。不符合的一律跳过（`paw cache status` 会分栏列出）。把 `save_directory` 指到别处时，自动清理会**整体禁用**并在 `paw status` 里显示原因。

> **行为变化提示**：几周前粘贴到对话、笔记或编辑器里的**本地图片路径，会随着自动清理而失效**（指向的缓存文件被删了）。这不是删除你的原始图片，只是 Paw 缓存副本的回收。需要长期保留的图片请另存到缓存目录之外，或把 `cleanup_enabled` 设为 `false`。

**文件权限**：新写入的缓存图片按 `0600` 保存（仅本人可读）。

⚠️ **旧版本写入的图片是 `0644`**（同机其他用户可读）。升级后 Paw **不会自动改动**已有文件的权限 —— 改用户已有文件不属于粘贴功能该做的事。如果缓存里有截图涉及密钥、内部文档或聊天记录，建议手动收紧一次：

```bash
# 先看有多少是宽权限的
find ~/.config/paw/images -maxdepth 1 -type f ! -perm 600 | wc -l

# 收紧（只改普通文件，不跟随符号链接）
find ~/.config/paw/images -maxdepth 1 -type f -exec chmod 600 {} +
```

只需执行一次；此后新图片本就是 `0600`。如果第一条命令输出接近 `0`，说明你（或早先的一次收紧）已经做过了，不必再跑。

单个文件本身就超过 `max_cache_bytes` 时会被拒绝保存（存了也必然立刻被清掉），此时回退为普通文本粘贴并记录到 `~/.config/paw/paw.log`；由于此时剪贴板里是图片而不是文本，**终端上不会出现任何内容**，只有日志里有一行说明。

## 架构

```
~/.config/paw/
├── paw_cli.py          # CLI 管理工具
├── paw_segmenter.py    # jieba 分词 daemon（Unix socket）
├── paw.zsh             # zle widget + 按键绑定
├── paw.py              # iTerm2 文件/图片粘贴插件
├── paw-tmux-paste.sh   # tmux 图片粘贴脚本
├── paw_cache.py        # 图片缓存配额与清理（唯一执行删除的组件）
├── venv/               # Python 虚拟环境 (jieba)
├── config.json         # 用户配置
├── paw.log             # 粘贴与清理日志（含每次删除的审计记录）
├── paw_cache.lock      # 清理互斥锁（防止并发超删）
├── paw.sock            # daemon socket
├── paw.pid             # daemon PID
└── images/             # 粘贴的图片

~/Library/Application Support/tabby/plugins/node_modules/tabby-paw/
├── package.json        # Tabby 插件描述
└── dist/index.js       # Tabby 插件（Cmd+Z + 文件/图片粘贴）
```

分词功能链路：`按键 → zsh widget → nc -U socket → jieba daemon → 返回新光标位置 → zle 更新`

## 常见问题

**Option+Arrow 没反应？**
运行 `paw diagnose`，自动检测 daemon、zshrc、jieba 状态并修复。

**图片粘贴不工作？**
- iTerm2：确认 Python API 已启用，运行 `paw diagnose` 检查。
- Tabby：确认 tabby-paw 插件已安装（`paw status` 查看），重启 Tabby。
- tmux：确认 `pngpaste` 已安装（`brew install pngpaste`），运行 `paw diagnose` 检查脚本和 tmux.conf 配置。
- Ghostty + tmux：确认 Ghostty 配置中添加了 `keybind = cmd+v=text:\x16`，并重启 Ghostty。

## License

MIT

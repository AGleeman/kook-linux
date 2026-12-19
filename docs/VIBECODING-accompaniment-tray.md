# AI Vibecoding 参考：伴奏（Voicehook）与关闭时最小化到托盘修复记录

> ⚠️ **声明（请先阅读）：本部分代码由 AI vibecoding（AI 辅助编程）生成，不确保能够通用或适配所有环境/版本，也未经原项目作者评审。仅作为一个不会编程的人，为原项目遇到的问题提供反馈和一点实现参考，希望能对项目有所帮助。请按需审查、测试和调整后再决定是否使用或合并。**

记录环境：KDE Plasma / KWin Wayland，KOOK Linux 移植版 v0.0.14（官方客户端基线 0.112.0）。

## 一、伴奏（Voicehook）功能不可用

### 发现的问题

1. **IPC 通道名大小写不匹配**
   - `patches/main.js` 的 `loadChannels()` 只注册了 `constants.IPCEventName` 的大写键名（如 `VOICEHOOK_GET_RUNING_MUSIC`），而原版 `src/browser_native/preload/voicehook.js` 实际发送/调用的是小写值（`voicehook-getmusiclist`、`voicehook-hook-port`、`voicehook-unhook`、`voicehook-set-volume`、`voicehook-hook-callback`）。
   - 渲染层调用 `voicehook-getmusiclist` 直接找不到 handler，`voicehook-hook-port` 通过 `ipcRenderer.postMessage` 传递的 `MessagePort` 也未被主进程接收。

2. **默认桩返回值类型错误**
   - `patches/handlers.js` 中 `VOICEHOOK_GET_RUNING_MUSIC` 返回了 `{ playing: false, title: '', app: '' }`，而上层期望的是正在运行的音频应用数组。

3. **缺少 PipeWire 音频采集与 `MessagePort` PCM 推流**
   - 远端 `voice_runtime` 的 `WebRtcBackend` 已内置完整伴奏混音管线（`_initAccompMixer` 使用 `AudioWorkletNode('musicbuffer-play-processor')` + `this._client.enableAccompaniment(...)`），需要主进程通过 `MessagePort` 持续推送 48kHz 双声道交错 `Float32Array` 帧（`WorkletMusic-0.0.4.js` 直接读取 `new Float32Array(data.buffer)`）。

4. **「选择更多音源」列表在 Web 后端写死为空**
   - `WebRtcBackend.getAccompanimentApps()` 只映射 5 个 Windows 可执行文件名（`QQMusic.exe`、`cloudmusic.exe`、`KuGou.exe`、`KwService.exe`、`Spotify.exe`）到 `white`，并将 `other` 固定返回 `[]`。

### 对应修改

- **新增 `patches/src/media/pw-audio.py`**（基于 PipeWire / PulseAudio 的音频采集助手；与 PR #1 共用同一脚本与 `CAPS.audio` 探测字段）：
  - 默认模式（`auto` / `exclude` / `monitor`）保持与屏幕分享音频采集兼容。
  - 新增 `--list-apps`：枚举当前非 KOOK、非虚拟效果器输出的 PipeWire 音频应用，并补充扫描 `/proc` 中已启动但暂未出声的官方支持音乐播放器；已知播放器映射到官方 `playername`，统一置 `path: ""` 以避免触发 Windows 专属的「网易云音乐需要重启」提示。
  - 新增 `--include-pid`（支持单应用进程树隔离采集，目标进程全部退出时以退出码 `2` 自动退出）、`--node-prefix`、`--media-name`。
- **`patches/main.js`**：
  - 扩展 `CAPS` / `detectCaps()`，探测 `pw-record` / `parec` 与 `CAPS.audio`。
  - 新增 `installVoicehook()`、`listAccompanimentApps()`、`startAccompaniment()`、`stopAccompaniment()`：使用 `IPCEventName` 的小写通道值注册 handler（`ipcMain.on` 接收 `event.ports[0]` 的 `MessagePort`）。
  - 每 20ms 分配独立的 `new Float32Array(1920)`（保证 `buffer.byteLength === byteLength`，避免 Node pooled Buffer 导致 `WorkletMusic-0.0.4.js` 读到脏数据），并按 `accompCap.volume` 实时缩放音量。
  - 使用 `sessionId` 防止切换音源时旧进程退出回调误停新会话；在 `before-quit` 中调用 `stopAccompaniment()` 清理。
  - 在 `passThrough()` 中新增 `rewriteAccompanimentApps()`，将非白名单的 PipeWire 音频应用透传至 `other`（「选择更多音源」）。
- **`patches/handlers.js`**：将 `VOICEHOOK_GET_RUNING_MUSIC` 默认返回值修正为 `[]`。
- **`patches/preload-shim.js`**：`syncGuard.known` 同时包含 `IPCEventName` 的键和值，避免小写通道被记为 `[ipc:unknown]`。

### 已知限制 / 注意

- `rewriteAccompanimentApps()` 依赖当前版本 `voice_runtime` 的压缩后代码字符串；官方前端更新后若未命中，仍会平滑降级为仅显示白名单播放器与「所有音源」。
- 本分支与 PR #1（KDE Wayland 屏幕分享）共用 `patches/src/media/pw-audio.py` 以及 `patches/main.js` 中的 `CAPS.audio` 探测字段，合并时请留意这两处重叠。

---

## 二、关闭时最小化到托盘不生效

### 发现的问题

1. **默认值与设置界面不一致**
   - 原版 `src/browser_native/preload/window.js` 中 `isEnabledCloseToTray()` 的默认值为 `true`，因此在 `linux-store/global.json` 未写入 `win_close_to_tray` 时，设置界面显示该开关为**开启**。
   - 但 `patches/main.js` 的 `mainWin.on('close')` 检查的是 `globalPref('win_close_to_tray', false) === true`，导致点击关闭按钮直接退出。

2. **读取陈旧磁盘数据且退出未刷盘**
   - `globalPref()` 总是直接从磁盘读取 `linux-store/global.json`，而 `handlers.js` 的 `STORE_GLOBAL_SET` 存在 300ms 防抖写盘，且 `app.on('before-quit')` 未调用 `runtime.flush()`。在设置里切换开关后立即关闭窗口可能读到旧值或丢失配置。

### 对应修改

- **`patches/main.js`**：
  - `globalPref(key, def)`：在 `runtime.handlers.STORE_GLOBAL_GET` 就绪后优先读取内存中的实时值，启动前（如硬件加速读取）保留读盘兜底。
  - `app.on('before-quit')`：增加 `runtime.flush()`，确保退出前将待写入的配置刷盘。
  - `mainWin.on('close')`：改为 `if (tray && globalPref('win_close_to_tray', true) !== false)`。`tray` 本身已由 `trayHostAvailable()` 探测 `org.kde.StatusNotifierWatcher` 保护，因此在没有托盘宿主的桌面（如默认 GNOME）仍直接退出；在有托盘宿主的桌面（如 KDE Plasma）与设置界面默认开启保持一致，关闭开关后立即直接退出。

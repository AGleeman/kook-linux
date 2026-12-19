# AI Vibecoding 参考：KDE Wayland 屏幕分享修复记录

> ⚠️ **声明（请先阅读）：本部分代码由 AI vibecoding（AI 辅助编程）生成，不确保能够通用或适配所有环境/版本，也未经原项目作者评审。仅作为一个不会编程的人，为原项目遇到的问题提供反馈和一点实现参考，希望能对项目有所帮助。请按需审查、测试和调整后再决定是否使用或合并。**

记录环境：KDE Plasma / KWin Wayland，KOOK Linux 移植版 v0.0.14（官方客户端基线 0.112.0）。

## 发现的问题

1. **Wayland 下窗口/程序列表为空**
   - 原实现用 `xprop _NET_CLIENT_LIST` 枚举窗口，只能看到 XWayland 窗口，原生 Wayland 窗口全部列不出来。
   - 面板里「屏幕 1 / 窗口 0」，无法选择程序/窗口。

2. **打开面板时重复拉起 portal 授权，杀掉正在等待的对话框**
   - `GOLIVE_CAPTURE_SOURCES` 在 `portal.ready=false` 时会再次 `startPortalScreencast()`，旧逻辑直接 teardown 掉原进程再重启，用户看到授权弹窗闪退或反复弹出。

3. **屏幕/窗口画面拉伸变形**
   - GStreamer `videoscale` 默认不保持比例，2752×1152 宽屏直接拉伸成 1280×720。

4. **点「开始分享」后没有反应（核心问题）**
   - 新版官方 webapp 的 `GoliveService.startPush` 在 PC 客户端路径下，面板返回的是 `captureParams(sourceId)`，随后调用后端的 `startNativeCapture(captureParams)` / `publishNative()`。
   - Linux 移植把 `createMedia` / `createGoliveMedia` 置空以强制走 Web SDK 后端，但 Web 后端的这两个方法继承自 `IGoliveBackend` 的空实现（直接 `throw unsupported`），异常被上层吞掉后界面无任何反馈。

5. **KWin 窗口 id 被面板规范化破坏**
   - 网页面板会把窗口源 id 规范成 `<pid>-<sourceId>`，并对 `sourceId` 做 `parseInt`。
   - KWin 的窗口标识是 UUID（非数字），`parseInt` 后变成 `NaN`，窗口源 id 退化为 `<pid>-`，无法映射回选中的窗口，最后退化成整屏画面。

6. **停止分享/退出频道后旧 portal 会话与失效 PipeWire 节点被复用**
   - 停止分享时没有可靠触发 `PORTAL_CAPTURE_STOP`，旧 portal 进程和 restore token 残留。
   - KDE 结束窗口流后 PipeWire 节点已销毁，但主进程仍认为 `portal.ready=true`，下次采集报 `error set output format: -22`，看起来就是「不让选画面」。

7. **被分享程序退出后 KOOK 长时间仍处于分享状态**
   - 被分享的游戏/程序退出时，KDE 销毁对应 PipeWire 窗口流，gst 报 `target not found` 退出；但渲染层 canvas 的 `MediaStreamTrack` 没有收到结束通知，WebRTC/KOOK 仍认为正在分享，要等很久才能开启下次分享。

8. **停止分享时弹出 KDE 屏幕分享授权框**
   - 停止分享释放 portal 后，残留的缩略图连接触发了预览流重建；预览流连接失效节点报错，又被失效恢复逻辑自动重新申请 screen-cast 授权，导致每次停止/退出都会弹 KDE 选屏对话框。

9. **分享系统的声音（`audio: true`）无效**
   - Chromium 136 / Electron 36 在 Linux 上不会向 `enumerateDevices()` 暴露 PipeWire/PulseAudio `.monitor` 输入源，且桥接层此前固定传 `audio: false`，面板勾选「分享系统的声音」被忽略。

10. **分享中切换分享源（`changeShare`）未桥接**
    - Web 后端基类 `IGoliveBackend.replaceNativeCapture` 仍为 `throw unsupported` 空实现，分享中切换窗口/屏幕可能失败。

11. **xprop 兜底路径窗口 id 规范化问题**
    - 当 KWin helper 返回空并回退到 `listWindowsNative()` 时，旧的 `sourceId` 格式为 `window:<xid>:0`，网页面板 `parseInt` 会得到 `NaN`，导致选定源退化为 `<pid>-`。

## 对应修改

### 新增 `patches/src/media/kwin-windows.py`
- 通过 KWin D-Bus 接口枚举原生 Wayland 窗口：
  - `org.kde.krunner1.Match("")` 获取窗口列表；
  - `/KWin getWindowInfo(uuid)` 获取标题、PID、几何、应用类；
  - `/org/kde/KWin/ScreenShot2 CaptureWindow(uuid)` 抓取单窗口缩略图/实时帧（不受遮挡影响）。
- 支持 `list` / `thumb` / `dataurl` / `stream` 子命令；`stream` 在目标窗口连续抓取失败（窗口关闭）时以非零码退出。

### 新增 `patches/src/media/pw-audio.py`
- 通过主进程采集系统音频并输出 48kHz 双声道 S16LE 原始 PCM 到 stdout（经 IPC `PORTAL_AUDIO_PCM` 送到渲染层，由 `MediaStreamTrackGenerator` + `AudioData` 转成 `MediaStreamTrack` 与视频轨合成推流）。
- 支持 `--mode` 或环境变量 `KOOK_AUDIO_MODE`（`auto` / `exclude` / `monitor`，默认 `auto`）：
  - `auto` / `exclude`（需 `pw-record`、`pw-dump`、`pw-link`）：创建 `--target=0` 的 `kook-screen-audio-<pid>` 节点，动态将被动连接非 KOOK 进程的 `Stream/Output/Audio` 节点，自动排除 KOOK 自身 PID 进程树，避免队友语音回声灌回屏幕分享；对虚拟环绕 `filter-chain`（如 `effect_input.virtual-surround-*` / `effect_output.*`），若输入中不含 KOOK，则直接连接其 `effect_output` 并跳过原始输入节点，保留 5.1/7.1 混音且不重复收音。
  - `monitor`（显式指定或缺少 `pw-dump`/`pw-link` 时回退）：直接录制默认输出 sink 的 `.monitor`（`pw-record` 或 `parec`）。

### `patches/main.js`
- 接入 KWin 原生窗口枚举与单窗口采集流（`kwin:<uuid>`）。
- 将 `kwinPanelMap` 泛化为 `panelSourceMap`，KWin 窗口与 `xprop`/`win-geom` 兜底窗口均派生数字 `sourceId` 并维护 `<pid>-<num>` → 真实窗口源 id 的映射；`GOLIVE_SET_PENDING_SOURCE` 额外兜底匹配 `<pid>-` 形式。
- 扩展 `CAPS` 能力探测（`pwRecord` / `parec` / `audio`），新增 `PORTAL_AUDIO_START` / `PORTAL_AUDIO_STOP` IPC 与 `startAudioStream` / `stopAudioStream`，在停止分享（`stopFrameStream`）与应用退出（`before-quit`）时确保清理音频采集进程。
- `startFrameStream` 切换到不同 `kwin:*` 源时停止旧窗口采集进程，避免切源泄漏。
- 修复 `startPortalScreencast` 重入竞态：会话/授权进行中时复用，不再 teardown；旧进程退出回调不覆盖新会话状态。
- GStreamer 缩放加 `add-borders=true`，保持画面比例。
- portal 节点流异常（`target not found` / `output format -22` 等）时释放旧会话、清空失效状态，**不自动弹窗重申请**；下次打开面板/采集时按需重新申请。
- 停止分享时停掉所有关联采集流，不再重启预览流。
- 被分享源消失时给渲染层发 `PORTAL_CAPTURE_LOST`，让 KOOK 立即结束分享状态。
- 在 `passThrough` 对远端 JS 做小范围改写：把 `IGoliveBackend.startNativeCapture` / `publishNative` / `replaceNativeCapture` 的占位抛错改为调用 `window.__kookGoliveNative` 桥接。**此改写依赖远端代码字符串，KOOK 前端更新后可能需要同步调整。**

### `patches/preload-shim.js`
- 新增 `window.__kookGoliveNative` 桥接：
  - `start()` 把面板选中的 `sourceId` 设为待采集源，读取 `captureParams.audio`（及 `enableAudio` / `shareAudio`）决定是否开启系统音频，并复用现有 portal/KWin 采集流拿到 `MediaStream`（Volc Web 后端同步更新 `webScreenShareConfig.audio`）；
  - `publish()` 在 Web 后端上完成实际推流（Agora 等直接 `publish(stream)`，火山 Web 后端走 `startWebScreenCaptureAndPublish()`）；
  - `replace()` 桥接 `changeShare` / `replaceNativeCapture`，在不释放当前 portal 会话的前提下切换视频源与音频开关，并调用 `backend.replaceStream(newStream)`（Volc 走 `startWebScreenCaptureAndPublish()`）。
- `getDisplayMedia` 覆盖层在 `audio: true` 时调用 `PORTAL_AUDIO_START` 并通过 `MediaStreamTrackGenerator` + `AudioData` 把 `PORTAL_AUDIO_PCM` 注入 `MediaStream` 音轨（含字节对齐拷贝、`desiredSize <= 0` 背压丢帧与 `AudioData.close()` 资源释放）。
- 包装后端 `unpublish` / `leave` 及音视频轨 `.stop()`：停止分享/退出频道时立即结束采集流、音轨并调用 `PORTAL_AUDIO_STOP` / `PORTAL_CAPTURE_STOP`。
- 监听 `PORTAL_CAPTURE_LOST`：停止本地音视频采集流并触发后端 `emitter.disconnect()`，让 `GoliveService` 走正常收尾，界面立刻回到可再次分享状态。
- 修正窗口裁剪坐标换算与等比居中绘制；增加 `[shim-golive]` 诊断日志。

### `scripts/apply-installed.sh`
- 便于本地把补丁（含 `src/media/pw-audio.py`）覆盖到 `/opt/KOOK/resources/app` 的脚本（会保留 `.bak-时间戳` 备份）。

## 已知限制 / 注意

- 远端 JS 改写基于当前版本 `voice_runtime` 的压缩后字符串；官方客户端升级后需要重新确认或迁移为更稳定的接入方式。
- KDE/KWin 专用能力目前只覆盖 KDE Plasma Wayland；其他桌面（GNOME/X11）仍走原有 `xprop`/portal 逻辑。
- 系统音频采集依赖 PipeWire（`pw-record` / `pw-dump` / `pw-link`）或 PulseAudio（`parec`）与 Chromium 的 `MediaStreamTrackGenerator`；默认 `auto` 模式会排除 KOOK 自身音频，若遇到兼容问题或特殊虚拟声卡路由，可设置 `KOOK_AUDIO_MODE=monitor` 回退到默认输出 sink 的 `.monitor`。
- 本补丁为 AI 辅助（vibecoding）产物，建议作为问题分析与实现参考，正式合并前自行 review。

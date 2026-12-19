#!/usr/bin/env python3
# KDE Plasma (KWin) Wayland 窗口枚举与单窗口采集。
#
# Wayland 下 xprop/wmctrl 只能看到 XWayland 窗口，原生 Wayland 窗口一个都列不出来，
# 所以 KOOK 面板里的「程序/窗口」一直为空。这里通过 KWin 自己的 D-Bus 接口补上：
#   - WindowsRunner.Match("") 拿到当前所有窗口的 uuid（含原生 Wayland）
#   - /KWin getWindowInfo(uuid) 拿到标题、几何、PID、应用类
#   - /org/kde/KWin/ScreenShot2 CaptureWindow(uuid) 直接抓该窗口画面（不受遮挡影响）
#
# 用法：
#   kwin-windows.py list [--thumbs]          -> JSON 数组
#   kwin-windows.py thumb <uuid> [w h]       -> JSON {"data":"data:image/jpeg;base64,..."}
#   kwin-windows.py dataurl <uuid> [w h]     -> 输出 data URL
#   kwin-windows.py stream <uuid> <fps> <w> <h>
#                                            -> 持续把 JPEG 帧写到 stdout（供主进程逐帧解析）
import base64
import json
import os
import signal
import sys
import time

import dbus

try:
    import gi
    gi.require_version('GdkPixbuf', '2.0')
    from gi.repository import GdkPixbuf, GLib
except Exception:
    GdkPixbuf = None


def clean_uid(uid):
    uid = str(uid)
    if not uid.startswith('{'):
        uid = '{' + uid + '}'
    return uid


def raw_uid(uid):
    return str(uid).strip('{}')


def kwin_bus():
    bus = dbus.SessionBus()
    runner = dbus.Interface(
        bus.get_object('org.kde.KWin', '/WindowsRunner'),
        'org.kde.krunner1',
    )
    kwin = dbus.Interface(
        bus.get_object('org.kde.KWin', '/KWin'),
        'org.kde.KWin',
    )
    shot = dbus.Interface(
        bus.get_object('org.kde.KWin', '/org/kde/KWin/ScreenShot2'),
        'org.kde.KWin.ScreenShot2',
    )
    return runner, kwin, shot


def list_windows(runner, kwin):
    out = []
    seen = set()
    try:
        matches = runner.Match('')
    except Exception:
        return out
    for m in matches:
        try:
            mid = str(m[0])
        except Exception:
            continue
        if '_' not in mid:
            continue
        uid = clean_uid(mid.split('_', 1)[1])
        if uid in seen:
            continue
        seen.add(uid)
        try:
            info = kwin.getWindowInfo(uid)
        except Exception:
            continue
        try:
            if int(info.get('type', 0)) != 0:
                continue
            if bool(info.get('skipTaskbar', False)):
                continue
            if bool(info.get('minimized', False)):
                continue
            caption = str(info.get('caption') or '').strip()
            rclass = str(info.get('resourceClass') or '').strip()
            if not caption and not rclass:
                continue
            w = float(info.get('width', 0) or 0)
            h = float(info.get('height', 0) or 0)
            x = float(info.get('x', 0) or 0)
            y = float(info.get('y', 0) or 0)
            if w < 16 or h < 16:
                continue
            out.append({
                'uuid': raw_uid(uid),
                'caption': caption or rclass,
                'resourceClass': rclass,
                'resourceName': str(info.get('resourceName') or ''),
                'pid': int(info.get('pid', 0) or 0),
                'x': x,
                'y': y,
                'w': w,
                'h': h,
            })
        except Exception:
            continue
    return out


def capture_window(shot, uid, timeout=3.0):
    uid = clean_uid(uid)
    r, w = os.pipe()
    try:
        opts = dbus.Dictionary({
            'include-cursor': dbus.Boolean(False),
            'native-resolution': dbus.Boolean(False),
        }, signature='sv')
        res = shot.CaptureWindow(dbus.String(uid), opts, dbus.types.UnixFd(w))
        os.close(w)
        w = None
        chunks = []
        while True:
            b = os.read(r, 262144)
            if not b:
                break
            chunks.append(b)
        data = b''.join(chunks)
        return data, res
    finally:
        try:
            if w is not None:
                os.close(w)
        except Exception:
            pass
        try:
            os.close(r)
        except Exception:
            pass


def encode_fit(data, res, tw, th, quality=75):
    if GdkPixbuf is None:
        raise RuntimeError('缺少 GdkPixbuf（python3-gobject）')
    W = int(res['width'])
    H = int(res['height'])
    stride = int(res['stride'])
    pb = GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, True, 8, W, H, stride)
    scale = min(tw / float(W), th / float(H))
    nw = max(1, int(round(W * scale)))
    nh = max(1, int(round(H * scale)))
    if nw != W or nh != H:
        pb = pb.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
    px = pb.get_pixels()
    rs = pb.get_rowstride()
    nc = pb.get_n_channels()
    x0 = (tw - nw) // 2
    y0 = (th - nh) // 2
    out = bytearray(tw * th * 3)  # 黑底
    row_bytes = nw * 3
    for y in range(nh):
        row = px[y * rs:y * rs + nw * nc]
        rgb = bytearray(row_bytes)
        if nc >= 3:
            rgb[0::3] = row[0::nc]
            rgb[1::3] = row[1::nc]
            rgb[2::3] = row[2::nc]
        off = ((y0 + y) * tw + x0) * 3
        out[off:off + row_bytes] = rgb
    rgbpb = GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(bytes(out)), GdkPixbuf.Colorspace.RGB, False, 8, tw, th, tw * 3)
    ok, buf = rgbpb.save_to_bufferv('jpeg', ['quality'], [str(int(quality))])
    if not ok:
        raise RuntimeError('JPEG 编码失败')
    return bytes(buf)


def cmd_list(runner, kwin, shot, with_thumbs):
    rows = list_windows(runner, kwin)
    for row in rows:
        if with_thumbs:
            try:
                data, res = capture_window(shot, row['uuid'])
                jpg = encode_fit(data, res, 320, 180, 72)
                row['thumbnail'] = 'data:image/jpeg;base64,' + base64.b64encode(jpg).decode('ascii')
            except Exception:
                row['thumbnail'] = ''
    sys.stdout.write(json.dumps(rows, ensure_ascii=False))
    sys.stdout.write('\n')
    sys.stdout.flush()


def cmd_thumb(runner, kwin, shot, uid, tw, th):
    data, res = capture_window(shot, uid)
    jpg = encode_fit(data, res, tw, th, 75)
    sys.stdout.write(json.dumps({
        'data': 'data:image/jpeg;base64,' + base64.b64encode(jpg).decode('ascii'),
    }))
    sys.stdout.write('\n')
    sys.stdout.flush()


def cmd_dataurl(runner, kwin, shot, uid, tw, th):
    data, res = capture_window(shot, uid)
    jpg = encode_fit(data, res, tw, th, 75)
    sys.stdout.write('data:image/jpeg;base64,' + base64.b64encode(jpg).decode('ascii'))
    sys.stdout.write('\n')
    sys.stdout.flush()


def cmd_stream(runner, kwin, shot, uid, fps, tw, th):
    fps = max(1.0, min(30.0, float(fps)))
    interval = 1.0 / fps
    out = sys.stdout.buffer

    def stop(_sig, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    next_at = time.monotonic()
    fails = 0
    max_fails = max(3, int(round(fps)))
    lost = False
    try:
        while True:
            try:
                data, res = capture_window(shot, uid)
                jpg = encode_fit(data, res, tw, th, 75)
                out.write(jpg)
                out.flush()
                fails = 0
            except SystemExit:
                raise
            except Exception as e:
                # 窗口关闭/销毁后连续抓取失败 -> 退出，让主进程通知渲染层分享已结束
                fails += 1
                if fails >= max_fails:
                    sys.stderr.write('window gone: %s\n' % e)
                    lost = True
                    break
            next_at += interval
            delay = next_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_at = time.monotonic()
    except (BrokenPipeError, SystemExit):
        try:
            out.close()
        except Exception:
            pass
        return 0
    return 4 if lost else 0


def main():
    args = sys.argv[1:]
    if not args:
        sys.stderr.write('usage: kwin-windows.py list|thumb|dataurl|stream ...\n')
        return 2
    cmd = args[0]
    try:
        runner, kwin, shot = kwin_bus()
    except Exception as e:
        sys.stderr.write('kwin dbus unavailable: %s\n' % e)
        return 1
    if cmd == 'list':
        cmd_list(runner, kwin, shot, '--thumbs' in args[1:])
    elif cmd in ('thumb', 'dataurl'):
        if len(args) < 2:
            return 2
        tw = int(args[2]) if len(args) > 2 else 320
        th = int(args[3]) if len(args) > 3 else 180
        if cmd == 'thumb':
            cmd_thumb(runner, kwin, shot, args[1], tw, th)
        else:
            cmd_dataurl(runner, kwin, shot, args[1], tw, th)
    elif cmd == 'stream':
        if len(args) < 5:
            return 2
        return cmd_stream(runner, kwin, shot, args[1], args[2], int(args[3]), int(args[4]))
    else:
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())

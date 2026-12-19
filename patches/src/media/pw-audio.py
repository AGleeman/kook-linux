#!/usr/bin/env python3
# KOOK Linux 系统音频采集助手（PipeWire / PulseAudio）。
#
# Chromium/Electron 在 Linux 上默认不向 enumerateDevices() 暴露 PipeWire/PulseAudio 的
# .monitor 输入源，所以系统音频由主进程拉起本脚本采集 S16LE PCM 写到 stdout，再通过 IPC
# 交给渲染层的 MediaStreamTrackGenerator + AudioData 转成 MediaStreamTrack 推流。
#
# 两种模式（可通过 --mode 或环境变量 KOOK_AUDIO_MODE 控制）：
#   auto / exclude : 创建 --target=0 的虚拟采集节点，按 pw-dump 动态把非 KOOK 进程的
#                    Stream/Output/Audio 节点（以及不含 KOOK 输入的虚拟环绕 filter-chain
#                    output）被动连接到本节点，避免把队友语音回声灌回屏幕分享。
#   monitor        : 直接录制默认 sink 的 .monitor（或 stream.capture.sink=true），
#                    在缺 pw-dump/pw-link 或用户显式指定时作为兜底。
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time


def log(msg):
    try:
        sys.stderr.write('[pw-audio] ' + str(msg) + '\n')
        sys.stderr.flush()
    except Exception:
        pass


def collect_excluded_pids(root_pids):
    roots = set()
    for p in root_pids or []:
        try:
            pid = int(p)
            if pid > 0:
                roots.add(pid)
        except Exception:
            pass

    children = {}
    matched = set(roots)
    try:
        entries = os.listdir('/proc')
    except Exception:
        return matched

    for ent in entries:
        if not ent.isdigit():
            continue
        pid = int(ent)
        # 按 /proc/<pid>/stat 收集父子关系（用 rfind(')') 避免进程名含空格/括号）
        try:
            with open('/proc/%d/stat' % pid, 'r', encoding='utf-8', errors='replace') as f:
                stat = f.read()
            rp = stat.rfind(')')
            if rp >= 0:
                fields = stat[rp + 2:].split()
                if len(fields) >= 2:
                    ppid = int(fields[1])
                    children.setdefault(ppid, []).append(pid)
        except Exception:
            pass
        # 按 comm / exe 补充识别 KOOK 进程
        try:
            with open('/proc/%d/comm' % pid, 'r', encoding='utf-8', errors='replace') as f:
                comm = f.read().strip()
            if comm == 'kook-linux-bin':
                matched.add(pid)
        except Exception:
            pass
        try:
            exe = os.readlink('/proc/%d/exe' % pid)
            if exe.startswith('/opt/KOOK/'):
                matched.add(pid)
        except Exception:
            pass

    # BFS 展开所有后代进程
    queue = list(matched)
    seen = set(matched)
    while queue:
        cur = queue.pop()
        for ch in children.get(cur, ()):
            if ch not in seen:
                seen.add(ch)
                matched.add(ch)
                queue.append(ch)
    return matched


def to_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ('1', 'true', 'yes', 'on')
    return bool(val)


def to_int(val):
    try:
        return int(val)
    except Exception:
        return None


def parse_port_channel(props):
    ch = str(props.get('audio.channel') or '').strip().upper()
    if ch:
        return ch
    name = str(props.get('port.name') or '').strip()
    if '_' in name:
        return name.rsplit('_', 1)[-1].upper()
    if ':' in name:
        return name.rsplit(':', 1)[-1].upper()
    return name.upper()


def dump_pipewire():
    try:
        r = subprocess.run(
            ['pw-dump'],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        if r.returncode != 0 or not r.stdout:
            return None
        return json.loads(r.stdout.decode('utf-8', errors='replace'))
    except Exception:
        return None


def parse_graph(raw):
    clients = {}
    nodes = {}
    ports_by_node = {}
    links = []

    for obj in raw or []:
        otype = obj.get('type')
        oid = obj.get('id')
        info = obj.get('info') or {}
        props = info.get('props') or {}
        if otype == 'PipeWire:Interface:Client':
            clients[oid] = {
                'pid': to_int(props.get('application.process.id')),
                'binary': str(props.get('application.process.binary') or '').strip(),
                'app_name': str(props.get('application.name') or '').strip(),
            }
        elif otype == 'PipeWire:Interface:Node':
            nodes[oid] = props
        elif otype == 'PipeWire:Interface:Port':
            nid = to_int(props.get('node.id'))
            if nid is None:
                continue
            direction = str(info.get('direction') or props.get('port.direction') or '').strip().lower()
            if direction == 'input':
                direction = 'in'
            elif direction == 'output':
                direction = 'out'
            ports_by_node.setdefault(nid, []).append({
                'id': oid,
                'direction': direction,
                'channel': parse_port_channel(props),
                'name': str(props.get('port.name') or ''),
            })
        elif otype == 'PipeWire:Interface:Link':
            out_node = to_int(info.get('output-node-id'))
            out_port = to_int(info.get('output-port-id'))
            in_node = to_int(info.get('input-node-id'))
            in_port = to_int(info.get('input-port-id'))
            if None not in (out_node, out_port, in_node, in_port):
                links.append((oid, out_node, out_port, in_node, in_port))

    return clients, nodes, ports_by_node, links


def find_my_ports(nodes, ports_by_node, node_name):
    my_id = None
    for nid, props in nodes.items():
        if props.get('node.name') == node_name:
            my_id = nid
            break
    if my_id is None:
        return None, None, None
    in_ports = [p for p in ports_by_node.get(my_id, []) if p['direction'] == 'in']
    if not in_ports:
        return my_id, None, None
    in_fl = None
    in_fr = None
    for p in in_ports:
        if p['channel'] == 'FL':
            in_fl = p['id']
        elif p['channel'] == 'FR':
            in_fr = p['id']
    if in_fl is None:
        in_fl = in_ports[0]['id']
    if in_fr is None:
        in_fr = in_ports[1]['id'] if len(in_ports) > 1 else in_fl
    return my_id, in_fl, in_fr


def is_kook_node(nid, nodes, clients, excluded_pids):
    props = nodes.get(nid) or {}
    pid = to_int(props.get('application.process.id'))
    if pid is not None and pid in excluded_pids:
        return True
    cid = to_int(props.get('client.id'))
    client = clients.get(cid) if cid is not None else None
    if client:
        if client['pid'] is not None and client['pid'] in excluded_pids:
            return True
        binary = client['binary']
        if binary == 'kook-linux-bin':
            return True
        if client['app_name'].lower() == 'kook' and binary in ('kook-linux-bin', 'electron'):
            return True
    app_name = str(props.get('application.name') or '').strip().lower()
    if app_name == 'kook' and props.get('node.name') != 'KOOK Screen Audio':
        # 仅当客户端未明确标注非 KOOK 二进制时再兜底
        if not client or client['binary'] in ('', 'kook-linux-bin', 'electron'):
            return True
    return False


def is_virtual_effect_sink(props):
    if props.get('media.class') != 'Audio/Sink':
        return False
    name = str(props.get('node.name') or '')
    return name.startswith('effect_input.') or to_bool(props.get('node.virtual'))


def is_virtual_effect_output(props):
    if props.get('media.class') != 'Stream/Output/Audio':
        return False
    name = str(props.get('node.name') or '')
    return name.startswith('effect_output.') or to_bool(props.get('node.virtual'))


def find_paired_effect_output(sink_id, nodes):
    sprops = nodes.get(sink_id) or {}
    lg = sprops.get('node.link-group') or sprops.get('node.group')
    sname = str(sprops.get('node.name') or '')
    suffix = sname[len('effect_input.'):] if sname.startswith('effect_input.') else ''
    for nid, props in nodes.items():
        if nid == sink_id:
            continue
        if props.get('media.class') != 'Stream/Output/Audio':
            continue
        if lg and (props.get('node.link-group') == lg or props.get('node.group') == lg):
            return nid
        nname = str(props.get('node.name') or '')
        if suffix and nname == 'effect_output.' + suffix:
            return nid
    return None


def map_output_ports_to_stereo(out_ports, in_fl, in_fr):
    pairs = set()
    if not out_ports:
        return pairs
    matched = False
    for p in out_ports:
        ch = p['channel']
        pid = p['id']
        if ch in ('FL', 'RL', 'SL', 'FLC'):
            pairs.add((pid, in_fl))
            matched = True
        elif ch in ('FR', 'RR', 'SR', 'FRC'):
            pairs.add((pid, in_fr))
            matched = True
        elif ch in ('MONO', 'FC'):
            pairs.add((pid, in_fl))
            pairs.add((pid, in_fr))
            matched = True
    if not matched:
        pairs.add((out_ports[0]['id'], in_fl))
        second = out_ports[1]['id'] if len(out_ports) > 1 else out_ports[0]['id']
        pairs.add((second, in_fr))
    return pairs


def node_label(nid, nodes):
    props = nodes.get(nid) or {}
    return str(props.get('node.name') or props.get('application.name') or nid)


def reconcile_links(node_name, root_pids, prev_state):
    raw = dump_pipewire()
    if raw is None:
        return prev_state
    clients, nodes, ports_by_node, links = parse_graph(raw)
    my_id, in_fl, in_fr = find_my_ports(nodes, ports_by_node, node_name)
    if my_id is None or in_fl is None or in_fr is None:
        return prev_state

    excluded_pids = collect_excluded_pids(root_pids)

    # 统计每个虚拟 sink 的 Stream/Output/Audio 输入
    streams_into = {}
    for _lid, out_node, _out_port, in_node, _in_port in links:
        if out_node == my_id:
            continue
        if (nodes.get(out_node) or {}).get('media.class') == 'Stream/Output/Audio':
            streams_into.setdefault(in_node, set()).add(out_node)

    desired_nodes = set()
    covered_by_effect = set()
    excluded_kook_count = 0

    for nid, props in nodes.items():
        if not is_virtual_effect_sink(props):
            continue
        feeders = streams_into.get(nid, set())
        if not feeders:
            continue
        has_kook = any(is_kook_node(f, nodes, clients, excluded_pids) for f in feeders)
        non_kook = [f for f in feeders if not is_kook_node(f, nodes, clients, excluded_pids)]
        paired_out = find_paired_effect_output(nid, nodes)
        if not has_kook and non_kook and paired_out is not None and paired_out != my_id:
            desired_nodes.add(paired_out)
            covered_by_effect.update(non_kook)

    for nid, props in nodes.items():
        if nid == my_id:
            continue
        if props.get('media.class') != 'Stream/Output/Audio':
            continue
        if is_kook_node(nid, nodes, clients, excluded_pids):
            excluded_kook_count += 1
            continue
        if nid in covered_by_effect:
            continue
        if is_virtual_effect_output(props) and nid not in desired_nodes:
            continue
        desired_nodes.add(nid)

    desired_pairs = set()
    for nid in desired_nodes:
        out_ports = [p for p in ports_by_node.get(nid, []) if p['direction'] == 'out']
        desired_pairs.update(map_output_ports_to_stereo(out_ports, in_fl, in_fr))

    current_pairs = set()
    for _lid, _out_node, out_port, in_node, in_port in links:
        if in_node == my_id:
            current_pairs.add((out_port, in_port))

    for out_p, in_p in sorted(desired_pairs - current_pairs):
        r = subprocess.run(
            ['pw-link', '-P', str(out_p), str(in_p)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=2.0,
            check=False,
        )
        if r.returncode != 0:
            err = r.stderr.decode('utf-8', errors='replace').strip()
            log('pw-link connect failed %s->%s: %s' % (out_p, in_p, err))

    for out_p, in_p in sorted(current_pairs - desired_pairs):
        subprocess.run(
            ['pw-link', '-d', str(out_p), str(in_p)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )

    linked_names = sorted(node_label(nid, nodes) for nid in desired_nodes)
    state = (tuple(linked_names), excluded_kook_count)
    if state != prev_state:
        log('linked=%s excluded_kook=%d' % (
            ','.join(linked_names) if linked_names else '(none)',
            excluded_kook_count,
        ))
    return state


def get_default_sink():
    if not shutil.which('pactl'):
        return ''
    try:
        r = subprocess.run(
            ['pactl', 'get-default-sink'],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        if r.returncode == 0:
            return r.stdout.decode('utf-8', errors='replace').strip()
    except Exception:
        pass
    return ''


def stop_child(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=0.5)
    except Exception:
        pass


def build_monitor_cmd(rate, channels):
    sink = get_default_sink()
    if shutil.which('pw-record'):
        cmd = [
            'pw-record', '-a',
            '--format=s16',
            '--rate=' + str(rate),
            '--channels=' + str(channels),
            '--latency=20ms',
        ]
        if sink:
            cmd.append('--target=' + sink + '.monitor')
            log('monitor mode via pw-record target=' + sink + '.monitor')
        else:
            cmd.extend(['-P', '{ stream.capture.sink=true }'])
            log('monitor mode via pw-record stream.capture.sink=true')
        cmd.append('-')
        return cmd
    if shutil.which('parec'):
        cmd = [
            'parec', '--raw',
            '--format=s16le',
            '--rate=' + str(rate),
            '--channels=' + str(channels),
            '--latency-msec=20',
        ]
        if sink:
            cmd.extend(['-d', sink + '.monitor'])
            log('monitor mode via parec -d ' + sink + '.monitor')
        else:
            log('monitor mode via parec (default source)')
        return cmd
    return None


def main():
    parser = argparse.ArgumentParser(description='KOOK Linux system audio capture helper')
    parser.add_argument('--rate', type=int, default=48000)
    parser.add_argument('--channels', type=int, default=2)
    parser.add_argument('--exclude-pid', type=int, action='append', default=[])
    parser.add_argument(
        '--mode',
        choices=('auto', 'exclude', 'monitor'),
        default=os.environ.get('KOOK_AUDIO_MODE', 'auto'),
    )
    args = parser.parse_args()

    rate = max(8000, min(192000, int(args.rate)))
    channels = 1 if int(args.channels) == 1 else 2
    mode = str(args.mode or 'auto').strip().lower()
    if mode not in ('auto', 'exclude', 'monitor'):
        mode = 'auto'

    can_exclude = all(shutil.which(cmd) for cmd in ('pw-record', 'pw-dump', 'pw-link'))
    use_exclude = (mode in ('auto', 'exclude')) and can_exclude

    if mode == 'exclude' and not can_exclude:
        log('exclude mode requested but pw-record/pw-dump/pw-link missing; falling back to monitor')

    proc = None
    stopping = False

    def handle_signal(_sig, _frame):
        nonlocal stopping
        stopping = True
        stop_child(proc)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        if use_exclude:
            node_name = 'kook-screen-audio-%d' % os.getpid()
            cmd = [
                'pw-record', '-a',
                '--format=s16',
                '--rate=' + str(rate),
                '--channels=' + str(channels),
                '--latency=20ms',
                '--target=0',
                '-P',
                '{ node.name="%s" media.name="KOOK Screen Audio" node.always-process=true }' % node_name,
                '-',
            ]
            log('exclude mode start node=%s rate=%d ch=%d exclude_pids=%s' % (
                node_name, rate, channels, args.exclude_pid,
            ))
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=sys.stdout.buffer,
                stderr=subprocess.PIPE,
            )

            # 等待本节点输入端口在 pw-dump 中就绪（最多 2.5s）
            deadline = time.monotonic() + 2.5
            ready = False
            while not stopping and proc.poll() is None and time.monotonic() < deadline:
                raw = dump_pipewire()
                if raw is not None:
                    _c, nodes, ports_by_node, _l = parse_graph(raw)
                    my_id, in_fl, in_fr = find_my_ports(nodes, ports_by_node, node_name)
                    if my_id is not None and in_fl is not None and in_fr is not None:
                        ready = True
                        break
                time.sleep(0.1)

            if not ready and proc.poll() is None:
                log('warning: capture node ports not visible yet; continuing reconcile loop')

            prev_state = None
            while not stopping and proc.poll() is None:
                try:
                    prev_state = reconcile_links(node_name, args.exclude_pid, prev_state)
                except Exception as e:
                    log('reconcile error: %s' % e)
                for _ in range(10):
                    if stopping or proc.poll() is not None:
                        break
                    time.sleep(0.1)

            rc = proc.poll()
            if not stopping and rc:
                err = ''
                try:
                    if proc.stderr:
                        err = proc.stderr.read().decode('utf-8', errors='replace').strip()
                except Exception:
                    pass
                log('pw-record exited rc=%s %s' % (rc, err[:200]))
            return 0 if stopping else (rc or 0)

        # monitor 模式
        cmd = build_monitor_cmd(rate, channels)
        if not cmd:
            log('no audio capture tool found (need pw-record or parec)')
            return 1
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=sys.stdout.buffer,
            stderr=subprocess.PIPE,
        )
        while not stopping and proc.poll() is None:
            time.sleep(0.2)
        rc = proc.poll()
        if not stopping and rc:
            err = ''
            try:
                if proc.stderr:
                    err = proc.stderr.read().decode('utf-8', errors='replace').strip()
            except Exception:
                pass
            log('monitor capture exited rc=%s %s' % (rc, err[:200]))
        return 0 if stopping else (rc or 0)

    except (BrokenPipeError, SystemExit):
        return 0
    finally:
        stop_child(proc)


if __name__ == '__main__':
    sys.exit(main())

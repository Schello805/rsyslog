#!/usr/bin/env python3
"""Linux resource checks; emit state changes through the local syslog service."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time


def cpu_sample():
    # guest and guest_nice are already included in user/nice.
    values = list(map(int, Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    return sum(values), values[3] + values[4]


def memory_usage():
    values = {line.split(':')[0]: int(line.split()[1])
              for line in Path('/proc/meminfo').read_text().splitlines()}
    return 100 * (1 - values['MemAvailable'] / values['MemTotal'])



def cgroup_metrics(root=Path('/sys/fs/cgroup'), membership=Path('/proc/self/cgroup')):
    """Read the visible cgroup v2 limits, including stricter parent limits."""
    relative = next((line.split(':', 2)[2] for line in membership.read_text().splitlines()
                     if line.startswith('0::')), None)
    if relative is None:
        raise RuntimeError('cgroup v1: Container-Limits werden nicht unterstützt; cgroup v2 verwenden')
    candidate = root / relative.lstrip('/')
    current = candidate if candidate.is_dir() and '..' not in Path(relative).parts else root
    capacity = os.cpu_count() or 1
    memory_limit = None
    node = current
    while True:
        cpu_max = node / 'cpu.max'
        if cpu_max.exists():
            quota, period = cpu_max.read_text().split()
            if quota != 'max':
                capacity = min(capacity, int(quota) / int(period))
        cpuset = node / 'cpuset.cpus.effective'
        if cpuset.exists() and cpuset.read_text().strip():
            count = 0
            for part in cpuset.read_text().strip().split(','):
                bounds = list(map(int, part.split('-')))
                count += bounds[-1] - bounds[0] + 1
            capacity = min(capacity, count)
        limit_file = node / 'memory.max'
        if limit_file.exists() and limit_file.read_text().strip() != 'max':
            limit = int(limit_file.read_text())
            memory_limit = min(memory_limit, limit) if memory_limit else limit
        if node == root:
            break
        node = node.parent
    cpu_node = current
    while not (cpu_node / 'cpu.stat').exists() and cpu_node != root:
        cpu_node = cpu_node.parent
    usage = dict(line.split() for line in (cpu_node / 'cpu.stat').read_text().splitlines())
    memory = None
    if memory_limit:
        mem_node = current
        while not (mem_node / 'memory.current').exists() and mem_node != root:
            mem_node = mem_node.parent
        used = int((mem_node / 'memory.current').read_text())
        stat_file = mem_node / 'memory.stat'
        stats = dict(line.split() for line in stat_file.read_text().splitlines()) if stat_file.exists() else {}
        memory = 100 * max(0, used - int(stats.get('inactive_file', 0))) / memory_limit
    return int(usage['usage_usec']), capacity, memory

def transition(previous, value, threshold, now, duration, repeat):
    """Require sustained pressure; repeat alarms and emit one recovery."""
    state = dict(previous)
    event = None
    if value >= threshold:
        state.setdefault('since', now)
        if now - state['since'] >= duration:
            if not state.get('active') or now - state.get('sent', 0) >= repeat:
                event = 'warning'
                state.update(active=True, sent=now)
    else:
        if state.get('active'):
            event = 'recovery'
        state = {}
    return state, event


def collect_host_telemetry(state, now):
    """Collect lightweight OS, uptime, reboot, failed systemd units, Docker health, and hourly APT update status."""
    extra = {}
    try:
        extra['uptime_seconds'] = int(float(Path('/proc/uptime').read_text().split()[0]))
    except Exception:
        pass
    try:
        os_rel = Path('/etc/os-release')
        if os_rel.exists():
            for line in os_rel.read_text().splitlines():
                if line.startswith('PRETTY_NAME='):
                    extra['os'] = line.split('=', 1)[1].strip().strip('"')[:80]
                    break
        extra['kernel'] = os.uname().release[:80]
    except Exception:
        pass
    try:
        extra['reboot_required'] = Path('/var/run/reboot-required').exists()
    except Exception:
        pass
    try:
        if shutil.which('systemctl'):
            res = subprocess.run(
                ['systemctl', 'list-units', '--state=failed', '--no-legend', '--plain', '--no-pager'],
                text=True, capture_output=True, timeout=3, check=False,
            )
            if res.returncode == 0:
                units = []
                for line in res.stdout.splitlines():
                    parts = line.strip().split()
                    if parts and parts[0].endswith(('.service', '.socket', '.timer', '.mount', '.target')):
                        units.append(parts[0][:80])
                extra['failed_units'] = {'count': len(units), 'units': units[:5]}
    except Exception:
        pass
    try:
        if shutil.which('docker') and Path('/var/run/docker.sock').exists():
            res = subprocess.run(
                ['docker', 'ps', '-a', '--format', '{{.Names}}\t{{.State}}\t{{.Status}}'],
                text=True, capture_output=True, timeout=3, check=False,
            )
            if res.returncode == 0:
                running = 0
                problems = []
                for line in res.stdout.splitlines():
                    cols = line.split('\t')
                    if len(cols) < 3:
                        continue
                    cname, cstate, cstatus = cols[0].strip(), cols[1].strip().lower(), cols[2].strip()
                    if cstate == 'running':
                        running += 1
                    if cstate in ('restarting', 'dead') or '(unhealthy)' in cstatus.lower():
                        problems.append(f'{cname} ({cstate})'[:80])
                extra['docker'] = {'running': running, 'problem_count': len(problems), 'problems': problems[:5]}
    except Exception:
        pass
    try:
        apt_cached = state.get('_apt_cache')
        apt_ts = float(state.get('_apt_checked_at', 0))
        if shutil.which('apt-get') and (not isinstance(apt_cached, dict) or now - apt_ts >= 3600):
            env = dict(os.environ, LC_ALL='C')
            res = subprocess.run(
                ['apt-get', '-s', '-o', 'Debug::NoLocking=true', 'upgrade'],
                text=True, capture_output=True, timeout=15, check=False, env=env,
            )
            if res.returncode == 0:
                upd = 0
                sec = 0
                for line in res.stdout.splitlines():
                    if line.startswith('Inst '):
                        upd += 1
                        if 'security' in line.lower():
                            sec += 1
                apt_cached = {'updates': upd, 'security_updates': sec}
                state['_apt_cache'] = apt_cached
                state['_apt_checked_at'] = now
        if isinstance(apt_cached, dict):
            extra['updates'] = int(apt_cached.get('updates', 0))
            extra['security_updates'] = int(apt_cached.get('security_updates', 0))
    except Exception:
        pass
    return extra


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', help='JSON configuration file')
    parser.add_argument('--scope', choices=['auto', 'host', 'cgroup'], default='auto')
    parser.add_argument('--cpu', type=float, default=90)
    parser.add_argument('--ram', type=float, default=90)
    parser.add_argument('--disk', type=float, default=90)
    parser.add_argument('--duration', type=int, default=600, help='CPU/RAM pressure duration in seconds')
    parser.add_argument('--repeat', type=int, default=1800, help='Repeat warning after seconds')
    parser.add_argument('--mount', action='append', help='Filesystem path; repeat for more volumes (default: /)')
    parser.add_argument('--state', default='/var/lib/rsyslog-resource-monitor/state.json')
    parser.add_argument('--dry-run', action='store_true', help='Print measurements without logging or saving state')
    preliminary, _ = parser.parse_known_args()
    if preliminary.config:
        defaults = json.loads(Path(preliminary.config).read_text())
        unknown = set(defaults) - {'cpu', 'ram', 'disk', 'duration', 'repeat', 'mount', 'scope'}
        if unknown:
            parser.error(f'Unknown configuration keys: {unknown}')
        parser.set_defaults(**defaults)
    args = parser.parse_args()
    if any(not 0 < value <= 100 for value in (args.cpu, args.ram, args.disk)) or args.duration < 0 or args.repeat <= 0:
        parser.error('Thresholds must be > 0 and <= 100; duration >= 0; repeat > 0')

    state_path = Path(args.state)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if state.pop('_boot_id', None) != boot_id:
        state = {}
    container = False
    if args.scope == 'auto':
        detected = subprocess.run(['systemd-detect-virt', '--container', '--quiet'], check=False)
        container = detected.returncode == 0
    use_cgroup = args.scope == 'cgroup' or container
    cpu = None
    ram = None
    if use_cgroup:
        try:
            first, _, _ = cgroup_metrics()
            started = time.monotonic()
            time.sleep(1)
            current, capacity, ram = cgroup_metrics()
            cpu = 100 * (current - first) / ((time.monotonic() - started) * 1_000_000 * capacity)
            if ram is None:
                ram = memory_usage()
        except Exception:
            if args.scope == 'cgroup':
                raise
            cpu = None
    if cpu is None:
        first_total, first_idle = cpu_sample()
        time.sleep(1)
        total, idle = cpu_sample()
        delta = total - first_total
        if delta <= 0:
            raise RuntimeError('No CPU sample available')
        cpu = 100 * (1 - (idle - first_idle) / delta)
        ram = memory_usage()
    checks = [('CPU', cpu, args.cpu, args.duration),
              ('RAM', ram, args.ram, args.duration)]
    for mount in args.mount or ['/']:
        usage = shutil.disk_usage(mount)
        checks.append((f'Disk {mount}', 100 * usage.used / usage.total, args.disk, 0))
    now = time.time()
    for name, value, threshold, duration in checks:
        if args.dry_run:
            print(f'{name}: {value:.1f}% (threshold {threshold:g}%)')
            continue
        updated, event = transition(state.get(name, {}), value, threshold, now, duration, args.repeat)
        if event:
            severity = 'warning' if event == 'warning' else 'notice'
            message = (f'{"ALARM" if event == "warning" else "ENTWARNUNG"}: '
                       f'{name} {value:.1f}% (Schwelle {threshold:g}%)')
            subprocess.run(['logger', '-p', f'user.{severity}', '-t', 'resource-monitor', '--', message], check=True)
        state[name] = updated
    if not args.dry_run:
        sample = {'cpu': round(min(100, max(0, cpu)), 1), 'ram': round(min(100, max(0, ram)), 1),
                  'disks': {name[5:]: round(value, 1) for name, value, _, _ in checks if name.startswith('Disk ')}}
        sample.update(collect_host_telemetry(state, now))
        subprocess.run(['logger', '-p', 'user.info', '-t', 'resource-monitor', '--',
                        'METRICS ' + json.dumps(sample, separators=(',', ':'))], check=True)
        subprocess.run(['logger', '-p', 'user.info', '-t', 'resource-monitor', '--', 'HEARTBEAT'], check=True)
        state['_boot_id'] = boot_id
        state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = state_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(state))
        os.replace(temporary, state_path)


if __name__ == '__main__':
    main()

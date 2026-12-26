import asyncio
import importlib.util
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

import database
import host_management
import resource_metrics
from config import config
from metrics_cache import invalidate


class FleetFeaturesAndLogQueryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous = getattr(database._local, 'connection', None)
        database._local.connection = None
        self.override = patch.object(config, 'DATABASE_PATH', os.path.join(self.temp.name, 'fleet.db'))
        self.override.start()
        database.init_db()
        invalidate()
        self.app = FastAPI()
        self.app.include_router(host_management.router)

    def tearDown(self):
        database.close_db_connection()
        database._local.connection = self.previous
        invalidate()
        self.override.stop()
        self.temp.cleanup()

    def test_lifecycle_detector_catches_oom_reboot_and_service_crash(self):
        database.insert_log('192.0.2.11', 'kernel', 'ERROR', 'Memory cgroup out of memory: Killed process 4412 (node)', metadata={'source_ip': '192.0.2.11'})
        database.insert_log('192.0.2.12', 'systemd', 'INFO', 'Startup finished in 1.812s (userspace) = 2.400s.', metadata={'source_ip': '192.0.2.12'})
        database.insert_log('192.0.2.13', 'systemd', 'ERROR', "nginx.service: Main process exited, code=exited, status=1/FAILURE", metadata={'source_ip': '192.0.2.13'})
        database.insert_log('192.0.2.14', 'nginx', 'INFO', 'GET /healthz 200', metadata={'source_ip': '192.0.2.14'})

        summary = database.get_dashboard_summary()
        lc = summary['lifecycle']
        self.assertEqual(lc['oom_count'], 1)
        self.assertEqual(lc['reboot_count'], 1)
        self.assertEqual(lc['crash_count'], 1)
        kinds = {e['host']: e['kind'] for e in lc['events']}
        self.assertEqual(kinds, {'192.0.2.11': 'oom', '192.0.2.12': 'reboot', '192.0.2.13': 'crash'})

    def test_extended_metrics_history_forecast_and_sizing(self):
        conn = database.get_db_connection()
        now_hour = int(time.time() // 3600)

        # Populate 8 hours of rising disk + oversized low RAM/CPU on 192.0.2.21
        with conn:
            for idx in range(8):
                h_bucket = now_hour - (8 - idx)
                conn.execute(
                    "INSERT INTO resource_history(host, bucket_hour, cpu_sum, cpu_max, ram_sum, ram_max, disk_max, samples) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                    ('192.0.2.21', h_bucket, 3.0, 5.0, 10.0, 12.0, 70.0 + idx * 1.0),
                )
            # And 8 hours of high RAM pressure on 192.0.2.22
            for idx in range(8):
                h_bucket = now_hour - (8 - idx)
                conn.execute(
                    "INSERT INTO resource_history(host, bucket_hour, cpu_sum, cpu_max, ram_sum, ram_max, disk_max, samples) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                    ('192.0.2.22', h_bucket, 40.0, 65.0, 91.0, 96.0, 35.0),
                )

        payload_21 = {
            'cpu': 4.2,
            'ram': 11.5,
            'disks': {'/': 78.0},
            'uptime_seconds': 172800,
            'os': 'Debian GNU/Linux 13 (trixie)',
            'kernel': '6.12.0-pve',
            'reboot_required': True,
            'updates': 14,
            'security_updates': 3,
            'failed_units': {'count': 1, 'units': ['postfix.service']},
            'docker': {'running': 5, 'problem_count': 1, 'problems': ['redis (restarting)']},
        }
        payload_22 = {'cpu': 45.0, 'ram': 92.0, 'disks': {'/': 35.0}}

        self.assertIsNone(database.insert_log(
            '192.0.2.21', 'resource-monitor', 'INFO', 'METRICS ' + json.dumps(payload_21), apply_ingestion_rules=True
        ))
        self.assertIsNone(database.insert_log(
            '192.0.2.22', 'resource-monitor', 'INFO', 'METRICS ' + json.dumps(payload_22), apply_ingestion_rules=True
        ))

        latest_map = resource_metrics.latest(conn)
        r21 = latest_map['192.0.2.21']
        self.assertTrue(r21['reboot_required'])
        self.assertEqual(r21['updates'], 14)
        self.assertEqual(r21['security_updates'], 3)
        self.assertEqual(r21['failed_units']['units'], ['postfix.service'])
        self.assertEqual(r21['docker']['problem_count'], 1)
        self.assertEqual(r21['sizing']['kind'], 'overprovisioned')
        self.assertIsNotNone(r21.get('disk_forecast_days'))
        self.assertLess(r21['disk_forecast_days'], 5.0)
        self.assertGreaterEqual(len(r21['sparkline']), 8)

        r22 = latest_map['192.0.2.22']
        self.assertEqual(r22['sizing']['kind'], 'underprovisioned')

        async def check_api():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                res = await client.get('/api/hosts/history?host=192.0.2.21&days=7')
                self.assertEqual(res.status_code, 200)
                pts = res.json()['points']
                self.assertGreaterEqual(len(pts), 8)
        asyncio.run(check_api())

    def test_fast_log_queries_and_covering_histogram(self):
        database.insert_log('192.0.2.31', 'sshd', 'WARN', 'warning one', metadata={'source_ip': '192.0.2.31'})
        database.insert_log('192.0.2.31', 'sshd', 'WARNING', 'warning two', metadata={'source_ip': '192.0.2.31'})
        database.insert_log('192.0.2.32', 'nginx', 'ERROR', 'error one', metadata={'source_ip': '192.0.2.32'})
        database.insert_log('192.0.2.32', 'resource-monitor', 'INFO', 'HEARTBEAT', metadata={'source_ip': '192.0.2.32'})

        # Multi-level WARN merge path sorted by received id
        warn_logs, warn_total = database.get_logs(level='WARN', sort_by='received', sort_order='desc', hours=24)
        self.assertEqual(warn_total, 2)
        self.assertEqual([l['message'] for l in warn_logs], ['warning two', 'warning one'])

        # Fast exact log_counters count when filtering by host or exclude_hosts
        _, host_total = database.get_logs(host='192.0.2.31', sort_by='received')
        self.assertEqual(host_total, 2)
        _, excl_total = database.get_logs(exclude_hosts=['192.0.2.31'], sort_by='received')
        self.assertEqual(excl_total, 2)

        # Covering-index 24h histogram excludes HEARTBEAT from info count
        buckets = database.get_log_histogram()
        self.assertEqual(sum(b['warn'] for b in buckets), 2)
        self.assertEqual(sum(b['error'] for b in buckets), 1)
        self.assertEqual(sum(b['info'] for b in buckets), 0)

        # Covering-index histogram with exclude_hosts, host, app, and exclude_levels
        excl_buckets = database.get_log_histogram(exclude_hosts=['192.0.2.31'])
        self.assertEqual(sum(b['warn'] for b in excl_buckets), 0)
        self.assertEqual(sum(b['error'] for b in excl_buckets), 1)
        host_buckets = database.get_log_histogram(host='192.0.2.31', app='sshd')
        self.assertEqual(sum(b['warn'] for b in host_buckets), 2)
        self.assertEqual(sum(b['error'] for b in host_buckets), 0)

        # Combined filters (CRITICAL_ALL + exclude_hosts + exclude_levels, host + level)
        database.insert_log('192.0.2.99', 'onvif', 'CRITICAL', 'noisy camera', metadata={'source_ip': '192.0.2.99'})
        database.insert_log('192.0.2.31', 'smartd', 'CRITICAL', 'disk sector bad', metadata={'source_ip': '192.0.2.31'})
        crit_logs, crit_total = database.get_logs(
            level='CRITICAL_ALL',
            exclude_hosts=['192.0.2.99'],
            exclude_levels=['DEBUG', 'INFO', 'NOTICE'],
            sort_by='received',
            sort_order='desc',
        )
        self.assertEqual(crit_total, 1)
        self.assertEqual(crit_logs[0]['host'], '192.0.2.31')

        # Excluding levels with level='ALL' expands to remaining levels via covering indexes
        non_info_logs, non_info_total = database.get_logs(
            level='ALL',
            exclude_hosts=['192.0.2.99'],
            exclude_levels=['DEBUG', 'INFO', 'NOTICE'],
            sort_by='received',
        )
        self.assertEqual(non_info_total, 4)
        self.assertTrue(all(l['host'] != '192.0.2.99' and l['level'] != 'INFO' for l in non_info_logs))

    def test_proxmox_rollout_scripts_and_self_skip(self):
        for sh_file in ('scripts/proxmox-rollout.sh', 'scripts/install-monitor.sh'):
            subprocess.run(['bash', '-n', sh_file], check=True)

        spec = importlib.util.spec_from_file_location('pve_install_check', 'scripts/install-pve-guests.py')
        pve = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pve)

        def fake_run(cmd, **kwargs):
            if cmd[0] == 'pvesh':
                if cmd[2].endswith('/lxc'):
                    return json.dumps([
                        {'vmid': 507, 'status': 'running', 'name': 'rsyslog'},
                        {'vmid': 101, 'status': 'running', 'name': 'iobroker'},
                    ])
                return '[]'
            if cmd[0] == 'pct' and cmd[2] == '507':
                return '192.168.1.158 \n'
            if cmd[0] == 'pct' and cmd[2] == '101':
                return '192.168.1.94 \n'
            return ''

        with patch.object(pve, 'run', side_effect=fake_run), patch.object(pve.os, 'geteuid', return_value=0), \
             patch('sys.argv', ['install', '--server', '192.168.1.158', '--dry-run']):
            self.assertEqual(pve.main(), 0)


if __name__ == '__main__':
    unittest.main()

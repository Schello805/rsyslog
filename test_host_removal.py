import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch
import httpx
import database
import host_management as hosts
from config import config
from fastapi import FastAPI
from metrics_cache import invalidate


class HostRemovalTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.previous=getattr(database._local,'connection',None)
        database._local.connection=None
        self.override=patch.object(config,'DATABASE_PATH',os.path.join(self.temp.name,'test.db'))
        self.override.start(); database.init_db(); invalidate()
        for host in ('192.0.2.1','192.0.2.10'):
            database.insert_log(host,'app','WARN','disk full',metadata={'source_ip':host})
            database.touch_monitored_host(host); database.set_host_alias(host,'Name '+host)
            database.remember_source_dns(host,'device.example')
        database.save_all_settings({'alert_rules':[{'id':'one','name':'one','host':'192.0.2.1','contains':['disk']},{'id':'other','name':'other','host':'192.0.2.10','contains':['disk']}], 'syslog_source_names':json.dumps({'192.0.2.1':'one','192.0.2.10':'other'})})
        self.app=FastAPI();self.app.include_router(hosts.router)

    def tearDown(self):
        database._local.connection.close();database._local.connection=self.previous
        invalidate();self.override.stop();self.temp.cleanup()

    def test_preview_is_read_only_and_command_is_for_client_not_remote_execution(self):
        with patch.object(hosts,'get_local_ip_addresses',return_value=['192.0.2.158']):
            info=hosts.removal_info('192.0.2.1','192.0.2.158')
        self.assertEqual(info['logs'],1);self.assertEqual(info['incidents'],1);self.assertEqual(info['host_rules'],1)
        self.assertIn('uninstall-client.sh',info['uninstall_command'])
        self.assertIn('--server 192.0.2.158',info['uninstall_command'])
        self.assertEqual(database.get_logs()[1],2)

    def test_delete_is_exact_and_new_messages_can_add_device_again(self):
        self.assertEqual(hosts.remove_host('192.0.2.1'),1)
        self.assertEqual(database.get_logs()[1],1)
        self.assertEqual(database.get_logs(host='192.0.2.10')[1],1)
        self.assertEqual([h['host'] for h in database.get_monitored_hosts()],['192.0.2.10'])
        self.assertEqual([rule['id'] for rule in database.get_all_settings()['alert_rules']],['other'])
        self.assertEqual(json.loads(database.get_setting('syslog_source_names')),{'192.0.2.10':'other'})
        self.assertEqual(database.get_db_connection().execute('SELECT COUNT(*) FROM incidents').fetchone()[0],1)
        self.assertEqual(hosts.remove_host('192.0.2.1'),0)
        database.insert_log('192.0.2.1','app','INFO','new message')
        self.assertEqual(database.get_dashboard_summary()['known_hosts'],2)

    def test_delete_rolls_back_if_a_later_step_fails(self):
        database.set_setting('alert_rules','not-json')
        with self.assertRaises(ValueError):hosts.remove_host('192.0.2.1')
        self.assertEqual(database.get_logs()[1],2)
        self.assertEqual(len(database.get_monitored_hosts()),2)

    def test_running_analysis_prevents_cache_from_being_recreated_after_delete(self):
        import ai_analysis
        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url='http://test') as client:
                async with ai_analysis._busy:
                    response=await client.post('/api/hosts/remove',json={'host':'192.0.2.1','confirm_host':'192.0.2.1'},headers={'X-RSyslog-Action':'remove-host'})
                self.assertEqual(response.status_code,409)
                self.assertEqual(database.get_logs()[1],2)
        asyncio.run(check())

    def test_post_requires_same_origin_custom_header_and_typed_ip(self):
        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url='http://test') as client:
                body={'host':'192.0.2.1','confirm_host':'192.0.2.1'}
                self.assertEqual((await client.post('/api/hosts/remove',json=body)).status_code,403)
                headers={'X-RSyslog-Action':'remove-host'}
                self.assertEqual((await client.post('/api/hosts/remove',json=body,headers={**headers,'Origin':'https://other'})).status_code,403)
                self.assertEqual((await client.post('/api/hosts/remove',json={**body,'confirm_host':'wrong'},headers=headers)).status_code,422)
                self.assertEqual(database.get_logs()[1],2)
                # Direct frontend delete without confirm_host works immediately
                response=await client.post('/api/hosts/remove',json={'host':'192.0.2.1'},headers=headers)
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.json()['deleted_logs'],1)
        asyncio.run(check())

    def test_batch_remove_deletes_multiple_selected_hosts_at_once(self):
        database.insert_log('192.0.2.50', 'app', 'INFO', 'keep me', metadata={'source_ip': '192.0.2.50'})
        database.touch_monitored_host('192.0.2.50')
        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                payload = {'hosts': ['192.0.2.1', '192.0.2.10']}
                self.assertEqual((await client.post('/api/hosts/remove-batch', json=payload)).status_code, 403)
                headers = {'X-RSyslog-Action': 'remove-host'}
                self.assertEqual(
                    (await client.post('/api/hosts/remove-batch', json=payload, headers={**headers, 'Origin': 'https://evil.example'})).status_code,
                    403,
                )
                res = await client.post('/api/hosts/remove-batch', json=payload, headers=headers)
                self.assertEqual(res.status_code, 200)
                data = res.json()
                self.assertEqual(data['removed_count'], 2)
                self.assertEqual(data['deleted_logs'], 2)
                self.assertEqual([h['host'] for h in database.get_monitored_hosts()], ['192.0.2.50'])
                self.assertEqual(database.get_logs()[1], 1)
                self.assertEqual(database.get_all_settings()['alert_rules'], [])
                self.assertEqual(json.loads(database.get_setting('syslog_source_names')), {})
        asyncio.run(check())

    def test_prune_stale_removes_only_zero_log_old_offline_entries(self):
        import time as _time
        database.touch_monitored_host('192.0.2.200')
        with database.get_db_connection() as conn:
            conn.execute('UPDATE monitored_hosts SET last_seen=?, offline=1 WHERE host=?', (_time.time() - 10 * 86400, '192.0.2.200'))
            # 192.0.2.10 is ALSO old in monitored_hosts, but still has stored logs -> must NOT be pruned!
            conn.execute('UPDATE monitored_hosts SET last_seen=?, offline=1 WHERE host=?', (_time.time() - 10 * 86400, '192.0.2.10'))
        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                self.assertEqual((await client.post('/api/hosts/prune-stale', json={'days': 7})).status_code, 403)
                res = await client.post('/api/hosts/prune-stale', json={'days': 7}, headers={'X-RSyslog-Action': 'prune-stale'})
                self.assertEqual(res.status_code, 200)
                data = res.json()
                self.assertEqual(data['hosts'], ['192.0.2.200'])
                remaining = [h['host'] for h in database.get_monitored_hosts()]
                self.assertIn('192.0.2.10', remaining)
                self.assertNotIn('192.0.2.200', remaining)
        asyncio.run(check())

    def test_host_approval_gatekeeper_ip_migration_and_reject_unblock(self):
        # Enabling require_host_approval pre-approves existing hosts (192.0.2.1 and 192.0.2.10)
        database.save_all_settings({'require_host_approval': True})
        self.assertTrue(database.get_all_settings()['require_host_approval'])

        # Existing host continues to ingest normally
        saved_known = database.insert_log(
            '192.0.2.1', 'app', 'INFO', 'still allowed',
            metadata={'source_ip': '192.0.2.1'}, apply_ingestion_rules=True
        )
        self.assertIsNotNone(saved_known)

        # Brand-new LXC IP is held in pending_hosts and not stored in logs or monitored_hosts
        saved_new = database.insert_log(
            '192.0.2.250', 'systemd', 'WARN', 'container booted on new ip',
            metadata={'source_ip': '192.0.2.250', 'reported_host': 'Name 192.0.2.10'},
            apply_ingestion_rules=True,
        )
        self.assertIsNone(saved_new)
        summary = database.get_dashboard_summary()
        self.assertEqual(len(summary['pending_hosts']), 1)
        self.assertEqual(summary['pending_hosts'][0]['host'], '192.0.2.250')
        self.assertEqual(summary['pending_hosts'][0]['reported_host'], 'Name 192.0.2.10')
        self.assertEqual(database.get_logs(host='192.0.2.250')[1], 0)

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                # Cross-origin must be blocked
                self.assertEqual(
                    (await client.post('/api/hosts/approve', json={'host': '192.0.2.250'}, headers={'Origin': 'https://evil.example'})).status_code,
                    403,
                )
                # Approve 192.0.2.250 as replacement for old IP 192.0.2.10
                res = await client.post(
                    '/api/hosts/approve',
                    json={'host': '192.0.2.250', 'name': '', 'replace_host': '192.0.2.10'},
                )
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertEqual(body['replaced_host'], '192.0.2.10')
                self.assertEqual(body['display_host'], 'Name 192.0.2.10')

                # Old logs, incidents, alias, and host-scoped alert_rules migrated to 192.0.2.250
                self.assertEqual(database.get_logs(host='192.0.2.10')[1], 0)
                self.assertEqual(database.get_logs(host='192.0.2.250')[1], 1)
                rules_by_id = {r['id']: r['host'] for r in database.get_all_settings()['alert_rules']}
                self.assertEqual(rules_by_id['other'], '192.0.2.250')
                self.assertEqual(database.get_dashboard_summary()['pending_hosts'], [])

                # Subsequent logs from 192.0.2.250 are now accepted
                after_approve = database.insert_log(
                    '192.0.2.250', 'systemd', 'INFO', 'accepted now',
                    metadata={'source_ip': '192.0.2.250'}, apply_ingestion_rules=True
                )
                self.assertIsNotNone(after_approve)

                # Rejecting a noisy unknown IP drops traffic, unblocking allows pending prompt again
                self.assertIsNone(database.insert_log(
                    '192.0.2.99', 'scanner', 'WARN', 'probe',
                    metadata={'source_ip': '192.0.2.99'}, apply_ingestion_rules=True
                ))
                self.assertEqual((await client.post('/api/hosts/reject', json={'host': '192.0.2.99'})).status_code, 200)
                dash = database.get_dashboard_summary()
                self.assertEqual(dash['pending_hosts'], [])
                self.assertEqual([r['host'] for r in dash['rejected_hosts']], ['192.0.2.99'])
                self.assertIsNone(database.insert_log(
                    '192.0.2.99', 'scanner', 'WARN', 'still blocked',
                    metadata={'source_ip': '192.0.2.99'}, apply_ingestion_rules=True
                ))
                self.assertEqual(database.get_dashboard_summary()['pending_hosts'], [])

                self.assertEqual((await client.post('/api/hosts/unblock', json={'host': '192.0.2.99'})).status_code, 200)
                self.assertIsNone(database.insert_log(
                    '192.0.2.99', 'scanner', 'WARN', 'asks again after unblock',
                    metadata={'source_ip': '192.0.2.99'}, apply_ingestion_rules=True
                ))
                self.assertEqual([p['host'] for p in database.get_dashboard_summary()['pending_hosts']], ['192.0.2.99'])
        asyncio.run(check())

    def test_approving_new_device_without_replacement_shows_immediately_and_works_behind_https_proxy(self):
        database.save_all_settings({'require_host_approval': True})
        # Brand-new LXC sends a HEARTBEAT while still unapproved
        self.assertIsNone(database.insert_log(
            '192.0.2.177', 'resource-monitor', 'INFO', 'HEARTBEAT',
            metadata={'source_ip': '192.0.2.177', 'reported_host': 'lxc-paperless'},
            apply_ingestion_rules=True,
        ))
        # Another brand-new device sends a single syslog message while unapproved
        self.assertIsNone(database.insert_log(
            '192.0.2.178', 'sshd', 'INFO', 'Server listening on 0.0.0.0 port 22.',
            metadata={'source_ip': '192.0.2.178', 'reported_host': 'lxc-vaultwarden'},
            apply_ingestion_rules=True,
        ))

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                # 1. Behind HTTPS reverse proxy WITH X-Forwarded-Proto
                r1 = await client.post(
                    '/api/hosts/approve',
                    json={'host': '192.0.2.177', 'name': 'lxc-paperless', 'replace_host': ''},
                    headers={'Origin': 'https://rsyslog.lan', 'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'rsyslog.lan'},
                )
                self.assertEqual(r1.status_code, 200)

                # 2. Behind HTTPS reverse proxy forwarding Host WITHOUT X-Forwarded-Proto
                r2 = await client.post(
                    '/api/hosts/approve',
                    json={'host': '192.0.2.178', 'name': '', 'replace_host': ''},
                    headers={'Origin': 'https://test', 'Host': 'test'},
                )
                self.assertEqual(r2.status_code, 200)

                # Both newly approved devices appear IMMEDIATELY in get_dashboard_summary()['hosts'] and get_filter_options()
                # even before their next syslog packet arrives!
                summary = database.get_dashboard_summary()
                hosts_by_ip = {h['host']: h for h in summary['hosts']}
                self.assertIn('192.0.2.177', hosts_by_ip)
                self.assertEqual(hosts_by_ip['192.0.2.177']['status'], 'online')
                self.assertEqual(hosts_by_ip['192.0.2.177']['display_host'], 'lxc-paperless')

                self.assertIn('192.0.2.178', hosts_by_ip)
                self.assertEqual(hosts_by_ip['192.0.2.178']['display_host'], 'lxc-vaultwarden')

                filter_hosts = database.get_filter_options()['hosts']
                self.assertIn('192.0.2.177', filter_hosts)
                self.assertIn('192.0.2.178', filter_hosts)
        asyncio.run(check())

    def test_large_host_ip_migration_returns_immediately_and_finishes_in_background(self):
        import time as _time
        conn = database.get_db_connection()
        with conn:
            conn.executemany(
                "INSERT INTO logs(timestamp, received_at, host, app, level, facility, message) VALUES (?,?,?,?,?,?,?)",
                [('2026-12-20T10:00:00Z', '2026-12-20T10:00:00Z', '192.0.2.10', 'app', 'INFO', 'user', f'msg-{i}') for i in range(5500)],
            )
        database.save_all_settings({'require_host_approval': True})
        self.assertIsNone(database.insert_log(
            '192.0.2.210', 'app', 'INFO', 'new ip',
            metadata={'source_ip': '192.0.2.210', 'reported_host': 'Name 192.0.2.10'},
            apply_ingestion_rules=True,
        ))

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                res = await client.post('/api/hosts/approve', json={
                    'host': '192.0.2.210',
                    'name': 'Name 192.0.2.10',
                    'replace_host': '192.0.2.10',
                })
                self.assertEqual(res.status_code, 200)
                payload = res.json()
                self.assertGreater(payload['migration_pending_logs'], 5000)

            deadline = _time.time() + 5.0
            while hosts.get_active_migrations() and _time.time() < deadline:
                _time.sleep(0.05)
            self.assertEqual(hosts.get_active_migrations(), [])
            self.assertEqual(database.get_logs(host='192.0.2.10')[1], 0)
            self.assertEqual(database.get_logs(host='192.0.2.210')[1], 5501)
        asyncio.run(check())

    def test_dismiss_pending_host_and_auto_expire_after_7_days(self):
        import time as _time
        database.save_all_settings({'require_host_approval': True})
        for ip in ('192.0.2.140', '192.0.2.141', '192.0.2.142'):
            self.assertIsNone(database.insert_log(
                ip, 'systemd', 'INFO', 'booted',
                metadata={'source_ip': ip, 'reported_host': f'ct-{ip}'},
                apply_ingestion_rules=True,
            ))

        # Backdate 192.0.2.142 beyond 7 days -> must auto-expire without affecting 140/141
        conn = database.get_db_connection()
        with conn:
            conn.execute("UPDATE host_approvals SET last_seen=? WHERE host='192.0.2.142'", (_time.time() - 8 * 86400,))

        summary = database.get_dashboard_summary()
        self.assertEqual({p['host'] for p in summary['pending_hosts']}, {'192.0.2.140', '192.0.2.141'})

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                # Dismissing 192.0.2.140 removes it from pending WITHOUT adding it to rejected_hosts
                res = await client.post('/api/hosts/dismiss', json={'host': '192.0.2.140'})
                self.assertEqual(res.status_code, 200)
                dash = database.get_dashboard_summary()
                self.assertEqual([p['host'] for p in dash['pending_hosts']], ['192.0.2.141'])
                self.assertEqual(dash['rejected_hosts'], [])

                # If 192.0.2.140 sends traffic again later, it prompts again cleanly
                self.assertIsNone(database.insert_log(
                    '192.0.2.140', 'systemd', 'INFO', 'booted again',
                    metadata={'source_ip': '192.0.2.140', 'reported_host': 'ct-140'},
                    apply_ingestion_rules=True,
                ))
                self.assertEqual(
                    {p['host'] for p in database.get_dashboard_summary()['pending_hosts']},
                    {'192.0.2.140', '192.0.2.141'},
                )
        asyncio.run(check())

    def test_remove_unassigned_cleans_legacy_hostname_entries_and_logs(self):
        database.touch_monitored_host('adguard')
        database.touch_monitored_host('iobroker')
        database.insert_log('rsyslog', 'storage-monitor', 'WARN', 'disk note')
        summary_before = database.get_dashboard_summary()
        self.assertEqual({h['host'] for h in summary_before['unassigned_hosts']}, {'adguard', 'iobroker', 'rsyslog'})

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                headers = {'X-RSyslog-Action': 'remove-host'}
                # Reject valid IP addresses on /remove-unassigned
                self.assertEqual(
                    (await client.post('/api/hosts/remove-unassigned', json={'hosts': ['192.0.2.1']}, headers=headers)).status_code,
                    422,
                )
                # Clean up 0-log legacy entries first
                res = await client.post('/api/hosts/remove-unassigned', json={'hosts': ['adguard', 'iobroker']}, headers=headers)
                self.assertEqual(res.status_code, 200)
                self.assertEqual([h['host'] for h in database.get_dashboard_summary()['unassigned_hosts']], ['rsyslog'])

                # Clean up remaining legacy entry with stored logs
                res2 = await client.post('/api/hosts/remove-unassigned', json={'hosts': ['rsyslog']}, headers=headers)
                self.assertEqual(res2.status_code, 200)
                self.assertEqual(res2.json()['deleted_logs'], 1)
                self.assertEqual(database.get_dashboard_summary()['unassigned_hosts'], [])
        asyncio.run(check())

    def test_large_host_removal_returns_instantly_hides_device_and_purges_logs_in_background(self):
        import time as _time
        conn = database.get_db_connection()
        now_iso = '2027-01-02T12:00:00+00:00'
        rows = [
            (now_iso, '192.0.2.10', 'nginx', 'INFO', 'daemon', f'access-{i}', None, '{"source_ip":"192.0.2.10"}', now_iso)
            for i in range(12000)
        ]
        with conn:
            conn.executemany(
                'INSERT INTO logs(timestamp,host,app,level,facility,message,raw,metadata,received_at) VALUES(?,?,?,?,?,?,?,?,?)',
                rows,
            )
        database.rebuild_log_counters(conn)

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                t0 = _time.perf_counter()
                res = await client.post(
                    '/api/hosts/remove-batch',
                    json={'hosts': ['192.0.2.10']},
                    headers={'X-RSyslog-Action': 'remove-host'},
                )
                elapsed_ms = (_time.perf_counter() - t0) * 1000
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertTrue(body['background_cleanup'])
                self.assertEqual(body['deleted_logs'], 12001)
                self.assertLess(elapsed_ms, 250.0, f'Host removal HTTP response took too long: {elapsed_ms:.1f} ms')

                # Device must IMMEDIATELY vanish from dashboard and filter options before background purge finishes
                dash_hosts = {h['host'] for h in database.get_dashboard_summary()['hosts']}
                self.assertNotIn('192.0.2.10', dash_hosts)
                self.assertNotIn('192.0.2.10', database.get_filter_options()['hosts'])

            deadline = _time.time() + 10.0
            while hosts.get_active_deletions() and _time.time() < deadline:
                _time.sleep(0.05)
            self.assertEqual(hosts.get_active_deletions(), {})
            self.assertEqual(database.get_logs(host='192.0.2.10')[1], 0)
            self.assertEqual(database.get_logs(host='192.0.2.1')[1], 1)

        asyncio.run(check())


if __name__ == '__main__':unittest.main()

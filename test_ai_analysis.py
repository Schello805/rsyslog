"""Exercise credentials, filter snapshots and both provider protocols without API calls."""
import asyncio
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import database
import ai_analysis as ai
from config import config
from fastapi import FastAPI


class AIAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous = getattr(database._local, 'connection', None)
        database._local.connection = None
        self.override = patch.object(config, 'DATABASE_PATH', os.path.join(self.temp.name, 'test.db'))
        self.override.start()
        database.init_db()
        ai._snapshots.clear()
        ai._models_cache.clear()
        self.app = FastAPI()
        self.app.include_router(ai.router)

    def tearDown(self):
        database._local.connection.close()
        database._local.connection = self.previous
        self.override.stop()
        self.temp.cleanup()

    def run_api(self, operation):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                await operation(client)
        asyncio.run(run())

    def test_manual_copy_preview_needs_no_key_and_respects_limit_and_redaction(self):
        for n in range(30):
            database.insert_log('192.0.2.1','app','WARN',f'Warning {n} password=private')
        async def check(client):
            with patch.object(ai.httpx.AsyncClient, 'post', new=AsyncMock()) as external:
                data = (await client.request('POST','/api/ai/preview',json={'limit':25})).json()
            self.assertEqual(data['count'],25)
            self.assertIn(data['preview'], data['manual_prompt'])
            self.assertIn('höchstens 500 Wörtern', data['manual_prompt'])
            self.assertNotIn('private', data['manual_prompt'])
            external.assert_not_awaited()
        self.run_api(check)

    def test_default_models_use_documented_low_thinking_settings(self):
        self.assertEqual(ai.generation_options('gemini','gemini-3.8-flash'), {'thinkingConfig':{'thinkingLevel':'low'}})
        self.assertEqual(ai.generation_options('gemini','gemini-2.5-flash'), {'thinkingConfig':{'thinkingBudget':1024}})
        self.assertEqual(ai.generation_options('openai','gpt-5.6-terra'), {'reasoning':{'effort':'low'}})
        self.assertEqual(ai.generation_options('openai','custom-model'), {})

    def test_provider_check_sends_no_logs_and_reports_specific_errors_without_keys(self):
        database.set_setting('ai_gemini_key','server-secret')
        async def check(client):
            with patch.object(ai.httpx.AsyncClient,'get',new=AsyncMock(return_value=httpx.Response(200,json={'supportedGenerationMethods':['generateContent']}))) as get:
                response = await client.request('POST','/api/ai/check',json={'provider':'gemini'})
            self.assertTrue(response.json()['success'])
            self.assertNotIn('json',get.call_args.kwargs)
            self.assertNotIn('server-secret',response.text)
            with patch.object(ai.httpx.AsyncClient,'get',new=AsyncMock(return_value=httpx.Response(503,json={'error':{'status':'UNAVAILABLE','message':'server-secret'}}))):
                response = await client.request('POST','/api/ai/check',json={'provider':'gemini'})
            self.assertEqual(response.status_code,502)
            self.assertIn('HTTP 503',response.text)
            self.assertIn('UNAVAILABLE',response.text)
            self.assertNotIn('server-secret',response.text)
            response = await client.request('POST','/api/ai/check',json={'provider':'gemini'},headers={'Origin':'https://other'})
            self.assertEqual(response.status_code,403)
        self.run_api(check)

    def test_gemini_analysis_request_low_thinking_and_server_error(self):
        database.set_setting('ai_gemini_key','secret-key')
        ai._snapshots['new'] = {'created':time.monotonic(),'payload':'data','count':1}
        async def check(client):
            with patch.object(ai.httpx.AsyncClient,'post',new=AsyncMock(return_value=httpx.Response(200,json={'candidates':[{'content':{'parts':[{'text':'Check disk'}]},'finishReason':'STOP'}]}))) as post:
                response = await client.request('POST','/api/ai/analyze',json={'provider':'gemini','token':'new'})
            self.assertEqual(response.status_code,200)
            self.assertEqual(post.call_args.kwargs['json']['generationConfig']['thinkingConfig'],{'thinkingLevel':'low'})
            with patch.object(ai.httpx.AsyncClient,'post',new=AsyncMock(return_value=httpx.Response(400,json={'error':{'status':'INVALID_ARGUMENT','message':'secret-key','details':[{'reason':'API_KEY_INVALID'}]}}))):
                response = await client.request('POST','/api/ai/analyze',json={'provider':'gemini','token':'new','refresh':True})
            self.assertEqual(response.status_code,502)
            self.assertIn('HTTP 400',response.text)
            self.assertIn('API-Schlüssel ungültig',response.text)
            self.assertNotIn('secret-key',response.text)
        self.run_api(check)

    def test_write_only_keys_preserve_replace_delete_and_validation(self):
        async def check(client):
            body = {'openai': {'key': 'secret-one', 'model': 'test-model'}, 'gemini': {'key': 'secret-two', 'model': 'test-gemini'}}
            response = await client.post('/api/ai/settings', json=body)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('secret-', response.text)
            self.assertTrue(response.json()['openai']['configured'])
            body['openai']['key'] = ''
            body['gemini'] = {'delete': True}
            await client.post('/api/ai/settings', json=body)
            self.assertEqual(database.get_setting('ai_openai_key'), 'secret-one')
            self.assertEqual(database.get_setting('ai_gemini_key'), '')
            self.assertNotIn('ai_openai_key', database.get_all_settings())
            body['openai']['key'] = 'PRIVATE' * 200
            response = await client.post('/api/ai/settings', json=body)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('PRIVATE', response.text)
            response = await client.post('/api/ai/settings', json=body, headers={'Origin': 'https://other'})
            self.assertEqual(response.status_code, 403)
        self.run_api(check)

    def test_preview_filters_severity_exclusions_and_redaction(self):
        for host, level, message in [('nas', 'WARN', 'password=private token=abc Authorization: Bearer xyz'),
                                    ('noisy', 'ERROR', 'bad'), ('nas', 'INFO', 'fine'), ('nas', 'WARN', 'unrelated')]:
            database.insert_log(timestamp='2026-10-30T00:00:00Z', host=host, app='disk', level=level,
                                     facility='user', message=message, raw='raw-secret')
        async def check(client):
            response = await client.post('/api/ai/preview', json={'exclude_hosts': ['noisy'], 'search': 'password'})
            data = response.json()
            self.assertEqual(data['count'], 1)
            self.assertNotIn('private', data['preview'])
            self.assertNotIn('abc', data['preview'])
            self.assertNotIn('xyz', data['preview'])
            self.assertNotIn('raw-secret', data['preview'])
            self.assertEqual(ai._snapshots[data['token']]['payload'], data['preview'])
            response = await client.post('/api/ai/preview', json={'level': 'INFO'})
            self.assertIsNone(response.json()['token'])
        self.run_api(check)

    def test_preview_limits_expiry_and_no_external_call(self):
        for number in range(105):
            database.insert_log(host='nas', app='disk', level='WARN', message=f'{number}: ' + 'x' * 2500)
        async def check(client):
            with patch.object(ai.httpx.AsyncClient, 'post', AsyncMock()) as external:
                response = await client.request('POST', '/api/ai/preview', json={'host': 'nas', 'app': 'disk', 'hours': 24})
                external.assert_not_awaited()
            data = response.json()
            self.assertEqual(data['total'], 105)
            self.assertLessEqual(data['count'], 100)
            self.assertLess(len(data['preview']), 70000)
            ai._snapshots[data['token']]['created'] -= 601
            response = await client.post('/api/ai/analyze', json={'provider': 'openai', 'token': data['token']})
            self.assertEqual(response.status_code, 410)
            response = await client.post('/api/ai/preview', json={'host': 'other'})
            self.assertEqual(response.json()['count'], 0)
        self.run_api(check)

    def test_preview_groups_repetitions_but_keeps_counts_and_payload_exact(self):
        for _ in range(26):
            database.insert_log(host='nas', app='disk', level='WARN', message='disk full')
        database.insert_log(host='other', app='disk', level='WARN', message='disk full')
        async def check(client):
            import json
            response = await client.post('/api/ai/preview', json={})
            data = response.json()
            self.assertEqual(data['count'], 27)
            self.assertEqual(data['groups'], 2)
            self.assertEqual(sorted(item['occurrences'] for item in json.loads(data['preview'])), [1,26])
            self.assertEqual(ai._snapshots[data['token']]['payload'], data['preview'])
        self.run_api(check)

    def test_single_log_preview_from_detail_modal_redacts_and_counts_occurrences(self):
        import json
        database.set_host_alias('192.168.1.201', 'mailarchive')
        database.insert_log(host='192.168.1.50', app='other', level='CRITICAL', message='unrelated critical')
        first = database.insert_log(
            host='192.168.1.201', app='ba918aa9eb7f', level='INFO',
            message='checkpoint complete token=topsecret', raw='raw-secret-header',
        )
        second = database.insert_log(
            host='192.168.1.201', app='ba918aa9eb7f', level='INFO',
            message='checkpoint complete token=topsecret', raw='raw-secret-header',
        )
        async def check(client):
            res = await client.post('/api/ai/preview', json={'log_id': second['id']})
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertIsNotNone(data['token'])
            self.assertEqual(data['count'], 2)
            self.assertEqual(data['groups'], 1)
            self.assertNotIn('topsecret', data['preview'])
            self.assertNotIn('raw-secret-header', data['preview'])
            self.assertNotIn('unrelated critical', data['preview'])
            parsed = json.loads(data['preview'])
            self.assertEqual(len(parsed), 1)
            self.assertIn('mailarchive (192.168.1.201)', parsed[0]['host'])
            self.assertEqual(parsed[0]['occurrences'], 2)

            missing = await client.post('/api/ai/preview', json={'log_id': 999999})
            self.assertEqual(missing.status_code, 200)
            self.assertIsNone(missing.json()['token'])
            self.assertEqual(missing.json()['count'], 0)
        self.run_api(check)

    def test_single_log_preview_is_fast_on_noisy_host_with_unique_messages(self):
        from datetime import datetime, timezone
        conn = database.get_db_connection()
        now_iso = datetime.now(timezone.utc).isoformat()
        database.set_host_alias('192.168.1.75', 'NVR-onvifscanner.schello')
        # Insert 50,000 unique messages for the same noisy host/app/level
        rows = [
            (now_iso, '192.168.1.75', 'onvifscanner-start', 'ERROR', 'daemon', f'2027-01-01 21:41:{i:05d} ERR Dropped frames ({i})', None, '{"source_ip":"192.168.1.75"}', now_iso)
            for i in range(50000)
        ]
        with conn:
            conn.executemany(
                'INSERT INTO logs(timestamp,host,app,level,facility,message,raw,metadata,received_at) VALUES(?,?,?,?,?,?,?,?,?)',
                rows,
            )
        target_id = conn.execute('SELECT MAX(id) FROM logs').fetchone()[0] - 5000

        async def check(client):
            t0 = time.perf_counter()
            res = await client.post('/api/ai/preview', json={'log_id': target_id})
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertIsNotNone(data['token'])
            self.assertEqual(data['count'], 1)
            self.assertIn('NVR-onvifscanner.schello (192.168.1.75)', data['preview'])
            self.assertLess(elapsed_ms, 200.0, f'Single-log preview took too long: {elapsed_ms:.1f} ms')

        self.run_api(check)

    def test_provider_payloads_and_plain_text_result(self):
        async def check(client):
            ai._snapshots['test'] = {'created': time.monotonic(), 'payload': 'preview-data', 'count': 1}
            for provider in ('openai', 'gemini'):
                database.set_setting(f'ai_{provider}_key', 'server-secret')
                database.set_setting(f'ai_{provider}_model', 'test-model')
                result = ({'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': '<script>example</script>'}]}]}
                          if provider == 'openai' else {'candidates': [{'content': {'parts': [{'text': '<script>example</script>'}]}, 'finishReason': 'MAX_TOKENS'}]})
                post = AsyncMock(return_value=httpx.Response(200, json=result))
                with patch.object(ai.httpx.AsyncClient, 'post', post):
                    # Call ASGI using request() to keep the external post mock isolated.
                    response = await client.request('POST', '/api/ai/analyze', json={'provider': provider, 'token': 'test'})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['analysis'], '<script>example</script>')
                self.assertNotIn('server-secret', response.text)
                kwargs = post.call_args.kwargs
                if provider == 'openai':
                    self.assertFalse(kwargs['json']['store'])
                    self.assertEqual(kwargs['json']['input'], 'preview-data')
                else:
                    self.assertEqual(kwargs['headers']['x-goog-api-key'], 'server-secret')
                    self.assertEqual(kwargs['json']['contents'][0]['parts'][0]['text'], 'preview-data')
                    self.assertTrue(response.json()['incomplete'])
        self.run_api(check)

    def test_total_deadline_returns_error_and_releases_analysis_lock(self):
        async def check(client):
            ai._snapshots['test'] = {'created': time.monotonic(), 'payload': 'data', 'count': 1}
            database.set_setting('ai_openai_key', 'secret')
            database.set_setting('ai_openai_model', 'test-model')
            deadline = asyncio.timeout
            async def slow(*args, **kwargs):
                await asyncio.sleep(0.1)
            with patch.object(ai.asyncio, 'timeout', side_effect=lambda seconds: deadline(0.001)), patch.object(ai.httpx.AsyncClient, 'post', new=AsyncMock(side_effect=slow)):
                response = await client.request('POST', '/api/ai/analyze', json={'provider': 'openai', 'token': 'test'})
            self.assertEqual(response.status_code, 504)
            self.assertIn('60 Sekunden', response.json()['detail'])
            self.assertFalse(ai._busy.locked())
        self.run_api(check)

    def test_expired_snapshots_and_provider_error_never_echo_secrets(self):
        async def check(client):
            response = await client.post('/api/ai/analyze', json={'provider': 'openai', 'token': 'missing'})
            self.assertEqual(response.status_code, 410)
            ai._snapshots['test'] = {'created': time.monotonic(), 'payload': 'data', 'count': 1}
            database.set_setting('ai_openai_key', 'secret')
            database.set_setting('ai_openai_model', 'test-model')
            with patch.object(ai.httpx.AsyncClient, 'post', AsyncMock(return_value=httpx.Response(401, text='secret'))):
                response = await client.request('POST', '/api/ai/analyze', json={'provider': 'openai', 'token': 'test'})
            self.assertEqual(response.status_code, 502)
            self.assertNotIn('secret', response.text)
        self.run_api(check)

    def test_cache_reuses_results_until_explicit_refresh_and_is_scoped(self):
        async def check(client):
            ai._snapshots['test'] = {'created':time.monotonic(),'payload':'same selection','count':2}
            database.set_setting('ai_openai_key','server-secret')
            database.set_setting('ai_openai_model','test-model')
            result={'output':[{'type':'message','content':[{'type':'output_text','text':'Check storage.'}]}]}
            post=AsyncMock(return_value=httpx.Response(200,json=result))
            body={'provider':'openai','token':'test'}
            with patch.object(ai.httpx.AsyncClient,'post',post):
                first=await client.request('POST','/api/ai/analyze',json=body)
                self.assertFalse(first.json()['cached'])
                previous=await client.request('POST','/api/ai/cached',json=body)
                self.assertTrue(previous.json()['cached'])
                again=await client.request('POST','/api/ai/analyze',json=body)
                self.assertTrue(again.json()['cached'])
                self.assertEqual(post.await_count,1)
                await client.request('POST','/api/ai/analyze',json=dict(body,refresh=True))
                self.assertEqual(post.await_count,2)
                ai._snapshots['test']['payload']='different selection'
                self.assertFalse((await client.request('POST','/api/ai/cached',json=body)).json()['cached'])
                ai._snapshots['test']['payload']='same selection'
                database.set_setting('ai_openai_key','rotated-secret')
                self.assertFalse((await client.request('POST','/api/ai/cached',json=body)).json()['cached'])
                self.assertNotIn('server-secret',previous.text)
                database.clear_all_logs()
                self.assertEqual(database.get_db_connection().execute('SELECT COUNT(*) FROM analysis_cache').fetchone()[0],0)
        self.run_api(check)

    def test_cache_is_bounded_and_expires(self):
        import analysis_cache
        conn=database.get_db_connection()
        for number in range(23):
            analysis_cache.save(conn,str(number),dict(provider='openai',model='test',analysis='answer',count=1,created_at=time.time()+number))
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM analysis_cache').fetchone()[0],20)
        self.assertIsNone(analysis_cache.get(conn,'0',1))
        with conn: conn.execute('UPDATE analysis_cache SET created_at=0')
        self.assertIsNone(analysis_cache.get(conn,'22',1))
        analysis_cache.cleanup(conn)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM analysis_cache').fetchone()[0],0)

    def test_paid_result_is_returned_even_when_local_cache_cannot_be_saved(self):
        async def check(client):
            ai._snapshots['test']={'created':time.monotonic(),'payload':'data','count':1}
            database.set_setting('ai_openai_key','secret')
            result={'output':[{'type':'message','content':[{'type':'output_text','text':'Useful analysis'}]}]}
            with patch.object(ai.httpx.AsyncClient,'post',AsyncMock(return_value=httpx.Response(200,json=result))), patch.object(ai.analysis_cache,'save',side_effect=__import__('sqlite3').OperationalError('full')):
                response=await client.request('POST','/api/ai/analyze',json={'provider':'openai','token':'test'})
            self.assertEqual(response.status_code,200)
            self.assertFalse(response.json()['cache_saved'])
            self.assertEqual(response.json()['analysis'],'Useful analysis')
        self.run_api(check)

    def test_live_model_listing_filters_modalities_caches_and_protects_keys(self):
        async def check(client):
            # 1. Unconfigured provider returns empty list cleanly without outbound call
            unconf = await client.request('POST', '/api/ai/models', json={'provider': 'openai'})
            self.assertEqual(unconf.status_code, 200)
            self.assertFalse(unconf.json()['configured'])
            self.assertEqual(unconf.json()['models'], [])

            # 2. Gemini filters out embeddings/imagen/tts and prioritizes current text models
            database.set_setting('ai_gemini_key', 'gem-secret')
            gem_payload = {
                'models': [
                    {'name': 'models/text-embedding-004', 'supportedGenerationMethods': ['embedContent']},
                    {'name': 'models/gemini-2.5-flash-preview-tts', 'supportedGenerationMethods': ['generateContent']},
                    {'name': 'models/gemini-2.0-flash-001', 'displayName': 'Gemini 2.0 Flash 001', 'supportedGenerationMethods': ['generateContent']},
                    {'name': 'models/gemini-2.5-flash', 'displayName': 'Gemini 2.5 Flash', 'supportedGenerationMethods': ['generateContent']},
                    {'name': 'models/gemini-2.5-pro', 'displayName': 'Gemini 2.5 Pro', 'supportedGenerationMethods': ['generateContent']},
                ]
            }
            mock_gem = AsyncMock(return_value=httpx.Response(200, json=gem_payload))
            with patch.object(ai.httpx.AsyncClient, 'get', new=mock_gem):
                res1 = await client.request('POST', '/api/ai/models', json={'provider': 'gemini'})
                res2 = await client.request('POST', '/api/ai/models', json={'provider': 'gemini'})
                self.assertEqual(mock_gem.await_count, 1)  # 5-min cache hit on second call
                res3 = await client.request('POST', '/api/ai/models', json={'provider': 'gemini', 'refresh': True})
                self.assertEqual(mock_gem.await_count, 2)
            self.assertEqual(res1.status_code, 200)
            self.assertNotIn('gem-secret', res1.text)
            gem_ids = [m['id'] for m in res3.json()['models']]
            self.assertEqual(gem_ids, ['gemini-2.5-pro', 'gemini-2.5-flash', 'gemini-2.0-flash-001'])

            # 3. OpenAI filters out whisper/tts/dall-e/embeddings/realtime and accepts unsaved typed key
            oai_payload = {
                'data': [
                    {'id': 'whisper-1', 'created': 100},
                    {'id': 'text-embedding-3-small', 'created': 100},
                    {'id': 'gpt-4o-realtime-preview', 'created': 200},
                    {'id': 'dall-e-3', 'created': 100},
                    {'id': 'gpt-4o-2024-11-20', 'created': 300},
                    {'id': 'gpt-4.1', 'created': 400},
                    {'id': 'gpt-5-mini', 'created': 500},
                ]
            }
            with patch.object(ai.httpx.AsyncClient, 'get', new=AsyncMock(return_value=httpx.Response(200, json=oai_payload))):
                oai_res = await client.request('POST', '/api/ai/models', json={'provider': 'openai', 'key': 'unsaved-oai-key'})
            self.assertEqual(oai_res.status_code, 200)
            self.assertNotIn('unsaved-oai-key', oai_res.text)
            oai_ids = [m['id'] for m in oai_res.json()['models']]
            self.assertEqual(oai_ids, ['gpt-5-mini', 'gpt-4.1', 'gpt-4o-2024-11-20'])

            # 4. Upstream 401 error never echoes secret key; cross-origin is blocked
            with patch.object(ai.httpx.AsyncClient, 'get', new=AsyncMock(return_value=httpx.Response(401, text='unsaved-oai-key'))):
                err_res = await client.request('POST', '/api/ai/models', json={'provider': 'openai', 'key': 'unsaved-oai-key', 'refresh': True})
            self.assertEqual(err_res.status_code, 502)
            self.assertNotIn('unsaved-oai-key', err_res.text)
            forbidden = await client.request('POST', '/api/ai/models', json={'provider': 'openai'}, headers={'Origin': 'https://evil.example'})
            self.assertEqual(forbidden.status_code, 403)
        self.run_api(check)


if __name__ == '__main__':
    unittest.main()

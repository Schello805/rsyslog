import test_operations
import unittest, threading, asyncio, httpx
import database as db
import log_review as review

class ReviewTests(unittest.TestCase):
    setUp=test_operations.OperationalTests.setUp
    tearDown=test_operations.OperationalTests.tearDown

    def test_workflow(self):
        import main
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='http://test') as client:
                async def post(path,**body):
                    r=await client.post('/api/review/'+path,json=body,headers={'X-RSyslog-Action':'review'})
                    self.assertEqual(r.status_code,200,r.text)
                    return r.json()
                for msg in ['one','two','three']:
                    db.insert_log('192.0.2.1','app','ERROR',msg)
                first=(await post('list',per_page=1))['logs'][0]
                db.insert_log('192.0.2.2','app','INFO','later')
                self.assertEqual((await post('list',cursor=first['id']))['logs'][0]['message'],'two')
                await post('edit',ids=[first['id']],starred=True,state='done',note='checked')
                self.assertEqual((await post('list',state='starred'))['logs'][0]['note'],'checked')
                self.assertEqual((await post('list?count=true',levels=['ERROR'],omit='two'))['total'],2)
                await post('rules',id=first['id'],action='hide')
                self.assertFalse((await post('list',state='done'))['logs'])
                self.assertTrue((await post('list',state='done',quiet=False))['logs'])
                await post('rules',id=first['id'],action='discard')
                self.assertIsNone(db.insert_log('192.0.2.1','app','ERROR','three',apply_ingestion_rules=True))
                self.assertIsNotNone(db.insert_log('192.0.2.2','app','ERROR','three',apply_ingestion_rules=True))
        asyncio.run(run())

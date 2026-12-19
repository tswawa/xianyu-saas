"""Cross-layer acceptance with two temporary shops and a fake seller. No real requests."""
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'worker')]
import trade_api  # noqa: E402
import trade_sync  # noqa: E402
import shop_sync  # noqa: E402
import records  # noqa: E402
import shop_storage  # noqa: E402
from account_storage import AccountStorage  # noqa: E402


def identity(uid, seller):
    return hashlib.sha256(str(seller).encode()).hexdigest()[:16]


def page(*items, more=False):
    return {'items': list(items), 'next_page': more, 'total_count': len(items)}


class TestShop(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name) / 'tenants'
        for mod in (records, shop_sync):
            change = patch.object(mod, 'TENANTS_ROOT', str(self.base))
            change.start()
            self.addCleanup(change.stop)
        change = patch.dict(os.environ, SAAS_TENANTS_DIR=str(self.base))
        change.start()
        self.addCleanup(change.stop)
        storage = AccountStorage(self.base)
        accounts = {}
        for key, seller in [('default', '84567'), ('second', '789123')]:
            ref = identity(1, seller)
            accounts[key] = {'id':len(accounts)+1, 'account_key':key, 'account_ref':ref, 'display_name':key}
            storage.ensure_account_dir(1, key)
            storage.write_text(1, key, 'cookies.txt', f'unb={seller}; _m_h5_tk=fixture_value')
            storage.write_text(1, key, 'shop_snapshot.json', json.dumps({
                'version':1, 'account_ref':ref, 'nickname':'test', 'products':[]}))
        self.dir = storage.account_dir(1, 'default')
        self.calls = []
        self.oid = '90071992547409939'
        self.now = time.time()
        self.facts = {'order_id':self.oid, 'state':'completed', 'item_id':'801', 'buyer_id':'11',
                      'title':'合成商品', 'completed_at':self.now, 'created_at':self.now-90,
                      'seller_rating':'eligible', 'buyer_rated': False, 'refund':'none', 'amount':'0.10','quantity':2}
        self.outcome = 'confirmed'
        self.metric_error = None

        async def fake_api(method, api, *args, **kwargs):
            self.calls.append(method.__name__)
            if method.__name__ == 'read_rating_target':
                return self.facts.copy()
            if method.__name__ == 'submit_rating':
                if isinstance(self.outcome,Exception):
                    raise self.outcome
                return self.outcome
            if method.__name__ == 'read_metrics':
                if self.metric_error:
                    raise self.metric_error
                return {'exposures':5, 'views':args[0]}
            return page() if method.__name__ == 'read_refunds' else page(self.facts)

        def current(x_shop_account: str=Header('default')):
            if x_shop_account not in accounts:
                raise HTTPException(404)
            return accounts[x_shop_account]

        ctx = SimpleNamespace(Auth=SimpleNamespace(current_user=lambda: {'id':1}), current_shop_account=current,
            _require_permission=lambda user, kind: None, db=SimpleNamespace(list_shop_accounts=lambda uid: list(accounts.values())),
            worker_manager=SimpleNamespace(is_running=lambda *a: True))
        self.ctx = ctx
        server = FastAPI()
        server.include_router(trade_api.router(ctx))
        server.include_router(shop_storage.router(ctx))
        self.client = TestClient(server)
        self.addCleanup(self.client.close)
        self.agent = SimpleNamespace(myid='84567', state_dir=self.dir, xianyu=None, _call_xianyu_api=fake_api)
        self.path = '/api/bot/trades'

    def sync(self):
        result = self.client.post(self.path + '/sync')
        self.assertEqual(result.status_code, 200, result.text)
        with closing(trade_sync.database(self.agent)) as db:
            for _ in range(6):
                asyncio.run(trade_sync.tick(self.agent, db))

    def test_shop_isolation_analytics_and_snapshot(self):
        self.assertEqual(self.client.get(self.path).json()['total'],0)
        self.assertIsNone(trade_sync.database(self.agent))
        self.sync()
        result = self.client.get(self.path,params={'view':'ratings','state':'eligible'}).json()
        self.assertEqual(result['total'],1)
        self.assertEqual(result['items'][0]['order_id'],self.oid)
        self.assertIs(result['items'][0]['buyer_rated'],False)
        self.assertEqual(self.client.get(self.path,headers={'X-Shop-Account':'second'}).json()['total'],0)
        self.assertEqual(self.client.get(self.path,headers={'X-Shop-Account':'foreign'}).status_code,404)
        self.assertEqual(self.client.get(self.path,params={'state':'rated'}).status_code,400)
        stats = self.client.get(self.path+'/analytics').json()['shops']
        self.assertEqual((stats[0]['revenue'],stats[0]['quantity'],stats[0]['views']),('0.10',2,7))
        for days in [1,30]:
            result = self.client.get(self.path+'/analytics', params={'days':days}).json()
            self.assertEqual(result['shops'][0]['views'], days)
        self.assertIsNone(stats[1]['last_success'])
        self.assertNotIn('submit_rating',self.calls)
        (self.dir/'cookies.txt').write_text('unb=987; _m_h5_tk=other_value')
        self.assertEqual(self.client.get(self.path).json()['total'],0)

    def test_page_transaction_rolls_back_and_filters_before_pagination(self):
        self.sync()
        with closing(trade_sync.database(self.agent)) as db:
            with self.assertRaises(ValueError):
                trade_sync.save_page(db,'orders',page({'order_id':'3'}, {'order_id':'bad'}),time.time())
            self.assertEqual(db.execute('SELECT COUNT(*) FROM trades').fetchone()[0],1)
            for offset in range(0,200,20):
                batch = page(*[dict(self.facts, order_id=str(i), seller_rating='rated') for i in range(offset+1,offset+21)])
                trade_sync.save_page(db, 'ratings', batch, time.time())
        self.assertEqual(self.client.get(self.path,params={'view':'ratings','state':'eligible'}).json()['total'],1)
        self.assertEqual(self.client.get(self.path,params={'view':'ratings','state':'rated'}).json()['total'],200)

    def test_named_templates_stay_local_and_do_not_enable_submissions(self):
        path = self.path + '/templates'
        body = {'name':'本店模板','level':'neutral','text':'仅供演示','anonymous':True}
        self.assertEqual(self.client.post(path,json=body).json()['templates'], [body])
        self.assertEqual(self.client.post(path,json=body).status_code,409)
        self.assertEqual(self.client.get(self.path,headers={'X-Shop-Account':'second'}).json()['templates'], [])
        self.assertEqual(self.client.get(self.path).json()['settings']['mode'], 'off')
        self.assertEqual(self.client.delete(path,params={'name':body['name']}).json()['templates'], [])
        self.assertEqual(self.calls, [])

    def test_manual_confirm_is_idempotent_even_after_unknown_result(self):
        self.sync()
        data = self.client.get(self.path).json()['items'][0]
        request = {'order_id': self.oid, 'observed_at':data['observed_at'], 'level':'neutral','anonymous':True,'text':'离线验证','confirmed':True}
        self.assertEqual(self.client.post(self.path+'/rating',json={**request,'confirmed':False}).status_code,422)
        self.assertEqual(self.client.post(self.path+'/rating',json=request).status_code,200)
        self.assertEqual(self.client.post(self.path+'/rating',json=request).status_code,409)
        self.outcome = TimeoutError()
        with closing(trade_sync.database(self.agent)) as db:
            with self.assertRaises(TimeoutError):
                asyncio.run(trade_sync.tick(self.agent, db))
        with closing(trade_sync.database(self.agent)) as db:
            asyncio.run(trade_sync.tick(self.agent, db))
            self.assertEqual(db.execute('SELECT status FROM rating_jobs').fetchone()[0],'unknown')
        self.assertEqual(self.calls.count('submit_rating'),1)

    def test_auto_sync_is_shop_scoped_revision_checked_and_preserves_rating_settings(self):
        path = self.path + '/auto-sync'
        defaults = self.client.get(self.path).json()['settings']
        self.assertEqual((defaults['auto_sync'], defaults['mode']), (False, 'off'))
        change = {'revision': 0, 'auto_sync': True}
        with patch.object(self.ctx, '_require_permission', side_effect=HTTPException(403)) as permission:
            self.assertEqual(self.client.put(path, json=change).status_code, 403)
            permission.assert_called_once_with({'id': 1}, 'shop.configure')
        for invalid in ({'auto_sync': True}, dict(change, revision='0'), dict(change, auto_sync=1), dict(change, mode='off')):
            self.assertEqual(self.client.put(path, json=invalid).status_code, 422)
        self.assertIsNone(trade_sync.database(self.agent))
        config = {**defaults, 'text': '本店的草稿', 'level': 'neutral', 'anonymous': True, 'delay': 123}
        saved = self.client.put(self.path + '/settings', json=config).json()
        self.assertEqual(self.client.put(path, json=change).status_code, 409)
        self.assertEqual(self.client.put(path, json=dict(change, revision=1)).json(),
                         dict(saved, revision=2, auto_sync=True))
        self.assertEqual(self.client.put(self.path + '/settings', json=saved).status_code, 409)
        self.assertEqual(self.client.get(self.path, headers={'X-Shop-Account':'second'}).json()['settings'], defaults)
        with closing(trade_sync.database(self.agent)) as db:
            trade_sync.schedule(db, time.time())
            queued = dict(db.execute('SELECT source,requested FROM streams WHERE requested>0'))
            self.assertEqual(set(queued), {'orders','ratings','refunds'})
            with db:
                db.execute("UPDATE streams SET automatic=0 WHERE source='refunds'")
            self.assertEqual(self.client.put(path, json={'revision':2,'auto_sync':False}).json(), dict(saved, revision=3))
            trade_sync.save_page(db, 'orders', page(self.facts, more=True), time.time(), requested=queued['orders'])
            self.assertEqual(dict(db.execute('SELECT source,requested FROM streams WHERE requested>0')), {'refunds':queued['refunds']})
            self.assertEqual(db.execute('SELECT COUNT(*) FROM trades').fetchone()[0], 0)
        self.assertEqual(self.calls, [])

    def test_periodic_sync_refreshes_trades_every_fifteen_minutes_without_ratings_or_traffic_writes(self):
        self.client.put(self.path + '/auto-sync', json={'revision':0,'auto_sync':True}).raise_for_status()
        with closing(trade_sync.database(self.agent)) as db:
            for _ in range(4):
                asyncio.run(trade_sync.tick(self.agent, db))
            self.assertEqual(self.calls, ['read_orders', 'read_ratings', 'read_refunds'])
            last = db.execute('SELECT MAX(last_success) FROM streams').fetchone()[0]
            trade_sync.schedule(db, last + 890)
            self.assertFalse(db.execute('SELECT 1 FROM streams WHERE requested>0').fetchone())
            trade_sync.schedule(db, last + 900)
            self.assertEqual({r[0] for r in db.execute('SELECT source FROM streams WHERE requested>0 AND automatic=1')},
                             {'orders', 'ratings', 'refunds'})
            self.assertFalse(db.execute('SELECT 1 FROM rating_jobs').fetchone())

    def test_failed_traffic_group_yields_to_trades_and_cools_down(self):
        self.client.post(self.path + '/sync').raise_for_status()
        self.metric_error = TimeoutError()
        with closing(trade_sync.database(self.agent)) as db:
            with db:  # Pre-existing analytics work, older than the transaction requests.
                db.execute("UPDATE streams SET requested=1 WHERE source LIKE 'metrics%'")
            for _ in range(6):
                asyncio.run(trade_sync.tick(self.agent, db))
            self.assertEqual(self.calls, ['read_orders', 'read_ratings', 'read_refunds', 'read_metrics'])
            sources = self.client.post(self.path + '/sync').json()['sources']
            for source in trade_sync.METRIC_DAYS:
                self.assertEqual(sources[source]['status'], 'unavailable')
                self.assertEqual(sources[source]['requested'], 0)
                self.assertGreaterEqual(sources[source]['retry_at'], self.now + 1800)
            for source in ('orders', 'ratings', 'refunds'):
                self.assertEqual(sources[source]['status'], 'ok')
            self.client.put(self.path + '/auto-sync', json={'auto_sync':True,'revision':0}).raise_for_status()
            trade_sync.schedule(db, self.now + 3600)
            self.assertFalse(db.execute("SELECT 1 FROM streams WHERE requested>0 AND source LIKE 'metrics%'").fetchone())

    def test_traffic_risk_control_still_pauses_worker(self):
        self.client.post(self.path + '/sync').raise_for_status()
        with closing(trade_sync.database(self.agent)) as db:
            for _ in range(3):
                asyncio.run(trade_sync.tick(self.agent, db))
        self.metric_error = RuntimeError()
        self.metric_error.code = 'risk_control'
        self.agent.authentication_failure_code = None
        self.agent.token_circuit_open = False
        self.agent.connection_ready = asyncio.Event()
        self.agent.connection_ready.set()
        with patch.object(trade_sync.asyncio, 'sleep', side_effect=[None, asyncio.CancelledError()]) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(trade_sync.run(self.agent))
            self.assertEqual([call.args[0] for call in sleep.await_args_list], [trade_sync.POLL_SECONDS, 1800])
        self.assertEqual(self.calls.count('read_metrics'), 1)

    def test_automatic_only_new_buyer_first_and_disabling_cancels(self):
        config={'auto_sync':True,'mode':'buyer_first','level':'positive','anonymous':False,'delay':0,'text':'测试','revision':0}
        self.assertEqual(self.client.put(self.path+'/settings',json=dict(config,auto_sync=False)).status_code,400)
        r=self.client.put(self.path+'/settings',json=config)
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.client.put(self.path+'/settings',json=config).status_code,409)
        with closing(trade_sync.database(self.agent)) as db:
            now=time.time()
            for source in ('orders','ratings'):
                trade_sync.save_page(db,source,page(dict(self.facts,buyer_rated=True),
                    dict(self.facts,order_id='2',completed_at=now),
                    dict(self.facts,order_id='3',completed_at=now,buyer_rated=True)),now)
            trade_sync.schedule(db,now+0.1)
            self.assertEqual([j[0] for j in db.execute('SELECT order_id FROM rating_jobs')],['3'])
            toggle = self.path + '/auto-sync'
            self.assertEqual(self.client.put(toggle, json={'revision':1,'auto_sync':False}).status_code, 409)
            self.assertEqual(self.client.put(toggle, json={'revision':1,'auto_sync':True}).json(), r.json())
            self.assertEqual(dict(db.execute("SELECT order_id,revision FROM rating_jobs WHERE status='pending'")), {'3':1})
        self.assertEqual(self.client.put(self.path+'/settings',json={**config,'mode':'off','revision':1}).status_code,200)
        with closing(trade_sync.database(self.agent)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM rating_jobs').fetchone()[0],0)

    def test_disabling_auto_sync_discards_late_page_without_requeuing(self):
        config = {'auto_sync':True,'mode':'off','level':'positive','text':'','delay':30,'revision':0}
        self.assertEqual(self.client.put(self.path+'/settings',json=config).status_code,200)
        with closing(trade_sync.database(self.agent)) as db:
            now=time.time()
            trade_sync.schedule(db,now)
            stamp=db.execute("SELECT requested FROM streams WHERE source='orders'").fetchone()[0]
            self.assertGreater(stamp,0)
            result=self.client.put(self.path+'/settings',json={**config,'revision':1,'auto_sync':False})
            self.assertEqual(result.status_code,200)
            trade_sync.save_page(db,'orders',page(self.facts,more=True),now,requested=stamp)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM trades').fetchone()[0],0)
            asyncio.run(trade_sync.tick(self.agent,db))
            self.assertEqual(self.calls,[])
        self.sync()
        self.assertIn('read_orders',self.calls)

    def test_automatic_rating_is_checked_and_submitted_once(self):
        config = {'auto_sync':True, 'mode':'completed','level':'positive','anonymous':True,'delay':0,'text':'测试','revision':0}
        self.assertEqual(self.client.put(self.path+'/settings',json=config).status_code,200)
        self.facts['completed_at'] = time.time()
        self.sync()
        with closing(trade_sync.database(self.agent)) as db:
            for _ in range(4):
                asyncio.run(trade_sync.tick(self.agent,db))
            self.assertEqual(db.execute('SELECT status FROM rating_jobs').fetchone()[0],'confirmed')
        self.assertEqual(self.calls.count('submit_rating'),1)
        self.assertEqual(self.client.get(self.path,params={'view':'ratings','state':'rated'}).json()['total'],1)

    def test_refund_rechecked_before_submit(self):
        self.sync()
        record = self.client.get(self.path).json()['items'][0]
        r=self.client.post(self.path+'/rating',json={'order_id':self.oid,'confirmed':True,'level':'positive','text':'test',
                                                   'observed_at':record['observed_at']})
        self.assertEqual(r.status_code,200,r.text)
        self.facts['refund']='active'
        with closing(trade_sync.database(self.agent)) as db:
            asyncio.run(trade_sync.tick(self.agent,db))
            self.assertEqual(db.execute('SELECT status FROM rating_jobs').fetchone()[0],'skipped')
            trade_sync.save_page(db,'refunds',page(self.facts),time.time())
        first = trade_api.refund_events(1, 'default')
        self.assertEqual(len(first), 1)
        with closing(trade_sync.database(self.agent)) as db:
            trade_sync.save_page(db, 'refunds', page(self.facts), time.time() + 500)
        self.assertEqual(first, trade_api.refund_events(1, 'default'))
        self.assertNotIn('submit_rating',self.calls)

    def test_active_rotation_keeps_only_three_private_archives(self):
        import logging
        from managed_logs import ShopLog
        stream = ShopLog(self.dir, maximum=64)
        self.addCleanup(stream.close)
        for i in range(8):
            stream.emit(logging.LogRecord('test',logging.INFO,'',0,str(i)+'x'*50,(),None))
        self.assertEqual(shop_storage.snapshot(self.dir)[0]['archive_count'], 3)
        self.assertTrue(shop_storage.log_tail(self.dir/'bot.log',1).startswith('7'))
        self.assertTrue(shop_storage.log_tail(self.dir/'bot.log.roll.1',1).startswith('6'))
        self.assertFalse((self.dir/'bot.log.roll.4').exists())

    def test_log_tail_and_scoped_cleanup(self):
        before = self.client.get('/api/bot/storage').json()['sizes']
        (self.dir/'accounts'/'second'/'bot.log').write_text('OTHER SHOP')
        self.assertEqual(before, self.client.get('/api/bot/storage').json()['sizes'])
        log = self.dir/'bot.log'
        log.write_bytes(b'x'*700000 + '\n第二行\r\n第三行'.encode())
        self.assertEqual(shop_storage.log_tail(log,3),'第二行\n第三行')
        archive = self.dir/'bot.log.1234567890123456789'
        archive.write_text('test')
        untouched = self.dir/'bot.log.other'
        untouched.write_text('other')
        data = self.client.get('/api/bot/storage').json()
        self.assertEqual(data['archive_count'],1)
        self.assertEqual(self.client.post('/api/bot/storage/clean-logs',json={'revision':data['revision']}).status_code,200)
        self.assertFalse(archive.exists())
        self.assertTrue(log.exists() and untouched.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)

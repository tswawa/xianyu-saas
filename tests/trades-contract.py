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
import sync_schedule  # noqa: E402
import trade_api  # noqa: E402
import trade_sync  # noqa: E402
import shop_sync  # noqa: E402
import records  # noqa: E402
import shop_storage  # noqa: E402
from account_storage import AccountStorage, AccountStorageError  # noqa: E402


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
        storage = self.storage = AccountStorage(self.base)
        self.ref = identity(1, '84567')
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
        self.oid = '70000000000000001'
        self.now = time.time()
        self.facts = {'order_id':self.oid, 'state':'completed', 'item_id':'801', 'buyer_id':'11',
                      'title':'合成商品', 'completed_at':self.now, 'created_at':self.now-90,
                      'seller_rating':'eligible', 'level_selectable':True, 'buyer_rated': False, 'refund':'none', 'amount':'0.10','quantity':2}
        self.outcome = trade_sync.seller_reader.RatingResult('confirmed')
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

    def interval(self, minutes, revision=0):
        return self.client.put(self.path + '/sync-interval', json={
            'interval_minutes': minutes, 'interval_revision': revision})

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

    def test_payment_hint_accelerates_only_orders_and_respects_cooldown(self):
        self.sync()
        self.calls.clear()
        with closing(trade_sync.database(self.agent)) as db:
            last = db.execute("SELECT MAX(last_success) FROM streams").fetchone()[0]
            self.agent._order_refresh_requested = last + 1
            with patch.object(time, 'time', return_value=last+3) as clock:
                asyncio.run(trade_sync.tick(self.agent, db))
                self.assertFalse(self.calls)
                self.facts['paid_at'] = last
                clock.return_value = last + 61
                asyncio.run(trade_sync.tick(self.agent, db))
                asyncio.run(trade_sync.tick(self.agent, db))
                self.assertEqual(self.calls,['read_orders'])
                self.assertEqual(db.execute('SELECT paid_at FROM trades').fetchone()[0],last)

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

    def test_rejected_manual_rating_is_separate_from_platform_state(self):
        self.sync()
        row = self.client.get(self.path).json()['items'][0]
        self.outcome = trade_sync.seller_reader.RatingResult('rejected', 'feedback_length')
        self.client.post(self.path+'/rating', json={'order_id':self.oid, 'observed_at':row['observed_at'],
            'level':'positive', 'text':'仅供离线验证', 'confirmed':True}).raise_for_status()
        with closing(trade_sync.database(self.agent)) as db:
            asyncio.run(trade_sync.tick(self.agent, db))
            trade_sync.schedule(db, time.time()+310)
        row = self.client.get(self.path).json()['items'][0]
        self.assertEqual((row['state'], row['seller_rating']), ('completed', 'eligible'))
        self.assertEqual((row['task_origin'], row['task_status']), ('manual', 'rejected'))
        self.assertEqual(row['task_reason'], 'feedback_length')
        self.assertTrue(row['task_updated_at'])
        self.assertNotIn('仅供离线验证', str(row))
        self.assertEqual(self.calls.count('submit_rating'), 1)

    def test_terminal_refusal_survives_stale_rate_button_without_retry(self):
        self.sync()
        row = self.client.get(self.path).json()['items'][0]
        payload = {'order_id':self.oid, 'observed_at':row['observed_at'], 'level':'positive',
                   'text':'仅测试', 'confirmed':True}
        self.client.post(self.path+'/rating', json=payload).raise_for_status()
        self.outcome = trade_sync.seller_reader.RatingResult('rejected', 'rating_expired')
        with closing(trade_sync.database(self.agent)) as db:
            asyncio.run(trade_sync.tick(self.agent, db))
            for name in ('orders', 'ratings'):
                trade_sync.save_page(db, name, page(dict(self.facts,order_permission='eligible')), time.time()+1)
        row = self.client.get(self.path).json()['items'][0]
        self.assertEqual((row['task_reason'],row['seller_rating']), ('rating_expired','ineligible'))
        payload['observed_at'] = row['observed_at']
        self.assertEqual(self.client.post(self.path+'/rating', json=payload).status_code, 409)
        self.assertEqual(self.calls.count('submit_rating'), 1)
        with closing(trade_sync.database(self.agent)) as db:
            trade_sync.save_page(db,'ratings',page(dict(self.facts,seller_rating='rated')), time.time()+2)
        row = self.client.get(self.path).json()['items'][0]
        self.assertEqual((row['task_status'],row['seller_rating']), ('confirmed','rated'))

    def test_refusal_overrides_order_button_until_fresh_rating_permission(self):
        self.sync()
        row = self.client.get(self.path).json()['items'][0]
        payload = {'order_id':self.oid, 'observed_at':row['observed_at'], 'level':'positive',
                   'text':'仅测试', 'confirmed':True}
        self.client.post(self.path+'/rating', json=payload).raise_for_status()
        self.outcome = trade_sync.seller_reader.RatingResult('rejected', 'rating_not_allowed')
        query = {'view':'ratings','state':'eligible'}
        with closing(trade_sync.database(self.agent)) as db:
            asyncio.run(trade_sync.tick(self.agent, db))
            self.assertEqual(db.execute('SELECT seller_rating FROM trades').fetchone()[0], 'ineligible')
            first = time.time()+1
            # Simulate a deployed older worker with a fresh generic order button.
            with db:
                db.execute("UPDATE trades SET seller_rating='eligible',order_permission='eligible',ratings_at=?,orders_at=?,rating_permission=NULL", (first, first))
            self.assertEqual(self.client.get(self.path,params=query).json()['total'],0)
            self.assertEqual(self.client.get(self.path,params=dict(query,state='ineligible')).json()['total'],1)
            self.assertEqual(self.client.get(self.path).json()['items'][0]['seller_rating'],'ineligible')
            self.assertEqual(self.client.post(self.path+'/rating',json=payload).status_code,409)
            # Missing permission on the ratings list must keep this specific order blocked.
            trade_sync.save_page(db,'orders',page(dict(self.facts,order_permission='eligible')), first+1)
            trade_sync.save_page(db,'ratings',page(dict(self.facts,permission_missing=True,seller_rating='unknown')), first+2)
            self.assertEqual(db.execute('SELECT seller_rating FROM trades').fetchone()[0], 'ineligible')
            self.assertEqual(self.client.get(self.path,params=query).json()['total'],0)
            trade_sync.save_page(db,'ratings',page(self.facts), first+3)
            self.assertEqual(self.client.get(self.path,params=query).json()['total'],1)
            trade_sync.schedule(db, first+4)
            self.assertEqual(db.execute('SELECT status FROM rating_jobs').fetchone()[0],'rejected')
        self.assertEqual(self.calls.count('submit_rating'),1)

    def test_no_silent_grade_change_or_oversize_feedback(self):
        self.sync()
        row = self.client.get(self.path).json()['items'][0]
        payload = {'order_id':self.oid, 'observed_at':row['observed_at'], 'level':'positive', 'confirmed':True}
        self.assertEqual(self.client.post(self.path+'/rating', json=dict(payload,text='😀'*101)).status_code, 422)
        self.client.post(self.path+'/rating', json=dict(payload,text='仅测试')).raise_for_status()
        self.facts['level_selectable'] = False
        with closing(trade_sync.database(self.agent)) as db:
            asyncio.run(trade_sync.tick(self.agent, db))
        row = self.client.get(self.path).json()['items'][0]
        self.assertEqual((row['task_status'],row['task_reason']), ('skipped','level_unavailable'))
        self.assertNotIn('submit_rating', self.calls)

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

    def test_one_interval_per_shop_separate_from_rating_revision(self):
        path = self.path + '/sync-interval'
        defaults = self.client.get(self.path).json()['settings']
        self.assertEqual((defaults['auto_sync'], defaults['mode'], defaults['interval_minutes']), (True, 'off', 5))
        with patch.object(self.ctx, '_require_permission', side_effect=HTTPException(403)) as permission:
            self.assertEqual(self.interval(5).status_code, 403)
            permission.assert_called_once_with({'id': 1}, 'shop.configure')
        for invalid in (True, None, '5', 4, 5.0, 5.5, 1441):
            self.assertEqual(self.interval(invalid).status_code, 422)
        for invalid in ({}, {'interval_revision': '0'}, {'interval_revision': 0, 'mode': 'completed'},
                        {'interval_revision': 0, 'auto_sync': False}):
            self.assertEqual(self.client.put(path, json={'interval_minutes': 5, **invalid}).status_code, 422)
        self.assertIsNone(trade_sync.database(self.agent))
        self.assertEqual(self.interval(5).json(), {'interval_minutes': 5, 'interval_revision': 0})
        saved = self.interval(15).json()
        self.assertEqual(saved, {'interval_minutes': 15, 'interval_revision': 1})
        self.assertEqual(self.interval(15, 1).json(), saved)
        self.assertEqual(self.interval(60).status_code, 409)
        config = {**defaults, 'text':'本店的草稿', 'level':'neutral', 'anonymous':True, 'delay':123, 'auto_sync':False}
        prefs = self.client.put(self.path+'/settings', json=config).json()
        self.assertEqual(prefs, dict(config, **saved, revision=1, auto_sync=True, id=1))
        self.assertEqual(self.interval(1440, 1).json(), {'interval_minutes': 1440, 'interval_revision': 2})
        for view in ('orders', 'ratings', 'refunds'):
            self.assertEqual(self.client.get(self.path, params={'view':view}).json()['settings'],
                             dict(prefs, interval_minutes=1440, interval_revision=2))
        self.assertEqual(self.client.get(self.path, headers={'X-Shop-Account':'second'}).json()['settings'], defaults)
        self.assertEqual(sync_schedule.interval_minutes(self.storage, 1, 'default', self.ref), 1440)
        for args in ((2, 'default', self.ref), (1, 'second', self.ref), (1, 'default', '../bad')):
            self.assertEqual(sync_schedule.interval_minutes(self.storage, *args), 5)
        self.assertFalse((self.base/'2').exists())
        self.assertEqual(self.calls, [])

    def test_only_untouched_legacy_default_migrates(self):
        self.assertTrue(sync_schedule.ensure_trade_store(1, 'default', self.ref))
        with closing(trade_sync.database(self.agent)) as db:
            with db:
                db.execute('UPDATE sync_schedule SET interval_minutes=15,revision=0')
            def stored():
                return tuple(db.execute('SELECT interval_minutes,revision FROM sync_schedule').fetchone())
            self.assertEqual(trade_sync.interval_seconds(db), 300)
            self.assertEqual(self.client.get(self.path).json()['settings']['interval_minutes'], 5)
            self.assertEqual(stored(), (15, 0))  # a read does not migrate the file
            self.assertTrue(sync_schedule.ensure_trade_store(1, 'default', self.ref))
            self.assertEqual(stored(), (5, 0))
            self.interval(15).raise_for_status()
            self.assertTrue(sync_schedule.ensure_trade_store(1, 'default', self.ref))
            self.assertEqual(stored(), (15, 1))
            self.assertEqual(trade_sync.interval_seconds(db), 900)
            self.assertEqual(sync_schedule.interval_minutes(self.storage, 1, 'default', self.ref), 15)
            self.assertEqual(tuple(db.execute('SELECT auto_sync,mode FROM preferences').fetchone()), (0, 'off'))
            self.assertFalse(db.execute('SELECT 1 FROM rating_jobs').fetchone())

    def test_verified_bootstrap_no_browser_and_periodic_read_only(self):
        self.assertFalse(sync_schedule.ensure_trade_store(1, 'default', identity(1, '789123')))
        self.assertFalse(sync_schedule.ensure_trade_store(2, 'default', self.ref))
        self.assertIsNone(trade_sync.database(self.agent))
        self.assertTrue(sync_schedule.ensure_trade_store(1, 'default', self.ref))
        with closing(trade_sync.database(self.agent)) as db:
            version = db.execute('PRAGMA data_version').fetchone()[0]
            self.assertTrue(sync_schedule.ensure_trade_store(1, 'default', self.ref))
            self.assertEqual(db.execute('PRAGMA data_version').fetchone()[0], version)
            for _ in range(7):
                asyncio.run(trade_sync.tick(self.agent, db))
            self.assertEqual(self.calls, ['read_orders','read_ratings','read_refunds'] + ['read_metrics']*3)
            last = db.execute('SELECT MAX(last_success) FROM streams').fetchone()[0]
            count = db.total_changes
            # An idle tick must not contend for the writer lock, even for a zero-row UPDATE.
            with closing(trade_sync.database(self.agent)) as writer, writer:
                writer.execute('BEGIN IMMEDIATE')
                trade_sync.schedule(db, last + 290)
            self.assertEqual(db.total_changes, count)
            trade_sync.schedule(db, last + 300)
            self.assertEqual({r[0] for r in db.execute('SELECT source FROM streams WHERE requested>0 AND automatic=1')},
                             {'orders', 'ratings', 'refunds', *trade_sync.METRIC_DAYS})
            self.assertFalse(db.execute('SELECT 1 FROM rating_jobs').fetchone())
            self.interval(1440).raise_for_status()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM streams WHERE requested>0').fetchone()[0], 6)
            with db:
                db.execute('UPDATE streams SET requested=0,last_success=?', (last,))
            trade_sync.schedule(db, last + 86399)
            self.assertFalse(db.execute('SELECT 1 FROM streams WHERE requested>0').fetchone())
            self.interval(5, 1).raise_for_status()
            trade_sync.schedule(db, last + 300)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM streams WHERE requested>0').fetchone()[0], 6)

    def test_unsafe_store_and_rebinding_fail_closed(self):
        self.interval(60).raise_for_status()
        path = self.dir/f'trades-{self.ref}.db'
        if os.name != 'nt':
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        alias = self.dir/'unsafe.db'
        for file in (path, self.dir/(path.name+'-journal')):
            if file != path:
                file.touch()
            os.link(file, alias)
            with self.assertRaises(AccountStorageError):
                sync_schedule.ensure_trade_store(1, 'default', self.ref)
            with self.assertRaises(OSError):
                trade_sync.database(self.agent)
            self.assertEqual(sync_schedule.interval_minutes(self.storage, 1, 'default', self.ref), 5)
            self.assertEqual(self.interval(10, 1).status_code, 503)
            alias.unlink()
            if file != path:
                file.unlink()
        self.storage.write_text(1, 'default', 'cookies.txt', 'unb=987; _m_h5_tk=other_value')
        self.assertFalse(sync_schedule.ensure_trade_store(1, 'default', self.ref))
        self.assertEqual(self.interval(10, 1).status_code, 409)
        self.assertEqual(self.client.get(self.path).json()['settings']['interval_minutes'], 5)

    def test_legacy_store_disabled_ratings_never_reactivated(self):
        self.sync()
        with closing(trade_sync.database(self.agent)) as db:
            with db:
                db.execute('DROP TABLE sync_schedule')
                db.execute("UPDATE preferences SET mode='completed',auto_sync=0,text='草稿',enabled_at=?,revision=4", (self.now-1,))
                db.execute("INSERT INTO rating_jobs VALUES (?,'auto','pending','','草稿','positive',0,4,?,?,?)",
                           (self.oid, self.now, self.now, self.now))
            self.assertEqual(sync_schedule.interval_minutes(self.storage, 1, 'default', self.ref), 5)
            self.assertEqual(trade_sync.interval_seconds(db), 300)
            self.assertEqual(self.client.get(self.path).json()['settings']['mode'], 'off')
            self.assertTrue(sync_schedule.ensure_trade_store(1, 'default', self.ref))
            self.interval(10).raise_for_status()
            self.client.put(self.path+'/auto-sync', json={'auto_sync':True,'revision':4}).raise_for_status()
            self.assertEqual(tuple(db.execute('SELECT auto_sync,text,revision FROM preferences').fetchone()), (0,'草稿',4))
            asyncio.run(trade_sync.tick(self.agent, db))
            self.assertEqual(db.execute('SELECT status FROM rating_jobs').fetchone()[0], 'skipped')
            trade_sync.schedule(db, self.now+610)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM streams WHERE requested>0').fetchone()[0], 6)
            self.assertNotIn('submit_rating', self.calls)

    def test_paid_timestamp_additive_upgrade_does_not_backfill_old_sales(self):
        path = self.dir / f'trades-{self.ref}.db'
        import sqlite3
        with closing(sqlite3.connect(path)) as db:
            db.executescript(sync_schedule.SCHEMA.replace('paid_at REAL, ', '').replace(
                'CREATE INDEX IF NOT EXISTS trade_paid ON trades(paid_at);', ''))
            with db:
                db.execute("INSERT INTO trades(order_id,observed_at,state) VALUES('709',?,'completed')", (self.now,))
        self.assertTrue(sync_schedule.ensure_trade_store(1, 'default', self.ref))
        with closing(trade_sync.database(self.agent)) as db:
            self.assertEqual(tuple(db.execute('SELECT order_id, state, paid_at FROM trades').fetchone()),
                             ('709', 'completed', None))
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)

    def test_failed_page_resumes_after_backoff_not_next_daily_cycle(self):
        self.interval(1440).raise_for_status()
        self.sync()
        with closing(trade_sync.database(self.agent)) as db, patch.object(time, 'time', return_value=self.now+100) as clock:
            trade_sync.save_page(db, 'orders', page(self.facts, more=True), time.time())
            clock.return_value += trade_sync.POLL_SECONDS
            with patch.object(self.agent, '_call_xianyu_api', side_effect=[TimeoutError(), page()]) as read:
                with self.assertRaises(TimeoutError):
                    asyncio.run(trade_sync.tick(self.agent, db))
                clock.return_value += 179
                asyncio.run(trade_sync.tick(self.agent, db))
                self.assertEqual(read.await_count, 1)
                clock.return_value += 1
                asyncio.run(trade_sync.tick(self.agent, db))
                self.assertEqual([call.args[2] for call in read.await_args_list], [2, 2])
            trade_sync.schedule(db, time.time()+300)
            self.assertEqual(tuple(db.execute("SELECT page,requested,status FROM streams WHERE source='orders'").fetchone()),
                             (1, 0, 'ok'))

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
            trade_sync.schedule(db, self.now + 910)
            self.assertFalse(db.execute("SELECT 1 FROM streams WHERE requested>0 AND source LIKE 'metrics%'").fetchone())
            self.assertEqual(db.execute('SELECT COUNT(*) FROM streams WHERE requested>0').fetchone()[0], 3)
            trade_sync.schedule(db, self.now + 1810)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM streams WHERE requested>0').fetchone()[0], 6)

    def test_auto_metrics_unavailable_is_grouped_without_blocking_trades(self):
        self.interval(1440).raise_for_status()
        self.metric_error = NotImplementedError()
        with closing(trade_sync.database(self.agent)) as db:
            for _ in range(6):
                asyncio.run(trade_sync.tick(self.agent, db))
            self.assertEqual(self.calls, ['read_orders', 'read_ratings', 'read_refunds', 'read_metrics'])
            self.assertGreaterEqual(db.execute("SELECT MIN(retry_at) FROM streams WHERE source LIKE 'metrics%'").fetchone()[0],
                                    self.now + 86400)
            trade_sync.schedule(db, self.now + 90000)
            self.assertEqual({r[0] for r in db.execute('SELECT source FROM streams WHERE requested>0')},
                             {'orders', 'ratings', 'refunds'})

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
        config={'mode':'buyer_first','level':'positive','anonymous':False,'delay':0,'text':'测试','revision':0}
        self.assertEqual(self.client.put(self.path+'/settings',json=config).status_code,400)
        self.assertEqual(self.client.put(self.path+'/settings',json=dict(config,confirmed=1)).status_code,422)
        config['confirmed'] = True
        self.assertEqual(self.client.put(self.path+'/settings',json=dict(config,auto_sync=False)).status_code,400)
        with patch.object(self.ctx, '_require_permission', side_effect=HTTPException(403)):
            self.assertEqual(self.client.put(self.path+'/settings', json=config).status_code, 403)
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
            self.interval(1440).raise_for_status()
            self.assertEqual(dict(db.execute("SELECT order_id,revision FROM rating_jobs WHERE status='pending'")), {'3':1})
        self.assertEqual(self.client.put(self.path+'/settings',json={**config,'mode':'off','revision':1}).status_code,200)
        with closing(trade_sync.database(self.agent)) as db:
            self.assertEqual(dict(db.execute('SELECT order_id,status FROM rating_jobs')), {'3':'skipped'})
            self.assertEqual(trade_sync.interval_seconds(db), 86400)

    def test_legacy_controls_cannot_cancel_or_discard_live_page(self):
        config = {'auto_sync':True,'mode':'off','level':'positive','text':'','delay':30,'revision':0}
        self.assertEqual(self.client.put(self.path+'/settings',json=config).status_code,200)
        with closing(trade_sync.database(self.agent)) as db:
            now=time.time()
            trade_sync.schedule(db,now)
            stamp=db.execute("SELECT requested FROM streams WHERE source='orders'").fetchone()[0]
            self.assertGreater(stamp,0)
            result=self.client.put(self.path+'/settings',json={**config,'revision':1,'auto_sync':False})
            self.assertTrue(result.json()['auto_sync'])
            self.assertEqual(self.client.put(self.path+'/auto-sync', json={'revision':2,'auto_sync':False}).status_code,409)
            trade_sync.save_page(db,'orders',page(self.facts,more=True),now,requested=stamp)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM trades').fetchone()[0],1)
            self.assertEqual(db.execute("SELECT page FROM streams WHERE source='orders'").fetchone()[0],2)
            asyncio.run(trade_sync.tick(self.agent,db))
            self.assertEqual(self.calls,['read_ratings'])

    def test_long_interval_does_not_extend_rating_freshness_or_replay_expired_jobs(self):
        self.interval(1440).raise_for_status()
        self.sync()
        data = self.client.get(self.path).json()['items'][0]
        request = {'order_id':self.oid,'observed_at':data['observed_at'],'level':'positive','text':'确认','confirmed':True}
        with patch.object(time, 'time', return_value=self.now+1900):
            self.assertEqual(self.client.post(self.path+'/rating',json=request).status_code,409)
        self.client.post(self.path+'/rating', json=request).raise_for_status()
        with closing(trade_sync.database(self.agent)) as db, patch.object(time, 'time', return_value=self.now+1900):
            asyncio.run(trade_sync.tick(self.agent,db))
            self.assertEqual(db.execute('SELECT status FROM rating_jobs').fetchone()[0],'skipped')
        self.assertNotIn('submit_rating', self.calls)

    def test_automatic_rating_is_checked_and_submitted_once(self):
        config = {'confirmed':True, 'mode':'completed','level':'positive','anonymous':True,'delay':0,'text':'测试','revision':0}
        self.assertEqual(self.client.put(self.path+'/settings',json=config).status_code,200)
        self.facts['completed_at'] = time.time()
        self.sync()
        with closing(trade_sync.database(self.agent)) as db:
            for _ in range(4):
                asyncio.run(trade_sync.tick(self.agent,db))
            self.assertEqual(db.execute('SELECT status FROM rating_jobs').fetchone()[0],'confirmed')
            trade_sync.save_page(db, 'ratings', page(self.facts), time.time())
            self.interval(5).raise_for_status()
            asyncio.run(trade_sync.tick(self.agent,db))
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

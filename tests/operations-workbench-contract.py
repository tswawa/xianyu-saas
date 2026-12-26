"""Real OperationsService dispatch using only synthetic, shop-scoped data."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from operations_tools import OperationsToolError, WORKBENCH, request_domains  # noqa: E402
import notifications  # noqa: E402
import product_actions  # noqa: E402
import records  # noqa: E402
import shop_sync  # noqa: E402
import trade_api  # noqa: E402

helpers = runpy.run_path(str(ROOT / 'tests' / 'operations-contract.py'))
Fixture, assistant, call = (helpers[name] for name in ('Fixture', 'assistant', 'call'))


class WorkbenchTools(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='shop-assistant-')
        self.addCleanup(tmp.cleanup)
        f = self.f = Fixture(tmp.name)
        self.addCleanup(f.db.con.close)
        for mod in (records, shop_sync):
            self.enterContext(patch.object(mod, 'TENANTS_ROOT', str(f.ai.storage.root)))
        self.enterContext(patch.dict(os.environ, SAAS_TENANTS_DIR=str(f.ai.storage.root)))
        notifications._init(f.db)
        product_actions._init(f.db)
        self.ref = shop_sync.account_ref({'unb':'345678'})
        with f.db._lock, f.db.con:
            f.db.con.execute('UPDATE shop_accounts SET account_ref=? WHERE id=11', (self.ref,))
        f.write('shop_snapshot.json', {**f.products, 'nickname':'fixture', 'account_ref':self.ref})
        (f.directory / 'cookies.txt').write_text('unb=345678; _m_h5_tk=fixture_1', encoding='ascii')
        self.run_info = dict(id='workbench', user_id=1, shop_account_id=11, account_key='shop-one', generation=0,
                             account_ref=self.ref, message='查询本店', allowed_domains=[])
        self.index = 0

    def invoke(self, name, **args):
        self.index += 1
        res = self.f.service.tools.execute(self.run_info, f'fixture-{self.index}', name, args, lambda: True)
        self.assertIs(res['changed'], False)
        return res['data']

    def test_reads_and_model_receipts(self):
        f = self.f
        self.assertFalse(self.invoke('business_summary')['available'])
        self.assertFalse(self.invoke('orders_list')['available'])
        self.assertFalse(list(f.directory.glob('trades-*.db')))
        with trade_api._database(1, 'shop-one', write=True, expected=self.ref) as db:
            db.execute('UPDATE preferences SET auto_sync=1,text=?', ('PRIVATE_REVIEW',))
            db.execute("UPDATE streams SET status='ok',last_success=?,seen=1", (f.now,))
            db.execute('''INSERT INTO trades(order_id,item_id,title,buyer_id,amount,quantity,state,seller_rating,
                refund,completed_at,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                ('7000000000001234', '101', '测试商品', 'PRIVATE_BUYER', '3.00', 2, 'completed', 'eligible', 'active', f.now-1, f.now))
        with f.db.con:
            f.db.con.execute('INSERT INTO notification_settings VALUES(1,11,1,1,?,?,?)',
                (json.dumps({'channels':['qq','smtp'],'events':['refund','order_paid'],'smtp_ref':self.ref}),
                 '{"qq":"PRIVATE_KEY","smtp":"PRIVATE_EMAIL"}', '{}'))
            for account, kind in [(11, 'refund'), (12, 'offline')]:
                f.db.con.execute('''INSERT INTO notification_events(user_id,account_id,kind,message,created_at,browser,results)
                    VALUES(1,?,?,?, ?,0,?)''', (account,kind,'PRIVATE_MESSAGE',f.now,'{"qq":"failed"}'))
                f.db.con.execute('''INSERT INTO product_actions(token,user_id,account_id,generation,account_ref,revision,item_id,
                    action,before_value,target,mode,state,created_at,confirmed_at) VALUES(?,1,?,0,?,'r','101','up','已下架','在售','web','rejected',?,?)''',
                    ('PRIVATE_TOKEN'+str(account),account,self.ref,f.now,f.now))
        (f.directory / 'bot.log').write_text('PRIVATE_LOG', encoding='ascii')
        before = f.files()
        requests = {'orders_list':{'state':'completed'}, 'ratings_list':{'state':'eligible'},
                    'refunds_list':{'state':'active'}, 'trade_settings_get':{}, 'business_summary':{'days':7},
                    'product_actions_list':{}, 'notification_status':{}, 'storage_usage':{}, 'inbox_summary':{}, 'delivery_audit':{}}
        self.assertEqual(set(requests), set(WORKBENCH))
        f.script = [assistant('', [call(f'query-{i}', name, **args) for i,(name,args) in enumerate(requests.items())]),
                    assistant('当前已同步的订单中有一笔待评价。')]
        result = f.execute('只查询本店的经营情况、配置和待办')
        self.assertEqual((result['status'],result['changed_count']), ('succeeded',0), result)
        messages, catalog = f.calls[-1]
        self.assertTrue(set(WORKBENCH).issubset({tool['name'] for tool in catalog}))
        responses = {m['name']:m['content']['data'] for m in messages if m['role']=='tool'}
        self.assertEqual(responses['business_summary']['revenue'], '3.00')
        for name in ('orders_list','ratings_list','refunds_list'):
            self.assertEqual(responses[name]['total'], 1)
            self.assertEqual(responses[name]['items'][0]['order_suffix'], '1234')
        self.assertTrue(responses['trade_settings_get']['auto_sync'])
        self.assertEqual(responses['trade_settings_get']['mode'], 'off')
        self.assertEqual(len(responses['notification_status']['recent']), 1)
        self.assertTrue(responses['notification_status']['channels']['qq'])
        self.assertTrue(responses['notification_status']['channels']['smtp'])
        self.assertIn('order_paid',responses['notification_status']['events'])
        self.assertEqual(len(responses['product_actions_list']['recent']), 1)
        self.assertEqual(responses['delivery_audit']['counts'], {'enabled':2})
        self.assertEqual(responses['storage_usage']['sizes']['logs'], len('PRIVATE_LOG'))
        self.assertEqual(responses['inbox_summary']['messages'], 0)
        self.assertNotRegex(json.dumps(responses), 'PRIVATE_|7000000000001234|NEVER_|fixture_1|PAN_SECRET|原始资料')
        self.assertEqual(f.files(), before)

    def test_no_cross_shop_or_unrequested_mutations(self):
        for name in WORKBENCH:
            with self.assertRaises(OperationsToolError):
                self.invoke(name, user_id=2)
        for name,args in [('orders_list',{'state':'active'}), ('ratings_list',{'query':'X'*129}),
                          ('business_summary',{'days':10}), ('storage_usage',{'clean':True}),
                          ('notification_status',{'send':True}), ('trade_settings_get',{'auto_sync':True})]:
            with self.assertRaises(OperationsToolError):
                self.invoke(name,**args)
        with patch('operations_tools.access.has_permission',side_effect=lambda _u,perm,**kw:perm!='records.read'):
            with self.assertRaises(OperationsToolError):
                self.invoke('ratings_list')
        with self.f.db.con:
            self.f.db.con.execute('UPDATE shop_accounts SET generation=generation+1 WHERE id=11')
        for name in WORKBENCH:
            with self.assertRaises(OperationsToolError) as err:
                self.invoke(name)
            self.assertEqual(err.exception.code, 'scope_invalid')

    def test_independent_rule_cannot_be_overwritten(self):
        f = self.f
        f.write('products_config.json', {**f.deliveries, 'advanced_delivery': {'101':{'enabled':False, 'match':'all',
            'rules':[{'sku':'','delivery':'image','url':'https://example.test/PRIVATE_IMAGE'}]}}})
        before = f.files()
        self.run_info['message'] = '给商品101配置文字发货，内容：测试'
        self.run_info['allowed_domains'] = request_domains(self.run_info['message'])
        self.assertEqual(self.invoke('delivery_audit')['counts'], {'enabled':1,'paused':1})
        target = self.invoke('products_search',query='101')['products'][0]['target_ref']
        data = self.invoke('delivery_get',target_ref=target)
        self.assertFalse(data['editable'])
        self.assertNotIn('PRIVATE_IMAGE',str(data))
        with self.assertRaises(OperationsToolError):
            self.invoke('delivery_configure',target_ref=target,delivery='material',enabled=True,material='测试',expected_revision='0'*64)
        self.assertEqual(f.files(), before)


if __name__ == '__main__':
    unittest.main()

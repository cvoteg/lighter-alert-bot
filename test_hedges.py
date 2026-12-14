import sqlite3
import time
import unittest
from decimal import Decimal as D
from unittest.mock import AsyncMock

from bot import Bot
from core import Store, parse_position
from hedges import PositionGroups, parse_message

MESSAGE='$AAPL CORE шорт x20 вход 340 стоп -40% тейк +40%; RH лонг x10 вход 340.1 стоп -30% тейк +50%'


class HedgeTests(unittest.TestCase):
    def setUp(self):
        self.store=Store(':memory:')
        self.monitor=PositionGroups(self.store)
        self.legs=[(v,p,25 if v=='CORE' else 10) for v,p in parse_message(MESSAGE)]
        self.ids=self.monitor.add(123,44,self.legs)

    def tearDown(self):
        self.store.db.close()

    def test_parser_keeps_independent_settings(self):
        self.assertEqual(self.legs[0][1].side,'short')
        self.assertEqual(self.legs[1][1].entry,D('340.1'))
        self.assertEqual(self.legs[1][1].sl,D(-30))
        self.assertEqual(self.legs[0][1].sl,D(-40))
        self.assertEqual(parse_message('$AAPL RH шорт x10 вход 100 стоп 104 тейк 96')[0][0],'RH')

    def test_rejects_duplicate_venues_or_same_side(self):
        for value in (MESSAGE.replace('RH лонг','RH шорт'),MESSAGE.replace('RH лонг','CORE лонг')):
            with self.assertRaises(ValueError):
                parse_message(value)

    def test_single_legacy_position_defaults_to_core(self):
        self.assertEqual(parse_message('$BTC long x10 вход 100 тейк 40% стоп -40%')[0][0],'CORE')

    def test_pair_is_idempotent(self):
        self.assertEqual(self.monitor.add(123,44,self.legs),self.ids)
        self.assertEqual(len(self.store.rows()),2)
        self.assertEqual(len(self.monitor.rows()),1)

    def test_other_venue_price_cannot_fire_alert(self):
        self.store.evaluate({25:340,10:300},'CORE')
        self.assertFalse(self.store.pending())
        self.store.evaluate({10:330},'RH')
        self.assertTrue(self.store.pending())
        self.assertTrue(all('RH AAPL' in r['body'] for r in self.store.pending()))

    def test_delete_group_cancels_both_legs_and_queue(self):
        self.store.evaluate({10:330},'RH')
        self.assertFalse(self.monitor.remove(999,1))
        self.assertTrue(self.monitor.remove(123,1))
        self.assertFalse(self.store.pending())
        self.assertFalse(self.store.rows())


class HedgeCommands(unittest.IsolatedAsyncioTestCase):
    async def test_one_message_adds_two_legs_and_no_partial_add_on_error(self):
        b=Bot(None,'fake',123,':memory:')
        b.send=AsyncMock()
        b.markets=[{'symbol':'AAPL','market_id':25}]
        b.other_markets={'RH':[{'symbol':'AAPL','market_id':10}]}
        b.prices={25:D(340)}
        b.other_prices={'RH':{10:D('340.1')}}
        b.last_ok=time.monotonic()
        b.other_ok={'RH':time.monotonic()}
        update={'update_id':123,'message':{'chat':{'id':123,'type':'private'},'from':{'id':123},'text':MESSAGE}}
        await b.command(update)
        self.assertEqual(len(b.store.rows()),2)
        self.assertIn('RH',b.send.call_args.args[1])
        b.other_markets={'RH':[]}
        update['update_id']=124
        with self.assertRaises(ValueError):
            await b.command(update)
        self.assertEqual(len(b.store.rows()),2)
        b.store.db.close()

    async def test_push_is_not_silent(self):
        b=Bot(None,'fake',123,':memory:')
        b.tg=AsyncMock()
        await b.send(123,'alert')
        self.assertIs(b.tg.call_args.kwargs['disable_notification'],False)
        b.store.db.close()


class RepeatedPriceAlerts(unittest.TestCase):
    def setUp(self):
        self.store=Store(':memory:')
        self.ident=self.store.add(123,1,1,parse_position('$BTC long x10 вход 100 тейк +40% стоп -40%'))

    def tearDown(self):
        self.store.db.close()

    def test_three_due_times_then_no_rearm(self):
        self.store.evaluate({1:'97'},now=100)
        for now in (100,110,120):
            rows=self.store.pending(now)
            self.assertEqual(len(rows),1)
            self.store.delivered(rows[0]['id'],now)
            self.assertFalse(self.store.pending(now+9))
        self.store.evaluate({1:'97'},now=200)
        self.assertFalse(self.store.pending(200))

    def test_escalation_cancels_less_urgent_campaign(self):
        self.store.evaluate({1:'97'},now=100)
        first=self.store.pending(100)[0]
        self.store.delivered(first['id'],100)
        self.store.evaluate({1:'96.5'},now=105)
        rows=self.store.pending(110)
        self.assertEqual([r['event'] for r in rows],['sl_5'])
        self.assertIsNone(self.store.ready(first['id'],110))
        self.assertEqual(rows[0]['repeat_total'],3)

    def test_retreat_cancels_and_does_not_rearm(self):
        self.store.evaluate({1:'96.5'},now=100)
        self.store.evaluate({1:'99'},now=101)
        self.assertFalse(self.store.pending(110))
        self.assertIsNone(self.store.claim_alarm(110))
        self.store.evaluate({1:'96.5'},now=120)
        self.assertFalse(self.store.pending(120))

    def test_ack_is_owner_scoped_and_keeps_next_threshold(self):
        self.store.evaluate({1:'97'},now=100)
        self.assertFalse(self.store.acknowledge(999,self.ident))
        self.assertTrue(self.store.acknowledge(123,self.ident))
        self.assertFalse(self.store.pending(120))
        self.store.evaluate({1:'96.5'},now=121)
        self.assertEqual(self.store.pending(121)[0]['event'],'sl_5')

    def test_one_alarm_claim_and_cooldown(self):
        self.store.evaluate({1:'96.5'},now=100)
        self.assertIsNotNone(self.store.claim_alarm(100))
        self.assertIsNone(self.store.claim_alarm(101))
        self.store.evaluate({1:'96'},now=110)
        self.assertIsNone(self.store.claim_alarm(110))
        self.assertEqual(self.store.pending(110)[0]['event'],'sl_hit')


if __name__=='__main__':
    unittest.main()

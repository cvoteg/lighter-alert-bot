import sqlite3
import time
import unittest
from decimal import Decimal as D
from unittest.mock import AsyncMock

from bot import Bot
from core import Store, parse_position
from hedges import HedgeMonitor, parse_message, funding_direction

MESSAGE='$AAPL CORE шорт x20 вход 340 стоп -40% тейк +40%; RH лонг x10 вход 340.1 стоп -30% тейк +50%'


class HedgeTests(unittest.TestCase):
    def setUp(self):
        self.store=Store(':memory:')
        self.monitor=HedgeMonitor(self.store)
        self.legs=[(v,p,25 if v=='CORE' else 10) for v,p in parse_message(MESSAGE)]
        self.ids=self.monitor.add(123,44,self.legs)

    def tearDown(self):
        self.store.db.close()

    def stats(self,c='0.001',r='0.002',now=3600):
        return {'CORE':{25:{'current_funding_rate':c,'received_at':now,'funding_timestamp':3500000,'funding_rate':c}},
                'RH':{10:{'current_funding_rate':r,'received_at':now,'funding_timestamp':3500000,'funding_rate':r}}}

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

    def test_both_positive_rates_and_negative_rates(self):
        self.assertEqual(funding_direction('0.001','0.002'),'rh_short')
        self.assertEqual(funding_direction('-0.001','-0.002'),'core_short')
        self.assertEqual(funding_direction('0','0'),'neutral')

    def test_no_repeat_on_same_direction_and_debounce_reversal(self):
        self.monitor.evaluate(self.stats(),now=3600)
        self.assertEqual(len(self.store.pending()),1)
        self.monitor.evaluate(self.stats(),now=3601)
        self.assertEqual(len(self.store.pending()),1)
        self.monitor.evaluate(self.stats('0.003','0.002',3602),now=3602)
        self.assertEqual(len(self.store.pending()),1)
        self.monitor.evaluate(self.stats('0.003','0.002',3613),now=3613)
        self.assertEqual(len(self.store.pending()),2)
        self.assertIn('CORE SHORT / RH LONG',self.store.pending()[-1]['body'])

    def test_stale_feed_never_generates_signal(self):
        self.monitor.evaluate(self.stats(now=3600),now=3640)
        self.assertFalse(self.store.pending())

    def test_disconnection_cannot_mature_flip(self):
        self.monitor.evaluate(self.stats(),now=3600)
        self.monitor.evaluate(self.stats('0.003','0.002',3602),now=3602)
        self.monitor.evaluate({},now=3615)
        self.monitor.evaluate(self.stats('0.003','0.002',3620),now=3620)
        self.assertEqual(len(self.store.pending()),1)

    def test_reminder_only_once_each_hour(self):
        self.monitor.evaluate(self.stats(now=6900),now=6900)
        self.monitor.evaluate(self.stats(now=6910),now=6910)
        self.assertEqual(sum('remind:' in r['event'] for r in self.store.pending()),1)

    def test_settled_waits_for_matching_timestamps(self):
        self.monitor.evaluate(self.stats(),now=3600)
        s=self.stats(now=7200)
        s['CORE'][25]['funding_timestamp']=7100000
        self.monitor.evaluate(s,now=7200)
        self.assertEqual(sum('settled:' in r['event'] for r in self.store.pending()),0)
        s['RH'][10]['funding_timestamp']=7100000
        self.monitor.evaluate(s,now=7200)
        self.monitor.evaluate(s,now=7201)
        self.assertEqual(sum('settled:' in r['event'] for r in self.store.pending()),1)

    def test_hitting_one_leg_stops_funding_but_keeps_other_leg(self):
        self.store.evaluate({10:329},'RH')
        self.monitor.evaluate(self.stats(),now=3600)
        self.assertFalse(self.monitor.rows())
        self.assertEqual([r['venue'] for r in self.store.rows()],['CORE'])
        self.assertTrue(any('проверь' in r['body'].lower() for r in self.store.pending()))

    def test_delete_hedge_cancels_both_legs_and_queue(self):
        self.monitor.evaluate(self.stats(),now=3600)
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


if __name__=='__main__':
    unittest.main()

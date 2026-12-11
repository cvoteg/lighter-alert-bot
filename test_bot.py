import asyncio
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import AsyncMock

from bot import Bot
from core import Store, fmt, parse_position


class Calculations(unittest.TestCase):
    def test_small_market_prices_remain_visible(self):
        self.assertEqual(fmt('0.0000000123456'), '0.0000000123456')

    def test_user_stop_example_long_and_short(self):
        for side, prices in [('лонг', [97, 96.5, 96]), ('шорт', [103, 103.5, 104])]:
            p = parse_position(f'$BTC {side} x10 вход 100 тейк +40% стоп -40%')
            self.assertEqual(p.roi(prices[0]), D('-30'))
            self.assertEqual(p.roi(prices[1]), D('-35'))
            self.assertEqual(p.roi(prices[2]), D('-40'))
            self.assertEqual([x[0] for x in p.events(prices[0])], ['sl_10'])
            self.assertEqual([x[0] for x in p.events(prices[1])], ['sl_10', 'sl_5'])

    def test_take_profit(self):
        p = parse_position('$BTC long плечо 10 вход 100 tp 40% sl -40%')
        self.assertEqual([x[0] for x in p.events('103')], ['tp_10'])
        self.assertEqual([x[0] for x in p.events('103.5')], ['tp_10', 'tp_5'])

    def test_price_input_infers_direction(self):
        p = parse_position('$AAPL 10x вход 100 тейк 96 стоп 104')
        self.assertEqual(p.side, 'short')
        self.assertEqual((p.tp, p.sl), (D(40), D(-40)))

    def test_decimal_comma_and_mixed_targets(self):
        p = parse_position('$ETH шорт x5 вход 100,5 тейк +20% стоп 104,52')
        self.assertEqual(p.sl, D('-20'))

    def test_ambiguous_invalid_or_unparsed_input_rejected(self):
        for text in [
            '$BTC x10 вход 100 тейк 40% стоп -40%',
            '$BTC лонг x10 вход 100 тейк 90 стоп 110',
            '$BTC лонг x0 вход 100 тейк 40% стоп -40%',
            '$BTC лонг x10 вход 100 тейк 40% стоп 40%',
            '$BTC лонг x10 вход 100 тейк 40% стоп -40% забыл',
            '$BTC лонг x10 вход 100 тейк 40% стоп -40% стоп -50%',
            '$BTC лонг шорт x10 вход 100 тейк 40% стоп -40%',
        ]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_position(text)

    def test_small_targets_skip_thresholds_before_entry(self):
        p = parse_position('$BTC long x10 вход 100 тейк 8% стоп -4%')
        self.assertEqual([x[0] for x in p.levels()], ['tp_5', 'tp_hit', 'sl_hit'])


class Persistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / 'bot.db')
        self.store = Store(self.path)
        self.p = parse_position('$BTC long x10 вход 100 тейк 40% стоп -40%')
        self.ident = self.store.add(123, 1, 0, self.p)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_alerts_are_once_per_level_even_after_restart_and_rebound(self):
        self.store.evaluate({0: '97'})
        self.assertEqual(len(self.store.pending()), 1)
        self.store.delivered(self.store.pending()[0]['id'])
        self.store.db.close()
        self.store = Store(self.path)
        self.store.evaluate({0: '99'})
        self.store.evaluate({0: '97'})
        self.assertEqual(len(self.store.pending()), 0)
        self.store.evaluate({0: '96.5'})
        self.assertEqual([r['event'] for r in self.store.pending()], ['sl_5'])

    def test_gap_emits_passed_levels_and_hit_then_stops(self):
        self.store.evaluate({0: '95'})
        self.assertEqual([r['event'] for r in self.store.pending()], ['sl_10','sl_5','sl_hit'])
        self.assertEqual(len(self.store.rows()), 0)
        self.store.evaluate({0: '105'})
        self.assertEqual(len(self.store.pending()), 3)

    def test_duplicate_telegram_update_is_idempotent(self):
        self.assertEqual(self.store.add(123, 1, 0, self.p), self.ident)
        self.assertEqual(len(self.store.rows()), 1)

    def test_delete_is_scoped_to_owner_and_cancels_pending(self):
        self.store.evaluate({0: '97'})
        self.assertFalse(self.store.delete(999, self.ident))
        self.assertTrue(self.store.delete(123, self.ident))
        self.assertEqual(len(self.store.pending()), 0)

    def test_unknown_market_does_not_use_other_market_price(self):
        self.store.evaluate({1: '95'})
        self.assertEqual(len(self.store.pending()), 0)


class TelegramFlow(unittest.IsolatedAsyncioTestCase):
    async def test_demo_sends_two_alerts_and_does_not_create_real_positions(self):
        b = Bot(None, 'fake', 123, ':memory:')
        b.send = AsyncMock()
        update = {'update_id':1234, 'message': {'chat':{'id':123,'type':'private'},
                  'from':{'id':123}, 'text':'/test'}}
        from unittest.mock import patch
        with patch('bot.asyncio.sleep', new=AsyncMock()):
            await b.command(update)
        self.assertEqual(b.send.await_count, 2)
        self.assertIn('Сейчас: -30%', b.send.call_args_list[0].args[1])
        self.assertIn('Сейчас: -35%', b.send.call_args_list[1].args[1])
        self.assertTrue(all('ТЕСТ' in call.args[1] for call in b.send.call_args_list))
        self.assertEqual(len(b.store.rows()), 0)
        b.store.db.close()

    async def test_message_creates_position_and_generates_expected_alert(self):
        b = Bot(None, 'fake', 123, ':memory:')
        b.markets = [{'symbol':'BTC', 'market_id':0}]
        b.prices = {0: D(100)}
        import time
        b.last_ok = time.monotonic()
        b.send = AsyncMock()
        update = {'update_id':1234, 'message': {'chat':{'id':123,'type':'private'},
                  'from':{'id':123}, 'text':'$BTC long x10 вход 100 тейк 40% стоп -40%'}}
        await b.command(update)
        self.assertEqual(len(b.store.rows()), 1)
        self.assertIn('-30%', b.send.call_args.args[1])
        b.store.evaluate({0:D(97)})
        self.assertIn('Сейчас: -30%', b.store.pending()[0]['body'])
        self.assertIn('за 10 п.п.', b.store.pending()[0]['body'])
        update['message']['from']['id'] = 999
        update['update_id'] += 1
        await b.command(update)
        self.assertEqual(len(b.store.rows()), 1)
        b.store.db.close()


if __name__ == '__main__':
    unittest.main()

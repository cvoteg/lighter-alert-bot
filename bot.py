"""Telegram polling + public Lighter mark prices. Python 3.9+."""
import asyncio
import json
import logging
import os
import time
from pathlib import Path

import aiohttp

from core import HELP, Store, dec, describe, fmt, parse_position, signed

LOG = logging.getLogger('lighter-alerts')


def load_env():
    path = Path(__file__).with_name('.env')
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip().strip('\"\''))


class TelegramError(Exception):
    def __init__(self, code, retry_after=0):
        self.code, self.retry_after = code, retry_after
        super().__init__(f'Telegram error {code}')


class Bot:
    def __init__(self, session, token, owner, db_path, poll_seconds=3):
        self.session = session
        self.telegram_url = f'https://api.telegram.org/bot{token}/'
        self.owner = int(owner)
        self.store = Store(db_path)
        self.base = os.getenv('LIGHTER_BASE_URL', 'https://mainnet.zklighter.elliot.ai').rstrip('/')
        self.interval = max(2, float(poll_seconds))
        self.markets = []
        self.prices = {}
        self.last_ok = 0
        self.offline = False
        self.started = time.monotonic()

    async def tg(self, method, **payload):
        # Never log HTTP exceptions: their URL contains the bot token.
        async with self.session.post(self.telegram_url + method, json=payload,
                                     timeout=aiohttp.ClientTimeout(total=45)) as response:
            data = await response.json()
        if not data.get('ok'):
            raise TelegramError(data.get('error_code', 0), data.get('parameters', {}).get('retry_after', 0))
        return data['result']

    async def send(self, chat, text):
        for start in range(0, len(text), 3900):
            await self.tg('sendMessage', chat_id=chat, text=text[start:start+3900])

    async def refresh(self):
        async with self.session.get(self.base + '/api/v1/orderBookDetails',
                                    timeout=aiohttp.ClientTimeout(total=15)) as response:
            response.raise_for_status()
            data = await response.json()
        if data.get('code') != 200:
            raise ValueError('Lighter API response is not successful')
        rows = data.get('order_book_details', [])
        # Leveraged ROI belongs to perpetual contracts, including equity/commodity perps.
        markets, prices = [], {}
        for row in rows:
            if row.get('status') != 'active' or row.get('market_type', 'perp') != 'perp':
                continue
            markets.append(row)
            try:
                value = dec(row['mark_price'])
                if value > 0:
                    prices[int(row['market_id'])] = value
            except (KeyError, ValueError):
                continue
        if not prices:
            raise ValueError('No valid Lighter mark prices')
        self.markets, self.prices = markets, prices
        self.last_ok = time.monotonic()
        self.store.evaluate(prices)

    def fresh(self):
        return self.last_ok > 0 and time.monotonic() - self.last_ok < max(15, self.interval * 3)

    def resolve(self, symbol):
        key = symbol.upper().lstrip('$')
        found = [m for m in self.markets if m['symbol'].upper() == key]
        if len(found) != 1:
            raise ValueError(f'Тикер {symbol} не найден однозначно среди активных perpetual-рынков Lighter. '
                             'Проверь написание через /markets. Бот не исправляет тикеры автоматически.')
        return found[0]

    async def command(self, update):
        message = update.get('message', {})
        # Private, owner-only bot. No trading-account keys or wallet access.
        if message.get('chat', {}).get('type') != 'private':
            return
        chat = message['chat']['id']
        if message.get('from', {}).get('id') != self.owner:
            return
        text = message.get('text', '').strip()
        if not text:
            return
        command = text.split()[0].split('@')[0].lower()
        if command in ('/start', '/help'):
            await self.send(chat, HELP)
        elif command == '/test':
            demo = Store(':memory:')
            try:
                p = parse_position('$BTC long x10 вход 100 тейк +40% стоп -40%')
                demo.add(chat, 0, 0, p)
                for price in ('97', '96.5'):
                    demo.evaluate({0: price})
                    for row in demo.pending():
                        await self.send(chat, '🧪 ТЕСТ — вымышленные цены, реальная позиция не добавлена.\n\n' + row['body'])
                        demo.delivered(row['id'])
                        await asyncio.sleep(1.05)
            finally:
                demo.db.close()
        elif command == '/status':
            age = int(time.monotonic() - self.last_ok) if self.last_ok else None
            state = (f'Цены обновлены {age} сек. назад.' if age is not None else 'Цены ещё не получены.')
            await self.send(chat, state + f'\nРынков: {len(self.markets)}.\n'
                            f'Интервал проверки: {self.interval:g} сек.\n'
                            f'Активных позиций: {len(self.store.rows(chat))}.' +
                            ('\n⚠️ Свежих котировок нет.' if not self.fresh() else ''))
        elif command == '/markets':
            query = text.partition(' ')[2].strip().upper().lstrip('$')
            symbols = sorted(m['symbol'] for m in self.markets if query in m['symbol'].upper())
            await self.send(chat, ('Рынки Lighter:\n' + ', '.join(symbols[:150]) +
                                  ('\nУточни запрос, чтобы сузить список.' if len(symbols) > 150 else ''))
                            if symbols else 'Подходящих рынков пока нет. Проверь /status.')
        elif command == '/list':
            rows = self.store.rows(chat)
            if not rows:
                await self.send(chat, 'Активных позиций нет.\n\n' + HELP)
            for row in rows:
                p = self.store.position(row)
                price = self.prices.get(row['market'])
                current = (f'\nСейчас: {signed(p.roi(price))} / mark {fmt(price)}'
                           if price is not None and self.fresh() else '\nСвежая цена недоступна.')
                await self.send(chat, f'#{row["id"]}\n' + describe(p) + current)
        elif command == '/delete':
            try:
                ident = int(text.split()[1])
            except (ValueError, IndexError):
                raise ValueError('Пример удаления: /delete 12')
            await self.send(chat, 'Удалено.' if self.store.delete(chat, ident) else 'Позиция не найдена.')
        elif command.startswith('/'):
            await self.send(chat, HELP)
        else:
            if not self.fresh():
                raise ValueError('Свежие цены Lighter пока недоступны. Попробуй позже; /status покажет состояние.')
            p = parse_position(text)
            market = self.resolve(p.symbol)
            if int(market['market_id']) not in self.prices:
                raise ValueError('Для этого инструмента сейчас недоступна mark price.')
            p.symbol = market['symbol']
            ident = self.store.add(chat, update['update_id'], int(market['market_id']), p)
            lines = []
            for kind in ('tp', 'sl'):
                levels = [signed(level) for event, level, k in p.levels() if k == kind and not event.endswith('_hit')]
                lines.append(('Тейк' if kind == 'tp' else 'Стоп') + ': ' + (', '.join(levels) or 'только достижение цели'))
            await self.send(chat, f'✅ Позиция #{ident} сохранена\n' + describe(p) +
                            '\n\nПредупреждения:\n' + '\n'.join(lines) +
                            '\nЕсли пороги уже пройдены, уведомлю сразу.\nБез комиссий и funding.')
            self.store.evaluate(self.prices)

    async def updates(self):
        offset = int(self.store.get('telegram_offset'))
        while True:
            try:
                updates = await self.tg('getUpdates', offset=offset, timeout=30, allowed_updates=['message'])
                for update in updates:
                    try:
                        await self.command(update)
                    except ValueError as exc:
                        chat = update.get('message', {}).get('chat', {}).get('id')
                        if chat == self.owner:
                            await self.send(chat, str(exc))
                    offset = update['update_id'] + 1
                    self.store.set('telegram_offset', offset)
            except TelegramError as exc:
                LOG.warning('Telegram polling failed: code %s', exc.code)
                await asyncio.sleep(max(3, exc.retry_after))
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError):
                LOG.warning('Telegram connection unavailable; retrying')
                await asyncio.sleep(3)

    async def prices_loop(self):
        while True:
            started = time.monotonic()
            try:
                await self.refresh()
                if self.offline:
                    await self.send(self.owner, '✅ Связь с Lighter восстановлена. Отслеживание продолжается.')
                    self.offline = False
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TelegramError):
                LOG.warning('Market refresh unavailable; retrying')
            reference = self.last_ok or self.started
            if time.monotonic() - reference > 30 and not self.offline:
                try:
                    await self.send(self.owner, '⚠️ Более 30 секунд нет новых цен Lighter. '
                                    'Алерты временно недоступны. Повторяю подключение.')
                    self.offline = True
                except (aiohttp.ClientError, asyncio.TimeoutError, TelegramError):
                    pass
            await asyncio.sleep(max(0.1, self.interval - (time.monotonic() - started)))

    async def deliver(self):
        while True:
            for row in self.store.pending():
                try:
                    await self.send(row['chat'], row['body'])
                    self.store.delivered(row['id'])
                    await asyncio.sleep(1.05)
                except TelegramError as exc:
                    LOG.warning('Alert delivery failed: code %s', exc.code)
                    await asyncio.sleep(max(3, exc.retry_after))
                    break
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    LOG.warning('Alert delivery connection unavailable; retrying')
                    break
            await asyncio.sleep(1)


async def main():
    load_env()
    token = os.getenv('TELEGRAM_BOT_TOKEN') or os.getenv('BOT_TOKEN', '')
    owner = os.getenv('TELEGRAM_OWNER_ID', '')
    if not token or not owner.isdigit():
        raise SystemExit('Заполни TELEGRAM_BOT_TOKEN (или BOT_TOKEN) и числовой TELEGRAM_OWNER_ID (см. README.md).')
    path = Path(os.getenv('DATABASE_PATH', str(Path(__file__).with_name('data') / 'bot.sqlite3')))
    path.parent.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession() as session:
        bot = Bot(session, token, owner, str(path), os.getenv('POLL_SECONDS', '3'))
        try:
            await bot.tg('getMe')
            webhook = await bot.tg('getWebhookInfo')
        except (aiohttp.ClientError, asyncio.TimeoutError, TelegramError):
            raise SystemExit('Не удалось проверить Telegram-бота. Проверь токен и подключение.')
        if webhook.get('url'):
            raise SystemExit('У бота установлен webhook. Используй отдельного бота без webhook для этого проекта.')
        LOG.info('Bot started; only the configured Telegram owner can use it')
        await asyncio.gather(bot.prices_loop(), bot.updates(), bot.deliver())


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

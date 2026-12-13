"""Telegram polling + public Lighter mark prices. Python 3.9+."""
import asyncio
import json
import logging
import os
import time
from pathlib import Path

import aiohttp

from core import HELP, Store, dec, describe, fmt, parse_position, signed
from hedges import HedgeMonitor, parse_message, funding_direction, direction_text, hourly_from_rest, rate_text, FundingHealth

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
        self.bases = {'CORE': self.base, 'RH': os.getenv('LIGHTER_RH_BASE_URL','https://api.rh.lighter.xyz').rstrip('/')}
        self.interval = max(2, float(poll_seconds))
        self.markets = []
        self.prices = {}
        self.last_ok = 0
        self.offline = False
        self.started = time.monotonic()
        self.other_markets = {}
        self.other_prices = {}
        self.other_ok = {}
        self.funding_stats = {'CORE':{},'RH':{}}
        self.hedges = HedgeMonitor(self.store)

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
            await self.tg('sendMessage', chat_id=chat, text=text[start:start+3900], disable_notification=False)

    async def refresh(self, venue='CORE'):
        async with self.session.get(self.bases[venue] + '/api/v1/orderBookDetails',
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
        if venue == 'CORE':
            self.markets, self.prices = markets, prices
            self.last_ok = time.monotonic()
        else:
            self.other_markets[venue], self.other_prices[venue] = markets, prices
            self.other_ok[venue] = time.monotonic()
        self.store.evaluate(prices, venue)

    def fresh(self, venue='CORE'):
        last = self.last_ok if venue == 'CORE' else self.other_ok.get(venue,0)
        return last > 0 and time.monotonic() - last < max(15, self.interval * 3)

    def prices_for(self, venue):
        return self.prices if venue == 'CORE' else self.other_prices.get(venue,{})

    def resolve(self, symbol, venue='CORE'):
        key = symbol.upper().lstrip('$')
        markets = self.markets if venue == 'CORE' else self.other_markets.get(venue,[])
        found = [m for m in markets if m['symbol'].upper() == key]
        if len(found) != 1:
            raise ValueError(f'Тикер {symbol} не найден однозначно среди активных perpetual-рынков {venue}. '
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
            lines = []
            for venue in ('CORE','RH'):
                last = self.last_ok if venue=='CORE' else self.other_ok.get(venue,0)
                age = int(time.monotonic()-last) if last else None
                lines.append(f'{venue}: '+(f'цены {age} сек. назад' if age is not None else 'нет цен')+
                             (' ⚠️' if not self.fresh(venue) else ' ✅'))
                fresh_stats = sum(time.time()-x.get('received_at',0)<30 for x in self.funding_stats[venue].values())
                lines.append(f'Фандинг {venue}: {fresh_stats} свежих рынков')
            await self.send(chat,'\n'.join(lines)+f'\nПозиций: {len(self.store.rows(chat))}; хеджей: {len(self.hedges.rows(chat))}.')
        elif command == '/hedges':
            rows=self.hedges.rows(chat)
            if not rows:
                await self.send(chat,'Активных хеджей нет. Формат — /help.')
            for row in rows:
                legs=self.store.db.execute('SELECT * FROM positions WHERE id IN (?,?)',(row['core_id'],row['rh_id'])).fetchall()
                details='\n'.join(f'{r["venue"]} {r["side"].upper()} · позиция #{r["id"]}' for r in legs)
                await self.send(chat,f'H{row["id"]} {row["symbol"]}\n'+details+'\nУдалить связку: /deletehedge '+str(row['id']))
        elif command == '/deletehedge':
            try:
                ident=int(text.split()[1].lstrip('Hh'))
            except (ValueError,IndexError):
                raise ValueError('Пример: /deletehedge 1')
            await self.send(chat,'Связка и её алерты удалены.' if self.hedges.remove(chat,ident) else 'Хедж не найден.')
        elif command == '/funding':
            symbol=text.partition(' ')[2].strip().upper().lstrip('$')
            if not symbol:
                raise ValueError('Пример: /funding AAPL')
            samples=[]
            for venue in ('CORE','RH'):
                market=self.resolve(symbol,venue)
                stat=self.funding_stats[venue].get(int(market['market_id']))
                if not stat or time.time()-stat.get('received_at',0)>30 or stat.get('current_funding_rate') is None:
                    raise ValueError(f'Нет свежего фандинга {venue} для {symbol}.')
                samples.append(stat)
            c,r=samples
            direction=funding_direction(c['current_funding_rate'],r['current_funding_rate'])
            await self.send(chat,f'{symbol}\nCORE: {rate_text(c["current_funding_rate"])}\n'
                            f'RH: {rate_text(r["current_funding_rate"])}\n'+direction_text(direction)+
                            '\nПредварительное направление. Начисление буста бот не подтверждает.')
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
                price = self.prices_for(row['venue']).get(row['market'])
                current = (f'\nСейчас: {signed(p.roi(price))} / mark {fmt(price)}'
                           if price is not None and self.fresh(row['venue']) else '\nСвежая цена недоступна.')
                await self.send(chat, f'#{row["id"]} {row["venue"]}\n' + describe(p) + current)
        elif command == '/delete':
            try:
                ident = int(text.split()[1])
            except (ValueError, IndexError):
                raise ValueError('Пример удаления: /delete 12')
            await self.send(chat, 'Удалено.' if self.store.delete(chat, ident) else 'Позиция не найдена.')
        elif command.startswith('/'):
            await self.send(chat, HELP)
        else:
            parsed=parse_message(text)
            legs=[]
            for venue,p in parsed:
                if not self.fresh(venue):
                    raise ValueError(f'Свежие цены {venue} недоступны. Позиции не добавлены; проверь /status.')
                market=self.resolve(p.symbol,venue)
                mid=int(market['market_id'])
                if mid not in self.prices_for(venue):
                    raise ValueError(f'Нет mark price {venue} для {p.symbol}. Позиции не добавлены.')
                p.symbol=market['symbol']
                legs.append((venue,p,mid))
            if len(legs)==2:
                ids=self.hedges.add(chat,update['update_id'],legs)
            else:
                v,p,mid=legs[0]
                ids={v:self.store.add(chat,update['update_id'],mid,p,v)}
            parts=[]
            for venue,p,mid in legs:
                levels=[]
                for kind in ('tp','sl'):
                    values=[signed(level) for event,level,k in p.levels() if k==kind and not event.endswith('_hit')]
                    levels.append(('Тейк' if kind=='tp' else 'Стоп')+': '+(', '.join(values) or 'только достижение цели'))
                parts.append(f'#{ids[venue]} {venue}\n'+describe(p)+'\nПредупреждения: '+ '; '.join(levels))
            await self.send(chat,'✅ Сохранено\n\n'+'\n\n'.join(parts)+
                ('\n\nКонтроль фандинга включён: /hedges.' if len(legs)==2 else '')+
                '\nБез комиссий и funding. Если пороги уже пройдены, уведомлю сразу.')
            for venue,p,mid in legs:
                self.store.evaluate(self.prices_for(venue),venue)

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

    async def prices_loop(self, venue='CORE'):
        offline=False
        while True:
            started=time.monotonic()
            try:
                await self.refresh(venue)
                if offline:
                    await self.send(self.owner,f'✅ Цены {venue} восстановлены.')
                    offline=False
            except (aiohttp.ClientError,asyncio.TimeoutError,ValueError,KeyError,TelegramError):
                LOG.warning('Market refresh unavailable for %s; retrying',venue)
            last=self.last_ok if venue=='CORE' else self.other_ok.get(venue,0)
            if time.monotonic()-(last or self.started)>30 and not offline:
                try:
                    await self.send(self.owner,f'⚠️ Более 30 секунд нет новых цен {venue}. Алерты этой площадки временно недоступны.')
                    offline=True
                except (aiohttp.ClientError,asyncio.TimeoutError,TelegramError):
                    pass
            await asyncio.sleep(max(0.1,self.interval-(time.monotonic()-started)))

    async def funding_stream(self,venue):
        while True:
            try:
                url=self.bases[venue].replace('https:','wss:').replace('http:','ws:')+'/stream'
                async with self.session.ws_connect(url,heartbeat=20,receive_timeout=40) as ws:
                    await ws.send_json({'type':'subscribe','channel':'market_stats/all'})
                    async for message in ws:
                        if message.type!=aiohttp.WSMsgType.TEXT:
                            continue
                        data=json.loads(message.data)
                        if data.get('type')=='ping':
                            await ws.send_json({'type':'pong'})
                        rows=data.get('market_stats',{})
                        if isinstance(rows,dict) and 'market_id' in rows:
                            rows={str(rows['market_id']):rows}
                        if not isinstance(rows,dict):
                            continue
                        for key,stat in rows.items():
                            if not isinstance(stat,dict) or not key.isdigit():
                                continue
                            # WS is used for the last published settlement only. Current
                            # rates/freshness come from independent REST snapshots.
                            if 'funding_rate' not in stat or 'funding_timestamp' not in stat:
                                continue
                            current=self.funding_stats[venue].setdefault(int(key),{})
                            current.update(funding_rate=stat['funding_rate'],
                                           funding_timestamp=stat['funding_timestamp'],
                                           settled_received_at=time.time())
            except (aiohttp.ClientError,asyncio.TimeoutError,ValueError,KeyError):
                LOG.warning('Funding stream unavailable for %s; retrying',venue)
            finally:
                for stat in self.funding_stats[venue].values():
                    stat.pop('settled_received_at',None)
                    stat.pop('funding_timestamp',None)
                    stat.pop('funding_rate',None)
            await asyncio.sleep(3)

    async def refresh_funding(self,venue):
        async with self.session.get(self.bases[venue]+'/api/v1/funding-rates',
                                    timeout=aiohttp.ClientTimeout(total=12)) as response:
            response.raise_for_status()
            data=await response.json()
        if data.get('code')!=200 or not isinstance(data.get('funding_rates'),list):
            raise ValueError('Invalid funding snapshot')
        now=time.time()
        rates={}
        for row in data['funding_rates']:
            if row.get('exchange')!='lighter':
                continue
            mid=int(row['market_id'])
            if mid in rates:
                raise ValueError('Duplicate own-venue funding rate')
            rates[mid]=dict(self.funding_stats[venue].get(mid,{}),
                            current_funding_rate=hourly_from_rest(row['rate']),
                            received_at=now,source='REST /funding-rates',symbol=row['symbol'])
        if not rates:
            raise ValueError('No own-venue funding rates')
        # A complete fresh response replaces the current-rate map: missing markets
        # must not silently retain an old estimate.
        self.funding_stats[venue]=rates

    async def funding_poll(self,venue):
        while True:
            started=time.monotonic()
            try:
                await self.refresh_funding(venue)
            except (aiohttp.ClientError,asyncio.TimeoutError,ValueError,KeyError):
                LOG.warning('REST funding snapshot unavailable for %s; retrying',venue)
            await asyncio.sleep(max(1,10-(time.monotonic()-started)))

    async def funding_loop(self):
        health=FundingHealth()
        while True:
            try:
                self.hedges.evaluate(self.funding_stats)
                active=self.hedges.rows()
                now=time.time()
                missing=False
                for row in active:
                    for venue,key in [('CORE','core_id'),('RH','rh_id')]:
                        leg=self.store.db.execute('SELECT market FROM positions WHERE id=?',(row[key],)).fetchone()
                        stat=self.funding_stats[venue].get(leg['market']) if leg else None
                        if not stat or now-stat.get('received_at',0)>30 or stat.get('current_funding_rate') is None:
                            missing=True
                event=health.observe(missing,time.monotonic(),active=bool(active))
                if event=='lost':
                    await self.send(self.owner,'⚠️ Подтверждена потеря свежего фандинга для твоего хеджа. '
                                    'Свежие ставки длительно недоступны. Сигналы направления временно недоступны.')
                    health.acknowledge(event)
                elif event=='restored':
                    await self.send(self.owner,'✅ Данные фандинга восстановлены: обе площадки снова дают свежие ставки.')
                    health.acknowledge(event)
            except (ValueError,KeyError,TelegramError,aiohttp.ClientError,asyncio.TimeoutError):
                LOG.warning('Funding monitor unavailable; retrying')
            await asyncio.sleep(1)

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
        await asyncio.gather(bot.prices_loop('CORE'), bot.prices_loop('RH'),
                             bot.funding_stream('CORE'),bot.funding_stream('RH'),
                             bot.funding_poll('CORE'),bot.funding_poll('RH'),
                             bot.funding_loop(),bot.updates(),bot.deliver())


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

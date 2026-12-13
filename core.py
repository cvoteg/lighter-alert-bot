"""Parsing, leveraged ROI and durable alert delivery; no exchange credentials."""
import re
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


def dec(value):
    try:
        result = Decimal(str(value).replace(',', '.'))
    except InvalidOperation:
        raise ValueError('Некорректное число.')
    if not result.is_finite():
        raise ValueError('Число должно быть конечным.')
    return result


def fmt(value):
    value = dec(value)
    places = max(6, 5 - value.adjusted()) if value else 6
    rounded = value.quantize(Decimal(1).scaleb(-places))
    return format(rounded, 'f').rstrip('0').rstrip('.') or '0'


def signed(value):
    return ('+' if dec(value) > 0 else '') + fmt(value) + '%'


@dataclass
class Position:
    symbol: str
    side: str
    leverage: Decimal
    entry: Decimal
    tp: Decimal
    sl: Decimal

    def roi(self, price):
        direction = 1 if self.side == 'long' else -1
        return (dec(price) / self.entry - 1) * self.leverage * 100 * direction

    def price_at(self, roi):
        direction = 1 if self.side == 'long' else -1
        return self.entry * (1 + dec(roi) / (100 * self.leverage) * direction)

    def levels(self):
        result = []
        for kind, target in [('tp', self.tp), ('sl', self.sl)]:
            for gap in (10, 5):
                threshold = target - gap if kind == 'tp' else target + gap
                # Do not alert on a warning threshold that precedes entry ROI=0.
                if (kind == 'tp' and threshold > 0) or (kind == 'sl' and threshold < 0):
                    result.append((f'{kind}_{gap}', threshold, kind))
            result.append((f'{kind}_hit', target, kind))
        return result

    def events(self, price):
        roi = self.roi(price)
        return [(key, threshold, kind) for key, threshold, kind in self.levels()
                if (roi >= threshold if kind == 'tp' else roi <= threshold)]


NUMBER = r'[+-]?\d+(?:[.,]\d+)?'
HELP = '''Хедж одним сообщением (CORE = Lighter, RH = Lighter Robinhood Chain):
$AAPL CORE шорт x20 вход 340 стоп -40% тейк +40%; RH лонг x20 вход 340.1 стоп -40% тейк +40%

Стоп и тейк задаются отдельно каждой ноге — ценами или доходностью с плечом.
/hedges — связки
/deletehedge 1 — удалить связку
/funding AAPL — направление по текущим ставкам

Одна позиция (старый формат = CORE; для RH добавь RH после тикера):
$BTC лонг x10 вход 95000 тейк +40% стоп -40%
или цены:
$BTC x10 вход 95000 тейк 98800 стоп 91200

Для целей в % укажи лонг/шорт. Для цен направление определю по тейку и стопу.
При стопе -40% предупреждения на -30% и -35%; при тейке +40% — на +30% и +35%. Проценты учитывают плечо, без комиссий и funding.

/list — позиции
/delete 12 — удалить позицию №12
/markets AAPL — поиск инструмента
/status — состояние цен
/test — тестовые алерты -30% и -35%
/help — эта инструкция

Бот уведомляет по mark price Lighter и не выставляет биржевые ордера. После достижения TP или SL отслеживание этой записи заканчивается.'''


def parse_position(text):
    text = text.strip().replace('−', '-').replace('–', '-')
    first = re.match(r'^\$?([A-Za-z0-9][A-Za-z0-9_./:-]*)\s+', text)
    if not first:
        raise ValueError('Начни с тикера, например $BTC.\n\n' + HELP)
    symbol = first.group(1).upper()
    rest = text[first.end():].lower()
    values = {}
    spans = []
    labels = {'entry': r'вход|entry', 'tp': r'тейк(?:\s*профит)?|take\s*profit|tp',
              'sl': r'стоп(?:\s*лосс)?|stop\s*loss|sl'}
    for key, label in labels.items():
        pattern = rf'(?<!\w)(?:{label})\s*[:=]?\s*({NUMBER})\s*(%)?'
        matches = list(re.finditer(pattern, rest))
        if len(matches) != 1:
            raise ValueError('Укажи ровно по одному: вход, тейк и стоп.')
        m = matches[0]
        values[key] = (dec(m.group(1)), bool(m.group(2)))
        spans.append(m.span())
    # Mask parsed fields so an entry price cannot be consumed as leverage.
    cleaned = list(rest)
    for start, end in spans:
        cleaned[start:end] = ' ' * (end - start)
    tail = ''.join(cleaned)
    leverage_pattern = rf'(?<!\w)(?:плечо\s*[:=]?\s*({NUMBER})|[xх×]\s*({NUMBER})|({NUMBER})\s*[xх×])(?!\w)'
    matches = list(re.finditer(leverage_pattern, tail))
    if len(matches) != 1:
        raise ValueError('Укажи плечо один раз: x10 или плечо 10.')
    m = matches[0]
    leverage = dec(next(x for x in m.groups() if x is not None))
    if not 1 <= leverage <= 1000:
        raise ValueError('Плечо должно быть от 1 до 1000.')
    tail = tail[:m.start()] + ' ' * (m.end() - m.start()) + tail[m.end():]
    sides = re.findall(r'(?<!\w)(лонг|long|шорт|short)(?!\w)', tail)
    if len(sides) > 1:
        raise ValueError('Укажи одно направление: лонг или шорт.')
    side = ('long' if sides[0] in ('лонг', 'long') else 'short') if sides else None
    tail = re.sub(r'(?<!\w)(лонг|long|шорт|short)(?!\w)', '', tail)
    if tail.strip(' \t\n;,|'):
        raise ValueError('Не понял часть сообщения: ' + tail.strip() + '\n\n' + HELP)
    entry, entry_pct = values['entry']
    if entry_pct or entry <= 0:
        raise ValueError('Вход должен быть положительной ценой, без %.')
    tp, tp_pct = values['tp']
    sl, sl_pct = values['sl']
    inferred = []
    for kind, value, percent in [('tp', tp, tp_pct), ('sl', sl, sl_pct)]:
        if not percent:
            if value <= 0 or value == entry:
                raise ValueError('Цели должны быть положительными ценами, отличными от входа.')
            inferred.append('long' if ((value > entry) == (kind == 'tp')) else 'short')
    if side is None:
        if not inferred:
            raise ValueError('Для тейка и стопа в процентах добавь лонг или шорт.')
        side = inferred[0]
    if any(x != side for x in inferred):
        raise ValueError('Цены тейка и стопа не соответствуют направлению позиции.')
    p = Position(symbol, side, leverage, entry, tp, sl)
    if not tp_pct:
        p.tp = p.roi(tp)
    if not sl_pct:
        p.sl = p.roi(sl)
    if p.tp <= 0 or p.sl >= 0:
        raise ValueError('Тейк должен давать прибыль (>0%), стоп — убыток (<0%).')
    if p.price_at(p.tp) <= 0 or p.price_at(p.sl) <= 0:
        raise ValueError('С такими плечом и процентами цена цели получается <=0.')
    return p


def describe(p):
    direction = 'ЛОНГ' if p.side == 'long' else 'ШОРТ'
    return (f'{p.symbol} · {direction} · x{fmt(p.leverage)}\nВход: {fmt(p.entry)}\n'
            f'TP: {signed(p.tp)} / цена {fmt(p.price_at(p.tp))}\n'
            f'SL: {signed(p.sl)} / цена {fmt(p.price_at(p.sl))}')


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS positions (
          id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, source INTEGER UNIQUE,
          market INTEGER NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
          leverage TEXT NOT NULL, entry TEXT NOT NULL, tp TEXT NOT NULL, sl TEXT NOT NULL,
          active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS outbox (
          id INTEGER PRIMARY KEY, position_id INTEGER, event TEXT NOT NULL,
          chat INTEGER NOT NULL, body TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
          UNIQUE(position_id,event));
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(positions)')}
        if 'venue' not in columns:
            self.db.execute("ALTER TABLE positions ADD COLUMN venue TEXT NOT NULL DEFAULT 'CORE'")
            self.db.commit()

    def get(self, key, default='0'):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, str(value)))

    def add(self, chat, source, market, p, venue='CORE'):
        with self.db:
            self.db.execute('''INSERT OR IGNORE INTO positions
            (chat,source,market,symbol,side,leverage,entry,tp,sl,venue) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (chat, source, market, p.symbol, p.side, str(p.leverage), str(p.entry), str(p.tp), str(p.sl),venue))
        return self.db.execute('SELECT id FROM positions WHERE source=?', (source,)).fetchone()[0]

    def rows(self, chat=None):
        if chat is None:
            return self.db.execute('SELECT * FROM positions WHERE active=1').fetchall()
        return self.db.execute('SELECT * FROM positions WHERE active=1 AND chat=?', (chat,)).fetchall()

    @staticmethod
    def position(row):
        return Position(row['symbol'], row['side'], *[dec(row[k]) for k in ('leverage','entry','tp','sl')])

    def delete(self, chat, ident):
        with self.db:
            row = self.db.execute('SELECT id FROM positions WHERE id=? AND chat=?', (ident,chat)).fetchone()
            if not row:
                return False
            self.db.execute('DELETE FROM outbox WHERE position_id=?', (ident,))
            self.db.execute('DELETE FROM positions WHERE id=?', (ident,))
            return True

    def evaluate(self, prices, venue='CORE'):
        with self.db:
            for row in self.rows():
                if row['venue'] != venue:
                    continue
                if row['market'] not in prices:
                    continue
                price = dec(prices[row['market']])
                if price <= 0:
                    continue
                p = self.position(row)
                for event, threshold, kind in p.events(price):
                    label = 'тейка' if kind == 'tp' else 'стопа'
                    target = p.tp if kind == 'tp' else p.sl
                    if event.endswith('_hit'):
                        title = f'🔔 Цена достигла уровня {label} {signed(target)}.'
                        foot = '\nОтслеживание завершено. Исполнение ордера бот не проверяет.'
                    else:
                        gap = abs(target - threshold)
                        title = f'⚠️ Порог за {fmt(gap)} п.п. до {label}: {signed(threshold)}'
                        foot = ''
                    body = (f'{title}\n#{row["id"]} {row["venue"]} {p.symbol} · '
                            f'{"ЛОНГ" if p.side == "long" else "ШОРТ"} · x{fmt(p.leverage)}\n'
                            f'Сейчас: {signed(p.roi(price))}\nMark price: {fmt(price)}\n'
                            f'Цель: {signed(target)}\nБез комиссий и funding.' + foot)
                    self.db.execute('''INSERT OR IGNORE INTO outbox
                      (position_id,event,chat,body) VALUES (?,?,?,?)''',
                      (row['id'], event, row['chat'], body))
                    if event.endswith('_hit'):
                        self.db.execute('UPDATE positions SET active=0 WHERE id=?', (row['id'],))

    def pending(self):
        return self.db.execute('SELECT * FROM outbox WHERE sent=0 ORDER BY id').fetchall()

    def delivered(self, ident):
        with self.db:
            self.db.execute('UPDATE outbox SET sent=1 WHERE id=?', (ident,))

"""One-message parsing and position groups; price alerts only."""
import re
from core import parse_position

VENUES = re.compile(r'(?<!\w)(CORE|LIGHTER|ЛАЙТЕР|RH|РОБИНХУД)(?!\w)',re.I)


def parse_message(text):
    matches = list(VENUES.finditer(text))
    if not matches:
        return [('CORE', parse_position(text))]
    prefix = text[:matches[0].start()].strip()
    symbol = re.fullmatch(r'\$?([A-Za-z0-9][A-Za-z0-9_./:-]*)',prefix)
    if not symbol:
        raise ValueError('В начале укажи один тикер, затем блоки CORE и RH. Пример:\n'
                         '$AAPL CORE шорт x20 вход 340 стоп -40% тейк +40%; '
                         'RH лонг x20 вход 340.1 стоп -40% тейк +40%')
    result = []
    for i, match in enumerate(matches):
        venue = 'RH' if match.group().upper() in ('RH','РОБИНХУД') else 'CORE'
        end = matches[i+1].start() if i+1<len(matches) else len(text)
        block = text[match.end():end].strip(' \t\n:;|')
        result.append((venue,parse_position('$'+symbol.group(1)+' '+block)))
    if len(result)>2 or len({v for v,p in result})!=len(result):
        raise ValueError('Укажи не более одной ноги CORE и одной RH.')
    if len(result)==2 and result[0][1].side==result[1][1].side:
        raise ValueError('В хедже CORE и RH должны иметь противоположные направления.')
    return result



class PositionGroups:
    def __init__(self,store):
        self.store=store
        store.db.execute('''CREATE TABLE IF NOT EXISTS hedges (
         id INTEGER PRIMARY KEY, source INTEGER UNIQUE, chat INTEGER NOT NULL,
         symbol TEXT NOT NULL, core_id INTEGER NOT NULL, rh_id INTEGER NOT NULL,
         last_direction TEXT, revision INTEGER NOT NULL DEFAULT 0,
         candidate TEXT, candidate_at REAL, reminder INTEGER, settled INTEGER,
         active INTEGER NOT NULL DEFAULT 1)''')
        store.db.commit()

    def add(self,chat,source,legs):
        """All position legs and their group commit together, or none do."""
        db=self.store.db
        with db:
            ids={}
            for index,(venue,p,market) in enumerate(legs):
                leg_source=-2*int(source)-index
                db.execute('''INSERT OR IGNORE INTO positions
                 (chat,source,market,symbol,side,leverage,entry,tp,sl,venue)
                 VALUES (?,?,?,?,?,?,?,?,?,?)''',
                 (chat,leg_source,market,p.symbol,p.side,str(p.leverage),str(p.entry),str(p.tp),str(p.sl),venue))
                ids[venue]=db.execute('SELECT id FROM positions WHERE source=?',(leg_source,)).fetchone()[0]
            if len(ids)==2:
                db.execute('''INSERT OR IGNORE INTO hedges(source,chat,symbol,core_id,rh_id)
                 VALUES (?,?,?,?,?)''',(source,chat,legs[0][1].symbol,ids['CORE'],ids['RH']))
        return ids

    def rows(self,chat=None):
        sql='SELECT * FROM hedges WHERE active=1'
        return self.store.db.execute(sql+(' AND chat=?' if chat is not None else ''),
                                     (chat,) if chat is not None else ()).fetchall()

    def remove(self,chat,ident):
        with self.store.db:
            row=self.store.db.execute('SELECT * FROM hedges WHERE id=? AND chat=?',(ident,chat)).fetchone()
            if not row:
                return False
            for leg in (row['core_id'],row['rh_id']):
                self.store.db.execute('DELETE FROM outbox WHERE position_id=?',(leg,))
                self.store.db.execute('UPDATE positions SET active=0 WHERE id=?',(leg,))
            self.store.db.execute('UPDATE hedges SET active=0 WHERE id=?',(ident,))
            return True


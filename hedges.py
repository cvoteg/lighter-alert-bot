"""Venue-aware messages and funding direction monitor for Core / RH hedges."""
import re
import time
from datetime import datetime, timezone

from core import dec, fmt, parse_position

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


def funding_direction(core, rh, epsilon=0):
    gap = dec(rh)-dec(core)
    if abs(gap)<=dec(epsilon):
        return 'neutral'
    return 'rh_short' if gap>0 else 'core_short'


def hourly_from_rest(rate):
    # /funding-rates: fraction per 8h. WS market_stats: percent per 1h.
    # Round only floating-point serialisation dust, not to the WS's 4 decimals.
    return (dec(rate)*100/8).quantize(dec('0.000000000001'))


def rate_text(hourly):
    return f'{fmt(dec(hourly)*8)}% / 8 ч · {fmt(hourly)}% / 1 ч'


class FundingHealth:
    """Alert only on sustained failure; recovery only after a delivered outage."""
    def __init__(self, loss_delay=45, recovery_delay=10):
        self.loss_delay,self.recovery_delay=loss_delay,recovery_delay
        self.bad_since=self.good_since=None
        self.notified=False

    def observe(self, missing, now, active=True):
        if not active:
            self.bad_since=self.good_since=None
            self.notified=False
            return None
        if missing:
            self.good_since=None
            if self.bad_since is None:
                self.bad_since=now
            if not self.notified and now-self.bad_since>=self.loss_delay:
                return 'lost'
        else:
            self.bad_since=None
            if not self.notified:
                self.good_since=None
            else:
                if self.good_since is None:
                    self.good_since=now
                if now-self.good_since>=self.recovery_delay:
                    return 'restored'
        return None

    def acknowledge(self,event):
        self.notified=event=='lost'


def direction_text(direction):
    return {'rh_short':'RH SHORT / CORE LONG','core_short':'CORE SHORT / RH LONG',
            'neutral':'Ставки равны или разница ниже порога; устойчивого направления нет.'}[direction]


class HedgeMonitor:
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
        """All legs and their funding watch commit together, or none do."""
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

    def queue(self,row,event,body):
        self.store.db.execute('''INSERT OR IGNORE INTO outbox(position_id,event,chat,body)
          VALUES (?,?,?,?)''',(row['core_id'],f'hedge:{row["source"]}:{event}',row['chat'],body))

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

    def evaluate(self,stats,now=None,epsilon=0,stability=10):
        now=time.time() if now is None else now
        db=self.store.db
        with db:
            for row in self.rows():
                legs={v:db.execute('SELECT * FROM positions WHERE id=?',(row[key],)).fetchone()
                      for v,key in [('CORE','core_id'),('RH','rh_id')]}
                if any(leg is None or not leg['active'] for leg in legs.values()):
                    self.queue(row,'ended','⚠️ '+row['symbol']+' — отслеживание хеджа остановлено: '
                               'одна из ног удалена или достигла TP/SL. Проверь обе позиции на биржах; '
                               'другую ногу бот продолжает отслеживать отдельно.')
                    db.execute('UPDATE hedges SET active=0 WHERE id=?',(row['id'],))
                    continue
                samples={v:stats.get(v,{}).get(leg['market']) for v,leg in legs.items()}
                if any(not s or now-s.get('received_at',0)>30 or s.get('current_funding_rate') is None
                       for s in samples.values()):
                    # Do not let a candidate mature while one feed is unavailable.
                    db.execute('UPDATE hedges SET candidate=NULL,candidate_at=NULL WHERE id=?',(row['id'],))
                    continue
                c,r=samples['CORE'],samples['RH']
                current=funding_direction(c['current_funding_rate'],r['current_funding_rate'],epsilon)
                actual='rh_short' if legs['RH']['side']=='short' else 'core_short'
                minute=datetime.fromtimestamp(now,timezone.utc).minute
                body=(f'{row["symbol"]} · хедж H{row["id"]}\n'
                      f'Твоя связка: {direction_text(actual)}\n'
                      f'По текущим ставкам: {direction_text(current)}\n'
                      f'CORE: {rate_text(c["current_funding_rate"])}\n'
                      f'RH: {rate_text(r["current_funding_rate"])}\n'
                      f'До конца часа: {60-minute} мин.\n'
                      'Предварительное направление для hedge boost; до конца часа может измениться. '
                      'Начисление ×2,5 не гарантировано. Сделки бот не выполняет.')
                if row['last_direction']!=current:
                    if row['last_direction'] is None:
                        ready=True
                    else:
                        ready=row['candidate']==current and row['candidate_at'] is not None and now-row['candidate_at']>=stability
                    if ready:
                        rev=row['revision']+1
                        title='ℹ️ Направление при добавлении' if row['last_direction'] is None else '⚠️ Направление фандинга изменилось'
                        self.queue(row,f'change:{rev}',title+'\n'+body)
                        db.execute('UPDATE hedges SET last_direction=?,revision=?,candidate=NULL,candidate_at=NULL WHERE id=?',
                                   (current,rev,row['id']))
                    elif row['candidate']!=current:
                        db.execute('UPDATE hedges SET candidate=?,candidate_at=? WHERE id=?',(current,now,row['id']))
                else:
                    db.execute('UPDATE hedges SET candidate=NULL,candidate_at=NULL WHERE id=?',(row['id'],))
                hour=int(now//3600)
                if minute>=55 and current!=actual and row['reminder']!=hour:
                    self.queue(row,f'remind:{hour}','⏰ Конец часа: проверь направление хеджа\n'+body)
                    db.execute('UPDATE hedges SET reminder=? WHERE id=?',(hour,row['id']))
                stamp=c.get('funding_timestamp')
                if (stamp and stamp==r.get('funding_timestamp') and int(stamp)<=now*1000
                    and now-c.get('settled_received_at',c['received_at'])<=30
                    and now-r.get('settled_received_at',r['received_at'])<=30
                    and row['settled']!=int(stamp) and c.get('funding_rate') is not None and r.get('funding_rate') is not None):
                    direction=funding_direction(c['funding_rate'],r['funding_rate'],epsilon)
                    if row['settled'] is not None:
                        self.queue(row,f'settled:{stamp}',f'🕒 {row["symbol"]} — опубликован расчёт фандинга\n'
                          f'Время UTC: {datetime.fromtimestamp(int(stamp)/1000,timezone.utc):%d.%m %H:%M}\n'
                          f'CORE: {rate_text(c["funding_rate"])}\nRH: {rate_text(r["funding_rate"])}\n'
                          f'Направление по опубликованным ставкам: {direction_text(direction)}\n'
                          'Это сравнение ставок, а не подтверждение начисления поинтов.')
                    db.execute('UPDATE hedges SET settled=? WHERE id=?',(int(stamp),row['id']))

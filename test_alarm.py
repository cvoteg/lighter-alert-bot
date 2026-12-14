import asyncio
import sqlite3
import tempfile
from datetime import datetime, timezone
from unittest.mock import patch
import unittest
from pathlib import Path
from alarm_alerts import Bark, AlarmError
from core import Store, parse_position

class Response:
 def __init__(self, data, status=200): self.data,self.status=data,status
 async def __aenter__(self): return self
 async def __aexit__(self,*args): pass
 async def json(self,**kwargs): return self.data

class Session:
 def __init__(self,data,status=200): self.data,self.status,self.calls=data,status,[]
 def post(self,url,**kwargs):
  self.calls.append((url,kwargs))
  return Response(self.data,self.status)

class BarkTests(unittest.IsolatedAsyncioTestCase):
 async def test_minimal_payload_and_quiet_critical_sound(self):
  session=Session({'code':200})
  with patch.object(Bark, 'volume_at', return_value=2):
   await Bark(session,'fake-device-key',2).request()
  url,options=session.calls[0]; payload=options['json']
  self.assertEqual(url,'https://api.day.app/push')
  self.assertEqual((payload['level'],payload['call'],payload['volume']),('critical','1',2))
  self.assertNotIn('fake-device-key',url)
  self.assertNotIn('AAPL',str(payload))
 async def test_rejected_application_code_is_not_success(self):
  with self.assertRaises(AlarmError): await Bark(Session({'code':400}),'fake-device-key').request()
 def test_moscow_night_boundaries(self):
  b=Bark(None)
  for hour,minute,expected in [(0,59,2),(1,0,10),(9,59,10),(10,0,2),(23,59,2)]:
   from zoneinfo import ZoneInfo
   self.assertEqual(b.volume_at(datetime(2026,12,15,hour,minute,tzinfo=ZoneInfo('Europe/Moscow'))),expected)
  self.assertEqual(b.volume_at(datetime(2026,12,14,22,0,tzinfo=timezone.utc)),10)
 async def test_missing_key_never_sends(self):
  session=Session({'code':200})
  with self.assertRaises(AlarmError): await Bark(session).request()
  self.assertEqual(session.calls,[])
 async def test_timeout_not_retried(self):
  class TimeoutSession:
   def __init__(self): self.calls=0
   def post(self,*args,**kwargs): self.calls+=1; raise asyncio.TimeoutError
  session=TimeoutSession()
  with self.assertRaises(asyncio.TimeoutError): await Bark(session,'fake-device-key').request()
  self.assertEqual(session.calls,1)

class UpgradeTests(unittest.TestCase):
 def test_old_funding_queue_cancelled_and_positions_preserved(self):
  with tempfile.TemporaryDirectory() as folder:
   path=Path(folder)/'old.db'
   store=Store(path)
   ident=store.add(123,1,1,parse_position('$BTC long x10 вход 100 тейк +40% стоп -40%'))
   store.db.execute("INSERT INTO outbox(position_id,event,chat,body) VALUES (?,?,?,?)",(ident,'hedge:flip',123,'old funding'))
   store.db.commit();store.db.close()
   store=Store(path)
   self.assertEqual(len(store.rows()),1)
   self.assertFalse(store.pending())
   store.evaluate({1:'96.5'},now=100)
   self.assertIsNotNone(store.claim_alarm(100))
   store.db.close();store=Store(path)
   self.assertIsNone(store.claim_alarm(200))
   self.assertEqual(store.pending(200)[0]['event'],'sl_5')
   store.db.close()

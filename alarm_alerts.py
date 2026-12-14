"""Optional Bark critical alerts. Financial position details never leave Telegram."""
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp


class AlarmError(Exception):
    pass


class Bark:
    def __init__(self, session, key='', volume=2, night_volume=10):
        self.session = session
        self.volume = max(0, min(10, int(volume)))
        self.night_volume = max(0, min(10, int(night_volume)))
        self.key = key.strip()
        if self.key and not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', self.key):
            raise ValueError('BARK_DEVICE_KEY must contain only the device key')

    @property
    def enabled(self):
        return bool(self.key)

    def volume_at(self, instant=None):
        local = (instant or datetime.now(ZoneInfo('Europe/Moscow'))).astimezone(ZoneInfo('Europe/Moscow'))
        return self.night_volume if 1 <= local.hour < 10 else self.volume

    async def request(self, test=False):
        if not self.enabled:
            raise AlarmError('Bark не настроен: нужен BARK_DEVICE_KEY.')
        payload = {
            'device_key': self.key,
            'title': 'Тест ценового алерта' if test else 'Критический ценовой алерт',
            'body': 'Проверь Telegram-бота. Это тест.' if test else 'Проверь ценовой алерт в Telegram-боте.',
            'level': 'critical', 'call': '1', 'sound': 'alarm', 'volume': self.volume_at(),
            'group': 'price-alerts', 'url': 'https://t.me/alerts1_ai',
            'isArchive': '0',
        }
        try:
            async with self.session.post('https://api.day.app/push', json=payload,
                    timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status != 200:
                    raise AlarmError(f'Bark вернул HTTP {response.status}; доставка не подтверждена.')
                data = await response.json(content_type=None)
        except aiohttp.ClientError:
            raise AlarmError('Соединение с Bark недоступно; доставка не подтверждена.') from None
        except ValueError:
            raise AlarmError('Bark вернул неожиданный ответ; доставка не подтверждена.') from None
        if not isinstance(data, dict) or data.get('code') != 200:
            raise AlarmError('Bark отклонил уведомление. Проверь ключ устройства.')
        return 'Bark принял тестовый сигнал. Проверь звук на iPhone; при необходимости разреши критические уведомления.'

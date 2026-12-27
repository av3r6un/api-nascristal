import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import main


@pytest.mark.parametrize('stage,configured,register', [
  ('DEV', True, False),
  ('DEV', False, False),
  ('PROD', True, True),
  ('PROD', False, False),
])
def test_startup_registers_moysklad_webhooks_only_in_prod(monkeypatch, stage, configured, register):
  monkeypatch.setattr(main.settings, 'STAGE', stage)
  monkeypatch.setattr(main.settings, 'MOYSKLAD_TOKEN', 'test-token' if configured else None)
  monkeypatch.setattr(main.settings, 'MOYSKLAD_WEBHOOK_URL', 'https://example.com/webhooks/moysklad')
  monkeypatch.setattr(main, 'session_maker', MagicMock())
  monkeypatch.setattr(main.ServerSettings, 'load', AsyncMock())
  monkeypatch.setattr(main, 'run_moysklad_sync', AsyncMock())
  monkeypatch.setattr(main, 'run_cdek_sync', AsyncMock())
  client = MagicMock()
  register_hooks = AsyncMock(return_value=dict(enabled=10, expected=10, created=0, updated=0))
  monkeypatch.setattr(main, 'MoySkladClient', client)
  monkeypatch.setattr(main, 'manage_webhooks', register_hooks)

  async def scenario():
    async with main.lifespan(main.app):
      pass

  asyncio.run(scenario())
  if register:
    client.assert_called_once_with(timeout=5.0)
    register_hooks.assert_awaited_once_with(client.return_value.__aenter__.return_value, 'startup')
  else:
    client.assert_not_called()
    register_hooks.assert_not_awaited()

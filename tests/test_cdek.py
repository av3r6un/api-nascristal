import asyncio
import json
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.api.delivery import router
from src.core.config import settings
from src.core.database import get_db
from src.exceptions import JSRError
from src.models import Offer, Payment, Product, ProductVariant, Purchase, PurchaseStatus, User
from src.models.base import Base
from src.models.delivery import DeliveryShipment, IntegrationConfig
from src.schemas.delivery import CdekConfig, ModuleUpdate, QuoteRequest, ShipmentRequest
from src.services import cdek, integrations, cdek_routing
from src.services import cdek_locations
from src.services.cdek_client import CdekClient, CdekError


@pytest.fixture(autouse=True)
def connection_transport(monkeypatch):
  cdek_locations._cache.clear()
  calls = []
  def handle(request):
    calls.append(request)
    if request.url.path.endswith('/oauth/token'):
      return httpx.Response(200, json={'access_token': 'token', 'expires_in': 3600})
    if request.url.path.endswith('/deliverypoints'):
      return httpx.Response(200, json=[{'code': request.url.params['code'], 'location': {'city_code': 44}}])
    return httpx.Response(200, json=[{'code': int(request.url.params.get('code', 44))}])
  class Client(CdekClient):
    def __init__(self, cfg):
      super().__init__(cfg, transport=httpx.MockTransport(handle))
  def route_handle(request):
    if request.url.path.endswith('/oauth/token'):
      return httpx.Response(200, json={'access_token': 'token', 'expires_in': 3600})
    if request.url.path.endswith('/deliverypoints'):
      return httpx.Response(200, json=[{'code': request.url.params['code'], 'status': 'ACTIVE',
        'is_handout': True, 'is_reception': True, 'type': 'PVZ', 'location': {'city_code': 44}}])
    if request.url.path.endswith('/tarifflist'):
      return httpx.Response(200, json={'tariff_codes': [{'tariff_code':136 if mode == 2 else 200+mode,'delivery_mode':mode,'delivery_sum':135} for mode in (1,2,3,4,6,7)]})
    return httpx.Response(200, json={'total_sum':162})
  class RoutingClient(CdekClient):
    def __init__(self, cfg):
      super().__init__(cfg, transport=httpx.MockTransport(route_handle))
  monkeypatch.setattr(cdek_routing, 'CdekClient', RoutingClient)
  monkeypatch.setattr(integrations, 'CdekClient', Client)
  monkeypatch.setattr(cdek_locations, 'CdekClient', Client)
  return calls


def config(**overrides):
  return CdekConfig(account='test-account', secure_password='test-secret',
    from_location={'code': 44, 'address': 'Warehouse'},
    sender={'name': 'Sender', 'phones': [{'number': '+79990000000'}]}, **overrides)


def shipment_request(**overrides):
  data = dict(tariff_code=136, recipient={'name': 'Recipient', 'phones': [{'number': '+79991111111'}]},
    package=dict(weight=350, length=20, width=15, height=10), delivery_point='MSK1',
    delivery_cost='500', reviewed_and_packed=True, recipient_collection_confirmed=True)
  return ShipmentRequest.model_validate(data | overrides)


async def database(scenario):
  engine = create_async_engine('sqlite+aiosqlite:///:memory:')
  try:
    async with engine.begin() as connection:
      await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
      await scenario(session)
  finally:
    await engine.dispose()


async def seed(session, *, paid=True, enabled=True, **options):
  cfg = config(**options)
  session.add(IntegrationConfig(code='cdek', enabled=enabled, config=cfg.stored()))
  product = Product(uuid=uuid4(), name='Jewelry', code='p1', external_code='p1',
    category_id=1, server_updated=datetime.now())
  session.add(product)
  await session.flush()
  variant = ProductVariant(uuid=uuid4(), product_id=product.id, name='Silver ring', code='v1', external_code='v1', sku='v1')
  session.add(variant)
  await session.flush()
  session.add(Offer(variant_id=variant.id, amount=Decimal('1000'), quantity=10, is_active=True))
  payment = Payment(idempotency_key=str(uuid4()), amount_value='3000.00',
    status='succeeded' if paid else 'pending', paid=paid,
    request_payload={'receipt_item_variant_ids': [variant.id], 'receipt': {'items': [
      {'description': variant.name, 'quantity': 3, 'amount': {'value': '1000.00', 'currency': 'RUB'}}]}})
  session.add(payment)
  await session.flush()
  purchase = Purchase(product_ids=[variant.id], properties={}, product_quantities={str(variant.id): 3},
    quantity=3, contact_info={}, final_price=3000, payment_id=payment.id, status=PurchaseStatus.PROCESSING)
  session.add(purchase)
  await session.commit()
  return purchase, cfg


def mock_client(monkeypatch, handler):
  calls = []
  def handle(request):
    if request.url.path.endswith('/oauth/token'):
      return httpx.Response(200, json={'access_token': 'token', 'expires_in': 3600})
    assert request.url.host == 'api.edu.cdek.ru'
    assert request.headers['authorization'] == 'Bearer token'
    calls.append(request)
    return handler(request)
  class Client(CdekClient):
    def __init__(self, cfg):
      super().__init__(cfg, transport=httpx.MockTransport(handle))
  monkeypatch.setattr(cdek, 'CdekClient', Client)
  return calls


def test_registry_exists_on_empty_database_without_inserting_modules(monkeypatch):
  # Legacy environment variables must never provide connection settings.
  for key, value in {'CDEK_ENABLED': 'true', 'CDEK_ACCOUNT': 'legacy-account',
    'CDEK_SECURE_PASSWORD': 'legacy-password', 'CDEK_ENVIRONMENT': 'production',
    'CDEK_FROM_LOCATION': '{"code":44}', 'CDEK_SENDER': '{"name":"Legacy"}'}.items():
    monkeypatch.setenv(key, value)
  async def scenario(session):
    enabled, cfg, saved = await integrations.configuration(session)
    assert 'cdek' in integrations.MODULES
    assert not enabled and cfg.environment == 'test'
    assert cfg.account is None and cfg.secure_password is None
    assert cfg.from_location is None and cfg.sender is None
    assert not saved and not cfg.service_fee_enabled
    assert cfg.estimated_unit_weight == 100
    assert await session.scalar(select(func.count()).select_from(IntegrationConfig)) == 0
  asyncio.run(database(scenario))


def test_configuration_persistence_masks_secrets():
  async def scenario(session):
    result = await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=False, config=config().stored()))
    assert result['source'] == 'database' and not result['enabled']
    assert 'test-secret' not in json.dumps(result)
    assert 'test-account' not in json.dumps(result)
    assert result['secure_password_configured']
    raw = config().stored()
    raw.pop('secure_password')
    raw.pop('account')
    await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=True, config=raw))
    enabled, cfg, _ = await integrations.configuration(session)
    assert enabled and cfg.secure_password.get_secret_value() == 'test-secret'
  asyncio.run(database(scenario))


def test_disabled_database_setting_does_not_fall_back_to_env(monkeypatch):
  monkeypatch.setenv('CDEK_ENABLED', 'true')
  async def scenario(session):
    session.add(IntegrationConfig(code='cdek', enabled=False, config=config().stored()))
    await session.commit()
    with pytest.raises(JSRError, match='disabled'):
      await integrations.configuration(session, require_enabled=True)
  asyncio.run(database(scenario))


def test_panel_can_update_connection_fields_without_losing_other_settings():
  async def scenario(session):
    await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=True, config=config().stored()))
    update = dict(account='new-account', secure_password='new-password',
      from_location={'code': 270, 'address': 'New warehouse'},
      sender={'name': 'New sender', 'phones': [{'number': '+79992222222'}]})
    result = await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=True, config=update))
    row = await session.get(IntegrationConfig, 'cdek')
    assert row.config['account'] == 'new-account'
    assert row.config['secure_password'] == 'new-password'
    assert row.config['from_location']['address'] == 'New warehouse'
    assert row.config['sender']['phones'] == update['sender']['phones']
    assert 'new-password' not in json.dumps(result) and 'new-account' not in json.dumps(result)
    await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=False, config={}))
    _, cfg, _ = await integrations.configuration(session)
    assert cfg.account == 'new-account' and cfg.from_location.code == 270
    assert cfg.sender.name == 'New sender' and cfg.estimated_unit_weight == 100
    assert cfg.secure_password.get_secret_value() == 'new-password'
    # The provider client receives the persisted values, not encoded placeholders.
    def handle(request):
      assert b'client_id=new-account' in request.content
      assert b'client_secret=new-password' in request.content
      return httpx.Response(200, json={'access_token': 'token', 'expires_in': 3600})
    async with CdekClient(cfg, transport=httpx.MockTransport(handle)) as client:
      await client._authorize()
  asyncio.run(database(scenario))


@pytest.mark.parametrize('failure', ['auth', 'city', 'point', 'point_city', 'timeout'])
def test_failed_connection_check_keeps_saved_config(monkeypatch, failure):
  def handle(request):
    if failure == 'timeout':
      raise httpx.ReadTimeout('timeout', request=request)
    if request.url.path.endswith('/oauth/token'):
      assert b'client_id=replacement' in request.content
      assert b'client_secret=replacement-secret' in request.content
      return httpx.Response(401 if failure == 'auth' else 200,
        json={'access_token': 'token', 'expires_in': 3600})
    if request.url.path.endswith('/cities'):
      return httpx.Response(200, json=[] if failure == 'city' else [{'code': 44}])
    return httpx.Response(200, json=[{'code': 'OTHER' if failure == 'point' else 'MSK1',
      'location': {'city_code': 270}}])
  class Client(CdekClient):
    def __init__(self, cfg):
      super().__init__(cfg, transport=httpx.MockTransport(handle))
  monkeypatch.setattr(integrations, 'CdekClient', Client)
  async def scenario(session):
    session.add(IntegrationConfig(code='cdek', enabled=False, config=config().stored()))
    await session.commit()
    expected = {'point': 'not found in test environment', 'point_city': 'city 270 does not match origin city 44',
      'city': 'origin city was not found', 'auth': 'connection check failed', 'timeout': 'connection check failed'}
    with pytest.raises(JSRError, match=expected[failure]):
      await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=True,
        config={'account': 'replacement', 'secure_password': 'replacement-secret', 'shipment_point': 'MSK1'}))
    await session.rollback()
    row = await session.get(IntegrationConfig, 'cdek')
    assert not row.enabled and row.config == config().stored()
  asyncio.run(database(scenario))


def test_connection_check_runs_on_changes_and_reenable(connection_transport):
  async def scenario(session):
    payload = ModuleUpdate(enabled=True, config=config().stored())
    await integrations.save_configuration(session, 'cdek', payload)
    assert len(connection_transport) == 2  # Token + origin city.
    await integrations.save_configuration(session, 'cdek', payload)
    await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=False, config={}))
    assert len(connection_transport) == 2
    await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=True, config={}))
    assert len(connection_transport) == 4
    await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=True, config={'estimated_unit_weight': 200}))
    assert len(connection_transport) == 6
    await integrations.save_configuration(session, 'cdek', ModuleUpdate(enabled=True, config={'shipment_point': 'MSK1'}))
    assert len(connection_transport) == 9
    assert connection_transport[-1].url.params['code'] == 'MSK1'
  asyncio.run(database(scenario))


@pytest.mark.parametrize('stage,environment,host', [
  ('DEV', 'test', 'api.edu.cdek.ru'),
  ('DEV', 'production', 'api.cdek.ru'),
  ('PROD', 'test', 'api.cdek.ru'),
  ('PROD', 'production', 'api.cdek.ru'),
])
def test_stage_and_saved_environment_select_cdek_host(monkeypatch, stage, environment, host):
  monkeypatch.setattr(settings, 'STAGE', stage)
  cfg = config(environment=environment)
  assert cfg.stored()['environment'] == ('production' if stage == 'PROD' else environment)
  assert integrations.describe(integrations.MODULES['cdek'], True, cfg, True)['environment_selectable'] == (stage == 'DEV')
  async def scenario():
    async with CdekClient(cfg) as client:
      assert client._http.base_url.host == host
  asyncio.run(scenario())


def test_calculator_uses_unit_count_and_one_estimated_package(monkeypatch):
  seen = []
  original = cdek.calculate
  async def capture(config, package, **kwargs):
    seen.append(package)
    return await original(config, package, **kwargs)
  monkeypatch.setattr(cdek, 'calculate', capture)
  async def scenario(session):
    await seed(session)
    result = await cdek.quote(session, QuoteRequest(quantity=7, to_location={'code': 270}))
    assert result['estimated'] and result['service_fee'] == '0'
    assert seen == [dict(weight=700, length=20, width=15, height=10)]
    assert result['delivery_mode'] == 1
  asyncio.run(database(scenario))

@pytest.mark.parametrize('paid', [False, True])
def test_create_requires_payment_and_is_idempotent(monkeypatch, paid):
  remote_uuid = str(uuid4())
  calls = mock_client(monkeypatch, lambda request: httpx.Response(202, json={'entity': {'uuid': remote_uuid}}))
  async def scenario(session):
    purchase, _ = await seed(session, paid=paid)
    if not paid:
      with pytest.raises(JSRError, match='paid'):
        await cdek.create_shipment(session, purchase.id, shipment_request())
      assert not calls
      return
    row = await cdek.create_shipment(session, purchase.id, shipment_request())
    assert row.remote_uuid == remote_uuid and row.status == 'accepted'
    await cdek.create_shipment(session, purchase.id, shipment_request())
    assert len(calls) == 1
    body = json.loads(calls[0].content)
    assert len(body['packages']) == 1
    assert body['packages'][0]['weight'] == 350
    assert body['packages'][0]['items'][0]['payment']['value'] == 0
    assert body['packages'][0]['items'][0]['cost'] == 1000
    assert body['delivery_recipient_cost']['value'] == 162
    assert purchase.final_price == 3000
  asyncio.run(database(scenario))


def test_optional_service_fee_only_changes_recipient_collection(monkeypatch):
  calls = mock_client(monkeypatch, lambda request: httpx.Response(202, json={'entity': {'uuid': str(uuid4())}}))
  async def scenario(session):
    purchase, _ = await seed(session, service_fee_enabled=True)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    assert json.loads(calls[0].content)['delivery_recipient_cost']['value'] == 362
    assert purchase.final_price == 3000
  asyncio.run(database(scenario))


@pytest.mark.parametrize('price', [162, None, -1, 'NaN'])
def test_manager_can_omit_delivery_cost_and_use_actual_package(monkeypatch, price):
  requests = []
  def handle(request):
    if request.url.path.endswith('/oauth/token'):
      return httpx.Response(200, json={'access_token':'token','expires_in':3600})
    requests.append(request)
    if request.url.path.endswith('/deliverypoints'):
      return httpx.Response(200, json=[{'code':'MSK1','status':'ACTIVE','is_handout':True,'type':'PVZ','location':{'city_code':44}}])
    if request.url.path.endswith('/tarifflist'):
      return httpx.Response(200,json={'tariff_codes':[{'tariff_code':136,'delivery_mode':2,'delivery_sum':135}]})
    return httpx.Response(200,json={'total_sum':price})
  class Client(CdekClient):
    def __init__(self,cfg):
      super().__init__(cfg,transport=httpx.MockTransport(handle))
  monkeypatch.setattr(cdek_routing,'CdekClient',Client)
  calls = mock_client(monkeypatch,lambda r:httpx.Response(202,json={'entity':{'uuid':str(uuid4())}}))
  async def scenario(session):
    purchase,_=await seed(session)
    if price != 162:
      with pytest.raises(CdekError,match='valid delivery price'):
        await cdek.create_shipment(session,purchase.id,shipment_request(delivery_cost=None))
      assert not calls
      return
    await cdek.create_shipment(session,purchase.id,shipment_request(delivery_cost=None))
    assert json.loads(requests[-1].content)['packages'][0]['weight'] == 350
    assert json.loads(calls[0].content)['delivery_recipient_cost']['value'] == 162
  asyncio.run(database(scenario))


def test_timeout_does_not_duplicate_and_reconciles_by_site_number(monkeypatch):
  remote_uuid = str(uuid4())
  number = None
  def handle(request):
    nonlocal number
    if request.method == 'POST':
      number = json.loads(request.content)['number']
      raise httpx.ReadTimeout('timeout', request=request)
    assert request.url.params['im_number'] == number
    return httpx.Response(200, json={'entity': {'uuid': remote_uuid, 'number': number, 'cdek_number': 123}})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    with pytest.raises(CdekError):
      await cdek.create_shipment(session, purchase.id, shipment_request())
    row = await cdek.create_shipment(session, purchase.id, shipment_request())
    assert row.status == 'unknown' and len(calls) == 1
    row = await cdek.refresh_shipment(session, purchase.id)
    assert row.remote_uuid == remote_uuid and row.tracking_number == '123'
  asyncio.run(database(scenario))


def test_foreign_order_is_rejected_and_delivered_requires_actual_delivered_status(monkeypatch):
  remote_uuid = str(uuid4())
  state = {'status': 'ACCEPTED', 'foreign': False}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
      return httpx.Response(202, json={'entity': {'uuid': remote_uuid}})
    return httpx.Response(200, json={'entity': {'uuid': remote_uuid,
      'number': 'foreign' if state['foreign'] else state['number'],
      'statuses': [{'code': state['status'], 'date_time': '2026-10-26T12:00:00+0300'},
        {'code': 'CREATED', 'date_time': '2026-10-25T12:00:00+0300'}]}})
  mock_client(monkeypatch, handle)
  monkeypatch.setattr(settings, 'MOYSKLAD_CHECKOUT_SYNC_ENABLED', False)
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    state['foreign'] = True
    with pytest.raises(JSRError, match='does not belong'):
      await cdek.refresh_shipment(session, purchase.id)
    state['foreign'] = False
    await cdek.refresh_shipment(session, purchase.id)
    assert purchase.status == PurchaseStatus.PROCESSING  # ACCEPTED without a waybill number is still pending.
    state['status'] = 'DELIVERED'
    # Disabling prevents new shipments, but doesn't interrupt existing tracking.
    (await session.get(IntegrationConfig, 'cdek')).enabled = False
    await session.commit()
    await cdek.refresh_shipment(session, purchase.id)
    assert purchase.status == PurchaseStatus.FINISHED
  asyncio.run(database(scenario))


def test_environment_and_account_identity_guard(monkeypatch):
  mock_client(monkeypatch, lambda r: httpx.Response(202, json={'entity': {'uuid': str(uuid4())}}))
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    row = await session.get(IntegrationConfig, 'cdek')
    row.config = row.config | {'account': 'another-account'}
    await session.commit()
    with pytest.raises(JSRError, match='different'):
      await cdek.refresh_shipment(session, purchase.id)
  asyncio.run(database(scenario))


def test_documents_cancel_and_intake_are_reserved_once(monkeypatch):
  calls = mock_client(monkeypatch, lambda r: httpx.Response(202, json={'entity': {'uuid': str(uuid4())}}))
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    row = await cdek.shipment_for_purchase(session, purchase.id)
    with pytest.raises(JSRError, match='not assigned yet'):
      await cdek.shipment_operation(session, purchase.id, 'waybill')
    assert not row.waybill
    row.tracking_number = 'test-waybill'
    row.registration = {'state': 'success', 'errors': []}
    await session.commit()
    for operation in ('waybill', 'barcode', 'intake', 'cancel'):
      first = await cdek.shipment_operation(session, purchase.id, operation,
        payload={'intake_date': '2026-10-27', 'intake_time_from': '10:00', 'intake_time_to': '18:00'})
      second = await cdek.shipment_operation(session, purchase.id, operation)
      assert first == second
    assert len(calls) == 5
  asyncio.run(database(scenario))


@pytest.mark.parametrize('has_package_id', [True, False])
def test_update_keeps_site_identity_and_prepaid_goods(monkeypatch, has_package_id):
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      body = json.loads(request.content)
      state['number'] = body['number']
      state['package'] = body['packages'][0]
      if has_package_id:
        state['package']['package_id'] = state['uuid']
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state.get('number'),
      'statuses': [{'code': 'CREATED'}], 'packages': [state['package']]}, 'requests': [{'type': 'UPDATE', 'state': 'SUCCESSFUL'}]})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    row = await cdek.create_shipment(session, purchase.id, shipment_request())
    await cdek.update_shipment(session, purchase.id, shipment_request(delivery_point='MSK2'))
    await cdek.update_shipment(session, purchase.id, shipment_request(delivery_point='MSK2'))
    assert len([r for r in calls if r.method != 'GET']) == 2
    last = next(r for r in reversed(calls) if r.method == 'PATCH')
    body = json.loads(last.content)
    if has_package_id:
      assert body['packages'][0]['package_id'] == state['uuid']
    else:
      assert 'packages' not in body
    assert body['uuid'] == row.remote_uuid
    assert body['delivery_point'] == 'MSK2' and 'number' not in body
  asyncio.run(database(scenario))


@pytest.mark.parametrize('overrides', [dict(reviewed_and_packed=False), dict(recipient_collection_confirmed=False),
  dict(to_location={'code': 44, 'address': 'Street'}), dict(package=dict(weight=0, length=1, width=1, height=1))])
def test_shipment_validation(overrides):
  with pytest.raises(ValidationError):
    shipment_request(**overrides)


@pytest.mark.parametrize('fields', [
  {'contragent_type': 'INDIVIDUAL', 'company': 'Company'},
  {'contragent_type': 'INDIVIDUAL', 'tin': '1234567890'},
  {'contragent_type': 'LEGAL_ENTITY', 'tin': '1234567890'},
  {'contragent_type': 'LEGAL_ENTITY', 'company': 'Company'},
  {'contragent_type': 'LEGAL_ENTITY', 'company': 'Company', 'tin': '123456789e'},
  {'contragent_type': 'LEGAL_ENTITY', 'company': 'Company', 'tin': 1234567890},
  {'contragent_type': ''},
  {'company': 'Company', 'company_name': 'Different company'},
])
def test_contragent_conflicts_are_rejected_for_shipments_and_saved_delivery(fields):
  from src.schemas.delivery import PurchaseDelivery
  recipient = {'name': 'Receiver', 'phones': [{'number': '+79991111111'}], **fields}
  with pytest.raises(ValidationError):
    shipment_request(recipient=recipient)
  async def scenario(session):
    purchase, _ = await seed(session)
    before = purchase.delivery
    with pytest.raises(JSRError):
      await integrations.delivery_selection(session, PurchaseDelivery(module='cdek', data={'recipient': recipient}))
    assert purchase.delivery == before
  asyncio.run(database(scenario))


@pytest.mark.parametrize('fields', [
  {}, {'contragent_type': 'INDIVIDUAL', 'company': '', 'tin': ''},
  {'contragent_type': 'LEGAL_ENTITY', 'company': 'Company', 'tin': '1234567890'},
  {'contragent_type': 'LEGAL_ENTITY', 'company_name': 'Company', 'tin': '012345678901'},
])
def test_valid_contragent_is_normalized_consistently(fields):
  from src.schemas.delivery import PurchaseDelivery
  recipient = {'name': 'Receiver', 'phones': [{'number': '+79991111111'}], **fields}
  request = shipment_request(recipient=recipient)
  async def scenario(session):
    await seed(session)
    selection = await integrations.delivery_selection(session, PurchaseDelivery(module='cdek', data={'recipient': recipient}))
    saved = selection['data']['recipient']
    assert saved['contragent_type'] == request.recipient.contragent_type
    assert saved['company'] == request.recipient.company and saved['tin'] == request.recipient.tin
    assert 'company_name' not in saved
    if saved['tin']:
      assert isinstance(saved['tin'], str) and saved['tin'] == fields['tin']
  asyncio.run(database(scenario))


def test_cdek_client_auth_refresh_and_redacts_provider_error():
  calls = []
  def handle(request):
    calls.append(request)
    if request.url.path.endswith('/oauth/token'):
      assert b'grant_type=client_credentials' in request.content
      return httpx.Response(200, json={'access_token': str(len(calls)), 'expires_in': 3600})
    if len(calls) == 2:
      return httpx.Response(401)
    return httpx.Response(400, json={'errors': [{'message': 'secret personal details'}]})
  async def scenario():
    async with CdekClient(config(), transport=httpx.MockTransport(handle)) as client:
      with pytest.raises(CdekError) as error:
        await client.request('GET', '/v2/orders')
      assert 'secret personal details' not in str(error.value)
    assert len(calls) == 4
  asyncio.run(scenario())


def test_api_access_and_module_discovery():
  async def scenario(session):
    app = FastAPI()
    app.include_router(router)
    async def db_override():
      yield session
    app.dependency_overrides[get_db] = db_override
    @app.middleware('http')
    async def identify(request: Request, call_next):
      request.state.user_uid = request.headers.get('x-test-user')
      return await call_next(request)
    @app.exception_handler(JSRError)
    async def error(request, exc):
      return JSONResponse(status_code=exc.status, content={'message': str(exc)})
    for uid, role in [('owner1', 'owner'), ('intern', 'internal'), ('managr', 'manager')]:
      session.add(User(uid=uid, email=f'{uid}@test.local', password='password', reg_ip='127.0.0.1', role=role))
    await session.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
      result = await client.get('/api/delivery/modules')
      assert result.status_code == 200 and result.json() == {'items': []}
      assert (await client.get('/api/integrations', headers={'x-test-user': 'intern'})).status_code == 403
      assert (await client.get('/api/integrations', headers={'x-test-user': 'managr'})).status_code == 403
      assert (await client.get('/api/integrations', headers={'x-test-user': 'owner1'})).status_code == 200
      modules_url = '/api/integrations/modules'
      owner = {'x-test-user': 'owner1'}
      for uid in ('intern', 'managr'):
        assert (await client.get(modules_url, headers={'x-test-user': uid})).status_code == 403
      assert (await client.get(modules_url, headers=owner)).json() == {
        'items': [{'code': 'cdek', 'name': 'СДЭК', 'type': 'delivery', 'enabled': False}]}
      assert (await client.get(modules_url + '?enabled=true', headers=owner)).json() == {'items': []}
      single_url = '/api/integrations/cdek'
      assert (await client.get(single_url, headers=owner)).json()['code'] == 'cdek'
      assert (await client.get('/api/integrations/unknown', headers=owner)).status_code == 404
      for uid in ('intern', 'managr'):
        assert (await client.get(single_url, headers={'x-test-user': uid})).status_code == 403
      payload = {'enabled': True, 'config': config().stored()}
      for uid in ('intern', 'managr'):
        denied = await client.put('/api/integrations/cdek', headers={'x-test-user': uid}, json=payload)
        assert denied.status_code == 403
      saved = await client.put('/api/integrations/cdek', headers={'x-test-user': 'owner1'}, json=payload)
      assert saved.status_code == 200 and saved.json()['source'] == 'database'
      assert 'test-secret' not in saved.text and 'test-account' not in saved.text
      read = await client.get('/api/integrations', headers={'x-test-user': 'owner1'})
      assert read.json()['items'][0]['config']['from_location']['address'] == 'Warehouse'
      assert 'test-secret' not in read.text and 'test-account' not in read.text
      single = await client.get(single_url, headers=owner)
      assert single.status_code == 200 and single.json()['config']['from_location']['address'] == 'Warehouse'
      assert 'test-secret' not in single.text and 'test-account' not in single.text
      assert 'Warehouse' not in (await client.get('/api/delivery/modules')).text
      active = await client.get(modules_url + '?enabled=true', headers=owner)
      assert active.json() == {'items': [{'code': 'cdek', 'name': 'СДЭК', 'type': 'delivery', 'enabled': True}]}
      assert (await client.get(modules_url + '?type=payment', headers=owner)).json() == {'items': []}
      assert (await client.get(modules_url + '?type=delivery&enabled=true', headers=owner)).json() == active.json()
      available = (await client.get('/api/delivery/modules')).json()['items']
      assert available[0]['code'] == 'cdek' and available[0]['type'] == 'delivery'
      assert (await client.get(modules_url + '?enabled=false', headers=owner)).json() == {'items': []}
      # A module list remains readable even if connection settings need repair.
      row = await session.get(IntegrationConfig, 'cdek')
      row.enabled, row.config = False, {'environment': 'production', 'unknown': 'invalid'}
      session.add(IntegrationConfig(code='removed-provider', enabled=True, config={}))
      await session.commit()
      assert (await client.get(modules_url, headers=owner)).json() == {
        'items': [{'code': 'cdek', 'name': 'СДЭК', 'type': 'delivery', 'enabled': False}]}
      assert (await client.get('/api/delivery/shipments', headers={'x-test-user': 'intern'})).status_code == 403
  asyncio.run(database(scenario))


def test_delivered_state_never_calls_moysklad(monkeypatch):
  state = {}
  remote_uuid = str(uuid4())
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
      return httpx.Response(202, json={'entity': {'uuid': remote_uuid}})
    return httpx.Response(200, json={'entity': {'uuid': remote_uuid, 'number': state['number'],
      'statuses': [{'code': 'DELIVERED', 'date_time': '2026-10-26T12:00:00+0300'}]}})
  mock_client(monkeypatch, handle)
  async def fail(*args, **kwargs):
    raise JSRError(status=502, message='MoySklad unavailable')
  from src.services import purchase_sync
  monkeypatch.setattr(purchase_sync, 'sync_purchase_status', fail)
  async def scenario(session):
    purchase, _ = await seed(session)
    purchase_id = purchase.id
    await cdek.create_shipment(session, purchase_id, shipment_request())
    row = await cdek.refresh_shipment(session, purchase_id)
    assert row.json['status'] == 'DELIVERED'
    assert 'operations' not in row.json
    assert not hasattr(cdek, 'sync_purchase_status')
    await session.refresh(purchase)
    assert purchase.status == PurchaseStatus.FINISHED
  asyncio.run(database(scenario))


def test_manual_finish_waits_for_cdek_confirmation(monkeypatch):
  from src.api.purchases import finish_purchase
  mock_client(monkeypatch, lambda r: httpx.Response(202, json={'entity': {'uuid': str(uuid4())}}))
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    with pytest.raises(JSRError, match='confirm delivery'):
      await finish_purchase(purchase.id, session)
  asyncio.run(database(scenario))


def test_rejected_create_can_be_explicitly_retried(monkeypatch):
  state = {'reject': True}
  def handle(request):
    if state['reject']:
      return httpx.Response(400, json={'errors': [{'code': 'invalid'}]})
    return httpx.Response(202, json={'entity': {'uuid': str(uuid4())}})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    with pytest.raises(CdekError):
      await cdek.create_shipment(session, purchase.id, shipment_request())
    state['reject'] = False
    row = await cdek.create_shipment(session, purchase.id, shipment_request())
    assert row.status == 'rejected' and len(calls) == 1
    row = await cdek.create_shipment(session, purchase.id, shipment_request(), retry_rejected=True)
    assert row.status == 'accepted' and len(calls) == 2
    assert await session.scalar(select(func.count()).select_from(DeliveryShipment)) == 1
  asyncio.run(database(scenario))


def test_update_can_revert_to_earlier_destination(monkeypatch):
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state.get('number'),
      'statuses': [{'code': 'CREATED'}], 'packages': [{'number': '1', 'package_id': state['uuid']}]}, 'requests': [{'type': 'UPDATE', 'state': 'SUCCESSFUL'}]})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    await cdek.update_shipment(session, purchase.id, shipment_request(delivery_point='MSK2'))
    await cdek.update_shipment(session, purchase.id, shipment_request(delivery_point='MSK3'))
    await cdek.update_shipment(session, purchase.id, shipment_request(delivery_point='MSK2'))
    assert len([r for r in calls if r.method != 'GET']) == 4
  asyncio.run(database(scenario))


def test_changed_catalog_price_keeps_paid_prices(monkeypatch):
  calls = mock_client(monkeypatch, lambda r: httpx.Response(202, json={'entity': {'uuid': str(uuid4())}}))
  async def scenario(session):
    purchase, _ = await seed(session)
    offer = (await session.execute(select(Offer))).scalar_one()
    offer.amount = Decimal('1500')
    variant = await session.get(ProductVariant, offer.variant_id)
    variant.name = 'Renamed product'
    await session.commit()
    await cdek.create_shipment(session, purchase.id, shipment_request())
    items = json.loads(calls[0].content)['packages'][0]['items']
    assert items[0]['cost'] == 1000 and items[0]['name'] == 'Silver ring'
    assert items[0]['payment']['value'] == 0
  asyncio.run(database(scenario))


def test_purchase_delivery_can_be_saved_without_payment_or_moysklad_calls(monkeypatch):
  from unittest.mock import AsyncMock
  from src.api import purchases
  from src.schemas.purchase import PurchaseUpdateRequest, PurchaseCreateRequest
  forbidden = AsyncMock(side_effect=AssertionError('External purchase sync must not run'))
  monkeypatch.setattr(purchases, '_start_purchase_payment', forbidden)
  monkeypatch.setattr(purchases, 'sync_purchase', forbidden)
  monkeypatch.setattr(purchases, 'sync_purchase_status', forbidden)
  selection = {'module': 'cdek', 'data': {'delivery_point': 'MSK2'}}
  checkout = PurchaseCreateRequest.model_validate({'customer': {'name': 'Receiver', 'phone': '+79991111111',
    'email': 'test@example.com'}, 'items': [{'id': 1, 'quantity': {'value': 1}}], 'price': 1000,
    'delivery': selection})
  assert checkout.delivery.model_dump() == selection
  async def scenario(session):
    purchase, _ = await seed(session)
    response = await purchases.update_purchase(purchase.id, PurchaseUpdateRequest(delivery=selection), session)
    assert response['delivery'] == selection
    assert purchase.payment.paid and purchase.status == PurchaseStatus.PROCESSING
    response = await purchases.update_purchase(purchase.id, PurchaseUpdateRequest(delivery=None), session)
    assert response['delivery'] is None
    forbidden.assert_not_awaited()
  asyncio.run(database(scenario))


def test_document_error_is_kept_in_its_own_field_and_can_be_retried(monkeypatch):
  remote_uuid = str(uuid4())
  def handle(request):
    if request.method == 'GET':
      return httpx.Response(200, json={'entity': {'uuid': remote_uuid}, 'requests': [
        {'state': 'INVALID', 'errors': [{'code': 'v2_order_invalid', 'message': 'Waybill number is not assigned'}]}],
        'unneeded_provider_data': 'do not store'})
    return httpx.Response(202, json={'entity': {'uuid': remote_uuid}})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    row = await cdek.create_shipment(session, purchase.id, shipment_request())
    row.tracking_number = '123'
    row.registration = {'state': 'success', 'errors': []}
    await session.commit()
    await cdek.shipment_operation(session, purchase.id, 'waybill')
    result = await cdek.document(session, purchase.id, 'waybill')
    assert result['state'] == 'rejected' and result['errors'][0]['code'] == 'v2_order_invalid'
    await session.refresh(row)
    assert row.waybill == result and not row.barcode
    assert 'unneeded_provider_data' not in json.dumps(row.json)
    assert not {'environment', 'request_payload', 'response_payload', 'operations'} & row.json.keys()
    assert purchase.delivery['module'] == 'cdek' and row.details['package']['weight'] == 350
    await cdek.shipment_operation(session, purchase.id, 'waybill')
    assert len([r for r in calls if r.url.path == '/v2/print/orders' and r.method == 'POST']) == 2
  asyncio.run(database(scenario))


def test_registration_rejection_has_priority_over_accepted_status(monkeypatch):
  state = {}
  remote_uuid = str(uuid4())
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
      return httpx.Response(202, json={'entity': {'uuid': remote_uuid}})
    return httpx.Response(200, json={'entity': {'uuid': remote_uuid, 'number': state['number'],
      'statuses': [{'code': 'ACCEPTED'}]}, 'requests': [{'type': 'CREATE', 'state': 'INVALID',
      'errors': [{'code': 'bad_phone', 'message': 'Invalid recipient phone'}]}]})
  mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    row = await cdek.refresh_shipment(session, purchase.id)
    assert row.status == 'rejected' and row.registration['errors'][0]['code'] == 'bad_phone'
    assert purchase.status == PurchaseStatus.PROCESSING
  asyncio.run(database(scenario))


def test_city_search_is_bounded_filtered_and_cached(monkeypatch):
  requests = []
  def handle(request):
    if request.url.path.endswith('/oauth/token'):
      return httpx.Response(200, json={'access_token':'token','expires_in':3600})
    requests.append(request)
    assert request.url.path == '/v2/location/suggest/cities'
    assert request.url.params['country_code'] == 'RU'
    return httpx.Response(200, json=[{'code':i,'city':'Город','region':'Область','country_code':'RU'} for i in range(1,40)])
  class Client(CdekClient):
    def __init__(self,cfg):
      super().__init__(cfg,transport=httpx.MockTransport(handle))
  monkeypatch.setattr(cdek_locations,'CdekClient',Client)
  async def scenario(session):
    await seed(session)
    items = await cdek_locations.search_cities(session,'Мос')
    assert len(items) == 20 and items[0]['id'] == '1'
    assert await cdek_locations.search_cities(session,'мос') == items
    assert len(requests) == 1
  asyncio.run(database(scenario))


def test_purchase_response_does_not_request_city_directory(monkeypatch):
  from src.api.purchases import _serialize_purchase_with_refs
  async def forbidden(*args, **kwargs):
    raise AssertionError('Purchase must not request CDEK cities')
  monkeypatch.setattr(cdek_locations,'search_cities',forbidden)
  async def scenario(session):
    purchase, _ = await seed(session)
    result = await _serialize_purchase_with_refs(session,purchase)
    assert 'cdek_city_codes' not in result
  asyncio.run(database(scenario))


def test_new_migration_matches_models_and_can_downgrade():
  import importlib.util
  from pathlib import Path
  from alembic.migration import MigrationContext
  from alembic.operations import Operations
  from sqlalchemy import create_engine, inspect, text
  path = Path(__file__).resolve().parents[1] / 'alembic/versions/2e8c6a4d9b10_add_delivery_integrations.py'
  spec = importlib.util.spec_from_file_location('delivery_migration', path)
  migration = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(migration)
  path = path.parent / '4b91c7d8e205_simplify_delivery_and_restore_purchase_delivery.py'
  spec = importlib.util.spec_from_file_location('compact_delivery_migration', path)
  compact = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(compact)
  engine = create_engine('sqlite:///:memory:')
  try:
    with engine.begin() as connection:
      connection.execute(text('CREATE TABLE purchases (id INTEGER PRIMARY KEY, contact_info JSON)'))
      with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        from sqlalchemy import MetaData, Table
        legacy = Table('delivery_shipments', MetaData(), autoload_with=connection)
        connection.execute(text("INSERT INTO purchases (id, contact_info) VALUES (1, '{}')"))
        connection.execute(legacy.insert().values(purchase_id=1, provider='cdek', environment='test',
          account_fingerprint='test', external_number='WEB-17', remote_uuid=str(uuid4()), status='ACCEPTED',
          request_payload={'tariff_code': 136, 'delivery_point': 'MSK2', 'recipient': {'name': 'Receiver'},
            'packages': [{'weight': 300, 'length': 20, 'width': 15, 'height': 10, 'items': []}]},
          response_payload={'entity': {'uuid': str(uuid4())}, 'requests': [{'state': 'ACCEPTED'}]},
          operations={'waybill': {'uuid': str(uuid4()), 'state': 'accepted', 'result': {'requests': [
            {'state': 'INVALID', 'errors': [{'code': 'v2_order_invalid', 'message': 'Order is not registered'}]}]}}}))
        compact.upgrade()
        for model in (IntegrationConfig, DeliveryShipment):
          actual = {c['name'] for c in inspect(connection).get_columns(model.__tablename__)}
          assert actual == set(model.__table__.columns.keys())
        assert connection.scalar(text('SELECT COUNT(*) FROM integration_configs')) == 0
        table = Table('delivery_shipments', MetaData(), autoload_with=connection)
        row = connection.execute(select(table)).mappings().one()
        assert row['waybill']['state'] == 'rejected'
        assert row['waybill']['errors'][0]['code'] == 'v2_order_invalid'
        assert row['details']['package']['weight'] == 300
        purchase_table = Table('purchases', MetaData(), autoload_with=connection)
        assert connection.scalar(select(purchase_table.c.delivery))['module'] == 'cdek'
        compact.downgrade()
        migration.downgrade()
        assert inspect(connection).get_table_names() == ['purchases']
  finally:
    engine.dispose()


@pytest.mark.parametrize('status', ['RECEIVED_AT_SHIPMENT_WAREHOUSE', 'TAKEN_BY_COURIER', 'DELIVERED', 'REMOVED'])
def test_fresh_cdek_status_blocks_purchase_delivery_changes(monkeypatch, status):
  from src.schemas.delivery import PurchaseDelivery
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state.get('number'),
      'statuses': [{'code': status}]}})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    before = dict(purchase.delivery)
    with pytest.raises(JSRError):
      await cdek.save_purchase_delivery(session, purchase.id,
        PurchaseDelivery(module='cdek', data={'delivery_point': 'MSK2'}))
    assert purchase.delivery == before
    assert not any(r.method == 'PATCH' for r in calls)
  asyncio.run(database(scenario))


def test_purchase_delivery_save_updates_cdek_and_preserves_other_data(monkeypatch):
  from src.api import purchases
  from src.schemas.purchase import PurchaseUpdateRequest
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state.get('number'),
      'statuses': [{'code': 'CREATED'}], 'packages': [{'number': '1', 'package_id': state['uuid']}]}, 'requests': [{'type': 'UPDATE', 'state': 'SUCCESSFUL'}]})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    await cdek.create_shipment(session, purchase.id, shipment_request())
    response = await purchases.update_purchase(purchase.id,
      PurchaseUpdateRequest(delivery={'module': 'cdek', 'data': {'delivery_point': 'MSK2', 'city_name': 'Москва'}}), session)
    assert isinstance(response['updated_ts'], int)
    assert response['delivery']['data']['delivery_point'] == 'MSK2'
    assert purchase.delivery['data']['delivery_point'] == 'MSK2'
    assert purchase.delivery['data']['city_name'] == 'Москва'
    assert purchase.delivery['data']['package']['weight'] == 350
    assert len([r for r in calls if r.method == 'PATCH']) == 1
  asyncio.run(database(scenario))


@pytest.mark.parametrize('tariff,expected', [(None, 137), (136, 136), (999, None)])
def test_automatic_and_manual_tariff_selection(monkeypatch, tariff, expected):
  calls = []
  def handle(request):
    if request.url.path.endswith('/oauth/token'):
      return httpx.Response(200, json={'access_token':'token','expires_in':3600})
    calls.append(request)
    if request.url.path.endswith('/deliverypoints'):
      assert request.url.params['length'] == '20'
      return httpx.Response(200, json=[{'code':'MSK1','status':'ACTIVE','type':'PVZ',
        'is_handout':True,'location':{'city_code':44}}])
    if request.url.path.endswith('/tarifflist'):
      return httpx.Response(200,json={'tariff_codes':[
        {'tariff_code':136,'delivery_mode':2,'delivery_sum':200},
        {'tariff_code':137,'delivery_mode':2,'delivery_sum':100},
        {'tariff_code':138,'delivery_mode':1,'delivery_sum':1}]})
    return httpx.Response(200,json={'total_sum':120})
  class Client(CdekClient):
    def __init__(self,cfg):
      super().__init__(cfg,transport=httpx.MockTransport(handle))
  monkeypatch.setattr(cdek_routing,'CdekClient',Client)
  async def scenario():
    if expected is None:
      with pytest.raises(JSRError):
        await cdek_routing.calculate(config(),dict(weight=300,length=20,width=15,height=10),delivery_point='MSK1',tariff_code=tariff)
    else:
      result=await cdek_routing.calculate(config(),dict(weight=300,length=20,width=15,height=10),delivery_point='MSK1',tariff_code=tariff)
      assert result['tariff_code']==expected and result['price']==120
      assert json.loads(calls[-1].content)['tariff_code']==expected
  asyncio.run(scenario())


@pytest.mark.parametrize('override', [None, {'status':'CLOSED'}, {'is_handout':False},
  {'weight_max':0.1}, {'type':'POSTAMAT','weight_max':30}])
def test_point_restrictions_prevent_creating_order(override):
  office={'code':'MSK1','status':'ACTIVE','type':'PVZ','is_handout':True,'location':{'city_code':44}}
  if override:
    office.update(override)
  async def scenario():
    async with CdekClient(config(),transport=httpx.MockTransport(lambda request:
      httpx.Response(200,json={'access_token':'token','expires_in':3600}) if request.url.path.endswith('/oauth/token')
      else httpx.Response(200,json=[] if override is None else [office]))) as client:
      with pytest.raises(JSRError):
        await cdek_routing.point(client,'MSK1',dict(weight=16000 if office['type']=='POSTAMAT' else 300,
          length=20,width=15,height=10))
  asyncio.run(scenario())


@pytest.mark.parametrize('outcome', ['SUCCESSFUL','INVALID'])
def test_async_change_is_applied_only_after_confirmation(monkeypatch, outcome):
  from src.schemas.delivery import PurchaseDelivery
  state={'uuid':str(uuid4()),'phase':'before'}
  def handle(request):
    if request.method=='POST':
      state['number']=json.loads(request.content)['number']
    if request.method=='PATCH':
      state['phase']='pending'
      return httpx.Response(202,json={'entity':{'uuid':state['uuid']},'requests':[{'type':'UPDATE','state':'ACCEPTED'}]})
    return httpx.Response(200,json={'entity':{'uuid':state['uuid'],'number':state.get('number'),
      'statuses':[{'code':'CREATED'}], 'packages': [{'number': '1', 'package_id': state['uuid']}]},'requests':[] if state['phase']=='before' else [
      {'type':'UPDATE','state':outcome if state['phase']=='confirmed' else 'ACCEPTED',
      'errors':[{'code':'invalid','message':'Rejected'}] if state['phase']=='confirmed' and outcome=='INVALID' else []}]})
  mock_client(monkeypatch,handle)
  async def scenario(session):
    purchase,_=await seed(session)
    row=await cdek.create_shipment(session,purchase.id,shipment_request())
    await cdek.save_purchase_delivery(session,purchase.id,PurchaseDelivery(module='cdek',
      data={'delivery_point':'MSK2','package':dict(weight=700,length=30,width=20,height=10)}))
    assert purchase.delivery['data']['delivery_point']=='MSK1'
    assert row.details['package']['weight']==350 and row.editing['changes']['package']['weight']==700
    from src.api.purchases import _serialize_purchase_with_refs
    from src.schemas.purchase import PurchaseResponse
    purchase.contact_info={'name':'Customer','phone':'+79991111111'}
    await session.commit()
    await session.refresh(purchase)
    response=PurchaseResponse.model_validate(await _serialize_purchase_with_refs(session,purchase))
    assert response.delivery_editable is False and response.delivery_update_status=='accepted'
    state['phase']='confirmed'
    await cdek.refresh_shipment(session,purchase.id)
    if outcome=='SUCCESSFUL':
      assert row.details['package']['weight']==700
      assert purchase.delivery['data']['delivery_point']=='MSK2'
    else:
      assert row.details['package']['weight']==350
      assert purchase.delivery['data']['delivery_point']=='MSK1' and row.editing['state']=='rejected'
    assert cdek.can_edit(row)
  asyncio.run(database(scenario))


def test_webhook_token_and_foreign_shipments(monkeypatch):
  from src.services import cdek_webhooks
  from unittest.mock import AsyncMock
  refresh=AsyncMock()
  monkeypatch.setattr(cdek,'refresh_shipment',refresh)
  async def scenario(session):
    purchase,_=await seed(session,webhook_secret='x'*32,webhooks_enabled=True)
    notice=cdek_webhooks.Notification(type='ORDER_STATUS',uuid=uuid4())
    with pytest.raises(JSRError):
      await cdek_webhooks.receive(session,'wrong',notice)
    assert (await cdek_webhooks.receive(session,'x'*32,notice))['ignored']
    assert not refresh.called
    row=DeliveryShipment(purchase_id=purchase.id,provider='cdek',account_fingerprint='test',external_number='WEB',
      remote_uuid=str(notice.uuid),status='CREATED',details={},registration={})
    session.add(row)
    await session.commit()
    await cdek_webhooks.receive(session,'x'*32,notice)
    refresh.assert_awaited_once_with(session,purchase.id)
  asyncio.run(database(scenario))


def test_webhook_subscriptions_are_idempotent_and_secrets_are_hidden(monkeypatch):
  from src.services import cdek_webhooks
  rows=[]
  def handle(request):
    if request.url.path.endswith('/oauth/token'):
      return httpx.Response(200,json={'access_token':'token','expires_in':3600})
    if request.method=='GET':
      return httpx.Response(200,json=rows)
    body=json.loads(request.content)
    rows.append(body)
    return httpx.Response(200,json={'entity':{'uuid':str(uuid4())}})
  class Client(CdekClient):
    def __init__(self,cfg):
      super().__init__(cfg,transport=httpx.MockTransport(handle))
  monkeypatch.setattr(cdek_webhooks,'CdekClient',Client)
  async def scenario(session):
    result=await integrations.save_configuration(session,'cdek',ModuleUpdate(enabled=True,
      config=config(webhook_url='https://example.test/webhooks/cdek',webhooks_enabled=True).stored()))
    _,cfg,_=await integrations.configuration(session)
    secret=cfg.webhook_secret.get_secret_value()
    assert len(secret)>=32 and secret not in json.dumps(result)
    assert (await cdek_webhooks.subscribe(session))['created']==3
    assert (await cdek_webhooks.subscribe(session))['created']==0
    assert len(rows)==3 and all('token=' in row['url'] for row in rows)
  asyncio.run(database(scenario))


def test_package_changes_always_recalculate_price(monkeypatch):
  state={'uuid':str(uuid4())}
  def handle(request):
    if request.method=='POST':
      state['number']=json.loads(request.content)['number']
    return httpx.Response(200,json={'entity':{'uuid':state['uuid'],'number':state.get('number'),
      'statuses':[{'code':'CREATED'}], 'packages': [{'number': '1', 'package_id': state['uuid']}]},'requests':[{'type':'UPDATE','state':'SUCCESSFUL'}]})
  calls=mock_client(monkeypatch,handle)
  async def calculation(config,package,**kwargs):
    return {'tariff_code':136,'price':Decimal(package['weight'])/10}
  monkeypatch.setattr(cdek,'calculate',calculation)
  async def scenario(session):
    purchase,_=await seed(session)
    row=await cdek.create_shipment(session,purchase.id,shipment_request(delivery_cost='999'))
    assert row.details['delivery_cost']=='35.0'
    await cdek.update_shipment(session,purchase.id,shipment_request(package=dict(weight=700,length=20,width=15,height=10),delivery_cost='999'))
    patch=next(request for request in calls if request.method=='PATCH')
    assert json.loads(patch.content)['delivery_recipient_cost']['value']==70
    assert row.details['delivery_cost']=='70.0' and purchase.final_price==3000
  asyncio.run(database(scenario))


def test_webhooks_are_disabled_by_default(monkeypatch):
  from src.services import cdek_webhooks
  from unittest.mock import AsyncMock
  refresh=AsyncMock()
  monkeypatch.setattr(cdek,'refresh_shipment',refresh)
  async def scenario(session):
    await seed(session)
    with pytest.raises(JSRError,match='выключены'):
      await cdek_webhooks.subscribe(session)
    result=await cdek_webhooks.receive(session,None,cdek_webhooks.Notification(type='ORDER_STATUS',uuid=uuid4()))
    assert result['ignored'] and not refresh.called
  asyncio.run(database(scenario))


@pytest.mark.parametrize('change', ['quantity', 'price', 'currency', 'ids', 'total', 'nan', 'duplicate'])
def test_invalid_paid_receipt_blocks_cdek(monkeypatch, change):
  from src.services.paid_items import paid_items
  async def scenario(session):
    purchase, _ = await seed(session)
    payment = await session.get(Payment, purchase.payment_id)
    data = json.loads(json.dumps(payment.request_payload))
    row = data['receipt']['items'][0]
    if change == 'quantity':
      row['quantity'] = 2
    elif change == 'price':
      row['amount']['value'] = '999'
    elif change == 'currency':
      row['amount']['currency'] = 'USD'
    elif change == 'ids':
      data['receipt_item_variant_ids'] = [999999]
    elif change == 'total':
      payment.amount_value = '2999'
    elif change == 'nan':
      row['amount']['value'] = 'NaN'
    elif change == 'duplicate':
      data['receipt']['items'].append(row.copy())
      data['receipt_item_variant_ids'] *= 2
    payment.request_payload = data
    with pytest.raises(JSRError, match='Paid receipt does not match'):
      await paid_items(session, purchase)
  asyncio.run(database(scenario))


def test_legacy_receipt_matches_and_caches_ids():
  from src.services.paid_items import paid_items
  async def scenario(session):
    purchase, _ = await seed(session)
    payment = await session.get(Payment, purchase.payment_id)
    payment.request_payload = {'receipt': payment.request_payload['receipt']}
    items = await paid_items(session, purchase)
    assert items[0]['cost'] == 1000
    assert payment.request_payload['receipt_item_variant_ids'] == list(purchase.product_quantities)
  asyncio.run(database(scenario))


def test_missing_local_receipt_recovers_from_yookassa(monkeypatch):
  from unittest.mock import AsyncMock
  from src.services import paid_items
  async def scenario(session):
    purchase, _ = await seed(session)
    payment = await session.get(Payment, purchase.payment_id)
    receipt = payment.request_payload['receipt']
    payment.request_payload = {}
    payment.external_payment_id = 'test-payment'
    fetch = AsyncMock(return_value=receipt)
    monkeypatch.setattr(paid_items, 'get_yookassa_receipt', fetch)
    assert (await paid_items.paid_items(session, purchase))[0]['cost'] == 1000
    await paid_items.paid_items(session, purchase)
    fetch.assert_awaited_once_with('test-payment')
  asyncio.run(database(scenario))


def test_legacy_receipt_with_changed_name_requires_review():
  from src.services.paid_items import paid_items
  async def scenario(session):
    purchase, _ = await seed(session)
    payment = await session.get(Payment, purchase.payment_id)
    payment.request_payload = {'receipt': payment.request_payload['receipt']}
    variant = await session.get(ProductVariant, int(next(iter(purchase.product_quantities))))
    variant.name = 'Changed'
    with pytest.raises(JSRError, match='Paid receipt does not match'):
      await paid_items(session, purchase)
  asyncio.run(database(scenario))


def test_payment_saves_local_item_ids_without_sending_them_to_yookassa(monkeypatch):
  from unittest.mock import AsyncMock
  from sqlalchemy.orm import selectinload
  from src.api import purchases
  monkeypatch.setattr(settings, 'YOOKASSA_RETURN_URL', 'https://example.com/return')
  create = AsyncMock(return_value={'id': 'test-payment', 'status': 'succeeded', 'paid': True})
  monkeypatch.setattr(purchases, 'create_yookassa_payment', create)
  async def scenario(session):
    purchase, _ = await seed(session, paid=False)
    purchase.contact_info = {'name': 'Buyer', 'email': 'buyer@example.com'}
    variant = (await session.execute(select(ProductVariant).options(selectinload(ProductVariant.offer)))).scalar_one()
    payment = await purchases._create_card_payment_for_purchase(session=session, purchase=purchase,
      products_by_id={variant.id: variant}, quantities_by_product={variant.id: 3})
    assert payment.request_payload['receipt_item_variant_ids'] == [variant.id]
    assert 'receipt_item_variant_ids' not in create.call_args.kwargs['payload']
    saved = json.dumps(payment.request_payload)
    variant.offer.amount = Decimal('1500')
    await purchases._create_card_payment_for_purchase(session=session, purchase=purchase,
      products_by_id={variant.id: variant}, quantities_by_product={variant.id: 3})
    assert json.dumps(payment.request_payload) == saved
    create.assert_awaited_once()
  asyncio.run(database(scenario))


@pytest.mark.parametrize('ambiguous', [False, True])
def test_yookassa_receipt_recovery_request(monkeypatch, ambiguous):
  from src.services import yookassa
  monkeypatch.setattr(settings, 'YOOKASSA_SHOP_ID', 'test-shop')
  monkeypatch.setattr(settings, 'YOOKASSA_SECRET_KEY', 'test-secret')
  original_client = httpx.AsyncClient
  def handle(request):
    assert request.url.path.endswith('/receipts')
    assert request.url.params['payment_id'] == 'payment-id'
    receipt = {'type': 'payment', 'status': 'succeeded', 'payment_id': 'payment-id', 'items': []}
    return httpx.Response(200, json={'items': [receipt, receipt] if ambiguous else [receipt]})
  monkeypatch.setattr(yookassa.httpx, 'AsyncClient', lambda **kw: original_client(
    **kw, transport=httpx.MockTransport(handle)))
  async def scenario():
    if ambiguous:
      with pytest.raises(JSRError, match='unique successful'):
        await yookassa.get_yookassa_receipt('payment-id')
    else:
      assert (await yookassa.get_yookassa_receipt('payment-id'))['payment_id'] == 'payment-id'
  asyncio.run(scenario())


def test_widget_offices_are_scoped_cached_and_filtered(monkeypatch):
  from src.services import cdek_widget
  cdek_widget._cache.clear()
  def handle(request):
    assert request.url.params['city_code'] == '44'
    assert request.url.params['country_code'] == 'RU'
    assert request.url.params['is_handout'] == 'true'
    office = {'code': 'MSK1', 'status': 'ACTIVE', 'is_handout': True, 'location': {'country_code': 'RU'}}
    return httpx.Response(200, json=[office, {**office, 'status': 'CLOSED'},
      {**office, 'location': {'country_code': 'KZ'}}])
  calls = mock_client(monkeypatch, handle)
  monkeypatch.setattr(cdek_widget, 'CdekClient', cdek.CdekClient)
  async def scenario(session):
    await seed(session)
    data = {'action': 'offices', 'size': 1}
    rows = await cdek_widget.service(session, data)
    assert [r['code'] for r in rows] == ['MSK1']
    assert await cdek_widget.service(session, data) == rows
    assert len(calls) == 1
  asyncio.run(database(scenario))


def test_widget_calculation_uses_configured_origin(monkeypatch):
  from src.services import cdek_widget
  def handle(request):
    body = json.loads(request.content)
    assert request.url.path == '/v2/calculator/tarifflist'
    assert body['from_location']['code'] == 44
    assert body['type'] == 1 and body['currency'] == 1
    return httpx.Response(200, json={'tariff_codes': [
      {'tariff_code': 1, 'delivery_mode': 1}, {'tariff_code': 2, 'delivery_mode': 4}]})
  mock_client(monkeypatch, handle)
  monkeypatch.setattr(cdek_widget, 'CdekClient', cdek.CdekClient)
  async def scenario(session):
    await seed(session)
    result = await cdek_widget.service(session, {'action': 'calculate',
      'packages': [{'weight': 300, 'length': 20, 'width': 15, 'height': 10}],
      'from_location': {'code': 999}, 'to_location': {'code': 137}})
    assert result == {'tariff_codes': [{'tariff_code': 1, 'delivery_mode': 1}]}
  asyncio.run(database(scenario))


@pytest.mark.parametrize('data', [
  {'action': 'unknown'},
  {'action': 'offices', 'type': 'invalid'},
  {'action': 'offices', 'city_code': -1},
  {'action': 'byCoordinate', 'latitude_right_top': 'NaN'},
  {'action': 'calculate', 'packages': []},
])
def test_widget_rejects_invalid_parameters(data):
  from src.services import cdek_widget
  async def scenario(session):
    await seed(session)
    with pytest.raises(JSRError):
      await cdek_widget.service(session, data)
  asyncio.run(database(scenario))


def test_widget_polygon_contract_and_large_viewport(monkeypatch):
  from src.services import cdek_widget
  cdek_widget._cache.clear()
  def handle(request):
    assert request.url.path == '/v2/deliverypoints/byPolygons'
    assert request.url.params['longitude_left_bottom'] == '37.0'
    return httpx.Response(200, json=[])
  calls = mock_client(monkeypatch, handle)
  monkeypatch.setattr(cdek_widget, 'CdekClient', cdek.CdekClient)
  async def scenario(session):
    await seed(session)
    data = dict(action='byCoordinate', latitude_right_top=56, latitude_left_bottom=55,
      longitude_right_top=38, longitude_left_bottom=37)
    assert await cdek_widget.service(session, data) == []
    assert await cdek_widget.service(session, {**data, 'latitude_left_bottom': 30}) == []
    assert len(calls) == 1
  asyncio.run(database(scenario))


def test_widget_pickup_selection_uses_automatic_tariff_and_estimated_package():
  from src.schemas.delivery import WidgetSelection
  from src.services import cdek_widget
  async def scenario(session):
    await seed(session)
    result = await cdek_widget.selection(session, WidgetSelection(quantity=3, delivery_point='MSK1'))
    assert result['module'] == 'cdek'
    assert result['data']['package']['weight'] == 300
    assert result['data']['tariff_code'] == 136
    assert result['data']['delivery_cost'] == 162
    assert result['data']['delivery_point'] == 'MSK1'
  asyncio.run(database(scenario))


def test_widget_courier_selection_resolves_city_from_coordinates(monkeypatch):
  from src.schemas.delivery import WidgetSelection
  from src.services import cdek_widget
  def handle(request):
    if request.url.path.endswith('/coordinates'):
      assert request.url.params['longitude'] == '37.6'
      return httpx.Response(200, json={'code': 44, 'city': 'Москва'})
    return httpx.Response(200, json=[{'code': 44, 'country_code': 'RU'}])
  mock_client(monkeypatch, handle)
  monkeypatch.setattr(cdek_widget, 'CdekClient', cdek.CdekClient)
  async def scenario(session):
    await seed(session)
    result = await cdek_widget.selection(session, WidgetSelection(quantity=2, address='Москва, Ленина, 1',
      longitude=37.6, latitude=55.7))
    assert result['data']['to_location'] == {'code': 44, 'country_code': 'RU', 'address': 'Москва, Ленина, 1'}
    assert result['data']['city_name'] == 'Москва'
    assert result['data']['package']['weight'] == 200
    assert 'delivery_point' not in result['data']
  asyncio.run(database(scenario))


def test_widget_routes_accept_get_post_and_never_expose_credentials():
  from src.services import cdek_widget
  async def scenario(session):
    await seed(session)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
      response = await client.get('/api/delivery/cdek/widget/config?quantity=3')
      assert response.status_code == 200
      assert response.json()['package']['weight'] == 300
      assert 'account' not in response.text and 'secret' not in response.text
      response = await client.get('/api/delivery/cdek/widget', params={
        'action': 'byCoordinate', 'latitude_right_top': 60, 'latitude_left_bottom': 10,
        'longitude_right_top': 80, 'longitude_left_bottom': 20})
      assert response.json() == []
      assert response.headers['x-service-version'] == cdek_widget.VERSION
      response = await client.post('/api/delivery/cdek/widget', json={
        'action': 'byCoordinate', 'latitude_right_top': 60, 'latitude_left_bottom': 10,
        'longitude_right_top': 80, 'longitude_left_bottom': 20})
      assert response.json() == [] and response.status_code == 200
  asyncio.run(database(scenario))


def test_widget_disabled_module_is_not_available():
  from src.services import cdek_widget
  async def scenario(session):
    await seed(session, enabled=False)
    with pytest.raises(JSRError, match='disabled'):
      await cdek_widget.service(session, {'action': 'offices'})
  asyncio.run(database(scenario))


def test_widget_courier_selection_rejects_foreign_city(monkeypatch):
  from src.schemas.delivery import WidgetSelection
  from src.services import cdek_widget
  def handle(request):
    if request.url.path.endswith('/coordinates'):
      return httpx.Response(200, json={'code': 44, 'city': 'City'})
    return httpx.Response(200, json=[{'code': 44, 'country_code': 'KZ'}])
  mock_client(monkeypatch, handle)
  monkeypatch.setattr(cdek_widget, 'CdekClient', cdek.CdekClient)
  async def scenario(session):
    await seed(session)
    with pytest.raises(JSRError, match='только по России'):
      await cdek_widget.selection(session, WidgetSelection(quantity=1, address='Address',
        latitude=55, longitude=37))
  asyncio.run(database(scenario))


@pytest.mark.parametrize('data', [
  {'quantity': 0, 'delivery_point': 'MSK1'},
  {'quantity': 1, 'address': 'Address'},
  {'quantity': 1, 'delivery_point': 'MSK1', 'latitude': 55, 'longitude': 37},
  {'quantity': 1, 'address': 'Address', 'latitude': float('nan'), 'longitude': 37},
])
def test_widget_selection_requires_one_valid_destination(data):
  from src.schemas.delivery import WidgetSelection
  with pytest.raises(ValidationError):
    WidgetSelection.model_validate(data)


@pytest.mark.parametrize('initial,expected', [
  (PurchaseStatus.CREATED, PurchaseStatus.ASSEMBLING),
  (PurchaseStatus.AWAITING_PAYMENT, PurchaseStatus.ASSEMBLING),
  (PurchaseStatus.PROCESSING, PurchaseStatus.ASSEMBLING),
  (PurchaseStatus.ASSEMBLING, PurchaseStatus.ASSEMBLING),
  (PurchaseStatus.DELIVERING, PurchaseStatus.DELIVERING),
  (PurchaseStatus.FINISHED, PurchaseStatus.FINISHED),
])
def test_payment_enters_assembly_without_regressing_delivery(monkeypatch, initial, expected):
  from unittest.mock import AsyncMock
  from src.services import payment_sync
  monkeypatch.setattr(payment_sync, 'sync_purchase_status', AsyncMock())
  async def scenario(session):
    purchase, _ = await seed(session)
    purchase.status = initial
    await session.commit()
    payment = await session.get(Payment, purchase.payment_id)
    await payment_sync.apply_successful_payment(session, payment, purchase)
    assert purchase.status == expected
    await payment_sync.apply_successful_payment(session, payment, purchase)
    assert purchase.status == expected
  asyncio.run(database(scenario))


@pytest.mark.parametrize('remote_status,registration,expected,dispatch', [
  ('ACCEPTED', 'ACCEPTED', PurchaseStatus.ASSEMBLING, False),
  ('ACCEPTED', 'SUCCESSFUL', PurchaseStatus.ASSEMBLING, True),
  ('ACCEPTED', 'INVALID', PurchaseStatus.ASSEMBLING, False),
  ('RECEIVED_AT_SHIPMENT_WAREHOUSE', 'SUCCESSFUL', PurchaseStatus.DELIVERING, False),
  ('TAKEN_BY_COURIER', 'SUCCESSFUL', PurchaseStatus.DELIVERING, False),
  ('DELIVERED', 'SUCCESSFUL', PurchaseStatus.FINISHED, False),
])
def test_cdek_registration_and_physical_delivery_are_separate(monkeypatch, remote_status, registration, expected, dispatch):
  from src.api import purchases
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
      return httpx.Response(202, json={'entity': {'uuid': state['uuid']}})
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state['number'],
      'cdek_number': '123456', 'statuses': [{'code': remote_status}]},
      'requests': [{'type': 'CREATE', 'state': registration}]})
  mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    purchase.status = PurchaseStatus.ASSEMBLING
    await session.commit()
    await cdek.create_shipment(session, purchase.id, shipment_request())
    row = await cdek.refresh_shipment(session, purchase.id)
    assert purchase.status == expected
    assert cdek.can_dispatch(purchase, row) is dispatch
    response = await purchases.get_purchase(purchase.id, session)
    assert response['delivery_status']['tracking_number'] == '123456'
    assert response['delivery_can_dispatch'] is dispatch
    assert response['delivery_status']['registration']['state'] == {
      'ACCEPTED': 'accepted', 'SUCCESSFUL': 'success', 'INVALID': 'rejected'}[registration]
  asyncio.run(database(scenario))


def test_manual_cdek_dispatch_requires_confirmed_packed_shipment(monkeypatch):
  from src.api import purchases
  monkeypatch.setattr(settings, 'MOYSKLAD_CHECKOUT_SYNC_ENABLED', False)
  state = {'uuid': str(uuid4()), 'registration': 'ACCEPTED'}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
      return httpx.Response(202, json={'entity': {'uuid': state['uuid']}})
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state['number'],
      'cdek_number': '123456', 'statuses': [{'code': 'ACCEPTED'}]},
      'requests': [{'type': 'CREATE', 'state': state['registration']}]})
  mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    purchase.status = PurchaseStatus.ASSEMBLING
    purchase.delivery = {'module': 'cdek', 'data': {}}
    await session.commit()
    with pytest.raises(JSRError, match='Сначала соберите'):
      await purchases.mark_purchase_delivering(purchase.id, session)
    row = await cdek.create_shipment(session, purchase.id, shipment_request())
    with pytest.raises(JSRError, match='СДЭК должен подтвердить'):
      await purchases.mark_purchase_delivering(purchase.id, session)
    state['registration'] = 'SUCCESSFUL'
    row.details = {**row.details, 'reviewed_and_packed': False}
    await session.commit()
    with pytest.raises(JSRError, match='СДЭК должен подтвердить'):
      await purchases.mark_purchase_delivering(purchase.id, session)
    row.details = {**row.details, 'reviewed_and_packed': True}
    row.editing = {'state': 'accepted', 'changes': dict(row.details)}
    await session.commit()
    with pytest.raises(JSRError, match='СДЭК должен подтвердить'):
      await purchases.mark_purchase_delivering(purchase.id, session)
    row.editing = {}
    await session.commit()
    response = await purchases.mark_purchase_delivering(purchase.id, session)
    assert response['status'] == 'delivering'
  asyncio.run(database(scenario))


def test_assembling_migration_upgrades_and_downgrades_sqlite():
  import importlib.util
  from pathlib import Path
  from alembic.migration import MigrationContext
  from alembic.operations import Operations
  from sqlalchemy import create_engine, text
  path = Path(__file__).resolve().parents[1] / 'alembic/versions/6c28d90ea413_add_purchase_assembling_status.py'
  spec = importlib.util.spec_from_file_location('assembly_migration', path)
  migration = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(migration)
  engine = create_engine('sqlite:///:memory:')
  try:
    with engine.begin() as connection:
      connection.execute(text('CREATE TABLE purchases (id INTEGER PRIMARY KEY, status VARCHAR(16) NOT NULL)'))
      with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        connection.execute(text("INSERT INTO purchases VALUES (1, 'ASSEMBLING')"))
        migration.downgrade()
      assert connection.scalar(text('SELECT status FROM purchases WHERE id=1')) == 'PROCESSING'
  finally:
    engine.dispose()


def test_cdek_purchase_without_shipment_cannot_be_finished():
  from src.api import purchases
  async def scenario(session):
    purchase, _ = await seed(session)
    purchase.status = PurchaseStatus.ASSEMBLING
    purchase.delivery = {'module': 'cdek', 'data': {}}
    await session.commit()
    with pytest.raises(JSRError, match='CDEK must confirm delivery'):
      await purchases.finish_purchase(purchase.id, session)
    assert purchase.status == PurchaseStatus.ASSEMBLING
  asyncio.run(database(scenario))


@pytest.mark.parametrize('initial', [PurchaseStatus.ASSEMBLING, PurchaseStatus.DELIVERING])
def test_saving_ready_delivery_creates_shipment_and_repairs_legacy_status(monkeypatch, initial):
  from src.schemas.delivery import PurchaseDelivery
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
      return httpx.Response(202, json={'entity': {'uuid': state['uuid']}})
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state['number'],
      'cdek_number': '123456', 'statuses': [{'code': 'ACCEPTED'}]},
      'requests': [{'type': 'CREATE', 'state': 'SUCCESSFUL'}]})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    purchase.status = initial
    purchase.delivery = {'module': 'cdek', 'data': {'city_name': 'Москва'}}
    await session.commit()
    value = PurchaseDelivery(module='cdek', data=shipment_request().model_dump(mode='json'))
    await cdek.save_purchase_delivery(session, purchase.id, value)
    row = await cdek.shipment_for_purchase(session, purchase.id)
    assert row.remote_uuid == state['uuid']
    assert purchase.status == PurchaseStatus.ASSEMBLING
    assert purchase.delivery['data']['city_name'] == 'Москва'
    await cdek.save_purchase_delivery(session, purchase.id, value)
    assert len([r for r in calls if r.method == 'POST']) == 1
    assert purchase.status == PurchaseStatus.ASSEMBLING
  asyncio.run(database(scenario))


def test_saving_package_changes_creates_then_updates_cdek(monkeypatch):
  from src.schemas.delivery import PurchaseDelivery
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
      return httpx.Response(202, json={'entity': {'uuid': state['uuid']}})
    if request.method == 'PATCH':
      assert json.loads(request.content)['packages'][0]['length'] == 30
      return httpx.Response(202, json={'entity': {'uuid': state['uuid']},
        'requests': [{'type': 'UPDATE', 'state': 'SUCCESSFUL'}]})
    return httpx.Response(200, json={'entity': {'uuid': state['uuid'], 'number': state['number'],
      'statuses': [{'code': 'ACCEPTED'}], 'packages': [{'number': '1', 'package_id': state['uuid']}]}, 'requests': [{'type': 'CREATE', 'state': 'SUCCESSFUL'}]})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    data = shipment_request().model_dump(mode='json')
    await cdek.save_purchase_delivery(session, purchase.id, PurchaseDelivery(module='cdek', data=data))
    data = {**data, 'package': {**data['package'], 'length': 30}}
    await cdek.save_purchase_delivery(session, purchase.id, PurchaseDelivery(module='cdek', data=data))
    assert purchase.delivery['data']['package']['length'] == 30
    assert [r.method for r in calls].count('POST') == 1
    assert [r.method for r in calls].count('PATCH') == 1
  asyncio.run(database(scenario))


def test_saving_unpaid_ready_delivery_does_not_create_cdek(monkeypatch):
  from src.schemas.delivery import PurchaseDelivery
  calls = mock_client(monkeypatch, lambda r: pytest.fail('Must not send an unpaid order'))
  async def scenario(session):
    purchase, _ = await seed(session, paid=False)
    with pytest.raises(JSRError, match='must be paid'):
      await cdek.save_purchase_delivery(session, purchase.id,
        PurchaseDelivery(module='cdek', data=shipment_request().model_dump(mode='json')))
    assert not calls
  asyncio.run(database(scenario))


def test_rejected_unregistered_shipment_can_be_corrected_by_saving(monkeypatch):
  from src.schemas.delivery import PurchaseDelivery
  state = {'reject': True}
  def handle(request):
    if state['reject']:
      return httpx.Response(400, json={'errors': [{'code': 'invalid_package', 'message': 'Invalid package'}]})
    return httpx.Response(202, json={'entity': {'uuid': str(uuid4())}})
  calls = mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    value = PurchaseDelivery(module='cdek', data=shipment_request().model_dump(mode='json'))
    with pytest.raises(CdekError):
      await cdek.save_purchase_delivery(session, purchase.id, value)
    row = await cdek.shipment_for_purchase(session, purchase.id)
    assert row.status == 'rejected' and not row.remote_uuid
    assert cdek.can_edit(row)
    state['reject'] = False
    await cdek.save_purchase_delivery(session, purchase.id, value)
    assert row.remote_uuid and row.status == 'accepted'
    assert len(calls) == 2
  asyncio.run(database(scenario))


def test_package_edit_survives_pending_registration(monkeypatch):
  from src.schemas.delivery import PurchaseDelivery
  order_uuid, package_id = str(uuid4()), str(uuid4())
  state = {'registered': False}

  def handle(request):
    if request.method == 'POST':
      state['body'] = json.loads(request.content)
      return httpx.Response(202, json={'entity': {'uuid': order_uuid},
        'requests': [{'type': 'CREATE', 'state': 'ACCEPTED'}]})
    if request.method == 'PATCH':
      assert json.loads(request.content)['packages'][0]['package_id'] == package_id
      return httpx.Response(202, json={'requests': [{'type': 'UPDATE', 'state': 'SUCCESSFUL'}]})
    package = dict(state['body']['packages'][0])
    if state['registered']:
      package['package_id'] = package_id
    return httpx.Response(200, json={'entity': {'uuid': order_uuid, 'number': state['body']['number'],
      'packages': [package], 'statuses': [{'code': 'CREATED' if state['registered'] else 'ACCEPTED'}]},
      'requests': [{'type': 'CREATE', 'state': 'SUCCESSFUL' if state['registered'] else 'ACCEPTED'}]})

  calls = mock_client(monkeypatch, handle)

  async def scenario(session):
    purchase, _ = await seed(session)
    row = await cdek.create_shipment(session, purchase.id, shipment_request())
    selection = PurchaseDelivery(module='cdek', data={'package': dict(weight=700, length=30, width=20, height=10)})
    await cdek.save_purchase_delivery(session, purchase.id, selection)
    assert cdek.has_delivery_draft(purchase)
    assert purchase.delivery['data']['package']['weight'] == 700
    assert row.details['package']['weight'] == 350
    assert not any(request.method == 'PATCH' for request in calls)
    state['registered'] = True
    await cdek.save_purchase_delivery(session, purchase.id, PurchaseDelivery.model_validate(purchase.delivery))
    assert not cdek.has_delivery_draft(purchase)
    assert row.details['package']['weight'] == 700

  asyncio.run(database(scenario))


def test_selected_environment_is_saved_and_connection_uses_its_host(connection_transport):
  async def scenario(session):
    await seed(session)
    response = await integrations.save_configuration(session, 'cdek',
      ModuleUpdate(enabled=True, config={'environment': 'production'}))
    row = await session.get(IntegrationConfig, 'cdek')
    assert row.config['environment'] == 'production'
    assert response['config']['environment'] == 'production'
    assert connection_transport[-1].url.host == 'api.cdek.ru'
    assert row.config['account'] == 'test-account'
    assert row.config['secure_password'] == 'test-secret'
  asyncio.run(database(scenario))


@pytest.mark.parametrize('legal', [False, True])
def test_refresh_preserves_recipient_type_and_clears_individual_company(monkeypatch, legal):
  state = {'uuid': str(uuid4())}
  def handle(request):
    if request.method == 'POST':
      state['number'] = json.loads(request.content)['number']
    return httpx.Response(200, json={'entity': {
      'uuid': state['uuid'], 'number': state['number'],
      'statuses': [{'code': 'ACCEPTED'}],
      'recipient': {'name': 'Recipient', 'company': 'Company' if legal else 'Recipient',
        'tin': '1234567890', 'contragent_type': 'LEGAL_ENTITY'},
    }, 'requests': [{'type': 'CREATE', 'state': 'SUCCESSFUL'}]})
  mock_client(monkeypatch, handle)
  async def scenario(session):
    purchase, _ = await seed(session)
    recipient = {'name': 'Recipient', 'phones': [{'number': '+79991111111'}],
      'contragent_type': 'LEGAL_ENTITY' if legal else 'INDIVIDUAL'}
    if legal:
      recipient.update(company='Company', tin='1234567890')
    row = await cdek.create_shipment(session, purchase.id, shipment_request(recipient=recipient))
    await cdek.refresh_shipment(session, purchase.id)
    saved = row.details['recipient']
    assert saved['name'] == 'Recipient'
    assert saved['contragent_type'] == recipient['contragent_type']
    assert saved['company'] == ('Company' if legal else None)
    assert saved['tin'] == ('1234567890' if legal else None)
    assert purchase.delivery['data']['recipient'] == saved
  asyncio.run(database(scenario))


@pytest.mark.parametrize('tracking_number', [None, '1234567890'])
def test_public_purchase_response_contains_cdek_waybill(monkeypatch, tracking_number):
  from unittest.mock import AsyncMock
  from src.api import purchases
  from src.schemas.purchase import PurchaseTrackingResponse
  async def scenario(session):
    purchase, _ = await seed(session)
    purchase.contact_info = {'name': 'Recipient', 'phone': '+79991111111'}
    purchase.delivery = {'module': 'cdek', 'data': {'delivery_point': 'MSK1'}}
    await session.commit()
    await session.refresh(purchase)
    if tracking_number:
      session.add(DeliveryShipment(purchase_id=purchase.id, provider='cdek',
        account_fingerprint='test', external_number='test-public-tracking', tracking_number=tracking_number, status='DELIVERED'))
      await session.commit()
    payment = await session.get(Payment, purchase.payment_id)
    monkeypatch.setattr(purchases, 'refresh_payment_state', AsyncMock(return_value=payment))
    result = await purchases.get_purchase_by_uuid(purchase.uuid, session)
    response = PurchaseTrackingResponse.model_validate(result).model_dump(exclude_none=True)
    assert 'tracking_number' not in response['purchase']
    delivery = response['purchase']['delivery']
    assert delivery['module'] == 'cdek'
    assert delivery['data'] == {'delivery_point': 'MSK1'}
    assert delivery.get('tracking_number') == tracking_number
    assert delivery.get('status') == ('DELIVERED' if tracking_number else None)
    assert purchase.delivery == {'module': 'cdek', 'data': {'delivery_point': 'MSK1'}}
    assert response['payment']['paid'] is True
  asyncio.run(database(scenario))

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from time import perf_counter
from typing import Any
from urllib.parse import parse_qsl, urlencode

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from src.api import routers
from src.core.action_logging import WebhookAccessFilter, get_actions_logger
from src.core.config import settings
from src.core.database import session_maker
from src.exceptions import JSRError
from src.exceptions.base import BaseError
from src.schemas import AdminProductsResponse, ProductResponse, ProductsAttributesResponse, ProductsResponse, PurchasesResponse
from src.services import ServerSettings
from src.services.cdek import run_cdek_sync
from src.services.cdek_client import CdekError
from src.services.moysklad_client import MoySkladClient
from src.services.moysklad_sync import run_moysklad_sync
from src.services.moysklad_webhook_registration import (
  manage_webhooks,
  registration_lock,
)
from src.utils.auth import extract_bearer_token, user_from_token


@asynccontextmanager
async def lifespan(app: FastAPI):
  async with session_maker() as session:
    await ServerSettings.load(session)
  logger = logging.getLogger('uvicorn.error')
  if settings.STAGE == 'DEV':
    logger.info('MoySklad webhook registration skipped: DEV environment')
  elif settings.MOYSKLAD_TOKEN and settings.MOYSKLAD_WEBHOOK_URL:
    try:
      async with registration_lock, MoySkladClient(timeout=5.0) as client:
        result = await manage_webhooks(client, 'startup')
      logger.info('MoySklad webhooks: enabled=%d/%d created=%d updated=%d',
        result['enabled'], result['expected'], result['created'], result['updated'])
    except Exception as exc:  # noqa: BLE001
      logger.warning('MoySklad webhook registration failed (%s)', type(exc).__name__)
  else:
    logger.warning('MoySklad webhook registration skipped: token or webhook URL not configured')
  sync_task = asyncio.create_task(run_moysklad_sync()) if settings.MOYSKLAD_TOKEN else None
  cdek_sync_task = asyncio.create_task(run_cdek_sync())
  try:
    yield
  finally:
    cdek_sync_task.cancel()
    with suppress(asyncio.CancelledError):
      await cdek_sync_task
    if sync_task:
      sync_task.cancel()
      with suppress(asyncio.CancelledError):
        await sync_task


app = FastAPI(title="nascrystal API", version="0.1.0", lifespan=lifespan)
_SUCCESS_WRAP_EXCLUDED_PATHS = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
# FastAPI already encoded these response models. None can contain an outer success envelope.
_PLAIN_JSON_MODELS = (AdminProductsResponse, ProductsResponse, ProductResponse, ProductsAttributesResponse, PurchasesResponse)
SECURED = '/api'
ACTION_LOGGING_PREFIXES = ("/api",)
actions_logger = get_actions_logger()
logging.getLogger('uvicorn.access').addFilter(WebhookAccessFilter())
BODY_LOG_PREVIEW_LIMIT = 500
BODY_LOG_CAPTURE_LIMIT = 64 * 1024
SENSITIVE_BODY_KEYS = {
  "config",
  "recipient",
  "sender",
  "authorization",
  "password",
  "token",
  "access_token",
  "refresh_token",
  "secret",
  "secret_key",
  "yookassa_secret_key",
  "email",
  "phone",
  "address",
  "username",
  "contact_info",
  "customer",
  "idempotency_key",
  "external_payment_id",
  "confirmation_url",
  "return_url",
  "request_payload",
  "response_payload",
  "notification_payload",
  "authorization_details",
  "payment_method",
  "card",
  "first6",
  "last4",
  "expiry_month",
  "expiry_year",
}
SENSITIVE_BODY_KEY_FRAGMENTS = ("token", "secret", "password")


def _is_sensitive_log_key(key: Any) -> bool:
  normalized_key = str(key).lower()
  return normalized_key in SENSITIVE_BODY_KEYS or any(fragment in normalized_key for fragment in SENSITIVE_BODY_KEY_FRAGMENTS)


def _client_ip(request: Request) -> str:
  forwarded = request.headers.get("x-forwarded-for")
  if forwarded:
    return forwarded.split(",")[0].strip()
  return request.client.host if request.client else "0.0.0.0"


def _path_with_query(request: Request) -> str:
  path = str(request.url.path)
  if request.url.query:
    sanitized_query = urlencode(
      [
        (key, "***" if _is_sensitive_log_key(key) else value)
        for key, value in parse_qsl(request.url.query, keep_blank_values=True)
      ]
    )
    path = f"{path}?{sanitized_query}"
  return path


def _sanitize_log_payload(payload: Any) -> Any:
  if isinstance(payload, dict):
    return {
      key: "***" if _is_sensitive_log_key(key) else _sanitize_log_payload(value)
      for key, value in payload.items()
    }
  if isinstance(payload, list):
    return [_sanitize_log_payload(item) for item in payload]
  return payload


def _short_body(body: bytes, content_type: str) -> str:
  if not body:
    return "-"

  if "application/json" in content_type:
    try:
      payload = _sanitize_log_payload(json.loads(body))
      preview = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (UnicodeDecodeError, json.JSONDecodeError):
      preview = body.decode("utf-8", errors="replace")
  elif content_type.startswith("text/"):
    preview = body.decode("utf-8", errors="replace")
  else:
    return f"<{len(body)} bytes>"

  preview = " ".join(preview.split())
  if len(preview) > BODY_LOG_PREVIEW_LIMIT:
    return f"{preview[:BODY_LOG_PREVIEW_LIMIT]}...<{len(body)} bytes>"
  return preview


def _can_capture_body(response: Response) -> bool:
  content_type = response.headers.get("content-type", "")
  if "application/json" not in content_type and not content_type.startswith("text/"):
    return False

  content_length = response.headers.get("content-length")
  if content_length is None:
    return True
  try:
    return int(content_length) <= BODY_LOG_CAPTURE_LIMIT
  except ValueError:
    return False


async def _restore_request_body(request: Request, body: bytes) -> None:
  async def receive() -> dict:
    return {"type": "http.request", "body": body, "more_body": False}

  request._receive = receive


@app.middleware("http")
async def jwt_auth_middleware(request: Request, call_next):
  if request.method == "OPTIONS" or not request.url.path.startswith(SECURED):
    return await call_next(request)

  token = extract_bearer_token(request.headers.get("authorization"))
  if not token:
    return JSONResponse(status_code=401, content={"status": "error", "message": "unauthorized"})

  async with session_maker() as session:
    try:
      user = await user_from_token(token, session)
    except JSRError as exc:
      return JSONResponse(status_code=exc.status, content={"status": "error", "message": str(exc).lower()})

  request.state.user_uid = user.uid
  return await call_next(request)


@app.middleware("http")
async def success_response_wrapper(request: Request, call_next):
  response = await call_next(request)

  if request.url.path in _SUCCESS_WRAP_EXCLUDED_PATHS:
    return response

  content_type = response.headers.get("content-type", "")
  if response.status_code != 200 or "application/json" not in content_type:
    return response

  body_bytes = b"".join([chunk async for chunk in response.body_iterator])

  route = request.scope.get("route")
  if body_bytes and getattr(route, "response_model", None) in _PLAIN_JSON_MODELS:
    # Avoid building a second full Python object graph for catalog and order lists.
    wrapped = Response(
      content=b"".join((b'{"status":"success","body":', body_bytes, b'}')),
      media_type="application/json",
    )
    for key, value in response.headers.items():
      if key.lower() not in {"content-length", "content-type"}:
        wrapped.headers[key] = value
    return wrapped

  if not body_bytes:
    payload = None
  else:
    try:
      payload = json.loads(body_bytes)
    except json.JSONDecodeError:
      # If the payload is not valid JSON, keep original payload unchanged.
      passthrough = Response(content=body_bytes, status_code=response.status_code, media_type=response.media_type)
      for key, value in response.headers.items():
        if key.lower() not in {"content-length", "content-type"}:
          passthrough.headers[key] = value
      return passthrough

  if isinstance(payload, dict) and payload.get("status") == "success" and "body" in payload:
    wrapped = payload
  else:
    wrapped = {"status": "success", "body": payload}

  wrapped_response = JSONResponse(status_code=response.status_code, content=wrapped)
  for key, value in response.headers.items():
    if key.lower() not in {"content-length", "content-type"}:
      wrapped_response.headers[key] = value
  return wrapped_response


@app.middleware("http")
async def actions_logging_middleware(request: Request, call_next):
  if not request.url.path.startswith(ACTION_LOGGING_PREFIXES):
    return await call_next(request)

  started_at = perf_counter()
  client_ip = _client_ip(request)
  path = _path_with_query(request)
  request_body = await request.body()
  await _restore_request_body(request, request_body)
  request_content_type = request.headers.get("content-type", "")
  actions_logger.info(
    "incoming method=%s path=%s ip=%s user_uid=%s body=%s",
    request.method,
    path,
    client_ip,
    getattr(request.state, "user_uid", None) or "-",
    _short_body(request_body, request_content_type),
  )

  try:
    response = await call_next(request)
  except Exception:
    duration_ms = round((perf_counter() - started_at) * 1000, 2)
    user_uid = getattr(request.state, "user_uid", None)
    actions_logger.exception(
      "outgoing method=%s path=%s status=500 duration_ms=%.2f ip=%s user_uid=%s body=-",
      request.method,
      path,
      duration_ms,
      client_ip,
      user_uid or "-",
    )
    raise

  duration_ms = round((perf_counter() - started_at) * 1000, 2)
  user_uid = getattr(request.state, "user_uid", None)
  response_content_type = response.headers.get("content-type", "")
  response_body_preview = "-"

  if _can_capture_body(response):
    response_body = b""
    async for chunk in response.body_iterator:
      response_body += chunk

    response_body_preview = _short_body(response_body, response_content_type)
    passthrough = Response(
      content=response_body,
      status_code=response.status_code,
      media_type=response.media_type,
    )
    for key, value in response.headers.items():
      if key.lower() != "content-length":
        passthrough.headers[key] = value
    response = passthrough

  actions_logger.info(
    "outgoing method=%s path=%s status=%s duration_ms=%.2f ip=%s user_uid=%s body=%s",
    request.method,
    path,
    response.status_code,
    duration_ms,
    client_ip,
    user_uid or "-",
    response_body_preview,
  )
  return response


@app.exception_handler(BaseError)
async def base_error_handler(request: Request, exc: BaseError):
  return JSONResponse(status_code=exc.status, content=exc.json)


@app.exception_handler(CdekError)
async def cdek_error_handler(request: Request, exc: CdekError):
  return JSONResponse(status_code=502, content={'status': 'error', 'message': str(exc),
    'ambiguous': exc.ambiguous, 'errors': exc.errors})


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
  if exc.status_code == 404:
    message = "not found"
  elif isinstance(exc.detail, str):
    message = exc.detail
  else:
    message = "error"
  return JSONResponse(status_code=exc.status_code, content={"status": "error", "message": message})


@app.get("/health")
async def health() -> dict[str, str]:
  return {"status": "ok"}

for r in routers:
  app.include_router(r)
  

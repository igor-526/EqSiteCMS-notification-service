# mypy: ignore-errors
# Backend-only fixture exporter: imports resolve in the sibling backend lockfile env, not this service.
"""Run from backend with PYTHONPATH=src in its own uv environment.

Exports production HTTP notify -> production serializer, with only NATS replaced.
Synthetic fixture only; no lifespan, broker, persistence or provider connections.
"""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi.testclient import TestClient
from nats.js.api import PubAck
from pydantic import SecretStr

from clients.nats.client import NatsJetstreamClient
from clients.nats.publisher import CallbackRequestEventPublisher
from core.protocols.callback_service import CallbackServiceClientProtocol
from core.schemas.callbackrequest import CallbackRequestOutDto
from depends.publishers import get_callback_request_event_publisher
from depends.services import get_callback_service_client
from depends.utils import get_session
from main import app
from settings import NatsSettings, settings

body = {
    "event_id": "10000000-0000-4000-8000-000000000001",
    "occurred_at": "2026-08-27T12:00:00Z",
    "equestrian_id": "20000000-0000-4000-8000-000000000002",
    "callback_request_id": "30000000-0000-4000-8000-000000000003",
    "phone": "+70000000000",
    "name": "Synthetic Name",
    "comment": "Synthetic Comment",
}
settings.callback_notify_allowed_cidrs = "127.0.0.1/32"
settings.callback_notify_service_key = SecretStr("synthetic-notify-only")
settings.trusted_proxy_cidrs = ""
nats = AsyncMock(spec=NatsJetstreamClient)
nats.publish.return_value = PubAck(stream="SITE_EVENTS", seq=1)
publisher = CallbackRequestEventPublisher(client=nats, settings=NatsSettings())
app.dependency_overrides[get_callback_request_event_publisher] = lambda: publisher
try:
    http = TestClient(app, client=("127.0.0.1", 41000))
    response = http.post(
        "/api/service/callback_requests/notify",
        headers={"X-Service-Key": "synthetic-notify-only"},
        json=body,
    )
    assert response.status_code == 202
    assert nats.publish.await_count == 1
    wire = nats.publish.await_args.kwargs
    fixture = {
        "http_request": body,
        "http_response": response.json(),
        "subject": wire["subject"],
        "headers": wire["headers"],
        "payload": json.loads(wire["payload"]),
    }
    # Real backend service auth/router/domain relay; only the remote callback peer is controlled.
    settings.service_key = "synthetic-notification-service-key"
    peer = AsyncMock(spec=CallbackServiceClientProtocol)
    full_dto = CallbackRequestOutDto(
        id=UUID(body["callback_request_id"]),
        name=body["name"],
        phone=body["phone"],
        comment=body["comment"],
        status=1,
        is_spam=False,
        notifications_delivered=True,
        created_at=datetime(2026, 8, 27, 12, tzinfo=UTC),
    )
    peer.confirm_delivery.return_value = full_dto
    app.dependency_overrides[get_callback_service_client] = lambda: peer

    def no_database():
        raise AssertionError("Callback relay must not resolve local database")

    app.dependency_overrides[get_session] = no_database
    delivery_path = f"/api/service/callback_requests/{body['callback_request_id']}/notifications-delivered"
    for headers in ({}, {"X-Service-Key": "wrong"}, {"Authorization": "Bearer synthetic"}):
        assert http.patch(delivery_path, json={"notifications_delivered": True}, headers=headers).status_code == 401
    peer.confirm_delivery.assert_not_awaited()
    delivery = http.patch(
        delivery_path,
        json={"notifications_delivered": True},
        headers={"X-Service-Key": "synthetic-notification-service-key"},
    )
    assert delivery.status_code == 200
    assert delivery.headers["cache-control"] == "no-store"
    assert delivery.json() == full_dto.model_dump(mode="json")
    peer.confirm_delivery.assert_awaited_once_with(id=UUID(body["callback_request_id"]))
    fixture["delivery_response"] = delivery.json()
    Path(sys.argv[1]).write_text(json.dumps(fixture, ensure_ascii=False, indent=2) + "\n")
finally:
    for dependency in (get_callback_request_event_publisher, get_callback_service_client, get_session):
        app.dependency_overrides.pop(dependency, None)

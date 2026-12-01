"""UT-NT-01: diagnostic failures must never disclose callback input or HTTP data."""

import json
import logging
import traceback
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import aiohttp
import pytest

from clients.main_backend.client import MainBackendClient, MainBackendClientError
from clients.nats.client import NatsJetstreamClient
from clients.nats.consumers.callback_request import CallbackRequestConsumer
from clients.nats.handlers.callback_request import CallbackRequestHandler

MARKER = "private-contact-or-service-key-marker"


@pytest.mark.parametrize("kind", ["schema", "json", "downstream"])
async def test_consumer_failure_naks_without_input_or_traceback(kind: str, caplog: pytest.LogCaptureFixture) -> None:
    orchestrator = AsyncMock()
    handler = CallbackRequestHandler(orchestrator=orchestrator)
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/callback_notify.json").read_text())
    payload = fixture["payload"]
    if kind == "schema":
        payload["equestrian_id"] = MARKER
    if kind == "downstream":
        orchestrator.process_event.side_effect = RuntimeError(MARKER)
    message = AsyncMock()
    message.headers = {"Nats-Msg-Id": MARKER}
    message.data = MARKER.encode() if kind == "json" else json.dumps(payload).encode()
    from settings import NatsSettings

    consumer = CallbackRequestConsumer(
        client=cast(NatsJetstreamClient, AsyncMock()), settings=NatsSettings(), handler=handler
    )
    with caplog.at_level(logging.ERROR):
        await consumer._process_message(message)
    message.nak.assert_awaited_once_with()
    message.ack.assert_not_awaited()
    assert caplog.records
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    if kind != "downstream":
        orchestrator.process_event.assert_not_awaited()


def http_session(monkeypatch: pytest.MonkeyPatch, response: AsyncMock) -> MagicMock:
    context = MagicMock()
    context.__aenter__.return_value = response
    session = MagicMock()
    session.get.return_value = session.patch.return_value = context
    factory = MagicMock()
    factory.__aenter__.return_value = session
    monkeypatch.setattr("clients.main_backend.client.aiohttp.ClientSession", MagicMock(return_value=factory))
    return session


@pytest.mark.parametrize(
    "operation,failure",
    [
        ("users", "status"),
        ("users", "transport"),
        ("users", "timeout"),
        ("users", "json"),
        ("users", "schema"),
        ("delivery", "status"),
        ("delivery", "transport"),
        ("delivery", "timeout"),
    ],
)
async def test_backend_failures_have_safe_exception_chains(
    operation: str, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = AsyncMock()
    response.status = 503 if failure == "status" else 200
    response.text.return_value = MARKER
    response.json.return_value = {"items": [{"id": MARKER}]}
    session = http_session(monkeypatch, response)
    if failure in {"transport", "timeout"}:
        error = aiohttp.ClientConnectionError(MARKER) if failure == "transport" else TimeoutError(MARKER)
        session.get.side_effect = session.patch.side_effect = error
    if failure == "json":
        response.json.side_effect = ValueError(MARKER)
    client = MainBackendClient(base_url="http://backend:8000", service_key=MARKER)
    with pytest.raises(MainBackendClientError) as caught:
        if operation == "users":
            await client.get_users(role=["ADMIN", "SUPERUSER"])
        else:
            await client.confirm_callback_delivery(callback_request_id=uuid4())
    assert MARKER not in "".join(traceback.format_exception(caught.value))
    response.text.assert_not_awaited()


async def test_full_delivery_response_is_accepted_without_reading_contacts(monkeypatch: pytest.MonkeyPatch) -> None:
    response = AsyncMock()
    response.status = 200
    # The relay's full CallbackRequestOutDto remains valid; no empty/204 DTO is required.
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/callback_notify.json").read_text())
    response.json.return_value = fixture["delivery_response"]
    assert set(response.json.return_value) == {
        "id",
        "name",
        "phone",
        "comment",
        "status",
        "is_spam",
        "notifications_delivered",
        "created_at",
        "updated_at",
    }
    assert response.json.return_value["notifications_delivered"] is True
    assert response.json.return_value["status"] == 1
    session = http_session(monkeypatch, response)
    client = MainBackendClient(base_url="http://backend:8000", service_key="synthetic-service-key")
    callback_id = uuid4()
    await client.confirm_callback_delivery(callback_request_id=callback_id)
    session.patch.assert_called_once_with(
        f"http://backend:8000/api/service/callback_requests/{callback_id}/notifications-delivered",
        json={"notifications_delivered": True},
        headers={"X-Service-Key": "synthetic-service-key", "Content-Type": "application/json"},
    )
    response.text.assert_not_awaited()
    response.json.assert_not_awaited()


async def test_handler_validation_diagnostics_do_not_disclose_input() -> None:
    handler = CallbackRequestHandler(orchestrator=AsyncMock())
    with pytest.raises(ValueError) as caught:
        await handler.handle(payload=json.dumps({"phone": MARKER, "equestrian_id": MARKER}).encode(), headers={})
    assert MARKER not in "".join(traceback.format_exception(caught.value))

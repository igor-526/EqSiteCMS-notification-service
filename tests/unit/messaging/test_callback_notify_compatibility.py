"""UT-NT-01/02: production HTTP fixture -> existing handler/orchestrator/publishers.

Controlled repositories, destinations and broker acknowledgements; not live acceptance.
"""

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import yaml  # type: ignore[import-untyped]
from nats.js.api import PubAck

from clients.nats.client import NatsJetstreamClient
from clients.nats.consumers.callback_request import CallbackRequestConsumer
from clients.nats.handlers.callback_request import CallbackRequestHandler
from clients.nats.publisher import (
    NotificationCommandsSendEmailEventPublisher,
    NotificationCommandsSendVkEventPublisher,
)
from core.entities.channel import ChannelEntity
from core.schemas.messaging import CallbackRequestedData, build_command_msg_id
from core.seeds.events import EVENT_SEEDS
from core.services.handlers.callback_handler import CallbackEventHandler
from core.services.notification_orchestrator import NotificationOrchestratorService
from settings import NatsSettings

ROOT = Path(__file__).parents[3]


@pytest.fixture
def notify_fixture() -> dict[str, Any]:
    return json.loads((ROOT / "tests/fixtures/callback_notify.json").read_text())


def test_http_fixture_preserves_wire_metadata_and_durable(notify_fixture: dict[str, Any]) -> None:
    document = yaml.safe_load((ROOT / "docs/asyncapi.yaml").read_text())
    settings = NatsSettings()
    assert notify_fixture["http_response"] == {
        "event_id": notify_fixture["http_request"]["event_id"],
        "status": "accepted",
    }
    assert notify_fixture["headers"] == {"Nats-Msg-Id": notify_fixture["http_request"]["event_id"]}
    assert notify_fixture["subject"] == settings.nats_subject_callback_requested == "events.site.callback.requested"
    assert settings.nats_stream_site_events == "SITE_EVENTS"
    assert settings.nats_consumer_callback_requested == "notification-service-callback-requested"
    channel = document["channels"][notify_fixture["subject"]]
    assert channel["x-jetstream-stream"] == "SITE_EVENTS"
    assert channel["x-jetstream-consumer"] == {
        "durable": "notification-service-callback-requested",
        "ack-policy": "explicit",
        "ack-wait-seconds": 30,
        "max-deliver": 5,
    }
    payload = notify_fixture["payload"]
    assert set(payload) == set(CallbackRequestedData.model_fields)
    assert "event_id" not in payload
    for key in ("phone", "name", "comment", "equestrian_id", "callback_request_id"):
        assert payload[key] == notify_fixture["http_request"][key]
    assert len(EVENT_SEEDS) == 1
    assert EVENT_SEEDS[0].code == "callback"
    assert EVENT_SEEDS[0].metadata == {
        "callback_request_id": {"required": True, "type": "uuid4"},
        "phone": {"required": True, "type": "phone_number"},
        "comment": {"required": False, "type": "string"},
    }


@pytest.mark.parametrize(
    "scenario,expected_channels,confirmed,nak",
    [
        ("both", {"email", "vk"}, True, False),
        ("duplicate", {"email", "vk"}, True, False),
        ("no_settings", set(), False, False),
        ("no_eligible", set(), False, False),
        ("unconfirmed_email", {"vk"}, True, False),
        ("email_only", {"email"}, True, False),
        ("vk_only", {"vk"}, True, False),
        ("email_fail", {"email", "vk"}, True, True),
        ("vk_fail", {"email", "vk"}, True, True),
        ("both_fail", {"email", "vk"}, False, True),
    ],
)
async def test_existing_flow_routing_and_delivery(
    notify_fixture: dict[str, Any],
    scenario: str,
    expected_channels: set[str],
    confirmed: bool,
    nak: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = NatsSettings()
    event_repository, channel_repository, setting_repository = AsyncMock(), AsyncMock(), AsyncMock()
    backend, email = AsyncMock(), AsyncMock()
    event_repository.get_by_code.return_value = EVENT_SEEDS[0]
    channels = [ChannelEntity(code=code, name=code) for code in ("email", "vk")]
    channel_repository.get_active_channels.return_value = channels
    eligible_id, foreign_id, non_admin_id, disabled_id = [uuid4() for _ in range(4)]
    backend.get_users.return_value = MagicMock(
        items=[] if scenario == "no_eligible" else [MagicMock(id=eligible_id), MagicMock(id=disabled_id)]
    )
    setting_repository.get_users_by_event.return_value = [
        MagicMock(user_id=user_id, channel_id=channel.id)
        for channel in channels
        for user_id in (eligible_id, foreign_id, non_admin_id)
        if scenario != "no_settings" and scenario != f"{'vk' if channel.code == 'email' else 'email'}_only"
    ]
    email.get_user_emails.return_value = [
        MagicMock(user_id=user_id, email=f"{index}@example.test", approved=approved)
        for index, (user_id, approved) in enumerate(
            [
                (eligible_id, scenario != "unconfirmed_email"),
                (foreign_id, True),
                (non_admin_id, True),
                (disabled_id, True),
            ]
        )
    ]
    nats = AsyncMock(spec=NatsJetstreamClient)

    async def publish(**kwargs: Any) -> PubAck:
        kind = "email" if kwargs["subject"].endswith("email.send") else "vk"
        if scenario in {f"{kind}_fail", "both_fail"}:
            raise RuntimeError("private-publish-error-marker")
        return PubAck(stream="NOTIFICATION_COMMANDS", seq=1, duplicate=scenario == "duplicate")

    nats.publish.side_effect = publish
    service = NotificationOrchestratorService(
        event_repository=event_repository,
        channel_repository=channel_repository,
        user_setting_repository=setting_repository,
        main_backend_client=backend,
        email_service_client=email,
        email_publisher=NotificationCommandsSendEmailEventPublisher(client=nats, settings=settings),
        vk_publisher=NotificationCommandsSendVkEventPublisher(client=nats, settings=settings),
    )
    service.register_handler("callback", CallbackEventHandler(main_backend_client=backend, email_service_client=email))
    consumer = CallbackRequestConsumer(
        client=nats, settings=settings, handler=CallbackRequestHandler(orchestrator=service)
    )
    message = AsyncMock()
    message.headers = notify_fixture["headers"]
    message.data = json.dumps(notify_fixture["payload"]).encode()
    with caplog.at_level(logging.INFO):
        await consumer._process_message(message)
    event_repository.get_by_code.assert_awaited_once_with("callback")
    calls = nats.publish.await_args_list
    assert {"email" if call.kwargs["subject"].endswith("email.send") else "vk" for call in calls} == expected_channels
    for call in backend.get_users.await_args_list:
        assert call.kwargs == {
            "equestrian_ids": [UUID(notify_fixture["payload"]["equestrian_id"])],
            "role": ["ADMIN", "SUPERUSER"],
        }
    for call in email.get_user_emails.await_args_list:
        assert call.kwargs == {"user_ids": [eligible_id], "approved": True}
    for call in calls:
        command = json.loads(call.kwargs["payload"])
        kind = "email" if call.kwargs["subject"].endswith("email.send") else "vk"
        text = command["subject"] + command["body"] if kind == "email" else command["text"]
        for key in ("name", "phone", "comment"):
            assert notify_fixture["payload"][key] in text
            assert notify_fixture["payload"][key] not in caplog.text
        for identity in (eligible_id, foreign_id, non_admin_id, disabled_id):
            assert str(identity) not in text
        for key in ("equestrian_id", "callback_request_id", "event_id"):
            assert notify_fixture["http_request"][key] not in text
        assert command["to"] == ["0@example.test"] if kind == "email" else command["user_ids"] == [str(eligible_id)]
        assert call.kwargs["headers"] == {
            "Nats-Msg-Id": str(
                build_command_msg_id(
                    correlation_id=UUID(notify_fixture["payload"]["callback_request_id"]), channel_code=kind
                )
            )
        }
    if confirmed:
        backend.confirm_callback_delivery.assert_awaited_once_with(
            callback_request_id=UUID(notify_fixture["payload"]["callback_request_id"])
        )
    else:
        backend.confirm_callback_delivery.assert_not_awaited()
    (message.nak if nak else message.ack).assert_awaited_once_with()
    (message.ack if nak else message.nak).assert_not_awaited()
    assert "private-publish-error-marker" not in caplog.text
    if scenario == "duplicate":
        assert any(record.levelno >= logging.WARNING and "deduplicated" in record.message for record in caplog.records)

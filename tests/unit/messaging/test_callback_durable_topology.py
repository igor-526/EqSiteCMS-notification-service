"""IT-TOPO-01 unit closure; real canonical broker evidence is a separate gate."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy, ReplayPolicy
from nats.js.errors import BadRequestError, NotFoundError

from clients.nats.client import NatsConsumerConfigurationError, NatsJetstreamClient
from settings import NatsSettings


def canonical() -> ConsumerConfig:
    return ConsumerConfig(
        name="notification-service-callback-requested",
        durable_name="notification-service-callback-requested",
        filter_subject="events.site.callback.requested",
        deliver_policy=DeliverPolicy.ALL,
        ack_policy=AckPolicy.EXPLICIT,
        ack_wait=30,
        max_deliver=5,
    )


def client_with_broker(config: ConsumerConfig) -> tuple[NatsJetstreamClient, AsyncMock]:
    client = NatsJetstreamClient(NatsSettings(NATS_SETUP_MAX_ATTEMPTS=3, NATS_SETUP_BACKOFF_SECONDS=0))
    broker = AsyncMock()
    broker.consumer_info.return_value = SimpleNamespace(config=config)
    broker.add_consumer.return_value = SimpleNamespace(config=canonical())
    client._connection = MagicMock(is_connected=True)
    client._jetstream = broker
    return client, broker


async def test_compatible_durable_is_reused_without_any_topology_write() -> None:
    # Server defaults and metadata must survive compatible startup unchanged.
    config = replace(canonical(), description="existing", max_ack_pending=1000, max_waiting=512)
    client, broker = client_with_broker(config)
    await client.setup_consumers()
    broker.consumer_info.assert_awaited_once_with("SITE_EVENTS", "notification-service-callback-requested")
    broker.add_consumer.assert_not_awaited()
    broker.delete_consumer.assert_not_awaited()
    assert config.description == "existing"


@pytest.mark.parametrize(
    "changes",
    [
        {"max_deliver": 6},
        {"ack_wait": 31},
        {"ack_policy": AckPolicy.NONE},
        {"filter_subject": "events.site.other"},
        {"deliver_policy": DeliverPolicy.NEW},
        {"durable_name": "other"},
        {"name": "other"},
        {"deliver_subject": "push.destination"},
        {"deliver_group": "push-group"},
        {"filter_subjects": ["events.site.callback.requested"]},
        {"backoff": [30, 60]},
        {"headers_only": True},
        {"replay_policy": ReplayPolicy.ORIGINAL},
    ],
)
async def test_mismatch_fails_once_without_mutation_or_retry(changes: dict[str, Any]) -> None:
    config = replace(canonical(), **changes)
    client, broker = client_with_broker(config)
    before = config.as_dict()
    with pytest.raises(NatsConsumerConfigurationError, match="Callback durable configuration mismatch") as caught:
        await client.setup_consumers()
    assert "events.site.other" not in str(caught.value)
    assert "push.destination" not in str(caught.value)
    assert broker.consumer_info.await_count == 1
    broker.add_consumer.assert_not_awaited()
    broker.delete_consumer.assert_not_awaited()
    assert config.as_dict() == before


async def test_missing_durable_is_created_with_unchanged_contract() -> None:
    client, broker = client_with_broker(canonical())
    broker.consumer_info.side_effect = NotFoundError(code=404)
    await client.setup_consumers()
    broker.add_consumer.assert_awaited_once()
    call = broker.add_consumer.await_args.kwargs
    assert call["stream"] == "SITE_EVENTS"
    assert call["config"] == replace(canonical(), name=None)
    broker.add_stream.assert_not_awaited()


async def test_missing_owner_stream_uses_existing_bounded_retry_no_foreign_stream_creation() -> None:
    client, broker = client_with_broker(canonical())
    broker.consumer_info.side_effect = NotFoundError(code=404)
    broker.add_consumer.side_effect = NotFoundError(code=404)
    with pytest.raises(NotFoundError):
        await client.setup_consumers()
    assert broker.add_consumer.await_count == 3
    broker.add_stream.assert_not_awaited()


@pytest.mark.parametrize("error", [BadRequestError(code=400), TimeoutError(), PermissionError()])
async def test_lookup_failure_does_not_authorize_provisioning(error: Exception) -> None:
    client, broker = client_with_broker(canonical())
    broker.consumer_info.side_effect = error
    with pytest.raises(type(error)):
        await client.setup_consumers()
    broker.consumer_info.assert_awaited_once()
    broker.add_consumer.assert_not_awaited()


async def test_newly_created_durable_is_validated() -> None:
    client, broker = client_with_broker(canonical())
    broker.consumer_info.side_effect = NotFoundError(code=404)
    broker.add_consumer.return_value = SimpleNamespace(config=replace(canonical(), max_deliver=6))
    with pytest.raises(NatsConsumerConfigurationError):
        await client.setup_consumers()
    assert broker.add_consumer.await_count == 1
    broker.delete_consumer.assert_not_awaited()

import asyncio
import logging

import nats.errors
from nats.aio.client import Client as NATS
from nats.js import JetStreamContext
from nats.js.api import (
    AckPolicy,
    ConsumerConfig,
    DeliverPolicy,
    PubAck,
    ReplayPolicy,
    RetentionPolicy,
    StorageType,
    StreamConfig,
)
from nats.js.errors import NotFoundError

from clients.nats.lifecycle import NatsConnectionErrorPolicy
from settings import NatsSettings

logger = logging.getLogger(__name__)


class NatsConsumerConfigurationError(RuntimeError):
    """Existing durable does not match the callback consumer contract."""


class NatsJetstreamClient:
    def __init__(self, settings: NatsSettings) -> None:
        self._settings = settings

        self._connection: NATS | None = None
        self._jetstream: JetStreamContext | None = None
        self._error_policy = NatsConnectionErrorPolicy(
            service_name="notification-service",
            report_after_attempts=settings.nats_error_report_after_attempts,
        )

    @property
    def is_connected(self) -> bool:
        return self._connection is not None and self._connection.is_connected

    def _get_jetstream(self) -> JetStreamContext:
        if self._jetstream is None or not self.is_connected:
            raise RuntimeError("NATS JetStream client is not connected")

        return self._jetstream

    @property
    def jetstream(self) -> JetStreamContext:
        return self._get_jetstream()

    async def connect(self) -> None:
        if self.is_connected:
            return

        self._connection = NATS()
        self._error_policy.reset()

        await self._connection.connect(
            servers=self._settings.nats_servers,
            name="notification-service",
            connect_timeout=5,
            reconnect_time_wait=2,
            max_reconnect_attempts=-1,
            error_cb=self._error_policy.on_error,
            disconnected_cb=self._error_policy.on_disconnected,
            reconnected_cb=self._error_policy.on_reconnected,
            closed_cb=self._error_policy.on_closed,
        )

        self._jetstream = self._connection.jetstream()

    async def close(self) -> None:
        if self._connection is None:
            return

        try:
            if not self._connection.is_closed:
                try:
                    await self._connection.drain()
                except (TimeoutError, nats.errors.Error) as error:
                    logger.warning("NATS drain failed on shutdown, closing connection: %s", error)
                    await self._connection.close()
        finally:
            self._connection = None
            self._jetstream = None

    async def setup(self) -> None:
        """Set up owned commands stream and validate/reuse the callback durable."""
        if not self.is_connected:
            raise RuntimeError("NATS client must be connected before setup")

        await self.setup_streams()
        await self.setup_consumers()

    async def setup_streams(self) -> None:
        await self._setup_notification_commands_stream()

    async def setup_consumers(self) -> None:
        await self._setup_callback_requested_consumer()

    async def _setup_notification_commands_stream(self) -> None:
        jetstream = self._get_jetstream()

        config = StreamConfig(
            name=self._settings.nats_stream_notification_commands,
            subjects=self._settings.nats_subjects_notification_commands,
            storage=StorageType.FILE,
            retention=RetentionPolicy.LIMITS,
        )

        await jetstream.add_stream(config=config)

    async def _setup_callback_requested_consumer(self) -> None:
        """
        Durable регистрируется на stream `SITE_EVENTS`, которым владеет backend.
        Если владелец ещё не создал stream, JetStream отвечает 404; это штатная
        гонка деплоя, поэтому попытка повторяется с backoff, а не роняет startup.
        """
        stream = self._settings.nats_stream_site_events
        max_attempts = self._settings.nats_setup_max_attempts
        backoff_seconds = self._settings.nats_setup_backoff_seconds

        for attempt in range(1, max_attempts + 1):
            try:
                await self._add_callback_requested_consumer()
                return
            except NotFoundError:
                if attempt >= max_attempts:
                    logger.error(
                        "Stream %s не появился после %s попыток: durable %s не зарегистрирован",
                        stream,
                        max_attempts,
                        self._settings.nats_consumer_callback_requested,
                    )
                    raise

                wait_time = backoff_seconds * attempt if backoff_seconds > 0 else 0
                logger.warning(
                    "Stream %s ещё не создан владельцем (попытка %s из %s). Повтор через %.1f секунд.",
                    stream,
                    attempt,
                    max_attempts,
                    wait_time,
                )
                if wait_time:
                    await asyncio.sleep(wait_time)

    async def _add_callback_requested_consumer(self) -> None:
        jetstream = self._get_jetstream()

        stream = self._settings.nats_stream_site_events
        expected = ConsumerConfig(
            durable_name=self._settings.nats_consumer_callback_requested,
            filter_subject=self._settings.nats_subject_callback_requested,
            deliver_policy=DeliverPolicy.ALL,
            ack_policy=AckPolicy.EXPLICIT,
            ack_wait=self._settings.nats_consumer_ack_wait_seconds,
            max_deliver=self._settings.nats_consumer_max_deliver,
        )
        try:
            existing = await jetstream.consumer_info(stream, self._settings.nats_consumer_callback_requested)
        except NotFoundError:
            # Only absence authorizes provisioning. Missing owner stream still
            # propagates NotFoundError into the bounded startup retry above.
            created = await jetstream.add_consumer(stream=stream, config=expected)
            self._validate_callback_consumer(created.config, expected)
        else:
            # add_consumer is an upsert in JetStream, NOT a read-only assertion.
            # Never send it for an existing durable: even a mutable mismatch
            # (e.g. max_deliver) must stop startup without repairing topology.
            self._validate_callback_consumer(existing.config, expected)

    @staticmethod
    def _validate_callback_consumer(actual: ConsumerConfig, expected: ConsumerConfig) -> None:
        fields = ("durable_name", "filter_subject", "deliver_policy", "ack_policy", "ack_wait", "max_deliver")
        mismatched = [field for field in fields if getattr(actual, field) != getattr(expected, field)]
        # Server-owned/default limits and descriptive metadata are not compared.
        # These optional overrides, however, change delivery/ACK/payload semantics.
        if actual.name not in (None, expected.durable_name):
            mismatched.append("name")
        for field in ("deliver_subject", "deliver_group", "filter_subjects", "backoff", "headers_only"):
            if getattr(actual, field):
                mismatched.append(field)
        if actual.replay_policy != ReplayPolicy.INSTANT:
            mismatched.append("replay_policy")
        if mismatched:
            # Do not include config values, message data, URLs or credentials.
            raise NatsConsumerConfigurationError("Callback durable configuration mismatch: " + ", ".join(mismatched))

    async def publish(
        self,
        *,
        subject: str,
        payload: bytes,
        headers: dict[str, str] | None = None,
    ) -> PubAck:
        jetstream = self._get_jetstream()

        return await jetstream.publish(
            subject=subject,
            payload=payload,
            headers=headers,
        )

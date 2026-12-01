import logging

from pydantic import ValidationError

from core.schemas.messaging import CallbackRequestedData
from core.services import NotificationOrchestratorService

logger = logging.getLogger(__name__)


class CallbackRequestHandler:
    def __init__(
        self,
        *,
        orchestrator: NotificationOrchestratorService,
    ) -> None:
        self._orchestrator = orchestrator

    async def handle(
        self,
        *,
        payload: bytes,
        headers: dict[str, str],
    ) -> None:
        try:
            event_data = CallbackRequestedData.model_validate_json(payload)
        except ValidationError:
            # Preserve validation rejection/retry without exposing input in diagnostics.
            raise ValueError("Invalid callback event") from None
        # Используем orchestrator для обработки через БД
        await self._orchestrator.process_event(
            event_code="callback",
            payload={
                "callback_request_id": str(event_data.callback_request_id),
                "occurred_at": event_data.occurred_at,
                "equestrian_id": str(event_data.equestrian_id),
                "name": event_data.name,
                "phone": event_data.phone,
                "comment": event_data.comment,
            },
        )

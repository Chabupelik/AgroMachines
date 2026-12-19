import uuid

from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditLogResponse


class AuditService:
    def __init__(self, audit_repo: AuditRepository):
        self.audit_repo = audit_repo

    async def log(
        self, action: str, entity_type: str, entity_id: int, user_id: uuid.UUID | None = None
    ):
        await self.audit_repo.log_action(action, entity_type, entity_id, user_id)

    async def get_logs(
        self,
        limit: int,
        offset: int,
        user_id: uuid.UUID | None = None,
        action: str | None = None,
        entity_type: str | None = None,
    ):
        logs_with_users = await self.audit_repo.get_filtered_logs(
            limit, offset, user_id, action, entity_type
        )
        total = await self.audit_repo.count_filtered_logs(user_id, action, entity_type)

        final_logs = [
            AuditLogResponse(
                id=log.id,
                user_id=log.user_id,
                action=log.action,
                entity_type=log.entity_type,
                entity_id=log.entity_id,
                timestamp=log.timestamp,
                username=username,
            )
            for log, username in logs_with_users
        ]

        return final_logs, total

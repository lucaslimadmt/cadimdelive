"""Diagnósticos de conflito com campos permitidos, sem gravar o corpo original."""

from loguru import logger


def log_conflict(provider: str, operation: str, category: str) -> None:
    logger.warning(
        "API | provedor={} | operação={} | HTTP 409 | categoria={} | corpo_redigido={}",
        provider, operation, category, {"status": 409, "categoria": category},
    )

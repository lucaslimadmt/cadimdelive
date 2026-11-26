"""Calibração por canal e radar de chat."""


class ChatUnavailable(RuntimeError):
    """Falha ao obter um replay completo para o VOD."""


class ChatRateLimited(ChatUnavailable):
    """O provedor limitou as consultas de replay."""

"""Cliente Ollama com verificação do modo local antes de enviar prompts."""

import httpx
from pydantic import BaseModel

from src.utils.cost_policy import CostBlocked, require


def local_chat(model: str, prompt: str, schema: type[BaseModel], timeout: float) -> str:
    require("local", "inference")
    with httpx.Client(base_url="http://127.0.0.1:11434", trust_env=False, timeout=timeout) as client:
        status = client.get("/api/status", timeout=min(3, timeout))
        status.raise_for_status()
        if status.json().get("cloud", {}).get("disabled") is not True:
            raise CostBlocked("R$0 | configure o Ollama com a nuvem desativada para habilitar a inferência local.")
        result = client.post("/api/chat", json={
            "model": model, "messages": [{"role": "user", "content": prompt}], "stream": False,
            "format": schema.model_json_schema(), "options": {"temperature": 0.2, "num_ctx": 8192},
        })
        result.raise_for_status()
        return result.json()["message"]["content"]

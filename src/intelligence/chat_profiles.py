"""Leitura, persistência e sinalização de perfis de chat calibrados."""

from pathlib import Path

import yaml
from filelock import FileLock
from loguru import logger
from pydantic import ValidationError
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from src.intelligence.chat_radar import ChatProfile
from src.utils.atomic_files import atomic_write_text
from src.utils.channel_identity import streamer_slug
from src.utils.config import ChannelsConfig
from src.utils.paths import PROFILES_DIR, ROOT, STATE_DIR


def load_profile(slug: str) -> ChatProfile | None:
    path = PROFILES_DIR / f"{slug}.json"
    try:
        profile = ChatProfile.model_validate_json(path.read_bytes())
        if profile.streamer_slug != slug:
            raise ValueError("O perfil pertence a outro canal.")
        return profile
    except FileNotFoundError:
        return None
    except (ValidationError, ValueError) as error:
        logger.warning("{} | perfil inválido, nova calibração necessária: {}", slug, error)
        return None


def save_profile(profile: ChatProfile) -> None:
    path = PROFILES_DIR / f"{profile.streamer_slug}.json"
    atomic_write_text(path, profile.model_dump_json(indent=2) + "\n")


def mark_calibrated(
    slug: str, path: Path = ROOT / "canais.yaml", lock_path: Path = STATE_DIR / "canais.lock",
    *, calibrated: bool = True,
) -> None:
    """Atualiza o booleano no YAML mais recente e preserva comentários e formatação."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(lock_path), timeout=10):
        original = path.read_bytes().decode("utf-8")
        config = ChannelsConfig.model_validate(yaml.safe_load(original))
        root = yaml.compose(original, Loader=yaml.SafeLoader)
        if not isinstance(root, MappingNode):
            raise ValueError("canais.yaml deve conter um mapeamento.")
        channels = next(value for key, value in root.value if key.value == "channels")
        if not isinstance(channels, SequenceNode):
            raise ValueError("canais.yaml deve conter uma lista de canais.")
        positions: set[tuple[int, int]] = set()
        expected = config.channels.copy()
        for index, (channel, node) in enumerate(zip(config.channels, channels.value, strict=True)):
            if not channel.active or channel.calibrated == calibrated:
                continue
            try:
                matches = streamer_slug(channel) == slug
            except ValueError:
                continue
            if not matches:
                continue
            if not isinstance(node, MappingNode):
                raise ValueError("A entrada do canal deve conter um mapeamento.")
            for key, value in node.value:
                if key.value == "calibrated" and isinstance(value, ScalarNode):
                    positions.add((value.start_mark.index, value.end_mark.index))
                    expected[index] = channel.model_copy(update={"calibrated": calibrated})
                    break
            else:
                raise ValueError("O campo calibrated deve estar declarado diretamente no canal.")
        content = original
        status = "true" if calibrated else "false"
        for start, end in sorted(positions, reverse=True):
            content = content[:start] + status + content[end:]
        if content != original:
            updated = ChannelsConfig.model_validate(yaml.safe_load(content))
            if updated.channels != expected:
                raise ValueError("As âncoras do YAML impedem atualizar apenas o canal calibrado.")
            atomic_write_text(path, content)

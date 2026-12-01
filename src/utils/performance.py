"""Medições por etapa para os logs do Cadim."""

from collections.abc import Iterator
from contextlib import contextmanager
from time import perf_counter, process_time

from loguru import logger


@contextmanager
def measure(stage: str, item: str) -> Iterator[None]:
    wall, cpu = perf_counter(), process_time()
    outcome = "ok"
    try:
        yield
    except BaseException:
        outcome = "interrompida"
        raise
    finally:
        logger.info("Desempenho | etapa={} | item={} | parede={:.3f}s | cpu_python={:.3f}s | resultado={}",
                    stage, item, perf_counter() - wall, process_time() - cpu, outcome)

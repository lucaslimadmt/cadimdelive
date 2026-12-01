import pytest

from src.intelligence import scoring
from src.utils import canonical_state


@pytest.fixture(autouse=True)
def isolated_canonical_state(monkeypatch, tmp_path):
    monkeypatch.setattr(canonical_state, "DEFAULT_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(scoring, "CALIBRATION_DIR", tmp_path / "calibration")

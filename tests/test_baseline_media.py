from pathlib import Path
from unittest.mock import Mock

from scripts import validar_midia_baseline as baseline
from test_curation import TOOLS


def test_sample_times_cover_hook_and_rest_of_clip():
    assert baseline.sample_times(60.0) == [0.5, 3.9, 4.2, 15.0, 30.0, 45.0, 59.7]
    assert baseline.sample_times(0.2) == [0, 0.05, 0.08]


def test_technical_success_leaves_burned_subtitles_for_review(tmp_path: Path, monkeypatch):
    clip = tmp_path / "fixture.mp4"
    clip.write_bytes(b"dados de teste")
    run = Mock(side_effect=[b'{"format":{"duration":"60.0"},"streams":['
                            b'{"codec_type":"video","codec_name":"h264","width":1080,"height":1920,'
                            b'"avg_frame_rate":"60/1","pix_fmt":"yuv420p"},'
                            b'{"codec_type":"audio","codec_name":"aac"}]}', b""])
    sheet = Mock()
    monkeypatch.setattr(baseline, "run_bounded", run)
    monkeypatch.setattr(baseline, "contact_sheet", sheet)
    result = baseline.check_clip(TOOLS, clip, tmp_path / "quadros.png")
    assert result["decode"] == "pass"
    assert result["format_differences"] == []
    assert result["media"]["subtitle_streams"] == 0
    assert result["visual_review"] == "pending"
    assert "-xerror" in run.call_args.args[0]
    sheet.assert_called_once()

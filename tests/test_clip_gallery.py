from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from src.editor.curated_processing import ExportRound
from src.ui import exports
from src.ui import gallery, jobs, painel
from src.ui.gallery import gallery_clips
from src.ui.jobs import CURATE_ACTION, RENDER_ACTION, REVIEW_ACTION
from src.uploader.scheduler import ReadyClip, UploadStore
from src.uploader.telegram_review import Delivery, ReviewState
from test_consolidated_editorial import _ready


def _store(root: Path, clip: ReadyClip) -> ReadyClip:
    slug = clip.metadata.source.vod.streamer_slug
    media = root / slug / f"{clip.metadata.clip_id}.mp4"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"video")
    stat = media.stat()
    clip.metadata.media_path = f"{slug}/{media.name}"
    clip.metadata.file_size = stat.st_size
    clip.metadata.file_modified_ns = stat.st_mtime_ns
    media.with_suffix(".json").write_text(clip.metadata.model_dump_json(), encoding="utf-8")
    return ReadyClip(media, clip.metadata)


def test_legacy_round_recovers_only_new_exports_and_ignores_a_later_revision(tmp_path):
    round_id = "1" * 32
    (tmp_path / f"{round_id}.log").write_text(
        f"{RENDER_ACTION}\n"
        "2026 | INFO | Renderização | Novo | kick-stag/curado-novo.mp4 · h264_amf\n"
        "2026 | INFO | Renderização | Antigo | já atualizado\n",
        encoding="utf-8",
    )
    (tmp_path / f"{'2' * 32}.log").write_text(f"{REVIEW_ACTION}\n", encoding="utf-8")
    restored = exports.legacy_export_round(tmp_path, 1)
    assert restored == ExportRound(run_id=round_id, media_paths=["kick-stag/curado-novo.mp4"])

    newest = tmp_path / f"{'3' * 32}.log"
    newest.write_text(f"{CURATE_ACTION}\n", encoding="utf-8")
    assert exports.legacy_export_round(tmp_path, 2) == ExportRound(run_id=newest.stem)


def test_generated_only_shows_current_round_and_groups_the_streamers(monkeypatch):
    stag = ReadyClip(Path("kick-stag/new-stag.mp4"), _ready(1, 80).metadata)
    coringa = ReadyClip(Path("kick-coringa/new-coringa.mp4"), _ready(2, 90).metadata)
    old = ReadyClip(Path("kick-stag/old-stag.mp4"), _ready(3, 80).metadata)
    stag.metadata.source.vod.channel = old.metadata.source.vod.channel = "Stag"
    coringa.metadata.source.vod.channel = "Coringa"
    monkeypatch.setattr(exports, "ready_clips", lambda: iter([old, coringa, stag]))
    round_ = ExportRound(run_id="last", media_paths=[exports.clip_path(clip) for clip in (stag, coringa)])

    assert exports.current_export_clips(round_, action=CURATE_ACTION, running=True, run_id="next") == []
    current = exports.current_export_clips(round_, action=REVIEW_ACTION, running=False, run_id="revision")
    assert exports.group_by_streamer(current) == [("Coringa", [coringa]), ("Stag", [stag])]
    assert exports.current_export_clips(ExportRound(), action=RENDER_ACTION, running=False, run_id=None) == []


def test_gallery_keeps_active_and_archived_clips_without_repeating_the_same_export(tmp_path):
    output = tmp_path / "output"
    archive = tmp_path / "retired"
    active = _ready(1, 80)
    older = _ready(2, 85)
    current = _store(output, active)
    previous = _store(archive / "batch" / "output", older)
    _store(archive / "backup" / "output", ReadyClip(active.media, active.metadata.model_copy(deep=True)))

    assert {clip.media for clip in gallery_clips(output, archive)} == {current.media, previous.media}


def test_panel_separates_current_exports_from_the_gallery(monkeypatch):
    from streamlit.testing.v1 import AppTest

    new = ReadyClip(Path("kick-stag/new.mp4"), _ready(1, 90).metadata)
    old = ReadyClip(Path("kick-coringa/old.mp4"), _ready(2, 85).metadata)
    new.metadata.source.vod.channel, new.metadata.title = "Stag", "Clipe novo do Stag"
    old.metadata.source.vod.channel, old.metadata.title = "Coringa", "Clipe anterior do Coringa"
    round_ = ExportRound(run_id="current", media_paths=[exports.clip_path(new)])
    job = Mock(**{"execution.return_value": ("", False, None, None), "status.return_value": ("", False, None)})
    monkeypatch.setattr(exports, "read_export_round", lambda: round_)
    monkeypatch.setattr(exports, "ready_clips", lambda: iter([new, old]))
    monkeypatch.setattr(exports, "runner", lambda: job)
    monkeypatch.setattr(jobs, "runner", lambda: job)
    monkeypatch.setattr(jobs, "_recent_logs", lambda _: ("", []))
    monkeypatch.setattr(painel, "show_dashboard", lambda *_: None)
    monkeypatch.setattr(gallery, "gallery_clips", lambda: [new, old])

    app = AppTest.from_string("from src.ui.painel import main\nmain()").run()
    app.button_group(painel.NAV).set_value("Gerar Clipes").run()
    assert not app.exception
    preview, = app.selectbox
    assert preview.label == "Prévia de Stag"
    assert preview.options == ["Clipe novo do Stag"]

    app.button_group(painel.NAV).set_value("Galeria").run()
    assert not app.exception
    assert {item.value for item in app.text} == {"Clipe novo do Stag", "Clipe anterior do Coringa"}
    app.selectbox("gallery-streamer").set_value("Coringa").run()
    assert [item.value for item in app.text] == ["Clipe anterior do Coringa"]


def test_publication_views_filter_streamers_and_expire_only_local_review_list(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    now = datetime.now(UTC)
    telegram, edited, expired, scheduled, published = [_ready(index, 90) for index in range(1, 6)]
    telegram.metadata.source.vod.channel = scheduled.metadata.source.vod.channel = "Stag"
    edited.metadata.source.vod.channel = published.metadata.source.vod.channel = "Coringa"
    telegram.metadata.rendered_at = expired.metadata.rendered_at = now - timedelta(hours=25)
    expired = _store(tmp_path / "output", expired)
    store = UploadStore(tmp_path / "uploads.json")
    store.save(scheduled.record("youtube", "scheduled", now + timedelta(hours=1)), expected=None)
    store.save(published.record("youtube", "published", now - timedelta(hours=1)), expected=None)
    state = ReviewState(deliveries={1: Delivery(clip_id="1", render_id=telegram.metadata.render_id)})
    job = Mock(**{"status.return_value": ("", False, None)})
    monkeypatch.setattr(painel, "ready_clips", lambda: iter([telegram, edited, expired, scheduled, published]))
    monkeypatch.setattr(painel, "UploadStore", lambda: store)
    monkeypatch.setattr(painel, "load_review_state", lambda: state)
    monkeypatch.setattr(painel, "runner", lambda: job)
    monkeypatch.setattr(painel, "show_dashboard", lambda *_: None)
    monkeypatch.setattr(painel, "show_jobs", lambda *_: None)

    app = AppTest.from_string("from src.ui.painel import main\nmain()", default_timeout=15).run()
    app.button_group(painel.NAV).set_value("Aprovação").run()
    assert not app.exception
    assert {telegram.metadata.title, edited.metadata.title} <= {item.value for item in app.subheader}
    assert expired.metadata.title not in {item.value for item in app.subheader}
    assert expired.media.is_file()
    app.selectbox("filter-Aprovação").set_value("Stag").run()
    assert telegram.metadata.title in {item.value for item in app.subheader}
    assert edited.metadata.title not in {item.value for item in app.subheader}

    for page, clip in (("Agendados", scheduled), ("Publicados", published)):
        app.button_group(painel.NAV).set_value(page).run()
        assert not app.exception
        assert [item.value for item in app.subheader] == [clip.metadata.title]
        assert app.selectbox(f"filter-{page}").options == ["Todos os streamers", clip.metadata.source.vod.channel]

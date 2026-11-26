from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest
from playwright.sync_api import Error, TimeoutError

from src.uploader.browser_uploader import (
    STUDIOS, BrowserUploader, PlatformUnavailable, UploadError, _navigation_error, _tiktok_file,
)
from src.uploader.schedule import PUBLICATION_TIMEZONE


def _page(url: str, status: int = 200) -> Mock:
    page = Mock(url=url)
    page.goto.return_value.status = status
    page.locator.return_value.count.return_value = 0
    page.evaluate.return_value = PUBLICATION_TIMEZONE.key
    return page


def test_login_redirect_blocks_before_transfer():
    browser = BrowserUploader(False)
    browser.context = Mock()
    page = _page("https://accounts.google.com/signin/v2")
    browser.context.new_page.return_value = page
    begin = Mock()
    with pytest.raises(PlatformUnavailable, match="pediu autenticação"):
        browser.upload(Mock(), "youtube", datetime.now(UTC), begin)
    begin.assert_not_called()
    page.close.assert_called_once()


def test_tiktok_rechecks_session_after_delayed_redirect():
    page = _page("https://www.tiktok.com/login")
    with patch("src.uploader.browser_uploader._pick", side_effect=UploadError("Controle ausente")):
        with pytest.raises(PlatformUnavailable, match="pediu autenticação"):
            _tiktok_file(page)


def test_session_probe_continues_to_next_platform_without_upload():
    browser = BrowserUploader(False)
    browser.context = Mock()
    youtube, tiktok = _page(STUDIOS["youtube"], 403), _page(STUDIOS["tiktok"])
    browser.context.new_page.side_effect = [youtube, tiktok]
    with (patch("src.uploader.browser_uploader._tiktok_file") as control,
          patch("src.uploader.browser_uploader._tiktok") as upload):
        assert browser.check_sessions(["youtube", "tiktok"]) == 1
    control.assert_called_once_with(tiktok)
    upload.assert_not_called()
    youtube.close.assert_called_once()
    tiktok.close.assert_called_once()


def test_navigation_diagnostics_omit_the_original_address():
    assert "tempo de navegação" in str(_navigation_error(TimeoutError("internal url")))
    message = str(_navigation_error(Error("net::ERR_CONNECTION_RESET at https://example.org?private=foo")))
    assert "ERR_CONNECTION_RESET" in message
    assert "private" not in message

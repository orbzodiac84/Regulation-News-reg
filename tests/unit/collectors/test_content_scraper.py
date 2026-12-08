"""Tests for content_scraper against the configured FSS detail-page selectors."""

import pytest

from src.collectors import content_scraper
from src.config.agency_loader import load_agencies


class _Response:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self):
        return None


BODY = "회계법인 소속 등록회계사 수는 16,915명으로, 전기 대비 소폭 증가하였으나 증가율 둔화가 지속되고 있다."


def _fss_view_html() -> bytes:
    # Mirrors the live fss.or.kr detail markup after the KRDS redesign:
    # `.bd-view` became `.krds-bd-view`, `.dbdata` became `.n-dbdata`.
    return (
        "<main id='container'><div class='contents'><div class='krds-bd-view'>"
        "<div class='sub-info'><h3 class='subject'>제목</h3></div>"
        "<dl class='attach-file-box'><dt>첨부파일</dt><dd>보도자료.hwpx</dd></dl>"
        f"<div class='n-dbdata'>{BODY}</div>"
        "</div></div></main>"
    ).encode("utf-8")


def _config(code):
    return next(a for a in load_agencies() if a["code"] == code)


@pytest.mark.parametrize("code", ["FSS", "FSS_REG", "FSS_REG_INFO"])
def test_fss_detail_selectors_find_krds_body(monkeypatch, code):
    monkeypatch.setattr(content_scraper.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        content_scraper.http, "fetch", lambda *args, **kwargs: _Response(_fss_view_html())
    )

    text = content_scraper.fetch_content("https://www.fss.or.kr/x", _config(code))

    assert text is not None
    assert BODY in text

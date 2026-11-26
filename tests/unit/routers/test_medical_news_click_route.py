"""消息卡「看原文」的轉址路由：記下點擊再 302 到原文。

資料庫操作經由 dependency 注入，測試用 dependency_overrides 換成替身
（專案規則禁止 monkey patch）。
"""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.medical_news import MedicalNewsDelivery
from app.routers.medical_news_click import get_click_recorder
from app.services.medical_news.click_link import CLICK_URL_PATH

TOKEN = "tok_tok_tok_tok_"
ARTICLE = "https://health.udn.com/health/story/6006/9900299"


def _delivery(url=ARTICLE, clicks=1):
    return MedicalNewsDelivery(
        _id="d1",
        user_id="U1",
        news_ref="kb_article:abc",
        tier=2,
        url=url,
        pushed_at=datetime(2026, 11, 27, 1, 0, tzinfo=timezone.utc),
        click_count=clicks,
    )


class FakeRecorder:
    def __init__(self, result=None, error=None):
        self.calls = []
        self._result = result
        self._error = error

    async def __call__(self, token):
        self.calls.append(token)
        if self._error is not None:
            raise self._error
        return self._result


@pytest.fixture()
def use_recorder():
    def _use(recorder):
        app.dependency_overrides[get_click_recorder] = lambda: recorder
        return recorder

    yield _use
    app.dependency_overrides.pop(get_click_recorder, None)


client = TestClient(app)


def test_records_click_and_redirects_to_article(use_recorder):
    recorder = use_recorder(FakeRecorder(result=_delivery()))

    response = client.get(f"{CLICK_URL_PATH}/{TOKEN}", follow_redirects=False)

    assert recorder.calls == [TOKEN]
    assert response.status_code == 302
    assert response.headers["location"] == ARTICLE
    # 不快取：同一個人再按一次也要回到伺服器，才算得到第二次點擊。
    assert response.headers["cache-control"] == "no-store"
    # 轉址網址裡的代號不能經 Referer 漏給外站。
    assert response.headers["referrer-policy"] == "no-referrer"


def test_unknown_token_is_404(use_recorder):
    use_recorder(FakeRecorder(result=None))

    response = client.get(f"{CLICK_URL_PATH}/{TOKEN}", follow_redirects=False)

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")


def test_malformed_token_never_reaches_the_database(use_recorder):
    recorder = use_recorder(FakeRecorder(result=_delivery()))

    response = client.get(f"{CLICK_URL_PATH}/short", follow_redirects=False)

    assert response.status_code == 404
    assert recorder.calls == []


def test_non_http_stored_url_is_not_followed(use_recorder):
    """網址來自我們自己的資料庫，不是請求；仍只放行 http(s)，避免哪天資料髒了
    變成 javascript: 之類的跳轉。"""
    use_recorder(FakeRecorder(result=_delivery(url="javascript:alert(1)")))

    response = client.get(f"{CLICK_URL_PATH}/{TOKEN}", follow_redirects=False)

    assert response.status_code == 404


def test_database_error_shows_retry_page(use_recorder):
    use_recorder(FakeRecorder(error=RuntimeError("mongo down")))

    response = client.get(f"{CLICK_URL_PATH}/{TOKEN}", follow_redirects=False)

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")

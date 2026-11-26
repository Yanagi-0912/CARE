"""消息卡「看原文」按鈕的轉址：記下點擊，再 302 到原文（說明見
app/services/medical_news/click_link.py）。

不需要登入：使用者是在 LINE 內建瀏覽器裡按卡片按鈕，身上沒有 LIFF 的權杖。
代號本身就是憑證——96 bits 隨機、只對應一筆推播紀錄，而且這支只做「點擊數 +1
並轉到那篇原文」，拿到別人的代號也看不到任何資料。
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.models.medical_news import MedicalNewsDelivery
from app.repositories.medical_news_repository import MedicalNewsDeliveryRepository
from app.services.medical_news.click_link import is_valid_token

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Medical News"])

ClickRecorder = Callable[[str], Awaitable[Optional[MedicalNewsDelivery]]]

# 代號在網址裡：不能經 Referer 漏給外站；不快取，再按一次才會回到伺服器被算到。
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

_PAGE = """<!doctype html>
<html lang="zh-TW">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CARE</title>
<body style="margin:0;padding:2rem 1.25rem;font:1.25rem/1.6 system-ui,sans-serif;color:#111">
<p>{zh}</p>
<p style="color:#555;font-size:1rem">{en}</p>
</body>
</html>"""

_NOT_FOUND = _PAGE.format(
    zh="這個連結已經失效。", en="This link is no longer available."
)
_UNAVAILABLE = _PAGE.format(
    zh="暫時打不開，請稍後再按一次。",
    en="Temporarily unavailable. Please try again later.",
)


def get_click_recorder() -> ClickRecorder:
    return MedicalNewsDeliveryRepository.record_click


@router.get("/{token}", include_in_schema=False)
async def open_medical_news(
    token: str,
    record_click: ClickRecorder = Depends(get_click_recorder),
) -> Response:
    if not is_valid_token(token):
        return HTMLResponse(_NOT_FOUND, status_code=404, headers=_HEADERS)

    try:
        delivery = await record_click(token)
    except Exception:
        # 查不到原文網址就無法轉址；不能退回任何預設網址，只能請使用者再按一次。
        logger.exception("[news_click] 讀寫推播紀錄失敗")
        return HTMLResponse(_UNAVAILABLE, status_code=503, headers=_HEADERS)

    if delivery is None:
        return HTMLResponse(_NOT_FOUND, status_code=404, headers=_HEADERS)

    # 網址來自自己的資料庫而不是請求，仍只放行 http(s)。
    if urlsplit(delivery.url).scheme not in ("http", "https"):
        logger.warning("[news_click] 紀錄裡的網址不是 http(s)：%s", delivery.news_ref)
        return HTMLResponse(_NOT_FOUND, status_code=404, headers=_HEADERS)

    logger.info(
        "stage=news_click tier=%s clicks=%s ref=%s",
        delivery.tier,
        delivery.click_count,
        delivery.news_ref,
    )
    return RedirectResponse(delivery.url, status_code=302, headers=_HEADERS)

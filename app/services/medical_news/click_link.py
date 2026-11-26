"""消息卡「看原文」按鈕的轉址網址。

為什麼要繞經自己的伺服器：按鈕原本直接連外站，按了沒有任何紀錄；LINE 的推播
點擊統計又要 20 人以上才給數字（官方文件〈Get statistics of sent messages〉：
「The value of the aggregated statistics is less than 20」時顯示為 null），
CARE 的收件人數拿不到。改成按鈕先到 `/api/medical-news/open/<代號>`，記下點擊
再 302 到原文。

代號是推播時隨機產生、跟推播紀錄存在一起的不透明字串：網址裡沒有使用者 ID、
也沒有原文網址，猜不到別人的代號，也不能被拿來轉址到任意網站。

路徑放在 `/api` 底下，是因為 ingress 只把 `/api`、`/line` 等前綴導到 backend，
其他路徑會被前端吃掉（CARE-infra helm/care/templates/ingress.yaml）。
"""

from __future__ import annotations

import re
import secrets
from typing import Optional

# 路由掛載與組網址共用這一個值，兩邊才不會各寫一份而分岔。
CLICK_URL_PATH = "/api/medical-news/open"

# 12 bytes → 16 個 URL-safe 字元（96 bits），猜中別人代號的機率可忽略。
_TOKEN_BYTES = 12
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16}$")


def new_click_token() -> str:
    return secrets.token_urlsafe(_TOKEN_BYTES)


def is_valid_token(token: str) -> bool:
    """形狀不對的代號不必查資料庫。"""
    return bool(_TOKEN_PATTERN.fullmatch(token or ""))


def click_url(token: str, public_base_url: str) -> Optional[str]:
    """按鈕要連的絕對網址；沒設 PUBLIC_BASE_URL 時回 None，呼叫端退回直連原文。"""
    base = (public_base_url or "").strip().rstrip("/")
    if not base:
        return None
    return f"{base}{CLICK_URL_PATH}/{token}"

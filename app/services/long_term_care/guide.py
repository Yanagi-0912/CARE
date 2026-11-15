"""Official Taiwan long-term care entry points used in LINE and LIFF."""

from typing import Literal

from app.core.config import settings
from app.core.user_language import get_request_language
from app.services.line_messaging.rich_menu_layout import liff_uri

CareTopic = Literal["discharge", "home_care", "equipment", "respite"]

APPLICATION = "https://1966.gov.tw/LTC/cp-6533-70777-207.html"
LOCAL_OFFICES = "https://1966.gov.tw/LTC/cp-6443-69944-207.html"
TASK_PATH = "/family/long-term-care"

GUIDES: dict[CareTopic, tuple[str, str, str]] = {
    "discharge": (
        "出院銜接長照",
        "如果還在住院，可請病房協助聯絡出院準備小組，說明返家後需要哪些日常協助。"
        "已經返家，可以打 1966 或聯絡居住地的照管中心。",
        "https://1966.gov.tw/LTC/cp-6458-69942-207.html",
    ),
    "home_care": (
        "申請居家服務",
        "可先打 1966 或聯絡居住地的照管中心，說明洗澡、穿衣或用餐等需要協助的情況。"
        "由照管專員評估後，再和個管員討論合適的服務。",
        APPLICATION,
    ),
    "equipment": (
        "詢問輔具與居家改善",
        "可先打 1966 或聯絡居住地的照管中心，詢問輔具與居家無障礙改善的評估和申請流程。"
        "準備好想改善的日常活動與居家環境資訊，方便和窗口討論。",
        APPLICATION,
    ),
    "respite": (
        "申請喘息服務",
        "已使用長照服務的家庭，可以向個管員提出喘息需求。初次申請可打 1966，"
        "或聯絡居住地的照管中心安排評估。",
        "https://1966.gov.tw/LTC/cp-6454-70075-207.html",
    ),
}

EN_GUIDES: dict[CareTopic, tuple[str, str]] = {
    "discharge": (
        "Arrange long-term care before discharge",
        "If you are still in hospital, ask the ward to connect you with the discharge "
        "planning team. If you are already home, call 1966 or the local care management center.",
    ),
    "home_care": (
        "Apply for home care",
        "Call 1966 or your local care management center. Explain which daily activities "
        "need help, such as bathing or dressing, so the team can arrange an assessment.",
    ),
    "equipment": (
        "Ask about assistive devices and home adaptations",
        "Call 1966 or your local care management center to ask about an assessment. "
        "Describe the daily activities and home access you want to improve.",
    ),
    "respite": (
        "Apply for respite care",
        "If you already use long-term care services, ask your case manager about respite. "
        "For a first application, call 1966 or your local care management center.",
    ),
}


def task_url() -> str:
    if settings.LIFF_URL:
        return liff_uri(settings.LIFF_URL, TASK_PATH)
    if settings.LIFF_ID:
        return liff_uri(f"https://liff.line.me/{settings.LIFF_ID}", TASK_PATH)
    return ""


def guide_text(topic: CareTopic) -> str:
    title, steps, source = GUIDES[topic]
    url = task_url()
    if get_request_language() == "zh-TW":
        parts = [
            title,
            steps,
            "服務資格與給付依照管中心評估。長照專線 1966。",
            f"衛福部長照專區：{source}",
            f"各縣市照管中心：{LOCAL_OFFICES}",
        ]
        if url:
            parts.append(f"開啟 CARE 長照待辦：{url}?topic={topic}")
    else:
        title, steps = EN_GUIDES[topic]
        parts = [
            title,
            steps,
            "The care management center assesses eligibility and benefits.",
            f"Taiwan Ministry of Health and Welfare: {source}",
            f"Local care management centers: {LOCAL_OFFICES}",
        ]
        if url:
            parts.append(f"Open CARE tasks: {url}?topic={topic}")
    return "\n".join(parts)

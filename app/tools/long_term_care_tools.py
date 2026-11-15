from langchain_core.tools import tool

from app.services.long_term_care.guide import CareTopic, guide_text


@tool
def get_long_term_care_guide(topic: CareTopic) -> str:
    """查台灣長照申請的官方入口及 CARE 家庭待辦連結。

    出院返家與出院準備用 discharge，居服與日常生活協助用 home_care，
    輔具、輪椅及無障礙改善用 equipment，照顧替手與喘息用 respite。
    此工具提供申請步驟與聯絡窗口，資格、補助金額與等級以官方評估為準。
    """
    return guide_text(topic)

import pytest

from app import dependencies
from app.core.config import settings


def test_getters_return_singleton_instances():
    assert dependencies.get_gemini_service() is dependencies._gemini_service
    assert dependencies.get_guardrail_service() is dependencies._guardrail_service
    assert dependencies.get_line_token_manager() is dependencies._line_token_manager
    assert dependencies.get_line_event_handler() is dependencies._line_event_handler
    assert dependencies.get_medical_service() is dependencies.medical_service
    assert dependencies.get_query_embeddings() is dependencies._query_embeddings
    assert dependencies.get_rag_retriever() is dependencies._rag_retriever
    assert dependencies.get_user_profile_service() is dependencies._user_profile_service
    assert dependencies.get_tts_service() is dependencies._tts_service


def test_dependency_wiring_is_correct():
    handler = dependencies.get_line_event_handler()
    profile_service = dependencies.get_user_profile_service()
    token_manager = dependencies.get_line_token_manager()

    assert token_manager is dependencies._line_token_manager
    assert handler._message_handler._agent is dependencies._care_agent
    assert handler._media_handler._agent is dependencies._care_agent
    assert handler._location_handler._agent is dependencies._care_agent
    assert (
        handler._message_handler._history_service is dependencies._line_history_service
    )
    assert (
        handler._message_handler._history_service._repo
        is dependencies.get_chat_history_repository()
    )
    assert handler._message_handler._user_profile_service is profile_service
    assert dependencies._consultation_service._user_profile_service is profile_service
    assert handler._replier._token_manager is token_manager
    assert handler._replier._tts_service is dependencies._tts_service
    assert (
        handler._message_handler._loading_animation_service
        is dependencies._line_loading_animation_service
    )
    assert profile_service._repo is dependencies._user_profile_repository
    assert dependencies._web_search_service is not None
    assert dependencies._rag_answer_service is not None


def test_get_mongodb_uri_returns_settings_uri(monkeypatch):
    monkeypatch.setattr(dependencies.settings, "MONGODB_URI", "mongodb://from-settings")

    assert dependencies.get_mongodb_uri() == "mongodb://from-settings"


def test_get_mongodb_uri_raises_when_missing(monkeypatch):
    monkeypatch.setattr(dependencies.settings, "MONGODB_URI", "")

    with pytest.raises(ValueError) as exc:
        dependencies.get_mongodb_uri()
    assert "MONGODB_URI" in str(exc.value)


def test_safety_alert_service_reuses_the_loaded_drug_catalog():
    """藥證庫十一萬多筆、啟動時載入一次；再載入一份是純粹的記憶體浪費。"""
    service = dependencies._safety_alert_service

    assert service._catalog_service is dependencies._drug_catalog_service


def test_safety_alert_service_is_wired_with_its_own_dependencies():
    service = dependencies._safety_alert_service

    assert service._extractor is dependencies._drug_mention_extractor
    assert service._replier is dependencies._line_replier
    assert service._user_profile_service is dependencies._user_profile_service
    assert service._dedupe_hours == settings.SAFETY_ALERT_DEDUPE_HOURS


def test_handlers_only_get_the_safety_service_when_the_flag_is_on():
    """開關是唯一的閘門：關閉時 handler 拿到 None，整條路徑一步都不執行。"""
    handler = dependencies.get_line_event_handler()
    expected = (
        dependencies._safety_alert_service if settings.SAFETY_ALERT_ENABLED else None
    )

    assert handler._message_handler._safety_alert_service is expected
    assert handler._media_handler._safety_alert_service is expected


def test_media_handler_gets_the_emergency_family_alert_service():
    """語音、圖片、影片、檔案裡的急症也要通知家人。

    建構子參數是可選的，漏傳不會拋任何例外，只會讓媒體訊息的家人通報悄悄
    消失——PR #123 合併時就是這樣，只接了文字那一條。
    """
    handler = dependencies.get_line_event_handler()
    service = dependencies._emergency_family_alert_service

    assert service is not None
    assert handler._message_handler._emergency_family_alert_service is service
    assert handler._media_handler._emergency_family_alert_service is service


def test_lost_location_service_reaches_text_voice_and_location_handlers():
    """「我走丟了」用打的、用講的、傳位置，三條路都要接到同一個走失服務。

    建構子參數是可選的，漏傳不會報錯，只會讓那一條路的求救悄悄變成一般問答——
    語音漏接的話，最可能用講的慌張長輩就叫不到家人。
    """
    handler = dependencies.get_line_event_handler()
    service = dependencies.get_lost_location_service()

    assert service is not None
    assert handler._message_handler._lost_location_service is service
    assert handler._media_handler._lost_location_service is service
    assert handler._location_handler._lost_location_service is service


def test_claim_verification_service_is_wired_with_identity_verifier():
    """Task 10 教訓比照 Task 3 review 記錄的 gemini_service 疏漏：
    identity_verifier 是可選參數，忘記在這裡注入不會拋任何例外，只會讓
    同一性驗證整條防線悄悄消失、向量誤配原樣回到線上（design.md 決策 9）。
    這支測試就是那道「沒有其他測試會攔到」的防線本身。"""
    if not settings.CLAIM_VERIFICATION_ENABLED:
        pytest.skip("CLAIM_VERIFICATION_ENABLED is false")

    service = dependencies._claim_verification_service
    assert service is not None
    assert service._identity_verifier is dependencies._claim_identity_verifier
    assert service._identity_verifier is not None
    # Jev 失敗時退回的 Gemini 版也要真的接上 gemini_service，否則 Jev 一掛
    # 就是每次都 raise（見 identity.py「唯一的例外」）。
    fallback = service._identity_verifier._fallback
    assert fallback._gemini is dependencies._gemini_service


def test_claim_matcher_is_wired_with_content_field_from_settings():
    """C2 finding：matcher 建構子的 content_field 預設值是硬寫的
    "chunk_content"，與 settings.MONGODB_TEXT_FIELD 的預設值 "text" 不同。
    這裡曾經完全沒有明確傳入，正確與否繫於「.env 裡的值剛好等於這個硬寫
    常數」的巧合；一旦照 .env.example 部署，match.content 就會是空字串，
    導致理由改寫的 prompt 沒有查核報告內容可用。這支測試釘住接線本身，
    而不是只靠「目前這份 .env 剛好對」的僥倖。"""
    if not settings.CLAIM_VERIFICATION_ENABLED:
        pytest.skip("CLAIM_VERIFICATION_ENABLED is false")

    matcher = dependencies._claim_matcher
    assert matcher is not None
    assert matcher.content_field == settings.MONGODB_TEXT_FIELD


# ── medical-news-push 的組裝 ────────────────────────────────────────


def test_medical_news_share_service_is_singleton():
    from app.dependencies import get_medical_news_share_service

    assert get_medical_news_share_service() is get_medical_news_share_service()


def test_medical_news_services_are_exposed():
    """三個 getter 都存在。索引與 Tier 2 允許為 None（缺 Firecrawl 或缺知識庫
    連線時），呼叫端據此不啟動對應的排程——這個降級方向是刻意的：Tier 1
    缺席時使用者仍每天收得到 Tier 2。"""
    from app.dependencies import (
        get_drug_news_index_service,
        get_kb_digest_service,
        get_medical_news_share_service,
    )

    assert get_medical_news_share_service() is not None
    # 這兩個在測試環境可能為 None，只斷言呼叫不拋錯。
    get_drug_news_index_service()
    get_kb_digest_service()


def test_dispatcher_receives_share_service():
    from app.dependencies import get_line_event_handler, get_medical_news_share_service

    dispatcher = get_line_event_handler()
    assert (
        dispatcher._medical_news_share_service is get_medical_news_share_service()
    )


def test_medication_status_tool_is_wired_to_the_shared_authorization_service():
    """查家人的服藥狀況必須經過同一個授權決策點。

    工具的服務是模組層級注入的：漏了 configure 不會拋任何例外，只會讓工具永遠
    回「暫時查不到用藥紀錄」。
    """
    from app.repositories.medication_repository import MedicationLogRepository
    from app.tools import medication_status_tools

    service = medication_status_tools._medication_status_service
    assert service is dependencies._medication_status_service
    assert service._authz is dependencies._family_authorization_service
    assert service._logs is MedicationLogRepository


def test_tts_is_handed_to_care_tts_when_the_service_url_is_set():
    """正式環境音檔要存在 care-tts 的 PVC；本機開發沒設網址就照舊自己合成。"""
    from app.services.line_messaging.reply.remote_tts_service import RemoteTTSService
    from app.services.line_messaging.reply.tts_service import TTSService

    assert isinstance(
        dependencies._build_tts_service("http://care-tts:8000"), RemoteTTSService
    )
    assert isinstance(dependencies._build_tts_service(""), TTSService)


def test_symptom_normalizer_uses_low_thinking_on_the_main_model():
    """正規化中間帶的決選改用 thinking low（2026-11-19 實測：準確度持平、中位快 2.5 秒）。

    只換思考強度、不換模型：flash-lite 同一批 300 句錯對條目 40 次（現行 5 次），
    「尿尿會燒」對到燒燙傷，會給出錯的科別。
    """
    normalizer = dependencies._symptom_department_service._normalizer
    gemini = normalizer._gemini
    assert gemini is not dependencies._gemini_service
    assert gemini.chat_model.model.endswith(settings.MODEL_NAME)
    assert gemini.chat_model.thinking_level == "low"

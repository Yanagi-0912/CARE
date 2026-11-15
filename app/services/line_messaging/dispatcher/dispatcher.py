import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional
from urllib.parse import parse_qs

from linebot.v3.messaging import TextMessage
from linebot.v3.webhooks import (
    AudioMessageContent,
    FileMessageContent,
    FollowEvent,
    ImageMessageContent,
    LocationMessageContent,
    MessageEvent,
    PostbackEvent,
    StickerMessageContent,
    TextMessageContent,
    UnfollowEvent,
    UserSource,
    VideoMessageContent,
)
from app.core.request_context import (
    new_request_id,
    reset_request_id,
    set_request_id,
)
from app.core.user_font_size import (
    normalize_user_font_size,
    reset_request_font_size,
    set_request_font_size,
)
from app.core.user_language import (
    DEFAULT_USER_LANGUAGE,
    normalize_user_language,
    reset_request_language,
    set_request_language,
)
from app.core.request_logging import log_done, log_stage, log_start
from app.i18n.messages import t
from resources.flex_messages.lost_location_flex_message import LOST_CONFIRM_ACTION
from app.models.medication import TAIPEI_TZ, to_taipei_hm
from app.services.appointment.appointment_service import AppointmentError
from app.services.line_messaging.flex.appointment_flex import (
    ATTEND_ACTION,
    DEPART_ACTION,
    build_report_ack_flex,
    format_hm,
    format_when,
)
from app.services.line_messaging.flex.medication_flex import build_patient_medication_flex
from app.services.line_messaging.flex.medication_report_flex import (
    REPORT_SLOT_ACTION,
    UNDO_REPORT_ACTION,
    as_flex_message,
)
from app.services.line_messaging.flex.feature_video_flex import build_feature_video_flex
from app.services.line_messaging.flex.welcome_flex import (
    FEATURE_SECTION_ACTION,
    FEATURE_VIDEO_ACTION,
    build_feature_section_flex,
    build_welcome_flex,
)
from app.services.line_messaging import feature_videos
from app.services.line_messaging.feature_guide_intent import is_feature_guide_intent
from app.services.line_messaging.handler.message_handler import (
    LineMessageHandler,
    LineValidationError,
)
from app.services.line_messaging.handler.facility_detail_handler import LineFacilityDetailHandler
from app.services.clinic_transcript import line_flow as clinic_flow
from app.services.line_messaging.handler.media_handler import LineMediaHandler
from app.services.line_messaging.handler.location_handler import LineLocationHandler
from app.services.line_messaging.reply.reply import LineReplier
from app.services.line_messaging.sticker_reply import sticker_reply_key
from app.repositories.user_profile_repository import UserProfileRepository

logger = logging.getLogger(__name__)

CLINIC_ACTIONS = frozenset(
    {
        clinic_flow.START_ACTION,
        clinic_flow.CONSENT_ACTION,
        clinic_flow.CANCEL_ACTION,
        clinic_flow.NOT_VISIT_ACTION,
    }
)

# 追蹤狀態 (line_id, following, at) → 是否有更新到。預設走 repository 的
# 靜態方法；測試以建構子注入替身。
SetFollowingFn = Callable[[str, bool, datetime], Awaitable[bool]]


def _event_label(event) -> str:
    if isinstance(event, PostbackEvent):
        return "postback"
    if isinstance(event, MessageEvent):
        message = event.message
        if isinstance(message, TextMessageContent):
            return "text"
        if isinstance(message, LocationMessageContent):
            return "location"
        if isinstance(message, StickerMessageContent):
            return "sticker"
        if isinstance(
            message,
            (
                ImageMessageContent,
                VideoMessageContent,
                AudioMessageContent,
                FileMessageContent,
            ),
        ):
            return getattr(message, "type", None) or type(message).__name__
        return f"message:{type(message).__name__}"
    return type(event).__name__


def _report_moment(taken_time: str, now: Optional[datetime] = None) -> datetime:
    """反問卡的按鈕帶回來的服藥時刻（HH:MM）換成今天的台北時間。

    帶不回來或格式怪異時用現在：按鈕上的值是系統自己寫進去的，走到這裡代表
    postback 被改過或版本不一致，退回現在比整個拒絕處理好——使用者按了，就該
    有東西被記下來。
    """
    now = (now or datetime.now(TAIPEI_TZ)).astimezone(TAIPEI_TZ)
    parts = (taken_time or "").split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return now
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return now
    stated = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return now if stated > now else stated


class LineEventDispatcher:
    """事件分發器，負責接收 Webhook 解析的事件，並分發至對應處理器。"""

    def __init__(
        self,
        message_handler: LineMessageHandler,
        media_handler: LineMediaHandler,
        location_handler: LineLocationHandler,
        facility_detail_handler: LineFacilityDetailHandler,
        replier: LineReplier,
        medication_service=None,
        medication_report_service=None,
        medical_news_share_service=None,
        appointment_service=None,
        line_language_service=None,
        liff_url: str = "",
        public_base_url: str = "",
        set_following: Optional[SetFollowingFn] = None,
        clinic_recording_flow=None,
    ):
        self._message_handler = message_handler
        self._media_handler = media_handler
        self._location_handler = location_handler
        self._facility_detail_handler = facility_detail_handler
        self._replier = replier
        self._medication_service = medication_service
        # 聊天回報服藥的卡片按鈕（「記錯了」、反問時挑哪一頓）。未設定時同樣只記 log。
        self._medication_report_service = medication_report_service
        # 未設定時該 postback 分支只記 log，與 _medication_service 為 None 時的
        # 既有處理一致——功能沒開不該讓事件處理拋錯。
        self._medical_news_share_service = medical_news_share_service
        # 掛號提醒卡片上的「我已出發／我已到診」。未設定時同樣只記 log。
        self._appointment_service = appointment_service
        # 加好友歡迎卡：新好友還沒有 profile，語言改向 LINE 查。未設定時用預設
        # 語言；liff_url 為空時卡片省略填資料按鈕。
        self._line_language_service = line_language_service
        self._liff_url = liff_url
        # 影片清單與媒體使用公開網址。空字串時省略影片入口。
        self._public_base_url = public_base_url
        self._set_following = set_following
        # 在聊天室錄看診的按鈕（開始、徵詢同意、取消）。未設定時只記 log。
        self._clinic_recording_flow = clinic_recording_flow
        # 同一位使用者的事件要照順序處理：webhook 現在是每個事件各開一個 task
        # （見 routers/line/webhook.py），同一個人連傳兩句會併行，第二句的
        # agent 讀不到第一句的對話紀錄，回覆順序也可能顛倒。不同使用者之間
        # 仍然併行。dict 以使用者為鍵，值是 (lock, 等待中的事件數)；沒人在
        # 用就移除，所以大小上限是「此刻正在處理的使用者數」，不會無限長。
        self._user_locks: dict[str, list] = {}

    async def handle(self, event) -> None:
        """分發單一事件至對應的方法處理。"""
        source = getattr(event, "source", None)
        if not isinstance(source, UserSource):
            # 群組／聊天室（GroupSource／RoomSource）的事件：CARE 是一對一的
            # 健康助理，個人檔案、對話紀錄、家人通報都綁在個人上，群組裡的
            # 訊息不能拿某個人的檔案去回。只記 info、不回覆。
            logger.info(
                "略過非一對一來源的 LINE 事件 source=%s event=%s",
                getattr(source, "type", None) or type(source).__name__,
                type(event).__name__,
            )
            return

        user_id = getattr(source, "user_id", "") or ""
        if not user_id:
            logger.warning("LINE 事件缺少 user_id，無法處理 event=%s", type(event).__name__)
            return

        # reply_token 只有 message／postback／follow 這類事件才有；unfollow 沒有，
        # 那不是格式錯誤。缺 token 的可回覆事件照常處理：replier 會自動改走 push。
        reply_token = getattr(event, "reply_token", "") or ""
        if not reply_token and not isinstance(event, UnfollowEvent):
            logger.warning(
                "LINE 事件缺少 reply_token，回覆將改走 push event=%s", type(event).__name__
            )

        rid_token = set_request_id(new_request_id())
        started = time.perf_counter()
        status = "ok"
        event_type = type(event).__name__
        handler = getattr(self, f"_handle_{event_type}", self._handle_unsupported_event)

        # 語言在進 handler 之前就決定好：以前是在 except 裡才查，處理失敗時
        # 再查一次 Mongo——如果失敗的原因正是 Mongo 掛了，這一查會在 except
        # 裡再炸一次，使用者連「發生錯誤」都收不到。
        # 讀一次檔案給整條路徑用：以前這裡讀一次決定語言，handler 進去再讀一次
        # 拿字級、語音設定，媒體訊息辨識前又讀一次——同一筆資料一則訊息查三次。
        user_profile = await self._load_user_profile_safely(user_id)
        user_language = self._language_from_profile(user_profile)

        try:
            log_start(
                logger,
                event=_event_label(event),
                user=user_id[:10],
            )
            async with self._user_lock(user_id):
                await handler(event, user_profile=user_profile)
        except LineValidationError as e:
            status = "validation_error"
            await self._reply_error_safely(reply_token, user_id, str(e), user_language)
        except Exception:
            status = "error"
            logger.exception("Error in event dispatcher handling event %s", event_type)
            await self._reply_error_safely(
                reply_token,
                user_id,
                t("line.fallback_process_error", language=user_language),
                user_language,
            )
        finally:
            total_ms = int((time.perf_counter() - started) * 1000)
            log_done(logger, status=status, total_ms=total_ms)
            reset_request_id(rid_token)

    @asynccontextmanager
    async def _user_lock(self, user_id: str):
        entry = self._user_locks.setdefault(user_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0 and self._user_locks.get(user_id) is entry:
                del self._user_locks[user_id]

    async def _load_user_profile_safely(self, user_id: str) -> dict | None:
        """讀不到就回 None：語言用預設，下游 handler 會自己再試一次。"""
        if not self._user_profile_service:
            return None
        try:
            return await self._user_profile_service.get_user_profile(user_id)
        except Exception:
            logger.warning("讀取使用者檔案失敗，以預設語言回覆", exc_info=True)
            return None

    async def _reply_error_safely(
        self, reply_token: str, user_id: str, text: str, language: str
    ) -> None:
        """except 分支裡的回覆：這裡再拋出去就沒有人接了（webhook 已回 200）。"""
        try:
            await self._replier.reply(
                reply_token=reply_token,
                message_text=text,
                user_id=user_id,
                voice_reply_enabled=False,
                language=language,
            )
        except Exception:
            logger.exception("錯誤說明也送不出去 user_id=%s", user_id[:10])

    async def _handle_MessageEvent(
        self, event: MessageEvent, *, user_profile: dict | None = None
    ) -> None:
        message = event.message

        if isinstance(message, TextMessageContent):
            if is_feature_guide_intent(message.text):
                await self._reply_feature_guide(event, user_profile=user_profile)
                return
            await self._message_handler.handle(event, user_profile=user_profile)
        elif isinstance(message, LocationMessageContent):
            await self._location_handler.handle(event)
        elif isinstance(
            message,
            (
                ImageMessageContent,
                VideoMessageContent,
                AudioMessageContent,
                FileMessageContent,
            ),
        ):
            await self._media_handler.handle(event, user_profile=user_profile)
        elif isinstance(message, StickerMessageContent):
            await self._reply_to_sticker(event, message, user_profile=user_profile)
        else:
            logger.warning("Unsupported message content type: %s", type(message).__name__)

    async def _reply_to_sticker(
        self,
        event: MessageEvent,
        message: StickerMessageContent,
        *,
        user_profile: dict | None = None,
    ) -> None:
        """貼圖回一句固定的話，不進 agent（理由見 sticker_reply 模組說明）。

        不唸語音、不寫進對話紀錄：跟按鈕回覆的「已記錄」一樣只是一句應答；對話
        紀錄只帶最近五則進 agent，貼圖寫進去會把前面真正的提問擠出去。
        """
        user_id = getattr(event.source, "user_id", "")
        key = sticker_reply_key(message.keywords, message.text)
        # 關鍵字是實驗性欄位：記下每張貼圖帶了幾個、落在哪一類，才看得出
        # fallback 的比例高不高、值不值得改成讓模型看圖。
        log_stage(
            logger,
            "sticker",
            reply=key,
            keywords=len(message.keywords or []),
            has_text=bool(message.text),
        )
        language = (
            self._language_from_profile(user_profile)
            if user_profile is not None
            else await self._resolve_user_language(user_id)
        )
        await self._replier.reply(
            reply_token=event.reply_token,
            message_text=t(key, language=language),
            user_id=user_id,
            voice_reply_enabled=False,
            language=language,
        )

    async def _handle_PostbackEvent(
        self, event: PostbackEvent, *, user_profile: dict | None = None
    ) -> None:
        user_id = getattr(event.source, "user_id", "")
        if user_profile is None and self._user_profile_service:
            user_profile = await self._user_profile_service.get_user_profile(user_id)

        # 下游 handler 只拿得到 user_id，語言與字級改由 ContextVar 傳遞
        lang_token = set_request_language(self._language_from_profile(user_profile))
        font_token = set_request_font_size(self._font_size_from_profile(user_profile))
        try:
            await self._dispatch_postback(event, user_id, user_profile)
        finally:
            reset_request_language(lang_token)
            reset_request_font_size(font_token)

    async def _dispatch_postback(
        self, event: PostbackEvent, user_id: str, user_profile
    ) -> None:
        reply_token = getattr(event, "reply_token", "")
        postback_data = getattr(getattr(event, "postback", None), "data", "")
        user_language = self._language_from_profile(user_profile)

        params = parse_qs(postback_data)
        action = params.get("action", [""])[0]

        if action == FEATURE_SECTION_ACTION:
            section = params.get("section", [""])[0]
            if section in feature_videos.SECTION_KEYS:
                language, font_size = await self._card_preferences(user_id, user_profile)
                await self._replier.reply_flex(
                    reply_token=reply_token,
                    user_id=user_id,
                    flex_message=build_feature_section_flex(
                        section,
                        language=language,
                        font_size=font_size,
                        with_videos=bool(self._public_base_url),
                    ),
                )
            return

        if action == FEATURE_VIDEO_ACTION:
            await self._reply_feature_video(
                reply_token, user_id, params.get("section", [""])[0], user_profile
            )
            return

        if action == "confirm_medication":
            log_id = params.get("log_id", [""])[0]
            if not log_id:
                logger.warning("confirm_medication postback missing log_id")
                return

            if self._medication_service:
                # 逐藥確認的 postback 才會帶 medication_id；整批的【全部已服用】
                # 不帶，維持既有行為（spec「逐藥確認」：不帶藥品 id 的確認直接
                # 轉 taken）。
                medication_id = params.get("medication_id", [""])[0] or None
                log = await self._medication_service.confirm_medication(
                    log_id, user_id, medication_id=medication_id
                )

                if log.status == "taken":
                    taken_time_str = to_taipei_hm(log.taken_at)
                    scheduled_time_str = to_taipei_hm(log.scheduled_at, default="08:00")
                    # 已完成的卡片要留下「這次吃了哪幾種藥」——提醒卡上有的資訊
                    # 不該在按下確認後就消失，那是使用者事後唯一查得到的憑據。
                    # 查不到時回傳空清單，卡片自動退回沒有藥品區塊的原樣。
                    medication_names = (
                        await self._medication_service.list_medication_names_for_log(log)
                    )

                    disabled_flex = build_patient_medication_flex(
                        log_id=log_id,
                        slot_type=log.slot_type,
                        scheduled_time=scheduled_time_str,
                        disabled=True,
                        taken_at_str=taken_time_str,
                        medication_names=medication_names,
                        language=user_language,
                        font_size=self._font_size_from_profile(user_profile),
                    )
                    await self._replier.reply_flex(
                        reply_token=reply_token,
                        flex_message=disabled_flex,
                        user_id=user_id,
                    )
                else:
                    # 逐藥確認尚未到齊：以純文字回覆已記錄與尚未確認的藥品，
                    # 讓使用者知道「按有生效」而不必等下一則卡片（spec
                    # 「逐藥確認」，design 決策 6）。回覆走 reply token，
                    # 不耗推播額度。
                    taken = await self._medication_service.taken_names_for_log(log)
                    remaining = [
                        entry.name
                        for group in await self._medication_service.medication_groups_for_log(
                            log
                        )
                        for (_medication_id, entry) in group.items
                    ]
                    # `taken_names_for_log` 查不到藥名時退化回空清單（見該
                    # 方法註解：查詢失敗只記 log、不往外拋）——這裡不能照樣
                    # `、`.join 出一段空字串塞進「已記錄：」後面，那會回覆
                    # 「已記錄：。還有 N 種：…」這種看不出記錄了什麼的句子。
                    # 四種組合分開處理：有記錄／無記錄各自搭配有／無待確認，
                    # 都沒有時才退回 meds.recorded 的既有措辭。
                    if taken and remaining:
                        progress_text = t(
                            "meds.progress", language=user_language
                        ).format(
                            taken="、".join(taken),
                            count=len(remaining),
                            remaining="、".join(remaining),
                        )
                    elif taken:
                        progress_text = t(
                            "meds.progress_none_left", language=user_language
                        ).format(taken="、".join(taken))
                    elif remaining:
                        progress_text = t(
                            "meds.progress_no_taken", language=user_language
                        ).format(
                            count=len(remaining),
                            remaining="、".join(remaining),
                        )
                    else:
                        progress_text = t("meds.recorded", language=user_language)
                    await self._replier.reply(
                        reply_token=reply_token,
                        message_text=progress_text,
                        user_id=user_id,
                        voice_reply_enabled=False,
                        language=user_language,
                    )
            else:
                await self._replier.reply(
                    reply_token=reply_token,
                    message_text=t("meds.recorded", language=user_language),
                    user_id=user_id,
                    voice_reply_enabled=False,
                    language=user_language,
                )
        elif action == UNDO_REPORT_ACTION:
            # 聊天回報是模型判讀出來的，它把「我吃了沒」讀成「我吃了」時，那一頓
            # 會被標成 taken，T+20 催促與 T+30 家屬警報就此靜音。這顆按鈕是使用者
            # 自己按的，不再經過模型一次。
            await self._handle_medication_report_undo(
                log_id=params.get("log_id", [""])[0],
                reply_token=reply_token,
                user_id=user_id,
                language=user_language,
            )
        elif action == REPORT_SLOT_ACTION:
            # 反問「是哪一頓」之後，使用者按了其中一顆。服藥時刻跟著按鈕帶回來
            # ——他在反問之前就講了「12 點吃的」，按下按鈕的現在不是那個事實。
            await self._handle_medication_report_slot(
                log_id=params.get("log_id", [""])[0],
                taken_time=params.get("at", [""])[0],
                reply_token=reply_token,
                user_id=user_id,
                language=user_language,
            )
        elif action in (DEPART_ACTION, ATTEND_ACTION):
            await self._handle_appointment_report(
                action=action,
                appointment_id=params.get("appointment_id", [""])[0],
                reply_token=reply_token,
                user_id=user_id,
                user_profile=user_profile,
            )
        elif action == "share_medical_news":
            news_ref = params.get("news_ref", [""])[0]
            if not news_ref:
                logger.warning("share_medical_news postback missing news_ref")
                return
            if self._medical_news_share_service is None:
                logger.warning("share_medical_news postback but service not configured")
                return
            await self._medical_news_share_service.share(
                sharer_id=user_id,
                news_ref=news_ref,
                reply_token=reply_token,
                language=user_language,
                font_size=self._font_size_from_profile(user_profile),
            )
        elif action == LOST_CONFIRM_ACTION:
            # 走失分類器沒把握時，回覆下方多一顆「我迷路了，通知家人」，他按了。
            # 原話從 postback 帶回來，家人收到的通報才有他當時說的話。
            await self._message_handler.start_lost_flow(
                user_id=user_id,
                reply_token=reply_token,
                user_text=params.get("w", [""])[0],
                intent="lost",
                language=user_language,
                font_size=self._font_size_from_profile(user_profile),
            )
        elif action == "already_done":
            await self._replier.reply(
                reply_token=reply_token,
                message_text=t("meds.already_recorded", language=user_language),
                user_id=user_id,
                voice_reply_enabled=False,
                language=user_language,
            )
        elif action == "toggle_voice_reply":
            if "enabled" in params:
                enabled = params.get("enabled", ["false"])[0].lower() == "true"
            else:
                current = self._parse_voice_reply_enabled(user_profile)
                enabled = not current
            updated = False
            if self._user_profile_service:
                updated = await self._user_profile_service.update_voice_reply_enabled(
                    user_id, enabled
                )

            if updated:
                status_msg = (
                    t("voice.enabled", language=user_language)
                    if enabled
                    else t("voice.disabled", language=user_language)
                )
            else:
                status_msg = t("voice.need_login", language=user_language)
            await self._replier.reply(
                reply_token=reply_token,
                message_text=status_msg,
                user_id=user_id,
                voice_reply_enabled=False,
                language=user_language,
            )
        #點擊"查看院所詳細資訊"按鈕時，回應該診所的詳細資料
        elif action == "view_facility_detail":
            facility_id = params.get("facility_id", [""])[0]
            await self._facility_detail_handler.handle_view_facility_detail(
                facility_id=facility_id,
                reply_token=reply_token,
                user_id=user_id,
            )
        elif action in CLINIC_ACTIONS:
            await self._handle_clinic_recording_postback(
                action, params, reply_token, user_id, user_language
            )
        else:
            logger.warning("Unknown postback action: %s", action)

    async def _handle_clinic_recording_postback(
        self,
        action: str,
        params: dict,
        reply_token: str,
        user_id: str,
        language: str,
    ) -> None:
        flow = self._clinic_recording_flow
        if flow is None:
            logger.warning("%s postback but clinic recording flow not configured", action)
            return
        if action == clinic_flow.START_ACTION:
            await flow.start(
                user_id,
                reply_token,
                language,
                appointment_id=params.get("appointment_id", [""])[0],
                hospital_name=params.get("hospital_name", [""])[0],
                department=params.get("department", [""])[0],
            )
        elif action == clinic_flow.CONSENT_ACTION:
            await flow.choose_consent(
                user_id, reply_token, language, params.get("mode", [""])[0]
            )
        else:
            await flow.cancel(
                user_id,
                reply_token,
                language,
                not_visit=action == clinic_flow.NOT_VISIT_ACTION,
            )

    async def _handle_medication_report_undo(
        self,
        *,
        log_id: str,
        reply_token: str,
        user_id: str,
        language: str,
    ) -> None:
        """聊天回報卡上的「記錯了」。

        LINE 不能修改已送出的訊息，原卡上的按鈕之後仍按得下去。所以回覆的是一張
        新的「已取消」卡片；再按一次時服務層找不到可撤銷的紀錄，回固定文案。
        """
        if not log_id:
            logger.warning("%s postback missing log_id", UNDO_REPORT_ACTION)
            return
        if self._medication_report_service is None:
            logger.warning("%s postback but report service not configured", UNDO_REPORT_ACTION)
            return

        bubble, text = await self._medication_report_service.undo(
            user_id, log_id, language=language
        )
        if bubble is None:
            await self._replier.reply(
                reply_token=reply_token,
                message_text=text,
                user_id=user_id,
                voice_reply_enabled=False,
                language=language,
            )
            return
        await self._replier.reply_flex(
            reply_token=reply_token,
            flex_message=as_flex_message(bubble, text),
            user_id=user_id,
        )

    async def _handle_medication_report_slot(
        self,
        *,
        log_id: str,
        taken_time: str,
        reply_token: str,
        user_id: str,
        language: str,
    ) -> None:
        """反問「是哪一頓」之後按下的那一顆。

        服務層回的是與聊天那條路完全相同的東西（Flex JSON 或純文字），所以這裡
        走 replier 既有的解析：工具產的 Flex 與這裡產的 Flex 是同一張卡，不該
        因為來源不同而長得不一樣。
        """
        if not log_id:
            logger.warning("%s postback missing log_id", REPORT_SLOT_ACTION)
            return
        if self._medication_report_service is None:
            logger.warning("%s postback but report service not configured", REPORT_SLOT_ACTION)
            return

        moment = _report_moment(taken_time)
        reply_text = await self._medication_report_service.confirm_slot(
            user_id, log_id, moment, language=language
        )
        await self._replier.reply(
            reply_token=reply_token,
            message_text=reply_text,
            user_id=user_id,
            voice_reply_enabled=False,
            language=language,
        )

    async def _handle_appointment_report(
        self,
        *,
        action: str,
        appointment_id: str,
        reply_token: str,
        user_id: str,
        user_profile,
    ) -> None:
        """掛號提醒卡片上的「我已出發／我已到診」。

        本人與家屬收到同一張卡、同一顆按鈕，按下的人就是回報者。授權與狀態轉移
        都在 AppointmentService——與 LIFF 的 POST .../depart、.../attend 同一條路——
        這裡只負責把結果換成回覆。

        LINE 不能修改已送出的訊息：原本那張卡片上的按鈕之後仍然按得下去。所以回覆
        的是一張新的「已記錄」卡片；之後有人再按同一顆按鈕（例如另一位家屬），服務層
        冪等回傳現況，這裡回覆同一張「已記錄」卡片，上面寫著原本是誰在幾點回報的。
        """
        if not appointment_id:
            logger.warning("%s postback missing appointment_id", action)
            return
        if self._appointment_service is None:
            logger.warning("%s postback but appointment service not configured", action)
            return

        language = self._language_from_profile(user_profile)
        font_size = self._font_size_from_profile(user_profile)
        service = self._appointment_service
        try:
            if action == DEPART_ACTION:
                reminder = await service.depart(appointment_id, user_id)
            else:
                reminder = await service.attend(appointment_id, user_id)
        except AppointmentError as exc:
            await self._replier.reply(
                reply_token=reply_token,
                message_text=exc.localized(language),
                user_id=user_id,
                voice_reply_enabled=False,
                language=language,
            )
            return

        kind = "departed" if action == DEPART_ACTION else "attended"
        reported_at = reminder.departed_at if kind == "departed" else reminder.attended_at
        reporter_id = (
            reminder.departed_by_user_id if kind == "departed" else reminder.attended_by_user_id
        )
        fallback_name = t("flex.appt.fallback_name", language=language)
        if reporter_id == user_id:
            reporter_name = t("flex.appt.you", language=language)
        else:
            reporter_name = await service.display_name(reporter_id) or fallback_name
        patient_name = None
        if reminder.user_id != user_id:
            patient_name = await service.display_name(reminder.user_id) or fallback_name

        ack = build_report_ack_flex(
            kind=kind,
            when_text=format_when(reminder.local_appointment_at, language),
            hospital_name=reminder.hospital_name,
            reported_time=format_hm(reminder.local(reported_at)) if reported_at else "",
            reporter_name=reporter_name,
            patient_name=patient_name,
            language=language,
            font_size=font_size,
        )
        await self._replier.reply_flex(
            reply_token=reply_token,
            flex_message=ack,
            user_id=user_id,
        )

    async def _handle_FollowEvent(
        self, event: FollowEvent, *, user_profile: dict | None = None
    ) -> None:
        """加好友（含解除封鎖後加回）時回一張歡迎卡。

        任何失敗都只記 log、不往外拋：外層 handle() 的例外處理會回「處理訊息時
        發生錯誤」，那不該是新好友收到的第一則訊息。
        """
        user_id = getattr(event.source, "user_id", "")
        # 封鎖後再加回：先前 unfollow 標成不再追蹤，這裡要標回來，排程器才會
        # 再推播給他。標記失敗不擋歡迎卡。
        await self._mark_following(user_id, True)
        try:
            language, font_size = await self._welcome_preferences(user_id)
            await self._send_feature_guide(event.reply_token, user_id, language, font_size)
        except Exception:
            logger.exception("Failed to send welcome card")

    async def _reply_feature_guide(
        self, event: MessageEvent, *, user_profile: dict | None = None
    ) -> None:
        """傳「功能說明」時回同一張歡迎卡（理由見 feature_guide_intent）。

        比照貼圖：不唸語音、不寫進對話紀錄，對話紀錄只帶最近五則進 agent。
        """
        user_id = getattr(event.source, "user_id", "")
        language, font_size = await self._card_preferences(user_id, user_profile)
        ok = await self._send_feature_guide(event.reply_token, user_id, language, font_size)
        log_stage(logger, "feature_guide", ok=ok)

    async def _send_feature_guide(
        self, reply_token: str, user_id: str, language: str, font_size: str
    ) -> bool:
        card = build_welcome_flex(self._liff_url, language=language, font_size=font_size)
        if not self._public_base_url:
            return await self._replier.reply_flex(
                reply_token=reply_token, flex_message=card, user_id=user_id
            )

        title = t("feature_video.catalog_title", language)
        url = feature_videos.catalog_url(self._public_base_url, language)
        # 獨立文字訊息可直接點連結，即使桌面版沒有繪製 Flex。
        # 快速回覆放最後一則，LINE 才會顯示在聊天室底部。
        link = TextMessage(text=f"{title}\n{url}", quickReply=card.quick_reply)
        card.quick_reply = None
        return await self._replier.reply_messages(
            reply_token=reply_token, user_id=user_id, messages=[card, link], language=language
        )

    async def _reply_feature_video(
        self, reply_token: str, user_id: str, section: str, user_profile
    ) -> None:
        """點選分類卡的「看操作示範」後，回覆該分類的影片。"""
        if not self._public_base_url or section not in feature_videos.SECTION_KEYS:
            # 按鈕只在有 PUBLIC_BASE_URL 時才出現；走到這裡多半是舊卡片或被改過的 data。
            logger.warning("feature_video postback 無法處理 section=%s", section)
            return
        language, font_size = await self._card_preferences(user_id, user_profile)
        ok = await self._replier.reply_flex(
            reply_token=reply_token,
            flex_message=build_feature_video_flex(
                section,
                self._public_base_url,
                language=language,
                font_size=font_size,
            ),
            user_id=user_id,
        )
        log_stage(logger, "feature_video", section=section, ok=ok)

    async def _handle_UnfollowEvent(
        self, event: UnfollowEvent, *, user_profile: dict | None = None
    ) -> None:
        """封鎖或刪除好友：只把 profile 標成不再追蹤，不回覆（也沒有 reply token）。

        不刪資料：LINE 的封鎖是可逆的，解除封鎖會再收到 FollowEvent；而且家人
        族譜、用藥紀錄還掛在這個人身上。標記是給排程器用的——推播給封鎖我們的
        人會被 LINE 拒收（400），白白吃額度還算成失敗。
        """
        user_id = getattr(event.source, "user_id", "")
        updated = await self._mark_following(user_id, False)
        log_stage(logger, "unfollow", updated=updated)

    async def _mark_following(self, user_id: str, following: bool) -> bool:
        """更新追蹤旗標；沒有 profile（從沒開過 LIFF）就沒東西可標，回 False。"""
        if not user_id:
            return False
        set_following = self._set_following or UserProfileRepository.set_following
        try:
            return bool(
                await set_following(user_id, following, datetime.now(tz=timezone.utc))
            )
        except Exception:
            logger.exception(
                "更新追蹤狀態失敗 user_id=%s following=%s", user_id[:10], following
            )
            return False

    async def _card_preferences(self, user_id: str, user_profile) -> tuple[str, str]:
        """歡迎卡與示範影片的語言、字級：有 profile 照設定，沒有就跟加好友時一樣問 LINE。

        沒開過 LIFF 的新好友沒有 profile；只看 profile 會退回中文，跟他收到的
        歡迎卡（照 LINE App 語言）對不上。
        """
        if user_profile is not None:
            return self._language_from_profile(user_profile), self._font_size_from_profile(
                user_profile
            )
        return await self._welcome_preferences(user_id)

    async def _welcome_preferences(self, user_id: str) -> tuple[str, str]:
        """歡迎卡的語言與字級。

        已有 profile（封鎖後再加回）照使用者的設定；沒有的話向 LINE 查 App 語言，
        規則與 LIFF 首次登入相同——不在支援清單內就退回預設語言。
        """
        profile = None
        if self._user_profile_service:
            profile = await self._user_profile_service.get_user_profile(user_id)
        if profile:
            return self._language_from_profile(profile), self._font_size_from_profile(profile)

        line_language = None
        if self._line_language_service:
            # get_language 是同步 requests，丟到 thread 避免卡住 event loop
            line_language = await asyncio.to_thread(
                self._line_language_service.get_language, user_id
            )
        return normalize_user_language(line_language), normalize_user_font_size(None)

    async def _handle_unsupported_event(self, event, *, user_profile=None) -> None:
        logger.warning("Unsupported LINE event type: %s", type(event).__name__)

    async def _resolve_user_language(self, user_id: str) -> str:
        if not self._user_profile_service:
            return DEFAULT_USER_LANGUAGE
        profile = await self._user_profile_service.get_user_profile(user_id)
        return self._language_from_profile(profile)

    @staticmethod
    def _language_from_profile(user_profile) -> str:
        if not user_profile:
            return DEFAULT_USER_LANGUAGE
        settings = user_profile.get("settings") or {}
        return normalize_user_language(settings.get("language"))

    @staticmethod
    def _font_size_from_profile(user_profile) -> str:
        settings = (user_profile or {}).get("settings") or {}
        return normalize_user_font_size(settings.get("font_size"))

    @staticmethod
    def _parse_voice_reply_enabled(user_profile) -> bool:
        """解析 profile 的語音回覆開關；缺省為 False（與 UserSettings 一致）。"""
        if not user_profile:
            return False
        settings = user_profile.get("settings") or {}
        if isinstance(settings, dict) and "voice_reply_enabled" in settings:
            return bool(settings["voice_reply_enabled"])
        return bool(user_profile.get("voice_reply_enabled", False))

    # --- 以下屬性為回溯相容與測試相容所設 ---

    @property
    def _agent(self):
        return self._message_handler._agent

    @property
    def _token_manager(self):
        return self._replier._token_manager

    @property
    def _user_profile_service(self):
        return self._message_handler._user_profile_service

    @property
    def _history_service(self):
        return self._message_handler._history_service

    @property
    def _tts_service(self):
        return self._replier._tts_service

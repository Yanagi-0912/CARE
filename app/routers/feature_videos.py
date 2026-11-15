"""功能說明操作示範影片的靜態服務路徑（說明見 app/services/line_messaging/feature_videos.py）。

比照 app/routers/drug_appearance/images.py：不用 StaticFiles 整個目錄掛載，
語言與檔名都先比對白名單才碰檔案系統，順便擋掉路徑穿越。

FileResponse 會處理 Range 標頭（回 206）。iPhone 的播放器要能分段讀取才肯
播 mp4，LINE 抓影片時也會帶 Range。
"""

import re
from html import escape

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from app.core.user_language import SUPPORTED_LANGUAGES
from app.i18n import t
from app.services.line_messaging import feature_videos

router = APIRouter(tags=["Feature Videos"])

NOT_FOUND_DETAIL = "Video not found"

_MEDIA_TYPES = {
    feature_videos.VIDEO_EXT: "video/mp4",
    feature_videos.PREVIEW_EXT: "image/jpeg",
}
_FILENAME_PATTERN = re.compile(
    rf"^(?P<section>[a-z]+)\.(?P<ext>{'|'.join(_MEDIA_TYPES)})$"
)


@router.get("/{language}", response_class=HTMLResponse, include_in_schema=False)
async def get_feature_video_catalog(language: str) -> str:
    if language not in SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    title = escape(t("feature_video.catalog_title", language))
    play = escape(t("welcome.video_button", language))
    catalog = feature_videos.catalog_url("", language)
    sections = []
    for section in feature_videos.SECTION_KEYS:
        label = escape(t(f"welcome.section.{section}.title", language))
        sections.append(
            f'<li><a href="{catalog}/{section}.mp4">'
            f'<img src="{catalog}/{section}.jpg" alt="" loading="lazy" width="72" height="108">'
            f'<span><strong>{label}</strong><span class="play">{play}</span></span>'
            '</a></li>'
        )
    return f"""<!doctype html>
<html lang="{language}">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body {{ margin: 0; background: #f4f6f4; color: #111; font: 1rem/1.5 system-ui, sans-serif; }}
  main {{ max-width: 58rem; margin: auto; padding: 1.25rem; }}
  h1 {{ font-size: 1.75rem; }}
  ul {{ list-style: none; padding: 0; display: grid; gap: .75rem;
        grid-template-columns: repeat(auto-fit, minmax(min(100%, 22rem), 1fr)); }}
  a {{ display: flex; align-items: center; gap: 1rem; padding: .75rem; background: white;
       color: #1b5e20; border: 1px solid #c6d8c7; border-radius: .75rem; text-decoration: none; }}
  a:hover .play, a:focus-visible .play {{ text-decoration: underline; }}
  img {{ flex: none; border-radius: .35rem; }}
  .play {{ display: block; margin-top: .25rem; }}
</style>
<main><h1>{title}</h1><ul>{"".join(sections)}</ul></main>
</html>"""


@router.get("/{language}/{filename}", include_in_schema=False)
async def get_feature_video(language: str, filename: str):
    match = _FILENAME_PATTERN.fullmatch(filename)
    if not match or not feature_videos.is_known(language, match["section"]):
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    path = feature_videos.file_path(language, match["section"], match["ext"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    return FileResponse(path, media_type=_MEDIA_TYPES[match["ext"]])

import sys
import socket
import os
import re
import json
import time
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional
from fastapi import FastAPI, BackgroundTasks, HTTPException, UploadFile, File, Form, Body
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from backend.config import (
    BASE_DIR, FRONTEND_DIR, LOGO_DIR, SERVER_HOST, SERVER_PORT, save_env_config,
    YOUTUBE_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY, OPENAI_API_KEY, GPM_API_BASE_URL,
    MUSIC_DIR, DOWNLOADS_DIR, RENDERED_DIR, DEFAULT_DOWNLOADS_DIR, DEFAULT_RENDERED_DIR
)
from backend.database import get_connection, log_event, log_campaign_event, init_db
try:
    init_db()
except Exception:
    pass
from backend.modules.gpm_client import gpm_client
from backend.modules.yt_scanner import yt_scanner
from backend.modules.yt_downloader import yt_downloader
from backend.modules.ai_video_engine import ai_video_engine
from backend.modules.tiktok_uploader import tiktok_uploader
from backend.modules.metrics_tracker import metrics_tracker
from backend.modules.notifier import notifier
from backend.modules.yt_monitor import yt_monitor
from backend.modules.tiktok_tracker import tiktok_tracker
from backend.modules.account_health import account_health
from backend.modules.gpm_profile_reader import is_gpm_reader_available, fetch_account_info_from_gpm
from backend.scheduler import scheduler
from backend.config import LOG_FILE_PATH
from backend.logger import (
    get_logger, get_recent_log_lines, get_log_file_info, clear_log_file,
    list_available_log_files, resolve_log_file
)
from backend.modules.diagnostics import run_environment_diagnostics

import ipaddress
from urllib.parse import urlparse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

logger = get_logger("api")

def check_active_license(action_name: str = "Tác vụ này"):
    """
    Bản quyền vĩnh viễn đã được mở khóa đầy đủ (Không giới hạn tính năng).
    """
    return True

app = FastAPI(title="ClipFlow & AI Video Engine", version="1.0.0")

# --- Security Hardening (OWASP / NIST SP 800-218 / ISO 27034) ---
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Bổ sung các HTTP security headers chuẩn OWASP"""
    async def dispatch(self, request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        return response

app.add_middleware(SecurityHeadersMiddleware)

# Giới hạn CORS chỉ cho phép các origin cục bộ (localhost/127.0.0.1), chặn tấn công Cross-Site từ trình duyệt
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:8088",
        "http://localhost:8088",
        "http://127.0.0.1",
        "http://localhost",
    ],
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from fastapi.exceptions import RequestValidationError

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc: RequestValidationError):
    first_error = exc.errors()[0] if exc.errors() else {}
    msg = first_error.get("msg", "Dữ liệu đầu vào không hợp lệ!")
    field = " -> ".join(str(l) for l in first_error.get("loc", []) if l != "body")
    error_text = f"Dữ liệu không hợp lệ tại [{field}]: {msg}" if field else f"Dữ liệu không hợp lệ: {msg}"
    return JSONResponse(
        status_code=400,
        content={"status": "error", "message": error_text, "detail": error_text, "errors": exc.errors()}
    )

def is_safe_external_url(url_str: str) -> bool:
    """Kiểm tra URL an toàn chống SSRF (OWASP A10 / NIST SP 800-218)"""
    try:
        if not url_str or len(url_str) > 2048:
            return False
        parsed = urlparse(url_str.strip())
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        hostname = parsed.hostname
        if not hostname:
            return False
        if hostname.lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return False
        try:
            ip = ipaddress.ip_address(hostname)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False

def is_valid_folder_name(name: str) -> bool:
    """Kiểm tra tên thư mục hợp lệ trên hệ điều hành Windows/Linux"""
    if not name or not name.strip():
        return False
    stripped = name.strip()
    if any(c in r'<>:"/\|?*' for c in stripped):
        return False
    if stripped.startswith(".") or stripped.endswith("."):
        return False
    if ".." in stripped:
        return False
    return True

def is_valid_hhmm(t_str: str) -> bool:
    """Kiểm tra định dạng thời gian HH:MM (00:00 - 23:59)"""
    if not t_str:
        return False
    return bool(re.match(r"^([01]\d|2[0-3]):[0-5]\d$", t_str.strip()))

# --- Models ---
class SearchKeywordRequest(BaseModel):
    keyword: str
    max_results: int = 50
    country: Optional[str] = "all"

class UnsaveChannelRequest(BaseModel):
    channel_id: str

class DownloadVideoRequest(BaseModel):
    url: str
    target_dir: Optional[str] = None
    is_studio: bool = True

class RenderVideoRequest(BaseModel):
    video_id: str
    part_number: int = 1
    duration: int = 65
    flip_horizontal: bool = True
    speed_factor: float = 1.025
    enable_subtitles: Optional[bool] = None
    enable_narration: Optional[bool] = True
    ai_provider: Optional[str] = None
    ai_model: Optional[str] = None
    clips_count: Optional[int] = 1
    add_part_label: Optional[bool] = True
    subtitle_style: Optional[str] = None
    subtitle_position: Optional[str] = None
    bgm_folder: Optional[str] = None
    bgm_volume: Optional[float] = None
    generate_variants: Optional[bool] = False
    aspect_ratio: Optional[str] = "9:16_blur"
    split_source_type: Optional[str] = "local"
    split_folder: Optional[str] = "data/gameplay"
    split_keywords: Optional[str] = "minecraft parkour, satisfying asmr, subway surfers"
    split_provider: Optional[str] = "all"
    warmup_only: Optional[int] = 0
    warmup_duration_mins: Optional[int] = 10
    hook_angle: Optional[str] = "auto"
    use_ai_images: Optional[bool] = False
    image_style: Optional[str] = "cinematic"
    visual_source: Optional[str] = "ai"
    ai_image_model: Optional[str] = "flux"
    ai_video_model: Optional[str] = "fal_ltx"
    stock_provider: Optional[str] = "all"
    auto_upload: Optional[int] = 1
    ken_burns_enabled: Optional[bool] = True
    endcard_enabled: Optional[bool] = True
    tts_engine: Optional[str] = "edge-tts"
    narration_language: Optional[str] = "vi"
    voice_gender: Optional[str] = "male"
    narration_style: Optional[str] = "giat_gan"

class SmartRenderVideoRequest(BaseModel):
    video_id: str
    ai_provider: Optional[str] = None
    ai_model: Optional[str] = None
    enable_subtitles: Optional[bool] = None
    enable_narration: Optional[bool] = True
    target_duration: int = 65
    flip_horizontal: bool = True
    speed_factor: float = 1.03
    add_part_label: bool = True
    generate_hook: bool = True
    clips_count: Optional[int] = 1
    subtitle_style: Optional[str] = None
    subtitle_position: Optional[str] = None
    bgm_folder: Optional[str] = None
    bgm_volume: Optional[float] = None
    generate_variants: Optional[bool] = False
    aspect_ratio: Optional[str] = "9:16_blur"
    split_source_type: Optional[str] = "local"
    split_folder: Optional[str] = "data/gameplay"
    split_keywords: Optional[str] = "minecraft parkour, satisfying asmr, subway surfers"
    split_provider: Optional[str] = "all"
    warmup_only: Optional[int] = 0
    warmup_duration_mins: Optional[int] = 10
    hook_angle: Optional[str] = "auto"
    use_ai_images: Optional[bool] = False
    image_style: Optional[str] = "cinematic"
    visual_source: Optional[str] = "ai"
    ai_image_model: Optional[str] = "flux"
    ai_video_model: Optional[str] = "fal_ltx"
    stock_provider: Optional[str] = "all"
    auto_upload: Optional[int] = 1
    ken_burns_enabled: Optional[bool] = True
    endcard_enabled: Optional[bool] = True
    tts_engine: Optional[str] = "edge-tts"
    narration_language: Optional[str] = "vi"
    voice_gender: Optional[str] = "male"
    narration_style: Optional[str] = "giat_gan"

class UploadVideoRequest(BaseModel):
    gpm_profile_id: str
    video_path: str
    title: str
    tags: str = "#viral #fyp #xuhuong"
    close_browser_on_finish: Optional[bool] = False

class UpdateProfileStatsRequest(BaseModel):
    gpm_id: str
    followers: int
    views: int
    username: Optional[str] = ""
    nickname: Optional[str] = ""
    tiktok_uid: Optional[str] = ""
    sec_uid: Optional[str] = ""

class UpdateProfileUsernameRequest(BaseModel):
    username: str
    nickname: Optional[str] = ""
    tiktok_uid: Optional[str] = ""
    sec_uid: Optional[str] = ""
    browser_type: Optional[str] = "gpm"
    platform: Optional[str] = "tiktok"
    country: Optional[str] = ""
    auto_connect_vpn: Optional[bool] = False
    group_name: Optional[str] = None
    campaign: Optional[str] = None
    total_views: Optional[int] = None

class ConnectProtonVpnRequest(BaseModel):
    country: Optional[str] = None
    keep_browser_open: Optional[bool] = True

class BatchAssignCountryRequest(BaseModel):
    gpm_ids: List[str]
    country: str

class AssignProfileProxyRequest(BaseModel):
    proxy: str
    auto_update_country: Optional[bool] = True

class BulkAssignProxyRequest(BaseModel):
    gpm_ids: List[str]
    mode: str = "round_robin"  # "round_robin" | "specific_ip" | "by_country" | "direct"
    target_value: Optional[str] = ""

class UpdateProfileCountryRequest(BaseModel):
    country: str

class UpdateProfileNotifyStatusRequest(BaseModel):
    status: str

class UpdateCreatorProgramRequest(BaseModel):
    status: str

class UpdateFlopStatusRequest(BaseModel):
    status: str

class UpdateProfileChannelRequest(BaseModel):
    channel_name: Optional[str] = None
    channel_url: Optional[str] = None
    followers_count: Optional[int] = None
    new_channel_id: Optional[str] = None

class ChannelNotifyStatusRequest(BaseModel):
    status: str

class FollowerSchedulerRequest(BaseModel):
    enabled: bool
    mode: str = "daily_times"
    times: Optional[str] = "08:00, 20:00"
    interval_hours: Optional[int] = 6
    follower_threshold_tiktok: Optional[int] = None
    follower_threshold_youtube: Optional[int] = None
    follower_threshold_facebook: Optional[int] = None
    invisible_browser_automation: Optional[bool] = True
    profile_sync_concurrent_workers: Optional[int] = 3

class ThresholdSettingsRequest(BaseModel):
    follower_threshold_tiktok: Optional[int] = 10000
    follower_threshold_youtube: Optional[int] = 1000
    follower_threshold_facebook: Optional[int] = 1000

class TestTelegramAlertRequest(BaseModel):
    platform: Optional[str] = "tiktok"
    threshold: Optional[int] = None
    profile_name: Optional[str] = None
    username: Optional[str] = None
    followers: Optional[int] = None

class SearchAudioRequest(BaseModel):
    keyword: str
    max_results: int = 50

class CreateCategoryRequest(BaseModel):
    name: str
    display_name: Optional[str] = None

class RenameCategoryRequest(BaseModel):
    old_id: str
    new_name: str
    display_name: Optional[str] = None

class AudioSettingsRequest(BaseModel):
    music_dir: Optional[str] = None
    max_size_mb: Optional[int] = 50
    default_bitrate: Optional[str] = "192k"
    max_search_results: Optional[int] = 50
    normalize_audio: Optional[bool] = True

class DownloadYtAudioRequest(BaseModel):
    url: str
    category: str = "general"

class DeleteAudioRequest(BaseModel):
    category: str
    filename: str

class UpdateChannelSettingsRequest(BaseModel):
    channel_id: str
    display_name: Optional[str] = ""
    custom_proxy: Optional[str] = ""
    download_dir: Optional[str] = ""
    render_dir: Optional[str] = ""
    is_active: Optional[int] = 1
    auto_download: Optional[int] = 1
    auto_render: Optional[int] = 1
    bgm_folder: Optional[str] = ""
    bgm_volume: Optional[float] = 0.15
    min_video_duration: Optional[int] = None
    max_video_duration: Optional[int] = None
    include_shorts: Optional[int] = None
    include_longform: Optional[int] = None
    disable_subtitle_for_shorts: Optional[int] = 0
    subtitle_enabled: Optional[int] = None
    subtitle_style: Optional[str] = "inherit"
    subtitle_position: Optional[str] = "inherit"
    max_manual_videos: Optional[int] = None
    narration_enabled: Optional[int] = 1
    narration_language: Optional[str] = "inherit"
    voice_gender: Optional[str] = "inherit"
    narration_style: Optional[str] = "inherit"
    disable_narration_for_shorts: Optional[int] = 1
    keep_original_script_for_shorts: Optional[int] = 1
    ken_burns_enabled: Optional[int] = 1
    endcard_enabled: Optional[int] = 1
    use_ai_images: Optional[int] = 0
    image_style: Optional[str] = "cinematic"
    visual_source: Optional[str] = "ai"
    ai_image_model: Optional[str] = "flux"
    ai_video_model: Optional[str] = "fal_ltx"
    stock_provider: Optional[str] = "all"
    auto_upload: Optional[int] = 1
    hook_angle: Optional[str] = "inherit"
    generate_variants: Optional[int] = -1
    tts_engine: Optional[str] = "edge-tts"
    elevenlabs_voice_id: Optional[str] = ""
    elevenlabs_model: Optional[str] = "eleven_multilingual_v2"

class ToggleChannelStatusRequest(BaseModel):
    channel_id: str
    is_active: Optional[int] = None

class ClearChannelHistoryRequest(BaseModel):
    channel_id: str
    delete_files: bool = True
    target: Optional[str] = "all"  # "all", "downloaded", "rendered"

class ScanChannelRequest(BaseModel):
    channel_id: str
    max_videos: Optional[int] = None

class RefreshChannelStatsRequest(BaseModel):
    channel_id: str

class SaveApiKeysRequest(BaseModel):
    youtube_api_keys: Optional[str] = None       # comma-separated list
    deepseek_api_key: Optional[str] = ""
    gemini_api_key: Optional[str] = ""
    gemini_base_url: Optional[str] = ""
    openai_api_key: Optional[str] = ""
    pexels_api_key: Optional[str] = ""
    pixabay_api_key: Optional[str] = ""
    pollinations_api_key: Optional[str] = ""
    fal_api_key: Optional[str] = ""
    kling_access_key: Optional[str] = ""
    kling_secret_key: Optional[str] = ""
    ai_provider: Optional[str] = "deepseek"
    deepseek_model: Optional[str] = "deepseek-chat"
    gemini_model: Optional[str] = "gemini-2.5-flash"
    openai_model: Optional[str] = "gpt-4o-mini"
    whisper_model_size: Optional[str] = "base"
    enable_dynamic_subtitles: Optional[bool] = True
    enable_anti_detect: Optional[bool] = True
    subtitle_style: Optional[str] = "karaoke_yellow"
    subtitle_position: Optional[str] = "center"
    subtitle_font_size: Optional[int] = 54
    telegram_bot_token: Optional[str] = ""
    telegram_chat_id: Optional[str] = ""
    gpm_api_base_url: Optional[str] = ""
    adspower_api_base_url: Optional[str] = ""
    dolphin_api_base_url: Optional[str] = ""
    app_language: Optional[str] = "vi"
    app_theme: Optional[str] = "dark"
    follower_threshold_tiktok: Optional[int] = None
    follower_threshold_youtube: Optional[int] = None
    follower_threshold_facebook: Optional[int] = None
    invisible_browser_automation: Optional[bool] = True
    omocaptcha_api_key: Optional[str] = None

class UIPreferencesRequest(BaseModel):
    language: Optional[str] = None
    theme: Optional[str] = None

class SystemTraySettingsRequest(BaseModel):
    autostart: Optional[bool] = None
    minimize_to_tray: Optional[bool] = None

class TelegramChannelCreateRequest(BaseModel):
    name: str
    chat_id: str
    is_active: Optional[bool] = True
    notify_10k: Optional[bool] = True
    notify_issues: Optional[bool] = True
    notify_daily_report: Optional[bool] = True
    daily_report_time: Optional[str] = "21:00"

class TelegramChannelUpdateRequest(BaseModel):
    name: str
    chat_id: str
    is_active: Optional[bool] = True
    notify_10k: Optional[bool] = True
    notify_issues: Optional[bool] = True
    notify_daily_report: Optional[bool] = True
    daily_report_time: Optional[str] = "21:00"

class TelegramSendReportRequest(BaseModel):
    report_date: Optional[str] = None
    channel_id: Optional[int] = None

class TelegramSendIssueRequest(BaseModel):
    title: str
    message: str
    solution: Optional[str] = ""
    severity: Optional[str] = "ERROR"
    details: Optional[str] = ""
    channel_id: Optional[int] = None

class TestApiKeyRequest(BaseModel):
    key: str

class TestAiKeyRequest(BaseModel):
    provider: str
    key: str
    model: Optional[str] = None

class CreateCampaignRequest(BaseModel):
    name: str
    source_mode: Optional[str] = "youtube"
    local_folder_path: Optional[str] = ""
    target_platforms: Optional[str] = "tiktok"
    youtube_profile_ids: Optional[str] = ""
    facebook_profile_ids: Optional[str] = ""
    channel_id: Optional[str] = ""
    channel_ids: Optional[List[str]] = []
    gpm_profile_id: Optional[int] = None
    gpm_profile_ids: Optional[List[int]] = []
    distribution_mode: Optional[str] = "round_robin"
    download_dir: Optional[str] = ""
    render_dir: Optional[str] = ""
    subtitle_enabled: Optional[int] = 0
    subtitle_style: Optional[str] = "karaoke_yellow"
    subtitle_position: Optional[str] = "center"
    aspect_ratio: Optional[str] = "9:16_blur"
    preset_name: Optional[str] = "TikTok Beta Chuẩn 9:16"
    video_duration: Optional[int] = 65
    speed_factor: Optional[float] = 1.03
    flip_horizontal: Optional[int] = 1
    add_part_label: Optional[int] = 1
    clips_per_video: Optional[int] = 3
    daily_limit: Optional[int] = 3
    post_schedule: Optional[str] = "11:30, 18:00, 20:30"
    post_frequency: Optional[str] = "daily"
    post_interval_days: Optional[int] = 1
    post_days_of_week: Optional[str] = "mon,tue,wed,thu,fri,sat,sun"
    random_delay_minutes: Optional[int] = 10
    min_post_interval_minutes: Optional[int] = None
    warmup_mode: Optional[int] = 0
    ai_provider: Optional[str] = "default"
    ai_model: Optional[str] = "default"
    min_video_duration: Optional[int] = None
    max_video_duration: Optional[int] = None
    include_shorts: Optional[int] = 1
    include_longform: Optional[int] = 0
    shorts_keep_original: Optional[int] = 1
    disable_subtitle_for_shorts: Optional[int] = 1
    bgm_folder: Optional[str] = ""
    bgm_volume: Optional[float] = 0.15
    is_active: Optional[int] = 1
    auto_engagement_enabled: Optional[int] = 0
    auto_pin_comment: Optional[int] = 1
    pin_comment_delay_mins: Optional[int] = 3
    auto_reply_comments: Optional[int] = 1
    reply_comments_delay_mins: Optional[int] = 20
    narration_enabled: Optional[int] = 1
    narration_language: Optional[str] = "original"
    voice_gender: Optional[str] = "male"
    narration_style: Optional[str] = "giat_gan"
    disable_narration_for_shorts: Optional[int] = 1
    keep_original_script_for_shorts: Optional[int] = 1
    ken_burns_enabled: Optional[int] = 1
    endcard_enabled: Optional[int] = 1
    use_ai_images: Optional[int] = 0
    image_style: Optional[str] = "cinematic"
    visual_source: Optional[str] = "ai"
    ai_image_model: Optional[str] = "flux"
    ai_video_model: Optional[str] = "fal_ltx"
    stock_provider: Optional[str] = "all"
    auto_upload: Optional[int] = 1
    tts_engine: Optional[str] = "edge-tts"
    elevenlabs_voice_id: Optional[str] = None
    elevenlabs_model: Optional[str] = "eleven_multilingual_v2"
    split_source_type: Optional[str] = "local"
    split_folder: Optional[str] = "data/gameplay"
    split_keywords: Optional[str] = "minecraft parkour, satisfying asmr, subway surfers"
    split_provider: Optional[str] = "all"
    warmup_only: Optional[int] = 0
    warmup_duration_mins: Optional[int] = 10
    filter_min_views_enabled: Optional[int] = 0
    filter_min_views: Optional[int] = 5000
    filter_max_age_days_enabled: Optional[int] = 0
    filter_max_age_days: Optional[int] = 5

class DownloadFilterSettingsRequest(BaseModel):
    min_video_duration: int = 300
    max_video_duration: int = 3600
    include_shorts: bool = True
    include_longform: bool = False

class CleanupSettingsRequest(BaseModel):
    retention_mode: str = "7"  # "0", "3", "7", "14", "30", "custom", "never"
    custom_days: Optional[int] = 7

class TriggerCleanupRequest(BaseModel):
    mode: Optional[str] = None
    custom_days: Optional[int] = None

# --- Dashboard API ---
def get_system_active_issues():
    """Tổng hợp toàn bộ các cảnh báo và vấn đề đang xảy ra trên toàn hệ thống để hiển thị lên UI"""
    issues = []
    profile_issue_count = 0
    critical_profile_count = 0
    try:
        conn = get_connection()
        try:
            cursor = conn.cursor()

            # 1. Tài khoản bị Banned / Restricted / Checkpoint / Chưa đăng nhập / Chết Proxy
            # Poll này chạy mỗi 8 giây. Chỉ kéo một trang mẫu; badge dùng COUNT thật.
            cursor.execute("""
                SELECT COUNT(*) FROM gpm_profiles
                WHERE status IS NOT NULL AND status NOT IN ('active', 'paused', '')
            """)
            profile_issue_count = int(cursor.fetchone()[0] or 0)
            cursor.execute("""
                SELECT COUNT(*) FROM gpm_profiles
                WHERE lower(COALESCE(status, '')) IN ('banned', 'proxy_dead')
            """)
            critical_profile_count = int(cursor.fetchone()[0] or 0)
            cursor.execute("""
                SELECT gpm_id, name, tiktok_username, status, status_reason, last_checked
                FROM gpm_profiles
                WHERE status IS NOT NULL AND status NOT IN ('active', 'paused', '')
                ORDER BY last_checked DESC
                LIMIT 24
            """)
            for row in cursor.fetchall():
                st = (row["status"] or "unknown").lower()
                title_map = {
                    "banned": "Tài khoản TikTok bị CẤM (Banned)",
                    "restricted": "Tài khoản TikTok bị HẠN CHẾ",
                    "checkpoint": "TikTok yêu cầu Captcha xác minh",
                    "unlogged": "Tài khoản chưa đăng nhập hoặc hết phiên",
                    "proxy_dead": "Proxy của Profile bị lỗi / chết"
                }
                severity = "error" if st in ("banned", "proxy_dead") else "warning"
                issues.append({
                    "id": f"gpm_{row['gpm_id']}",
                    "category": "tiktok_account",
                    "severity": severity,
                    "title": title_map.get(st, f"Vấn đề tài khoản ({st.upper()})"),
                    "target": f"Profile: {row['name']} (@{row['tiktok_username'] or 'N/A'})",
                    "message": row["status_reason"] or f"Trạng thái tài khoản hiện tại: {st.upper()}",
                    "action": "open_gpm",
                    "time": row["last_checked"] or "Vừa xong"
                })

            # 2. Lỗi tải video từ YouTube hoặc lỗi Render
            cursor.execute("""
                SELECT yt_video_id, title, original_url, status, error_message, created_at
                FROM videos
                WHERE status = 'error'
                ORDER BY id DESC LIMIT 12
            """)
            for row in cursor.fetchall():
                err_msg = row["error_message"] or "Lỗi không xác định khi tải/render video"
                issues.append({
                    "id": f"vid_{row['yt_video_id']}",
                    "category": "video_error",
                    "severity": "warning",
                    "title": "Lỗi Tải / Render Video",
                    "target": row["title"] or f"Video ID: {row['yt_video_id']}",
                    "message": err_msg,
                    "action": "retry_video",
                    "time": row["created_at"] or "Gần đây"
                })

            # 3. Lỗi đăng bài TikTok (Upload Tasks Failed)
            cursor.execute("""
                SELECT ut.id, ut.title, ut.error_message, ut.created_at, gp.name as profile_name
                FROM upload_tasks ut
                LEFT JOIN gpm_profiles gp ON ut.gpm_profile_id = gp.id
                WHERE ut.status = 'failed'
                ORDER BY ut.id DESC LIMIT 10
            """)
            for row in cursor.fetchall():
                issues.append({
                    "id": f"upload_{row['id']}",
                    "category": "upload_failure",
                    "severity": "error",
                    "title": "Tác vụ đăng TikTok thất bại",
                    "target": f"{row['title']} (GPM: {row['profile_name'] or 'N/A'})",
                    "message": row["error_message"] or "Lỗi khi upload lên TikTok",
                    "action": "retry_upload",
                    "time": row["created_at"] or "Gần đây"
                })

            # 4. Lỗi gọi AI Models (Quota, Rate Limit 429, Invalid Key 401) trong 24h
            try:
                cursor.execute("""
                    SELECT id, provider, model, task, error_message, created_at
                    FROM ai_usage_logs
                    WHERE status = 'error' AND datetime(created_at, 'localtime') >= datetime('now', '-24 hours', 'localtime')
                    ORDER BY id DESC LIMIT 8
                """)
                for row in cursor.fetchall():
                    err_m = row["error_message"] or "Lỗi gọi AI Model"
                    sev = "error" if any(k in err_m.lower() for k in ("429", "401", "quota", "key")) else "warning"
                    issues.append({
                        "id": f"ai_{row['id']}",
                        "category": "ai_limit",
                        "severity": sev,
                        "title": f"Lỗi AI {row['provider']} ({row['model']})",
                        "target": f"Nhiệm vụ: {row['task']}",
                        "message": err_m,
                        "action": "check_ai_settings",
                        "time": row["created_at"] or "Gần đây"
                    })
            except Exception:
                pass

            conn.close()
        finally:
            conn.close()
    except Exception as e:
        logger.error(f"Lỗi truy vấn active issues: {e}")


    shown_profiles = sum(1 for i in issues if i.get("category") == "tiktok_account")
    hidden_profiles = max(0, profile_issue_count - shown_profiles)
    return {
        "total_count": len(issues) + hidden_profiles,
        "has_critical": critical_profile_count > 0 or any(i["severity"] == "error" for i in issues),
        "issues": issues
    }

@app.get("/api/health")
def get_health():
    """Endpoint siêu nhẹ kiểm tra tính khả dụng của ClipFlow Backend (chống block instance check)"""
    return {
        "status": "ok",
        "app": "ClipFlow",
        "timestamp": time.time()
    }

_gpm_health_cache = {"ts": 0.0, "data": None}
_gpm_health_lock = threading.Lock()


def _cached_gpm_health():
    """Dashboard polls this every 8s. One slow GPM call must not stack on every click."""
    now = time.time()
    cached = _gpm_health_cache["data"]
    if cached is not None and (now - _gpm_health_cache["ts"]) < 20:
        return cached
    if not _gpm_health_lock.acquire(blocking=False):
        return cached or {"running": False, "profile_count": 0, "message": "Đang kiểm tra GPM..."}
    try:
        data = gpm_client.check_health()
        _gpm_health_cache["ts"] = time.time()
        _gpm_health_cache["data"] = data
        return data
    finally:
        _gpm_health_lock.release()


@app.get("/api/dashboard/stats")
def get_dashboard_stats():
    conn = get_connection()
    try:
        cursor = conn.cursor()
    
        cursor.execute("SELECT COUNT(*) FROM channels")
        total_channels = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM videos")
        total_videos = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM gpm_profiles")
        total_profiles = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM gpm_profiles WHERE eligible_10k = 1")
        eligible_10k = cursor.fetchone()[0]

        cursor.execute("SELECT * FROM system_logs ORDER BY id DESC LIMIT 20")
        logs = [dict(r) for r in cursor.fetchall()]
        for l in logs:
            ca = l.get("created_at") or ""
            if ca.startswith("2026-11-30 01:"):
                try:
                    from datetime import datetime, timedelta
                    dt = datetime.strptime(ca[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=7)
                    l["created_at"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass

        conn.close()
    finally:
        conn.close()

    gpm_status = _cached_gpm_health()
    active_issues = get_system_active_issues()

    return {
        "total_channels": total_channels,
        "total_videos": total_videos,
        "total_profiles": total_profiles,
        "eligible_10k_count": eligible_10k,
        "gpm_health": gpm_status,
        "computer_name": socket.gethostname(),
        "recent_logs": logs,
        "active_issues_count": active_issues["total_count"],
        "has_critical_issues": active_issues["has_critical"],
        "active_issues": active_issues["issues"][:6]
    }

# --- GPMLogin API ---
@app.get("/api/gpm/health")
def check_gpm_health():
    return gpm_client.check_health()

@app.post("/api/gpm/sync")
def sync_gpm_profiles():
    """Đồng bộ toàn bộ danh sách profile từ trình duyệt Antidetect đã chọn (GPM, AdsPower, Dolphin, GenLogin) vào database"""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from backend.modules.browser_adapters import browser_manager

    try:
        active_browser = browser_manager.get_active_browser()
        profiles = browser_manager.get_selected_profiles()
        is_live_from_app = bool(profiles)

        conn = get_connection()
        cursor = conn.cursor()
        removed_logs = []

        try:
            if not profiles:
                # Fallback: chỉ đọc profile CỦA ĐÚNG trình duyệt đang chọn, tránh ghi đè nhầm browser_type
                fallback_type = active_browser if active_browser not in ('auto', '') else 'gpm'
                cursor.execute("SELECT gpm_id, name, raw_proxy, browser_type FROM gpm_profiles WHERE browser_type = ?", (fallback_type,))
                db_profiles = cursor.fetchall()
                if db_profiles:
                    profiles = [{"id": p["gpm_id"], "name": p["name"], "raw_proxy": p["raw_proxy"], "browser_type": p["browser_type"]} for p in db_profiles]
                else:
                    return {"status": "warning", "message": f"Không tìm thấy profile nào từ trình duyệt {active_browser.upper()} (hoặc ứng dụng chưa bật)", "synced": 0}

            # Không giới hạn số lượng tài khoản (Hỗ trợ 1.000+ profile) - dùng executemany tối ưu tốc độ
            active_gpm_ids = set()
            live_proxy_map = {}
            upsert_rows = []
            for p in profiles:
                pid = p["id"]
                active_gpm_ids.add(pid)
                live_proxy_map[pid] = (p.get("raw_proxy") or "").strip()
                b_type = p.get("browser_type") or (active_browser if active_browser != "auto" else "gpm")
                g_id = str(p.get("group_id") or p.get("groupId") or "").strip()
                g_name = str(p.get("group_name") or p.get("groupName") or p.get("group") or "").strip()
                upsert_rows.append((pid, p.get("name") or pid, p.get("raw_proxy", ""), b_type, g_id, g_name))

            cursor.executemany('''
            INSERT INTO gpm_profiles (gpm_id, name, raw_proxy, browser_type, group_id, group_name)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(gpm_id) DO UPDATE SET
                name = excluded.name,
                raw_proxy = CASE
                    WHEN COALESCE(gpm_profiles.raw_proxy, '') != '' OR COALESCE(NULLIF(gpm_profiles.country, 'NONE'), '') != ''
                    THEN gpm_profiles.raw_proxy
                    ELSE excluded.raw_proxy
                END,
                browser_type = COALESCE(NULLIF(excluded.browser_type, ''), gpm_profiles.browser_type, 'gpm'),
                group_id = COALESCE(NULLIF(excluded.group_id, ''), gpm_profiles.group_id, ''),
                group_name = COALESCE(NULLIF(excluded.group_name, ''), gpm_profiles.group_name, '')
            ''', upsert_rows)
            synced = len(upsert_rows)

            removed_count = 0
            if is_live_from_app and active_gpm_ids:
                if active_browser == "auto":
                    cursor.execute("SELECT gpm_id, name, browser_type FROM gpm_profiles")
                else:
                    cursor.execute("SELECT gpm_id, name, browser_type FROM gpm_profiles WHERE browser_type = ? OR browser_type IS NULL OR browser_type = ''", (active_browser,))

                to_remove = [db_p for db_p in cursor.fetchall() if db_p["gpm_id"] not in active_gpm_ids]
                for db_p in to_remove:
                    cursor.execute("DELETE FROM gpm_profiles WHERE gpm_id = ?", (db_p["gpm_id"],))
                    cursor.execute("DELETE FROM profile_channels WHERE gpm_id = ?", (db_p["gpm_id"],))
                    removed_count += 1
                    removed_logs.append(f"Tự động gỡ bỏ profile '{db_p['name']}' ({db_p['gpm_id']}) do đã bị xóa trên {active_browser.upper()}.")

            conn.commit()
        finally:
            conn.close()

        for rm_msg in removed_logs:
            try:
                log_event("INFO", rm_msg)
            except Exception:
                pass

        # Tự động đồng bộ Proxy đã lưu trong ClipFlow sang ứng dụng GPMLogin (chỉ gọi API cho profile bị lệch proxy)
        try:
            from backend.modules.proxy_pool import proxy_pool_manager
            from backend.modules.gpm_client import to_gpm_proxy_format
            conn_proxy = get_connection()
            try:
                cur_proxy = conn_proxy.cursor()
                cur_proxy.execute("SELECT gpm_id, country, raw_proxy FROM gpm_profiles WHERE country != '' AND country != 'NONE'")
                proxy_profiles = cur_proxy.fetchall()
                conn_proxy.close()
            finally:
                conn_proxy.close()

            proxy_sync_tasks = []
            for pp in proxy_profiles:
                gid = pp["gpm_id"]
                cntry = (pp["country"] or "").upper()
                desired_proxy = pp["raw_proxy"]
                if not desired_proxy:
                    item = proxy_pool_manager.get_proxy_for_country(cntry)
                    desired_proxy = item.raw_proxy_url if item else ""
                if desired_proxy:
                    desired_gpm = to_gpm_proxy_format(desired_proxy)
                    if live_proxy_map.get(gid, "") != desired_gpm:
                        proxy_sync_tasks.append((gid, desired_proxy))

            if proxy_sync_tasks:
                with ThreadPoolExecutor(max_workers=min(10, len(proxy_sync_tasks))) as p_ex:
                    list(p_ex.map(lambda item: gpm_client.update_profile_proxy(item[0], item[1]), proxy_sync_tasks))
        except Exception as sync_p_err:
            log_event("WARNING", f"Lỗi đồng bộ proxy tự động sang GPMLogin: {sync_p_err}")

        # Tự động cập nhật TikTok Handle (Username) & Profile Name (Nickname) từ local cookies (ZeroRAM cho GPM / CDP cho GenLogin)
        tt_synced = 0
        if active_gpm_ids and (
            (is_gpm_reader_available() and active_browser in ['gpm', 'auto']) or
            active_browser == 'genlogin'
        ):
            try:
                db_write_lock = threading.Lock()

                def sync_single_cookie(pid):
                    try:
                        res = fetch_account_info_from_gpm(pid)

                        if res.get("found") and res.get("is_logged_in"):
                            plat = res.get("platform", "tiktok")
                            with db_write_lock:
                                if plat == "tiktok":
                                    metrics_tracker.update_profile_stats(
                                        gpm_id=pid,
                                        followers=res.get("followers", 0),
                                        total_views=res.get("views_30d") if res.get("views_30d") is not None else res.get("views_7d", 0),
                                        username=res.get("username") or "",
                                        nickname=res.get("nickname") or "",
                                        tiktok_uid=res.get("tiktok_uid") or res.get("user_id") or "",
                                        sec_uid=res.get("sec_uid") or ""
                                    )
                                else:
                                    conn_p = get_connection()
                                    try:
                                        cur_p = conn_p.cursor()
                                        cur_p.execute("""
                                            UPDATE gpm_profiles SET
                                                platform = ?,
                                                channel_handle = COALESCE(NULLIF(?, ''), channel_handle),
                                                fb_page_id = COALESCE(NULLIF(?, ''), fb_page_id),
                                                tiktok_username = COALESCE(NULLIF(?, ''), tiktok_username),
                                                tiktok_nickname = COALESCE(NULLIF(?, ''), tiktok_nickname),
                                                tiktok_uid = COALESCE(NULLIF(?, ''), tiktok_uid),
                                                status = 'active',
                                                status_reason = ?
                                            WHERE gpm_id = ?
                                        """, (
                                            plat,
                                            res.get("channel_handle") or (res.get("username") if plat == 'youtube' else ''),
                                            res.get("fb_page_id") or (res.get("username") if plat == 'facebook' else ''),
                                            res.get("username") or "",
                                            res.get("nickname") or "",
                                            res.get("user_id") or "",
                                            res.get("message") or "Đã kết nối phiên đăng nhập",
                                            pid
                                        ))
                                        conn_p.commit()
                                        conn_p.close()
                                    finally:
                                        conn_p.close()
                                    try:
                                        from backend.modules.gpm_profile_reader import sync_profile_channels
                                        sync_profile_channels(pid)
                                    except Exception:
                                        pass
                                account_health.update_health_status(pid, "active", "")
                            return True
                        elif res.get("source") == "no_session" or (res.get("found") and not res.get("is_logged_in")):
                            with db_write_lock:
                                account_health.update_health_status(pid, "unlogged", res.get("message") or "Phiên đăng nhập đã hết hạn hoặc chưa đăng nhập")
                    except Exception:
                        pass
                    return False

                # Đọc cookie song song tối đa 16 luồng, ghi SQLite tuần tự qua lock tránh database is locked
                max_workers = min(16, max(4, len(active_gpm_ids) // 15))
                with ThreadPoolExecutor(max_workers=max_workers) as ex:
                    results = list(ex.map(sync_single_cookie, list(active_gpm_ids)))
                    tt_synced = sum(1 for r in results if r)
            except Exception as tt_err:
                log_event("WARNING", f"Lỗi đồng bộ chi tiết TikTok từ cookie: {tt_err}")

        browser_title = active_browser.upper() if active_browser != "auto" else "Trình Duyệt"
        msg = f"Đã đồng bộ {synced} profile từ {browser_title}"
        if tt_synced > 0:
            msg += f" (đã cập nhật thông tin TikTok của {tt_synced} profile)"
        if removed_count > 0:
            msg += f" (đã gỡ bỏ {removed_count} profile không còn tồn tại)"
        try:
            log_event("INFO", msg)
        except Exception:
            pass
        try:
            from backend.modules.gpm_profile_reader import propagate_linked_profile_channels
            propagate_linked_profile_channels()
        except Exception:
            pass
        return {
            "status": "success",
            "synced": synced,
            "tiktok_synced": tt_synced,
            "removed": removed_count,
            "limit_reached": False,
            "max_allowed_profiles": 999999,
            "message": msg
        }
    except Exception as e:
        logger.exception(f"Lỗi sync_gpm_profiles: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "detail": f"Lỗi đồng bộ profiles: {str(e)}"})

def _normalize_profile_flop_fields(profile: Dict[str, Any]) -> None:
    """Chuẩn hóa đồng nhất các trường flop / view từ bảng gpm_profiles cho cả list và detail."""
    profile["flop_status"] = (profile.get("flop_status") or "new").strip().lower()
    profile["is_breakout"] = bool(profile.get("is_breakout") or 0)
    profile["flop_recovering"] = bool(profile.get("flop_recovering") or 0)
    profile["flop_since"] = profile.get("flop_since") or ""
    profile["flop_median_views"] = float(profile.get("flop_median_views") or 0.0)
    profile["median_views"] = profile["flop_median_views"]
    raw_win = profile.get("flop_window_views")
    if isinstance(raw_win, list):
        profile["flop_window_views"] = raw_win
    else:
        try:
            parsed = json.loads(raw_win or "[]")
            profile["flop_window_views"] = parsed if isinstance(parsed, list) else []
        except Exception:
            profile["flop_window_views"] = []


@app.get("/api/gpm/profiles")
def list_gpm_profiles():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM gpm_profiles ORDER BY followers_count DESC, id DESC")
        rows = [dict(r) for r in cursor.fetchall()]
        # Không giới hạn số lượng tài khoản hiển thị (Hỗ trợ 1.000+ profiles)
    
        try:
            cursor.execute("SELECT * FROM profile_channels ORDER BY is_default DESC, id ASC")
            ch_rows = [dict(r) for r in cursor.fetchall()]
            ch_by_gpm = {}
            for ch in ch_rows:
                ch_by_gpm.setdefault(ch["gpm_id"], []).append(ch)
            for r in rows:
                r["channels"] = ch_by_gpm.get(r["gpm_id"], [])
        except Exception:
            for r in rows:
                r["channels"] = []

        # Thống kê video: ưu tiên profile_videos, fallback upload_tasks
        try:
            cursor.execute("""
                SELECT gpm_profile_id,
                       COUNT(*) as total_posts,
                       COALESCE(SUM(views_count), 0) as sum_views,
                       COALESCE(AVG(views_count), 0) as avg_views,
                       COALESCE(MAX(views_count), 0) as max_views
                FROM profile_videos
                WHERE video_status = 'published'
                GROUP BY gpm_profile_id
            """)
            pv_stats = {r["gpm_profile_id"]: dict(r) for r in cursor.fetchall()}
        except Exception:
            pv_stats = {}

        try:
            cursor.execute("""
                SELECT gpm_profile_id,
                       COUNT(*) as total_posts,
                       COALESCE(SUM(views_count), 0) as sum_views,
                       COALESCE(AVG(views_count), 0) as avg_views,
                       COALESCE(MAX(views_count), 0) as max_views
                FROM upload_tasks
                WHERE status = 'completed' AND gpm_profile_id IS NOT NULL
                GROUP BY gpm_profile_id
            """)
            ut_stats = {r["gpm_profile_id"]: dict(r) for r in cursor.fetchall()}
        except Exception:
            ut_stats = {}

        # Ánh xạ Campaign vào từng profile
        camp_by_profile_id = {}
        try:
            cursor.execute("SELECT id, name, gpm_profile_id, gpm_profile_ids, is_active FROM campaigns ORDER BY id DESC")
            for c in cursor.fetchall():
                c_dict = dict(c)
                c_name = c_dict.get("name") or f"Chiến dịch #{c_dict.get('id')}"
                c_id = c_dict.get("id")
                p_ids = set()
                if c_dict.get("gpm_profile_id"):
                    p_ids.add(str(c_dict["gpm_profile_id"]))
                if c_dict.get("gpm_profile_ids"):
                    try:
                        loaded = json.loads(c_dict["gpm_profile_ids"])
                        if isinstance(loaded, list):
                            for x in loaded:
                                p_ids.add(str(x))
                    except Exception:
                        pass
                for pid_key in p_ids:
                    camp_by_profile_id.setdefault(pid_key, []).append({
                        "id": c_id,
                        "name": c_name,
                        "is_active": c_dict.get("is_active", 1)
                    })
        except Exception:
            pass
        finally:
            conn.close()

        # Nhóm: Phục hồi và ánh xạ tên nhóm từ GPM API nếu group_name chưa có hoặc là UUID
        group_map = {}
        try:
            from backend.modules.gpm_client import gpm_client
            group_map = gpm_client.list_groups()
        except Exception:
            pass

        group_name_updates = []
        for r in rows:
            pid = r.get("id")
            p_stat = pv_stats.get(pid) or ut_stats.get(pid, {})
            r["total_posts"] = max(int(r.get("video_count") or 0), int(p_stat.get("total_posts") or 0))
            r["total_videos"] = r["total_posts"]
            r["tiktok_video_count"] = r["total_posts"]
            r["avg_views"] = round(p_stat.get("avg_views", 0.0), 1)
            r["max_views"] = p_stat.get("max_views", 0)

            # Đọc trực tiếp từ DB (Write path đã tính toán chuẩn xác và lưu lại)
            _normalize_profile_flop_fields(r)

            # Campaign info
            matched_camps = camp_by_profile_id.get(str(pid), []) + camp_by_profile_id.get(str(r.get("gpm_id", "")), [])
            seen_cid = set()
            camps = []
            for c in matched_camps:
                if c["id"] not in seen_cid:
                    seen_cid.add(c["id"])
                    camps.append(c)
            r["campaigns"] = camps
            r["campaign_names"] = [c["name"] for c in camps]
            manual_camp = (r.get("campaign") or "").strip()
            if manual_camp and manual_camp not in r["campaign_names"]:
                r["campaign_names"].append(manual_camp)
            r["campaign_name"] = ", ".join(r["campaign_names"]) if r["campaign_names"] else manual_camp

            # Group Name & Total Views normalized (Ưu tiên hiển thị Group Name chuẩn, không hiển thị raw UUID)
            raw_gid = (r.get("group_id") or "").strip()
            raw_gname = (r.get("group_name") or "").strip()
            is_uuid_name = bool(re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", raw_gname, re.I))
        
            final_gname = ""
            if raw_gname and not is_uuid_name:
                final_gname = raw_gname
            elif raw_gid and raw_gid in group_map:
                final_gname = group_map[raw_gid]
            elif raw_gname and raw_gname in group_map:
                final_gname = group_map[raw_gname]
            elif raw_gid:
                final_gname = "Default group"

            r["group_name"] = final_gname
            r["total_views"] = int(r.get("total_views") or 0)
            r["views_30d"] = r["total_views"]

            if final_gname and (not raw_gname or is_uuid_name):
                group_name_updates.append((final_gname, r.get("gpm_id")))

        if group_name_updates:
            w_conn = None
            try:
                w_conn = get_connection()
                w_cur = w_conn.cursor()
                w_cur.executemany("UPDATE gpm_profiles SET group_name = ? WHERE gpm_id = ?", group_name_updates)
                w_conn.commit()
            except Exception:
                pass
            finally:
                if w_conn is not None:
                    try:
                        w_conn.close()
                    except Exception:
                        pass
    finally:
        conn.close()

    return rows

@app.get("/api/gpm/profiles/{gpm_id}")
def get_gpm_profile_detail(gpm_id: str):
    """Lấy thông tin chi tiết đầy đủ của một profile GPMLogin (bao gồm thống kê, video, chiến dịch)"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM gpm_profiles WHERE gpm_id = ? OR id = ?", (gpm_id, gpm_id))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")

        profile = dict(row)
        pid = profile["id"]

        # Channels
        try:
            cursor.execute("SELECT * FROM profile_channels WHERE gpm_id = ? ORDER BY is_default DESC, id ASC", (profile["gpm_id"],))
            profile["channels"] = [dict(c) for c in cursor.fetchall()]
        except Exception:
            profile["channels"] = []

        # Campaigns
        profile_camps = []
        try:
            cursor.execute("SELECT id, name, gpm_profile_id, gpm_profile_ids, is_active FROM campaigns ORDER BY id DESC")
            for c in cursor.fetchall():
                c_dict = dict(c)
                c_name = c_dict.get("name") or f"Chiến dịch #{c_dict.get('id')}"
                p_ids = set()
                if c_dict.get("gpm_profile_id"):
                    p_ids.add(str(c_dict["gpm_profile_id"]))
                if c_dict.get("gpm_profile_ids"):
                    try:
                        loaded = json.loads(c_dict["gpm_profile_ids"])
                        if isinstance(loaded, list):
                            for x in loaded:
                                p_ids.add(str(x))
                    except Exception:
                        pass
                if str(pid) in p_ids or str(profile["gpm_id"]) in p_ids:
                    profile_camps.append({
                        "id": c_dict["id"],
                        "name": c_name,
                        "is_active": c_dict.get("is_active", 1)
                    })
        except Exception:
            pass

        profile["campaigns"] = profile_camps
        profile["campaign_names"] = [c["name"] for c in profile_camps]
        manual_camp = (profile.get("campaign") or "").strip()
        if manual_camp and manual_camp not in profile["campaign_names"]:
            profile["campaign_names"].append(manual_camp)
        profile["campaign_name"] = ", ".join(profile["campaign_names"]) if profile["campaign_names"] else manual_camp
        profile["group_name"] = (profile.get("group_name") or profile.get("group_id") or "").strip()
        profile["total_views"] = int(profile.get("total_views") or 0)
        profile["views_30d"] = profile["total_views"]
        _normalize_profile_flop_fields(profile)
        profile["has_cookie"] = bool(profile.get("sec_uid"))

        # Đếm số video đã đăng thành công qua App (upload_tasks completed)
        try:
            cursor.execute("""
                SELECT COUNT(*) as total_posts,
                       COALESCE(AVG(views_count), 0) as avg_views,
                       COALESCE(MAX(views_count), 0) as max_views
                FROM upload_tasks
                WHERE gpm_profile_id = ? AND status = 'completed'
            """, (pid,))
            row_ut = cursor.fetchone()
            ut_posts = int(row_ut["total_posts"] or 0) if row_ut else 0
            ut_avg_views = round(row_ut["avg_views"] or 0.0, 1) if row_ut else 0.0
            ut_max_views = int(row_ut["max_views"] or 0) if row_ut else 0
            profile["app_uploaded_count"] = ut_posts
        except Exception:
            ut_posts, ut_avg_views, ut_max_views = 0, 0.0, 0
            profile["app_uploaded_count"] = 0

        # Thống kê video thực tế trên kênh TikTok (profile_videos, fallback sang upload_tasks như list_gpm_profiles)
        try:
            cursor.execute("""
                SELECT COUNT(*) as total_posts,
                       COALESCE(AVG(views_count), 0) as avg_views,
                       COALESCE(MAX(views_count), 0) as max_views
                FROM profile_videos
                WHERE gpm_profile_id = ? AND video_status = 'published'
            """, (pid,))
            pv_s = cursor.fetchone()
            total_posts = int(pv_s["total_posts"] or 0) if pv_s else 0
            avg_views = round(pv_s["avg_views"] or 0.0, 1) if pv_s else 0.0
            max_views = int(pv_s["max_views"] or 0) if pv_s else 0

            if total_posts == 0 and ut_posts > 0:
                total_posts, avg_views, max_views = ut_posts, ut_avg_views, ut_max_views

            total_posts = max(int(profile.get("video_count") or 0), total_posts)
            profile["tiktok_video_count"] = total_posts
            profile["total_videos"] = total_posts
            profile["total_posts"] = total_posts
            profile["avg_views"] = avg_views
            profile["max_views"] = max_views
        except Exception:
            fallback_posts = max(int(profile.get("video_count") or 0), ut_posts)
            profile["tiktok_video_count"] = fallback_posts
            profile["total_videos"] = fallback_posts
            profile["total_posts"] = fallback_posts
            profile["avg_views"] = ut_avg_views
            profile["max_views"] = ut_max_views

        # Recent published videos
        try:
            cursor.execute("""
                SELECT id, video_id_str, title, views_count, likes_count, video_status, posted_at, scraped_at
                FROM profile_videos
                WHERE gpm_profile_id = ?
                ORDER BY id DESC LIMIT 10
            """, (pid,))
            profile["recent_videos"] = [dict(v) for v in cursor.fetchall()]
            profile["profile_videos"] = profile["recent_videos"]
        except Exception:
            profile["recent_videos"] = []
            profile["profile_videos"] = []

        # Recent upload tasks
        try:
            cursor.execute("""
                SELECT id, title, post_url, status, scheduled_time, uploaded_at, error_message
                FROM upload_tasks
                WHERE gpm_profile_id = ?
                ORDER BY id DESC LIMIT 10
            """, (pid,))
            profile["recent_tasks"] = [dict(t) for t in cursor.fetchall()]
        except Exception:
            profile["recent_tasks"] = []

        # Group Name normalized
        raw_gid = (profile.get("group_id") or "").strip()
        raw_gname = (profile.get("group_name") or "").strip()
        is_uuid_name = bool(re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", raw_gname, re.I))
        if is_uuid_name or not raw_gname:
            try:
                from backend.modules.gpm_client import gpm_client
                g_map = gpm_client.list_groups()
                profile["group_name"] = g_map.get(raw_gid) or g_map.get(raw_gname) or ("Default group" if raw_gid else "")
            except Exception:
                profile["group_name"] = "Default group" if raw_gid else ""

        conn.close()
    finally:
        conn.close()
    return profile

@app.delete("/api/gpm/profiles/{gpm_id}")
def delete_gpm_profile(gpm_id: str):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")

        p_name = row["name"]
        cursor.execute("DELETE FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        cursor.execute("DELETE FROM profile_channels WHERE gpm_id = ?", (gpm_id,))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    log_event("INFO", f"Đã xóa profile '{p_name}' ({gpm_id}) khỏi hệ thống quản lý Farm")
    return {"status": "success", "message": f"Đã xóa profile '{p_name}' thành công"}


@app.get("/api/gpm/profiles/{gpm_id}/channels")
def list_profile_channels(gpm_id: str):
    """Liệt kê tất cả kênh YouTube / trang Facebook của một profile GPM"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM profile_channels WHERE gpm_id = ? ORDER BY is_default DESC, id ASC", (gpm_id,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
    finally:
        conn.close()
    return rows

@app.post("/api/gpm/profiles/{gpm_id}/channels/sync")
def sync_profile_channels_api(gpm_id: str):
    """Quét và đồng bộ tất cả kênh/trang con cho một profile GPM"""
    try:
        from backend.modules.gpm_profile_reader import sync_profile_channels
        result = sync_profile_channels(gpm_id)
        return {"status": "success", **result}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/api/gpm/profiles/{gpm_id}/channels/{channel_id}/set-default")
def set_default_channel(gpm_id: str, channel_id: str):
    """Đặt một kênh/trang làm mặc định cho profile"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        # Reset all defaults for this profile
        cursor.execute("UPDATE profile_channels SET is_default = 0 WHERE gpm_id = ?", (gpm_id,))
        # Set the selected one as default
        cursor.execute("UPDATE profile_channels SET is_default = 1 WHERE gpm_id = ? AND channel_id = ?", (gpm_id, channel_id))
    
        # Đồng bộ thông tin kênh được chọn làm mặc định lên gpm_profiles
        cursor.execute("SELECT * FROM profile_channels WHERE gpm_id = ? AND channel_id = ?", (gpm_id, channel_id))
        ch = cursor.fetchone()
        if ch:
            cursor.execute("SELECT platform FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
            p_row = cursor.fetchone()
            plat = (p_row["platform"] if p_row and p_row["platform"] else "").lower()
            f_count = ch["followers_count"] or 0
            from backend.database import get_follower_thresholds
            thresholds = get_follower_thresholds()
            target_th = thresholds.get(plat, 1000)
            is_10k = 1 if f_count >= target_th else 0
            if plat == "youtube":
                clean_handle = ch["channel_url"] or ch["channel_name"] or ch["channel_id"]
                if not clean_handle.startswith("@") and not clean_handle.startswith("UC"):
                    clean_handle = "@" + clean_handle
                cursor.execute("""
                    UPDATE gpm_profiles 
                    SET channel_handle = ?, tiktok_username = ?, tiktok_nickname = ?, followers_count = ?, eligible_10k = ?
                    WHERE gpm_id = ?
                """, (clean_handle, clean_handle, ch["channel_name"], f_count, is_10k, gpm_id))
            elif plat == "facebook":
                cursor.execute("""
                    UPDATE gpm_profiles 
                    SET fb_page_id = ?, tiktok_username = ?, tiktok_nickname = ?, followers_count = ?, eligible_10k = ?
                    WHERE gpm_id = ?
                """, (ch["channel_id"], ch["channel_id"], ch["channel_name"], f_count, is_10k, gpm_id))
            else:
                cursor.execute("""
                    UPDATE gpm_profiles 
                    SET tiktok_username = ?, tiktok_nickname = ?, followers_count = ?, eligible_10k = ?
                    WHERE gpm_id = ?
                """, (ch["channel_id"], ch["channel_name"], f_count, is_10k, gpm_id))

        conn.commit()
        conn.close()
    finally:
        conn.close()
    return {"status": "success", "message": f"Đã đặt kênh {channel_id} làm mặc định"}

@app.delete("/api/gpm/profiles/{gpm_id}/channels/{channel_id}")
def delete_profile_channel(gpm_id: str, channel_id: str):
    """Xóa một kênh/trang khỏi danh sách profile"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM profile_channels WHERE gpm_id = ? AND channel_id = ?", (gpm_id, channel_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    return {"status": "success", "message": f"Đã xóa kênh {channel_id}"}


@app.put("/api/gpm/profiles/{gpm_id}/channels/{channel_id}")
def update_profile_channel_endpoint(gpm_id: str, channel_id: str, req: UpdateProfileChannelRequest):
    """Cập nhật thông tin kênh / trang con (tên, handle/url, số lượng followers/subs)"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM profile_channels WHERE gpm_id = ? AND channel_id = ?", (gpm_id, channel_id))
        ch = cursor.fetchone()
        if not ch:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy kênh hoặc trang con")

        name = req.channel_name if req.channel_name is not None else ch["channel_name"]
        url = req.channel_url if req.channel_url is not None else ch["channel_url"]
        f_count = req.followers_count if req.followers_count is not None else (ch["followers_count"] or 0)
        target_id = req.new_channel_id.strip() if req.new_channel_id and req.new_channel_id.strip() else channel_id

        # 1. Cập nhật kênh tại profile hiện tại
        cursor.execute("""
            UPDATE profile_channels 
            SET channel_id = ?, channel_name = ?, channel_url = ?, followers_count = ?
            WHERE gpm_id = ? AND channel_id = ?
        """, (target_id, name, url, f_count, gpm_id, channel_id))

        # 2. Tự động đồng bộ tên / handle / số sub sang tất cả các profile liên kết cùng sở hữu kênh/trang này (GPMLogin & GenLogin)
        cursor.execute("""
            UPDATE profile_channels 
            SET channel_name = ?, channel_url = ?, followers_count = ?
            WHERE channel_id = ?
        """, (name, url, f_count, target_id))

        # 3. Đồng bộ lên gpm_profiles cho tất cả profile liên kết mà kênh này đang là mặc định
        cursor.execute("SELECT gpm_id, is_default FROM profile_channels WHERE channel_id = ?", (target_id,))
        linked_ch_rows = cursor.fetchall()
    
        from backend.database import get_follower_thresholds
        thresholds = get_follower_thresholds()

        for l_row in linked_ch_rows:
            if l_row["is_default"]:
                l_gid = l_row["gpm_id"]
                cursor.execute("SELECT platform FROM gpm_profiles WHERE gpm_id = ?", (l_gid,))
                p_row = cursor.fetchone()
                plat = (p_row["platform"] if p_row and p_row["platform"] else "tiktok").lower()
                target_th = thresholds.get(plat, 1000)
                is_10k = 1 if f_count >= target_th else 0

                if plat == "youtube":
                    clean_handle = url or target_id
                    if not clean_handle.startswith("@") and not clean_handle.startswith("UC"):
                        clean_handle = "@" + clean_handle
                    cursor.execute("""
                        UPDATE gpm_profiles 
                        SET channel_handle = ?, tiktok_username = ?, tiktok_nickname = ?, followers_count = ?, eligible_10k = ?
                        WHERE gpm_id = ?
                    """, (clean_handle, clean_handle, name, f_count, is_10k, l_gid))
                elif plat == "facebook":
                    cursor.execute("""
                        UPDATE gpm_profiles 
                        SET fb_page_id = ?, tiktok_username = ?, tiktok_nickname = ?, followers_count = ?, eligible_10k = ?
                        WHERE gpm_id = ?
                    """, (target_id, target_id, name, f_count, is_10k, l_gid))
                else:
                    cursor.execute("""
                        UPDATE gpm_profiles 
                        SET tiktok_username = ?, tiktok_nickname = ?, followers_count = ?, eligible_10k = ?
                        WHERE gpm_id = ?
                    """, (target_id, name, f_count, is_10k, l_gid))

        conn.commit()
        conn.close()
    finally:
        conn.close()
    return {"status": "success", "message": f"Đã cập nhật kênh {target_id}"}


@app.put("/api/gpm/profiles/{gpm_id}/channels/{channel_id}/notify-status")
@app.post("/api/gpm/profiles/{gpm_id}/channels/{channel_id}/notify-status")
def update_channel_notify_status_endpoint(gpm_id: str, channel_id: str, req: ChannelNotifyStatusRequest):
    """Cập nhật trạng thái thông báo theo dõi cho kênh/trang con"""
    valid_statuses = {"tracking", "sent", "muted"}
    status = (req.status or "").strip().lower()
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail="Trạng thái không hợp lệ (phải là tracking, sent, hoặc muted)")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, channel_name FROM profile_channels WHERE gpm_id = ? AND channel_id = ?", (gpm_id, channel_id))
        ch = cursor.fetchone()
        if not ch:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy kênh hoặc trang con")

        cursor.execute("UPDATE profile_channels SET notify_status = ? WHERE gpm_id = ? AND channel_id = ?", (status, gpm_id, channel_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    status_labels = {
        "tracking": "Đang theo dõi",
        "sent": "Đã gửi 10K",
        "muted": "Đã tắt thông báo"
    }
    return {
        "status": "success",
        "notify_status": status,
        "label": status_labels.get(status, status),
        "message": f"Đã cập nhật trạng thái theo dõi kênh thành: {status_labels.get(status, status)}"
    }


@app.get("/api/gpm/profiles/{gpm_id}/stage")
def get_gpm_profile_growth_stage(gpm_id: str):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")
    from backend.modules.account_warmup import account_warmup
    return account_warmup.get_profile_growth_stage(row["id"])

@app.post("/api/gpm/profiles/{gpm_id}/warmup")
def trigger_gpm_profile_warmup(gpm_id: str, bg_tasks: BackgroundTasks, minutes: float = 15.0):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")

    def _async_warmup():
        from backend.modules.account_warmup import account_warmup
        from backend.modules.gpm_client import gpm_client
        from backend.modules.tiktok_tracker import set_profile_busy
        from playwright.sync_api import sync_playwright
        set_profile_busy(gpm_id, True)
        try:
            gpm_client.ensure_gpm_running()
            remote_addr = gpm_client.start_profile(gpm_id)
            if not remote_addr:
                log_event("ERROR", f"Không thể khởi động profile {gpm_id} để warm-up")
                return
            from backend.modules.browser_adapters import connect_over_cdp_resilient
            with sync_playwright() as p:
                browser = connect_over_cdp_resilient(
                    p,
                    remote_addr,
                    profile_id=gpm_id,
                    timeout_ms=25000,
                    max_attempts=3,
                )
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                try:
                    _cdp = ctx.new_cdp_session(ctx.pages[0] if ctx.pages else ctx.new_page())
                    _win = _cdp.send("Browser.getWindowForTarget")
                    if _win and "windowId" in _win:
                        _cdp.send("Browser.setWindowBounds", {
                            "windowId": _win["windowId"],
                            "bounds": {"left": -3200, "top": -3200, "width": 1280, "height": 800, "windowState": "normal"}
                        })
                except Exception:
                    pass
                page = ctx.new_page()
                account_warmup.run_feed_warmup(page, duration_minutes=minutes, gpm_profile_id=gpm_id)
        except Exception as e:
            log_event("WARNING", f"Lỗi trong quá trình warm-up độc lập profile {gpm_id}: {e}")
        finally:
            set_profile_busy(gpm_id, False)

    bg_tasks.add_task(_async_warmup)
    return {
        "status": "success",
        "message": f"Đã bắt đầu phiên lướt feed làm ấm {minutes:.1f} phút cho profile {row['name']} trong nền."
    }

# --- YouTube Intelligence API ---
@app.post("/api/youtube/search")
def search_youtube_channels(req: SearchKeywordRequest):
    """Tìm kiếm và lọc kênh theo từ khóa và tần suất ra video"""
    kw = (req.keyword or "").strip()
    if not kw:
        raise HTTPException(status_code=400, detail="Vui lòng nhập từ khóa tìm kiếm YouTube!")
    if req.max_results < 1 or req.max_results > 200:
        raise HTTPException(status_code=400, detail="Số lượng kênh tìm kiếm phải từ 1 đến 200!")
    country_code = (req.country or "all").strip().upper()
    results = yt_scanner.search_channels_by_keyword(kw, req.max_results, country=country_code)

    # Đánh dấu các kênh đã lưu trong DB
    try:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT channel_id FROM channels")
            saved_ids_raw = [row[0] for row in cursor.fetchall() if row[0]]
            saved_ids_set = set(saved_ids_raw)
            saved_ids_lower = {x.strip().lower() for x in saved_ids_raw}
            conn.close()
        finally:
            conn.close()
        for ch in results:
            cid = (ch.get("channel_id") or "").strip()
            ch["is_saved"] = (cid in saved_ids_set) or (cid.lower() in saved_ids_lower)
    except Exception:
        for ch in results:
            ch["is_saved"] = False

    return {"keyword": req.keyword, "count": len(results), "channels": results}

@app.post("/api/youtube/save-channels")
def save_channels(channels: List[Dict[str, Any]]):
    yt_scanner.save_channels_to_db(channels)
    return {"status": "success", "saved": len(channels)}

@app.post("/api/youtube/unsave-channel")
def unsave_channel(req: UnsaveChannelRequest):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM channels WHERE channel_id = ?", (req.channel_id,))
        deleted = cursor.rowcount
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", f"Đã bỏ lưu kênh YouTube (channel_id: {req.channel_id})")
    return {"status": "success", "deleted": deleted}

@app.delete("/api/youtube/channels/{channel_id}")
def delete_channel(channel_id: str):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM channels WHERE channel_id = ?", (channel_id,))
        deleted = cursor.rowcount
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", f"Đã xóa kênh YouTube (channel_id: {channel_id})")
    return {"status": "success", "deleted": deleted}

@app.get("/api/ai/voices")
@app.get("/api/voices")
def get_ai_voices_catalog():
    try:
        from backend.modules.ai_addon.ai_narrator import ai_narrator
        return {
            "status": "success",
            "languages": ai_narrator.get_supported_languages(),
            "styles": ai_narrator.get_supported_styles(),
            "voices": ai_narrator.get_all_voices()
        }
    except Exception as e:
        return {"status": "error", "error": str(e), "voices": []}

# ==========================================
# CHANNEL GROUPS MANAGEMENT APIS
# ==========================================

class ChannelGroupCreate(BaseModel):
    name: str
    description: Optional[str] = ""
    color: Optional[str] = "#6366f1"
    icon: Optional[str] = "fa-layer-group"

class ChannelGroupUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    color: Optional[str] = None
    icon: Optional[str] = None

class ChannelGroupAssignBulk(BaseModel):
    channel_ids: List[str]

class ChannelAssignSingle(BaseModel):
    channel_id: str
    group_id: Optional[int] = None

@app.get("/api/channel-groups")
@app.get("/api/youtube/groups")
def get_channel_groups():
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            SELECT 
                cg.*,
                COUNT(c.id) as channel_count,
                SUM(CASE WHEN c.is_active = 1 THEN 1 ELSE 0 END) as active_channels,
                COALESCE(SUM(c.subscriber_count), 0) as total_subscribers,
                COALESCE(SUM(c.video_count), 0) as total_videos,
                COALESCE(AVG(c.avg_views), 0) as avg_views
            FROM channel_groups cg
            LEFT JOIN channels c ON cg.id = c.group_id
            GROUP BY cg.id
            ORDER BY cg.name ASC
        ''')
        groups = [dict(r) for r in cursor.fetchall()]

        # Batch load preview channels for all groups in a single query (O(1) instead of N queries)
        preview_map = {}
        try:
            cursor.execute('''
                SELECT group_id, channel_id, title, display_name, thumbnail_url
                FROM (
                    SELECT group_id, channel_id, title, display_name, thumbnail_url,
                           ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY subscriber_count DESC) as rn
                    FROM channels
                    WHERE group_id IS NOT NULL AND group_id > 0
                )
                WHERE rn <= 4
            ''')
            for r in cursor.fetchall():
                r_dict = dict(r)
                gid = r_dict.pop("group_id")
                r_dict.pop("rn", None)
                preview_map.setdefault(gid, []).append(r_dict)
        except Exception:
            for g in groups:
                cursor.execute('''
                    SELECT channel_id, title, display_name, thumbnail_url 
                    FROM channels 
                    WHERE group_id = ? 
                    ORDER BY subscriber_count DESC 
                    LIMIT 4
                ''', (g["id"],))
                preview_map[g["id"]] = [dict(r) for r in cursor.fetchall()]

        for g in groups:
            g["preview_channels"] = preview_map.get(g["id"], [])

        # System-wide statistics for channel grouping
        cursor.execute("SELECT COUNT(*) as total FROM channels")
        row_tot = cursor.fetchone()
        total_channels = row_tot["total"] if row_tot else 0
        
        cursor.execute("SELECT COUNT(*) as total FROM channels WHERE group_id IS NOT NULL AND group_id > 0")
        row_grp = cursor.fetchone()
        grouped_channels = row_grp["total"] if row_grp else 0
        ungrouped_channels = max(0, total_channels - grouped_channels)
        active_groups = len([g for g in groups if (g.get("channel_count") or 0) > 0])

        return {
            "status": "success",
            "groups": groups,
            "stats": {
                "total_groups": len(groups),
                "total_channels": total_channels,
                "grouped_channels": grouped_channels,
                "ungrouped_channels": ungrouped_channels,
                "active_groups": active_groups
            }
        }
    except Exception as e:
        return {"status": "error", "error": str(e), "groups": [], "stats": {}}
    finally:
        conn.close()

@app.post("/api/channel-groups")
def create_channel_group(req: ChannelGroupCreate):
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tên nhóm không được để trống")
    
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM channel_groups WHERE name = ? COLLATE NOCASE", (name,))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail=f"Nhóm '{name}' đã tồn tại")
        
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute('''
            INSERT INTO channel_groups (name, description, color, icon, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (name, (req.description or "").strip(), req.color or "#6366f1", req.icon or "fa-layer-group", now, now))
        conn.commit()
        new_id = cursor.lastrowid
        cursor.execute("SELECT * FROM channel_groups WHERE id = ?", (new_id,))
        new_group = dict(cursor.fetchone())
        new_group["channel_count"] = 0
        new_group["preview_channels"] = []
        return {"status": "success", "message": f"Tạo nhóm '{name}' thành công", "group": new_group}
    finally:
        conn.close()

@app.get("/api/channel-groups/{group_id}")
def get_channel_group_detail(group_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM channel_groups WHERE id = ?", (group_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nhóm không tồn tại")
        group = dict(row)

        cursor.execute('''
            SELECT c.*,
                (SELECT COUNT(*) FROM videos v WHERE v.channel_id = c.channel_id) as downloaded_count,
                (SELECT COUNT(*) FROM videos v WHERE v.channel_id = c.channel_id AND v.status = 'rendered') as rendered_count
            FROM channels c
            WHERE c.group_id = ?
            ORDER BY c.subscriber_count DESC
        ''', (group_id,))
        channels = [dict(r) for r in cursor.fetchall()]
        group["channels"] = channels
        group["channel_count"] = len(channels)
        return {"status": "success", "group": group}
    finally:
        conn.close()

@app.put("/api/channel-groups/{group_id}")
def update_channel_group(group_id: int, req: ChannelGroupUpdate):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM channel_groups WHERE id = ?", (group_id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Nhóm không tồn tại")
        
        fields = []
        params = []
        if req.name is not None:
            name = req.name.strip()
            if not name:
                raise HTTPException(status_code=400, detail="Tên nhóm không được để trống")
            cursor.execute("SELECT id FROM channel_groups WHERE name = ? COLLATE NOCASE AND id != ?", (name, group_id))
            if cursor.fetchone():
                raise HTTPException(status_code=400, detail=f"Tên nhóm '{name}' đã được sử dụng")
            fields.append("name = ?")
            params.append(name)
        if req.description is not None:
            fields.append("description = ?")
            params.append(req.description.strip())
        if req.color is not None:
            fields.append("color = ?")
            params.append(req.color.strip())
        if req.icon is not None:
            fields.append("icon = ?")
            params.append(req.icon.strip())
        
        if fields:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            fields.append("updated_at = ?")
            params.append(now)
            params.append(group_id)
            cursor.execute(f"UPDATE channel_groups SET {', '.join(fields)} WHERE id = ?", tuple(params))
            conn.commit()
        
        cursor.execute("SELECT * FROM channel_groups WHERE id = ?", (group_id,))
        updated = dict(cursor.fetchone())
        return {"status": "success", "message": "Cập nhật nhóm thành công", "group": updated}
    finally:
        conn.close()

@app.delete("/api/channel-groups/{group_id}")
def delete_channel_group(group_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT name FROM channel_groups WHERE id = ?", (group_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nhóm không tồn tại")
        group_name = row["name"]

        cursor.execute("UPDATE channels SET group_id = NULL WHERE group_id = ?", (group_id,))
        cursor.execute("DELETE FROM channel_groups WHERE id = ?", (group_id,))
        conn.commit()
        return {"status": "success", "message": f"Đã xóa nhóm '{group_name}'. Các kênh trong nhóm đã được đưa về trạng thái chưa phân nhóm."}
    finally:
        conn.close()

@app.post("/api/channel-groups/{group_id}/channels")
def assign_channels_to_group(group_id: int, req: ChannelGroupAssignBulk):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, name FROM channel_groups WHERE id = ?", (group_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Nhóm không tồn tại")
        
        if not req.channel_ids:
            return {"status": "success", "updated": 0}
        
        placeholders = ','.join(['?'] * len(req.channel_ids))
        cursor.execute(f"UPDATE channels SET group_id = ? WHERE channel_id IN ({placeholders})", [group_id] + req.channel_ids)
        conn.commit()
        updated_count = cursor.rowcount
        return {"status": "success", "message": f"Đã thêm {updated_count} kênh vào nhóm", "updated": updated_count}
    finally:
        conn.close()

@app.delete("/api/channel-groups/{group_id}/channels/{channel_id}")
def remove_channel_from_group(group_id: int, channel_id: str):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("UPDATE channels SET group_id = NULL WHERE channel_id = ? AND group_id = ?", (channel_id, group_id))
        conn.commit()
        return {"status": "success", "message": "Đã gỡ kênh khỏi nhóm"}
    finally:
        conn.close()

@app.post("/api/channels/assign-group")
def assign_single_channel_group(req: ChannelAssignSingle):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        gid = req.group_id if (req.group_id and req.group_id > 0) else None
        if gid:
            cursor.execute("SELECT name FROM channel_groups WHERE id = ?", (gid,))
            if not cursor.fetchone():
                raise HTTPException(status_code=404, detail="Nhóm không tồn tại")
        
        cursor.execute("UPDATE channels SET group_id = ? WHERE channel_id = ?", (gid, req.channel_id))
        conn.commit()
        return {"status": "success", "message": "Cập nhật nhóm cho kênh thành công"}
    finally:
        conn.close()

@app.get("/api/youtube/channels")
def list_saved_channels():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT c.*, 
                cg.name as group_name,
                cg.color as group_color,
                cg.icon as group_icon,
                (SELECT COUNT(*) FROM videos v WHERE v.channel_id = c.channel_id) as downloaded_count,
                (SELECT COUNT(*) FROM videos v WHERE v.channel_id = c.channel_id AND v.status = 'rendered') as rendered_count
            FROM channels c 
            LEFT JOIN channel_groups cg ON c.group_id = cg.id
            ORDER BY c.is_active DESC, c.id DESC
        ''')
        rows = [dict(r) for r in cursor.fetchall()]

        # Ánh xạ Campaign vào từng kênh YouTube
        camp_by_channel_id = {}
        try:
            cursor.execute("SELECT id, name, channel_id, channel_ids, is_active FROM campaigns ORDER BY id DESC")
            for c in cursor.fetchall():
                c_dict = dict(c)
                c_name = c_dict.get("name") or f"Chiến dịch #{c_dict.get('id')}"
                c_id = c_dict.get("id")
                ch_ids = set()
                if c_dict.get("channel_id"):
                    ch_ids.add(str(c_dict["channel_id"]).strip())
                if c_dict.get("channel_ids"):
                    try:
                        loaded = json.loads(c_dict["channel_ids"])
                        if isinstance(loaded, list):
                            for x in loaded:
                                if x:
                                    ch_ids.add(str(x).strip())
                    except Exception:
                        pass
                for cid_key in ch_ids:
                    camp_by_channel_id.setdefault(cid_key, []).append({
                        "id": c_id,
                        "name": c_name,
                        "is_active": c_dict.get("is_active", 1)
                    })
        except Exception:
            pass

        conn.close()
    finally:
        conn.close()
    for r in rows:
        r["is_saved"] = True
        ch_key = str(r.get("channel_id", "")).strip()
        matched_camps = camp_by_channel_id.get(ch_key, [])
        r["campaigns"] = matched_camps
        r["campaign_names"] = [mc["name"] for mc in matched_camps]
        r["campaign_name"] = ", ".join(r["campaign_names"]) if r["campaign_names"] else ""
        if r.get("download_dir") in ("data/downloads", str(DOWNLOADS_DIR)):
            r["download_dir"] = ""
        if r.get("render_dir") in ("data/rendered", str(RENDERED_DIR)):
            r["render_dir"] = ""
    return rows

@app.get("/api/youtube/channels/{channel_id}")
def get_channel_detail(channel_id: str):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT c.*, 
                cg.name as group_name,
                cg.color as group_color,
                cg.icon as group_icon,
                (SELECT COUNT(*) FROM videos v WHERE v.channel_id = c.channel_id) as downloaded_count,
                (SELECT COUNT(*) FROM videos v WHERE v.channel_id = c.channel_id AND v.status = 'rendered') as rendered_count
            FROM channels c 
            LEFT JOIN channel_groups cg ON c.group_id = cg.id
            WHERE c.channel_id = ? COLLATE NOCASE
        ''', (channel_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if row:
        ch = dict(row)
        for field in ["keywords", "topic_categories", "recent_video_titles"]:
            if isinstance(ch.get(field), str):
                try:
                    ch[field] = json.loads(ch[field])
                except Exception:
                    ch[field] = []
        ch["is_saved"] = True
        if not ch.get("download_dir") or ch.get("download_dir") == "data/downloads":
            ch["download_dir"] = str(DOWNLOADS_DIR)
        if not ch.get("render_dir") or ch.get("render_dir") == "data/rendered":
            ch["render_dir"] = str(RENDERED_DIR)
        return ch

    # Check scanner cache if not in saved channels table
    cached = yt_scanner._load_cached([channel_id])
    if channel_id in cached:
        ch = cached[channel_id]
        ch["is_saved"] = False
        return ch

    raise HTTPException(status_code=404, detail="Không tìm thấy thông tin kênh")

@app.post("/api/youtube/channels/update")
def update_channel_settings(req: UpdateChannelSettingsRequest):
    cid = (req.channel_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="Mã kênh YouTube (channel_id) không được để trống!")
    if req.bgm_volume is not None and (req.bgm_volume < 0.0 or req.bgm_volume > 1.0):
        raise HTTPException(status_code=400, detail="Âm lượng nhạc nền BGM phải từ 0.0 đến 1.0!")

    if req.min_video_duration is not None and req.max_video_duration is not None:
        if req.min_video_duration >= req.max_video_duration:
            raise HTTPException(status_code=400, detail="Thời lượng tối thiểu phải nhỏ hơn thời lượng tối đa!")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE channels SET
                display_name = ?,
                custom_proxy = ?,
                download_dir = ?,
                render_dir = ?,
                is_active = ?,
                auto_download = ?,
                auto_render = ?,
                bgm_folder = ?,
                bgm_volume = ?,
                min_video_duration = ?,
                max_video_duration = ?,
                include_shorts = ?,
                include_longform = ?,
                disable_subtitle_for_shorts = ?,
                subtitle_enabled = ?,
                subtitle_style = ?,
                subtitle_position = ?,
                max_manual_videos = ?,
                narration_enabled = ?,
                narration_language = ?,
                voice_gender = ?,
                narration_style = ?,
                disable_narration_for_shorts = ?,
                keep_original_script_for_shorts = ?,
                ken_burns_enabled = ?,
                endcard_enabled = ?,
                use_ai_images = ?,
                image_style = ?,
                visual_source = ?,
                ai_image_model = ?,
                ai_video_model = ?,
                stock_provider = ?,
                hook_angle = ?,
                generate_variants = ?,
                tts_engine = ?,
                elevenlabs_voice_id = ?,
                elevenlabs_model = ?
            WHERE channel_id = ?
        ''', (
            req.display_name or '',
            req.custom_proxy or '',
            req.download_dir or '',
            req.render_dir or '',
            1 if req.is_active else 0,
            1 if req.auto_download else 0,
            1 if req.auto_render else 0,
            req.bgm_folder or '',
            float(req.bgm_volume) if req.bgm_volume is not None else 0.15,
            req.min_video_duration,
            req.max_video_duration,
            req.include_shorts,
            req.include_longform,
            1 if req.disable_subtitle_for_shorts else 0,
            req.subtitle_enabled,
            req.subtitle_style or '',
            req.subtitle_position or '',
            req.max_manual_videos,
            1 if req.narration_enabled else 0,
            req.narration_language or "inherit",
            req.voice_gender or "inherit",
            req.narration_style or "inherit",
            1 if req.disable_narration_for_shorts is None or req.disable_narration_for_shorts else 0,
            1 if req.keep_original_script_for_shorts is None or req.keep_original_script_for_shorts else 0,
            1 if req.ken_burns_enabled is None or req.ken_burns_enabled else 0,
            1 if req.endcard_enabled is None or req.endcard_enabled else 0,
            1 if req.use_ai_images else 0,
            req.image_style or 'cinematic',
            req.visual_source or 'ai',
            req.ai_image_model or 'flux',
            req.ai_video_model or 'fal_ltx',
            req.stock_provider or 'all',
            req.hook_angle or 'inherit',
            req.generate_variants if req.generate_variants is not None else -1,
            req.tts_engine or 'edge-tts',
            req.elevenlabs_voice_id or '',
            req.elevenlabs_model or 'eleven_multilingual_v2',
            req.channel_id
        ))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", f"Đã cập nhật cài đặt kênh: {req.channel_id}")
    return {"status": "success", "message": "Đã lưu cài đặt kênh thành công"}

@app.post("/api/youtube/channels/toggle-status")
def toggle_channel_status(req: ToggleChannelStatusRequest):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT is_active, display_name, title FROM channels WHERE channel_id = ?", (req.channel_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy kênh")
    
        current_status = row["is_active"]
        new_status = (1 if req.is_active else 0) if req.is_active is not None else (0 if current_status == 1 else 1)
        cursor.execute("UPDATE channels SET is_active = ?, auto_download = ? WHERE channel_id = ?", (new_status, new_status, req.channel_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    name = row["display_name"] or row["title"]
    state_label = "Hoạt động (Tự động tải & render)" if new_status == 1 else "Tạm ngưng (Dừng tải & render)"
    log_event("INFO", f"Chuyển trạng thái kênh '{name}' sang: {state_label}")
    return {"status": "success", "is_active": new_status, "state_label": state_label}

@app.post("/api/youtube/channels/clear-history")
def clear_channel_history(req: ClearChannelHistoryRequest):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        target = (req.target or "all").lower()

        files_deleted = 0
        deleted_count = 0

        if target == "downloaded":
            cursor.execute("SELECT id, download_path, rendered_path FROM videos WHERE channel_id = ? AND download_path IS NOT NULL AND download_path != ''", (req.channel_id,))
            rows = cursor.fetchall()
            for r in rows:
                if req.delete_files and r["download_path"] and os.path.exists(r["download_path"]):
                    try:
                        os.remove(r["download_path"])
                        files_deleted += 1
                    except Exception:
                        pass
                if r["rendered_path"]:
                    cursor.execute("UPDATE videos SET download_path = NULL WHERE id = ?", (r["id"],))
                    deleted_count += 1
                else:
                    cursor.execute("DELETE FROM videos WHERE id = ?", (r["id"],))
                    deleted_count += 1
            log_msg = f"Đã xóa lịch sử {deleted_count} video đã tải ({files_deleted} files) của kênh {req.channel_id}"

        elif target == "rendered":
            cursor.execute("SELECT id, download_path, rendered_path FROM videos WHERE channel_id = ? AND rendered_path IS NOT NULL AND rendered_path != ''", (req.channel_id,))
            rows = cursor.fetchall()
            for r in rows:
                if req.delete_files and r["rendered_path"] and os.path.exists(r["rendered_path"]):
                    try:
                        os.remove(r["rendered_path"])
                        files_deleted += 1
                    except Exception:
                        pass
                if r["download_path"]:
                    cursor.execute("UPDATE videos SET rendered_path = NULL, status = 'downloaded' WHERE id = ?", (r["id"],))
                    deleted_count += 1
                else:
                    cursor.execute("DELETE FROM videos WHERE id = ?", (r["id"],))
                    deleted_count += 1
            log_msg = f"Đã xóa lịch sử {deleted_count} video đã render ({files_deleted} files) của kênh {req.channel_id}"

        else:
            cursor.execute("SELECT id, download_path, rendered_path FROM videos WHERE channel_id = ?", (req.channel_id,))
            rows = cursor.fetchall()
            if req.delete_files:
                for r in rows:
                    if r["download_path"] and os.path.exists(r["download_path"]):
                        try:
                            os.remove(r["download_path"])
                            files_deleted += 1
                        except Exception:
                            pass
                    if r["rendered_path"] and os.path.exists(r["rendered_path"]):
                        try:
                            os.remove(r["rendered_path"])
                            files_deleted += 1
                        except Exception:
                            pass

            cursor.execute("DELETE FROM videos WHERE channel_id = ?", (req.channel_id,))
            cursor.execute("DELETE FROM download_history WHERE channel_id = ?", (req.channel_id,))
            deleted_count = cursor.rowcount
            log_msg = f"Đã xóa lịch sử {deleted_count} video ({files_deleted} files) của kênh {req.channel_id}"

        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", log_msg)
    return {"status": "success", "deleted_videos": deleted_count, "files_deleted": files_deleted, "target": target}

@app.post("/api/youtube/channels/scan-now")
def scan_channel_now(req: ScanChannelRequest):
    check_active_license("Quét Kênh YouTube")
    result = yt_monitor.scan_single_channel(req.channel_id, max_videos=req.max_videos)
    return result

@app.post("/api/youtube/channels/scan-stop")
def stop_youtube_channel_scan():
    """Dừng khẩn cấp tiến trình quét và tải video YouTube"""
    from backend.modules.yt_monitor import abort_scan
    abort_scan()
    terminated = False
    if sys.platform == "win32":
        try:
            import subprocess
            cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            subprocess.run(["taskkill", "/F", "/IM", "yt-dlp.exe", "/T"], capture_output=True, text=True, creationflags=cflags)
            subprocess.run(["taskkill", "/F", "/IM", "ffmpeg.exe", "/T"], capture_output=True, text=True, creationflags=cflags)
            terminated = True
        except Exception:
            pass
    log_event("WARNING", "Người dùng đã gửi lệnh DỪNG khẩn cấp quét kênh YouTube.")
    return {"status": "success", "message": "Đã gửi lệnh dừng tiến trình quét kênh YouTube.", "terminated": terminated}

@app.post("/api/youtube/channels/scan-reset")
def reset_youtube_channel_scan():
    """Khôi phục cờ dừng quét sau khi người dùng bắt đầu lượt quét mới"""
    from backend.modules.yt_monitor import reset_scan_abort
    reset_scan_abort()
    return {"status": "success", "message": "Đã khôi phục cờ trạng thái quét kênh."}

@app.post("/api/youtube/channels/refresh-stats")
def refresh_channel_stats_endpoint(req: RefreshChannelStatsRequest):
    cid = (req.channel_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="Mã Channel ID không hợp lệ!")
    
    updated = yt_scanner.refresh_channel_stats(cid)
    if not updated:
        raise HTTPException(status_code=500, detail="Không thể làm mới chỉ số kênh qua YouTube API/RSS!")
    
    return {
        "status": "success",
        "message": f"Đã cập nhật chỉ số kênh '{updated.get('title', cid)}' thành công!",
        "channel": updated
    }

@app.get("/api/channels/{channel_id}/videos")
def get_channel_videos(channel_id: str):
    """Lấy danh sách toàn bộ video và trạng thái render thuộc một kênh theo dõi"""
    sync_local_videos_with_db()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT v.*, COALESCE(c.display_name, c.title, 'Kênh Nguồn') as channel_name, c.render_dir as ch_render_dir
            FROM videos v
            LEFT JOIN channels c ON v.channel_id = c.channel_id
            WHERE v.channel_id = ?
            ORDER BY v.id DESC
        """, (channel_id,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
    finally:
        conn.close()

    from backend.config import RENDERED_DIR
    for r in rows:
        vid_id = r.get("yt_video_id") or ""
        rendered_parts = []
        dirs_to_check = []
        if r.get("rendered_path") and os.path.exists(r["rendered_path"]):
            parent_dir = Path(r["rendered_path"]).parent
            if parent_dir not in dirs_to_check:
                dirs_to_check.append(parent_dir)
        if r.get("ch_render_dir") and os.path.exists(r["ch_render_dir"]):
            ch_dir = Path(r["ch_render_dir"])
            if ch_dir not in dirs_to_check:
                dirs_to_check.append(ch_dir)
        if RENDERED_DIR not in dirs_to_check and RENDERED_DIR.exists():
            dirs_to_check.append(RENDERED_DIR)

        found_files = set()
        for d in dirs_to_check:
            if vid_id and os.path.exists(d):
                for p in Path(d).rglob(f"*{vid_id}*.mp4"):
                    if str(p) not in found_files:
                        found_files.add(str(p))
                        part_m = re.search(r'Part(\d+)', p.name, re.IGNORECASE)
                        var_m = re.search(r'Var([ABC])', p.name, re.IGNORECASE)
                        if part_m:
                            p_num = int(part_m.group(1))
                            p_tag = f"Part {p_num}"
                        elif var_m:
                            v_char = var_m.group(1).upper()
                            p_num = 1 if v_char == 'A' else (2 if v_char == 'B' else 3)
                            p_tag = f"Var{v_char}"
                        else:
                            p_num = 1
                            p_tag = "Part 1"

                        rendered_parts.append({
                            "part": p_num,
                            "tag": p_tag,
                            "filename": p.name,
                            "path": str(p),
                            "url": f"/api/video/stream/{r['id']}?type=rendered&part={p_num}"
                        })

        part_map = {}
        for rp in rendered_parts:
            p_num = rp["part"]
            mtime = os.path.getmtime(rp["path"]) if os.path.exists(rp["path"]) else 0
            if p_num not in part_map or mtime > part_map[p_num]["mtime"]:
                part_map[p_num] = {"rp": rp, "mtime": mtime}
        rendered_parts = [v["rp"] for k, v in sorted(part_map.items())]
        r["rendered_parts"] = rendered_parts

        has_raw = bool(r.get("download_path") and os.path.exists(r["download_path"]))
        has_rendered = len(rendered_parts) > 0 or bool(r.get("rendered_path") and os.path.exists(r["rendered_path"]))
        r["has_raw"] = has_raw
        r["has_rendered"] = has_rendered

    return {"status": "success", "videos": rows, "count": len(rows)}

@app.get("/api/pipeline/status")
def get_pipeline_status():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) FROM channels")
        r_ch = cursor.fetchone()
        total_channels = r_ch[0] or 0
        active_channels = r_ch[1] or 0

        cursor.execute("SELECT status, COUNT(*) as cnt FROM videos GROUP BY status")
        video_stats = {r["status"]: r["cnt"] for r in cursor.fetchall()}

        cursor.execute('''
            SELECT 
                COALESCE(SUM(CASE WHEN download_path IS NOT NULL AND download_path != '' THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN rendered_path IS NOT NULL AND rendered_path != '' THEN 1 ELSE 0 END), 0)
            FROM videos
        ''')
        r_vid = cursor.fetchone()
        downloaded = r_vid[0] or 0
        rendered = r_vid[1] or 0

        cursor.execute('''
            SELECT 
                COALESCE(SUM(CASE WHEN status IN ('queued', 'processing') THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0)
            FROM upload_tasks
        ''')
        r_ut = cursor.fetchone()
        queued = r_ut[0] or 0
        uploaded = r_ut[1] or 0

        cursor.execute("SELECT COUNT(*) FROM campaigns WHERE is_active = 1")
        active_campaigns = cursor.fetchone()[0]

        cursor.execute('''
            SELECT v.id, v.title, v.duration, v.status, v.created_at, v.channel_id,
                   COALESCE(c.display_name, c.title, 'Kênh ngoài') as channel_name
            FROM videos v
            LEFT JOIN channels c ON v.channel_id = c.channel_id
            WHERE v.status = 'downloaded'
              AND NOT EXISTS (
                  SELECT 1 FROM upload_tasks ut
                  WHERE ut.video_id = v.id AND ut.status IN ('completed', 'queued', 'processing')
              )
            ORDER BY v.id DESC LIMIT 50
        ''')
        recent_downloaded = [dict(r) for r in cursor.fetchall()]

        cursor.execute('''
            SELECT v.id, v.title, v.duration, v.status, v.created_at, v.channel_id,
                   COALESCE(c.display_name, c.title, 'Kênh ngoài') as channel_name
            FROM videos v
            LEFT JOIN channels c ON v.channel_id = c.channel_id
            WHERE v.status = 'rendered'
              AND NOT EXISTS (
                  SELECT 1 FROM upload_tasks ut
                  WHERE ut.video_id = v.id AND ut.status IN ('completed', 'queued', 'processing')
              )
            ORDER BY v.id DESC LIMIT 50
        ''')
        recent_rendered = [dict(r) for r in cursor.fetchall()]

        recent_videos = sorted(recent_downloaded + recent_rendered, key=lambda r: r["id"], reverse=True)
        for r in recent_videos:
            ca = r.get("created_at") or ""
            if ca.startswith("2026-11-30 01:"):
                try:
                    from datetime import datetime, timedelta
                    dt = datetime.strptime(ca[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=7)
                    r["created_at"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass

        cursor.execute('''
            SELECT ut.*, gp.name as gpm_profile_name, gp.tiktok_username, v.title as video_title
            FROM upload_tasks ut
            LEFT JOIN gpm_profiles gp ON ut.gpm_profile_id = gp.id
            LEFT JOIN videos v ON ut.video_id = v.id
            WHERE ut.status IN ('queued', 'processing')
            ORDER BY COALESCE(ut.scheduled_time, ut.created_at) ASC, ut.id ASC
            LIMIT 50
        ''')
        recent_scheduled_tasks = [dict(r) for r in cursor.fetchall()]

        cursor.execute('''
            SELECT ut.*, gp.name as gpm_profile_name, gp.tiktok_username, v.title as video_title
            FROM upload_tasks ut
            LEFT JOIN gpm_profiles gp ON ut.gpm_profile_id = gp.id
            LEFT JOIN videos v ON ut.video_id = v.id
            WHERE ut.status = 'completed'
            ORDER BY COALESCE(ut.uploaded_at, ut.created_at) DESC, ut.id DESC
            LIMIT 50
        ''')
        recent_completed_tasks = [dict(r) for r in cursor.fetchall()]

        recent_tasks = recent_scheduled_tasks + recent_completed_tasks
        for t in recent_tasks:
            for f in ("created_at", "uploaded_at"):
                val = t.get(f) or ""
                if val.startswith("2026-11-30 01:"):
                    try:
                        from datetime import datetime, timedelta
                        dt = datetime.strptime(val[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=7)
                        t[f] = dt.strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pass
        conn.close()
    finally:
        conn.close()

    return {
        "status": "success",
        "scheduler_running": scheduler.is_running,
        "scheduler_interval_minutes": getattr(scheduler, "rss_interval_minutes", 15),
        "upload_interval_seconds": getattr(scheduler, "upload_interval_seconds", 60),
        "auto_download": getattr(scheduler, "auto_download", True),
        "auto_render": getattr(scheduler, "auto_render", True),
        "max_videos_per_scan": getattr(scheduler, "max_videos_per_scan", 5),
        "channel_delay_seconds": getattr(scheduler, "channel_delay_seconds", 2),
        "active_channels": active_channels,
        "total_channels": total_channels,
        "downloaded_count": downloaded,
        "rendered_count": rendered,
        "queued_count": queued,
        "uploaded_count": uploaded,
        "active_campaigns": active_campaigns,
        "video_stats": {
            "pending": video_stats.get("pending", 0),
            "downloaded": video_stats.get("downloaded", downloaded),
            "rendering": video_stats.get("rendering", 0),
            "rendered": video_stats.get("rendered", rendered),
            "uploaded": video_stats.get("uploaded", uploaded),
            "error": video_stats.get("error", 0)
        },
        "recent_pipeline": recent_videos,
        "recent_upload_tasks": recent_tasks
    }

@app.post("/api/pipeline/toggle-scheduler")
def toggle_pipeline_scheduler():
    lock = getattr(scheduler, "_state_lock", None)
    if lock is not None:
        lock.acquire()
    try:
        if not scheduler.is_running:
            check_active_license("Bật Tự Động Hóa Auto-Pilot")
        if scheduler.is_running:
            scheduler.stop()
            log_event("WARNING", "Đã tạm dừng Background Automation Scheduler.")
            running_flag = "0"
            state = False
        else:
            scheduler.start()
            log_event("INFO", f"Đã bật chạy Background Automation Scheduler ({scheduler.rss_interval_minutes}p/lần).")
            running_flag = "1"
            state = True
    finally:
        if lock is not None:
            lock.release()
    try:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('scheduler_running', ?)", (running_flag,))
            conn.commit()
            conn.close()
        finally:
            conn.close()
    except Exception:
        pass
    return {"status": "success", "running": state, "scheduler_running": state}

@app.post("/api/pipeline/retry-upload/{task_id}")
def retry_upload_task(task_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM upload_tasks WHERE id = ?", (task_id,))
        if not cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ upload")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            UPDATE upload_tasks 
            SET status = 'queued', 
                scheduled_time = ?, 
                retry_count = 0, 
                retry_after = NULL, 
                processing_started_at = NULL, 
                error_message = NULL 
            WHERE id = ?
        """, (now_str, task_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    return {"status": "success", "message": f"Đã đưa tác vụ #{task_id} trở lại hàng đợi đăng bài ngay lập tức"}

@app.post("/api/pipeline/process-uploads")
def trigger_process_uploads(bg_tasks: BackgroundTasks):
    check_active_license("Đăng Bài Hàng Đợi")
    def _run_upload():
        try:
            scheduler._process_pending_uploads()
        except Exception as e:
            log_event("WARNING", f"Lỗi thủ công xử lý hàng đợi upload: {e}")
    bg_tasks.add_task(_run_upload)
    return {"status": "success", "message": "Đã kích hoạt kiểm tra và đăng hàng đợi upload"}

@app.post("/api/pipeline/clear-queue")
def clear_pipeline_queue():
    """
    Xóa toàn bộ các video đang chờ trong hàng đợi đăng (upload_tasks),
    giải phóng và đưa các video thành phẩm trở lại trạng thái sẵn sàng để phân phối lại từ đầu.
    """
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # 1. Lấy danh sách video_id của các task đang chờ hoặc thất bại trong hàng đợi
        cursor.execute("SELECT id, video_id, gpm_profile_id, status FROM upload_tasks WHERE status IN ('queued', 'processing', 'failed')")
        queued_tasks = cursor.fetchall()
        cleared_count = len(queued_tasks)

        if cleared_count == 0:
            return {"status": "success", "message": "Hàng đợi đăng bài hiện đang trống, không có video nào cần xóa.", "cleared_count": 0}

        affected_video_ids = list({r["video_id"] for r in queued_tasks if r["video_id"]})

        # 2. Xóa các task chưa hoàn thành khỏi upload_tasks (bảo tồn lịch sử task status = 'completed' đã đăng thành công)
        cursor.execute("DELETE FROM upload_tasks WHERE status IN ('queued', 'processing', 'failed')")

        # 3. Đưa video trở lại trạng thái 'rendered' hoặc 'downloaded' tương ứng để có thể phân phối lại
        for v_id in affected_video_ids:
            cursor.execute("SELECT id, download_path, rendered_path FROM videos WHERE id = ?", (v_id,))
            v_row = cursor.fetchone()
            if v_row:
                ren_p = v_row["rendered_path"]
                dl_p = v_row["download_path"]
                if ren_p and os.path.exists(ren_p):
                    cursor.execute("UPDATE videos SET status = 'rendered' WHERE id = ?", (v_id,))
                elif dl_p and os.path.exists(dl_p):
                    cursor.execute("UPDATE videos SET status = 'downloaded' WHERE id = ?", (v_id,))
                else:
                    cursor.execute("UPDATE videos SET status = 'draft' WHERE id = ?", (v_id,))

        conn.commit()
        log_event("WARNING", f"[PIPELINE QUEUE] Đã xóa toàn bộ hàng đợi: Giải phóng {cleared_count} tác vụ để phân phối lại từ đầu.")
        return {
            "status": "success",
            "message": f"Đã xóa thành công {cleared_count} video khỏi hàng đợi đăng! Các video đã được đưa về trạng thái sẵn sàng để phân phối lại.",
            "cleared_count": cleared_count
        }
    except Exception as e:
        conn.rollback()
        logger.error(f"Lỗi khi xóa hàng đợi upload: {e}")
        raise HTTPException(status_code=500, detail=f"Lỗi khi xóa hàng đợi: {str(e)}")
    finally:
        conn.close()

@app.post("/api/pipeline/scan-all")
def scan_all_channels_pipeline(bg_tasks: BackgroundTasks):
    check_active_license("Quét Toàn Bộ Kênh")
    def _do_scan():
        try:
            total = yt_monitor.scan_all_monitored_channels(
                max_per_channel=getattr(scheduler, "max_videos_per_scan", 5),
                delay=float(getattr(scheduler, "channel_delay_seconds", 2))
            )
            log_event("INFO", f"[PIPELINE SCAN] Quét xong toàn bộ kênh, tìm thấy {total} video mới.")
        except Exception as e:
            log_event("ERROR", f"[PIPELINE SCAN] Lỗi khi quét: {e}")
    bg_tasks.add_task(_do_scan)
    return {"status": "success", "message": "Đang chạy quét toàn bộ kênh ngầm..."}

def cleanup_uploaded_files(retention_mode=None, custom_days=None):
    """
    Tự động dọn dẹp các tệp tin video .mp4 (gốc và 9:16) của các video đã đăng thành công lên TikTok
    quá thời hạn lưu trữ (retention period).
    Dữ liệu SQLite (videos, upload_tasks, campaign_logs) được BẢO TỒN NGUYÊN VẸN để chống trùng lặp vĩnh viễn!
    """
    conn = get_connection()
    try:
        cursor = conn.cursor()

        if retention_mode is None:
            cursor.execute("SELECT value FROM settings WHERE key = 'cleanup_retention_mode'")
            row = cursor.fetchone()
            retention_mode = row["value"] if row else "7"

        if retention_mode == "never":
            conn.close()
            return {
                "status": "success",
                "files_deleted": 0,
                "bytes_freed": 0,
                "mb_freed": 0,
                "cleaned_videos": 0,
                "message": "Chế độ không bao giờ tự động xóa file đang được chọn"
            }

        if custom_days is None:
            cursor.execute("SELECT value FROM settings WHERE key = 'cleanup_custom_days'")
            row = cursor.fetchone()
            custom_days = int(row["value"]) if (row and str(row["value"]).isdigit()) else 7

        if retention_mode in ("0", "immediate"):
            target_days = 0
        elif retention_mode == "custom":
            target_days = max(1, int(custom_days))
        else:
            try:
                target_days = int(retention_mode)
            except Exception:
                target_days = 7

        cursor.execute('''
            SELECT v.id as video_id, MAX(ut.uploaded_at) as uploaded_at,
                   v.download_path, v.rendered_path, v.title
            FROM videos v
            JOIN upload_tasks ut ON ut.video_id = v.id
            WHERE ut.status = 'completed'
              AND ut.uploaded_at IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM upload_tasks ut2
                  WHERE ut2.video_id = v.id
                    AND ut2.status IN ('pending', 'queued', 'processing', 'retry')
              )
              AND (
                (v.download_path IS NOT NULL AND v.download_path != '')
                OR
                (v.rendered_path IS NOT NULL AND v.rendered_path != '')
              )
            GROUP BY v.id
        ''')
        tasks = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    files_deleted = 0
    bytes_freed = 0
    cleaned_video_ids = set()
    now = datetime.now()

    for t in tasks:
        uploaded_at_str = t["uploaded_at"]
        try:
            cleaned_str = str(uploaded_at_str).replace("T", " ").replace("Z", "")[:19]
            task_time = datetime.strptime(cleaned_str, "%Y-%m-%d %H:%M:%S")
        except Exception:
            task_time = now

        age_seconds = (now - task_time).total_seconds()
        threshold_seconds = target_days * 86400

        if age_seconds >= threshold_seconds:
            v_id = t["video_id"]
            dp = t.get("download_path")
            rp = t.get("rendered_path")
            removed_any = False

            if dp and os.path.exists(dp):
                try:
                    bytes_freed += os.path.getsize(dp)
                    os.remove(dp)
                    files_deleted += 1
                    removed_any = True
                except Exception:
                    pass

            if rp and os.path.exists(rp):
                try:
                    bytes_freed += os.path.getsize(rp)
                    os.remove(rp)
                    files_deleted += 1
                    removed_any = True
                except Exception:
                    pass

            if removed_any or (dp and not os.path.exists(dp)) or (rp and not os.path.exists(rp)):
                cleaned_video_ids.add(v_id)

    if cleaned_video_ids:
        w_conn = get_connection()
        try:
            w_cur = w_conn.cursor()
            w_cur.executemany(
                "UPDATE videos SET download_path = '', rendered_path = '' WHERE id = ?",
                [(vid,) for vid in cleaned_video_ids],
            )
            w_conn.commit()
        finally:
            w_conn.close()

    mb_freed = round(bytes_freed / (1024 * 1024), 2)
    if files_deleted > 0:
        log_event("INFO", f"[CLEANUP] Đã giải phóng {mb_freed} MB ({files_deleted} file mp4) từ {len(cleaned_video_ids)} video đã đăng (> {target_days} ngày).")

    # Dọn dẹp log theo ngày cũ hơn 30 ngày
    try:
        from backend.logger import cleanup_old_daily_logs
        cleanup_old_daily_logs(retention_days=30)
    except Exception:
        pass

    return {
        "status": "success",
        "files_deleted": files_deleted,
        "bytes_freed": bytes_freed,
        "mb_freed": mb_freed,
        "cleaned_videos": len(cleaned_video_ids),
        "target_days": target_days
    }

@app.get("/api/settings/cleanup")
def get_cleanup_settings():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM settings WHERE key IN ('cleanup_retention_mode', 'cleanup_custom_days')")
        db_settings = dict(cursor.fetchall())
        conn.close()
    finally:
        conn.close()
    return {
        "status": "success",
        "retention_mode": db_settings.get("cleanup_retention_mode", "7"),
        "custom_days": int(db_settings.get("cleanup_custom_days", 7))
    }

@app.post("/api/settings/cleanup")
def save_cleanup_settings(req: CleanupSettingsRequest):
    if req.custom_days is not None and (req.custom_days < 1 or req.custom_days > 3650):
        raise HTTPException(status_code=400, detail="Số ngày dọn dẹp tùy chỉnh phải từ 1 đến 3650 ngày!")
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('cleanup_retention_mode', ?)", (req.retention_mode,))
        if req.custom_days is not None:
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('cleanup_custom_days', ?)", (str(req.custom_days),))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", f"Đã lưu chính sách dọn dẹp ổ đĩa: Chế độ '{req.retention_mode}' ({req.custom_days} ngày).")
    return {"status": "success", "message": "Đã lưu chính sách dọn dẹp ổ đĩa thành công"}

@app.post("/api/pipeline/cleanup-uploaded")
def trigger_pipeline_cleanup(req: Optional[TriggerCleanupRequest] = None):
    mode = req.mode if req else None
    days = req.custom_days if req else None
    res = cleanup_uploaded_files(retention_mode=mode, custom_days=days)
    return res

@app.get("/api/settings/download-filter")
def get_download_filter_settings():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM settings WHERE key IN ('download_min_duration', 'download_max_duration', 'download_include_shorts', 'download_include_longform')")
        db_s = dict(cursor.fetchall())
        conn.close()
    finally:
        conn.close()
    return {
        "status": "success",
        "min_video_duration": int(db_s.get("download_min_duration", 180)),
        "max_video_duration": int(db_s.get("download_max_duration", 3600)),
        "include_shorts": db_s.get("download_include_shorts", "1") == "1",
        "include_longform": db_s.get("download_include_longform", "0") == "1",
    }

@app.post("/api/settings/download-filter")
def save_download_filter_settings(req: DownloadFilterSettingsRequest):
    if not req.include_shorts and not req.include_longform:
        raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một loại video: Shorts hoặc Video dài!")
    if req.min_video_duration < 0:
        raise HTTPException(status_code=400, detail="Thời lượng tối thiểu không thể là số âm!")
    if req.max_video_duration <= req.min_video_duration:
        raise HTTPException(status_code=400, detail="Thời lượng tối đa phải lớn hơn thời lượng tối thiểu!")
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('download_min_duration', ?)", (str(req.min_video_duration),))
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('download_max_duration', ?)", (str(req.max_video_duration),))
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('download_include_shorts', ?)", ("1" if req.include_shorts else "0",))
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('download_include_longform', ?)", ("1" if req.include_longform else "0",))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", f"Đã lưu bộ lọc tải video: shorts={req.include_shorts}, longform={req.include_longform}, min={req.min_video_duration}s, max={req.max_video_duration}s")
    return {"status": "success", "message": "Đã lưu bộ lọc thời lượng video thành công"}

# --- Auto Campaigns API ---
@app.get("/api/campaigns")
def list_campaigns():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT cp.*,
                   COALESCE(c.display_name, c.title, cp.channel_id) as channel_name,
                   gp.name as gpm_profile_name,
                   gp.tiktok_username
            FROM campaigns cp
            LEFT JOIN channels c ON cp.channel_id = c.channel_id
            LEFT JOIN gpm_profiles gp ON cp.gpm_profile_id = gp.id
            ORDER BY cp.id DESC
        ''')
        rows = [dict(r) for r in cursor.fetchall()]
        cursor.execute("SELECT key, value FROM settings WHERE key IN ('default_download_dir', 'default_render_dir')")
        s_map = dict(cursor.fetchall())
        conn.close()
    finally:
        conn.close()

    appdata_dl = str(DEFAULT_DOWNLOADS_DIR).replace("\\", "/")
    appdata_rd = str(DEFAULT_RENDERED_DIR).replace("\\", "/")
    global_dl = (s_map.get("default_download_dir") or appdata_dl).replace("\\", "/")
    global_rd = (s_map.get("default_render_dir") or appdata_rd).replace("\\", "/")

    for r in rows:
        # Parse channel_ids
        ch_list = []
        if r.get("channel_ids"):
            try:
                ch_list = json.loads(r["channel_ids"])
            except Exception:
                ch_list = [r["channel_id"]] if r.get("channel_id") else []
        elif r.get("channel_id"):
            ch_list = [r["channel_id"]]
        r["channel_ids_list"] = ch_list
        r["channel_count"] = len(ch_list)

        # Parse gpm_profile_ids
        gpm_list = []
        if r.get("gpm_profile_ids"):
            try:
                gpm_list = json.loads(r["gpm_profile_ids"])
            except Exception:
                gpm_list = [r["gpm_profile_id"]] if r.get("gpm_profile_id") else []
        elif r.get("gpm_profile_id"):
            gpm_list = [r["gpm_profile_id"]]
        r["gpm_profile_ids_list"] = gpm_list
        r["gpm_count"] = len(gpm_list)

        # Tự động trỏ về thư mục mặc định toàn cục trừ khi người dùng đã tùy chỉnh thư mục riêng
        raw_dl = (r.get("download_dir") or "").strip()
        if not raw_dl or raw_dl in ("data/downloads", str(DOWNLOADS_DIR), "default"):
            r["download_dir"] = global_dl
            r["is_custom_download_dir"] = False
        else:
            r["is_custom_download_dir"] = True

        raw_rd = (r.get("render_dir") or "").strip()
        if not raw_rd or raw_rd in ("data/rendered", str(RENDERED_DIR), "default"):
            r["render_dir"] = global_rd
            r["is_custom_render_dir"] = False
        else:
            r["is_custom_render_dir"] = True
    return rows

def sanitize_campaign_schedule(raw_str: Optional[str]) -> str:
    """Kiểm tra và chuẩn hóa khung giờ đăng bài HH:MM"""
    if not raw_str:
        return "11:30, 18:00, 20:30"
    valid_slots = []
    for part in str(raw_str).split(","):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^([0-1]?[0-9]|2[0-3]):([0-5][0-9])$", part)
        if m:
            h, m_val = int(m.group(1)), int(m.group(2))
            valid_slots.append(f"{h:02d}:{m_val:02d}")
    if not valid_slots:
        return "11:30, 18:00, 20:30"
    seen = set()
    clean = []
    for s in valid_slots:
        if s not in seen:
            seen.add(s)
            clean.append(s)
    return ", ".join(clean)

@app.post("/api/campaigns")
def create_campaign(req: CreateCampaignRequest):
    check_active_license("Tạo & Kích Hoạt Chiến Dịch")
    if not req.name or not req.name.strip():
        raise HTTPException(status_code=400, detail="Tên chiến dịch không được để trống!")
    source_mode = "youtube"
    local_folder = ""
    is_warmup_only = (req.warmup_only == 1)
    ch_ids = req.channel_ids if req.channel_ids else ([req.channel_id] if req.channel_id else [])
    gpm_ids = req.gpm_profile_ids if req.gpm_profile_ids else ([req.gpm_profile_id] if req.gpm_profile_id else [])

    if is_warmup_only:
        ch_ids = []  # Chế độ thuần warm-up nuôi nick: không cần kênh YouTube
        if not gpm_ids:
            raise HTTPException(status_code=400, detail="Chế độ Chỉ Warm-up (Nuôi Nick) yêu cầu chọn ít nhất một Profile GPM!")
    else:
        if not ch_ids:
            raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một kênh YouTube nguồn!")
        if (req.auto_upload is None or req.auto_upload != 0) and not gpm_ids:
            raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một Profile GPMLogin đích (hoặc bỏ chọn 'Tự động tải lên TikTok' nếu chỉ muốn render video)!")
    if req.min_video_duration is not None and req.max_video_duration is not None:
        if req.min_video_duration >= req.max_video_duration:
            raise HTTPException(status_code=400, detail="Thời lượng cắt tối thiểu phải nhỏ hơn thời lượng tối đa!")
    if req.clips_per_video is not None and (req.clips_per_video < 1 or req.clips_per_video > 20):
        raise HTTPException(status_code=400, detail="Số đoạn cắt mỗi video phải từ 1 đến 20!")
    if req.bgm_volume is not None and (req.bgm_volume < 0.0 or req.bgm_volume > 1.0):
        raise HTTPException(status_code=400, detail="Âm lượng nhạc nền BGM phải từ 0.0 đến 1.0!")

    conn = get_connection()
    try:
        cursor = conn.cursor()

        # Kiểm tra xem kênh YouTube hoặc Profile đã được dùng trong chiến dịch đang tồn tại hay chưa
        cursor.execute("SELECT id, name, channel_id, channel_ids, gpm_profile_id, gpm_profile_ids, warmup_only FROM campaigns")
        for row in cursor.fetchall():
            r_name = row["name"] or f"Chiến dịch #{row['id']}"
            # Check channels (chỉ khi không phải warmup-only)
            if not is_warmup_only:
                r_chs = []
                if row["channel_ids"]:
                    try:
                        r_chs = json.loads(row["channel_ids"])
                    except Exception:
                        r_chs = [row["channel_id"]] if row["channel_id"] else []
                elif row["channel_id"]:
                    r_chs = [row["channel_id"]]
                r_chs_clean = [str(x).strip() for x in r_chs if x]
                for ch in ch_ids:
                    if ch and str(ch).strip() in r_chs_clean:
                        conn.close()
                        raise HTTPException(status_code=400, detail=f"Kênh YouTube '{ch}' đã được gán vào '{r_name}'. Vui lòng chọn kênh khác hoặc xóa chiến dịch cũ để sử dụng lại!")

            # Check GPM profiles
            r_gpms = []
            if row["gpm_profile_ids"]:
                try:
                    r_gpms = json.loads(row["gpm_profile_ids"])
                except Exception:
                    r_gpms = [row["gpm_profile_id"]] if row["gpm_profile_id"] else []
            elif row["gpm_profile_id"]:
                r_gpms = [row["gpm_profile_id"]]
            r_gpms_clean = [str(x).strip() for x in r_gpms if x is not None]
            for gp in gpm_ids:
                if gp is not None and str(gp).strip() in r_gpms_clean:
                    conn.close()
                    raise HTTPException(status_code=400, detail=f"Tài khoản profile #{gp} đã được gán vào '{r_name}'. Vui lòng chọn profile khác hoặc xóa chiến dịch cũ để sử dụng lại!")

        main_ch = ch_ids[0] if ch_ids else ""
        main_gpm = gpm_ids[0] if gpm_ids else None

        # Validate daily_limit: can't be smaller than 1 and must be positive integer
        safe_daily_limit = max(1, int(req.daily_limit or 1))
        safe_schedule = sanitize_campaign_schedule(req.post_schedule)

        cursor.execute('''
            INSERT INTO campaigns (
                name, source_mode, local_folder_path, target_platforms, youtube_profile_ids, facebook_profile_ids,
                channel_id, gpm_profile_id, channel_ids, gpm_profile_ids,
                distribution_mode, download_dir, render_dir, subtitle_enabled,
                subtitle_style, aspect_ratio, preset_name, video_duration,
                speed_factor, flip_horizontal, daily_limit, post_schedule,
                post_frequency, post_interval_days, post_days_of_week,
                random_delay_minutes, warmup_mode, ai_provider, ai_model,
                min_video_duration, max_video_duration, add_part_label, clips_per_video,
                bgm_folder, bgm_volume, is_active, min_post_interval_minutes,
                include_shorts, include_longform, shorts_keep_original, disable_subtitle_for_shorts, subtitle_position,
                auto_engagement_enabled, auto_pin_comment, pin_comment_delay_mins,
                auto_reply_comments, reply_comments_delay_mins,
                narration_enabled, narration_language, voice_gender, narration_style, disable_narration_for_shorts, keep_original_script_for_shorts, ken_burns_enabled, endcard_enabled, use_ai_images, image_style, visual_source, ai_image_model, ai_video_model, stock_provider, auto_upload,
                tts_engine, elevenlabs_voice_id, elevenlabs_model,
                split_source_type, split_folder, split_keywords, split_provider,
                warmup_only, warmup_duration_mins,
                filter_min_views_enabled, filter_min_views, filter_max_age_days_enabled, filter_max_age_days
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            req.name,
            source_mode,
            local_folder,
            req.target_platforms or 'tiktok',
            req.youtube_profile_ids or '',
            req.facebook_profile_ids or '',
            main_ch,
            main_gpm,
            json.dumps(ch_ids),
            json.dumps(gpm_ids),
            req.distribution_mode or 'round_robin',
            req.download_dir or '',
            req.render_dir or '',
            1 if req.subtitle_enabled else 0,
            req.subtitle_style or 'karaoke_yellow',
            req.aspect_ratio or '9:16_blur',
            req.preset_name or 'TikTok Beta Chuẩn 9:16',
            req.video_duration or 65,
            req.speed_factor or 1.03,
            1 if req.flip_horizontal else 0,
            safe_daily_limit,
            safe_schedule,
            req.post_frequency or 'daily',
            req.post_interval_days or 1,
            req.post_days_of_week or 'mon,tue,wed,thu,fri,sat,sun',
            req.random_delay_minutes if req.random_delay_minutes is not None else 10,
            1 if req.warmup_mode else 0,
            req.ai_provider or 'default',
            req.ai_model or 'default',
            req.min_video_duration,
            req.max_video_duration,
            1 if req.add_part_label != 0 else 0,
            req.clips_per_video or 3,
            req.bgm_folder or '',
            float(req.bgm_volume) if req.bgm_volume is not None else 0.15,
            1 if req.is_active else 0,
            req.min_post_interval_minutes,
            1 if req.include_shorts != 0 else 0,
            1 if req.include_longform != 0 else 0,
            1 if req.shorts_keep_original is None or req.shorts_keep_original != 0 else 0,
            1 if req.disable_subtitle_for_shorts else 0,
            req.subtitle_position or 'center',
            0,  # Engagement bot removed
            1 if req.auto_pin_comment != 0 else 0,
            req.pin_comment_delay_mins or 3,
            1 if req.auto_reply_comments != 0 else 0,
            req.reply_comments_delay_mins or 20,
            1 if req.narration_enabled else 0,
            req.narration_language or "original",
            req.voice_gender or "male",
            req.narration_style or "giat_gan",
            1 if req.disable_narration_for_shorts is None or req.disable_narration_for_shorts else 0,
            1 if req.keep_original_script_for_shorts is None or req.keep_original_script_for_shorts else 0,
            1 if req.ken_burns_enabled is None or req.ken_burns_enabled else 0,
            1 if req.endcard_enabled is None or req.endcard_enabled else 0,
            1 if req.use_ai_images else 0,
            req.image_style or 'cinematic',
            req.visual_source or 'ai',
            req.ai_image_model or 'flux',
            req.ai_video_model or 'fal_ltx',
            req.stock_provider or 'all',
            1 if (req.auto_upload is None or req.auto_upload != 0) else 0,
            req.tts_engine or 'edge-tts',
            req.elevenlabs_voice_id or None,
            req.elevenlabs_model or 'eleven_multilingual_v2',
            req.split_source_type or 'local',
            req.split_folder or 'data/gameplay',
            req.split_keywords or 'minecraft parkour, satisfying asmr, subway surfers',
            req.split_provider or 'all',
            1 if req.warmup_only else 0,
            req.warmup_duration_mins or 10,
            1 if req.filter_min_views_enabled else 0,
            max(0, int(req.filter_min_views)) if req.filter_min_views is not None else 5000,
            1 if req.filter_max_age_days_enabled else 0,
            max(1, int(req.filter_max_age_days)) if req.filter_max_age_days is not None else 5
        ))
        campaign_id = cursor.lastrowid
        # Persist last used download/render dirs in settings table for future campaigns
        if req.download_dir:
            clean_dl = req.download_dir.strip().replace("\\", "/")
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_download_dir', ?)", (clean_dl,))
            try:
                os.makedirs(clean_dl, exist_ok=True)
            except Exception:
                pass
        if req.render_dir:
            clean_rd = req.render_dir.strip().replace("\\", "/")
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_render_dir', ?)", (clean_rd,))
            try:
                os.makedirs(clean_rd, exist_ok=True)
            except Exception:
                pass
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_campaign_event(campaign_id, "INFO", "system", f"Khởi tạo chiến dịch: '{req.name}' ({len(ch_ids)} kênh -> {len(gpm_ids)} nick GPM)")
    return {"status": "success", "id": campaign_id, "channels_count": len(ch_ids), "profiles_count": len(gpm_ids)}

@app.get("/api/campaigns/{campaign_id}")
def get_campaign(campaign_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT cp.*,
                   COALESCE(c.display_name, c.title, cp.channel_id) as channel_name,
                   gp.name as gpm_profile_name,
                   gp.tiktok_username
            FROM campaigns cp
            LEFT JOIN channels c ON cp.channel_id = c.channel_id
            LEFT JOIN gpm_profiles gp ON cp.gpm_profile_id = gp.id
            WHERE cp.id = ?
        ''', (campaign_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")
    r = dict(row)
    # Parse channels & gpms
    ch_list = []
    if r.get("channel_ids"):
        try:
            ch_list = json.loads(r["channel_ids"])
        except Exception:
            ch_list = [r["channel_id"]] if r.get("channel_id") else []
    elif r.get("channel_id"):
        ch_list = [r["channel_id"]]
    r["channel_ids_list"] = ch_list

    gpm_list = []
    if r.get("gpm_profile_ids"):
        try:
            gpm_list = json.loads(r["gpm_profile_ids"])
        except Exception:
            gpm_list = [r["gpm_profile_id"]] if r.get("gpm_profile_id") else []
    elif r.get("gpm_profile_id"):
        gpm_list = [r["gpm_profile_id"]]
    r["gpm_profile_ids_list"] = gpm_list

    # Lấy cấu hình thư mục mặc định toàn cục
    try:
        conn_s = get_connection()
        try:
            cur_s = conn_s.cursor()
            cur_s.execute("SELECT key, value FROM settings WHERE key IN ('default_download_dir', 'default_render_dir')")
            s_map = dict(cur_s.fetchall())
            conn_s.close()
        finally:
            conn_s.close()
    except Exception:
        s_map = {}

    appdata_dl = str(DEFAULT_DOWNLOADS_DIR).replace("\\", "/")
    appdata_rd = str(DEFAULT_RENDERED_DIR).replace("\\", "/")
    global_dl = (s_map.get("default_download_dir") or appdata_dl).replace("\\", "/")
    global_rd = (s_map.get("default_render_dir") or appdata_rd).replace("\\", "/")

    raw_dl = (r.get("download_dir") or "").strip()
    if not raw_dl or raw_dl in ("data/downloads", str(DOWNLOADS_DIR), "default"):
        r["download_dir"] = global_dl
        r["is_custom_download_dir"] = False
    else:
        r["is_custom_download_dir"] = True

    raw_rd = (r.get("render_dir") or "").strip()
    if not raw_rd or raw_rd in ("data/rendered", str(RENDERED_DIR), "default"):
        r["render_dir"] = global_rd
        r["is_custom_render_dir"] = False
    else:
        r["is_custom_render_dir"] = True

    return r

@app.put("/api/campaigns/{campaign_id}")
def update_campaign(campaign_id: int, req: CreateCampaignRequest, bg_tasks: BackgroundTasks = None):
    check_active_license("Chỉnh Sửa Chiến Dịch")
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM campaigns WHERE id = ?", (campaign_id,))
        existing = cursor.fetchone()
        if not existing:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch để cập nhật")

        if not req.name or not req.name.strip():
            conn.close()
            raise HTTPException(status_code=400, detail="Tên chiến dịch không được để trống!")
        source_mode = "youtube"
        local_folder = ""
        is_warmup_only = (req.warmup_only == 1)
        ch_ids = req.channel_ids if req.channel_ids else ([req.channel_id] if req.channel_id else [])
        gpm_ids = req.gpm_profile_ids if req.gpm_profile_ids else ([req.gpm_profile_id] if req.gpm_profile_id else [])

        if is_warmup_only:
            ch_ids = []  # Chế độ thuần warm-up nuôi nick: không cần kênh YouTube
            if not gpm_ids:
                conn.close()
                raise HTTPException(status_code=400, detail="Chế độ Chỉ Warm-up (Nuôi Nick) yêu cầu chọn ít nhất một Profile GPM!")
        else:
            if not ch_ids:
                conn.close()
                raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một kênh YouTube nguồn!")
            if (req.auto_upload is None or req.auto_upload != 0) and not gpm_ids:
                conn.close()
                raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một Profile GPMLogin đích (hoặc bỏ chọn 'Tự động tải lên TikTok' nếu chỉ muốn render video)!")
        if req.min_video_duration is not None and req.max_video_duration is not None:
            if req.min_video_duration >= req.max_video_duration:
                conn.close()
                raise HTTPException(status_code=400, detail="Thời lượng cắt tối thiểu phải nhỏ hơn thời lượng tối đa!")
        if req.clips_per_video is not None and (req.clips_per_video < 1 or req.clips_per_video > 20):
            conn.close()
            raise HTTPException(status_code=400, detail="Số đoạn cắt mỗi video phải từ 1 đến 20!")
        if req.bgm_volume is not None and (req.bgm_volume < 0.0 or req.bgm_volume > 1.0):
            conn.close()
            raise HTTPException(status_code=400, detail="Âm lượng nhạc nền BGM phải từ 0.0 đến 1.0!")

        # Kiểm tra xem kênh YouTube hoặc Profile đã được dùng trong chiến dịch khác hay chưa
        cursor.execute("SELECT id, name, channel_id, channel_ids, gpm_profile_id, gpm_profile_ids FROM campaigns WHERE id != ?", (campaign_id,))
        for row in cursor.fetchall():
            r_name = row["name"] or f"Chiến dịch #{row['id']}"
            # Check channels
            if not is_warmup_only:
                r_chs = []
                if row["channel_ids"]:
                    try:
                        r_chs = json.loads(row["channel_ids"])
                    except Exception:
                        r_chs = [row["channel_id"]] if row["channel_id"] else []
                elif row["channel_id"]:
                    r_chs = [row["channel_id"]]
                r_chs_clean = [str(x).strip() for x in r_chs if x]
                for ch in ch_ids:
                    if ch and str(ch).strip() in r_chs_clean:
                        conn.close()
                        raise HTTPException(status_code=400, detail=f"Kênh YouTube '{ch}' đã được gán vào '{r_name}'. Vui lòng chọn kênh khác hoặc xóa chiến dịch cũ để sử dụng lại!")

            # Check GPM profiles
            r_gpms = []
            if row["gpm_profile_ids"]:
                try:
                    r_gpms = json.loads(row["gpm_profile_ids"])
                except Exception:
                    r_gpms = [row["gpm_profile_id"]] if row["gpm_profile_id"] else []
            elif row["gpm_profile_id"]:
                r_gpms = [row["gpm_profile_id"]]
            r_gpms_clean = [str(x).strip() for x in r_gpms if x is not None]
            for gp in gpm_ids:
                if gp is not None and str(gp).strip() in r_gpms_clean:
                    conn.close()
                    raise HTTPException(status_code=400, detail=f"Tài khoản profile #{gp} đã được gán vào '{r_name}'. Vui lòng chọn profile khác hoặc xóa chiến dịch cũ để sử dụng lại!")

        main_ch = ch_ids[0] if ch_ids else ""
        main_gpm = gpm_ids[0] if gpm_ids else None

        # Validate daily_limit: can't be smaller than 1 and must be positive integer
        safe_daily_limit = max(1, int(req.daily_limit or 1))
        safe_schedule = sanitize_campaign_schedule(req.post_schedule)

        cursor.execute('''
            UPDATE campaigns SET
                name = ?,
                source_mode = ?,
                local_folder_path = ?,
                target_platforms = ?,
                youtube_profile_ids = ?,
                facebook_profile_ids = ?,
                channel_id = ?,
                gpm_profile_id = ?,
                channel_ids = ?,
                gpm_profile_ids = ?,
                distribution_mode = ?,
                download_dir = ?,
                render_dir = ?,
                subtitle_enabled = ?,
                subtitle_style = ?,
                aspect_ratio = ?,
                preset_name = ?,
                video_duration = ?,
                speed_factor = ?,
                flip_horizontal = ?,
                daily_limit = ?,
                post_schedule = ?,
                post_frequency = ?,
                post_interval_days = ?,
                post_days_of_week = ?,
                random_delay_minutes = ?,
                warmup_mode = ?,
                ai_provider = ?,
                ai_model = ?,
                min_video_duration = ?,
                max_video_duration = ?,
                add_part_label = ?,
                clips_per_video = ?,
                bgm_folder = ?,
                bgm_volume = ?,
                min_post_interval_minutes = ?,
                include_shorts = ?,
                include_longform = ?,
                shorts_keep_original = ?,
                disable_subtitle_for_shorts = ?,
                subtitle_position = ?,
                auto_engagement_enabled = ?,
                auto_pin_comment = ?,
                pin_comment_delay_mins = ?,
                auto_reply_comments = ?,
                reply_comments_delay_mins = ?,
                narration_enabled = ?,
                narration_language = ?,
                voice_gender = ?,
                narration_style = ?,
                disable_narration_for_shorts = ?,
                keep_original_script_for_shorts = ?,
                ken_burns_enabled = ?,
                endcard_enabled = ?,
                use_ai_images = ?,
                image_style = ?,
                visual_source = ?,
                ai_image_model = ?,
                ai_video_model = ?,
                stock_provider = ?,
                auto_upload = ?,
                tts_engine = ?,
                elevenlabs_voice_id = ?,
                elevenlabs_model = ?,
                split_source_type = ?,
                split_folder = ?,
                split_keywords = ?,
                split_provider = ?,
                warmup_only = ?,
                warmup_duration_mins = ?,
                filter_min_views_enabled = ?,
                filter_min_views = ?,
                filter_max_age_days_enabled = ?,
                filter_max_age_days = ?
            WHERE id = ?
        ''', (
            req.name,
            source_mode,
            local_folder,
            req.target_platforms or "tiktok",
            req.youtube_profile_ids or "",
            req.facebook_profile_ids or "",
            main_ch,
            main_gpm,
            json.dumps(ch_ids),
            json.dumps(gpm_ids),
            req.distribution_mode or 'round_robin',
            req.download_dir or '',
            req.render_dir or '',
            1 if req.subtitle_enabled else 0,
            req.subtitle_style or 'karaoke_yellow',
            req.aspect_ratio or '9:16_blur',
            req.preset_name or 'TikTok Beta Chuẩn 9:16',
            req.video_duration or 65,
            req.speed_factor or 1.03,
            1 if req.flip_horizontal else 0,
            safe_daily_limit,
            safe_schedule,
            req.post_frequency or 'daily',
            req.post_interval_days or 1,
            req.post_days_of_week or 'mon,tue,wed,thu,fri,sat,sun',
            req.random_delay_minutes if req.random_delay_minutes is not None else 10,
            1 if req.warmup_mode else 0,
            req.ai_provider or 'default',
            req.ai_model or 'default',
            req.min_video_duration,
            req.max_video_duration,
            1 if req.add_part_label != 0 else 0,
            req.clips_per_video or 3,
            req.bgm_folder or '',
            float(req.bgm_volume) if req.bgm_volume is not None else 0.15,
            req.min_post_interval_minutes,
            1 if req.include_shorts != 0 else 0,
            1 if req.include_longform != 0 else 0,
            1 if req.shorts_keep_original is None or req.shorts_keep_original != 0 else 0,
            1 if req.disable_subtitle_for_shorts else 0,
            req.subtitle_position or 'center',
            0,  # Engagement bot removed
            1 if req.auto_pin_comment != 0 else 0,
            req.pin_comment_delay_mins or 3,
            1 if req.auto_reply_comments != 0 else 0,
            req.reply_comments_delay_mins or 20,
            1 if req.narration_enabled else 0,
            req.narration_language or "original",
            req.voice_gender or "male",
            req.narration_style or "giat_gan",
            1 if req.disable_narration_for_shorts is None or req.disable_narration_for_shorts else 0,
            1 if req.keep_original_script_for_shorts is None or req.keep_original_script_for_shorts else 0,
            1 if req.ken_burns_enabled is None or req.ken_burns_enabled else 0,
            1 if req.endcard_enabled is None or req.endcard_enabled else 0,
            1 if req.use_ai_images else 0,
            req.image_style or 'cinematic',
            req.visual_source or 'ai',
            req.ai_image_model or 'flux',
            req.ai_video_model or 'fal_ltx',
            req.stock_provider or 'all',
            1 if (req.auto_upload is None or req.auto_upload != 0) else 0,
            req.tts_engine or 'edge-tts',
            req.elevenlabs_voice_id or None,
            req.elevenlabs_model or 'eleven_multilingual_v2',
            req.split_source_type or 'local',
            req.split_folder or 'data/gameplay',
            req.split_keywords or 'minecraft parkour, satisfying asmr, subway surfers',
            req.split_provider or 'all',
            1 if req.warmup_only else 0,
            req.warmup_duration_mins or 10,
            1 if req.filter_min_views_enabled else 0,
            max(0, int(req.filter_min_views)) if req.filter_min_views is not None else 5000,
            1 if req.filter_max_age_days_enabled else 0,
            max(1, int(req.filter_max_age_days)) if req.filter_max_age_days is not None else 5,
            campaign_id
        ))
        if req.download_dir:
            clean_dl = req.download_dir.strip().replace("\\", "/")
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_download_dir', ?)", (clean_dl,))
            try:
                os.makedirs(clean_dl, exist_ok=True)
            except Exception:
                pass
        if req.render_dir:
            clean_rd = req.render_dir.strip().replace("\\", "/")
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_render_dir', ?)", (clean_rd,))
            try:
                os.makedirs(clean_rd, exist_ok=True)
            except Exception:
                pass
        conn.commit()
        # Đọc lại cấu hình chiến dịch vừa lưu để tự động bù kho nếu đang bật auto_upload
        cursor.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
        updated_camp_row = cursor.fetchone()
        updated_camp = dict(updated_camp_row) if updated_camp_row else None
        conn.close()
    finally:
        conn.close()
    log_campaign_event(campaign_id, "INFO", "system", f"Đã cập nhật chiến dịch: '{req.name}' ({len(ch_ids)} kênh -> {len(gpm_ids)} nick GPM)")
    if not is_warmup_only or (updated_camp and updated_camp.get("is_active") == 0):
        try:
            scheduler.cancel_campaign_warmup(campaign_id)
        except Exception:
            pass

    if bg_tasks is not None and updated_camp and updated_camp.get("is_active") == 1 and updated_camp.get("auto_upload", 1) != 0 and not is_warmup_only:
        def _auto_fill_after_update(camp_dict: dict):
            try:
                from backend.modules.distributor import distributor
                cnt = distributor.distribute_campaign_backlog(camp_dict)
                if cnt > 0:
                    log_event("INFO", f"[CAMPAIGN UPDATE] Chiến dịch '{camp_dict.get('name')}': Đã tự động bù {cnt} video từ kho vào các khung giờ mới.")
            except Exception:
                pass
        bg_tasks.add_task(_auto_fill_after_update, updated_camp)

    return {"status": "success", "message": "Đã lưu thay đổi chiến dịch thành công"}

@app.post("/api/campaigns/{campaign_id}/warmup-now")
def trigger_campaign_warmup_now(campaign_id: int, bg_tasks: BackgroundTasks):
    """Kích hoạt ngay một phiên lướt feed TikTok nuôi nick (Pure Warm-up) cho chiến dịch"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, gpm_profile_ids, gpm_profile_id, warmup_duration_mins FROM campaigns WHERE id = ?", (campaign_id,))
        camp = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not camp:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")

    gpm_ids = []
    if camp["gpm_profile_ids"]:
        try:
            loaded = json.loads(camp["gpm_profile_ids"])
            if isinstance(loaded, list):
                gpm_ids = [int(x) for x in loaded if x]
        except Exception:
            pass
    if not gpm_ids and camp["gpm_profile_id"]:
        gpm_ids = [int(camp["gpm_profile_id"])]

    if not gpm_ids:
        raise HTTPException(status_code=400, detail="Chiến dịch này chưa được gán Profile GPM nào để nuôi nick!")

    duration = float(camp["warmup_duration_mins"] or 10.0)

    def _run():
        from backend.scheduler import scheduler
        scheduler._run_campaign_warmup_session(camp["id"], camp["name"], gpm_ids, duration)

    bg_tasks.add_task(_run)
    return {
        "status": "success",
        "message": f"Đã bắt đầu phiên lướt TikTok nuôi nick ({duration:.0f} phút) cho {len(gpm_ids)} profiles trong nền!"
    }

@app.get("/api/campaigns/{campaign_id}/logs")
def get_campaign_logs(campaign_id: int):
    check_active_license("Xem Nhật Ký Chiến Dịch")
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
        camp = cursor.fetchone()
        if not camp:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")
        camp = dict(camp)
    
        # Lấy logs từ bảng campaign_logs
        cursor.execute("SELECT * FROM campaign_logs WHERE campaign_id = ? ORDER BY id DESC LIMIT 100", (campaign_id,))
        c_logs = [dict(r) for r in cursor.fetchall()]

        # Parse channels & GPM profiles
        ch_ids = []
        try:
            ch_ids = json.loads(camp.get("channel_ids") or "[]")
        except Exception:
            if camp.get("channel_id"): ch_ids = [camp["channel_id"]]
    
        gpm_ids = []
        try:
            gpm_ids = json.loads(camp.get("gpm_profile_ids") or "[]")
        except Exception:
            if camp.get("gpm_profile_id"): gpm_ids = [camp["gpm_profile_id"]]

        # Thống kê video liên quan đến các kênh của chiến dịch này (an toàn cho hàng ngàn kênh)
        total_videos = 0
        downloaded_videos = 0
        rendered_videos = 0
        if ch_ids:
            for i in range(0, len(ch_ids), 400):
                chunk = ch_ids[i:i + 400]
                ph = ",".join("?" for _ in chunk)
                cursor.execute(f'''
                    SELECT 
                        COUNT(*),
                        COALESCE(SUM(CASE WHEN download_path IS NOT NULL AND download_path != '' THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN rendered_path IS NOT NULL AND rendered_path != '' THEN 1 ELSE 0 END), 0)
                    FROM videos WHERE channel_id IN ({ph})
                ''', tuple(chunk))
                row = cursor.fetchone()
                if row:
                    total_videos += row[0] or 0
                    downloaded_videos += row[1] or 0
                    rendered_videos += row[2] or 0

        # Thống kê upload tasks của các profile GPM trong chiến dịch này (an toàn cho hàng ngàn profile)
        queued_tasks = 0
        completed_tasks = 0
        failed_tasks = 0
        if gpm_ids:
            for i in range(0, len(gpm_ids), 400):
                chunk = gpm_ids[i:i + 400]
                g_ph = ",".join("?" for _ in chunk)
                cursor.execute(f'''
                    SELECT 
                        COALESCE(SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0)
                    FROM upload_tasks WHERE gpm_profile_id IN ({g_ph})
                ''', tuple(chunk))
                row = cursor.fetchone()
                if row:
                    queued_tasks += row[0] or 0
                    completed_tasks += row[1] or 0
                    failed_tasks += row[2] or 0

        # Danh sách tất cả kênh nguồn được gán vào chiến dịch này
        assigned_channels = []
        if ch_ids:
            c_chunk = ch_ids[:400]
            c_ph = ",".join("?" for _ in c_chunk)
            cursor.execute(f'''
                SELECT channel_id, 
                       COALESCE(NULLIF(TRIM(display_name), ''), NULLIF(TRIM(title), ''), channel_id) as channel_name,
                       title
                FROM channels 
                WHERE channel_id IN ({c_ph})
                ORDER BY channel_name ASC
            ''', tuple(c_chunk))
            assigned_channels = [dict(r) for r in cursor.fetchall()]

        # Danh sách tất cả tài khoản GPM/TikTok được gán vào chiến dịch này
        assigned_profiles = []
        if gpm_ids:
            g_chunk = gpm_ids[:400]
            g_ph = ",".join("?" for _ in g_chunk)
            cursor.execute(f'''
                SELECT id, gpm_id, name, tiktok_username
                FROM gpm_profiles
                WHERE id IN ({g_ph})
                ORDER BY name ASC
            ''', tuple(g_chunk))
            assigned_profiles = [dict(r) for r in cursor.fetchall()]

        # Chi tiết danh sách video & tài khoản TikTok nhận bài của chiến dịch này
        campaign_videos = []
        if ch_ids:
            sample_ch_ids = ch_ids[:400]
            placeholders = ",".join("?" for _ in sample_ch_ids)
            cursor.execute(f'''
                SELECT v.id, v.title, v.duration, v.status, v.download_path, v.rendered_path, v.created_at,
                       v.channel_id, 
                       COALESCE(NULLIF(TRIM(c.display_name), ''), NULLIF(TRIM(c.title), ''), v.channel_id) as channel_name,
                       ut.id as upload_task_id, ut.status as upload_status, ut.scheduled_time, ut.uploaded_at,
                       gp.id as gpm_id, gp.name as gpm_name, gp.tiktok_username
                FROM videos v
                LEFT JOIN channels c ON v.channel_id = c.channel_id
                LEFT JOIN upload_tasks ut ON ut.video_id = v.id
                LEFT JOIN gpm_profiles gp ON ut.gpm_profile_id = gp.id
                WHERE v.channel_id IN ({placeholders})
                ORDER BY v.id DESC LIMIT 100
            ''', tuple(sample_ch_ids))
            campaign_videos = [dict(r) for r in cursor.fetchall()]
            for cv in campaign_videos:
                ca = cv.get("created_at") or ""
                if ca.startswith("2026-11-30 01:"):
                    try:
                        from datetime import datetime, timedelta
                        dt = datetime.strptime(ca[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=7)
                        cv["created_at"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pass

        # Nếu campaign_logs chưa có nhiều, bổ sung logs từ system_logs có liên quan (quét trong 500 log gần nhất, siêu nhanh)
        if len(c_logs) < 10:
            cursor.execute('''
                SELECT id, level, message, details, created_at 
                FROM (SELECT id, level, message, details, created_at FROM system_logs ORDER BY id DESC LIMIT 500)
                WHERE message LIKE ? OR message LIKE '%SCHEDULER%' OR message LIKE '%PIPELINE%' 
                ORDER BY id DESC LIMIT 30
            ''', (f"%{camp['name']}%",))
            for r in cursor.fetchall():
                c_logs.append({
                    "id": r["id"],
                    "campaign_id": campaign_id,
                    "level": r["level"],
                    "action": "system",
                    "message": r["message"],
                    "details": r["details"],
                    "created_at": r["created_at"]
                })

        for cl in c_logs:
            ca = cl.get("created_at") or ""
            if ca.startswith("2026-11-30 01:"):
                try:
                    from datetime import datetime, timedelta
                    dt = datetime.strptime(ca[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=7)
                    cl["created_at"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass

        conn.close()
    finally:
        conn.close()
    return {
        "status": "success",
        "campaign": {
            "id": camp["id"],
            "name": camp["name"],
            "is_active": camp["is_active"],
            "created_at": camp["created_at"],
            "distribution_mode": camp["distribution_mode"],
            "post_frequency": camp["post_frequency"],
            "post_schedule": camp["post_schedule"],
            "channels_count": len(ch_ids),
            "gpm_count": len(gpm_ids)
        },
        "stats": {
            "total_videos": total_videos,
            "downloaded_videos": downloaded_videos,
            "rendered_videos": rendered_videos,
            "queued_tasks": queued_tasks,
            "completed_tasks": completed_tasks,
            "failed_tasks": failed_tasks
        },
        "videos": campaign_videos,
        "assigned_channels": assigned_channels,
        "assigned_profiles": assigned_profiles,
        "logs": c_logs[:80]
    }

@app.post("/api/campaigns/{campaign_id}/test-run")
def test_run_campaign(campaign_id: int, bg_tasks: BackgroundTasks):
    check_active_license("Chạy Thử Chiến Dịch")
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
        camp = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not camp:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")
    camp = dict(camp)
    
    def _do_campaign_scan():
        try:
            log_campaign_event(campaign_id, "INFO", "scan", f"Bắt đầu quét thủ công cho chiến dịch '{camp['name']}'...")
            ch_ids = []
            try:
                ch_ids = json.loads(camp.get("channel_ids") or "[]")
            except Exception:
                if camp.get("channel_id"): ch_ids = [camp["channel_id"]]

            if not ch_ids:
                log_campaign_event(campaign_id, "WARNING", "scan", "Chiến dịch chưa có kênh nào được liên kết.")
                return

            total_found = 0
            for cid in ch_ids:
                res = yt_monitor.scan_single_channel(cid, force_campaign_id=campaign_id)
                cnt = res.get("new_videos", 0)
                total_found += cnt
                if cnt > 0:
                    log_campaign_event(campaign_id, "INFO", "download", f"Kênh {cid}: Đã phát hiện và tải {cnt} video mới.")

            if total_found == 0:
                # Kiểm tra nếu đã có video tải về trước đó nhưng chưa render
                conn = get_connection()
                try:
                    cursor = conn.cursor()
                    placeholders = ",".join("?" for _ in ch_ids)
                    cursor.execute(f"""
                        SELECT v.*, c.display_name, c.title as ch_title
                        FROM videos v
                        LEFT JOIN channels c ON v.channel_id = c.channel_id
                        WHERE v.channel_id IN ({placeholders}) AND (v.rendered_path IS NULL OR v.rendered_path = '')
                        ORDER BY v.id DESC LIMIT 1
                    """, tuple(ch_ids))
                    pending_v = cursor.fetchone()
                    conn.close()
                finally:
                    conn.close()

                if pending_v:
                    pending_v = dict(pending_v)
                    v_orig = pending_v.get("download_path") or pending_v.get("original_path")
                    if v_orig and os.path.exists(v_orig):
                        log_campaign_event(campaign_id, "INFO", "pipeline", f"Tìm thấy video có sẵn '{pending_v['title']}', tiến hành render Smart AI theo chiến dịch...")
                        yt_monitor.handle_video_post_download(
                            file_path=v_orig,
                            video_id=pending_v["yt_video_id"],
                            channel_id=pending_v["channel_id"],
                            channel_name=pending_v.get("display_name") or pending_v.get("ch_title") or "",
                            video_title=pending_v["title"],
                            duration=65,
                            channel_obj={"render_dir": camp.get("render_dir")},
                            force_campaign_id=campaign_id
                        )
                        total_found = 1

            # Tự động lấy video từ kho (Backlog Feed) bù vào hàng đợi cho kín lịch các nick
            try:
                from backend.modules.distributor import distributor
                backlog_count = distributor.distribute_campaign_backlog(camp)
                if backlog_count > 0:
                    log_campaign_event(campaign_id, "SUCCESS", "schedule", f"Đã tự động lấy {backlog_count} video từ kho (từ mới đến cũ) bù vào hàng đợi theo đúng khung giờ.")
            except Exception as e_backlog:
                log_campaign_event(campaign_id, "WARNING", "schedule", f"Lỗi bù video từ kho: {str(e_backlog)}")

            log_campaign_event(campaign_id, "SUCCESS", "scan", f"Hoàn tất quét & xử lý chiến dịch '{camp['name']}': tổng cộng {total_found} video.")
        except Exception as e:
            log_campaign_event(campaign_id, "ERROR", "scan", f"Lỗi khi chạy quét chiến dịch: {str(e)}")

    bg_tasks.add_task(_do_campaign_scan)
    return {"status": "success", "message": f"Đang kích hoạt quét và kiểm tra chạy thử cho chiến dịch '{camp['name']}'..."}

@app.post("/api/campaigns/{campaign_id}/distribute-backlog")
def distribute_campaign_backlog_endpoint(campaign_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
        camp = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not camp:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")
    camp = dict(camp)
    from backend.modules.distributor import distributor
    scheduled_count = distributor.distribute_campaign_backlog(camp)
    return {"status": "success", "scheduled_count": scheduled_count}

@app.post("/api/campaigns/{campaign_id}/stop")
def stop_campaign(campaign_id: int):
    """Dừng khẩn cấp tiến trình chạy thử hoặc quét chiến dịch"""
    log_campaign_event(campaign_id, "WARNING", "control", "Người dùng đã gửi lệnh DỪNG thực thi chiến dịch.")
    try:
        scheduler.cancel_campaign_warmup(campaign_id)
    except Exception:
        pass
    terminated = False
    if sys.platform == "win32":
        try:
            import subprocess
            cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            res = subprocess.run(["taskkill", "/F", "/IM", "ffmpeg.exe", "/T"], capture_output=True, text=True, creationflags=cflags)
            terminated = (res.returncode == 0)
        except Exception:
            pass
    return {"status": "success", "message": "Đã gửi lệnh dừng chiến dịch thành công.", "terminated": terminated}

@app.post("/api/campaigns/{campaign_id}/toggle")
def toggle_campaign(campaign_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT is_active, name FROM campaigns WHERE id = ?", (campaign_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")
        new_state = 0 if row["is_active"] == 1 else 1
        if new_state == 1:
            check_active_license("Kích Hoạt Chiến Dịch")
        cursor.execute("UPDATE campaigns SET is_active = ? WHERE id = ?", (new_state, campaign_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    if new_state == 0:
        try:
            scheduler.cancel_campaign_warmup(campaign_id)
        except Exception:
            pass
    log_campaign_event(campaign_id, "INFO", "system", f"Chuyển trạng thái chiến dịch '{row['name']}' sang: {'Bật' if new_state else 'Tắt'}")
    return {"status": "success", "is_active": new_state}

@app.delete("/api/campaigns/{campaign_id}")
def delete_campaign(campaign_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        # 1. Lấy thông tin kênh của chiến dịch để dọn sạch các upload_tasks đang chờ (queued)
        cursor.execute("SELECT channel_id, channel_ids FROM campaigns WHERE id = ?", (campaign_id,))
        row = cursor.fetchone()
        if row:
            ch_ids = []
            if row["channel_id"]:
                ch_ids.append(row["channel_id"])
            if row["channel_ids"]:
                try:
                    ch_ids.extend(json.loads(row["channel_ids"]))
                except Exception:
                    pass
            if ch_ids:
                ph = ",".join("?" for _ in ch_ids)
                # Hủy các task upload đang queued thuộc các kênh của chiến dịch bị xóa này
                cursor.execute(f"""
                    UPDATE upload_tasks 
                    SET status = 'cancelled', error_message = 'Hủy bỏ: Chiến dịch liên kết đã bị xóa'
                    WHERE status = 'queued' AND video_id IN (
                        SELECT id FROM videos WHERE channel_id IN ({ph})
                    )
                """, tuple(ch_ids))

        cursor.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
        cursor.execute("DELETE FROM campaign_logs WHERE campaign_id = ?", (campaign_id,))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    try:
        scheduler.cancel_campaign_warmup(campaign_id)
    except Exception:
        pass
    log_event("INFO", f"Đã xóa chiến dịch ID {campaign_id} và hủy các task đang chờ liên quan.")
    return {"status": "success"}



# --- Video Download & AI Edit API ---
@app.post("/api/video/download")
def download_video(req: DownloadVideoRequest, bg_tasks: BackgroundTasks):
    check_active_license("Tải Video")
    clean_url = (req.url or "").strip()
    if not clean_url:
        raise HTTPException(status_code=400, detail="Vui lòng nhập liên kết video (YouTube, Douyin, Xiaohongshu, Facebook, Instagram...)!")
    if not is_safe_external_url(clean_url):
        raise HTTPException(
            status_code=400,
            detail="URL không hợp lệ hoặc bị từ chối vì lý do bảo mật (chỉ chấp nhận http/https công khai)"
        )
    target_dir = req.target_dir
    if not target_dir:
        from backend.modules.api_v2_routes import get_direct_download_dir
        target_dir = str(get_direct_download_dir())

    # Nhận diện nền tảng (Douyin, Xiaohongshu/RedNote, Facebook, Instagram, Bilibili, Weibo, TikTok, YouTube)
    from backend.modules.multi_downloader import multi_downloader
    platform = multi_downloader.detect_platform(clean_url)

    if platform in ("douyin", "xiaohongshu", "rednote", "facebook", "instagram", "bilibili", "weibo", "tiktok"):
        dl_res = multi_downloader.download(clean_url, output_dir=Path(target_dir))
        if not dl_res.get("success"):
            raise HTTPException(status_code=400, detail=dl_res.get("message", f"Không thể tải video từ {platform.upper()}"))
        
        file_path = dl_res.get("file_path", "")
        sync_local_videos_with_db()
        return {
            "status": "success",
            "video": {
                "file_path": file_path,
                "download_path": file_path,
                "title": dl_res.get("title", ""),
                "platform": platform,
                "video_id": dl_res.get("video_id", ""),
                "duration": dl_res.get("duration", 0)
            }
        }
    else:
        # YouTube hoặc fallback
        result = yt_downloader.download_video(clean_url, target_dir=target_dir, is_studio=req.is_studio)
        if isinstance(result, dict) and result.get("success") is False:
            raise HTTPException(status_code=400, detail=result.get("message") or "Không thể tải video từ URL này")
        if not result:
            # Fallback sang multi_downloader nếu yt_downloader gặp URL không parse được
            dl_res = multi_downloader.download(clean_url, output_dir=Path(target_dir))
            if dl_res.get("success"):
                sync_local_videos_with_db()
                return {"status": "success", "video": dl_res}
            raise HTTPException(status_code=400, detail="Không thể tải video từ URL này")
        return {"status": "success", "video": result}

_last_local_video_sync_time = 0
_video_sync_lock = threading.Lock()
_video_sync_bg_lock = threading.Lock()
_VID_TOKEN_RE = re.compile(r'\[([A-Za-z0-9_-]{11})\]|(?:^|[_\-\s])([A-Za-z0-9_-]{11})(?=[_\-\s.]|$)')
_LOCAL_ID_RE = re.compile(r'local_[a-f0-9]{8}')


def _ids_in_filename(filename: str):
    """Pull YouTube / local ids out of a filename without scanning every id against every file."""
    if not filename:
        return []
    ids = []
    for a, b in _VID_TOKEN_RE.findall(filename):
        tok = a or b
        if tok:
            ids.append(tok)
    ids.extend(_LOCAL_ID_RE.findall(filename))
    return ids


def sync_local_videos_with_db(force: bool = False):
    """
    Đồng bộ 2 chiều giữa thư mục đĩa (data/downloads, data/rendered) và SQLite:
    1. Tự động xóa các bản ghi video đã bị xóa file khỏi ổ đĩa
    2. Tự động phát hiện và lập chỉ mục các file video được thêm/chép thủ công vào thư mục

    Thiết kế tách biệt pha Đọc DB -> Quét đĩa/FFprobe (không giữ lock DB) -> Ghi DB ngắn gọn
    để tránh giữ transaction SQLite khi đang chạy tác vụ ổ đĩa/I/O gây lỗi 'database is locked'.
    """
    global _last_local_video_sync_time
    if not force:
        if (time.time() - _last_local_video_sync_time) < 30.0:
            return
        if not _video_sync_lock.acquire(blocking=False):
            return
    else:
        _video_sync_lock.acquire()

    try:
        if not force and (time.time() - _last_local_video_sync_time) < 30.0:
            return
        _last_local_video_sync_time = time.time()

        from backend.config import DOWNLOADS_DIR, RENDERED_DIR
        from backend.modules.video_core.hardware_accel import get_ffmpeg_binary
        import re, subprocess, hashlib

        def _probe_duration(p):
            try:
                bin_path = get_ffmpeg_binary()
                cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
                res = subprocess.run([bin_path, "-i", str(p)], capture_output=True, text=True, errors="replace", timeout=8, creationflags=cflags)
                m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", res.stderr)
                if m:
                    return round(int(m.group(1))*3600 + int(m.group(2))*60 + float(m.group(3)), 1)
            except Exception:
                pass
            return 65.0

        # Pha 1 (Read-only ngắn): Nạp snapshot DB và đóng connection ngay trước khi đụng vào ổ đĩa
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM videos")
            existing_rows = [dict(r) for r in cursor.fetchall()]

            cursor.execute("SELECT DISTINCT video_id FROM upload_tasks WHERE video_id IS NOT NULL")
            video_ids_with_tasks = {r[0] for r in cursor.fetchall()}

            cursor.execute("SELECT yt_video_id FROM download_history")
            known_history_ids = {r[0] for r in cursor.fetchall() if r[0]}

            custom_dl_dirs = []
            custom_ren_dirs = []
            direct_dl_setting = ""
            try:
                cursor.execute("SELECT DISTINCT download_dir FROM channels WHERE download_dir IS NOT NULL AND download_dir != ''")
                custom_dl_dirs.extend([row[0] for row in cursor.fetchall()])
                cursor.execute("SELECT DISTINCT download_dir FROM campaigns WHERE download_dir IS NOT NULL AND download_dir != ''")
                custom_dl_dirs.extend([row[0] for row in cursor.fetchall()])
                cursor.execute("SELECT value FROM settings WHERE key = 'direct_download_dir'")
                s_row = cursor.fetchone()
                if s_row and s_row[0] and s_row[0].strip():
                    direct_dl_setting = s_row[0].strip()
                cursor.execute("SELECT DISTINCT render_dir FROM channels WHERE render_dir IS NOT NULL AND render_dir != ''")
                custom_ren_dirs.extend([row[0] for row in cursor.fetchall()])
                cursor.execute("SELECT DISTINCT render_dir FROM campaigns WHERE render_dir IS NOT NULL AND render_dir != ''")
                custom_ren_dirs.extend([row[0] for row in cursor.fetchall()])
            except Exception:
                pass
        finally:
            conn.close()

        # Pha 2 (Thuần I/O ổ đĩa, KHÔNG giữ kết nối DB): Quét file và tính danh sách cần cập nhật
        rendered_filenames = set()
        for d in [RENDERED_DIR, Path("data/test_renders")]:
            if d.exists():
                try:
                    for root, _, files in os.walk(d):
                        for f in files:
                            if f.lower().endswith(".mp4"):
                                rendered_filenames.add(f)
                except Exception:
                    pass

        rendered_ids = set()
        for fn in rendered_filenames:
            for tok in _ids_in_filename(fn):
                rendered_ids.add(tok)

        history_inserts = []
        clear_both_ids = []
        delete_ids = []
        clear_raw_ids = []
        clear_ren_ids = []

        for r in existing_rows:
            has_raw = bool(r.get("download_path") and os.path.exists(r["download_path"]))
            has_ren = bool(r.get("rendered_path") and os.path.exists(r["rendered_path"]))
            vid_id = r.get("yt_video_id") or ""

            if vid_id and vid_id not in known_history_ids:
                history_inserts.append((vid_id, r.get("channel_id") or "", r.get("title") or ""))
                known_history_ids.add(vid_id)

            any_parts = bool(vid_id) and vid_id in rendered_ids
            if not any_parts and vid_id and r.get("rendered_path"):
                p_dir = Path(r["rendered_path"]).parent
                if p_dir.exists() and any(p_dir.glob(f"*{vid_id}*.mp4")):
                    any_parts = True

            if not has_raw and not has_ren and not any_parts:
                has_tasks = r["id"] in video_ids_with_tasks
                is_uploaded = (r.get("status") or "").lower() in ("uploaded", "published")
                if is_uploaded or has_tasks:
                    # BẢO TỒN NGUYÊN VẸN bản ghi trong videos & upload_tasks để hiển thị lịch sử và chống trùng lặp vĩnh viễn!
                    if r.get("download_path") or r.get("rendered_path"):
                        clear_both_ids.append((r["id"],))
                        r["download_path"] = None
                        r["rendered_path"] = None
                else:
                    delete_ids.append((r["id"],))
                    r["_deleted"] = True
            else:
                if not has_raw and r.get("download_path"):
                    clear_raw_ids.append((r["id"],))
                    r["download_path"] = None
                if not has_ren and r.get("rendered_path") and not any_parts:
                    clear_ren_ids.append((r["id"],))
                    r["rendered_path"] = None

        # Pha 3 (Write transaction ngắn, batch xong commit & đóng ngay)
        if history_inserts or clear_both_ids or delete_ids or clear_raw_ids or clear_ren_ids:
            conn = get_connection()
            try:
                cursor = conn.cursor()
                if history_inserts:
                    try:
                        cursor.executemany("""
                            INSERT OR IGNORE INTO download_history (yt_video_id, channel_id, title)
                            VALUES (?, ?, ?)
                        """, history_inserts)
                    except Exception:
                        pass
                if clear_both_ids:
                    cursor.executemany("UPDATE videos SET download_path = NULL, rendered_path = NULL WHERE id = ?", clear_both_ids)
                if delete_ids:
                    cursor.executemany("DELETE FROM videos WHERE id = ?", delete_ids)
                    cursor.executemany("DELETE FROM upload_tasks WHERE video_id = ?", delete_ids)
                if clear_raw_ids:
                    cursor.executemany("UPDATE videos SET download_path = NULL WHERE id = ?", clear_raw_ids)
                if clear_ren_ids:
                    cursor.executemany("UPDATE videos SET rendered_path = NULL WHERE id = ?", clear_ren_ids)
                conn.commit()
            finally:
                conn.close()

        # Pha 4 (Thuần I/O ổ đĩa + ffprobe, KHÔNG giữ kết nối DB): Quét file mới tải và file đã render
        known_paths = set()
        known_vid_ids = set()
        rendered_path_by_vid = {}
        scan_download_dirs = [DOWNLOADS_DIR]

        for r in existing_rows:
            if r.get("_deleted"):
                continue
            if r.get("download_path"):
                known_paths.add(os.path.abspath(r["download_path"]))
                try:
                    p_parent = Path(r["download_path"]).parent
                    if p_parent.exists() and p_parent not in scan_download_dirs:
                        scan_download_dirs.append(p_parent)
                except Exception:
                    pass
            if r.get("rendered_path"):
                known_paths.add(os.path.abspath(r["rendered_path"]))
            if r.get("yt_video_id"):
                known_vid_ids.add(r["yt_video_id"])
                rendered_path_by_vid[r["yt_video_id"]] = r.get("rendered_path")

        for raw_dir in custom_dl_dirs:
            p = Path(raw_dir)
            if p not in scan_download_dirs:
                scan_download_dirs.append(p)
        if direct_dl_setting:
            p_s = Path(direct_dl_setting)
            if p_s not in scan_download_dirs:
                scan_download_dirs.append(p_s)

        dl_path_updates = []
        dl_upserts = []
        need_direct_links_normalize = False

        for d_dir in scan_download_dirs:
            if d_dir.exists():
                for ext in ["*.mp4", "*.mkv", "*.webm", "*.mov"]:
                    for f in d_dir.rglob(ext):
                        abs_f = os.path.abspath(str(f))
                        if abs_f in known_paths:
                            continue

                        fname = f.name
                        vid_m = re.search(r'\[([a-zA-Z0-9_-]{11})\]', fname)
                        if vid_m:
                            v_id = vid_m.group(1)
                        else:
                            v_id = f"local_{hashlib.md5(fname.encode('utf-8', errors='ignore')).hexdigest()[:8]}"

                        if v_id in known_vid_ids:
                            dl_path_updates.append((str(f), v_id))
                            known_paths.add(abs_f)
                            if "Direct Links" in str(f):
                                need_direct_links_normalize = True
                            continue

                        clean_title = re.sub(r'\[[a-zA-Z0-9_-]{11}\]', '', fname)
                        ch_m = re.match(r'^\[(.*?)\]_(.*)', clean_title)
                        ch_name = ""
                        if ch_m:
                            ch_name = ch_m.group(1).strip()
                            clean_title = ch_m.group(2).strip()
                        clean_title = Path(clean_title).stem.strip() or fname

                        if not ch_name:
                            if f.parent.name and f.parent != d_dir:
                                ch_name = f.parent.name
                            else:
                                ch_name = "Direct Links"

                        duration = _probe_duration(f)
                        dl_upserts.append((ch_name, v_id, clean_title, duration, str(f)))
                        if "Direct Links" in str(f):
                            need_direct_links_normalize = True
                        known_paths.add(abs_f)
                        known_vid_ids.add(v_id)

        if any((not r.get("_deleted")) and (r.get("channel_id") in (None, "", "LOCAL")) and "Direct Links" in (r.get("download_path") or "") for r in existing_rows):
            need_direct_links_normalize = True

        # Quét RENDERED_DIR, data/test_renders và mọi thư mục render tùy chỉnh của kênh/chiến dịch
        scan_rendered_dirs = [RENDERED_DIR, Path("data/test_renders")]
        for raw_rdir in custom_ren_dirs:
            p = Path(raw_rdir)
            if p not in scan_rendered_dirs:
                scan_rendered_dirs.append(p)

        rendered_updates = []
        for d in scan_rendered_dirs:
            if d.exists():
                for f in d.rglob("*.mp4"):
                    fname = f.name
                    v_id = None
                    for tok in _ids_in_filename(fname):
                        if tok in known_vid_ids:
                            v_id = tok
                            break
                    if not v_id:
                        vid_m = re.search(r'\[([a-zA-Z0-9_-]{11})\]|_([a-zA-Z0-9_-]{11})(?:_Part|_Var|\.mp4)', fname)
                        if vid_m:
                            v_id = vid_m.group(1) or vid_m.group(2)
                    if v_id and v_id in known_vid_ids:
                        cur_ren = rendered_path_by_vid.get(v_id)
                        if not cur_ren or not os.path.exists(cur_ren):
                            rendered_updates.append((str(f), v_id))
                            rendered_path_by_vid[v_id] = str(f)

        # Pha 5 (Write transaction ngắn, chỉ mở DB nếu thực sự có dữ liệu cần ghi)
        if dl_path_updates or dl_upserts or need_direct_links_normalize or rendered_updates:
            conn = get_connection()
            try:
                cursor = conn.cursor()
                if dl_path_updates:
                    cursor.executemany("UPDATE videos SET download_path = ? WHERE yt_video_id = ?", dl_path_updates)
                for ch_name, v_id, clean_title, duration, f_str in dl_upserts:
                    try:
                        cursor.execute("""
                            INSERT INTO videos (channel_id, yt_video_id, title, duration, download_path, status, created_at)
                            VALUES (?, ?, ?, ?, ?, 'downloaded', datetime('now', 'localtime'))
                            ON CONFLICT(yt_video_id) DO UPDATE SET 
                                download_path = excluded.download_path,
                                status = CASE WHEN videos.status = 'error' THEN 'downloaded' ELSE videos.status END
                        """, (ch_name, v_id, clean_title, duration, f_str))
                    except Exception:
                        try:
                            cursor.execute("UPDATE videos SET download_path = ? WHERE yt_video_id = ?", (f_str, v_id))
                        except Exception:
                            pass
                if need_direct_links_normalize:
                    try:
                        cursor.execute("""
                        UPDATE videos 
                        SET channel_id = 'Direct Links' 
                        WHERE (channel_id IS NULL OR channel_id = '' OR channel_id = 'LOCAL') 
                        AND download_path LIKE '%Direct Links%'
                        """)
                    except Exception:
                        pass
                if rendered_updates:
                    cursor.executemany(
                        "UPDATE videos SET rendered_path = ?, status = 'rendered' WHERE yt_video_id = ?",
                        rendered_updates
                    )
                conn.commit()
            finally:
                conn.close()
    finally:
        _last_local_video_sync_time = time.time()
        _video_sync_lock.release()


def schedule_video_disk_sync(force: bool = False) -> None:
    """Disk scan stays off the API thread so Làm mới and other clicks keep responding."""
    if not _video_sync_bg_lock.acquire(blocking=False):
        return

    def _run():
        try:
            sync_local_videos_with_db(force=force)
        except Exception as e:
            logger.warning(f"Lỗi đồng bộ file video cục bộ (nền): {e}")
        finally:
            _video_sync_bg_lock.release()

    threading.Thread(target=_run, name="VideoDiskSync", daemon=True).start()


@app.post("/api/video/sync")
def sync_videos():
    """Đồng bộ ngay lập tức thư mục đĩa và cơ sở dữ liệu"""
    try:
        sync_local_videos_with_db(force=True)
        return {"status": "success", "message": "Đã đồng bộ thư viện video với thư mục đĩa"}
    except Exception as e:
        return {"status": "error", "message": f"Lỗi đồng bộ: {str(e)}"}

@app.get("/api/video/list")
def list_videos(sync: bool = True):
    if sync:
        try:
            schedule_video_disk_sync()
        except Exception as e:
            logger.warning(f"Lỗi đồng bộ file video cục bộ: {e}")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT v.*, COALESCE(NULLIF(c.display_name, ''), NULLIF(c.title, ''), 'Dán trực tiếp') as channel_name, c.render_dir as ch_render_dir
            FROM videos v
            LEFT JOIN channels c ON v.channel_id = c.channel_id
            ORDER BY v.id DESC
        ''')
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
    finally:
        conn.close()

    from backend.config import RENDERED_DIR

    # Tối ưu hóa hiệu năng cao cho hàng ngàn video: Index thư mục đĩa một lần duy nhất (Single-pass file cache)
    all_check_dirs = {RENDERED_DIR}
    for r in rows:
        if r.get("rendered_path"):
            all_check_dirs.add(Path(r["rendered_path"]).parent)
        if r.get("ch_render_dir"):
            all_check_dirs.add(Path(r["ch_render_dir"]))

    indexed_mp4_files = []
    files_by_id = {}
    for d in all_check_dirs:
        if os.path.exists(d):
            try:
                for root, _, files in os.walk(d):
                    for fn in files:
                        if fn.lower().endswith(".mp4"):
                            fp = os.path.join(root, fn)
                            try:
                                mt = os.path.getmtime(fp)
                            except Exception:
                                mt = 0
                            indexed_mp4_files.append((fn, fp, mt))
                            for tok in _ids_in_filename(fn):
                                files_by_id.setdefault(tok, []).append((fn, fp, mt))
            except Exception:
                pass

    pending_db_updates = []

    for r in rows:
        vid_id = r.get("yt_video_id") or ""
        rendered_parts = []
        if vid_id:
            matched_files = files_by_id.get(vid_id, [])
            part_map = {}
            for fn, fp, mt in matched_files:
                part_m = re.search(r'Part(\d+)', fn, re.IGNORECASE)
                p_num = int(part_m.group(1)) if part_m else 1
                if p_num not in part_map or mt > part_map[p_num]["mtime"]:
                    part_map[p_num] = {
                        "rp": {
                            "part": p_num,
                            "filename": fn,
                            "path": fp,
                            "url": f"/api/video/stream/{r['id']}?type=rendered&part={p_num}"
                        },
                        "mtime": mt
                    }
            rendered_parts = [v["rp"] for k, v in sorted(part_map.items())]
        r["rendered_parts"] = rendered_parts

        has_raw = bool(r.get("download_path") and os.path.exists(r["download_path"]))
        has_rendered = len(rendered_parts) > 0 or bool(r.get("rendered_path") and os.path.exists(r["rendered_path"]))

        # Fallback: nếu rendered_path trống nhưng có rendered_parts, chuẩn bị cập nhật DB theo batch
        if (not r.get("rendered_path") or not os.path.exists(r.get("rendered_path") or "")) and rendered_parts:
            r["rendered_path"] = rendered_parts[0]["path"]
            pending_db_updates.append((rendered_parts[0]["path"], r["id"]))

        r["has_raw"] = has_raw
        r["has_rendered"] = has_rendered
        r["raw_url"] = f"/api/video/stream/{r['id']}?type=original" if has_raw else ""
        r["media_url"] = rendered_parts[0]["url"] if rendered_parts else (r["raw_url"] if has_raw else "")

    # Thực thi cập nhật DB theo batch (1 kết nối duy nhất thay vì N kết nối)
    if pending_db_updates:
        try:
            up_conn = get_connection()
            try:
                up_cur = up_conn.cursor()
                up_cur.executemany("UPDATE videos SET rendered_path = ?, status = 'rendered' WHERE id = ?", pending_db_updates)
                up_conn.commit()
                up_conn.close()
            finally:
                up_conn.close()
        except Exception:
            pass

    # Studio Biên Tập chỉ hiển thị các video còn file vật lý trên đĩa (hoặc file gốc hoặc file render)
    valid_rows = [r for r in rows if r.get("has_raw") or r.get("has_rendered")]
    return valid_rows

@app.get("/api/video/stream/{video_id}")
def stream_video(video_id: int, type: str = "auto", part: int = 1):
    """Phát video trực tiếp: hỗ trợ chọn xem Video Gốc hoặc các Part đã Render 9:16"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT v.download_path, v.rendered_path, v.yt_video_id, c.render_dir as ch_render_dir
            FROM videos v
            LEFT JOIN channels c ON v.channel_id = c.channel_id
            WHERE v.id = ?
        """, (video_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi video")

    from backend.config import RENDERED_DIR
    vid_id = row["yt_video_id"]
    file_path = None

    if type == "original":
        file_path = row["download_path"]
    elif type == "rendered":
        dirs_to_check = []
        if row["rendered_path"] and os.path.exists(row["rendered_path"]):
            dirs_to_check.append(Path(row["rendered_path"]).parent)
        if row["ch_render_dir"] and os.path.exists(row["ch_render_dir"]):
            dirs_to_check.append(Path(row["ch_render_dir"]))
        if RENDERED_DIR not in dirs_to_check and RENDERED_DIR.exists():
            dirs_to_check.append(RENDERED_DIR)

        v_letters = {1: 'A', 2: 'B', 3: 'C'}
        v_letter = v_letters.get(part, '')
        for d in dirs_to_check:
            for p in d.rglob(f"*{vid_id}*Part{part}*.mp4"):
                file_path = str(p)
                break
            if not file_path and v_letter:
                for p in d.rglob(f"*{vid_id}*Var{v_letter}*.mp4"):
                    file_path = str(p)
                    break
            if file_path:
                break
        if not file_path:
            file_path = row["rendered_path"]
    else:
        file_path = row["rendered_path"] if row["rendered_path"] and os.path.exists(row["rendered_path"]) else row["download_path"]

    if not file_path or not os.path.exists(file_path) or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="File video vật lý không tồn tại trên ổ đĩa máy tính")

    return FileResponse(file_path, media_type="video/mp4")

class UpdateVideoRequest(BaseModel):
    title: Optional[str] = None

@app.put("/api/video/{video_id}")
def update_video(video_id: str, req: UpdateVideoRequest):
    """Cập nhật thông tin video (tiêu đề)"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM videos WHERE id = ? OR yt_video_id = ?", (video_id, video_id))
        v = cursor.fetchone()
        if not v:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi video")
    
        updates = []
        params = []
        if req.title is not None and req.title.strip():
            updates.append("title = ?")
            params.append(req.title.strip())

        if updates:
            params.append(v["id"])
            cursor.execute(f"UPDATE videos SET {', '.join(updates)} WHERE id = ?", tuple(params))
            conn.commit()
        conn.close()
    finally:
        conn.close()
    return {"status": "success", "message": "Đã cập nhật thông tin video thành công"}

@app.delete("/api/video/{video_id}")
def delete_video(video_id: str):
    """Xóa video khỏi hệ thống, dọn dẹp toàn bộ file tải về và render trên ổ đĩa"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM videos WHERE id = ? OR yt_video_id = ?", (video_id, video_id))
        v = cursor.fetchone()
        if not v:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi video")

        v = dict(v)
        v_db_id = v["id"]
        yt_vid_id = v.get("yt_video_id") or ""
        v_title = v.get("title") or f"#{v_db_id}"

        # 1. Xóa file gốc (download_path)
        if v.get("download_path") and os.path.exists(v["download_path"]):
            try:
                os.remove(v["download_path"])
            except Exception as e:
                logger.warning(f"Lỗi xóa file gốc download_path: {e}")

        # 2. Xóa file render chính (rendered_path)
        if v.get("rendered_path") and os.path.exists(v["rendered_path"]):
            try:
                os.remove(v["rendered_path"])
            except Exception as e:
                logger.warning(f"Lỗi xóa file rendered_path: {e}")

        # 3. Quét và dọn sạch các file clip Part đã render liên quan
        if yt_vid_id:
            from backend.config import RENDERED_DIR, DOWNLOADS_DIR
            for search_dir in [RENDERED_DIR, DOWNLOADS_DIR, Path("data/test_renders")]:
                if search_dir.exists():
                    try:
                        for part_f in search_dir.rglob(f"*{yt_vid_id}*"):
                            if part_f.is_file():
                                try:
                                    part_f.unlink()
                                except Exception:
                                    pass
                    except Exception:
                        pass

        # 4. Xóa các lịch đăng bài trong upload_tasks
        cursor.execute("DELETE FROM upload_tasks WHERE video_id = ?", (v_db_id,))
        # 5. Xóa bản ghi trong bảng videos
        cursor.execute("DELETE FROM videos WHERE id = ?", (v_db_id,))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    log_event("INFO", f"Đã xóa video #{v_db_id} '{v_title}' và dọn dẹp toàn bộ file đĩa liên quan.")
    return {"status": "success", "message": f"Đã xóa vĩnh viễn video '{v_title}' thành công"}

@app.post("/api/video/render")
def render_video_ai(req: RenderVideoRequest):
    check_active_license("AI Render Video")
    if not req.video_id or not req.video_id.strip():
        raise HTTPException(status_code=400, detail="Vui lòng chọn video hợp lệ để render!")
    if req.duration is not None and (req.duration < 10 or req.duration > 3600):
        raise HTTPException(status_code=400, detail="Thời lượng render phải từ 10 đến 3600 giây!")
    if req.clips_count is not None and (req.clips_count < 1 or req.clips_count > 20):
        raise HTTPException(status_code=400, detail="Số clip cắt phải từ 1 đến 20!")
    if req.bgm_volume is not None and (req.bgm_volume < 0.0 or req.bgm_volume > 1.0):
        raise HTTPException(status_code=400, detail="Âm lượng nhạc nền BGM phải từ 0.0 đến 1.0!")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT v.download_path, v.title, v.duration, v.channel_id, c.display_name, c.title as ch_title, c.render_dir as ch_render_dir
            FROM videos v
            LEFT JOIN channels c ON v.channel_id = c.channel_id
            WHERE v.yt_video_id = ?
        """, (req.video_id,))
        row = cursor.fetchone()

        # Kế thừa thư mục render từ Campaign nếu kênh không cài riêng (Channel > Campaign > Global)
        effective_render_dir = (row["ch_render_dir"] or "").strip() if row else ""
        if not effective_render_dir and row and row["channel_id"]:
            try:
                cursor.execute("SELECT render_dir FROM campaigns WHERE is_active = 1 AND (channel_ids LIKE ? OR channel_id = ?)",
                               (f'%"{row["channel_id"]}"%', row["channel_id"]))
                camp_row = cursor.fetchone()
                if camp_row and camp_row["render_dir"]:
                    effective_render_dir = camp_row["render_dir"].strip()
            except Exception:
                pass
        conn.close()
    finally:
        conn.close()

    if not row or not row["download_path"] or not os.path.exists(row["download_path"]):
        raise HTTPException(status_code=404, detail="Không tìm thấy file video gốc đã tải")

    ch_name = row["display_name"] or row["ch_title"] or ""

    # Nếu yêu cầu cắt nhiều clip từ video gốc (clips_count > 1)
    if req.clips_count and req.clips_count > 1:
        parts = ai_video_engine.auto_slice_and_render_parts(
            input_file=row["download_path"],
            video_id=req.video_id,
            total_duration=int(row["duration"] or 120),
            part_duration=req.duration,
            channel_name=ch_name,
            video_title=row["title"],
            output_dir=effective_render_dir or None,
            max_clips=req.clips_count,
            add_part_label=req.add_part_label if req.add_part_label is not None else True,
            enable_subtitles=req.enable_subtitles,
            flip_horizontal=req.flip_horizontal,
            speed_factor=req.speed_factor,
            subtitle_style=req.subtitle_style,
            subtitle_position=req.subtitle_position,
            bgm_folder=req.bgm_folder,
            bgm_volume=req.bgm_volume,
            aspect_ratio=req.aspect_ratio or "9:16_blur",
            split_source_type=req.split_source_type or "local",
            split_folder=req.split_folder or "data/gameplay",
            split_keywords=req.split_keywords or "minecraft parkour, satisfying asmr, subway surfers",
            split_provider=req.split_provider or "all",
            force_edit=True
        )
        if not parts:
            raise HTTPException(status_code=500, detail="Lỗi khi render các part video AI")

        copy_data = ai_video_engine.generate_ai_hook_and_copy(row["title"])
        return {
            "status": "success",
            "rendered_file": parts[0],
            "rendered_files": parts,
            "parts_count": len(parts),
            "ai_copy": copy_data
        }

    rendered = ai_video_engine.process_transformative_video(
        input_file=row["download_path"],
        video_id=req.video_id,
        part_number=req.part_number,
        duration=req.duration,
        flip_horizontal=req.flip_horizontal,
        speed_factor=req.speed_factor,
        channel_name=ch_name,
        video_title=row["title"],
        output_dir=effective_render_dir or None,
        enable_subtitles=req.enable_subtitles,
        add_part_label=req.add_part_label if req.add_part_label is not None else True,
        subtitle_style=req.subtitle_style,
        subtitle_position=req.subtitle_position,
        bgm_folder=req.bgm_folder,
        bgm_volume=req.bgm_volume,
        aspect_ratio=req.aspect_ratio or "9:16_blur",
        split_source_type=req.split_source_type or "local",
        split_folder=req.split_folder or "data/gameplay",
        split_keywords=req.split_keywords or "minecraft parkour, satisfying asmr, subway surfers",
        split_provider=req.split_provider or "all"
    )

    if not rendered:
        raise HTTPException(status_code=500, detail="Lỗi khi render video AI")

    copy_data = ai_video_engine.generate_ai_hook_and_copy(row["title"])

    return {
        "status": "success",
        "rendered_file": rendered,
        "rendered_files": [rendered],
        "parts_count": 1,
        "ai_copy": copy_data
    }

@app.post("/api/video/render-smart-ai")
def render_smart_ai_video(req: SmartRenderVideoRequest):
    check_active_license("AI Smart Render Video")
    """
    Quy trình phân tích và render AI thông minh trọn gói:
    1. faster-whisper trích xuất transcript & word-level timestamps
    2. DeepSeek/Gemini/OpenAI chọn phân đoạn viral 60-90s và viết Hook/Tiêu đề
    3. Tự động tạo phụ đề động Karaoke dạng .ass
    4. Render lách bản quyền với bộ lọc Anti-Detection chuyên nghiệp
    """
    if not req.video_id or not req.video_id.strip():
        raise HTTPException(status_code=400, detail="Vui lòng chọn video hợp lệ để render!")
    if req.target_duration is not None and (req.target_duration < 10 or req.target_duration > 3600):
        raise HTTPException(status_code=400, detail="Thời lượng render phải từ 10 đến 3600 giây!")
    if req.clips_count is not None and (req.clips_count < 1 or req.clips_count > 20):
        raise HTTPException(status_code=400, detail="Số clip cắt phải từ 1 đến 20!")
    if req.bgm_volume is not None and (req.bgm_volume < 0.0 or req.bgm_volume > 1.0):
        raise HTTPException(status_code=400, detail="Âm lượng nhạc nền BGM phải từ 0.0 đến 1.0!")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT v.download_path, v.title, v.duration, v.channel_id, c.display_name, c.title as ch_title, c.render_dir as ch_render_dir
            FROM videos v
            LEFT JOIN channels c ON v.channel_id = c.channel_id
            WHERE v.yt_video_id = ?
        """, (req.video_id,))
        row = cursor.fetchone()

        # Kế thừa thư mục render từ Campaign nếu kênh không cài riêng (Channel > Campaign > Global)
        effective_render_dir = (row["ch_render_dir"] or "").strip() if row else ""
        if not effective_render_dir and row and row["channel_id"]:
            try:
                cursor.execute("SELECT render_dir FROM campaigns WHERE is_active = 1 AND (channel_ids LIKE ? OR channel_id = ?)",
                               (f'%"{row["channel_id"]}"%', row["channel_id"]))
                camp_row = cursor.fetchone()
                if camp_row and camp_row["render_dir"]:
                    effective_render_dir = camp_row["render_dir"].strip()
            except Exception:
                pass
        conn.close()
    finally:
        conn.close()

    if not row or not row["download_path"] or not os.path.exists(row["download_path"]):
        raise HTTPException(status_code=404, detail="Không tìm thấy file video gốc đã tải")

    ch_name = row["display_name"] or row["ch_title"] or ""
    result = ai_video_engine.process_smart_ai_video(
        input_file=row["download_path"],
        video_id=req.video_id,
        video_title=row["title"] or "",
        channel_name=ch_name,
        output_dir=effective_render_dir or None,
        custom_provider=req.ai_provider,
        custom_model=req.ai_model,
        enable_subtitles=req.enable_subtitles,
        target_duration=req.target_duration,
        flip_horizontal=req.flip_horizontal,
        speed_factor=req.speed_factor,
        add_part_label=req.add_part_label,
        generate_hook=req.generate_hook,
        clips_count=req.clips_count or 1,
        subtitle_style=req.subtitle_style,
        subtitle_position=req.subtitle_position,
        bgm_folder=req.bgm_folder,
        bgm_volume=req.bgm_volume,
        generate_variants=req.generate_variants if req.generate_variants is not None else False,
        hook_angle=req.hook_angle or "auto",
        use_ai_images=req.use_ai_images if req.use_ai_images is not None else False,
        image_style=req.image_style or "cinematic",
        visual_source=req.visual_source or "ai",
        ai_image_model=req.ai_image_model or "flux",
        ai_video_model=getattr(req, "ai_video_model", "fal_ltx") or "fal_ltx",
        stock_provider=req.stock_provider or "all",
        narration_language=req.narration_language or "vi",
        voice_gender=req.voice_gender or "male",
        narration_style=req.narration_style or "giat_gan",
        aspect_ratio=req.aspect_ratio or "9:16_blur",
        split_source_type=req.split_source_type or "local",
        split_folder=req.split_folder or "data/gameplay",
        split_keywords=req.split_keywords or "minecraft parkour, satisfying asmr, subway surfers",
        split_provider=req.split_provider or "all",
        tts_engine=getattr(req, "tts_engine", "edge-tts") or "edge-tts",
        elevenlabs_voice_id=getattr(req, "elevenlabs_voice_id", None),
        elevenlabs_model=getattr(req, "elevenlabs_model", "eleven_multilingual_v2"),
        force_edit=True
    )

    if result.get("status") != "success":
        raise HTTPException(status_code=500, detail="Lỗi trong quá trình AI phân tích và render video")

    return result

@app.post("/api/video/render-stop")
def stop_video_render():
    """Dừng khẩn cấp tiến trình Render video (FFmpeg) đang chạy"""
    terminated = False
    if sys.platform == "win32":
        try:
            import subprocess
            cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            res = subprocess.run(["taskkill", "/F", "/IM", "ffmpeg.exe", "/T"], capture_output=True, text=True, creationflags=cflags)
            terminated = (res.returncode == 0)
        except Exception as e:
            logger.warning(f"Lỗi khi dừng ffmpeg: {e}")
    return {"status": "success", "message": "Đã gửi lệnh dừng tiến trình Render video.", "terminated": terminated}


# --- TikTok Upload API ---
@app.post("/api/tiktok/upload")
def upload_tiktok(req: UploadVideoRequest):
    check_active_license("Đăng Video Lên TikTok")
    if not req.gpm_profile_id or not req.gpm_profile_id.strip():
        raise HTTPException(status_code=400, detail="Vui lòng chọn Profile GPMLogin để upload!")


    if not req.video_path or not req.video_path.strip():
        raise HTTPException(status_code=400, detail="Đường dẫn file video không được để trống!")
    if not os.path.exists(req.video_path):
        raise HTTPException(status_code=400, detail=f"Không tìm thấy file video tại: {req.video_path}")
    if not req.title or not req.title.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập tiêu đề cho video TikTok!")

    result = tiktok_uploader.upload_via_gpm(
        gpm_profile_id=req.gpm_profile_id,
        video_path=req.video_path,
        title=req.title,
        tags=req.tags,
        auto_post=True,
        close_browser_on_finish=bool(req.close_browser_on_finish)
    )
    return result

@app.post("/api/tiktok/upload-stop")
def stop_tiktok_upload():
    """Dừng khẩn cấp tiến trình đăng video lên TikTok"""
    from backend.modules.tiktok_uploader import tiktok_uploader
    tiktok_uploader.cancel_upload()
    log_event("WARNING", "Người dùng đã gửi lệnh DỪNG khẩn cấp tiến trình đăng TikTok.")
    return {"status": "success", "message": "Đã gửi lệnh dừng đăng bài và đóng profile thành công."}

# --- Profile Stats & 10k Alert API ---
@app.post("/api/profiles/stats")
def update_profile_stats(req: UpdateProfileStatsRequest):
    if not req.gpm_id or not req.gpm_id.strip():
        raise HTTPException(status_code=400, detail="Mã profile GPM không được để trống!")
    if req.followers is not None and req.followers < 0:
        raise HTTPException(status_code=400, detail="Số lượng Follower không được là số âm!")
    if req.views is not None and req.views < 0:
        raise HTTPException(status_code=400, detail="Số lượt xem không được là số âm!")

    result = metrics_tracker.update_profile_stats(
        gpm_id=req.gpm_id,
        followers=req.followers,
        total_views=req.views,
        username=req.username or "",
        nickname=req.nickname or "",
        tiktok_uid=req.tiktok_uid or "",
        sec_uid=req.sec_uid or ""
    )
    return result

@app.post("/api/profiles/{gpm_id}/scan")
def scan_profile_now(gpm_id: str):
    res = tiktok_tracker.scan_single_gpm_profile(gpm_id, auto_close=True)
    return res

@app.post("/api/profiles/scan-all")
def scan_all_profiles_now(bg_tasks: BackgroundTasks):
    if tiktok_tracker.get_scan_progress().get("is_scanning", False):
        return {"status": "warning", "message": "Tiến trình quét toàn bộ profile đang chạy..."}
    bg_tasks.add_task(tiktok_tracker.scan_all_profiles)
    return {"status": "success", "message": "Đã bắt đầu tiến trình quét Follower toàn bộ nick GPM ngầm."}

@app.post("/api/profiles/scan-stop")
def stop_all_profiles_scan():
    res = tiktok_tracker.stop_scan()
    if isinstance(res, dict) and "status" not in res:
        res["status"] = "success" if res.get("success") else "error"
    return res

@app.get("/api/profiles/scan-progress")
def get_profiles_scan_progress():
    return tiktok_tracker.get_scan_progress()

@app.get("/api/profiles/session-status")
def get_profiles_session_status():
    """
    Trả về trạng thái session cookie của từng GPM profile trên ổ đĩa máy cục bộ.
    ZeroRAM: đọc trực tiếp từ thư mục profile GPMLogin (ExportCookies.json).
    """
    from backend.modules.gpm_profile_reader import list_gpm_profiles_status, is_gpm_reader_available, get_gpm_storage_path
    status = list_gpm_profiles_status()
    profiles = status.get("profiles", [])
    session_map = {
        p["profile_id"]: {
            "gpm_id": p["profile_id"],
            "has_session_file": p["has_cookie_file"],
            "has_auth_cookie": p["has_sessionid"],
            "is_valid": p["has_sessionid"],
            "last_updated": p.get("last_updated")
        } 
        for p in profiles
    }
    return {
        "session_reader_available": is_gpm_reader_available(),
        "storage_path": get_gpm_storage_path(),
        "total_sessions": status.get("total_profiles", 0),
        "valid_sessions": status.get("logged_in_count", 0),
        "profiles": profiles,
        "session_map": session_map,
    }

@app.put("/api/profiles/{gpm_id}/username")
def update_profile_username(gpm_id: str, req: UpdateProfileUsernameRequest):
    if not req.username or not req.username.strip():
        raise HTTPException(status_code=400, detail="Username TikTok không được để trống!")
    cleaned_u = req.username.strip().replace("@", "")
    cleaned_nick = (req.nickname or "").strip()
    cleaned_uid = (req.tiktok_uid or "").strip()
    cleaned_sec = (req.sec_uid or "").strip()
    cleaned_country = (req.country or "").strip().upper()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE gpm_profiles 
            SET tiktok_username = ?,
                tiktok_nickname = COALESCE(NULLIF(?, ''), tiktok_nickname),
                tiktok_uid = COALESCE(NULLIF(?, ''), tiktok_uid),
                sec_uid = COALESCE(NULLIF(?, ''), sec_uid),
                browser_type = COALESCE(NULLIF(?, ''), browser_type),
                platform = COALESCE(NULLIF(?, ''), platform),
                country = ?,
                group_name = CASE WHEN ? IS NOT NULL THEN ? ELSE group_name END,
                campaign = CASE WHEN ? IS NOT NULL THEN ? ELSE campaign END,
                total_views = CASE WHEN ? IS NOT NULL AND ? >= 0 THEN ? ELSE total_views END
            WHERE gpm_id = ?
        """, (cleaned_u, cleaned_nick, cleaned_uid, cleaned_sec, req.browser_type or 'gpm', req.platform or 'tiktok', cleaned_country,
              req.group_name, (req.group_name or "").strip() if req.group_name is not None else None,
              req.campaign, (req.campaign or "").strip() if req.campaign is not None else None,
              req.total_views, req.total_views if req.total_views is not None else -1, int(req.total_views) if req.total_views is not None else 0,
              gpm_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    wireproxy_assigned = False
    wireproxy_url = None
    try:
        from backend.modules.proxy_pool import proxy_pool_manager
        if cleaned_country and cleaned_country != "NONE":
            item = proxy_pool_manager.get_proxy_for_country(cleaned_country)
            wireproxy_url = item.raw_proxy_url if item else None
            if wireproxy_url:
                conn = get_connection()
                try:
                    c = conn.cursor()
                    c.execute("UPDATE gpm_profiles SET raw_proxy = ? WHERE gpm_id = ?", (wireproxy_url, gpm_id))
                    conn.commit()
                    conn.close()
                finally:
                    conn.close()

                if gpm_client.update_profile_proxy(gpm_id, wireproxy_url):
                    wireproxy_assigned = True
                    log_event("INFO", f"⚡ Đã tự động gán proxy ({wireproxy_url}) cho GPM profile {gpm_id}")
        elif cleaned_country == "NONE":
            conn = get_connection()
            try:
                c = conn.cursor()
                c.execute("UPDATE gpm_profiles SET raw_proxy = '' WHERE gpm_id = ?", (gpm_id,))
                conn.commit()
                conn.close()
            finally:
                conn.close()
            gpm_client.update_profile_proxy(gpm_id, "")
    except Exception as wp_err:
        log_event("WARNING", f"Lỗi gán proxy tự động: {wp_err}")

    log_event("INFO", f"Đã cập nhật TikTok username @{cleaned_u} ({cleaned_nick}) - Quốc gia: {cleaned_country or 'Mặc định'} cho GPM profile {gpm_id}")
    return {
        "status": "success",
        "gpm_id": gpm_id,
        "username": cleaned_u,
        "nickname": cleaned_nick,
        "tiktok_uid": cleaned_uid,
        "sec_uid": cleaned_sec,
        "country": cleaned_country,
        "wireproxy_assigned": wireproxy_assigned,
        "proxy_url": wireproxy_url,
        "vpn_triggered": False
    }

@app.put("/api/profiles/{gpm_id}/country")
@app.post("/api/profiles/{gpm_id}/country")
def update_profile_country(gpm_id: str, req: UpdateProfileCountryRequest):
    cleaned_country = (req.country or "").strip().upper()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE gpm_profiles SET country = ? WHERE gpm_id = ?", (cleaned_country, gpm_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    proxy_assigned = False
    proxy_url = None
    gpm_synced = False
    try:
        from backend.modules.proxy_pool import proxy_pool_manager

        if cleaned_country and cleaned_country != "NONE":
            item = proxy_pool_manager.get_proxy_for_country(cleaned_country)
            if item:
                proxy_url = item.raw_proxy_url

            if proxy_url:
                proxy_assigned = True
                conn = get_connection()
                try:
                    c = conn.cursor()
                    c.execute("UPDATE gpm_profiles SET raw_proxy = ? WHERE gpm_id = ?", (proxy_url, gpm_id))
                    conn.commit()
                    conn.close()
                finally:
                    conn.close()

                if gpm_client.update_profile_proxy(gpm_id, proxy_url):
                    gpm_synced = True
                    log_event("INFO", f"⚡ Đã tự động gán proxy ({proxy_url}) cho GPM profile {gpm_id}")
        elif cleaned_country == "NONE" or not cleaned_country:
            conn = get_connection()
            try:
                c = conn.cursor()
                c.execute("UPDATE gpm_profiles SET raw_proxy = '' WHERE gpm_id = ?", (gpm_id,))
                conn.commit()
                conn.close()
            finally:
                conn.close()

            gpm_client.update_profile_proxy(gpm_id, "")
            gpm_synced = True
            log_event("INFO", f"🌐 Đã gỡ bỏ proxy cho GPM profile {gpm_id} (Dùng Direct IP)")
    except Exception as e:
        log_event("WARNING", f"Lỗi gán proxy: {e}")

    log_event("INFO", f"Đã cập nhật quốc gia {cleaned_country} cho GPM profile {gpm_id}")
    return {
        "status": "success",
        "gpm_id": gpm_id,
        "country": cleaned_country,
        "wireproxy_assigned": proxy_assigned,
        "gpm_synced": gpm_synced,
        "proxy_url": proxy_url
    }

# --- CÁC ENDPOINT QUẢN LÝ IP PROXY POOL MỚI (Webshare, Static Residential) ---

@app.get("/api/proxy/summary")
def get_proxy_summary():
    from backend.modules.proxy_pool import proxy_pool_manager
    return proxy_pool_manager.get_summary()

@app.get("/api/proxy/countries")
def get_proxy_countries():
    from backend.modules.proxy_pool import proxy_pool_manager
    return proxy_pool_manager.get_available_countries()

@app.post("/api/proxy/test-all")
def test_all_proxies_endpoint(background: bool = True):
    from backend.modules.proxy_pool import proxy_pool_manager
    return proxy_pool_manager.test_all_proxies(background=background)

@app.post("/api/proxy/test/{proxy_key:path}")
def test_single_proxy_endpoint(proxy_key: str):
    from backend.modules.proxy_pool import proxy_pool_manager
    return proxy_pool_manager.test_single_proxy(proxy_key)

@app.post("/api/proxy/rescan")
def rescan_proxies_endpoint():
    from backend.modules.proxy_pool import proxy_pool_manager
    count = proxy_pool_manager.reload_from_files()
    summary = proxy_pool_manager.get_summary()
    return {
        "status": "success",
        "total_loaded": count,
        "summary": summary
    }

@app.put("/api/profiles/{gpm_id}/proxy")
@app.post("/api/profiles/{gpm_id}/proxy")
def set_profile_proxy(gpm_id: str, req: AssignProfileProxyRequest):
    from backend.modules.proxy_pool import proxy_pool_manager
    res = proxy_pool_manager.assign_proxy_to_profile(gpm_id, req.proxy)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Lỗi gán proxy"))
    return res

@app.post("/api/gpm/bulk-assign-proxy")
def bulk_assign_proxies_endpoint(req: BulkAssignProxyRequest):
    from backend.modules.proxy_pool import proxy_pool_manager
    res = proxy_pool_manager.bulk_assign_proxies(
        gpm_ids=req.gpm_ids,
        mode=req.mode or "round_robin",
        target_value=req.target_value or ""
    )
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Lỗi gán proxy hàng loạt"))
    return res

@app.post("/api/vpn/wireproxy/batch-assign")
def batch_assign_wireproxy(req: BatchAssignCountryRequest):
    country = (req.country or "").strip().upper()
    if not country:
        raise HTTPException(status_code=400, detail="Mã quốc gia không được để trống")

    from backend.modules.proxy_pool import proxy_pool_manager

    conn = get_connection()
    try:
        cursor = conn.cursor()
        success_count = 0
        gpm_updated = 0
        assigned_proxies = []

        for gid in req.gpm_ids:
            proxy_url = ""
            if country != "NONE":
                item = proxy_pool_manager.get_proxy_for_country(country)
                proxy_url = item.raw_proxy_url if item else ""

            cursor.execute("UPDATE gpm_profiles SET country = ?, raw_proxy = ? WHERE gpm_id = ?", (country, proxy_url, gid))
            success_count += 1
            if proxy_url or country == "NONE":
                if gpm_client.update_profile_proxy(gid, proxy_url):
                    gpm_updated += 1
            if proxy_url:
                assigned_proxies.append(proxy_url)

        conn.commit()
        conn.close()
    finally:
        conn.close()

    log_event("INFO", f"Đã gán quốc gia {country} cho {success_count} profiles (GPMLogin đã đồng bộ: {gpm_updated})")
    return {
        "status": "success",
        "total_assigned": success_count,
        "gpm_synced": gpm_updated,
        "country": country,
        "sample_proxy": assigned_proxies[0] if assigned_proxies else ""
    }

@app.post("/api/vpn/wireproxy/open-folder")
def open_wireproxy_folder():
    from backend.config import VPN_CONFIGS_DIR
    try:
        if sys.platform == "win32":
            os.startfile(str(VPN_CONFIGS_DIR))
        return {"status": "success", "folder": str(VPN_CONFIGS_DIR)}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/api/profiles/{gpm_id}/proton-vpn")
def connect_profile_proton_vpn(gpm_id: str, req: Optional[ConnectProtonVpnRequest] = None):
    country = (req.country if req else "") or ""
    keep_open = req.keep_browser_open if req else True

    if not country:
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT country FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
            row = cur.fetchone()
            conn.close()
        finally:
            conn.close()
        if row and row["country"]:
            country = row["country"]
        else:
            country = "US"

    from backend.modules.proton_vpn_controller import proton_vpn_controller
    res = proton_vpn_controller.connect_profile_vpn(gpm_id, country, keep_browser_open=keep_open)
    return res

@app.put("/api/profiles/{gpm_id}/notify-status")
@app.post("/api/profiles/{gpm_id}/notify-status")
def update_profile_notify_status(gpm_id: str, req: UpdateProfileNotifyStatusRequest):
    valid_statuses = {"tracking", "sent", "muted"}
    status = (req.status or "").strip().lower()
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail="Trạng thái không hợp lệ (phải là tracking, sent, hoặc muted)")
    
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")
    
        profile_name = row["name"]
        cursor.execute("UPDATE gpm_profiles SET notify_status = ? WHERE gpm_id = ?", (status, gpm_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    status_labels = {
        "tracking": "Đang theo dõi",
        "sent": "Đã gửi thông báo",
        "muted": "Bỏ theo dõi"
    }
    label = status_labels.get(status, status)
    log_event("INFO", f"Đã cập nhật trạng thái theo dõi 10K cho profile '{profile_name}' thành: {label}")
    return {"status": "success", "gpm_id": gpm_id, "notify_status": status, "label": label}

@app.put("/api/profiles/{gpm_id}/creator-program")
@app.post("/api/profiles/{gpm_id}/creator-program")
def update_profile_creator_program(gpm_id: str, req: UpdateCreatorProgramRequest):
    valid_statuses = {"active", "banned", "not_enrolled", "ineligible", "unknown"}
    status = (req.status or "").strip().lower()
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail="Trạng thái Creator Program không hợp lệ")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")

        profile_name = row["name"]
        cursor.execute("UPDATE gpm_profiles SET creator_program = ? WHERE gpm_id = ?", (status, gpm_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", f"Đã cập nhật trạng thái Creator Program cho profile '{profile_name}' thành: {status}")
    return {"status": "success", "gpm_id": gpm_id, "creator_program": status}

class SyncProfileVideosRequest(BaseModel):
    videos: List[Dict[str, Any]]

@app.put("/api/profiles/{gpm_id}/flop-status")
@app.post("/api/profiles/{gpm_id}/flop-status")
def update_profile_flop_status(gpm_id: str, req: UpdateFlopStatusRequest):
    valid_statuses = {"0_view", "200_view", "good", "unstable", "new"}
    status = (req.status or "").strip().lower()
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail="Trạng thái Flop không hợp lệ (0_view, 200_view, good, unstable, new)")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")

        profile_name = row["name"]
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            UPDATE gpm_profiles SET
                flop_status = ?,
                flop_since = ?,
                consecutive_0_count = 0,
                flop_recovering = 0
            WHERE gpm_id = ?
        """, (status, now_str, gpm_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    log_event("INFO", f"Đã cập nhật tình trạng Flop thủ công cho profile '{profile_name}' thành: {status}")
    return {"status": "success", "gpm_id": gpm_id, "flop_status": status, "flop_since": now_str}

@app.post("/api/profiles/{gpm_id}/sync-videos")
def sync_profile_videos_endpoint(gpm_id: str, req: SyncProfileVideosRequest):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")

    from backend.modules.channel_evaluator import upsert_profile_videos, recalculate_profile_flop
    inserted = upsert_profile_videos(row["id"], req.videos)
    eval_res = recalculate_profile_flop(row["id"])
    return {"status": "success", "profile_name": row["name"], "synced_videos": inserted, "evaluation": eval_res}

@app.post("/api/profiles/{gpm_id}/recalculate-flop")
def recalculate_profile_flop_endpoint(gpm_id: str):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy profile GPMLogin")

    from backend.modules.channel_evaluator import recalculate_profile_flop
    eval_res = recalculate_profile_flop(row["id"])
    return {"status": "success", "profile_name": row["name"], "evaluation": eval_res}

@app.get("/api/settings/follower-scheduler")
def get_follower_scheduler_settings():
    from backend.database import get_follower_thresholds, get_setting
    thresholds = get_follower_thresholds()
    return {
        "enabled": scheduler.follower_scan_enabled,
        "mode": scheduler.follower_scan_mode,
        "times": scheduler.follower_scan_times,
        "interval_hours": scheduler.follower_scan_interval_hours,
        "follower_threshold_tiktok": thresholds["tiktok"],
        "follower_threshold_youtube": thresholds["youtube"],
        "follower_threshold_facebook": thresholds["facebook"],
        "profile_sync_concurrent_workers": int(get_setting("profile_sync_concurrent_workers", "3") or 3),
        "last_scan": getattr(scheduler, "last_follower_scan", 0),
        "is_scanning": getattr(tiktok_tracker, "_is_scanning_all", False)
    }

@app.post("/api/settings/follower-scheduler")
def save_follower_scheduler_settings(req: FollowerSchedulerRequest):
    if req.interval_hours is not None and (req.interval_hours < 1 or req.interval_hours > 48):
        raise HTTPException(status_code=400, detail="Khoảng cách giữa các lần quét phải từ 1 đến 48 giờ!")
    if req.mode == "times" and req.times:
        for t in req.times.split(","):
            t = t.strip()
            if t and not is_valid_hhmm(t):
                raise HTTPException(status_code=400, detail=f"Khung giờ '{t}' không đúng định dạng HH:MM (00:00 - 23:59)!")

    scheduler.update_follower_config(
        enabled=req.enabled,
        mode=req.mode,
        times=req.times,
        interval_hours=req.interval_hours
    )
    try:
        from backend.database import set_setting, recalculate_profiles_eligibility
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('follower_scan_enabled', ?)", ("1" if req.enabled else "0",))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('follower_scan_mode', ?)", (req.mode,))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('follower_scan_times', ?)", (req.times or "08:00, 20:00",))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('follower_scan_interval_hours', ?)", (str(req.interval_hours or 6),))
            conn.commit()
            conn.close()
        finally:
            conn.close()

        if req.profile_sync_concurrent_workers is not None:
            p_workers = max(1, min(10, req.profile_sync_concurrent_workers))
            set_setting("profile_sync_concurrent_workers", str(p_workers))
        if req.follower_threshold_tiktok is not None:
            set_setting("follower_threshold_tiktok", str(max(1, req.follower_threshold_tiktok)))
        if req.follower_threshold_youtube is not None:
            set_setting("follower_threshold_youtube", str(max(1, req.follower_threshold_youtube)))
        if req.follower_threshold_facebook is not None:
            set_setting("follower_threshold_facebook", str(max(1, req.follower_threshold_facebook)))
        recalculate_profiles_eligibility()
    except Exception as e:
        log_event("WARNING", f"Lỗi lưu cấu hình scheduler vào settings: {e}")

    log_event("INFO", f"Đã lưu cấu hình lịch quét định kỳ TikTok: Bật={req.enabled}, Chế độ={req.mode}, Giờ={req.times}, Khoảng cách={req.interval_hours}h")
    return {"status": "success", "message": "Đã lưu cài đặt lịch quét định kỳ thành công"}

# --- System Tray & Auto-Start Settings ---
@app.get("/api/settings/system-tray")
def get_system_tray_settings():
    from backend.modules.tray_manager import is_autostart_enabled, is_minimize_to_tray_enabled
    return {
        "status": "success",
        "autostart": is_autostart_enabled(),
        "minimize_to_tray": is_minimize_to_tray_enabled()
    }

@app.post("/api/settings/system-tray")
def save_system_tray_settings(req: SystemTraySettingsRequest):
    from backend.modules.tray_manager import (
        set_autostart, 
        set_minimize_to_tray, 
        is_autostart_enabled, 
        is_minimize_to_tray_enabled
    )
    if req.autostart is not None:
        set_autostart(req.autostart)
    if req.minimize_to_tray is not None:
        set_minimize_to_tray(req.minimize_to_tray)
    return {
        "status": "success",
        "autostart": is_autostart_enabled(),
        "minimize_to_tray": is_minimize_to_tray_enabled(),
        "message": "Đã lưu cài đặt Khay Hệ Thống & Khởi Động thành công!"
    }

# --- Telegram Alert Channels Management ---
@app.get("/api/telegram/channels")
def get_telegram_channels():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, chat_id, is_active, notify_10k, notify_issues, notify_daily_report, daily_report_time, last_daily_report, created_at "
            "FROM telegram_channels ORDER BY id ASC"
        )
        rows = cursor.fetchall()
        conn.close()
    finally:
        conn.close()
    channels = [dict(r) for r in rows]
    return {
        "status": "success",
        "channels": channels,
        "total": len(channels),
        "active_count": sum(1 for c in channels if c.get("is_active"))
    }

@app.post("/api/telegram/channels")
def create_telegram_channel(req: TelegramChannelCreateRequest):
    name = (req.name or "").strip()
    chat_id = (req.chat_id or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tên kênh không được để trống")
    if not chat_id:
        raise HTTPException(status_code=400, detail="Chat ID không được để trống")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        is_active_int = 1 if req.is_active else 0
        notify_10k_int = 1 if req.notify_10k else 0
        notify_issues_int = 1 if req.notify_issues else 0
        notify_daily_int = 1 if req.notify_daily_report else 0
        daily_time = (req.daily_report_time or "21:00").strip()
        if daily_time and not is_valid_hhmm(daily_time):
            raise HTTPException(status_code=400, detail="Khung giờ báo cáo phải có định dạng HH:MM (00:00 - 23:59)!")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        cursor.execute(
            "INSERT INTO telegram_channels (name, chat_id, is_active, notify_10k, notify_issues, notify_daily_report, daily_report_time, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (name, chat_id, is_active_int, notify_10k_int, notify_issues_int, notify_daily_int, daily_time, now_str)
        )
        new_id = cursor.lastrowid
        conn.commit()
        conn.close()
    finally:
        conn.close()

    log_event("INFO", f"Đã thêm kênh Telegram mới: {name} ({chat_id})")
    return {
        "status": "success",
        "message": f"Đã thêm kênh Telegram '{name}' thành công",
        "channel": {
            "id": new_id,
            "name": name,
            "chat_id": chat_id,
            "is_active": is_active_int,
            "notify_10k": notify_10k_int,
            "notify_issues": notify_issues_int,
            "notify_daily_report": notify_daily_int,
            "daily_report_time": daily_time,
            "created_at": now_str
        }
    }

@app.put("/api/telegram/channels/{channel_id}")
def update_telegram_channel(channel_id: int, req: TelegramChannelUpdateRequest):
    name = (req.name or "").strip()
    chat_id = (req.chat_id or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tên kênh không được để trống")
    if not chat_id:
        raise HTTPException(status_code=400, detail="Chat ID không được để trống")

    daily_time = (req.daily_report_time or "21:00").strip()
    if daily_time and not is_valid_hhmm(daily_time):
        raise HTTPException(status_code=400, detail="Khung giờ báo cáo phải có định dạng HH:MM (00:00 - 23:59)!")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM telegram_channels WHERE id = ?", (channel_id,))
        if not cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy kênh Telegram")

        is_active_int = 1 if req.is_active else 0
        notify_10k_int = 1 if req.notify_10k else 0
        notify_issues_int = 1 if req.notify_issues else 0
        notify_daily_int = 1 if req.notify_daily_report else 0

        cursor.execute(
            "UPDATE telegram_channels SET name = ?, chat_id = ?, is_active = ?, notify_10k = ?, notify_issues = ?, notify_daily_report = ?, daily_report_time = ? WHERE id = ?",
            (name, chat_id, is_active_int, notify_10k_int, notify_issues_int, notify_daily_int, daily_time, channel_id)
        )
        conn.commit()
        conn.close()
    finally:
        conn.close()

    log_event("INFO", f"Đã cập nhật kênh Telegram #{channel_id}: {name} ({chat_id}) - Bật: {bool(is_active_int)}")
    return {
        "status": "success",
        "message": f"Đã cập nhật kênh '{name}' thành công",
        "channel": {
            "id": channel_id,
            "name": name,
            "chat_id": chat_id,
            "is_active": is_active_int,
            "notify_10k": notify_10k_int,
            "notify_issues": notify_issues_int,
            "notify_daily_report": notify_daily_int,
            "daily_report_time": daily_time
        }
    }

@app.patch("/api/telegram/channels/{channel_id}/toggle")
def toggle_telegram_channel(channel_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, is_active FROM telegram_channels WHERE id = ?", (channel_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy kênh Telegram")

        new_active = 0 if row["is_active"] else 1
        cursor.execute("UPDATE telegram_channels SET is_active = ? WHERE id = ?", (new_active, channel_id))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    action_str = "BẬT" if new_active == 1 else "TẮT"
    log_event("INFO", f"Đã {action_str} nhận thông báo cho kênh Telegram: {row['name']} (#{channel_id})")
    return {
        "status": "success",
        "id": channel_id,
        "is_active": new_active,
        "message": f"Đã {action_str} kênh '{row['name']}'"
    }

@app.delete("/api/telegram/channels/{channel_id}")
def delete_telegram_channel(channel_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM telegram_channels WHERE id = ?", (channel_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy kênh Telegram")

        ch_name = row["name"]
        cursor.execute("DELETE FROM telegram_channels WHERE id = ?", (channel_id,))
        conn.commit()
        conn.close()
    finally:
        conn.close()

    log_event("INFO", f"Đã xóa kênh Telegram: {ch_name} (#{channel_id})")
    return {
        "status": "success",
        "message": f"Đã xóa kênh Telegram '{ch_name}'"
    }

@app.post("/api/telegram/channels/{channel_id}/test")
def test_specific_telegram_channel(channel_id: int, mode: Optional[str] = "connection"):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, chat_id, notify_10k, notify_issues, notify_daily_report, daily_report_time FROM telegram_channels WHERE id = ?", (channel_id,))
        row = cursor.fetchone()
        conn.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh Telegram")

    bot_token = notifier.get_bot_token()
    if not bot_token:
        return {"status": "failed", "message": "Chưa cấu hình Telegram Bot Token"}

    now_str = datetime.now().strftime("%H:%M:%S %d/%m/%Y")
    
    # Test Issue Alert
    if mode == "issue":
        result = notifier.send_issue_alert_detailed(
            title="Lỗi Kết Nối GPMLogin & Proxy (Demo)",
            message="Không thể mở profile GPM ID 'abcdef123': Proxy SOCKS5 timed out sau 15 giây.",
            solution="1. Mở phần mềm GPMLogin trên máy.\n2. Kiểm tra proxy của profile (nhấn Check Proxy).\n3. Đổi proxy mới nếu proxy cũ đã hết hạn.",
            severity="HIGH",
            details="Profile: Profile Demo #01 | Proxy: 123.45.67.89:1080",
            target_chat_id=row["chat_id"]
        )
        return {
            "status": "success" if result.get("success") else "failed",
            "message": result.get("message")
        }
    
    # 3. Test Daily Report
    elif mode == "daily_report":
        result = notifier.send_daily_report(target_chat_id=row["chat_id"])
        return {
            "status": "success" if result.get("success") else "failed",
            "message": result.get("message")
        }

    # 4. Mặc định: Test kết nối chung
    types_active = []
    if row["notify_10k"]: types_active.append("🌟 Cảnh báo 10K Follower")
    if row["notify_issues"]: types_active.append("⚠️ Cảnh báo sự cố & cách khắc phục")
    if row["notify_daily_report"]: types_active.append(f"📊 Báo cáo hàng ngày ({row['daily_report_time'] or '21:00'})")
    types_str = "\n".join([f"• {t}" for t in types_active]) if types_active else "• (Chưa bật loại thông báo nào)"

    msg = (
        "🔔 *[CLIPFLOW] KIỂM TRA KẾT NỐI KÊNH THÀNH CÔNG!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📢 *Tên Kênh:* `{row['name']}`\n"
        f"🆔 *Chat ID:* `{row['chat_id']}`\n"
        f"⏰ *Thời gian:* `{now_str}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "📋 *Loại thông báo đang đăng ký nhận:*\n"
        f"{types_str}\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "✅ Kênh này đã sẵn sàng hoạt động cùng ClipFlow Auto-Pilot!"
    )
    ok, err_msg = notifier.send_message_to_chat(bot_token, row["chat_id"], msg)
    if ok:
        log_event("INFO", f"Đã gửi test alert thành công tới kênh Telegram '{row['name']}' ({row['chat_id']})")
        return {"status": "success", "message": f"Đã gửi tin nhắn thử nghiệm thành công tới '{row['name']}'"}
    else:
        log_event("ERROR", f"Gửi test alert thất bại tới kênh '{row['name']}': {err_msg}")
        return {"status": "failed", "message": f"Lỗi gửi tin nhắn: {err_msg}"}

@app.post("/api/telegram/test-issue-alert")
def test_telegram_issue_alert():
    """Gửi tin nhắn cảnh báo sự cố thử nghiệm kèm hướng dẫn khắc phục tới các kênh nhận notify_issues"""
    result = notifier.send_issue_alert_detailed(
        title="Lỗi Đăng Video TikTok (Thử Nghiệm)",
        message="Không thể click nút 'Đăng' do phiên đăng nhập trên GPMLogin hết hạn hoặc cần Captcha.",
        solution="1. Mở GPMLogin trên máy tính, vào Profile bị lỗi.\n2. Đăng nhập lại TikTok và lưu phiên.\n3. Nhấn 'Thử Lại' tác vụ trong tab Quản Lý Upload.",
        severity="HIGH",
        details="Tài khoản: @mmo_demo_us | Profile: US_Farm_01"
    )
    return {
        "status": "success" if result.get("success") else "failed",
        "message": result.get("message", "Đã gửi cảnh báo sự cố thử nghiệm"),
        "sent_count": result.get("sent_count", 0),
        "total_active": result.get("total_active", 0),
        "channels": result.get("channels", [])
    }

@app.post("/api/telegram/send-issue-alert")
def send_telegram_issue_alert(req: TelegramSendIssueRequest):
    """Gửi cảnh báo sự cố cụ thể tới các kênh hoặc kênh chỉ định"""
    target_chat = None
    if req.channel_id:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT chat_id FROM telegram_channels WHERE id = ?", (req.channel_id,))
            row = cursor.fetchone()
            conn.close()
        finally:
            conn.close()
        if row:
            target_chat = row["chat_id"]

    ok = notifier.send_issue_alert(
        title=req.title,
        message=req.message,
        solution=req.solution or "",
        severity=req.severity or "ERROR",
        details=req.details or "",
        target_chat_id=target_chat,
        force=True
    )
    return {
        "status": "success" if ok else "failed",
        "message": "Đã gửi cảnh báo sự cố tới Telegram" if ok else "Gửi cảnh báo sự cố thất bại"
    }

@app.get("/api/telegram/daily-report-preview")
def preview_daily_report(date: Optional[str] = None):
    """Xem trước nội dung báo cáo hoạt động hàng ngày"""
    data = notifier.build_daily_report_data(report_date=date)
    text = notifier.format_daily_report_message(data)
    return {
        "status": "success",
        "report_date": data.get("report_date"),
        "preview_text": text,
        "summary": {
            "total_uploads": data.get("total_uploads"),
            "success_uploads": data.get("success_uploads"),
            "failed_uploads": data.get("failed_uploads"),
            "total_ai_cost_usd": data.get("total_ai_cost_usd"),
            "total_ai_cost_vnd": data.get("total_ai_cost_vnd")
        }
    }

@app.post("/api/telegram/send-daily-report")
def send_daily_report_now(req: Optional[TelegramSendReportRequest] = None):
    """Gửi ngay lập tức Báo cáo hoạt động ngày tới các kênh nhận notify_daily_report (hoặc kênh chỉ định)"""
    target_chat = None
    rep_date = None
    if req:
        rep_date = req.report_date
        if req.channel_id:
            conn = get_connection()
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT chat_id FROM telegram_channels WHERE id = ?", (req.channel_id,))
                row = cursor.fetchone()
                conn.close()
            finally:
                conn.close()
            if row:
                target_chat = row["chat_id"]

    result = notifier.send_daily_report(report_date=rep_date, target_chat_id=target_chat)
    return {
        "status": "success" if result.get("success") else "failed",
        "message": result.get("message", "Đã gửi báo cáo ngày"),
        "sent_count": result.get("sent_count", 0),
        "total_active": result.get("total_active", 0),
        "channels": result.get("channels", [])
    }

# --- API Key Management & Settings Persistence ---
@app.get("/api/settings/keys")
def get_api_keys():
    import os
    import backend.config as cfg
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM settings")
        db_settings = dict(cursor.fetchall())
        conn.close()
    finally:
        conn.close()

    raw = (db_settings.get("YOUTUBE_API_KEYS") or db_settings.get("YOUTUBE_API_KEY") or os.getenv("YOUTUBE_API_KEYS") or os.getenv("YOUTUBE_API_KEY") or "").strip()
    deepseek = (db_settings.get("DEEPSEEK_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or cfg.DEEPSEEK_API_KEY or "").strip()
    gemini = (db_settings.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY") or cfg.GEMINI_API_KEY or "").strip()
    gemini_base_url = (db_settings.get("GEMINI_BASE_URL") or os.getenv("GEMINI_BASE_URL") or "").strip().rstrip("/")
    openai = (db_settings.get("OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY") or cfg.OPENAI_API_KEY or "").strip()
    pexels = (db_settings.get("PEXELS_API_KEY") or os.getenv("PEXELS_API_KEY") or "").strip()
    pixabay = (db_settings.get("PIXABAY_API_KEY") or os.getenv("PIXABAY_API_KEY") or "").strip()
    pollinations = (db_settings.get("POLLINATIONS_API_KEY") or os.getenv("POLLINATIONS_API_KEY") or "").strip()
    fal_key = (db_settings.get("FAL_KEY") or db_settings.get("FAL_API_KEY") or os.getenv("FAL_KEY") or "").strip()
    kling_ak = (db_settings.get("KLING_ACCESS_KEY") or os.getenv("KLING_ACCESS_KEY") or "").strip()
    kling_sk = (db_settings.get("KLING_SECRET_KEY") or os.getenv("KLING_SECRET_KEY") or "").strip()
    elevenlabs_key = ""
    ai_provider = os.getenv("AI_PROVIDER", db_settings.get("AI_PROVIDER", cfg.AI_PROVIDER))
    deepseek_model = os.getenv("DEEPSEEK_MODEL", db_settings.get("DEEPSEEK_MODEL", cfg.DEEPSEEK_MODEL))
    gemini_model = os.getenv("GEMINI_MODEL", db_settings.get("GEMINI_MODEL", cfg.GEMINI_MODEL))
    openai_model = os.getenv("OPENAI_MODEL", db_settings.get("OPENAI_MODEL", cfg.OPENAI_MODEL))
    whisper_size = os.getenv("WHISPER_MODEL_SIZE", db_settings.get("WHISPER_MODEL_SIZE", cfg.WHISPER_MODEL_SIZE))
    enable_subs = os.getenv("ENABLE_DYNAMIC_SUBTITLES", db_settings.get("ENABLE_DYNAMIC_SUBTITLES", "true")).lower() in ("true", "1", "yes")
    enable_anti = os.getenv("ENABLE_ANTI_DETECT", db_settings.get("ENABLE_ANTI_DETECT", "true")).lower() in ("true", "1", "yes")
    tele_token = os.getenv("TELEGRAM_BOT_TOKEN", db_settings.get("TELEGRAM_BOT_TOKEN", cfg.TELEGRAM_BOT_TOKEN))
    tele_chat = os.getenv("TELEGRAM_CHAT_ID", db_settings.get("TELEGRAM_CHAT_ID", cfg.TELEGRAM_CHAT_ID))
    gpm_url = os.getenv("GPM_API_BASE_URL", db_settings.get("GPM_API_BASE_URL", cfg.GPM_API_BASE_URL))
    adspower_url = os.getenv("ADSPOWER_API_BASE_URL", db_settings.get("ADSPOWER_API_BASE_URL", "http://local.adspower.net:50325"))
    dolphin_url = os.getenv("DOLPHIN_API_BASE_URL", db_settings.get("DOLPHIN_API_BASE_URL", "http://localhost:3001/v1.0"))
    app_language = db_settings.get("APP_LANGUAGE") or os.getenv("APP_LANGUAGE", "vi")
    app_theme = db_settings.get("APP_THEME") or os.getenv("APP_THEME", "dark")

    from backend.database import get_follower_thresholds
    thresholds = get_follower_thresholds()

    sub_style = os.getenv("SUBTITLE_STYLE", db_settings.get("SUBTITLE_STYLE", getattr(cfg, 'SUBTITLE_STYLE', 'karaoke_yellow')))
    sub_pos = os.getenv("SUBTITLE_POSITION", db_settings.get("SUBTITLE_POSITION", getattr(cfg, 'SUBTITLE_POSITION', 'center')))
    sub_size = int(os.getenv("SUBTITLE_FONT_SIZE", db_settings.get("SUBTITLE_FONT_SIZE", getattr(cfg, 'SUBTITLE_FONT_SIZE', 54))))

    from backend.modules.ai_addon.llm_curator import llm_curator
    pool_status = yt_scanner.key_pool.get_keys_status()
    ai_pools = llm_curator.get_pool_status()
    return {
        "youtube_api_keys": raw,
        "youtube_key_pool": pool_status,
        "ai_key_pools": ai_pools,
        "deepseek_api_key": deepseek,
        "gemini_api_key": gemini,
        "gemini_base_url": gemini_base_url,
        "openai_api_key": openai,
        "pexels_api_key": pexels,
        "pixabay_api_key": pixabay,
        "pollinations_api_key": pollinations,
        "fal_api_key": fal_key,
        "kling_access_key": kling_ak,
        "kling_secret_key": kling_sk,
        "ai_provider": ai_provider,
        "deepseek_model": deepseek_model,
        "gemini_model": gemini_model,
        "openai_model": openai_model,
        "whisper_model_size": whisper_size,
        "enable_dynamic_subtitles": enable_subs,
        "enable_anti_detect": enable_anti,
        "subtitle_style": sub_style,
        "subtitle_position": sub_pos,
        "subtitle_font_size": sub_size,
        "telegram_bot_token": tele_token,
        "telegram_chat_id": tele_chat,
        "gpm_api_base_url": gpm_url,
        "adspower_api_base_url": adspower_url,
        "dolphin_api_base_url": dolphin_url,
        "app_language": app_language,
        "app_theme": app_theme,
        "follower_threshold_tiktok": thresholds["tiktok"],
        "follower_threshold_youtube": thresholds["youtube"],
        "follower_threshold_facebook": thresholds["facebook"],
        "invisible_browser_automation": os.getenv("INVISIBLE_BROWSER_AUTOMATION", db_settings.get("INVISIBLE_BROWSER_AUTOMATION", "true")).lower() in ("true", "1", "yes"),
        "omocaptcha_api_key": (db_settings.get("OMOCAPTCHA_API_KEY") or os.getenv("OMOCAPTCHA_API_KEY") or "").strip(),
    }

@app.post("/api/settings/keys")
def save_api_keys(req: SaveApiKeysRequest):
    if req.subtitle_font_size is not None and (req.subtitle_font_size < 12 or req.subtitle_font_size > 120):
        raise HTTPException(status_code=400, detail="Cỡ chữ phụ đề phải từ 12 đến 120 pt!")
    if req.gpm_api_base_url is not None and req.gpm_api_base_url.strip():
        if not req.gpm_api_base_url.strip().lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Địa chỉ GPM API Base URL phải bắt đầu bằng http:// hoặc https://!")

    updates = {}
    if req.youtube_api_keys is not None:
        keys = [k.strip() for k in req.youtube_api_keys.replace(";", ",").replace("\n", ",").split(",") if k.strip()]
        raw = ",".join(keys)
        updates["YOUTUBE_API_KEY"] = raw
        updates["YOUTUBE_API_KEYS"] = raw
    if req.deepseek_api_key is not None:
        ds_keys = [k.strip() for k in req.deepseek_api_key.replace(";", ",").replace("\n", ",").split(",") if k.strip()]
        updates["DEEPSEEK_API_KEY"] = ",".join(ds_keys)
    if req.gemini_api_key is not None:
        gem_keys = [k.strip() for k in req.gemini_api_key.replace(";", ",").replace("\n", ",").split(",") if k.strip()]
        updates["GEMINI_API_KEY"] = ",".join(gem_keys)
    if req.gemini_base_url is not None:
        updates["GEMINI_BASE_URL"] = req.gemini_base_url.strip().rstrip("/")
    if req.openai_api_key is not None:
        oai_keys = [k.strip() for k in req.openai_api_key.replace(";", ",").replace("\n", ",").split(",") if k.strip()]
        updates["OPENAI_API_KEY"] = ",".join(oai_keys)
    if req.pexels_api_key is not None:
        updates["PEXELS_API_KEY"] = req.pexels_api_key.strip()
    if req.pixabay_api_key is not None:
        updates["PIXABAY_API_KEY"] = req.pixabay_api_key.strip()
    if req.pollinations_api_key is not None:
        updates["POLLINATIONS_API_KEY"] = req.pollinations_api_key.strip()
    if req.fal_api_key is not None:
        updates["FAL_KEY"] = req.fal_api_key.strip()
        updates["FAL_API_KEY"] = req.fal_api_key.strip()
    if req.kling_access_key is not None:
        updates["KLING_ACCESS_KEY"] = req.kling_access_key.strip()
    if req.kling_secret_key is not None:
        updates["KLING_SECRET_KEY"] = req.kling_secret_key.strip()

    if req.ai_provider is not None:
        updates["AI_PROVIDER"] = req.ai_provider.strip()
    if req.deepseek_model is not None:
        updates["DEEPSEEK_MODEL"] = req.deepseek_model.strip()
    if req.gemini_model is not None:
        updates["GEMINI_MODEL"] = req.gemini_model.strip()
    if req.openai_model is not None:
        updates["OPENAI_MODEL"] = req.openai_model.strip()
    if req.whisper_model_size is not None:
        updates["WHISPER_MODEL_SIZE"] = req.whisper_model_size.strip()
    if req.enable_dynamic_subtitles is not None:
        updates["ENABLE_DYNAMIC_SUBTITLES"] = "true" if req.enable_dynamic_subtitles else "false"
    if req.enable_anti_detect is not None:
        updates["ENABLE_ANTI_DETECT"] = "true" if req.enable_anti_detect else "false"
    if req.subtitle_style is not None:
        updates["SUBTITLE_STYLE"] = req.subtitle_style.strip()
    if req.subtitle_position is not None:
        updates["SUBTITLE_POSITION"] = req.subtitle_position.strip()
    if req.subtitle_font_size is not None:
        updates["SUBTITLE_FONT_SIZE"] = str(req.subtitle_font_size)
    if req.telegram_bot_token is not None:
        updates["TELEGRAM_BOT_TOKEN"] = req.telegram_bot_token.strip()
    if req.telegram_chat_id is not None:
        updates["TELEGRAM_CHAT_ID"] = req.telegram_chat_id.strip()
    if req.gpm_api_base_url is not None and req.gpm_api_base_url.strip():
        updates["GPM_API_BASE_URL"] = req.gpm_api_base_url.strip()
    if req.adspower_api_base_url is not None and req.adspower_api_base_url.strip():
        updates["ADSPOWER_API_BASE_URL"] = req.adspower_api_base_url.strip()
    if req.dolphin_api_base_url is not None and req.dolphin_api_base_url.strip():
        updates["DOLPHIN_API_BASE_URL"] = req.dolphin_api_base_url.strip()

    if req.app_language is not None and req.app_language.strip():
        updates["APP_LANGUAGE"] = req.app_language.strip().lower()
    if req.app_theme is not None and req.app_theme.strip():
        updates["APP_THEME"] = req.app_theme.strip().lower()
    if req.follower_threshold_tiktok is not None:
        updates["follower_threshold_tiktok"] = str(max(1, req.follower_threshold_tiktok))
    if req.follower_threshold_youtube is not None:
        updates["follower_threshold_youtube"] = str(max(1, req.follower_threshold_youtube))
    if req.follower_threshold_facebook is not None:
        updates["follower_threshold_facebook"] = str(max(1, req.follower_threshold_facebook))
    if req.invisible_browser_automation is not None:
        updates["INVISIBLE_BROWSER_AUTOMATION"] = "true" if req.invisible_browser_automation else "false"
    if req.omocaptcha_api_key is not None:
        updates["OMOCAPTCHA_API_KEY"] = req.omocaptcha_api_key.strip()

    # 1. Save to .env file
    save_env_config(updates)

    # 2. Persist to SQLite settings table
    try:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            for k, v in updates.items():
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))
            conn.commit()
            conn.close()
        finally:
            conn.close()

        # Tự động tính toán lại cờ chuẩn điều kiện cho dàn profile
        from backend.database import recalculate_profiles_eligibility
        recalculate_profiles_eligibility()
    except Exception as e:
        log_event("WARNING", f"Lỗi lưu cấu hình vào DB: {e}")

    if "YOUTUBE_API_KEYS" in updates:
        yt_scanner.reload_keys(updates["YOUTUBE_API_KEYS"])
    if "TELEGRAM_BOT_TOKEN" in updates:
        notifier.bot_token = updates["TELEGRAM_BOT_TOKEN"]

    # Tự động đồng bộ Key Pool cho các nhà cung cấp AI Cloud
    from backend.modules.ai_addon.llm_curator import llm_curator
    if "DEEPSEEK_API_KEY" in updates:
        llm_curator.pools["deepseek"].update_keys(updates["DEEPSEEK_API_KEY"])
    if "GEMINI_API_KEY" in updates:
        llm_curator.pools["gemini"].update_keys(updates["GEMINI_API_KEY"])
    if "OPENAI_API_KEY" in updates:
        llm_curator.pools["openai"].update_keys(updates["OPENAI_API_KEY"])
    log_event("INFO", f"Đã cập nhật cấu hình API keys và lưu vào DB: {list(updates.keys())}")
    return {"status": "ok", "message": "Đã lưu cấu hình thành công", "pool_size": yt_scanner.key_pool.total_keys}

@app.get("/api/settings/thresholds")
def get_threshold_settings():
    from backend.database import get_follower_thresholds
    return {"status": "success", "thresholds": get_follower_thresholds()}

@app.post("/api/settings/thresholds")
def save_threshold_settings(req: ThresholdSettingsRequest):
    from backend.database import set_setting, recalculate_profiles_eligibility, get_follower_thresholds
    if req.follower_threshold_tiktok is not None:
        set_setting("follower_threshold_tiktok", str(max(1, req.follower_threshold_tiktok)))
    if req.follower_threshold_youtube is not None:
        set_setting("follower_threshold_youtube", str(max(1, req.follower_threshold_youtube)))
    if req.follower_threshold_facebook is not None:
        set_setting("follower_threshold_facebook", str(max(1, req.follower_threshold_facebook)))
    recalculate_profiles_eligibility()
    return {"status": "success", "thresholds": get_follower_thresholds(), "message": "Đã lưu cài đặt ngưỡng thông báo thành công!"}

@app.get("/api/settings/ui-preferences")
def get_ui_preferences():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM settings WHERE key IN ('APP_LANGUAGE', 'APP_THEME')")
        rows = dict(cursor.fetchall())
        conn.close()
    finally:
        conn.close()
    return {
        "status": "success",
        "success": True,
        "language": rows.get("APP_LANGUAGE") or os.getenv("APP_LANGUAGE", "vi"),
        "theme": rows.get("APP_THEME") or os.getenv("APP_THEME", "dark")
    }

@app.post("/api/settings/ui-preferences")
def set_ui_preferences(req: UIPreferencesRequest):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        if req.language and req.language in ("vi", "en", "zh"):
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('APP_LANGUAGE', ?)", (req.language,))
        if req.theme and req.theme in ("dark", "light"):
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('APP_THEME', ?)", (req.theme,))
        conn.commit()
        conn.close()
    finally:
        conn.close()
    return {"status": "success", "success": True}

class UpdateSchedulerSettingsRequest(BaseModel):
    interval_minutes: int = 15
    upload_interval_seconds: int = 60
    auto_download: bool = True
    auto_render: bool = True
    save_by_channel_folder: bool = False
    max_videos_per_scan: int = 5
    channel_delay_seconds: int = 2
    auto_retry_enabled: bool = True
    max_retries: int = 2
    retry_delay_minutes: int = 15
    watchdog_enabled: bool = True
    stuck_timeout_minutes: int = 15
    min_account_cooldown_minutes: Optional[int] = 60
    max_parallel_uploads: Optional[int] = 1
    rss_concurrent_workers: Optional[int] = 3
    profile_sync_concurrent_workers: Optional[int] = 3
    download_dir: Optional[str] = None
    render_dir: Optional[str] = None

@app.get("/api/settings/defaults")
def get_default_settings():
    """Retrieve saved folder defaults and general configurations from SQLite."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM settings")
        settings_dict = dict(cursor.fetchall())
        conn.close()
    finally:
        conn.close()

    appdata_dl = str(DEFAULT_DOWNLOADS_DIR).replace("\\", "/")
    appdata_rd = str(DEFAULT_RENDERED_DIR).replace("\\", "/")

    return {
        "download_dir": (settings_dict.get("default_download_dir") or appdata_dl).replace("\\", "/"),
        "render_dir": (settings_dict.get("default_render_dir") or appdata_rd).replace("\\", "/"),
        "scheduler_running": settings_dict.get("scheduler_running", "1") == "1",
        "scheduler_interval_minutes": int(settings_dict.get("scheduler_interval_minutes", getattr(scheduler, "rss_interval_minutes", 15))),
        "upload_interval_seconds": int(settings_dict.get("upload_interval_seconds", getattr(scheduler, "upload_interval_seconds", 60))),
        "auto_download": settings_dict.get("auto_download", "1") == "1",
        "auto_render": settings_dict.get("auto_render", "1") == "1",
        "save_by_channel_folder": settings_dict.get("save_by_channel_folder", "0") == "1",
        "max_videos_per_scan": int(settings_dict.get("max_videos_per_scan", getattr(scheduler, "max_videos_per_scan", 5))),
        "channel_delay_seconds": int(settings_dict.get("channel_delay_seconds", getattr(scheduler, "channel_delay_seconds", 2)))
    }

@app.get("/api/settings/scheduler")
def get_scheduler_settings():
    """Get current scheduler configuration."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM settings")
        settings_dict = dict(cursor.fetchall())
        conn.close()
    finally:
        conn.close()

    appdata_dl = str(DEFAULT_DOWNLOADS_DIR).replace("\\", "/")
    appdata_rd = str(DEFAULT_RENDERED_DIR).replace("\\", "/")

    return {
        "status": "success",
        "download_dir": (settings_dict.get("default_download_dir") or appdata_dl).replace("\\", "/"),
        "render_dir": (settings_dict.get("default_render_dir") or appdata_rd).replace("\\", "/"),
        "interval_minutes": int(settings_dict.get("scheduler_interval_minutes", getattr(scheduler, "rss_interval_minutes", 15))),
        "upload_interval_seconds": int(settings_dict.get("upload_interval_seconds", getattr(scheduler, "upload_interval_seconds", 60))),
        "auto_download": settings_dict.get("auto_download", "1") == "1",
        "auto_render": settings_dict.get("auto_render", "1") == "1",
        "save_by_channel_folder": settings_dict.get("save_by_channel_folder", "0") == "1",
        "max_videos_per_scan": int(settings_dict.get("max_videos_per_scan", getattr(scheduler, "max_videos_per_scan", 5))),
        "channel_delay_seconds": int(settings_dict.get("channel_delay_seconds", getattr(scheduler, "channel_delay_seconds", 2))),
        "auto_retry_enabled": settings_dict.get("upload_auto_retry", "1" if getattr(scheduler, "auto_retry_enabled", True) else "0") == "1",
        "max_retries": int(settings_dict.get("upload_max_retries", getattr(scheduler, "max_retries", 2))),
        "retry_delay_minutes": int(settings_dict.get("upload_retry_delay_minutes", getattr(scheduler, "retry_delay_minutes", 15))),
        "watchdog_enabled": settings_dict.get("watchdog_enabled", "1" if getattr(scheduler, "watchdog_enabled", True) else "0") == "1",
        "stuck_timeout_minutes": int(settings_dict.get("upload_stuck_timeout_minutes", getattr(scheduler, "stuck_timeout_minutes", 15))),
        "min_account_cooldown_minutes": int(settings_dict.get("min_account_cooldown_minutes", getattr(scheduler, "min_account_cooldown_minutes", 60))),
        "max_parallel_uploads": int(settings_dict.get("max_parallel_uploads", getattr(scheduler, "max_parallel_uploads", 1))),
        "rss_concurrent_workers": int(settings_dict.get("rss_concurrent_workers", getattr(scheduler, "rss_concurrent_workers", 3))),
        "profile_sync_concurrent_workers": int(settings_dict.get("profile_sync_concurrent_workers", getattr(scheduler, "profile_sync_concurrent_workers", 3))),
        "scheduler_running": scheduler.is_running
    }

@app.post("/api/settings/scheduler")
def update_scheduler_settings(req: UpdateSchedulerSettingsRequest):
    """Save and apply advanced scheduler settings."""
    if req.interval_minutes < 1 or req.interval_minutes > 1440:
        raise HTTPException(status_code=400, detail="Chu kỳ quét RSS phải từ 1 đến 1440 phút!")
    if req.upload_interval_seconds < 10 or req.upload_interval_seconds > 86400:
        raise HTTPException(status_code=400, detail="Khoảng cách giữa các lần kiểm tra Upload phải từ 10 đến 86400 giây!")
    if req.max_videos_per_scan < 1 or req.max_videos_per_scan > 50:
        raise HTTPException(status_code=400, detail="Số video tối đa mỗi lần quét phải từ 1 đến 50!")
    if req.channel_delay_seconds < 0 or req.channel_delay_seconds > 3600:
        raise HTTPException(status_code=400, detail="Độ trễ giữa các kênh phải từ 0 đến 3600 giây!")
    if req.max_retries < 1 or req.max_retries > 10:
        raise HTTPException(status_code=400, detail="Số lần thử lại tối đa phải từ 1 đến 10!")
    if req.retry_delay_minutes < 1 or req.retry_delay_minutes > 1440:
        raise HTTPException(status_code=400, detail="Độ trễ giữa các lần thử lại phải từ 1 đến 1440 phút!")
    if req.stuck_timeout_minutes < 5 or req.stuck_timeout_minutes > 180:
        raise HTTPException(status_code=400, detail="Thời gian timeout chống treo phải từ 5 đến 180 phút!")
    if req.min_account_cooldown_minutes is not None and (req.min_account_cooldown_minutes < 15 or req.min_account_cooldown_minutes > 1440):
        raise HTTPException(status_code=400, detail="Giãn cách tối thiểu giữa 2 lần đăng bài trên cùng 1 tài khoản phải từ 15 đến 1440 phút!")
    if req.max_parallel_uploads is not None and (req.max_parallel_uploads < 1 or req.max_parallel_uploads > 20):
        raise HTTPException(status_code=400, detail="Số luồng upload song song phải từ 1 đến 20 luồng!")
    if req.rss_concurrent_workers is not None and (req.rss_concurrent_workers < 1 or req.rss_concurrent_workers > 50):
        raise HTTPException(status_code=400, detail="Số luồng quét RSS phải từ 1 đến 50 luồng (khuyến nghị 15-20 cho 3000-4000 kênh)!")
    if req.profile_sync_concurrent_workers is not None and (req.profile_sync_concurrent_workers < 1 or req.profile_sync_concurrent_workers > 10):
        raise HTTPException(status_code=400, detail="Số trình duyệt đồng bộ Profile song song phải từ 1 đến 10 luồng (khuyến nghị 3-4 luồng)!")

    scheduler.update_config(
        interval_minutes=req.interval_minutes,
        upload_interval_seconds=req.upload_interval_seconds,
        auto_download=req.auto_download,
        auto_render=req.auto_render,
        save_by_channel_folder=req.save_by_channel_folder,
        max_videos_per_scan=req.max_videos_per_scan,
        channel_delay_seconds=req.channel_delay_seconds,
        auto_retry_enabled=req.auto_retry_enabled,
        max_retries=req.max_retries,
        retry_delay_minutes=req.retry_delay_minutes,
        watchdog_enabled=req.watchdog_enabled,
        stuck_timeout_minutes=req.stuck_timeout_minutes,
        min_account_cooldown_minutes=req.min_account_cooldown_minutes,
        max_parallel_uploads=req.max_parallel_uploads,
        rss_concurrent_workers=req.rss_concurrent_workers,
        profile_sync_concurrent_workers=req.profile_sync_concurrent_workers
    )
    try:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('scheduler_interval_minutes', ?)", (str(req.interval_minutes),))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('upload_interval_seconds', ?)", (str(req.upload_interval_seconds),))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('auto_download', ?)", ("1" if req.auto_download else "0",))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('auto_render', ?)", ("1" if req.auto_render else "0",))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('save_by_channel_folder', ?)", ("1" if req.save_by_channel_folder else "0",))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('max_videos_per_scan', ?)", (str(req.max_videos_per_scan),))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('channel_delay_seconds', ?)", (str(req.channel_delay_seconds),))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('upload_auto_retry', ?)", ("1" if req.auto_retry_enabled else "0",))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('upload_max_retries', ?)", (str(req.max_retries),))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('upload_retry_delay_minutes', ?)", (str(req.retry_delay_minutes),))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('watchdog_enabled', ?)", ("1" if req.watchdog_enabled else "0",))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('upload_stuck_timeout_minutes', ?)", (str(req.stuck_timeout_minutes),))
            if req.min_account_cooldown_minutes is not None:
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('min_account_cooldown_minutes', ?)", (str(req.min_account_cooldown_minutes),))
            if req.max_parallel_uploads is not None:
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('max_parallel_uploads', ?)", (str(req.max_parallel_uploads),))
            if req.rss_concurrent_workers is not None:
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('rss_concurrent_workers', ?)", (str(req.rss_concurrent_workers),))
            if req.profile_sync_concurrent_workers is not None:
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('profile_sync_concurrent_workers', ?)", (str(req.profile_sync_concurrent_workers),))
            if req.download_dir is not None:
                clean_dl = req.download_dir.strip().replace("\\", "/")
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_download_dir', ?)", (clean_dl,))
                if clean_dl:
                    try:
                        os.makedirs(clean_dl, exist_ok=True)
                    except Exception:
                        pass
            if req.render_dir is not None:
                clean_rd = req.render_dir.strip().replace("\\", "/")
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_render_dir', ?)", (clean_rd,))
                if clean_rd:
                    try:
                        os.makedirs(clean_rd, exist_ok=True)
                    except Exception:
                        pass
            conn.commit()
            conn.close()
        finally:
            conn.close()
    except Exception as e:
        log_event("WARNING", f"Lỗi lưu cấu hình scheduler vào DB: {e}")

    log_event("INFO", f"Đã cập nhật cấu hình tự động: Quét RSS {req.interval_minutes}p/lần (Worker Pool: {req.rss_concurrent_workers or 3} luồng), kiểm tra Upload {req.upload_interval_seconds}s, Upload song song: {req.max_parallel_uploads or 1} luồng, Profile Sync: {req.profile_sync_concurrent_workers or 3} luồng, Giãn cách đăng nick {req.min_account_cooldown_minutes or 60}p, Auto-Retry: {'BẬT' if req.auto_retry_enabled else 'TẮT'} ({req.max_retries} lần, cách {req.retry_delay_minutes}p), Watchdog: {'BẬT' if req.watchdog_enabled else 'TẮT'} ({req.stuck_timeout_minutes}p).")
    return {
        "status": "success",
        "message": f"Đã lưu cấu hình tự động quét ({req.interval_minutes} phút/lần) và Auto-Retry/Watchdog thành công!",
        "settings": {
            "interval_minutes": req.interval_minutes,
            "upload_interval_seconds": req.upload_interval_seconds,
            "auto_download": req.auto_download,
            "auto_render": req.auto_render,
            "save_by_channel_folder": req.save_by_channel_folder,
            "max_videos_per_scan": req.max_videos_per_scan,
            "channel_delay_seconds": req.channel_delay_seconds,
            "auto_retry_enabled": req.auto_retry_enabled,
            "max_retries": req.max_retries,
            "retry_delay_minutes": req.retry_delay_minutes,
            "watchdog_enabled": req.watchdog_enabled,
            "stuck_timeout_minutes": req.stuck_timeout_minutes,
            "scheduler_running": scheduler.is_running
        }
    }

@app.post("/api/settings/test-key")
def test_youtube_key(req: TestApiKeyRequest):
    if not req.key or not req.key.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập API Key cần kiểm tra!")
    result = yt_scanner.test_key(req.key.strip())
    return result

@app.post("/api/settings/test-ai-key")
def test_ai_key_endpoint(req: TestAiKeyRequest):
    if not req.key or not req.key.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập API Key cần kiểm tra!")
    from backend.modules.ai_addon.llm_curator import llm_curator
    # Nếu người dùng nhập danh sách nhiều key, lấy key đầu tiên để kiểm tra kết nối
    parsed = [k.strip() for k in req.key.replace(";", ",").replace("\n", ",").split(",") if k.strip()]
    if not parsed:
        raise HTTPException(status_code=400, detail="Không tìm thấy API Key hợp lệ!")
    first_key = parsed[0]
    result = llm_curator.test_ai_key(req.provider, first_key, req.model)
    return result

_browse_folder_lock = threading.Lock()


class BrowseFolderRequest(BaseModel):
    initial_dir: Optional[str] = None


@app.post("/api/utils/browse-folder")
def browse_folder(req: Optional[BrowseFolderRequest] = Body(default=None)):
    """Mở duy nhất 1 hộp thoại chọn thư mục Windows Explorer hiện đại tức thì (Win32 COM IFileOpenDialog)."""
    if not _browse_folder_lock.acquire(blocking=False):
        return {"status": "busy", "message": "Hộp thoại chọn thư mục đang được mở!"}

    selected_path = ""
    try:
        from backend.modules.folder_picker import pick_folder
        initial_dir = req.initial_dir if req else None
        selected_path = pick_folder(initial_dir=initial_dir)
    finally:
        _browse_folder_lock.release()

    if selected_path:
        norm_path = selected_path.replace("\\", "/")
        return {"status": "success", "path": norm_path}

    return {"status": "cancelled", "path": ""}

# --- Licensing & Update System ---
from backend.modules.license_manager import (
    get_license_info,
    get_license_tier_limits,
    activate_license as do_activate_license,
    verify_license as do_verify_license,
    deactivate_license as do_deactivate_license,
    check_app_update as do_check_update,
    get_hwid,
)

class LicenseActivateRequest(BaseModel):
    license_key: str

@app.get("/api/license/status")
@app.get("/api/v2/license/status")
def api_get_license_status():
    """Lấy thông tin trạng thái bản quyền và HWID của máy tính"""
    return get_license_info()

@app.get("/api/license/limits")
@app.get("/api/v2/license/limits")
def api_get_license_limits():
    """Lấy thông số giới hạn và đặc quyền kỹ thuật theo gói bản quyền"""
    return get_license_tier_limits()

@app.post("/api/license/activate")
@app.post("/api/v2/license/activate")
def api_activate_license(req: LicenseActivateRequest):
    """Kích hoạt bản quyền qua Web Portal"""
    result = do_activate_license(req.license_key)
    if not result.get("success"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result.get("message", "Kích hoạt không thành công")
        )
    return result

@app.post("/api/license/verify")
@app.post("/api/v2/license/verify")
def api_verify_license():
    """Xác thực bản quyền trực tiếp với Web Portal"""
    return do_verify_license(force_remote=True)

@app.post("/api/license/deactivate")
@app.post("/api/v2/license/deactivate")
def api_deactivate_license():
    """Gỡ bản quyền trên máy tính này để nhập key khác"""
    res = do_deactivate_license()
    # Ngay lập tức tạm dừng mọi chiến dịch đang hoạt động để dừng quét & đăng tự động
    try:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("UPDATE campaigns SET is_active = 0 WHERE is_active = 1")
            conn.commit()
            conn.close()
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"[LICENSE] Lỗi tạm dừng campaigns khi hủy bản quyền: {e}")

    log_event("WARNING", "[BẢN QUYỀN] Bản quyền trên máy tính này đã được hủy/gỡ bỏ. Mọi tính năng tải video, AI Render và Auto-Pilot bị khóa ngay lập tức.")
    return res

@app.get("/api/version/check")
@app.get("/api/v2/version/check")
@app.get("/api/license/check-update")
@app.get("/api/v2/license/check-update")
def api_check_version():
    """Kiểm tra bản cập nhật mới từ server"""
    return do_check_update()

# --- AI Usage & Cost Tracking APIs ---
@app.get("/api/ai/usage")
def get_ai_usage(limit: int = 100):
    limit = max(1, min(limit, 500))
    from backend.database import get_ai_usage_stats
    return get_ai_usage_stats(limit=limit)

@app.post("/api/ai/usage/clear")
def clear_ai_usage():
    from backend.database import clear_ai_usage_logs
    success = clear_ai_usage_logs()
    return {"status": "ok" if success else "error"}


# --- Multilingual AI Narrator APIs ---
SAMPLE_PREVIEW_TEXTS = {
    "vi": "Xin chào! Đây là bản nghe thử giọng đọc AI tự động cho kênh video TikTok của bạn.",
    "en": "Hello! This is a preview of your AI voiceover for viral TikTok videos.",
    "ja": "こんにちは！これはTikTok動画用のAIナレーションのプレビューです。",
    "ko": "안녕하세요! 틱톡 채널을 위한 AI 음성 미리보기입니다.",
    "de": "Hallo! Dies ist eine Hörprobe Ihrer KI-Stimme für TikTok-Videos.",
    "es": "¡Hola! Esta es una prueba de tu voz con inteligencia artificial para TikTok.",
    "fr": "Bonjour ! Ceci est un aperçu de votre voix IA pour les vidéos TikTok."
}

def resolve_voice_lang(voice_id: str, fallback_lang: str = "en") -> str:
    if not voice_id:
        return fallback_lang
    v_lower = voice_id.lower()
    if v_lower.startswith("vi") or "namminh" in v_lower or "hoaimy" in v_lower:
        return "vi"
    if v_lower.startswith("en") or "christopher" in v_lower or "jenny" in v_lower or "guy" in v_lower:
        return "en"
    if v_lower.startswith("ja") or "keita" in v_lower or "nanami" in v_lower:
        return "ja"
    if v_lower.startswith("ko") or "injoon" in v_lower or "sunhi" in v_lower:
        return "ko"
    if v_lower.startswith("de") or "conrad" in v_lower or "katja" in v_lower:
        return "de"
    if v_lower.startswith("es") or "alvaro" in v_lower or "elvira" in v_lower:
        return "es"
    if v_lower.startswith("fr") or "henri" in v_lower or "denise" in v_lower:
        return "fr"
    return fallback_lang

@app.get("/api/narrator/languages")
def get_narrator_languages():
    from backend.modules.ai_addon.ai_narrator import ai_narrator
    return {
        "languages": ai_narrator.get_supported_languages(),
        "styles": ai_narrator.get_supported_styles()
    }

@app.get("/api/voices/preview")
def preview_voice_sample(voice_id: str = "en-US-ChristopherNeural", lang: Optional[str] = None):
    try:
        from backend.modules.ai_addon.ai_narrator import ai_narrator
        from backend.config import DATA_DIR
        import re

        # Handle inherit or generic
        if voice_id in ("inherit", "", None):
            voice_id = "en-US-ChristopherNeural"

        target_lang = lang if lang and lang not in ("original", "inherit", "auto") else resolve_voice_lang(voice_id, "en")

        safe_voice_key = re.sub(r'[^a-zA-Z0-9_\-]', '_', voice_id)
        preview_dir = DATA_DIR / "preview_audio"
        preview_dir.mkdir(parents=True, exist_ok=True)
        cache_file = str(preview_dir / f"sample_{target_lang}_{safe_voice_key}.mp3")

        if os.path.exists(cache_file) and os.path.getsize(cache_file) > 1000:
            return FileResponse(cache_file, media_type="audio/mpeg", filename=f"{safe_voice_key}.mp3")

        sample_text = SAMPLE_PREVIEW_TEXTS.get(target_lang, SAMPLE_PREVIEW_TEXTS["en"])

        res = ai_narrator.synthesize_voice(
            text=sample_text,
            output_path=cache_file,
            language=target_lang,
            gender=voice_id
        )
        audio_path = res[0] if isinstance(res, tuple) else res
        if audio_path and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0:
            return FileResponse(audio_path, media_type="audio/mpeg", filename=f"{safe_voice_key}.mp3")

        raise HTTPException(status_code=500, detail="Không thể tạo file âm thanh nghe thử")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class PreviewVoiceRequest(BaseModel):
    text: Optional[str] = None
    language: str = "original"
    gender: str = "male"

@app.post("/api/narrator/preview")
def preview_narrator_voice(req: PreviewVoiceRequest):
    from backend.modules.ai_addon.ai_narrator import ai_narrator, detect_text_language
    from backend.config import DATA_DIR
    import uuid
    from fastapi.responses import FileResponse
    txt = (req.text or '').strip()
    lang = req.language
    if not txt:
        target_lang = lang if lang and lang not in ("original", "auto") else resolve_voice_lang(req.gender, "en")
        txt = SAMPLE_PREVIEW_TEXTS.get(target_lang, SAMPLE_PREVIEW_TEXTS["en"])
    if lang in ("original", "auto", ""):
        lang = detect_text_language(txt)
    preview_dir = DATA_DIR / "preview_audio"
    preview_dir.mkdir(parents=True, exist_ok=True)
    out_file = str(preview_dir / f"preview_{uuid.uuid4().hex[:8]}.mp3")
    res = ai_narrator.synthesize_voice(text=txt, output_path=out_file, language=lang, gender=req.gender)
    audio_path = res[0] if isinstance(res, tuple) else res
    if audio_path and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0:
        return FileResponse(audio_path, media_type="audio/mpeg", filename=os.path.basename(audio_path))
    raise HTTPException(status_code=500, detail="Không thể tạo file giọng đọc thử nghiệm")

# --- System Diagnostics, File Logs & Active Issues APIs ---
@app.get("/api/system/active-issues")
def get_active_issues_endpoint():
    """Lấy danh sách chi tiết toàn bộ các cảnh báo và vấn đề lỗi đang tồn tại trên hệ thống"""
    return get_system_active_issues()

@app.get("/api/system/diagnostics")
def get_system_diagnostics():
    """Kiểm tra toàn diện môi trường runtime, FFmpeg, Node.js, Playwright, GPM và các API Keys"""
    return run_environment_diagnostics()

@app.get("/api/system/logs/files")
def get_log_files_list():
    """Lấy danh sách các file log theo ngày và file tổng app.log"""
    return {
        "status": "success",
        "files": list_available_log_files()
    }

@app.get("/api/system/logs/file")
def get_file_logs(
    limit: int = 300,
    level: str = "ALL",
    search: str = "",
    file: Optional[str] = None,
    date: Optional[str] = None
):
    """Đọc các dòng log thực tế được ghi vào file log (theo ngày hoặc app.log) với bộ lọc và giới hạn tài nguyên"""
    limit = max(1, min(limit, 2000))
    search = (search or "").strip()[:100]
    level = (level or "ALL").upper()[:20]
    logs = get_recent_log_lines(limit=limit, level_filter=level, search_query=search, target_file=file, target_date=date)
    file_info = get_log_file_info(target_file=file, target_date=date)
    available_files = list_available_log_files()
    return {
        "status": "success",
        "file_info": file_info,
        "available_files": available_files,
        "count": len(logs),
        "logs": logs
    }

@app.get("/api/system/logs/info")
def get_log_info(file: Optional[str] = None, date: Optional[str] = None):
    """Lấy kích thước và tình trạng file log trên ổ cứng"""
    return get_log_file_info(target_file=file, target_date=date)

@app.get("/api/system/logs/download")
def download_log_file(file: Optional[str] = None, date: Optional[str] = None):
    """Cho phép tải trực tiếp file log theo ngày hoặc app.log về máy tính để gửi hỗ trợ hoặc debug"""
    path = resolve_log_file(target_file=file, target_date=date)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File log chưa được tạo")
    return FileResponse(
        path=str(path),
        filename=path.name,
        media_type="text/plain"
    )

class ClearLogRequest(BaseModel):
    file: Optional[str] = None
    date: Optional[str] = None

@app.post("/api/system/logs/clear")
def clear_system_logs(req: Optional[ClearLogRequest] = None):
    """Làm sạch file log trên đĩa"""
    target_file = req.file if req else None
    target_date = req.date if req else None
    ok = clear_log_file(target_file=target_file, target_date=target_date)
    return {"status": "success" if ok else "error"}

@app.post("/api/system/logs/open-folder")
def open_log_folder():
    """Mở thư mục chứa file log trên Windows Explorer"""
    import sys, subprocess
    folder = LOG_FILE_PATH.parent
    folder.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(str(folder))
        else:
            subprocess.Popen(["xdg-open", str(folder)])
        return {"status": "success", "folder": str(folder)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Không thể mở thư mục log: {str(e)}")

# --- Video Variant Analytics & A/B Testing (Measurement Layer - Gap 3 & Gap 5) ---
class VideoMetricsRequest(BaseModel):
    task_id: int
    views_count: int
    views_3s_count: int = 0
    completion_rate: float = 0.0
    post_url: Optional[str] = ""

@app.post("/api/analytics/video-metrics")
def record_video_metrics(req: VideoMetricsRequest):
    ok = metrics_tracker.record_video_metrics(
        task_id=req.task_id,
        views_count=req.views_count,
        views_3s_count=req.views_3s_count,
        completion_rate=req.completion_rate,
        post_url=req.post_url or ""
    )
    if not ok:
        raise HTTPException(status_code=400, detail="Không thể lưu chỉ số video. Kiểm tra task_id.")
    return {"status": "success", "message": f"Đã cập nhật chỉ số cho Task #{req.task_id}"}

@app.get("/api/analytics/variants-report")
def get_variants_ab_test_report():
    return metrics_tracker.get_variant_ab_test_report()

@app.on_event("startup")
def on_startup():
    db_settings: dict[str, str] = {}
    try:
        # 1. Restore environment settings from SQLite settings table
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT key, value FROM settings")
            db_settings = dict(cursor.fetchall())
            conn.close()
        finally:
            conn.close()
        import re as _re
        for k, v in db_settings.items():
            if (
                v
                and isinstance(k, str)
                and _re.match(r"^[A-Z][A-Z0-9_]{1,63}$", k)
                and len(str(v)) <= 8192
                and (k not in os.environ or not os.environ[k])
            ):
                os.environ[k] = str(v)
        yt_raw = db_settings.get("YOUTUBE_API_KEYS") or db_settings.get("YOUTUBE_API_KEY")
        if yt_raw is not None:
            yt_scanner.reload_keys(yt_raw)
        log_event("INFO", f"Đã phục hồi {len(db_settings)} cấu hình từ cơ sở dữ liệu SQLite.")
    except Exception as e:
        log_event("WARNING", f"Lỗi phục hồi cấu hình từ DB settings: {e}")

    try:
        # 2. Check if scheduler was previously paused or enabled
        scheduler.load_settings()
        saved_running = db_settings.get("scheduler_running", "1")
        should_run = (saved_running == "1")
        if should_run:
            scheduler.start()
            log_event("INFO", f"Tự động kích hoạt Background Automation Scheduler ({scheduler.rss_interval_minutes}p/chu kỳ).")
        else:
            scheduler.stop()
            log_event("INFO", "Background Automation Scheduler đang ở trạng thái TẠM DỪNG theo thiết lập đã lưu.")
    except Exception as e:
        log_event("WARNING", f"Không thể tự khởi động Background Scheduler: {e}")

@app.on_event("shutdown")
def on_shutdown():
    pass

# --- Static Frontend & Media Mount ---
# Chỉ mount các thư mục media video cụ thể (downloads, rendered), bảo vệ SQLite DB và file logs (OWASP A01 / Broken Access Control)
from backend.config import DOWNLOADS_DIR, RENDERED_DIR
if DOWNLOADS_DIR.exists():
    app.mount("/media/downloads", StaticFiles(directory=str(DOWNLOADS_DIR)), name="media_downloads")
if RENDERED_DIR.exists():
    app.mount("/media/rendered", StaticFiles(directory=str(RENDERED_DIR)), name="media_rendered")

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    _cached_composed_html = None

    def compose_frontend_html() -> str:
        global _cached_composed_html
        if getattr(sys, "frozen", False) and _cached_composed_html:
            return _cached_composed_html

        index_path = FRONTEND_DIR / "index.html"
        if not index_path.exists():
            return "<html><body><h3>Frontend file not found</h3></body></html>"
        
        template_text = index_path.read_text(encoding="utf-8")
        if "<!-- include:" not in template_text:
            _cached_composed_html = template_text
            return template_text

        def replacer(match):
            rel_path = match.group(1).strip()
            comp_file = FRONTEND_DIR / rel_path
            if comp_file.exists():
                return comp_file.read_text(encoding="utf-8")
            logger.warning(f"Frontend component missing: {rel_path}")
            return f"<!-- Missing component: {rel_path} -->"

        pattern = re.compile(r'<!--\s*include:\s*([^\s>]+)\s*-->')
        composed = pattern.sub(replacer, template_text)
        _cached_composed_html = composed
        return composed

    @app.get("/", response_class=HTMLResponse)
    def serve_frontend():
        return HTMLResponse(content=compose_frontend_html())

    @app.get("/index.html", response_class=HTMLResponse)
    def serve_frontend_index():
        return HTMLResponse(content=compose_frontend_html())

if LOGO_DIR.exists():
    app.mount("/logo", StaticFiles(directory=str(LOGO_DIR)), name="logo")

# --- Mount V2 Routes (Multi-Browser, Multi-Downloader, Multi-Uploader, Local Ingest, Licensing) ---
try:
    from backend.modules.api_v2_routes import router as v2_router
    app.include_router(v2_router)
except Exception as e:
    print(f"Error mounting v2_router: {e}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.app:app", host=SERVER_HOST, port=SERVER_PORT, reload=True)
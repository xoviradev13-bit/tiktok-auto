"""
gpm_profile_reader.py
---------------------
Đọc cookie và thông tin TikTok trực tiếp từ thư mục lưu trữ profile của ứng dụng GPMLogin
trên máy tính cục bộ (local disk) — HOÀN TOÀN KHÔNG CẦN MỞ BROWSER (ZeroRAM).

Hoạt động trên MỌI MÁY TÍNH có cài GPMLogin:
1. Tự động phát hiện đường dẫn lưu trữ profile của GPMLogin qua file `setting.dat`:
   - %APPDATA%\\GPMLoginGlobal\\setting.dat ("local_storage_path")
   - %APPDATA%\\GPMLogin\\setting.dat
   - Quét tất cả thư mục User trên máy Windows
   - Biến môi trường GPM_STORAGE_PATH (nếu muốn cấu hình thủ công)
   - Fallback về các thư mục mặc định của GPMLogin (Profiles)
2. Đọc file ExportCookies.json do GPMLogin tự động xuất trong mỗi profile:
   {storage_path}\\{profile_id}\\Default\\GPMSoft\\Exporter\\ExportCookies.json
3. Gọi TikTok API trực tiếp bằng requests HTTP (Passport API + Aweme Insight API):
   - Lấy username, screen_name, user_id
   - Lấy follower_count chính xác từ Aweme Insight API (/aweme/v2/data/insight/)
   - Lấy 30-day video views (từ hôm nay lùi về 30 ngày trước)
   - Thời gian xử lý: ~0.3 - 0.8 giây/profile, 0MB RAM trình duyệt!
"""

import os
import json
import time
import re
import requests
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List
from concurrent.futures import ThreadPoolExecutor
from backend.database import log_event

# ─── GPMLOGIN STORAGE AUTO-DISCOVERY ─────────────────────────────────────────

def discover_gpm_storage_path() -> Optional[str]:
    """
    Tự động phát hiện đường dẫn thư mục chứa profile GPMLogin trên máy tính bất kỳ.
    Không hardcode đường dẫn người dùng.
    """
    # 1. Biến môi trường tuỳ chỉnh (nếu có cấu hình trong .env hoặc hệ thống)
    env_override = os.environ.get("GPM_STORAGE_PATH", "").strip()
    if env_override and os.path.isdir(env_override):
        return env_override

    # 2. Tìm trong setting.dat của GPMLogin / GPMLoginGlobal
    setting_candidates = []
    
    appdata = os.environ.get("APPDATA", "")
    localappdata = os.environ.get("LOCALAPPDATA", "")
    
    if appdata:
        setting_candidates.extend([
            os.path.join(appdata, "GPMLoginGlobal", "setting.dat"),
            os.path.join(appdata, "GPMLogin", "setting.dat"),
        ])
    if localappdata:
        setting_candidates.extend([
            os.path.join(localappdata, "GPMLoginGlobal", "setting.dat"),
            os.path.join(localappdata, "GPMLogin", "setting.dat"),
        ])

    # Quét thêm tất cả profile user trên Windows (hỗ trợ multi-user)
    if os.name == "nt":
        sys_drive = os.environ.get("SYSTEMDRIVE", "C:")
        users_dir = os.path.join(sys_drive, "\\Users")
        if os.path.isdir(users_dir):
            try:
                for u in os.listdir(users_dir):
                    u_roaming = os.path.join(users_dir, u, "AppData", "Roaming")
                    setting_candidates.append(os.path.join(u_roaming, "GPMLoginGlobal", "setting.dat"))
                    setting_candidates.append(os.path.join(u_roaming, "GPMLogin", "setting.dat"))
            except Exception:
                pass

    for s_path in setting_candidates:
        if os.path.isfile(s_path):
            try:
                with open(s_path, "r", encoding="utf-8") as f:
                    setting_json = json.load(f)
                storage_path = setting_json.get("local_storage_path", "").strip()
                if storage_path and os.path.isdir(storage_path):
                    return storage_path
            except Exception:
                continue

    # 3. Fallback: Các thư mục Profiles mặc định thường gặp của GPMLogin
    fallback_candidates = []
    if appdata:
        fallback_candidates.extend([
            os.path.join(appdata, "GPMLoginGlobal", "Profiles"),
            os.path.join(appdata, "GPMLoginGlobal", "Data", "Profiles"),
            os.path.join(appdata, "GPMLogin", "Profiles"),
        ])
    if localappdata:
        fallback_candidates.extend([
            os.path.join(localappdata, "GPMLoginGlobal", "Profiles"),
            os.path.join(localappdata, "GPMLogin", "Profiles"),
        ])

    for fb in fallback_candidates:
        if os.path.isdir(fb):
            return fb

    return None


# Cache đường dẫn để tránh scan nhiều lần
_CACHED_GPM_STORAGE: Optional[str] = None

def get_gpm_storage_path(force_refresh: bool = False) -> Optional[str]:
    """Lấy đường dẫn storage của GPMLogin (dùng cache, tự refresh khi cần)"""
    global _CACHED_GPM_STORAGE
    if _CACHED_GPM_STORAGE and not force_refresh and os.path.isdir(_CACHED_GPM_STORAGE):
        return _CACHED_GPM_STORAGE
    _CACHED_GPM_STORAGE = discover_gpm_storage_path()
    return _CACHED_GPM_STORAGE


def is_gpm_reader_available() -> bool:
    """Kiểm tra máy hiện tại có thể đọc profile GPMLogin từ ổ đĩa không"""
    path = get_gpm_storage_path()
    return bool(path and os.path.isdir(path))


# ─── COOKIE & PROFILE EXTRACTION ──────────────────────────────────────────────

AUTH_COOKIE_NAMES = {"sessionid", "sessionid_ss", "sid_tt"}

_CHROME_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/tiktokstudio",
}


def find_profile_cookie_file(profile_id: str, storage_path_hint: Optional[str] = None) -> Optional[str]:
    """
    Tìm file cookies của profile GPMLogin trên ổ đĩa.
    Kiểm tra cả profile_id và storage_path_hint (nếu khác nhau).
    """
    base_storage = get_gpm_storage_path()
    if not base_storage or not os.path.isdir(base_storage):
        return None

    candidates = [profile_id]
    if storage_path_hint and storage_path_hint != profile_id:
        candidates.append(storage_path_hint)

    for pid in candidates:
        profile_dir = os.path.join(base_storage, pid)
        if not os.path.isdir(profile_dir):
            continue

        # 1. GPMSoft Exporter JSON (Ưu tiên số 1 - Plaintext đầy đủ do GPMLogin tự xuất)
        export_file = os.path.join(profile_dir, "Default", "GPMSoft", "Exporter", "ExportCookies.json")
        if os.path.isfile(export_file):
            return export_file

        # Fallback profile root exporter
        alt_export = os.path.join(profile_dir, "GPMSoft", "Exporter", "ExportCookies.json")
        if os.path.isfile(alt_export):
            return alt_export

    return None


def load_gpm_profile_cookies(profile_id: str, storage_path_hint: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    """
    Đọc danh sách cookie từ profile GPMLogin.
    Trả về list cookie dạng [{name: ..., value: ..., domain: ...}]
    """
    cookie_file = find_profile_cookie_file(profile_id, storage_path_hint)
    if not cookie_file:
        return None

    try:
        with open(cookie_file, "r", encoding="utf-8") as f:
            cookie_data = json.load(f)

        if not isinstance(cookie_data, list):
            return None

        # Lọc các cookie thuộc tiktok
        tt_cookies = [
            c for c in cookie_data 
            if isinstance(c, dict) and "tiktok" in c.get("domain", "")
        ]

        # Kiểm tra có cookie xác thực phiên không
        has_auth = any(c.get("name") in AUTH_COOKIE_NAMES for c in tt_cookies)
        if not has_auth:
            log_event("DEBUG", f"[GPMProfileReader] Profile {profile_id} không có sessionid TikTok.")
            return None

        return tt_cookies

    except Exception as e:
        log_event("ERROR", f"[GPMProfileReader] Lỗi đọc cookie file cho {profile_id}: {e}")
        return None


def build_requests_session(cookies: List[Dict[str, Any]]) -> requests.Session:
    """Tạo requests.Session đã cấu hình đầy đủ cookies & headers để gọi TikTok API"""
    sess = requests.Session()
    for c in cookies:
        name = c.get("name")
        value = c.get("value")
        domain = c.get("domain", ".tiktok.com").lstrip(".")
        path = c.get("path", "/")
        if name and value:
            sess.cookies.set(name, value, domain=domain, path=path)

    sess.headers.update(_CHROME_HEADERS)
    for c in cookies:
        if c.get("name") == "tt-target-idc":
            idc = c.get("value", "")
            if idc:
                sess.headers["tt-target-idc"] = idc
            break

    return sess


def load_all_profile_cookies(profile_id: str, storage_path_hint: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    """Đọc toàn bộ cookie của profile GPMLogin (bao gồm TikTok, YouTube, Facebook, Google)"""
    cookie_file = find_profile_cookie_file(profile_id, storage_path_hint)
    if not cookie_file:
        return None
    try:
        with open(cookie_file, "r", encoding="utf-8") as f:
            cookie_data = json.load(f)
        if isinstance(cookie_data, list):
            return cookie_data
    except Exception:
        pass
    return None


def safe_video_id(item: Any) -> str:
    """Trích xuất ID video an toàn dạng chuỗi (chống tràn số nguyên lớn theo chuẩn Untitled-6)."""
    if isinstance(item, (int, str)):
        s = str(item).strip()
        if s.isdigit() and len(s) >= 5:
            return s
        return s
    if isinstance(item, dict):
        for k in ["video_id_str", "item_id", "aweme_id", "id", "video_id"]:
            v = item.get(k)
            if v is not None and str(v).strip():
                s = str(v).strip()
                if s.isdigit() and len(s) >= 5:
                    return s
        ts = item.get("createTime") or item.get("create_time") or item.get("post_time") or 0
        desc = str(item.get("desc") or item.get("title") or "")[:40]
        return f"vid_{ts}_{abs(hash(desc)) % 1000000}"
    return str(item or "")


def parse_video_item_to_dict(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Chuẩn hóa cấu trúc video sang format DB, múi giờ Việt Nam (GMT+7)."""
    vid = safe_video_id(item)
    if not vid:
        return None
    title = str(item.get("desc") or item.get("title") or item.get("video_name") or "No title").strip()
    
    stats = item.get("statistics") or item.get("stats") or {}
    views = 0
    for vk in ["play_count", "playCount", "views"]:
        raw_v = item.get(vk) if item.get(vk) is not None else stats.get(vk)
        if raw_v is not None:
            try:
                views = int(raw_v)
                break
            except Exception:
                pass
                
    likes = 0
    for lk in ["digg_count", "diggCount", "like_count", "likeCount", "likes"]:
        raw_l = item.get(lk) if item.get(lk) is not None else stats.get(lk)
        if raw_l is not None:
            try:
                likes = int(raw_l)
                break
            except Exception:
                pass

    raw_time = item.get("post_time") or item.get("create_time") or item.get("createTime") or item.get("publish_date_unix_time")
    from datetime import timezone, timedelta
    vn_tz = timezone(timedelta(hours=7))
    if raw_time:
        try:
            ts = float(raw_time)
            if ts > 1e11:
                ts = ts / 1000.0
            posted_at = datetime.fromtimestamp(ts, tz=vn_tz).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            posted_at = datetime.now(vn_tz).strftime("%Y-%m-%d %H:%M:%S")
    else:
        posted_at = datetime.now(vn_tz).strftime("%Y-%m-%d %H:%M:%S")

    return {
        "id": vid,
        "video_id_str": vid,
        "title": title,
        "views": views,
        "views_count": views,
        "likes": likes,
        "likes_count": likes,
        "status": "published",
        "posted_at": posted_at
    }


def sum_video_views_last_n_days(
    videos: List[Dict[str, Any]],
    days: int = 30,
    now: Optional[datetime] = None,
) -> int:
    """Tính tổng views của các video đăng trong `days` ngày gần nhất tính từ hiện tại (múi giờ GMT+7)."""
    if not videos or days <= 0:
        return 0
    vn_tz = timezone(timedelta(hours=7))
    ref_now = now or datetime.now(vn_tz)
    if not ref_now.tzinfo:
        ref_now = ref_now.replace(tzinfo=vn_tz)

    total = 0
    for v in videos:
        raw_posted = v.get("posted_at")
        if not raw_posted:
            continue
        dt_val = None
        if isinstance(raw_posted, datetime):
            dt_val = raw_posted.astimezone(vn_tz) if raw_posted.tzinfo else raw_posted.replace(tzinfo=vn_tz)
        elif isinstance(raw_posted, (int, float)):
            ts = raw_posted / 1000.0 if raw_posted > 1e11 else float(raw_posted)
            dt_val = datetime.fromtimestamp(ts, tz=vn_tz)
        elif isinstance(raw_posted, str):
            try:
                s = raw_posted.strip().replace("Z", "+00:00").replace(" ", "T")
                parsed = datetime.fromisoformat(s)
                dt_val = parsed.astimezone(vn_tz) if parsed.tzinfo else parsed.replace(tzinfo=vn_tz)
            except Exception:
                try:
                    dt_val = datetime.strptime(raw_posted.strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=vn_tz)
                except Exception:
                    dt_val = None
        if dt_val is None:
            continue

        age_sec = (ref_now - dt_val).total_seconds()
        if -300 <= age_sec <= days * 86400:
            try:
                total += int(v.get("views") if v.get("views") is not None else (v.get("views_count") or 0))
            except Exception:
                pass
    return total


def sum_video_views_last_30_days(videos: List[Dict[str, Any]], now: Optional[datetime] = None) -> int:
    """Tính tổng views của các video đăng trong 30 ngày gần nhất (múi giờ GMT+7)."""
    return sum_video_views_last_n_days(videos, days=30, now=now)


def sum_video_views_last_7_days(videos: List[Dict[str, Any]], now: Optional[datetime] = None) -> int:
    """Tính tổng views của các video đăng trong 7 ngày gần nhất (múi giờ GMT+7)."""
    return sum_video_views_last_n_days(videos, days=7, now=now)


def sum_studio_insight_period(history: Optional[List[Dict[str, Any]]], period_days: int = 30) -> int:
    """
    Tính tổng metric từ TikTok Studio insight history (cũ -> mới) chuẩn Untitled-8:
    - Cắt bỏ các ngày cuối có status == 2 (chưa chốt số liệu).
    - Cộng tối đa `period_days` ngày đã chốt gần nhất.
    """
    if not isinstance(history, list) or period_days <= 0:
        return 0
    trim = 0
    for item in reversed(history):
        try:
            if int(item.get("status", 0)) == 2:
                trim += 1
            else:
                break
        except Exception:
            break
    end = len(history) - trim
    if end <= 0:
        return 0
    start = max(0, end - period_days)
    total = 0
    for idx in range(start, end):
        try:
            total += int(history[idx].get("value") or 0)
        except Exception:
            pass
    return total


def fetch_tiktok_studio_videos(
    sess: requests.Session,
    username: Optional[str] = None,
    sec_uid: Optional[str] = None,
    max_count: int = 100
) -> List[Dict[str, Any]]:
    """
    Cào danh sách video gần nhất của kênh TikTok trực tiếp từ TikTok Studio (chuẩn Untitled-6).
    1. Gọi in-page API: POST /tiktok/creator/manage/item_list/v1/
    2. Đọc context __Creator_Center_Context__ từ trang /tiktokstudio/content
    3. Fallback: Aweme API /aweme/v1/aweme/post/
    """
    raw_items = []
    seen_ids = set()

    # Cách 1: API nội bộ TikTok Studio /tiktok/creator/manage/item_list/v1/
    try:
        url = "https://www.tiktok.com/tiktok/creator/manage/item_list/v1/?aid=1988&app_name=tiktok_creator_center&device_platform=web_pc&channel=tiktok_web"
        body = {
            "cursor": 0,
            "count": max_count,
            "size": max_count,
            "query": {
                "sort_orders": [{"field_name": "post_time", "order": 2}],
                "conditions": [],
                "is_recent_posts": False
            }
        }
        r1 = sess.post(url, json=body, headers={"Referer": "https://www.tiktok.com/tiktokstudio/content"}, timeout=8)
        if r1.status_code == 200:
            j1 = r1.json()
            items = j1.get("item_list") or j1.get("itemList") or j1.get("data", {}).get("item_list") or []
            if isinstance(items, list) and items:
                for it in items:
                    raw_items.append(it)
    except Exception:
        pass

    # Cách 2: Nếu chưa có video, đọc từ thẻ __Creator_Center_Context__ trên HTML
    if not raw_items:
        try:
            r2 = sess.get("https://www.tiktok.com/tiktokstudio/content", timeout=8)
            if r2.status_code == 200:
                m = re.search(r'id=["\']__Creator_Center_Context__["\'][^>]*>([\s\S]*?)<\/(?:script|div)>', r2.text)
                if m:
                    unescaped = m.group(1).replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                    j2 = json.loads(unescaped)
                    candidates = [
                        (j2.get("firstBatchQueryItems") or {}).get("item_list"),
                        (j2.get("firstBatchQueryItems") or {}).get("itemList"),
                        j2.get("item_list"),
                        j2.get("itemList"),
                        j2.get("post_list"),
                        (j2.get("data") or {}).get("firstBatchQueryItems", {}).get("item_list")
                    ]
                    for batch in candidates:
                        if isinstance(batch, list) and batch:
                            for it in batch:
                                raw_items.append(it)
                            break
        except Exception:
            pass

    # Cách 3: Fallback qua Aweme API nếu có sec_uid
    if not raw_items and sec_uid:
        try:
            r3 = sess.get(f"https://www.tiktok.com/aweme/v1/aweme/post/?sec_user_id={sec_uid}&count={max_count}&max_cursor=0&aid=1988", timeout=8)
            if r3.status_code == 200:
                j3 = r3.json()
                aweme_list = j3.get("aweme_list") or []
                if isinstance(aweme_list, list) and aweme_list:
                    for it in aweme_list:
                        raw_items.append(it)
        except Exception:
            pass

    # Chuẩn hóa danh sách video
    results = []
    for it in raw_items:
        parsed_v = parse_video_item_to_dict(it)
        if parsed_v and parsed_v["video_id_str"] not in seen_ids:
            seen_ids.add(parsed_v["video_id_str"])
            results.append(parsed_v)

    return results


def fetch_account_info_from_gpm(profile_id: str, storage_path_hint: Optional[str] = None) -> Dict[str, Any]:
    """
    Tự động phát hiện và lấy thông tin tài khoản đa nền tảng (TikTok, YouTube, Facebook)
    trực tiếp từ file profile GPMLogin trên máy cục bộ — KHÔNG MỞ BROWSER (ZeroRAM).

    Trả về dict:
    {
        "found": bool,
        "is_logged_in": bool,
        "platform": "tiktok" | "youtube" | "facebook",
        "username": str | None,
        "nickname": str | None,
        "user_id": str | None,
        "tiktok_uid": str | None,
        "sec_uid": str | None,
        "channel_handle": str | None,
        "fb_page_id": str | None,
        "followers": int,
        "views_30d": int,
        "views_7d": int,
        "source": "gpm_profile" | "no_profile" | "no_session" | "api_error",
        "message": str,
    }
    """
    cookie_file = find_profile_cookie_file(profile_id, storage_path_hint)
    if not cookie_file:
        return {
            "found": False,
            "is_logged_in": False,
            "platform": "tiktok",
            "username": None,
            "nickname": None,
            "user_id": None,
            "followers": 0,
            "views_30d": 0,
            "views_7d": 0,
            "source": "no_profile",
            "message": f"Không tìm thấy file cookies cho profile GPM {profile_id} trên ổ đĩa."
        }

    all_cookies = load_all_profile_cookies(profile_id, storage_path_hint) or []
    if not all_cookies:
        return {
            "found": False,
            "is_logged_in": False,
            "platform": "tiktok",
            "username": None,
            "nickname": None,
            "user_id": None,
            "followers": 0,
            "views_30d": 0,
            "views_7d": 0,
            "source": "no_session",
            "message": f"Profile {profile_id} chưa có dữ liệu cookie."
        }

    # ─── 1. KIỂM TRA PHIÊN TIKTOK ─────────────────────────────────────────────
    tt_cookies = [
        c for c in all_cookies 
        if isinstance(c, dict) and "tiktok" in c.get("domain", "")
    ]
    has_tt_auth = any(c.get("name") in AUTH_COOKIE_NAMES for c in tt_cookies)

    if has_tt_auth:
        sess = build_requests_session(tt_cookies)
        username: Optional[str] = None
        nickname: Optional[str] = None
        user_id: Optional[str] = None
        sec_uid: Optional[str] = None
        followers: int = 0
        views_30d: int = 0
        views_7d: int = 0
        is_logged_in: bool = False

        # Bước 1.1: TikTok Studio User API
        try:
            studio_qs = (
                "aid=1988&app_name=tiktok_creator_center"
                "&device_platform=web_pc&channel=tiktok_web"
                "&os=win&browser_name=Mozilla&browser_platform=Win32"
            )
            r_st = sess.get(f"https://www.tiktok.com/tiktokstudio/api/web/user?{studio_qs}", timeout=8)
            if r_st.status_code == 200:
                ub = (r_st.json().get("userBaseInfo") or {}).get("UserProfile", {}).get("UserBase", {})
                raw_uid = ub.get("Id") or ub.get("Uid") or ub.get("uid") or ub.get("user_id") if ub else None
                if ub and raw_uid:
                    is_logged_in = True
                    user_id = str(raw_uid).strip()
                    raw_sec = ub.get("SecUid") or ub.get("sec_uid") or ub.get("secUid")
                    if raw_sec:
                        sec_uid = str(raw_sec).strip()
                    if ub.get("UniqId"):
                        username = str(ub["UniqId"]).lstrip("@").strip()
                    if ub.get("NickName"):
                        nickname = str(ub["NickName"]).strip()
                    fc = ub.get("FanCount") or ub.get("FanCnt")
                    if fc is not None:
                        try:
                            followers = int(fc)
                        except Exception:
                            pass
        except Exception:
            pass

        # Bước 1.2: TikTok Passport Session API
        try:
            r_pass = sess.get("https://www.tiktok.com/passport/web/account/info/?app_id=1233", timeout=8)
            if r_pass.status_code == 200:
                pdata = r_pass.json().get("data", {})
                if pdata.get("user_id"):
                    is_logged_in = True
                    if not user_id:
                        user_id = str(pdata["user_id"]).strip()
                    if not sec_uid and pdata.get("sec_user_id"):
                        sec_uid = str(pdata["sec_user_id"]).strip()
                    if not username:
                        p_u = pdata.get("username") or pdata.get("screen_name")
                        if p_u:
                            username = str(p_u).lstrip("@").strip()
                    if not nickname:
                        p_n = pdata.get("screen_name") or username
                        if p_n:
                            nickname = str(p_n).strip()
        except Exception:
            pass

        # Bước 1.3: Aweme Insight API (request 35 ngày để trừ status=2 vẫn đủ 30 ngày đã chốt tính từ hiện tại)
        got_vv_insight = False
        try:
            tz_offset = -25200  # GMT+7
            type_req = json.dumps([
                {"insigh_type": "vv_history", "days": 35, "end_days": 1},
                {"insigh_type": "follower_num_history", "days": 14, "end_days": 1},
            ])
            r_aweme = sess.get(
                f"https://www.tiktok.com/aweme/v2/data/insight/?tz_offset={tz_offset}&type_requests={type_req}",
                timeout=8
            )
            if r_aweme.status_code == 200:
                adata = r_aweme.json()
                fn_hist = adata.get("follower_num_history") or []
                if fn_hist:
                    for item in reversed(fn_hist):
                        if item.get("status") == 2:
                            continue
                        if item.get("value") is not None:
                            followers = int(item["value"])
                            break
                vv_hist = adata.get("vv_history")
                if isinstance(vv_hist, list) and len(vv_hist) > 0:
                    got_vv_insight = True
                    views_30d = sum_studio_insight_period(vv_hist, 30)
                    views_7d = sum_studio_insight_period(vv_hist, 7)
        except Exception:
            pass

        # Bước 1.4: Lấy tổng số video (videoCount) & fallback follower từ trang cá nhân
        video_count = None
        if is_logged_in and username:
            try:
                u_clean = username.lstrip("@").strip()
                r_page = sess.get(f"https://www.tiktok.com/@{u_clean}", timeout=8)
                if r_page.status_code == 200:
                    rehy_m = re.search(
                        r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>([\s\S]*?)<\/script>',
                        r_page.text,
                    )
                    if rehy_m:
                        try:
                            rehy_data = json.loads(rehy_m.group(1))
                            u_info = (
                                rehy_data.get("__DEFAULT_SCOPE__", {})
                                .get("webapp.user-detail", {})
                                .get("userInfo", {})
                            )
                            u_stats = u_info.get("stats") or {}
                            if u_stats.get("videoCount") is not None:
                                video_count = int(u_stats["videoCount"])
                            if followers == 0 and u_stats.get("followerCount") is not None:
                                followers = int(u_stats["followerCount"])
                        except Exception:
                            pass
                    if video_count is None:
                        vm = re.search(r'"videoCount":\s*(\d+)', r_page.text)
                        if vm:
                            video_count = int(vm.group(1))
                    if followers == 0:
                        fm = re.search(r'"followerCount":\s*(\d+)', r_page.text) or re.search(r'"fanCount":\s*(\d+)', r_page.text)
                        if fm:
                            followers = int(fm.group(1))
            except Exception:
                pass

        # Bước 1.5: Kiểm tra Creator Program (TikTok Beta / Creator Rewards)
        creator_program = "ineligible" if followers < 10000 else "active"

        if is_logged_in and username:
            # Tự động cào danh sách video gần nhất của kênh từ TikTok Studio (chuẩn Untitled-6)
            videos = []
            try:
                videos = fetch_tiktok_studio_videos(sess, username=username, sec_uid=sec_uid)
            except Exception as ve:
                log_event("WARNING", f"[ZeroRAM] Lỗi cào video TikTok Studio cho {profile_id}: {ve}")

            # Nếu Insight API không trả vv_history, tính views 30 ngày từ các video đăng trong 30 ngày gần nhất
            if not got_vv_insight and videos:
                views_30d = sum_video_views_last_30_days(videos)
                views_7d = sum_video_views_last_7_days(videos)

            vc_str = f"{video_count}" if video_count is not None else "N/A"
            log_event("INFO", f"✅ [GPMZeroRAM] {profile_id}: TikTok @{username} ({nickname}) - {followers:,} followers ({views_30d:,} views 30d, {vc_str} tổng video / {len(videos)} cào được, Creator Program: {creator_program})")
            return {
                "found": True,
                "is_logged_in": True,
                "platform": "tiktok",
                "username": username.lstrip("@").strip(),
                "nickname": nickname,
                "user_id": user_id,
                "tiktok_uid": user_id,
                "sec_uid": sec_uid,
                "channel_handle": "",
                "fb_page_id": "",
                "followers": followers,
                "views_30d": views_30d,
                "views_7d": views_7d,
                "video_count": video_count,
                "creator_program": creator_program,
                "videos": videos,
                "source": "gpm_profile",
                "message": f"OK: @{username} ({followers:,} followers, {vc_str} videos)"
            }

    # ─── 2. KIỂM TRA PHIÊN YOUTUBE / GOOGLE ──────────────────────────────────
    yt_cookies = [
        c for c in all_cookies 
        if isinstance(c, dict) and ("youtube" in c.get("domain", "") or "google" in c.get("domain", ""))
    ]
    has_yt_auth = any(c.get("name") in ["SAPISID", "SSID", "LOGIN_INFO"] for c in yt_cookies)

    if has_yt_auth:
        sess_yt = requests.Session()
        sess_yt.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
        })
        for c in yt_cookies:
            sess_yt.cookies.set(c.get('name'), c.get('value'), domain=c.get('domain', '.youtube.com'))

        yt_channel_id = None
        yt_title = None
        yt_handle = None
        try:
            r_st = sess_yt.get("https://studio.youtube.com", timeout=8)
            if r_st.status_code == 200:
                m_cid = re.search(r'"channelId":"([^"]+)"', r_st.text)
                if m_cid:
                    yt_channel_id = m_cid.group(1)
        except Exception:
            pass

        if yt_channel_id:
            try:
                r_ch = requests.get(f"https://www.youtube.com/channel/{yt_channel_id}", headers=sess_yt.headers, timeout=8)
                if r_ch.status_code == 200:
                    t_m = re.search(r'<meta property="og:title" content="([^"]+)">', r_ch.text)
                    if t_m:
                        yt_title = t_m.group(1)
                    m_vanity = re.search(r'"vanityChannelUrl":"https?://(?:www\.)?youtube\.com/(@[^"]+)"', r_ch.text)
                    if m_vanity:
                        yt_handle = m_vanity.group(1)
                    else:
                        m_canon = re.search(r'"canonicalBaseUrl":"/(@[^"]+)"', r_ch.text)
                        if m_canon:
                            yt_handle = m_canon.group(1)
            except Exception:
                pass

        display_name = yt_title or yt_channel_id or "YouTube_Channel"
        handle_name = yt_handle or (f"https://www.youtube.com/channel/{yt_channel_id}" if yt_channel_id else (f"@{display_name}" if not display_name.startswith("@") else display_name))
        log_event("INFO", f"✅ [GPMZeroRAM] {profile_id}: YouTube Channel {display_name} (ID: {yt_channel_id or 'N/A'}, Handle: {handle_name})")
        return {
            "found": True,
            "is_logged_in": True,
            "platform": "youtube",
            "username": display_name,
            "nickname": display_name,
            "channel_handle": handle_name,
            "user_id": yt_channel_id or "",
            "tiktok_uid": "",
            "sec_uid": "",
            "fb_page_id": "",
            "followers": 0,
            "views_30d": 0,
            "views_7d": 0,
            "source": "gpm_profile",
            "message": f"OK: YouTube {display_name}"
        }

    # ─── 3. KIỂM TRA PHIÊN FACEBOOK ──────────────────────────────────────────
    fb_cookies = [
        c for c in all_cookies 
        if isinstance(c, dict) and "facebook" in c.get("domain", "")
    ]
    c_user = next((c.get("value") for c in fb_cookies if c.get("name") == "c_user"), None)
    has_fb_auth = bool(c_user and any(c.get("name") == "xs" for c in fb_cookies))

    if has_fb_auth:
        log_event("INFO", f"✅ [GPMZeroRAM] {profile_id}: Facebook Profile UID {c_user}")
        return {
            "found": True,
            "is_logged_in": True,
            "platform": "facebook",
            "username": c_user,
            "nickname": f"Facebook User ({c_user})",
            "channel_handle": "",
            "fb_page_id": c_user,
            "user_id": c_user,
            "tiktok_uid": "",
            "sec_uid": "",
            "followers": 0,
            "views_30d": 0,
            "views_7d": 0,
            "source": "gpm_profile",
            "message": f"OK: Facebook UID {c_user}"
        }

    # ─── 4. KHÔNG TÌM THẤY PHIÊN NÀO HỢP LỆ ────────────────────────────────
    return {
        "found": False,
        "is_logged_in": False,
        "platform": "tiktok",
        "username": None,
        "nickname": None,
        "user_id": None,
        "tiktok_uid": None,
        "sec_uid": None,
        "channel_handle": None,
        "fb_page_id": None,
        "followers": 0,
        "views_30d": 0,
        "views_7d": 0,
        "source": "no_session",
        "message": f"Profile {profile_id} chưa đăng nhập tài khoản (TikTok, YouTube hoặc Facebook)."
    }



def get_profile_resources(profile_id: str):
    """
    Tìm cookies và file History của một profile (hỗ trợ cả GPMLogin và GenLogin).
    Trả về: (cookies: list, hist_file: Optional[str])
    """
    import glob
    from backend.config import DATA_DIR

    cookies = []
    hist_file = None

    # 1. GPMLogin
    gpm_storage = get_gpm_storage_path()
    if gpm_storage:
        c_path = os.path.join(gpm_storage, profile_id, "Default", "GPMSoft", "Exporter", "ExportCookies.json")
        if os.path.isfile(c_path):
            try:
                with open(c_path, "r", encoding="utf-8") as f:
                    cookies = json.load(f)
            except Exception:
                pass
        h_path = os.path.join(gpm_storage, profile_id, "Default", "History")
        if os.path.isfile(h_path):
            hist_file = h_path

    # 2. GenLogin Cookies Cache
    if not cookies:
        gl_cache = os.path.join(DATA_DIR, "genlogin_cookies", f"{profile_id}.json")
        if os.path.isfile(gl_cache):
            try:
                with open(gl_cache, "r", encoding="utf-8") as f:
                    cookies = json.load(f)
            except Exception:
                pass

    # 3. GenLogin History
    if not hist_file:
        gl_storage = os.path.expanduser("~/.genlogin/profiles")
        if os.path.isdir(gl_storage):
            candidates = glob.glob(os.path.join(gl_storage, "**", "History"), recursive=True)
            for c in candidates:
                if profile_id in c:
                    hist_file = c
                    break
            if not hist_file and candidates:
                hist_file = candidates[0]

    return cookies, hist_file


def parse_yt_sub_count(text: str) -> int:
    """Chuyển đổi chuỗi text sub (VD: '30,7 Tr người đăng ký', '504K subscribers', '1 sub') thành số nguyên int"""
    if not text:
        return 0
    t = text.lower().replace('\xa0', ' ').strip()
    m = re.search(r'([\d.,]+)\s*(tr|triệu|m|million|k|nghìn|ngàn|b|tỷ)?', t)
    if not m:
        return 0
    num_str = m.group(1).replace(',', '.')
    if num_str.count('.') > 1:
        num_str = num_str.replace('.', '')
    try:
        val = float(num_str)
    except Exception:
        return 0
    unit = (m.group(2) or '').lower()
    if unit in ['tr', 'triệu', 'm', 'million']:
        val *= 1_000_000
    elif unit in ['k', 'nghìn', 'ngàn']:
        val *= 1_000
    elif unit in ['b', 'tỷ']:
        val *= 1_000_000_000
    return int(val)


def enumerate_youtube_channels(profile_id: str) -> list:
    """
    Liệt kê TẤT CẢ kênh YouTube mà tài khoản Google trong profile GPM / GenLogin đang quản lý.
    Tổng hợp từ: Database hiện tại, YouTube Studio, Cookies, và Chrome History.
    Trả về danh sách dict: [{channel_id, channel_name, channel_url, is_default, followers_count}, ...]
    """
    import sqlite3
    import shutil
    from backend.database import get_connection

    all_cookies, hist_file = get_profile_resources(profile_id)

    channels = []
    seen_ids = set()
    existing_map = {}

    # 1. Tải ánh xạ kênh đã lưu trước đó trong DB để giữ lại metadata tùy chỉnh nếu có
    conn = None
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT channel_id, channel_name, channel_url, is_default, followers_count FROM profile_channels WHERE gpm_id = ? AND platform = 'youtube'", (profile_id,))
        for r in cur.fetchall():
            cid = str(r["channel_id"])
            existing_map[cid] = {
                "channel_id": cid,
                "channel_name": r["channel_name"],
                "channel_url": r["channel_url"],
                "is_default": r["is_default"],
                "followers_count": r["followers_count"] or 0
            }
    except Exception as e:
        log_event("WARNING", f"[GPMProfileReader] Lỗi đọc kênh YT từ DB cho {profile_id}: {e}")
    finally:
        if conn is not None:
            conn.close()

    # 2. Quét trực tiếp TẤT CẢ sub-channels qua YouTube InnerTube API (accounts_list)
    sapisid = next((c.get("value") for c in all_cookies if isinstance(c, dict) and c.get("name") in ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID")), None)
    if sapisid and any("youtube" in c.get("domain", "") or "google" in c.get("domain", "") for c in all_cookies if isinstance(c, dict)):
        try:
            import hashlib, time
            sess_yt = requests.Session()
            sess_yt.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
                "Origin": "https://www.youtube.com",
                "Referer": "https://www.youtube.com/channel_switcher"
            })
            for c in all_cookies:
                if isinstance(c, dict) and ("youtube" in c.get("domain", "") or "google" in c.get("domain", "")):
                    domain = c.get("domain", "")
                    d = domain if domain.startswith(".") or "." in domain else f".{domain}"
                    sess_yt.cookies.set(c.get("name"), c.get("value"), domain=d, path=c.get("path", "/"))

            r_sw = sess_yt.get("https://www.youtube.com/channel_switcher", timeout=10)
            if r_sw.status_code == 200:
                m_key = re.search(r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"', r_sw.text)
                if m_key:
                    yt_key = m_key.group(1)
                    now_ts = int(time.time())
                    sha1_hash = hashlib.sha1(f"{now_ts} {sapisid} https://www.youtube.com".encode()).hexdigest()
                    sess_yt.headers.update({
                        "Authorization": f"SAPISIDHASH {now_ts}_{sha1_hash}",
                        "X-Origin": "https://www.youtube.com",
                        "X-Youtube-Client-Name": "1",
                        "X-Youtube-Client-Version": "2.20240101.00.00"
                    })
                    post_data = {
                        "context": {
                            "client": {
                                "clientName": "WEB",
                                "clientVersion": "2.20240101.00.00",
                                "hl": "vi",
                                "gl": "VN"
                            }
                        },
                        "requestType": "ACCOUNTS_LIST_REQUEST_TYPE_CHANNEL_SWITCHER"
                    }
                    r_acc = sess_yt.post(f"https://www.youtube.com/youtubei/v1/account/accounts_list?key={yt_key}", json=post_data, timeout=10)
                    if r_acc.status_code == 200:
                        acc_data = r_acc.json()
                        def extract_renderers(obj):
                            items = []
                            if isinstance(obj, dict):
                                if "accountItemRenderer" in obj:
                                    items.append(obj["accountItemRenderer"])
                                for val in obj.values():
                                    items.extend(extract_renderers(val))
                            elif isinstance(obj, list):
                                for itm in obj:
                                    items.extend(extract_renderers(itm))
                            return items

                        for renderer in extract_renderers(acc_data):
                            ch_title = renderer.get("accountName", {}).get("simpleText") or ""
                            ch_handle = renderer.get("channelHandle", {}).get("simpleText") or ""
                            cid = None
                            tokens = renderer.get("serviceEndpoint", {}).get("selectActiveIdentityEndpoint", {}).get("supportedTokens", [])
                            for tok in tokens:
                                cache_key = tok.get("offlineCacheKeyToken", {}).get("clientCacheKey", "")
                                if cache_key:
                                    cid = f"UC{cache_key}" if not cache_key.startswith("UC") else cache_key
                                    break
                            sub_text = renderer.get("accountByline", {}).get("simpleText", "")
                            sub_num = parse_yt_sub_count(sub_text)
                            is_sel = 1 if renderer.get("isSelected") else 0

                            if cid and cid not in seen_ids:
                                seen_ids.add(cid)
                                ch_item = {
                                    "channel_id": cid,
                                    "channel_name": ch_title or cid,
                                    "channel_url": ch_handle or f"https://www.youtube.com/channel/{cid}",
                                    "is_default": is_sel,
                                    "followers_count": sub_num
                                }
                                channels.append(ch_item)
                                existing_map[cid] = ch_item

            if channels:
                # Đã lấy được danh sách kênh chính xác từ YouTube InnerTube API (Channel Switcher)
                return channels
        except Exception as e:
            log_event("WARNING", f"[GPMProfileReader] Lỗi đọc YouTube accounts_list cho {profile_id}: {e}")

    # 2.2 Quét bổ sung từ YouTube Studio HTML
    if any('youtube' in c.get('domain', '') or 'google' in c.get('domain', '') for c in all_cookies if isinstance(c, dict)):
        try:
            sess_yt = requests.Session()
            sess_yt.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            })
            for c in all_cookies:
                if isinstance(c, dict) and ('youtube' in c.get('domain', '') or 'google' in c.get('domain', '')):
                    domain = c.get('domain', '')
                    d = domain if domain.startswith('.') or '.' in domain else f".{domain}"
                    sess_yt.cookies.set(c.get('name'), c.get('value'), domain=d, path=c.get('path', '/'))

            r = sess_yt.get("https://studio.youtube.com", timeout=10)
            if r.status_code == 200:
                found_cids = re.findall(r'"channelId"\s*:\s*"(UC[a-zA-Z0-9_-]{22})"', r.text)
                for cid in found_cids:
                    seen_ids.add(cid)
        except Exception as e:
            log_event("WARNING", f"[GPMProfileReader] Lỗi request YouTube Studio cho {profile_id}: {e}")

    # 3. Quét từ Chrome History (các kênh / Studio đã truy cập)
    if hist_file and os.path.exists(hist_file):
        import tempfile
        tmp_dir = tempfile.gettempdir()
        tmp_hist = os.path.join(tmp_dir, f"hist_yt_{profile_id}.sqlite")
        try:
            shutil.copyfile(hist_file, tmp_hist)
            h_conn = sqlite3.connect(tmp_hist)
            h_cur = h_conn.cursor()
            h_cur.execute("SELECT url, title FROM urls WHERE url LIKE '%youtube.com%' ORDER BY last_visit_time DESC LIMIT 200")
            for url, title in h_cur.fetchall():
                m_cid = re.search(r'channel/(UC[a-zA-Z0-9_-]{22})', url)
                if m_cid:
                    seen_ids.add(m_cid.group(1))
            h_conn.close()
        except Exception as e:
            log_event("WARNING", f"[GPMProfileReader] Lỗi đọc History YouTube cho {profile_id}: {e}")
        finally:
            if os.path.exists(tmp_hist):
                try:
                    os.remove(tmp_hist)
                except Exception:
                    pass

    # 4. Truy vấn thông tin tên kênh & số lượng người đăng ký (subscribers) từ YouTube
    public_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }

    final_list = []
    has_default = any(c.get("is_default") for c in existing_map.values())

    for idx, cid in enumerate(seen_ids):
        ch_name = existing_map.get(cid, {}).get("channel_name") or cid
        handle = existing_map.get(cid, {}).get("channel_url") or f"https://www.youtube.com/channel/{cid}"
        sub_count = existing_map.get(cid, {}).get("followers_count", 0) or 0
        is_deleted = False

        try:
            r_ch = requests.get(f"https://www.youtube.com/channel/{cid}", headers=public_headers, timeout=8)
            if r_ch.status_code == 404 or any(x in r_ch.text for x in ["This channel does not exist", "Trang này không tồn tại", "Kênh này không tồn tại", "Channel does not exist"]):
                is_deleted = True
            elif r_ch.status_code == 200:
                m_t = re.search(r'<meta property="og:title" content="([^"]+)">', r_ch.text)
                if m_t:
                    ch_name = m_t.group(1)
                
                # Trích xuất handle YouTube thực sự (ví dụ @youkindasus-m6x)
                m_vanity = re.search(r'"vanityChannelUrl":"https?://(?:www\.)?youtube\.com/(@[^"]+)"', r_ch.text)
                if m_vanity:
                    handle = m_vanity.group(1)
                else:
                    m_canon = re.search(r'"canonicalBaseUrl":"/(@[^"]+)"', r_ch.text)
                    if m_canon:
                        handle = m_canon.group(1)
                    else:
                        m_u = re.search(r'<meta property="og:url" content="([^"]+)">', r_ch.text)
                        if m_u:
                            handle_candidate = m_u.group(1).split('/')[-1]
                            if handle_candidate.startswith('@'):
                                handle = handle_candidate
                            else:
                                handle = f"https://www.youtube.com/channel/{cid}"

                # Trích xuất số lượng người đăng ký (subscriber count)
                m_sub = re.search(r'"subscriberCountText":\{.*?"simpleText":"([^"]+)"', r_ch.text)
                if not m_sub:
                    m_sub = re.search(r'"subscriberCountText":\{.*?"label":"([^"]+)"', r_ch.text)
                if m_sub:
                    sub_count = parse_yt_sub_count(m_sub.group(1))
        except Exception:
            pass

        if is_deleted:
            # Kênh đã bị người dùng xóa trên YouTube, bỏ qua và không đưa vào danh sách
            continue

        is_def = 1 if (not has_default and idx == 0) else existing_map.get(cid, {}).get("is_default", 0)
        final_list.append({
            "channel_id": cid,
            "channel_name": ch_name,
            "channel_url": handle,
            "is_default": is_def,
            "followers_count": sub_count
        })

    # Đảm bảo ít nhất 1 kênh là mặc định nếu có kênh
    if final_list and not any(c.get("is_default") for c in final_list):
        final_list[0]["is_default"] = 1

    return final_list


def enumerate_facebook_pages(profile_id: str) -> list:
    """
    Liệt kê tài khoản cá nhân + TẤT CẢ trang Facebook (Fanpages) mà tài khoản trong profile GPM / GenLogin quản lý.
    Tổng hợp từ: Database hiện tại, Cookies (c_user & i_user), Chrome History, và Facebook Web.
    Trả về danh sách dict: [{channel_id, channel_name, channel_url, is_default}, ...]
    """
    import sqlite3
    import shutil
    from backend.database import get_connection

    all_cookies, hist_file = get_profile_resources(profile_id)

    channels = []
    seen_ids = set()
    existing_map = {}

    # 1. Kênh đã lưu trong DB trước đó
    conn = None
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT channel_id, channel_name, channel_url, is_default FROM profile_channels WHERE gpm_id = ? AND platform = 'facebook'", (profile_id,))
        for r in cur.fetchall():
            cid = str(r["channel_id"])
            if cid not in seen_ids:
                seen_ids.add(cid)
                ch_obj = {
                    "channel_id": cid,
                    "channel_name": r["channel_name"],
                    "channel_url": r["channel_url"],
                    "is_default": r["is_default"]
                }
                channels.append(ch_obj)
                existing_map[cid] = ch_obj
    except Exception as e:
        log_event("WARNING", f"[GPMProfileReader] Lỗi đọc Facebook từ DB cho {profile_id}: {e}")
    finally:
        if conn is not None:
            conn.close()

    # 2. Đọc cookies để lấy c_user và i_user
    fb_cookies = [c for c in all_cookies if isinstance(c, dict) and "facebook" in c.get("domain", "")]
    c_user = next((c.get("value") for c in fb_cookies if c.get("name") == "c_user"), None)
    i_user = next((c.get("value") for c in fb_cookies if c.get("name") == "i_user"), None)

    cookie_header = "; ".join([f"{c['name']}={c['value']}" for c in fb_cookies if 'name' in c and 'value' in c])
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
        "Cookie": cookie_header,
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1"
    }

    def resolve_fb_name(uid):
        try:
            r = requests.get(f"https://www.facebook.com/profile.php?id={uid}", headers=headers, timeout=8)
            if r.status_code == 200:
                m = re.search(r'<meta property="og:title" content="([^"]+)"', r.text)
                if m:
                    return m.group(1)
                m_t = re.search(r'<title>([^<]+)</title>', r.text)
                if m_t:
                    clean = re.sub(r'^\(\d+\)\s*', '', m_t.group(1))
                    clean = re.sub(r'\s*\|\s*Facebook.*$', '', clean).strip()
                    if clean and clean.lower() != "facebook":
                        return clean
        except Exception:
            pass
        return None

    # Thêm tài khoản cá nhân (c_user)
    if c_user:
        name = existing_map.get(c_user, {}).get("channel_name")
        if not name or name == f"Facebook User ({c_user})":
            fetched = resolve_fb_name(c_user)
            if fetched:
                name = fetched
        if not name:
            name = f"Facebook User ({c_user})"
        if c_user not in seen_ids:
            seen_ids.add(c_user)
            channels.append({
                "channel_id": c_user,
                "channel_name": name,
                "channel_url": f"/profile/{c_user}",
                "is_default": 1 if not any(c.get("is_default") for c in channels) else 0
            })
        else:
            for ch in channels:
                if ch["channel_id"] == c_user and ch["channel_name"] == f"Facebook User ({c_user})" and name != f"Facebook User ({c_user})":
                    ch["channel_name"] = name

    # Thêm Fanpage đang hoạt động từ cookie (i_user)
    if i_user and i_user != c_user:
        if i_user not in seen_ids:
            seen_ids.add(i_user)
            pname = resolve_fb_name(i_user) or f"Fanpage ({i_user})"
            channels.append({
                "channel_id": i_user,
                "channel_name": pname,
                "channel_url": f"https://www.facebook.com/profile.php?id={i_user}",
                "is_default": 0
            })

    # 2.1 Quét Fanpages từ Facebook Web profile_switcher_eligible_profiles
    if c_user and fb_cookies:
        try:
            fb_cookie_dict = {c['name']: c['value'] for c in fb_cookies if 'name' in c and 'value' in c}
            r_pages = requests.get("https://www.facebook.com/pages/?category=your_pages", cookies=fb_cookie_dict, headers=headers, timeout=10)
            if r_pages.status_code == 200:
                m_nodes = re.findall(r'\{\s*"profile"\s*:\s*\{\s*"is_profile_plus"\s*:\s*(?:true|false)\s*,\s*"id"\s*:\s*"(\d+)"\s*,\s*"name"\s*:\s*"([^"]+)"', r_pages.text)
                for pid, pname in m_nodes:
                    if pid != c_user and pid not in seen_ids:
                        seen_ids.add(pid)
                        channels.append({
                            "channel_id": pid,
                            "channel_name": pname,
                            "channel_url": f"https://www.facebook.com/profile.php?id={pid}",
                            "is_default": 0
                        })
        except Exception as e:
            log_event("WARNING", f"[GPMProfileReader] Lỗi đọc Facebook your_pages cho {profile_id}: {e}")

    # 3. Quét Chrome History để tìm thêm Fanpage đã quản lý / truy cập
    if hist_file and os.path.exists(hist_file):
        import tempfile
        tmp_dir = tempfile.gettempdir()
        tmp_hist = os.path.join(tmp_dir, f"hist_fb_{profile_id}.sqlite")
        try:
            shutil.copyfile(hist_file, tmp_hist)
            h_conn = sqlite3.connect(tmp_hist)
            h_cur = h_conn.cursor()
            h_cur.execute("SELECT url, title FROM urls WHERE url LIKE '%facebook.com%' ORDER BY last_visit_time DESC LIMIT 200")
            for url, title in h_cur.fetchall():
                m_id = re.search(r'id=(\d+)', url)
                if m_id:
                    pid = m_id.group(1)
                    if pid != c_user and pid not in seen_ids and len(pid) >= 10:
                        clean = re.sub(r'^\(\d+\)\s*', '', title)
                        clean = re.sub(r'\s*\|\s*Facebook.*$', '', clean).strip()
                        pname = clean if (clean and clean.lower() != "facebook") else (resolve_fb_name(pid) or f"Fanpage ({pid})")
                        seen_ids.add(pid)
                        channels.append({
                            "channel_id": pid,
                            "channel_name": pname,
                            "channel_url": f"https://www.facebook.com/profile.php?id={pid}",
                            "is_default": 0
                        })
            h_conn.close()
        except Exception as e:
            log_event("WARNING", f"[GPMProfileReader] Lỗi đọc History Facebook cho {profile_id}: {e}")
        finally:
            if os.path.exists(tmp_hist):
                try:
                    os.remove(tmp_hist)
                except Exception:
                    pass

    # Đảm bảo ít nhất 1 tài khoản/trang là mặc định nếu có danh sách
    if channels and not any(c.get("is_default") for c in channels):
        channels[0]["is_default"] = 1

    return channels


def sync_profile_channels(profile_id: str) -> dict:
    """
    Đồng bộ tất cả kênh/trang của một profile vào bảng profile_channels.
    Trả về: {"youtube": [...], "facebook": [...], "total": int}
    """
    from backend.database import get_connection

    yt_channels = enumerate_youtube_channels(profile_id)
    fb_pages = enumerate_facebook_pages(profile_id)

    conn = get_connection()
    try:
        synced = _sync_profile_channels_with_conn(conn, profile_id, yt_channels, fb_pages)
    finally:
        conn.close()

    log_event("INFO", f"[ProfileChannels] Đồng bộ {len(yt_channels)} kênh YouTube + {len(fb_pages)} trang Facebook cho profile {profile_id}")
    try:
        propagate_linked_profile_channels()
    except Exception:
        pass
    return {"youtube": yt_channels, "facebook": fb_pages, "total": synced}


def _sync_profile_channels_with_conn(conn, profile_id: str, yt_channels: list, fb_pages: list) -> int:
    cursor = conn.cursor()

    # Tự động dọn dẹp các kênh cũ khi đổi tài khoản hoặc khi xóa kênh trên YouTube / Facebook
    from backend.database import get_linked_profile_ids
    cursor.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (profile_id,))
    p_init_row = cursor.fetchone()
    p_init_id = p_init_row["id"] if p_init_row else None
    linked_gpm_list = [profile_id]
    if p_init_id:
        linked_pids = get_linked_profile_ids(cursor, p_init_id)
        if linked_pids:
            ph_l = ",".join("?" for _ in linked_pids)
            cursor.execute(f"SELECT gpm_id FROM gpm_profiles WHERE id IN ({ph_l})", tuple(linked_pids))
            linked_gpm_list = list(set([profile_id] + [r["gpm_id"] for r in cursor.fetchall()]))

    ph_gpms = ",".join("?" for _ in linked_gpm_list)

    if yt_channels:
        active_cids = [ch["channel_id"] for ch in yt_channels]
        ph_yt = ",".join("?" for _ in active_cids)
        cursor.execute(f"DELETE FROM profile_channels WHERE gpm_id IN ({ph_gpms}) AND platform = 'youtube' AND channel_id NOT IN ({ph_yt})", (*linked_gpm_list, *active_cids))

    if fb_pages:
        active_pids = [pg["channel_id"] for pg in fb_pages]
        ph_fb = ",".join("?" for _ in active_pids)
        cursor.execute(f"DELETE FROM profile_channels WHERE gpm_id IN ({ph_gpms}) AND platform = 'facebook' AND channel_id NOT IN ({ph_fb})", (*linked_gpm_list, *active_pids))

    synced = 0
    for ch in yt_channels:
        f_count = ch.get("followers_count", 0) or 0
        cursor.execute("""
            INSERT INTO profile_channels (gpm_id, platform, channel_id, channel_name, channel_url, is_default, followers_count)
            VALUES (?, 'youtube', ?, ?, ?, ?, ?)
            ON CONFLICT(gpm_id, platform, channel_id) DO UPDATE SET
                channel_name = excluded.channel_name,
                channel_url = excluded.channel_url,
                followers_count = excluded.followers_count
        """, (profile_id, ch["channel_id"], ch["channel_name"], ch["channel_url"], ch["is_default"], f_count))
        synced += 1

    for pg in fb_pages:
        f_count = pg.get("followers_count", 0) or 0
        cursor.execute("""
            INSERT INTO profile_channels (gpm_id, platform, channel_id, channel_name, channel_url, is_default, followers_count)
            VALUES (?, 'facebook', ?, ?, ?, ?, ?)
            ON CONFLICT(gpm_id, platform, channel_id) DO UPDATE SET
                channel_name = excluded.channel_name,
                channel_url = excluded.channel_url,
                followers_count = excluded.followers_count
        """, (profile_id, pg["channel_id"], pg["channel_name"], pg["channel_url"], pg["is_default"], f_count))
        synced += 1

    # Cập nhật số follower/sub của profile chính từ kênh mặc định và kiểm tra ngưỡng thông báo
    cursor.execute("""
        SELECT followers_count FROM profile_channels
        WHERE gpm_id = ? AND is_default = 1
        LIMIT 1
    """, (profile_id,))
    def_row = cursor.fetchone()
    
    # Lấy thông tin profile chính để kiểm tra ngưỡng
    cursor.execute("SELECT name, platform, COALESCE(notify_status, 'tracking') as notify_status FROM gpm_profiles WHERE gpm_id = ?", (profile_id,))
    p_row = cursor.fetchone()
    
    if p_row:
        from backend.database import get_follower_thresholds
        from backend.modules.notifier import notifier
        thresholds = get_follower_thresholds()
        
        p_name = p_row["name"] or profile_id
        p_plat = (p_row["platform"] or "youtube").lower()
        curr_notify = (p_row["notify_status"] or "tracking").lower()
        target_th = thresholds.get(p_plat, 1000)

        cursor.execute("SELECT MAX(followers_count) as max_f FROM profile_channels WHERE gpm_id = ?", (profile_id,))
        max_f_row = cursor.fetchone()
        max_f = max_f_row["max_f"] if max_f_row and max_f_row["max_f"] is not None else 0
        def_f = def_row[0] if def_row and def_row[0] is not None else max_f

        effective_f = max(def_f, max_f)
        is_eligible = 1 if effective_f >= target_th else 0
        
        # Khử trùng lặp cảnh báo Telegram qua nhiều trình duyệt
        from backend.database import get_linked_profile_ids
        p_row_id = p_row.get("id") if isinstance(p_row, dict) and "id" in p_row else None
        if not p_row_id:
            cursor.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (profile_id,))
            _p_id_row = cursor.fetchone()
            p_row_id = _p_id_row["id"] if _p_id_row else None

        linked_ids = get_linked_profile_ids(cursor, p_row_id) if p_row_id else []
        if linked_ids:
            ph = ",".join("?" for _ in linked_ids)
            cursor.execute(f"SELECT COUNT(*) FROM gpm_profiles WHERE id IN ({ph}) AND LOWER(COALESCE(notify_status, '')) = 'sent'", tuple(linked_ids))
            if cursor.fetchone()[0] > 0:
                curr_notify = "sent"

        new_notify = curr_notify
        should_alert = False
        if is_eligible == 1 and curr_notify == "tracking":
            should_alert = True
            new_notify = "sent"

        cursor.execute("""
            UPDATE gpm_profiles 
            SET followers_count = ?, eligible_10k = ?, notify_status = ? 
            WHERE gpm_id = ?
        """, (def_f, is_eligible, new_notify, profile_id))

        if p_plat == "youtube":
            cursor.execute("SELECT channel_url, channel_name FROM profile_channels WHERE gpm_id = ? AND is_default = 1 LIMIT 1", (profile_id,))
            def_yt = cursor.fetchone()
            if def_yt:
                u_handle = def_yt["channel_url"] or ""
                u_name = def_yt["channel_name"] or u_handle
                cursor.execute("UPDATE gpm_profiles SET channel_handle = ?, tiktok_username = ?, tiktok_nickname = ? WHERE gpm_id = ?", (u_handle, u_handle, u_name, profile_id))
        elif p_plat == "facebook":
            cursor.execute("SELECT channel_url, channel_name FROM profile_channels WHERE gpm_id = ? AND is_default = 1 LIMIT 1", (profile_id,))
            def_fb = cursor.fetchone()
            if def_fb and def_fb["channel_name"]:
                cursor.execute("UPDATE gpm_profiles SET tiktok_nickname = ? WHERE gpm_id = ?", (def_fb["channel_name"], profile_id))

        if should_alert:
            log_event("INFO", f"🎉 [ProfileChannels] Kênh/Trang của {p_name} ({p_plat}) đạt {effective_f:,} (ngưỡng {target_th:,})! Gửi cảnh báo Telegram...")
            cursor.execute("SELECT channel_name, channel_url FROM profile_channels WHERE gpm_id = ? ORDER BY followers_count DESC LIMIT 1", (profile_id,))
            top_ch = cursor.fetchone()
            top_username = (top_ch["channel_url"] or top_ch["channel_name"]) if top_ch else p_name
            notifier.send_threshold_alert(
                profile_name=p_name,
                username=top_username,
                followers=effective_f,
                platform=p_plat,
                threshold=target_th
            )
            if linked_ids:
                ph = ",".join("?" for _ in linked_ids)
                cursor.execute(f"UPDATE gpm_profiles SET notify_status = 'sent' WHERE id IN ({ph})", tuple(linked_ids))
    elif def_row and def_row[0] is not None:
        cursor.execute("UPDATE gpm_profiles SET followers_count = ? WHERE gpm_id = ?", (def_row[0], profile_id))

    conn.commit()
    return synced


def propagate_linked_profile_channels():
    """
    Tự động đồng bộ và nhân bản danh sách kênh con (YouTube) và Fanpage (Facebook)
    giữa các profile đăng nhập song song trên các trình duyệt khác nhau (GPMLogin & GenLogin).
    Đảm bảo cả 2 bên đều có đầy đủ các kênh con/fanpage để chọn và quản lý.
    """
    from backend.database import db_session, get_linked_profile_ids
    try:
        with db_session(commit=True) as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, gpm_id, browser_type, platform, name FROM gpm_profiles")
            all_profs = {r["id"]: dict(r) for r in cur.fetchall()}
            
            visited_groups = set()
            for p_id, p_info in all_profs.items():
                linked_ids = tuple(sorted(get_linked_profile_ids(cur, p_id)))
                if len(linked_ids) <= 1 or linked_ids in visited_groups:
                    continue
                visited_groups.add(linked_ids)
                
                linked_gpm_ids = [all_profs[lid]["gpm_id"] for lid in linked_ids if lid in all_profs]
                ph = ",".join("?" for _ in linked_gpm_ids)
                cur.execute(f"SELECT * FROM profile_channels WHERE gpm_id IN ({ph})", tuple(linked_gpm_ids))
                group_channels = [dict(r) for r in cur.fetchall()]
                
                unique_channels = {}
                for ch in group_channels:
                    cid = ch["channel_id"]
                    if cid not in unique_channels or (ch.get("is_default") and not unique_channels[cid].get("is_default")):
                        unique_channels[cid] = ch
                
                for lid in linked_ids:
                    tgt_gpm = all_profs[lid]["gpm_id"]
                    cur.execute("SELECT channel_id FROM profile_channels WHERE gpm_id = ?", (tgt_gpm,))
                    existing_cids = {r["channel_id"] for r in cur.fetchall()}
                    
                    for cid, ch in unique_channels.items():
                        if cid not in existing_cids:
                            cur.execute("""
                                INSERT INTO profile_channels (gpm_id, platform, channel_id, channel_name, channel_url, is_default, followers_count, notify_status)
                                VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                            """, (tgt_gpm, ch["platform"], ch["channel_id"], ch.get("channel_name", ""), ch.get("channel_url", ""), ch.get("followers_count", 0), ch.get("notify_status", "tracking")))
                            existing_cids.add(cid)
            conn.commit()
    except Exception as e:
        log_event("WARNING", f"[ProfileChannels] Lỗi đồng bộ kênh con liên kết chéo: {e}")


def list_gpm_profiles_status() -> Dict[str, Any]:
    """
    Kiểm tra trạng thái cookie của các profile GPMLogin ĐANG HOẠT ĐỘNG trong GPMLogin App.
    Chỉ áp dụng cho các profile có mặt trong GPMLogin App (lấy qua gpm_client.get_profiles),
    bỏ qua các thư mục rác, backup hoặc profile đã bị xoá trên ổ đĩa.
    """
    from backend.modules.gpm_client import gpm_client

    storage_path = get_gpm_storage_path()
    if not storage_path or not os.path.isdir(storage_path):
        return {
            "available": False,
            "storage_path": None,
            "total_profiles": 0,
            "logged_in_count": 0,
            "profiles": []
        }

    # 1. Lấy danh sách profile ĐANG ACTIVE trong GPMLogin App
    active_gpm_profiles = gpm_client.get_profiles()
    
    profiles_status = []
    logged_in_count = 0

    if active_gpm_profiles:
        # Chỉ quét các profile đang tồn tại trong GPMLogin App
        for p in active_gpm_profiles:
            pid = p["id"]
            p_name = p.get("name", pid)
            export_file = os.path.join(storage_path, pid, "Default", "GPMSoft", "Exporter", "ExportCookies.json")
            has_file = os.path.isfile(export_file)
            has_session = False
            mtime = None

            if has_file:
                try:
                    mtime = os.path.getmtime(export_file)
                    with open(export_file, "r", encoding="utf-8") as f:
                        cookies = json.load(f)
                    has_session = any(
                        isinstance(c, dict) and c.get("name") == "sessionid" and "tiktok" in c.get("domain", "")
                        for c in cookies
                    ) or any(
                        isinstance(c, dict) and c.get("name") in ["SAPISID", "SSID", "LOGIN_INFO"] and ("youtube" in c.get("domain", "") or "google" in c.get("domain", ""))
                        for c in cookies
                    ) or any(
                        isinstance(c, dict) and c.get("name") in ["c_user", "xs"] and "facebook" in c.get("domain", "")
                        for c in cookies
                    )
                except Exception:
                    pass

            if has_session:
                logged_in_count += 1

            profiles_status.append({
                "profile_id": pid,
                "name": p_name,
                "has_cookie_file": has_file,
                "has_sessionid": has_session,
                "is_active_in_gpm": True,
                "last_updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) if mtime else None
            })

        return {
            "available": True,
            "storage_path": storage_path,
            "total_profiles": len(active_gpm_profiles),
            "logged_in_count": logged_in_count,
            "profiles": profiles_status
        }

    # 2. Fallback: Nếu GPMLogin App tắt API, quét thư mục storage trên ổ đĩa
    try:
        entries = [
            d for d in os.listdir(storage_path)
            if os.path.isdir(os.path.join(storage_path, d)) and not d.startswith(".") and d != "_backup"
        ]
    except Exception as e:
        log_event("ERROR", f"[GPMProfileReader] Lỗi đọc thư mục {storage_path}: {e}")
        return {
            "available": False,
            "storage_path": storage_path,
            "total_profiles": 0,
            "logged_in_count": 0,
            "profiles": []
        }

    for pid in entries:
        export_file = os.path.join(storage_path, pid, "Default", "GPMSoft", "Exporter", "ExportCookies.json")
        has_file = os.path.isfile(export_file)
        has_session = False
        mtime = None

        if has_file:
            try:
                mtime = os.path.getmtime(export_file)
                with open(export_file, "r", encoding="utf-8") as f:
                    cookies = json.load(f)
                has_session = any(
                    isinstance(c, dict) and c.get("name") == "sessionid" and "tiktok" in c.get("domain", "")
                    for c in cookies
                )
            except Exception:
                pass

        if has_session:
            logged_in_count += 1

        profiles_status.append({
            "profile_id": pid,
            "name": pid,
            "has_cookie_file": has_file,
            "has_sessionid": has_session,
            "is_active_in_gpm": False,
            "last_updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) if mtime else None
        })

    return {
        "available": True,
        "storage_path": storage_path,
        "total_profiles": len(entries),
        "logged_in_count": logged_in_count,
        "profiles": profiles_status
    }

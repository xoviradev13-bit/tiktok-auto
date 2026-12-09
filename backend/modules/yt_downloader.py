import os
import re
import hashlib
import time
import threading
import http.cookiejar
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Any, Optional, Tuple
from urllib.parse import urlsplit
import yt_dlp
from backend.config import DOWNLOADS_DIR, DATA_DIR, BASE_DIR
from backend.database import get_connection, log_event
from backend.logger import get_logger
from backend.modules import yt_guard

logger = get_logger("yt_downloader")

MAX_CONCURRENT_DOWNLOADS_PER_IP = 1
_IP_SEMAPHORES_LOCK = threading.Lock()
_IP_DOWNLOAD_SEMAPHORES: Dict[str, threading.Semaphore] = {}


def _get_ip_limiter_key(normalized_proxy: Optional[str]) -> str:
    """Group concurrent yt-dlp downloads by exit IP/proxy host so 15 RSS workers never slam one IP."""
    if not normalized_proxy:
        return "direct"
    try:
        parsed = urlsplit(normalized_proxy)
        if parsed.hostname:
            host = parsed.hostname.lower()
            return f"{host}:{parsed.port}" if parsed.port else host
    except Exception:
        pass
    return normalized_proxy.lower()


@contextmanager
def _ip_download_slot(normalized_proxy: Optional[str]):
    """
    Acquire a per-IP download slot (max MAX_CONCURRENT_DOWNLOADS_PER_IP concurrent downloads per IP),
    polling periodically so Stop Scan aborts waiting workers immediately.
    """
    key = _get_ip_limiter_key(normalized_proxy)
    with _IP_SEMAPHORES_LOCK:
        sem = _IP_DOWNLOAD_SEMAPHORES.get(key)
        if sem is None:
            sem = threading.Semaphore(MAX_CONCURRENT_DOWNLOADS_PER_IP)
            _IP_DOWNLOAD_SEMAPHORES[key] = sem

    acquired = False
    try:
        while not sem.acquire(timeout=0.25):
            try:
                from backend.modules.yt_monitor import is_scan_aborted
                if is_scan_aborted():
                    raise Exception("Download aborted by user")
            except Exception as e:
                if "aborted by user" in str(e).lower():
                    raise
        acquired = True
        yield
    finally:
        if acquired:
            sem.release()

_YT_AUTH_COOKIE_NAMES = frozenset({
    "SID", "HSID", "SSID", "APISID", "SAPISID", "LOGIN_INFO",
    "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID", "__Secure-3PAPISID",
    "__Secure-1PSIDTS", "__Secure-3PSIDTS",
})
_YOUTUBE_DOMAINS = ("youtube.com", "google.com", "youtu.be")
_EXPIRED_COOKIES_LOCK = threading.Lock()
_EXPIRED_COOKIES_SIGNATURES = set()  # {(str_path, mtime_ns, size)}


def _cookie_signature(path: Path) -> Optional[Tuple[str, int, int]]:
    try:
        st = path.stat()
        return (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def mark_cookies_file_invalid(path: Optional[Path]) -> None:
    if not path:
        return
    sig = _cookie_signature(path)
    if sig:
        with _EXPIRED_COOKIES_LOCK:
            _EXPIRED_COOKIES_SIGNATURES.add(sig)


def is_valid_cookies_file(path: Path, required_domains: Optional[Tuple[str, ...]] = _YOUTUBE_DOMAINS) -> bool:
    """
    Kiểm tra file cookies.txt có đúng chuẩn Netscape HTTP Cookie File và còn hạn sử dụng hay không:
    - Không rỗng, parse được bởi MozillaCookieJar.
    - Có ít nhất 1 cookie khớp domain yêu cầu (mặc định youtube/google) còn hiệu lực.
    - Nếu trong file có các cookie đăng nhập Google/YouTube (SID, SAPISID, LOGIN_INFO...) có đặt hạn dùng,
      ít nhất 1 cookie đăng nhập đó phải chưa hết hạn.
    - Chưa bị đánh dấu hết hạn phía server ở cùng (path, mtime, size).
    """
    sig = _cookie_signature(path)
    if not sig or sig[2] <= 0:
        return False
    with _EXPIRED_COOKIES_LOCK:
        if sig in _EXPIRED_COOKIES_SIGNATURES:
            return False

    try:
        jar = http.cookiejar.MozillaCookieJar(str(path))
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return False

    cookies = list(jar)
    if not cookies:
        return False

    now = time.time()
    matching = []
    for c in cookies:
        dom = (c.domain or "").lstrip(".").lower()
        if required_domains:
            if not any(dom == req or dom.endswith(f".{req}") for req in required_domains):
                continue
        matching.append(c)

    if not matching:
        return False

    active = [c for c in matching if c.expires is None or c.expires > now]
    if not active:
        return False

    # If explicit session/auth cookies exist with timestamps, ensure at least one hasn't expired
    dated_auth = [c for c in matching if c.name in _YT_AUTH_COOKIE_NAMES and c.expires is not None]
    if dated_auth and not any(c.expires > now for c in dated_auth):
        return False

    return True


def cookie_fingerprint(path: Optional[Path]) -> Optional[str]:
    """Dấu vân tay của phiên đăng nhập; không đổi khi yt-dlp tự ghi lại cookies.txt."""
    if not path:
        return None
    try:
        jar = http.cookiejar.MozillaCookieJar(str(path))
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return None
    values = sorted(f"{c.domain}|{c.name}|{c.value}" for c in jar if c.name in _YT_AUTH_COOKIE_NAMES)
    if not values:
        values = sorted(f"{c.domain}|{c.name}|{c.value}" for c in jar)
    return hashlib.sha256("\n".join(values).encode()).hexdigest() if values else None


def resolve_cookies_file(required_domains: Optional[Tuple[str, ...]] = _YOUTUBE_DOMAINS) -> Optional[Path]:
    """
    Tìm file cookies.txt hợp lệ (định dạng Netscape, chưa hết hạn) theo thứ tự ưu tiên:
    1. Thư mục làm việc hiện tại (CWD)
    2. DATA_DIR (%APPDATA%/ClipFlow hoặc data/ khi chạy dev)
    3. BASE_DIR (thư mục chứa ClipFlow.exe hoặc thư mục gốc dự án)
    """
    candidates = [
        Path("cookies.txt"),
        Path(DATA_DIR) / "cookies.txt",
        Path(BASE_DIR) / "cookies.txt",
    ]
    seen = set()
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except Exception:
            resolved = cand.absolute()
        key = str(resolved).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if resolved.is_file() and is_valid_cookies_file(resolved, required_domains=required_domains):
                return resolved
        except OSError:
            continue
    return None


def normalize_proxy_url(proxy: Optional[str]) -> Optional[str]:
    """
    Chuẩn hóa chuỗi proxy sang URL chuẩn cho yt-dlp (ví dụ: http://user:pass@ip:port).
    Hỗ trợ các định dạng phổ biến:
    - ip:port
    - ip:port:user:pass (Webshare / proxy pool)
    - user:pass@ip:port
    - http(s)://... hoặc socks4/5://... (kể cả scheme://ip:port:user:pass)
    """
    if not proxy or not isinstance(proxy, str):
        return None
    raw = proxy.strip()
    if not raw:
        return None

    scheme = "http"
    rest = raw
    scheme_match = re.match(r"^(https?|socks5h?|socks4)://(.+)$", raw, flags=re.IGNORECASE)
    if scheme_match:
        scheme = scheme_match.group(1).lower()
        rest = scheme_match.group(2).strip()

    if "@" not in rest:
        parts = rest.split(":")
        # ip:port:user:pass (password can still contain ':' if len >= 4? Wait: standard Webshare has 4 parts; split max 3 preserves ':' in pass)
        if len(parts) >= 4 and parts[1].isdigit():
            host, port, username, password = rest.split(":", 3)
            return f"{scheme}://{username}:{password}@{host}:{port}"

    return f"{scheme}://{rest}"

class YouTubeDownloader:
    def __init__(self, download_dir: Path = DOWNLOADS_DIR):
        self.download_dir = download_dir

    def download_video(
        self,
        video_url: str,
        custom_filename: Optional[str] = None,
        proxy: Optional[str] = None,
        target_dir: Optional[str] = None,
        channel_name: Optional[str] = None,
        min_duration: Optional[int] = None,
        max_duration: Optional[int] = None,
        is_studio: bool = False,
        include_shorts: bool = True,
        include_longform: bool = True,
        min_views: Optional[int] = None,
        max_age_days: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Tải video/shorts YouTube chất lượng tốt nhất về thư mục local.
        Hỗ trợ proxy riêng, custom thư mục lưu, bộ lọc thời lượng, lưu theo thư mục riêng từng kênh và thư mục studio.
        """
        from backend.modules.ai_video_engine import sanitize_filename
        from backend.database import is_save_by_channel_folder_enabled

        import re
        if target_dir:
            base_save = Path(target_dir)
            if is_save_by_channel_folder_enabled() and channel_name and channel_name.strip() and channel_name.strip() not in ("Dán trực tiếp", "Direct Links"):
                clean_ch = re.sub(r'[\\/*?:"<>|]', '', channel_name).strip()
                save_dir = base_save / (clean_ch or "Direct Links")
            else:
                save_dir = base_save
        elif channel_name and channel_name.strip() and channel_name.strip() not in ("Dán trực tiếp", "Direct Links"):
            if is_save_by_channel_folder_enabled():
                # Lưu vào thư mục con riêng theo tên kênh (mặc định ON)
                clean_ch = re.sub(r'[\\/*?:"<>|]', '', channel_name).strip()
                save_dir = self.download_dir / (clean_ch or "Direct Links")
            else:
                # Toggle OFF → lưu phẳng vào thư mục download gốc, không tạo subfolder
                save_dir = self.download_dir
        else:
            save_dir = self.download_dir / "Direct Links"
        save_dir.mkdir(parents=True, exist_ok=True)

        if custom_filename:
            # Ngăn chặn Path Traversal theo chuẩn OWASP A01 & NIST SP 800-218
            safe_name = Path(custom_filename).name
            outtmpl = str(save_dir / safe_name)
        elif channel_name and channel_name.strip() and channel_name.strip() not in ("Dán trực tiếp", "Direct Links"):
            safe_ch = sanitize_filename(channel_name, 25)
            outtmpl = str(save_dir / f"[{safe_ch}]_%(title).35s_[%(id)s].%(ext)s")
        else:
            outtmpl = str(save_dir / "[%(uploader)s]_%(title).35s_[%(id)s].%(ext)s")

        cookies_file = resolve_cookies_file()
        cookie_fp = cookie_fingerprint(cookies_file)

        # Cấu hình FFmpeg location cho yt-dlp & external downloaders (m3u8, HLS)
        ffmpeg_dir = None
        try:
            from backend.modules.video_core.hardware_accel import get_ffmpeg_binary
            ff_bin = get_ffmpeg_binary()
            if ff_bin and os.path.exists(ff_bin):
                ffmpeg_dir = os.path.dirname(os.path.abspath(ff_bin))
                if ffmpeg_dir not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
        except Exception:
            pass

        def _extract_age_days(d: Dict[str, Any]) -> Optional[float]:
            from datetime import datetime, timezone
            ts = d.get('timestamp')
            if ts is not None:
                try:
                    return max(0.0, (time.time() - float(ts)) / 86400.0)
                except (TypeError, ValueError):
                    pass
            up_date = d.get('upload_date')
            if up_date:
                try:
                    dt = datetime.strptime(str(up_date).strip(), "%Y%m%d").replace(tzinfo=timezone.utc)
                    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
                except ValueError:
                    pass
            return None

        # Filter duration & video type (Shorts <= 180s vs Long-form > 180s)
        def duration_filter(info_dict, *, incomplete=False):
            # Bỏ qua livestream đang phát trực tiếp hoặc sắp diễn ra
            if info_dict.get('is_live') or info_dict.get('live_status') in ('is_live', 'is_upcoming', 'post_live'):
                return "Bỏ qua video Livestream đang phát sóng trực tiếp"

            dur = info_dict.get('duration')
            yt_guard.remember_duration(info_dict.get('id'), dur)
            if dur is not None:
                is_short = (dur <= 180)
                if is_short and not include_shorts:
                    return f"Bỏ qua YouTube Shorts ({dur}s) theo cấu hình bộ lọc"
                if not is_short and not include_longform:
                    return f"Bỏ qua video dài Long-form ({dur}s) theo cấu hình bộ lọc"
                if not is_short:
                    if min_duration is not None and dur < min_duration:
                        return f"Thời lượng video ({dur}s) ngắn hơn mức tối thiểu ({min_duration}s)"
                    if max_duration is not None and dur > max_duration:
                        return f"Thời lượng video ({dur}s) dài hơn mức tối đa ({max_duration}s)"
            if min_views is not None and min_views > 0:
                views = info_dict.get('view_count')
                if views is not None and views < min_views:
                    yt_guard.remember_low_views(info_dict.get('id'), views)
                    return f"Bỏ qua video ({views:,} lượt xem < tối thiểu {min_views:,})"
            if max_age_days is not None and max_age_days > 0:
                age_days = _extract_age_days(info_dict)
                if age_days is not None and age_days > max_age_days:
                    return f"Bỏ qua video cũ ({age_days:.1f} ngày > tối đa {max_age_days} ngày)"
            return None

        normalized_proxy = normalize_proxy_url(proxy)
        ip_key = _get_ip_limiter_key(normalized_proxy)

        id_match = re.search(r'(?:v=|/shorts/|youtu\.be/)([a-zA-Z0-9_-]{11})', video_url)
        if id_match:
            known_id = id_match.group(1)
            if yt_guard.is_geo_blocked(known_id, ip_key):
                geo = classify_youtube_error("not available in your country")
                return {"success": False, "error": geo, "message": geo["message"]}
            known_dur = yt_guard.get_duration(known_id)
            if known_dur:
                skip_reason = duration_filter({'duration': known_dur})
                if skip_reason:
                    log_event("INFO", f"{skip_reason} (cache: {known_id})")
                    return None

        def abort_progress_hook(d):
            try:
                from backend.modules.yt_monitor import is_scan_aborted
                if is_scan_aborted():
                    raise Exception("Download aborted by user")
            except Exception as e:
                if "aborted by user" in str(e).lower():
                    raise

        def _build_ydl_opts(use_cookie_path: Optional[Path], ydl_logger=None) -> Dict[str, Any]:
            # Let yt-dlp select its native client strategy instead of overriding player_client
            # or desktop User-Agent (forcing 'web'/'tv'/'android_vr' in 2026+ breaks formats/403).
            opts: Dict[str, Any] = {
                'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
                'outtmpl': outtmpl,
                'quiet': False,
                'no_warnings': False if ydl_logger else True,
                'ignoreerrors': False,
                'noplaylist': True,
                'socket_timeout': 60,
                'retries': 5,
                'fragment_retries': 5,
                'js_runtimes': {'deno': {}, 'node': {}},
                'sleep_interval': 5,
                'max_sleep_interval': 10,
                'sleep_interval_requests': 1,
                'match_filter': duration_filter,
                'progress_hooks': [abort_progress_hook],
            }
            if ydl_logger:
                opts['logger'] = ydl_logger
            if ffmpeg_dir:
                opts['ffmpeg_location'] = ffmpeg_dir
            if normalized_proxy:
                opts['proxy'] = normalized_proxy
            if use_cookie_path:
                opts['cookiefile'] = str(use_cookie_path)
            return opts

        _NON_COOKIE_FALLBACK_TYPES = {
            "PROXY_ERROR", "VIDEO_PRIVATE", "VIDEO_UNAVAILABLE", "VIDEO_PREMIERE",
            "JS_RUNTIME_MISSING", "FFMPEG_MISSING", "GEO_RESTRICTED", "AGE_RESTRICTED",
        }

        def _run_extract_once(use_cookie_path: Optional[Path]):
            cookie_warning = {"rotated": False}

            class _YdlLogger:
                def debug(self, msg):
                    pass

                def info(self, msg):
                    pass

                def warning(self, msg):
                    msg_l = str(msg).lower()
                    if "cookies are no longer valid" in msg_l or "cookie" in msg_l and "invalid" in msg_l:
                        cookie_warning["rotated"] = True

                def error(self, msg):
                    logger.debug(f"[yt-dlp] {msg}")

            opts = _build_ydl_opts(use_cookie_path, ydl_logger=_YdlLogger())
            with yt_dlp.YoutubeDL(opts) as ydl:
                try:
                    info = ydl.extract_info(video_url, download=True)
                except Exception as exc:
                    if cookie_warning["rotated"]:
                        raise RuntimeError(f"Cookies expired/rotated: {exc}") from exc
                    raise
                return ydl, info

        try:
            yt_guard.check_blocked(ip_key, cookie_fp)
            log_event("INFO", f"Bắt đầu tải video: {video_url}")
            with _ip_download_slot(normalized_proxy):
                yt_guard.check_blocked(ip_key, cookie_fp)
                try:
                    try:
                        ydl, info = _run_extract_once(cookies_file)
                    except Exception as first_err:
                        first_err_str = str(first_err)
                        if "cookies expired/rotated" in first_err_str.lower():
                            mark_cookies_file_invalid(cookies_file)
                        if cookies_file and "aborted by user" not in first_err_str.lower():
                            first_classified = classify_youtube_error(first_err_str)
                            if first_classified["type"] not in _NON_COOKIE_FALLBACK_TYPES or "cookies expired/rotated" in first_err_str.lower():
                                log_event(
                                    "WARNING",
                                    f"Cookies '{cookies_file.name}' không khả dụng/đã hết hạn ({first_classified['type']}); thử tải lại bình thường không dùng cookies cho {video_url}."
                                )
                                ydl, info = _run_extract_once(None)
                                # Cookie failed while cookieless succeeded -> mark this file signature stale until modified
                                mark_cookies_file_invalid(cookies_file)
                            else:
                                raise
                        else:
                            raise
                except Exception as slot_err:
                    if classify_youtube_error(str(slot_err))["type"] == "BOT_DETECTION":
                        if yt_guard.mark_blocked(ip_key, cookie_fp):
                            log_event("WARNING", f"YouTube chặn bot: tạm nghỉ tải 1 giờ trên '{ip_key}'.")
                    raise

            if not info:
                return None

            if info.get('_match_filter_reason'):
                log_event("INFO", f"Bỏ qua tải '{info.get('title', video_url)}': {info.get('_match_filter_reason')}")
                return None

            video_id = info.get('id')
            title = info.get('title')
            duration = info.get('duration', 0)
            channel_id = info.get('channel_id')
            tags = ",".join(info.get('tags', [])[:10])

            # Bỏ qua livestream đang phát
            if info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming'):
                log_event("INFO", f"Bỏ qua tải '{title}': Video là Livestream đang phát sóng trực tiếp")
                return None

            # Secondary safeguard for duration & video type
            if duration:
                is_short = (duration <= 180)
                if is_short and not include_shorts:
                    log_event("INFO", f"Bỏ qua YouTube Shorts '{title}' ({duration}s) theo cấu hình")
                    return None
                if not is_short and not include_longform:
                    log_event("INFO", f"Bỏ qua video dài Long-form '{title}' ({duration}s) theo cấu hình")
                    return None
                if not is_short:
                    if min_duration is not None and duration < min_duration:
                        log_event("INFO", f"Bỏ qua video '{title}' ({duration}s): ngắn hơn tối thiểu {min_duration}s")
                        return None
                    if max_duration is not None and duration > max_duration:
                        log_event("INFO", f"Bỏ qua video '{title}' ({duration}s): dài hơn tối đa {max_duration}s")
                        return None

            if min_views is not None and min_views > 0:
                views = info.get('view_count')
                if views is not None and views < min_views:
                    yt_guard.remember_low_views(video_id, views)
                    log_event("INFO", f"Bỏ qua video '{title}' ({views:,} lượt xem < tối thiểu {min_views:,})")
                    return None

            if max_age_days is not None and max_age_days > 0:
                age_days = _extract_age_days(info)
                if age_days is not None and age_days > max_age_days:
                    log_event("INFO", f"Bỏ qua video '{title}' ({age_days:.1f} ngày > tối đa {max_age_days} ngày)")
                    return None

            # Tìm đường dẫn file đã lưu chính xác
            downloaded_file = ydl.prepare_filename(info)
            if not os.path.exists(downloaded_file):
                base_stem = os.path.splitext(downloaded_file)[0]
                for ext_cand in ["mp4", "mkv", "webm", "m4a"]:
                    cand = f"{base_stem}.{ext_cand}"
                    if os.path.exists(cand):
                        downloaded_file = cand
                        break
            if not os.path.exists(downloaded_file):
                for f in save_dir.rglob(f"*{video_id}*"):
                    downloaded_file = str(f)
                    break
                else:
                    for f in self.download_dir.rglob(f"*{video_id}*"):
                        downloaded_file = str(f)
                        break

            if not os.path.exists(downloaded_file) or os.path.getsize(downloaded_file) < 1024:
                warn_msg = f"File tải về bị lỗi, không tồn tại hoặc rỗng (<1KB): '{title}' ({video_url})"
                log_event("WARNING", warn_msg)
                return None

            # Lưu vào database
            from datetime import datetime
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn = get_connection()
            try:
                cursor = conn.cursor()
                cursor.execute('''
                INSERT INTO videos (
                    channel_id, yt_video_id, title, original_url, duration, 
                    download_path, ai_tags, status, error_message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'downloaded', NULL, ?)
                ON CONFLICT(yt_video_id) DO UPDATE SET
                    download_path=excluded.download_path,
                    status='downloaded',
                    error_message=NULL
                ''', (channel_id, video_id, title, video_url, duration, downloaded_file, tags, now_str))

                # Ghi nhận vào lịch sử chống trùng lặp vĩnh viễn
                cursor.execute('''
                    INSERT OR IGNORE INTO download_history (yt_video_id, channel_id, title, downloaded_at)
                    VALUES (?, ?, ?, ?)
                ''', (video_id, channel_id, title, now_str))
                
                cursor.execute("SELECT id FROM videos WHERE yt_video_id = ?", (video_id,))
                row = cursor.fetchone()
                video_db_id = row[0] if row else None
                conn.commit()
            finally:
                conn.close()

            log_event("INFO", f"Đã tải thành công video: {title} ({duration}s)")
            return {
                "success": True,
                "video_id": video_id,
                "db_id": video_db_id,
                "title": title,
                "duration": duration,
                "file_path": downloaded_file,
                "tags": tags
            }

        except yt_guard.YouTubeCooldown as e:
            cooldown = {"type": "BOT_DETECTION", "title": "YouTube Chặn Bot Detection",
                        "message": str(e), "action": "retry"}
            return {"success": False, "error": cooldown, "message": str(e)}

        except Exception as e:
            err_str = str(e)
            if "aborted by user" in err_str.lower():
                log_event("WARNING", f"🛑 Đã dừng tải video '{video_url}' do người dùng yêu cầu dừng khẩn cấp.")
                return None
            classified = classify_youtube_error(err_str)
            if classified["type"] == "GEO_RESTRICTED" and id_match:
                yt_guard.remember_geo(id_match.group(1), ip_key)
            if classified["type"] == "VIDEO_PREMIERE":
                log_event("INFO", f"⏳ Bỏ qua video chưa công chiếu: {classified['message']} (URL: {video_url})")
            else:
                logger.exception(f"Lỗi tải video YouTube {video_url} [{classified['type']}]: {err_str}")
                log_event("ERROR", f"[{classified['title']}] {classified['message']} (URL: {video_url})", details=err_str)

            # Cố gắng lưu trạng thái lỗi vào DB nếu nhận dạng được video ID
            try:
                import re
                m = re.search(r'(?:v=|\/shorts\/|youtu\.be\/)([a-zA-Z0-9_-]{11})', video_url)
                if m:
                    extracted_id = m.group(1)
                    from datetime import datetime
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    conn = get_connection()
                    try:
                        cursor = conn.cursor()
                        cursor.execute('''
                            INSERT INTO videos (yt_video_id, original_url, status, error_message, created_at)
                            VALUES (?, ?, 'error', ?, ?)
                            ON CONFLICT(yt_video_id) DO UPDATE SET
                                status = 'error',
                                error_message = excluded.error_message,
                                created_at = excluded.created_at
                        ''', (extracted_id, video_url, classified["message"], now_str))
                        conn.commit()
                    finally:
                        conn.close()
            except Exception:
                pass

            return {
                "success": False,
                "error": classified,
                "message": classified["message"]
            }

def classify_youtube_error(err_str: str) -> Dict[str, str]:
    """Phân loại chi tiết nguyên nhân lỗi tải YouTube cho người dùng và giao diện UI"""
    # Normalize curly/smart apostrophes (e.g. YouTube's U+2019 '’') so bot messages always match
    err_lower = (err_str or "").lower().replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    if any(k in err_lower for k in ("georestricted", "not available in your country", "available in your country")):
        return {
            "type": "GEO_RESTRICTED",
            "title": "Video Giới Hạn Vùng Địa Lý",
            "message": "Video bị chặn theo quốc gia. Hãy sử dụng proxy hoặc VPN phù hợp với quốc gia của kênh.",
            "action": "use_proxy"
        }
    elif any(k in err_lower for k in ("proxy", "tunnel connection failed", "connection refused", "proxyerror", "socks5")):
        return {
            "type": "PROXY_ERROR",
            "title": "Lỗi Kết Nối Proxy",
            "message": "Không thể kết nối qua Proxy YouTube (Proxy chết, timeout hoặc sai thông tin xác thực). Vui lòng kiểm tra lại cấu hình Proxy.",
            "action": "check_proxy"
        }
    elif any(k in err_lower for k in ("age-restricted", "sign in to confirm your age")):
        return {
            "type": "AGE_RESTRICTED",
            "title": "Video Giới Hạn Độ Tuổi",
            "message": "Video bị giới hạn độ tuổi 18+, yêu cầu tài khoản đã đăng nhập qua file cookies.txt.",
            "action": "add_cookies"
        }
    elif any(k in err_lower for k in (
        "sign in to confirm you're not a bot",
        "bot confirmation",
        "confirm you're not a bot",
        "bot detection",
        "use --cookies-from-browser or --cookies",
    )):
        return {
            "type": "BOT_DETECTION",
            "title": "YouTube Chặn Bot Detection",
            "message": "YouTube yêu cầu xác minh bot. Cần bổ sung file cookies.txt (tại %APPDATA%\\ClipFlow hoặc thư mục gốc), giảm số luồng quét RSS, cài Node.js runtime hoặc đổi IP proxy sạch.",
            "action": "add_cookies"
        }
    elif "private video" in err_lower:
        return {
            "type": "VIDEO_PRIVATE",
            "title": "Video Riêng Tư",
            "message": "Video này được tác giả đặt ở chế độ riêng tư và không thể tải về.",
            "action": "skip_video"
        }
    elif any(k in err_lower for k in ("video unavailable", "has been removed", "deleted")):
        return {
            "type": "VIDEO_UNAVAILABLE",
            "title": "Video Không Khả Dụng",
            "message": "Video đã bị xóa hoặc không còn tồn tại trên YouTube.",
            "action": "skip_video"
        }
    elif any(k in err_lower for k in ("js runtime", "javascript runtime")):
        return {
            "type": "JS_RUNTIME_MISSING",
            "title": "Thiếu Node.js Runtime",
            "message": "yt-dlp cần Node.js để giải mã thuật toán YouTube signature. Vui lòng cài đặt Node.js trên máy.",
            "action": "install_nodejs"
        }
    elif any(k in err_lower for k in ("premieres in", "live event", "is scheduled", "upcoming")):
        return {
            "type": "VIDEO_PREMIERE",
            "title": "Video Chưa Công Chiếu",
            "message": "Video là lịch công chiếu trực tiếp và chưa phát sóng trên YouTube.",
            "action": "skip_video"
        }
    elif "ffmpeg" in err_lower:
        return {
            "type": "FFMPEG_MISSING",
            "title": "Lỗi FFmpeg Ghép File",
            "message": "Không tìm thấy FFmpeg để ghép luồng video + audio chất lượng cao.",
            "action": "install_ffmpeg"
        }
    else:
        return {
            "type": "GENERAL_DOWNLOAD_ERROR",
            "title": "Lỗi Tải Video YouTube",
            "message": f"Không thể tải video: {err_str[:220]}",
            "action": "retry"
        }

yt_downloader = YouTubeDownloader()
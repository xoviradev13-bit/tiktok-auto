import time
import re
import threading
import concurrent.futures
from typing import Dict, Any, Optional, List
from backend.database import get_connection, log_event
from backend.modules.gpm_client import gpm_client
from backend.modules.metrics_tracker import metrics_tracker
from backend.modules.account_health import account_health
from backend.logger import get_logger
from backend.modules.gpm_profile_reader import (
    fetch_account_info_from_gpm, 
    is_gpm_reader_available, 
    list_gpm_profiles_status
)

logger = get_logger("tiktok_tracker")

_busy_profiles_lock = threading.Lock()
_busy_profiles = set()
_scan_state_lock = threading.Lock()
_is_scanning_all = False
_cancel_scan_flag = False
_scan_cancel_event = threading.Event()
_active_browser_scan_ids = set()
_scan_progress = {
    "is_scanning": False,
    "cancelling": False,
    "cancelled": False,
    "current": 0,
    "current_index": 0,
    "total": 0,
    "current_profile_name": "",
    "percent": 0,
    "success_count": 0,
    "status_message": "",
    "message": ""
}


def _close_profiles_async(profile_ids: List[str]) -> None:
    """Đóng khẩn cấp song song các GPM profile đang quét để ngắt kết nối Playwright/CDP ngay lập tức."""
    def _stop_one(gid: str) -> None:
        try:
            gpm_client.stop_profile(gid)
        except Exception as err:
            logger.debug(f"Bỏ qua lỗi khi đóng khẩn cấp profile {gid}: {err}")

    threads = [threading.Thread(target=_stop_one, args=(gid,), daemon=True) for gid in profile_ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=6.0)

def parse_followers(val: Any) -> int:
    """Chuyển đổi chuỗi follower (10.5K, 1.2M, 10,450, 1) sang số nguyên an toàn"""
    if val is None or val == "":
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip().replace(',', '').replace(' ', '')
    m = re.search(r'([\d.]+)\s*([KMBkmb])?', s)
    if not m:
        return 0
    try:
        num = float(m.group(1))
        unit = (m.group(2) or '').upper()
        if unit == 'K':
            return int(num * 1000)
        elif unit == 'M':
            return int(num * 1000000)
        elif unit == 'B':
            return int(num * 1000000000)
        return int(num)
    except Exception:
        return 0

def is_profile_busy(gpm_id: str) -> bool:
    with _busy_profiles_lock:
        return gpm_id in _busy_profiles

def set_profile_busy(gpm_id: str, busy: bool = True):
    with _busy_profiles_lock:
        if busy:
            _busy_profiles.add(gpm_id)
        else:
            _busy_profiles.discard(gpm_id)

def try_acquire_profile_busy(gpm_id: str) -> bool:
    """Đặt cờ bận nguyên tử (atomic) cho profile; trả False nếu profile đang được worker khác sử dụng."""
    if not gpm_id:
        return False
    with _busy_profiles_lock:
        if gpm_id in _busy_profiles:
            return False
        _busy_profiles.add(gpm_id)
        return True


def get_busy_profiles() -> set:
    """Trả về bản sao danh sách profile đang bận hiện tại."""
    with _busy_profiles_lock:
        return set(_busy_profiles)


_browser_slot_cond = threading.Condition()
_active_browser_slots = 0


def get_active_browser_slots() -> int:
    """Số trình duyệt đang mở đồng thời trên toàn hệ thống (Upload + Warm-up)."""
    with _browser_slot_cond:
        return _active_browser_slots


def acquire_browser_slot(
    max_slots: int,
    stop_event: Optional[threading.Event] = None,
    timeout: Optional[float] = None,
) -> bool:
    """Chờ và chiếm 1 slot trình duyệt toàn cục (cửa sổ trượt theo `max_slots`)."""
    global _active_browser_slots
    limit = max(1, int(max_slots or 1))
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    with _browser_slot_cond:
        while _active_browser_slots >= limit:
            if stop_event is not None and stop_event.is_set():
                return False
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                wait_s = min(0.5, rem)
            else:
                wait_s = 0.5
            _browser_slot_cond.wait(timeout=wait_s)
        if stop_event is not None and stop_event.is_set():
            return False
        _active_browser_slots += 1
        return True


def release_browser_slot() -> None:
    """Trả 1 slot trình duyệt toàn cục và đánh thức worker đang chờ ngay lập tức."""
    global _active_browser_slots
    with _browser_slot_cond:
        if _active_browser_slots > 0:
            _active_browser_slots -= 1
        _browser_slot_cond.notify_all()

class TikTokTracker:
    def __init__(self):
        pass

    def extract_metrics_from_page(self, page) -> Dict[str, Any]:
        """
        Xác minh chính xác tài khoản ĐANG ĐĂNG NHẬP (Logged-in Account) trong phiên GPMLogin.
        Tuyệt đối không lấy nhầm public profile của người khác khi lướt web:
        1. Gọi TikTok Passport Session API (/passport/web/account/info/?app_id=1233) - Chỉ có khi đã đăng nhập.
        2. Gọi TikTok Studio User API (/tiktokstudio/api/web/user) - Chỉ trả về data của chủ sở hữu session.
        3. Đọc window.__UNIVERSAL_DATA_FOR_REHYDRATION__["__DEFAULT_SCOPE__"]["webapp.app-context"].user.
        4. Nếu KHÔNG có phiên đăng nhập hợp lệ -> Trả về is_logged_in = False.
        5. Nếu ĐÃ ĐĂNG NHẬP -> Dùng chính xác authenticated username đó để truy vấn Follower.
        """
        try:
            raw = page.evaluate(r"""
                async () => {
                    let authUsername = null;
                    let authNickname = null;
                    let authUserId = null;
                    let authSecUid = null;
                    let isLoggedIn = false;
                    let followersRaw = null;

                    // 1. KIỂM TRA QUA TIKTOK STUDIO USER SESSION API (ƯU TIÊN SỐ 1 - CHỨA UNIQID & NICKNAME MỚI NHẤT)
                    try {
                        const studioQs = "aid=1988&app_name=tiktok_creator_center&device_platform=web_pc&channel=tiktok_web&os=win&browser_name=Mozilla&browser_platform=Win32";
                        const sRes = await fetch(`https://www.tiktok.com/tiktokstudio/api/web/user?${studioQs}`, {
                            credentials: "include",
                            headers: { "Accept": "application/json" }
                        });
                        if (sRes.ok) {
                            const sData = await sRes.json();
                            const ub = sData?.userBaseInfo?.UserProfile?.UserBase;
                            if (ub && ub.Id) {
                                isLoggedIn = true;
                                authUserId = String(ub.Id);
                                if (ub.SecUid) authSecUid = String(ub.SecUid).trim();
                                if (ub.UniqId) authUsername = ub.UniqId;
                                if (ub.NickName) authNickname = ub.NickName;
                                const fc = ub.FanCount ?? ub.FanCnt;
                                if (fc !== undefined && fc !== null) followersRaw = fc;
                            }
                        }
                    } catch(e) {}

                    // 2. KIỂM TRA QUA SSR HYDRATION: webapp.app-context.user (AUTHENTICATED VIEWER)
                    try {
                        const scope = window.__UNIVERSAL_DATA_FOR_REHYDRATION__?.["__DEFAULT_SCOPE__"] || {};
                        const appUser = scope["webapp.app-context"]?.user;
                        if (appUser && (appUser.uniqueId || appUser.id)) {
                            isLoggedIn = true;
                            if (!authUserId && appUser.id) authUserId = String(appUser.id);
                            if (!authSecUid && appUser.secUid) authSecUid = String(appUser.secUid).trim();
                            if (!authUsername && appUser.uniqueId) authUsername = appUser.uniqueId;
                            if (!authNickname && appUser.nickname) authNickname = appUser.nickname;
                        }
                    } catch(e) {}

                    // 3. FALLBACK: KIỂM TRA QUA PASSPORT SESSION API (NẾU CHƯA CÓ HOẶC BỔ SUNG)
                    if (!authUsername || !authUserId) {
                        try {
                            const passRes = await fetch("https://www.tiktok.com/passport/web/account/info/?app_id=1233", {
                                credentials: "include",
                                headers: { "Accept": "application/json" }
                            });
                            if (passRes.ok) {
                                const pData = await passRes.json();
                                if (pData?.message === "success" && pData?.data?.user_id) {
                                    isLoggedIn = true;
                                    if (!authUserId) authUserId = String(pData.data.user_id);
                                    if (!authSecUid && pData.data.sec_user_id) authSecUid = String(pData.data.sec_user_id).trim();
                                    if (!authUsername) authUsername = pData.data.username || pData.data.screen_name || null;
                                    if (!authNickname) authNickname = pData.data.screen_name || null;
                                }
                            }
                        } catch(e) {}
                    }

                    // NẾU TẤT CẢ CÁC NGUỒN XÁC THỰC ĐỀU BÁO CHƯA ĐĂNG NHẬP:
                    if (!isLoggedIn || !authUsername) {
                        return {
                            isLoggedIn: false,
                            username: null,
                            nickname: null,
                            userId: null,
                            followersRaw: 0,
                            reason: "no_authenticated_session"
                        };
                    }

                    // 4. TRÍCH XUẤT FOLLOWER CHÍNH CHỦ CỦA AUTHENTICATED USER
                    // 4.1. Thử lấy từ container thông tin TikTok Studio DOM
                    try {
                        const hoverEl = document.querySelector('[data-tt*="UserInfo"]') || document.querySelector('[data-tt="NewHome_UserInfo_Hover"]');
                        if (hoverEl) {
                            const ht = hoverEl.innerText || '';
                            const hm = ht.match(/Follower[s]?\s*[\n:]?\s*([\d.,]+[KMBkmb]?)/i) || ht.match(/([\d.,]+[KMBkmb]?)\s*[\n:]?\s*Follower[s]?/i);
                            if (hm && (followersRaw === null || followersRaw === undefined)) {
                                followersRaw = hm[1];
                            }
                        }
                    } catch(e) {}

                    // 4.2. Truy vấn trực tiếp trang cá nhân chính chủ /@authUsername để lấy số follower & tổng videoCount chuẩn xác
                    let videoCount = null;
                    if (authUsername) {
                        try {
                            const uClean = authUsername.replace(/^@/, '').trim();
                            const pRes = await fetch(`https://www.tiktok.com/@${uClean}`, {
                                credentials: "include"
                            });
                            if (pRes.ok) {
                                const htmlText = await pRes.text();
                                const rehyMatch = htmlText.match(/<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>([\s\S]*?)<\/script>/);
                                if (rehyMatch) {
                                    const parsed = JSON.parse(rehyMatch[1]);
                                    const userInfo = parsed?.["__DEFAULT_SCOPE__"]?.["webapp.user-detail"]?.userInfo;
                                    // ĐẢM BẢO CHỈ LẤY SỐ LIỆU NẾU TRANG KHỚP CHÍNH XÁC AUTHENTICATED USERNAME
                                    if (userInfo?.user?.uniqueId && userInfo.user.uniqueId.toLowerCase() === uClean.toLowerCase()) {
                                        if (userInfo.stats?.videoCount !== undefined) {
                                            videoCount = Number(userInfo.stats.videoCount);
                                        }
                                        if ((followersRaw === null || followersRaw === undefined || followersRaw === 0 || followersRaw === '0') && userInfo.stats?.followerCount !== undefined) {
                                            followersRaw = userInfo.stats.followerCount;
                                        }
                                    }
                                }
                                if (videoCount === null) {
                                    const vm = htmlText.match(/"videoCount":\s*(\d+)/i);
                                    if (vm) videoCount = parseInt(vm[1], 10);
                                }
                                if (followersRaw === null || followersRaw === undefined) {
                                    const fm = htmlText.match(/"followerCount":\s*(\d+)/i) || htmlText.match(/"fanCount":\s*(\d+)/i);
                                    if (fm) followersRaw = parseInt(fm[1], 10);
                                }
                            }
                        } catch(e) {}
                    }

                    // 4.3. Gọi Aweme Insight API (request 35 ngày, cắt status:2 cuối để lấy đủ 30 ngày đã chốt tính từ hiện tại)
                    let views30d = null;
                    let views7d = null;
                    try {
                        const typeReq = JSON.stringify([
                            { insigh_type: "vv_history", days: 35, end_days: 1 },
                            { insigh_type: "follower_num_history", days: 14, end_days: 1 }
                        ]);
                        const tzOffset = -(new Date().getTimezoneOffset()) * 60;
                        const iRes = await fetch(`/aweme/v2/data/insight/?tz_offset=${tzOffset}&type_requests=${encodeURIComponent(typeReq)}`, {
                            credentials: "include",
                            signal: AbortSignal.timeout(4000)
                        });
                        if (iRes.ok) {
                            const iData = await iRes.json();
                            const fnHist = iData?.follower_num_history || [];
                            if (Array.isArray(fnHist) && fnHist.length > 0) {
                                for (let idx = fnHist.length - 1; idx >= 0; idx--) {
                                    if (Number(fnHist[idx]?.status) === 2) continue;
                                    if (fnHist[idx]?.value !== null && fnHist[idx]?.value !== undefined) {
                                        followersRaw = Number(fnHist[idx].value);
                                        break;
                                    }
                                }
                            }
                            const vv = iData?.vv_history;
                            if (Array.isArray(vv) && vv.length > 0) {
                                let trim = 0;
                                for (let idx = vv.length - 1; idx >= 0; idx--) {
                                    if (Number(vv[idx]?.status) === 2) trim += 1;
                                    else break;
                                }
                                const end = vv.length - trim;
                                const start30 = Math.max(0, end - 30);
                                let sum30 = 0;
                                for (let idx = start30; idx < end; idx++) sum30 += Number(vv[idx]?.value || 0) || 0;
                                views30d = sum30;

                                const start7 = Math.max(0, end - 7);
                                let sum7 = 0;
                                for (let idx = start7; idx < end; idx++) sum7 += Number(vv[idx]?.value || 0) || 0;
                                views7d = sum7;
                            }
                        }
                    } catch(e) {}

                    // 5. KIỂM TRA CHƯƠNG TRÌNH CREATOR REWARDS (TIKTOK BETA)
                    const _parseCount = (val) => {
                        if (typeof val === "number") return Math.floor(val);
                        const s = String(val || "0").trim().replace(/,/g, "").replace(/\s+/g, "");
                        const m = s.match(/([\d.]+)\s*([KMBkmb])?/);
                        if (!m) return 0;
                        const num = parseFloat(m[1]) || 0;
                        const unit = (m[2] || "").toUpperCase();
                        if (unit === "K") return Math.floor(num * 1000);
                        if (unit === "M") return Math.floor(num * 1000000);
                        if (unit === "B") return Math.floor(num * 1000000000);
                        return Math.floor(num);
                    };
                    let creatorProgram = "unknown";
                    try {
                        const parsedF = _parseCount(followersRaw);
                        if (parsedF < 10000) {
                            creatorProgram = "ineligible";
                        } else {
                            creatorProgram = "active"; // Tài khoản >= 10k mặc định chuẩn Beta trừ khi reward_analytics xác nhận khác
                            try {
                                const mRes = await fetch("/tiktok/v1/creator/m10n_center/reward_analytics", {
                                    credentials: "include",
                                    signal: AbortSignal.timeout(4000)
                                });
                                if (mRes.ok) {
                                    const mData = await mRes.json();
                                    const okStatus = mData?.status_code === 0 || Boolean(mData?.data);
                                    if (okStatus) {
                                        const inc = mData?.data?.m10n_program_user_income || mData?.m10n_program_user_income || [];
                                        const hasCrp = inc.some(p => p.m10n_program === 9 || /creator\s*reward/i.test(p.m10n_program_name || ""));
                                        creatorProgram = hasCrp ? "active" : (inc.length > 0 ? "banned" : "not_enrolled");
                                    }
                                }
                            } catch(e) {}
                        }
                    } catch(e) {}

                    // 6. CÀO DANH SÁCH VIDEO TIKTOK STUDIO (THEO CHUẨN UNTITLED-6)
                    let videosRaw = [];
                    try {
                        const ccEl = document.getElementById("__Creator_Center_Context__");
                        if (ccEl && ccEl.textContent) {
                            const s = ccEl.textContent.replace(/&quot;/g, '"').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
                            const parsed = JSON.parse(s);
                            const candidates = [
                                parsed.firstBatchQueryItems?.item_list,
                                parsed.firstBatchQueryItems?.itemList,
                                parsed.item_list,
                                parsed.itemList,
                                parsed.post_list
                            ];
                            for (const b of candidates) {
                                if (Array.isArray(b) && b.length > 0) {
                                    videosRaw = b;
                                    break;
                                }
                            }
                        }
                    } catch(e) {}
                    if (!videosRaw.length) {
                        try {
                            const u = "/tiktok/creator/manage/item_list/v1/?aid=1988&app_name=tiktok_creator_center&device_platform=web_pc&channel=tiktok_web";
                            const body = {
                                cursor: 0,
                                count: 100,
                                size: 100,
                                query: {
                                    sort_orders: [{ field_name: "post_time", order: 2 }],
                                    conditions: [],
                                    is_recent_posts: false
                                }
                            };
                            const fRes = await fetch(u, {
                                method: "POST",
                                headers: { "Content-Type": "application/json" },
                                body: JSON.stringify(body),
                                credentials: "include"
                            });
                            if (fRes.ok) {
                                const fData = await fRes.json();
                                const list = fData.item_list || fData.itemList || fData.data?.item_list || [];
                                if (Array.isArray(list) && list.length > 0) videosRaw = list;
                            }
                        } catch(e) {}
                    }

                    return {
                        isLoggedIn: true,
                        username: authUsername,
                        nickname: authNickname,
                        userId: authUserId,
                        secUid: authSecUid,
                        followersRaw: followersRaw,
                        videoCount: videoCount,
                        views30d: views30d,
                        views7d: views7d,
                        creatorProgram: creatorProgram,
                        videosRaw: videosRaw
                    };
                }
            """)

            is_logged_in = raw.get("isLoggedIn", False)
            username = raw.get("username")
            if username:
                username = username.strip().replace("@", "")
            followers = parse_followers(raw.get("followersRaw"))
            raw_cp = (raw.get("creatorProgram") or "").strip().lower()
            if followers < 10000:
                creator_program = "ineligible"
            elif raw_cp in ("active", "banned", "not_enrolled"):
                creator_program = raw_cp
            else:
                creator_program = "active"

            # Chuẩn hóa danh sách video cào được từ Browser
            from backend.modules.gpm_profile_reader import (
                parse_video_item_to_dict,
                sum_video_views_last_30_days,
                sum_video_views_last_7_days,
            )
            raw_vids = raw.get("videosRaw") or []
            browser_videos = []
            seen_ids = set()
            for it in raw_vids:
                pv = parse_video_item_to_dict(it)
                if pv and pv["video_id_str"] not in seen_ids:
                    seen_ids.add(pv["video_id_str"])
                    browser_videos.append(pv)

            raw_views_30d = raw.get("views30d")
            if raw_views_30d is not None:
                try:
                    views_30d = int(raw_views_30d)
                except Exception:
                    views_30d = sum_video_views_last_30_days(browser_videos)
            else:
                views_30d = sum_video_views_last_30_days(browser_videos)

            raw_views_7d = raw.get("views7d")
            if raw_views_7d is not None:
                try:
                    views_7d = int(raw_views_7d)
                except Exception:
                    views_7d = sum_video_views_last_7_days(browser_videos)
            else:
                views_7d = sum_video_views_last_7_days(browser_videos)

            raw_vc = raw.get("videoCount")
            video_count = int(raw_vc) if raw_vc is not None else None

            return {
                "is_logged_in": is_logged_in,
                "username": username if is_logged_in else None,
                "nickname": raw.get("nickname") if is_logged_in else None,
                "user_id": raw.get("userId") if is_logged_in else None,
                "tiktok_uid": raw.get("userId") if is_logged_in else None,
                "sec_uid": raw.get("secUid") if is_logged_in else None,
                "followers": followers if is_logged_in else 0,
                "video_count": video_count if is_logged_in else 0,
                "views_30d": views_30d if is_logged_in else 0,
                "views_7d": views_7d if is_logged_in else 0,
                "creator_program": creator_program if is_logged_in else "unknown",
                "videos": browser_videos,
                "found": bool(is_logged_in and username)
            }
        except Exception as e:
            log_event("WARNING", f"Lỗi trích xuất thông số TikTok từ trang: {e}")
            return {"is_logged_in": False, "username": None, "nickname": None, "user_id": None, "tiktok_uid": None, "sec_uid": None, "followers": 0, "found": False}

    def scan_single_gpm_profile(
        self,
        gpm_id: str,
        auto_close: bool = True,
        force_browser: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """
        Quét chỉ số của 1 profile GPMLogin.

        Ưu tiên (ZeroRAM Path): Đọc cookie từ client-agent session file
        → Gọi TikTok API trực tiếp mà KHÔNG MỞ BROWSER.

        Fallback (Browser Path): Mở GPMLogin profile qua Playwright CDP
        khi session file không tồn tại hoặc cookie hết hạn/bị thu hồi.

        Args:
            gpm_id: GPMLogin profile UUID.
            auto_close: Tự động đóng browser sau khi quét (chỉ áp dụng khi cần Browser Path).
            force_browser: Bắt buộc dùng Browser Path dù session file tồn tại.
            cancel_event: Event của batch scan để hủy ngang tức thì khi người dùng bấm Dừng Quét.
        """
        def _is_aborted() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        if _is_aborted():
            return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}

        if is_profile_busy(gpm_id):
            return {
                "success": False,
                "busy": True,
                "message": f"Profile {gpm_id} đang bận (đang đăng video hoặc đang quét dở)."
            }

        set_profile_busy(gpm_id, True)
        try:
            # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
            # FAST PATH (ZeroRAM): Đọc cookie từ profile GPMLogin trên ổ đĩa → Gọi TikTok API
            # Không mở browser, không tốn RAM, hoàn thành trong ~0.3 - 0.8s/profile
            # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
            if is_gpm_reader_available() and not force_browser:
                log_event("INFO", f"[ZeroRAM] Đang đọc cookie profile GPMLogin cho {gpm_id}...")
                session_result = fetch_account_info_from_gpm(gpm_id)
                if _is_aborted():
                    return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}

                if session_result.get("found") and session_result.get("is_logged_in"):
                    plat = session_result.get("platform", "tiktok")
                    if plat != "tiktok":
                        # Tự động quét và đồng bộ các kênh/trang con cùng số follower
                        f_count = 0
                        try:
                            from backend.modules.gpm_profile_reader import sync_profile_channels
                            ch_res = sync_profile_channels(gpm_id)
                            all_chs = (ch_res.get("youtube") or []) + (ch_res.get("facebook") or [])
                            def_ch = next((c for c in all_chs if c.get("is_default")), None) or (all_chs[0] if all_chs else None)
                            if def_ch:
                                f_count = def_ch.get("followers_count", 0)
                        except Exception as e:
                            log_event("WARNING", f"Lỗi sync_profile_channels khi quét profile {gpm_id}: {e}")

                        from backend.database import get_follower_thresholds
                        from backend.modules.notifier import notifier
                        thresholds = get_follower_thresholds()
                        target_th = thresholds.get(plat, 1000)

                        conn_p = get_connection()
                        try:
                            cur_p = conn_p.cursor()
                            cur_p.execute("SELECT name, COALESCE(notify_status, 'tracking') as notify_status FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
                            row_p = cur_p.fetchone()
                            p_name = row_p["name"] if row_p else gpm_id
                            curr_notify = (row_p["notify_status"] if row_p else "tracking").lower()

                            cur_p.execute("SELECT MAX(followers_count) as max_f FROM profile_channels WHERE gpm_id = ?", (gpm_id,))
                            max_f_row = cur_p.fetchone()
                            max_ch_f = max_f_row["max_f"] if max_f_row and max_f_row["max_f"] is not None else 0
                            effective_f = max(f_count, max_ch_f)

                            is_eligible = 1 if effective_f >= target_th else 0
                            new_notify = curr_notify
                            should_alert = False
                            if is_eligible == 1 and curr_notify == 'tracking':
                                should_alert = True
                                new_notify = 'sent'

                            cur_p.execute("""
                                UPDATE gpm_profiles SET
                                    platform = ?,
                                    channel_handle = COALESCE(NULLIF(?, ''), channel_handle),
                                    fb_page_id = COALESCE(NULLIF(?, ''), fb_page_id),
                                    tiktok_username = COALESCE(NULLIF(?, ''), tiktok_username),
                                    tiktok_nickname = COALESCE(NULLIF(?, ''), tiktok_nickname),
                                    tiktok_uid = COALESCE(NULLIF(?, ''), tiktok_uid),
                                    followers_count = ?,
                                    eligible_10k = ?,
                                    notify_status = ?,
                                    last_checked = datetime('now', 'localtime'),
                                    status = 'active',
                                    status_reason = ?
                                WHERE gpm_id = ?
                            """, (
                                plat,
                                session_result.get("channel_handle") or (session_result.get("username") if plat == 'youtube' else ''),
                                session_result.get("fb_page_id") or (session_result.get("username") if plat == 'facebook' else ''),
                                session_result.get("username") or "",
                                session_result.get("nickname") or "",
                                session_result.get("user_id") or "",
                                f_count,
                                is_eligible,
                                new_notify,
                                session_result.get("message") or "Đã kết nối phiên đăng nhập",
                                gpm_id
                            ))
                            conn_p.commit()
                        finally:
                            conn_p.close()

                        if should_alert:
                            log_event("INFO", f"🎉 [TIKTOK TRACKER] Profile [{plat.upper()}] {p_name} đạt {effective_f:,} (ngưỡng {target_th:,})! Gửi cảnh báo Telegram...")
                            notifier.send_threshold_alert(
                                profile_name=p_name,
                                username=session_result.get("username") or p_name,
                                followers=effective_f,
                                platform=plat,
                                threshold=target_th
                            )

                        account_health.update_health_status(gpm_id, "active", "")
                        return {
                            "success": True,
                            "is_logged_in": True,
                            "gpm_id": gpm_id,
                            "platform": plat,
                            "username": session_result.get("username"),
                            "nickname": session_result.get("nickname"),
                            "followers": f_count,
                            "eligible_10k": bool(is_eligible),
                            "scan_method": "gpm_profile_disk",
                            "message": f"[{plat.upper()}] {session_result.get('username')} ({f_count:,} followers)"
                        }

                    # Profile TikTok hợp lệ → cập nhật DB và trả về
                    u_name = session_result["username"]
                    n_name = session_result.get("nickname") or ""
                    t_uid = session_result.get("tiktok_uid") or session_result.get("user_id") or ""
                    s_uid = session_result.get("sec_uid") or ""
                    f_count = session_result.get("followers", 0)
                    v_30d = session_result.get("views_30d")
                    if v_30d is None:
                        v_30d = session_result.get("views_7d", 0)
                    cp_status = session_result.get("creator_program")
                    if not cp_status:
                        cp_status = "active" if f_count >= 10000 else "ineligible"
                    z_videos = session_result.get("videos") or []
                    z_vcount = session_result.get("video_count")
                    update_res = metrics_tracker.update_profile_stats(
                        gpm_id=gpm_id,
                        followers=f_count,
                        total_views=v_30d,
                        username=u_name,
                        nickname=n_name,
                        tiktok_uid=t_uid,
                        sec_uid=s_uid,
                        platform="tiktok",
                        creator_program=cp_status,
                        video_count=z_vcount
                    )

                    # Tự động lưu video và tính lại Flop Status (ZeroRAM Path)
                    try:
                        from backend.modules.channel_evaluator import upsert_profile_videos, recalculate_profile_flop
                        conn_z = get_connection()
                        try:
                            cur_z = conn_z.cursor()
                            cur_z.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
                            row_z = cur_z.fetchone()
                        finally:
                            conn_z.close()
                        if row_z:
                            if z_videos:
                                upsert_profile_videos(row_z["id"], z_videos)
                            recalculate_profile_flop(row_z["id"])
                    except Exception as ze:
                        log_event("WARNING", f"Lỗi lưu video & tính Flop (ZeroRAM) cho {gpm_id}: {ze}")

                    log_event("INFO", f"✅ [ZeroRAM] {gpm_id}: @{u_name} ({n_name}, uid={t_uid}) - {f_count:,} followers ({v_30d:,} views 30d, KHÔNG MỞ BROWSER)")
                    return {
                        "success": True,
                        "is_logged_in": True,
                        "gpm_id": gpm_id,
                        "username": u_name,
                        "nickname": n_name,
                        "tiktok_uid": t_uid,
                        "sec_uid": s_uid,
                        "followers": f_count,
                        "views_30d": v_30d,
                        "views_7d": session_result.get("views_7d", 0),
                        "eligible_10k": update_res.get("eligible_10k", False),
                        "scan_method": "gpm_profile_disk",
                        "message": f"[ZeroRAM] @{u_name} ({f_count:,} followers)"
                    }
                elif session_result.get("source") == "api_error":
                    log_event("WARNING", f"[ZeroRAM] Cookie {gpm_id} bị TikTok từ chối. Chuyển sang Browser Path...")
                elif session_result.get("source") == "no_session":
                    log_event("WARNING", f"[ZeroRAM] Profile {gpm_id} chưa có sessionid TikTok. Chuyển sang Browser Path...")
                else:
                    log_event("INFO", f"[ZeroRAM] Chưa có file cookie cho {gpm_id}. Chuyển sang Browser Path...")

            # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
            # BROWSER PATH (Fallback): Mở GPMLogin profile qua Playwright CDP
            # Chỉ chạy khi không có cookie hoặc cookie đã hết hạn
            # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
            if _is_aborted():
                return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}

            log_event("INFO", f"[Browser] Mở GPM profile {gpm_id} để quét follower (Browser Path)...")
            with _scan_state_lock:
                _active_browser_scan_ids.add(gpm_id)
            browser_started = False
            try:
                gpm_client.ensure_gpm_running()
                if _is_aborted():
                    return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}

                remote_address = gpm_client.start_profile(gpm_id, low_ram_mode=True, should_abort=_is_aborted)
                if _is_aborted():
                    return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}
                if not remote_address:
                    log_event("ERROR", f"Không thể khởi động GPM profile {gpm_id} để quét follower.")
                    return {"success": False, "message": "Không thể kết nối cổng debug GPMLogin"}
                browser_started = True

                try:
                    from playwright.sync_api import sync_playwright
                except ImportError:
                    return {"success": False, "message": "Playwright chưa được cài đặt"}

                result = {"username": None, "followers": 0, "found": False}
                from backend.modules.browser_adapters import connect_over_cdp_resilient

                def _restart_tracker():
                    gpm_client.stop_profile(gpm_id)
                    if _is_aborted():
                        return None
                    time.sleep(2.0)
                    if _is_aborted():
                        return None
                    return gpm_client.start_profile(gpm_id, low_ram_mode=True, should_abort=_is_aborted)

                with sync_playwright() as p:
                    browser = connect_over_cdp_resilient(
                        p,
                        remote_address,
                        profile_id=gpm_id,
                        restart_fn=_restart_tracker,
                        timeout_ms=25000,
                        max_attempts=3,
                        should_abort=_is_aborted,
                    )
                    ctx = browser.contexts[0] if browser.contexts else browser.new_context()

                    page = None
                    for pg in ctx.pages:
                        u = pg.url.lower()
                        if "tiktokstudio" in u or "creator-center" in u:
                            page = pg
                            break
                    if not page:
                        for pg in ctx.pages:
                            if "tiktok.com" in pg.url.lower():
                                page = pg
                                break
                    if not page:
                        page = ctx.pages[0] if ctx.pages else ctx.new_page()

                    if _is_aborted():
                        browser.close()
                        return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}

                    if "tiktokstudio" not in page.url.lower():
                        page.goto("https://www.tiktok.com/tiktokstudio", timeout=30000, wait_until="domcontentloaded")
                    if _is_aborted():
                        browser.close()
                        return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}
                    time.sleep(2.0)
                    if _is_aborted():
                        browser.close()
                        return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}

                    # Kiểm tra dấu hiệu tài khoản bị banned, restricted, checkpoint hoặc proxy dead
                    health = account_health.check_page_account_health(page, gpm_id)
                    if not health.get("healthy"):
                        result = {
                            "is_logged_in": False,
                            "username": None,
                            "followers": 0,
                            "found": False,
                            "health_status": health.get("status"),
                            "reason": health.get("reason")
                        }
                    else:
                        metrics = self.extract_metrics_from_page(page)
                        is_logged_in = metrics.get("is_logged_in", False)
                        username = metrics.get("username")
                        followers = metrics.get("followers", 0)

                        result = {
                            "is_logged_in": is_logged_in,
                            "username": username,
                            "nickname": metrics.get("nickname"),
                            "user_id": metrics.get("user_id"),
                            "tiktok_uid": metrics.get("tiktok_uid"),
                            "sec_uid": metrics.get("sec_uid"),
                            "followers": followers,
                            "views_30d": metrics.get("views_30d", 0),
                            "views_7d": metrics.get("views_7d", 0),
                            "creator_program": metrics.get("creator_program"),
                            "videos": metrics.get("videos") or [],
                            "found": bool(is_logged_in and username)
                        }
                    browser.close()
            except InterruptedError:
                return {"success": False, "cancelled": True, "gpm_id": gpm_id, "message": "Đã dừng quét"}
            finally:
                with _scan_state_lock:
                    _active_browser_scan_ids.discard(gpm_id)
                if browser_started and (auto_close or _is_aborted()):
                    gpm_client.stop_profile(gpm_id)

            if result.get("health_status") and result.get("health_status") != "active":
                h_status = result["health_status"].upper()
                h_reason = result.get("reason", "")
                logger.warning(f"Profile GPM {gpm_id} phát hiện trạng thái [{h_status}]: {h_reason}")
                return {
                    "success": False,
                    "is_logged_in": False,
                    "gpm_id": gpm_id,
                    "status": result["health_status"],
                    "scan_method": "browser_cdp",
                    "message": f"[{h_status}] {h_reason}"
                }

            if result.get("is_logged_in") and result.get("username"):
                u_name = result.get("username")
                n_name = result.get("nickname") or ""
                t_uid = result.get("tiktok_uid") or result.get("user_id") or ""
                s_uid = result.get("sec_uid") or ""
                f_count = result.get("followers", 0)
                cp_status = result.get("creator_program")
                if not cp_status:
                    cp_status = "active" if f_count >= 10000 else "ineligible"
                b_videos = result.get("videos") or []
                from backend.modules.gpm_profile_reader import sum_video_views_last_30_days
                b_views_30d = int(result.get("views_30d") if result.get("views_30d") is not None else sum_video_views_last_30_days(b_videos))

                b_vcount = result.get("video_count")
                update_res = metrics_tracker.update_profile_stats(
                    gpm_id=gpm_id,
                    followers=f_count,
                    total_views=b_views_30d,
                    username=u_name,
                    nickname=n_name,
                    tiktok_uid=t_uid,
                    sec_uid=s_uid,
                    platform="tiktok",
                    creator_program=cp_status,
                    video_count=b_vcount
                )
                account_health.update_health_status(gpm_id, "active", "")
                
                # Tự động lưu video và tính lại Flop Status (Browser Path)
                try:
                    from backend.modules.channel_evaluator import upsert_profile_videos, recalculate_profile_flop
                    conn_b = get_connection()
                    try:
                        cur_b = conn_b.cursor()
                        cur_b.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
                        row_b = cur_b.fetchone()
                    finally:
                        conn_b.close()
                    if row_b:
                        if b_videos:
                            upsert_profile_videos(row_b["id"], b_videos)
                        recalculate_profile_flop(row_b["id"])
                except Exception as be:
                    log_event("WARNING", f"Lỗi lưu video & tính Flop (Browser) cho {gpm_id}: {be}")

                log_event("INFO", f"✅ [Browser] Đã quét GPM profile {gpm_id}: @{u_name} ({n_name}, uid={t_uid}) - {f_count:,} followers ({b_views_30d:,} views 30d, Đủ 10K: {update_res.get('eligible_10k')})")
                return {
                    "success": True,
                    "is_logged_in": True,
                    "gpm_id": gpm_id,
                    "username": u_name,
                    "nickname": n_name,
                    "tiktok_uid": t_uid,
                    "sec_uid": s_uid,
                    "followers": f_count,
                    "views_30d": b_views_30d,
                    "views_7d": result.get("views_7d", 0),
                    "eligible_10k": update_res.get("eligible_10k", False),
                    "scan_method": "browser_cdp",
                    "message": f"[Browser] Cập nhật thành công: @{u_name} ({f_count:,} followers)"
                }
            else:
                account_health.update_health_status(gpm_id, "unlogged", "Chưa đăng nhập TikTok trên profile này")
                log_event("WARNING", f"Profile GPM {gpm_id} chưa đăng nhập tài khoản TikTok nào.")
                return {
                    "success": False,
                    "is_logged_in": False,
                    "gpm_id": gpm_id,
                    "status": "unlogged",
                    "scan_method": "browser_cdp",
                    "message": "Chưa đăng nhập TikTok trên profile này (hoặc phiên đăng nhập đã hết hạn)"
                }

        except Exception as e:
            log_event("ERROR", f"Loi quet GPM profile {gpm_id}: {str(e)}")
            return {"success": False, "message": str(e)}
        finally:
            set_profile_busy(gpm_id, False)

    def stop_scan(self) -> Dict[str, Any]:
        """Dừng ngay tiến trình quét toàn bộ profile theo yêu cầu của người dùng"""
        global _cancel_scan_flag, _is_scanning_all, _scan_progress
        with _scan_state_lock:
            if not _is_scanning_all and not _scan_progress.get("is_scanning", False):
                return {"success": True, "message": "Hiện không có tiến trình quét nào đang chạy."}
            _cancel_scan_flag = True
            _scan_cancel_event.set()
            _scan_progress["cancelling"] = True
            _scan_progress["cancelled"] = True
            _scan_progress["status_message"] = "🛑 Đang dừng quét và đóng các profile đang chạy..."
            _scan_progress["message"] = "🛑 Đang dừng quét và đóng các profile đang chạy..."
            active_ids = list(_active_browser_scan_ids)

        log_event("WARNING", "🛑 [TIKTOK TRACKER] Nhận được tín hiệu DỪNG QUÉT từ người dùng.")
        if active_ids:
            threading.Thread(target=_close_profiles_async, args=(active_ids,), daemon=True, name="StopScanBrowserKill").start()
        return {"success": True, "message": "🛑 Đang dừng quét và đóng các profile đang chạy..."}

    def get_scan_progress(self) -> Dict[str, Any]:
        """Lấy thông tin tiến độ quét trực tiếp thời gian thực"""
        global _scan_progress
        return dict(_scan_progress)

    def scan_all_profiles(self, delay_seconds: float = 1.0, max_workers: Optional[int] = None) -> Dict[str, Any]:
        """Quét toàn bộ danh sách profile GPM (hỗ trợ đa luồng Invisible Browser Pool 3-5 workers và Dừng Quét)"""
        global _is_scanning_all, _cancel_scan_flag, _scan_progress, _scan_cancel_event
        with _scan_state_lock:
            if _is_scanning_all:
                return {"success": False, "message": "Tiến trình quét toàn bộ profile đang chạy..."}
            _is_scanning_all = True
            _cancel_scan_flag = False
            run_cancel = threading.Event()
            _scan_cancel_event = run_cancel
            _active_browser_scan_ids.clear()
            _scan_progress = {
                "is_scanning": True,
                "cancelling": False,
                "cancelled": False,
                "current": 0,
                "current_index": 0,
                "total": 0,
                "current_profile_name": "",
                "percent": 0,
                "success_count": 0,
                "status_message": "Đang đồng bộ danh sách profile từ GPMLogin...",
                "message": "Đang đồng bộ danh sách profile từ GPMLogin...",
            }

        # Đọc cấu hình max_workers nếu không truyền vào
        if max_workers is None:
            conn_w = None
            try:
                conn_w = get_connection()
                cur_w = conn_w.cursor()
                cur_w.execute("SELECT value FROM settings WHERE key = 'profile_sync_concurrent_workers'")
                row_w = cur_w.fetchone()
                max_workers = int(row_w["value"]) if row_w and row_w["value"] else 3
            except Exception:
                max_workers = 3
            finally:
                if conn_w is not None:
                    conn_w.close()
        max_workers = max(1, min(10, max_workers))

        # Tự động đồng bộ với GPMLogin trước khi quét để thêm profile mới, cập nhật group và xóa profile đã bị xóa trên GPM
        try:
            if not run_cancel.is_set():
                active_gpm_list = gpm_client.get_profiles()
                group_map = {}
                try:
                    if not run_cancel.is_set():
                        group_map = gpm_client.list_groups()
                except Exception:
                    pass

                if active_gpm_list and not run_cancel.is_set():
                    conn_sync = get_connection()
                    try:
                        cursor_sync = conn_sync.cursor()
                        active_ids = set()
                        for p in active_gpm_list:
                            active_ids.add(p["id"])
                            g_id = str(p.get("group_id") or p.get("groupId") or "").strip()
                            g_name = str(p.get("group_name") or p.get("groupName") or p.get("group") or "").strip()
                            if not g_name and g_id in group_map:
                                g_name = group_map[g_id]
                            cursor_sync.execute('''
                                INSERT INTO gpm_profiles (gpm_id, name, raw_proxy, group_id, group_name)
                                VALUES (?, ?, ?, ?, ?)
                                ON CONFLICT(gpm_id) DO UPDATE SET
                                    name = excluded.name,
                                    raw_proxy = excluded.raw_proxy,
                                    group_id = COALESCE(NULLIF(excluded.group_id, ''), gpm_profiles.group_id, ''),
                                    group_name = COALESCE(NULLIF(excluded.group_name, ''), gpm_profiles.group_name, '')
                            ''', (p["id"], p["name"], p["raw_proxy"], g_id, g_name))

                        # Xóa các profile trong DB mà không còn tồn tại trên GPMLogin
                        cursor_sync.execute("SELECT gpm_id, name FROM gpm_profiles")
                        for db_p in cursor_sync.fetchall():
                            if db_p["gpm_id"] not in active_ids:
                                cursor_sync.execute("DELETE FROM gpm_profiles WHERE gpm_id = ?", (db_p["gpm_id"],))
                                log_event("INFO", f"[AUTO-SYNC] Đã xóa profile '{db_p['name']}' ({db_p['gpm_id']}) do không còn trên GPMLogin.")

                        conn_sync.commit()
                    finally:
                        conn_sync.close()
        except Exception as sync_err:
            log_event("WARNING", f"[TIKTOK TRACKER] Bỏ qua tự động đồng bộ trước khi quét: {sync_err}")

        try:
            if run_cancel.is_set():
                cancel_msg = "🛑 Đã dừng quét trước khi khởi chạy."
                _scan_progress = {
                    "is_scanning": False,
                    "cancelling": False,
                    "cancelled": True,
                    "current": 0,
                    "current_index": 0,
                    "total": 0,
                    "current_profile_name": "",
                    "percent": 0,
                    "success_count": 0,
                    "status_message": cancel_msg,
                    "message": cancel_msg,
                }
                return {"success": True, "total": 0, "scanned_count": 0, "success_count": 0, "cancelled": True, "results": [], "message": cancel_msg}

            conn = get_connection()
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT id, gpm_id, name, tiktok_username, followers_count FROM gpm_profiles ORDER BY id ASC")
                profiles = [dict(r) for r in cursor.fetchall()]
            finally:
                conn.close()

            if not profiles:
                _scan_progress = {
                    "is_scanning": False,
                    "cancelling": False,
                    "cancelled": False,
                    "current": 0,
                    "current_index": 0,
                    "total": 0,
                    "percent": 0,
                    "status_message": "Không có profile nào",
                    "message": "Không có profile nào"
                }
                return {"success": True, "scanned": 0, "message": "Không có profile nào trong DB"}

            results = []
            success_count = 0
            completed_count = 0
            total_cnt = len(profiles)
            progress_lock = threading.Lock()

            # Khởi tạo trạng thái ban đầu để frontend hiển thị ngay
            first_name = profiles[0].get("name") or profiles[0].get("gpm_id")
            if not run_cancel.is_set():
                _scan_progress = {
                    "is_scanning": True,
                    "cancelling": False,
                    "cancelled": False,
                    "current": 0,
                    "current_index": 0,
                    "total": total_cnt,
                    "current_profile_name": first_name,
                    "current_gpm_id": profiles[0].get("gpm_id"),
                    "percent": 0,
                    "success_count": 0,
                    "status_message": f"Bắt đầu đồng bộ [0/{total_cnt}] ({max_workers} luồng)...",
                    "message": f"Bắt đầu đồng bộ [0/{total_cnt}] ({max_workers} luồng)..."
                }

            # Nếu max_workers == 1 hoặc chỉ có 1 profile: Chạy tuần tự truyền thống
            if max_workers <= 1 or total_cnt == 1:
                for i, p in enumerate(profiles):
                    if run_cancel.is_set():
                        log_event("WARNING", "🛑 [TIKTOK TRACKER] Đã dừng quét tuần tự theo yêu cầu của người dùng.")
                        break

                    gpm_id = p["gpm_id"]
                    p_name = p.get("name") or gpm_id

                    if is_profile_busy(gpm_id):
                        log_event("INFO", f"Bỏ qua profile {p_name} do đang bận upload bài...")
                        results.append({"gpm_id": gpm_id, "name": p_name, "status": "skipped_busy"})
                        completed_count += 1
                        continue

                    res = self.scan_single_gpm_profile(gpm_id, auto_close=True, cancel_event=run_cancel)
                    if res.get("cancelled"):
                        break

                    completed_count += 1
                    if res.get("success"):
                        success_count += 1
                    results.append({"gpm_id": gpm_id, "name": p_name, **res})

                    if run_cancel.is_set():
                        _scan_progress["current"] = completed_count
                        _scan_progress["current_index"] = completed_count
                        _scan_progress["percent"] = int((completed_count / total_cnt) * 100)
                        _scan_progress["success_count"] = success_count
                        break

                    current_pct = int((completed_count / total_cnt) * 100)
                    _scan_progress = {
                        "is_scanning": True,
                        "cancelling": False,
                        "cancelled": False,
                        "current": completed_count,
                        "current_index": completed_count,
                        "total": total_cnt,
                        "current_profile_name": p_name,
                        "current_gpm_id": gpm_id,
                        "percent": current_pct,
                        "success_count": success_count,
                        "status_message": f"Đang quét [{completed_count}/{total_cnt}]: {p_name}",
                        "message": f"Đang quét [{completed_count}/{total_cnt}]: {p_name}"
                    }

                    if i < total_cnt - 1 and delay_seconds > 0:
                        if run_cancel.wait(delay_seconds):
                            break
            else:
                # Chạy đa luồng song song (Profile Sync Pool cho dàn hàng trăm - hàng ngàn nick)
                log_event("INFO", f"🚀 [TIKTOK TRACKER] Bắt đầu đồng bộ song song {total_cnt} profiles với {max_workers} luồng...")

                def _scan_profile_worker(p_item):
                    nonlocal completed_count, success_count
                    if run_cancel.is_set():
                        return None

                    g_id = p_item["gpm_id"]
                    pr_name = p_item.get("name") or g_id

                    if is_profile_busy(g_id):
                        with progress_lock:
                            if not run_cancel.is_set():
                                completed_count += 1
                                results.append({"gpm_id": g_id, "name": pr_name, "status": "skipped_busy"})
                        return None

                    res = self.scan_single_gpm_profile(g_id, auto_close=True, cancel_event=run_cancel)
                    if res.get("cancelled"):
                        return None

                    with progress_lock:
                        completed_count += 1
                        if res.get("success"):
                            success_count += 1
                        current_pct = int((completed_count / total_cnt) * 100)
                        _scan_progress["current"] = completed_count
                        _scan_progress["current_index"] = completed_count
                        _scan_progress["percent"] = current_pct
                        _scan_progress["success_count"] = success_count
                        results.append({"gpm_id": g_id, "name": pr_name, **res})
                        if not run_cancel.is_set():
                            _scan_progress["current_profile_name"] = pr_name
                            _scan_progress["current_gpm_id"] = g_id
                            _scan_progress["status_message"] = f"Đang đồng bộ [{completed_count}/{total_cnt}]: {pr_name} ({success_count} thành công)"
                            _scan_progress["message"] = _scan_progress["status_message"]

                    if run_cancel.is_set():
                        return None

                    if delay_seconds > 0 and not run_cancel.is_set():
                        run_cancel.wait(delay_seconds)
                    return res

                executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ProfileSyncPool")
                try:
                    futures = [executor.submit(_scan_profile_worker, p) for p in profiles]
                    pending = set(futures)
                    while pending:
                        if run_cancel.is_set():
                            for f in list(pending):
                                f.cancel()
                            # Cho phép worker đang dở có tối đa 3s để đóng trình duyệt sạch sẽ, không chặn vô thời hạn
                            concurrent.futures.wait(pending, timeout=3.0)
                            break
                        _, pending = concurrent.futures.wait(pending, timeout=0.4)
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)

            if run_cancel.is_set():
                cancel_pct = int((completed_count / total_cnt) * 100) if total_cnt > 0 else 0
                cancel_msg = f"🛑 Đã dừng quét [{completed_count}/{total_cnt}]: {success_count} thành công"
                log_event("WARNING", f"🛑 [TIKTOK TRACKER] {cancel_msg}")
                _scan_progress = {
                    "is_scanning": False,
                    "cancelling": False,
                    "cancelled": True,
                    "current": completed_count,
                    "current_index": completed_count,
                    "total": total_cnt,
                    "current_profile_name": "",
                    "percent": cancel_pct,
                    "success_count": success_count,
                    "status_message": cancel_msg,
                    "message": cancel_msg,
                }
                return {
                    "success": True,
                    "total": total_cnt,
                    "scanned_count": len(results),
                    "success_count": success_count,
                    "cancelled": True,
                    "results": results,
                    "message": cancel_msg,
                }

            # Tự động lập lịch quét bù cho các profile bị tạm bỏ qua do bận đăng video
            busy_items = [p for p in profiles if any(r.get("gpm_id") == p.get("gpm_id") and r.get("status") == "skipped_busy" for r in results)]
            if busy_items and not run_cancel.is_set():
                log_event("INFO", f"⏳ Phát hiện {len(busy_items)} profile đang bận đăng bài. Hệ thống sẽ tự động quét bù ngay sau khi đăng bài hoàn tất...")
                def _retry_busy_profiles():
                    time.sleep(30)
                    for bp in busy_items:
                        if run_cancel.is_set():
                            return
                        g_id = bp.get("gpm_id")
                        if not g_id:
                            continue
                        for _ in range(12):  # Chờ tối đa 6 phút cho tiến trình đăng xong
                            if run_cancel.is_set():
                                return
                            if not is_profile_busy(g_id):
                                log_event("INFO", f"🔄 Profile {bp.get('name') or g_id} đã rảnh sau khi đăng bài. Bắt đầu quét bù chỉ số...")
                                try:
                                    self.scan_single_gpm_profile(g_id, auto_close=True, cancel_event=run_cancel)
                                except Exception as err:
                                    logger.warning(f"Lỗi khi quét bù profile {g_id}: {err}")
                                break
                            time.sleep(30)
                threading.Thread(target=_retry_busy_profiles, daemon=True).start()

            # Tự động tính toán lại Flop Status cho toàn bộ profile sau khi hoàn tất quét
            try:
                from backend.modules.channel_evaluator import recalculate_all_profiles_flop
                log_event("INFO", "⚡ [TIKTOK TRACKER] Hoàn tất quét. Đang tự động tính toán lại Flop Status cho toàn dàn...")
                all_flops = recalculate_all_profiles_flop()
                log_event("INFO", f"✅ [TIKTOK TRACKER] Đã cập nhật xong Flop Status cho {len(all_flops)} profiles.")
            except Exception as flop_err:
                log_event("WARNING", f"Lỗi tính Flop Status toàn dàn sau khi quét: {flop_err}")

            summary_msg = f"Hoàn tất quét {len(results)}/{total_cnt} profiles: {success_count} thành công"
            log_event("INFO", f"🏁 [TIKTOK TRACKER] {summary_msg}")
            _scan_progress = {
                "is_scanning": False,
                "cancelling": False,
                "cancelled": False,
                "current": len(results),
                "current_index": len(results),
                "total": total_cnt,
                "current_profile_name": "",
                "percent": 100,
                "success_count": success_count,
                "status_message": summary_msg,
                "message": summary_msg
            }
            return {
                "success": True,
                "total": total_cnt,
                "scanned_count": len(results),
                "success_count": success_count,
                "cancelled": False,
                "results": results,
                "message": summary_msg
            }
        finally:
            with _scan_state_lock:
                if _scan_cancel_event is run_cancel:
                    _is_scanning_all = False
                    _cancel_scan_flag = False
                    _scan_progress["is_scanning"] = False
                    _scan_progress["cancelling"] = False

tiktok_tracker = TikTokTracker()

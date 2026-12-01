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
_is_scanning_all = False
_cancel_scan_flag = False
_scan_progress = {
    "is_scanning": False,
    "current": 0,
    "current_index": 0,
    "total": 0,
    "current_profile_name": "",
    "percent": 0,
    "success_count": 0,
    "status_message": "",
    "message": ""
}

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

                    // 4.2. Truy vấn trực tiếp trang cá nhân chính chủ /@authUsername để lấy số follower chuẩn xác
                    if (followersRaw === null || followersRaw === undefined || followersRaw === 0 || followersRaw === '0') {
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
                                        if (userInfo.stats?.followerCount !== undefined) {
                                            followersRaw = userInfo.stats.followerCount;
                                        }
                                    }
                                }
                                if (followersRaw === null || followersRaw === undefined) {
                                    const fm = htmlText.match(/"followerCount":\s*(\d+)/i) || htmlText.match(/"fanCount":\s*(\d+)/i);
                                    if (fm) followersRaw = parseInt(fm[1], 10);
                                }
                            }
                        } catch(e) {}
                    }

                    // 5. KIỂM TRA CHƯƠNG TRÌNH CREATOR REWARDS (TIKTOK BETA)
                    let creatorProgram = "unknown";
                    try {
                        const parsedF = parseInt(String(followersRaw || "0").replace(/[^0-9]/g, ""), 10) || 0;
                        if (parsedF < 10000) {
                            creatorProgram = "ineligible";
                        } else {
                            // Tham chiếu Untitled-2: Gọi /tiktok/v1/creator/m10n_center/reward_analytics để kiểm tra program 9
                            try {
                                const mRes = await fetch("/tiktok/v1/creator/m10n_center/reward_analytics", {
                                    credentials: "include",
                                    signal: AbortSignal.timeout(4000)
                                });
                                if (mRes.ok) {
                                    const mData = await mRes.json();
                                    const inc = mData?.data?.m10n_program_user_income || mData?.m10n_program_user_income || [];
                                    const hasCrp = inc.some(p => p.m10n_program === 9 || /creator\s*reward/i.test(p.m10n_program_name || ""));
                                    creatorProgram = hasCrp ? "active" : (inc.length > 0 ? "banned" : "not_enrolled");
                                } else {
                                    creatorProgram = "active"; // Tài khoản >= 10k mặc định chuẩn Beta
                                }
                            } catch(e) {
                                creatorProgram = "active";
                            }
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
                                count: 30,
                                size: 30,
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
            creator_program = raw.get("creatorProgram") or ("active" if followers >= 10000 else "ineligible")

            # Chuẩn hóa danh sách video cào được từ Browser
            from backend.modules.gpm_profile_reader import parse_video_item_to_dict
            raw_vids = raw.get("videosRaw") or []
            browser_videos = []
            seen_ids = set()
            for it in raw_vids:
                pv = parse_video_item_to_dict(it)
                if pv and pv["video_id_str"] not in seen_ids:
                    seen_ids.add(pv["video_id_str"])
                    browser_videos.append(pv)

            return {
                "is_logged_in": is_logged_in,
                "username": username if is_logged_in else None,
                "nickname": raw.get("nickname") if is_logged_in else None,
                "user_id": raw.get("userId") if is_logged_in else None,
                "tiktok_uid": raw.get("userId") if is_logged_in else None,
                "sec_uid": raw.get("secUid") if is_logged_in else None,
                "followers": followers if is_logged_in else 0,
                "creator_program": creator_program if is_logged_in else "unknown",
                "videos": browser_videos,
                "found": bool(is_logged_in and username)
            }
        except Exception as e:
            log_event("WARNING", f"Lỗi trích xuất thông số TikTok từ trang: {e}")
            return {"is_logged_in": False, "username": None, "nickname": None, "user_id": None, "tiktok_uid": None, "sec_uid": None, "followers": 0, "found": False}

    def scan_single_gpm_profile(self, gpm_id: str, auto_close: bool = True, force_browser: bool = False) -> Dict[str, Any]:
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
        """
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
                    v_7d = session_result.get("views_7d", 0)
                    cp_status = session_result.get("creator_program")
                    if not cp_status:
                        cp_status = "active" if f_count >= 10000 else "ineligible"
                    update_res = metrics_tracker.update_profile_stats(
                        gpm_id=gpm_id,
                        followers=f_count,
                        total_views=v_7d,
                        username=u_name,
                        nickname=n_name,
                        tiktok_uid=t_uid,
                        sec_uid=s_uid,
                        platform="tiktok",
                        creator_program=cp_status
                    )

                    # Tự động lưu video và tính lại Flop Status (ZeroRAM Path)
                    z_videos = session_result.get("videos") or []
                    try:
                        from backend.modules.channel_evaluator import upsert_profile_videos, recalculate_profile_flop
                        conn_z = get_connection()
                        cur_z = conn_z.cursor()
                        cur_z.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
                        row_z = cur_z.fetchone()
                        conn_z.close()
                        if row_z:
                            if z_videos:
                                upsert_profile_videos(row_z["id"], z_videos)
                            recalculate_profile_flop(row_z["id"])
                    except Exception as ze:
                        log_event("WARNING", f"Lỗi lưu video & tính Flop (ZeroRAM) cho {gpm_id}: {ze}")

                    log_event("INFO", f"✅ [ZeroRAM] {gpm_id}: @{u_name} ({n_name}, uid={t_uid}) - {f_count:,} followers ({v_7d:,} views 7d, KHÔNG MỞ BROWSER)")
                    return {
                        "success": True,
                        "is_logged_in": True,
                        "gpm_id": gpm_id,
                        "username": u_name,
                        "nickname": n_name,
                        "tiktok_uid": t_uid,
                        "sec_uid": s_uid,
                        "followers": f_count,
                        "views_7d": v_7d,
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
            log_event("INFO", f"[Browser] Mở GPM profile {gpm_id} để quét follower (Browser Path)...")
            gpm_client.ensure_gpm_running()
            remote_address = gpm_client.start_profile(gpm_id, low_ram_mode=True)
            if not remote_address:
                log_event("ERROR", f"Không thể khởi động GPM profile {gpm_id} để quét follower.")
                return {"success": False, "message": "Không thể kết nối cổng debug GPMLogin"}

            try:
                from playwright.sync_api import sync_playwright
            except ImportError:
                if auto_close:
                    gpm_client.stop_profile(gpm_id)
                return {"success": False, "message": "Playwright chưa được cài đặt"}

            result = {"username": None, "followers": 0, "found": False}
            try:
                from backend.modules.browser_adapters import connect_over_cdp_resilient
                def _restart_tracker():
                    gpm_client.stop_profile(gpm_id)
                    time.sleep(2.0)
                    return gpm_client.start_profile(gpm_id, low_ram_mode=True)

                with sync_playwright() as p:
                    browser = connect_over_cdp_resilient(
                        p,
                        remote_address,
                        profile_id=gpm_id,
                        restart_fn=_restart_tracker,
                        timeout_ms=25000,
                        max_attempts=3,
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

                    if "tiktokstudio" not in page.url.lower():
                        page.goto("https://www.tiktok.com/tiktokstudio", timeout=30000, wait_until="domcontentloaded")
                    time.sleep(2.0)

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
                            "followers": followers,
                            "found": bool(is_logged_in and username)
                        }
                    browser.close()
            finally:
                if auto_close:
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
                update_res = metrics_tracker.update_profile_stats(
                    gpm_id=gpm_id,
                    followers=f_count,
                    total_views=0,
                    username=u_name,
                    nickname=n_name,
                    tiktok_uid=t_uid,
                    sec_uid=s_uid,
                    platform="tiktok",
                    creator_program=cp_status
                )
                account_health.update_health_status(gpm_id, "active", "")
                
                # Tự động lưu video và tính lại Flop Status (Browser Path)
                b_videos = result.get("videos") or []
                try:
                    from backend.modules.channel_evaluator import upsert_profile_videos, recalculate_profile_flop
                    conn_b = get_connection()
                    cur_b = conn_b.cursor()
                    cur_b.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (gpm_id,))
                    row_b = cur_b.fetchone()
                    conn_b.close()
                    if row_b:
                        if b_videos:
                            upsert_profile_videos(row_b["id"], b_videos)
                        recalculate_profile_flop(row_b["id"])
                except Exception as be:
                    log_event("WARNING", f"Lỗi lưu video & tính Flop (Browser) cho {gpm_id}: {be}")

                log_event("INFO", f"✅ [Browser] Đã quét GPM profile {gpm_id}: @{u_name} ({n_name}, uid={t_uid}) - {f_count:,} followers (Đủ 10K: {update_res.get('eligible_10k')})")
                return {
                    "success": True,
                    "is_logged_in": True,
                    "gpm_id": gpm_id,
                    "username": u_name,
                    "nickname": n_name,
                    "tiktok_uid": t_uid,
                    "sec_uid": s_uid,
                    "followers": f_count,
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
        if not _is_scanning_all:
            return {"success": True, "message": "Hiện không có tiến trình quét nào đang chạy."}
        _cancel_scan_flag = True
        _scan_progress["message"] = "Đang dừng tiến trình quét..."
        log_event("WARNING", "🛑 [TIKTOK TRACKER] Nhận được tín hiệu DỪNG QUÉT từ người dùng.")
        return {"success": True, "message": "Đang dừng tiến trình quét..."}

    def get_scan_progress(self) -> Dict[str, Any]:
        """Lấy thông tin tiến độ quét trực tiếp thời gian thực"""
        global _scan_progress
        return dict(_scan_progress)

    def scan_all_profiles(self, delay_seconds: float = 1.0, max_workers: Optional[int] = None) -> Dict[str, Any]:
        """Quét toàn bộ danh sách profile GPM (hỗ trợ đa luồng Invisible Browser Pool 3-5 workers và Dừng Quét)"""
        global _is_scanning_all, _cancel_scan_flag, _scan_progress
        if _is_scanning_all:
            return {"success": False, "message": "Tiến trình quét toàn bộ profile đang chạy..."}

        _is_scanning_all = True
        _cancel_scan_flag = False

        # Đọc cấu hình max_workers nếu không truyền vào
        if max_workers is None:
            try:
                conn_w = get_connection()
                cur_w = conn_w.cursor()
                cur_w.execute("SELECT value FROM settings WHERE key = 'profile_sync_concurrent_workers'")
                row_w = cur_w.fetchone()
                conn_w.close()
                max_workers = int(row_w["value"]) if row_w and row_w["value"] else 3
            except Exception:
                max_workers = 3
        max_workers = max(1, min(10, max_workers))

        # Tự động đồng bộ với GPMLogin trước khi quét để thêm profile mới, cập nhật group và xóa profile đã bị xóa trên GPM
        try:
            active_gpm_list = gpm_client.get_profiles()
            group_map = {}
            try:
                group_map = gpm_client.list_groups()
            except Exception:
                pass

            if active_gpm_list:
                conn_sync = get_connection()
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
                conn_sync.close()
        except Exception as sync_err:
            log_event("WARNING", f"[TIKTOK TRACKER] Bỏ qua tự động đồng bộ trước khi quét: {sync_err}")

        try:
            conn = get_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT id, gpm_id, name, tiktok_username, followers_count FROM gpm_profiles ORDER BY id ASC")
            profiles = [dict(r) for r in cursor.fetchall()]
            conn.close()

            if not profiles:
                _scan_progress = {
                    "is_scanning": False, 
                    "current": 0,
                    "current_index": 0, 
                    "total": 0, 
                    "percent": 0, 
                    "status_message": "Không có profile nào",
                    "message": "Không có profile nào"
                }
                _is_scanning_all = False
                return {"success": True, "scanned": 0, "message": "Không có profile nào trong DB"}

            results = []
            success_count = 0
            completed_count = 0
            total_cnt = len(profiles)
            progress_lock = threading.Lock()

            # Khởi tạo trạng thái ban đầu để frontend hiển thị ngay
            first_name = profiles[0].get("name") or profiles[0].get("gpm_id")
            _scan_progress = {
                "is_scanning": True,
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
                    if _cancel_scan_flag:
                        log_event("WARNING", "🛑 [TIKTOK TRACKER] Đã dừng quét tuần tự theo yêu cầu của người dùng.")
                        _scan_progress["status_message"] = "Đã dừng quét"
                        _scan_progress["message"] = "Đã dừng quét"
                        break

                    gpm_id = p["gpm_id"]
                    p_name = p.get("name") or gpm_id

                    if is_profile_busy(gpm_id):
                        log_event("INFO", f"Bỏ qua profile {p_name} do đang bận upload bài...")
                        results.append({"gpm_id": gpm_id, "name": p_name, "status": "skipped_busy"})
                        completed_count += 1
                        continue

                    res = self.scan_single_gpm_profile(gpm_id, auto_close=True)
                    completed_count += 1
                    if res.get("success"):
                        success_count += 1

                    current_pct = int((completed_count / total_cnt) * 100)
                    _scan_progress = {
                        "is_scanning": True,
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
                    results.append({"gpm_id": gpm_id, "name": p_name, **res})

                    if i < total_cnt - 1 and not _cancel_scan_flag:
                        time.sleep(delay_seconds)
            else:
                # Chạy đa luồng song song (Profile Sync Pool cho dàn hàng trăm - hàng ngàn nick)
                log_event("INFO", f"🚀 [TIKTOK TRACKER] Bắt đầu đồng bộ song song {total_cnt} profiles với {max_workers} luồng...")

                def _scan_profile_worker(p_item):
                    nonlocal completed_count, success_count
                    if _cancel_scan_flag:
                        return None

                    g_id = p_item["gpm_id"]
                    pr_name = p_item.get("name") or g_id

                    if is_profile_busy(g_id):
                        with progress_lock:
                            completed_count += 1
                            results.append({"gpm_id": g_id, "name": pr_name, "status": "skipped_busy"})
                        return None

                    res = self.scan_single_gpm_profile(g_id, auto_close=True)

                    with progress_lock:
                        completed_count += 1
                        if res.get("success"):
                            success_count += 1
                        current_pct = int((completed_count / total_cnt) * 100)
                        _scan_progress["current"] = completed_count
                        _scan_progress["current_index"] = completed_count
                        _scan_progress["percent"] = current_pct
                        _scan_progress["success_count"] = success_count
                        _scan_progress["current_profile_name"] = pr_name
                        _scan_progress["current_gpm_id"] = g_id
                        _scan_progress["status_message"] = f"Đang đồng bộ [{completed_count}/{total_cnt}]: {pr_name} ({success_count} thành công)"
                        _scan_progress["message"] = _scan_progress["status_message"]
                        results.append({"gpm_id": g_id, "name": pr_name, **res})

                    if delay_seconds > 0 and not _cancel_scan_flag:
                        time.sleep(delay_seconds)
                    return res

                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ProfileSyncPool") as executor:
                    futures = [executor.submit(_scan_profile_worker, p) for p in profiles]
                    concurrent.futures.wait(futures)

            # Tự động lập lịch quét bù cho các profile bị tạm bỏ qua do bận đăng video
            busy_items = [p for p in profiles if any(r.get("gpm_id") == p.get("gpm_id") and r.get("status") == "skipped_busy" for r in results)]
            if busy_items and not _cancel_scan_flag:
                log_event("INFO", f"⏳ Phát hiện {len(busy_items)} profile đang bận đăng bài. Hệ thống sẽ tự động quét bù ngay sau khi đăng bài hoàn tất...")
                def _retry_busy_profiles():
                    time.sleep(30)
                    for bp in busy_items:
                        g_id = bp.get("gpm_id")
                        if not g_id:
                            continue
                        for _ in range(12):  # Chờ tối đa 6 phút cho tiến trình đăng xong
                            if not is_profile_busy(g_id):
                                log_event("INFO", f"🔄 Profile {bp.get('name') or g_id} đã rảnh sau khi đăng bài. Bắt đầu quét bù chỉ số...")
                                try:
                                    self.scan_single_gpm_profile(g_id, auto_close=True)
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
                "cancelled": _cancel_scan_flag,
                "results": results,
                "message": summary_msg
            }
        finally:
            _is_scanning_all = False
            _cancel_scan_flag = False
            _scan_progress["is_scanning"] = False

tiktok_tracker = TikTokTracker()

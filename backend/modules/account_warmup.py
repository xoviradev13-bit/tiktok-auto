import os
import time
import random
import threading
from datetime import datetime, timedelta
from typing import Dict, Any, Optional

from backend.database import get_connection, log_event
from backend.logger import get_logger
from backend.modules.gpm_client import gpm_client

logger = get_logger("account_warmup")

class AccountWarmupManager:
    """
    Quản lý chế độ Làm Ấm Tài Khoản (Warm-up) & Tăng Tốc (Acceleration):
    - Giai đoạn 1: Ngày 1 - 3 (Warm-up)
      * Tần suất: 1 - 2 video/ngày (Khung giờ vàng: 11:30 & 19:30)
      * Tương tác lướt feed tự nhiên 10 - 15 phút trước khi đăng bài để tạo độ uy tín (trust score) cho IP proxy & Cookie
      * Giãn cách tối thiểu giữa 2 lần đăng: >= 240 phút (4 tiếng)
    - Giai đoạn 2: Ngày 4 - 14 (Tăng tốc / Acceleration)
      * Tần suất: 3 - 4 video/ngày (Khung giờ vàng: 07:00, 11:45, 17:30, 20:30)
      * Đăng theo chùm Part (Part 1, 2, 3 cách nhau 2 - 3 tiếng)
      * Lướt feed làm ấm nhẹ 2 - 4 phút trước khi đăng
    """

    def get_profile_growth_stage(self, profile_id: int) -> Dict[str, Any]:
        """
        Xác định giai đoạn tăng trưởng của tài khoản dựa trên lịch sử hoạt động thực tế:
        - Số video đã đăng thành công (completed upload_tasks)
        - Tuổi tài khoản trong hệ thống (số ngày từ created_at hoặc lần đăng đầu)
        """
        conn = get_connection()
        try:
            cursor = conn.cursor()

            # 1. Đếm số video đã đăng thành công
            cursor.execute("""
                SELECT COUNT(*) FROM upload_tasks
                WHERE gpm_profile_id = ? AND status = 'completed'
            """, (profile_id,))
            completed_count = cursor.fetchone()[0]

            # 2. Lấy ngày tạo profile và lần upload đầu tiên
            cursor.execute("SELECT gpm_id, name, created_at FROM gpm_profiles WHERE id = ?", (profile_id,))
            p_row = cursor.fetchone()
            
            cursor.execute("""
                SELECT MIN(uploaded_at) FROM upload_tasks
                WHERE gpm_profile_id = ? AND status = 'completed' AND uploaded_at IS NOT NULL
            """, (profile_id,))
            first_up_row = cursor.fetchone()
        finally:
            conn.close()

        first_post_time = first_up_row[0] if first_up_row and first_up_row[0] else None
        now = datetime.now()

        # Tính số ngày hoạt động
        if first_post_time:
            try:
                first_dt = datetime.strptime(first_post_time, "%Y-%m-%d %H:%M:%S")
                active_days = max(1, (now - first_dt).days + 1)
            except Exception:
                active_days = 1
        elif p_row and p_row["created_at"]:
            try:
                c_dt = datetime.strptime(p_row["created_at"][:19], "%Y-%m-%d %H:%M:%S")
                active_days = max(1, (now - c_dt).days + 1)
            except Exception:
                active_days = 1
        else:
            active_days = 1

        # Tiêu chuẩn phân định:
        # Nếu <= 4 video đã đăng HOẶC tuổi <= 3 ngày -> Giai đoạn WARM-UP (Ngày 1 - 3)
        # Nếu > 4 video và tuổi từ 4 - 14 ngày -> Giai đoạn ACCELERATION (Ngày 4 - 14)
        # Nếu > 14 ngày và đã đăng nhiều video -> Giai đoạn MATURE (Ổn định)
        if completed_count <= 4 or active_days <= 3:
            stage = "warmup"
            stage_name = "Ngày 1 - 3 (Warm-up làm ấm)"
            daily_limit = 2
            golden_schedule = "11:30, 19:30"
            warmup_minutes = 6.0   # Lướt feed 6 phút
            min_interval_mins = 240  # 4 tiếng
        elif active_days <= 14 or completed_count <= 40:
            stage = "acceleration"
            stage_name = "Ngày 4 - 14 (Tăng tốc)"
            daily_limit = 4
            golden_schedule = "07:00, 11:45, 17:30, 20:30"
            warmup_minutes = 3.0   # Lướt feed nhẹ 3 phút
            min_interval_mins = 120  # 2 - 3 tiếng giữa các Part
        else:
            stage = "mature"
            stage_name = "Tài khoản ổn định (>14 ngày)"
            daily_limit = 4
            golden_schedule = "07:00, 11:45, 17:30, 20:30"
            warmup_minutes = 2.0
            min_interval_mins = 90

        return {
            "profile_id": profile_id,
            "gpm_id": p_row["gpm_id"] if p_row else "",
            "profile_name": p_row["name"] if p_row else "",
            "completed_videos": completed_count,
            "active_days": active_days,
            "stage": stage,
            "stage_name": stage_name,
            "daily_limit": daily_limit,
            "golden_schedule": golden_schedule,
            "warmup_minutes": warmup_minutes,
            "min_interval_minutes": min_interval_mins
        }

    def run_feed_warmup(
        self,
        page,
        duration_minutes: float = 12.0,
        gpm_profile_id: str = "",
        stop_signal: Optional[threading.Event] = None
    ) -> Dict[str, Any]:
        """
        Thực hiện chu trình lướt Feed For You tự nhiên của TikTok:
        - Mở https://www.tiktok.com/foryou
        - Đóng các popup / modal nếu có
        - Xem từng video với thời lượng ngẫu nhiên (8s - 30s)
        - Cuộn mượt mô phỏng hành vi lăn chuột / phím mũi tên
        - Thỉnh thoảng thả tim (Like 15-20%) để kích hoạt cookie tracking
        - Dừng khi đạt thời lượng duration_minutes hoặc nhận stop_signal
        """
        start_time = time.time()
        max_duration_seconds = max(30.0, duration_minutes * 60.0)
        end_time = start_time + max_duration_seconds

        log_event(
            "INFO", 
            f"🔥 [WARM-UP FEED] Bắt đầu lướt feed TikTok làm ấm cho profile '{gpm_profile_id}' "
            f"trong {duration_minutes:.1f} phút (Mục tiêu: Tạo IP Trust & Nạp Cookie hành vi)..."
        )

        # 1. Điều hướng đến trang For You và chờ UI video/action bar hydrate hoàn tất
        feed_ready = False
        try:
            current_url = page.url.lower()
            if "tiktok.com/foryou" not in current_url:
                for _goto_try in range(2):
                    if stop_signal and stop_signal.is_set():
                        break
                    try:
                        page.goto("https://www.tiktok.com/foryou", wait_until="domcontentloaded", timeout=60000)
                        break
                    except Exception as goto_err:
                        if _goto_try == 0 and not (stop_signal and stop_signal.is_set()):
                            logger.warning(f"Lần thử 1 mở TikTok For You bị lỗi/timeout ({goto_err}) -> Thử lại lần 2...")
                            time.sleep(1.5)
                        else:
                            raise
            for _ in range(25):
                if stop_signal and stop_signal.is_set():
                    break
                if "/login" in (page.url or "").lower():
                    break
                try:
                    hydrated = page.evaluate("""
                        () => !!document.querySelector('[data-e2e="comment-icon"], [data-e2e="like-icon"], [data-e2e="feed-navigation-next"], video')
                    """)
                    if hydrated:
                        feed_ready = True
                        break
                except Exception:
                    pass
                time.sleep(0.8)
            if feed_ready:
                time.sleep(1.0)
        except Exception as e:
            logger.warning(f"Lỗi khi mở trang TikTok For You: {e}")

        captcha_failed = False
        try:
            from backend.modules.tiktok_captcha import try_solve_tiktok_captcha, CAPTCHA_FAIL_MESSAGE
            if not try_solve_tiktok_captcha(page):
                captcha_failed = True
        except Exception as e_cap:
            logger.warning(f"Bỏ qua giải captcha lúc vào feed: {e_cap}")

        if captcha_failed:
            log_event("WARNING", f"[WARM-UP FEED] Captcha chưa giải được trên profile '{gpm_profile_id}'. Dừng làm ấm và không chuyển sang đăng.")
            return {
                "success": False,
                "captcha_failed": True,
                "message": CAPTCHA_FAIL_MESSAGE,
                "videos_watched": 0,
                "likes_given": 0,
                "comments_peeked": 0,
                "duration_minutes": round((time.time() - start_time) / 60.0, 2),
            }

        if not feed_ready:
            try:
                feed_ready = bool(page.evaluate("""
                    () => !!document.querySelector('[data-e2e="comment-icon"], [data-e2e="like-icon"], [data-e2e="feed-navigation-next"], video')
                """))
            except Exception:
                pass

        if not feed_ready:
            log_event("WARNING", f"[WARM-UP FEED] Trang For You chưa sẵn sàng cho profile '{gpm_profile_id}' — bỏ qua warm-up để tiếp tục bước tiếp theo.")
            return {
                "success": False,
                "videos_watched": 0,
                "likes_given": 0,
                "comments_peeked": 0,
                "duration_minutes": round((time.time() - start_time) / 60.0, 2),
            }

        # Bắt đầu tính thời lượng lướt thực tế sau khi trang For You đã tải và sẵn sàng
        start_time = time.time()
        end_time = start_time + max_duration_seconds

        # 2. Đóng các popup che màn hình (Login prompt, Cookies banner)
        self._dismiss_initial_overlays(page)

        videos_watched = 0
        likes_given = 0
        comments_peeked = 0
        captcha_failed = False

        # Vòng lặp lướt feed cho tới khi hết thời gian
        while time.time() < end_time:
            try:
                if page.is_closed():
                    break
            except Exception:
                break
            if stop_signal and stop_signal.is_set():
                log_event("INFO", f"[WARM-UP FEED] Nhận tín hiệu dừng sớm sau {videos_watched} video.")
                break

            try:
                from backend.modules.tiktok_captcha import try_solve_tiktok_captcha
                if not try_solve_tiktok_captcha(page):
                    captcha_failed = True
                    log_event("WARNING", f"[WARM-UP FEED] Captcha chưa giải được trên profile '{gpm_profile_id}'. Dừng làm ấm và không chuyển sang đăng.")
                    break
            except Exception as e_cap:
                logger.warning(f"Lỗi kiểm tra captcha trong warm-up: {e_cap}")

            # Quyết định thời gian xem video hiện tại:
            # 50%: xem ngắn (7 - 12s)
            # 40%: xem vừa đủ (14 - 24s)
            # 10%: xem kỹ / replay (28 - 45s)
            rand_roll = random.random()
            if rand_roll < 0.50:
                watch_time = random.uniform(7.0, 12.0)
            elif rand_roll < 0.90:
                watch_time = random.uniform(14.0, 24.0)
            else:
                watch_time = random.uniform(28.0, 45.0)

            # Giới hạn không vượt quá end_time
            time_remaining = end_time - time.time()
            if watch_time > time_remaining:
                watch_time = max(3.0, time_remaining)

            # Mô phỏng xem video: Thỉnh thoảng di chuyển chuột nhẹ nhàng
            elapsed = 0.0
            step = 3.0
            while elapsed < watch_time:
                wait_dur = min(step, watch_time - elapsed)
                if stop_signal is not None:
                    if stop_signal.wait(timeout=wait_dur):
                        break
                else:
                    time.sleep(wait_dur)
                elapsed += step
                if stop_signal and stop_signal.is_set():
                    break
                # Rê chuột ngẫu nhiên nhẹ nhàng
                if random.random() < 0.35:
                    try:
                        x = random.randint(300, 750)
                        y = random.randint(200, 600)
                        page.mouse.move(x, y, steps=random.randint(5, 12))
                    except Exception:
                        pass

            videos_watched += 1
            if stop_signal and stop_signal.is_set():
                log_event("INFO", f"[WARM-UP FEED] Nhận tín hiệu dừng sớm sau {videos_watched} video.")
                break

            # Tương tác nhẹ ngẫu nhiên (tối đa vài lần mỗi phiên để giữ độ tự nhiên & tránh kích hoạt captcha)
            if likes_given < 3 and random.random() < 0.12:
                try:
                    like_btn = page.locator('[data-e2e="like-icon"] button, [data-e2e="like-icon"], button[aria-label*="Like" i], button[aria-label*="Thích" i]').first
                    if like_btn.is_visible(timeout=800):
                        if like_btn.get_attribute("aria-pressed") != "true":
                            like_btn.click()
                            likes_given += 1
                            time.sleep(random.uniform(0.8, 1.5))
                except Exception:
                    pass

            if comments_peeked < 2 and random.random() < 0.08 and not (stop_signal and stop_signal.is_set()):
                try:
                    cmt_icon = page.locator('[data-e2e="comment-icon"] button, [data-e2e="comment-icon"], button[aria-label*="comment" i], button[aria-label*="bình luận" i]').first
                    if cmt_icon.is_visible(timeout=800):
                        cmt_icon.click()
                        comments_peeked += 1
                        time.sleep(random.uniform(2.0, 3.8))
                        try:
                            cmt_box = page.evaluate("""
                                () => {
                                    const el = document.querySelector('[class*="DivCommentMain"], [data-e2e="comment-list"]')
                                        || Array.from(document.querySelectorAll('*')).find(d => {
                                            const cs = getComputedStyle(d);
                                            return d.id !== 'column-list-container'
                                                && (cs.overflowY === 'auto' || cs.overflowY === 'scroll')
                                                && d.scrollHeight > d.clientHeight + 20;
                                        });
                                    if (!el) return null;
                                    const r = el.getBoundingClientRect();
                                    return r.width > 0 && r.height > 0 ? [r.left + r.width / 2, r.top + r.height / 2] : null;
                                }
                            """)
                            if cmt_box:
                                page.mouse.move(cmt_box[0], cmt_box[1])
                                page.mouse.wheel(0, random.randint(250, 500))
                            else:
                                page.keyboard.press("PageDown")
                        except Exception:
                            pass
                        time.sleep(random.uniform(1.5, 3.0))
                        closed_cmt = False
                        for close_sel in [
                            'button[aria-label="exit" i]',
                            '[data-e2e="comment-close-icon"]',
                            '[data-e2e="browse-close"]',
                            'button[aria-label="Close" i]',
                            'button[aria-label="Đóng" i]',
                        ]:
                            try:
                                close_btn = page.locator(close_sel).first
                                if close_btn.is_visible(timeout=500):
                                    close_btn.click()
                                    closed_cmt = True
                                    break
                            except Exception:
                                pass
                        if not closed_cmt:
                            try:
                                page.keyboard.press("Escape")
                            except Exception:
                                pass
                        time.sleep(random.uniform(0.5, 1.0))
                except Exception:
                    pass

            # Kiểm tra và đóng popup nếu xuất hiện giữa chừng
            self._dismiss_initial_overlays(page)

            # 5. Chuyển sang video tiếp theo (#column-list-container / feed-navigation-next / ArrowDown)
            prev_scroll = None
            try:
                prev_scroll = page.evaluate("() => document.querySelector('#column-list-container')?.scrollTop ?? window.scrollY")
            except Exception:
                pass

            scrolled = False
            # Ưu tiên click nút feed-navigation-next hoặc di chuyển chuột vào feed để lăn chuột / ArrowDown
            if random.random() < 0.45:
                try:
                    next_btn = page.locator('[data-e2e="feed-navigation-next"], [data-e2e="arrow-right"], button[aria-label*="Next" i], button[aria-label*="tiếp" i]').first
                    if next_btn.is_visible(timeout=600):
                        next_btn.click()
                        time.sleep(random.uniform(0.6, 1.2))
                        scrolled = True
                except Exception:
                    pass

            if not scrolled:
                try:
                    feed_center = page.evaluate("""
                        () => {
                            const el = document.querySelector('#column-list-container') || document.querySelector('[data-e2e="feed-video"]');
                            if (!el) return null;
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0 ? [r.left + r.width / 2, r.top + r.height / 2] : null;
                        }
                    """)
                    if feed_center:
                        page.mouse.move(feed_center[0], feed_center[1])
                    if random.random() < 0.5:
                        page.mouse.wheel(0, random.randint(600, 850))
                    else:
                        page.keyboard.press("ArrowDown")
                    time.sleep(random.uniform(0.6, 1.2))
                except Exception:
                    pass

            # Verify feed actually advanced; if still at same scrollTop, force wheel / feed-navigation-next
            try:
                cur_scroll = page.evaluate("() => document.querySelector('#column-list-container')?.scrollTop ?? window.scrollY")
                if prev_scroll is not None and cur_scroll is not None and abs(cur_scroll - prev_scroll) < 10:
                    next_btn = page.locator('[data-e2e="feed-navigation-next"]').first
                    if next_btn.is_visible(timeout=500):
                        next_btn.click()
                    else:
                        page.mouse.wheel(0, 750)
                    time.sleep(random.uniform(0.5, 1.0))
            except Exception:
                pass

            # Đóng các popup có thể kích hoạt sau khi chuyển video
            self._dismiss_initial_overlays(page)

        total_elapsed_minutes = (time.time() - start_time) / 60.0
        if captcha_failed:
            from backend.modules.tiktok_captcha import CAPTCHA_FAIL_MESSAGE
            return {
                "success": False,
                "captcha_failed": True,
                "message": CAPTCHA_FAIL_MESSAGE,
                "videos_watched": videos_watched,
                "likes_given": likes_given,
                "comments_peeked": comments_peeked,
                "duration_minutes": round(total_elapsed_minutes, 2),
            }

        log_event(
            "SUCCESS",
            f"✅ [WARM-UP HOÀN THÀNH] Profile '{gpm_profile_id}' đã lướt xem {videos_watched} video "
            f"({likes_given} likes, {comments_peeked} lượt xem cmt) trong {total_elapsed_minutes:.1f} phút. "
            f"Cookie & IP Trust đã sẵn sàng cho luồng đăng bài!"
        )

        return {
            "success": True,
            "videos_watched": videos_watched,
            "likes_given": likes_given,
            "comments_peeked": comments_peeked,
            "duration_minutes": round(total_elapsed_minutes, 2)
        }

    def _dismiss_initial_overlays(self, page):
        """Đóng các thông báo pop-up của TikTok (Passkey, Đăng nhập, Choose how ads are shown, Cookies)"""
        # 0. Modal "Choose how ads are shown" (Personalized ads / Generic ads -> Select)
        try:
            ads_modal = page.locator('.webapp-pa-prompt, div[role="dialog"]:has-text("Choose how ads are shown")').first
            if ads_modal.is_visible(timeout=500):
                select_btn = ads_modal.locator(
                    '.webapp-pa-prompt_container__ga_button, '
                    '.webapp-pa-prompt_container__pa_button, '
                    'button:has-text("Select"), '
                    'div:text-is("Select"), '
                    'div:text-is("Chọn")'
                ).first
                if select_btn.is_visible(timeout=500):
                    log_event("INFO", "Phát hiện modal 'Choose how ads are shown' -> Đang bấm Select (Generic ads) để tiếp tục.")
                    select_btn.click(force=True)
                    time.sleep(0.6)
        except Exception:
            pass

        # 0b. Cookie consent banner (nếu có)
        try:
            cookie_btn = page.locator(
                'tiktok-cookie-banner button:has-text("Decline optional cookies"), '
                'tiktok-cookie-banner button:has-text("Accept all"), '
                'tiktok-cookie-banner button:has-text("Từ chối"), '
                'tiktok-cookie-banner button:has-text("Chấp nhận tất cả")'
            ).first
            if cookie_btn.is_visible(timeout=400):
                cookie_btn.click(force=True)
                time.sleep(0.4)
        except Exception:
            pass

        # 1. Popup "Tạo passkey để đăng nhập dễ dàng hơn" / "Create a passkey"
        try:
            passkey_btn = page.locator(
                'button:has-text("Để sau"), '
                'button:has-text("Maybe later"), '
                'button:has-text("Later"), '
                'button:has-text("Not now"), '
                'button:has-text("Không phải bây giờ")'
            ).first
            if passkey_btn.is_visible(timeout=500):
                log_event("INFO", "Phát hiện modal 'Tạo passkey' hoặc gợi ý trên TikTok -> Đang bấm 'Để sau'")
                passkey_btn.click(force=True)
                time.sleep(0.5)
        except Exception:
            pass

        # 1b. Tìm trong dialog/modal bất kỳ có passkey
        try:
            modal = page.locator('div[role="dialog"]:has-text("passkey"), div[role="dialog"]:has-text("Passkey"), div:has-text("Tạo passkey")').first
            if modal.is_visible(timeout=500):
                btn = modal.locator('button:has-text("Để sau"), button:has-text("Maybe later"), button:has-text("Later"), button:has-text("Not now")').first
                if btn.is_visible(timeout=500):
                    btn.click(force=True)
                    time.sleep(0.5)
        except Exception:
            pass

        # 2. Modal "Đăng nhập vào TikTok"
        try:
            close_login = page.locator('#login-modal-title + div, [data-e2e="modal-close-inner-button"], button[aria-label="Close"], button[aria-label="Đóng"]').first
            if close_login.is_visible(timeout=500):
                close_login.click(force=True)
                time.sleep(0.5)
        except Exception:
            pass

        # 3. Gỡ bỏ overlay tour guide / joyride
        try:
            page.evaluate("""
                () => {
                    const joyride = document.querySelector('#react-joyride-portal');
                    if (joyride) joyride.remove();
                    const overlays = document.querySelectorAll('.react-joyride__overlay');
                    overlays.forEach(el => el.remove());
                }
            """)
        except Exception:
            pass

        # 4. Chỉ nhấn Escape khi phát hiện có overlay/dialog cần đóng (tránh mất focus khỏi player feed)
        try:
            has_dialog = page.evaluate("() => !!document.querySelector('div[role=\"dialog\"], [data-e2e=\"modal-close-inner-button\"]')")
            if has_dialog:
                page.keyboard.press("Escape")
        except Exception:
            pass

account_warmup = AccountWarmupManager()


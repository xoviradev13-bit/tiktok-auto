import os
import time
import threading
from typing import Dict, Any, Optional
from backend.modules.gpm_client import gpm_client
from backend.modules.account_health import account_health
from backend.database import log_event, get_connection
from backend.logger import get_logger
from backend.config import DATA_DIR

logger = get_logger("tiktok_uploader")

SCREENSHOT_DIR = DATA_DIR / "screenshots"
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

# URL upload TikTok đã được xác nhận cho VN region (từ spike test)
# TikTok Studio dùng iframe tại: tiktokstudio/upload?from=creator_center&tab=video
TIKTOK_UPLOAD_URLS = [
    "https://www.tiktok.com/tiktokstudio/upload?from=creator_center&tab=video",
    "https://www.tiktok.com/creator-center/upload?from=upload",
    "https://www.tiktok.com/creator-center/upload",
]


def _set_input_files_via_cdp(page, file_path: str) -> bool:
    """
    Sử dụng native Chrome DevTools Protocol (CDP) DOM.setFileInputFiles để gán file trực tiếp từ ổ cứng.
    Vượt qua giới hạn 50MB payload của Playwright connect_over_cdp khi kết nối qua WebSocket!
    """
    try:
        cdp = page.context.new_cdp_session(page)
        doc = cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
        nodes = cdp.send("DOM.querySelectorAll", {
            "nodeId": doc["root"]["nodeId"],
            "selector": 'input[type="file"]'
        })
        abs_path = os.path.abspath(file_path)
        for nid in nodes.get("nodeIds", []):
            try:
                cdp.send("DOM.setFileInputFiles", {
                    "files": [abs_path],
                    "nodeId": nid
                })
                size_mb = os.path.getsize(abs_path) / (1024 * 1024)
                log_event("INFO", f"✅ Đã nạp file video thành công qua CDP DOM.setFileInputFiles ({os.path.basename(abs_path)}, {size_mb:.1f}MB, nodeId={nid})")
                cdp.detach()
                return True
            except Exception:
                continue
        cdp.detach()
    except Exception as e_cdp:
        log_event("WARNING", f"CDP DOM.setFileInputFiles: {e_cdp}")
    return False


# Từ điển 52 ngôn ngữ giao diện chính thức của TikTok Studio:
# code -> (post, post_now_anyway, discard, replace)
TIKTOK_UI_PHRASES_52: Dict[str, tuple] = {
    "en": ("Post, Publish", "Post now, Post anyway", "Discard", "Replace"),
    "vi": ("Đăng", "Đăng ngay, Đăng dù sao", "Hủy bỏ", "Thay thế"),
    "es": ("Publicar", "Publicar ahora, Publicar de todos modos", "Descartar", "Reemplazar"),
    "pt": ("Publicar", "Publicar agora, Publicar mesmo assim", "Descartar", "Substituir"),
    "fr": ("Publier", "Publier maintenant, Publier quand même", "Annuler, Abandonner", "Remplacer"),
    "de": ("Veröffentlichen", "Jetzt veröffentlichen, Trotzdem veröffentlichen", "Verwerfen", "Ersetzen"),
    "it": ("Pubblica", "Pubblica ora, Pubblica comunque", "Scarta", "Sostituisci"),
    "nl": ("Plaatsen, Publiceren", "Nu plaatsen, Toch plaatsen", "Weggooien", "Vervangen"),
    "sq": ("Publiko", "Publiko tani", "Hidh poshtë", "Zëvendëso"),
    "ar": ("نشر", "انشر الآن، انشر على أي حال", "تجاهل", "استبدال"),
    "az": ("Paylaş", "İndi paylaş, Yenə də paylaş", "Ləğv et", "Əvəz et"),
    "bn": ("পোস্ট করুন", "এখনই পোস্ট করুন", "বাতিল করুন", "প্রতিস্থাপন করুন"),
    "bg": ("Публикувай", "Публикувай сега, Публикувай въпреки това", "Отхвърли", "Замени"),
    "my": ("တင်မည်", "ယခုပင်တင်မည်", "ပယ်ဖျက်မည်", "အစားထိုးမည်"),
    "km": ("បង្ហោះ", "បង្ហោះឥឡូវនេះ", "បោះបង់", "ជំនួស"),
    "ca": ("Publica", "Publica ara", "Descarta", "Substitueix"),
    "ceb": ("I-post", "I-post karon", "Isalikway", "Ilisan"),
    "hr": ("Objavi", "Objavi sada, Ipak objavi", "Odbaci", "Zamijeni"),
    "cs": ("Publikovat", "Publikovat nyní, Přesto publikovat", "Zahodit", "Nahradit"),
    "da": ("Slå op", "Slå op nu, Slå op alligevel", "Kassér", "Erstat"),
    "et": ("Avalda", "Avalda kohe", "Loobu", "Asenda"),
    "fil": ("I-post", "I-post ngayon", "Itapon", "Palitan"),
    "fi": ("Julkaise", "Julkaise nyt, Julkaise silti", "Hylkää", "Korvaa"),
    "el": ("Δημοσίευση", "Δημοσίευση τώρα", "Απόρριψη", "Αντικατάσταση"),
    "he": ("פרסם", "פרסם עכשיו", "בטל", "החלף"),
    "hi": ("पोस्ट करें", "अभी पोस्ट करें", "खारिज करें", "बदलें"),
    "hu": ("Közzététel", "Közzététel most", "Elvetés", "Csere"),
    "is": ("Birta", "Birta núna", "Henda", "Skipta út"),
    "id": ("Posting, Terbitkan", "Posting sekarang, Tetap posting", "Buang", "Ganti"),
    "ga": ("Foilsigh", "Foilsigh anois", "Caith uait", "Ionadaigh"),
    "ja": ("投稿", "今すぐ投稿", "破棄", "置き換える"),
    "jv": ("Kirim", "Kirim saiki", "Batalake", "Ganti"),
    "kk": ("Жариялау", "Қазір жариялау", "Бас тарту", "Ауыстыру"),
    "ko": ("게시", "지금 게시", "삭제, 취소", "교체"),
    "lv": ("Publicēt", "Publicēt tūlīt", "Atmest", "Aizstāt"),
    "lt": ("Paskelbti", "Skelbti dabar", "Atmesti", "Pakeisti"),
    "ms": ("Siarkan", "Siarkan sekarang", "Buang", "Gantikan"),
    "nb": ("Publiser", "Publiser nå", "Forkast", "Erstatt"),
    "pl": ("Opublikuj", "Opublikuj teraz, Opublikuj mimo to", "Odrzuć", "Zastąp"),
    "ro": ("Publică", "Publică acum", "Renunță", "Înlocuiește"),
    "ru": ("Опубликовать", "Опубликовать сейчас, Всё равно опубликовать", "Отменить", "Заменить"),
    "zh": ("发布", "立即发布，仍然发布", "放弃", "替换"),
    "sk": ("Zverejniť", "Zverejniť teraz", "Zahodiť", "Nahradiť"),
    "sl": ("Objavi", "Objavi zdaj", "Zavrzi", "Zamenjaj"),
    "sw": ("Chapisha", "Chapisha sasa", "Tupa", "Badilisha"),
    "sv": ("Publicera", "Publicera nu", "Kassera", "Ersätt"),
    "th": ("โพสต์", "โพสต์เลย, โพสต์ตอนนี้", "ยกเลิก", "แทนที่"),
    "zh-Hant": ("發佈", "立即發佈，仍然發佈", "捨棄", "取代"),
    "tr": ("Paylaş", "Şimdi paylaş, Yine de paylaş", "Vazgeç", "Değiştir"),
    "uk": ("Опублікувати", "Опублікувати зараз", "Відхилити", "Замінити"),
    "ur": ("پوسٹ کریں", "ابھی پوسٹ کریں", "مسترد کریں", "تبدیل کریں"),
    "uz": ("Joylash", "Hozir joylash", "Bekor qilish", "Almashtirish"),
}


def _collect_phrases(col_idx: int) -> list:
    import re
    seen = {}
    for entry in TIKTOK_UI_PHRASES_52.values():
        raw = entry[col_idx]
        for part in re.split(r"[,،，]", raw):
            p = part.strip()
            if p:
                seen[p] = True
    return list(seen.keys())


def _esc_sel(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


POST_PHRASES = _collect_phrases(0)
POST_NOW_PHRASES = _collect_phrases(1)
DISCARD_PHRASES = _collect_phrases(2)
REPLACE_PHRASES = _collect_phrases(3)

POST_BTN_SELECTOR = ", ".join(
    ['button[data-e2e="post_video_button"]']
    + [f'button.Button__root--type-primary:has-text("{_esc_sel(p)}"):not([data-e2e*="nav"]):not([class*="sidebar"])' for p in POST_PHRASES]
    + [f'button:text-is("{_esc_sel(p)}"):not([data-e2e*="nav"]):not([class*="sidebar"])' for p in POST_PHRASES]
    + [
        'div[class*="btn-post"] button.Button__root--type-primary:not([data-e2e*="nav"])',
        'div[class*="footer"] button.TUXButton--primary:not([data-e2e*="nav"]):not([class*="sidebar"])',
    ]
)

POST_NOW_TEXT_SELECTOR = ", ".join(
    [f'button:has-text("{_esc_sel(p)}")' for p in POST_NOW_PHRASES]
)

DISCARD_BTN_SELECTOR = ", ".join(
    [f'button:text-is("{_esc_sel(p)}")' for p in DISCARD_PHRASES]
    + [f'button:has-text("{_esc_sel(p)}")' for p in DISCARD_PHRASES]
)

REPLACE_BTN_SELECTOR = ", ".join(
    [f'button:text-is("{_esc_sel(p)}")' for p in REPLACE_PHRASES]
    + [f'button:has-text("{_esc_sel(p)}")' for p in REPLACE_PHRASES]
)

DISCARD_WORDS = tuple(
    dict.fromkeys(
        [p.lower() for p in DISCARD_PHRASES]
        + ["discard", "hủy", "descartar", "delete", "xóa", "leave", "salir"]
    )
)


def _attach_silent_dialog_guard(context) -> None:
    """Tự động chấp nhận mọi native browser dialog (alert / confirm / beforeunload) để không làm treo hoặc hiện cửa sổ lên màn hình."""
    def _bind_page(pg):
        if getattr(pg, "_clipflow_dialog_bound", False):
            return
        setattr(pg, "_clipflow_dialog_bound", True)

        def _on_dialog(dialog):
            try:
                dialog.accept()
            except Exception:
                pass

        try:
            pg.on("dialog", _on_dialog)
        except Exception:
            pass

    try:
        for existing_pg in getattr(context, "pages", []) or []:
            _bind_page(existing_pg)
        if not getattr(context, "_clipflow_page_listener_bound", False):
            setattr(context, "_clipflow_page_listener_bound", True)
            context.on("page", _bind_page)
    except Exception:
        pass


def _clear_beforeunload_handlers(context) -> None:
    """Vô hiệu hóa window.onbeforeunload trên toàn bộ các tab đang mở trước khi đóng trình duyệt."""
    if not context:
        return
    for pg in list(getattr(context, "pages", []) or []):
        try:
            pg.evaluate("""() => {
                window.onbeforeunload = null;
                window.addEventListener('beforeunload', (e) => {
                    e.stopImmediatePropagation();
                }, true);
            }""")
        except Exception:
            pass


def _fail_if_captcha(page, gpm_profile_id: str):
    """Return an upload failure when a captcha is still on screen. None means the page is clear."""
    try:
        from backend.modules.tiktok_captcha import try_solve_tiktok_captcha, CAPTCHA_FAIL_MESSAGE
        if try_solve_tiktok_captcha(page):
            return None
        log_event("ERROR", f"[UPLOAD ABORT] {gpm_profile_id}: {CAPTCHA_FAIL_MESSAGE}")
        return {"success": False, "error_type": "ACCOUNT_CHECKPOINT", "message": CAPTCHA_FAIL_MESSAGE}
    except Exception as e_cap:
        if "closed" in str(e_cap).lower() and getattr(tiktok_uploader, "_cancel_requested", False):
            raise
        logger.warning(f"Bỏ qua kiểm tra captcha trong upload vì lỗi: {e_cap}")
        return None


def _find_post_button(page):
    """Ưu tiên tuyệt đối selector độc lập ngôn ngữ data-e2e="post_video_button", chỉ fallback sang đa ngôn ngữ nếu không có."""
    try:
        universal = page.locator('button[data-e2e="post_video_button"]').first
        if universal.count() > 0:
            return universal
    except Exception:
        pass
    return page.locator(POST_BTN_SELECTOR).first


def _find_post_now_confirm_button(page):
    """Tìm nút xác nhận 'Đăng ngay / Publicar ahora / Post now' (đa ngôn ngữ + fallback theo cấu trúc modal)."""
    try:
        btn = page.locator(POST_NOW_TEXT_SELECTOR).first
        if btn.is_visible(timeout=600):
            return btn
    except Exception:
        pass

    # Fallback độc lập ngôn ngữ: nút primary trong modal xác nhận ngay sau khi bấm Đăng (tránh nhầm modal Hủy/Xóa ở bất kỳ ngôn ngữ nào)
    try:
        modals = page.locator('div[role="dialog"], div.TUXModal')
        cnt = modals.count()
        for idx in range(cnt):
            modal = modals.nth(idx)
            if not modal.is_visible(timeout=300):
                continue
            m_text = (modal.inner_text(timeout=500) or "").lower()
            if any(dw in m_text for dw in DISCARD_WORDS):
                continue
            prim_btn = modal.locator('button.Button__root--type-primary, button.TUXButton--primary').first
            if prim_btn.count() > 0 and prim_btn.is_visible(timeout=300):
                return prim_btn
    except Exception:
        pass
    return None


def _safe_close_browser(browser, context, cdp_session, win_info, is_invisible: bool, gpm_profile_id: str) -> None:
    """Đóng trình duyệt sạch sẽ không bị kẹt dialog beforeunload và giữ nguyên trạng thái ẩn nếu đang bật Invisible Mode."""
    _clear_beforeunload_handlers(context)

    if cdp_session and win_info and "windowId" in win_info:
        try:
            if is_invisible:
                # Thu nhỏ hoàn toàn trước khi đóng, TUYỆT ĐỐI không kéo về (100, 60) giữa màn hình
                cdp_session.send("Browser.setWindowBounds", {
                    "windowId": win_info["windowId"],
                    "bounds": {"windowState": "minimized"}
                })
            else:
                cdp_session.send("Browser.setWindowBounds", {
                    "windowId": win_info["windowId"],
                    "bounds": {"left": 100, "top": 60, "width": 1280, "height": 800, "windowState": "normal"}
                })
        except Exception:
            pass

    if browser:
        try:
            log_event("INFO", f"🔒 [AUTO-CLOSE] Đang đóng trình duyệt profile {gpm_profile_id} sau khi đăng hoàn tất...")
            browser.close()
        except Exception as b_close_err:
            logger.warning(f"Lỗi khi đóng browser qua Playwright: {b_close_err}")


def dismiss_tiktok_modals(page) -> None:
    """
    Tự động phát hiện và đóng tất cả các loại popup/modal của TikTok Studio (đa ngôn ngữ):
    1. 'Bật kiểm tra nội dung tự động?' -> Bấm nút 'Bật' (Turn on / Activar / ...)
    2. 'Bổ sung tính năng chỉnh sửa mới' -> Bấm nút 'Đã hiểu' (Got it / Entendido / ...)
    3. Hộp thoại xác nhận hủy nhầm -> Bấm 'Tiếp tục chỉnh sửa' (Continue editing / Seguir editando)
    4. Các thông báo gợi ý/overlay khác -> Escape
    """
    try:
        # 1. Bật kiểm tra bản quyền & nội dung tự động
        btn_turn_on = page.locator(
            'button:has-text("Bật"), button:has-text("Turn on"), '
            'button:has-text("Activar"), button:has-text("Ativar"), button:has-text("Activer")'
        ).first
        if btn_turn_on.is_visible(timeout=1000):
            log_event("INFO", "Phát hiện modal 'Bật kiểm tra nội dung tự động' -> Đang bấm 'Bật'")
            btn_turn_on.click()
            time.sleep(1)
    except Exception:
        pass

    try:
        # 2. Popup thông báo tính năng mới / hướng dẫn
        btn_got_it = page.locator(
            'button:has-text("Đã hiểu"), button:has-text("Got it"), '
            'button:has-text("Entendido"), button:has-text("Entendi"), '
            'button:has-text("Compris"), button:has-text("Mengerti"), button:has-text("了解")'
        ).first
        if btn_got_it.is_visible(timeout=1000):
            log_event("INFO", "Phát hiện popup tính năng mới -> Đang bấm 'Đã hiểu'")
            btn_got_it.click()
            time.sleep(1)
    except Exception:
        pass

    try:
        # 3. Nếu vô tình kích hoạt modal hủy, giữ lại bài đăng
        btn_keep = page.locator(
            'button:has-text("Tiếp tục chỉnh sửa"), button:has-text("Continue editing"), button:has-text("Seguir editando")'
        ).first
        if btn_keep.is_visible(timeout=800):
            btn_keep.click()
            time.sleep(1)
    except Exception:
        pass

    try:
        # 3a. Banner bản nháp cũ chưa lưu ("Video bạn đang chỉnh sửa chưa được lưu...")
        if page.locator('*:has-text("chưa được lưu"), *:has-text("unsaved"), *:has-text("sin guardar"), *:has-text("não salvo")').count() > 0:
            btn_draft_discard = page.locator(DISCARD_BTN_SELECTOR).first
            if btn_draft_discard.is_visible(timeout=500):
                log_event("INFO", "Phát hiện modal 'Video chưa được lưu' -> Đang bấm 'Hủy bỏ'...")
                btn_draft_discard.click()
                time.sleep(1)
    except Exception:
        pass

    try:
        # 3b. Modal xác nhận hủy bài đăng cũ / bản nháp cũ -> bấm Hủy bỏ để xóa
        modal_discard = page.locator(
            'div[role="dialog"]:has-text("Hủy bỏ bài đăng"), '
            'div[role="dialog"]:has-text("Discard this post"), '
            'div[role="dialog"]:has-text("Descartar esta publicación"), '
            'div[role="dialog"]:has-text("Abandonner")'
        )
        if modal_discard.is_visible(timeout=500):
            btn_confirm_discard = modal_discard.locator(DISCARD_BTN_SELECTOR).first
            if btn_confirm_discard.is_visible(timeout=400):
                btn_confirm_discard.click()
                time.sleep(1)
    except Exception:
        pass

    try:
        # 3b2. Hộp thoại xác nhận "Tiếp tục đăng?" (đa ngôn ngữ)
        btn_post_now = page.locator(POST_NOW_TEXT_SELECTOR).first
        if btn_post_now.is_visible(timeout=1000):
            log_event("INFO", "Phát hiện modal 'Tiếp tục đăng?' -> Đang bấm 'Đăng ngay' (Post anyway)")
            btn_post_now.click()
            time.sleep(1.5)
    except Exception:
        pass

    try:
        # 3c. Modal "Tạo passkey để đăng nhập dễ dàng hơn" / "Create a passkey" -> Bấm 'Để sau'
        passkey_modal = page.locator('div[role="dialog"]:has-text("passkey"), div[role="dialog"]:has-text("Passkey"), div:has-text("Tạo passkey")').first
        if passkey_modal.is_visible(timeout=500):
            btn_later = passkey_modal.locator(
                'button:has-text("Để sau"), button:has-text("Maybe later"), button:has-text("Later"), '
                'button:has-text("Not now"), button:has-text("Không phải bây giờ"), '
                'button:has-text("Quizás más tarde"), button:has-text("Ahora no"), button:has-text("Agora não")'
            ).first
            if btn_later.is_visible(timeout=500):
                log_event("INFO", "Phát hiện modal 'Tạo passkey' trên TikTok -> Đang bấm 'Để sau'")
                btn_later.click(force=True)
                time.sleep(0.5)
    except Exception:
        pass

    try:
        # 3d. Bất kỳ nút "Để sau" / "Maybe later" / "Quizás más tarde" nào đang chắn màn hình
        btn_de_sau = page.locator(
            'button:has-text("Để sau"), button:has-text("Maybe later"), button:has-text("Not now"), '
            'button:has-text("Không phải bây giờ"), button:has-text("Quizás más tarde"), button:has-text("Ahora no")'
        ).first
        if btn_de_sau.is_visible(timeout=500):
            btn_de_sau.click(force=True)
            time.sleep(0.5)
    except Exception:
        pass

    try:
        # 4. Gỡ bỏ overlay tour guide của react-joyride (nguyên nhân gây chặn click nút Đăng)
        page.evaluate("""
            () => {
                const joyride = document.querySelector('#react-joyride-portal');
                if (joyride) joyride.remove();
                const overlays = document.querySelectorAll('.react-joyride__overlay, .TUXModal-overlay');
                overlays.forEach(el => el.remove());
            }
        """)
    except Exception:
        pass

    try:
        # 5. Nhấn Escape để đóng các floating tooltip/gợi ý còn sót
        page.keyboard.press("Escape")
    except Exception:
        pass


class TikTokUploader:
    def __init__(self):
        self.active_profile_id: Optional[str] = None
        self.active_adapter = None
        self.active_profiles: Dict[str, Any] = {}
        self._profiles_lock = threading.Lock()
        self._cancel_requested: bool = False

    def cancel_upload(self, profile_id: Optional[str] = None) -> bool:
        """Hủy khẩn cấp tiến trình đăng video đang chạy và đóng profile trình duyệt"""
        self._cancel_requested = True
        with self._profiles_lock:
            if profile_id:
                targets = [(profile_id, self.active_profiles.get(profile_id) or self.active_adapter)]
            else:
                targets = list(self.active_profiles.items())
                if not targets and self.active_profile_id:
                    targets = [(self.active_profile_id, self.active_adapter)]
        for pid, adapter in targets:
            if adapter and pid:
                try:
                    adapter.stop_profile(pid)
                except Exception:
                    pass
            try:
                from backend.modules.tiktok_tracker import set_profile_busy
                if pid:
                    set_profile_busy(pid, False)
            except Exception:
                pass
        return True

    def upload_via_gpm(
        self,
        gpm_profile_id: str,
        video_path: str,
        title: str,
        tags: str = "#viral #fyp #trending",
        auto_post: bool = True,
        close_browser_on_finish: bool = False,
        enable_warmup: bool = False,
        warmup_minutes: Optional[float] = None,
        browser_type: str = "auto"
    ) -> Dict[str, Any]:
        """
        Tự động hóa đăng video lên TikTok bằng GPMLogin / GenLogin qua Playwright CDP.
        Hỗ trợ:
        - Dù trình duyệt profile ĐANG MỞ SẴN hay CHƯA MỞ đều hoạt động trơn tru.
        - Tự động đóng modal 'Bật kiểm tra nội dung tự động' và các popup của TikTok Studio.
        - Trả về dict: { success: bool, message: str }
        """
        self._cancel_requested = False
        self.active_profile_id = gpm_profile_id

        if not os.path.exists(video_path):
            return {"success": False, "message": f"Không tìm thấy file video: {video_path}"}

        try:
            from backend.modules.tiktok_tracker import set_profile_busy
            set_profile_busy(gpm_profile_id, True)
        except Exception:
            pass

        log_event("INFO", f"Bắt đầu upload lên profile {gpm_profile_id}: {os.path.basename(video_path)}")

        # 1. Xác định adapter tương ứng (GPM, GenLogin, ...)
        from backend.modules.browser_adapters import browser_manager
        b_type = (browser_type or "auto").lower()
        if b_type == "auto":
            conn_b = None
            try:
                conn_b = get_connection()
                cur_b = conn_b.cursor()
                cur_b.execute("SELECT browser_type FROM gpm_profiles WHERE gpm_id = ? LIMIT 1", (gpm_profile_id,))
                row_b = cur_b.fetchone()
                if row_b and row_b["browser_type"]:
                    b_type = row_b["browser_type"].lower()
            except Exception:
                pass
            finally:
                if conn_b is not None:
                    conn_b.close()

        adapter = browser_manager.get_adapter(b_type) or browser_manager.get_adapter("gpm")
        self.active_adapter = adapter
        with self._profiles_lock:
            self.active_profiles[gpm_profile_id] = adapter
            self.active_profile_id = gpm_profile_id

        # Tự động kiểm tra và bật trình duyệt nếu ứng dụng đang tắt
        if hasattr(adapter, "ensure_running"):
            adapter.ensure_running()
        elif hasattr(adapter, "client") and hasattr(adapter.client, "ensure_gpm_running"):
            adapter.client.ensure_gpm_running()

        # 2. Mở hoặc kết nối profile
        remote_address = adapter.start_profile(gpm_profile_id)
        if not remote_address:
            try:
                from backend.modules.tiktok_tracker import set_profile_busy
                set_profile_busy(gpm_profile_id, False)
            except Exception:
                pass
            return {"success": False, "message": f"Không thể lấy cổng debug ({b_type.upper()}) cho profile {gpm_profile_id}"}

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if close_browser_on_finish and adapter:
                adapter.stop_profile(gpm_profile_id)
            try:
                from backend.modules.tiktok_tracker import set_profile_busy
                set_profile_busy(gpm_profile_id, False)
            except Exception:
                pass
            return {"success": False, "message": "Playwright chưa được cài. Chạy: pip install playwright && playwright install chromium"}

        result = {"success": False, "message": "Chưa bắt đầu"}
        _is_invisible = True
        _cdp = None
        _win = None
        browser = None
        context = None
        _browser_closed = False

        try:
            from backend.modules.browser_adapters import connect_over_cdp_resilient, normalize_cdp_target
            with sync_playwright() as p:
                cdp_target = normalize_cdp_target(remote_address)
                log_event("INFO", f"Kết nối Playwright CDP tới {cdp_target}")
                browser = connect_over_cdp_resilient(
                    p,
                    remote_address,
                    profile_id=gpm_profile_id,
                    adapter=adapter,
                    timeout_ms=25000,
                    max_attempts=3,
                )
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                _attach_silent_dialog_guard(context)
                try:

                    # Đảm bảo cửa sổ trình duyệt nằm ở toạ độ ngầm ngoài màn hình (Invisible Mode)
                    try:
                        from backend.database import get_connection
                        _conn_inv = get_connection()
                        try:
                            _cur_inv = _conn_inv.cursor()
                            _cur_inv.execute("SELECT value FROM settings WHERE key = 'INVISIBLE_BROWSER_AUTOMATION'")
                            _row_inv = _cur_inv.fetchone()
                        finally:
                            _conn_inv.close()
                        _is_invisible = _row_inv["value"].lower() in ("true", "1", "yes") if _row_inv and _row_inv["value"] else True
                        _pages = context.pages or [context.new_page()]
                        if _pages:
                            _cdp = context.new_cdp_session(_pages[0])
                            _win = _cdp.send("Browser.getWindowForTarget")
                            if _win and "windowId" in _win:
                                if _is_invisible:
                                    _cdp.send("Browser.setWindowBounds", {
                                        "windowId": _win["windowId"],
                                        "bounds": {"left": -3200, "top": -3200, "width": 1280, "height": 800, "windowState": "normal"}
                                    })
                                else:
                                    from backend.modules.gpm_client import grid_window_manager
                                    gx, gy, gw, gh = grid_window_manager.allocate_slot(gpm_profile_id)
                                    _cdp.send("Browser.setWindowBounds", {
                                        "windowId": _win["windowId"],
                                        "bounds": {"left": gx, "top": gy, "width": gw, "height": gh, "windowState": "normal"}
                                    })
                    except Exception as _cdp_e:
                        logger.debug(f"CDP setWindowBounds non-critical: {_cdp_e}")

                    # Tự động tìm tab đã mở sẵn TikTok Studio nếu profile đã mở sẵn từ trước
                    page = None
                    for pg in context.pages:
                        u = pg.url.lower()
                        if "tiktokstudio" in u or "creator-center" in u or "upload" in u:
                            page = pg
                            log_event("INFO", f"Tìm thấy tab TikTok Studio đang mở sẵn: {pg.url}")
                            break

                    if not page:
                        for pg in context.pages:
                            if "tiktok.com" in pg.url.lower():
                                page = pg
                                break

                    if not page:
                        page = context.pages[0] if context.pages else context.new_page()

                    _attach_silent_dialog_guard(context)
                    if not _is_invisible:
                        try:
                            page.bring_to_front()
                        except Exception:
                            pass

                    # 1.5. Chế độ Làm Ấm Tài Khoản (Pre-Upload Natural Feed Warm-up):
                    current_url = page.url.lower()
                    upload_reached = "upload" in current_url
                    if enable_warmup and not upload_reached:
                        try:
                            from backend.modules.account_warmup import account_warmup
                            conn_w = get_connection()
                            try:
                                cur_w = conn_w.cursor()
                                cur_w.execute("SELECT id FROM gpm_profiles WHERE gpm_id = ?", (gpm_profile_id,))
                                p_row_w = cur_w.fetchone()
                            finally:
                                conn_w.close()

                            target_mins = warmup_minutes
                            if target_mins is None and p_row_w:
                                stg = account_warmup.get_profile_growth_stage(p_row_w[0])
                                target_mins = stg.get("warmup_minutes", 3.0)

                            if target_mins and target_mins > 0:
                                log_event("INFO", f"🌱 [PRE-UPLOAD WARMUP] Lướt feed làm ấm {target_mins:.1f} phút cho profile {gpm_profile_id} trước khi tải lên...")
                                warm_res = account_warmup.run_feed_warmup(page=page, duration_minutes=target_mins, gpm_profile_id=gpm_profile_id)
                                if isinstance(warm_res, dict) and warm_res.get("captcha_failed"):
                                    reason = warm_res.get("message") or "TikTok yêu cầu giải Captcha xác minh"
                                    log_event("ERROR", f"[UPLOAD ABORT] {gpm_profile_id}: {reason}")
                                    result = {"success": False, "error_type": "ACCOUNT_CHECKPOINT", "message": reason}
                                    return result
                        except Exception as e_warm:
                            logger.warning(f"Lỗi khi chạy pre-upload warm-up: {e_warm}")

                    # 2. Điều hướng đến trang upload TikTok nếu chưa ở đó
                    try:
                        if page.is_closed() is True:
                            page = context.new_page()
                    except Exception:
                        pass
                    current_url = page.url.lower()
                    upload_reached = "upload" in current_url

                    if self._cancel_requested:
                        return {"success": False, "cancelled": True, "message": "Đã dừng đăng video theo yêu cầu."}

                    if not upload_reached:
                        for url_try in TIKTOK_UPLOAD_URLS:
                            if self._cancel_requested:
                                return {"success": False, "cancelled": True, "message": "Đã dừng đăng video theo yêu cầu."}
                            try:
                                log_event("INFO", f"Thử mở: {url_try}")
                                page.goto(url_try, wait_until="domcontentloaded", timeout=60000)
                                time.sleep(3)
                                if "tiktok.com" in page.url:
                                    log_event("INFO", f"Đã mở thành công: {page.url}")
                                    upload_reached = True
                                    break
                            except Exception as nav_err:
                                if self._cancel_requested:
                                    return {"success": False, "cancelled": True, "message": "Đã dừng đăng video theo yêu cầu."}
                                # Nếu domcontentloaded chậm quá 60s nhưng DOM upload đã render sẵn trên trang thì dùng luôn
                                try:
                                    cur_u = (page.url or "").lower()
                                    if ("tiktokstudio" in cur_u or "creator-center" in cur_u) and page.locator('input[type="file"], div[data-e2e="select_video_container"]').count() > 0:
                                        log_event("INFO", f"Trang upload đã sẵn sàng DOM dù chờ domcontentloaded timeout: {page.url}")
                                        upload_reached = True
                                        break
                                except Exception:
                                    pass
                                log_event("WARNING", f"Timeout với {url_try}: {nav_err}")
                                continue

                    if not upload_reached:
                        # Kiểm tra xem có phải do lỗi proxy hay mạng không
                        health = account_health.check_page_account_health(page, gpm_profile_id)
                        reason = health.get("reason") if not health.get("healthy") else "Không thể mở trang upload TikTok. Hãy kiểm tra kết nối mạng hoặc Proxy của profile."
                        logger.error(f"[UPLOAD] {gpm_profile_id}: {reason}")
                        result = {"success": False, "error_type": "PAGE_UNREACHABLE", "message": reason}
                        return result

                    # Kiểm tra toàn diện sức khỏe tài khoản (Banned, Restricted, Checkpoint, Unlogged)
                    health = account_health.check_page_account_health(page, gpm_profile_id)
                    if not health.get("healthy"):
                        logger.error(f"[UPLOAD ABORT] Tài khoản {gpm_profile_id} có vấn đề: {health['status'].upper()} - {health['reason']}")
                        result = {
                            "success": False,
                            "error_type": f"ACCOUNT_{health['status'].upper()}",
                            "message": health["reason"]
                        }
                        return result

                    # Dọn sạch các modal nếu có sẵn khi vào trang
                    dismiss_tiktok_modals(page)

                    # Tự động đồng bộ lại TikTok handle và nickname nếu có thay đổi trên tài khoản
                    try:
                        from backend.modules.tiktok_tracker import tiktok_tracker
                        from backend.modules.metrics_tracker import metrics_tracker
                        acc_metrics = tiktok_tracker.extract_metrics_from_page(page)
                        if acc_metrics.get("is_logged_in") and acc_metrics.get("username"):
                            metrics_tracker.update_profile_stats(
                                gpm_id=gpm_profile_id,
                                followers=acc_metrics.get("followers", 0),
                                total_views=0,
                                username=acc_metrics.get("username"),
                                nickname=acc_metrics.get("nickname") or "",
                                tiktok_uid=acc_metrics.get("tiktok_uid") or acc_metrics.get("user_id") or "",
                                sec_uid=acc_metrics.get("sec_uid") or ""
                            )
                    except Exception:
                        pass

                    # 3. Chờ trang TikTok Studio tải hoàn tất trạng thái
                    dismiss_tiktok_modals(page)

                    # Chờ một trong 2 giao diện xuất hiện: (A) Dropzone tải lên hoặc (B) Video Editor có sẵn
                    try:
                        page.wait_for_selector(
                            f'div[data-e2e="select_video_container"], input[type="file"], {REPLACE_BTN_SELECTOR}, button[data-e2e="post_video_button"]',
                            timeout=12000
                        )
                    except Exception:
                        pass

                    # Tính toán timeout linh hoạt theo kích thước file video (tránh lỗi 30s timeout cho file 40MB+)
                    if self._cancel_requested:
                        return {"success": False, "cancelled": True, "message": "Đã dừng đăng video theo yêu cầu."}
                    file_size_mb = os.path.getsize(video_path) / (1024 * 1024) if os.path.exists(video_path) else 10
                    file_upload_timeout = max(90000, int(file_size_mb * 2500) + 40000)
                    log_event("INFO", f"Kích thước file: {file_size_mb:.1f}MB -> Thiết lập timeout nạp video: {file_upload_timeout // 1000}s")

                    if self._cancel_requested:
                        return {"success": False, "cancelled": True, "message": "Đã dừng đăng video theo yêu cầu."}
                    has_uploaded_video = page.locator(REPLACE_BTN_SELECTOR).count() > 0
                    file_input_set = False

                    if has_uploaded_video:
                        # Nếu màn hình TikTok Studio đang có sẵn video/bản nháp:
                        # Bấm "Thay thế" (Replace / Reemplazar / ...) để đưa đúng video được chọn từ Studio vào!
                        log_event("INFO", "Phát hiện màn hình TikTok Studio đang có video/bản nháp sẵn. Đang cập nhật video mới...")
                        try:
                            replace_btn = page.locator(REPLACE_BTN_SELECTOR).first
                            if replace_btn.is_visible(timeout=2000):
                                try:
                                    with page.expect_file_chooser(timeout=7000) as fc_info:
                                        replace_btn.click()
                                    fc = fc_info.value
                                    fc.set_files(video_path, no_wait_after=True, timeout=file_upload_timeout)
                                    file_input_set = True
                                    log_event("INFO", f"Đã thay thế video mới thành công: {os.path.basename(video_path)}")
                                except Exception as e_fc_rep:
                                    log_event("WARNING", f"FileChooser thay thế gặp lỗi: {e_fc_rep}")
                                    file_input_set = _set_input_files_via_cdp(page, video_path)
                        except Exception as e_rep:
                            log_event("WARNING", f"Không thể bấm Thay thế ({e_rep}), tiếp tục với video hiện tại.")
                            file_input_set = True

                    if not file_input_set and not has_uploaded_video:
                        # Giao diện Dropzone tải lên ban đầu
                        # Cách 0: Nếu file lớn (> 40MB), ưu tiên dùng trực tiếp native CDP để không bị giới hạn 50MB payload
                        file_size_mb = (os.path.getsize(video_path) / (1024 * 1024)) if os.path.exists(video_path) else 0
                        if file_size_mb >= 40:
                            file_input_set = _set_input_files_via_cdp(page, video_path)

                        # Cách 1 (Chuẩn nhất cho TikTok): expect_file_chooser click div[data-e2e="select_video_container"]
                        if not file_input_set:
                            try:
                                drop_container = page.locator('div[data-e2e="select_video_container"], div[class*="upload-card"], div[role="button"]:has(input[type="file"])').first
                                if drop_container.is_visible(timeout=3000):
                                    with page.expect_file_chooser(timeout=7000) as fc_info:
                                        drop_container.click()
                                    fc = fc_info.value
                                    fc.set_files(video_path, no_wait_after=True, timeout=file_upload_timeout)
                                    file_input_set = True
                                    log_event("INFO", "Đã nạp file video thành công qua TikTok dropzone container")
                            except Exception as e_fc1:
                                log_event("WARNING", f"Upload qua dropzone container chưa thành công: {e_fc1}")
                                file_input_set = _set_input_files_via_cdp(page, video_path)

                        # Cách 2: locator('input[type="file"]').set_input_files với timeout linh hoạt
                        if not file_input_set:
                            try:
                                fi = page.locator('input[type="file"]')
                                if fi.count() > 0:
                                    fi.first.set_input_files(video_path, no_wait_after=True, timeout=file_upload_timeout)
                                    file_input_set = True
                                    log_event("INFO", "Đã set file input qua locator(no_wait_after=True)")
                            except Exception as e_loc:
                                log_event("WARNING", f"locator.set_input_files gặp lỗi: {e_loc}")
                                file_input_set = _set_input_files_via_cdp(page, video_path)

                        # Cách 3: Thử trực tiếp qua page.set_input_files
                        if not file_input_set:
                            try:
                                page.set_input_files('input[type="file"]', video_path, no_wait_after=True, timeout=file_upload_timeout)
                                file_input_set = True
                                log_event("INFO", "Đã set file input qua page.set_input_files")
                            except Exception as e_psi:
                                log_event("WARNING", f"page.set_input_files gặp lỗi: {e_psi}")
                                file_input_set = _set_input_files_via_cdp(page, video_path)

                        # Cách 4: Thử trong các iframe
                        if not file_input_set:
                            for frame in page.frames:
                                if frame == page.main_frame:
                                    continue
                                try:
                                    fi_frame = frame.locator('input[type="file"]')
                                    if fi_frame.count() > 0:
                                        fi_frame.first.set_input_files(video_path, no_wait_after=True, timeout=file_upload_timeout)
                                        file_input_set = True
                                        log_event("INFO", f"Đã set file input qua iframe: {frame.url}")
                                        break
                                except Exception:
                                    continue

                        # Cách 5: Fallback cuối cùng bằng native CDP nếu các cách trên đều chưa set được
                        if not file_input_set:
                            file_input_set = _set_input_files_via_cdp(page, video_path)

                        if not file_input_set:
                            ss_path = str(SCREENSHOT_DIR / f"upload_fail_{gpm_profile_id[:8]}.png")
                            try:
                                page.screenshot(path=ss_path)
                            except Exception:
                                pass
                            result = {"success": False, "message": f"Không tìm thấy khung upload trên TikTok. Screenshot: {ss_path}"}
                            return result

                    # 4. Chờ video upload và phân tích
                    log_event("INFO", "Đang chờ TikTok xử lý video và đóng modal gợi ý...")
                    try:
                        page.wait_for_selector(
                            f'button[data-e2e="post_video_button"], div[contenteditable="true"], {REPLACE_BTN_SELECTOR}',
                            timeout=file_upload_timeout
                        )
                    except Exception:
                        pass

                    for _ in range(6):
                        time.sleep(1)
                        dismiss_tiktok_modals(page)

                    # 5. Điền Caption & Hashtag
                    full_caption = f"{title} {tags}"
                    log_event("INFO", f"Điền caption: {full_caption[:60]}...")

                    caption_editor = page.locator('div[contenteditable="true"]').first
                    typed = False
                    try:
                        if caption_editor.is_visible(timeout=4000):
                            caption_editor.click(timeout=4000)
                            page.keyboard.press("Control+A")
                            page.keyboard.press("Backspace")
                            page.keyboard.type(full_caption, delay=40)
                            typed = True
                    except Exception:
                        pass

                    if not typed:
                        # Fallback: JS focus() để bỏ qua overlay
                        try:
                            page.evaluate("""
                                const el = document.querySelector('div[contenteditable="true"]');
                                if (el) {
                                    el.focus();
                                    document.execCommand('selectAll', false, null);
                                    document.execCommand('delete', false, null);
                                }
                            """)
                            time.sleep(0.5)
                            page.keyboard.type(full_caption, delay=40)
                            typed = True
                            log_event("INFO", "Đã điền caption qua JS fallback")
                        except Exception as js_err:
                            log_event("WARNING", f"Không điền được caption: {js_err}")

                    # Đóng các modal phát sinh sau khi nhập caption
                    dismiss_tiktok_modals(page)
                    time.sleep(2)

                    # 6. Nhấn Đăng (nếu auto_post=True)
                    if auto_post:
                        log_event("INFO", "Chuẩn bị nhấn nút Đăng (Post)...")
                        dismiss_tiktok_modals(page)

                        # Tìm chính xác nút Đăng thực sự (ưu tiên data-e2e="post_video_button", fallback đa ngôn ngữ)
                        post_btn = _find_post_button(page)

                        # Chờ nút Đăng xuất hiện và sẵn sàng (upload video hoàn tất, không bị disabled)
                        log_event("INFO", "Đang chờ tiến trình tải video lên TikTok hoàn tất...")
                        post_ready = False
                        captcha_blocked = None
                        try:
                            _mb_for_post = os.path.getsize(video_path) / (1024 * 1024)
                        except Exception:
                            _mb_for_post = 20
                        post_ready_timeout_s = max(180, min(420, int(120 + _mb_for_post * 4)))
                        for w in range(post_ready_timeout_s):
                            if self._cancel_requested:
                                return {"success": False, "cancelled": True, "message": "Đã dừng đăng video theo yêu cầu."}
                            if w % 5 == 0:
                                captcha_blocked = _fail_if_captcha(page, gpm_profile_id)
                                if captcha_blocked:
                                    break
                            dismiss_tiktok_modals(page)
                            post_btn = _find_post_button(page)
                            if post_btn.count() > 0:
                                try:
                                    post_btn.scroll_into_view_if_needed(timeout=1500)
                                    is_dis = post_btn.is_disabled() if hasattr(post_btn, "is_disabled") else False
                                    aria_dis = post_btn.get_attribute("aria-disabled") == "true"
                                    cls = post_btn.get_attribute("class") or ""
                                    is_btn_disabled = is_dis or aria_dis or ("disabled" in cls.lower())
                                    if not is_btn_disabled and post_btn.is_visible():
                                        post_ready = True
                                        log_event("INFO", f"Nút Đăng đã sẵn sàng sau {w}s!")
                                        break
                                except Exception:
                                    pass
                            time.sleep(1)

                        if captcha_blocked:
                            result = captcha_blocked
                        elif not post_ready:
                            log_event("WARNING", f"Hết thời gian chờ ({post_ready_timeout_s}s) nhưng nút Đăng vẫn chưa sẵn sàng — hủy để thử lại, không đánh dấu đã đăng.")
                            result = {
                                "success": False,
                                "message": f"Nút Đăng vẫn bị khóa sau {post_ready_timeout_s}s (video chưa tải lên xong trên TikTok Studio)",
                            }

                        try:
                            if captcha_blocked or not post_ready:
                                pass
                            elif post_btn.count() > 0:
                                post_btn.scroll_into_view_if_needed(timeout=3000)
                                time.sleep(1)
                                blocked = _fail_if_captcha(page, gpm_profile_id)
                                if blocked:
                                    result = blocked
                                else:
                                    # Thực hiện click JS trực tiếp để bỏ qua hoàn toàn overlay react-joyride
                                    try:
                                        post_btn.evaluate("el => el.click()")
                                    except Exception:
                                        post_btn.click(timeout=5000)

                                    # Kiểm tra và tự động bấm xác nhận modal "Tiếp tục đăng?" / "Đăng ngay" (Post anyway) nếu có
                                    captcha_cleared = True
                                    for _ in range(6):
                                        time.sleep(0.8)
                                        blocked = _fail_if_captcha(page, gpm_profile_id)
                                        if blocked:
                                            captcha_cleared = False
                                            result = blocked
                                            break
                                        cur_u = page.url.lower()
                                        if "tiktokstudio/content" in cur_u or "creator-center/content" in cur_u:
                                            break  # TikTok đã đăng thành công và điều hướng ngay (không có popup)
                                        try:
                                            btn_post_now = _find_post_now_confirm_button(page)
                                            if btn_post_now is not None:
                                                log_event("INFO", "🎯 Phát hiện popup 'Tiếp tục đăng?' -> Đang tự động bấm xác nhận đăng ngay")
                                                try:
                                                    btn_post_now.evaluate("el => el.click()")
                                                except Exception:
                                                    btn_post_now.click()
                                                time.sleep(2)
                                                break
                                        except Exception:
                                            pass

                                        try:
                                            # Nếu TikTok báo "Đã xảy ra lỗi. Vui lòng thử lại sau. Thử lại"
                                            btn_retry = page.locator('span:has-text("Thử lại"), button:has-text("Thử lại"), a:has-text("Thử lại")').first
                                            if btn_retry.is_visible(timeout=500):
                                                log_event("INFO", "Phát hiện thông báo 'Thử lại' từ TikTok Studio -> Đang bấm thử lại...")
                                                btn_retry.click()
                                                time.sleep(2)
                                                post_btn.click(timeout=3000)
                                        except Exception:
                                            pass

                                    if not captcha_cleared:
                                        result = result if result.get("success") is False else {
                                            "success": False,
                                            "error_type": "ACCOUNT_CHECKPOINT",
                                            "message": "TikTok yêu cầu giải Captcha xác minh",
                                        }
                                    else:
                                        # Chờ điều hướng hoặc xác nhận đăng thành công thực sự (tối đa 20s)
                                        confirmed_posted = False
                                        for _conf_i in range(20):
                                            time.sleep(1)
                                            blocked = _fail_if_captcha(page, gpm_profile_id)
                                            if blocked:
                                                result = blocked
                                                break
                                            try:
                                                btn_post_now2 = _find_post_now_confirm_button(page)
                                                if btn_post_now2 is not None:
                                                    log_event("INFO", "🎯 Phát hiện popup 'Tiếp tục đăng?' -> Đang tự động bấm xác nhận đăng ngay")
                                                    try:
                                                        btn_post_now2.evaluate("el => el.click()")
                                                    except Exception:
                                                        btn_post_now2.click()
                                                    time.sleep(2)
                                                    continue
                                            except Exception:
                                                pass
                                            cur_u = page.url.lower()
                                            if "tiktokstudio/content" in cur_u or "creator-center/content" in cur_u or "tiktokstudio/manage" in cur_u:
                                                confirmed_posted = True
                                                break
                                            try:
                                                if not post_btn.is_visible():
                                                    confirmed_posted = True
                                                    break
                                            except Exception:
                                                confirmed_posted = True
                                                break
                                            try:
                                                success_toast = page.locator(
                                                    'text="Your video is being uploaded", text="Video has been uploaded", '
                                                    'text="Manage your posts", text="Đã đăng video"'
                                                ).first
                                                if success_toast.count() > 0 and success_toast.is_visible():
                                                    confirmed_posted = True
                                                    break
                                            except Exception:
                                                pass

                                        if result.get("error_type") == "ACCOUNT_CHECKPOINT":
                                            pass
                                        elif confirmed_posted:
                                            log_event("INFO", f"✅ Đã đăng video thành công lên TikTok Studio - Profile {gpm_profile_id}")
                                            result = {"success": True, "message": "Video đã được đăng lên TikTok thành công"}
                                        else:
                                            log_event("WARNING", f"⚠️ Đã bấm Đăng nhưng TikTok Studio vẫn ở trang upload và chưa xác nhận đăng xong - Profile {gpm_profile_id}")
                                            result = {
                                                "success": False,
                                                "message": "Không xác nhận được trạng thái đã đăng trên TikTok Studio (trang vẫn ở màn hình upload)",
                                            }

                                    # Tự động cập nhật chỉ số (Username & Followers) ngay trong phiên làm việc
                                    if result.get("success"):
                                        try:
                                            from backend.modules.tiktok_tracker import tiktok_tracker
                                            from backend.modules.metrics_tracker import metrics_tracker
                                            stats = tiktok_tracker.extract_metrics_from_page(page)
                                            if stats.get("is_logged_in") and stats.get("username"):
                                                metrics_tracker.update_profile_stats(
                                                    gpm_id=gpm_profile_id,
                                                    followers=stats.get("followers", 0),
                                                    total_views=0,
                                                    username=stats.get("username") or ""
                                                )
                                                log_event("INFO", f"Tự động cập nhật chỉ số sau khi đăng bài: @{stats.get('username')} ({stats.get('followers')} followers)")
                                        except Exception as st_err:
                                            log_event("WARNING", f"Lỗi cập nhật stats sau upload: {st_err}")
                            else:
                                result = {"success": False, "message": "Không tìm thấy nút Đăng"}
                        except Exception as post_err:
                            result = {"success": False, "message": f"Lỗi khi nhấn Đăng: {post_err}"}
                    else:
                        result = {"success": True, "message": "Video đã được chuẩn bị thành công (dry-run, chưa nhấn Đăng)"}


                finally:
                    if close_browser_on_finish and browser and not _browser_closed:
                        _safe_close_browser(browser, context, _cdp, _win, _is_invisible, gpm_profile_id)
                        _browser_closed = True
        except Exception as e:
            if self._cancel_requested:
                log_event("WARNING", f"🛑 Đã dừng upload profile {gpm_profile_id} theo yêu cầu người dùng.")
                result = {"success": False, "cancelled": True, "message": "Đã dừng đăng video theo yêu cầu."}
            else:
                logger.exception(f"Lỗi Playwright upload profile {gpm_profile_id}: {e}")
                log_event("ERROR", f"Lỗi Playwright upload profile {gpm_profile_id}: {str(e)}")
                result = {"success": False, "message": str(e)}
        finally:
            with self._profiles_lock:
                self.active_profiles.pop(gpm_profile_id, None)
                if self.active_profile_id == gpm_profile_id:
                    self.active_profile_id = next(iter(self.active_profiles.keys()), None)
                if not self.active_profiles:
                    self.active_adapter = None
                    self._cancel_requested = False
            try:
                from backend.modules.tiktok_tracker import set_profile_busy
                if not ('multi_uploader' in str(type(self))):
                    set_profile_busy(gpm_profile_id, False)
            except Exception:
                pass
            try:
                from backend.modules.gpm_client import grid_window_manager
                grid_window_manager.release_slot(gpm_profile_id)
            except Exception:
                pass
            # Chỉ tắt browser nếu caller yêu cầu đóng (mặc định giữ lại để không ngắt phiên làm việc của user)
            if close_browser_on_finish and 'adapter' in locals() and adapter:
                try:
                    adapter.stop_profile(gpm_profile_id)
                except Exception as stop_err:
                    logger.warning(f"Lỗi khi đóng profile qua adapter: {stop_err}")

        return result


tiktok_uploader = TikTokUploader()

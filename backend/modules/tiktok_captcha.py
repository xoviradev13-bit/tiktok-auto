#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Detect a TikTok captcha on a Playwright page and solve it with OMOCaptcha."""

import base64
import random
import time
from typing import Optional

from backend.database import get_setting, log_event
from backend.logger import get_logger
from backend.modules.omocaptcha_solver import OMOCaptchaSolver

logger = get_logger("tiktok_captcha")

CAPTCHA_FAIL_MESSAGE = "TikTok yêu cầu giải Captcha xác minh"

_DETECT_JS = """
() => {
    const rootSelectors = [
        '#captcha-verify-container',
        '.captcha_verify_container',
        '.captcha-verify-container',
        '[class*="captcha_verify_container"]',
        '.secsdk-captcha-drag-wrapper',
        '[data-e2e="secsdk-captcha"]'
    ];
    let root = null;
    for (const sel of rootSelectors) {
        const el = document.querySelector(sel);
        if (!el) continue;
        const r = el.getBoundingClientRect();
        if (r.width > 40 && r.height > 40) {
            root = el;
            break;
        }
    }
    const bodyText = (document.body && document.body.innerText || '').toLowerCase();
    const isCaptchaFrame = /captcha|verifycenter|secsdk/i.test(window.location.href || '');
    const hasInnerMarker = !!document.querySelector(
        '#captcha-verify-image, .captcha_verify_bar--title, .verify-captcha-tip, [class*="captcha_verify"], [class*="verify-captcha"]'
    );
    const strictTextHint = bodyText.includes('trượt để hoàn thành')
        || bodyText.includes('slide to complete the puzzle')
        || bodyText.includes('kéo thanh trượt')
        || bodyText.includes('verify to continue')
        || bodyText.includes('select 2 objects')
        || bodyText.includes('which of these objects')
        || bodyText.includes('that are the same shape');
    const looseTextHint = (isCaptchaFrame || hasInnerMarker) && (
        bodyText.includes('trượt để')
        || bodyText.includes('slide to complete')
        || bodyText.includes('xoay hình')
        || bodyText.includes('rotate the')
        || bodyText.includes('chọn 2')
        || bodyText.includes('select 2')
        || bodyText.includes('which of these')
        || bodyText.includes('same shape')
    );
    if (!root && !strictTextHint && !looseTextHint) return { present: false };
    document.querySelectorAll('[data-cf-root], [data-cf-cap], [data-cf-handle], [data-cf-confirm]').forEach(el => {
        el.removeAttribute('data-cf-root');
        el.removeAttribute('data-cf-cap');
        el.removeAttribute('data-cf-handle');
        el.removeAttribute('data-cf-confirm');
    });
    if (root) root.setAttribute('data-cf-root', '1');

    const scope = root || document.body;
    const text = (scope.innerText || '').toLowerCase();
    const isRotate = /xoay|rotate|whirl/.test(text)
        || !!scope.querySelector('[class*="whirl"], [class*="rotate"]');
    const selectHint = /chọn\\s*2|chọn hai|chọn các|pick 2|select 2|which of these|same shape|cùng hình|giống nhau|vật thể|objects are|same object/.test(text);
    const slideHint = /trượt|slide to|kéo thanh/.test(text);
    const phoneEmail = !!root && /verification code|mã xác minh|enter the code|nhập mã|phone number|số điện thoại|email code|gửi mã|send code/.test(text)
        && !selectHint && !isRotate && !slideHint;

    const imgs = [...scope.querySelectorAll('img, canvas')].filter(img => {
        const r = img.getBoundingClientRect();
        return r.width > 20 && r.height > 20;
    });
    const readyImgs = imgs.filter(img =>
        img.tagName !== 'IMG' || (img.complete && img.naturalWidth > 0)
    );
    imgs.forEach((img, i) => img.setAttribute('data-cf-cap', String(i)));

    let concentricRotate = false;
    if (imgs.length >= 2) {
        const boxes = imgs.map(el => {
            const r = el.getBoundingClientRect();
            const br = (getComputedStyle(el).borderRadius || '').trim();
            return {
                area: r.width * r.height,
                w: r.width,
                h: r.height,
                cx: r.left + r.width / 2,
                cy: r.top + r.height / 2,
                isCircle: br.includes('50%') || br.includes('999')
            };
        }).sort((a, b) => a.area - b.area);
        const small = boxes[0];
        const big = boxes[boxes.length - 1];
        const ratioSmall = small.h > 0 ? small.w / small.h : 0;
        const ratioBig = big.h > 0 ? big.w / big.h : 0;
        const centered = Math.abs(small.cx - big.cx) < 25 && Math.abs(small.cy - big.cy) < 25;
        if (centered && ((small.isCircle && big.isCircle) || (ratioSmall > 0.85 && ratioSmall < 1.15 && ratioBig > 0.85 && ratioBig < 1.15))) {
            concentricRotate = true;
        }
    }

    const handle = scope.querySelector(
        '.secsdk-captcha-drag-icon, .captcha_verify_slide--button, [class*="secsdk-captcha-drag-icon"], #captcha_slide_button, [class*="captcha_verify_slide"]'
    ) || document.querySelector(
        '.secsdk-captcha-drag-icon, .captcha_verify_slide--button, [class*="secsdk-captcha-drag-icon"]'
    );
    if (handle) handle.setAttribute('data-cf-handle', '1');

    const qEl = scope.querySelector(
        '.verify-captcha-tip, [class*="captcha-verify-tips"], [class*="verify-captcha-tip"], .captcha_verify_bar--title, [class*="captcha-title"]'
    );
    const question = ((qEl && qEl.innerText) || '').trim();

    const confirmBtn = [...scope.querySelectorAll('button, div[role="button"]')].find(b =>
        /xác nhận|confirm|verify/i.test(b.innerText || '')
    );
    if (confirmBtn) confirmBtn.setAttribute('data-cf-confirm', '1');

    let kind = 'slider';
    if (phoneEmail) kind = 'unsupported';
    else if ((isRotate || concentricRotate) && imgs.length >= 2) kind = 'rotate';
    else if (selectHint || (!handle && !slideHint && imgs.length >= 1 && question)) kind = (/3d|cùng hình|same shape|khối/.test(text) && !question) ? 'select3d' : 'select';
    else if (handle || slideHint) kind = 'slider';
    else if (imgs.length >= 1) kind = 'select3d';

    return {
        present: true,
        kind,
        isRotate: kind === 'rotate',
        concentricRotate,
        imageCount: imgs.length,
        readyImages: readyImgs.length,
        question,
        text: text.slice(0, 180)
    };
}
"""


def _api_key() -> str:
    return (get_setting("OMOCAPTCHA_API_KEY", "") or "").strip()


def _frames(page):
    found = []
    try:
        found.append(page.main_frame)
    except Exception:
        pass
    try:
        for frame in page.frames:
            if frame not in found:
                found.append(frame)
    except Exception:
        pass
    return found or [page]


def _detect(page) -> Optional[dict]:
    for frame in _frames(page):
        try:
            info = frame.evaluate(_DETECT_JS)
        except Exception:
            continue
        if info and info.get("present"):
            info["frame"] = frame
            return info
    return None


def _detect_when_images_ready(page, wait_seconds: float = 8.0) -> Optional[dict]:
    """Chờ ảnh captcha tải hoàn tất (naturalWidth > 0) để tránh chụp nhầm icon loading."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    last_info = None
    while True:
        info = _detect(page)
        if not info:
            return None
        last_info = info
        if info.get("kind") == "unsupported" or info.get("readyImages", 0) >= 1:
            return info
        if time.monotonic() >= deadline:
            return last_info
        time.sleep(0.4)


def _b64_screenshot(locator) -> Optional[str]:
    try:
        raw = locator.screenshot(type="png")
        if not raw:
            return None
        return base64.b64encode(raw).decode("ascii")
    except Exception as e:
        logger.warning(f"Không chụp được ảnh captcha: {e}")
        return None


def _box(locator) -> Optional[dict]:
    try:
        return locator.bounding_box(timeout=2000)
    except Exception:
        return None


def _human_drag(page, start_x: float, start_y: float, end_x: float, end_y: float) -> None:
    page.mouse.move(start_x, start_y)
    time.sleep(random.uniform(0.12, 0.28))
    page.mouse.down()
    steps = random.randint(16, 26)
    for i in range(1, steps + 1):
        t = i / steps
        ease = 1 - (1 - t) ** 3
        x = start_x + (end_x - start_x) * ease + random.uniform(-0.7, 0.7)
        y = start_y + (end_y - start_y) * ease + random.uniform(-1.0, 1.0)
        page.mouse.move(x, y)
        time.sleep(random.uniform(0.008, 0.018))
    page.mouse.move(end_x, end_y)
    time.sleep(random.uniform(0.06, 0.16))
    page.mouse.up()


def _refresh(frame) -> None:
    # Assumes the detected frame/document still hosts the refresh icon (not re-parented across frames).
    try:
        frame.evaluate("""
            () => {
                const btn = document.querySelector(
                    '.secsdk-captcha-refresh, [class*="captcha-refresh"], [class*="refresh-icon"], button[aria-label*="refresh" i]'
                );
                if (btn) btn.click();
            }
        """)
    except Exception:
        pass


def _solve_slider(page, frame, solver: OMOCaptchaSolver) -> bool:
    images = frame.locator("[data-cf-cap]")
    try:
        count = images.count()
    except Exception:
        count = 0

    best = None
    best_area = 0
    for i in range(count):
        loc = images.nth(i)
        box = _box(loc)
        if not box:
            continue
        area = box["width"] * box["height"]
        if area > best_area:
            best_area = area
            best = (loc, box)
    if not best:
        root = frame.locator("[data-cf-root='1']").first
        box = _box(root)
        if box:
            best = (root, box)
    if not best:
        log_event("WARNING", "Không tìm thấy vùng ảnh captcha slider để gửi OMOCaptcha.")
        return False

    image_loc, image_box = best
    shot = _b64_screenshot(image_loc)
    if not shot:
        log_event("WARNING", "Không chụp được ảnh captcha slider để gửi OMOCaptcha.")
        return False

    solution = solver.solve_tiktok_slider(shot, image_box["width"])
    if not solution:
        log_event("WARNING", "OMOCaptcha không trả về tọa độ cho captcha slider.")
        return False

    handle = frame.locator("[data-cf-handle='1']").first
    handle_box = _box(handle)
    if not handle_box:
        log_event("WARNING", "Đã có tọa độ captcha slider nhưng không thấy nút kéo.")
        return False

    start_x = handle_box["x"] + handle_box["width"] / 2
    start_y = handle_box["y"] + handle_box["height"] / 2
    drag_x = max(4.0, float(solution["x"]))
    end_x = start_x + drag_x
    log_event(
        "INFO",
        f"[Captcha Slider] img={image_box['width']:.0f}x{image_box['height']:.0f} "
        f"handle=({handle_box['x']:.1f},{handle_box['y']:.1f},{handle_box['width']:.0f}x{handle_box['height']:.0f}) "
        f"omo=({solution.get('x')},{solution.get('y')}) drag=({start_x:.1f},{start_y:.1f})->({end_x:.1f},{start_y:.1f}) dx={drag_x:.1f}px"
    )
    _human_drag(page, start_x, start_y, end_x, start_y)
    return True


def _solve_rotate(page, frame, solver: OMOCaptchaSolver) -> bool:
    images = frame.locator("[data-cf-cap]")
    try:
        count = images.count()
    except Exception:
        return False
    if count < 2:
        return False

    sized = []
    for i in range(count):
        loc = images.nth(i)
        box = _box(loc)
        if not box:
            continue
        sized.append((box["width"] * box["height"], loc, box))
    if len(sized) < 2:
        return False
    sized.sort(key=lambda item: item[0])
    inside = sized[0]
    outside = sized[-1]
    inside_b64 = _b64_screenshot(inside[1])
    outside_b64 = _b64_screenshot(outside[1])
    if not inside_b64 or not outside_b64:
        log_event("WARNING", "Không chụp được đủ 2 ảnh captcha xoay (rotate) để gửi OMOCaptcha.")
        return False

    ratio = solver.solve_tiktok_rotate([inside_b64, outside_b64])
    if ratio is None:
        log_event("WARNING", "OMOCaptcha không trả về góc xoay cho captcha rotate.")
        return False

    handle = frame.locator("[data-cf-handle='1']").first
    handle_box = _box(handle)
    if not handle_box:
        log_event("WARNING", "Đã có góc xoay captcha rotate nhưng không thấy nút kéo.")
        return False
    track_box = None
    try:
        track_box = _box(handle.locator("xpath=.."))
    except Exception:
        track_box = None
    if not track_box or track_box["width"] <= handle_box["width"]:
        # Only 'x' and 'width' are read below for computing track travel span.
        track_box = {
            "x": handle_box["x"],
            "width": max(handle_box["width"] + 40, 280),
        }

    max_travel = max(8.0, track_box["width"] - handle_box["width"])
    clamped_ratio = max(0.0, min(1.0, float(ratio)))
    distance = max_travel * clamped_ratio
    start_x = handle_box["x"] + handle_box["width"] / 2
    start_y = handle_box["y"] + handle_box["height"] / 2
    end_x = start_x + distance
    log_event(
        "INFO",
        f"[Captcha Rotate] inside={inside[2]['width']:.0f}x{inside[2]['height']:.0f} "
        f"outside={outside[2]['width']:.0f}x{outside[2]['height']:.0f} "
        f"track_w={track_box['width']:.0f} max_travel={max_travel:.1f} ratio={ratio:.3f} "
        f"drag=({start_x:.1f},{start_y:.1f})->({end_x:.1f},{start_y:.1f}) dx={distance:.1f}px"
    )
    _human_drag(page, start_x, start_y, end_x, start_y)
    return True


def _largest_image(frame):
    images = frame.locator("[data-cf-cap]")
    try:
        count = images.count()
    except Exception:
        count = 0
    best = None
    best_area = 0
    for i in range(count):
        loc = images.nth(i)
        box = _box(loc)
        if not box:
            continue
        area = box["width"] * box["height"]
        if area > best_area:
            best_area = area
            best = (loc, box)
    if best:
        return best
    root = frame.locator("[data-cf-root='1']").first
    box = _box(root)
    if box:
        return root, box
    return None


def _click_confirm(page, frame) -> None:
    btn = frame.locator("[data-cf-confirm='1']").first
    box = _box(btn)
    if box:
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        return
    try:
        frame.evaluate("""
            () => {
                const btn = [...document.querySelectorAll('button, div[role="button"]')].find(b =>
                    /xác nhận|confirm|verify/i.test(b.innerText || '')
                );
                if (btn) btn.click();
            }
        """)
    except Exception:
        pass


def _solve_select(page, frame, solver: OMOCaptchaSolver, kind: str, question: str) -> bool:
    target = _largest_image(frame)
    if not target:
        log_event("WARNING", f"Không tìm thấy vùng ảnh captcha ({kind}) để gửi OMOCaptcha.")
        return False
    image_loc, image_box = target
    shot = _b64_screenshot(image_loc)
    if not shot:
        log_event("WARNING", f"Không chụp được ảnh captcha ({kind}) để gửi OMOCaptcha.")
        return False

    if kind == "select":
        points = solver.solve_tiktok_select_object(shot, image_box["width"], image_box["height"], question)
        if not points:
            points = solver.solve_tiktok_3d_select(shot, image_box["width"], image_box["height"])
    else:
        points = solver.solve_tiktok_3d_select(shot, image_box["width"], image_box["height"])
    if not points:
        log_event("WARNING", f"OMOCaptcha không trả về điểm chọn cho captcha ({kind}).")
        return False

    for point in points[:3]:
        click_x = image_box["x"] + max(1.0, min(float(point["x"]), image_box["width"] - 1))
        click_y = image_box["y"] + max(1.0, min(float(point["y"]), image_box["height"] - 1))
        page.mouse.move(click_x, click_y)
        time.sleep(random.uniform(0.12, 0.28))
        page.mouse.click(click_x, click_y)
        time.sleep(random.uniform(0.25, 0.5))
    time.sleep(0.3)
    _click_confirm(page, frame)
    return True


def try_solve_tiktok_captcha(page, max_attempts: int = 2) -> bool:
    """
    Solve a TikTok slider, rotate, or object-pick captcha.
    Returns True when no captcha is present, or the widget is gone after the action.
    Returns False when a captcha is still on screen, including phone and email checks.
    """
    if not page:
        return True

    info = _detect_when_images_ready(page, wait_seconds=8.0)
    if not info:
        return True

    kind_labels = {
        "rotate": "xoay",
        "select": "chọn vật",
        "select3d": "chọn vật 3D",
        "slider": "kéo",
        "unsupported": "điện thoại/email",
    }
    kind = info.get("kind") or ("rotate" if info.get("isRotate") else "slider")
    kind_label = kind_labels.get(kind, kind)

    api_key = _api_key()
    if not api_key:
        log_event("WARNING", f"TikTok hiện captcha {kind_label} ({kind}) nhưng chưa có OMOCaptcha API key trong Cài đặt.")
        return False

    solver = OMOCaptchaSolver(api_key)
    if kind == "unsupported":
        log_event("WARNING", "TikTok yêu cầu xác minh điện thoại hoặc email. Bỏ qua, không tự giải.")
        return False
    log_event(
        "INFO",
        f"Phát hiện captcha TikTok ({kind_label} / {kind}, images={info.get('imageCount', 0)}, "
        f"ready={info.get('readyImages', 0)}, concentric={info.get('concentricRotate', False)}). Đang gửi OMOCaptcha..."
    )

    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            info = _detect_when_images_ready(page, wait_seconds=8.0)
            if not info:
                log_event("INFO", f"Captcha TikTok ({kind_label} / {kind}) đã được giải.")
                return True
        frame = info["frame"]
        kind = info.get("kind") or kind
        kind_label = kind_labels.get(kind, kind)
        if kind == "unsupported":
            log_event("WARNING", "TikTok yêu cầu xác minh điện thoại hoặc email. Bỏ qua, không tự giải.")
            return False
        try:
            if kind == "rotate":
                acted = _solve_rotate(page, frame, solver)
            elif kind in ("select", "select3d"):
                acted = _solve_select(page, frame, solver, kind, info.get("question") or "")
            else:
                acted = _solve_slider(page, frame, solver)
        except Exception as e:
            log_event("WARNING", f"Lỗi khi giải captcha {kind_label} ({kind}, lần {attempt}): {e}")
            acted = False

        if acted:
            time.sleep(2.2)
        else:
            log_event("WARNING", f"Thao tác giải captcha {kind_label} ({kind}) không thành công ở lần {attempt}.")
        if not _detect(page):
            log_event("INFO", f"Captcha TikTok ({kind_label} / {kind}) đã được giải.")
            return True

        if attempt < max_attempts:
            log_event("WARNING", f"Captcha {kind_label} ({kind}) còn trên màn hình sau lần {attempt}. Đổi ảnh và thử lại.")
            _refresh(frame)
            time.sleep(1.4)

    log_event("WARNING", f"Không giải được captcha TikTok ({kind_label} / {kind}) sau {max_attempts} lần thử.")
    return False

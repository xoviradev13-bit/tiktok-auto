import re
import time
import random
import os
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

STATE_FILE = "tiktok_state.json"

def human_delay(min_s=0.5, max_s=1.5):
    time.sleep(random.uniform(min_s, max_s))

def human_type(locator, text):
    locator.click()
    locator.page.mouse.move(random.randint(100, 500), random.randint(100, 500))
    human_delay(0.2, 0.5)
    locator.fill("")
    for ch in text:
        locator.type(ch, delay=random.randint(50, 150))
        time.sleep(random.uniform(0.01, 0.08))

def move_mouse_randomly(page):
    for _ in range(random.randint(2, 4)):
        page.mouse.move(random.randint(100, 1000), random.randint(100, 700), steps=random.randint(5, 15))
        time.sleep(random.uniform(0.1, 0.3))

with sync_playwright() as p:
    browser = p.chromium.launch(
        channel="chrome", headless=False,
        args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
    )
    
    context = browser.new_context(
        locale="en-US",
        viewport={"width": 1366, "height": 800},
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        storage_state=STATE_FILE if os.path.exists(STATE_FILE) else None
    )

    context.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        window.chrome = { runtime: {} };
    """)

    page = context.new_page()
    page.goto("https://www.tiktok.com", wait_until="domcontentloaded")
    page.wait_for_timeout(3000)
    move_mouse_randomly(page)

    # 1. Open Login Modal
    try:
        login_btn = page.get_by_role("button", name=re.compile(r"^Log in$|^Đăng nhập$", re.I)).first
        login_btn.wait_for(state="visible", timeout=10000)
        login_btn.click()
        print("Clicked header Log in button")
    except Exception:
        pass

    target = page

    # 2. Click "Use phone or email"
    try:
        option_btn = target.get_by_text(re.compile(r"Use phone or email|Sử dụng số điện thoại hoặc email", re.I)).first
        option_btn.wait_for(state="visible", timeout=10000)
        human_delay()
        option_btn.click()
        print("Clicked 'Use phone or email'")
    except PlaywrightTimeoutError:
        pass

    # 3. Click "Username or email" tab
    try:
        tab = target.get_by_role("button", name=re.compile(r"Username or email", re.I)).first
        if tab.count() == 0:
            tab = target.get_by_text(re.compile(r"^Username or email$", re.I)).first
        tab.wait_for(state="visible", timeout=10000)
        human_delay()
        tab.click()
        print("Clicked 'Username or email' tab")
    except PlaywrightTimeoutError:
        print("Tab might already be selected")

    # 4. Fill Credentials
    random_id = random.randint(10000, 99999)
    test_email = f"verify.captcha.{random_id}@gmail.com"
    print(f"Using email: {test_email}")

    username_input = target.locator('input[name="username"]').first
    password_input = target.locator('input[type="password"]').first

    username_input.wait_for(state="visible", timeout=15000)
    password_input.wait_for(state="visible", timeout=15000)

    human_type(username_input, test_email)
    human_delay(0.5, 1.0)
    human_type(password_input, "TestPassword123!")

    # 5. THE CRITICAL FIX: Find the "Continue" button STRICTLY inside the modal
    # We look for a <button> that contains the exact text "Continue", not the header "Log in"
    submit_btn = target.locator('button:has-text("Continue"), button:has-text("Tiếp tục")').first
    
    # Fallback: if the button text is "Log in" but it's inside a modal form
    if submit_btn.count() == 0:
        submit_btn = target.locator('div[role="dialog"] button[type="submit"]').first

    submit_btn.wait_for(state="visible", timeout=10000)
    
    # Wait for button to be enabled (TikTok disables it if fields are empty)
    for _ in range(20):
        if submit_btn.is_enabled():
            break
        time.sleep(0.5)

    human_delay(1.0, 2.0)
    move_mouse_randomly(page)
    
    # Use force=True to bypass any invisible overlay issues if they persist
    submit_btn.click(force=True) 
    print("Submitted login form...")

    # 6. Wait for CAPTCHA
    captcha_selectors = [
        ".captcha_verify_container",
        "#captcha-verify-image",
        '[id*="captcha"]',
        'iframe[src*="captcha"]',
        'iframe[src*="verify"]',
    ]

    print("Waiting for CAPTCHA to appear...")
    try:
        page.locator(", ".join(captcha_selectors)).first.wait_for(state="visible", timeout=15000)
        print("✅✅✅ CAPTCHA TRIGGERED SUCCESSFULLY! ✅✅✅")
        context.storage_state(path=STATE_FILE)
    except PlaywrightTimeoutError:
        print("⚠️ CAPTCHA did not appear. Taking screenshot...")
        page.screenshot(path="error_check.png", full_page=True)

    input("Press Enter to close...")
    browser.close()
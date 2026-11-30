import sys
import os
import time
import threading
import traceback
import atexit
import webbrowser
import uvicorn

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ClipFlow.AutoTool.App.1.0")
    except Exception:
        pass
try:
    import webview
except ImportError:
    webview = None

# Đảm bảo đường dẫn thư mục hiện tại nằm trong sys.path
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

import socket
from backend.config import SERVER_HOST, SERVER_PORT
from backend.database import init_db, log_event
from backend.logger import get_logger

logger = get_logger("main")

def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((host, port)) == 0

def kill_process_on_port(port: int):
    """Tự động giải phóng cổng nếu có tiến trình cũ chiếm dụng (NIST SP 800-218 / Command Injection Prevention)"""
    try:
        import subprocess
        cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        output = subprocess.check_output(["netstat", "-ano"], text=True, stderr=subprocess.DEVNULL, creationflags=cflags)
        target = f":{port}"
        for line in output.strip().split("\n"):
            parts = line.strip().split()
            if len(parts) >= 5 and "LISTENING" in parts and any(target in p for p in parts[:2]):
                pid = parts[-1]
                if pid.isdigit() and int(pid) > 0:
                    subprocess.run(["taskkill", "/F", "/PID", pid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=cflags)
                    time.sleep(0.5)
    except Exception:
        pass

def start_server():
    """Khởi động máy chủ FastAPI Local"""
    try:
        config = uvicorn.Config("backend.app:app", host=SERVER_HOST, port=SERVER_PORT, log_level="warning")
        server = uvicorn.Server(config)
        server.run()
    except Exception as e:
        err_tb = traceback.format_exc()
        logger.critical(f"[SERVER CRASH] Máy chủ FastAPI dừng bất ngờ: {e}\n{err_tb}")
        try:
            log_event("CRITICAL", f"[SERVER CRASH] Máy chủ FastAPI dừng bất ngờ: {e}", details=err_tb)
        except Exception:
            pass

def install_crash_and_exit_hooks():
    """Ghi nhận mọi lỗi crash không bắt được (MainThread & Background Threads) và sự kiện thoát tiến trình."""
    def _main_excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logger.critical(f"[UNHANDLED CRASH] Lỗi nghiêm trọng trên MainThread: {exc_value}\n{tb_str}")
        try:
            log_event("CRITICAL", f"[UNHANDLED CRASH] MainThread: {exc_value}", details=tb_str)
        except Exception:
            pass

    def _thread_excepthook(args):
        tb_str = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        t_name = getattr(args.thread, "name", "UnknownThread")
        logger.error(f"[THREAD CRASH] Luồng '{t_name}' gặp lỗi chưa xử lý: {args.exc_value}\n{tb_str}")
        try:
            log_event("ERROR", f"[THREAD CRASH] Luồng '{t_name}': {args.exc_value}", details=tb_str)
        except Exception:
            pass

    def _on_process_exit():
        try:
            from backend.modules.tray_manager import is_user_exiting
            user_exit = is_user_exiting()
        except Exception:
            user_exit = False
        msg = f"[SYSTEM EXIT] Tiến trình ClipFlow kết thúc (chủ động từ người dùng: {user_exit})."
        logger.info(msg)
        try:
            log_event("INFO" if user_exit else "WARNING", msg)
        except Exception:
            pass

    sys.excepthook = _main_excepthook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_excepthook
    atexit.register(_on_process_exit)

def apply_native_window_icon(window_title: str):
    """Gán icon thương hiệu ClipFlow vào thanh tiêu đề Native Window (thay thế icon Python)"""
    if sys.platform != "win32":
        return
    import ctypes
    from backend.config import APP_ICON_PATH, BASE_DIR

    icon_paths = [
        str(APP_ICON_PATH),
        str(BASE_DIR / "logo" / "app-logo.ico"),
        os.path.abspath(os.path.join(os.path.dirname(__file__), "logo", "app-logo.ico")),
    ]
    icon_file = next((p for p in icon_paths if os.path.isfile(p)), None)
    if not icon_file:
        return

    WM_SETICON = 0x0080
    ICON_SMALL = 0
    ICON_BIG = 1
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x00000010
    LR_DEFAULTSIZE = 0x00000040

    user32 = ctypes.windll.user32
    h_icon = user32.LoadImageW(None, icon_file, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
    if not h_icon:
        return

    def _apply():
        for _ in range(40):
            time.sleep(0.15)
            hwnd = user32.FindWindowW(None, window_title)
            if hwnd:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, h_icon)
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, h_icon)
                break

    threading.Thread(target=_apply, daemon=True).start()

def find_app_window() -> int:
    """Tìm HWND của cửa sổ ClipFlow (kể cả khi đang bị ẩn trong System Tray)"""
    if sys.platform != "win32":
        return 0
    import ctypes
    user32 = ctypes.windll.user32
    found_hwnd = [0]

    def enum_cb(hwnd, lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buff = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buff, length + 1)
            if "ClipFlow" in buff.value or "ShortsStack" in buff.value or "ShortsFarm" in buff.value or "TikTok Auto Farm" in buff.value:
                found_hwnd[0] = hwnd
                return False  # Dừng quét khi đã tìm thấy
        return True

    ENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows(ENUMPROC(enum_cb), 0)
    return found_hwnd[0]

def acquire_single_instance_lock() -> bool:
    """
    Đảm bảo chỉ có DUY NHẤT 1 instance ClipFlow chạy cùng lúc trên Windows.
    - Nếu đã có cửa sổ Desktop App đang mở: đưa cửa sổ lên trước và kích hoạt.
    - Nếu phát hiện tiến trình ngầm cũ không có cửa sổ Desktop (hoặc port bị giữ):
      tự động giải phóng tiến trình cũ để cửa sổ Desktop App mới mở lên cho người dùng,
      tuyệt đối KHÔNG mở tràn sang trình duyệt web.
    """
    if sys.platform != "win32":
        return True
    import ctypes
    mutex_name = "Global\\ClipFlow_App_Mutex"
    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        hwnd = find_app_window()
        if hwnd:
            print("[INSTANCE] Cửa sổ Desktop App đã mở sẵn. Đang đưa lên màn hình...")
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
            user32.SetForegroundWindow(hwnd)
            return False
        else:
            # Kiểm tra xem backend FastAPI có đang chạy ngầm bình thường không (ví dụ chế độ headless/fallback)
            import urllib.request
            try:
                req = urllib.request.Request(f"http://{SERVER_HOST}:{SERVER_PORT}/api/dashboard/stats", headers={"User-Agent": "ClipFlow-InstanceCheck"})
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    if resp.status < 500:
                        print("[INSTANCE] ClipFlow đang chạy ngầm ổn định. Đang mở giao diện trên trình duyệt...")
                        webbrowser.open(f"http://{SERVER_HOST}:{SERVER_PORT}")
                        return False
            except Exception:
                pass
            print("[INSTANCE] Phát hiện tiến trình cũ bị treo không phản hồi. Đang giải phóng để mở Desktop App...")
            logger.warning("[INSTANCE] Giải phóng tiến trình cũ không phản hồi trên cổng %s", SERVER_PORT)
            kernel32.CloseHandle(handle)
            kill_process_on_port(SERVER_PORT)
            time.sleep(0.6)
            handle = kernel32.CreateMutexW(None, False, mutex_name)

    globals()["_single_instance_mutex"] = handle
    return True

if __name__ == "__main__":
    if not acquire_single_instance_lock():
        sys.exit(0)
    init_db()
    install_crash_and_exit_hooks()
    log_event("INFO", "Khởi động ứng dụng Desktop ClipFlow...")

    # Giải phóng port nếu bị kẹt từ phiên trước
    if is_port_in_use(SERVER_PORT, SERVER_HOST):
        print(f"[PORT] Cổng {SERVER_PORT} đang bận, đang tự động giải phóng...")
        kill_process_on_port(SERVER_PORT)

    # Khởi động bộ lập lịch chạy ngầm theo cấu hình đã lưu
    from backend.scheduler import scheduler
    from backend.database import get_connection
    scheduler.load_settings()
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'scheduler_running'")
        row = cursor.fetchone()
        conn.close()
        should_run = (row[0] == "1") if row else True
    except Exception:
        should_run = True

    if should_run:
        scheduler.start()
        print("[SCHEDULER] Auto-Pilot da khoi dong tu dong.")
    else:
        scheduler.stop()
        print("[SCHEDULER] Auto-Pilot dang o trang thai TAM DUNG theo cau hinh nguoi dung.")

    # Khởi chạy server FastAPI trong background thread
    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()

    dashboard_url = f"http://{SERVER_HOST}:{SERVER_PORT}"

    # Chờ máy chủ FastAPI thực sự phản hồi HTTP trước khi mở giao diện WebView2 (tránh lỗi 127.0.0.1 refused to connect)
    def wait_for_http_ready(url: str, timeout: float = 30.0) -> bool:
        import urllib.request
        start = time.time()
        while time.time() - start < timeout:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "ClipFlow-HealthCheck"})
                with urllib.request.urlopen(req, timeout=1.0) as resp:
                    if resp.status < 500:
                        return True
            except Exception:
                pass
            time.sleep(0.2)
        return False

    server_ready = wait_for_http_ready(dashboard_url, timeout=30.0)
    if not server_ready:
        print(f"[WARN] Server FastAPI mất quá 30s để phản hồi HTTP trên {dashboard_url}.")
    else:
        # Buffer ngắn đảm bảo engine ASGI đã hoàn tất mount router
        time.sleep(0.3)

    print(f"\n=======================================================")
    print(f"🚀 CLIPFLOW & AI ENGINE ĐANG CHẠY TẠI:")
    print(f"👉 {dashboard_url}")
    print(f"=======================================================\n")

    # Kiểm tra cờ khởi động ẩn vào Khay Hệ Thống (ví dụ khi Windows tự mở máy)
    is_minimized_boot = "--minimized" in sys.argv or "--tray" in sys.argv

    # Khởi tạo System Tray Icon (chạy độc lập trên background thread)
    from backend.modules.tray_manager import setup_tray, is_user_exiting

    # Chạy giao diện Desktop trên Main Thread (Bắt buộc cho Windows GUI)
    webview_started_ok = False
    if webview:
        try:
            window_title = "ClipFlow & AI Video Engine"
            window = webview.create_window(
                window_title,
                dashboard_url,
                width=1380,
                height=860,
                min_size=(1024, 700),
                hidden=is_minimized_boot,
                maximized=not is_minimized_boot
            )
            # Kết nối cửa sổ với System Tray
            setup_tray(window)
            apply_native_window_icon(window_title)
            if is_minimized_boot:
                print("🔒 [BOOT] Khởi động ngầm thành công. Ứng dụng đang chạy trong Khay Hệ Thống.")
            webview_started_ok = True
            webview.start()
            if is_user_exiting():
                sys.exit(0)
            log_event("WARNING", "⚠️ [WATCHDOG] Cửa sổ WebView đã đóng bất ngờ (không phải do người dùng bấm Thoát). Hệ thống tự động chuyển sang chế độ chạy ngầm (System Tray + Scheduler vẫn hoạt động bình thường)!")
        except Exception as e:
            err_tb = traceback.format_exc()
            print(f"[UI] Không thể mở/duy trì pywebview window: {e}. Đang chuyển sang chạy ngầm...")
            log_event("ERROR", f"[UI CRASH] Lỗi cửa sổ pywebview: {e}", details=err_tb)

    # Fallback / Keep-Alive: Giữ main thread sống để FastAPI, Scheduler và System Tray chạy 24/7
    setup_tray(window=None)
    if not webview_started_ok and not is_minimized_boot:
        webbrowser.open(dashboard_url)
    try:
        while not is_user_exiting():
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[STOP] Đã dừng ứng dụng.")


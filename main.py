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
import subprocess
from backend.config import SERVER_HOST, SERVER_PORT
from backend.database import init_db, log_event
from backend.logger import get_logger

logger = get_logger("main")

def install_silent_subprocess_guard():
    """
    Ngăn chặn triệt để tình trạng Windows Terminal / CMD nháy cửa sổ đen khi app GUI (console=False)
    gọi các tiến trình con (ffmpeg, ffprobe, node, playwright, yt-dlp...).
    Tự động gán CREATE_NO_WINDOW cho mọi subprocess.Popen (bao gồm cả thư viện bên thứ 3 và asyncio)
    trừ các tiến trình GUI thực thụ như GPMLogin.exe.
    """
    if sys.platform != "win32":
        return
    if getattr(subprocess.Popen.__init__, "_clipflow_silent_wrapped", False):
        return

    orig_init = subprocess.Popen.__init__
    CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
    DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    SKIP_GUI_EXES = ("gpmlogin.exe", "clipflow.exe")

    def _silent_popen_init(self, *pos_args, **kwargs):
        try:
            cmd_arg = pos_args[0] if pos_args else kwargs.get("args")
            first_cmd = ""
            if isinstance(cmd_arg, (list, tuple)) and cmd_arg:
                first_cmd = str(cmd_arg[0])
            elif isinstance(cmd_arg, (str, os.PathLike)):
                first_cmd = str(cmd_arg).strip().split()[0].strip('"').strip("'")
            exe_base = os.path.basename(first_cmd).lower()

            if exe_base not in SKIP_GUI_EXES:
                if len(pos_args) >= 14:
                    cflags = pos_args[13] or 0
                    if not (cflags & (CREATE_NO_WINDOW | CREATE_NEW_CONSOLE | DETACHED_PROCESS)):
                        pos_list = list(pos_args)
                        pos_list[13] = cflags | CREATE_NO_WINDOW
                        pos_args = tuple(pos_list)
                else:
                    cflags = kwargs.get("creationflags", 0) or 0
                    if not (cflags & (CREATE_NO_WINDOW | CREATE_NEW_CONSOLE | DETACHED_PROCESS)):
                        kwargs["creationflags"] = cflags | CREATE_NO_WINDOW
        except Exception:
            pass
        return orig_init(self, *pos_args, **kwargs)

    _silent_popen_init._clipflow_silent_wrapped = True
    subprocess.Popen.__init__ = _silent_popen_init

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

def is_clipflow_alive(timeout: float = 2.5) -> bool:
    """Kiểm tra máy chủ ClipFlow có đang hoạt động bình thường trên cổng chỉ định hay không."""
    import urllib.request
    urls = [
        f"http://{SERVER_HOST}:{SERVER_PORT}/api/health",
        f"http://127.0.0.1:{SERVER_PORT}/api/health",
        f"http://localhost:{SERVER_PORT}/api/health"
    ]
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ClipFlow-HealthCheck"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status < 500:
                    return True
        except Exception:
            pass
    return False

def prevent_windows_sleep():
    """
    Giữ máy không Sleep/Standby trong lúc Auto-Pilot chạy.
    Không dùng ES_AWAYMODE_REQUIRED: cờ đó tắt màn hình và khiến Windows trông như đã Suspend,
    đôi khi driver GPU không thức dậy được (desktop đen, app đóng).
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED

        def _apply():
            ctypes.windll.kernel32.SetThreadExecutionState(flags)

        _apply()

        def _keepalive():
            while True:
                time.sleep(30)
                try:
                    _apply()
                except Exception:
                    break

        threading.Thread(target=_keepalive, name="PowerKeepAlive", daemon=True).start()
        logger.info("[POWER] Đã bật chống Sleep (không Away Mode, màn hình không bị tắt bởi app).")
    except Exception as e:
        logger.warning(f"[POWER] Không thể thiết lập SetThreadExecutionState: {e}")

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
            if sys.platform == "win32":
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)  # ES_CONTINUOUS
        except Exception:
            pass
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

    # Đăng ký C-level Exit Handler với Windows (SetConsoleCtrlHandler)
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            CTRL_NAMES = {
                0: "CTRL_C_EVENT (Tín hiệu bàn phím Ctrl+C)",
                1: "CTRL_BREAK_EVENT (Tín hiệu Ctrl+Break)",
                2: "CTRL_CLOSE_EVENT (Cửa sổ đóng hoặc nhận lệnh tắt process)",
                5: "CTRL_LOGOFF_EVENT (Tài khoản Windows đăng xuất)",
                6: "CTRL_SHUTDOWN_EVENT (Windows đang tắt máy)",
            }
            PHANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
            def _win_ctrl_handler(ctrl_type):
                evt_name = CTRL_NAMES.get(ctrl_type, f"CTRL_EVENT_{ctrl_type}")
                msg = f"🛑 [WINDOWS C-SIGNAL] Tiến trình nhận tín hiệu tắt từ hệ điều hành: {evt_name} (mã: {ctrl_type})"
                logger.critical(msg)
                try:
                    log_event("CRITICAL", msg)
                except Exception:
                    pass
                for h in getattr(logger, "handlers", []):
                    try:
                        h.flush()
                    except Exception:
                        pass
                return False  # Cho phép Windows tiến hành tắt process chuẩn

            globals()["_win_ctrl_handler_ref"] = PHANDLER(_win_ctrl_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(globals()["_win_ctrl_handler_ref"], True)
            logger.info("[INIT] Đã kích hoạt C-level Exit Handler (SetConsoleCtrlHandler).")
        except Exception as e:
            logger.warning(f"[INIT] Không thể kích hoạt SetConsoleCtrlHandler: {e}")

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
    - Nếu tiến trình cũ đang chạy ngầm trong System Tray hoặc chạy nền:
      Kích hoạt cửa sổ lên màn hình hoặc mở trình duyệt hiển thị Dashboard,
      sau đó bản mới tự động thoát êm dịu (sys.exit(0)).
    - TUYỆT ĐỐI KHÔNG DÙNG taskkill /F tự tiện để bảo vệ an toàn các tác vụ upload video đang chạy ngầm.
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
            print("[INSTANCE] Cửa sổ Desktop App đã mở sẵn. Đang kích hoạt hiển thị lên màn hình...")
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
            user32.SetForegroundWindow(hwnd)
            return False

        # Cửa sổ không hiển thị trên màn hình: Kiểm tra xem backend ClipFlow có đang chạy ngầm không
        if is_clipflow_alive(timeout=3.0):
            print("[INSTANCE] ClipFlow đang chạy ngầm ổn định trong System Tray. Đang mở Bảng Điều Khiển...")
            webbrowser.open(f"http://{SERVER_HOST}:{SERVER_PORT}")
            return False

        # Thử lại lần 2 sau 1 giây (phòng trường hợp server đang bận commit database / đóng browser)
        time.sleep(1.0)
        if is_clipflow_alive(timeout=3.0):
            print("[INSTANCE] ClipFlow đang chạy ngầm ổn định trong System Tray. Đang mở Bảng Điều Khiển...")
            webbrowser.open(f"http://{SERVER_HOST}:{SERVER_PORT}")
            return False

        # Nếu Mutex còn nhưng cổng trống hoàn toàn -> có thể phiên trước bị tắt đột ngột, an toàn để chạy tiếp
        if not is_port_in_use(SERVER_PORT, SERVER_HOST):
            print("[INSTANCE] Cổng máy chủ trống. Tiến hành tiếp tục khởi chạy...")
            globals()["_single_instance_mutex"] = handle
            return True

        # Cổng bị chiếm nhưng không phải ClipFlow API và không phản hồi sau 2 lần thử -> giải phóng cổng kẹt
        print(f"[INSTANCE] Cổng {SERVER_PORT} đang bị tiến trình khác chiếm giữ không phản hồi. Đang giải phóng...")
        logger.warning("[INSTANCE] Giải phóng cổng %s bị chiếm giữ không phản hồi", SERVER_PORT)
        kernel32.CloseHandle(handle)
        kill_process_on_port(SERVER_PORT)
        time.sleep(0.8)
        handle = kernel32.CreateMutexW(None, False, mutex_name)

    globals()["_single_instance_mutex"] = handle
    return True

if __name__ == "__main__":
    install_silent_subprocess_guard()
    if not acquire_single_instance_lock():
        sys.exit(0)
    prevent_windows_sleep()
    init_db()
    install_crash_and_exit_hooks()
    log_event("INFO", "Khởi động ứng dụng Desktop ClipFlow...")

    # Giải phóng port nếu bị kẹt từ phiên trước bởi tiến trình lạ
    if is_port_in_use(SERVER_PORT, SERVER_HOST):
        if is_clipflow_alive(timeout=1.5):
            print("[PORT] ClipFlow backend đã đang chạy trên cổng này. Đang mở giao diện...")
            webbrowser.open(f"http://{SERVER_HOST}:{SERVER_PORT}")
            sys.exit(0)
        else:
            print(f"[PORT] Cổng {SERVER_PORT} đang bận bởi tiến trình không phản hồi, đang tự động giải phóng...")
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
        # Keep the shell window off the GPU that ffmpeg NVENC and antidetect browsers are using.
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--disable-gpu")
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


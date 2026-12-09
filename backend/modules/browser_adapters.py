import os
import time
import socket
import threading
from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional
from backend.database import log_event
from backend.logger import get_logger

logger = get_logger("browser_adapters")

class BaseBrowserAdapter(ABC):
    """Lớp cơ sở trừu tượng cho trình duyệt Antidetect"""
    
    @abstractmethod
    def check_health(self) -> Dict[str, Any]:
        """Kiểm tra ứng dụng có đang chạy trên máy tính không"""
        pass

    @abstractmethod
    def list_profiles(self) -> List[Dict[str, Any]]:
        """Lấy danh sách tất cả các profiles"""
        pass

    @abstractmethod
    def start_profile(self, profile_id: str, invisible: Optional[bool] = None, grid_slot: Optional[int] = None) -> Optional[str]:
        """
        Khởi động profile và trả về chuỗi kết nối CDP 
        (dạng '127.0.0.1:port' hoặc 'ws://...') cho Playwright kết nối
        """
        pass

    @abstractmethod
    def stop_profile(self, profile_id: str) -> bool:
        """Đóng profile"""
        pass


class GPMAdapter(BaseBrowserAdapter):
    """Adapter tích hợp duy nhất: GPMLogin App"""
    def __init__(self):
        from backend.modules.gpm_client import gpm_client
        self.client = gpm_client

    def check_health(self) -> Dict[str, Any]:
        h = self.client.check_health()
        return {
            "browser": "gpm",
            "name": "GPMLogin",
            "running": h.get("running", False),
            "profile_count": h.get("profile_count", 0),
            "message": h.get("message", "")
        }

    def list_profiles(self) -> List[Dict[str, Any]]:
        return self.client.get_profiles()

    def start_profile(self, profile_id: str, invisible: Optional[bool] = None, grid_slot: Optional[int] = None) -> Optional[str]:
        return self.client.start_profile(profile_id, invisible=invisible, grid_slot=grid_slot)

    def stop_profile(self, profile_id: str) -> bool:
        return self.client.stop_profile(profile_id)


class UnifiedBrowserManager:
    """
    Bộ quản lý tập trung trình duyệt GPMLogin App.
    """
    def __init__(self):
        self.adapters: Dict[str, BaseBrowserAdapter] = {
            "gpm": GPMAdapter(),
        }

    def get_active_browser(self) -> str:
        return "gpm"

    @property
    def active_browser(self) -> str:
        return "gpm"

    def get_active_adapter(self) -> Optional[BaseBrowserAdapter]:
        return self.adapters.get("gpm")

    def set_active_browser(self, browser_type: str) -> bool:
        return True

    def get_adapter(self, browser_type: str = "gpm") -> Optional[BaseBrowserAdapter]:
        return self.adapters.get("gpm")

    def scan_all_browsers(self) -> List[Dict[str, Any]]:
        """Trả về trạng thái của GPMLogin App"""
        adapter = self.adapters["gpm"]
        try:
            status = adapter.check_health()
            status["is_selected"] = True
            return [status]
        except Exception as e:
            return [{
                "browser": "gpm",
                "running": False,
                "profile_count": 0,
                "is_selected": True,
                "message": str(e)
            }]

    def get_selected_profiles(self) -> List[Dict[str, Any]]:
        """Lấy danh sách profiles từ GPMLogin App"""
        adapter = self.adapters.get("gpm")
        if adapter:
            try:
                profiles = adapter.list_profiles()
                for p in profiles:
                    p["browser_type"] = "gpm"
                return profiles
            except Exception as e:
                logger.error(f"Lỗi lấy profile GPMLogin: {e}")
        return []

    def get_all_profiles(self) -> List[Dict[str, Any]]:
        return self.get_selected_profiles()

    def start_profile(self, profile_id: str, browser_type: Optional[str] = None, invisible: Optional[bool] = None, grid_slot: Optional[int] = None) -> Optional[str]:
        adapter = self.get_adapter("gpm")
        return adapter.start_profile(profile_id, invisible=invisible, grid_slot=grid_slot) if adapter else None

    def stop_profile(self, profile_id: str, browser_type: Optional[str] = None) -> bool:
        adapter = self.get_adapter("gpm")
        return adapter.stop_profile(profile_id) if adapter else False

browser_manager = UnifiedBrowserManager()


def normalize_cdp_target(remote_address: str) -> str:
    """Chuẩn hóa chuỗi địa chỉ debug CDP thành ws:// hoặc http://"""
    addr = (remote_address or "").strip()
    if addr.startswith("ws://") or addr.startswith("http://") or addr.startswith("https://"):
        return addr
    return f"http://{addr}"


def _wait_for_cdp_port_ready(
    cdp_target: str,
    wait_seconds: float = 12.0,
    should_abort=None,
) -> bool:
    """Chờ cổng DevTools (/json/version) của Chrome sẵn sàng trước khi Playwright gọi connect_over_cdp."""
    if not cdp_target or not cdp_target.startswith("http"):
        return True
    import requests
    url = f"{cdp_target.rstrip('/')}/json/version"
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        if should_abort is not None and should_abort():
            raise InterruptedError("CDP port readiness wait aborted")
        try:
            resp = requests.get(url, timeout=1.5)
            if resp.status_code == 200:
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.4)


def connect_over_cdp_resilient(
    playwright_instance,
    remote_address: str,
    profile_id: Optional[str] = None,
    adapter=None,
    restart_fn=None,
    timeout_ms: int = 25000,
    max_attempts: int = 3,
    allow_restart: bool = True,
    should_abort=None,
    port_wait_seconds: float = 12.0,
):
    """
    Kết nối Playwright tới Chrome CDP với cơ chế chờ cổng DevTools sẵn sàng,
    timeout ngắn (mặc định 25s thay vì 180s) và tự động khởi động lại trình duyệt
    nếu Chrome bị treo handshake CDP hoặc chết cổng (ECONNREFUSED).
    """
    cdp_target = normalize_cdp_target(remote_address)
    restarted = False

    for attempt in range(1, max(1, max_attempts) + 1):
        if should_abort is not None and should_abort():
            raise InterruptedError(f"CDP connect aborted for profile {profile_id}")
        _wait_for_cdp_port_ready(cdp_target, wait_seconds=port_wait_seconds, should_abort=should_abort)
        try:
            return playwright_instance.chromium.connect_over_cdp(cdp_target, timeout=timeout_ms)
        except Exception as cdp_err:
            if should_abort is not None and should_abort():
                raise InterruptedError(f"CDP connect aborted for profile {profile_id}") from cdp_err
            err_l = str(cdp_err).lower()
            is_timeout = "timeout" in err_l
            is_conn_refused = ("econnrefused" in err_l) or ("connection refused" in err_l)
            if attempt >= max_attempts:
                raise cdp_err

            if (is_timeout or is_conn_refused) and allow_restart and profile_id and not restarted:
                restarted = True
                reason = "chưa mở cổng debug (ECONNREFUSED)" if is_conn_refused else f"bị treo quá {timeout_ms // 1000}s"
                log_event(
                    "WARNING",
                    f"⚠️ [CDP] Kết nối CDP tới profile {profile_id} {reason}. Đang tự động khởi động lại trình duyệt để phục hồi...",
                )
                try:
                    new_addr = None
                    if restart_fn is not None:
                        new_addr = restart_fn()
                    else:
                        target_mgr = adapter if adapter is not None else browser_manager
                        target_mgr.stop_profile(profile_id)
                        time.sleep(2.0)
                        if should_abort is not None and should_abort():
                            raise InterruptedError(f"CDP connect aborted before restart for profile {profile_id}")
                        new_addr = target_mgr.start_profile(profile_id)
                    if should_abort is not None and should_abort():
                        raise InterruptedError(f"CDP connect aborted after restart for profile {profile_id}")
                    if new_addr:
                        cdp_target = normalize_cdp_target(new_addr)
                        continue
                except InterruptedError:
                    raise
                except Exception as restart_err:
                    logger.warning(f"[CDP] Không thể khởi động lại profile {profile_id}: {restart_err}")

            time.sleep(1.5)

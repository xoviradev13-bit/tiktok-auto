"""Native fast folder picker for ClipFlow (in-process Win32 COM IFileOpenDialog)."""

import ctypes
import os
import subprocess
import sys
import threading
from ctypes import wintypes
from typing import Optional, Tuple

from backend.logger import get_logger

logger = get_logger("folder_picker")

DEFAULT_PICKER_TITLE = "Chọn thư mục lưu trữ video ClipFlow"

# Win32 COM & Shell constants
_COINIT_APARTMENTTHREADED = 0x2
_COINIT_DISABLE_OLE1DDE = 0x4
_CLSCTX_INPROC_SERVER = 0x1
_FOS_NOCHANGEDIR = 0x00000008
_FOS_PICKFOLDERS = 0x00000020
_FOS_FORCEFILESYSTEM = 0x00000040
_FOS_PATHMUSTEXIST = 0x00000800
_FOS_FILEMUSTEXIST = 0x00001000
_SIGDN_FILESYSPATH = 0x80058000
_HR_ERROR_CANCELLED = 0x800704C7

_CLSID_FILE_OPEN_DIALOG_STR = "{DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7}"
_IID_IFILE_OPEN_DIALOG_STR = "{d57c7288-d4ad-4768-be02-9d969532d960}"
_IID_ISHELL_ITEM_STR = "{43826d1e-e718-42ee-bc55-a1e261c37bfe}"


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


def _vcall(ptr: ctypes.c_void_p, idx: int, restype, *argtypes):
    """Return a bound ctypes Win32 COM method for the given vtable slot."""
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return fn_type(vtable[idx])


def _release_com(ptr: Optional[ctypes.c_void_p]) -> None:
    """Safely release a non-null COM interface pointer."""
    if ptr and ptr.value:
        try:
            _vcall(ptr, 2, ctypes.c_ulong)(ptr)
        except Exception:
            pass


def resolve_initial_dir(initial_dir: Optional[str]) -> str:
    """Resolve an optional folder path to an existing normalized directory path.

    Expands environment variables and user home, converts slashes, and walks up
    parent directories if a nonexistent child path was provided.
    """
    if not initial_dir or not isinstance(initial_dir, str):
        return ""

    raw = initial_dir.strip().strip('"').strip("'")
    if not raw:
        return ""

    expanded = os.path.expanduser(os.path.expandvars(raw))
    # Reject unexpanded Windows env placeholders like %UNKNOWN_VAR%
    if "%" in expanded:
        return ""

    candidate = os.path.abspath(os.path.normpath(expanded))
    for _ in range(6):
        if os.path.isdir(candidate):
            return candidate
        parent = os.path.dirname(candidate)
        if not parent or parent == candidate:
            break
        candidate = parent
    return ""


def _prepare_win32_com_dialog(
    ole32,
    shell32,
    title: str,
    initial_dir: str,
) -> ctypes.c_void_p:
    """Instantiate and configure IFileOpenDialog for folder picking."""
    clsid_dlg = _GUID()
    iid_dlg = _GUID()
    iid_item = _GUID()

    if ole32.CLSIDFromString(_CLSID_FILE_OPEN_DIALOG_STR, ctypes.byref(clsid_dlg)) != 0:
        raise OSError("CLSIDFromString failed for CLSID_FileOpenDialog")
    if ole32.IIDFromString(_IID_IFILE_OPEN_DIALOG_STR, ctypes.byref(iid_dlg)) != 0:
        raise OSError("IIDFromString failed for IID_IFileOpenDialog")
    if ole32.IIDFromString(_IID_ISHELL_ITEM_STR, ctypes.byref(iid_item)) != 0:
        raise OSError("IIDFromString failed for IID_IShellItem")

    dlg = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(clsid_dlg),
        None,
        _CLSCTX_INPROC_SERVER,
        ctypes.byref(iid_dlg),
        ctypes.byref(dlg),
    )
    if hr != 0 or not dlg.value:
        raise OSError(f"CoCreateInstance failed: hr=0x{hr & 0xFFFFFFFF:08X}")

    try:
        opts = wintypes.DWORD()
        hr_opts = _vcall(dlg, 10, ctypes.c_int32, ctypes.POINTER(wintypes.DWORD))(
            dlg, ctypes.byref(opts)
        )
        base_opts = opts.value if hr_opts == 0 else 0
        new_opts = (
            (base_opts & ~_FOS_FILEMUSTEXIST)
            | _FOS_PICKFOLDERS
            | _FOS_FORCEFILESYSTEM
            | _FOS_NOCHANGEDIR
            | _FOS_PATHMUSTEXIST
        )
        hr_set = _vcall(dlg, 9, ctypes.c_int32, wintypes.DWORD)(dlg, new_opts)
        if hr_set != 0:
            raise OSError(f"IFileDialog::SetOptions failed: hr=0x{hr_set & 0xFFFFFFFF:08X}")

        if title:
            _vcall(dlg, 17, ctypes.c_int32, wintypes.LPCWSTR)(dlg, title)

        resolved_dir = resolve_initial_dir(initial_dir)
        if resolved_dir:
            psi = ctypes.c_void_p()
            hr_item = shell32.SHCreateItemFromParsingName(
                resolved_dir, None, ctypes.byref(iid_item), ctypes.byref(psi)
            )
            if hr_item == 0 and psi.value:
                try:
                    _vcall(dlg, 12, ctypes.c_int32, ctypes.c_void_p)(dlg, psi)
                finally:
                    _release_com(psi)
        return dlg
    except Exception:
        _release_com(dlg)
        raise


def _run_win32_com_dialog_on_thread(
    title: str,
    initial_dir: str,
    owner_hwnd: int,
    show_dialog: bool = True,
) -> Tuple[str, bool]:
    """Run IFileOpenDialog inside the current thread's STA COM apartment."""
    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_int32
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CLSIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_GUID)]
    ole32.CLSIDFromString.restype = ctypes.c_int32
    ole32.IIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_GUID)]
    ole32.IIDFromString.restype = ctypes.c_int32
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_int32
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_int32

    hr_init = ole32.CoInitializeEx(
        None, _COINIT_APARTMENTTHREADED | _COINIT_DISABLE_OLE1DDE
    )
    should_uninit = hr_init in (0, 1)
    if hr_init < 0 and (hr_init & 0xFFFFFFFF) != 0x80010106:  # RPC_E_CHANGED_MODE
        raise OSError(f"CoInitializeEx failed: hr=0x{hr_init & 0xFFFFFFFF:08X}")

    dlg = None
    try:
        dlg = _prepare_win32_com_dialog(ole32, shell32, title, initial_dir)
        if not show_dialog:
            psi_out = ctypes.c_void_p()
            hr_get = _vcall(dlg, 13, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p))(
                dlg, ctypes.byref(psi_out)
            )
            if hr_get == 0 and psi_out.value:
                try:
                    name_ptr = wintypes.LPWSTR()
                    hr_name = _vcall(
                        psi_out,
                        5,
                        ctypes.c_int32,
                        wintypes.DWORD,
                        ctypes.POINTER(wintypes.LPWSTR),
                    )(psi_out, _SIGDN_FILESYSPATH, ctypes.byref(name_ptr))
                    if hr_name == 0 and name_ptr.value:
                        try:
                            return name_ptr.value, True
                        finally:
                            ole32.CoTaskMemFree(name_ptr)
                finally:
                    _release_com(psi_out)
            return "", True

        hr_show = _vcall(dlg, 3, ctypes.c_int32, wintypes.HWND)(dlg, owner_hwnd or 0)
        if hr_show == 0:
            psi_res = ctypes.c_void_p()
            hr_res = _vcall(dlg, 20, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p))(
                dlg, ctypes.byref(psi_res)
            )
            if hr_res != 0 or not psi_res.value:
                return "", False
            try:
                name_ptr = wintypes.LPWSTR()
                hr_name = _vcall(
                    psi_res,
                    5,
                    ctypes.c_int32,
                    wintypes.DWORD,
                    ctypes.POINTER(wintypes.LPWSTR),
                )(psi_res, _SIGDN_FILESYSPATH, ctypes.byref(name_ptr))
                if hr_name == 0 and name_ptr.value:
                    try:
                        return str(name_ptr.value), True
                    finally:
                        ole32.CoTaskMemFree(name_ptr)
                return "", False
            finally:
                _release_com(psi_res)

        if (hr_show & 0xFFFFFFFF) == _HR_ERROR_CANCELLED:
            return "", True

        logger.warning(
            "IFileOpenDialog::Show returned unexpected HRESULT 0x%08X",
            hr_show & 0xFFFFFFFF,
        )
        return "", False
    finally:
        _release_com(dlg)
        if should_uninit:
            ole32.CoUninitialize()


def pick_folder_win32_com(
    title: str = DEFAULT_PICKER_TITLE,
    initial_dir: Optional[str] = None,
    timeout: float = 300.0,
    show_dialog: bool = True,
) -> Tuple[str, bool]:
    """Show the modern Win32 COM folder picker on a fresh STA thread.

    Returns ``(selected_path, handled)`` where ``handled=True`` covers both
    selection and explicit user cancellation so callers only fall back on error.
    """
    if sys.platform != "win32":
        return "", False

    owner_hwnd = 0
    if show_dialog:
        try:
            user32 = ctypes.WinDLL("user32")
            user32.GetForegroundWindow.argtypes = []
            user32.GetForegroundWindow.restype = wintypes.HWND
            owner_hwnd = int(user32.GetForegroundWindow() or 0)
        except Exception:
            owner_hwnd = 0

    result: dict = {"path": "", "handled": False, "error": None}
    resolved = resolve_initial_dir(initial_dir)

    def _worker():
        try:
            path, handled = _run_win32_com_dialog_on_thread(
                title=title,
                initial_dir=resolved,
                owner_hwnd=owner_hwnd,
                show_dialog=show_dialog,
            )
            result["path"] = path
            result["handled"] = handled
        except Exception as exc:
            result["error"] = exc

    t = threading.Thread(target=_worker, daemon=True, name="ClipFlowFolderPickerSTA")
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        logger.warning("Win32 COM folder picker timed out after %.1fs", timeout)
        return "", True
    if result["error"] is not None:
        logger.warning("Win32 COM folder picker error: %s", result["error"])
        return "", False
    return result["path"], bool(result["handled"])


def _pick_folder_powershell(
    title: str = DEFAULT_PICKER_TITLE,
    initial_dir: Optional[str] = None,
    timeout: float = 300.0,
) -> str:
    """Emergency PowerShell FolderBrowserDialog fallback if COM init fails."""
    resolved = resolve_initial_dir(initial_dir)
    escaped_dir = resolved.replace("'", "''")
    escaped_title = (title or DEFAULT_PICKER_TITLE).replace("'", "''")
    selected_path_stmt = f"$dlg.SelectedPath = '{escaped_dir}'; " if escaped_dir else ""
    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.TopMost = $true; "
        "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
        f"$dlg.Description = '{escaped_title}'; "
        "$dlg.UseDescriptionForTitle = $true; "
        "$dlg.ShowNewFolderButton = $true; "
        f"{selected_path_stmt}"
        "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { "
        "Write-Output $dlg.SelectedPath }; "
        "$owner.Dispose()"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (res.stdout or "").strip()
        if out:
            return out.splitlines()[-1].strip()
    except Exception as exc:
        logger.warning("PowerShell FolderBrowserDialog fallback error: %s", exc)
    return ""


def _pick_folder_tk(
    title: str = DEFAULT_PICKER_TITLE,
    initial_dir: Optional[str] = None,
    timeout: float = 300.0,
) -> str:
    """Non-Windows tkinter askdirectory fallback."""
    selected = ""
    resolved = resolve_initial_dir(initial_dir)

    def _ask():
        nonlocal selected
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            root.focus_force()
            kwargs = {"title": title or DEFAULT_PICKER_TITLE, "mustexist": False}
            if resolved:
                kwargs["initialdir"] = resolved
            path = filedialog.askdirectory(**kwargs)
            root.destroy()
            if path:
                selected = path
        except Exception:
            pass

    t = threading.Thread(target=_ask, daemon=True)
    t.start()
    t.join(timeout=timeout)
    return selected


def pick_folder(
    title: str = DEFAULT_PICKER_TITLE,
    initial_dir: Optional[str] = None,
    timeout: float = 300.0,
) -> str:
    """Open the fastest native folder picker available on the current OS."""
    if sys.platform == "win32":
        selected_path, handled = pick_folder_win32_com(
            title=title,
            initial_dir=initial_dir,
            timeout=timeout,
        )
        if handled:
            return selected_path
        return _pick_folder_powershell(
            title=title,
            initial_dir=initial_dir,
            timeout=timeout,
        )

    return _pick_folder_tk(title=title, initial_dir=initial_dir, timeout=timeout)

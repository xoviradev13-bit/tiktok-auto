#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OMOCaptcha Solver Client
Compatible with OMOCaptcha API v2 (https://api.omocaptcha.com/v2)
Supports:
- TiktokSliderWebTask (TikTok drag puzzle)
- TiktokRotateWebTask (TikTok image rotation)
- Tiktok3DSelectObjectWebTask / TiktokSelectObjectWebTask
"""

import os
import json
import time
import base64
import requests
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional, Union, List

from backend.config import LOGS_DIR
from backend.database import log_event
from backend.logger import get_logger

logger = get_logger("omocaptcha_solver")


class OMOCaptchaSolver:
    BASE_URL = "https://api.omocaptcha.com/v2"

    def __init__(self, api_key: str):
        self.api_key = api_key.strip()

    def get_balance_info(self) -> Optional[Dict[str, Any]]:
        """Check detailed balance and package info on OMOCaptcha account."""
        if not self.api_key:
            return None
        try:
            r = requests.post(
                f"{self.BASE_URL}/getBalance",
                json={"clientKey": self.api_key},
                timeout=10
            )
            data = r.json()
            if data.get("errorId") == 0:
                return {
                    "balance": float(data.get("balance", 0.0) or 0.0),
                    "quantity": int(data.get("quantity", 0) or 0),
                    "package_name": data.get("packageName", "")
                }
        except Exception as e:
            logger.warning(f"[OMOCaptcha] Check balance error: {e}")
        return None

    def get_balance(self) -> Optional[float]:
        """Check remaining balance on OMOCaptcha account."""
        info = self.get_balance_info()
        if info:
            return info.get("balance")
        return None

    def create_task(self, task_payload: Dict[str, Any]) -> Optional[str]:
        """Submit task to OMOCaptcha and return taskId."""
        try:
            r = requests.post(
                f"{self.BASE_URL}/createTask",
                json={
                    "clientKey": self.api_key,
                    "task": task_payload
                },
                timeout=15
            )
            data = r.json()
            if data.get("errorId") == 0:
                return str(data.get("taskId"))
            else:
                desc = data.get("errorDescription") or data.get("errorCode") or "Unknown error"
                logger.warning(f"[OMOCaptcha] Create task failed: {desc}")
                log_event("WARNING", f"OMOCaptcha createTask lỗi: {desc}")
        except Exception as e:
            logger.warning(f"[OMOCaptcha] Exception creating task: {e}")
            log_event("WARNING", f"OMOCaptcha createTask ngoại lệ: {e}")
        return None

    @staticmethod
    def _save_failed_captcha_debug(
        task_id: str,
        debug_context: Optional[Dict[str, Any]],
        raw_response: Optional[Dict[str, Any]],
    ) -> None:
        """Log raw OMOCaptcha error payload, image sizes, and save failed captcha image(s) for inspection."""
        ctx = debug_context or {}
        t_type = ctx.get("task_type") or "unknown"
        imgs = ctx.get("images") or []
        byte_sizes = []
        saved_paths = []
        try:
            out_dir = Path(LOGS_DIR) / "failed_captchas"
            out_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            for idx, b64 in enumerate(imgs):
                try:
                    raw_bytes = base64.b64decode(b64, validate=False)
                except Exception:
                    raw_bytes = b""
                byte_sizes.append(len(raw_bytes))
                if raw_bytes:
                    fpath = out_dir / f"failed_{ts}_{task_id}_{idx}.png"
                    with open(fpath, "wb") as f:
                        f.write(raw_bytes)
                    saved_paths.append(str(fpath))
            # Prune old debug images beyond 20 files
            existing = sorted(out_dir.glob("failed_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old_f in existing[20:]:
                try:
                    old_f.unlink()
                except Exception:
                    pass
        except Exception as e_save:
            logger.debug(f"[OMOCaptcha] Could not save failed captcha image: {e_save}")

        extra = f" widthView={ctx['widthView']}" if ctx.get("widthView") else ""
        resp_str = json.dumps(raw_response, ensure_ascii=False)[:300] if raw_response is not None else "timeout"
        msg = (
            f"[OMOCaptcha Debug] task=#{task_id} type={t_type}{extra} "
            f"image_bytes={byte_sizes} response={resp_str}"
            + (f" saved={saved_paths}" if saved_paths else "")
        )
        logger.warning(msg)
        log_event("WARNING", msg)

    def poll_result(
        self,
        task_id: str,
        timeout: int = 40,
        debug_context: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Poll getTaskResult until status is 'ready' or timeout reached."""
        start = time.time()
        while time.time() - start < timeout:
            time.sleep(1.5)
            try:
                r = requests.post(
                    f"{self.BASE_URL}/getTaskResult",
                    json={
                        "clientKey": self.api_key,
                        "taskId": task_id
                    },
                    timeout=10
                )
                data = r.json()
                if data.get("errorId") != 0:
                    desc = data.get("errorDescription") or data.get("errorCode")
                    logger.warning(f"[OMOCaptcha] Task error: {desc}")
                    log_event("WARNING", f"OMOCaptcha getTaskResult lỗi: {desc}")
                    self._save_failed_captcha_debug(task_id, debug_context, data)
                    return None

                status = data.get("status")
                if status == "ready":
                    return data.get("solution")
                elif status == "fail":
                    logger.warning("[OMOCaptcha] Task resolution failed by AI worker.")
                    log_event("WARNING", "OMOCaptcha không giải được captcha (status=fail).")
                    self._save_failed_captcha_debug(task_id, debug_context, data)
                    return None
            except Exception as e:
                logger.warning(f"[OMOCaptcha] Polling exception: {e}")

        logger.warning("[OMOCaptcha] Polling timed out waiting for result.")
        log_event("WARNING", "OMOCaptcha quá thời gian chờ kết quả.")
        self._save_failed_captcha_debug(task_id, debug_context, None)
        return None

    @staticmethod
    def _strip_b64(value: str) -> str:
        if value and "base64," in value:
            return value.split("base64,", 1)[1]
        return value

    def solve_tiktok_slider(self, image_base64: str, width_view: float) -> Optional[Dict[str, float]]:
        """
        Solves TikTok slider captcha.
        width_view is the rendered image width in CSS pixels.
        Returns {"x", "y"} — target position of the puzzle piece on that image.
        """
        if not self.api_key or not image_base64 or not width_view:
            return None

        clean_b64 = self._strip_b64(image_base64)
        w_view = int(round(width_view))
        task_id = self.create_task({
            "type": "TiktokSliderWebTask",
            "imageBase64": clean_b64,
            "widthView": w_view,
        })

        if not task_id:
            return None

        logger.info(f"[OMOCaptcha] Slider task #{task_id} submitted (widthView={w_view}). Solving...")
        solution = self.poll_result(
            task_id,
            timeout=40,
            debug_context={"task_type": "TiktokSliderWebTask", "widthView": w_view, "images": [clean_b64]},
        )
        if not isinstance(solution, dict):
            if solution is not None:
                logger.warning(f"[OMOCaptcha] Unexpected slider solution payload: {solution}")
            return None

        end = solution.get("end") if isinstance(solution.get("end"), dict) else {}
        x_val = end.get("x")
        y_val = end.get("y", 0)
        if x_val is None:
            x_val = solution.get("x")
        if x_val is None:
            x_val = solution.get("distance")
        if x_val is None and isinstance(solution.get("point"), dict):
            x_val = solution["point"].get("x")
            y_val = solution["point"].get("y", 0)

        if x_val is None:
            logger.warning(f"[OMOCaptcha] Could not parse solution payload: {solution}")
            return None
        try:
            res = {"x": float(x_val), "y": float(y_val or 0)}
            logger.info(f"[OMOCaptcha] Slider task #{task_id} solved: x={res['x']}, y={res['y']}")
            return res
        except Exception:
            logger.warning(f"[OMOCaptcha] Could not parse solution payload: {solution}")
            return None

    def solve_tiktok_rotate(self, image_base64s: List[str]) -> Optional[float]:
        """
        Solves TikTok rotation captcha.
        image_base64s must be [inside image, outside image].
        Returns the slider ratio from 0 to 1 (solution.rotate).
        """
        if not self.api_key or len(image_base64s) < 2:
            return None

        cleaned_images = [self._strip_b64(img) for img in image_base64s[:2]]

        task_id = self.create_task({
            "type": "TiktokRotateWebTask",
            "imageBase64s": cleaned_images
        })

        if not task_id:
            return None

        logger.info(f"[OMOCaptcha] Rotate task #{task_id} submitted. Solving...")
        solution = self.poll_result(
            task_id,
            timeout=40,
            debug_context={"task_type": "TiktokRotateWebTask", "images": cleaned_images},
        )
        if not isinstance(solution, dict):
            if solution is not None:
                logger.warning(f"[OMOCaptcha] Unexpected rotate solution payload: {solution}")
            return None

        ratio = solution.get("rotate")
        if ratio is None:
            ratio = solution.get("angle")
        if ratio is None:
            return None
        try:
            value = float(ratio)
        except Exception:
            return None
        if value > 1:
            value = value / 360.0
        return max(0.0, min(1.0, value))

    @staticmethod
    def _points_from_solution(solution: Optional[Dict[str, Any]]) -> Optional[List[Dict[str, float]]]:
        if not isinstance(solution, dict):
            return None
        points: List[Dict[str, float]] = []
        for key in ("pointA", "pointB", "pointC"):
            raw = solution.get(key)
            if isinstance(raw, dict) and raw.get("x") is not None:
                points.append({"x": float(raw["x"]), "y": float(raw.get("y") or 0)})
        if not points:
            seq = solution.get("points") or solution.get("coords") or solution.get("coordinates")
            if isinstance(seq, list):
                for raw in seq:
                    if isinstance(raw, dict) and raw.get("x") is not None:
                        points.append({"x": float(raw["x"]), "y": float(raw.get("y") or 0)})
        return points or None

    def solve_tiktok_select_object(
        self,
        image_base64: str,
        width_view: float,
        height_view: float,
        question: str,
    ) -> Optional[List[Dict[str, float]]]:
        """
        2D 'pick the object' captcha.
        Returns click points relative to the rendered image.
        """
        if not self.api_key or not image_base64 or not width_view or not height_view:
            return None
        task_id = self.create_task({
            "type": "TiktokSelectObjectWebTask",
            "imageBase64": self._strip_b64(image_base64),
            "widthView": int(round(width_view)),
            "heightView": int(round(height_view)),
            "question": (question or "").strip(),
        })
        if not task_id:
            return None
        logger.info(f"[OMOCaptcha] Select-object task #{task_id} submitted. Solving...")
        return self._points_from_solution(self.poll_result(task_id, timeout=40))

    def solve_tiktok_3d_select(
        self,
        image_base64: str,
        width_view: float,
        height_view: float,
    ) -> Optional[List[Dict[str, float]]]:
        """
        3D 'pick the object' captcha.
        Returns click points relative to the rendered image.
        """
        if not self.api_key or not image_base64 or not width_view or not height_view:
            return None
        task_id = self.create_task({
            "type": "Tiktok3DSelectObjectWebTask",
            "imageBase64": self._strip_b64(image_base64),
            "widthView": int(round(width_view)),
            "heightView": int(round(height_view)),
        })
        if not task_id:
            return None
        logger.info(f"[OMOCaptcha] 3D select-object task #{task_id} submitted. Solving...")
        return self._points_from_solution(self.poll_result(task_id, timeout=40))


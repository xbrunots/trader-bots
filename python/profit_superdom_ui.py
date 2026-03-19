from __future__ import annotations

import json
import os
import re
import time
from ctypes import windll
from dataclasses import asdict, dataclass
from math import sqrt
from pathlib import Path
from typing import Optional

import numpy as np
import win32api
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image
from pywinauto import Application, mouse
from pywinauto.keyboard import send_keys
from rapidocr_onnxruntime import RapidOCR


PROFIT_EXE = os.path.expandvars(r"%APPDATA%\Nelogica\Profit\profitchart.exe")
PRICE_RE = re.compile(r"^\d{3,6}[.,]\d{2,3}$")
QTY_RE = re.compile(r"^\d+(?:[.,]\d+)?(?:[kKmMbB])?$")
_RAPID_OCR_ENGINE: Optional[RapidOCR] = None


@dataclass(slots=True)
class RelativePoint:
    x: int
    y: int


@dataclass(slots=True)
class SuperDomCalibration:
    asset: str
    qty_field: Optional[RelativePoint] = None
    price_field: Optional[RelativePoint] = None
    strategy_field: Optional[RelativePoint] = None
    gain_value_field: Optional[RelativePoint] = None
    loss_value_field: Optional[RelativePoint] = None
    buy_limit_button: Optional[RelativePoint] = None
    sell_limit_button: Optional[RelativePoint] = None
    buy_market: Optional[RelativePoint] = None
    sell_market: Optional[RelativePoint] = None
    zero_position: Optional[RelativePoint] = None
    cancel_all_and_zero: Optional[RelativePoint] = None
    buy_limit_anchor: Optional[RelativePoint] = None
    sell_limit_anchor: Optional[RelativePoint] = None
    dom_row_height: int = 16
    tick_size: float = 5.0

    @classmethod
    def load(cls, path: str) -> "SuperDomCalibration":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            asset=payload["asset"],
            qty_field=RelativePoint(**payload["qty_field"]) if payload.get("qty_field") else None,
            price_field=RelativePoint(**payload["price_field"]) if payload.get("price_field") else None,
            strategy_field=RelativePoint(**payload["strategy_field"]) if payload.get("strategy_field") else None,
            gain_value_field=RelativePoint(**payload["gain_value_field"]) if payload.get("gain_value_field") else None,
            loss_value_field=RelativePoint(**payload["loss_value_field"]) if payload.get("loss_value_field") else None,
            buy_limit_button=RelativePoint(**payload["buy_limit_button"]) if payload.get("buy_limit_button") else None,
            sell_limit_button=RelativePoint(**payload["sell_limit_button"]) if payload.get("sell_limit_button") else None,
            buy_market=RelativePoint(**payload["buy_market"]) if payload.get("buy_market") else None,
            sell_market=RelativePoint(**payload["sell_market"]) if payload.get("sell_market") else None,
            zero_position=RelativePoint(**payload["zero_position"]) if payload.get("zero_position") else None,
            cancel_all_and_zero=RelativePoint(**payload["cancel_all_and_zero"]) if payload.get("cancel_all_and_zero") else None,
            buy_limit_anchor=RelativePoint(**payload["buy_limit_anchor"]) if payload.get("buy_limit_anchor") else None,
            sell_limit_anchor=RelativePoint(**payload["sell_limit_anchor"]) if payload.get("sell_limit_anchor") else None,
            dom_row_height=int(payload.get("dom_row_height", 16)),
            tick_size=float(payload.get("tick_size", 5.0)),
        )

    def save(self, path: str) -> None:
        Path(path).write_text(json.dumps(asdict(self), indent=2, ensure_ascii=True), encoding="utf-8")


@dataclass(slots=True)
class DomLadderLevel:
    price: float
    y: int
    price_x: int
    buy_qty: Optional[float] = None
    sell_qty: Optional[float] = None


@dataclass(slots=True)
class BottomPositionState:
    contracts: int
    side: Optional[str] = None
    raw_text: str = ""


def _rapid_ocr() -> RapidOCR:
    global _RAPID_OCR_ENGINE
    if _RAPID_OCR_ENGINE is None:
        _RAPID_OCR_ENGINE = RapidOCR()
    return _RAPID_OCR_ENGINE


def _parse_compact_qty(text: str) -> Optional[float]:
    cleaned = text.strip().lower().replace(" ", "")
    if not cleaned:
        return None
    multiplier = 1.0
    if cleaned.endswith("k"):
        multiplier = 1_000.0
        cleaned = cleaned[:-1]
    elif cleaned.endswith("m"):
        multiplier = 1_000_000.0
        cleaned = cleaned[:-1]
    elif cleaned.endswith("b"):
        multiplier = 1_000_000_000.0
        cleaned = cleaned[:-1]
    cleaned = cleaned.replace(".", "").replace(",", ".")
    try:
        return float(cleaned) * multiplier
    except ValueError:
        return None


def _parse_bottom_position_text(text: str) -> BottomPositionState:
    normalized = re.sub(r"\s+", " ", text.strip().upper())
    if not normalized:
        return BottomPositionState(contracts=0, side=None, raw_text=text)
    match = re.search(r"(?<!\d)(\d{1,3})(?:\s*([CV]))?", normalized)
    if not match:
        return BottomPositionState(contracts=0, side=None, raw_text=text)
    contracts = int(match.group(1))
    side = match.group(2)
    if contracts == 0:
        side = None
    return BottomPositionState(contracts=contracts, side=side, raw_text=text)


class ProfitUiClient:
    def __init__(self, exe_path: str = PROFIT_EXE) -> None:
        self.exe_path = exe_path
        self._app: Optional[Application] = None
        self._app_uia: Optional[Application] = None
        self._main = None
        self._main_uia = None

    def connect(self) -> None:
        self._app = Application(backend="win32").connect(path=self.exe_path)
        self._app_uia = Application(backend="uia").connect(path=self.exe_path)
        self._main = self._app.window(title_re=".*ProfitUltra.*")
        self._main_uia = self._app_uia.window(title_re=".*ProfitUltra.*")

    @property
    def process_id(self) -> int:
        if self._app is None:
            raise RuntimeError("Profit UI is not connected.")
        return self._app.process

    def ensure_superdom(self) -> int:
        hwnd = self.find_superdom()
        if hwnd:
            return hwnd
        self._toolbar_button("SuperDOM").click_input()
        for _ in range(10):
            time.sleep(0.35)
            hwnd = self.find_superdom()
            if hwnd:
                return hwnd
        raise RuntimeError("Nao consegui abrir o SuperDOM no Profit.")

    def find_superdom(self) -> Optional[int]:
        if self._main is None:
            raise RuntimeError("Profit UI is not connected.")
        candidates = self._collect_superdom_windows()
        return candidates[0] if candidates else None

    def _collect_superdom_windows(self) -> list[int]:
        if self._main is None:
            raise RuntimeError("Profit UI is not connected.")

        target_pid = self.process_id
        found: list[int] = []
        seen: set[int] = set()

        def _match(hwnd: int) -> bool:
            try:
                if not win32gui.IsWindow(hwnd):
                    return False
                title = win32gui.GetWindowText(hwnd)
                cls = win32gui.GetClassName(hwnd)
                _thread_id, pid = win32process.GetWindowThreadProcessId(hwnd)
            except win32gui.error:
                return False
            if pid != target_pid:
                return False
            if cls != "TBookMDIForm":
                return False
            normalized = title.strip().lower()
            return normalized.startswith("superdom")

        def _remember(hwnd: int) -> None:
            if hwnd not in seen:
                seen.add(hwnd)
                found.append(hwnd)

        def child_callback(hwnd: int, _lparam: int) -> bool:
            if _match(hwnd):
                _remember(hwnd)
            return True

        main_hwnd = self._main.handle
        win32gui.EnumChildWindows(main_hwnd, child_callback, 0)

        def top_callback(hwnd: int, _lparam: int) -> bool:
            if _match(hwnd):
                _remember(hwnd)
            return True

        win32gui.EnumWindows(top_callback, 0)
        found.sort(key=lambda hwnd: 0 if win32gui.IsWindowVisible(hwnd) else 1)
        return found

    def _normalized_superdom_rect(self, hwnd: int) -> tuple[int, int, int, int]:
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.15)
            rect = win32gui.GetWindowRect(hwnd)
        except win32gui.error as exc:
            raise RuntimeError("Nao consegui ler a janela do SuperDOM.") from exc

        left, top, right, bottom = rect
        width = right - left
        height = bottom - top
        if width <= 0 or height <= 0:
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.2)
                rect = win32gui.GetWindowRect(hwnd)
                left, top, right, bottom = rect
                width = right - left
                height = bottom - top
            except win32gui.error as exc:
                raise RuntimeError("O SuperDOM ficou em uma posicao invalida na tela.") from exc
        if width <= 0 or height <= 0:
            raise RuntimeError(
                f"Retangulo invalido do SuperDOM: left={left}, top={top}, right={right}, bottom={bottom}."
            )
        return rect

    def superdom_rect(self) -> tuple[int, int, int, int]:
        hwnd = self.ensure_superdom()
        return self._normalized_superdom_rect(hwnd)

    def focus_superdom(self) -> int:
        hwnd = self.ensure_superdom()
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except win32gui.error:
            pass
        self._normalized_superdom_rect(hwnd)
        return hwnd

    def click_relative(self, point: RelativePoint, *, double: bool = False, button: str = "left") -> dict[str, object]:
        left, top, _right, _bottom = self.superdom_rect()
        absolute = (left + point.x, top + point.y)
        hwnd = self.focus_superdom()
        receipt = {
            "hwnd": hwnd,
            "absolute_x": absolute[0],
            "absolute_y": absolute[1],
            "relative_x": point.x,
            "relative_y": point.y,
            "button": button,
            "double": double,
            "method": "mouse.click",
        }
        if double:
            mouse.double_click(button=button, coords=absolute)
            return receipt
        mouse.click(button=button, coords=absolute)
        return receipt

    def command_relative(
        self,
        point: RelativePoint,
        *,
        modifier: Optional[str] = None,
        button: str = "left",
    ) -> dict[str, object]:
        if button != "left":
            raise RuntimeError("Somente comando com botao esquerdo foi implementado para o SuperDOM.")
        hwnd = self.focus_superdom()
        left, top, _right, _bottom = self.superdom_rect()
        absolute = (left + point.x, top + point.y)
        lparam = win32api.MAKELONG(point.x, point.y)
        modifier_name = "none"
        vk_code = None
        if modifier == "ctrl":
            vk_code = win32con.VK_CONTROL
            modifier_name = "ctrl"
        elif modifier == "shift":
            vk_code = win32con.VK_SHIFT
            modifier_name = "shift"

        # Usa o proprio gesto do SuperDOM na matriz: modificador + clique esquerdo.
        try:
            if vk_code is not None:
                win32api.keybd_event(vk_code, 0, 0, 0)
                time.sleep(0.02)
            win32gui.SendMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
            win32gui.SendMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
            time.sleep(0.02)
            win32gui.SendMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        finally:
            if vk_code is not None:
                time.sleep(0.02)
                win32api.keybd_event(vk_code, 0, win32con.KEYEVENTF_KEYUP, 0)
        return {
            "hwnd": hwnd,
            "absolute_x": absolute[0],
            "absolute_y": absolute[1],
            "relative_x": point.x,
            "relative_y": point.y,
            "button": button,
            "modifier": modifier_name,
            "method": "window_message_modifier",
        }

    def command_relative_fallback(
        self,
        point: RelativePoint,
        *,
        modifier: Optional[str] = None,
        button: str = "left",
    ) -> dict[str, object]:
        if button != "left":
            raise RuntimeError("Somente comando com botao esquerdo foi implementado para o SuperDOM.")
        left, top, _right, _bottom = self.superdom_rect()
        absolute = (left + point.x, top + point.y)
        hwnd = self.focus_superdom()
        modifier_name = "none"
        down_key = None
        up_key = None
        if modifier == "ctrl":
            modifier_name = "ctrl"
            down_key = "{VK_CONTROL down}"
            up_key = "{VK_CONTROL up}"
        elif modifier == "shift":
            modifier_name = "shift"
            down_key = "{VK_SHIFT down}"
            up_key = "{VK_SHIFT up}"
        try:
            if down_key is not None:
                send_keys(down_key, pause=0.01)
                time.sleep(0.03)
            mouse.click(button=button, coords=absolute)
        finally:
            if up_key is not None:
                time.sleep(0.03)
                send_keys(up_key, pause=0.01)
        return {
            "hwnd": hwnd,
            "absolute_x": absolute[0],
            "absolute_y": absolute[1],
            "relative_x": point.x,
            "relative_y": point.y,
            "button": button,
            "modifier": modifier_name,
            "method": "pywinauto_modifier_click",
        }

    def dom_cell_signature(self, point: RelativePoint, *, radius_x: int = 10, radius_y: int = 6) -> dict[str, float]:
        image = self.capture_superdom_image().convert("RGB")
        width, height = image.size
        left = max(0, point.x - radius_x)
        right = min(width - 1, point.x + radius_x)
        top = max(0, point.y - radius_y)
        bottom = min(height - 1, point.y + radius_y)

        count = 0
        sum_r = 0
        sum_g = 0
        sum_b = 0
        bright_pixels = 0
        dark_pixels = 0
        saturated_pixels = 0
        red_bias = 0
        blue_bias = 0
        for x in range(left, right + 1):
            for y in range(top, bottom + 1):
                r, g, b = image.getpixel((x, y))
                count += 1
                sum_r += r
                sum_g += g
                sum_b += b
                bright = max(r, g, b)
                sat = bright - min(r, g, b)
                if bright >= 150:
                    bright_pixels += 1
                if bright <= 40:
                    dark_pixels += 1
                if sat >= 35:
                    saturated_pixels += 1
                if r > b + 25:
                    red_bias += 1
                if b > r + 25:
                    blue_bias += 1
        if count == 0:
            return {"avg_r": 0.0, "avg_g": 0.0, "avg_b": 0.0, "bright_pixels": 0.0, "dark_pixels": 0.0, "saturated_pixels": 0.0, "red_bias": 0.0, "blue_bias": 0.0}
        return {
            "avg_r": sum_r / count,
            "avg_g": sum_g / count,
            "avg_b": sum_b / count,
            "bright_pixels": float(bright_pixels),
            "dark_pixels": float(dark_pixels),
            "saturated_pixels": float(saturated_pixels),
            "red_bias": float(red_bias),
            "blue_bias": float(blue_bias),
        }

    @staticmethod
    def dom_signature_distance(first: dict[str, float], second: dict[str, float]) -> float:
        keys = ("avg_r", "avg_g", "avg_b", "bright_pixels", "dark_pixels", "saturated_pixels", "red_bias", "blue_bias")
        total = 0.0
        for key in keys:
            total += (first.get(key, 0.0) - second.get(key, 0.0)) ** 2
        return sqrt(total)

    def dom_cell_changed(self, before: dict[str, float], after: dict[str, float]) -> bool:
        distance = self.dom_signature_distance(before, after)
        bias_changed = abs(after.get("red_bias", 0.0) - before.get("red_bias", 0.0)) >= 3 or abs(
            after.get("blue_bias", 0.0) - before.get("blue_bias", 0.0)
        ) >= 3
        return distance >= 18.0 or bias_changed

    def auto_calibrate(self, asset: str) -> SuperDomCalibration:
        self.focus_superdom()
        calibration = SuperDomCalibration(
            asset=asset.upper(),
            dom_row_height=self._dom_row_height_from_profile(),
            tick_size=5.0 if asset.upper().startswith(("WIN", "IND")) else 0.5 if asset.upper().startswith(("WDO", "DOL")) else 1.0,
        )

        estimated = self.estimate_dom_anchors()
        calibration.buy_limit_anchor = estimated["buy_limit_anchor"]
        calibration.sell_limit_anchor = estimated["sell_limit_anchor"]
        calibration.dom_row_height = int(estimated["detected_row_height"])

        controls = self._infer_lower_controls()
        calibration.qty_field = controls["qty_field"]
        calibration.price_field = controls["price_field"]
        calibration.strategy_field = controls["strategy_field"]
        calibration.gain_value_field = controls["gain_value_field"]
        calibration.loss_value_field = controls["loss_value_field"]
        calibration.buy_limit_button = controls["buy_limit_button"]
        calibration.sell_limit_button = controls["sell_limit_button"]
        calibration.buy_market = controls["buy_market"]
        calibration.sell_market = controls["sell_market"]
        calibration.zero_position = controls["zero_position"]
        calibration.cancel_all_and_zero = controls["cancel_all_and_zero"]
        return calibration

    def auto_calibrate_controls_only(self, asset: str) -> SuperDomCalibration:
        self.focus_superdom()
        calibration = SuperDomCalibration(
            asset=asset.upper(),
            dom_row_height=self._dom_row_height_from_profile(),
            tick_size=5.0 if asset.upper().startswith(("WIN", "IND")) else 0.5 if asset.upper().startswith(("WDO", "DOL")) else 1.0,
        )
        controls = self._infer_lower_controls()
        calibration.qty_field = controls["qty_field"]
        calibration.price_field = controls["price_field"]
        calibration.strategy_field = controls["strategy_field"]
        calibration.gain_value_field = controls["gain_value_field"]
        calibration.loss_value_field = controls["loss_value_field"]
        calibration.buy_limit_button = controls["buy_limit_button"]
        calibration.sell_limit_button = controls["sell_limit_button"]
        calibration.buy_market = controls["buy_market"]
        calibration.sell_market = controls["sell_market"]
        calibration.zero_position = controls["zero_position"]
        calibration.cancel_all_and_zero = controls["cancel_all_and_zero"]
        return calibration

    def dom_point_for_price(
        self,
        calibration: SuperDomCalibration,
        *,
        order_side: str,
        reference_price: float,
        target_price: float,
    ) -> RelativePoint:
        anchor = calibration.buy_limit_anchor if order_side == "buy" else calibration.sell_limit_anchor
        if anchor is None:
            raise RuntimeError(
                "Calibracao incompleta. Rode a calibracao nova e capture as celulas de compra/venda da matriz do SuperDOM."
            )
        ticks = round((reference_price - target_price) / calibration.tick_size)
        return RelativePoint(x=anchor.x, y=int(anchor.y + (ticks * calibration.dom_row_height)))

    def set_quantity(self, point: RelativePoint, contracts: int) -> None:
        self.click_relative(point)
        time.sleep(0.05)
        send_keys("^a{BACKSPACE}", pause=0.01)
        send_keys(str(contracts), pause=0.01)

    def set_integer_value(self, point: RelativePoint, value: int) -> None:
        self.click_relative(point)
        time.sleep(0.05)
        send_keys("^a{BACKSPACE}", pause=0.01)
        send_keys(str(int(value)), pause=0.01)

    def set_price(self, point: RelativePoint, price: float, *, tick_size: float = 5.0) -> None:
        rounded = price
        if tick_size > 0:
            rounded = round(round(price / tick_size) * tick_size, 6)
        text = f"{rounded:.3f}".rstrip("0").rstrip(".")
        self.click_relative(point)
        time.sleep(0.05)
        send_keys("^a{BACKSPACE}", pause=0.01)
        send_keys(text, pause=0.01)

    def _set_named_checkbox(self, title: str, enabled: bool) -> dict[str, object]:
        hwnd = self.focus_superdom()
        if self._app is None:
            raise RuntimeError("Profit UI (win32) nao esta conectado.")
        window = self._app.window(handle=hwnd)
        checkbox = None
        for child in window.descendants(class_name="TProfitCheckBox"):
            try:
                if child.window_text().strip().lower() == title.strip().lower():
                    checkbox = child
                    break
            except Exception:
                continue
        if checkbox is None:
            found_hwnd = None
            found_rect = None

            def _scan(child_hwnd: int, _lparam: int) -> bool:
                nonlocal found_hwnd, found_rect
                try:
                    if win32gui.GetClassName(child_hwnd) != "TProfitCheckBox":
                        return True
                    if win32gui.GetWindowText(child_hwnd).strip().lower() != title.strip().lower():
                        return True
                    found_hwnd = child_hwnd
                    found_rect = win32gui.GetWindowRect(child_hwnd)
                    return False
                except Exception:
                    return True

            win32gui.EnumChildWindows(hwnd, _scan, 0)
            if found_hwnd is None:
                return {
                    "hwnd": hwnd,
                    "title": title,
                    "enabled": enabled,
                    "changed": False,
                    "method": "checkbox_missing_skip",
                }
            center = RelativePoint(
                x=int(((found_rect[0] + found_rect[2]) / 2) - self.superdom_rect()[0]),
                y=int(((found_rect[1] + found_rect[3]) / 2) - self.superdom_rect()[1]),
            )
            receipt = self.click_relative(center)
            time.sleep(0.08)
            return {
                "hwnd": hwnd,
                "title": title,
                "enabled": enabled,
                "changed": True,
                "method": f"{receipt.get('method')}.fallback",
            }
        current = bool(checkbox.get_check_state())
        changed = current != enabled
        if changed:
            if enabled:
                checkbox.check_by_click_input()
            else:
                checkbox.uncheck_by_click_input()
            time.sleep(0.08)
        return {
            "hwnd": hwnd,
            "title": title,
            "enabled": enabled,
            "changed": changed,
            "method": "uia.checkbox",
        }

    def set_reduce_only(self, enabled: bool) -> dict[str, object]:
        return self._set_named_checkbox("Somente Reduzir", enabled)

    def set_gain_enabled(self, enabled: bool) -> dict[str, object]:
        return self._set_named_checkbox("Gain", enabled)

    def set_loss_enabled(self, enabled: bool) -> dict[str, object]:
        return self._set_named_checkbox("Loss", enabled)

    def set_gain_value(self, point: RelativePoint, points: int) -> dict[str, object]:
        self.set_integer_value(point, points)
        return {
            "hwnd": self.ensure_superdom(),
            "title": "GainValue",
            "value": int(points),
            "method": "keyboard.integer",
            "x": point.x,
            "y": point.y,
        }

    def set_loss_value(self, point: RelativePoint, points: int) -> dict[str, object]:
        self.set_integer_value(point, points)
        return {
            "hwnd": self.ensure_superdom(),
            "title": "LossValue",
            "value": int(points),
            "method": "keyboard.integer",
            "x": point.x,
            "y": point.y,
        }

    def set_strategy_none(self, calibration: SuperDomCalibration) -> dict[str, object]:
        point = calibration.strategy_field or self._infer_strategy_field()
        self.click_relative(point)
        time.sleep(0.05)
        send_keys("%{DOWN}", pause=0.01)
        time.sleep(0.08)
        send_keys("{HOME}", pause=0.01)
        time.sleep(0.04)
        send_keys("{ENTER}", pause=0.01)
        return {
            "hwnd": self.ensure_superdom(),
            "title": "Estrat",
            "target": "<Nenhuma>",
            "method": "keyboard.combo_home",
            "x": point.x,
            "y": point.y,
        }

    def cancel_all_and_zero_point(self, calibration: SuperDomCalibration) -> RelativePoint:
        if calibration.cancel_all_and_zero is not None:
            return calibration.cancel_all_and_zero
        if calibration.zero_position is None:
            raise RuntimeError("Calibracao sem ponto de zeragem.")
        return RelativePoint(x=calibration.zero_position.x, y=calibration.zero_position.y + 34)

    def _find_runs(self, values: list[int], *, threshold: float, base: int = 0, min_width: int = 1) -> list[tuple[int, int]]:
        runs: list[tuple[int, int]] = []
        start = None
        for index, value in enumerate(values):
            if value >= threshold and start is None:
                start = index
            elif value < threshold and start is not None:
                end = index - 1
                if (end - start + 1) >= min_width:
                    runs.append((base + start, base + end))
                start = None
        if start is not None:
            end = len(values) - 1
            if (end - start + 1) >= min_width:
                runs.append((base + start, base + end))
        return runs

    def capture_superdom_image(self) -> Image.Image:
        hwnd = self.ensure_superdom()
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        width = right - left
        height = bottom - top

        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
        save_dc.SelectObject(bitmap)

        try:
            result = windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)
            if result != 1:
                raise RuntimeError("PrintWindow nao conseguiu capturar a janela do SuperDOM.")

            bmp_info = bitmap.GetInfo()
            bmp_bits = bitmap.GetBitmapBits(True)
            return Image.frombuffer(
                "RGB",
                (bmp_info["bmWidth"], bmp_info["bmHeight"]),
                bmp_bits,
                "raw",
                "BGRX",
                0,
                1,
            ).copy()
        finally:
            win32gui.DeleteObject(bitmap.GetHandle())
            save_dc.DeleteDC()
            mfc_dc.DeleteDC()
            win32gui.ReleaseDC(hwnd, hwnd_dc)

    def read_dom_ladder(self, calibration: SuperDomCalibration, *, max_rows: int = 48) -> list[DomLadderLevel]:
        image = self.capture_superdom_image().convert("RGB")
        width, height = image.size
        if calibration.buy_limit_anchor is None or calibration.sell_limit_anchor is None:
            estimated = self.estimate_dom_anchors()
            if calibration.buy_limit_anchor is None:
                calibration.buy_limit_anchor = estimated["buy_limit_anchor"]
            if calibration.sell_limit_anchor is None:
                calibration.sell_limit_anchor = estimated["sell_limit_anchor"]
            calibration.dom_row_height = int(estimated["detected_row_height"])
        crop_left = max(0, min(calibration.buy_limit_anchor.x, calibration.sell_limit_anchor.x) - 260)
        crop_right = min(width, max(calibration.buy_limit_anchor.x, calibration.sell_limit_anchor.x) + 60)
        crop_top = max(48, calibration.buy_limit_anchor.y - 410)
        button_y = calibration.buy_limit_button.y if calibration.buy_limit_button is not None else int(height * 0.72)
        crop_bottom = min(height - 120, button_y - 10)
        if crop_bottom <= crop_top + 120:
            crop_bottom = min(height - 120, crop_top + 620)
        crop = image.crop((crop_left, crop_top, crop_right, crop_bottom))
        result, _ = _rapid_ocr()(np.array(crop))
        if not result:
            return []

        price_rows: list[dict[str, float]] = []
        qty_items: list[dict[str, float]] = []

        for box, raw_text, confidence in result:
            text = raw_text.strip()
            if confidence < 0.75 or not text:
                continue
            xs = [point[0] for point in box]
            ys = [point[1] for point in box]
            center_x = (min(xs) + max(xs)) / 2.0
            center_y = (min(ys) + max(ys)) / 2.0
            normalized = text.replace(" ", "")
            if PRICE_RE.match(normalized):
                try:
                    if "." in normalized and "," not in normalized and len(normalized.split(".")[-1]) == 3:
                        price_value = float(normalized.replace(".", ""))
                    else:
                        price_value = float(normalized.replace(".", "").replace(",", "."))
                except ValueError:
                    continue
                if calibration.tick_size > 0:
                    nearest_tick = round(price_value / calibration.tick_size)
                    if abs(price_value - (nearest_tick * calibration.tick_size)) > 0.01:
                        continue
                price_rows.append({"price": price_value, "x": center_x, "y": center_y})
                continue
            compact = normalized.replace("O", "0").replace("o", "0")
            if QTY_RE.match(compact):
                qty_value = _parse_compact_qty(compact)
                if qty_value is None:
                    continue
                qty_items.append({"qty": qty_value, "x": center_x, "y": center_y})

        if not price_rows:
            return []

        price_rows.sort(key=lambda item: item["y"])
        ladder: list[DomLadderLevel] = []
        for row in price_rows[:max_rows]:
            ladder.append(
                DomLadderLevel(
                    price=float(row["price"]),
                    y=int(round(row["y"])),
                    price_x=int(round(row["x"])) + crop_left,
                )
            )

        for item in qty_items:
            nearest = min(ladder, key=lambda row: abs(row.y - item["y"]))
            if abs(nearest.y - item["y"]) > 9:
                continue
            price_row = next((row for row in price_rows if abs(row["y"] - nearest.y) <= 2), None)
            price_x = price_row["x"] if price_row is not None else ((crop_right - crop_left) / 2.0)
            if item["x"] < price_x:
                if nearest.buy_qty is None or item["qty"] > nearest.buy_qty:
                    nearest.buy_qty = item["qty"]
            else:
                if nearest.sell_qty is None or item["qty"] > nearest.sell_qty:
                    nearest.sell_qty = item["qty"]
        return ladder

    def read_bottom_position_state(self, calibration: SuperDomCalibration) -> BottomPositionState:
        image = self.capture_superdom_image().convert("RGB")
        width, height = image.size
        button_y = calibration.buy_limit_button.y if calibration.buy_limit_button is not None else int(height * 0.72)
        top = max(0, button_y - 35)
        bottom = min(height, button_y + 2)
        right = min(width, max(84, (calibration.buy_limit_button.x - 6) if calibration.buy_limit_button is not None else int(width * 0.18)))
        crop = image.crop((0, top, right, bottom))

        gray = crop.convert("L")
        variants = [
            crop,
            Image.fromarray(np.array(gray)),
            Image.fromarray(255 - np.array(gray)),
            Image.fromarray(np.where(np.array(gray) > 145, 255, 0).astype("uint8")),
        ]
        best_state = BottomPositionState(contracts=0, side=None, raw_text="")
        for variant in variants:
            result, _ = _rapid_ocr()(np.array(variant))
            if not result:
                continue
            ordered = sorted(result, key=lambda item: (min(point[1] for point in item[0]), min(point[0] for point in item[0])))
            text = " ".join(item[1].strip() for item in ordered if item[1].strip())
            state = _parse_bottom_position_text(text)
            if state.contracts > best_state.contracts or (best_state.raw_text == "" and text):
                best_state = state
        return best_state

    def estimate_dom_anchors(self) -> dict[str, object]:
        image = self.capture_superdom_image().convert("RGB")
        width, height = image.size
        y_start = max(int(height * 0.16), 120)
        y_stop = min(int(height * 0.78), height - 120)
        x_start = max(int(width * 0.24), 80)
        x_stop = min(int(width * 0.82), width - 40)

        dark_columns: list[int] = []
        blue_columns: list[int] = []
        red_columns: list[int] = []
        for x in range(x_start, x_stop):
            dark_score = 0
            blue_score = 0
            red_score = 0
            for y in range(y_start, y_stop):
                r, g, b = image.getpixel((x, y))
                if r < 35 and g < 35 and b < 35:
                    dark_score += 1
                if b > r + 25 and b > g + 15:
                    blue_score += 1
                if r > b + 25 and r > g + 15:
                    red_score += 1
            dark_columns.append(dark_score)
            blue_columns.append(blue_score)
            red_columns.append(red_score)

        dark_runs = self._find_runs(
            dark_columns,
            threshold=max(120.0, max(dark_columns) * 0.72),
            base=x_start,
            min_width=8,
        )
        if len(dark_runs) < 2:
            raise RuntimeError("Nao consegui localizar as colunas escuras centrais do SuperDOM automaticamente.")

        left_candidates = [run for run in dark_runs if run[0] < int(width * 0.58)]
        right_candidates = [run for run in dark_runs if run[0] > int(width * 0.58)]
        if not left_candidates or not right_candidates:
            raise RuntimeError("Nao consegui separar os blocos centrais da matriz do SuperDOM.")
        left_dark = max(left_candidates, key=lambda item: item[1] - item[0])
        right_dark = max(right_candidates, key=lambda item: item[1] - item[0])

        inner_start = left_dark[1] + 4
        inner_end = right_dark[0] - 4
        if inner_end <= inner_start:
            raise RuntimeError("A area interna da matriz do SuperDOM ficou invalida.")

        blue_slice = blue_columns[(inner_start - x_start) : (inner_end - x_start)]
        red_slice = red_columns[(inner_start - x_start) : (inner_end - x_start)]
        blue_runs = self._find_runs(
            blue_slice,
            threshold=max(80.0, max(blue_slice) * 0.45),
            base=inner_start,
            min_width=6,
        )
        red_runs = self._find_runs(
            red_slice,
            threshold=max(80.0, max(red_slice) * 0.45),
            base=inner_start,
            min_width=6,
        )
        if not blue_runs or not red_runs:
            raise RuntimeError("Nao consegui localizar as colunas de compra e venda do SuperDOM.")

        blue_band = max(blue_runs, key=lambda item: item[1] - item[0])
        red_band = max(red_runs, key=lambda item: item[1] - item[0])

        row_hits: list[int] = []
        row_scan_start = inner_start
        row_scan_end = min(right_dark[1], width - 1)
        for y in range(y_start, y_stop):
            colored = 0
            for x in range(row_scan_start, row_scan_end):
                r, g, b = image.getpixel((x, y))
                if (b > r + 25 and b > g + 15) or (r > b + 25 and r > g + 15):
                    colored += 1
            row_hits.append(colored)

        row_threshold = max(30, int((row_scan_end - row_scan_start) * 0.18))
        active_rows = [index + y_start for index, value in enumerate(row_hits) if value >= row_threshold]
        if not active_rows:
            raise RuntimeError("Nao consegui localizar as linhas ativas da matriz do SuperDOM.")

        matrix_mid_y = int((active_rows[0] + active_rows[-1]) / 2)
        buy_x = int((blue_band[0] + blue_band[1]) / 2)
        sell_x = int((red_band[0] + red_band[1]) / 2)
        return {
            "buy_limit_anchor": RelativePoint(x=buy_x, y=matrix_mid_y),
            "sell_limit_anchor": RelativePoint(x=sell_x, y=matrix_mid_y),
            "detected_row_height": self._dom_row_height_from_profile(),
        }

    def _infer_button_points_from_image(self, image: Image.Image) -> dict[str, RelativePoint]:
        width, height = image.size
        best_y = None
        best_runs: list[tuple[int, int]] = []
        best_score = -1
        for y in range(int(height * 0.66), int(height * 0.82)):
            values: list[bool] = []
            for x in range(width):
                r, g, b = image.getpixel((x, y))
                bright = max(r, g, b)
                sat = bright - min(r, g, b)
                values.append(bright > 55 and sat > 10)
            runs = self._find_runs([1 if value else 0 for value in values], threshold=1.0, min_width=18)
            filtered = [run for run in runs if run[0] < int(width * 0.78)]
            score = sum(run[1] - run[0] + 1 for run in filtered)
            preferred = len(filtered) >= 6
            if (preferred and len(best_runs) < 6) or (len(filtered) >= 4 and score > best_score and (preferred or len(best_runs) < 6)):
                best_score = score
                best_runs = filtered
                best_y = y

        if len(best_runs) < 4 or best_y is None:
            raise RuntimeError("Nao consegui localizar automaticamente a linha de botoes do SuperDOM.")

        row_y = best_y
        refined_runs: list[tuple[int, int]] = []
        for run in best_runs:
            start, end = run
            run_width = end - start + 1
            if run_width < 90:
                refined_runs.append(run)
                continue
            split_scores: list[tuple[float, int]] = []
            probe_top = max(0, row_y - 12)
            probe_bottom = min(height - 1, row_y + 12)
            split_start = start + max(8, int(run_width * 0.20))
            split_end = end - max(8, int(run_width * 0.20))
            for x in range(split_start, split_end):
                darkness = 0.0
                for y in range(probe_top, probe_bottom + 1):
                    r, g, b = image.getpixel((x, y))
                    darkness += 255 - max(r, g, b)
                split_scores.append((darkness, x))
            if not split_scores:
                refined_runs.append(run)
                continue
            split_x = max(split_scores, key=lambda item: item[0])[1]
            if split_x <= split_start or split_x >= split_end:
                refined_runs.append(run)
                continue
            refined_runs.append((start, max(start, split_x - 2)))
            refined_runs.append((min(end, split_x + 2), end))

        stable_runs = [run for run in refined_runs if run[0] > 6 and (run[1] - run[0] + 1) >= 24]
        if len(stable_runs) >= 5:
            ordered_runs = stable_runs
        else:
            ordered_runs = refined_runs
        compra_run = ordered_runs[0]
        buy_market_run = ordered_runs[1] if len(ordered_runs) >= 2 else ordered_runs[0]
        zero_run = ordered_runs[2] if len(ordered_runs) >= 3 else ordered_runs[1]
        sell_market_run = ordered_runs[-2] if len(ordered_runs) >= 5 else ordered_runs[-1]
        venda_run = ordered_runs[-1]
        return {
            "buy_limit_button": RelativePoint(x=int((compra_run[0] + compra_run[1]) / 2), y=row_y),
            "buy_market": RelativePoint(x=int((buy_market_run[0] + buy_market_run[1]) / 2), y=row_y),
            "zero_position": RelativePoint(x=int((zero_run[0] + zero_run[1]) / 2), y=row_y),
            "cancel_all_and_zero": RelativePoint(x=int((zero_run[0] + zero_run[1]) / 2), y=row_y),
            "sell_market": RelativePoint(x=int((sell_market_run[0] + sell_market_run[1]) / 2), y=row_y),
            "sell_limit_button": RelativePoint(x=int((venda_run[0] + venda_run[1]) / 2), y=row_y),
        }

    def _infer_qty_field(self) -> RelativePoint:
        hwnd = self.ensure_superdom()
        app = Application(backend="win32").connect(handle=hwnd)
        win = app.window(handle=hwnd)
        left, top, right, bottom = self.superdom_rect()
        rel_rects: list[tuple[int, int, int, int]] = []
        for child in win.descendants():
            try:
                if child.element_info.class_name != "TNelogicaSpin":
                    continue
                rect = child.rectangle()
            except Exception:
                continue
            rel_left = rect.left - left
            rel_top = rect.top - top
            rel_right = rect.right - left
            rel_bottom = rect.bottom - top
            if rel_top < int((bottom - top) * 0.84) or rel_top > int((bottom - top) * 0.96):
                continue
            if rel_left < int((right - left) * 0.15) or rel_left > int((right - left) * 0.65):
                continue
            rel_rects.append((rel_left, rel_top, rel_right, rel_bottom))

        if not rel_rects:
            width = right - left
            height = bottom - top
            return RelativePoint(x=int(width * 0.38), y=int(height * 0.92))

        top_band = min(item[1] for item in rel_rects)
        top_rects = [item for item in rel_rects if abs(item[1] - top_band) <= 10]
        qty_rect = min(top_rects or rel_rects, key=lambda item: item[0])
        return RelativePoint(x=int((qty_rect[0] + qty_rect[2]) / 2), y=int((qty_rect[1] + qty_rect[3]) / 2))

    def _infer_price_field(self) -> RelativePoint:
        hwnd = self.ensure_superdom()
        app = Application(backend="win32").connect(handle=hwnd)
        win = app.window(handle=hwnd)
        left, top, right, bottom = self.superdom_rect()
        rel_rects: list[tuple[int, int, int, int]] = []
        for child in win.descendants():
            try:
                if child.element_info.class_name != "TNelogicaSpin":
                    continue
                rect = child.rectangle()
            except Exception:
                continue
            rel_left = rect.left - left
            rel_top = rect.top - top
            rel_right = rect.right - left
            rel_bottom = rect.bottom - top
            if rel_top < int((bottom - top) * 0.84) or rel_top > int((bottom - top) * 0.96):
                continue
            if rel_left < int((right - left) * 0.18) or rel_left > int((right - left) * 0.92):
                continue
            rel_rects.append((rel_left, rel_top, rel_right, rel_bottom))

        if not rel_rects:
            width = right - left
            height = bottom - top
            return RelativePoint(x=int(width * 0.78), y=int(height * 0.92))

        top_band = min(item[1] for item in rel_rects)
        top_rects = [item for item in rel_rects if abs(item[1] - top_band) <= 10]
        price_rect = max(top_rects or rel_rects, key=lambda item: item[0])
        return RelativePoint(x=int((price_rect[0] + price_rect[2]) / 2), y=int((price_rect[1] + price_rect[3]) / 2))

    def _infer_strategy_field(self) -> RelativePoint:
        hwnd = self.ensure_superdom()
        app = Application(backend="win32").connect(handle=hwnd)
        win = app.window(handle=hwnd)
        left, top, right, bottom = self.superdom_rect()
        rel_rects: list[tuple[int, int, int, int]] = []
        for child in win.descendants():
            try:
                if child.element_info.class_name != "TProfitComboBox":
                    continue
                rect = child.rectangle()
            except Exception:
                continue
            rel_left = rect.left - left
            rel_top = rect.top - top
            rel_right = rect.right - left
            rel_bottom = rect.bottom - top
            if rel_top < int((bottom - top) * 0.88) or rel_top > int((bottom - top) * 0.97):
                continue
            if rel_left < int((right - left) * 0.05) or rel_left > int((right - left) * 0.70):
                continue
            rel_rects.append((rel_left, rel_top, rel_right, rel_bottom))

        if not rel_rects:
            width = right - left
            height = bottom - top
            return RelativePoint(x=int(width * 0.36), y=int(height * 0.95))

        strategy_rect = min(rel_rects, key=lambda item: (item[0], item[1]))
        return RelativePoint(x=int((strategy_rect[0] + strategy_rect[2]) / 2), y=int((strategy_rect[1] + strategy_rect[3]) / 2))

    def _infer_gain_loss_fields(self) -> tuple[Optional[RelativePoint], Optional[RelativePoint]]:
        hwnd = self.ensure_superdom()
        left, top, _right, _bottom = self.superdom_rect()
        gain_center_x = None
        loss_center_x = None
        spin_rects: list[tuple[int, int, int, int]] = []

        def _scan(child_hwnd: int, _lparam: int) -> bool:
            nonlocal gain_center_x, loss_center_x
            try:
                cls = win32gui.GetClassName(child_hwnd)
                rect = win32gui.GetWindowRect(child_hwnd)
                rel = (rect[0] - left, rect[1] - top, rect[2] - left, rect[3] - top)
                if cls == "TProfitCheckBox":
                    text = win32gui.GetWindowText(child_hwnd).strip().lower()
                    if text == "gain":
                        gain_center_x = int((rel[0] + rel[2]) / 2)
                    elif text == "loss":
                        loss_center_x = int((rel[0] + rel[2]) / 2)
                elif cls == "TNelogicaSpin":
                    spin_rects.append(rel)
            except Exception:
                pass
            return True

        win32gui.EnumChildWindows(hwnd, _scan, 0)
        if not spin_rects:
            return None, None
        lower_spins = [rect for rect in spin_rects if rect[1] >= int((_bottom - top) * 0.78)]
        candidates = lower_spins or spin_rects

        def _nearest(center_x: Optional[int]) -> Optional[RelativePoint]:
            if center_x is None:
                return None
            rect = min(candidates, key=lambda item: abs(int((item[0] + item[2]) / 2) - center_x))
            return RelativePoint(x=int((rect[0] + rect[2]) / 2), y=int((rect[1] + rect[3]) / 2))

        return _nearest(gain_center_x), _nearest(loss_center_x)

    def _infer_lower_controls(self) -> dict[str, RelativePoint]:
        image = self.capture_superdom_image().convert("RGB")
        button_points = self._infer_button_points_from_image(image)
        qty_field = self._infer_qty_field()
        price_field = self._infer_price_field()
        strategy_field = self._infer_strategy_field()
        gain_value_field, loss_value_field = self._infer_gain_loss_fields()
        return {
            "qty_field": qty_field,
            "price_field": price_field,
            "strategy_field": strategy_field,
            "gain_value_field": gain_value_field,
            "loss_value_field": loss_value_field,
            **button_points,
        }

    def confirm_popups(self) -> int:
        confirmed = 0
        for hwnd in self._top_windows_for_profit():
            if not win32gui.IsWindow(hwnd):
                continue
            try:
                cls = win32gui.GetClassName(hwnd)
                title = win32gui.GetWindowText(hwnd)
            except win32gui.error:
                continue
            if cls != "TGenericPopupForm" and "conf" not in title.lower():
                continue
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                win32gui.SetForegroundWindow(hwnd)
            except win32gui.error:
                continue
            send_keys("{ENTER}", pause=0.01)
            confirmed += 1
        return confirmed

    def describe(self) -> dict[str, object]:
        superdom = self.find_superdom()
        rect = None
        if superdom:
            try:
                rect = self._normalized_superdom_rect(superdom)
            except RuntimeError:
                rect = win32gui.GetWindowRect(superdom)
        return {
            "process_id": self.process_id,
            "main_window": self._main.window_text() if self._main is not None else None,
            "superdom_open": bool(superdom),
            "superdom_hwnd": superdom,
            "superdom_rect": rect,
        }

    def calibrate_points(self, asset: str) -> SuperDomCalibration:
        calibration = SuperDomCalibration(
            asset=asset.upper(),
            dom_row_height=self._dom_row_height_from_profile(),
            tick_size=5.0 if asset.upper().startswith(("WIN", "IND")) else 0.5 if asset.upper().startswith(("WDO", "DOL")) else 1.0,
        )
        print("Abra o SuperDOM no Profit e deixe o ativo correto carregado.")
        print("Quando eu pedir, posicione o mouse sobre o controle indicado e pressione ENTER.")
        print("")

        self.focus_superdom()
        calibration.qty_field = self._capture_point("Campo de quantidade (Qtd)")
        calibration.zero_position = self._capture_point("Botao Zerar posicao")
        calibration.buy_market = self._capture_point("Botao Compra Mercado (fallback)")
        calibration.sell_market = self._capture_point("Botao Venda Mercado (fallback)")
        calibration.buy_limit_anchor = self._capture_point("Celula Ord.Compra alinhada com o ultimo preco")
        calibration.sell_limit_anchor = self._capture_point("Celula Ord.Venda alinhada com o ultimo preco")
        return calibration

    def _capture_point(self, label: str) -> RelativePoint:
        input(f"{label}: pressione ENTER quando o mouse estiver em cima.")
        absolute = win32api.GetCursorPos()
        left, top, _right, _bottom = self.superdom_rect()
        return RelativePoint(x=absolute[0] - left, y=absolute[1] - top)

    def _toolbar_button(self, title: str):
        if self._main_uia is None:
            raise RuntimeError("Profit UI is not connected.")
        return self._main_uia.child_window(title=title, control_type="Button")

    def _top_windows_for_profit(self) -> list[int]:
        rows: list[int] = []

        def callback(hwnd: int, _lparam: int) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid == self.process_id:
                    rows.append(hwnd)
            except win32gui.error:
                return True
            return True

        win32gui.EnumWindows(callback, 0)
        return rows

    def _dom_row_height_from_profile(self) -> int:
        profile = discover_latest_profile()
        if not profile:
            return 16
        book_path = Path(profile) / "ProfitConfig" / "Livro.json"
        if not book_path.exists():
            return 16
        try:
            payload = json.loads(book_path.read_text(encoding="utf-8", errors="ignore"))
            return max(int(payload.get("DOMRowSize", {}).get("jv", "16")), 10)
        except Exception:
            return 16


def prepare_profit_settings(profile_dir: str) -> dict[str, object]:
    profile_path = Path(profile_dir)
    routing_path = profile_path / "ProfitConfig" / "Roteamento.json"
    book_path = profile_path / "ProfitConfig" / "Livro.json"
    backup_dir = Path("profit_backups")
    backup_dir.mkdir(parents=True, exist_ok=True)

    summary: dict[str, object] = {"profile_dir": str(profile_path), "patched": []}

    if routing_path.exists():
        routing_backup = backup_dir / f"Roteamento_{int(time.time())}.json"
        routing_backup.write_text(routing_path.read_text(encoding="utf-8"), encoding="utf-8")
        routing_data = json.loads(routing_path.read_text(encoding="utf-8"))
        for key in [
            "Confirm_DOMOrder",
            "Confirm_DOMCancel",
            "Confirm_DOMChange",
            "Confirm_Zerar",
            "Confirm_Inverter",
            "ShowConfirmCloseAutoForm",
            "ShowCloseWithOpenOrders",
            "ShowCloseWithStrategyRunning",
            "Confirm_PositionOCO",
        ]:
            if key in routing_data and "jv" in routing_data[key]:
                routing_data[key]["jv"] = "0"
        routing_path.write_text(json.dumps(routing_data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        summary["patched"].append(str(routing_path))

    if book_path.exists():
        book_backup = backup_dir / f"Livro_{int(time.time())}.json"
        book_backup.write_text(book_path.read_text(encoding="utf-8"), encoding="utf-8")
        book_data = json.loads(book_path.read_text(encoding="utf-8"))
        for key in [
            "ShowToolsSuperDOM",
            "DOMTools",
            "ShowBuySellAtMarket",
            "PowerMeter",
            "PowerMeterAggression",
            "ShowPlayers",
            "ShowAgressorCol",
            "ShowAgBalanceCol",
            "ShowVolAtPriceCol",
            "UseAutomaticStop",
        ]:
            if key in book_data and "jv" in book_data[key]:
                book_data[key]["jv"] = "1"
        if "CtrlShortcut" in book_data and "jv" in book_data["CtrlShortcut"]:
            book_data["CtrlShortcut"]["jv"] = "1"
        if "OneClickMode" in book_data and "jv" in book_data["OneClickMode"]:
            book_data["OneClickMode"]["jv"] = "0"
        book_path.write_text(json.dumps(book_data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        summary["patched"].append(str(book_path))

    return summary


def discover_latest_profile() -> Optional[str]:
    profile_root = Path(os.path.expandvars(r"%APPDATA%\Nelogica\Profit\Profile"))
    if not profile_root.exists():
        return None
    candidates = [path for path in profile_root.iterdir() if path.is_dir()]
    if not candidates:
        return None
    latest = max(candidates, key=lambda item: item.stat().st_mtime)
    return str(latest)

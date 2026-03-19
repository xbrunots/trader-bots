from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import pythoncom
import win32com.client as win32
import pywintypes

from profit_superdom_ui import ProfitUiClient


EXCEL_NA = -2146826246
NATIVE_FEED_FIELDS = ("ULT", "OCP", "OVD", "VOL", "NEG", "QTT", "VOC", "VOV")
EMPTY_PROFIT_JSON = '{"jf":{}}'
EXCEL_BUSY_HRESULTS = {-2146777998, -2147417846, -2147418111}


def _com_error_code(exc: pywintypes.com_error) -> Optional[int]:
    if exc.args and len(exc.args) > 2 and isinstance(exc.args[2], tuple) and len(exc.args[2]) > 5:
        nested = exc.args[2][5]
        if isinstance(nested, int):
            return nested
    hresult = getattr(exc, "hresult", None)
    if isinstance(hresult, int):
        return hresult
    if exc.args:
        first = exc.args[0]
        if isinstance(first, int):
            return first
    return None


def _com_retry(func, *, attempts: int = 20, delay: float = 0.12):
    last_exc = None
    for _ in range(attempts):
        try:
            return func()
        except pywintypes.com_error as exc:
            hresult = _com_error_code(exc)
            if hresult not in EXCEL_BUSY_HRESULTS:
                raise
            last_exc = exc
            try:
                pythoncom.PumpWaitingMessages()
            except Exception:
                pass
            time.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Falha inesperada em operacao COM do Excel.")


def _is_excel_busy_error(exc: BaseException) -> bool:
    return isinstance(exc, pywintypes.com_error) and _com_error_code(exc) in EXCEL_BUSY_HRESULTS


@dataclass(slots=True)
class MarketSnapshot:
    ts: datetime
    asset: str
    last_price: float
    bid_price: float
    ask_price: float
    volume_financial: float
    trade_count: float
    traded_qty: float
    bid_size: Optional[float] = None
    ask_size: Optional[float] = None
    bid_volume: Optional[float] = None
    ask_volume: Optional[float] = None
    aggr_balance: Optional[float] = None
    aggr_buy: Optional[float] = None
    aggr_sell: Optional[float] = None


@dataclass(slots=True)
class DataProbeResult:
    source: str
    ok: bool
    details: dict[str, object] = field(default_factory=dict)


def default_profit_profile_dir() -> Optional[Path]:
    base = Path(os.path.expandvars(r"%APPDATA%\Nelogica\Profit\Profile"))
    if not base.exists():
        return None
    profiles = [path for path in base.iterdir() if path.is_dir()]
    if not profiles:
        return None
    return max(profiles, key=lambda item: item.stat().st_mtime)


def _read_exported_asset_codes(profile_dir: Optional[str | Path] = None) -> list[str]:
    candidate_profile = Path(profile_dir) if profile_dir else default_profit_profile_dir()
    if candidate_profile is None:
        return []

    exported_codes: list[str] = []
    for path in (
        candidate_profile / "DDE" / "DDEV2.json",
        candidate_profile / "Sent" / "DDEV2.json.sent",
    ):
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        for raw_code, value in payload.items():
            if raw_code == "jf" or not isinstance(value, dict):
                continue
            normalized_code = str(raw_code).strip().upper()
            if normalized_code and normalized_code not in exported_codes:
                exported_codes.append(normalized_code)
    return exported_codes


def resolve_profit_asset_code(asset: str, profile_dir: Optional[str | Path] = None) -> str:
    normalized = asset.strip().upper()
    if not normalized:
        return normalized

    candidate_profile = Path(profile_dir) if profile_dir else default_profit_profile_dir()
    exported_codes = _read_exported_asset_codes(candidate_profile)
    if normalized in exported_codes:
        return normalized
    for exported_code in exported_codes:
        if exported_code.startswith(normalized):
            return exported_code
    if re.search(r"_[A-Z]_0$", normalized):
        return normalized
    if normalized.endswith(("_F_0", "_B_0", "_E_0")):
        return normalized
    if normalized.startswith("WIN"):
        return "INDFUT_F_0"
    if normalized.startswith(("WDO", "DOL")):
        return "DOLFUT_F_0"
    if normalized.startswith("IND"):
        return "INDFUT_F_0"
    if normalized.startswith("IBOV"):
        return "IBOV_B_0"

    if candidate_profile is not None:
        asset_list_path = candidate_profile / "AssetIDLists" / "AssetIDLists.json"
        if asset_list_path.exists():
            try:
                payload = json.loads(asset_list_path.read_text(encoding="utf-8", errors="ignore"))
                ativos = (
                    payload.get("jf", {})
                    .get("Lists", {})
                    .get("jf", {})
                    .get("Default", {})
                    .get("jf", {})
                    .get("Ativos", {})
                )
                for item in ativos.values():
                    if not isinstance(item, dict):
                        continue
                    raw_code = str(item.get("jv", "")).upper()
                    if raw_code.startswith(normalized):
                        return raw_code
            except Exception:
                pass
    return normalized


def read_profit_export_state(profile_dir: Optional[str | Path] = None, asset: Optional[str] = None) -> dict[str, object]:
    profile_path = Path(profile_dir) if profile_dir else default_profit_profile_dir()
    if profile_path is None:
        return {
            "profile_dir": None,
            "dde_enabled": False,
            "export_assets_configured": False,
            "indicator_exports_configured": False,
            "missing_fields": list(NATIVE_FEED_FIELDS),
            "required_fields_enabled": {},
            "native_ready": False,
            "asset_code": resolve_profit_asset_code(asset or ""),
            "hint": "Nao encontrei o perfil do Profit em AppData.",
        }

    dde_dir = profile_path / "DDE"
    preferences_path = dde_dir / "DDEPreferencesV2.json"
    assets_path = dde_dir / "DDEV2.json"
    indicators_path = dde_dir / "DDEIndicatorsV2.json"

    preferences: dict[str, object] = {}
    if preferences_path.exists():
        try:
            preferences = json.loads(preferences_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            preferences = {}

    def _is_nonempty_json(path: Path) -> bool:
        if not path.exists():
            return False
        text = path.read_text(encoding="utf-8", errors="ignore").strip()
        return bool(text) and text != EMPTY_PROFIT_JSON

    required_fields = {
        field: str(preferences.get(field, {}).get("jv", "0")) == "1"
        for field in NATIVE_FEED_FIELDS
    }
    missing_fields = [field for field, enabled in required_fields.items() if not enabled]
    dde_enabled = str(preferences.get("Enabled", {}).get("jv", "0")) == "1"
    export_assets_configured = _is_nonempty_json(assets_path)
    indicator_exports_configured = _is_nonempty_json(indicators_path)
    asset_code = resolve_profit_asset_code(asset or "", profile_path)
    exported_asset_codes = _read_exported_asset_codes(profile_path)

    hint_parts: list[str] = []
    if not dde_enabled:
        hint_parts.append("O servico DDE/RTD do Profit esta desligado no perfil.")
    if missing_fields:
        hint_parts.append(f"Campos nativos desabilitados: {', '.join(missing_fields)}.")
    if not export_assets_configured:
        hint_parts.append("A lista de ativos da exportacao em tempo real ainda esta vazia.")
    elif asset_code and exported_asset_codes and asset_code not in exported_asset_codes:
        hint_parts.append(
            f"O ativo exportado nao contem o codigo esperado {asset_code}. Exportados: {', '.join(exported_asset_codes)}."
        )
    native_ready = dde_enabled and not missing_fields and export_assets_configured and (
        not asset_code or not exported_asset_codes or asset_code in exported_asset_codes
    )
    if not indicator_exports_configured and not native_ready:
        hint_parts.append("A lista de indicadores exportados ainda esta vazia.")
    return {
        "profile_dir": str(profile_path),
        "dde_enabled": dde_enabled,
        "export_assets_configured": export_assets_configured,
        "indicator_exports_configured": indicator_exports_configured,
        "required_fields_enabled": required_fields,
        "missing_fields": missing_fields,
        "native_ready": native_ready,
        "asset_code": asset_code,
        "exported_asset_codes": exported_asset_codes,
        "hint": " ".join(hint_parts).strip(),
    }


def prepare_native_profit_feed(profile_dir: Optional[str | Path] = None) -> dict[str, object]:
    profile_path = Path(profile_dir) if profile_dir else default_profit_profile_dir()
    if profile_path is None:
        raise RuntimeError("Nao encontrei o perfil do Profit em AppData.")

    dde_dir = profile_path / "DDE"
    preferences_paths = [
        dde_dir / "DDEPreferencesV2.json",
        profile_path / "Sent" / "DDEPreferencesV2.json.sent",
    ]
    patched: list[str] = []

    for path in preferences_paths:
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        payload.setdefault("Enabled", {"jv": "1", "jt": "rdS"})
        payload["Enabled"]["jv"] = "1"
        for field in NATIVE_FEED_FIELDS:
            payload.setdefault(field, {"jv": "1", "jt": "rdS"})
            payload[field]["jv"] = "1"
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        patched.append(str(path))

    export_state = read_profit_export_state(profile_path)
    return {
        "profile_dir": str(profile_path),
        "patched": patched,
        "native_export_state": export_state,
    }


def _coinitialize() -> None:
    pythoncom.CoInitialize()


def _is_excel_error(value: object) -> bool:
    return value is None or value == EXCEL_NA


def _coerce_float(value: object) -> Optional[float]:
    if _is_excel_error(value):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        normalized = str(value).strip().replace(".", "").replace(",", ".")
        return float(normalized)
    except (TypeError, ValueError):
        return None


def _parse_decimal(value: str) -> Optional[float]:
    cleaned = re.sub(r"[^0-9,.-]", "", value).strip()
    if not cleaned:
        return None
    try:
        if "," in cleaned and "." in cleaned:
            cleaned = cleaned.replace(".", "").replace(",", ".")
        elif "," in cleaned:
            cleaned = cleaned.replace(",", ".")
        return float(cleaned)
    except ValueError:
        return None


def _parse_price_token(value: str) -> Optional[float]:
    token = value.strip()
    if not re.fullmatch(r"\d{2,3}\.\d{3}", token):
        return None
    try:
        return float(token)
    except ValueError:
        return None


def _parse_compact_number(value: str) -> Optional[float]:
    token = value.strip()
    match = re.fullmatch(r"([0-9][0-9.,]*)\s*([kKmMbB])?", token)
    if not match:
        return None
    number = _parse_decimal(match.group(1))
    if number is None:
        return None
    suffix = (match.group(2) or "").lower()
    if suffix == "k":
        return number * 1_000
    if suffix == "m":
        return number * 1_000_000
    if suffix == "b":
        return number * 1_000_000_000
    return number


def _parse_meter_left(token: str) -> tuple[Optional[float], Optional[float]]:
    cleaned = token.replace(" ", "")
    match = re.search(r"\(?([0-9.,]+[kKmMbB]?)\)?([0-9]{1,3})%", cleaned)
    if not match:
        return None, None
    value = _parse_compact_number(match.group(1))
    pct = _parse_decimal(match.group(2))
    return value, pct


def _parse_meter_right(token: str) -> tuple[Optional[float], Optional[float]]:
    cleaned = token.replace(" ", "")
    match = re.search(r"([0-9]{1,3})%\(?([0-9.,]+[kKmMbB]?)\)?", cleaned)
    if not match:
        return None, None
    pct = _parse_decimal(match.group(1))
    value = _parse_compact_number(match.group(2))
    return value, pct


class ProfitExcelRtdClient:
    def __init__(
        self,
        asset: str,
        *,
        indicator_ids: Optional[dict[str, int]] = None,
        warmup_seconds: float = 3.0,
    ) -> None:
        self.asset = asset.upper()
        self.asset_code = resolve_profit_asset_code(self.asset)
        self.indicator_ids = indicator_ids or {}
        self.warmup_seconds = warmup_seconds
        self._xl = None
        self._wb = None
        self._ws = None
        self._cells: dict[str, str] = {}

    def connect(self) -> None:
        _coinitialize()
        self._xl = win32.DispatchEx("Excel.Application")
        try:
            self._xl.Visible = False
        except Exception:
            pass
        try:
            self._xl.DisplayAlerts = False
        except Exception:
            pass
        self._wb = _com_retry(lambda: self._xl.Workbooks.Add())
        self._ws = _com_retry(lambda: self._wb.Worksheets(1))
        time.sleep(0.3)
        self._build_sheet()
        _com_retry(lambda: self._xl.CalculateFullRebuild())
        time.sleep(self.warmup_seconds)

    def close(self) -> None:
        if self._wb is not None:
            try:
                _com_retry(lambda: self._wb.Close(False), attempts=4, delay=0.1)
            except Exception:
                pass
        if self._xl is not None:
            try:
                _com_retry(lambda: self._xl.Quit(), attempts=4, delay=0.1)
            except Exception:
                pass
        self._ws = None
        self._wb = None
        self._xl = None
        pythoncom.CoUninitialize()

    def _asset_formula(self, field_code: str) -> str:
        return f'=RTD("RTDTrading.RTDServer";;"{self.asset_code}";"{field_code}")'

    def _indicator_formula(self, indicator_id: int) -> str:
        return f'=RTD("RTDTrading.RTDServer";;"{self.asset_code}";"IND";{indicator_id})'

    def _build_sheet(self) -> None:
        if self._ws is None:
            raise RuntimeError("Excel worksheet not ready.")

        fields: list[tuple[str, str]] = [
            ("last_price", "ULT"),
            ("bid_price", "OCP"),
            ("ask_price", "OVD"),
            ("volume_financial", "VOL"),
            ("trade_count", "NEG"),
            ("traded_qty", "QTT"),
            ("bid_size", "QOC"),
            ("ask_size", "QOV"),
            ("bid_volume", "VOC"),
            ("ask_volume", "VOV"),
        ]
        row = 1
        for name, code in fields:
            _com_retry(lambda row=row, name=name: setattr(self._ws.Cells(row, 1), "Value", name))
            _com_retry(lambda row=row, code=code: setattr(self._ws.Cells(row, 2), "FormulaLocal", self._asset_formula(code)))
            self._cells[name] = f"B{row}"
            row += 1

        for name, indicator_id in self.indicator_ids.items():
            _com_retry(lambda row=row, name=name: setattr(self._ws.Cells(row, 1), "Value", name))
            _com_retry(
                lambda row=row, indicator_id=indicator_id: setattr(
                    self._ws.Cells(row, 2), "FormulaLocal", self._indicator_formula(indicator_id)
                )
            )
            self._cells[name] = f"B{row}"
            row += 1

    def _value(self, name: str) -> Optional[float]:
        if self._ws is None:
            raise RuntimeError("Excel worksheet not ready.")
        address = self._cells[name]
        return _coerce_float(_com_retry(lambda: self._ws.Range(address).Value))

    def snapshot(self) -> Optional[MarketSnapshot]:
        try:
            required = {
                "last_price": self._value("last_price"),
                "bid_price": self._value("bid_price"),
                "ask_price": self._value("ask_price"),
                "volume_financial": self._value("volume_financial"),
                "trade_count": self._value("trade_count"),
                "traded_qty": self._value("traded_qty"),
            }
        except pywintypes.com_error as exc:
            if _com_error_code(exc) in EXCEL_BUSY_HRESULTS:
                return None
            raise
        if any(value is None for value in required.values()):
            return None

        return MarketSnapshot(
            ts=datetime.now(),
            asset=self.asset,
            last_price=required["last_price"] or 0.0,
            bid_price=required["bid_price"] or 0.0,
            ask_price=required["ask_price"] or 0.0,
            volume_financial=required["volume_financial"] or 0.0,
            trade_count=required["trade_count"] or 0.0,
            traded_qty=required["traded_qty"] or 0.0,
            bid_size=self._value("bid_size"),
            ask_size=self._value("ask_size"),
            bid_volume=self._value("bid_volume"),
            ask_volume=self._value("ask_volume"),
            aggr_balance=self._value("aggr_balance") if "aggr_balance" in self._cells else None,
            aggr_buy=self._value("aggr_buy") if "aggr_buy" in self._cells else None,
            aggr_sell=self._value("aggr_sell") if "aggr_sell" in self._cells else None,
        )

    def probe(self) -> DataProbeResult:
        snapshot = None
        for _ in range(6):
            snapshot = self.snapshot()
            if snapshot is not None:
                break
            time.sleep(0.2)
        if snapshot is None:
            return DataProbeResult(
                source="rtd_excel",
                ok=False,
                details={
                    "asset": self.asset,
                    "asset_code": self.asset_code,
                    "export_state": read_profit_export_state(asset=self.asset),
                    "hint": (
                        "RTD ativo, mas sem dados validos. No Profit, abra Exportar em Tempo Real, "
                        f"inclua o codigo {self.asset_code} e selecione os campos nativos."
                    ),
                },
            )
        return DataProbeResult(
            source="rtd_excel",
            ok=True,
            details={
                "asset": self.asset,
                "asset_code": self.asset_code,
                "last_price": snapshot.last_price,
                "bid_price": snapshot.bid_price,
                "ask_price": snapshot.ask_price,
            },
        )


class ProfitDdeClient:
    def __init__(self, asset: str, *, service: str = "profitchart", topic: str = "COT") -> None:
        self.asset = asset.upper()
        self.asset_code = resolve_profit_asset_code(self.asset)
        self.service = service
        self.topic = topic
        self._dde = None
        self._server = None
        self._conversation = None

    def connect(self) -> None:
        import win32ui  # noqa: F401
        import dde

        self._dde = dde
        self._server = dde.CreateServer()
        self._server.Create("PythonProfitClient")
        self._conversation = dde.CreateConversation(self._server)
        self._conversation.ConnectTo(self.service, self.topic)

    def close(self) -> None:
        if self._server is not None:
            self._server.Shutdown()
        self._conversation = None
        self._server = None
        self._dde = None

    def _request(self, qualifier: str) -> Optional[float]:
        if self._conversation is None:
            raise RuntimeError("DDE conversation not connected.")
        item = f"{self.asset_code}.{qualifier}"
        try:
            data = self._conversation.Request(item)
        except Exception:
            return None
        if isinstance(data, bytes):
            try:
                data = data.decode("latin-1")
            except UnicodeDecodeError:
                data = data.decode("utf-8", errors="ignore")
        return _coerce_float(data)

    def snapshot(self) -> Optional[MarketSnapshot]:
        required = {
            "last_price": self._request("ULT"),
            "bid_price": self._request("OCP"),
            "ask_price": self._request("OVD"),
            "volume_financial": self._request("VOL"),
            "trade_count": self._request("NEG"),
            "traded_qty": self._request("QTT"),
        }
        if any(value is None for value in required.values()):
            return None

        return MarketSnapshot(
            ts=datetime.now(),
            asset=self.asset,
            last_price=required["last_price"] or 0.0,
            bid_price=required["bid_price"] or 0.0,
            ask_price=required["ask_price"] or 0.0,
            volume_financial=required["volume_financial"] or 0.0,
            trade_count=required["trade_count"] or 0.0,
            traded_qty=required["traded_qty"] or 0.0,
        )

    def probe(self) -> DataProbeResult:
        snapshot = self.snapshot()
        if snapshot is None:
            return DataProbeResult(
                source="dde",
                ok=False,
                details={
                    "asset": self.asset,
                    "asset_code": self.asset_code,
                    "service": self.service,
                    "topic": self.topic,
                    "export_state": read_profit_export_state(asset=self.asset),
                    "hint": (
                        "DDE conectado, mas sem retorno para o item. Verifique se a exportacao em tempo real "
                        f"do Profit contem o codigo {self.asset_code} e os campos nativos."
                    ),
                },
            )
        return DataProbeResult(
            source="dde",
            ok=True,
            details={
                "asset": self.asset,
                "asset_code": self.asset_code,
                "last_price": snapshot.last_price,
                "bid_price": snapshot.bid_price,
                "ask_price": snapshot.ask_price,
            },
        )


class ProfitVisualDomClient:
    def __init__(self, asset: str) -> None:
        self.asset = asset.upper()
        self._ui: Optional[ProfitUiClient] = None
        self._ocr = None
        self._numpy = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._latest_snapshot: Optional[MarketSnapshot] = None
        self._latest_error: Optional[str] = None

    def connect(self) -> None:
        self._ui = ProfitUiClient()
        self._ui.connect()
        self._ui.ensure_superdom()
        self._stop_event.clear()
        self._worker = threading.Thread(target=self._capture_loop, name="visual-dom-feed", daemon=True)
        self._worker.start()

    def close(self) -> None:
        self._stop_event.set()
        if self._worker is not None:
            self._worker.join(timeout=1.0)
        self._worker = None
        self._ui = None

    def _ensure_ocr(self):
        if self._ocr is not None and self._numpy is not None:
            return self._ocr, self._numpy
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        self._numpy = np
        self._ocr = RapidOCR()
        return self._ocr, self._numpy

    def _capture_top_panel(self):
        if self._ui is None:
            raise RuntimeError("Profit UI is not connected.")
        image = self._ui.capture_superdom_image()
        height = max(120, min(image.height, int(round(image.height * 0.131))))
        return image.crop((0, 0, image.width, height))

    def _capture_snapshot_once(self) -> Optional[MarketSnapshot]:
        tokens = self._ocr_tokens(self._capture_top_panel())
        return self._parse_snapshot(tokens)

    def _capture_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                snapshot = self._capture_snapshot_once()
                with self._lock:
                    self._latest_snapshot = snapshot
                    self._latest_error = None if snapshot is not None else "OCR sem campos suficientes."
            except Exception as exc:
                with self._lock:
                    self._latest_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.05)

    def _ocr_tokens(self, image) -> list[str]:
        ocr, np = self._ensure_ocr()
        result, _ = ocr(np.array(image))
        tokens: list[str] = []
        for item in result or []:
            _box, text, score = item
            if score < 0.82:
                continue
            token = str(text).strip()
            if token:
                tokens.append(token)
        return tokens

    def _parse_snapshot(self, tokens: list[str]) -> Optional[MarketSnapshot]:
        price_values = [_parse_price_token(token) for token in tokens]
        prices = [value for value in price_values if value is not None]
        if len(prices) < 7:
            return None

        time_token = next((token for token in tokens if re.fullmatch(r"\d{2}:\d{2}:\d{2}", token)), None)
        volume_token = next((token for token in tokens if re.fullmatch(r"[0-9][0-9.,]*[kKmMbB]", token)), None)
        trade_count_token = next((token for token in tokens if re.fullmatch(r"\d{4,}", token)), None)

        if time_token is None or volume_token is None or trade_count_token is None:
            return None

        volume_financial = _parse_compact_number(volume_token)
        trade_count = _parse_decimal(trade_count_token)
        if volume_financial is None or trade_count is None:
            return None

        meter_tokens = [token for token in tokens if "%" in token and any(ch.isdigit() for ch in token) and ("(" in token or ")" in token)]
        bid_volume = ask_volume = aggr_buy = aggr_sell = None
        if len(meter_tokens) >= 2:
            bid_volume, _buy_pct = _parse_meter_left(meter_tokens[0])
            ask_volume, _sell_pct = _parse_meter_right(meter_tokens[1])
        if len(meter_tokens) >= 4:
            aggr_buy, _aggr_buy_pct = _parse_meter_left(meter_tokens[2])
            aggr_sell, _aggr_sell_pct = _parse_meter_right(meter_tokens[3])

        return MarketSnapshot(
            ts=datetime.now(),
            asset=self.asset,
            last_price=prices[0],
            bid_price=prices[5],
            ask_price=prices[6],
            volume_financial=volume_financial,
            trade_count=trade_count,
            traded_qty=trade_count,
            bid_size=bid_volume,
            ask_size=ask_volume,
            bid_volume=bid_volume,
            ask_volume=ask_volume,
            aggr_balance=(aggr_buy - aggr_sell) if aggr_buy is not None and aggr_sell is not None else None,
            aggr_buy=aggr_buy,
            aggr_sell=aggr_sell,
        )

    def snapshot(self) -> Optional[MarketSnapshot]:
        with self._lock:
            return self._latest_snapshot

    def probe(self) -> DataProbeResult:
        deadline = time.time() + 45.0
        snapshot = None
        while time.time() < deadline:
            snapshot = self.snapshot()
            if snapshot is not None:
                break
            time.sleep(0.2)
        if snapshot is None:
            with self._lock:
                details = {
                    "asset": self.asset,
                    "hint": "A OCR do topo do SuperDOM ainda nao conseguiu extrair os campos essenciais.",
                }
                if self._latest_error:
                    details["error"] = self._latest_error
            return DataProbeResult(
                source="visual_dom",
                ok=False,
                details=details,
            )
        return DataProbeResult(
            source="visual_dom",
            ok=True,
            details={
                "asset": snapshot.asset,
                "last_price": snapshot.last_price,
                "bid_price": snapshot.bid_price,
                "ask_price": snapshot.ask_price,
                "mode": "ocr_top_panel",
                "snapshot_age_ms": round((time.time() - snapshot.ts.timestamp()) * 1000.0, 1),
            },
        )


def probe_excel_rtd(asset: str, indicator_ids: Optional[dict[str, int]] = None) -> DataProbeResult:
    client = ProfitExcelRtdClient(asset, indicator_ids=indicator_ids)
    try:
        client.connect()
        return client.probe()
    except Exception as exc:
        export_state = read_profit_export_state(asset=asset)
        if _is_excel_busy_error(exc):
            return DataProbeResult(
                source="rtd_excel",
                ok=bool(export_state.get("native_ready")),
                details={
                    "asset": asset.upper(),
                    "asset_code": resolve_profit_asset_code(asset),
                    "export_state": export_state,
                    "warning": "O Excel/RTD ficou ocupado neste ciclo. Isso costuma ser temporario; o robo continua tentando.",
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
        return DataProbeResult(
            source="rtd_excel",
            ok=False,
            details={
                "asset": asset.upper(),
                "asset_code": resolve_profit_asset_code(asset),
                "export_state": export_state,
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
    finally:
        try:
            client.close()
        except Exception:
            pass


def probe_dde(asset: str) -> DataProbeResult:
    client = ProfitDdeClient(asset)
    try:
        client.connect()
        return client.probe()
    except Exception as exc:
        return DataProbeResult(
            source="dde",
            ok=False,
            details={
                "asset": asset.upper(),
                "asset_code": resolve_profit_asset_code(asset),
                "export_state": read_profit_export_state(asset=asset),
                "optional": True,
                "warning": "DDE e opcional. O robo pode operar so com RTD.",
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
    finally:
        try:
            client.close()
        except Exception:
            pass


def probe_visual_dom(asset: str) -> DataProbeResult:
    client = ProfitVisualDomClient(asset)
    try:
        client.connect()
        return client.probe()
    except Exception as exc:
        return DataProbeResult(
            source="visual_dom",
            ok=False,
            details={"asset": asset.upper(), "error": f"{type(exc).__name__}: {exc}"},
        )
    finally:
        try:
            client.close()
        except Exception:
            pass

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from profit_market_data import (
    prepare_native_profit_feed,
    probe_dde,
    probe_excel_rtd,
    read_profit_export_state,
)
from profit_superdom_ui import (
    ProfitUiClient,
    RelativePoint,
    SuperDomCalibration,
    discover_latest_profile,
    prepare_profit_settings,
)


APP_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = APP_DIR / "superdom_python_config.json"
DEFAULT_CALIBRATION = APP_DIR / "superdom_ui_calibration.json"


class ApiOrderGateway:
    def __init__(self, calibration_file: Path) -> None:
        self.calibration_file = calibration_file

    def _load(self) -> tuple[ProfitUiClient, SuperDomCalibration]:
        calibration = SuperDomCalibration.load(str(self.calibration_file))
        ui = ProfitUiClient()
        ui.connect()
        ui.ensure_superdom()
        return ui, calibration

    def _set_qty(self, ui: ProfitUiClient, point: RelativePoint | None, contracts: int) -> None:
        if point is None:
            return
        ui.set_quantity(point, contracts)

    def buy_market(self, contracts: int, *, live: bool) -> dict[str, Any]:
        if not live:
            return {"action": "buy_market", "contracts": contracts, "dry_run": True}
        ui, calibration = self._load()
        self._set_qty(ui, calibration.qty_field, contracts)
        if calibration.buy_market is None:
            raise RuntimeError("Botao Compra Mercado nao calibrado.")
        ui.click_relative(calibration.buy_market)
        ui.confirm_popups()
        return {"action": "buy_market", "contracts": contracts, "dry_run": False}

    def sell_market(self, contracts: int, *, live: bool) -> dict[str, Any]:
        if not live:
            return {"action": "sell_market", "contracts": contracts, "dry_run": True}
        ui, calibration = self._load()
        self._set_qty(ui, calibration.qty_field, contracts)
        if calibration.sell_market is None:
            raise RuntimeError("Botao Venda Mercado nao calibrado.")
        ui.click_relative(calibration.sell_market)
        ui.confirm_popups()
        return {"action": "sell_market", "contracts": contracts, "dry_run": False}

    def flatten(self, *, live: bool) -> dict[str, Any]:
        if not live:
            return {"action": "flatten", "dry_run": True}
        ui, calibration = self._load()
        if calibration.zero_position is None:
            raise RuntimeError("Botao Zerar nao calibrado.")
        ui.click_relative(calibration.zero_position)
        ui.confirm_popups()
        return {"action": "flatten", "dry_run": False}


class NativeApiState:
    def __init__(self, config_path: Path, calibration_file: Path) -> None:
        self.config_path = config_path
        self.calibration_file = calibration_file

    def _asset_from_query(self, query: dict[str, list[str]]) -> str:
        if query.get("asset"):
            return str(query["asset"][0]).strip().upper()
        if self.config_path.exists():
            payload = json.loads(self.config_path.read_text(encoding="utf-8"))
            return str(payload.get("asset", "WINJ26")).strip().upper()
        return "WINJ26"

    def health(self, asset: str, *, full: bool = False) -> dict[str, Any]:
        ui = ProfitUiClient()
        ui.connect()
        try:
            ui.ensure_superdom()
        except Exception:
            pass
        result = {
            "asset": asset,
            "profit_ui": ui.describe(),
            "native_export": read_profit_export_state(asset=asset),
            "calibration_exists": self.calibration_file.exists(),
        }
        if full:
            result["rtd"] = asdict(probe_excel_rtd(asset))
            result["dde"] = asdict(probe_dde(asset))
        return result

    def prepare(self) -> dict[str, Any]:
        profile = discover_latest_profile()
        if profile is None:
            raise RuntimeError("Nao encontrei o perfil do Profit em AppData.")
        return {
            "ui": prepare_profit_settings(profile),
            "native": prepare_native_profit_feed(profile),
        }

    def order(self, action: str, contracts: int, *, live: bool) -> dict[str, Any]:
        gateway = ApiOrderGateway(self.calibration_file)
        if action == "buy_market":
            return gateway.buy_market(contracts, live=live)
        if action == "sell_market":
            return gateway.sell_market(contracts, live=live)
        if action == "flatten":
            return gateway.flatten(live=live)
        raise RuntimeError(f"Acao de ordem invalida: {action}")


class NativeApiHandler(BaseHTTPRequestHandler):
    state: NativeApiState

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        asset = self.state._asset_from_query(query)
        full = str(query.get("full", ["0"])[0]).strip() in {"1", "true", "True"}
        try:
            if parsed.path == "/health":
                self._write_json(HTTPStatus.OK, self.state.health(asset, full=full))
                return
            self._write_json(HTTPStatus.NOT_FOUND, {"error": "Rota nao encontrada."})
        except Exception as exc:
            self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        payload = json.loads(raw.decode("utf-8") or "{}")
        try:
            if parsed.path == "/prepare":
                self._write_json(HTTPStatus.OK, self.state.prepare())
                return
            if parsed.path == "/order":
                action = str(payload.get("action", "")).strip()
                contracts = int(payload.get("contracts", 1))
                live = bool(payload.get("live", False))
                self._write_json(HTTPStatus.OK, self.state.order(action, contracts, live=live))
                return
            self._write_json(HTTPStatus.NOT_FOUND, {"error": "Rota nao encontrada."})
        except Exception as exc:
            self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def log_message(self, format: str, *args: object) -> None:
        return

    def _write_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=True, indent=2).encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def build_server(host: str, port: int, config_path: Path, calibration_file: Path) -> ThreadingHTTPServer:
    handler_cls = type("BoundNativeApiHandler", (NativeApiHandler,), {})
    handler_cls.state = NativeApiState(config_path, calibration_file)
    return ThreadingHTTPServer((host, port), handler_cls)


def main() -> None:
    parser = argparse.ArgumentParser(description="Servico HTTP local para feed nativo e ordens do SuperDOM.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--calibration", default=str(DEFAULT_CALIBRATION))
    args = parser.parse_args()

    server = build_server(args.host, args.port, Path(args.config), Path(args.calibration))
    print(
        json.dumps(
            {
                "service": "superdom_native_api",
                "url": f"http://{args.host}:{args.port}",
                "health": f"http://{args.host}:{args.port}/health",
            },
            ensure_ascii=True,
        ),
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()

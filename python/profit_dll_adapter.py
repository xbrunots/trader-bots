from __future__ import annotations

import json
import os
import threading
import time
from ctypes import CFUNCTYPE, WINFUNCTYPE, WinDLL, c_bool, c_char_p, c_double, c_float, c_int, c_longlong, c_short, c_uint, c_void_p
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from profit_market_data import DataProbeResult, MarketSnapshot


MARKET_EXPORT_CANDIDATES = {
    "initialize": ("DLLInitializeMarketLogin", "DLLInitializeLogin", "DLLInitialize"),
    "subscribe_ticker": ("SubscribeTicker",),
    "subscribe_offer_book": ("SubscribeOfferBook",),
    "subscribe_price_book": ("SubscribePriceBook",),
}

ORDER_EXPORT_CANDIDATES = {
    "buy_limit": ("SendBuyOrder", "SendBuyLimitOrder"),
    "sell_limit": ("SendSellOrder", "SendSellLimitOrder"),
    "buy_market": ("SendBuyMarketOrder", "SendBuyOrder"),
    "sell_market": ("SendSellMarketOrder", "SendSellOrder"),
    "change_order": ("SendChangeOrder",),
    "cancel_order": ("SendCancelOrder",),
    "cancel_all_orders": ("SendCancelAllOrders", "SendCancelAllOrdersOfTicker"),
    "zero_position": ("SendZeroPosition",),
}

CALLBACK_EXPORT_CANDIDATES = {
    "trade_callback": ("SetTradeCallback", "SetNewTradeCallback"),
    "tiny_book_callback": ("SetTinyBookCallback",),
    "offer_book_callback": ("SetOfferBookCallback",),
    "price_book_callback": ("SetPriceBookCallback",),
    "order_callback": ("SetOrderCallback", "SetOrderChangeCallback", "SetOrderEventCallback"),
}

CTYPE_MAP = {
    "void": None,
    "bool": c_bool,
    "int": c_int,
    "uint": c_uint,
    "short": c_short,
    "longlong": c_longlong,
    "float": c_float,
    "double": c_double,
    "string": c_char_p,
    "pointer": c_void_p,
}


@dataclass(slots=True)
class ProfitDllStatus:
    dll_path: Optional[Path]
    loaded: bool
    missing_exports: list[str]
    notes: list[str]
    signature_spec_path: Optional[Path] = None
    signature_spec_loaded: bool = False
    missing_market_exports: list[str] = field(default_factory=list)
    missing_order_exports: list[str] = field(default_factory=list)
    missing_callback_exports: list[str] = field(default_factory=list)
    missing_signature_exports: list[str] = field(default_factory=list)
    missing_callback_specs: list[str] = field(default_factory=list)
    resolved_exports: dict[str, str] = field(default_factory=dict)
    routing_ready: bool = False
    market_ready: bool = False
    callbacks_ready: bool = False
    execution_ready: bool = False
    blocking_reason: Optional[str] = None


@dataclass(slots=True)
class ProfitDllOrderResult:
    action: str
    export_name: str
    asset: str
    price: Optional[float]
    contracts: int
    result: Any


class ProfitDllAdapter:
    def __init__(self, dll_path: Optional[str] = None) -> None:
        self.dll_path = Path(dll_path) if dll_path else self._discover_dll_path()
        self.dll: Optional[WinDLL] = None
        self.signature_spec_path: Optional[Path] = None
        self.signature_spec: dict[str, Any] = {}
        self._functions: dict[str, Any] = {}
        self._callback_handles: dict[str, Any] = {}
        self._status: Optional[ProfitDllStatus] = None

    @staticmethod
    def candidate_paths() -> Iterable[Path]:
        env_path = os.environ.get("PROFIT_DLL_PATH")
        if env_path:
            yield Path(env_path)

        common_paths = (
            Path(r"S:\jocksoft\profit\profitdll\ProfitDLL.dll"),
            Path(r"C:\Users\xbrun\AppData\Roaming\Nelogica\Profit\ProfitDLL.dll"),
            Path(r"C:\Users\xbrun\AppData\Roaming\Nelogica\Profit\x64\ProfitDLL.dll"),
            Path(r"C:\Nelogica\Profit\ProfitDLL.dll"),
            Path(r"C:\Program Files\Nelogica\Profit\ProfitDLL.dll"),
            Path(r"C:\Program Files (x86)\Nelogica\Profit\ProfitDLL.dll"),
            Path(r"C:\Users\xbrun\Downloads\ProfitDLL.dll"),
        )
        for path in common_paths:
            yield path

    @staticmethod
    def signature_spec_candidates() -> Iterable[Path]:
        env_path = os.environ.get("PROFIT_DLL_SIGNATURE_SPEC")
        if env_path:
            yield Path(env_path)
        yield Path(r"S:\jocksoft\profit\profitdll\signatures.json")
        yield Path(r"S:\jocksoft\profit\profitdll\signatures.local.json")

    def _discover_dll_path(self) -> Optional[Path]:
        for path in self.candidate_paths():
            if path.exists():
                return path
        return None

    def _load_signature_spec(self) -> tuple[Optional[Path], dict[str, Any]]:
        for path in self.signature_spec_candidates():
            if path.exists():
                try:
                    return path, json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    return path, {}
        return None, {}

    def _resolve_exports(self, candidates: dict[str, tuple[str, ...]]) -> tuple[dict[str, str], list[str]]:
        resolved: dict[str, str] = {}
        missing: list[str] = []
        if self.dll is None:
            return resolved, list(candidates.keys())
        for alias, names in candidates.items():
            export_name = next((name for name in names if hasattr(self.dll, name)), None)
            if export_name is None:
                missing.append(alias)
            else:
                resolved[alias] = export_name
        return resolved, missing

    def _signature_exports_for(self, resolved_exports: dict[str, str]) -> list[str]:
        exports_payload = self.signature_spec.get("exports", {})
        if not isinstance(exports_payload, dict):
            return list(resolved_exports.values())
        return [export_name for export_name in resolved_exports.values() if export_name not in exports_payload]

    def _callback_specs_for(self, callback_exports: dict[str, str]) -> list[str]:
        callbacks_payload = self.signature_spec.get("callbacks", {})
        if not isinstance(callbacks_payload, dict):
            return list(callback_exports.keys())
        return [alias for alias in callback_exports if alias not in callbacks_payload]

    def load(self) -> ProfitDllStatus:
        notes: list[str] = []

        if not self.dll_path:
            notes.append("ProfitDLL.dll nao foi encontrada em caminhos padrao nem em PROFIT_DLL_PATH.")
            status = ProfitDllStatus(dll_path=None, loaded=False, missing_exports=[], notes=notes, blocking_reason=notes[-1])
            self._status = status
            return status

        if not self.dll_path.exists():
            notes.append(f"Caminho informado nao existe: {self.dll_path}")
            status = ProfitDllStatus(
                dll_path=self.dll_path,
                loaded=False,
                missing_exports=[],
                notes=notes,
                blocking_reason=notes[-1],
            )
            self._status = status
            return status

        self.dll = WinDLL(str(self.dll_path))
        self.signature_spec_path, self.signature_spec = self._load_signature_spec()
        market_exports, missing_market_exports = self._resolve_exports(MARKET_EXPORT_CANDIDATES)
        order_exports, missing_order_exports = self._resolve_exports(ORDER_EXPORT_CANDIDATES)
        callback_exports, missing_callback_exports = self._resolve_exports(CALLBACK_EXPORT_CANDIDATES)
        resolved_exports = {**market_exports, **order_exports, **callback_exports}

        signature_ready = bool(self.signature_spec)
        missing_signature_exports: list[str] = []
        missing_callback_specs: list[str] = []
        if not signature_ready:
            notes.append("Arquivo de assinatura da ProfitDLL nao foi encontrado. Sem ele, a camada ctypes fica bloqueada por seguranca.")
            missing_signature_exports = list(resolved_exports.values())
            missing_callback_specs = list(callback_exports.keys())
        else:
            missing_signature_exports = self._signature_exports_for(resolved_exports)
            missing_callback_specs = self._callback_specs_for(callback_exports)
            if missing_signature_exports:
                notes.append("A DLL foi encontrada, mas o mapa de assinaturas ainda nao cobre todos os exports necessarios.")
            if missing_callback_specs:
                notes.append("A DLL foi encontrada, mas o mapa de callbacks ainda nao cobre os handlers necessarios para feed nativo.")

        if missing_market_exports:
            notes.append(f"Faltam exports de mercado: {', '.join(missing_market_exports)}.")
        if missing_order_exports:
            notes.append(f"Faltam exports de roteamento: {', '.join(missing_order_exports)}.")
        if missing_callback_exports:
            notes.append(f"Faltam exports de callbacks: {', '.join(missing_callback_exports)}.")
        if missing_callback_specs:
            notes.append(f"Faltam especificacoes de callbacks: {', '.join(missing_callback_specs)}.")

        routing_ready = not missing_order_exports and signature_ready and not missing_signature_exports
        market_ready = not missing_market_exports and signature_ready and not missing_signature_exports
        callbacks_ready = not missing_callback_exports and signature_ready and not missing_signature_exports and not missing_callback_specs
        execution_ready = routing_ready and market_ready and callbacks_ready

        blocking_reason = None
        if missing_order_exports:
            blocking_reason = "A ProfitDLL foi encontrada, mas faltam exports de roteamento de ordens."
        elif missing_market_exports:
            blocking_reason = "A ProfitDLL foi encontrada, mas faltam exports de market data."
        elif not signature_ready:
            blocking_reason = "A ProfitDLL foi encontrada, mas falta o arquivo oficial de assinaturas para a camada ctypes."
        elif missing_signature_exports:
            blocking_reason = "A ProfitDLL foi encontrada, mas o arquivo de assinaturas nao cobre todos os exports usados."
        elif missing_callback_exports:
            blocking_reason = "A ProfitDLL foi encontrada, mas faltam exports de callbacks para o feed nativo."
        elif missing_callback_specs:
            blocking_reason = "A ProfitDLL foi encontrada, mas o arquivo de callbacks ainda nao descreve os handlers do feed nativo."

        status = ProfitDllStatus(
            dll_path=self.dll_path,
            loaded=True,
            missing_exports=[*missing_market_exports, *missing_order_exports, *missing_callback_exports],
            notes=notes,
            signature_spec_path=self.signature_spec_path,
            signature_spec_loaded=signature_ready,
            missing_market_exports=missing_market_exports,
            missing_order_exports=missing_order_exports,
            missing_callback_exports=missing_callback_exports,
            missing_signature_exports=missing_signature_exports,
            missing_callback_specs=missing_callback_specs,
            resolved_exports=resolved_exports,
            routing_ready=routing_ready,
            market_ready=market_ready,
            callbacks_ready=callbacks_ready,
            execution_ready=execution_ready,
            blocking_reason=blocking_reason,
        )
        self._status = status
        return status

    @property
    def status(self) -> ProfitDllStatus:
        if self._status is None:
            return self.load()
        return self._status

    def _ctype_for_name(self, type_name: str):
        normalized = str(type_name).strip().lower()
        if normalized not in CTYPE_MAP:
            raise RuntimeError(f"Tipo ctypes nao suportado na assinatura ProfitDLL: {type_name}")
        return CTYPE_MAP[normalized]

    def _bind_function(self, export_name: str):
        if self.dll is None:
            raise RuntimeError("Carregue a DLL antes de usar funcoes nativas.")
        if export_name in self._functions:
            return self._functions[export_name]

        exports_payload = self.signature_spec.get("exports", {})
        if export_name not in exports_payload:
            raise RuntimeError(
                f"Export '{export_name}' nao existe no arquivo de assinaturas. Sem essa assinatura nao ha chamada ctypes segura."
            )
        signature = exports_payload[export_name]
        function = getattr(self.dll, export_name)
        argtypes = signature.get("argtypes", [])
        restype = signature.get("restype", "int")
        function.argtypes = [self._ctype_for_name(arg) for arg in argtypes]
        function.restype = self._ctype_for_name(restype)
        self._functions[export_name] = function
        return function

    def _callback_prototype(self, alias: str):
        callbacks_payload = self.signature_spec.get("callbacks", {})
        if alias not in callbacks_payload:
            raise RuntimeError(f"Callback '{alias}' nao existe no arquivo de assinaturas.")
        callback_spec = callbacks_payload[alias]
        argtypes = [self._ctype_for_name(arg) for arg in callback_spec.get("argtypes", [])]
        restype = self._ctype_for_name(callback_spec.get("restype", "void"))
        convention = str(callback_spec.get("calling_convention", "stdcall")).strip().lower()
        factory = CFUNCTYPE if convention == "cdecl" else WINFUNCTYPE
        return factory(restype, *argtypes)

    def callback_spec(self, alias: str) -> dict[str, Any]:
        callbacks_payload = self.signature_spec.get("callbacks", {})
        if alias not in callbacks_payload:
            raise RuntimeError(f"Callback '{alias}' nao esta descrito no arquivo de assinaturas.")
        return callbacks_payload[alias]

    def _call_alias(self, alias: str, *args: Any):
        status = self.status
        if not status.loaded:
            raise RuntimeError(status.blocking_reason or "ProfitDLL nao carregada.")
        export_name = status.resolved_exports.get(alias)
        if export_name is None:
            raise RuntimeError(f"Export '{alias}' nao foi encontrada na ProfitDLL.")
        function = self._bind_function(export_name)
        encoded_args = [arg.encode("utf-8") if isinstance(arg, str) else arg for arg in args]
        return export_name, function(*encoded_args)

    def initialize_market_data(self, *args: Any) -> dict[str, Any]:
        if not self.status.market_ready:
            raise RuntimeError(self.status.blocking_reason or "ProfitDLL ainda nao esta pronta para market data.")
        export_name, result = self._call_alias("initialize", *args)
        return {"action": "initialize_market_data", "export_name": export_name, "result": result}

    def bootstrap_market_data(self, args: Optional[list[Any]] = None) -> dict[str, Any]:
        bootstrap_payload = self.signature_spec.get("bootstrap", {})
        bootstrap_args = args if args is not None else bootstrap_payload.get("args", [])
        if not isinstance(bootstrap_args, list):
            raise RuntimeError("O bootstrap da ProfitDLL precisa receber uma lista de argumentos.")
        return self.initialize_market_data(*bootstrap_args)

    def subscribe_market(self, ticker: str, bolsa: str = "F") -> dict[str, Any]:
        if not ticker:
            raise ValueError("Informe o ticker para assinar o fluxo.")
        if not self.status.market_ready:
            raise RuntimeError(self.status.blocking_reason or "ProfitDLL ainda nao esta pronta para assinar market data.")
        export_name, result = self._call_alias("subscribe_ticker", ticker, bolsa)
        return {"action": "subscribe_market", "export_name": export_name, "asset": ticker, "result": result}

    def subscribe_order_flow(self, ticker: str, bolsa: str = "F") -> list[dict[str, Any]]:
        if not ticker:
            raise ValueError("Informe o ticker para assinar o fluxo.")
        results = [self.subscribe_market(ticker, bolsa)]
        for alias in ("subscribe_offer_book", "subscribe_price_book"):
            export_name = self.status.resolved_exports.get(alias)
            if export_name is None:
                continue
            bound = self._bind_function(export_name)
            result = bound(ticker.encode("utf-8"), bolsa.encode("utf-8"))
            results.append(
                {
                    "action": alias,
                    "export_name": export_name,
                    "asset": ticker,
                    "result": result,
                }
            )
        return results

    def buy_limit(self, asset: str, price: float, contracts: int = 1) -> ProfitDllOrderResult:
        return self._order_call("buy_limit", asset, price, contracts)

    def sell_limit(self, asset: str, price: float, contracts: int = 1) -> ProfitDllOrderResult:
        return self._order_call("sell_limit", asset, price, contracts)

    def buy_market(self, asset: str, contracts: int = 1) -> ProfitDllOrderResult:
        return self._order_call("buy_market", asset, None, contracts)

    def sell_market(self, asset: str, contracts: int = 1) -> ProfitDllOrderResult:
        return self._order_call("sell_market", asset, None, contracts)

    def change_order(self, order_id: int, price: float, contracts: int = 1) -> ProfitDllOrderResult:
        if contracts != 1:
            raise RuntimeError("A camada ProfitDLL do hub trava a quantidade em 1 contrato por operacao.")
        export_name, result = self._call_alias("change_order", int(order_id), float(price), int(contracts))
        return ProfitDllOrderResult("change_order", export_name, "", price, contracts, result)

    def cancel_order(self, order_id: int) -> ProfitDllOrderResult:
        export_name, result = self._call_alias("cancel_order", int(order_id))
        return ProfitDllOrderResult("cancel_order", export_name, "", None, 1, result)

    def cancel_all_orders(self, asset: str) -> ProfitDllOrderResult:
        export_name, result = self._call_alias("cancel_all_orders", asset)
        return ProfitDllOrderResult("cancel_all_orders", export_name, asset, None, 1, result)

    def zero_position(self, asset: str) -> ProfitDllOrderResult:
        export_name, result = self._call_alias("zero_position", asset)
        return ProfitDllOrderResult("zero_position", export_name, asset, None, 1, result)

    def register_callbacks(self, **handlers: Callable[..., None]) -> dict[str, str]:
        if not self.status.callbacks_ready:
            raise RuntimeError(
                self.status.blocking_reason
                or "A ProfitDLL ainda nao esta pronta para registrar callbacks do feed nativo."
            )
        registered: dict[str, str] = {}
        for alias, handler in handlers.items():
            if handler is None:
                continue
            export_name = self.status.resolved_exports.get(alias)
            if export_name is None:
                continue
            setter = self._bind_function(export_name)
            prototype = self._callback_prototype(alias)

            def _wrap(user_handler: Callable[..., None]):
                def _handler(*cb_args):
                    user_handler(*cb_args)

                return _handler

            callback_handle = prototype(_wrap(handler))
            setter(callback_handle)
            self._callback_handles[alias] = callback_handle
            registered[alias] = export_name
        return registered

    def _order_call(self, alias: str, asset: str, price: Optional[float], contracts: int) -> ProfitDllOrderResult:
        if contracts != 1:
            raise RuntimeError("A camada ProfitDLL do hub trava a quantidade em 1 contrato por operacao.")
        if not self.status.execution_ready:
            raise RuntimeError(self.status.blocking_reason or "A ProfitDLL ainda nao esta pronta para roteamento.")
        args: list[Any] = [asset]
        if price is not None:
            args.append(float(price))
        args.append(int(contracts))
        export_name, result = self._call_alias(alias, *args)
        return ProfitDllOrderResult(alias, export_name, asset, price, contracts, result)


def inspect_profit_dll(dll_path: Optional[str] = None) -> ProfitDllStatus:
    adapter = ProfitDllAdapter(dll_path=dll_path)
    return adapter.load()


class ProfitDllMarketClient:
    def __init__(self, adapter: ProfitDllAdapter, asset: str, *, bolsa: str = "F", init_args: Optional[list[Any]] = None) -> None:
        self.adapter = adapter
        self.asset = asset.upper()
        self.bolsa = bolsa
        self.init_args = list(init_args or [])
        self._lock = threading.Lock()
        self._latest_snapshot: Optional[MarketSnapshot] = None
        self._latest_error: Optional[str] = None
        self._trade_count = 0.0
        self._traded_qty = 0.0
        self._volume_financial = 0.0
        self._aggr_buy = 0.0
        self._aggr_sell = 0.0
        self._connected = False

    def _field_value(self, args: tuple[Any, ...], mapping: dict[str, Any], key: str, default: Any = None) -> Any:
        index = mapping.get(key)
        if index is None:
            return default
        try:
            return args[int(index)]
        except Exception:
            return default

    def _float_value(self, args: tuple[Any, ...], mapping: dict[str, Any], key: str, default: float = 0.0) -> float:
        raw = self._field_value(args, mapping, key, default)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        try:
            return float(raw)
        except Exception:
            return default

    def _timestamp_for(self, args: tuple[Any, ...], mapping: dict[str, Any]) -> datetime:
        epoch_ms = self._field_value(args, mapping, "ts_epoch_ms")
        if epoch_ms is not None:
            try:
                return datetime.fromtimestamp(float(epoch_ms) / 1000.0)
            except Exception:
                pass
        return datetime.now()

    def _side_for(self, args: tuple[Any, ...], mapping: dict[str, Any]) -> str:
        raw = self._field_value(args, mapping, "side", "unknown")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        normalized = str(raw).strip().lower()
        side_values = mapping.get("side_values", {})
        if isinstance(side_values, dict):
            normalized = str(side_values.get(str(raw), normalized)).strip().lower()
        if normalized in {"buy", "compra", "bid", "agressor_compra"}:
            return "buy"
        if normalized in {"sell", "venda", "ask", "agressor_venda"}:
            return "sell"
        return "unknown"

    def _apply_snapshot(self, ts: datetime, *, last_price: Optional[float] = None, bid_price: Optional[float] = None, ask_price: Optional[float] = None, bid_size: Optional[float] = None, ask_size: Optional[float] = None) -> None:
        with self._lock:
            current = self._latest_snapshot
            self._latest_snapshot = MarketSnapshot(
                ts=ts,
                asset=self.asset,
                last_price=last_price if last_price is not None else (current.last_price if current else 0.0),
                bid_price=bid_price if bid_price is not None else (current.bid_price if current else 0.0),
                ask_price=ask_price if ask_price is not None else (current.ask_price if current else 0.0),
                volume_financial=self._volume_financial,
                trade_count=self._trade_count,
                traded_qty=self._traded_qty,
                bid_size=bid_size if bid_size is not None else (current.bid_size if current else None),
                ask_size=ask_size if ask_size is not None else (current.ask_size if current else None),
                bid_volume=bid_size if bid_size is not None else (current.bid_volume if current else None),
                ask_volume=ask_size if ask_size is not None else (current.ask_volume if current else None),
                aggr_balance=self._aggr_buy - self._aggr_sell,
                aggr_buy=self._aggr_buy,
                aggr_sell=self._aggr_sell,
            )

    def _on_trade_callback(self, *args: Any) -> None:
        callback_spec = self.adapter.callback_spec("trade_callback")
        mapping = dict(callback_spec.get("field_map", {}))
        ts = self._timestamp_for(args, mapping)
        price = self._float_value(args, mapping, "price")
        qty = max(self._float_value(args, mapping, "qty", 1.0), 0.0)
        side = self._side_for(args, mapping)
        self._trade_count += 1.0
        self._traded_qty += qty
        self._volume_financial += price * qty
        if side == "buy":
            self._aggr_buy += qty
        elif side == "sell":
            self._aggr_sell += qty
        self._apply_snapshot(ts, last_price=price)

    def _on_tiny_book_callback(self, *args: Any) -> None:
        callback_spec = self.adapter.callback_spec("tiny_book_callback")
        mapping = dict(callback_spec.get("field_map", {}))
        ts = self._timestamp_for(args, mapping)
        bid_price = self._float_value(args, mapping, "bid_price")
        ask_price = self._float_value(args, mapping, "ask_price")
        bid_size = self._float_value(args, mapping, "bid_size")
        ask_size = self._float_value(args, mapping, "ask_size")
        self._apply_snapshot(ts, bid_price=bid_price, ask_price=ask_price, bid_size=bid_size, ask_size=ask_size)

    def _on_order_callback(self, *args: Any) -> None:
        return

    def connect(self) -> None:
        if not self.adapter.status.execution_ready:
            raise RuntimeError(self.adapter.status.blocking_reason or "A ProfitDLL ainda nao esta pronta para feed e roteamento nativos.")
        bootstrap_result = self.adapter.bootstrap_market_data(self.init_args or None)
        if int(bootstrap_result.get("result", 0)) < 0:
            raise RuntimeError(f"Bootstrap da ProfitDLL retornou falha: {bootstrap_result}")
        self.adapter.register_callbacks(
            trade_callback=self._on_trade_callback,
            tiny_book_callback=self._on_tiny_book_callback,
            order_callback=self._on_order_callback,
        )
        self.adapter.subscribe_order_flow(self.asset, self.bolsa)
        self._connected = True

    def snapshot(self) -> Optional[MarketSnapshot]:
        with self._lock:
            return self._latest_snapshot

    def probe(self) -> DataProbeResult:
        deadline = time.time() + 8.0
        snapshot = self.snapshot()
        while snapshot is None and time.time() < deadline:
            time.sleep(0.2)
            snapshot = self.snapshot()
        if snapshot is None:
            return DataProbeResult(
                source="profit_dll",
                ok=False,
                details={
                    "asset": self.asset,
                    "error": self._latest_error or "Sem callbacks validos da ProfitDLL dentro do timeout.",
                },
            )
        return DataProbeResult(
            source="profit_dll",
            ok=True,
            details={
                "asset": snapshot.asset,
                "last_price": snapshot.last_price,
                "bid_price": snapshot.bid_price,
                "ask_price": snapshot.ask_price,
            },
        )

    def close(self) -> None:
        self._connected = False


if __name__ == "__main__":
    status = inspect_profit_dll()
    print(f"dll_path={status.dll_path}")
    print(f"loaded={status.loaded}")
    print(f"signature_spec_path={status.signature_spec_path}")
    print(f"signature_spec_loaded={status.signature_spec_loaded}")
    print(f"routing_ready={status.routing_ready}")
    print(f"market_ready={status.market_ready}")
    print(f"callbacks_ready={status.callbacks_ready}")
    print(f"execution_ready={status.execution_ready}")
    print(f"missing_exports={','.join(status.missing_exports) if status.missing_exports else 'none'}")
    print(f"missing_signature_exports={','.join(status.missing_signature_exports) if status.missing_signature_exports else 'none'}")
    print(f"missing_callback_specs={','.join(status.missing_callback_specs) if status.missing_callback_specs else 'none'}")
    if status.blocking_reason:
        print(f"blocking_reason={status.blocking_reason}")
    for note in status.notes:
        print(f"note={note}")

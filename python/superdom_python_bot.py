from __future__ import annotations

import argparse
import json
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from profit_dll_adapter import ProfitDllAdapter, ProfitDllMarketClient, ProfitDllStatus, inspect_profit_dll
from profit_market_data import (
    DataProbeResult,
    MarketSnapshot,
    ProfitDdeClient,
    ProfitExcelRtdClient,
    prepare_native_profit_feed,
    probe_dde,
    probe_excel_rtd,
    read_profit_export_state,
)
from profit_superdom_ui import (
    BottomPositionState,
    DomLadderLevel,
    RelativePoint,
    ProfitUiClient,
    SuperDomCalibration,
    discover_latest_profile,
    prepare_profit_settings,
)
from superdom_engine_core import (
    EngineConfig,
    EvaluationSnapshot,
    Signal,
    Side,
    SuperDomScalpEngine,
    TinyBookEvent,
    TradeEvent,
)


@dataclass(slots=True)
class BotPosition:
    side: Side
    entry_price: float
    opened_at: datetime
    best_price: float
    stop_price: float
    target_price: float
    signal_score: int
    stop_order_price: Optional[float] = None
    target_order_price: Optional[float] = None
    runner_active: bool = False
    strategy_name: str = ""
    reasons: list[str] = field(default_factory=list)


@dataclass(slots=True)
class BotConfig:
    asset: str
    contracts: int
    poll_interval_ms: int
    dry_run: bool
    target_points: float
    stop_points: float
    breakeven_trigger: float
    breakeven_offset: float
    trailing_trigger: float
    trailing_distance: float
    time_stop_ms: int
    min_progress_points: float
    max_daily_loss: float
    max_consecutive_losses: int
    source_priority: list[str]
    indicator_ids: dict[str, int]
    strategy_toggles: dict[str, bool]
    calibration_file: str
    min_signal_score: int
    engine_profile: str
    telemetry_interval_ms: int
    execution_backend: str
    dll_bolsa: str
    dll_init_args: list[object]

    @classmethod
    def load(cls, path: str) -> "BotConfig":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            asset=payload["asset"].upper(),
            contracts=int(payload.get("contracts", 1)),
            poll_interval_ms=int(payload.get("poll_interval_ms", 250)),
            dry_run=bool(payload.get("dry_run", True)),
            target_points=float(payload.get("target_points", 25.0)),
            stop_points=float(payload.get("stop_points", 20.0)),
            breakeven_trigger=float(payload.get("breakeven_trigger", 12.0)),
            breakeven_offset=float(payload.get("breakeven_offset", 2.0)),
            trailing_trigger=float(payload.get("trailing_trigger", 18.0)),
            trailing_distance=float(payload.get("trailing_distance", 8.0)),
            time_stop_ms=int(payload.get("time_stop_ms", 4000)),
            min_progress_points=float(payload.get("min_progress_points", 6.0)),
            max_daily_loss=float(payload.get("max_daily_loss", -150.0)),
            max_consecutive_losses=int(payload.get("max_consecutive_losses", 3)),
            source_priority=list(payload.get("source_priority", ["rtd_excel", "dde"])),
            indicator_ids=dict(payload.get("indicator_ids", {})),
            strategy_toggles=dict(
                payload.get(
                    "strategy_toggles",
                    {
                        "dom_imbalance": True,
                        "liquidity_pull": True,
                        "absorption_reversal": True,
                        "momentum_breakout": True,
                        "vwap_reversion": True,
                    },
                )
            ),
            calibration_file=str(payload.get("calibration_file", "superdom_ui_calibration.json")),
            min_signal_score=int(payload.get("min_signal_score", 5)),
            engine_profile=str(payload.get("engine_profile", "balanced")),
            telemetry_interval_ms=int(payload.get("telemetry_interval_ms", 1500)),
            execution_backend=str(payload.get("execution_backend", "dll")).strip().lower(),
            dll_bolsa=str(payload.get("dll_bolsa", "F")).strip().upper() or "F",
            dll_init_args=list(payload.get("dll_init_args", [])),
        )


@dataclass(slots=True)
class PendingOrder:
    side: Side
    price: float
    placed_at: datetime
    score: int
    point_x: int
    point_y: int
    base_signature: dict[str, float] = field(default_factory=dict)
    placed_signature: dict[str, float] = field(default_factory=dict)
    visually_confirmed: bool = False
    strategy_name: str = ""
    reasons: list[str] = field(default_factory=list)
    touches: int = 0
    missing_confirms: int = 0
    stop_points_override: Optional[float] = None
    target_points_override: Optional[float] = None


@dataclass(slots=True)
class PendingMarketEntry:
    side: Side
    expected_entry_price: float
    placed_at: datetime
    score: int
    stop_price: float
    target_price: float
    strategy_name: str = ""
    reasons: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PriceBar:
    start: datetime
    open: float
    high: float
    low: float
    close: float


def point_value_for_asset(asset: str) -> float:
    normalized = asset.upper()
    if normalized.startswith(("WIN", "IND")):
        return 1.0
    if normalized.startswith(("WDO", "DOL")):
        return 0.5
    return 1.0


def tick_size_for_asset(asset: str) -> float:
    normalized = asset.upper()
    if normalized.startswith(("WIN", "IND")):
        return 5.0
    if normalized.startswith(("WDO", "DOL")):
        return 0.5
    return 1.0


class SnapshotEventAdapter:
    def __init__(self) -> None:
        self._last: Optional[MarketSnapshot] = None

    def to_events(self, snapshot: MarketSnapshot) -> list[TinyBookEvent | TradeEvent]:
        events: list[TinyBookEvent | TradeEvent] = [
            TinyBookEvent(
                ts=snapshot.ts,
                bid_price=snapshot.bid_price,
                bid_size=snapshot.bid_size or snapshot.bid_volume or 0.0,
                ask_price=snapshot.ask_price,
                ask_size=snapshot.ask_size or snapshot.ask_volume or 0.0,
            )
        ]
        if self._last is not None:
            trade_event = self._trade_from_delta(snapshot, self._last)
            if trade_event is not None:
                events.append(trade_event)
        self._last = snapshot
        return events

    def _trade_from_delta(self, current: MarketSnapshot, previous: MarketSnapshot) -> Optional[TradeEvent]:
        price_changed = current.last_price != previous.last_price
        trades_changed = current.trade_count > previous.trade_count
        qty_delta = max(current.traded_qty - previous.traded_qty, 0.0)
        if not price_changed and not trades_changed and qty_delta <= 0:
            return None

        if qty_delta <= 0:
            qty_delta = max(current.trade_count - previous.trade_count, 1.0)

        aggr_delta = None
        if current.aggr_balance is not None and previous.aggr_balance is not None:
            aggr_delta = current.aggr_balance - previous.aggr_balance

        side = Side.UNKNOWN
        if aggr_delta is not None:
            if aggr_delta > 0:
                side = Side.BUY
            elif aggr_delta < 0:
                side = Side.SELL
        if side == Side.UNKNOWN:
            if current.last_price >= previous.ask_price or current.last_price >= current.ask_price:
                side = Side.BUY
            elif current.last_price <= previous.bid_price or current.last_price <= current.bid_price:
                side = Side.SELL
            elif current.last_price > previous.last_price:
                side = Side.BUY
            elif current.last_price < previous.last_price:
                side = Side.SELL

        return TradeEvent(
            ts=current.ts,
            price=current.last_price,
            qty=qty_delta,
            side=side,
        )


def build_engine_config(config: BotConfig) -> EngineConfig:
    point_value = point_value_for_asset(config.asset)
    tick_size = tick_size_for_asset(config.asset)
    if config.engine_profile == "proflix":
        return EngineConfig(
            profile="proflix",
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=900,
            book_window_ms=3000,
            volume_profile_window_ms=120000,
            delta_window_ms=1500,
            absorption_window_ms=1800,
            tape_window_ms=1800,
            price_window_ms=6000,
            min_delta=40.0,
            min_absorption_delta=55.0,
            min_tape_qty=40.0,
            min_top_imbalance=0.04,
            min_avg_top_imbalance=0.02,
            hvn_ratio=0.36,
            min_void_ticks=1,
            max_poc_distance_ticks=4,
            max_adverse_points=point_value * 60.0,
            max_extension_from_vwap=point_value * 90.0,
        )
    if config.engine_profile == "microstructure_balanced":
        return EngineConfig(
            profile="microstructure_balanced",
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=850,
            book_window_ms=5000,
            volume_profile_window_ms=2700000,
            delta_window_ms=5000,
            absorption_window_ms=3000,
            tape_window_ms=5000,
            price_window_ms=6000,
            min_delta=65.0,
            min_absorption_delta=85.0,
            min_tape_qty=75.0,
            min_top_imbalance=0.18,
            min_avg_top_imbalance=0.08,
            hvn_ratio=0.38,
            min_void_ticks=1,
            max_poc_distance_ticks=3,
            max_adverse_points=point_value * 25.0,
            max_extension_from_vwap=point_value * 40.0,
        )
    if config.engine_profile == "simons_flow":
        return EngineConfig(
            profile="simons_flow",
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=260,
            book_window_ms=900,
            volume_profile_window_ms=120000,
            delta_window_ms=800,
            absorption_window_ms=1100,
            tape_window_ms=950,
            price_window_ms=1800,
            min_delta=55.0,
            min_absorption_delta=80.0,
            min_tape_qty=60.0,
            min_top_imbalance=0.03,
            min_avg_top_imbalance=0.018,
            hvn_ratio=0.36,
            min_void_ticks=1,
            max_poc_distance_ticks=5,
            max_adverse_points=point_value * 60.0,
            max_extension_from_vwap=point_value * 85.0,
        )
    if config.engine_profile == "dom_bot":
        return EngineConfig(
            profile="dom_bot",
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=350,
            book_window_ms=900,
            volume_profile_window_ms=120000,
            delta_window_ms=850,
            absorption_window_ms=1100,
            tape_window_ms=950,
            price_window_ms=1600,
            min_delta=70.0,
            min_absorption_delta=90.0,
            min_tape_qty=70.0,
            min_top_imbalance=0.035,
            min_avg_top_imbalance=0.02,
            hvn_ratio=0.38,
            min_void_ticks=1,
            max_poc_distance_ticks=5,
            max_adverse_points=point_value * 60.0,
            max_extension_from_vwap=point_value * 80.0,
        )
    if config.engine_profile in {"bot_opus", "opus_market"}:
        return EngineConfig(
            profile=config.engine_profile,
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=220,
            book_window_ms=650,
            volume_profile_window_ms=90000,
            delta_window_ms=700,
            absorption_window_ms=850,
            tape_window_ms=780,
            price_window_ms=1200,
            min_delta=40.0,
            min_absorption_delta=55.0,
            min_tape_qty=45.0,
            min_top_imbalance=0.02,
            min_avg_top_imbalance=0.01,
            hvn_ratio=0.34,
            min_void_ticks=1,
            max_poc_distance_ticks=6,
            max_adverse_points=point_value * 70.0,
            max_extension_from_vwap=point_value * 90.0,
        )
    if config.engine_profile == "scalper_fluxo":
        return EngineConfig(
            profile="scalper_fluxo",
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=250,
            book_window_ms=700,
            volume_profile_window_ms=60000,
            delta_window_ms=500,
            absorption_window_ms=750,
            tape_window_ms=650,
            price_window_ms=900,
            min_delta=55.0,
            min_absorption_delta=75.0,
            min_tape_qty=50.0,
            min_top_imbalance=0.025,
            min_avg_top_imbalance=0.015,
            hvn_ratio=0.34,
            min_void_ticks=1,
            max_poc_distance_ticks=4,
            max_adverse_points=point_value * 45.0,
            max_extension_from_vwap=point_value * 75.0,
        )
    if config.engine_profile == "absorption":
        return EngineConfig(
            profile="absorption",
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=2200,
            delta_window_ms=1400,
            absorption_window_ms=2200,
            tape_window_ms=1800,
            price_window_ms=3200,
            min_delta=130.0,
            min_absorption_delta=170.0,
            min_tape_qty=140.0,
            min_top_imbalance=0.06,
            max_adverse_points=point_value * 45.0,
            max_extension_from_vwap=point_value * 80.0,
        )
    if config.engine_profile == "continuation":
        return EngineConfig(
            profile="continuation",
            tick_size=tick_size,
            strategy_toggles=dict(config.strategy_toggles),
            cooldown_ms=1000,
            delta_window_ms=900,
            absorption_window_ms=1200,
            tape_window_ms=1200,
            price_window_ms=2200,
            min_delta=190.0,
            min_absorption_delta=220.0,
            min_tape_qty=220.0,
            min_top_imbalance=0.11,
            max_adverse_points=point_value * 55.0,
            max_extension_from_vwap=point_value * 110.0,
        )
    return EngineConfig(
        profile="balanced",
        tick_size=tick_size,
        strategy_toggles=dict(config.strategy_toggles),
        max_adverse_points=point_value * 50.0,
        max_extension_from_vwap=point_value * 90.0,
    )


class SuperDomExecutor:
    def __init__(self, ui: ProfitUiClient, calibration: SuperDomCalibration, *, dry_run: bool, dom_click_entry: bool = False) -> None:
        self.ui = ui
        self.calibration = calibration
        self.dry_run = dry_run
        self.tick_size = calibration.tick_size
        self.dom_click_entry = dom_click_entry

    def place_limit(
        self,
        side: Side,
        price: float,
        reference_price: float,
        *,
        role: str,
        custom_point: Optional[RelativePoint] = None,
    ) -> dict[str, object]:
        button_point = self.calibration.buy_limit_button if side == Side.BUY else self.calibration.sell_limit_button
        using_price_button = role == "entry" and self.calibration.price_field is not None and button_point is not None
        point = custom_point
        if point is None:
            if using_price_button:
                point = button_point
            else:
                point = self.ui.dom_point_for_price(
                    self.calibration,
                    order_side=side.value,
                    reference_price=reference_price,
                    target_price=price,
                )
        if self.dry_run:
            if role == "entry" and self.dom_click_entry:
                receipt = self._button_action(
                    f"{role}_{side.value}_limit",
                    point,
                    button="left",
                    extra={"price": price, "entry_method": "dom_click"},
                )
            elif using_price_button:
                receipt = self._button_action(
                    f"{role}_{side.value}_limit",
                    button_point,
                    extra={"price": price, "entry_method": "price_button"},
                )
            else:
                receipt = self._action(f"{role}_{side.value}_limit", point, modifier="ctrl", extra={"price": price})
            return {
                "point": point,
                "changed": True,
                "before_signature": {},
                "after_signature": {},
                "receipt": receipt,
            }
        before_signature = {}
        if role == "entry" and self.dom_click_entry:
            before_signature = self.ui.dom_cell_signature(point, radius_x=24, radius_y=7)
            receipt = self._button_action(
                f"{role}_{side.value}_limit",
                point,
                button="left",
                extra={"price": price, "entry_method": "dom_click"},
            )
        elif using_price_button:
            self.ui.set_price(self.calibration.price_field, price, tick_size=self.tick_size)
            receipt = self._button_action(
                f"{role}_{side.value}_limit",
                button_point,
                extra={"price": price, "entry_method": "price_button"},
            )
        else:
            before_signature = self.ui.dom_cell_signature(point, radius_x=24, radius_y=7)
            receipt = self._action(f"{role}_{side.value}_limit", point, modifier="ctrl", extra={"price": price})
        time.sleep(0.14)
        after_signature = {}
        changed = True
        if before_signature:
            after_signature = self.ui.dom_cell_signature(point, radius_x=24, radius_y=7)
            changed = self.ui.dom_cell_changed(before_signature, after_signature)
        if not self.dry_run and not changed:
            if role == "entry" and self.dom_click_entry:
                fallback_receipt = self.ui.click_relative(point, button="left")
            elif using_price_button:
                fallback_receipt = self.ui.command_relative_fallback(point, modifier="ctrl")
            else:
                fallback_receipt = self.ui.command_relative_fallback(point, modifier="ctrl")
            time.sleep(0.12)
            retry_signature = self.ui.dom_cell_signature(point, radius_x=24, radius_y=7)
            changed = self.ui.dom_cell_changed(before_signature, retry_signature)
            receipt = {
                **receipt,
                "fallback_method": fallback_receipt.get("method"),
            }
            after_signature = retry_signature
        print(
            json.dumps(
                {
                    "kind": "executor_visual_check",
                    "action": f"{role}_{side.value}_limit",
                    "price": price,
                    "changed": changed,
                    "x": point.x,
                    "y": point.y,
                },
                ensure_ascii=True,
            ),
            flush=True,
        )
        return {
            "point": point,
            "changed": changed,
            "before_signature": before_signature,
            "after_signature": after_signature,
            "receipt": receipt,
        }

    def cancel_limit(
        self,
        side: Side,
        price: float,
        reference_price: float,
        *,
        role: str,
        custom_point: Optional[RelativePoint] = None,
    ) -> dict[str, object]:
        point = custom_point
        if point is None:
            if role == "entry" and self.calibration.cancel_all_and_zero is not None:
                point = self.calibration.cancel_all_and_zero
            else:
                point = self.ui.dom_point_for_price(
                    self.calibration,
                    order_side=side.value,
                    reference_price=reference_price,
                    target_price=price,
                )
        if self.dry_run and role == "entry" and self.dom_click_entry:
            receipt = self._button_action(
                f"cancel_{role}_{side.value}_limit",
                point,
                button="right",
                extra={"price": price},
            )
            return {"point": point, "receipt": receipt}
        if role == "entry" and self.dom_click_entry:
            receipt = self._button_action(f"cancel_{role}_{side.value}_limit", point, button="right", extra={"price": price})
            return {"point": point, "receipt": receipt}
        if role == "entry" and self.calibration.cancel_all_and_zero is not None:
            receipt = self._action("cancel_all_and_flatten", self.calibration.cancel_all_and_zero, extra={"price": price})
            return {"point": point, "receipt": receipt}
        receipt = self._action(f"cancel_{role}_{side.value}_limit", point, modifier="shift", extra={"price": price})
        return {"point": point, "receipt": receipt}

    def flatten(self) -> None:
        self._button_action("zero_position", self.calibration.zero_position)

    def cancel_all_and_flatten(self) -> None:
        point = self.calibration.cancel_all_and_zero or self.calibration.zero_position
        self._button_action("cancel_all_and_flatten", point)

    def set_contracts(self, contracts: int) -> None:
        if self.calibration.qty_field is None:
            raise RuntimeError("Campo Qtd nao foi calibrado.")
        if contracts <= 0:
            raise RuntimeError("Quantidade de contratos precisa ser maior que zero.")
        if contracts == 1:
            print(
                json.dumps(
                    {
                        "kind": "executor_result",
                        "action": "set_contracts",
                        "dry_run": self.dry_run,
                        "contracts": contracts,
                        "method": "contracts_skip_fixed_one",
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
            return
        if self.dry_run:
            print(
                json.dumps(
                    {
                        "kind": "executor_action",
                        "action": "set_contracts",
                        "dry_run": True,
                        "contracts": contracts,
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
            return
        self.ui.set_quantity(self.calibration.qty_field, contracts)
        print(
            json.dumps(
                {
                    "kind": "executor_result",
                    "action": "set_contracts",
                    "dry_run": False,
                    "contracts": contracts,
                },
                ensure_ascii=True,
            ),
            flush=True,
        )

    def place_market(self, side: Side) -> dict[str, object]:
        point = self.calibration.buy_market if side == Side.BUY else self.calibration.sell_market
        return self._button_action(f"entry_{side.value}_market", point)

    def set_reduce_only(self, enabled: bool) -> dict[str, object]:
        payload = {
            "kind": "executor_action",
            "action": "set_reduce_only",
            "dry_run": self.dry_run,
            "enabled": enabled,
        }
        if self.dry_run:
            print(json.dumps(payload, ensure_ascii=True), flush=True)
            return payload
        print(json.dumps(payload, ensure_ascii=True), flush=True)
        receipt = self.ui.set_reduce_only(enabled)
        result = {
            "kind": "executor_result",
            "action": "set_reduce_only",
            "dry_run": False,
            **receipt,
        }
        print(json.dumps(result, ensure_ascii=True), flush=True)
        return result

    def configure_bracket(self, target_points: int, stop_points: int) -> list[dict[str, object]]:
        actions: list[dict[str, object]] = []
        for action_name, callback in (
            (
                "set_gain_value",
                lambda: self.ui.set_gain_value(self.calibration.gain_value_field, target_points)
                if self.calibration.gain_value_field is not None
                else {"method": "gain_value_missing_skip", "value": target_points},
            ),
            (
                "set_loss_value",
                lambda: self.ui.set_loss_value(self.calibration.loss_value_field, stop_points)
                if self.calibration.loss_value_field is not None
                else {"method": "loss_value_missing_skip", "value": stop_points},
            ),
            ("set_gain_enabled", lambda: self.ui.set_gain_enabled(True)),
            ("set_loss_enabled", lambda: self.ui.set_loss_enabled(True)),
        ):
            payload = {"kind": "executor_action", "action": action_name, "dry_run": self.dry_run}
            print(json.dumps(payload, ensure_ascii=True), flush=True)
            if self.dry_run:
                actions.append(payload)
                continue
            try:
                receipt = callback()
                result = {
                    "kind": "executor_result",
                    "action": action_name,
                    "dry_run": False,
                    **receipt,
                }
            except Exception as exc:
                result = {
                    "kind": "executor_result",
                    "action": action_name,
                    "dry_run": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            print(json.dumps(result, ensure_ascii=True), flush=True)
            actions.append(result)
            time.sleep(0.05)
        return actions

    def neutralize_superdom(self) -> list[dict[str, object]]:
        actions: list[dict[str, object]] = []
        for action_name, callback in (
            ("set_strategy_none", lambda: self.ui.set_strategy_none(self.calibration)),
            ("set_gain_disabled", lambda: self.ui.set_gain_enabled(False)),
            ("set_loss_disabled", lambda: self.ui.set_loss_enabled(False)),
        ):
            payload = {"kind": "executor_action", "action": action_name, "dry_run": self.dry_run}
            print(json.dumps(payload, ensure_ascii=True), flush=True)
            if self.dry_run:
                actions.append(payload)
                continue
            try:
                receipt = callback()
                result = {
                    "kind": "executor_result",
                    "action": action_name,
                    "dry_run": False,
                    **receipt,
                }
            except Exception as exc:
                result = {
                    "kind": "executor_result",
                    "action": action_name,
                    "dry_run": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            print(json.dumps(result, ensure_ascii=True), flush=True)
            actions.append(result)
            time.sleep(0.08)
        return actions

    def _action(self, label: str, point, *, modifier: Optional[str] = None, extra: Optional[dict[str, object]] = None) -> dict[str, object]:
        if point is None:
            raise RuntimeError(f"Ponto de calibracao ausente para {label}.")
        payload = {
            "kind": "executor_action",
            "action": label,
            "dry_run": self.dry_run,
            "x": getattr(point, "x", None),
            "y": getattr(point, "y", None),
            "modifier": modifier or "none",
        }
        if extra:
            payload.update(extra)
        if self.dry_run:
            print(json.dumps(payload, ensure_ascii=True), flush=True)
            return payload
        print(json.dumps(payload, ensure_ascii=True), flush=True)
        receipt = self.ui.command_relative(point, modifier=modifier)
        time.sleep(0.08)
        confirmed = self.ui.confirm_popups()
        result = {
            "kind": "executor_result",
            "action": label,
            "dry_run": False,
            "confirmed_popups": confirmed,
            **receipt,
        }
        print(
            json.dumps(
                result,
                ensure_ascii=True,
            ),
            flush=True,
        )
        return result

    def _button_action(
        self,
        label: str,
        point,
        *,
        button: str = "left",
        extra: Optional[dict[str, object]] = None,
    ) -> dict[str, object]:
        if point is None:
            raise RuntimeError(f"Ponto de calibracao ausente para {label}.")
        payload = {
            "kind": "executor_action",
            "action": label,
            "dry_run": self.dry_run,
            "x": getattr(point, "x", None),
            "y": getattr(point, "y", None),
            "modifier": "none",
            "button": button,
        }
        if extra:
            payload.update(extra)
        if self.dry_run:
            print(json.dumps(payload, ensure_ascii=True), flush=True)
            return payload
        print(json.dumps(payload, ensure_ascii=True), flush=True)
        receipt = self.ui.click_relative(point, button=button)
        time.sleep(0.08)
        confirmed = self.ui.confirm_popups()
        result = {
            "kind": "executor_result",
            "action": label,
            "dry_run": False,
            "confirmed_popups": confirmed,
            **receipt,
        }
        print(json.dumps(result, ensure_ascii=True), flush=True)
        return result


class ProfitDllOrderGateway:
    def __init__(self, adapter: ProfitDllAdapter, asset: str, *, dry_run: bool) -> None:
        self.adapter = adapter
        self.asset = asset
        self.dry_run = dry_run
        self._pending_entry: Optional[dict[str, object]] = None
        self._position_side: Optional[Side] = None
        self._position_contracts = 0

    def place_limit(
        self,
        side: Side,
        price: float,
        reference_price: float,
        *,
        role: str,
        custom_point: Optional[RelativePoint] = None,
    ) -> dict[str, object]:
        if role == "entry":
            self.send_entry(side, "limit", price=price, contracts=1)
            return {
                "point": RelativePoint(0, 0),
                "changed": True,
                "before_signature": {},
                "after_signature": {},
                "receipt": {"method": "profitdll.limit", "price": price},
            }
        self.send_exit(side, "limit", price=price, contracts=1)
        return {
            "point": RelativePoint(0, 0),
            "changed": True,
            "before_signature": {},
            "after_signature": {},
            "receipt": {"method": "profitdll.exit_limit", "price": price},
        }

    def cancel_limit(
        self,
        side: Side,
        price: float,
        reference_price: float,
        *,
        role: str,
        custom_point: Optional[RelativePoint] = None,
    ) -> dict[str, object]:
        if role == "entry":
            self.cancel_entry()
        else:
            self.cancel_all_and_flatten()
        return {"point": RelativePoint(0, 0), "receipt": {"method": "profitdll.cancel", "price": price}}

    def flatten(self) -> None:
        self.send_exit(Side.UNKNOWN, "market", contracts=1)

    def cancel_all_and_flatten(self) -> None:
        self._emit("order_sent", action="cancel_all_orders", side="flat", price=None, contracts=1)
        if not self.dry_run:
            self.adapter.cancel_all_orders(self.asset)
        self.send_exit(Side.UNKNOWN, "market", contracts=1)

    def set_contracts(self, contracts: int) -> None:
        if contracts != 1:
            raise RuntimeError("O backend ProfitDLL do hub aceita somente 1 contrato por operacao.")
        self._emit(
            "executor_result",
            action="set_contracts",
            dry_run=self.dry_run,
            method="profitdll.fixed_one_contract",
            contracts=contracts,
        )

    def place_market(self, side: Side) -> dict[str, object]:
        self.send_entry(side, "market", contracts=1)
        return {"method": "profitdll.market"}

    def set_reduce_only(self, enabled: bool) -> dict[str, object]:
        result = {
            "kind": "executor_result",
            "action": "set_reduce_only",
            "dry_run": self.dry_run,
            "method": "profitdll.noop",
            "enabled": enabled,
        }
        print(json.dumps(result, ensure_ascii=True), flush=True)
        return result

    def configure_bracket(self, target_points: int, stop_points: int) -> list[dict[str, object]]:
        result = {
            "kind": "executor_result",
            "action": "configure_bracket",
            "dry_run": self.dry_run,
            "method": "profitdll.noop",
            "target_points": target_points,
            "stop_points": stop_points,
        }
        print(json.dumps(result, ensure_ascii=True), flush=True)
        return [result]

    def neutralize_superdom(self) -> list[dict[str, object]]:
        result = {
            "kind": "executor_result",
            "action": "neutralize_superdom",
            "dry_run": self.dry_run,
            "method": "profitdll.noop",
        }
        print(json.dumps(result, ensure_ascii=True), flush=True)
        return [result]

    def send_entry(self, side: Side, kind: str, *, price: Optional[float] = None, contracts: int = 1) -> None:
        if contracts != 1:
            raise RuntimeError("O backend ProfitDLL do hub aceita somente 1 contrato por operacao.")
        if self.has_open_position():
            self._emit("order_blocked", action="entry", reason="blocked_by_open_position", side=side.value, price=price)
            raise RuntimeError("Existe posicao aberta. O backend ProfitDLL bloqueou nova entrada.")
        if self.has_pending_entry():
            self._emit("order_blocked", action="entry", reason="blocked_by_pending_order", side=side.value, price=price)
            raise RuntimeError("Existe ordem pendente de entrada. O backend ProfitDLL bloqueou nova entrada.")

        action = f"{side.value}_{kind}"
        self._emit("order_sent", action=action, side=side.value, price=price, contracts=contracts)
        if not self.dry_run:
            if side == Side.BUY and kind == "limit":
                result = self.adapter.buy_limit(self.asset, float(price), contracts)
            elif side == Side.SELL and kind == "limit":
                result = self.adapter.sell_limit(self.asset, float(price), contracts)
            elif side == Side.BUY:
                result = self.adapter.buy_market(self.asset, contracts)
            else:
                result = self.adapter.sell_market(self.asset, contracts)
            self._emit(
                "order_ack",
                action=result.action,
                export_name=result.export_name,
                side=side.value,
                price=price,
                contracts=contracts,
                result=result.result,
            )
        else:
            self._emit(
                "order_ack",
                action=action,
                export_name="dry_run",
                side=side.value,
                price=price,
                contracts=contracts,
                result="dry_run",
            )
        self._pending_entry = {"side": side.value, "kind": kind, "price": price, "contracts": contracts}

    def send_exit(self, side: Side, kind: str, *, price: Optional[float] = None, contracts: int = 1) -> None:
        if contracts != 1:
            raise RuntimeError("O backend ProfitDLL do hub aceita somente 1 contrato por operacao.")
        self._emit("order_sent", action="flatten", side=side.value if side != Side.UNKNOWN else "flat", price=price, contracts=contracts)
        if not self.dry_run:
            result = self.adapter.zero_position(self.asset)
            self._emit(
                "order_ack",
                action=result.action,
                export_name=result.export_name,
                side=side.value if side != Side.UNKNOWN else "flat",
                price=price,
                contracts=contracts,
                result=result.result,
            )
        else:
            self._emit(
                "order_ack",
                action="flatten",
                export_name="dry_run",
                side=side.value if side != Side.UNKNOWN else "flat",
                price=price,
                contracts=contracts,
                result="dry_run",
            )
        self.mark_position_flat(reason="flatten")

    def cancel_entry(self) -> None:
        if not self.has_pending_entry():
            return
        self._emit(
            "order_sent",
            action="cancel_entry",
            side=str(self._pending_entry.get("side", "flat")),
            price=self._pending_entry.get("price"),
            contracts=1,
        )
        if not self.dry_run:
            result = self.adapter.cancel_all_orders(self.asset)
            self._emit(
                "order_ack",
                action=result.action,
                export_name=result.export_name,
                side=str(self._pending_entry.get("side", "flat")),
                price=self._pending_entry.get("price"),
                contracts=1,
                result=result.result,
            )
        self._pending_entry = None

    def has_open_position(self) -> bool:
        return self._position_contracts > 0

    def has_pending_entry(self) -> bool:
        return self._pending_entry is not None

    def current_contracts(self) -> int:
        return self._position_contracts

    def mark_position_open(self, side: Side, entry_price: float, contracts: int = 1) -> None:
        self._pending_entry = None
        self._position_side = side
        self._position_contracts = contracts
        self._emit("order_filled", side=side.value, price=entry_price, contracts=contracts)
        self._emit("position_open", side=side.value, entry_price=entry_price, contracts=contracts)

    def mark_position_flat(self, *, reason: str) -> None:
        if self._position_contracts > 0 or self._pending_entry is not None:
            self._emit("position_flat", side=self._position_side.value if self._position_side is not None else "flat", contracts=0, reason=reason)
        self._pending_entry = None
        self._position_side = None
        self._position_contracts = 0

    def _emit(self, kind: str, **payload: object) -> None:
        print(json.dumps({"kind": kind, "backend": "profitdll", **payload}, ensure_ascii=True), flush=True)


class LiveSuperDomBot:
    def __init__(self, config: BotConfig, executor: SuperDomExecutor, *, data_source: str) -> None:
        self.config = config
        self.executor = executor
        self.data_source = data_source
        self.engine = SuperDomScalpEngine(build_engine_config(config))
        self.point_value = point_value_for_asset(config.asset)
        self.tick_size = tick_size_for_asset(config.asset)
        self.adapter = SnapshotEventAdapter()
        self.position: Optional[BotPosition] = None
        self.pending_entry: Optional[PendingOrder] = None
        self.pending_market_entry: Optional[PendingMarketEntry] = None
        self.daily_pnl = 0.0
        self.consecutive_losses = 0
        self.blocked = False
        self.closed_trades: list[dict[str, object]] = []
        self._last_status_at: Optional[datetime] = None
        self._last_snapshot_ts: Optional[datetime] = None
        self._last_exit_side: Optional[Side] = None
        self._last_exit_at: Optional[datetime] = None
        self._last_signal = None
        self._entry_resume_after: Optional[float] = None
        self._previous_snapshot: Optional[MarketSnapshot] = None
        self._prior_snapshot: Optional[MarketSnapshot] = None
        self._financial_flow_deltas = deque(maxlen=32)
        self._top_liquidity_samples = deque(maxlen=32)
        self._bid_liquidity_samples = deque(maxlen=32)
        self._ask_liquidity_samples = deque(maxlen=32)
        self._top_spread_samples = deque(maxlen=32)
        self._recent_bid_levels = deque(maxlen=24)
        self._recent_ask_levels = deque(maxlen=24)
        self._recent_last_prices = deque(maxlen=24)
        self._dom_ladder_levels: list[DomLadderLevel] = []
        self._dom_ladder_last_at: Optional[datetime] = None
        self._dom_ladder_error: Optional[str] = None
        self._actual_position = BottomPositionState(contracts=0, side=None, raw_text="")
        self._actual_position_last_at: Optional[datetime] = None
        self._last_safety_flatten_at: Optional[datetime] = None
        self._dom_setup_side: Optional[Side] = None
        self._dom_setup_price: Optional[float] = None
        self._dom_setup_hits = 0
        self._position_closing_until: Optional[float] = None
        self._entry_command_until: Optional[float] = None
        self._active_bar: Optional[PriceBar] = None
        self._bars: deque[PriceBar] = deque(maxlen=256)
        self._proflix_last_top: Optional[float] = None
        self._proflix_last_bottom: Optional[float] = None
        self._proflix_last_bias: Optional[Side] = None
        self._proflix_last_bos_level: Optional[float] = None
        self._proflix_atr: Optional[float] = None
        self._proflix_last_trigger_key: Optional[tuple[datetime, str, float]] = None

    def apply_runtime_update(self, updated: BotConfig) -> None:
        self.config.target_points = updated.target_points
        self.config.stop_points = updated.stop_points
        self.config.breakeven_trigger = updated.breakeven_trigger
        self.config.breakeven_offset = updated.breakeven_offset
        self.config.trailing_trigger = updated.trailing_trigger
        self.config.trailing_distance = updated.trailing_distance
        self.config.time_stop_ms = updated.time_stop_ms
        self.config.min_progress_points = updated.min_progress_points
        self.config.max_daily_loss = updated.max_daily_loss
        self.config.max_consecutive_losses = updated.max_consecutive_losses
        self.config.min_signal_score = updated.min_signal_score
        self.config.telemetry_interval_ms = updated.telemetry_interval_ms
        self.config.strategy_toggles = dict(updated.strategy_toggles)
        self.engine.config.strategy_toggles = dict(updated.strategy_toggles)

    def defer_entries_for_ms(self, delay_ms: int) -> None:
        deadline = time.monotonic() + (max(delay_ms, 0) / 1000.0)
        if self._entry_resume_after is None or deadline > self._entry_resume_after:
            self._entry_resume_after = deadline

    def _entries_paused(self, snapshot: MarketSnapshot) -> bool:
        now_monotonic = time.monotonic()
        return any(
            (
                self._entry_resume_after is not None and now_monotonic < self._entry_resume_after,
                self._position_closing_until is not None and now_monotonic < self._position_closing_until,
                self._entry_command_until is not None and now_monotonic < self._entry_command_until,
            )
        )

    def _holdoff_reason(self, snapshot: MarketSnapshot, latest_signal) -> str:
        if self.blocked:
            return "bloqueado"
        if self.position is not None:
            return "posicao_aberta"
        if self.pending_market_entry is not None:
            return "confirmando_entrada_mercado"
        if self._position_closing_until is not None and time.monotonic() < self._position_closing_until:
            return "encerrando_posicao"
        if self._entry_command_until is not None and time.monotonic() < self._entry_command_until:
            return "enviando_ordem"
        if not self._dom_bot_mode() and self._actual_position_contracts(snapshot) > 0:
            return "posicao_real_aberta"
        if self.pending_entry is not None:
            return "aguardando_fill"
        if self._entries_paused(snapshot):
            return "aguardando_limpeza"

        diag = self.engine.last_diagnostics()
        if diag is None:
            return "sem_diagnostico"

        leading_score = max(diag.buy_score, diag.sell_score)
        if latest_signal is None:
            if leading_score <= 0:
                return "sem_sinal"
            if leading_score < self.config.min_signal_score:
                return "score_abaixo_minimo"
            return "sem_confirmacao_final"

        if latest_signal.score < self.config.min_signal_score:
            return "score_abaixo_minimo"
        if not self._can_open_signal(snapshot, latest_signal.side, latest_signal.score):
            return "cooldown_pos_saida"
        return "pronto_para_entrada"

    def _continuous_mode(self) -> bool:
        return self.config.engine_profile in {
            "scalper_fluxo",
            "dom_bot",
            "bot_opus",
            "opus_market",
            "simons_flow",
            "microstructure_balanced",
            "proflix",
        }

    def _dom_bot_mode(self) -> bool:
        return self.config.engine_profile in {
            "dom_bot",
            "bot_opus",
            "opus_market",
            "simons_flow",
            "microstructure_balanced",
        }

    def _dom_market_mode(self) -> bool:
        return self.config.engine_profile in {"dom_bot", "opus_market", "microstructure_balanced"}

    def _current_pnl(self, snapshot: MarketSnapshot) -> float:
        if self.position is None:
            return 0.0
        if self.position.side == Side.BUY:
            return (snapshot.last_price - self.position.entry_price) / self.point_value
        return (self.position.entry_price - snapshot.last_price) / self.point_value

    def _best_gain(self) -> float:
        if self.position is None:
            return 0.0
        if self.position.side == Side.BUY:
            return (self.position.best_price - self.position.entry_price) / self.point_value
        return (self.position.entry_price - self.position.best_price) / self.point_value

    def _flow_supports_position(self) -> bool:
        if self.position is None:
            return False
        diag = self.engine.last_diagnostics()
        if diag is None:
            return False
        threshold = max(self.config.min_signal_score, 5)
        if self.position.side == Side.BUY:
            return diag.buy_score >= threshold and diag.buy_score >= diag.sell_score
        return diag.sell_score >= threshold and diag.sell_score >= diag.buy_score

    def _opposite_pressure(self) -> bool:
        if self.position is None:
            return False
        diag = self.engine.last_diagnostics()
        if diag is None:
            return False
        if self.position.side == Side.BUY:
            return diag.sell_score >= (diag.buy_score + 1)
        return diag.buy_score >= (diag.sell_score + 1)

    def _can_open_signal(self, snapshot: MarketSnapshot, side: Side, score: int) -> bool:
        if self._entries_paused(snapshot):
            return False
        if not self._continuous_mode():
            return True
        if self._last_exit_at is not None and (snapshot.ts - self._last_exit_at) < timedelta(milliseconds=500):
            return False
        if self._last_exit_side is None or self._last_exit_at is None:
            return True
        if side == self._last_exit_side:
            return True
        elapsed = snapshot.ts - self._last_exit_at
        if elapsed < timedelta(milliseconds=2200):
            return False
        return score >= (self.config.min_signal_score + 1)

    def _update_liquidity_state(self, snapshot: MarketSnapshot) -> None:
        bid_liquidity = float(snapshot.bid_size or snapshot.bid_volume or 0.0)
        ask_liquidity = float(snapshot.ask_size or snapshot.ask_volume or 0.0)
        current_top = float((snapshot.bid_size or 0.0) + (snapshot.ask_size or 0.0))
        if current_top <= 0:
            current_top = float((snapshot.bid_volume or 0.0) + (snapshot.ask_volume or 0.0))
        if current_top > 0:
            self._top_liquidity_samples.append(current_top)
        if bid_liquidity > 0:
            self._bid_liquidity_samples.append(bid_liquidity)
        if ask_liquidity > 0:
            self._ask_liquidity_samples.append(ask_liquidity)
        if snapshot.ask_price > 0 and snapshot.bid_price > 0:
            self._top_spread_samples.append(max(snapshot.ask_price - snapshot.bid_price, 0.0))
        if snapshot.bid_price > 0 and bid_liquidity > 0:
            self._recent_bid_levels.append((self._round_to_tick(snapshot.bid_price), bid_liquidity))
        if snapshot.ask_price > 0 and ask_liquidity > 0:
            self._recent_ask_levels.append((self._round_to_tick(snapshot.ask_price), ask_liquidity))
        if snapshot.last_price > 0:
            self._recent_last_prices.append(self._round_to_tick(snapshot.last_price))
        if self._previous_snapshot is not None:
            delta_financial = max(snapshot.volume_financial - self._previous_snapshot.volume_financial, 0.0)
            if delta_financial > 0:
                self._financial_flow_deltas.append(delta_financial)
        self._prior_snapshot = self._previous_snapshot
        self._previous_snapshot = snapshot

    def _native_bid_liquidity(self, snapshot: MarketSnapshot) -> float:
        return float(snapshot.bid_size or snapshot.bid_volume or 0.0)

    def _native_ask_liquidity(self, snapshot: MarketSnapshot) -> float:
        return float(snapshot.ask_size or snapshot.ask_volume or 0.0)

    def _average_without_current(self, values: deque[float], lookback: int = 5) -> float:
        if len(values) <= 1:
            return 0.0
        samples = list(values)
        window = samples[-(lookback + 1) : -1]
        if not window:
            return 0.0
        return sum(window) / len(window)

    def _reset_dom_native_setup(self) -> None:
        self._dom_setup_side = None
        self._dom_setup_price = None
        self._dom_setup_hits = 0

    def _proflix_mode(self) -> bool:
        return self.config.engine_profile == "proflix"

    def _update_proflix_bars(self, snapshot: MarketSnapshot) -> None:
        if not self._proflix_mode() or snapshot.last_price <= 0:
            return
        bar_start = snapshot.ts.replace(second=0, microsecond=0)
        if self._active_bar is None:
            self._active_bar = PriceBar(
                start=bar_start,
                open=snapshot.last_price,
                high=snapshot.last_price,
                low=snapshot.last_price,
                close=snapshot.last_price,
            )
            return
        if self._active_bar.start == bar_start:
            self._active_bar.high = max(self._active_bar.high, snapshot.last_price)
            self._active_bar.low = min(self._active_bar.low, snapshot.last_price)
            self._active_bar.close = snapshot.last_price
            return
        if bar_start > self._active_bar.start:
            self._bars.append(self._active_bar)
            self._recalculate_proflix_structure()
            self._active_bar = PriceBar(
                start=bar_start,
                open=snapshot.last_price,
                high=snapshot.last_price,
                low=snapshot.last_price,
                close=snapshot.last_price,
            )

    def _recalculate_proflix_structure(self) -> None:
        if not self._proflix_mode():
            return
        bars = list(self._bars)
        if len(bars) >= 2:
            atr_period = 14
            tr_values: list[float] = []
            start_index = max(1, len(bars) - atr_period)
            for index in range(start_index, len(bars)):
                bar = bars[index]
                previous_close = bars[index - 1].close
                true_range = max(
                    bar.high - bar.low,
                    abs(bar.high - previous_close),
                    abs(bar.low - previous_close),
                )
                tr_values.append(true_range)
            if tr_values:
                self._proflix_atr = sum(tr_values) / len(tr_values)

        periodo_local = 5
        janela = (periodo_local * 2) + 1
        if len(bars) < janela:
            return
        window = bars[-janela:]
        central = window[periodo_local]
        if central.high >= max(bar.high for bar in window):
            self._proflix_last_top = central.high
        if central.low <= min(bar.low for bar in window):
            self._proflix_last_bottom = central.low

    def _proflix_order_points(self) -> tuple[float, float]:
        atr_value = self._proflix_atr if self._proflix_atr is not None and self._proflix_atr > 0 else self.tick_size
        risk_points = max((atr_value / self.point_value) * 2.0, self.tick_size / self.point_value)
        target_points = max(risk_points * 2.0, self.tick_size / self.point_value)
        return risk_points, target_points

    def _find_proflix_signal(self, snapshot: MarketSnapshot) -> Optional[Signal]:
        if not self._proflix_mode():
            return None
        if self._active_bar is None or not self._bars or self._proflix_atr is None:
            return None
        previous_close = self._bars[-1].close
        current_close = snapshot.last_price
        signal_side = Side.UNKNOWN
        entry_level: Optional[float] = None
        strategy_name = ""
        reasons: list[str] = []

        if self._proflix_last_top is not None and current_close > self._proflix_last_top and previous_close <= self._proflix_last_top:
            signal_side = Side.BUY
            entry_level = self._round_to_tick(self._proflix_last_top)
            strategy_name = "PROFLIX BOS BUY"
            reasons = [
                f"bos_alta={self._proflix_last_top:.3f}",
                f"atr={self._proflix_atr:.3f}",
            ]
        elif self._proflix_last_bottom is not None and current_close < self._proflix_last_bottom and previous_close >= self._proflix_last_bottom:
            signal_side = Side.SELL
            entry_level = self._round_to_tick(self._proflix_last_bottom)
            strategy_name = "PROFLIX BOS SELL"
            reasons = [
                f"bos_baixa={self._proflix_last_bottom:.3f}",
                f"atr={self._proflix_atr:.3f}",
            ]

        if signal_side == Side.UNKNOWN or entry_level is None:
            return None
        trigger_key = (self._active_bar.start, signal_side.value, entry_level)
        if self._proflix_last_trigger_key == trigger_key:
            return None
        self._proflix_last_trigger_key = trigger_key
        self._proflix_last_bias = signal_side
        self._proflix_last_bos_level = entry_level
        risk_points, target_points = self._proflix_order_points()
        score = max(self.config.min_signal_score, 7)
        return Signal(
            side=signal_side,
            score=score,
            price=entry_level,
            strategy_name=strategy_name,
            reasons=reasons + [
                f"stop_pts={risk_points:.1f}",
                f"target_pts={target_points:.1f}",
            ],
        )

    def _target_points_for_dom_bot(self) -> float:
        if self.config.engine_profile == "microstructure_balanced":
            return max(20.0, min(30.0, self.config.target_points))
        if self.config.engine_profile == "simons_flow":
            return 30.0
        return max(20.0, min(50.0, self.config.target_points))

    def _recent_range_bias(self, snapshot: MarketSnapshot, side: Side) -> bool:
        prices = list(self._recent_last_prices)
        if len(prices) < 6:
            return True
        recent = prices[-10:]
        high = max(recent)
        low = min(recent)
        span = high - low
        if span <= self.tick_size:
            return True
        if side == Side.BUY:
            return snapshot.last_price <= (low + span * 0.55)
        return snapshot.last_price >= (high - span * 0.55)

    def _find_accumulation_signal(self, snapshot: MarketSnapshot, *, flexible: bool) -> Optional[Signal]:
        current_flow = self._financial_flow_deltas[-1] if self._financial_flow_deltas else 0.0
        previous = self._prior_snapshot
        price_move = 0.0 if previous is None else snapshot.last_price - previous.last_price
        diag = self.engine.last_diagnostics()
        prices = list(self._recent_last_prices)
        if diag is None or len(prices) < 8:
            return None
        buy_zone_ok = (
            snapshot.last_price <= (diag.recent_poc + (self.tick_size * 3.0))
            and snapshot.last_price <= (diag.session_vwap + (self.tick_size * 3.0))
        )
        sell_zone_ok = (
            snapshot.last_price >= (diag.recent_poc - (self.tick_size * 3.0))
            and snapshot.last_price >= (diag.session_vwap - (self.tick_size * 3.0))
        )
        recent = prices[-10:]
        high = max(recent)
        low = min(recent)
        span = max(high - low, self.tick_size)
        down_leg = recent[-1] <= (recent[0] - (self.tick_size * (2 if flexible else 3)))
        up_leg = recent[-1] >= (recent[0] + (self.tick_size * (2 if flexible else 3)))

        candidates: list[tuple[float, Signal]] = []

        bid_levels = list(self._recent_bid_levels)
        if len(bid_levels) >= 6:
            grouped: dict[float, list[float]] = {}
            for price, qty in bid_levels[-12:]:
                grouped.setdefault(price, []).append(qty)
            side_avg = sum(qty for _price, qty in bid_levels[-12:]) / max(len(bid_levels[-12:]), 1)
            for level_price, sizes in grouped.items():
                hits = len(sizes)
                mean_qty = sum(sizes) / hits
                distance_ticks = round((snapshot.last_price - level_price) / self.tick_size)
                if hits < (2 if flexible else 3):
                    continue
                if mean_qty < max(side_avg * (1.45 if flexible else 1.85), 65.0 if flexible else 90.0):
                    continue
                if distance_ticks < 1 or distance_ticks > (4 if flexible else 3):
                    continue
                if not buy_zone_ok:
                    continue
                if not down_leg:
                    continue
                if snapshot.last_price > (low + span * (0.45 if flexible else 0.35)):
                    continue
                if not self._recent_range_bias(snapshot, Side.BUY):
                    continue
                if price_move < -(self.tick_size * (1.6 if flexible else 0.8)):
                    continue
                absorption_ok = diag.absorption_buy or (
                    diag.top_imbalance >= (self.engine.config.min_top_imbalance * 0.35)
                    and diag.delta_1s >= -(self.engine.config.min_delta * 0.35)
                )
                wall_ok = hits >= (2 if flexible else 3) and mean_qty >= max(side_avg * (1.45 if flexible else 1.85), 65.0 if flexible else 90.0)
                if not (absorption_ok and wall_ok):
                    continue
                entry_price = self._round_to_tick(level_price + self.tick_size)
                if entry_price >= snapshot.last_price:
                    continue
                score = (mean_qty / max(side_avg, 1.0)) + hits + (2.0 if diag.absorption_buy else 0.5)
                signal = Signal(
                    side=Side.BUY,
                    score=max(self.config.min_signal_score, min(12, int(round(score)))),
                    price=entry_price,
                    strategy_name="Accumulation Reversal Buy",
                    reasons=[
                        f"acum_bid_hits={hits}",
                        f"acum_bid_media={mean_qty:.0f}",
                        f"acum_bid_preco={level_price:.3f}",
                        f"entrada={entry_price:.3f}",
                        f"fluxo={current_flow:.0f}",
                    ],
                )
                candidates.append((score, signal))

        ask_levels = list(self._recent_ask_levels)
        if len(ask_levels) >= 6:
            grouped = {}
            for price, qty in ask_levels[-12:]:
                grouped.setdefault(price, []).append(qty)
            side_avg = sum(qty for _price, qty in ask_levels[-12:]) / max(len(ask_levels[-12:]), 1)
            for level_price, sizes in grouped.items():
                hits = len(sizes)
                mean_qty = sum(sizes) / hits
                distance_ticks = round((level_price - snapshot.last_price) / self.tick_size)
                if hits < (2 if flexible else 3):
                    continue
                if mean_qty < max(side_avg * (1.45 if flexible else 1.85), 65.0 if flexible else 90.0):
                    continue
                if distance_ticks < 1 or distance_ticks > (4 if flexible else 3):
                    continue
                if not sell_zone_ok:
                    continue
                if not up_leg:
                    continue
                if snapshot.last_price < (high - span * (0.45 if flexible else 0.35)):
                    continue
                if not self._recent_range_bias(snapshot, Side.SELL):
                    continue
                if price_move > (self.tick_size * (1.6 if flexible else 0.8)):
                    continue
                absorption_ok = diag.absorption_sell or (
                    diag.top_imbalance <= -(self.engine.config.min_top_imbalance * 0.35)
                    and diag.delta_1s <= (self.engine.config.min_delta * 0.35)
                )
                wall_ok = hits >= (2 if flexible else 3) and mean_qty >= max(side_avg * (1.45 if flexible else 1.85), 65.0 if flexible else 90.0)
                if not (absorption_ok and wall_ok):
                    continue
                entry_price = self._round_to_tick(level_price - self.tick_size)
                if entry_price <= snapshot.last_price:
                    continue
                score = (mean_qty / max(side_avg, 1.0)) + hits + (2.0 if diag.absorption_sell else 0.5)
                signal = Signal(
                    side=Side.SELL,
                    score=max(self.config.min_signal_score, min(12, int(round(score)))),
                    price=entry_price,
                    strategy_name="Accumulation Reversal Sell",
                    reasons=[
                        f"acum_ask_hits={hits}",
                        f"acum_ask_media={mean_qty:.0f}",
                        f"acum_ask_preco={level_price:.3f}",
                        f"entrada={entry_price:.3f}",
                        f"fluxo={current_flow:.0f}",
                    ],
                )
                candidates.append((score, signal))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    def _find_dom_bot_native_signal(self, snapshot: MarketSnapshot) -> Optional[Signal]:
        if not self._dom_bot_mode():
            return None
        if self.config.engine_profile == "microstructure_balanced":
            return self._find_microstructure_balanced_signal(snapshot)
        if self.config.engine_profile == "simons_flow":
            return self._find_simons_flow_signal(snapshot)
        opus_mode = self.config.engine_profile in {"bot_opus", "opus_market"}
        accumulation_signal = self._find_accumulation_signal(snapshot, flexible=opus_mode)
        if accumulation_signal is not None or opus_mode:
            return accumulation_signal
        bid_liquidity = self._native_bid_liquidity(snapshot)
        ask_liquidity = self._native_ask_liquidity(snapshot)
        avg_bid = self._average_without_current(self._bid_liquidity_samples, lookback=5)
        avg_ask = self._average_without_current(self._ask_liquidity_samples, lookback=5)
        avg_flow = self._average_without_current(self._financial_flow_deltas, lookback=5)
        current_flow = self._financial_flow_deltas[-1] if self._financial_flow_deltas else 0.0
        previous = self._prior_snapshot
        spread = max(snapshot.ask_price - snapshot.bid_price, 0.0) if snapshot.ask_price > 0 and snapshot.bid_price > 0 else self.tick_size

        if avg_bid <= 0 or avg_ask <= 0:
            self._reset_dom_native_setup()
            return None

        ratio_threshold = 2.0 if opus_mode else 3.2
        dominance_threshold = 1.10 if opus_mode else 1.45
        minimum_liquidity = 55.0 if opus_mode else 90.0
        flow_factor = 0.10 if opus_mode else 0.25
        setup_hits_required = 1 if opus_mode else 2
        move_tolerance = self.tick_size * (3.0 if opus_mode else 2.0)

        buy_ratio = bid_liquidity / avg_bid if avg_bid > 0 else 0.0
        sell_ratio = ask_liquidity / avg_ask if avg_ask > 0 else 0.0
        buy_dominance = bid_liquidity / max(ask_liquidity, 1.0)
        sell_dominance = ask_liquidity / max(bid_liquidity, 1.0)
        price_move = 0.0
        if previous is not None:
            price_move = snapshot.last_price - previous.last_price

        buy_ok = (
            buy_ratio >= ratio_threshold
            and buy_dominance >= dominance_threshold
            and bid_liquidity >= minimum_liquidity
            and snapshot.bid_price > 0
            and snapshot.last_price <= (snapshot.ask_price + spread)
            and price_move >= -move_tolerance
            and (avg_flow <= 0 or current_flow >= avg_flow * flow_factor)
        )
        sell_ok = (
            sell_ratio >= ratio_threshold
            and sell_dominance >= dominance_threshold
            and ask_liquidity >= minimum_liquidity
            and snapshot.ask_price > 0
            and snapshot.last_price >= (snapshot.bid_price - spread)
            and price_move <= move_tolerance
            and (avg_flow <= 0 or current_flow >= avg_flow * flow_factor)
        )

        candidate_side: Optional[Side] = None
        candidate_price: Optional[float] = None
        candidate_ratio = 0.0
        candidate_reasons: list[str] = []

        if buy_ok and (not sell_ok or buy_ratio >= sell_ratio):
            candidate_side = Side.BUY
            candidate_price = snapshot.ask_price if snapshot.ask_price > 0 else snapshot.last_price
            candidate_ratio = buy_ratio
            candidate_reasons = [
                f"liq_bid_{buy_ratio:.1f}x",
                f"dominancia_bid_{buy_dominance:.1f}x",
                f"fluxo_fin={current_flow:.0f}",
            ]
        elif sell_ok:
            candidate_side = Side.SELL
            candidate_price = snapshot.bid_price if snapshot.bid_price > 0 else snapshot.last_price
            candidate_ratio = sell_ratio
            candidate_reasons = [
                f"liq_ask_{sell_ratio:.1f}x",
                f"dominancia_ask_{sell_dominance:.1f}x",
                f"fluxo_fin={current_flow:.0f}",
            ]

        if candidate_side is None or candidate_price is None:
            self._reset_dom_native_setup()
            return None

        rounded_price = self._round_to_tick(candidate_price)
        if self._dom_setup_side == candidate_side and self._dom_setup_price is not None and abs(self._dom_setup_price - rounded_price) <= self.tick_size:
            self._dom_setup_hits += 1
        else:
            self._dom_setup_side = candidate_side
            self._dom_setup_price = rounded_price
            self._dom_setup_hits = 1

        if self._dom_setup_hits < setup_hits_required:
            return None

        score = max(self.config.min_signal_score, min(12, int(round(candidate_ratio + max(buy_dominance if candidate_side == Side.BUY else sell_dominance, 1.0)))))
        strategy = "Opus Bid Spike" if opus_mode and candidate_side == Side.BUY else "Opus Ask Spike" if opus_mode else "Top Bid Spike" if candidate_side == Side.BUY else "Top Ask Spike"
        return Signal(
            side=candidate_side,
            score=score,
            price=rounded_price,
            strategy_name=strategy,
            reasons=candidate_reasons,
        )

    def _find_simons_flow_signal(self, snapshot: MarketSnapshot) -> Optional[Signal]:
        diag = self.engine.last_diagnostics()
        if diag is None:
            return None

        bid_liquidity = self._native_bid_liquidity(snapshot)
        ask_liquidity = self._native_ask_liquidity(snapshot)
        avg_bid = self._average_without_current(self._bid_liquidity_samples, lookback=8)
        avg_ask = self._average_without_current(self._ask_liquidity_samples, lookback=8)
        avg_top = self._average_without_current(self._top_liquidity_samples, lookback=8)
        current_top = bid_liquidity + ask_liquidity
        avg_flow = self._average_without_current(self._financial_flow_deltas, lookback=8)
        current_flow = self._financial_flow_deltas[-1] if self._financial_flow_deltas else 0.0
        prices = list(self._recent_last_prices)
        if len(prices) < 8:
            return None

        recent = prices[-12:]
        recent_high = max(recent)
        recent_low = min(recent)
        recent_span = max(recent_high - recent_low, self.tick_size)
        spread = max(snapshot.ask_price - snapshot.bid_price, 0.0) if snapshot.ask_price > 0 and snapshot.bid_price > 0 else self.tick_size
        avg_spread = (sum(self._top_spread_samples) / len(self._top_spread_samples)) if self._top_spread_samples else spread
        lower_third = recent_low + (recent_span * 0.38)
        upper_third = recent_high - (recent_span * 0.38)

        buy_zone_ok = (
            snapshot.last_price <= (diag.recent_poc + (self.tick_size * 4.0))
            and snapshot.last_price <= (diag.session_vwap + (self.tick_size * 5.0))
            and snapshot.last_price <= lower_third
        )
        sell_zone_ok = (
            snapshot.last_price >= (diag.recent_poc - (self.tick_size * 4.0))
            and snapshot.last_price >= (diag.session_vwap - (self.tick_size * 5.0))
            and snapshot.last_price >= upper_third
        )

        buy_score = 0.0
        buy_reasons: list[str] = []
        if bid_liquidity >= max(avg_bid * 1.20, 55.0):
            buy_score += 1.4
            buy_reasons.append("liq_bid")
        if current_top >= max(avg_top * 0.90, 100.0):
            buy_score += 0.8
            buy_reasons.append("top_active")
        if diag.top_imbalance >= (self.engine.config.min_top_imbalance * 0.75):
            buy_score += 1.2
            buy_reasons.append("imb_now")
        if diag.avg_top_imbalance >= (self.engine.config.min_avg_top_imbalance * 0.75):
            buy_score += 1.0
            buy_reasons.append("imb_avg")
        if diag.delta_1s >= (self.engine.config.min_delta * 0.45):
            buy_score += 1.5
            buy_reasons.append("agressao")
        if diag.tape_qty >= (self.engine.config.min_tape_qty * 0.65):
            buy_score += 0.7
            buy_reasons.append("tape")
        if current_flow >= max(avg_flow * 0.70, 0.0):
            buy_score += 0.8
            buy_reasons.append("vol_fin")
        if diag.absorption_buy:
            buy_score += 1.6
            buy_reasons.append("absorcao")
        if diag.liquidity_pull_buy:
            buy_score += 1.1
            buy_reasons.append("liquidity_pull")
        if diag.dom_imbalance_buy:
            buy_score += 1.0
            buy_reasons.append("dom_imbalance")
        if diag.vwap_reversion_buy:
            buy_score += 1.2
            buy_reasons.append("vwap_reversion")
        if spread <= max(avg_spread * 1.20, self.tick_size * 2.0):
            buy_score += 0.5
            buy_reasons.append("spread_ok")
        if not buy_zone_ok:
            buy_score -= 3.2
        if snapshot.last_price > (recent_low + recent_span * 0.55):
            buy_score -= 2.0

        sell_score = 0.0
        sell_reasons: list[str] = []
        if ask_liquidity >= max(avg_ask * 1.20, 55.0):
            sell_score += 1.4
            sell_reasons.append("liq_ask")
        if current_top >= max(avg_top * 0.90, 100.0):
            sell_score += 0.8
            sell_reasons.append("top_active")
        if diag.top_imbalance <= -(self.engine.config.min_top_imbalance * 0.75):
            sell_score += 1.2
            sell_reasons.append("imb_now")
        if diag.avg_top_imbalance <= -(self.engine.config.min_avg_top_imbalance * 0.75):
            sell_score += 1.0
            sell_reasons.append("imb_avg")
        if diag.delta_1s <= -(self.engine.config.min_delta * 0.45):
            sell_score += 1.5
            sell_reasons.append("agressao")
        if diag.tape_qty >= (self.engine.config.min_tape_qty * 0.65):
            sell_score += 0.7
            sell_reasons.append("tape")
        if current_flow >= max(avg_flow * 0.70, 0.0):
            sell_score += 0.8
            sell_reasons.append("vol_fin")
        if diag.absorption_sell:
            sell_score += 1.6
            sell_reasons.append("absorcao")
        if diag.liquidity_pull_sell:
            sell_score += 1.1
            sell_reasons.append("liquidity_pull")
        if diag.dom_imbalance_sell:
            sell_score += 1.0
            sell_reasons.append("dom_imbalance")
        if diag.vwap_reversion_sell:
            sell_score += 1.2
            sell_reasons.append("vwap_reversion")
        if spread <= max(avg_spread * 1.20, self.tick_size * 2.0):
            sell_score += 0.5
            sell_reasons.append("spread_ok")
        if not sell_zone_ok:
            sell_score -= 3.2
        if snapshot.last_price < (recent_high - recent_span * 0.55):
            sell_score -= 2.0

        edge = buy_score - sell_score
        trigger = max(float(self.config.min_signal_score), 5.0)
        if buy_score >= trigger and edge >= 1.0:
            entry_price = self._entry_price_for_signal(snapshot, Side.BUY)
            return Signal(
                side=Side.BUY,
                score=min(12, max(self.config.min_signal_score, int(round(buy_score)))),
                price=entry_price,
                strategy_name="Simons Flow Buy",
                reasons=buy_reasons,
            )
        if sell_score >= trigger and (-edge) >= 1.0:
            entry_price = self._entry_price_for_signal(snapshot, Side.SELL)
            return Signal(
                side=Side.SELL,
                score=min(12, max(self.config.min_signal_score, int(round(sell_score)))),
                price=entry_price,
                strategy_name="Simons Flow Sell",
                reasons=sell_reasons,
            )
        return None

    def _find_microstructure_balanced_signal(self, snapshot: MarketSnapshot) -> Optional[Signal]:
        diag = self.engine.last_diagnostics()
        if diag is None:
            return None

        bid_liquidity = self._native_bid_liquidity(snapshot)
        ask_liquidity = self._native_ask_liquidity(snapshot)
        current_top = bid_liquidity + ask_liquidity
        avg_top = self._average_without_current(self._top_liquidity_samples, lookback=8)
        avg_flow = self._average_without_current(self._financial_flow_deltas, lookback=8)
        current_flow = self._financial_flow_deltas[-1] if self._financial_flow_deltas else 0.0
        prices = list(self._recent_last_prices)
        if current_top <= 0 or len(prices) < 8:
            return None

        recent = prices[-12:]
        recent_high = max(recent)
        recent_low = min(recent)
        recent_span = max(recent_high - recent_low, self.tick_size)
        lower_half = recent_low + (recent_span * 0.45)
        upper_half = recent_high - (recent_span * 0.45)
        spread = max(snapshot.ask_price - snapshot.bid_price, 0.0) if snapshot.ask_price > 0 and snapshot.bid_price > 0 else self.tick_size
        avg_spread = (sum(self._top_spread_samples) / len(self._top_spread_samples)) if self._top_spread_samples else spread
        near_poc = diag.distance_to_poc <= (self.tick_size * self.engine.config.max_poc_distance_ticks)
        spread_ok = spread <= max(avg_spread * 1.25, self.tick_size * 2.0)

        mid = snapshot.last_price
        microprice = snapshot.last_price
        if snapshot.ask_price > 0 and snapshot.bid_price > 0:
            mid = (snapshot.ask_price + snapshot.bid_price) / 2.0
            denom = bid_liquidity + ask_liquidity
            if denom > 0:
                microprice = ((bid_liquidity * snapshot.ask_price) + (ask_liquidity * snapshot.bid_price)) / denom

        micro_buy = microprice >= mid
        micro_sell = microprice <= mid
        top_active = current_top >= max(avg_top * 0.70, 80.0)
        flow_buy_gate = (
            diag.delta_1s >= (self.engine.config.min_delta * 0.75)
            or (current_flow >= max(avg_flow * 0.70, 0.0) and diag.tape_qty >= (self.engine.config.min_tape_qty * 0.80))
        )
        flow_sell_gate = (
            diag.delta_1s <= -(self.engine.config.min_delta * 0.75)
            or (current_flow >= max(avg_flow * 0.70, 0.0) and diag.tape_qty >= (self.engine.config.min_tape_qty * 0.80))
        )
        obi_buy_gate = (
            diag.top_imbalance >= max(self.engine.config.min_top_imbalance * 1.25, 0.22)
            and diag.avg_top_imbalance >= max(self.engine.config.min_avg_top_imbalance * 0.90, 0.07)
        )
        obi_sell_gate = (
            diag.top_imbalance <= -max(self.engine.config.min_top_imbalance * 1.25, 0.22)
            and diag.avg_top_imbalance <= -max(self.engine.config.min_avg_top_imbalance * 0.90, 0.07)
        )

        toggles = self.config.strategy_toggles
        candidates: list[tuple[float, Signal]] = []

        def add_candidate(side: Side, score: float, strategy: str, reasons: list[str]) -> None:
            candidates.append(
                (
                    score,
                    Signal(
                        side=side,
                        score=max(self.config.min_signal_score, min(12, int(round(score)))),
                        price=snapshot.last_price,
                        strategy_name=strategy,
                        reasons=reasons,
                    ),
                )
            )

        if toggles.get("absorption_reversal", True):
            reversal_buy = (
                diag.absorption_buy
                and (diag.vap_support_buy or near_poc or diag.vwap_reversion_buy)
                and micro_buy
                and top_active
                and flow_buy_gate
                and snapshot.last_price <= min(lower_half, diag.session_vwap + (self.tick_size * 4.0))
            )
            if reversal_buy:
                score = 6.0
                score += 1.2 if obi_buy_gate else 0.0
                score += 1.0 if near_poc else 0.0
                score += 0.8 if current_flow >= max(avg_flow, 0.0) else 0.0
                score += 0.6 if spread_ok else 0.0
                add_candidate(
                    Side.BUY,
                    score,
                    "Balanced Absorption Reversal Buy",
                    ["absorcao", "suporte_vap", "microprice", "delta_alinhado"],
                )

            reversal_sell = (
                diag.absorption_sell
                and (diag.vap_support_sell or near_poc or diag.vwap_reversion_sell)
                and micro_sell
                and top_active
                and flow_sell_gate
                and snapshot.last_price >= max(upper_half, diag.session_vwap - (self.tick_size * 4.0))
            )
            if reversal_sell:
                score = 6.0
                score += 1.2 if obi_sell_gate else 0.0
                score += 1.0 if near_poc else 0.0
                score += 0.8 if current_flow >= max(avg_flow, 0.0) else 0.0
                score += 0.6 if spread_ok else 0.0
                add_candidate(
                    Side.SELL,
                    score,
                    "Balanced Absorption Reversal Sell",
                    ["absorcao", "resistencia_vap", "microprice", "delta_alinhado"],
                )

        if toggles.get("liquidity_pull", True) or toggles.get("dom_imbalance", True) or toggles.get("momentum_breakout", True):
            continuation_buy = (
                (diag.liquidity_pull_buy or diag.dom_imbalance_buy or diag.continuation_buy)
                and diag.vap_void_buy
                and micro_buy
                and top_active
                and flow_buy_gate
                and obi_buy_gate
                and snapshot.last_price >= (diag.recent_poc - self.tick_size)
                and snapshot.last_price <= (diag.session_vwap + (self.tick_size * 8.0))
            )
            if continuation_buy:
                score = 5.8
                score += 1.2 if diag.liquidity_pull_buy else 0.0
                score += 1.0 if diag.dom_imbalance_buy else 0.0
                score += 0.8 if diag.continuation_buy else 0.0
                score += 0.6 if spread_ok else 0.0
                add_candidate(
                    Side.BUY,
                    score,
                    "Balanced VAP Acceptance Buy",
                    ["obi", "delta_alinhado", "vazio_acima", "aceitacao"],
                )

            continuation_sell = (
                (diag.liquidity_pull_sell or diag.dom_imbalance_sell or diag.continuation_sell)
                and diag.vap_void_sell
                and micro_sell
                and top_active
                and flow_sell_gate
                and obi_sell_gate
                and snapshot.last_price <= (diag.recent_poc + self.tick_size)
                and snapshot.last_price >= (diag.session_vwap - (self.tick_size * 8.0))
            )
            if continuation_sell:
                score = 5.8
                score += 1.2 if diag.liquidity_pull_sell else 0.0
                score += 1.0 if diag.dom_imbalance_sell else 0.0
                score += 0.8 if diag.continuation_sell else 0.0
                score += 0.6 if spread_ok else 0.0
                add_candidate(
                    Side.SELL,
                    score,
                    "Balanced VAP Acceptance Sell",
                    ["obi", "delta_alinhado", "vazio_abaixo", "aceitacao"],
                )

        if toggles.get("vwap_reversion", True):
            vwap_buy = (
                diag.vwap_reversion_buy
                and micro_buy
                and top_active
                and flow_buy_gate
                and snapshot.last_price <= diag.session_vwap
            )
            if vwap_buy:
                score = 5.6
                score += 1.0 if near_poc else 0.0
                score += 0.8 if obi_buy_gate else 0.0
                score += 0.6 if spread_ok else 0.0
                add_candidate(
                    Side.BUY,
                    score,
                    "Balanced VWAP Reversion Buy",
                    ["vwap", "microprice", "delta_alinhado"],
                )

            vwap_sell = (
                diag.vwap_reversion_sell
                and micro_sell
                and top_active
                and flow_sell_gate
                and snapshot.last_price >= diag.session_vwap
            )
            if vwap_sell:
                score = 5.6
                score += 1.0 if near_poc else 0.0
                score += 0.8 if obi_sell_gate else 0.0
                score += 0.6 if spread_ok else 0.0
                add_candidate(
                    Side.SELL,
                    score,
                    "Balanced VWAP Reversion Sell",
                    ["vwap", "microprice", "delta_alinhado"],
                )

        if not candidates:
            return None

        candidates.sort(key=lambda item: item[0], reverse=True)
        best_score, best_signal = candidates[0]
        if len(candidates) > 1 and abs(best_score - candidates[1][0]) < 0.8:
            return None
        return best_signal

    def _liquidity_gate(self, snapshot: MarketSnapshot, side: Side, score: int) -> bool:
        if self._proflix_mode():
            return True
        diag = self.engine.last_diagnostics()
        if diag is None and not self._dom_bot_mode():
            return False
        current_top = float((snapshot.bid_size or 0.0) + (snapshot.ask_size or 0.0))
        if current_top <= 0:
            current_top = float((snapshot.bid_volume or 0.0) + (snapshot.ask_volume or 0.0))
        avg_top = (sum(self._top_liquidity_samples) / len(self._top_liquidity_samples)) if self._top_liquidity_samples else current_top
        current_financial = self._financial_flow_deltas[-1] if self._financial_flow_deltas else 0.0
        avg_financial = (sum(self._financial_flow_deltas) / len(self._financial_flow_deltas)) if self._financial_flow_deltas else current_financial
        top_ok = current_top > 0 and current_top >= max(avg_top * 0.35, 40.0)
        financial_ok = avg_financial <= 0 or current_financial >= max(avg_financial * 0.25, 0.0)
        if self._dom_bot_mode():
            return top_ok and (financial_ok or score >= self.config.min_signal_score)
        near_volume_node = (
            diag.distance_to_poc <= (self.tick_size * 8.0)
            or diag.upper_void_ticks >= 1
            or diag.lower_void_ticks >= 1
        )
        if side == Side.BUY:
            strategy_hit = (
                diag.flow_scalp_buy
                or diag.absorption_buy
                or diag.continuation_buy
                or diag.dom_imbalance_buy
                or diag.liquidity_pull_buy
                or diag.vwap_reversion_buy
            )
            direction_ok = diag.buy_score >= max(self.config.min_signal_score - 1, 2) or diag.signal_side == Side.BUY
        else:
            strategy_hit = (
                diag.flow_scalp_sell
                or diag.absorption_sell
                or diag.continuation_sell
                or diag.dom_imbalance_sell
                or diag.liquidity_pull_sell
                or diag.vwap_reversion_sell
            )
            direction_ok = diag.sell_score >= max(self.config.min_signal_score - 1, 2) or diag.signal_side == Side.SELL
        if self.config.engine_profile == "dom_bot":
            if side == Side.BUY:
                structural_ok = diag.vap_support_buy or diag.vap_void_buy or diag.distance_to_poc <= (self.tick_size * 6.0)
            else:
                structural_ok = diag.vap_support_sell or diag.vap_void_sell or diag.distance_to_poc <= (self.tick_size * 6.0)
            shark_ok = current_top >= max(avg_top * 0.55, 70.0) or current_financial >= max(avg_financial * 0.40, 0.0)
            return top_ok and strategy_hit and direction_ok and structural_ok and (financial_ok or shark_ok)
        return top_ok and strategy_hit and direction_ok and (financial_ok or near_volume_node)

    def _refresh_dom_ladder(self, snapshot: MarketSnapshot) -> list[DomLadderLevel]:
        if not self._dom_bot_mode():
            return []
        if self._dom_ladder_last_at is not None:
            elapsed_ms = (snapshot.ts - self._dom_ladder_last_at).total_seconds() * 1000.0
            if elapsed_ms < 550.0 and self._dom_ladder_levels:
                return self._dom_ladder_levels
        try:
            levels = self.executor.ui.read_dom_ladder(self.executor.calibration)
            self._dom_ladder_levels = levels
            self._dom_ladder_last_at = snapshot.ts
            self._dom_ladder_error = None
            return levels
        except Exception as exc:
            self._dom_ladder_error = f"{type(exc).__name__}: {exc}"
            self._dom_ladder_last_at = snapshot.ts
            return self._dom_ladder_levels

    def _refresh_actual_position(self, snapshot: MarketSnapshot) -> BottomPositionState:
        if self._actual_position_last_at is not None:
            elapsed_ms = (snapshot.ts - self._actual_position_last_at).total_seconds() * 1000.0
            if elapsed_ms < (380.0 if self._dom_bot_mode() else 280.0):
                return self._actual_position
        try:
            self._actual_position = self.executor.ui.read_bottom_position_state(self.executor.calibration)
            self._actual_position_last_at = snapshot.ts
        except Exception:
            pass
        return self._actual_position

    def _actual_position_contracts(self, snapshot: MarketSnapshot) -> int:
        return self._refresh_actual_position(snapshot).contracts

    def _find_dom_bot_signal(self, snapshot: MarketSnapshot) -> Optional[Signal]:
        if not self._dom_bot_mode():
            return None
        levels = self._refresh_dom_ladder(snapshot)
        if len(levels) < 12:
            return None
        center_index = len(levels) // 2
        max_row_distance = 12
        best_candidate: Optional[tuple[float, Signal]] = None

        for idx in range(5, len(levels) - 1):
            level = levels[idx]
            entry_row = levels[idx + 1]
            if level.sell_qty is None or level.sell_qty <= 0:
                continue
            sample = [levels[pos].sell_qty for pos in range(idx - 5, idx) if levels[pos].sell_qty is not None]
            if len(sample) < 5:
                continue
            avg_qty = sum(sample) / len(sample)
            if avg_qty <= 0:
                continue
            ratio = level.sell_qty / avg_qty
            row_distance = abs(idx - center_index)
            if ratio < 5.0 or row_distance > max_row_distance:
                continue
            score = (ratio * 10.0) - (row_distance * 0.8)
            signal = Signal(
                side=Side.SELL,
                score=max(self.config.min_signal_score, min(12, int(round(ratio + 2)))),
                price=entry_row.price,
                strategy_name="DOM BOT Sell Wall",
                reasons=[
                    f"parede_venda_{ratio:.1f}x",
                    f"preco_parede={level.price:.3f}",
                    f"entrada={entry_row.price:.3f}",
                    f"media5={avg_qty:.1f}",
                ],
                dom_point_x=entry_row.price_x,
                dom_point_y=entry_row.y,
            )
            if best_candidate is None or score > best_candidate[0]:
                best_candidate = (score, signal)

        for idx in range(1, len(levels) - 5):
            level = levels[idx]
            entry_row = levels[idx - 1]
            if level.buy_qty is None or level.buy_qty <= 0:
                continue
            sample = [levels[pos].buy_qty for pos in range(idx + 1, idx + 6) if levels[pos].buy_qty is not None]
            if len(sample) < 5:
                continue
            avg_qty = sum(sample) / len(sample)
            if avg_qty <= 0:
                continue
            ratio = level.buy_qty / avg_qty
            row_distance = abs(idx - center_index)
            if ratio < 5.0 or row_distance > max_row_distance:
                continue
            score = (ratio * 10.0) - (row_distance * 0.8)
            signal = Signal(
                side=Side.BUY,
                score=max(self.config.min_signal_score, min(12, int(round(ratio + 2)))),
                price=entry_row.price,
                strategy_name="DOM BOT Buy Wall",
                reasons=[
                    f"parede_compra_{ratio:.1f}x",
                    f"preco_parede={level.price:.3f}",
                    f"entrada={entry_row.price:.3f}",
                    f"media5={avg_qty:.1f}",
                ],
                dom_point_x=entry_row.price_x,
                dom_point_y=entry_row.y,
            )
            if best_candidate is None or score > best_candidate[0]:
                best_candidate = (score, signal)

        return best_candidate[1] if best_candidate is not None else None

    def _points_to_price(self, points: float) -> float:
        return points * self.point_value

    def _round_to_tick(self, price: float) -> float:
        if self.tick_size <= 0:
            return price
        ticks = round(price / self.tick_size)
        return round(ticks * self.tick_size, 6)

    def _entry_distance_limit(self) -> float:
        if self._continuous_mode():
            return self.tick_size * 2.0
        return self.tick_size * 4.0

    def _pending_relevance_distance(self) -> float:
        if self._continuous_mode():
            return self.tick_size * 3.0
        return self._points_to_price(35.0)

    def _pending_max_age_ms(self) -> float:
        if self._continuous_mode():
            return 2800.0
        return float(max(self.config.time_stop_ms, 6000))

    def _pending_min_rest_ms(self) -> float:
        if self._continuous_mode():
            return 450.0
        return 150.0

    def _loss_cut_threshold_points(self) -> float:
        if self._continuous_mode():
            return max(8.0, min(self.config.stop_points * 0.70, 20.0))
        return max(6.0, self.config.stop_points * 0.80)

    def _recovery_unlikely(self, snapshot: MarketSnapshot) -> bool:
        if self.position is None:
            return False
        pnl = self._current_pnl(snapshot)
        if pnl >= 0:
            return False
        if abs(pnl) < self._loss_cut_threshold_points():
            return False

        diag = self.engine.last_diagnostics()
        if diag is None:
            return False

        if self.position.side == Side.BUY:
            opposite_score = diag.sell_score
            own_score = diag.buy_score
            opposite_flow = diag.flow_scalp_sell or diag.continuation_sell or diag.absorption_sell
            top_against = diag.top_imbalance <= -(self.engine.config.min_top_imbalance * 0.75)
            delta_against = diag.delta_1s <= -(self.engine.config.min_delta * 0.70)
            lost_support = (not diag.vap_support_buy) and diag.distance_to_poc > (self.tick_size * 2.0)
        else:
            opposite_score = diag.buy_score
            own_score = diag.sell_score
            opposite_flow = diag.flow_scalp_buy or diag.continuation_buy or diag.absorption_buy
            top_against = diag.top_imbalance >= (self.engine.config.min_top_imbalance * 0.75)
            delta_against = diag.delta_1s >= (self.engine.config.min_delta * 0.70)
            lost_support = (not diag.vap_support_sell) and diag.distance_to_poc > (self.tick_size * 2.0)

        strong_opposite = opposite_score >= max(self.config.min_signal_score, own_score + 1)
        return strong_opposite and (opposite_flow or (top_against and delta_against) or lost_support) and (
            not self._flow_supports_position()
        )

    def _entry_price_for_signal(self, snapshot: MarketSnapshot, side: Side) -> float:
        if self.config.engine_profile == "simons_flow":
            recent_prices = [price for price in list(self._recent_last_prices)[-12:] if price > 0]
            if len(recent_prices) >= 3:
                if side == Side.BUY:
                    lows = sorted(recent_prices)[:3]
                    candidate = sum(lows) / len(lows)
                    if snapshot.bid_price > 0:
                        candidate = min(candidate, snapshot.bid_price)
                    return self._round_to_tick(candidate)
                highs = sorted(recent_prices, reverse=True)[:3]
                candidate = sum(highs) / len(highs)
                if snapshot.ask_price > 0:
                    candidate = max(candidate, snapshot.ask_price)
                return self._round_to_tick(candidate)
        diag = self.engine.last_diagnostics()
        distance_limit = self._entry_distance_limit()
        last_price = snapshot.last_price if snapshot.last_price > 0 else 0.0
        if side == Side.BUY:
            candidate = snapshot.bid_price if snapshot.bid_price > 0 else snapshot.last_price - self.tick_size
            if diag is not None and diag.vap_support_buy:
                cap = candidate + self.tick_size
                candidate = max(candidate, min(diag.recent_poc, cap))
            if snapshot.ask_price > 0 and snapshot.ask_price > snapshot.bid_price:
                candidate = min(candidate, snapshot.ask_price - self.tick_size)
            if last_price > 0:
                upper = snapshot.bid_price if snapshot.bid_price > 0 else last_price - self.tick_size
                lower = last_price - distance_limit
                candidate = max(lower, min(candidate, upper))
            return self._round_to_tick(candidate)

        candidate = snapshot.ask_price if snapshot.ask_price > 0 else snapshot.last_price + self.tick_size
        if diag is not None and diag.vap_support_sell:
            floor = candidate - self.tick_size
            candidate = min(candidate, max(diag.recent_poc, floor))
        if snapshot.bid_price > 0 and snapshot.ask_price > snapshot.bid_price:
            candidate = max(candidate, snapshot.bid_price + self.tick_size)
        if last_price > 0:
            lower = snapshot.ask_price if snapshot.ask_price > 0 else last_price + self.tick_size
            upper = last_price + distance_limit
            candidate = min(upper, max(candidate, lower))
        return self._round_to_tick(candidate)

    def _target_points_for_entry(self, side: Side, strategy_name: str) -> float:
        target_points = self.config.target_points
        if self.config.engine_profile == "simons_flow":
            return 30.0
        if self.config.engine_profile != "dom_bot":
            return target_points
        diag = self.engine.last_diagnostics()
        if diag is None:
            return max(20.0, min(50.0, target_points))
        void_ticks = diag.upper_void_ticks if side == Side.BUY else diag.lower_void_ticks
        void_points = max(20.0, min(50.0, max(void_ticks, 4) * (self.tick_size / self.point_value)))
        target_points = max(20.0, min(50.0, target_points))
        if ("Absorption reversal" in strategy_name) or ("VWAP reversion" in strategy_name):
            return max(20.0, min(30.0, max(target_points, min(void_points, 30.0))))
        if ("Momentum breakout" in strategy_name) or ("Liquidity pull" in strategy_name) or ("DOM imbalance" in strategy_name):
            return max(30.0, min(50.0, max(target_points, void_points)))
        return max(20.0, min(50.0, max(target_points, min(void_points, 35.0))))

    def _entry_relevance_ok(self, snapshot: MarketSnapshot) -> bool:
        if self.pending_entry is None:
            return False
        diag = self.engine.last_diagnostics()
        if diag is None:
            return False
        stale_ms = (snapshot.ts - self.pending_entry.placed_at).total_seconds() * 1000.0
        if stale_ms > self._pending_max_age_ms():
            return False
        relevance_distance = self._pending_relevance_distance()
        if self.pending_entry.side == Side.BUY:
            if diag.sell_score > diag.buy_score + 2:
                return False
            if diag.buy_score < max(self.config.min_signal_score - 2, 2):
                return False
            return snapshot.last_price <= (self.pending_entry.price + relevance_distance + self.tick_size)
        if diag.buy_score > diag.sell_score + 2:
            return False
        if diag.sell_score < max(self.config.min_signal_score - 2, 2):
            return False
        return snapshot.last_price >= (self.pending_entry.price - relevance_distance - self.tick_size)

    def _pending_entry_touched(self, snapshot: MarketSnapshot) -> bool:
        if self.pending_entry is None:
            return False
        if self.pending_entry.side == Side.BUY:
            return (
                (snapshot.last_price <= self.pending_entry.price)
                or (snapshot.ask_price > 0 and snapshot.ask_price <= self.pending_entry.price)
            )
        return (
            (snapshot.last_price >= self.pending_entry.price)
            or (snapshot.bid_price > 0 and snapshot.bid_price >= self.pending_entry.price)
        )

    def _pending_entry_filled(self, snapshot: MarketSnapshot) -> bool:
        if self.pending_entry is None:
            return False
        if self._dom_bot_mode():
            rested_ms = (snapshot.ts - self.pending_entry.placed_at).total_seconds() * 1000.0
            if rested_ms < max(self._pending_min_rest_ms(), 280.0):
                return False
            if self.pending_entry.side == Side.BUY:
                through_price = self.pending_entry.price - self.tick_size
                crossed = (snapshot.last_price <= through_price) or (
                    snapshot.ask_price > 0 and snapshot.ask_price <= through_price
                )
            else:
                through_price = self.pending_entry.price + self.tick_size
                crossed = (snapshot.last_price >= through_price) or (
                    snapshot.bid_price > 0 and snapshot.bid_price >= through_price
                )
            if crossed:
                self.pending_entry.missing_confirms += 1
            else:
                self.pending_entry.missing_confirms = 0
            return self.pending_entry.touches >= 1 and self.pending_entry.missing_confirms >= 2
        if not self.pending_entry.visually_confirmed:
            return False
        rested_ms = (snapshot.ts - self.pending_entry.placed_at).total_seconds() * 1000.0
        if rested_ms < self._pending_min_rest_ms():
            return False
        if not self.pending_entry.base_signature and not self.pending_entry.placed_signature:
            if self.pending_entry.side == Side.BUY:
                return (
                    snapshot.last_price <= self.pending_entry.price
                    or (snapshot.ask_price > 0 and snapshot.ask_price <= self.pending_entry.price)
                )
            return (
                snapshot.last_price >= self.pending_entry.price
                or (snapshot.bid_price > 0 and snapshot.bid_price >= self.pending_entry.price)
            )
        current_point = RelativePoint(x=self.pending_entry.point_x, y=self.pending_entry.point_y)
        current_signature = self.executor.ui.dom_cell_signature(current_point, radius_x=24, radius_y=7)
        dist_base = self.executor.ui.dom_signature_distance(current_signature, self.pending_entry.base_signature)
        dist_placed = self.executor.ui.dom_signature_distance(current_signature, self.pending_entry.placed_signature)
        marker_still_visible = dist_placed <= max(dist_base * 0.92, 18.0)
        if marker_still_visible:
            self.pending_entry.missing_confirms = 0
            return False
        self.pending_entry.missing_confirms += 1
        if self.pending_entry.side == Side.BUY:
            through_price = self.pending_entry.price - self.tick_size
            if (snapshot.last_price <= through_price) or (snapshot.ask_price > 0 and snapshot.ask_price <= through_price):
                return self.pending_entry.missing_confirms >= 2
            return self.pending_entry.touches >= 3 and self.pending_entry.missing_confirms >= 2
        through_price = self.pending_entry.price + self.tick_size
        if (snapshot.last_price >= through_price) or (snapshot.bid_price > 0 and snapshot.bid_price >= through_price):
            return self.pending_entry.missing_confirms >= 2
        return self.pending_entry.touches >= 3 and self.pending_entry.missing_confirms >= 2

    def _place_pending_entry(
        self,
        snapshot: MarketSnapshot,
        side: Side,
        score: int,
        strategy_name: str,
        reasons: list[str],
        signal_price: Optional[float] = None,
        signal_point: Optional[RelativePoint] = None,
        stop_points_override: Optional[float] = None,
        target_points_override: Optional[float] = None,
    ) -> None:
        if self.position is not None or self.pending_entry is not None or self.pending_market_entry is not None:
            return
        if not self._dom_bot_mode() and self._actual_position_contracts(snapshot) > 0:
            self._log(
                "entry_blocked",
                snapshot,
                {"side": side.value, "score": score, "reason": "posicao_real_aberta"},
            )
            return
        if not self._liquidity_gate(snapshot, side, score):
            self._log(
                "liquidity_rejected",
                snapshot,
                {"side": side.value, "score": score, "reason": "liquidez_ou_fluxo_insuficiente"},
            )
            return
        if self._continuous_mode():
            self.executor.cancel_all_and_flatten()
            time.sleep(0.08)
        if self._dom_bot_mode():
            self.executor.set_reduce_only(False)
        if self.config.engine_profile == "simons_flow":
            self.executor.configure_bracket(
                target_points=int(round(self._target_points_for_entry(side, strategy_name))),
                stop_points=int(round(self.config.stop_points)),
            )
        elif self.config.contracts != 1:
            self.executor.set_contracts(self.config.contracts)
        entry_price = self._round_to_tick(signal_price) if signal_price is not None else self._entry_price_for_signal(snapshot, side)
        self._entry_command_until = time.monotonic() + 1.2
        placement = self.executor.place_limit(
            side,
            entry_price,
            snapshot.last_price,
            role="entry",
            custom_point=signal_point if self._dom_bot_mode() else None,
        )
        if not placement.get("changed", False):
            self._log(
                "placement_failed",
                snapshot,
                {"side": side.value, "price": entry_price, "score": score, "reason": "sem_confirmacao_visual"},
            )
            if self._continuous_mode():
                self._entry_resume_after = time.monotonic() + 0.45
            return
        point = placement["point"]
        self.pending_entry = PendingOrder(
            side=side,
            price=entry_price,
            placed_at=snapshot.ts,
            score=score,
            point_x=point.x,
            point_y=point.y,
            base_signature=placement["before_signature"],
            placed_signature=placement["after_signature"],
            visually_confirmed=True,
            strategy_name=strategy_name,
            reasons=reasons,
            stop_points_override=stop_points_override,
            target_points_override=target_points_override,
        )
        self._log(
            "pending_entry",
            snapshot,
            {"side": side.value, "price": entry_price, "score": score, "strategy_name": strategy_name, "reasons": reasons},
        )

    def _cancel_pending_entry(self, snapshot: MarketSnapshot, reason: str) -> None:
        if self.pending_entry is None:
            return
        custom_point = None
        if self._dom_bot_mode():
            custom_point = RelativePoint(self.pending_entry.point_x, self.pending_entry.point_y)
        if self._dom_bot_mode():
            self.executor.cancel_all_and_flatten()
        else:
            self.executor.cancel_limit(
                self.pending_entry.side,
                self.pending_entry.price,
                snapshot.last_price,
                role="entry",
                custom_point=custom_point,
            )
        self._log(
            "entry_cancelled",
            snapshot,
            {"side": self.pending_entry.side.value, "price": self.pending_entry.price, "reason": reason},
        )
        if hasattr(self.executor, "cancel_entry"):
            try:
                self.executor.cancel_entry()
            except Exception:
                pass
        self.pending_entry = None
        if self._continuous_mode():
            self._entry_resume_after = time.monotonic() + 0.6

    def _activate_position_from_pending(self, snapshot: MarketSnapshot) -> None:
        if self.pending_entry is None:
            return
        if self._dom_bot_mode() and self._actual_position_contracts(snapshot) <= 0:
            return
        entry = self.pending_entry.price
        stop_points = (
            self.pending_entry.stop_points_override
            if self.pending_entry.stop_points_override is not None
            else self.config.stop_points
        )
        target_points = (
            self.pending_entry.target_points_override
            if self.pending_entry.target_points_override is not None
            else self._target_points_for_entry(self.pending_entry.side, self.pending_entry.strategy_name)
        )
        stop_distance = self._points_to_price(stop_points)
        target_distance = self._points_to_price(target_points)
        if self.pending_entry.side == Side.BUY:
            self.position = BotPosition(
                side=Side.BUY,
                entry_price=entry,
                opened_at=snapshot.ts,
                best_price=max(entry, snapshot.last_price),
                stop_price=entry - stop_distance,
                target_price=entry + target_distance,
                signal_score=self.pending_entry.score,
                strategy_name=self.pending_entry.strategy_name,
                reasons=self.pending_entry.reasons,
            )
        else:
            self.position = BotPosition(
                side=Side.SELL,
                entry_price=entry,
                opened_at=snapshot.ts,
                best_price=min(entry, snapshot.last_price),
                stop_price=entry + stop_distance,
                target_price=entry - target_distance,
                signal_score=self.pending_entry.score,
                strategy_name=self.pending_entry.strategy_name,
                reasons=self.pending_entry.reasons,
            )
        pending = self.pending_entry
        self.pending_entry = None
        if self._dom_bot_mode():
            self.executor.set_reduce_only(True)
        if hasattr(self.executor, "mark_position_open"):
            try:
                self.executor.mark_position_open(self.position.side, entry, self.config.contracts)
            except Exception:
                pass
        self._arm_exit_orders(snapshot)
        self._log(
            "entry",
            snapshot,
            {
                "side": self.position.side.value,
                "score": pending.score,
                "strategy_name": pending.strategy_name,
                "reasons": pending.reasons,
                "entry_price": entry,
            },
        )

    def _arm_exit_orders(self, snapshot: MarketSnapshot) -> None:
        if self.position is None:
            return
        if self._continuous_mode():
            self.position.target_order_price = None
            self.position.stop_order_price = None
            self._log(
                "orders_armed",
                snapshot,
                {
                    "side": self.position.side.value,
                    "stop_price": self.position.stop_price,
                    "target_price": self.position.target_price,
                    "mode": "internal_flatten",
                },
            )
            return
        if self.position.side == Side.BUY:
            self.executor.place_limit(Side.SELL, self.position.target_price, snapshot.last_price, role="target")
            self.executor.place_limit(Side.SELL, self.position.stop_price, snapshot.last_price, role="stop")
        else:
            self.executor.place_limit(Side.BUY, self.position.target_price, snapshot.last_price, role="target")
            self.executor.place_limit(Side.BUY, self.position.stop_price, snapshot.last_price, role="stop")
        self.position.target_order_price = self.position.target_price
        self.position.stop_order_price = self.position.stop_price
        self._log(
            "orders_armed",
            snapshot,
            {
                "side": self.position.side.value,
                "stop_price": self.position.stop_price,
                "target_price": self.position.target_price,
            },
        )

    def _enable_runner_mode(self, snapshot: MarketSnapshot) -> None:
        if self.position is None:
            return
        if not self._continuous_mode():
            if self.position.target_order_price is None:
                return
        if self.position.runner_active:
            return
        self.position.runner_active = True
        if not self._continuous_mode():
            order_side = Side.SELL if self.position.side == Side.BUY else Side.BUY
            self.executor.cancel_limit(order_side, self.position.target_order_price, snapshot.last_price, role="target")
            self.position.target_order_price = None
        self._log(
            "runner_mode",
            snapshot,
            {
                "side": self.position.side.value,
                "best_gain_points": round(self._best_gain(), 2),
                "stop_price": self.position.stop_price,
            },
        )

    def _refresh_stop_order(self, snapshot: MarketSnapshot) -> None:
        if self.position is None:
            return
        if self._continuous_mode():
            return
        if self.position.stop_order_price is not None and abs(self.position.stop_order_price - self.position.stop_price) < (
            self.tick_size / 2.0
        ):
            return
        order_side = Side.SELL if self.position.side == Side.BUY else Side.BUY
        if self.position.stop_order_price is not None:
            self.executor.cancel_limit(order_side, self.position.stop_order_price, snapshot.last_price, role="stop")
        self.executor.place_limit(order_side, self.position.stop_price, snapshot.last_price, role="stop")
        self.position.stop_order_price = self.position.stop_price
        self._log("orders_updated", snapshot, {"order_kind": "stop", "stop_price": self.position.stop_price})

    def _cancel_exit_orders(self, snapshot: MarketSnapshot, *, preserve: Optional[str] = None) -> None:
        if self.position is None:
            return
        if self._continuous_mode():
            self.position.stop_order_price = None
            self.position.target_order_price = None
            return
        order_side = Side.SELL if self.position.side == Side.BUY else Side.BUY
        if preserve != "stop" and self.position.stop_order_price is not None:
            self.executor.cancel_limit(order_side, self.position.stop_order_price, snapshot.last_price, role="stop")
            self.position.stop_order_price = None
        if preserve != "target" and self.position.target_order_price is not None:
            self.executor.cancel_limit(order_side, self.position.target_order_price, snapshot.last_price, role="target")
            self.position.target_order_price = None

    def _open_dom_bot_market_position(self, snapshot: MarketSnapshot, signal: Signal) -> None:
        if not self._dom_bot_mode():
            return
        if self.position is not None or self.pending_entry is not None or self.pending_market_entry is not None:
            return
        if self._entries_paused(snapshot):
            return
        self._entry_command_until = time.monotonic() + 1.8
        # Sempre limpa ordens residuais antes de uma nova entrada para nao somar mao antiga.
        self.executor.cancel_all_and_flatten()
        time.sleep(0.22)
        self.executor.set_contracts(self.config.contracts)
        self.executor.set_reduce_only(False)
        self.executor.place_market(signal.side)
        entry_price = snapshot.last_price
        if signal.side == Side.BUY and snapshot.ask_price > 0:
            entry_price = snapshot.ask_price
        elif signal.side == Side.SELL and snapshot.bid_price > 0:
            entry_price = snapshot.bid_price
        entry_price = self._round_to_tick(entry_price)
        stop_distance = self._points_to_price(self.config.stop_points)
        target_distance = self._points_to_price(self._target_points_for_dom_bot())
        if signal.side == Side.BUY:
            stop_price = entry_price - stop_distance
            target_price = entry_price + target_distance
        else:
            stop_price = entry_price + stop_distance
            target_price = entry_price - target_distance
        self.pending_market_entry = PendingMarketEntry(
            side=signal.side,
            expected_entry_price=entry_price,
            placed_at=snapshot.ts,
            score=signal.score,
            stop_price=stop_price,
            target_price=target_price,
            strategy_name=signal.strategy_name,
            reasons=list(signal.reasons),
        )
        self.executor.set_reduce_only(True)
        self._reset_dom_native_setup()
        self._log(
            "entry_sent",
            snapshot,
            {
                "side": signal.side.value,
                "score": signal.score,
                "strategy_name": signal.strategy_name,
                "reasons": signal.reasons,
                "entry_price": entry_price,
            },
        )

    def _confirm_pending_market_entry(self, snapshot: MarketSnapshot, actual_state: BottomPositionState) -> None:
        if self.pending_market_entry is None:
            return
        if actual_state.contracts <= 0:
            return
        pending = self.pending_market_entry
        self.pending_market_entry = None
        self.position = BotPosition(
            side=pending.side,
            entry_price=pending.expected_entry_price,
            opened_at=snapshot.ts,
            best_price=pending.expected_entry_price,
            stop_price=pending.stop_price,
            target_price=pending.target_price,
            signal_score=pending.score,
            strategy_name=pending.strategy_name,
            reasons=list(pending.reasons),
        )
        self.executor.set_reduce_only(True)
        if hasattr(self.executor, "mark_position_open"):
            try:
                self.executor.mark_position_open(self.position.side, pending.expected_entry_price, actual_state.contracts or self.config.contracts)
            except Exception:
                pass
        self._reset_dom_native_setup()
        self._arm_exit_orders(snapshot)
        self._entry_command_until = time.monotonic() + 0.7
        self._log(
            "entry",
            snapshot,
            {
                "side": pending.side.value,
                "score": pending.score,
                "strategy_name": pending.strategy_name,
                "reasons": pending.reasons,
                "entry_price": pending.expected_entry_price,
                "confirmed_contracts": actual_state.contracts,
            },
        )

    def _expire_pending_market_entry(self, snapshot: MarketSnapshot) -> bool:
        if self.pending_market_entry is None:
            return False
        waited_ms = (snapshot.ts - self.pending_market_entry.placed_at).total_seconds() * 1000.0
        if waited_ms < 1800.0:
            return False
        pending = self.pending_market_entry
        self.pending_market_entry = None
        self.executor.cancel_all_and_flatten()
        self.executor.set_reduce_only(True)
        self.executor.set_contracts(self.config.contracts)
        self._entry_resume_after = time.monotonic() + 1.0
        self._log(
            "entry_rejected",
            snapshot,
            {
                "side": pending.side.value,
                "score": pending.score,
                "strategy_name": pending.strategy_name,
                "reasons": pending.reasons,
                "entry_price": pending.expected_entry_price,
                "reason": "sem_confirmacao_de_posicao",
            },
        )
        return True

    def _enforce_dom_serial_cleanup(self, snapshot: MarketSnapshot) -> None:
        if not self._dom_bot_mode():
            return
        now_monotonic = time.monotonic()
        if self._position_closing_until is None or now_monotonic >= self._position_closing_until:
            return
        if self._last_safety_flatten_at is not None and (snapshot.ts - self._last_safety_flatten_at) < timedelta(milliseconds=1200):
            return
        self._last_safety_flatten_at = snapshot.ts
        self.executor.cancel_all_and_flatten()
        self.executor.set_reduce_only(True)
        self.executor.set_contracts(self.config.contracts)
        self._log(
            "serial_cleanup",
            snapshot,
            {"remaining_ms": round(max(self._position_closing_until - now_monotonic, 0.0) * 1000.0, 0)},
        )

    def on_snapshot(self, snapshot: MarketSnapshot) -> None:
        if self._last_snapshot_ts == snapshot.ts:
            self._maybe_emit_status(snapshot)
            return
        self._last_snapshot_ts = snapshot.ts
        self._update_liquidity_state(snapshot)
        self._update_proflix_bars(snapshot)
        self._enforce_dom_serial_cleanup(snapshot)
        actual_state = self._refresh_actual_position(snapshot)
        if self._dom_bot_mode() and self.pending_market_entry is not None:
            if actual_state.contracts > 0:
                self._confirm_pending_market_entry(snapshot, actual_state)
                actual_state = self._refresh_actual_position(snapshot)
            elif self._expire_pending_market_entry(snapshot):
                self._maybe_emit_status(snapshot)
                return
        if actual_state.contracts > self.config.contracts:
            if self._last_safety_flatten_at is None or (snapshot.ts - self._last_safety_flatten_at) >= timedelta(seconds=1):
                self._last_safety_flatten_at = snapshot.ts
                self.executor.cancel_all_and_flatten() if self._dom_bot_mode() else self.executor.flatten()
                self.pending_entry = None
                self.pending_market_entry = None
                self._entry_resume_after = time.monotonic() + 2.5
                self._log(
                    "safety_flatten",
                    snapshot,
                    {"contracts": actual_state.contracts, "allowed": self.config.contracts, "reason": "excesso_de_contratos"},
                )
            self._maybe_emit_status(snapshot)
            return
        if self._dom_bot_mode() and actual_state.contracts > 0 and self.position is None:
            if self.pending_market_entry is not None:
                self._confirm_pending_market_entry(snapshot, actual_state)
            else:
                if self.pending_entry is not None:
                    self.pending_entry = None
                self._entry_resume_after = time.monotonic() + 1.2
                self._maybe_emit_status(snapshot)
                return

        if self.blocked:
            self._maybe_emit_status(snapshot)
            return

        latest_signal = None
        for event in self.adapter.to_events(snapshot):
            signal = self.engine.on_tiny_book(event) if isinstance(event, TinyBookEvent) else self.engine.on_trade(event)
            if signal is not None:
                latest_signal = signal
        if self._proflix_mode():
            latest_signal = self._find_proflix_signal(snapshot)
        if self._dom_bot_mode():
            latest_signal = self._find_dom_bot_native_signal(snapshot)
        self._last_signal = latest_signal

        if self._dom_bot_mode():
            if self.position is not None:
                self._manage_position(snapshot)
            else:
                if not self._dom_market_mode():
                    self._manage_pending_entry(snapshot)
                if (
                    self.position is None
                    and self.pending_entry is None
                    and self.pending_market_entry is None
                    and latest_signal is not None
                    and latest_signal.score >= self.config.min_signal_score
                    and self._can_open_signal(snapshot, latest_signal.side, latest_signal.score)
                ):
                    if self._dom_market_mode():
                        self._open_dom_bot_market_position(snapshot, latest_signal)
                    else:
                        self._place_pending_entry(
                            snapshot,
                            latest_signal.side,
                            latest_signal.score,
                            latest_signal.strategy_name,
                            latest_signal.reasons,
                            latest_signal.price,
                        )
            self._maybe_emit_status(snapshot)
            return

        if self.position is not None:
            self._manage_position(snapshot)
        else:
            self._manage_pending_entry(snapshot)
            if (
                self.position is None
                and self.pending_entry is None
                and actual_state.contracts <= 0
                and latest_signal is not None
                and latest_signal.score >= self.config.min_signal_score
                and self._can_open_signal(snapshot, latest_signal.side, latest_signal.score)
            ):
                stop_points_override = None
                target_points_override = None
                if self._proflix_mode():
                    stop_points_override, target_points_override = self._proflix_order_points()
                self._place_pending_entry(
                    snapshot,
                    latest_signal.side,
                    latest_signal.score,
                    latest_signal.strategy_name,
                    latest_signal.reasons,
                    latest_signal.price,
                    RelativePoint(latest_signal.dom_point_x, latest_signal.dom_point_y)
                    if latest_signal.dom_point_x is not None and latest_signal.dom_point_y is not None
                    else None,
                    stop_points_override=stop_points_override,
                    target_points_override=target_points_override,
                )
        self._maybe_emit_status(snapshot)

    def _manage_pending_entry(self, snapshot: MarketSnapshot) -> None:
        if self.pending_entry is None:
            return
        if self._pending_entry_touched(snapshot):
            self.pending_entry.touches += 1
        if self._pending_entry_filled(snapshot):
            self._activate_position_from_pending(snapshot)
            return
        if self._proflix_mode():
            stale_ms = (snapshot.ts - self.pending_entry.placed_at).total_seconds() * 1000.0
            current_signal = self._last_signal if isinstance(self._last_signal, Signal) else None
            if current_signal is not None and current_signal.side != self.pending_entry.side:
                self._cancel_pending_entry(snapshot, "bos_oposto")
                return
            if stale_ms > 180000.0:
                self._cancel_pending_entry(snapshot, "ordem_envelheceu")
                return
            if self.pending_entry.side == Side.BUY and snapshot.last_price > (self.pending_entry.price + (self.tick_size * 12.0)):
                self._cancel_pending_entry(snapshot, "mercado_distante")
                return
            if self.pending_entry.side == Side.SELL and snapshot.last_price < (self.pending_entry.price - (self.tick_size * 12.0)):
                self._cancel_pending_entry(snapshot, "mercado_distante")
                return
            return
        if self._dom_bot_mode():
            current_signal = self._last_signal if isinstance(self._last_signal, Signal) else None
            stale_ms = (snapshot.ts - self.pending_entry.placed_at).total_seconds() * 1000.0
            if current_signal is None or current_signal.side != self.pending_entry.side:
                if stale_ms < 1200.0:
                    return
                self._cancel_pending_entry(snapshot, "parede_sumiu")
                return
            if stale_ms > 1400.0 and abs(current_signal.price - self.pending_entry.price) > (self.tick_size * 2.0):
                side = self.pending_entry.side
                score = max(self.pending_entry.score, current_signal.score)
                strategy_name = current_signal.strategy_name
                reasons = list(current_signal.reasons)
                self._cancel_pending_entry(snapshot, "reposicionando")
                self._place_pending_entry(
                    snapshot,
                    side,
                    score,
                    strategy_name,
                    reasons,
                    current_signal.price,
                    RelativePoint(current_signal.dom_point_x, current_signal.dom_point_y)
                    if current_signal.dom_point_x is not None and current_signal.dom_point_y is not None
                    else None,
                )
                return
            if stale_ms > 20000.0:
                self._cancel_pending_entry(snapshot, "parede_envelheceu")
                return
            return
        if not self._entry_relevance_ok(snapshot):
            self._cancel_pending_entry(snapshot, "ponto_perdeu_relevancia")
            return
        desired_price = self._entry_price_for_signal(snapshot, self.pending_entry.side)
        price_change = abs(desired_price - self.pending_entry.price)
        elapsed_ms = (snapshot.ts - self.pending_entry.placed_at).total_seconds() * 1000.0
        should_reprice = price_change >= (self.tick_size * 2.0) or (
            elapsed_ms >= 1400.0 and price_change >= (self.tick_size * 2.0)
        )
        if should_reprice:
            side = self.pending_entry.side
            score = self.pending_entry.score
            strategy_name = self.pending_entry.strategy_name
            reasons = list(self.pending_entry.reasons)
            self._cancel_pending_entry(snapshot, "reposicionando")
            self._place_pending_entry(snapshot, side, score, strategy_name, reasons)

    def _manage_position(self, snapshot: MarketSnapshot) -> None:
        if self.position is None:
            return
        if self.config.engine_profile == "simons_flow":
            actual_state = self._refresh_actual_position(snapshot)
            if actual_state.contracts <= 0:
                self._finalize_position(snapshot, snapshot.last_price, "profit_bracket_exit")
                return

        if self.position.side == Side.BUY:
            self.position.best_price = max(self.position.best_price, snapshot.last_price)
            gain = (self.position.best_price - self.position.entry_price) / self.point_value
            if gain >= self.config.breakeven_trigger:
                self.position.stop_price = max(
                    self.position.stop_price,
                    self.position.entry_price + self._points_to_price(self.config.breakeven_offset),
                )
            if gain >= self.config.trailing_trigger:
                self.position.stop_price = max(
                    self.position.stop_price,
                    self.position.best_price - self._points_to_price(self.config.trailing_distance),
                )
            if gain >= self.config.trailing_trigger and self._flow_supports_position():
                self._enable_runner_mode(snapshot)
            self._refresh_stop_order(snapshot)
            target_hit = snapshot.last_price >= self.position.target_price or (
                snapshot.bid_price > 0 and snapshot.bid_price >= self.position.target_price
            )
            if (not self._continuous_mode() and self.position.target_order_price is not None and target_hit) or (
                self._continuous_mode()
                and target_hit
                and (self._opposite_pressure() or not self._flow_supports_position())
            ):
                self._close_position(snapshot, self.position.target_price, "target")
                return
            if snapshot.last_price <= self.position.stop_price or (
                snapshot.ask_price > 0 and snapshot.ask_price <= self.position.stop_price
            ):
                self._close_position(snapshot, self.position.stop_price, "stop")
                return
            if self._continuous_mode() and gain >= 30.0 and self._opposite_pressure():
                self._close_position(snapshot, snapshot.last_price, "protect_30")
                return

        if self.position and self.position.side == Side.SELL:
            self.position.best_price = min(self.position.best_price, snapshot.last_price)
            gain = (self.position.entry_price - self.position.best_price) / self.point_value
            if gain >= self.config.breakeven_trigger:
                self.position.stop_price = min(
                    self.position.stop_price,
                    self.position.entry_price - self._points_to_price(self.config.breakeven_offset),
                )
            if gain >= self.config.trailing_trigger:
                self.position.stop_price = min(
                    self.position.stop_price,
                    self.position.best_price + self._points_to_price(self.config.trailing_distance),
                )
            if gain >= self.config.trailing_trigger and self._flow_supports_position():
                self._enable_runner_mode(snapshot)
            self._refresh_stop_order(snapshot)
            target_hit = snapshot.last_price <= self.position.target_price or (
                snapshot.ask_price > 0 and snapshot.ask_price <= self.position.target_price
            )
            if (not self._continuous_mode() and self.position.target_order_price is not None and target_hit) or (
                self._continuous_mode()
                and target_hit
                and (self._opposite_pressure() or not self._flow_supports_position())
            ):
                self._close_position(snapshot, self.position.target_price, "target")
                return
            if snapshot.last_price >= self.position.stop_price or (
                snapshot.bid_price > 0 and snapshot.bid_price >= self.position.stop_price
            ):
                self._close_position(snapshot, self.position.stop_price, "stop")
                return
            if self._continuous_mode() and gain >= 30.0 and self._opposite_pressure():
                self._close_position(snapshot, snapshot.last_price, "protect_30")
                return

        if self.position and self._continuous_mode() and self._recovery_unlikely(snapshot):
            self._close_position(snapshot, snapshot.last_price, "flow_fail_loss")
            return

        if self.position:
            timed_exit = self._timed_exit(snapshot)
            if timed_exit is not None:
                exit_price, reason = timed_exit
                self._close_position(snapshot, exit_price, reason)

    def _timed_exit(self, snapshot: MarketSnapshot) -> Optional[tuple[float, str]]:
        if self.position is None:
            return None
        elapsed = snapshot.ts - self.position.opened_at
        pnl = self._current_pnl(snapshot)
        best_gain = self._best_gain()
        if not self._continuous_mode():
            if elapsed < timedelta(milliseconds=self.config.time_stop_ms):
                return None
            if pnl < self.config.min_progress_points:
                return snapshot.last_price, "time_stop"
            return None

        soft_ms = self.config.time_stop_ms
        hard_ms = max(self.config.time_stop_ms * 3, self.config.time_stop_ms + 4000)
        profit_floor = max(5.0, self.config.breakeven_offset)
        flow_ok = self._flow_supports_position()
        opposite_pressure = self._opposite_pressure()

        if elapsed >= timedelta(milliseconds=soft_ms):
            if pnl >= profit_floor and (not flow_ok or opposite_pressure):
                return snapshot.last_price, "time_profit"
            if best_gain >= profit_floor and pnl > 0 and not flow_ok:
                return snapshot.last_price, "flow_fade_profit"

        if elapsed >= timedelta(milliseconds=hard_ms):
            if pnl > 0:
                return snapshot.last_price, "hard_time_profit"
            if not flow_ok and pnl < self.config.min_progress_points:
                return snapshot.last_price, "hard_time_stop"
        return None

    def _close_position(self, snapshot: MarketSnapshot, exit_price: float, reason: str) -> None:
        if self.position is None:
            return
        self._cancel_exit_orders(snapshot)
        if self._dom_bot_mode():
            self.executor.cancel_all_and_flatten()
        else:
            self.executor.flatten()
        self._finalize_position(snapshot, exit_price, reason)

    def _finalize_position(self, snapshot: MarketSnapshot, exit_price: float, reason: str) -> None:
        if self.position is None:
            return
        pnl_price = exit_price - self.position.entry_price
        if self.position.side == Side.SELL:
            pnl_price = self.position.entry_price - exit_price
        pnl = pnl_price / self.point_value
        trade = {
            "ts": snapshot.ts.isoformat(),
            "side": self.position.side.value,
            "strategy_name": self.position.strategy_name,
            "entry_price": self.position.entry_price,
            "exit_price": exit_price,
            "pnl_points": pnl,
            "reason": reason,
            "score": self.position.signal_score,
            "reasons": self.position.reasons,
        }
        self.closed_trades.append(trade)
        self.daily_pnl += pnl
        self.consecutive_losses = self.consecutive_losses + 1 if pnl < 0 else 0
        self._last_exit_side = self.position.side
        self._last_exit_at = snapshot.ts
        if not self._continuous_mode() and (
            self.daily_pnl <= self.config.max_daily_loss or self.consecutive_losses >= self.config.max_consecutive_losses
        ):
            self.blocked = True
        self._log("exit", snapshot, trade)
        self.position = None
        self.pending_entry = None
        self.pending_market_entry = None
        if hasattr(self.executor, "mark_position_flat"):
            try:
                self.executor.mark_position_flat(reason=reason)
            except Exception:
                pass
        if self._continuous_mode():
            self.executor.set_contracts(self.config.contracts)
            cooldown_ms = 1800 if self._dom_bot_mode() else 850
            hold_until = time.monotonic() + (cooldown_ms / 1000.0)
            self._position_closing_until = hold_until if self._dom_bot_mode() else self._position_closing_until
            self._entry_command_until = hold_until if self._dom_bot_mode() else self._entry_command_until
            self._entry_resume_after = hold_until
            if self._dom_bot_mode():
                self.executor.set_reduce_only(True)

    def _maybe_emit_status(self, snapshot: MarketSnapshot) -> None:
        if self._last_status_at is not None:
            elapsed_ms = (snapshot.ts - self._last_status_at).total_seconds() * 1000.0
            if elapsed_ms < self.config.telemetry_interval_ms:
                return
        self._last_status_at = snapshot.ts

        diag = self.engine.last_diagnostics()
        position_state = "flat"
        position_side = Side.UNKNOWN.value
        entry_price = None
        stop_price = None
        target_price = None
        if self.position is not None:
            position_state = "open"
            position_side = self.position.side.value
            entry_price = self.position.entry_price
            stop_price = self.position.stop_price
            target_price = self.position.target_price

        status: dict[str, object] = {
            "source": self.data_source,
            "position_state": position_state,
            "position_side": position_side,
            "actual_position_contracts": self._actual_position.contracts,
            "actual_position_side": self._actual_position.side,
            "entry_price": entry_price,
            "stop_price": stop_price,
            "target_price": target_price,
            "pending_entry_side": self.pending_entry.side.value if self.pending_entry else "none",
            "pending_entry_price": self.pending_entry.price if self.pending_entry else None,
            "pending_entry_score": self.pending_entry.score if self.pending_entry else None,
            "pending_market_side": self.pending_market_entry.side.value if self.pending_market_entry else "none",
            "pending_market_price": self.pending_market_entry.expected_entry_price if self.pending_market_entry else None,
            "daily_pnl_points": round(self.daily_pnl, 2),
            "current_pnl_points": round(self._current_pnl(snapshot), 2),
            "best_gain_points": round(self._best_gain(), 2),
            "blocked": self.blocked,
            "snapshot_age_ms": round((datetime.now() - snapshot.ts).total_seconds() * 1000.0, 1),
            "bid_price": snapshot.bid_price,
            "ask_price": snapshot.ask_price,
            "holdoff_reason": self._holdoff_reason(snapshot, self._last_signal),
        }
        if diag is not None:
            status.update(self._diag_row(diag))
            status["holdoff_reason"] = self._holdoff_reason(snapshot, self._last_signal)
        self._log("status", snapshot, status)

    def _diag_row(self, diag: EvaluationSnapshot) -> dict[str, object]:
        leading_side = "flat"
        leading_score = max(diag.buy_score, diag.sell_score)
        if diag.buy_score > diag.sell_score:
            leading_side = Side.BUY.value
        elif diag.sell_score > diag.buy_score:
            leading_side = Side.SELL.value

        return {
            "engine_profile": diag.profile,
            "buy_score": diag.buy_score,
            "sell_score": diag.sell_score,
            "leading_side": leading_side,
            "leading_score": leading_score,
            "signal_strategy": diag.signal_strategy,
            "buy_reasons": diag.buy_reasons,
            "sell_reasons": diag.sell_reasons,
            "delta_1s": round(diag.delta_1s, 2),
            "tape_qty": round(diag.tape_qty, 2),
            "top_imbalance": round(diag.top_imbalance, 4),
            "avg_top_imbalance": round(diag.avg_top_imbalance, 4),
            "recent_poc": round(diag.recent_poc, 3),
            "distance_to_poc": round(diag.distance_to_poc, 3),
            "upper_void_ticks": diag.upper_void_ticks,
            "lower_void_ticks": diag.lower_void_ticks,
            "session_vwap": round(diag.session_vwap, 3),
            "price_span": round(diag.price_span, 3),
            "cooldown_active": diag.cooldown_active,
            "vap_support_buy": diag.vap_support_buy,
            "vap_support_sell": diag.vap_support_sell,
            "vap_void_buy": diag.vap_void_buy,
            "vap_void_sell": diag.vap_void_sell,
            "absorption_buy": diag.absorption_buy,
            "absorption_sell": diag.absorption_sell,
            "continuation_buy": diag.continuation_buy,
            "continuation_sell": diag.continuation_sell,
            "flow_scalp_buy": diag.flow_scalp_buy,
            "flow_scalp_sell": diag.flow_scalp_sell,
            "dom_imbalance_buy": diag.dom_imbalance_buy,
            "dom_imbalance_sell": diag.dom_imbalance_sell,
            "liquidity_pull_buy": diag.liquidity_pull_buy,
            "liquidity_pull_sell": diag.liquidity_pull_sell,
            "absorption_reversal_buy": diag.absorption_reversal_buy,
            "absorption_reversal_sell": diag.absorption_reversal_sell,
            "momentum_breakout_buy": diag.momentum_breakout_buy,
            "momentum_breakout_sell": diag.momentum_breakout_sell,
            "vwap_reversion_buy": diag.vwap_reversion_buy,
            "vwap_reversion_sell": diag.vwap_reversion_sell,
        }

    def _log(self, kind: str, snapshot: MarketSnapshot, data: dict[str, object]) -> None:
        row = {
            "kind": kind,
            "ts": snapshot.ts.isoformat(),
            "asset": snapshot.asset,
            "last_price": snapshot.last_price,
            **data,
        }
        print(json.dumps(row, ensure_ascii=True), flush=True)

    def summary(self) -> dict[str, object]:
        return {
            "daily_pnl_points": round(self.daily_pnl, 2),
            "closed_trades": len(self.closed_trades),
            "blocked": self.blocked,
            "consecutive_losses": self.consecutive_losses,
        }


def build_data_client(config: BotConfig):
    last_error = None
    export_state = read_profit_export_state(asset=config.asset)
    for source in config.source_priority:
        try:
            if source == "rtd_excel":
                client = ProfitExcelRtdClient(config.asset, indicator_ids=config.indicator_ids)
            elif source == "dde":
                client = ProfitDdeClient(config.asset)
            else:
                continue
            client.connect()
            probe = client.probe()
            if probe.ok:
                return client, probe
            client.close()
            last_error = probe.details
        except Exception as exc:
            last_error = {"source": source, "error": f"{type(exc).__name__}: {exc}"}
    raise RuntimeError(
        "Nenhuma fonte nativa de dados do Profit ficou valida: "
        f"{last_error}. Estado atual da exportacao: {export_state}"
    )


def run_live(config_path: str) -> None:
    config = BotConfig.load(config_path)
    if config.execution_backend == "dll" or config.engine_profile in {"microstructure_balanced", "proflix"}:
        config.contracts = 1
    config_file = Path(config_path)
    config_mtime = config_file.stat().st_mtime if config_file.exists() else 0.0
    using_profit_dll = config.execution_backend == "dll"
    calibration: Optional[SuperDomCalibration] = None
    dll_status: Optional[ProfitDllStatus] = None
    if using_profit_dll:
        dll_adapter = ProfitDllAdapter()
        dll_status = dll_adapter.load()
        print(
            json.dumps(
                {
                    "kind": "dll_preflight",
                    "dll_path": str(dll_status.dll_path) if dll_status.dll_path else None,
                    "loaded": dll_status.loaded,
                    "routing_ready": dll_status.routing_ready,
                    "market_ready": dll_status.market_ready,
                    "execution_ready": dll_status.execution_ready,
                    "signature_spec_loaded": dll_status.signature_spec_loaded,
                    "blocking_reason": dll_status.blocking_reason,
                    "missing_order_exports": dll_status.missing_order_exports,
                    "missing_market_exports": dll_status.missing_market_exports,
                    "missing_signature_exports": dll_status.missing_signature_exports,
                },
                ensure_ascii=True,
            ),
            flush=True,
        )
        if not config.dry_run and not dll_status.execution_ready:
            print(
                json.dumps(
                    {
                        "kind": "dll_blocked",
                        "message": dll_status.blocking_reason
                        or "A ProfitDLL ainda nao esta pronta para roteamento oficial.",
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
            raise RuntimeError(
                dll_status.blocking_reason
                or "A ProfitDLL ainda nao esta pronta para roteamento oficial sem mouse."
            )
        if dll_status.loaded:
            print(
                json.dumps(
                    {
                        "kind": "dll_connected",
                        "dll_path": str(dll_status.dll_path),
                        "dry_run": config.dry_run,
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
        executor = ProfitDllOrderGateway(dll_adapter, config.asset, dry_run=config.dry_run)
    else:
        ui = ProfitUiClient()
        ui.connect()
        ui.ensure_superdom()
        try:
            if config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
                calibration = ui.auto_calibrate_controls_only(config.asset)
            else:
                calibration = ui.auto_calibrate(config.asset)
            calibration.save(config.calibration_file)
        except Exception:
            calibration = SuperDomCalibration.load(config.calibration_file)
            if config.engine_profile not in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"} and (calibration.buy_limit_anchor is None or calibration.sell_limit_anchor is None):
                estimated = ui.estimate_dom_anchors()
                calibration.buy_limit_anchor = estimated["buy_limit_anchor"]
                calibration.sell_limit_anchor = estimated["sell_limit_anchor"]
                calibration.dom_row_height = int(estimated["detected_row_height"])
                calibration.tick_size = tick_size_for_asset(config.asset)
                calibration.save(config.calibration_file)
        executor = SuperDomExecutor(
            ui,
            calibration,
            dry_run=config.dry_run,
            dom_click_entry=False,
        )
        if config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
            executor.neutralize_superdom()
    print(
        json.dumps(
            {
                "kind": "boot",
                "message": "Bot iniciado em modo nativo. Aguardando feed e backend de execucao.",
                "asset": config.asset,
                "engine_profile": config.engine_profile,
                "dry_run": config.dry_run,
                "execution_backend": config.execution_backend,
                "export_state": read_profit_export_state(asset=config.asset),
            },
            ensure_ascii=True,
        ),
        flush=True,
    )
    if using_profit_dll and dll_status is not None and dll_status.execution_ready:
        client = ProfitDllMarketClient(
            dll_adapter,
            config.asset,
            bolsa=config.dll_bolsa,
            init_args=config.dll_init_args,
        )
        client.connect()
        probe = client.probe()
        if not probe.ok:
            print(
                json.dumps(
                    {
                        "kind": "dll_blocked",
                        "message": probe.details.get("error", "A ProfitDLL nao entregou callbacks validos no timeout."),
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
            raise RuntimeError(str(probe.details.get("error", "A ProfitDLL nao entregou callbacks validos no timeout.")))
    else:
        client, probe = build_data_client(config)
    bot = LiveSuperDomBot(config, executor, data_source=probe.source)
    if config.engine_profile in {"scalper_fluxo", "dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
        if config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
            executor.cancel_all_and_flatten()
        else:
            executor.flatten()
        if config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
            executor.set_reduce_only(False)
        if config.engine_profile == "simons_flow":
            executor.configure_bracket(target_points=30, stop_points=500)
        elif config.contracts != 1:
            executor.set_contracts(config.contracts)
        bot.defer_entries_for_ms(2000 if config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"} else 1200)
    print(json.dumps({"kind": "data_source", "probe": asdict(probe)}, ensure_ascii=True), flush=True)
    if using_profit_dll:
        print(
            json.dumps(
                {
                    "kind": "market_subscribed",
                    "backend": "profit_dll" if dll_status is not None and dll_status.execution_ready else "compat_feed_dry_run",
                    "source": probe.source,
                    "asset": config.asset,
                },
                ensure_ascii=True,
            ),
            flush=True,
        )
    poll_interval_ms = config.poll_interval_ms
    try:
        while not bot.blocked:
            if config_file.exists():
                new_mtime = config_file.stat().st_mtime
                if new_mtime != config_mtime:
                    config_mtime = new_mtime
                    updated = BotConfig.load(config_path)
                    bot.apply_runtime_update(updated)
                    print(
                        json.dumps(
                            {
                                "kind": "runtime_reload",
                                "strategy_toggles": updated.strategy_toggles,
                                "target_points": updated.target_points,
                                "stop_points": updated.stop_points,
                            },
                            ensure_ascii=True,
                        ),
                        flush=True,
                    )
            try:
                snapshot = client.snapshot()
            except Exception as exc:
                print(
                    json.dumps(
                        {
                            "kind": "feed_warning",
                            "message": "Falha temporaria ao ler o RTD/DDE. O robo vai tentar de novo no proximo ciclo.",
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                        ensure_ascii=True,
                    ),
                    flush=True,
                )
                time.sleep(poll_interval_ms / 1000.0)
                continue
            if snapshot is not None:
                bot.on_snapshot(snapshot)
            time.sleep(poll_interval_ms / 1000.0)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
                executor.cancel_all_and_flatten()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass
    print(json.dumps({"kind": "summary", **bot.summary()}, ensure_ascii=True), flush=True)


def run_paper(jsonl_path: str) -> None:
    from superdom_runtime import SuperDomPaperRuntime

    runtime = SuperDomPaperRuntime()
    runtime.replay_jsonl(jsonl_path)
    print(json.dumps(runtime.summary(), ensure_ascii=True), flush=True)


def run_diagnose(config_path: Optional[str]) -> None:
    config = BotConfig.load(config_path) if config_path else BotConfig.load("superdom_python_config.example.json")
    export_state = read_profit_export_state(asset=config.asset)
    dll_status = inspect_profit_dll()
    rows: list[DataProbeResult] = [
        probe_excel_rtd(config.asset, indicator_ids=config.indicator_ids),
        probe_dde(config.asset),
    ]
    runtime_source = next((row.source for row in rows if row.ok), None)
    runtime_feed_ready = runtime_source is not None
    calibration_ready = False
    calibration_details: dict[str, object] = {"exists": False}
    if Path(config.calibration_file).exists():
        calibration = SuperDomCalibration.load(config.calibration_file)
        calibration_details = asdict(calibration)
        if config.execution_backend == "dll":
            calibration_ready = True
        elif config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
            calibration_ready = bool(
                calibration.qty_field
                and calibration.price_field
                and calibration.buy_market
                and calibration.sell_market
                and calibration.zero_position
            )
        else:
            calibration_ready = bool(
                calibration.qty_field and calibration.buy_limit_anchor and calibration.sell_limit_anchor and calibration.zero_position
            )
    ui = ProfitUiClient()
    ui.connect()
    try:
        ui.ensure_superdom()
    except Exception:
        pass
    estimated_anchors = None
    try:
        estimated_anchors = ui.estimate_dom_anchors()
    except Exception:
        estimated_anchors = None
    result = {
        "profit_ui": ui.describe(),
        "native_export_state": export_state,
        "dll_status": asdict(dll_status),
        "runtime_feed_ready": runtime_feed_ready,
        "runtime_source": runtime_source,
        "data_probes": [asdict(row) for row in rows],
        "calibration_exists": Path(config.calibration_file).exists(),
        "calibration_ready": calibration_ready,
        "calibration_details": calibration_details,
        "estimated_dom_anchors": {
            key: asdict(value) if hasattr(value, "x") else value for key, value in (estimated_anchors or {}).items()
        },
        "config_path": config_path or "superdom_python_config.example.json",
    }
    print(json.dumps(result, indent=2, ensure_ascii=True), flush=True)


def run_calibrate(config_path: str, output_path: Optional[str]) -> None:
    config = BotConfig.load(config_path)
    ui = ProfitUiClient()
    ui.connect()
    ui.ensure_superdom()
    if config.engine_profile in {"dom_bot", "bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
        calibration = ui.auto_calibrate_controls_only(config.asset)
    else:
        calibration = ui.auto_calibrate(config.asset)
    target = output_path or config.calibration_file
    calibration.save(target)
    print(json.dumps({"saved": str(Path(target).resolve())}, ensure_ascii=True), flush=True)


def run_prepare() -> None:
    profile = discover_latest_profile()
    if profile is None:
        raise RuntimeError("Nao encontrei o perfil do Profit em AppData.")
    ui_result = prepare_profit_settings(profile)
    native_result = prepare_native_profit_feed(profile)
    print(json.dumps({"ui": ui_result, "native": native_result}, indent=2, ensure_ascii=True), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Bot Python para operar SuperDOM no Profit.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    diagnose = subparsers.add_parser("diagnose", help="Diagnostica UI, RTD e DDE do Profit.")
    diagnose.add_argument("--config", help="Arquivo JSON de configuracao do bot.")

    prepare = subparsers.add_parser("prepare", help="Prepara configuracoes do Profit para automacao.")
    prepare.add_argument("--yes", action="store_true", help="Mantido para compatibilidade; a acao ja e aplicada.")

    calibrate = subparsers.add_parser("calibrate", help="Captura os pontos do SuperDOM para operacao.")
    calibrate.add_argument("--config", default="superdom_python_config.example.json")
    calibrate.add_argument("--output", help="Arquivo JSON de saida da calibracao.")

    live = subparsers.add_parser("live", help="Roda o bot live no SuperDOM.")
    live.add_argument("--config", default="superdom_python_config.example.json")

    paper = subparsers.add_parser("paper", help="Roda replay em modo paper com JSONL.")
    paper.add_argument("--jsonl", default="superdom_sample_feed.jsonl")

    args = parser.parse_args()

    if args.command == "diagnose":
        run_diagnose(args.config)
        return
    if args.command == "prepare":
        run_prepare()
        return
    if args.command == "calibrate":
        run_calibrate(args.config, args.output)
        return
    if args.command == "live":
        run_live(args.config)
        return
    if args.command == "paper":
        run_paper(args.jsonl)
        return


if __name__ == "__main__":
    main()

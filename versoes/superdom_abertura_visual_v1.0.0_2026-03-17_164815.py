from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime, time as clock_time
from pathlib import Path
from typing import Optional

from profit_superdom_ui import DomLadderLevel, ProfitUiClient, SuperDomCalibration
from superdom_engine_core import Side
from superdom_python_bot import SuperDomExecutor


@dataclass(slots=True)
class OpeningVisualConfig:
    asset: str
    contracts: int
    dry_run: bool
    calibration_file: str
    poll_interval_ms: int
    analysis_start: str
    order_ready_at: str
    latest_send_time: str
    dominance_ratio: float
    entry_offset_points: float
    min_wall_qty: float
    max_rows: int
    max_row_distance: int
    target_points: int
    stop_points: int

    @classmethod
    def load(cls, path: str) -> "OpeningVisualConfig":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            asset=str(payload["asset"]).upper(),
            contracts=int(payload.get("contracts", 1)),
            dry_run=bool(payload.get("dry_run", True)),
            calibration_file=str(payload.get("calibration_file", "S:\\jocksoft\\profit\\python\\superdom_ui_calibration.json")),
            poll_interval_ms=int(payload.get("poll_interval_ms", 250)),
            analysis_start=str(payload.get("analysis_start", "08:58:00")),
            order_ready_at=str(payload.get("order_ready_at", "08:59:00")),
            latest_send_time=str(payload.get("latest_send_time", "09:00:00")),
            dominance_ratio=float(payload.get("dominance_ratio", 1.60)),
            entry_offset_points=float(payload.get("entry_offset_points", 50.0)),
            min_wall_qty=float(payload.get("min_wall_qty", 1.0)),
            max_rows=int(payload.get("max_rows", 48)),
            max_row_distance=int(payload.get("max_row_distance", 18)),
            target_points=int(payload.get("target_points", 60)),
            stop_points=int(payload.get("stop_points", 60)),
        )


@dataclass(slots=True)
class WallCandidate:
    side: Side
    wall_price: float
    wall_qty: float
    opposite_qty: float
    dominance_ratio: float
    reference_price: float
    entry_price: float
    observed_at: datetime
    levels_scanned: int

    def summary(self) -> dict[str, object]:
        payload = asdict(self)
        payload["side"] = self.side.value
        payload["observed_at"] = self.observed_at.isoformat()
        if self.dominance_ratio == float("inf"):
            payload["dominance_ratio"] = 999999999.0
        return payload


def parse_clock(value: str) -> clock_time:
    return datetime.strptime(value.strip(), "%H:%M:%S").time()


def emit(kind: str, **payload: object) -> None:
    print(json.dumps({"kind": kind, **payload}, ensure_ascii=True), flush=True)


class OpeningVisualBookBot:
    def __init__(self, config: OpeningVisualConfig) -> None:
        self.config = config
        self.analysis_start = parse_clock(config.analysis_start)
        self.order_ready_at = parse_clock(config.order_ready_at)
        self.latest_send_time = parse_clock(config.latest_send_time)
        self.ui = ProfitUiClient()
        self.calibration: Optional[SuperDomCalibration] = None
        self.executor: Optional[SuperDomExecutor] = None
        self.best_candidate: Optional[WallCandidate] = None
        self.order_sent = False

    def run(self) -> int:
        self.ui.connect()
        self.ui.ensure_superdom()
        self.calibration = self._load_calibration()
        self.executor = SuperDomExecutor(self.ui, self.calibration, dry_run=self.config.dry_run)
        self._prepare_executor()
        emit(
            "opening_bot_ready",
            asset=self.config.asset,
            dry_run=self.config.dry_run,
            analysis_start=self.config.analysis_start,
            order_ready_at=self.config.order_ready_at,
            latest_send_time=self.config.latest_send_time,
            dominance_ratio=self.config.dominance_ratio,
            entry_offset_points=self.config.entry_offset_points,
        )

        while True:
            now = datetime.now()
            now_time = now.time()

            if now_time < self.analysis_start:
                emit("waiting_window", now=now.isoformat(), until=self.config.analysis_start)
                time.sleep(max(self.config.poll_interval_ms / 1000.0, 0.5))
                continue

            candidate = self._observe_candidate(now)
            if candidate is not None:
                emit("ladder_candidate", **candidate.summary())
                if self._should_replace_best(candidate):
                    self.best_candidate = candidate
                    emit("ladder_candidate_best", **candidate.summary())

            if now_time >= self.order_ready_at and not self.order_sent and self.best_candidate is not None:
                self._place_best_candidate(now)
                return 0

            if now_time >= self.latest_send_time:
                emit(
                    "opening_no_order_sent",
                    now=now.isoformat(),
                    reason="nenhuma_parede_dominante_valida_ate_o_limite",
                    best_candidate=self.best_candidate.summary() if self.best_candidate is not None else None,
                )
                return 1

            time.sleep(max(self.config.poll_interval_ms, 80) / 1000.0)

    def _load_calibration(self) -> SuperDomCalibration:
        calibration_path = Path(self.config.calibration_file)
        if calibration_path.exists():
            calibration = SuperDomCalibration.load(str(calibration_path))
        else:
            calibration = self.ui.auto_calibrate(self.config.asset)

        changed = False
        if calibration.buy_limit_anchor is None or calibration.sell_limit_anchor is None:
            estimated = self.ui.estimate_dom_anchors()
            if calibration.buy_limit_anchor is None:
                calibration.buy_limit_anchor = estimated["buy_limit_anchor"]
                changed = True
            if calibration.sell_limit_anchor is None:
                calibration.sell_limit_anchor = estimated["sell_limit_anchor"]
                changed = True
            calibration.dom_row_height = int(estimated["detected_row_height"])
            changed = True

        if calibration.price_field is None or calibration.buy_limit_button is None or calibration.sell_limit_button is None:
            inferred = self.ui.auto_calibrate_controls_only(self.config.asset)
            for attr in (
                "qty_field",
                "price_field",
                "strategy_field",
                "gain_value_field",
                "loss_value_field",
                "buy_limit_button",
                "sell_limit_button",
                "buy_market",
                "sell_market",
                "zero_position",
                "cancel_all_and_zero",
            ):
                if getattr(calibration, attr) is None and getattr(inferred, attr) is not None:
                    setattr(calibration, attr, getattr(inferred, attr))
                    changed = True

        if changed:
            calibration_path.parent.mkdir(parents=True, exist_ok=True)
            calibration.save(str(calibration_path))
            emit("calibration_updated", calibration_file=str(calibration_path))
        return calibration

    def _prepare_executor(self) -> None:
        if self.executor is None:
            raise RuntimeError("Executor nao inicializado.")
        if self.config.contracts > 0:
            self.executor.set_contracts(self.config.contracts)
        if self.config.target_points > 0 or self.config.stop_points > 0:
            self.executor.configure_bracket(self.config.target_points, self.config.stop_points)

    def _observe_candidate(self, now: datetime) -> Optional[WallCandidate]:
        if self.calibration is None:
            raise RuntimeError("Calibracao nao inicializada.")
        levels = self.ui.read_dom_ladder(self.calibration, max_rows=self.config.max_rows)
        if len(levels) < 6:
            emit("ladder_skip", now=now.isoformat(), reason="poucas_linhas", levels=len(levels))
            return None

        center_index = len(levels) // 2
        reference_price = float(levels[center_index].price)
        buy_candidate = self._strongest_buy_wall(levels, center_index, reference_price, now)
        sell_candidate = self._strongest_sell_wall(levels, center_index, reference_price, now)

        buy_qty = buy_candidate.wall_qty if buy_candidate is not None else 0.0
        sell_qty = sell_candidate.wall_qty if sell_candidate is not None else 0.0

        chosen: Optional[WallCandidate] = None
        if buy_candidate is not None:
            buy_ratio = float("inf") if sell_qty <= 0 else buy_qty / sell_qty
            if buy_ratio >= self.config.dominance_ratio:
                buy_candidate.dominance_ratio = buy_ratio
                buy_candidate.opposite_qty = sell_qty
                chosen = buy_candidate

        if sell_candidate is not None:
            sell_ratio = float("inf") if buy_qty <= 0 else sell_qty / buy_qty
            if sell_ratio >= self.config.dominance_ratio:
                sell_candidate.dominance_ratio = sell_ratio
                sell_candidate.opposite_qty = buy_qty
                if chosen is None or self._candidate_sort_key(sell_candidate) > self._candidate_sort_key(chosen):
                    chosen = sell_candidate

        if chosen is None:
            emit(
                "ladder_neutral",
                now=now.isoformat(),
                reference_price=reference_price,
                best_buy_qty=buy_qty,
                best_sell_qty=sell_qty,
                dominance_ratio=self.config.dominance_ratio,
            )
        return chosen

    def _strongest_buy_wall(
        self,
        levels: list[DomLadderLevel],
        center_index: int,
        reference_price: float,
        now: datetime,
    ) -> Optional[WallCandidate]:
        best: Optional[WallCandidate] = None
        stop_index = min(len(levels), center_index + 1 + self.config.max_row_distance)
        for idx in range(center_index + 1, stop_index):
            level = levels[idx]
            qty = float(level.buy_qty or 0.0)
            if qty < self.config.min_wall_qty:
                continue
            entry_price = self._round_price(level.price + self.config.entry_offset_points)
            if entry_price > reference_price:
                continue
            candidate = WallCandidate(
                side=Side.BUY,
                wall_price=float(level.price),
                wall_qty=qty,
                opposite_qty=0.0,
                dominance_ratio=0.0,
                reference_price=reference_price,
                entry_price=entry_price,
                observed_at=now,
                levels_scanned=len(levels),
            )
            if best is None or self._candidate_sort_key(candidate) > self._candidate_sort_key(best):
                best = candidate
        return best

    def _strongest_sell_wall(
        self,
        levels: list[DomLadderLevel],
        center_index: int,
        reference_price: float,
        now: datetime,
    ) -> Optional[WallCandidate]:
        best: Optional[WallCandidate] = None
        start_index = max(0, center_index - self.config.max_row_distance)
        for idx in range(start_index, center_index):
            level = levels[idx]
            qty = float(level.sell_qty or 0.0)
            if qty < self.config.min_wall_qty:
                continue
            entry_price = self._round_price(level.price - self.config.entry_offset_points)
            if entry_price < reference_price:
                continue
            candidate = WallCandidate(
                side=Side.SELL,
                wall_price=float(level.price),
                wall_qty=qty,
                opposite_qty=0.0,
                dominance_ratio=0.0,
                reference_price=reference_price,
                entry_price=entry_price,
                observed_at=now,
                levels_scanned=len(levels),
            )
            if best is None or self._candidate_sort_key(candidate) > self._candidate_sort_key(best):
                best = candidate
        return best

    def _place_best_candidate(self, now: datetime) -> None:
        if self.best_candidate is None or self.executor is None:
            raise RuntimeError("Nao existe candidato valido para enviar.")
        candidate = self.best_candidate
        emit("opening_order_send", now=now.isoformat(), **candidate.summary())
        placement = self.executor.place_limit(
            candidate.side,
            candidate.entry_price,
            candidate.reference_price,
            role="entry",
        )
        self.order_sent = True
        emit(
            "opening_order_sent",
            now=now.isoformat(),
            side=candidate.side.value,
            entry_price=candidate.entry_price,
            wall_price=candidate.wall_price,
            wall_qty=candidate.wall_qty,
            dominance_ratio=candidate.dominance_ratio,
            changed=placement.get("changed", False),
            receipt=placement.get("receipt", {}),
        )

    def _should_replace_best(self, candidate: WallCandidate) -> bool:
        if self.best_candidate is None:
            return True
        return self._candidate_sort_key(candidate) > self._candidate_sort_key(self.best_candidate)

    def _candidate_sort_key(self, candidate: WallCandidate) -> tuple[float, float, float]:
        observed_ts = candidate.observed_at.timestamp()
        dominance = candidate.dominance_ratio if candidate.dominance_ratio != float("inf") else 999999999.0
        return (candidate.wall_qty, dominance, observed_ts)

    def _round_price(self, price: float) -> float:
        tick_size = self.calibration.tick_size if self.calibration is not None else 1.0
        if tick_size <= 0:
            return round(price, 6)
        return round(round(price / tick_size) * tick_size, 6)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Apregoa a ordem da abertura usando o maior lote do livro visual do SuperDOM.")
    parser.add_argument(
        "--config",
        default="S:\\jocksoft\\profit\\python\\superdom_abertura_visual_config.json",
        help="Caminho do JSON de configuracao.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    config = OpeningVisualConfig.load(args.config)
    bot = OpeningVisualBookBot(config)
    return bot.run()


if __name__ == "__main__":
    raise SystemExit(main())

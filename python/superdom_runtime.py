from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from superdom_engine_core import Side, Signal, SuperDomScalpEngine, TinyBookEvent, TradeEvent


@dataclass(slots=True)
class PaperTraderConfig:
    target_points: float = 20.0
    stop_points: float = 15.0
    breakeven_trigger: float = 12.0
    breakeven_offset: float = 2.0
    trailing_trigger: float = 18.0
    trailing_distance: float = 8.0
    time_stop_ms: int = 3000
    min_progress_points: float = 6.0
    max_daily_loss: float = -150.0
    max_consecutive_losses: int = 3
    min_signal_score: int = 5


@dataclass(slots=True)
class PaperPosition:
    side: Side
    entry_price: float
    opened_at: datetime
    best_price: float
    stop_price: float
    target_price: float
    signal_score: int
    reasons: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ClosedTrade:
    side: str
    entry_price: float
    exit_price: float
    pnl_points: float
    opened_at: str
    closed_at: str
    exit_reason: str
    signal_score: int
    reasons: list[str]


class SuperDomPaperRuntime:
    def __init__(
        self,
        engine: Optional[SuperDomScalpEngine] = None,
        trader_config: Optional[PaperTraderConfig] = None,
    ) -> None:
        self.engine = engine or SuperDomScalpEngine()
        self.trader_config = trader_config or PaperTraderConfig()
        self.position: Optional[PaperPosition] = None
        self.closed_trades: list[ClosedTrade] = []
        self.daily_pnl: float = 0.0
        self.consecutive_losses: int = 0
        self._blocked: bool = False
        self._last_book: Optional[TinyBookEvent] = None

    def on_book(self, event: TinyBookEvent) -> None:
        self._last_book = event
        signal = self.engine.on_tiny_book(event)
        if signal:
            self._handle_signal(signal, event.ts, event.ask_price, event.bid_price)

    def on_trade(self, event: TradeEvent) -> None:
        signal = self.engine.on_trade(event)
        self._manage_position(event.ts, event.price)
        if signal:
            self._handle_signal(signal, event.ts, event.price, event.price)

    def _handle_signal(self, signal: Signal, now: datetime, buy_price: float, sell_price: float) -> None:
        if self._blocked or self.position is not None:
            return

        if signal.score < self.trader_config.min_signal_score:
            return

        if signal.side == Side.BUY:
            entry_price = self._last_book.ask_price if self._last_book else buy_price
            self.position = PaperPosition(
                side=Side.BUY,
                entry_price=entry_price,
                opened_at=now,
                best_price=entry_price,
                stop_price=entry_price - self.trader_config.stop_points,
                target_price=entry_price + self.trader_config.target_points,
                signal_score=signal.score,
                reasons=signal.reasons,
            )
            return

        if signal.side == Side.SELL:
            entry_price = self._last_book.bid_price if self._last_book else sell_price
            self.position = PaperPosition(
                side=Side.SELL,
                entry_price=entry_price,
                opened_at=now,
                best_price=entry_price,
                stop_price=entry_price + self.trader_config.stop_points,
                target_price=entry_price - self.trader_config.target_points,
                signal_score=signal.score,
                reasons=signal.reasons,
            )

    def _manage_position(self, now: datetime, last_price: float) -> None:
        if not self.position:
            return

        if self.position.side == Side.BUY:
            if last_price > self.position.best_price:
                self.position.best_price = last_price

            gain = self.position.best_price - self.position.entry_price
            if gain >= self.trader_config.breakeven_trigger:
                new_stop = self.position.entry_price + self.trader_config.breakeven_offset
                if new_stop > self.position.stop_price:
                    self.position.stop_price = new_stop

            if gain >= self.trader_config.trailing_trigger:
                trailing_stop = self.position.best_price - self.trader_config.trailing_distance
                if trailing_stop > self.position.stop_price:
                    self.position.stop_price = trailing_stop

            if last_price >= self.position.target_price:
                self._close_position(now, self.position.target_price, "target")
                return

            if last_price <= self.position.stop_price:
                self._close_position(now, self.position.stop_price, "stop")
                return

            if self._time_stop_hit(now, gain):
                self._close_position(now, last_price, "time_stop")
                return

        if self.position and self.position.side == Side.SELL:
            if last_price < self.position.best_price:
                self.position.best_price = last_price

            gain = self.position.entry_price - self.position.best_price
            if gain >= self.trader_config.breakeven_trigger:
                new_stop = self.position.entry_price - self.trader_config.breakeven_offset
                if new_stop < self.position.stop_price:
                    self.position.stop_price = new_stop

            if gain >= self.trader_config.trailing_trigger:
                trailing_stop = self.position.best_price + self.trader_config.trailing_distance
                if trailing_stop < self.position.stop_price:
                    self.position.stop_price = trailing_stop

            if last_price <= self.position.target_price:
                self._close_position(now, self.position.target_price, "target")
                return

            if last_price >= self.position.stop_price:
                self._close_position(now, self.position.stop_price, "stop")
                return

            if self._time_stop_hit(now, gain):
                self._close_position(now, last_price, "time_stop")

    def _time_stop_hit(self, now: datetime, gain: float) -> bool:
        if not self.position:
            return False

        elapsed = now - self.position.opened_at
        return (
            elapsed >= timedelta(milliseconds=self.trader_config.time_stop_ms)
            and gain < self.trader_config.min_progress_points
        )

    def _close_position(self, now: datetime, exit_price: float, reason: str) -> None:
        if not self.position:
            return

        pnl_points = exit_price - self.position.entry_price
        if self.position.side == Side.SELL:
            pnl_points = self.position.entry_price - exit_price

        trade = ClosedTrade(
            side=self.position.side.value,
            entry_price=self.position.entry_price,
            exit_price=exit_price,
            pnl_points=pnl_points,
            opened_at=self.position.opened_at.isoformat(),
            closed_at=now.isoformat(),
            exit_reason=reason,
            signal_score=self.position.signal_score,
            reasons=self.position.reasons,
        )
        self.closed_trades.append(trade)
        self.daily_pnl += pnl_points

        if pnl_points < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        if (
            self.daily_pnl <= self.trader_config.max_daily_loss
            or self.consecutive_losses >= self.trader_config.max_consecutive_losses
        ):
            self._blocked = True

        self.position = None

    def replay_jsonl(self, path: str) -> None:
        feed_path = Path(path)
        with feed_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                if row["type"] == "book":
                    self.on_book(
                        TinyBookEvent(
                            ts=datetime.fromisoformat(row["ts"]),
                            bid_price=row["bid_price"],
                            bid_size=row["bid_size"],
                            ask_price=row["ask_price"],
                            ask_size=row["ask_size"],
                        )
                    )
                    continue

                if row["type"] == "trade":
                    self.on_trade(
                        TradeEvent(
                            ts=datetime.fromisoformat(row["ts"]),
                            price=row["price"],
                            qty=row["qty"],
                            side=Side(row["side"]),
                        )
                    )

    def summary(self) -> dict:
        winners = [trade for trade in self.closed_trades if trade.pnl_points > 0]
        losers = [trade for trade in self.closed_trades if trade.pnl_points < 0]
        return {
            "closed_trades": len(self.closed_trades),
            "daily_pnl_points": round(self.daily_pnl, 2),
            "winners": len(winners),
            "losers": len(losers),
            "blocked": self._blocked,
            "avg_winner": round(sum(t.pnl_points for t in winners) / len(winners), 2) if winners else 0.0,
            "avg_loser": round(sum(t.pnl_points for t in losers) / len(losers), 2) if losers else 0.0,
        }

    def save_closed_trades(self, path: str) -> None:
        output_path = Path(path)
        with output_path.open("w", encoding="utf-8") as handle:
            for trade in self.closed_trades:
                handle.write(json.dumps(asdict(trade), ensure_ascii=True) + "\n")


def build_sample_runtime() -> SuperDomPaperRuntime:
    runtime = SuperDomPaperRuntime()
    base = datetime(2026, 3, 13, 10, 0, 0)

    books = [
        TinyBookEvent(ts=base, bid_price=128900.0, bid_size=520.0, ask_price=128905.0, ask_size=310.0),
        TinyBookEvent(
            ts=base + timedelta(milliseconds=600),
            bid_price=128905.0,
            bid_size=540.0,
            ask_price=128910.0,
            ask_size=290.0,
        ),
    ]
    trades = [
        TradeEvent(ts=base, price=128900.0, qty=80.0, side=Side.SELL),
        TradeEvent(ts=base + timedelta(milliseconds=200), price=128900.0, qty=90.0, side=Side.SELL),
        TradeEvent(ts=base + timedelta(milliseconds=400), price=128905.0, qty=120.0, side=Side.BUY),
        TradeEvent(ts=base + timedelta(milliseconds=650), price=128905.0, qty=130.0, side=Side.BUY),
        TradeEvent(ts=base + timedelta(milliseconds=900), price=128910.0, qty=140.0, side=Side.BUY),
        TradeEvent(ts=base + timedelta(milliseconds=1300), price=128920.0, qty=120.0, side=Side.BUY),
        TradeEvent(ts=base + timedelta(milliseconds=1700), price=128930.0, qty=100.0, side=Side.BUY),
    ]

    for book in books:
        runtime.on_book(book)
    for trade in trades:
        runtime.on_trade(trade)

    return runtime


def main() -> None:
    parser = argparse.ArgumentParser(description="Runtime de paper trading para o scalp SuperDOM.")
    parser.add_argument("--jsonl", help="Feed JSONL com eventos book/trade em ordem temporal.")
    parser.add_argument("--save-trades", help="Arquivo JSONL para salvar trades fechados.")
    args = parser.parse_args()

    runtime = SuperDomPaperRuntime()
    if args.jsonl:
        runtime.replay_jsonl(args.jsonl)
    else:
        runtime = build_sample_runtime()

    print(json.dumps(runtime.summary(), ensure_ascii=True))

    if args.save_trades:
        runtime.save_closed_trades(args.save_trades)


if __name__ == "__main__":
    main()

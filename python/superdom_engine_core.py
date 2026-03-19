from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Deque, List, Optional


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class TradeEvent:
    ts: datetime
    price: float
    qty: float
    side: Side


@dataclass(slots=True)
class TinyBookEvent:
    ts: datetime
    bid_price: float
    bid_size: float
    ask_price: float
    ask_size: float


@dataclass(slots=True)
class EngineConfig:
    profile: str = "balanced"
    tick_size: float = 5.0
    cooldown_ms: int = 1200
    book_window_ms: int = 1200
    volume_profile_window_ms: int = 90000
    delta_window_ms: int = 1000
    absorption_window_ms: int = 1500
    tape_window_ms: int = 1500
    price_window_ms: int = 3000
    min_delta: float = 180.0
    min_absorption_delta: float = 220.0
    min_tape_qty: float = 250.0
    min_top_imbalance: float = 0.12
    min_avg_top_imbalance: float = 0.07
    hvn_ratio: float = 0.45
    min_void_ticks: int = 2
    max_poc_distance_ticks: int = 2
    max_adverse_points: float = 15.0
    max_extension_from_vwap: float = 35.0
    strategy_toggles: dict[str, bool] = field(
        default_factory=lambda: {
            "dom_imbalance": True,
            "liquidity_pull": True,
            "absorption_reversal": True,
            "momentum_breakout": True,
            "vwap_reversion": True,
        }
    )


@dataclass(slots=True)
class Signal:
    side: Side
    score: int
    price: float
    strategy_name: str = ""
    reasons: List[str] = field(default_factory=list)
    dom_point_x: Optional[int] = None
    dom_point_y: Optional[int] = None


@dataclass(slots=True)
class EvaluationSnapshot:
    ts: datetime
    profile: str
    last_price: float
    session_vwap: float
    top_imbalance: float
    avg_top_imbalance: float
    delta_1s: float
    tape_qty: float
    price_min: float
    price_max: float
    price_span: float
    recent_poc: float
    recent_poc_volume: float
    distance_to_poc: float
    upper_void_ticks: int
    lower_void_ticks: int
    macro_buy: bool
    macro_sell: bool
    not_stretched_buy: bool
    not_stretched_sell: bool
    vap_support_buy: bool
    vap_support_sell: bool
    vap_void_buy: bool
    vap_void_sell: bool
    absorption_buy: bool
    absorption_sell: bool
    continuation_buy: bool
    continuation_sell: bool
    flow_scalp_buy: bool
    flow_scalp_sell: bool
    dom_imbalance_buy: bool
    dom_imbalance_sell: bool
    liquidity_pull_buy: bool
    liquidity_pull_sell: bool
    absorption_reversal_buy: bool
    absorption_reversal_sell: bool
    momentum_breakout_buy: bool
    momentum_breakout_sell: bool
    vwap_reversion_buy: bool
    vwap_reversion_sell: bool
    buy_score: int
    sell_score: int
    buy_reasons: List[str] = field(default_factory=list)
    sell_reasons: List[str] = field(default_factory=list)
    signal_side: Side = Side.UNKNOWN
    signal_strategy: str = ""
    cooldown_active: bool = False


class SuperDomScalpEngine:
    def __init__(self, config: Optional[EngineConfig] = None) -> None:
        self.config = config or EngineConfig()
        self._trades: Deque[TradeEvent] = deque()
        self._books: Deque[TinyBookEvent] = deque()
        self._book: Optional[TinyBookEvent] = None
        self._last_signal_at: Optional[datetime] = None
        self._session_vwap_num: float = 0.0
        self._session_vwap_den: float = 0.0
        self._ema_fast: Optional[float] = None
        self._ema_slow: Optional[float] = None
        self._last_eval: Optional[EvaluationSnapshot] = None

    def on_trade(self, event: TradeEvent) -> Optional[Signal]:
        self._trades.append(event)
        self._session_vwap_num += event.price * event.qty
        self._session_vwap_den += event.qty
        self._update_ema(event.price)
        self._prune(event.ts)
        return self._evaluate(event.ts)

    def on_tiny_book(self, event: TinyBookEvent) -> Optional[Signal]:
        self._book = event
        self._books.append(event)
        self._prune(event.ts)
        return self._evaluate(event.ts)

    def last_diagnostics(self) -> Optional[EvaluationSnapshot]:
        return self._last_eval

    def _update_ema(self, price: float) -> None:
        if self._ema_fast is None:
            self._ema_fast = price
            self._ema_slow = price
            return

        alpha_fast = 2.0 / (12.0 + 1.0)
        alpha_slow = 2.0 / (36.0 + 1.0)
        self._ema_fast = (price * alpha_fast) + (self._ema_fast * (1.0 - alpha_fast))
        self._ema_slow = (price * alpha_slow) + (self._ema_slow * (1.0 - alpha_slow))

    def _prune(self, now: datetime) -> None:
        max_window = max(
            self.config.book_window_ms,
            self.config.volume_profile_window_ms,
            self.config.delta_window_ms,
            self.config.absorption_window_ms,
            self.config.tape_window_ms,
            self.config.price_window_ms,
        )
        threshold = now - timedelta(milliseconds=max_window)
        while self._trades and self._trades[0].ts < threshold:
            self._trades.popleft()
        while self._books and self._books[0].ts < threshold:
            self._books.popleft()

    def _evaluate(self, now: datetime) -> Optional[Signal]:
        if not self._book or not self._trades or self._ema_fast is None or self._ema_slow is None:
            return None

        cooldown_active = False
        if self._last_signal_at is not None:
            elapsed_ms = (now - self._last_signal_at).total_seconds() * 1000.0
            cooldown_active = elapsed_ms < self.config.cooldown_ms

        last_price = self._trades[-1].price
        session_vwap = self._session_vwap_num / self._session_vwap_den if self._session_vwap_den else last_price
        top_imbalance = self._top_imbalance()
        avg_top_imbalance = self._avg_top_imbalance(now, self.config.book_window_ms)
        delta_1s = self._signed_volume(now, self.config.delta_window_ms)
        tape_qty = self._gross_volume(now, self.config.tape_window_ms)
        price_min, price_max = self._price_range(now, self.config.absorption_window_ms)
        price_span = price_max - price_min
        recent_poc, recent_poc_volume, distance_to_poc, upper_void_ticks, lower_void_ticks = self._volume_profile_metrics(
            now,
            last_price,
        )

        macro_buy = (last_price >= session_vwap) and (self._ema_fast > self._ema_slow)
        macro_sell = (last_price <= session_vwap) and (self._ema_fast < self._ema_slow)
        not_stretched_buy = (last_price - session_vwap) <= self.config.max_extension_from_vwap
        not_stretched_sell = (session_vwap - last_price) <= self.config.max_extension_from_vwap
        vap_support_buy = last_price >= recent_poc and distance_to_poc <= (
            self.config.tick_size * self.config.max_poc_distance_ticks
        )
        vap_support_sell = last_price <= recent_poc and distance_to_poc <= (
            self.config.tick_size * self.config.max_poc_distance_ticks
        )
        vap_void_buy = upper_void_ticks >= self.config.min_void_ticks
        vap_void_sell = lower_void_ticks >= self.config.min_void_ticks

        absorption_buy = (
            delta_1s <= -self.config.min_absorption_delta
            and price_span <= self.config.max_adverse_points
            and last_price >= (price_min + (price_span * 0.60))
            and top_imbalance > 0
        )
        absorption_sell = (
            delta_1s >= self.config.min_absorption_delta
            and price_span <= self.config.max_adverse_points
            and last_price <= (price_min + (price_span * 0.40))
            and top_imbalance < 0
        )

        continuation_buy = (
            delta_1s >= self.config.min_delta
            and tape_qty >= self.config.min_tape_qty
            and top_imbalance >= self.config.min_top_imbalance
            and last_price >= price_max
        )
        continuation_sell = (
            delta_1s <= -self.config.min_delta
            and tape_qty >= self.config.min_tape_qty
            and top_imbalance <= -self.config.min_top_imbalance
            and last_price <= price_min
        )

        flow_buy_context = (
            macro_buy
            and not_stretched_buy
            and tape_qty >= (self.config.min_tape_qty * 0.55)
            and price_span <= (self.config.max_adverse_points * 1.15)
            and avg_top_imbalance >= (self.config.min_avg_top_imbalance * 0.50)
        )
        flow_sell_context = (
            macro_sell
            and not_stretched_sell
            and tape_qty >= (self.config.min_tape_qty * 0.55)
            and price_span <= (self.config.max_adverse_points * 1.15)
            and avg_top_imbalance <= -(self.config.min_avg_top_imbalance * 0.50)
        )

        flow_scalp_buy = flow_buy_context and (
            (vap_void_buy and continuation_buy)
            or (vap_support_buy and absorption_buy)
            or (
                vap_support_buy
                and delta_1s >= (self.config.min_delta * 0.60)
                and top_imbalance >= (self.config.min_top_imbalance * 0.55)
                and last_price >= (price_min + (price_span * 0.55))
            )
        )
        flow_scalp_sell = flow_sell_context and (
            (vap_void_sell and continuation_sell)
            or (vap_support_sell and absorption_sell)
            or (
                vap_support_sell
                and delta_1s <= -(self.config.min_delta * 0.60)
                and top_imbalance <= -(self.config.min_top_imbalance * 0.55)
                and last_price <= (price_min + (price_span * 0.45))
            )
        )

        dom_imbalance_buy = (
            (macro_buy or abs(last_price - session_vwap) <= (self.config.tick_size * 6.0))
            and not_stretched_buy
            and top_imbalance >= (self.config.min_top_imbalance * 0.80)
            and avg_top_imbalance >= (self.config.min_avg_top_imbalance * 0.40)
            and tape_qty >= (self.config.min_tape_qty * 0.40)
            and (distance_to_poc <= (self.config.tick_size * 5.0) or vap_void_buy)
        )
        dom_imbalance_sell = (
            (macro_sell or abs(last_price - session_vwap) <= (self.config.tick_size * 6.0))
            and not_stretched_sell
            and top_imbalance <= -(self.config.min_top_imbalance * 0.80)
            and avg_top_imbalance <= -(self.config.min_avg_top_imbalance * 0.40)
            and tape_qty >= (self.config.min_tape_qty * 0.40)
            and (distance_to_poc <= (self.config.tick_size * 5.0) or vap_void_sell)
        )

        liquidity_pull_buy = (
            not_stretched_buy
            and (vap_support_buy or distance_to_poc <= (self.config.tick_size * 5.0))
            and (
                vap_void_buy
                or upper_void_ticks >= self.config.min_void_ticks
                or top_imbalance >= (self.config.min_top_imbalance * 0.50)
            )
            and (top_imbalance > 0 or delta_1s >= (self.config.min_delta * 0.40))
            and last_price >= (price_min + (price_span * 0.45))
        )
        liquidity_pull_sell = (
            not_stretched_sell
            and (vap_support_sell or distance_to_poc <= (self.config.tick_size * 5.0))
            and (
                vap_void_sell
                or lower_void_ticks >= self.config.min_void_ticks
                or top_imbalance <= -(self.config.min_top_imbalance * 0.50)
            )
            and (top_imbalance < 0 or delta_1s <= -(self.config.min_delta * 0.40))
            and last_price <= (price_min + (price_span * 0.55))
        )

        absorption_reversal_buy = absorption_buy and (
            not_stretched_buy
            or vap_support_buy
            or abs(session_vwap - last_price) <= (self.config.tick_size * 6.0)
        )
        absorption_reversal_sell = absorption_sell and (
            not_stretched_sell
            or vap_support_sell
            or abs(session_vwap - last_price) <= (self.config.tick_size * 6.0)
        )
        momentum_breakout_buy = continuation_buy and (not_stretched_buy or vap_void_buy)
        momentum_breakout_sell = continuation_sell and (not_stretched_sell or vap_void_sell)

        vwap_reversion_buy = (
            (session_vwap - last_price) >= (self.config.tick_size * 2.0)
            and (session_vwap - last_price) <= (self.config.max_extension_from_vwap * 1.4)
            and (
                top_imbalance > 0
                or avg_top_imbalance >= (self.config.min_avg_top_imbalance * 0.40)
            )
            and (absorption_buy or delta_1s >= (self.config.min_delta * 0.35))
            and last_price >= (price_min + (price_span * 0.55))
        )
        vwap_reversion_sell = (
            (last_price - session_vwap) >= (self.config.tick_size * 2.0)
            and (last_price - session_vwap) <= (self.config.max_extension_from_vwap * 1.4)
            and (
                top_imbalance < 0
                or avg_top_imbalance <= -(self.config.min_avg_top_imbalance * 0.40)
            )
            and (absorption_sell or delta_1s <= -(self.config.min_delta * 0.35))
            and last_price <= (price_min + (price_span * 0.45))
        )

        buy_score = 0
        buy_reasons: List[str] = []
        if macro_buy:
            buy_score += 1
            buy_reasons.append("macro_alta")
        if not_stretched_buy:
            buy_score += 1
            buy_reasons.append("sem_esticar")
        if vap_support_buy:
            buy_score += 1
            buy_reasons.append("poc_suporte")
        if vap_void_buy:
            buy_score += 1
            buy_reasons.append("vazio_acima")
        if avg_top_imbalance >= self.config.min_avg_top_imbalance:
            buy_score += 1
            buy_reasons.append("book_persistente")
        if top_imbalance >= self.config.min_top_imbalance:
            buy_score += 1
            buy_reasons.append("pressao_book")
        if delta_1s >= self.config.min_delta:
            buy_score += 1
            buy_reasons.append("agressao_compra")
        if absorption_buy:
            buy_score += 2
            buy_reasons.append("absorcao_compradora")
        if continuation_buy:
            buy_score += 2
            buy_reasons.append("continuacao")
        if flow_scalp_buy:
            buy_score += 2
            buy_reasons.append("fluxo_scalper")
        if dom_imbalance_buy:
            buy_score += 2
            buy_reasons.append("dom_imbalance")
        if liquidity_pull_buy:
            buy_score += 2
            buy_reasons.append("liquidity_pull")
        if vwap_reversion_buy:
            buy_score += 2
            buy_reasons.append("vwap_reversion")

        sell_score = 0
        sell_reasons: List[str] = []
        if macro_sell:
            sell_score += 1
            sell_reasons.append("macro_baixa")
        if not_stretched_sell:
            sell_score += 1
            sell_reasons.append("sem_esticar")
        if vap_support_sell:
            sell_score += 1
            sell_reasons.append("poc_resistencia")
        if vap_void_sell:
            sell_score += 1
            sell_reasons.append("vazio_abaixo")
        if avg_top_imbalance <= -self.config.min_avg_top_imbalance:
            sell_score += 1
            sell_reasons.append("book_persistente")
        if top_imbalance <= -self.config.min_top_imbalance:
            sell_score += 1
            sell_reasons.append("pressao_book")
        if delta_1s <= -self.config.min_delta:
            sell_score += 1
            sell_reasons.append("agressao_venda")
        if absorption_sell:
            sell_score += 2
            sell_reasons.append("absorcao_vendedora")
        if continuation_sell:
            sell_score += 2
            sell_reasons.append("continuacao")
        if flow_scalp_sell:
            sell_score += 2
            sell_reasons.append("fluxo_scalper")
        if dom_imbalance_sell:
            sell_score += 2
            sell_reasons.append("dom_imbalance")
        if liquidity_pull_sell:
            sell_score += 2
            sell_reasons.append("liquidity_pull")
        if vwap_reversion_sell:
            sell_score += 2
            sell_reasons.append("vwap_reversion")

        signal: Optional[Signal] = None
        if not cooldown_active:
            toggles = self.config.strategy_toggles
            buy_active: list[str] = []
            sell_active: list[str] = []

            def collect(name: str, enabled: bool, buy_condition: bool, sell_condition: bool) -> None:
                if not enabled:
                    return
                if buy_condition:
                    buy_active.append(name)
                if sell_condition:
                    sell_active.append(name)

            collect("DOM imbalance", toggles.get("dom_imbalance", True), dom_imbalance_buy, dom_imbalance_sell)
            collect("Liquidity pull", toggles.get("liquidity_pull", True), liquidity_pull_buy, liquidity_pull_sell)
            collect("Absorption reversal", toggles.get("absorption_reversal", True), absorption_reversal_buy, absorption_reversal_sell)
            collect("Momentum breakout", toggles.get("momentum_breakout", True), momentum_breakout_buy, momentum_breakout_sell)
            collect("VWAP reversion", toggles.get("vwap_reversion", True), vwap_reversion_buy, vwap_reversion_sell)

            candidates: list[Signal] = []
            if buy_active:
                candidates.append(
                    Signal(
                        side=Side.BUY,
                        score=max(buy_score, len(buy_active) + 4),
                        price=last_price,
                        strategy_name=" + ".join(buy_active),
                        reasons=buy_reasons,
                    )
                )
            if sell_active:
                candidates.append(
                    Signal(
                        side=Side.SELL,
                        score=max(sell_score, len(sell_active) + 4),
                        price=last_price,
                        strategy_name=" + ".join(sell_active),
                        reasons=sell_reasons,
                    )
                )

            if len(candidates) == 1:
                signal = candidates[0]
            elif len(candidates) == 2:
                buy_candidate = next(item for item in candidates if item.side == Side.BUY)
                sell_candidate = next(item for item in candidates if item.side == Side.SELL)
                buy_rank = (len(buy_active), buy_candidate.score, delta_1s, top_imbalance)
                sell_rank = (len(sell_active), sell_candidate.score, -delta_1s, -top_imbalance)
                signal = buy_candidate if buy_rank >= sell_rank else sell_candidate

        self._last_eval = EvaluationSnapshot(
            ts=now,
            profile=self.config.profile,
            last_price=last_price,
            session_vwap=session_vwap,
            top_imbalance=top_imbalance,
            avg_top_imbalance=avg_top_imbalance,
            delta_1s=delta_1s,
            tape_qty=tape_qty,
            price_min=price_min,
            price_max=price_max,
            price_span=price_span,
            recent_poc=recent_poc,
            recent_poc_volume=recent_poc_volume,
            distance_to_poc=distance_to_poc,
            upper_void_ticks=upper_void_ticks,
            lower_void_ticks=lower_void_ticks,
            macro_buy=macro_buy,
            macro_sell=macro_sell,
            not_stretched_buy=not_stretched_buy,
            not_stretched_sell=not_stretched_sell,
            vap_support_buy=vap_support_buy,
            vap_support_sell=vap_support_sell,
            vap_void_buy=vap_void_buy,
            vap_void_sell=vap_void_sell,
            absorption_buy=absorption_buy,
            absorption_sell=absorption_sell,
            continuation_buy=continuation_buy,
            continuation_sell=continuation_sell,
            flow_scalp_buy=flow_scalp_buy,
            flow_scalp_sell=flow_scalp_sell,
            dom_imbalance_buy=dom_imbalance_buy,
            dom_imbalance_sell=dom_imbalance_sell,
            liquidity_pull_buy=liquidity_pull_buy,
            liquidity_pull_sell=liquidity_pull_sell,
            absorption_reversal_buy=absorption_reversal_buy,
            absorption_reversal_sell=absorption_reversal_sell,
            momentum_breakout_buy=momentum_breakout_buy,
            momentum_breakout_sell=momentum_breakout_sell,
            vwap_reversion_buy=vwap_reversion_buy,
            vwap_reversion_sell=vwap_reversion_sell,
            buy_score=buy_score,
            sell_score=sell_score,
            buy_reasons=buy_reasons,
            sell_reasons=sell_reasons,
            signal_side=signal.side if signal is not None else Side.UNKNOWN,
            signal_strategy=signal.strategy_name if signal is not None else "",
            cooldown_active=cooldown_active,
        )

        if signal is not None:
            self._last_signal_at = now
        return signal

    def _top_imbalance(self) -> float:
        if not self._book:
            return 0.0
        total = self._book.bid_size + self._book.ask_size
        if total <= 0:
            return 0.0
        return (self._book.bid_size - self._book.ask_size) / total

    def _avg_top_imbalance(self, now: datetime, window_ms: int) -> float:
        threshold = now - timedelta(milliseconds=window_ms)
        values: list[float] = []
        for book in self._books:
            if book.ts < threshold:
                continue
            total = book.bid_size + book.ask_size
            if total <= 0:
                continue
            values.append((book.bid_size - book.ask_size) / total)
        if not values:
            return self._top_imbalance()
        return sum(values) / len(values)

    def _signed_volume(self, now: datetime, window_ms: int) -> float:
        threshold = now - timedelta(milliseconds=window_ms)
        total = 0.0
        for trade in self._trades:
            if trade.ts < threshold:
                continue
            if trade.side == Side.BUY:
                total += trade.qty
            elif trade.side == Side.SELL:
                total -= trade.qty
        return total

    def _gross_volume(self, now: datetime, window_ms: int) -> float:
        threshold = now - timedelta(milliseconds=window_ms)
        total = 0.0
        for trade in self._trades:
            if trade.ts >= threshold:
                total += trade.qty
        return total

    def _price_range(self, now: datetime, window_ms: int) -> tuple[float, float]:
        threshold = now - timedelta(milliseconds=window_ms)
        prices = [trade.price for trade in self._trades if trade.ts >= threshold]
        if not prices:
            last_price = self._trades[-1].price
            return last_price, last_price
        return min(prices), max(prices)

    def _volume_profile_metrics(self, now: datetime, last_price: float) -> tuple[float, float, float, int, int]:
        threshold = now - timedelta(milliseconds=self.config.volume_profile_window_ms)
        profile: dict[float, float] = {}
        for trade in self._trades:
            if trade.ts < threshold:
                continue
            profile[trade.price] = profile.get(trade.price, 0.0) + trade.qty

        if not profile:
            return last_price, 0.0, 0.0, 0, 0

        recent_poc, recent_poc_volume = max(
            profile.items(),
            key=lambda item: (item[1], -abs(item[0] - last_price)),
        )
        distance_to_poc = abs(last_price - recent_poc)
        hvn_threshold = recent_poc_volume * self.config.hvn_ratio
        upper_candidates = sorted(price for price, volume in profile.items() if price > last_price and volume >= hvn_threshold)
        lower_candidates = sorted((price for price, volume in profile.items() if price < last_price and volume >= hvn_threshold), reverse=True)

        if upper_candidates:
            upper_void_ticks = max(int(round((upper_candidates[0] - last_price) / self.config.tick_size)) - 1, 0)
        else:
            upper_void_ticks = 0

        if lower_candidates:
            lower_void_ticks = max(int(round((last_price - lower_candidates[0]) / self.config.tick_size)) - 1, 0)
        else:
            lower_void_ticks = 0

        return recent_poc, recent_poc_volume, distance_to_poc, upper_void_ticks, lower_void_ticks


if __name__ == "__main__":
    engine = SuperDomScalpEngine(EngineConfig(profile="absorption"))
    base = datetime(2026, 3, 13, 10, 0, 0)

    engine.on_tiny_book(
        TinyBookEvent(
            ts=base,
            bid_price=128900.0,
            bid_size=520.0,
            ask_price=128905.0,
            ask_size=310.0,
        )
    )

    sample_trades = [
        TradeEvent(ts=base, price=128900.0, qty=80.0, side=Side.SELL),
        TradeEvent(ts=base + timedelta(milliseconds=200), price=128900.0, qty=90.0, side=Side.SELL),
        TradeEvent(ts=base + timedelta(milliseconds=400), price=128905.0, qty=120.0, side=Side.BUY),
        TradeEvent(ts=base + timedelta(milliseconds=650), price=128905.0, qty=130.0, side=Side.BUY),
        TradeEvent(ts=base + timedelta(milliseconds=900), price=128910.0, qty=140.0, side=Side.BUY),
    ]

    for trade in sample_trades:
        signal = engine.on_trade(trade)
        if signal:
            print(
                f"{signal.side.value.upper()} score={signal.score} "
                f"price={signal.price:.2f} reasons={','.join(signal.reasons)}"
            )

"""Turn an OpenPineScript result into alertable signals."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

BUY_WORDS = ("buy", "long", "bull", "up", "green")
SELL_WORDS = ("sell", "short", "bear", "down", "red")

# The Fractal Model indicator always registers every alertcondition(), even
# when its matching "Alerts" input is unchecked.  TradingView only shows the
# unchecked ones as unavailable; our engine records them.  Drop those signals
# using the effective input values returned by the engine.  Longest/most
# specific phrases first so "Early CISD" does not match the plain "CISD" rule.
ALERT_INPUT_TITLES: tuple[tuple[str, str], ...] = (
    ("early cisd", "Early CISD"),
    ("projection", "Projection"),
    ("continuation", "Continuation"),
    ("protected swing", "Protected Swing"),
    ("setup fail", "Setup Failure"),
    ("c2", "C2 Formation"),
    ("c3", "C3 Formation"),
    ("c4", "C4 Formation"),
    ("cisd", "CISD"),
)


@dataclass(frozen=True)
class Signal:
    kind: str          # BUY / SELL / INFO
    title: str
    message: str
    source: str        # alert / marker / plot
    price: float
    bar_time: int      # Unix seconds

    def key(self) -> tuple:
        return (self.kind, self.title.strip().lower(), self.message.strip().lower())


def classify(*texts: str) -> str:
    blob = " ".join(t for t in texts if t).lower()
    buy = any(word in blob for word in BUY_WORDS)
    sell = any(word in blob for word in SELL_WORDS)
    if buy and not sell:
        return "BUY"
    if sell and not buy:
        return "SELL"
    return "INFO"


def _is_false(value) -> bool:
    if value is False or value == 0:
        return True
    return str(value).strip().lower() in ("false", "0", "off", "no")


def filter_enabled(signals: list[Signal], input_values: dict[str, object]) -> list[Signal]:
    """Drop alertconditions whose indicator input is unchecked.

    ``input_values`` maps the visible input title (e.g. ``"C2 Formation"``) to
    its effective value.  Unknown signals are kept.
    """
    out: list[Signal] = []
    for signal in signals:
        title = signal.title.lower()
        matched = False
        for needle, input_title in ALERT_INPUT_TITLES:
            if needle not in title:
                continue
            matched = True
            if input_title in input_values and _is_false(input_values[input_title]):
                break
            out.append(signal)
            break
        if not matched:
            out.append(signal)
    return out


def only_confirmed_cisd_projection(signals: list[Signal]) -> list[Signal]:
    """Keep only the combined ``CISD + Projection Formed`` alerts.

    The indicator fires a plain CISD alert while a setup is still developing
    and a standalone Projection alert when the projection appears without a
    fresh CISD on that bar.  Wait for the combined confirmation instead;
    Early CISD and every other event are dropped.
    """
    out: list[Signal] = []
    for signal in signals:
        blob = f"{signal.title} {signal.message}".lower()
        if "cisd" in blob and "projection" in blob and "early cisd" not in blob:
            out.append(signal)
    return out

def _is_rich_alert(alert: dict) -> bool:
    """True for the script's ``alert()`` messages, which carry no title.

    The Fractal Model's rich messages look like
    ``Fractal Model° [Pro+] | XAUUSD | 15m-4H | Bullish CISD @ 3631.52``.
    ``alertcondition()`` entries always have a title.
    """
    title = str(alert.get("title") or "").strip()
    message = str(alert.get("message") or "").strip()
    return not title and "|" in message


def _alert_event(alert: dict) -> str:
    """Canonical event name shared by alert() and alertcondition() messages."""
    blob = (
        str(alert.get("title") or "") + " " + str(alert.get("message") or "")
    ).lower()
    if "projection" in blob:
        return "projection"
    if "early cisd" in blob:
        return "early_cisd"
    if "continuation" in blob:
        return "continuation"
    if "protected swing" in blob:
        return "protected_swing"
    if "consolidation" in blob:
        return "consolidation"
    if "failed" in blob:
        return "failed"
    if "psp" in blob:
        return "psp"
    if "smt" in blob:
        return "smt"
    if "c2" in blob:
        return "c2"
    if "c3" in blob:
        return "c3"
    if "c4" in blob:
        return "c4"
    if "cisd" in blob:
        return "cisd"
    return ""


def _marker_value(entry) -> bool:
    if entry is None:
        return False
    if isinstance(entry, dict):
        value = entry.get("value")
        return value is not None and bool(value)
    return bool(entry)


def _plot_value(entry) -> float | None:
    if entry is None:
        return None
    if isinstance(entry, dict):
        value = entry.get("value")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None
    try:
        return float(entry)
    except (TypeError, ValueError):
        return None


def extract_signals(
    result: dict,
    *,
    last_bar_time_ms: int,
    last_bar_index: int,
    price: float,
    mode: str = "cross",
) -> list[Signal]:
    """Return signals that fired on the last closed bar.

    ``mode='cross'`` suppresses a signal that was already present on the
    previous bar (so a persistent ``alertcondition`` does not post every bar).
    ``mode='every'`` posts every firing.
    """
    signals: list[Signal] = []
    seen: set[tuple] = set()

    def add(signal: Signal) -> None:
        key = signal.key()
        if key not in seen:
            seen.add(key)
            signals.append(signal)

    # 1. alert() and alertcondition() firings, exposed by the engine as
    #    ctx.alerts.  The indicator registers an always-on alertcondition()
    #    for every event, while its alert() calls respect the "Alerts" inputs
    #    and add useful text (price, SMT pair).  When both fire for the same
    #    event on a bar, keep the richer alert() message.
    previous_titles: set[str] = set()
    for alert in result.get("alerts") or []:
        if int(alert.get("bar", -1)) != last_bar_index - 1:
            continue
        title = str(alert.get("title") or "").strip()
        if title:
            previous_titles.add(title.lower())

    last_alerts = [
        alert
        for alert in result.get("alerts") or []
        if int(alert.get("time", -1)) == int(last_bar_time_ms)
    ]
    rich_events: set[str] = set()
    for alert in last_alerts:
        if not _is_rich_alert(alert):
            continue
        event = _alert_event(alert)
        if event:
            rich_events.add(event)
        blob = (
            str(alert.get("title") or "") + " " + str(alert.get("message") or "")
        ).lower()
        # A combined "CISD + Projection Formed" message replaces both of the
        # separate alertcondition() fallbacks on that bar.
        if "projection" in blob and "cisd" in blob:
            rich_events.update({"cisd", "projection"})

    for alert in last_alerts:
        rich = _is_rich_alert(alert)
        event = _alert_event(alert)
        if not rich and event and event in rich_events:
            continue
        title = str(alert.get("title") or "").strip()
        message = str(alert.get("message") or "").strip()
        if mode == "cross" and not rich and title.lower() in previous_titles:
            continue
        if rich:
            # "Fractal Model° [Pro+] | XAUUSD | 15m-4H | Bullish CISD @ 3631.52"
            # Projection alerts add their levels after the event, so take the
            # event segment rather than everything after the last pipe.
            parts = [part.strip() for part in message.split("|")]
            if len(parts) >= 4 and parts[0].lower().startswith("fractal model"):
                title = parts[3]
            else:
                title = message.rsplit("|", 1)[-1].strip()
        add(Signal(
            kind=classify(title, message),
            title=title or "Alert",
            message=message,
            source="alert",
            price=price,
            bar_time=int(last_bar_time_ms) // 1000,
        ))

    # 2. plotshape() / plotchar() markers.
    for series in result.get("series") or []:
        if str(series.get("type") or "").lower() != "marker":
            continue
        data = series.get("data") or []
        if not data or not _marker_value(data[-1]):
            continue
        if mode == "cross" and len(data) >= 2 and _marker_value(data[-2]):
            continue
        title = str(series.get("title") or "Signal").strip()
        add(Signal(
            kind=classify(title),
            title=title,
            message="",
            source="marker",
            price=price,
            bar_time=int(last_bar_time_ms) // 1000,
        ))

    # 3. Explicit numeric plots named __alert_N (fallback for engines that do
    #    not expose alertcondition()).
    for series in result.get("series") or []:
        title = str(series.get("title") or "")
        if not title.startswith("__alert_"):
            continue
        data = series.get("data") or []
        value = _plot_value(data[-1]) if data else None
        if value is None or value < 0.5:
            continue
        if mode == "cross" and len(data) >= 2:
            prev = _plot_value(data[-2])
            if prev is not None and prev >= 0.5:
                continue
        add(Signal(
            kind="INFO",
            title=title,
            message="",
            source="plot",
            price=price,
            bar_time=int(last_bar_time_ms) // 1000,
        ))

    return signals


def render_message(template: str, *, symbol: str, timeframe: str, price: float) -> str:
    """Substitute the handful of TradingView placeholders people actually use."""
    if not template:
        return ""
    replacements = {
        "{{ticker}}": symbol,
        "{{symbol}}": symbol,
        "{{interval}}": timeframe,
        "{{close}}": f"{price:g}",
        "{{price}}": f"{price:g}",
    }
    out = template
    for key, value in replacements.items():
        out = out.replace(key, value)
    return out

"""Session counters and continuous, per-zone heating observations."""

from collections import deque
from time import monotonic

from .registers import ROOMS

WINDOW = 7200
MIN_SAMPLES = 25


class Observations:
    """Update once per coordinator poll, independent of enabled entities."""

    def __init__(self, interval: int):
        self.max_gap = min(300, 2 * interval + 5)
        self.starts = 0
        self.seconds = 0.0
        self.reset_continuity()

    def reset_continuity(self):
        """Retain session totals, never bridge an unknown interval."""
        self.last_time = None
        self.last_word = None
        self.samples = {key: deque() for key in ROOMS}

    def update(self, data: dict, now: float | None = None) -> dict:
        if not data.get("connected"):
            self.reset_continuity()
            return {}
        if now is None:
            now = monotonic()
        elapsed = now - self.last_time if self.last_time is not None else 0
        if not 0 < elapsed <= self.max_gap:
            self.reset_continuity()
        self.last_time = now
        result = {}
        system = data["system"]
        word = system.get("register_1048")
        if word is not None:
            if word and self.last_word is not None:
                if self.last_word:
                    self.seconds += elapsed
                else:
                    self.starts += 1
            result.update(seconds=int(self.seconds), starts=self.starts)
        self.last_word = word

        regs = data["registers"].get("diagnostics", {})
        if 1163 in regs and 1165 in regs:
            result["pressure"] = round(regs[1165]["value"] - regs[1163]["value"], 1)

        heating = data["york"].get("heating_setpoint")
        active = (
            system.get("power") is True and system.get("home_mode") is True
            and system.get("run_mode") == 2 and heating is not None and 30 <= heating <= 60
        )
        rooms = {room["id"]: room for room in data["rooms"]}
        for key, config in ROOMS.items():
            history = self.samples[key]
            room = rooms.get(key, {})
            temp, target = room.get("temp"), room.get("setpoint")
            if temp is None or target is None or not (0 < temp <= 50 and 16 <= target <= 30):
                history.clear()
                continue
            group = config["temp"]
            delta = result[f"delta_{group}"] = round(target - temp, 1)
            if not active or room.get("radiant") is not True or delta < 1:
                history.clear()
                continue
            settings = (target, heating)
            if history and history[-1][2] != settings:
                history.clear()
            # Bound memory and prevent rapid manual refreshes inflating sample counts.
            if not history or now - history[-1][0] >= 15:
                history.append((now, temp, settings))
            while len(history) > 1 and now - history[1][0] >= WINDOW:
                history.popleft()
            if len(history) >= MIN_SAMPLES and now - history[0][0] >= WINDOW:
                rise = round(temp - history[0][1], 1)
                result[f"warming_{group}"] = "回温偏慢" if rise < 0.3 else "已回升"
        return result

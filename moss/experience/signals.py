"""Signal detection from trajectory events."""

import time

_NEGATIVE_PREFIXES = ("no", "不", "别", "错", "wrong", "stop", "不对", "重新", "换")
_POSITIVE_PREFIXES = ("good", "perfect", "thanks", "谢", "对", "好的", "可以", "nice", "great")


class SignalDetector:
    """Sliding-window pattern matcher for learning signals."""

    def __init__(self):
        self._recent: list[dict] = []
        self._window = 60.0

    def ingest(self, event: dict) -> list[dict]:
        now = time.time()
        self._recent = [e for e in self._recent if now - e.get("ts", 0) < self._window]
        self._recent.append(event)
        signals = []

        if event.get("dir") == "user":
            msg = event.get("content", "").lower().strip()

            if event.get("type") == "cancel":
                signals.append({"type": "abandonment", "ts": now})
                return signals

            # Correction: user negates right after assistant response
            if any(msg.startswith(p) for p in _NEGATIVE_PREFIXES):
                prev_assistant = [e for e in self._recent if e.get("dir") == "assistant"]
                if prev_assistant:
                    signals.append({"type": "correction", "ts": now, "user_msg": event.get("content", "")[:200], "context": prev_assistant[-1].get("content", "")[:200]})

            # Retry: similar message sent again within window
            prev_user = [e for e in self._recent[:-1] if e.get("dir") == "user"]
            for prev in prev_user:
                if self._similar(msg, prev.get("content", "").lower()):
                    signals.append({"type": "retry", "ts": now, "message": event.get("content", "")[:200]})
                    break

            # Success: positive feedback
            if any(msg.startswith(p) for p in _POSITIVE_PREFIXES):
                signals.append({"type": "success", "ts": now, "message": event.get("content", "")[:200]})

        return signals

    @staticmethod
    def _similar(a: str, b: str) -> bool:
        if not a or not b:
            return False
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        return shorter in longer or longer.startswith(shorter[:20])

"""Простое ограничение частоты запросов: скользящее окно в памяти.

Хранит словарь {ключ: очередь отметок времени}. Ключ — IP клиента
(+ имя эндпоинта). Данные живут в памяти процесса, поэтому сбрасываются
при перезапуске и не делятся между несколькими воркерами — для одного
контейнера этого достаточно; для масштабирования подойдёт Redis.
"""
import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, max_requests: int = 10, window_sec: int = 3600):
        self.max_requests = max_requests
        self.window_sec = window_sec
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        """True — запрос разрешён (и засчитан), False — лимит исчерпан."""
        now = time.monotonic() if now is None else now
        border = now - self.window_sec
        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= border:  # выкидываем старые отметки
                hits.popleft()
            if len(hits) >= self.max_requests:
                return False
            hits.append(now)
            return True

    def retry_after(self, key: str, now: float | None = None) -> int:
        """Через сколько секунд освободится место (для заголовка Retry-After)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.get(key)
            if not hits:
                return 0
            return max(0, int(hits[0] + self.window_sec - now) + 1)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

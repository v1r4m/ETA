"""트립(목적지+경로) 객체와 인메모리 저장소.

주의: dict 기반 = 단일 프로세스에서만 일관됨. gunicorn 멀티워커로 띄우면
워커별로 상태가 갈라진다. MVP는 단일 프로세스로 돌리고, 영속화가 필요해지면
이 저장소만 SQLite/Redis로 교체하면 됨(인터페이스 동일하게).
"""
import secrets
import threading
import time
from dataclasses import dataclass, field, asdict

DEFAULT_TTL = 6 * 3600  # 공유 링크 수명(초). 만료 후 자동 폐기.


@dataclass
class Trip:
    token: str
    device_id: str
    origin: dict           # {lat, lon}
    destination: dict      # {lat, lon, name}
    polyline: list         # [[lat, lon], ...]
    cum: list              # 누적거리(m) — geo.cumulative 캐시
    total_distance: float  # m
    baseline_eta: float    # s (출발 시점 교통반영 ETA)
    created_at: float
    expires_at: float
    status: str = "active"            # active | arrived | expired
    latest: dict = field(default_factory=dict)  # {lat, lon, speed, ts}
    progress: float = 0.0
    remaining_distance: float = 0.0
    live_eta: float = 0.0             # 남은거리 비례로 baseline_eta 스케일
    full_distance: float = 0.0        # 진행률 분모(원래 총거리, 고정 — 재탐색해도 안 바뀜)
    last_reroute_at: float = 0.0      # 마지막 재탐색 시각(throttle용)
    slow_since: float = 0.0           # 저속(정차) 시작 시각 — 0이면 현재 이동 중. 도착 판정·재탐색 억제에 사용

    def public_state(self):
        """수신자에게 보낼 스냅샷(소켓/폴링 공용)."""
        return {
            "token": self.token,
            "status": self.status,
            "destination": self.destination,
            "polyline": self.polyline,
            "total_distance": round(self.total_distance),
            "baseline_eta": round(self.baseline_eta),
            "latest": self.latest,
            "progress": round(self.progress, 4),
            "remaining_distance": round(self.remaining_distance),
            "live_eta": round(self.live_eta),
        }


class TripStore:
    def __init__(self):
        self._by_token = {}
        self._active_by_device = {}   # device_id -> token (진행 중 트립)
        self._last_seen = {}          # device_id -> {lat, lon, ts} (트립과 무관, 항상 갱신)
        self._lock = threading.Lock()

    def update_last_seen(self, device_id, lat, lon, ts):
        """모든 ingest에서 호출 — 활성 트립이 없어도 기기의 최신 위치를 보관.
        출발 페이지가 이걸 origin으로 쓴다."""
        if device_id:
            self._last_seen[device_id] = {"lat": lat, "lon": lon, "ts": ts}

    def last_seen(self, device_id):
        return self._last_seen.get(device_id)

    def create(self, device_id, origin, destination, polyline, cum, total_distance, baseline_eta):
        now = time.time()
        token = secrets.token_urlsafe(9)  # 추측 불가능한 공유 토큰
        trip = Trip(
            token=token, device_id=device_id, origin=origin, destination=destination,
            polyline=polyline, cum=cum, total_distance=total_distance,
            baseline_eta=baseline_eta, created_at=now, expires_at=now + DEFAULT_TTL,
            full_distance=total_distance,  # 진행률 분모 고정
            last_reroute_at=now,           # 생성 직후 90초간은 재탐색 안 함
        )
        with self._lock:
            self._by_token[token] = trip
            self._active_by_device[device_id] = token  # 같은 기기의 이전 트립은 자동 대체
        return trip

    def get(self, token):
        trip = self._by_token.get(token)
        if trip and trip.status == "active" and time.time() > trip.expires_at:
            trip.status = "expired"
        return trip

    def active_for_device(self, device_id):
        token = self._active_by_device.get(device_id)
        return self.get(token) if token else None

    def end(self, token, status="arrived"):
        with self._lock:
            trip = self._by_token.get(token)
            if trip:
                trip.status = status
                if self._active_by_device.get(trip.device_id) == token:
                    del self._active_by_device[trip.device_id]
        return trip

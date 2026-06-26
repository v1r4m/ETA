"""경로(폴리라인) 위에서 현재 위치의 진행률을 계산하는 순수 수학 모듈.

외부 API 불필요 — GPS 점을 경로 선분에 투영(nearest-point-on-segment)해서
'얼마나 왔는지(covered)'와 '남은 거리(remaining)'를 뽑는다.
이게 카카오택시 느낌의 '경로 위 내 위치'를 공짜로 만드는 핵심.
"""
import math

EARTH_R = 6371000.0  # m


def haversine(a, b):
    """두 [lat, lon] 사이 거리(m)."""
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_R * math.asin(min(1.0, math.sqrt(h)))


def cumulative(polyline):
    """각 정점까지의 누적 거리 리스트. polyline[i]까지 cum[i] 미터."""
    cum = [0.0]
    for i in range(1, len(polyline)):
        cum.append(cum[-1] + haversine(polyline[i - 1], polyline[i]))
    return cum


def _to_local_m(origin, p):
    """origin 기준 등거리 평면 근사 (x=동쪽m, y=북쪽m). 짧은 선분엔 충분히 정확."""
    lat0 = math.radians(origin[0])
    x = math.radians(p[1] - origin[1]) * math.cos(lat0) * EARTH_R
    y = math.radians(p[0] - origin[0]) * EARTH_R
    return x, y


def project(polyline, cum, point):
    """point([lat,lon])를 폴리라인에 투영.

    반환: (covered_m, remaining_m, progress_ratio, lateral_m).
    각 선분에 평면 투영해 점-경로 최단거리가 되는 지점을 찾고, 거기까지의
    누적거리를 covered로 본다. lateral은 점이 경로에서 벗어난 수직거리(m) —
    경로 이탈(재탐색 트리거) 판단에 쓴다.
    """
    if len(polyline) < 2:
        return 0.0, 0.0, 0.0, 0.0
    total = cum[-1]
    best_d2 = float("inf")
    best_covered = 0.0
    for i in range(len(polyline) - 1):
        a, b = polyline[i], polyline[i + 1]
        ax, ay = _to_local_m(a, a)          # = (0,0)
        bx, by = _to_local_m(a, b)
        px, py = _to_local_m(a, point)
        seg_len2 = (bx - ax) ** 2 + (by - ay) ** 2
        if seg_len2 == 0:
            t = 0.0
        else:
            t = ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / seg_len2
            t = max(0.0, min(1.0, t))
        projx, projy = ax + t * (bx - ax), ay + t * (by - ay)
        d2 = (px - projx) ** 2 + (py - projy) ** 2
        if d2 < best_d2:
            best_d2 = d2
            seg_len = (cum[i + 1] - cum[i])
            best_covered = cum[i] + t * seg_len
    remaining = max(0.0, total - best_covered)
    progress = best_covered / total if total > 0 else 0.0
    lateral = math.sqrt(best_d2) if best_d2 != float("inf") else 0.0
    return best_covered, remaining, progress, lateral

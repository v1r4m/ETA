"""카카오모빌리티 자동차 길찾기(Directions) 호출.

트립 생성 시 '딱 1번' 불러서 (1) 경로 폴리라인 (2) 총거리 (3) 교통반영 ETA를
한꺼번에 받는다. 주행 중 재호출은 v1에서 안 함(정적 경로 + 한 방 ETA = 1-a).

REST 키가 없으면 직선 폴백 → 키 없이도 앱이 돌아가게.
"""
import os
import requests

DIRECTIONS_URL = "https://apis-navi.kakaomobility.com/v1/directions"


def _straight_line(origin, destination):
    poly = [[origin["lat"], origin["lon"]], [destination["lat"], destination["lon"]]]
    from geo import haversine
    dist = haversine(poly[0], poly[1])
    duration = dist / (40 * 1000 / 3600)  # 평균 40km/h 가정
    return poly, dist, duration


def get_route(origin, destination):
    """반환: (polyline[[lat,lon],...], total_distance_m, duration_s)."""
    key = os.environ.get("KAKAO_REST_KEY", "")
    if not key:
        return _straight_line(origin, destination)
    params = {
        "origin": f"{origin['lon']},{origin['lat']}",
        "destination": f"{destination['lon']},{destination['lat']}",
        "priority": "RECOMMEND",
    }
    headers = {"Authorization": f"KakaoAK {key}"}
    try:
        r = requests.get(DIRECTIONS_URL, params=params, headers=headers, timeout=5)
        r.raise_for_status()
        route = r.json()["routes"][0]
        if route.get("result_code", 0) != 0:
            return _straight_line(origin, destination)
        poly = []
        for sec in route["sections"]:
            for road in sec["roads"]:
                v = road["vertexes"]  # [lon, lat, lon, lat, ...]
                for i in range(0, len(v), 2):
                    poly.append([v[i + 1], v[i]])  # -> [lat, lon]
        if len(poly) < 2:
            return _straight_line(origin, destination)
        summary = route["summary"]
        return poly, float(summary["distance"]), float(summary["duration"])
    except (requests.RequestException, KeyError, ValueError):
        return _straight_line(origin, destination)

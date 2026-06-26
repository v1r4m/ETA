"""카카오모빌리티 자동차 길찾기(Directions) 호출.

트립 생성 시 불러서 (1) 경로 폴리라인 (2) 총거리 (3) 교통반영 ETA를 받는다.
주행 중에도 app.py가 주기적(약 90초)으로, 또는 경로 이탈 시 다시 호출해
경로·ETA를 갱신한다(재탐색). 호출 결과가 직선 폴백이면 경로는 교체하지 않는다.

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
    return poly, dist, duration, "straight"


def get_route(origin, destination):
    """반환: (polyline[[lat,lon],...], total_distance_m, duration_s, source).

    source는 'kakao'(실제 길찾기) 또는 'straight'(직선 폴백). 주행 중 재탐색은
    'kakao'일 때만 경로를 교체해야 함 — 직선 폴백으로 진짜 경로를 덮으면 안 되니까.
    """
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
        return poly, float(summary["distance"]), float(summary["duration"]), "kakao"
    except (requests.RequestException, KeyError, ValueError):
        return _straight_line(origin, destination)

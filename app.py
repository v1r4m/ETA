"""ETA — 실시간 위치 + 경로 공유 (카카오택시 스타일, 개인용 MVP).

겹 구조:
  [Traccar Client] --HTTP--> /ingest --투영--> socketio.emit --WS--> [수신자 지도]
  [출발 페이지]   --POST--> /trips (카카오 Directions 1콜로 경로+ETA)

실행(단일 프로세스 필수 — 인메모리 상태):
  pip install -r requirements.txt
  python app.py
"""
import os

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from flask_socketio import SocketIO, join_room

import geo
import kakao
from trips import TripStore

load_dotenv()

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-me")
# threading 모드 + simple-websocket = eventlet 없이 진짜 WebSocket.
socketio = SocketIO(app, async_mode="threading", cors_allowed_origins="*")
store = TripStore()

KAKAO_JS_KEY = os.environ.get("KAKAO_JS_KEY", "")
DEFAULT_DEVICE_ID = os.environ.get("DEFAULT_DEVICE_ID", "")  # 출발 페이지 기본 기기 ID
DEFAULT_PERSON = os.environ.get("DEFAULT_PERSON", "")        # 공유 문구 기본 이름(차 별명 등)
ARRIVE_RADIUS_M = 80  # 목적지 이 반경 안에 들어오면 자동 도착 처리


# ---- 운전자: 출발 페이지 + 트립 생성 ---------------------------------------
@app.route("/")
@app.route("/start")
def start_page():
    return render_template("start.html", js_key=KAKAO_JS_KEY,
                           default_device_id=DEFAULT_DEVICE_ID,
                           default_person=DEFAULT_PERSON)


@app.route("/devices/<device_id>/location")
def device_location(device_id):
    """기기의 마지막 수신 위치 — 출발 페이지가 지도 중심/출발점 확인용으로 사용."""
    loc = store.last_seen(device_id)
    if not loc:
        return jsonify({"error": "no location yet"}), 404
    return jsonify(loc)


@app.post("/trips")
def create_trip():
    """body(JSON): device_id, destination{lat,lon,name}.
    origin은 받지 않는다 — 해당 기기가 마지막으로 보낸 위치를 출발점으로 쓴다."""
    data = request.get_json(force=True)
    device_id = (data.get("device_id") or "").strip()
    destination = data["destination"]
    if not device_id:
        return jsonify({"error": "device_id required"}), 400

    origin = store.last_seen(device_id)
    if not origin:
        return jsonify({"error": "기기 위치를 아직 못 받았어요. Traccar Client로 위치를 한 번 보낸 뒤 다시 시도하세요."}), 409

    polyline, total, duration = kakao.get_route(origin, destination)
    cum = geo.cumulative(polyline)
    trip = store.create(device_id, origin, destination, polyline, cum, total, duration)

    # 출발 위치로 마커를 바로 시드 → 링크 열자마자 출발점에 점이 보인다.
    # (이후 Traccar ingest가 들어오면 거기서부터 움직임)
    _, remaining, progress = geo.project(polyline, cum, [origin["lat"], origin["lon"]])
    trip.latest = {"lat": origin["lat"], "lon": origin["lon"], "speed": 0, "ts": origin.get("ts")}
    trip.progress = progress
    trip.remaining_distance = remaining
    trip.live_eta = duration * (remaining / total) if total else 0

    return jsonify({"token": trip.token, "view_url": f"/t/{trip.token}",
                    "state": trip.public_state()})


# ---- 위치 수신: Traccar Client(OsmAnd 프로토콜) ----------------------------
@app.route("/ingest", methods=["GET", "POST"])
def ingest():
    """Traccar는 ?id=..&lat=..&lon=..&speed=..&timestamp=.. 로 쏜다(GET/POST 둘 다)."""
    # Traccar/OsmAnd가 쿼리스트링·폼·JSON 중 무엇으로 보내든 위치 파라미터를 모은다.
    p = request.args.to_dict()
    if request.form:
        p.update(request.form.to_dict())
    if request.is_json:
        j = request.get_json(silent=True)
        if isinstance(j, dict):
            for k, val in j.items():
                if not isinstance(val, (dict, list)):
                    p.setdefault(k, val)
            loc = j.get("location") if isinstance(j.get("location"), dict) else {}
            coords = loc.get("coords") if isinstance(loc.get("coords"), dict) else {}
            if coords:
                p.setdefault("lat", coords.get("latitude"))
                p.setdefault("lon", coords.get("longitude"))
                p.setdefault("speed", coords.get("speed"))
            if loc.get("timestamp"):
                p.setdefault("timestamp", loc.get("timestamp"))

    # 디버그: 폰이 실제로 무엇을 보내는지 확인 (포맷 확정 후 제거 가능)
    print(f"[INGEST raw] {request.method} ct={request.content_type} "
          f"qs={request.query_string.decode()[:150]!r} "
          f"body={request.get_data(as_text=True)[:200]!r}", flush=True)

    device_id = p.get("id") or p.get("deviceId") or p.get("device_id")
    try:
        lat = float(p.get("lat", p.get("latitude")))
        lon = float(p.get("lon", p.get("longitude")))
    except (TypeError, ValueError):
        return ("bad coords", 400)
    ts = p.get("timestamp")
    speed = float(p.get("speed") or 0)       # Traccar speed 단위는 knots

    # 활성 트립 유무와 무관하게 항상 최신 위치 기록 (출발점 산출에 사용).
    store.update_last_seen(device_id, lat, lon, ts)
    print(f"[INGEST] from={request.remote_addr} id={device_id} "
          f"lat={lat} lon={lon} speed={speed}", flush=True)

    trip = store.active_for_device(device_id) if device_id else None
    if not trip or trip.status != "active":
        print("[INGEST]   -> last_seen 저장됨, 활성 트립 없음 "
              "(출발 페이지에서 '출발'을 눌러 트립을 만들어야 마커가 움직임)", flush=True)
        return ("no active trip", 200)  # 위치는 받았지만 묶을 트립 없음 → 무시

    point = [lat, lon]
    _, remaining, progress = geo.project(trip.polyline, trip.cum, point)
    trip.latest = {"lat": lat, "lon": lon, "speed": speed, "ts": ts}
    trip.progress = progress
    trip.remaining_distance = remaining
    # 정적 경로 + 한 방 ETA: 남은거리 비율로 baseline ETA 스케일 (추가 API 없음).
    trip.live_eta = trip.baseline_eta * (remaining / trip.total_distance) if trip.total_distance else 0

    # 목적지 근접 → 자동 도착 + 링크 폐기.
    if geo.haversine(point, [trip.destination["lat"], trip.destination["lon"]]) < ARRIVE_RADIUS_M:
        store.end(trip.token, "arrived")
        trip.progress, trip.remaining_distance, trip.live_eta = 1.0, 0, 0

    print(f"[INGEST]   -> trip {trip.token} progress={progress:.1%} "
          f"remaining={remaining:.0f}m status={trip.status}", flush=True)
    socketio.emit("update", trip.public_state(), room=trip.token)
    return ("ok", 200)


# ---- 수신자: 보기 페이지 + 상태 폴백 + 소켓 ---------------------------------
@app.route("/t/<token>")
def view_page(token):
    trip = store.get(token)
    if not trip:
        return "트립을 찾을 수 없거나 만료됐어요.", 404
    return render_template("view.html", token=token, js_key=KAKAO_JS_KEY)


@app.route("/trips/<token>/state")
def trip_state(token):
    """소켓 연결 전 초기 스냅샷 / 폴백."""
    trip = store.get(token)
    if not trip:
        return jsonify({"error": "not found"}), 404
    return jsonify(trip.public_state())


@socketio.on("join")
def on_join(data):
    token = (data or {}).get("token")
    trip = store.get(token) if token else None
    if not trip:
        return
    join_room(token)
    socketio.emit("update", trip.public_state(), room=token)


if __name__ == "__main__":
    # 단일 프로세스로! (인메모리 상태 + 소켓)
    # 로컬 개발: FLASK_DEBUG=1 로 켜면 자동 리로더. 컨테이너에선 기본 꺼짐.
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    socketio.run(app, host="0.0.0.0", port=port, debug=debug, allow_unsafe_werkzeug=True)

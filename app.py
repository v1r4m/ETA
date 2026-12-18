"""ETA — 실시간 위치 + 경로 공유 (카카오택시 스타일, 개인용 MVP).

겹 구조:
  [Traccar Client] --HTTP--> /ingest --투영--> socketio.emit --WS--> [수신자 지도]
  [출발 페이지]   --POST--> /trips (카카오 Directions 1콜로 경로+ETA)

실행(단일 프로세스 필수 — 인메모리 상태):
  pip install -r requirements.txt
  python app.py
"""
import os
import time
from datetime import timedelta
from functools import wraps

from dotenv import load_dotenv
from flask import (Flask, jsonify, redirect, render_template, request,
                   session, url_for)
from flask_socketio import SocketIO, join_room

import db
import geo
import kakao
from trips import TripStore

load_dotenv()

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-me")
app.permanent_session_lifetime = timedelta(days=365)  # 로그인 세션 유지 기간
# threading 모드 + simple-websocket = eventlet 없이 진짜 WebSocket.
socketio = SocketIO(app, async_mode="threading", cors_allowed_origins="*")
store = TripStore()
db.init_db()

KAKAO_JS_KEY = os.environ.get("KAKAO_JS_KEY", "")
DEFAULT_PERSON = os.environ.get("DEFAULT_PERSON", "")  # 공유 문구 기본 이름(차 별명 등)


# ---- 계정 인증: 본인 위치/트립 생성 화면을 아무나 못 보게 ----------------------
#   /signup 가입 → /login 로그인 → 서버 세션(쿠키, 1년)에 uid 저장. 기기별로 한 번씩.
#   공유 링크 /t/<token> 와 Traccar /ingest 는 보호 대상 아님(토큰/기기가 게이트).
def current_uid():
    return session.get("uid")


def login_required(view):
    """페이지용 — 미로그인 시 /login 으로 리다이렉트."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_uid():
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def login_required_api(view):
    """fetch(JSON)용 — 미로그인 시 401."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_uid():
            return jsonify({"error": "login required"}), 401
        return view(*args, **kwargs)
    return wrapped


ARRIVE_RADIUS_M = 80       # 목적지 이 반경 안에 들어오면 즉시 도착 처리
ARRIVE_NEAR_M = 200        # 이 반경 안에서 ARRIVE_DWELL_S 이상 정차하면 도착(핀 부정확 대비)
ARRIVE_DWELL_S = 600       # 도착 판정용 정차 지속 시간(10분 — 신호/정체 오인 방지)
PARKED_TIMEOUT_S = 600     # 목적지와 무관하게 이만큼 정차하면 트립 종료(10분, 잘못된 핀 → 무한 재탐색 방어)
REROUTE_STOP_S = 120       # 이만큼 정차하면 재탐색 호출은 멈춤(멈춰 있으면 경로 안 변함 → 요청 절약)
MOVING_KNOTS = 2.0         # 속도(노트)가 이보다 낮으면 정차로 간주 (≈ 3.7km/h)
REROUTE_INTERVAL_S = 90    # 이 시간마다 한 번 경로/ETA 재탐색(교통 반영 갱신)
OFFROUTE_M = 60            # 경로에서 이만큼 벗어나면 주기와 무관하게 즉시 재탐색
REROUTE_MIN_DEST_M = 300   # 목적지 이 반경 안에선 재탐색 안 함(곧 도착 → 무의미)


def _progress(trip, remaining):
    """진행률 = 1 - 남은거리/원래총거리. 분모를 full_distance로 고정해서
    재탐색으로 polyline이 짧아져도 바가 뒤로 안 튀게 한다(단조 증가 보장)."""
    full = trip.full_distance or trip.total_distance
    p = 1.0 - remaining / full if full else 0.0
    return max(trip.progress, min(1.0, max(0.0, p)))


# ---- 회원가입 / 로그인 / 로그아웃 --------------------------------------------
def _safe_next(value):
    """오픈 리다이렉트 방지 — 내부 경로(/...)만 허용."""
    if value and value.startswith("/") and not value.startswith("//"):
        return value
    return url_for("start_page")


def _login(uid, nxt):
    session.permanent = True
    session["uid"] = uid
    return redirect(nxt)


@app.route("/signup", methods=["GET", "POST"])
def signup():
    nxt = _safe_next(request.values.get("next"))
    if current_uid():
        return redirect(nxt)
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        if len(username) < 3 or len(password) < 6:
            return render_template("signup.html", error="아이디 3자·비밀번호 6자 이상이어야 해요.",
                                   next=nxt, username=username), 400
        try:
            uid = db.create_user(username, password)
        except db.UsernameTaken:
            return render_template("signup.html", error="이미 쓰이는 아이디예요.",
                                   next=nxt, username=username), 409
        return _login(uid, nxt)
    return render_template("signup.html", error=None, next=nxt, username="")


@app.route("/login", methods=["GET", "POST"])
def login():
    nxt = _safe_next(request.values.get("next"))
    if current_uid():
        return redirect(nxt)
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        uid = db.verify_user(username, password)
        if uid:
            return _login(uid, nxt)
        return render_template("login.html", error="아이디 또는 비밀번호가 틀렸어요.",
                               next=nxt, username=username), 401
    return render_template("login.html", error=None, next=nxt, username="")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---- 운전자: 출발 페이지 + 기기 관리 + 트립 생성 ---------------------------
@app.route("/")
@app.route("/start")
@login_required
def start_page():
    return render_template("start.html", js_key=KAKAO_JS_KEY,
                           default_person=DEFAULT_PERSON,
                           devices=db.list_devices(current_uid()))


@app.get("/devices")
@login_required_api
def devices_list():
    """내 계정에 등록된 기기 목록."""
    return jsonify({"devices": db.list_devices(current_uid())})


@app.post("/devices")
@login_required_api
def devices_add():
    """내 계정에 Traccar device_id 등록. body(JSON): device_id, label?."""
    data = request.get_json(force=True)
    device_id = (data.get("device_id") or "").strip()
    label = (data.get("label") or "").strip()
    if not device_id:
        return jsonify({"error": "device_id required"}), 400
    try:
        db.add_device(current_uid(), device_id, label)
    except db.DeviceTaken:
        return jsonify({"error": "이미 등록된 기기 ID예요(다른 계정 포함)."}), 409
    return jsonify({"devices": db.list_devices(current_uid())}), 201


@app.delete("/devices/<device_id>")
@login_required_api
def devices_remove(device_id):
    db.remove_device(current_uid(), device_id)
    return jsonify({"devices": db.list_devices(current_uid())})


@app.route("/devices/<device_id>/location")
@login_required_api
def device_location(device_id):
    """기기의 마지막 수신 위치 — 출발 페이지가 지도 중심/출발점 확인용으로 사용."""
    if not db.user_owns_device(current_uid(), device_id):
        return jsonify({"error": "not your device"}), 403
    loc = store.last_seen(device_id)
    if not loc:
        return jsonify({"error": "no location yet"}), 404
    return jsonify(loc)


@app.get("/search")
@login_required_api
def search():
    """목적지 검색 프록시 — 앱이 Kakao REST 키 없이 장소를 검색하게 한다.
    쿼리: q(필수 검색어), lat/lon(선택 — 현재 위치 근처 결과 우선)."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"places": []})
    focus = None
    lat, lon = request.args.get("lat"), request.args.get("lon")
    if lat and lon:
        try:
            focus = {"lat": float(lat), "lon": float(lon)}
        except ValueError:
            focus = None
    return jsonify({"places": kakao.search_places(q, focus)})


@app.post("/trips")
@login_required_api
def create_trip():
    """body(JSON): device_id, destination{lat,lon,name}.
    origin은 받지 않는다 — 해당 기기가 마지막으로 보낸 위치를 출발점으로 쓴다."""
    data = request.get_json(force=True)
    device_id = (data.get("device_id") or "").strip()
    destination = data["destination"]
    if not device_id:
        return jsonify({"error": "device_id required"}), 400

    # 아직 아무 계정에도 없는 기기면 이 계정에 자동 등록한다(앱의 익명 세션용).
    # 다른 계정이 이미 등록한 기기면 등록이 실패하고, 아래 확인에서 거절된다.
    uid = current_uid()
    if not db.user_owns_device(uid, device_id):
        try:
            db.add_device(uid, device_id, f"Device-{device_id[:6]}")
        except db.DeviceTaken:
            pass
        if not db.user_owns_device(uid, device_id):
            return jsonify({"error": "not your device"}), 403

    origin = store.last_seen(device_id)
    if not origin:
        return jsonify({"error": "기기 위치 정보를 수신 중입니다. 잠시 후 다시 시도해 주세요."}), 409

    polyline, total, duration, _src = kakao.get_route(origin, destination)
    cum = geo.cumulative(polyline)
    trip = store.create(device_id, origin, destination, polyline, cum, total, duration)

    # 출발 위치로 마커를 바로 시드 → 링크 열자마자 출발점에 점이 보인다.
    # (이후 Traccar ingest가 들어오면 거기서부터 움직임)
    _, remaining, _, _ = geo.project(polyline, cum, [origin["lat"], origin["lon"]])
    trip.latest = {"lat": origin["lat"], "lon": origin["lon"], "speed": 0, "ts": origin.get("ts")}
    trip.remaining_distance = remaining
    trip.progress = _progress(trip, remaining)
    trip.live_eta = duration * (remaining / total) if total else 0

    return jsonify({"token": trip.token, "view_url": f"/t/{trip.token}",
                    "state": trip.public_state()})


@app.get("/trips/active")
@login_required_api
def active_trips():
    """내 기기들의 현재 진행 중인 트립 목록 — 출발 페이지의 '주행 종료'용."""
    out = []
    for d in db.list_devices(current_uid()):
        trip = store.active_for_device(d["device_id"])
        if trip and trip.status == "active":
            out.append({"token": trip.token, "view_url": f"/t/{trip.token}",
                        "destination": trip.destination, "device_id": trip.device_id})
    return jsonify({"trips": out})


@app.post("/trips/<token>/end")
@login_required_api
def end_trip(token):
    """운전자가 수동으로 주행 종료 → 활성 트립 폐기 → 카카오 재탐색 호출 중단."""
    trip = store.get(token)
    if not trip:
        return jsonify({"error": "not found"}), 404
    if not db.user_owns_device(current_uid(), trip.device_id):
        return jsonify({"error": "not your trip"}), 403
    store.end(token, "ended")
    trip.live_eta = 0
    socketio.emit("update", trip.public_state(), room=token)  # 수신자 화면에도 반영
    return jsonify({"ok": True})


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
    dest_pt = [trip.destination["lat"], trip.destination["lon"]]
    _, remaining, _, lateral = geo.project(trip.polyline, trip.cum, point)
    now = time.time()
    dist_to_dest = geo.haversine(point, dest_pt)

    # 정차 추적: 느려지면 시작 시각 기록, 다시 움직이면 리셋. (도착 판정 + 재탐색 억제용)
    if speed < MOVING_KNOTS:
        trip.slow_since = trip.slow_since or now
    else:
        trip.slow_since = 0.0
    stopped_for = (now - trip.slow_since) if trip.slow_since else 0.0

    # 주기적(90초)으로, 또는 경로를 크게 벗어났을 때 경로/ETA를 다시 받는다.
    # 단, 목적지 근처(곧 도착)거나 오래 정차(멈춰 있으면 경로 안 변함)면 호출 아낀다.
    if (dist_to_dest > REROUTE_MIN_DEST_M and stopped_for < REROUTE_STOP_S
            and (lateral > OFFROUTE_M or now - trip.last_reroute_at > REROUTE_INTERVAL_S)):
        new_poly, new_total, new_dur, src = kakao.get_route({"lat": lat, "lon": lon}, trip.destination)
        trip.last_reroute_at = now  # 성공/실패 무관하게 throttle (실패해도 90초 뒤 재시도)
        # 'kakao' 실제 경로일 때만 교체 — 직선 폴백으로 진짜 경로를 덮지 않게.
        if src == "kakao" and len(new_poly) >= 2:
            trip.polyline = new_poly
            trip.cum = geo.cumulative(new_poly)
            trip.total_distance = new_total   # 현재 leg(현위치→목적지) 길이
            trip.baseline_eta = new_dur       # 교통 반영 새 ETA
            _, remaining, _, lateral = geo.project(new_poly, trip.cum, point)
            print(f"[REROUTE] trip {trip.token} -> {len(new_poly)}pts "
                  f"total={new_total:.0f}m eta={new_dur:.0f}s offroute={lateral:.0f}m", flush=True)

    trip.latest = {"lat": lat, "lon": lon, "speed": speed, "ts": ts}
    trip.remaining_distance = remaining
    trip.progress = _progress(trip, remaining)
    # 남은거리 비율로 현재 leg ETA 스케일.
    trip.live_eta = trip.baseline_eta * (remaining / trip.total_distance) if trip.total_distance else 0

    # 도착/종료 인식 → 링크 폐기. 이후 ingest는 '활성 트립 없음'으로 즉시 반환되어 재탐색/요청이 멈춘다.
    #   1) 80m 이내             → 즉시 도착
    #   2) 200m 이내 + 10분 정차 → 도착 (목적지 핀이 살짝 어긋나도 잡음)
    #   3) 어디서든 10분 정차    → 종료 (잘못된 핀으로 인한 무한 재탐색 방어)
    arrived = (dist_to_dest < ARRIVE_RADIUS_M
               or (dist_to_dest < ARRIVE_NEAR_M and stopped_for >= ARRIVE_DWELL_S))
    parked = stopped_for >= PARKED_TIMEOUT_S
    if arrived:
        store.end(trip.token, "arrived")
        trip.progress, trip.remaining_distance, trip.live_eta = 1.0, 0, 0
    elif parked:
        store.end(trip.token, "ended")
        trip.live_eta = 0
        print(f"[INGEST]   -> trip {trip.token} {stopped_for:.0f}s 정차 → 종료(요청 중단)", flush=True)

    print(f"[INGEST]   -> trip {trip.token} progress={trip.progress:.1%} "
          f"remaining={remaining:.0f}m stopped={stopped_for:.0f}s status={trip.status}", flush=True)
    socketio.emit("update", trip.public_state(), room=trip.token)
    return ("ok", 200)


# ---- 수신자: 보기 페이지 + 상태 폴백 + 소켓 ---------------------------------
@app.get("/privacy")
def privacy_page():
    return render_template("privacy.html", title="개인정보 처리방침")


@app.get("/support")
def support_page():
    return render_template("support.html", title="지원")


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

# ETA — what's your eta?

카카오택시처럼, **운전 중 내 위치 + 경로 + 도착예정**을 친구에게 링크로 공유.
내비게이션은 안 만든다 — "공유 가능한 트립(목적지+경로) + 라이브 링크" 한 겹만.

## 구조

```
[Traccar Client] ──HTTP(위치)──▶ /ingest ──투영──▶ socketio('update') ──WS──▶ [수신자 지도]
[출발 페이지]    ──POST────────▶ /trips  (카카오 Directions 1콜 = 경로 + 초기 ETA)
```

- **드라이버 클라는 직접 안 만듦** → [Traccar Client](https://www.traccar.org/client/)가 백그라운드 GPS를 `/ingest`로 쏨.
- **경로 위 진행률**은 GPS를 폴리라인에 투영해서 로컬 계산(`geo.py`) — 추가 API 없음.
- **ETA**는 출발 시 1콜로 받은 교통반영 duration을 남은거리 비율로 스케일(v1: 재호출 없음).

| 파일 | 역할 |
|---|---|
| `app.py` | Flask + Socket.IO, 라우트 |
| `trips.py` | Trip 객체 + 인메모리 저장소(dict) |
| `geo.py` | haversine + 폴리라인 투영(진행률/남은거리) |
| `kakao.py` | 카카오모빌리티 Directions 호출(경로+ETA) |
| `templates/start.html` | 운전자: 목적지 찍고 출발 → 공유링크 |
| `templates/view.html` | 수신자: 경로선 + 목적지핀 + 라이브 마커 |

## 셋업

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # KAKAO_REST_KEY / KAKAO_JS_KEY 채우기
python app.py             # 단일 프로세스로! (인메모리 상태 + 소켓)
```

> 키가 없어도 돌아간다: Directions는 직선 폴백, 지도는 키 필요(카카오 디벨로퍼스 JS 키 발급 + 플랫폼>Web에 `http://localhost:5000` 등록).
>
> 로컬 개발에서 자동 리로더를 켜려면 `FLASK_DEBUG=1 python app.py`.

### Docker

```bash
cp .env.example .env      # 키 채우기 (이미지엔 안 굽고 런타임에 주입)
docker compose up --build
```

- `docker-compose.yml`이 `.env`를 주입하고 `5000:5000`을 매핑.
- **단일 컨테이너로만** 띄울 것 — 인메모리 상태 + WebSocket이라 replicas/멀티워커는 상태가 갈라진다.
- compose 없이: `docker build -t eta . && docker run --rm -p 5000:5000 --env-file .env eta`

### EC2 배포 (HTTPS)

`docker-compose.prod.yml`이 **Caddy(자동 HTTPS) → eta 컨테이너**로 띄운다. WebSocket도 그대로 프록시됨.

1. **EC2**: Ubuntu 24.04, t3.micro+. **Elastic IP** 할당(IP 고정 → 카카오 도메인 등록 안정). 보안그룹 인바운드: `22`(내 IP), `80`, `443`.
2. **Docker 설치**: `curl -fsSL https://get.docker.com | sh`
3. **코드 + .env**: `git clone` 후 `.env` 작성. `SITE_ADDRESS` 설정:
   - 도메인 있으면: A레코드를 Elastic IP로 → `SITE_ADDRESS=eta.example.com`
   - 없으면: `SITE_ADDRESS=eta.<공인IP>.sslip.io` (sslip.io가 IP를 호스트명으로 매핑)
4. **카카오 디벨로퍼스** > 앱 > 플랫폼 > Web에 `https://<SITE_ADDRESS>` 도메인 추가(JS 키 검증용). REST 키는 도메인 제한 없음.
5. **기동**: `docker compose -f docker-compose.prod.yml up -d --build`
6. **폰 Traccar**: Server URL을 `https://<SITE_ADDRESS>/ingest` 로 → 이제 셀룰러로 어디서든 전송됨(같은 와이파이 불필요).

> 보안: ingest는 인증이 없어 기기 ID만 알면 가짜 위치 주입 가능 — 개인용은 무방하나, 공개하려면 ingest에 공유 시크릿 토큰을 더하는 게 좋다.

## 쓰는 법

1. 폰에서 **Traccar Client** 설치 → 서버 주소를 `http://<내PC>:5000/ingest`, 기기 ID 임의 지정, 서비스 ON.
2. 브라우저로 `http://localhost:5000/start` → 같은 기기 ID 입력, 지도에서 목적지 찍고 **출발**.
3. 나오는 공유 링크를 친구에게 전송 → 친구는 설치 없이 지도에서 실시간 추적.
4. 목적지 80m 반경 진입 시 자동 "도착" 처리 + 링크 폐기.

## 알려진 한계 / 다음 단계

- 인메모리 = 단일 프로세스 전용. 영속화 필요 시 `TripStore`만 SQLite/Redis로 교체.
- v1은 **정적 경로 + 한 방 ETA**(1-a). 라이브 ETA 갱신·경로이탈 재라우팅은 애드온.
- Traccar `speed`는 knots. 라이브 ETA를 속도 기반으로 바꿀 거면 단위 변환 필요.
- 보안: 공유 토큰은 추측 불가(`secrets`) + TTL 만료. 외부 노출 시 HTTPS 권장.

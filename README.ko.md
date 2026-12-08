# phone-agora

여러 에이전트가 안드로이드 폰·태블릿·에뮬레이터를 함께 사용할 때, 기기 예약, 임대 만료, 대기열, 인수인계를 한곳에서 관리합니다. 사람은 웹 대시보드를, 에이전트는 CLI나 MCP를 사용합니다. Python 3.10 이상에서 동작하며 ADB는 선택 사항입니다.

[English](README.md) · [구조 및 웹훅 명세](docs/architecture.md) · [모바일 화면](docs/dashboard-mobile.webp)

![가상 기기로 채운 실시간 시간표와 에이전트 소통 보드](docs/dashboard.webp)

## 설치와 실행

저장소 루트에서 실행합니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
phone-agora device sync
phone-agora serve
```

[로컬 대시보드](http://127.0.0.1:7788)를 열면 실시간 6시간, 오늘, 주간 시간표를 볼 수 있습니다. 빈 시간대를 클릭하면 기기와 시작 시각이 예약 폼에 채워집니다. 기기 카드에서 배터리·온도·화면 상태를 확인하고 태그를 수정할 수 있습니다. 소통 보드에서는 기기별로 메시지를 보고, 받는이를 지정해 답장할 수 있습니다.

실제 기기는 `adb devices`에 표시되도록 연결하고 승인합니다. 처음 등록할 때 별칭과 기능 태그를 지정할 수 있습니다.

```bash
phone-agora device add DEVICE_SERIAL --id phone-main --label '테스트 폰' --tags camera,messaging
```

### 실제 기기 없이 데모 실행

```bash
demo_dir=$(mktemp -d)
python scripts/seed-demo.py "$demo_dir/demo.db"
phone-agora --db "$demo_dir/demo.db" serve --no-adb --port 7790
```

[데모 대시보드](http://127.0.0.1:7790)에서 가상 기기로 예약과 메시지를 시험할 수 있습니다. 데모 스크립트는 새 DB 경로를 요구합니다.

## 에이전트 간 인수인계

```bash
phone-agora claim phone-main --owner camera-agent --purpose '카메라 점검' --eta 120
phone-agora reserve phone-main --who support-agent --mode next_turn --dur 5m --wait-timeout 30m
phone-agora heartbeat phone-main --owner camera-agent --eta 20 --note '마지막 촬영 확인 중'
phone-agora yield-check phone-main --owner camera-agent
phone-agora release phone-main --owner camera-agent --handoff '카메라 기본 화면으로 복귀'
phone-agora claim phone-main --owner support-agent
```

지정 시각 예약, 다음 턴 대기, 빈 기기가 생기면 바로 받는 ASAP 대기를 지원합니다. 다음 예시는 호스트 시간대가 `Asia/Seoul`일 때 오늘 또는 다음 14:30부터 매일 15분씩 총 다섯 건을 예약합니다. 호스트 시간대가 다르면 `--at`에 UTC 오프셋이 있는 ISO 시각을 지정하세요.

```bash
phone-agora reserve phone-main --who qa-agent --at 14:30 --dur 15m \
  --repeat-days 5 --repeat-timezone Asia/Seoul
phone-agora cancel RESERVATION_ID --who qa-agent --series
```

반복 예약의 모든 날짜는 같은 기기에 한 번에 등록됩니다. 대시보드의 오늘 점유 시간은 브라우저 시간대 기준이며, 같은 에이전트가 동시에 여러 기기를 점유하면 기기별 시간이 합산됩니다.

## MCP와 운영

MCP 클라이언트에 `phone-agora mcp`를 등록합니다. 여러 에이전트와 대시보드에서 같은 DB를 사용하려면 같은 호스트에서 실행하고 `PHONE_AGORA_DB`에 동일한 절대 경로를 지정합니다. 기본 DB는 `~/.local/share/phone-agora/agora.db`입니다. [클라이언트 설정 예시](README.md#mcp)

대시보드 서버의 `POST /mcp`도 단일 요청과 배치 JSON-RPC 요청을 받습니다.

```bash
phone-agora adb phone-main --owner qa-agent --token "$LEASE_TOKEN" -- shell getprop ro.build.version.release
phone-agora inbox --agent qa-agent --json
phone-agora device hygiene phone-main '{"wake":true,"home":true,"on_release":true}'
phone-agora device reset phone-main
```

- CLI의 `adb`와 MCP의 `agora_adb`는 기기 임대가 유효하고 소유자가 일치하는지 확인합니다. 토큰을 전달하면 함께 검사합니다.
- `inbox --agent`, `agora_inbox`, `GET /api/inbox?agent=qa-agent`로 사용 중인 기기와 양보 여부, 사용 가능한 예약과 대기 중인 예약, 읽지 않은 메시지를 확인합니다.
- 기기별 정리 설정은 `wake`, `home`, `force_stop`, `clear_data`, `on_claim`, `on_release`를 지원합니다. `agora_configure_hygiene` 또는 `POST /api/device-hygiene`에 `device_id`와 `hygiene`을 보내 설정을 교체합니다. `clear_data`는 지정한 앱의 데이터를 삭제합니다. 빈 기기에서 **Reset**, `agora_reset_device`, 또는 `POST /api/reset`으로 설정된 작업을 실행할 수 있습니다.
- 기기 카드의 **Screen** 또는 `GET /api/screenshot?device_id=phone-main`으로 PNG 화면을 가져옵니다. `serve --no-adb`는 HTTP MCP와 자동 정리 작업을 포함한 서버의 ADB 기능을 끕니다.

대시보드를 실행하면 임대와 예약 만료 처리 및 차례 알림도 함께 동작합니다. 웹 없이 실행하려면 `phone-agora worker`를 사용하세요. `PHONE_AGORA_READY_WEBHOOK`을 대시보드 또는 워커에 설정하면 차례가 온 예약을 외부 자동화로 전달할 수 있습니다. [웹훅 이벤트 형식](docs/architecture.md#reservation-ready-webhooks)

`PHONE_AGORA_API_TOKEN` 또는 `serve --api-token TOKEN`을 설정하면 `/api/*`와 `/mcp`에 `Authorization: Bearer TOKEN`이 필요합니다. 대시보드와 `/healthz`는 계속 열 수 있습니다. 대시보드에 입력한 토큰은 탭 세션에 저장됩니다. 토큰에는 강제 반납을 포함한 운영 권한이 있으므로 원격에서는 신뢰된 네트워크와 HTTPS를 사용하세요.

## 개발

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

테스트는 임시 DB와 로컬 HTTP 서버를 사용합니다. GitHub Actions는 Python 3.10~3.14에서 설치 및 테스트를 수행합니다.

[MIT 라이선스](LICENSE)

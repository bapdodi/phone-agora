"""Create a new demo database with fictional devices. Requires an installed phone-agora."""

from argparse import ArgumentParser
from pathlib import Path
import sqlite3
import time

from phone_agora.store import AgoraStore


def seed(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=False)
    store = AgoraStore(path)
    now = time.time()
    profiles = [
        ("pixel-lab", "Pixel Lab", "phone", ["camera", "qa"], 78, 33.2, "Awake"),
        ("galaxy-lab", "Galaxy Lab", "phone", ["messaging", "qa"], 64, 37.1, "Awake"),
        ("tablet-lab", "Tablet Lab", "tablet", ["landscape", "qa"], 93, 30.5, "Asleep"),
        ("android-ci", "Android CI", "emulator", ["ci", "qa"], 100, None, "Awake"),
    ]
    for device, label, kind, tags, battery, temp, screen in profiles:
        store.register_device(
            serial=f"demo-{device}", device_id=device, label=label, kind=kind, tags=tags,
            health={"adb_online": True, "battery_pct": battery, "temp_c": temp,
                    "screen_state": screen, "checked_at": now},
        )

    start = int(now // 1800 + 1) * 1800
    store.reserve_device("qa-agent", "태블릿 가로 모드 점검", "tablet-lab", mode="scheduled",
                         start_at=start + 900, duration_sec=3600, repeat_days=4, repeat_timezone="Asia/Seoul")
    store.reserve_device("ui-runner", "온보딩 화면 미리보기", "pixel-lab", mode="scheduled",
                         start_at=start + 1800, duration_sec=4500, priority="high")
    store.reserve_device("build-agent", "새 빌드 설치 및 스모크 테스트", "android-ci", mode="scheduled",
                         start_at=start + 3600, duration_sec=5400)
    store.reserve_device("support-agent", "알림 흐름 재현", "galaxy-lab", mode="scheduled",
                         start_at=start + 5400, duration_sec=3600)
    store.claim_device("camera-agent", "후면 카메라 QA", "pixel-lab", ttl_sec=2400, eta_sec=720)
    store.claim_device("messaging-agent", "푸시 알림 확인", "galaxy-lab", ttl_sec=1800, eta_sec=480)
    store.reserve_device("support-agent", "메시지 화면 검증", "galaxy-lab", priority="urgent", wait_timeout_sec=2100)
    store.post_message("support-agent", "알림 테스트가 끝나면 차례를 넘겨주세요.",
                       "galaxy-lab", "messaging-agent", "request_yield")
    store.post_message("messaging-agent", "마지막 확인 중입니다. 약 8분 후 반납할게요.",
                       "galaxy-lab", "support-agent", "eta")

    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            INSERT INTO leases(device_id, owner, purpose, token, acquired_at, expires_at, released_at, status, handoff_note)
            VALUES ('tablet-lab', 'qa-agent', '접근성 점검', 'demo', ?, ?, ?, 'released', '화면을 기본 상태로 복구했습니다.')
            """,
            (now - 40 * 60, now - 7 * 60, now - 7 * 60),
        )
        conn.execute(
            "UPDATE leases SET acquired_at = ? WHERE device_id = 'pixel-lab' AND status = 'active'",
            (now - 11 * 60,),
        )
        conn.execute(
            "UPDATE leases SET acquired_at = ? WHERE device_id = 'galaxy-lab' AND status = 'active'",
            (now - 18 * 60,),
        )


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path, help="Path to a new SQLite database")
    args = parser.parse_args()
    try:
        seed(args.db.expanduser())
    except FileExistsError:
        parser.exit(1, "Demo requires a new database path.\n")
    print(args.db.expanduser())

#!/bin/bash
# 실습 ④ RF 비콘 송출 시작 스크립트 (파이썬판 — 텔레메트리 + 카메라 이미지 비콘)
#   사용법:  ./start_beacon.sh          실제 RF 송출 (안테나 체결 필수!)
#           ./start_beacon.sh --dry    송출 없이 프레임 출력만 (검증용)
#   중단:    Ctrl-C
set -u
cd "$HOME/practice_build/eps_tlm_beacon" || exit 1

DRY_FLAG=""
[ "${1:-}" = "--dry" ] && DRY_FLAG="--dry"

# GUI 모니터(eps_agent)와 I2C 동시 사용 금지 — 먼저 정지
if pkill -f eps_agent.py 2>/dev/null; then
    echo "(i) eps_agent 정지됨 — GUI 모니터는 비콘 종료 후 다시 연결하세요"
    sleep 1
fi

# EPS 첫 I2C 트랜잭션이 일시 실패(웜업)할 수 있어 최대 3회 재시도
for i in 1 2 3; do
    SECONDS=0
    python3 ./eps_beacon.py $DRY_FLAG
    rc=$?
    if [ "$SECONDS" -ge 5 ]; then
        exit "$rc"              # 정상 구동 후 사용자가 중단한 경우
    fi
    echo "(!) 시작 실패 (EPS 웜업 추정) — 재시도 $i/3"
    sleep 1
done
echo "(!) 3회 모두 실패 — EPS 보드 연결/RBF 핀 확인 필요"
exit 1

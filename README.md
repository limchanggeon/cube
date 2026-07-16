# CubeSat 교육용 실습 프로젝트

목원대 교육용 큐브위성 실습 자료 및 실습 산출물 저장소. OBC(Raspberry Pi)에 탑재된
EPS(전원)·TXU(RF 통신)·HDC1080(온습도) 보드를 다루며, 배터리/부하 제어부터 실제
RF 비콘 송출까지 진행한다.

## 저장소 구조

```
.
├── STUDY_CUBESAT/            보드별 C 예제·라이브러리 (EPS, TXU, HDC1080)
│   ├── ITSDL_EPSBAT_TEST_CODE/   전원보드(EPS) API 테스트 코드·라이브러리
│   ├── ITSDL_TXU_TEST_CODE/      RF 통신보드(TXU) API 테스트 코드·라이브러리
│   ├── HDC1080_TEST_CODE/        OBC 온습도 센서 라이브러리
│   └── Examples/eps_tlm_beacon/  텔레메트리 비콘 송출 예제 (필수 3항목 구현)
├── cubesat_monitor/          지상 GUI 모니터 (Python/Tkinter)
│   ├── eps_agent.py              Pi에서 SSH로 실행되는 텔레메트리 에이전트
│   ├── cubesat_monitor.py        EPS 실시간 모니터 (전압/전류/PDM/온습도)
│   └── discomfort_monitor.py     비콘 수신 로그 기반 불쾌지수(DI) 모니터
├── practice_results/         실습 진행 중 생성된 로그·기록물
└── 교육용큐브위성_발표자료_20260712.pdf   과제 발표자료 원본
```

## 실습 진행 단계

1. **SSH 접속** — OBC(Raspberry Pi)에 키 인증으로 접속
2. **빌드** — EPS/TXU/HDC1080 라이브러리를 Pi(ARM)에서 재빌드
   (저장소에 포함된 `.a`/`.so`는 x86 환경에서 만들어진 것도 섞여 있어, Pi에서
   `make lib`로 반드시 다시 빌드해야 링크 에러가 나지 않는다)
3. **배터리·PDM·텔레메트리 로깅** — VBAT 판정 기준 7.0V 초과, PDM 8채널 ON/OFF 제어,
   1초 주기 CSV 로깅 (`practice_results/telemetry_log.csv`)
4. **카메라 / TXU I2C 확인**
5. **RF 비콘 송출** — 437.265MHz로 텔레메트리 비콘 실송출
   (절차는 `practice_results/RF_송출_체크리스트.md` 참고)

비콘 필수 3항목(과제 슬라이드 S122):

| 항목 | 내용 |
|---|---|
| CMD | 지상국 명령 누적 수신 카운트 (`TXU_RcvGetFrameCount` + `RemoveAllFrames`로 통신 SW가 직접 누적) |
| VB  | 배터리 전압 (EPS `0xE220` × 0.008978V) |
| OT/OH | OBC 온습도 (HDC1080 직접 판독) |

## GUI 도구 실행

```bash
# EPS 실시간 모니터 (Pi에 SSH로 접속해 eps_agent.py와 통신)
python3 cubesat_monitor/cubesat_monitor.py

# 불쾌지수 모니터 (비콘 수신 로그 파일을 tail -f로 감시, SSH 불필요)
python3 cubesat_monitor/discomfort_monitor.py [로그파일경로]
```

두 GUI는 I2C를 동시에 점유할 수 없으므로 **EPS 모니터와 비콘 송출은 동시에 실행하지 않는다.**
macOS 기본 Tk(8.5)는 색상이 깨지므로 두 스크립트 모두 Homebrew Python(Tk 8.6+)으로
자동 재실행된다.

### 불쾌지수(DI) 계산식

```
DI = 0.81 × 기온(℃) + 0.01 × 상대습도(%) × (0.99 × 기온 - 14.3) + 46.3
```

| DI 범위 | 단계 | 설명 |
|---|---|---|
| 68 미만 | 쾌적 | 대부분 쾌적하게 느끼는 구간 |
| 68 ~ 75 미만 | 주의 | 일부 사람이 불쾌감을 느끼기 시작 |
| 75 ~ 80 미만 | 불쾌 | 많은 사람이 덥고 습하다고 느끼는 구간 |
| 80 이상 | 매우 불쾌 | 대부분 불쾌감을 느끼는 구간 |

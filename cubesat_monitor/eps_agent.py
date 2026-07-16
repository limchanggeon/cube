#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CubeSat 모니터 — Pi(OBC) 쪽 에이전트.

한 프로세스에서 EPS(libepsbat.so)와 HDC1080(libhdc1080.so)을 순차 호출해
약 1초 주기로 텔레메트리를 JSON 한 줄로 stdout에 출력한다.
stdin으로 JSON 명령({"cmd":"pdm_on","ch":3} 등)을 받아 PDM을 제어한다.

I2C 라이브러리는 프로세스 간 동시 접근에 안전하지 않으므로(API 문서 §4)
모든 I2C 접근을 이 프로세스 하나로 모은다. GUI는 SSH 파이프로만 대화한다.

EPS 호출 한 건이 ~220ms 걸리므로 전체 항목을 매번 읽으면 6초가 넘는다.
→ 핵심(배터리 V/I, PDM 비트맵, OBC 온습도)은 매 사이클, 나머지(다른 레일,
  보드 온도, ON 채널의 스위치 계측)는 사이클마다 한 그룹씩 순환 갱신하고,
  최신값 캐시를 병합해 항상 전체 딕셔너리로 내보낸다.
"""
import ctypes as C
import json
import select
import sys
import time

PERIOD_SEC  = 1.2
EPS_ERR_U16 = 0xFFFF

# TLE 코드·스케일 (ITSDL_EPSBAT API 레퍼런스 Rev1.2 §5.2)
TLE_VBAT, S_VBAT = 0xE220, 0.008978
TLE_IBAT, S_IBAT = 0xE224, 0.00681989
SLOW_GROUPS = [  # 사이클당 한 그룹씩 순환: [(key, code, scale), ...]
    [("v_12v", 0xE230, 0.01349),  ("i_12v", 0xE234, 0.00206663)],
    [("v_5v",  0xE210, 0.005865), ("i_5v",  0xE214, 0.00681989)],
    [("v_3v3", 0xE200, 0.004311), ("i_3v3", 0xE204, 0.00681989)],
    [("tbrd",  0xE308, None),     ("tbrd_db", 0xE388, None)],  # None=온도 변환
]
VSW1 = 0xE410
PDM_SCALE = {1: (0.01349, 0.001328),  2: (0.01349, 0.001328),
             3: (0.008993, 0.006239), 4: (0.008993, 0.006239),
             5: (0.005865, 0.001328), 6: (0.005865, 0.001328),
             8: (0.004311, 0.001328), 9: (0.004311, 0.001328)}
PDM_CHANNELS = sorted(PDM_SCALE)

eps = C.CDLL("./libepsbat.so")
for fn in ("EPS_GetVersion", "EPS_GetBoardStatus", "EPS_GetChecksum",
           "EPS_GetTelemetry", "EPS_GetActualStateOfAllPDM",
           "EPS_GetLastError"):
    getattr(eps, fn).restype = C.c_uint16
eps.EPS_GetTelemetry.argtypes = [C.c_uint16]
for fn in ("EPS_SwitchNPDMOn", "EPS_SwitchNPDMOff", "EPS_IsValidPDMChannel"):
    getattr(eps, fn).restype = C.c_uint8
    getattr(eps, fn).argtypes = [C.c_uint8]

try:
    hdc = C.CDLL("./libhdc1080.so")
    hdc.hdc1080_init.restype = C.c_int
    hdc.hdc1080_start_measurement.restype = C.c_int
    hdc.hdc1080_start_measurement.argtypes = [C.POINTER(C.c_float),
                                              C.POINTER(C.c_float)]
except OSError:
    hdc = None

# 최신값 캐시 — 매 사이클 병합 후 통째로 emit
state = {"v_bat": None, "i_bat": None, "pdm_bitmap": None,
         "obc_temp": None, "obc_humi": None,
         "sw": {str(ch): [None, None] for ch in PDM_CHANNELS}}
for grp in SLOW_GROUPS:
    for key, _c, _s in grp:
        state[key] = None


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def tle(code, scale):
    raw = eps.EPS_GetTelemetry(code)
    if raw == EPS_ERR_U16:
        return None
    if scale is None:                       # 온도 변환식
        return round(raw * 0.372434 - 273.15, 2)
    return round(raw * scale, 4)


def read_fast():
    state["v_bat"] = tle(TLE_VBAT, S_VBAT)
    state["i_bat"] = tle(TLE_IBAT, S_IBAT)
    bm = eps.EPS_GetActualStateOfAllPDM()
    state["pdm_bitmap"] = None if bm == EPS_ERR_U16 else bm
    if hdc is not None:
        t = C.c_float(0.0)
        h = C.c_float(0.0)
        if hdc.hdc1080_start_measurement(C.byref(t), C.byref(h)) == 0:
            state["obc_temp"] = round(t.value, 2)
            state["obc_humi"] = round(h.value, 1)


def read_slow(cycle):
    """순환 그룹: 레일 3종 + 온도 1종 + ON 채널 스위치 계측을 한 사이클에 하나씩."""
    on_chs = []
    if state["pdm_bitmap"]:
        on_chs = [ch for ch in PDM_CHANNELS
                  if (state["pdm_bitmap"] >> (ch - 1)) & 1]
    n = len(SLOW_GROUPS) + len(on_chs)
    idx = cycle % n
    if idx < len(SLOW_GROUPS):
        for key, code, scale in SLOW_GROUPS[idx]:
            state[key] = tle(code, scale)
    else:
        ch = on_chs[idx - len(SLOW_GROUPS)]
        vs, isc = PDM_SCALE[ch]
        vcode = VSW1 + 16 * (ch - 1)
        state["sw"][str(ch)] = [tle(vcode, vs), tle(vcode + 4, isc)]
    # OFF 채널 계측값은 의미 없으므로 비움
    if state["pdm_bitmap"] is not None:
        for ch in PDM_CHANNELS:
            if not (state["pdm_bitmap"] >> (ch - 1)) & 1:
                state["sw"][str(ch)] = [None, None]


def handle_command(line):
    try:
        cmd = json.loads(line)
    except ValueError:
        emit({"type": "err", "msg": "bad json: %r" % line})
        return
    name = cmd.get("cmd")
    ch = int(cmd.get("ch", 0))
    if name in ("pdm_on", "pdm_off"):
        if not eps.EPS_IsValidPDMChannel(ch):
            emit({"type": "ack", "cmd": name, "ch": ch, "ok": False,
                  "msg": "잘못된 채널 (지원: 1-6, 8, 9)"})
            return
        fn = eps.EPS_SwitchNPDMOn if name == "pdm_on" else eps.EPS_SwitchNPDMOff
        rc = fn(ch)
        time.sleep(0.3)  # 펌웨어 busy 대기 (eps_test.c와 동일)
        bm = eps.EPS_GetActualStateOfAllPDM()
        if bm != EPS_ERR_U16:
            state["pdm_bitmap"] = bm
        emit({"type": "ack", "cmd": name, "ch": ch, "ok": rc == 0,
              "pdm_bitmap": None if bm == EPS_ERR_U16 else bm})
    elif name == "quit":
        raise SystemExit(0)
    else:
        emit({"type": "err", "msg": "unknown cmd: %r" % name})


def main():
    # 첫 I2C 트랜잭션이 일시 실패할 수 있어(웜업) 버전 확인은 2회 시도
    ver = eps.EPS_GetVersion()
    if ver != 0x0001:
        time.sleep(0.3)
        ver = eps.EPS_GetVersion()
    hdc_ok = hdc is not None and hdc.hdc1080_init(0, 0) == 0  # 14bit/14bit
    emit({"type": "hello", "version": ver, "checksum": eps.EPS_GetChecksum(),
          "board_status": eps.EPS_GetBoardStatus(), "hdc1080": hdc_ok,
          "eps_ok": ver == 0x0001})
    if ver != 0x0001:
        return 1

    cycle = 0
    while True:
        t0 = time.monotonic()
        read_fast()
        read_slow(cycle)
        cycle += 1
        d = {"type": "tlm", "ts": time.time(), "sweep_ms":
             int((time.monotonic() - t0) * 1000)}
        d.update(state)
        emit(d)
        # 남는 시간 동안 stdin 명령 대기
        while True:
            left = PERIOD_SEC - (time.monotonic() - t0)
            if left <= 0:
                break
            r, _, _ = select.select([sys.stdin], [], [], left)
            if not r:
                break
            line = sys.stdin.readline()
            if not line:          # GUI 종료 → 파이프 닫힘 → 에이전트도 종료
                return 0
            if line.strip():
                handle_command(line.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())

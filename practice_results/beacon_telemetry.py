#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""실습 ③ — 비콘 텔레메트리 수집·로깅 (필수 3항목)

필수 3항목 (S122):
  ① 지상국 명령 수신 카운트 — 벤치 시험에서는 지상국 미연결이므로 0 고정
  ② 배터리 전압            — EPS_GetTelemetry(0xE220) × 0.008978 V
  ③ OBC 온습도             — HDC1080 (libhdc1080.so)

1초 주기로 CSV 저장, BEACON_PERIOD(10초)마다 비콘 패킷 생성.
RF 송출은 실습 ④ 범위이므로 여기서는 dry-run(패킷 생성·출력만).
합격 기준: 1분 이상 CSV 로그 + 비콘 패킷 생성 확인.
"""
import ctypes as C
import csv
import sys
import time

DURATION_SEC  = 70          # 합격 기준 60초 + 여유
PERIOD_SEC    = 1.0
BEACON_PERIOD = 10          # 10초마다 비콘 패킷 생성
EPS_ERR_U16   = 0xFFFF
TLE_VBAT      = 0xE220
VBAT_SCALE    = 0.008978

eps = C.CDLL("./libepsbat.so")
eps.EPS_GetVersion.restype   = C.c_uint16
eps.EPS_GetTelemetry.restype = C.c_uint16
eps.EPS_GetTelemetry.argtypes = [C.c_uint16]

hdc = C.CDLL("./libhdc1080.so")
hdc.hdc1080_init.restype = C.c_int
hdc.hdc1080_start_measurement.restype = C.c_int
hdc.hdc1080_start_measurement.argtypes = [C.POINTER(C.c_float),
                                          C.POINTER(C.c_float)]


def make_beacon(seq, cmd_count, vbat, temp, humi):
    """S124 형식의 KEY=VALUE ASCII 비콘 페이로드 생성 (To=ITSDGS-0, From=ITSSAT-0)"""
    return ("ITSSAT TLM SEQ=%d CMD=%d VB=%.2f T=%.1f H=%.0f"
            % (seq, cmd_count, vbat, temp, humi)).encode("ascii")


def main():
    ver = eps.EPS_GetVersion()
    if ver != 0x0001:
        print("EPS board not found (version=0x%04X)" % ver)
        return 1
    if hdc.hdc1080_init(0, 0) != 0:      # 14bit / 14bit
        print("HDC1080 init failed")
        return 1

    cmd_count = 0                        # 지상국 미연결 벤치 시험 → 0 고정
    seq = 0
    t = C.c_float(0.0)
    h = C.c_float(0.0)

    csv_f = open("telemetry_log.csv", "w", newline="")
    w = csv.writer(csv_f)
    w.writerow(["timestamp", "cmd_count", "vbat_V", "obc_temp_C", "obc_humi_pct"])
    bcn_f = open("beacon_log.txt", "w")

    print("=== 실습 ③ 텔레메트리 로깅 시작 (%d초, 비콘 %d초 주기, dry-run) ==="
          % (DURATION_SEC, BEACON_PERIOD))
    start = time.monotonic()
    while time.monotonic() - start < DURATION_SEC:
        t0 = time.monotonic()

        raw = eps.EPS_GetTelemetry(TLE_VBAT)
        vbat = raw * VBAT_SCALE if raw != EPS_ERR_U16 else float("nan")
        if hdc.hdc1080_start_measurement(C.byref(t), C.byref(h)) != 0:
            t.value, h.value = float("nan"), float("nan")

        now = time.time()
        w.writerow(["%.3f" % now, cmd_count, "%.3f" % vbat,
                    "%.2f" % t.value, "%.1f" % h.value])
        csv_f.flush()

        if seq % BEACON_PERIOD == 0:
            pkt = make_beacon(seq, cmd_count, vbat, t.value, h.value)
            line = "[DRY-RUN TX %3d B] %s" % (len(pkt), pkt.decode("ascii"))
            print(line, flush=True)
            bcn_f.write(line + "\n")
            bcn_f.flush()
        seq += 1

        dt = PERIOD_SEC - (time.monotonic() - t0)
        if dt > 0:
            time.sleep(dt)

    csv_f.close()
    bcn_f.close()
    print("=== 종료: %d 샘플 기록 ===" % seq)
    return 0


if __name__ == "__main__":
    sys.exit(main())

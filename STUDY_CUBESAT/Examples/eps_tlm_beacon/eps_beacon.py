#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""EPSBAT 전체 텔레메트리를 1초 주기로 AX.25 프레임(To=ITSDGS-0, From=ITSSAT-0)에
실어 TXU 로 송출하는 예제. 공개 API(libepsbat.so + libtxu.so)만 사용.

(!) TXU_TrsSendFrameOverride 는 실제 RF 를 송출한다(HIGH RISK).
    운용 규제/주파수 허가/안테나 정합이 확인된 환경에서만 실행하라.
    검증 단계에서는 TX_ENABLE = False(dry-run) 권장.
"""
import ctypes as C
import os
import signal
import subprocess
import sys
import threading
import time

TX_ENABLE   = "--dry" not in sys.argv[1:]  # start_beacon.sh --dry 와 동일하게 CLI로 전환
PERIOD_SEC  = 1.0
FRAME_MAX   = 200
EPS_ERR_U16 = 0xFFFF

# ── 카메라 이미지 비콘 (선택 기능) ────────────────────────────────────────
# 필수 3항목(CMD/VB/OT-OH) 텔레메트리는 그대로 1초 주기로 유지하고, 그 사이에
# 이미지 조각을 한 프레임씩 끼워 보낸다. 촬영은 느리고(수백ms~수초) 실패할
# 수도 있으므로 별도 스레드에서 미리 찍어두고, 메인 루프는 이미 준비된
# 조각을 보내기만 한다 — 텔레메트리 주기를 절대 막지 않기 위함.
IMG_ENABLE       = True
IMG_WIDTH        = 64                 # 카메라(rpicam-still)가 64x64 미만은 내부적으로
IMG_HEIGHT       = 64                 # 64x64로 올림해버려서 그대로 요청 해상도로 사용
IMG_CAPTURE_SEC  = 30                 # 이 주기로 재촬영(한 바퀴 전송 시간보다 여유있게)
IMG_MAGIC        = b"IMG2"            # 우리 팀 전용 식별자(다른 팀 IMG 프로토콜과 구분)
IMG_CHUNK        = 192                # 프레임당 그레이스케일 데이터 바이트 수
IMG_CAPTURE_CMDS = ["libcamera-still", "rpicam-still"]  # 배포판에 따라 이름이 다름
IMG_TMP_PATH     = "/tmp/_eps_beacon_cap.yuv"

_img_lock = threading.Lock()
_img_fragments = []   # 최신 촬영분의 [프레임bytes, ...]
_img_send_pos = 0

# ── 라이브러리 로드(실행 파일 옆에 .so 배치) ──────────────────────────────
eps = C.CDLL("./libepsbat.so")
txu = C.CDLL("./libtxu.so")
hdc = C.CDLL("./libhdc1080.so")

# EPS 시그니처
eps.EPS_GetVersion.restype     = C.c_uint16
eps.EPS_GetBoardStatus.restype = C.c_uint16
eps.EPS_GetTelemetry.restype   = C.c_uint16
eps.EPS_GetTelemetry.argtypes  = [C.c_uint16]
for _fn in ("EPS_GetNumberOfBrownOutReset", "EPS_GetNumberOfAutomaticReset",
            "EPS_GetNumberOfManuelReset", "EPS_GetNumberOfCommWatchdogReset"):
    getattr(eps, _fn).restype = C.c_uint16

# TXU 시그니처: int TXU_TrsSendFrameOverride(u8 to[7],u8 from[7],u8* frame,u8 len,u8* rem)
CS7 = C.c_ubyte * 7
txu.TXU_TrsSendFrameOverride.restype  = C.c_int
txu.TXU_TrsSendFrameOverride.argtypes = [CS7, CS7, C.POINTER(C.c_ubyte),
                                         C.c_uint8, C.POINTER(C.c_ubyte)]
# 필수 ① 지상국 명령 수신 카운트: RcvGetFrameCount는 큐 잔량(순간값)이라
# 통신 SW가 직접 누적한다(매 사이클 큐를 비우며 그 수만큼 더함).
txu.TXU_RcvGetFrameCount.restype    = C.c_int
txu.TXU_RcvGetFrameCount.argtypes   = [C.POINTER(C.c_uint16)]
txu.TXU_RcvRemoveAllFrames.restype  = C.c_int
txu.TXU_Close.restype = None

# HDC1080 시그니처 (필수 ③ OBC 온습도)
hdc.hdc1080_init.restype = C.c_int
hdc.hdc1080_start_measurement.restype = C.c_int
hdc.hdc1080_start_measurement.argtypes = [C.POINTER(C.c_float),
                                          C.POINTER(C.c_float)]

# ── 콜사인(6 ASCII + 1 SSID) ──────────────────────────────────────────────
TO_CS   = CS7(*b"ITSDGS", 0)   # 지상국 ITSDGS-0
FROM_CS = CS7(*b"ITSSAT", 0)   # 위성   ITSSAT-0

# ── 텔레메트리 정의 ───────────────────────────────────────────────────────
BUS = [  # (code, label, scale)
    (0xE220, "VB",  0.008978), (0xE224, "IB",  0.00681989),
    (0xE230, "V12", 0.01349),  (0xE234, "I12", 0.00206663),
    (0xE210, "V5",  0.005865), (0xE214, "I5",  0.00681989),
    (0xE200, "V3",  0.004311), (0xE204, "I3",  0.00681989),
]
TEMP = [(0xE308, "T1"), (0xE388, "T2")]  # 'C = 0.372434*count - 273.15
VSW1 = 0xE410
PDM  = [  # (ch, vscale, iscale) — API 레퍼런스 Rev1.2 4절
    (1, 0.01349, 0.0013283), (2, 0.01349, 0.0013283),
    (3, 0.008993, 0.0062395), (4, 0.008993, 0.0062395),
    (5, 0.005865, 0.0013288), (6, 0.005865, 0.0013288),
    (8, 0.004311, 0.0013284), (9, 0.004311, 0.0013284),
]

_run = True


def _stop(_sig, _frm):
    global _run
    _run = False


signal.signal(signal.SIGINT, _stop)


def read_scaled(code, scale, fmt):
    raw = eps.EPS_GetTelemetry(code)
    return "ERR" if raw == EPS_ERR_U16 else fmt % (raw * scale)


def read_temp(code):
    raw = eps.EPS_GetTelemetry(code)
    return "ERR" if raw == EPS_ERR_U16 else "%.1f" % (0.372434 * raw - 273.15)


def drain_rx_command_count():
    """필수 ① — 큐에 남은 프레임 수만큼 소비하고 그 개수를 반환(누적은 호출측)."""
    cnt = C.c_uint16(0)
    if txu.TXU_RcvGetFrameCount(C.byref(cnt)) == 0 and cnt.value > 0:
        txu.TXU_RcvRemoveAllFrames()
        return cnt.value
    return 0


def read_obc_env():
    """필수 ③ — OBC 탑재 HDC1080 온습도. 실패 시 (None, None)."""
    t, h = C.c_float(0.0), C.c_float(0.0)
    if hdc.hdc1080_start_measurement(C.byref(t), C.byref(h)) == 0:
        return t.value, h.value
    return None, None


def capture_grayscale(width, height):
    """카메라로 촬영해 width x height 흑백(raw) bytes 반환, 실패 시 None.

    YUV420으로 찍으면 앞쪽 width*height 바이트가 그대로 밝기(Y) 평면이라
    별도 이미지 라이브러리 없이 그레이스케일 원본을 바로 얻을 수 있다.
    """
    size = width * height
    for cmd in IMG_CAPTURE_CMDS:
        try:
            subprocess.run(
                [cmd, "--width", str(width), "--height", str(height),
                 "--encoding", "yuv420", "-n", "-t", "300",
                 "--output", IMG_TMP_PATH],
                check=True, timeout=8,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        try:
            with open(IMG_TMP_PATH, "rb") as f:
                data = f.read(size)
        except OSError:
            return None
        finally:
            try:
                os.remove(IMG_TMP_PATH)
            except OSError:
                pass
        if len(data) == size:
            return data
    return None


def build_image_fragments(gray, width, height, chunk=IMG_CHUNK):
    """그레이스케일 bytes를 [IMG_MAGIC + width + height + total + idx + data] 프레임들로 분할."""
    total = (len(gray) + chunk - 1) // chunk
    frags = []
    for i in range(total):
        part = gray[i * chunk:(i + 1) * chunk]
        header = IMG_MAGIC + bytes([width & 0xFF, height & 0xFF,
                                    total & 0xFF, i & 0xFF])
        frags.append(header + part)
    return frags


def _capture_loop():
    global _img_fragments, _img_send_pos
    while _run:
        gray = capture_grayscale(IMG_WIDTH, IMG_HEIGHT)
        if gray is not None:
            frags = build_image_fragments(gray, IMG_WIDTH, IMG_HEIGHT)
            with _img_lock:
                _img_fragments = frags
                _img_send_pos = 0  # 새 촬영본은 항상 조각 0번부터 깨끗하게 다시 시작
                                    # (전송 도중 재촬영으로 두 장이 섞이는 것 방지)
        else:
            print("(!) 카메라 촬영 실패 — 이번 주기는 이미지 프레임 생략")
        for _ in range(int(IMG_CAPTURE_SEC * 10)):
            if not _run:
                return
            time.sleep(0.1)


def next_image_frame():
    """텔레메트리 루프가 매 사이클 호출 — 준비된 조각 중 하나를 순환 반환."""
    global _img_send_pos
    with _img_lock:
        if not _img_fragments:
            return None
        frag = _img_fragments[_img_send_pos % len(_img_fragments)]
        _img_send_pos += 1
        return frag


def build_telemetry(seq, cmd_count):
    obc_t, obc_h = read_obc_env()
    ot = "ERR" if obc_t is None else "%.1f" % obc_t
    oh = "ERR" if obc_h is None else "%.1f" % obc_h
    p = ["ITSSAT TLM SEQ=%d CMD=%d ST=0x%04X OT=%s OH=%s"
         % (seq, cmd_count, eps.EPS_GetBoardStatus(), ot, oh)]
    for code, label, scale in BUS:
        p.append("%s=%s" % (label, read_scaled(code, scale, "%.2f")))
    for code, label in TEMP:
        p.append("%s=%s" % (label, read_temp(code)))
    for ch, vs, is_ in PDM:
        vcode = VSW1 + 16 * (ch - 1)
        p.append("P%dV=%s" % (ch, read_scaled(vcode, vs, "%.2f")))
        p.append("P%dI=%s" % (ch, read_scaled(vcode + 4, is_, "%.3f")))
    p.append("BOR=%d" % eps.EPS_GetNumberOfBrownOutReset())
    p.append("AR=%d" % eps.EPS_GetNumberOfAutomaticReset())
    p.append("MR=%d" % eps.EPS_GetNumberOfManuelReset())
    p.append("CWR=%d" % eps.EPS_GetNumberOfCommWatchdogReset())
    return " ".join(p).encode("ascii")


def send_frame(payload):
    for off in range(0, len(payload), FRAME_MAX):
        chunk = payload[off:off + FRAME_MAX]
        buf = (C.c_ubyte * len(chunk)).from_buffer_copy(chunk)
        if TX_ENABLE:
            rem = C.c_ubyte(0)
            rc = txu.TXU_TrsSendFrameOverride(TO_CS, FROM_CS, buf,
                                              len(chunk), C.byref(rem))
            if rc != 0:
                return -1
        else:
            try:
                text = chunk.decode("ascii")
            except UnicodeDecodeError:
                text = chunk.hex()   # 이미지 프레임처럼 순수 ASCII가 아닌 경우
            print("[DRY-RUN TX %d B] %s" % (len(chunk), text))
    return 0


def main():
    print("=== EPSBAT TLM beacon  To=ITSDGS-0  From=ITSSAT-0 ===")
    print("(!) RF 송출" if TX_ENABLE else "(dry-run)", "— Ctrl-C 로 중단")
    if eps.EPS_GetVersion() != 0x0001:
        print("EPS board not found (version mismatch).")
        return 1
    if hdc.hdc1080_init(0, 0) != 0:  # 14bit/14bit
        print("(!) HDC1080 init 실패 — OT/OH 는 ERR 로 표기됩니다.")
    if IMG_ENABLE:
        threading.Thread(target=_capture_loop, daemon=True).start()
    seq = 0
    cmd_count = 0
    while _run:
        t0 = time.monotonic()
        cmd_count += drain_rx_command_count()
        if send_frame(build_telemetry(seq, cmd_count)) != 0:
            print("TX error (seq=%d)" % seq)
        if IMG_ENABLE:
            frag = next_image_frame()
            if frag is not None and send_frame(frag) != 0:
                print("TX error (image frag, seq=%d)" % seq)
        seq += 1
        dt = PERIOD_SEC - (time.monotonic() - t0)
        if dt > 0:
            time.sleep(dt)
    print("\nstopped by user.")
    txu.TXU_Close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

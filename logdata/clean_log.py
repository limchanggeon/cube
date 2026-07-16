#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""지상국 RX 원시 로그(rx_decoded.log)를 정제해 텔레메트리 CSV/로그로 만든다.

rx_decoded.log 는 지상국 수신기가 복조한 AX.25 프레임을 한 줄씩(hex+ASCII)
덤프한 것이다. 실제 텔레메트리 페이로드는 프레임 하나(FRAME_MAX=200)를
넘어가서 두 개 프레임으로 쪼개져 도착하므로, 헤더로 프레임 종류를 구분한 뒤
텔레메트리 프레임은 순서대로 이어붙여 원래의 "ITSSAT TLM SEQ=... " 문자열로
복원한다. 이미지 조각·업링크 테스트·노이즈 프레임은 개수만 집계한다.

실행:  python3 clean_log.py [입력로그경로]
출력:  telemetry_clean.csv   — SEQ별 텔레메트리 필드 + 계산된 불쾌지수(DI)
       telemetry_beacon.log  — "[HH:MM:SS] ITSSAT TLM ..." 복원 로그
                                (discomfort_monitor.py 로 바로 tail 가능)
       summary.txt           — 프레임 종류별 집계
"""
import collections
import csv
import os
import re
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_IN = os.path.join(SCRIPT_DIR, "rx_decoded.log")

# AX.25 헤더(16바이트: dest[7]+src[7]+ctrl[1]+pid[1]) — 실측 로그에서 확인한
# 세 가지 프레임 종류의 시그니처.
TLM_HEADER    = bytes.fromhex("92a8a6888ea66092a8a6a682a86103f0")  # ITSSAT-0 → ITSDGS-0 (텔레메트리)
IMG_HEADER    = bytes.fromhex("92a8a68ea6606092a8a68898606103f0")  # 카메라 이미지 조각
UPLINK_HEADER = bytes.fromhex("92a8a6a682a86092a8a6888ea66103f0")  # ITSDGS-0 → ITSSAT-0 (업링크/명령 테스트)

LINE_RE = re.compile(
    r'^\[(?P<time>\d{2}:\d{2}:\d{2})\]\s+len=(?P<len>\d+)\s+'
    r'(?P<hex>(?:[0-9a-fA-F]{2}\s+)+)\|')
COMPLETE_RE = re.compile(r'ITSSAT TLM SEQ=\d+.*?CWR=\d+')

FIELD_ORDER = [
    "SEQ", "CMD", "ST", "OT", "OH", "VB", "IB", "V12", "I12", "V5", "I5",
    "V3", "I3", "T1", "T2", "P1V", "P1I", "P2V", "P2I", "P3V", "P3I",
    "P4V", "P4I", "P5V", "P5I", "P6V", "P6I", "P8V", "P8I", "P9V", "P9I",
    "BOR", "AR", "MR", "CWR",
]


def discomfort_index(temp_c, rh_pct):
    return 0.81 * temp_c + 0.01 * rh_pct * (0.99 * temp_c - 14.3) + 46.3


def parse_fields(t, text):
    kv = dict(re.findall(r'(\w+)=(\S+)', text))
    rec = {"time": t}
    for k in FIELD_ORDER:
        rec[k] = kv.get(k)
    try:
        rec["DI"] = round(discomfort_index(float(rec["OT"]), float(rec["OH"])), 2)
    except (TypeError, ValueError):
        rec["DI"] = None
    return rec


def clean(path):
    records, tlm_lines = [], []
    stats = collections.Counter()
    buf, buf_time = "", None

    def flush(text, t, partial):
        rec = parse_fields(t, text)
        rec["partial"] = partial
        records.append(rec)
        tlm_lines.append("[%s] %s%s" % (t, text, " (부분수신)" if partial else ""))
        stats["tlm_partial" if partial else "tlm_complete"] += 1

    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.rstrip("\n")
            m = LINE_RE.match(raw)
            if not m:
                if "헤더 오류" in raw:
                    stats["img_header_error"] += 1
                elif "조각" in raw:
                    stats["img_fragment_summary"] += 1
                elif raw.strip():
                    stats["unparsed_line"] += 1
                continue

            t = m.group("time")
            n = int(m.group("len"))
            data = bytes.fromhex(m.group("hex").replace(" ", ""))
            stats["total_frames"] += 1

            if data[:16] == TLM_HEADER:
                stats["tlm_frames"] += 1
                payload = data[16:].decode("ascii", errors="replace")
                if payload.startswith("ITSSAT TLM SEQ="):
                    if buf:  # 이전 레코드가 이어붙기(CWR)까지 못 받고 끊긴 채 새 레코드 시작
                        flush(buf, buf_time, partial=True)
                    buf, buf_time = payload, t
                else:
                    if not buf:
                        stats["tlm_orphan_continuation"] += 1
                        continue
                    buf += payload

                cm = COMPLETE_RE.search(buf)
                if cm:
                    flush(cm.group(0), buf_time, partial=False)
                    rest = buf[cm.end():]
                    buf, buf_time = (rest, t) if rest.startswith("ITSSAT TLM SEQ=") else ("", None)
            elif data[:16] == IMG_HEADER:
                stats["img_frames"] += 1
            elif data[:16] == UPLINK_HEADER:
                stats["uplink_frames"] += 1
            elif n < 16:
                stats["noise_short_frames"] += 1
            else:
                stats["unknown_frames"] += 1

    if buf:
        flush(buf, buf_time, partial=True)
    return records, tlm_lines, stats


def write_csv(path, records):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time"] + FIELD_ORDER + ["DI", "partial"])
        for r in records:
            w.writerow([r["time"]] + [r[k] for k in FIELD_ORDER]
                       + [r["DI"], "Y" if r["partial"] else ""])


def write_beacon_log(path, tlm_lines):
    with open(path, "w") as f:
        for line in tlm_lines:
            f.write(line + "\n")


def write_summary(path, records, stats):
    lines = ["=== rx_decoded.log 정제 요약 ===", ""]
    lines.append("총 프레임: %d" % stats["total_frames"])
    lines.append("  텔레메트리 프레임: %d개 → 완전 복원 %d개 + 부분 복원 %d개 = %d개"
                  % (stats["tlm_frames"], stats["tlm_complete"],
                     stats["tlm_partial"], len(records)))
    if stats["tlm_orphan_continuation"]:
        lines.append("  이어붙이기 프레임만 단독 도착(시작 프레임 유실, 복구 불가): %d"
                      % stats["tlm_orphan_continuation"])
    lines.append("  이미지 조각 프레임: %d개 수신 / 헤더 오류 %d회 / 조각 요약 로그 %d줄"
                  % (stats["img_frames"], stats["img_header_error"],
                     stats["img_fragment_summary"]))
    lines.append("  업링크(지상국→위성 명령 추정) 프레임: %d" % stats["uplink_frames"])
    lines.append("  노이즈(16바이트 미만) 프레임: %d" % stats["noise_short_frames"])
    if stats["unknown_frames"]:
        lines.append("  알 수 없는 헤더 프레임: %d (수동 확인 필요)" % stats["unknown_frames"])
    if stats["unparsed_line"]:
        lines.append("  파싱 안 된 줄: %d" % stats["unparsed_line"])
    lines.append("")
    if records:
        seqs = [r["SEQ"] for r in records if r["SEQ"] is not None]
        lines.append("SEQ 범위: %s ~ %s (수신 성공 %d개 — 사이 결번은 손실된 프레임)"
                      % (seqs[0], seqs[-1], len(seqs)))
        dis = [r["DI"] for r in records if r["DI"] is not None]
        if dis:
            lines.append("불쾌지수 DI: 최소 %.1f / 최대 %.1f / 평균 %.1f"
                          % (min(dis), max(dis), sum(dis) / len(dis)))
    text = "\n".join(lines) + "\n"
    with open(path, "w") as f:
        f.write(text)
    return text


def main():
    in_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_IN
    out_dir = os.path.dirname(os.path.abspath(in_path))

    records, tlm_lines, stats = clean(in_path)
    write_csv(os.path.join(out_dir, "telemetry_clean.csv"), records)
    write_beacon_log(os.path.join(out_dir, "telemetry_beacon.log"), tlm_lines)
    summary = write_summary(os.path.join(out_dir, "summary.txt"), records, stats)
    print(summary)


if __name__ == "__main__":
    main()

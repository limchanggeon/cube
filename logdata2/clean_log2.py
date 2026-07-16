#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""6조_2.txt(지상국 TNC 모니터 로그)를 정제해 텔레메트리 CSV/로그로 만든다.

이 로그는 logdata/rx_decoded.log와 달리 TNC가 AX.25 헤더를 이미 해석해
"Frame received FROM: ... TO: ... FCS: ... RSSI: ..." 한 줄로 보여주고,
바로 다음 줄에 INFO(페이로드)만 hex로 덤프한다. 텔레메트리 페이로드는
FRAME_MAX 길이를 넘어가서 두 프레임(SEQ=... 시작 프레임 + 이어붙는 프레임)
으로 쪼개져 오므로 순서대로 이어붙여 복원한다. 카메라 이미지 비콘(IMG2
매직)도 조각을 모아 PNG로 재조립한다.

실행:  python3 clean_log2.py [입력로그경로]
출력:  telemetry_clean.csv   — SEQ별 텔레메트리 필드 + RSSI + 계산된 불쾌지수(DI)
       telemetry_beacon.log  — "[HH:MM:SS] ITSSAT TLM ..." 복원 로그
       images/img_HHMMSS_*.png — 카메라 이미지 비콘(IMG2) 복원 결과(부분 포함)
       summary.txt           — 프레임 종류별 집계 및 해석
"""
import collections
import csv
import os
import re
import struct
import sys
import zlib

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_IN = os.path.join(SCRIPT_DIR, "6조_2.txt")

IMG2_MAGIC = b"IMG2"
IMG2_CHUNK = 192

BLOCK_RE = re.compile(
    r'(?:\[(?P<time>[^\]]*?(\d{2}:\d{2}:\d{2})[^\]]*)\]\s*\n)?'
    r'Frame received FROM:\s*(?P<fromcs>\S+)\s+TO:\s*(?P<tocs>\S+)\s+'
    r'FCS:\s*(?P<fcs>\S+)\s+RSSI:\s*(?P<rssi>-?[\d.]+)\s*dBm\s*\n'
    r'(?P<hex>(?: [0-9A-Fa-f]{2})+)\s*\n'
)

COMPLETE_RE = re.compile(r'ITSSAT TLM SEQ=\d+.*?CWR=\d+')

FIELD_ORDER = [
    "SEQ", "CMD", "ST", "OT", "OH", "VB", "IB", "V12", "I12", "V5", "I5",
    "V3", "I3", "T1", "T2", "P1V", "P1I", "P2V", "P2I", "P3V", "P3I",
    "P4V", "P4I", "P5V", "P5I", "P6V", "P6I", "P8V", "P8I", "P9V", "P9I",
    "BOR", "AR", "MR", "CWR",
]


def discomfort_index(temp_c, rh_pct):
    return 0.81 * temp_c + 0.01 * rh_pct * (0.99 * temp_c - 14.3) + 46.3


def parse_fields(t, rssi, text):
    kv = dict(re.findall(r'(\w+)=(\S+)', text))
    rec = {"time": t, "rssi": rssi}
    for k in FIELD_ORDER:
        rec[k] = kv.get(k)
    try:
        rec["DI"] = round(discomfort_index(float(rec["OT"]), float(rec["OH"])), 2)
    except (TypeError, ValueError):
        rec["DI"] = None
    return rec


def finalize_capture(cap):
    width, height, total = cap["width"], cap["height"], cap["total"]
    buf = bytearray(width * height)
    for idx, data in cap["frags"].items():
        off = idx * IMG2_CHUNK
        buf[off:off + len(data)] = data
    return {
        "start": cap["start"], "end": cap["end"], "width": width, "height": height,
        "total": total, "received": len(cap["frags"]),
        "complete": len(cap["frags"]) == total, "data": bytes(buf),
    }


def write_png_gray(path, width, height, data):
    def chunk(tag, payload):
        c = tag + payload
        return struct.pack(">I", len(payload)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)

    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(data[y * width:(y + 1) * width])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


def hms(full_time):
    if not full_time:
        return "??:??:??"
    m = re.search(r'(\d{2}:\d{2}:\d{2})', full_time)
    return m.group(1) if m else full_time


def clean(path):
    text = open(path, encoding="utf-8", errors="replace").read()
    records, tlm_lines, images = [], [], []
    stats = collections.Counter()
    buf, buf_time, buf_rssi = "", None, None
    cap = None
    last_time = None

    def flush(t, rssi, text_, partial):
        rec = parse_fields(hms(t), rssi, text_)
        rec["partial"] = partial
        records.append(rec)
        tlm_lines.append("[%s] %s%s" % (hms(t), text_, " (부분수신)" if partial else ""))
        stats["tlm_partial" if partial else "tlm_complete"] += 1

    def flush_capture():
        nonlocal cap
        if cap and cap["frags"]:
            images.append(finalize_capture(cap))
            stats["img2_complete" if images[-1]["complete"] else "img2_partial"] += 1
        cap = None

    for m in BLOCK_RE.finditer(text):
        t = m.group("time") or last_time
        last_time = t or last_time
        rssi = float(m.group("rssi"))
        fcs = m.group("fcs")
        data = bytes.fromhex(m.group("hex").replace(" ", ""))
        stats["total_frames"] += 1
        stats["rssi_sum"] += rssi
        stats["rssi_min"] = min(stats.get("rssi_min", rssi), rssi)
        stats["rssi_max"] = max(stats.get("rssi_max", rssi), rssi)
        if fcs != "GOOD":
            stats["fcs_bad"] += 1
            continue

        if data[:4] == IMG2_MAGIC and len(data) >= 8:
            stats["img2_frames"] += 1
            width, height, total, idx = data[4], data[5], data[6], data[7]
            chunk_data = data[8:]
            if (idx == 0 or cap is None or cap["total"] != total
                    or cap["width"] != width or cap["height"] != height):
                flush_capture()
                cap = {"start": hms(t), "end": hms(t), "width": width, "height": height,
                       "total": total, "frags": {}}
            cap["frags"][idx] = chunk_data
            cap["end"] = hms(t)
            continue

        stats["tlm_frames"] += 1
        payload = data.decode("ascii", errors="replace")
        if payload.startswith("ITSSAT TLM SEQ="):
            if buf:
                flush(buf_time, buf_rssi, buf, partial=True)
            buf, buf_time, buf_rssi = payload, t, rssi
        else:
            if not buf:
                stats["tlm_orphan_continuation"] += 1
                continue
            buf += payload

        cm = COMPLETE_RE.search(buf)
        if cm:
            flush(buf_time, buf_rssi, cm.group(0), partial=False)
            rest = buf[cm.end():]
            buf, buf_time, buf_rssi = (rest, t, rssi) if rest.startswith("ITSSAT TLM SEQ=") else ("", None, None)

    if buf:
        flush(buf_time, buf_rssi, buf, partial=True)
    flush_capture()
    return records, tlm_lines, images, stats


def write_csv(path, records):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time"] + FIELD_ORDER + ["RSSI", "DI", "partial"])
        for r in records:
            w.writerow([r["time"]] + [r[k] for k in FIELD_ORDER]
                       + [r["rssi"], r["DI"], "Y" if r["partial"] else ""])


def write_beacon_log(path, tlm_lines):
    with open(path, "w") as f:
        for line in tlm_lines:
            f.write(line + "\n")


def write_summary(path, records, images, stats):
    lines = ["=== 6조_2.txt 정제 요약 ===", ""]
    lines.append("총 프레임: %d (FCS 오류 %d)" % (stats["total_frames"], stats["fcs_bad"]))
    if stats["total_frames"]:
        avg_rssi = stats["rssi_sum"] / stats["total_frames"]
        lines.append("RSSI: 최소 %.1f / 최대 %.1f / 평균 %.1f dBm"
                      % (stats["rssi_min"], stats["rssi_max"], avg_rssi))
    lines.append("  텔레메트리 프레임: %d개 → 완전 복원 %d개 + 부분 복원 %d개 = %d개"
                  % (stats["tlm_frames"], stats["tlm_complete"],
                     stats["tlm_partial"], len(records)))
    if stats["tlm_orphan_continuation"]:
        lines.append("  이어붙이기 프레임만 단독 도착(시작 프레임 유실, 복구 불가): %d"
                      % stats["tlm_orphan_continuation"])
    if stats["img2_frames"]:
        lines.append("  이미지(IMG2) 프레임: %d개 → 캡처 시도 %d회 (완전 %d / 부분 %d)"
                      % (stats["img2_frames"], len(images),
                         stats["img2_complete"], stats["img2_partial"]))
        for im in images:
            lines.append("    [%s~%s] %dx%d, %d/%d 조각 수신 (%s)"
                          % (im["start"], im["end"], im["width"], im["height"],
                             im["received"], im["total"],
                             "완전" if im["complete"] else "부분"))
    lines.append("")
    if records:
        seqs = [int(r["SEQ"]) for r in records if r["SEQ"] is not None]
        lines.append("SEQ 범위: %s ~ %s (수신 성공 %d개)" % (seqs[0], seqs[-1], len(seqs)))
        if len(seqs) >= 2:
            span = seqs[-1] - seqs[0] + 1
            missing = span - len(set(seqs))
            lines.append("  이론상 SEQ 구간 내 프레임 수 %d개 중 결번(손실 추정) %d개" % (span, missing))
        dis = [r["DI"] for r in records if r["DI"] is not None]
        if dis:
            lines.append("불쾌지수 DI: 최소 %.1f / 최대 %.1f / 평균 %.1f"
                          % (min(dis), max(dis), sum(dis) / len(dis)))
        vbs = [float(r["VB"]) for r in records if r["VB"] is not None]
        if vbs:
            lines.append("배터리전압 VB: 최소 %.2f / 최대 %.2f / 평균 %.2f V"
                          % (min(vbs), max(vbs), sum(vbs) / len(vbs)))
    text = "\n".join(lines) + "\n"
    with open(path, "w") as f:
        f.write(text)
    return text


def main():
    in_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_IN
    out_dir = os.path.dirname(os.path.abspath(in_path))

    records, tlm_lines, images, stats = clean(in_path)
    write_csv(os.path.join(out_dir, "telemetry_clean.csv"), records)
    write_beacon_log(os.path.join(out_dir, "telemetry_beacon.log"), tlm_lines)

    if images:
        img_dir = os.path.join(out_dir, "images")
        os.makedirs(img_dir, exist_ok=True)
        for im in images:
            name = "img_%s_%dx%d_%dof%d%s.png" % (
                im["start"].replace(":", ""), im["width"], im["height"],
                im["received"], im["total"], "" if im["complete"] else "_partial")
            write_png_gray(os.path.join(img_dir, name), im["width"], im["height"], im["data"])

    summary = write_summary(os.path.join(out_dir, "summary.txt"), records, images, stats)
    print(summary)


if __name__ == "__main__":
    main()

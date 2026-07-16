#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CubeSat 불쾌지수(DI) 모니터 — 비콘 수신 로그(.log/.txt) 파일을 감시(tail)하여
OBC 온습도(OT/OH 또는 T/H)로 불쾌지수를 계산·표시하는 GUI.

cubesat_monitor.py 와 달리 Pi에 SSH로 붙지 않는다. 지상국이 수신해 남기는
로그 파일을 그대로 따라 읽는다(tail -f) — 실시간 SSH 텔레메트리가 아니라
비콘 수신 기록에서 값을 가져온다.

실행:  python3 discomfort_monitor.py [로그파일경로]
종료:  창 닫기

불쾌지수 공식
  DI = 0.81 × 기온 + 0.01 × 상대습도 × (0.99 × 기온 - 14.3) + 46.3
  (기온 ℃, 상대습도 %)

기준표
  68 미만        쾌적    대부분 쾌적하게 느끼는 구간
  68 ~ 75 미만   주의    일부 사람이 불쾌감을 느끼기 시작
  75 ~ 80 미만   불쾌    많은 사람이 덥고 습하다고 느끼는 구간
  80 이상        매우 불쾌  대부분 불쾌감을 느끼는 구간
"""
import collections
import csv
import datetime
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog

# macOS 기본 Tk 8.5는 색상 렌더링이 깨진다(흰 배경) — 최신 Tk가 있는
# Homebrew Python으로 자동 재실행한다.
if tk.TkVersion < 8.6 and not os.environ.get("_CSMON_REEXEC"):
    for cand in ("/opt/homebrew/bin/python3.13", "/opt/homebrew/bin/python3.12",
                 "/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        if os.path.exists(cand):
            os.environ["_CSMON_REEXEC"] = "1"
            os.execv(cand, [cand] + sys.argv)
    print("경고: Tk %.1f는 macOS에서 색상이 깨질 수 있습니다. "
          "brew install python-tk 후 다시 실행하세요." % tk.TkVersion)

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_LOG_PATH = os.path.join(PROJECT_DIR, "practice_results", "beacon_log.txt")
CSV_DIR = os.path.join(PROJECT_DIR, "practice_results")
CHART_WINDOW_SEC = 600     # 그래프 표시 구간: 최근 10분
STALE_SEC = 30             # 이 시간 이상 새 줄이 없으면 "끊김" 취급

# ── 다크 팔레트 (cubesat_monitor.py 와 동일 — 테마 유지) ─────────────────
PAGE      = "#0d0d0d"
SURFACE   = "#1a1a19"
INK       = "#ffffff"
INK2      = "#c3c2b7"
MUTED     = "#898781"
GRID      = "#2c2c2a"
BASELINE  = "#383835"
SERIES1   = "#3987e5"
GOOD      = "#0ca30c"
WARNING   = "#fab219"
ALERT     = "#e8590c"   # '불쾌' 단계 전용 — WARNING(주의)과 CRITICAL(매우 불쾌) 사이
CRITICAL  = "#d03b3b"

DI_LEVELS = [   # (미만 기준값, 라벨, 색)
    (68.0, "쾌적", GOOD),
    (75.0, "주의", WARNING),
    (80.0, "불쾌", ALERT),
    (float("inf"), "매우 불쾌", CRITICAL),
]
DI_TABLE_ROWS = [
    ("68 미만", "쾌적", GOOD, "대부분 쾌적하게 느끼는 구간"),
    ("68 ~ 75 미만", "주의", WARNING, "일부 사람이 불쾌감을 느끼기 시작"),
    ("75 ~ 80 미만", "불쾌", ALERT, "많은 사람이 덥고 습하다고 느끼는 구간"),
    ("80 이상", "매우 불쾌", CRITICAL, "대부분 불쾌감을 느끼는 구간"),
]

# 비콘 프레임 KEY=VALUE 파서 — 실습④ 정식 포맷(OT=/OH=)과 실습③ 약식
# 포맷(T=/H=)을 모두 지원한다. HDC1080 판독 실패 시 값이 "ERR"로 찍히므로
# 숫자가 아니면 자연히 매칭되지 않아 None 처리된다.
TEMP_RE = re.compile(r'\bOT=(-?\d+(?:\.\d+)?)|\bT=(-?\d+(?:\.\d+)?)')
HUMI_RE = re.compile(r'\bOH=(-?\d+(?:\.\d+)?)|\bH=(-?\d+(?:\.\d+)?)')
SEQ_RE  = re.compile(r'\bSEQ=(\d+)')
VB_RE   = re.compile(r'\bVB=(-?\d+(?:\.\d+)?)')


def fmt(v, pattern="%.2f", none="--"):
    return none if v is None else pattern % v


def _match_float(rx, line):
    m = rx.search(line)
    if not m:
        return None
    g = m.group(1) if m.group(1) is not None else m.group(2)
    return float(g) if g is not None else None


def _match_int(rx, line):
    m = rx.search(line)
    return int(m.group(1)) if m else None


def discomfort_index(temp_c, rh_pct):
    return 0.81 * temp_c + 0.01 * rh_pct * (0.99 * temp_c - 14.3) + 46.3


def di_level(di):
    if di is None:
        return "--", MUTED
    for edge, label, color in DI_LEVELS:
        if di < edge:
            return label, color
    return DI_LEVELS[-1][1], DI_LEVELS[-1][2]


def parse_line(line):
    temp = _match_float(TEMP_RE, line)
    humi = _match_float(HUMI_RE, line)
    di = discomfort_index(temp, humi) if (temp is not None and humi is not None) else None
    return {
        "type": "tlm",
        "ts": time.time(),
        "raw": line,
        "temp": temp,
        "humi": humi,
        "di": di,
        "seq": _match_int(SEQ_RE, line),
        "vbat": _match_float(VB_RE, line),
    }


class LogTail:
    """로그 파일을 tail -f 방식으로 감시해 파싱된 텔레메트리를 큐에 넣는다."""

    def __init__(self, out_queue):
        self.q = out_queue
        self.path = None
        self._stop_flag = threading.Event()
        self._thread = None

    def start(self, path):
        self.stop()
        self.path = path
        self._stop_flag.clear()
        self._thread = threading.Thread(target=self._run, args=(path,), daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_flag.set()
        if self._thread:
            self._thread.join(timeout=1)
        self._thread = None

    def _run(self, path):
        if not os.path.exists(path):
            self.q.put({"type": "link", "state": "error",
                        "msg": "파일이 없습니다: %s" % path})
            return
        self.q.put({"type": "link", "state": "connected", "msg": path})
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:                       # 기존 내용 먼저 재생
                    self._emit(line)
                while not self._stop_flag.is_set():   # 이후 추가되는 줄만 계속 감시
                    line = f.readline()
                    if line:
                        self._emit(line)
                    else:
                        time.sleep(0.5)
        except OSError as e:
            self.q.put({"type": "link", "state": "error", "msg": str(e)})

    def _emit(self, line):
        line = line.rstrip("\n")
        if line.strip():
            self.q.put(parse_line(line))


class App:
    def __init__(self, root, log_path):
        self.root = root
        root.title("CubeSat 불쾌지수 모니터")
        root.configure(bg=PAGE)
        root.geometry("1100x760")
        root.minsize(980, 660)

        base = tkfont.nametofont("TkDefaultFont").actual()["family"]
        self.f_small = (base, 11)
        self.f_body  = (base, 13)
        self.f_bold  = (base, 13, "bold")
        self.f_title = (base, 15, "bold")
        self.f_hero  = (base, 44, "bold")

        self.q = queue.Queue()
        self.tail = LogTail(self.q)
        self.samples = collections.deque()   # (ts, di)
        self.last = {}
        self.last_rx_ts = None
        self.hover_xy = None
        self.csv_writer = None
        self.csv_file = None

        self._build_ui()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.set_log_path(log_path)
        root.after(100, self._poll)
        root.after(1000, self._tick)

    # ── UI 구성 ──────────────────────────────────────────────────────
    def _card(self, parent, **kw):
        return tk.Frame(parent, bg=SURFACE, highlightthickness=1,
                        highlightbackground=GRID, **kw)

    def _btn(self, parent, text, command, fg=INK, bg=GRID):
        b = tk.Label(parent, text=text, font=self.f_small, fg=fg, bg=bg,
                     padx=10, pady=3, cursor="pointinghand")
        b.bind("<Button-1>", lambda _e: command())
        return b

    def _build_ui(self):
        # 헤더
        head = tk.Frame(self.root, bg=PAGE)
        head.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(head, text="CubeSat 불쾌지수 모니터", font=self.f_title,
                 fg=INK, bg=PAGE).pack(side="left")
        self.lb_link = tk.Label(head, text="● 대기 중", font=self.f_body,
                                fg=WARNING, bg=PAGE)
        self.lb_link.pack(side="left", padx=16)
        self.lb_path = tk.Label(head, text="", font=self.f_small,
                                fg=MUTED, bg=PAGE)
        self.lb_path.pack(side="left")
        self._btn(head, "파일 선택", self.choose_file).pack(side="right")
        self._btn(head, "다시 감시", self.rewatch).pack(side="right", padx=8)
        self.bt_csv = self._btn(head, "CSV 기록 시작", self.toggle_csv)
        self.bt_csv.pack(side="right", padx=8)

        # 스탯 타일 행
        tiles = tk.Frame(self.root, bg=PAGE)
        tiles.pack(fill="x", padx=14, pady=6)
        self._hero_tile(tiles)
        self.tile_widgets = {}
        for key, title, unit in [("temp", "OBC 온도", "°C"),
                                 ("humi", "OBC 습도", "%"),
                                 ("seq", "수신 SEQ", ""),
                                 ("age", "마지막 수신", "")]:
            self._stat_tile(tiles, key, title, unit)

        # 중단: 그래프 + 우측 패널
        mid = tk.Frame(self.root, bg=PAGE)
        mid.pack(fill="both", expand=True, padx=14, pady=6)
        mid.columnconfigure(0, weight=3)
        mid.columnconfigure(1, weight=0)
        mid.rowconfigure(0, weight=1)

        chart_card = self._card(mid)
        chart_card.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        tk.Label(chart_card, text="불쾌지수(DI) — 최근 10분",
                 font=self.f_bold, fg=INK, bg=SURFACE, anchor="w"
                 ).pack(fill="x", padx=12, pady=(10, 0))
        self.canvas = tk.Canvas(chart_card, bg=SURFACE, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=6, pady=6)
        self.canvas.bind("<Motion>", self._on_hover)
        self.canvas.bind("<Leave>", lambda _e: self._set_hover(None))
        self.canvas.bind("<Configure>", lambda _e: self.redraw_chart())

        right = tk.Frame(mid, bg=PAGE, width=380)
        right.grid(row=0, column=1, sticky="nsew")
        right.pack_propagate(False)

        # 불쾌지수 기준표
        table = self._card(right)
        table.pack(fill="x", pady=(0, 10))
        tk.Label(table, text="불쾌지수 기준표", font=self.f_bold, fg=INK,
                 bg=SURFACE, anchor="w").grid(row=0, column=0, columnspan=3,
                                              sticky="w", padx=12, pady=(10, 6))
        for r, (rng, label, color, desc) in enumerate(DI_TABLE_ROWS, start=1):
            tk.Label(table, text="●", font=self.f_body, fg=color,
                     bg=SURFACE).grid(row=r, column=0, sticky="w", padx=(12, 2), pady=3)
            tk.Label(table, text=rng, font=self.f_body, fg=INK,
                     bg=SURFACE, anchor="w", width=11
                     ).grid(row=r, column=1, sticky="w", pady=3)
            tk.Label(table, text=label, font=self.f_bold, fg=color,
                     bg=SURFACE, anchor="w").grid(row=r, column=2, sticky="w",
                                                  padx=(4, 12), pady=3)
        for r, (_rng, _label, _color, desc) in enumerate(DI_TABLE_ROWS, start=1):
            tk.Label(table, text=desc, font=self.f_small, fg=MUTED, bg=SURFACE,
                     anchor="w", wraplength=330, justify="left"
                     ).grid(row=r, column=3, sticky="w", padx=(0, 12), pady=3)
        tk.Frame(table, bg=SURFACE, height=8).grid(row=99, column=0)

        # 수신 원문 로그
        rawc = self._card(right)
        rawc.pack(fill="both", expand=True)
        tk.Label(rawc, text="수신 프레임", font=self.f_bold, fg=INK,
                 bg=SURFACE, anchor="w").pack(fill="x", padx=12, pady=(10, 4))
        self.raw_log = tk.Text(rawc, bg=SURFACE, fg=INK2, font=self.f_small,
                               bd=0, highlightthickness=0, state="disabled",
                               padx=12, pady=4, wrap="none")
        self.raw_log.pack(fill="both", expand=True, padx=0, pady=(0, 8))

        # 상태 로그
        logc = self._card(self.root)
        logc.pack(fill="x", padx=14, pady=(0, 12))
        self.log = tk.Text(logc, height=4, bg=SURFACE, fg=INK2,
                           font=self.f_small, bd=0, highlightthickness=0,
                           state="disabled", padx=12, pady=8)
        self.log.pack(fill="x")

    def _hero_tile(self, parent):
        card = self._card(parent)
        card.pack(side="left", fill="x", expand=True, padx=(0, 8))
        tk.Label(card, text="불쾌지수 (DI)", font=self.f_small, fg=MUTED,
                 bg=SURFACE, anchor="w").pack(fill="x", padx=14, pady=(10, 0))
        self.lb_di = tk.Label(card, text="--", font=self.f_hero, fg=INK,
                              bg=SURFACE, anchor="w")
        self.lb_di.pack(fill="x", padx=14)
        self.lb_di_status = tk.Label(card, text="데이터 대기 중",
                                     font=self.f_bold, fg=MUTED, bg=SURFACE,
                                     anchor="w")
        self.lb_di_status.pack(fill="x", padx=14, pady=(0, 10))

    def _stat_tile(self, parent, key, title, unit):
        card = self._card(parent)
        card.pack(side="left", fill="both", expand=True, padx=(0, 8))
        tk.Label(card, text=title, font=self.f_small, fg=MUTED, bg=SURFACE,
                 anchor="w").pack(fill="x", padx=14, pady=(10, 0))
        val = tk.Label(card, text="--", font=(self.f_hero[0], 24, "bold"),
                       fg=INK, bg=SURFACE, anchor="w")
        val.pack(fill="x", padx=14)
        tk.Label(card, text=unit, font=self.f_small, fg=MUTED, bg=SURFACE,
                 anchor="w").pack(fill="x", padx=14, pady=(0, 10))
        self.tile_widgets[key] = val

    # ── 동작 ─────────────────────────────────────────────────────────
    def log_msg(self, msg):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", "[%s] %s\n" % (ts, msg))
        self.log.see("end")
        self.log.configure(state="disabled")

    def append_raw(self, line):
        self.raw_log.configure(state="normal")
        self.raw_log.insert("end", line + "\n")
        # 오래된 줄은 잘라내어 위젯이 무한정 커지지 않게 한다
        n = int(self.raw_log.index("end-1c").split(".")[0])
        if n > 300:
            self.raw_log.delete("1.0", "%d.0" % (n - 300))
        self.raw_log.see("end")
        self.raw_log.configure(state="disabled")

    def set_log_path(self, path):
        self.lb_path.configure(text=path)
        self.log_msg("로그 파일 감시 시작: %s" % path)
        self.tail.start(path)

    def choose_file(self):
        path = filedialog.askopenfilename(
            title="비콘 수신 로그 파일 선택",
            initialdir=os.path.dirname(self.lb_path.cget("text")) or PROJECT_DIR,
            filetypes=[("로그 파일", "*.log *.txt"), ("모든 파일", "*.*")])
        if path:
            self.set_log_path(path)

    def rewatch(self):
        path = self.lb_path.cget("text")
        if path:
            self.set_log_path(path)
        else:
            self.log_msg("먼저 로그 파일을 선택하세요")

    def toggle_csv(self):
        if self.csv_writer is None:
            os.makedirs(CSV_DIR, exist_ok=True)
            name = datetime.datetime.now().strftime("di_log_%Y%m%d_%H%M%S.csv")
            path = os.path.join(CSV_DIR, name)
            self.csv_file = open(path, "w", newline="")
            self.csv_writer = csv.writer(self.csv_file)
            self.csv_writer.writerow(
                ["timestamp", "seq", "obc_temp_C", "obc_humi_pct", "di", "raw"])
            self.bt_csv.configure(text="CSV 기록 중지", fg=PAGE, bg=WARNING)
            self.log_msg("CSV 기록 시작: %s" % os.path.basename(path))
        else:
            self.csv_file.close()
            self.csv_writer = None
            self.csv_file = None
            self.bt_csv.configure(text="CSV 기록 시작", fg=INK, bg=GRID)
            self.log_msg("CSV 기록 중지")

    def on_close(self):
        if self.csv_file:
            self.csv_file.close()
        self.tail.stop()
        self.root.destroy()

    # ── 수신 처리 ────────────────────────────────────────────────────
    def _poll(self):
        try:
            while True:
                self._handle(self.q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _tick(self):
        """1초 주기 — 새 텔레메트리 없이도 '마지막 수신' 경과 시간을 갱신."""
        self._update_age_tile()
        self.root.after(1000, self._tick)

    def _handle(self, m):
        t = m.get("type")
        if t == "tlm":
            self._on_tlm(m)
        elif t == "link":
            st = m.get("state")
            if st == "connected":
                self.lb_link.configure(text="● 감시 중", fg=GOOD)
            elif st == "error":
                self.lb_link.configure(text="● 오류", fg=CRITICAL)
                self.log_msg(m.get("msg", ""))

    def _on_tlm(self, m):
        self.last = m
        self.last_rx_ts = m["ts"]
        self.append_raw(m["raw"])

        di = m.get("di")
        self.lb_di.configure(text=fmt(di, "%.1f"))
        label, color = di_level(di)
        if di is None:
            self.lb_di_status.configure(text="온습도 값 없음", fg=MUTED)
        else:
            self.lb_di_status.configure(text=label, fg=color)
            self.lb_di.configure(fg=color)

        self.tile_widgets["temp"].configure(text=fmt(m.get("temp"), "%.1f"))
        self.tile_widgets["humi"].configure(text=fmt(m.get("humi"), "%.0f"))
        self.tile_widgets["seq"].configure(text=fmt(m.get("seq"), "%d"))
        self._update_age_tile()

        if di is not None:
            self.samples.append((m["ts"], di))
            cutoff = m["ts"] - CHART_WINDOW_SEC
            while self.samples and self.samples[0][0] < cutoff:
                self.samples.popleft()
        self.redraw_chart()

        if self.csv_writer:
            self.csv_writer.writerow(
                ["%.3f" % m["ts"], fmt(m.get("seq"), "%d", ""),
                 fmt(m.get("temp"), "%.2f", ""), fmt(m.get("humi"), "%.1f", ""),
                 fmt(di, "%.2f", ""), m["raw"]])
            self.csv_file.flush()

    def _update_age_tile(self):
        w = self.tile_widgets["age"]
        if self.last_rx_ts is None:
            w.configure(text="--", fg=INK)
            return
        age = time.time() - self.last_rx_ts
        w.configure(text="%d초 전" % age if age < 60 else "%d분 전" % (age // 60),
                    fg=CRITICAL if age > STALE_SEC else INK)
        if age > STALE_SEC and self.lb_link.cget("text") == "● 감시 중":
            self.lb_link.configure(text="● 수신 끊김?", fg=WARNING)

    # ── 그래프 ───────────────────────────────────────────────────────
    def _chart_geometry(self):
        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        return 40, 10, w - 14, h - 26

    def _chart_scales(self):
        now = self.samples[-1][0] if self.samples else time.time()
        t_min, t_max = now - CHART_WINDOW_SEC, now
        vals = [v for _, v in self.samples]
        lo = min(vals + [65.0]) - 2
        hi = max(vals + [70.0]) + 2
        return t_min, t_max, lo, hi

    def redraw_chart(self):
        cv = self.canvas
        cv.delete("all")
        x0, y0, x1, y1 = self._chart_geometry()
        if x1 - x0 < 50 or y1 - y0 < 50:
            return
        t_min, t_max, lo, hi = self._chart_scales()

        def X(t):
            return x0 + (t - t_min) / (t_max - t_min) * (x1 - x0)

        def Y(v):
            return y1 - (v - lo) / (hi - lo) * (y1 - y0)

        step = 5.0
        v = lo - (lo % step) + step
        while v < hi:
            cv.create_line(x0, Y(v), x1, Y(v), fill=GRID)
            cv.create_text(x0 - 6, Y(v), text="%d" % v, anchor="e",
                           fill=MUTED, font=self.f_small)
            v += step
        t = t_max - (t_max % 60)
        while t > t_min:
            cv.create_line(X(t), y0, X(t), y1, fill=GRID)
            cv.create_text(X(t), y1 + 12,
                           text=time.strftime("%H:%M", time.localtime(t)),
                           fill=MUTED, font=self.f_small)
            t -= 60
        cv.create_line(x0, y1, x1, y1, fill=BASELINE)

        # 기준선 (68/75/80) — 기준표와 동일한 색으로 병기
        for edge, color in ((68.0, WARNING), (75.0, ALERT), (80.0, CRITICAL)):
            if lo <= edge <= hi:
                ye = Y(edge)
                cv.create_line(x0, ye, x1, ye, fill=color, dash=(4, 4))
                cv.create_text(x1 - 4, ye - 9, text="%g" % edge, anchor="e",
                               fill=color, font=self.f_small)

        pts = [(X(t_), Y(v_)) for t_, v_ in self.samples]
        if len(pts) >= 2:
            cv.create_line(*[c for p in pts for c in p], fill=SERIES1, width=2)
        elif len(pts) == 1:
            cv.create_oval(pts[0][0] - 3, pts[0][1] - 3,
                           pts[0][0] + 3, pts[0][1] + 3, fill=SERIES1, outline="")

        if pts:
            lx, ly = pts[-1]
            cv.create_oval(lx - 3, ly - 3, lx + 3, ly + 3,
                           fill=SERIES1, outline=SURFACE, width=2)
            cv.create_text(min(lx + 6, x1 - 4), ly - 12,
                           text="%.1f" % self.samples[-1][1], anchor="e",
                           fill=INK, font=self.f_small)

        if self.hover_xy and self.samples:
            hx = self.hover_xy[0]
            tt = t_min + (hx - x0) / (x1 - x0) * (t_max - t_min)
            near = min(self.samples, key=lambda s: abs(s[0] - tt))
            nx, ny = X(near[0]), Y(near[1])
            if x0 <= nx <= x1:
                cv.create_line(nx, y0, nx, y1, fill=BASELINE)
                cv.create_oval(nx - 4, ny - 4, nx + 4, ny + 4,
                               outline=SURFACE, width=2, fill=SERIES1)
                label = "%s   DI %.1f" % (
                    time.strftime("%H:%M:%S", time.localtime(near[0])), near[1])
                tw = 130
                bx = min(max(nx + 10, x0), x1 - tw)
                cv.create_rectangle(bx, y0 + 4, bx + tw, y0 + 26,
                                    fill=PAGE, outline=GRID)
                cv.create_text(bx + tw / 2, y0 + 15, text=label,
                               fill=INK, font=self.f_small)

    def _set_hover(self, xy):
        self.hover_xy = xy
        self.redraw_chart()

    def _on_hover(self, e):
        self._set_hover((e.x, e.y))


if __name__ == "__main__":
    log_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_LOG_PATH
    root = tk.Tk()
    App(root, log_path)
    root.mainloop()

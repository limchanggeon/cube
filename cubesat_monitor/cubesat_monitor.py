#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CubeSat EPS 모니터 — SSH로 OBC(라즈베리파이)의 eps_agent.py와 대화하는 GUI.

실행:  python3 cubesat_monitor.py
종료:  창 닫기 (에이전트도 함께 종료됨)

기능
  - 배터리 전압 실시간 그래프 (최근 5분, 7.0V 기준선, 마우스 오버로 값 확인)
  - 전원 버스 4레일 전압/전류, 보드·OBC 온습도
  - PDM 채널 8개 상태 표시 + ON/OFF 제어
  - CSV 기록 (practice_results/ 폴더에 저장)
"""
import collections
import csv
import datetime
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont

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

HOST      = "ITSDL@192.168.2.36"
AGENT_DIR = "~/practice_build"
CSV_DIR   = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "practice_results")
VBAT_MIN_OK = 7.0          # 실습 판정 기준 (S45)
CHART_WINDOW_SEC = 300     # 그래프 표시 구간: 최근 5분

# ── 다크 팔레트 (dataviz 레퍼런스, dark mode) ────────────────────────────
PAGE      = "#0d0d0d"   # 페이지 배경
SURFACE   = "#1a1a19"   # 카드/차트 표면
INK       = "#ffffff"   # 주 텍스트
INK2      = "#c3c2b7"   # 보조 텍스트
MUTED     = "#898781"   # 축·라벨
GRID      = "#2c2c2a"   # 그리드 헤어라인
BASELINE  = "#383835"   # 축선
SERIES1   = "#3987e5"   # 시리즈 1 (파랑)
GOOD      = "#0ca30c"
WARNING   = "#fab219"
CRITICAL  = "#d03b3b"

RAIL_ROWS = [  # (표시명, 전압 key, 전류 key)
    ("12V 버스",  "v_12v", "i_12v"),
    ("BAT 버스",  "v_bat", "i_bat"),
    ("5V 버스",   "v_5v",  "i_5v"),
    ("3.3V 버스", "v_3v3", "i_3v3"),
]
PDM_CHANNELS = [(1, "12V"), (2, "12V"), (3, "BAT"), (4, "BAT"),
                (5, "5V"), (6, "5V"), (8, "3V3"), (9, "3V3")]


def fmt(v, pattern="%.2f", none="--"):
    return none if v is None else pattern % v


class AgentLink:
    """SSH 파이프로 Pi의 eps_agent.py와 JSON 라인 프로토콜로 통신."""

    def __init__(self, out_queue):
        self.q = out_queue
        self.proc = None

    def start(self):
        self.stop()
        try:
            self.proc = subprocess.Popen(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                 HOST, "cd %s && python3 -u eps_agent.py" % AGENT_DIR],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1)
        except OSError as e:
            self.q.put({"type": "link", "state": "error", "msg": str(e)})
            return
        self.q.put({"type": "link", "state": "connecting"})
        threading.Thread(target=self._reader, args=(self.proc,),
                         daemon=True).start()

    def _reader(self, proc):
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self.q.put(json.loads(line))
            except ValueError:
                self.q.put({"type": "log", "msg": line})
        self.q.put({"type": "link", "state": "closed"})

    def send(self, obj):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write(json.dumps(obj) + "\n")
                self.proc.stdin.flush()
                return True
            except OSError:
                pass
        return False

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.send({"cmd": "quit"})
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
        self.proc = None


class App:
    def __init__(self, root):
        self.root = root
        root.title("CubeSat EPS 모니터 — %s" % HOST)
        root.configure(bg=PAGE)
        root.geometry("1180x780")
        root.minsize(1020, 700)

        base = tkfont.nametofont("TkDefaultFont").actual()["family"]
        self.f_small = (base, 11)
        self.f_body  = (base, 13)
        self.f_bold  = (base, 13, "bold")
        self.f_title = (base, 15, "bold")
        self.f_hero  = (base, 40, "bold")

        self.q = queue.Queue()
        self.link = AgentLink(self.q)
        self.samples = collections.deque()   # (ts, vbat)
        self.last = {}
        self.hover_xy = None
        self.csv_writer = None
        self.csv_file = None

        self._build_ui()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.link.start()
        root.after(100, self._poll)

    # ── UI 구성 ──────────────────────────────────────────────────────
    def _card(self, parent, **kw):
        f = tk.Frame(parent, bg=SURFACE, highlightthickness=1,
                     highlightbackground=GRID, **kw)
        return f

    def _btn(self, parent, text, command, fg=INK, bg=GRID):
        b = tk.Label(parent, text=text, font=self.f_small, fg=fg, bg=bg,
                     padx=10, pady=3, cursor="pointinghand")
        b.bind("<Button-1>", lambda _e: command())
        return b

    def _build_ui(self):
        # 헤더
        head = tk.Frame(self.root, bg=PAGE)
        head.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(head, text="CubeSat EPS 모니터", font=self.f_title,
                 fg=INK, bg=PAGE).pack(side="left")
        self.lb_link = tk.Label(head, text="● 연결 중…", font=self.f_body,
                                fg=WARNING, bg=PAGE)
        self.lb_link.pack(side="left", padx=16)
        self.lb_board = tk.Label(head, text="", font=self.f_small,
                                 fg=MUTED, bg=PAGE)
        self.lb_board.pack(side="left")
        self._btn(head, "재연결", self.reconnect).pack(side="right")
        self.bt_csv = self._btn(head, "CSV 기록 시작", self.toggle_csv)
        self.bt_csv.pack(side="right", padx=8)

        # 스탯 타일 행
        tiles = tk.Frame(self.root, bg=PAGE)
        tiles.pack(fill="x", padx=14, pady=6)
        self.tile_widgets = {}
        self._hero_tile(tiles)
        for key, title, unit in [("i_bat", "BAT 전류", "A"),
                                 ("tbrd", "보드 온도", "°C"),
                                 ("obc_temp", "OBC 온도", "°C"),
                                 ("obc_humi", "OBC 습도", "%")]:
            self._stat_tile(tiles, key, title, unit)

        # 중단: 그래프 + 우측 패널
        mid = tk.Frame(self.root, bg=PAGE)
        mid.pack(fill="both", expand=True, padx=14, pady=6)
        mid.columnconfigure(0, weight=3)
        mid.columnconfigure(1, weight=0)
        mid.rowconfigure(0, weight=1)

        chart_card = self._card(mid)
        chart_card.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        tk.Label(chart_card, text="배터리 전압 (V) — 최근 5분",
                 font=self.f_bold, fg=INK, bg=SURFACE, anchor="w"
                 ).pack(fill="x", padx=12, pady=(10, 0))
        self.canvas = tk.Canvas(chart_card, bg=SURFACE, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=6, pady=6)
        self.canvas.bind("<Motion>", self._on_hover)
        self.canvas.bind("<Leave>", lambda _e: self._set_hover(None))
        self.canvas.bind("<Configure>", lambda _e: self.redraw_chart())

        right = tk.Frame(mid, bg=PAGE, width=430)
        right.grid(row=0, column=1, sticky="nsew")
        right.pack_propagate(False)

        # 버스 레일 카드
        rails = self._card(right)
        rails.pack(fill="x", pady=(0, 10))
        tk.Label(rails, text="전원 버스", font=self.f_bold, fg=INK,
                 bg=SURFACE, anchor="w").grid(row=0, column=0, columnspan=3,
                                              sticky="w", padx=12, pady=(10, 4))
        self.rail_widgets = {}
        for c, htxt in [(1, "전압"), (2, "전류")]:
            tk.Label(rails, text=htxt, font=self.f_small, fg=MUTED,
                     bg=SURFACE).grid(row=1, column=c, sticky="e", padx=12)
        for r, (name, vk, ik) in enumerate(RAIL_ROWS, start=2):
            tk.Label(rails, text=name, font=self.f_body, fg=INK2,
                     bg=SURFACE, anchor="w").grid(row=r, column=0, sticky="w",
                                                  padx=12, pady=2)
            lv = tk.Label(rails, text="--", font=self.f_body, fg=INK,
                          bg=SURFACE, anchor="e", width=9)
            lv.grid(row=r, column=1, sticky="e", padx=12)
            li = tk.Label(rails, text="--", font=self.f_body, fg=INK,
                          bg=SURFACE, anchor="e", width=9)
            li.grid(row=r, column=2, sticky="e", padx=12)
            self.rail_widgets[vk] = lv
            self.rail_widgets[ik] = li
        tk.Frame(rails, bg=SURFACE, height=8).grid(row=99, column=0)

        # PDM 카드
        pdm = self._card(right)
        pdm.pack(fill="both", expand=True)
        tk.Label(pdm, text="PDM 부하 스위치", font=self.f_bold, fg=INK,
                 bg=SURFACE, anchor="w").grid(row=0, column=0, columnspan=5,
                                              sticky="w", padx=12, pady=(10, 4))
        for c, htxt in [(1, "전압"), (2, "전류")]:
            tk.Label(pdm, text=htxt, font=self.f_small, fg=MUTED,
                     bg=SURFACE).grid(row=1, column=c, sticky="e", padx=6)
        self.pdm_widgets = {}
        for r, (ch, rail) in enumerate(PDM_CHANNELS, start=2):
            dot = tk.Label(pdm, text="○ SW%d · %s" % (ch, rail),
                           font=self.f_body, fg=INK2, bg=SURFACE, anchor="w")
            dot.grid(row=r, column=0, sticky="w", padx=12, pady=2)
            lv = tk.Label(pdm, text="--", font=self.f_small, fg=INK2,
                          bg=SURFACE, anchor="e", width=7)
            lv.grid(row=r, column=1, sticky="e", padx=6)
            li = tk.Label(pdm, text="--", font=self.f_small, fg=INK2,
                          bg=SURFACE, anchor="e", width=7)
            li.grid(row=r, column=2, sticky="e", padx=6)
            on = self._btn(pdm, "ON", lambda c_=ch: self.pdm_cmd(c_, True))
            on.grid(row=r, column=3, padx=3)
            off = self._btn(pdm, "OFF", lambda c_=ch: self.pdm_cmd(c_, False))
            off.grid(row=r, column=4, padx=(3, 12))
            self.pdm_widgets[ch] = (dot, lv, li)
        pdm.columnconfigure(0, weight=1)
        tk.Frame(pdm, bg=SURFACE, height=8).grid(row=99, column=0)

        # 로그
        logc = self._card(self.root)
        logc.pack(fill="x", padx=14, pady=(0, 12))
        self.log = tk.Text(logc, height=5, bg=SURFACE, fg=INK2,
                           font=self.f_small, bd=0, highlightthickness=0,
                           state="disabled", padx=12, pady=8)
        self.log.pack(fill="x")

    def _hero_tile(self, parent):
        card = self._card(parent)
        card.pack(side="left", fill="x", expand=True, padx=(0, 8))
        tk.Label(card, text="배터리 전압", font=self.f_small, fg=MUTED,
                 bg=SURFACE, anchor="w").pack(fill="x", padx=14, pady=(10, 0))
        self.lb_vbat = tk.Label(card, text="--", font=self.f_hero, fg=INK,
                                bg=SURFACE, anchor="w")
        self.lb_vbat.pack(fill="x", padx=14)
        self.lb_vbat_status = tk.Label(card, text="상태 대기 중",
                                       font=self.f_bold, fg=MUTED, bg=SURFACE,
                                       anchor="w")
        self.lb_vbat_status.pack(fill="x", padx=14, pady=(0, 10))

    def _stat_tile(self, parent, key, title, unit):
        card = self._card(parent)
        card.pack(side="left", fill="both", expand=True, padx=(0, 8))
        tk.Label(card, text=title, font=self.f_small, fg=MUTED, bg=SURFACE,
                 anchor="w").pack(fill="x", padx=14, pady=(10, 0))
        val = tk.Label(card, text="--", font=(self.f_hero[0], 26, "bold"),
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

    def reconnect(self):
        self.log_msg("재연결 시도…")
        self.link.start()

    def pdm_cmd(self, ch, on):
        name = "pdm_on" if on else "pdm_off"
        if self.link.send({"cmd": name, "ch": ch}):
            self.log_msg("SW%d %s 명령 전송" % (ch, "ON" if on else "OFF"))
        else:
            self.log_msg("연결이 없어 명령을 보낼 수 없습니다")

    def toggle_csv(self):
        if self.csv_writer is None:
            os.makedirs(CSV_DIR, exist_ok=True)
            name = datetime.datetime.now().strftime("gui_log_%Y%m%d_%H%M%S.csv")
            path = os.path.join(CSV_DIR, name)
            self.csv_file = open(path, "w", newline="")
            self.csv_writer = csv.writer(self.csv_file)
            self.csv_writer.writerow(
                ["timestamp", "vbat_V", "ibat_A", "v12_V", "v5_V", "v3v3_V",
                 "tbrd_C", "obc_temp_C", "obc_humi_pct", "pdm_bitmap"])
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
        self.link.stop()
        self.root.destroy()

    # ── 수신 처리 ────────────────────────────────────────────────────
    def _poll(self):
        try:
            while True:
                self._handle(self.q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _handle(self, m):
        t = m.get("type")
        if t == "hello":
            ok = m.get("eps_ok")
            self.lb_link.configure(
                text="● 연결됨" if ok else "● EPS 보드 오류",
                fg=GOOD if ok else CRITICAL)
            self.lb_board.configure(
                text="Ver 0x%04X · Checksum 0x%04X · HDC1080 %s"
                     % (m.get("version", 0), m.get("checksum", 0),
                        "OK" if m.get("hdc1080") else "없음"))
            self.log_msg("에이전트 접속 완료 (EPS %s)"
                         % ("정상" if ok else "버전 불일치!"))
        elif t == "tlm":
            self._on_tlm(m)
        elif t == "ack":
            ok = m.get("ok")
            self.log_msg("SW%s %s → %s" % (
                m.get("ch"), m.get("cmd", "").replace("pdm_", "").upper(),
                "성공" if ok else "실패: %s" % m.get("msg", "")))
            if m.get("pdm_bitmap") is not None:
                self._update_pdm(m["pdm_bitmap"], self.last.get("sw", {}))
        elif t == "link":
            st = m.get("state")
            if st == "connecting":
                self.lb_link.configure(text="● 연결 중…", fg=WARNING)
            elif st == "closed":
                self.lb_link.configure(text="● 연결 끊김", fg=CRITICAL)
                self.log_msg("연결이 끊어졌습니다 — [재연결]을 누르세요")
            elif st == "error":
                self.lb_link.configure(text="● 연결 실패", fg=CRITICAL)
                self.log_msg("ssh 실행 실패: %s" % m.get("msg"))
        elif t in ("log", "err"):
            self.log_msg(m.get("msg", ""))

    def _on_tlm(self, m):
        self.last = m
        vbat = m.get("v_bat")
        self.lb_vbat.configure(text=fmt(vbat, "%.2f"))
        if vbat is None:
            self.lb_vbat_status.configure(text="계측 오류", fg=CRITICAL)
        elif vbat > VBAT_MIN_OK:
            self.lb_vbat_status.configure(
                text="✓ 정상 (기준 %.1fV 초과)" % VBAT_MIN_OK, fg=GOOD)
        else:
            self.lb_vbat_status.configure(
                text="⚠ 충전 필요 (%.1fV 이하)" % VBAT_MIN_OK, fg=CRITICAL)
        for key, w in self.tile_widgets.items():
            v = m.get(key)
            w.configure(text=fmt(v, "%.2f" if key != "obc_humi" else "%.0f"))
        for key, w in self.rail_widgets.items():
            unit = " V" if key.startswith("v_") else " A"
            w.configure(text=fmt(m.get(key), "%.2f") + unit)
        if m.get("pdm_bitmap") is not None:
            self._update_pdm(m["pdm_bitmap"], m.get("sw", {}))

        if vbat is not None:
            self.samples.append((m["ts"], vbat))
            cutoff = m["ts"] - CHART_WINDOW_SEC
            while self.samples and self.samples[0][0] < cutoff:
                self.samples.popleft()
        self.redraw_chart()

        if self.csv_writer:
            self.csv_writer.writerow(
                ["%.3f" % m["ts"], fmt(vbat, "%.3f", ""),
                 fmt(m.get("i_bat"), "%.3f", ""), fmt(m.get("v_12v"), "%.3f", ""),
                 fmt(m.get("v_5v"), "%.3f", ""), fmt(m.get("v_3v3"), "%.3f", ""),
                 fmt(m.get("tbrd"), "%.2f", ""), fmt(m.get("obc_temp"), "%.2f", ""),
                 fmt(m.get("obc_humi"), "%.1f", ""), m.get("pdm_bitmap")])
            self.csv_file.flush()

    def _update_pdm(self, bitmap, sw):
        for ch, rail in PDM_CHANNELS:
            on = (bitmap >> (ch - 1)) & 1
            dot, lv, li = self.pdm_widgets[ch]
            dot.configure(text="%s SW%d · %s" % ("●" if on else "○", ch, rail),
                          fg=SERIES1 if on else INK2)
            v = sw.get(str(ch)) if sw else None
            lv.configure(text=fmt(v[0], "%.2fV") if v else "--")
            li.configure(text=fmt(v[1], "%.3fA") if v else "--")

    # ── 그래프 ───────────────────────────────────────────────────────
    def _chart_geometry(self):
        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        return 52, 10, w - 14, h - 26   # x0, y0, x1, y1 (플롯 영역)

    def _chart_scales(self):
        now = self.samples[-1][0] if self.samples else time.time()
        t_min, t_max = now - CHART_WINDOW_SEC, now
        vals = [v for _, v in self.samples]
        lo = min(vals + [VBAT_MIN_OK]) - 0.2
        hi = max(vals + [VBAT_MIN_OK]) + 0.2
        if hi - lo < 0.8:
            pad = (0.8 - (hi - lo)) / 2
            lo, hi = lo - pad, hi + pad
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

        # 그리드 + Y 눈금 (0.5V 간격 근처의 나이스 스텝)
        step = 0.5 if hi - lo > 1.6 else 0.2
        v = lo - (lo % step) + step
        while v < hi:
            cv.create_line(x0, Y(v), x1, Y(v), fill=GRID)
            cv.create_text(x0 - 8, Y(v), text="%.1f" % v, anchor="e",
                           fill=MUTED, font=self.f_small)
            v += step
        # X 눈금: 1분 간격
        t = t_max - (t_max % 60)
        while t > t_min:
            cv.create_line(X(t), y0, X(t), y1, fill=GRID)
            cv.create_text(X(t), y1 + 12,
                           text=time.strftime("%H:%M", time.localtime(t)),
                           fill=MUTED, font=self.f_small)
            t -= 60
        cv.create_line(x0, y1, x1, y1, fill=BASELINE)  # 베이스라인

        # 7.0V 기준선 (상태 기준 — 아이콘+라벨 병기)
        yr = Y(VBAT_MIN_OK)
        cv.create_line(x0, yr, x1, yr, fill=CRITICAL, dash=(4, 4))
        cv.create_text(x1 - 4, yr - 9, text="기준 7.0 V", anchor="e",
                       fill=CRITICAL, font=self.f_small)

        # 데이터 라인 (2px)
        pts = [(X(t_), Y(v_)) for t_, v_ in self.samples]
        if len(pts) >= 2:
            cv.create_line(*[c for p in pts for c in p],
                           fill=SERIES1, width=2)
        elif len(pts) == 1:
            cv.create_oval(pts[0][0] - 3, pts[0][1] - 3,
                           pts[0][0] + 3, pts[0][1] + 3,
                           fill=SERIES1, outline="")

        # 마지막 값 직접 라벨 (선별적 직접 라벨)
        if pts:
            lx, ly = pts[-1]
            cv.create_oval(lx - 3, ly - 3, lx + 3, ly + 3,
                           fill=SERIES1, outline=SURFACE, width=2)
            cv.create_text(min(lx + 6, x1 - 4), ly - 12,
                           text="%.2f V" % self.samples[-1][1], anchor="e",
                           fill=INK, font=self.f_small)

        # 호버 크로스헤어 + 툴팁
        if self.hover_xy and self.samples:
            hx = self.hover_xy[0]
            tt = t_min + (hx - x0) / (x1 - x0) * (t_max - t_min)
            near = min(self.samples, key=lambda s: abs(s[0] - tt))
            nx, ny = X(near[0]), Y(near[1])
            if x0 <= nx <= x1:
                cv.create_line(nx, y0, nx, y1, fill=BASELINE)
                cv.create_oval(nx - 4, ny - 4, nx + 4, ny + 4,
                               outline=SURFACE, width=2, fill=SERIES1)
                label = "%s   %.2f V" % (
                    time.strftime("%H:%M:%S", time.localtime(near[0])),
                    near[1])
                tw = 110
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
    root = tk.Tk()
    App(root)
    root.mainloop()

#!/usr/bin/env python3
"""stutter_diag.py のGUI版。

    python stutter_gui.py            通常起動
    python stutter_gui.py --selftest 画面を作れるかだけ確かめる(表示はしない)

測定ロジックはここに持たない。stutter_diag をそのまま呼ぶだけ。
CLI版と結果が食い違う余地を作らないため、判定も整形も向こうの print_report を使う。
"""
import ctypes
import io
import json
import queue
import shutil
import sys
import tempfile
import threading
import tkinter as tk
from contextlib import redirect_stdout
from pathlib import Path
from tkinter import ttk

import sv_ttk

import stutter_diag as sd

MONO = "Consolas"
FONT = "Segoe UI"
BG = "#1c1c1c"
FG = "#e8e8e8"

# print_report が行頭に出す重要度マークで色を付ける。ターミナルより所見を拾いやすくするのが
# GUIにする主な理由なので、ここだけは表示側の付加価値として持つ。
LINE_TAGS = {"[要対処]": "high", "[注意]": "medium", "[正常]": "ok", "■": "head"}

SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values):
    """数値列を8段階のブロック文字1本にする。推移が一目で分かればいいので棒グラフは要らない。"""
    lo, hi = min(values), max(values)
    if hi == lo:
        return SPARK[0] * len(values)
    return "".join(SPARK[round((v - lo) / (hi - lo) * (len(SPARK) - 1))] for v in values)


def worst_disk_p99_ms(stats):
    """ドライブごとの読み取りp99から最悪値を拾う。推移は1行に収めたいので、
    全ドライブ分ではなく一番遅いドライブの値だけを見せる(どれかは stutter_diag の
    レポート側で確認する)。"""
    p99s = [v["p99"] for k, v in stats.items() if k.startswith("disk_read_s_") and v]
    if p99s:
        return max(p99s) * 1000
    legacy = stats.get("disk_read_s")  # ドライブ別対応前(_Total一本)の結果ファイル
    return legacy["p99"] * 1000 if legacy else 0


def load_trend_rows(files):
    """過去の結果から推移表の行を作る。severity は stutter_diag.analyze が付けたものをそのまま
    数えるだけで、ここでは新しい判定を一切しない(判定はGUIに持たせないため)。"""
    rows = []
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        sev = {"high": 0, "medium": 0}
        for f in d.get("findings", []):
            if f.get("severity") in sev:
                sev[f["severity"]] += 1
        stats = d.get("stats", {})
        rows.append({
            "when": d.get("timestamp", "")[:16].replace("T", " "),
            "label": d.get("label", ""),
            "high": sev["high"],
            "medium": sev["medium"],
            "disk_p99_ms": worst_disk_p99_ms(stats),
            "cpu_p99": stats.get("cpu_pct", {}).get("p99", 0),
            "events_per_min": d.get("event_rate_per_min", 0),
        })
    rows.sort(key=lambda r: r["when"])
    return rows


def report_text(result):
    """print_report の出力を文字列で受け取る。整形を二重に持たないための橋渡し。"""
    buf = io.StringIO()
    with redirect_stdout(buf):
        sd.print_report(result)
    return buf.getvalue()


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    """自分自身を管理者で起動し直す。SMART(消耗度)は管理者権限でないと取れないため。
    UACを断られたら何もしない(戻り値32以下)。"""
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, ""
    else:
        exe, params = sys.executable, f'"{Path(__file__).resolve()}"'
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, str(sd.BASE_DIR), 1)
    return rc > 32


class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.running = False
        self.countdown_id = None
        self.total_s = 120   # 残り秒表示の分母。on_start より先に通知が来ても落ちないように

        sv_ttk.set_theme("dark")
        root.title("カクつき診断")
        root.geometry("1000x760")
        root.minsize(820, 560)

        header = ttk.Frame(root, padding=(16, 12))
        header.pack(fill="x")
        ttk.Label(header, text="カクつき診断", font=(FONT, 15, "bold")).pack(side="left")
        if not is_admin():
            ttk.Button(header, text="管理者で開き直す", command=self.on_elevate).pack(side="right")
            ttk.Label(header, foreground="#e3b341", font=(FONT, 9),
                      text="管理者権限なし → SMART(消耗度)は「未確認」になります",
                      ).pack(side="right", padx=(0, 10))

        ctrl = ttk.Frame(root, padding=(16, 0))
        ctrl.pack(fill="x")
        ttk.Label(ctrl, text="ラベル").pack(side="left")
        self.label_var = tk.StringVar(value="現状")
        ttk.Entry(ctrl, textvariable=self.label_var, width=14).pack(side="left", padx=(6, 14))
        ttk.Label(ctrl, text="秒数").pack(side="left")
        self.secs_var = tk.StringVar(value="120")
        ttk.Spinbox(ctrl, from_=10, to=1800, increment=10, width=6,
                    textvariable=self.secs_var).pack(side="left", padx=(6, 14))
        ttk.Label(ctrl, text="間隔(秒)").pack(side="left")
        self.interval_var = tk.StringVar(value="0.25")
        ttk.Combobox(ctrl, textvariable=self.interval_var, width=6, state="readonly",
                     values=("0.1", "0.25", "0.5", "1.0")).pack(side="left", padx=(6, 14))
        self.run_btn = ttk.Button(ctrl, text="測定開始", command=self.on_start)
        self.run_btn.pack(side="left")

        past = ttk.Frame(root, padding=(16, 10))
        past.pack(fill="x")
        ttk.Label(past, text="過去の結果").pack(side="left")
        self.past_var = tk.StringVar()
        self.past_box = ttk.Combobox(past, textvariable=self.past_var, width=40, state="readonly")
        self.past_box.pack(side="left", padx=(6, 8))
        ttk.Button(past, text="表示", command=self.on_show_past).pack(side="left")
        ttk.Button(past, text="推移を見る", command=self.on_trend).pack(side="left", padx=(8, 0))

        status = ttk.Frame(root, padding=(16, 0))
        status.pack(fill="x")
        self.status_var = tk.StringVar(value="待機中")
        ttk.Label(status, textvariable=self.status_var, foreground="#9d9d9d").pack(side="left")
        self.bar = ttk.Progressbar(status, mode="determinate", length=240)
        self.bar.pack(side="right")

        self.out = tk.Text(root, wrap="none", bd=0, highlightthickness=0,
                           bg=BG, fg=FG, insertbackground=FG, font=(MONO, 10), padx=12, pady=10)
        yscroll = ttk.Scrollbar(root, orient="vertical", command=self.out.yview)
        self.out.configure(yscrollcommand=yscroll.set)
        yscroll.pack(side="right", fill="y", pady=(10, 12))
        self.out.pack(fill="both", expand=True, padx=(16, 0), pady=(10, 12))
        for tag, color in (("high", "#f85149"), ("medium", "#e3b341"),
                           ("ok", "#3fb950"), ("head", "#58a6ff")):
            self.out.tag_configure(tag, foreground=color)

        self.refresh_past()
        self.write("上の「測定開始」で計測します。既定は120秒。\n"
                   "測っているのは平均ではなく裾(p95/p99/max)と、跳ねた瞬間の同時刻の状況です。\n")
        self.root.after(100, self.drain)

    # ---------- 出力 ----------

    def write(self, text, clear=False):
        self.out.configure(state="normal")
        if clear:
            self.out.delete("1.0", "end")
        for line in text.splitlines(keepends=True):
            tag = next((t for mark, t in LINE_TAGS.items() if line.lstrip().startswith(mark)), None)
            self.out.insert("end", line, tag or ())
        self.out.see("end")
        self.out.configure(state="disabled")

    # ---------- 過去の結果 ----------

    def past_files(self):
        if not sd.RESULTS_DIR.exists():
            return []
        return sorted(sd.RESULTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)

    def refresh_past(self):
        files = self.past_files()
        self.past_box["values"] = [p.name for p in files]
        if files:
            self.past_var.set(files[0].name)

    def on_show_past(self):
        name = self.past_var.get()
        if not name:
            return
        path = sd.RESULTS_DIR / name
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
            self.write(report_text(result), clear=True)
        except Exception as e:
            self.write(f"{path.name} を読めませんでした: {type(e).__name__}: {e}\n", clear=True)

    def on_trend(self):
        """現状が良くなっているか悪くなっているかを、過去の結果全部から一目で見せる。
        新しい判定はしない。findings の severity を数えて、統計値を並べるだけ。"""
        rows = load_trend_rows(self.past_files())
        win = tk.Toplevel(self.root)
        win.title("カクつき診断 - 推移")
        win.geometry("820x460")
        text = tk.Text(win, wrap="none", bd=0, highlightthickness=0,
                       bg=BG, fg=FG, font=(MONO, 10), padx=12, pady=10)
        text.pack(fill="both", expand=True)
        for tag, color in (("high", "#f85149"), ("medium", "#e3b341"), ("ok", "#3fb950")):
            text.tag_configure(tag, foreground=color)

        if len(rows) < 2:
            text.insert("end", "結果が2件以上たまると推移が出ます(いまは"
                                f"{len(rows)}件)。\n")
            text.configure(state="disabled")
            return

        text.insert("end", "■ 実行ごとの所見件数(古い→新しい)\n", "ok")
        for r in rows:
            tag = "high" if r["high"] else ("medium" if r["medium"] else "ok")
            text.insert("end",
                        f"{r['when']}  {r['label']:<10}  要対処{r['high']}件 / 注意{r['medium']}件"
                        f"  disk_p99 {r['disk_p99_ms']:.1f}ms  cpu_p99 {r['cpu_p99']:.0f}%"
                        f"  paging {r['events_per_min']:.1f}回/分\n", tag)

        text.insert("end", "\n■ 推移(それぞれの指標を古い→新しいで1本の棒にした)\n", "ok")
        for key, label, fmt in (
            ("high", "要対処件数     ", "{:.0f}"),
            ("disk_p99_ms", "disk最悪p99(ms)", "{:.1f}"),
            ("cpu_p99", "cpu p99(%)    ", "{:.0f}"),
            ("events_per_min", "paging(回/分) ", "{:.1f}"),
        ):
            values = [r[key] for r in rows]
            text.insert("end", f"{label} {sparkline(values)}  "
                                f"({fmt.format(values[0])} → {fmt.format(values[-1])})\n")

        text.configure(state="disabled")

    # ---------- 測定 ----------

    def on_elevate(self):
        if relaunch_as_admin():
            self.root.destroy()

    def on_start(self):
        if self.running:
            return
        try:
            secs = int(self.secs_var.get())
            interval = float(self.interval_var.get())
        except ValueError:
            self.write("秒数と間隔は数値で指定してください\n", clear=True)
            return
        label = self.label_var.get().strip() or "測定"
        self.running = True
        self.total_s = secs
        self.run_btn.configure(state="disabled", text="測定中...")
        self.bar["value"] = 0
        self.write(f"{label}: {secs}秒 / {interval}秒間隔 で測定します...\n", clear=True)
        threading.Thread(target=self.work, args=(label, secs, interval), daemon=True).start()

    def work(self, label, secs, interval):
        try:
            result = sd.run_diagnosis(label, secs, interval,
                                      progress=lambda m: self.q.put(("status", m)))
            path = sd.save(result)
            self.q.put(("done", (report_text(result), path)))
        except Exception as e:
            self.q.put(("error", f"{type(e).__name__}: {e}"))

    def countdown(self, remaining):
        """サンプリング中は無音で数分待たせることになるので残り秒を出す。
        進捗は測定側から来ないため、こちらで秒数から引いて表示する。"""
        if not self.running or remaining <= 0:
            return
        self.status_var.set(f"サンプリング中... 残り {remaining}秒")
        self.bar["value"] = 100 * (self.total_s - remaining) / self.total_s
        self.countdown_id = self.root.after(1000, self.countdown, remaining - 1)

    def stop_countdown(self):
        if self.countdown_id is not None:
            self.root.after_cancel(self.countdown_id)
            self.countdown_id = None

    def drain(self):
        """測定スレッドからの通知を受け取る。tkinterは別スレッドから触れないのでキュー経由。"""
        while True:
            try:
                kind, payload = self.q.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self.stop_countdown()
                if "サンプリング中" in payload:
                    self.countdown(self.total_s)
                else:
                    self.status_var.set(payload)
                    self.bar["value"] = 0 if "採取" in payload else 100
            elif kind == "done":
                text, path = payload
                self.finish(f"完了  保存: {path}")
                self.write(text + f"\n保存: {path}\n", clear=True)
                self.refresh_past()
            elif kind == "error":
                self.finish("失敗")
                self.write(f"測定に失敗しました: {payload}\n")
        self.root.after(100, self.drain)

    def finish(self, message):
        self.running = False
        self.stop_countdown()
        self.bar["value"] = 100
        self.status_var.set(message)
        self.run_btn.configure(state="normal", text="測定開始")


def _selftest():
    """測定なしで画面を組み立て、保存済みの結果を描かせる。
    pady に (0,12) のようなタプルを渡す等の「起動した瞬間に落ちる」類を先に落とすためのもの。"""
    # exe(onefile)の基準フォルダが %TEMP%\_MEIxxxx になっていないこと。
    # そうなると結果の保存先が終了時に消えるフォルダになり、測っても何も残らない。
    assert "_MEI" not in str(sd.BASE_DIR), f"基準フォルダが一時展開先: {sd.BASE_DIR}"
    root = tk.Tk()
    root.withdraw()
    app = App(root)
    files = app.past_files()
    if files:
        app.past_var.set(files[0].name)
        app.on_show_past()
        body = app.out.get("1.0", "end")
        assert "カクつき診断" in body, body[:200]
        assert "所見" in body, body[:200]
        # 重要度マークが色分けされているか(タグが1つも付かないなら表示側が死んでいる)
        assert app.out.tag_ranges("head"), "見出しに色が付いていない"
    else:
        print("  (results/ が空なので描画テストは省略)")

    # 測定スレッドからの通知を実際に流す。ここは測定を1回回さないと通らないので、
    # 本物の120秒を待つ代わりに同じメッセージを直接入れて配線だけ確かめる。
    app.running = True
    for msg in [("status", "SMART(消耗度)を照会中..."), ("status", "120秒間サンプリング中 (0.25秒間隔)..."),
                ("status", "集計中..."), ("error", "ValueError: 通し確認")]:
        app.q.put(msg)
    app.drain()
    assert not app.running, "エラー通知を受けても実行中のままになっている"
    assert str(app.run_btn["state"]) == "normal", "ボタンが押せないまま戻ってこない"
    assert "通し確認" in app.out.get("1.0", "end")

    # ---- 推移表示(ダッシュボード) ----
    assert sparkline([1, 1, 1]) == SPARK[0] * 3, "全部同じ値だと段差が付いてしまう"
    assert sparkline([0, 5, 10]) == SPARK[0] + SPARK[4] + SPARK[-1]

    tmp_dir = Path(tempfile.mkdtemp())
    try:
        for i, (high, disk_ms) in enumerate([(1, 5.0), (0, 20.0)]):
            data = {
                "timestamp": f"2026-08-2{i}T10:00:00",
                "label": f"t{i}",
                "findings": [{"severity": "high"}] * high,
                "stats": {"disk_read_s_C": {"p99": disk_ms / 1000}, "cpu_pct": {"p99": 30.0}},
                "event_rate_per_min": 1.0,
            }
            (tmp_dir / f"r{i}.json").write_text(json.dumps(data), encoding="utf-8")
        rows = load_trend_rows(sorted(tmp_dir.glob("*.json")))
        assert len(rows) == 2
        assert rows[0]["when"] < rows[1]["when"], "古い→新しい順に並んでいない"
        assert (rows[0]["high"], rows[1]["high"]) == (1, 0)
        assert rows[1]["disk_p99_ms"] == 20.0
    finally:
        shutil.rmtree(tmp_dir)

    app.on_trend()  # 件数に関わらず(0件・1件・複数件)開いて落ちないことだけ確認

    root.destroy()
    print(f"stutter_gui selftest: OK ({len(files)}件の保存結果で描画確認)")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        root = tk.Tk()
        try:  # 窓のアイコン(exe では同梱の assets/icon.png)。読めなくても起動は止めない
            base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
            root._icon = tk.PhotoImage(file=str(base / "assets" / "icon.png"))
            root.iconphoto(True, root._icon)
        except Exception:
            pass
        App(root)
        root.mainloop()

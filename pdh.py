#!/usr/bin/env python3
"""Windows の PDH (Performance Data Helper) を ctypes で直接叩く。

なぜ PowerShell の Get-Counter を使わないか:
    Get-Counter の -SampleInterval は**最小1秒**。「たまにカクつく」の正体は
    数百msの跳ねなので、1秒平均に均されると見えなくなる。PDH を直接使えば
    サンプル間隔を自分で決められる。

PDH の作法で外すと黙って0が返る箇所:
    - レート系カウンタ(/sec, % 系)は**2回目の収集**からしか値が出ない。
      1回目は基準点を取るだけ。ここを知らないと「全部0」に見える。
    - PdhGetFormattedCounterValue は失敗時も戻り値で知らせるだけで例外は投げない。
      戻り値を見ないと、取れなかった値を0として扱ってしまう。
"""
import ctypes
import time
from ctypes import wintypes

pdh = ctypes.WinDLL("pdh.dll")

PDH_FMT_DOUBLE = 0x00000200
PDH_FMT_NOCAP100 = 0x00008000
ERROR_SUCCESS = 0
# 値が無い/計算できない状態。エラーではなく「この瞬間は値なし」として扱う。
PDH_INVALID_DATA = 0xC0000BC6
PDH_CALC_NEGATIVE_DENOMINATOR = 0x800007D6
PDH_NO_DATA = 0x800007D5


class PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
pdh.PdhGetFormattedCounterValue.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD),
                                            ctypes.POINTER(PDH_FMT_COUNTERVALUE)]
pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]


class CounterQuery:
    """複数カウンタをまとめて一定間隔で読む。

    使い方:
        q = CounterQuery({"cpu": r"\\Processor Information(_Total)\\% Processor Time"})
        q.open()
        for row in q.sample(duration_s=30, interval_s=0.25):
            ...
        q.close()

    取れなかったカウンタは **None** を入れる。0 で埋めると「負荷ゼロ」と
    区別がつかなくなり、静かに誤診の材料になる。
    """

    def __init__(self, paths):
        self.paths = dict(paths)
        self.query = None
        self.handles = {}
        self.unavailable = {}

    def open(self):
        q = ctypes.c_void_p()
        rc = pdh.PdhOpenQueryW(None, None, ctypes.byref(q))
        if rc != ERROR_SUCCESS:
            raise OSError(f"PdhOpenQuery 失敗: 0x{rc & 0xFFFFFFFF:08X}")
        self.query = q
        for name, path in self.paths.items():
            h = ctypes.c_void_p()
            # 英語名で追加する。日本語環境ではカウンタ名がローカライズされており、
            # PdhAddCounterW に英語パスを渡すと失敗する。
            rc = pdh.PdhAddEnglishCounterW(q, path, None, ctypes.byref(h))
            if rc == ERROR_SUCCESS:
                self.handles[name] = h
            else:
                self.unavailable[name] = f"0x{rc & 0xFFFFFFFF:08X}"
        return self

    def _read(self):
        row = {}
        for name, h in self.handles.items():
            val = PDH_FMT_COUNTERVALUE()
            rc = pdh.PdhGetFormattedCounterValue(
                h, PDH_FMT_DOUBLE | PDH_FMT_NOCAP100, None, ctypes.byref(val))
            row[name] = val.doubleValue if rc == ERROR_SUCCESS else None
        return row

    def sample(self, duration_s, interval_s=0.25):
        """duration_s のあいだ interval_s ごとに読む。{"t": 経過秒, ...} を yield。"""
        if not self.query:
            raise RuntimeError("open() していない")
        # レート系は2回目からしか値が出ないので、1回目は捨てる
        pdh.PdhCollectQueryData(self.query)
        time.sleep(min(interval_s, 1.0))

        start = time.perf_counter()
        nxt = start
        while True:
            elapsed = time.perf_counter() - start
            if elapsed >= duration_s:
                return
            rc = pdh.PdhCollectQueryData(self.query)
            if rc == ERROR_SUCCESS:
                row = self._read()
                row["t"] = round(elapsed, 3)
                yield row
            nxt += interval_s
            delay = nxt - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                # 取りこぼしたぶんは詰めずに現在時刻へ合わせる(遅れが累積しないように)
                nxt = time.perf_counter()

    def close(self):
        if self.query:
            pdh.PdhCloseQuery(self.query)
            self.query = None


def _selftest():
    q = CounterQuery({
        "cpu": r"\Processor Information(_Total)\% Processor Time",
        "avail_mb": r"\Memory\Available MBytes",
        "存在しないカウンタ": r"\NoSuchObject(_Total)\NoSuchCounter",
    }).open()

    assert "存在しないカウンタ" in q.unavailable, "無いカウンタは unavailable に入るべき"
    assert "cpu" in q.handles and "avail_mb" in q.handles, q.unavailable

    rows = list(q.sample(duration_s=1.2, interval_s=0.2))
    q.close()

    assert len(rows) >= 4, f"1.2秒/0.2秒間隔なら4件以上取れるはず: {len(rows)}"
    assert all(r["t"] >= 0 for r in rows)
    assert rows == sorted(rows, key=lambda r: r["t"]), "経過秒は単調増加であるべき"

    # レート系が全部Noneや0のままなら、2回目収集の作法を落としている
    cpus = [r["cpu"] for r in rows if r["cpu"] is not None]
    assert cpus, "CPU使用率が1件も取れていない"
    assert any(c > 0 for c in cpus), f"CPU使用率が全部0。基準点の取り方を疑う: {cpus}"

    mem = [r["avail_mb"] for r in rows if r["avail_mb"] is not None]
    assert mem and all(m > 0 for m in mem), f"空きメモリが不正: {mem[:5]}"

    # 取れなかったカウンタは 0 ではなく None
    assert "存在しないカウンタ" not in rows[0]

    print(f"pdh selftest: OK ({len(rows)}サンプル / CPU {min(cpus):.1f}〜{max(cpus):.1f}% / "
          f"空き {min(mem):.0f}MB)")


if __name__ == "__main__":
    _selftest()

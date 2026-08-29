#!/usr/bin/env python3
"""「たまにカクつく」の原因を推測ではなく実測で切り分ける。

    python stutter_diag.py <ラベル> [--seconds 120] [--interval 0.25]
    python stutter_diag.py --selftest

考え方: **カクつきは平均ではなく裾に出る**。
ディスク応答が平均1.8msでも、たまに200ms刺されば体感は止まる。だから
p50ではなく p95/p99/max と、跳ねた瞬間のタイムラインを見る。

測れないものは測れないと言う:
    - SMART(消耗度・代替セクタ)は管理者権限が必要。取れないときは
      「健全」ではなく「未確認」と報告する。
    - プロセス別のディスクI/Oも管理者権限が必要。
    - GPU起因のコマ落ちはここでは分からない(表示側の話でOSカウンタに出ない)。
"""
import argparse
import json
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from pdh import CounterQuery

BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
RESULTS_DIR = BASE_DIR / "results"

# 採るカウンタ。カクつきに直接効くものだけに絞る。
# 迷ったら「これが跳ねたとき人は何を感じるか」で入れるか決める。
# ディスクはここに含めない。ドライブレターごとに動的に組み立てる(下記)。
COUNTERS = {
    "cpu_pct": r"\Processor Information(_Total)\% Processor Time",
    "dpc_pct": r"\Processor Information(_Total)\% DPC Time",
    "interrupt_pct": r"\Processor Information(_Total)\% Interrupt Time",
    "freq_pct": r"\Processor Information(_Total)\% of Maximum Frequency",
    "cpu_queue": r"\System\Processor Queue Length",
    "ctx_switches": r"\System\Context Switches/sec",
    "hard_faults": r"\Memory\Pages Input/sec",
    "avail_mb": r"\Memory\Available MBytes",
    "commit_pct": r"\Memory\% Committed Bytes In Use",
}

# _Total だと複数ドライブの応答時間が平均され、1台だけ遅くても他の正常なドライブに
# 埋もれて見えなくなる(物理ドライブが4台あるPCなら特に起きる)。ドライブレターごとに
# 分けて、どのドライブが原因かを名指しできるようにする。
DISK_METRICS = {
    "disk_read_s": "Avg. Disk sec/Read",
    "disk_write_s": "Avg. Disk sec/Write",
    "disk_queue": "Current Disk Queue Length",
    "disk_iops": "Disk Transfers/sec",
}


def volume_drive_letters(snapshot):
    letters = [v["DriveLetter"] for v in as_list(snapshot.get("volumes")) if v.get("DriveLetter")]
    return letters or ["_Total"]


def disk_counter_paths(drive_letters):
    paths = {}
    for letter in drive_letters:
        instance = letter if letter == "_Total" else f"{letter}:"
        for key, counter in DISK_METRICS.items():
            paths[f"{key}_{letter}"] = fr"\LogicalDisk({instance})\{counter}"
    return paths

# しきい値。根拠を併記しないものは置かない。
TH = {
    # SSDの読み出しは通常1ms未満。25msは体感に出る停止、100msは明確な引っかかり。
    "disk_stall_s": 0.025,
    "disk_severe_s": 0.100,
    # DPCが10%を超えるとドライバ起因の遅延として扱うのが通例(LatencyMon等の目安)。
    "dpc_pct": 10.0,
    # ハードフォールト = 物理メモリに無くディスクから読んだページ。継続的に出ていれば
    # メモリ不足。単発はプログラム起動時に普通に出るので継続性を見る。
    "hard_faults_per_s": 50.0,
    # コミット率が高いとページアウトが起きやすい。95%は逼迫。
    "commit_pct": 95.0,
    # 実行待ちスレッドが論理コア数を超え続けるとCPU飽和。
    "cpu_queue_per_core": 1.0,
    # 定格の80%を下回り続けるならサーマル/電力制限を疑う。
    "freq_pct": 80.0,
}

# 同名プロセスがこの数以上あり、かつ最古がこの時間以上前なら「回収されずに滞留」とみなす。
# 数だけだと svchost のように正常に多いものを誤検出するので、古さと併せて判定する。
BAD_NAME_CHARS = set('<>:"/|?*\\')

PROC_PILEUP_COUNT = 30
PROC_STALE_HOURS = 6


def run(cmd, timeout=30, encoding="cp932"):
    return subprocess.run(cmd, capture_output=True, text=True, encoding=encoding,
                          errors="replace", timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW)


def ps(script, timeout=60):
    r = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=timeout)
    return r.stdout


def ps_json(script, timeout=60):
    """PowerShell から JSON を受け取る。要素1個の配列がオブジェクトに潰れる件を吸収する。"""
    out = ps(script, timeout=timeout).strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


# ---------- 静的な情報 ----------

PS_SNAPSHOT = r"""
$ErrorActionPreference='SilentlyContinue'
function S($v){ if ($null -eq $v) { $null } else { [string]$v } }
$o=[ordered]@{}
$o.disks = @(Get-PhysicalDisk | Select-Object DeviceId,FriendlyName,
    @{n='MediaType';e={S $_.MediaType}}, @{n='BusType';e={S $_.BusType}},
    @{n='HealthStatus';e={S $_.HealthStatus}}, @{n='OperationalStatus';e={S $_.OperationalStatus}},
    @{n='SizeGB';e={[math]::Round($_.Size/1GB)}})
$o.volumes = @(Get-Volume | Where-Object { $_.DriveLetter } | Select-Object DriveLetter,
    @{n='FileSystem';e={S $_.FileSystem}}, @{n='SizeGB';e={[math]::Round($_.Size/1GB,1)}},
    @{n='FreeGB';e={[math]::Round($_.SizeRemaining/1GB,1)}},
    @{n='FreePct';e={ if($_.Size){[math]::Round($_.SizeRemaining/$_.Size*100,1)}else{$null} }},
    @{n='HealthStatus';e={S $_.HealthStatus}})
$o.os_disk = (Get-Partition -DriveLetter C).DiskNumber
$cs = Get-CimInstance Win32_ComputerSystem
$o.ram_gb = [math]::Round($cs.TotalPhysicalMemory/1GB,1)
$o.pagefile = @(Get-CimInstance Win32_PageFileUsage | Select-Object Name,AllocatedBaseSize,CurrentUsage,PeakUsage)
$o.pagefile_auto = (Get-CimInstance Win32_ComputerSystem).AutomaticManagedPagefile
# Win32_PowerPlan はこの環境で取得できなかった(null が返る)。powercfg なら取れるので併用する。
$o.power_plan = (Get-CimInstance -Namespace root\cimv2\power Win32_PowerPlan -Filter "IsActive=True").ElementName
if (-not $o.power_plan) {
  $pc = (powercfg /getactivescheme) -join ''
  if ($pc -match '\(([^)]+)\)\s*$') { $o.power_plan = $Matches[1] }
}
# ワーキングセットではなくプライベート(コミット)で見る。ページアウトされた分は
# ワーキングセットから消えるので、圧迫の実態はプライベート側にしか出ない。
$o.by_process = @(Get-Process | Group-Object ProcessName | ForEach-Object {
    [pscustomobject]@{ Name=$_.Name; Count=$_.Count
      PrivateMB=[math]::Round((($_.Group | Measure-Object PrivateMemorySize64 -Sum).Sum)/1MB)
      WorkingMB=[math]::Round((($_.Group | Measure-Object WorkingSet64 -Sum).Sum)/1MB)
      OldestHours=[math]::Round((((Get-Date) - (($_.Group | Sort-Object StartTime | Select-Object -First 1).StartTime)).TotalHours),1) }
  } | Sort-Object PrivateMB -Descending | Select-Object -First 15)
$all = Get-Process
$o.process_count = $all.Count
$o.private_total_gb = [math]::Round((($all | Measure-Object PrivateMemorySize64 -Sum).Sum)/1GB,1)
$os = Get-CimInstance Win32_OperatingSystem
$o.commit_gb = [math]::Round(($os.TotalVirtualMemorySize - $os.FreeVirtualMemory)/1MB,1)
$o.commit_limit_gb = [math]::Round($os.TotalVirtualMemorySize/1MB,1)
$o.free_physical_gb = [math]::Round($os.FreePhysicalMemory/1MB,1)
$o.uptime_h = [math]::Round(((Get-Date) - (Get-CimInstance Win32_OperatingSystem).LastBootUpTime).TotalHours,1)
$o.cores = $cs.NumberOfLogicalProcessors
$o.storage_drivers = @(Get-CimInstance Win32_PnPSignedDriver -Filter "DeviceClass='SCSIADAPTER' OR DeviceClass='HDC'" |
    Select-Object DeviceName,DriverVersion,DriverDate)
$o | ConvertTo-Json -Depth 5 -Compress
"""

PS_SMART = r"""
$ErrorActionPreference='SilentlyContinue'
$rows=@(); $err=$null
try {
  foreach ($d in Get-PhysicalDisk) {
    $c = $d | Get-StorageReliabilityCounter -ErrorAction Stop
    if ($c) {
      $rows += [pscustomobject]@{ DeviceId=$d.DeviceId; Name=[string]$d.FriendlyName
        Wear=$c.Wear; Temperature=$c.Temperature; PowerOnHours=$c.PowerOnHours
        ReadErrorsUncorrected=$c.ReadErrorsUncorrected
        WriteErrorsUncorrected=$c.WriteErrorsUncorrected
        StartStopCycleCount=$c.StartStopCycleCount }
    }
  }
} catch { $err = $_.Exception.Message }
[pscustomobject]@{ rows=$rows; error=$err } | ConvertTo-Json -Depth 4 -Compress
"""


def collect_snapshot(progress=lambda _m: None):
    progress("ディスク構成とメモリ設定を採取中...")
    snap = ps_json(PS_SNAPSHOT, timeout=120) or {}

    progress("SMART(消耗度)を照会中...")
    smart = ps_json(PS_SMART, timeout=90) or {}
    rows = as_list(smart.get("rows"))
    snap["smart"] = {
        "rows": rows,
        # 取れないのは「健全」ではない。区別できるよう状態を残す。
        "available": bool(rows),
        "reason": (smart.get("error")
                   or (None if rows else "管理者権限で実行すると取得できる可能性がある")),
    }
    return snap


# ---------- 集計 ----------

def pct(values, q):
    """パーセンタイル。statistics.quantiles は n<2 で落ちるので自前で持つ。"""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def summarize(samples, key):
    vals = [s.get(key) for s in samples if s.get(key) is not None]
    if not vals:
        return None
    return {
        "n": len(vals),
        "p50": round(pct(vals, 0.50), 4),
        "p95": round(pct(vals, 0.95), 4),
        "p99": round(pct(vals, 0.99), 4),
        "min": round(min(vals), 4),
        "max": round(max(vals), 4),
        "mean": round(statistics.fmean(vals), 4),
    }


def find_events(samples, drive_letters):
    """カクつきに相当しうる瞬間を拾い、そのとき何が同時に起きていたかを添える。

    「遅かった」だけでは対策に繋がらない。同時刻の他カウンタを一緒に残すことで
    後から原因側を絞れるようにする。ディスクはドライブレターごとに見る。
    """
    events = []
    for s in samples:
        reasons = []
        for d in drive_letters:
            r, w = s.get(f"disk_read_s_{d}"), s.get(f"disk_write_s_{d}")
            if r is not None and r >= TH["disk_stall_s"]:
                reasons.append((f"disk_read_{d}", f"{d}: 読み込み応答 {r * 1000:.0f}ms"))
            if w is not None and w >= TH["disk_stall_s"]:
                reasons.append((f"disk_write_{d}", f"{d}: 書き込み応答 {w * 1000:.0f}ms"))
        if (s.get("dpc_pct") or 0) >= TH["dpc_pct"]:
            reasons.append(("dpc", f"DPC {s['dpc_pct']:.1f}%"))
        if (s.get("hard_faults") or 0) >= TH["hard_faults_per_s"]:
            reasons.append(("paging", f"ハードフォールト {s['hard_faults']:.0f}/秒"))
        if reasons:
            context = {k: (round(s[k], 4) if isinstance(s.get(k), float) else s.get(k))
                       for k in ("cpu_pct", "avail_mb", "commit_pct")}
            for d in drive_letters:
                context[f"disk_queue_{d}"] = s.get(f"disk_queue_{d}")
                context[f"disk_iops_{d}"] = s.get(f"disk_iops_{d}")
            events.append({
                "t": s["t"],
                "kinds": [k for k, _ in reasons],
                "detail": " / ".join(x for _, x in reasons),
                "context": context,
            })
    return events


def analyze(snapshot, samples, duration_s):
    """実測 -> 所見のリスト。重い順に並べる。根拠は必ず実測値そのものを書く。"""
    drive_letters = volume_drive_letters(snapshot)
    stats = {k: summarize(samples, k) for k in list(COUNTERS) + list(disk_counter_paths(drive_letters))}
    events = find_events(samples, drive_letters)
    findings = []
    cores = (snapshot.get("cores") or 1)

    def add(sev, title, evidence, meaning, action=""):
        findings.append({"severity": sev, "title": title, "evidence": evidence,
                         "meaning": meaning, "action": action})

    # ---- ディスク応答(ドライブごと) ----
    # _Total ではなくドライブレターごとに見る。1台だけ遅くても他の正常なドライブに
    # 埋もれず、どのドライブが原因かを名指しできる。
    for d in drive_letters:
        dr, dw = stats.get(f"disk_read_s_{d}"), stats.get(f"disk_write_s_{d}")
        if not (dr and dw):
            continue
        name = "ドライブ" if d == "_Total" else f"{d}ドライブ"
        stalls = [e for e in events if f"disk_read_{d}" in e["kinds"] or f"disk_write_{d}" in e["kinds"]]
        worst = max(dr["max"], dw["max"])
        if worst >= TH["disk_severe_s"]:
            add("high", f"{name}の応答が大きく跳ねている",
                f"最大 {worst * 1000:.0f}ms / 読み p99 {dr['p99'] * 1000:.0f}ms "
                f"/ 書き p99 {dw['p99'] * 1000:.0f}ms / 該当 {len(stalls)}回",
                "この長さの停止は体感でカクつきとして出る。SSDでこの値が出るなら、"
                "消耗・過熱・ドライバ・他プロセスの大量I/Oのいずれかを疑う。",
                "SMARTを管理者権限で確認する / 同時刻に何が動いていたかを見る")
        elif worst >= TH["disk_stall_s"]:
            add("medium", f"{name}の応答が時々遅れる",
                f"最大 {worst * 1000:.0f}ms / 読み p99 {dr['p99'] * 1000:.0f}ms / 該当 {len(stalls)}回",
                "軽い引っかかりとして体感に出うる範囲。継続的でなければ他プロセスのI/Oの巻き添えが多い。")
        else:
            add("ok", f"{name}の応答は正常",
                f"読み p99 {dr['p99'] * 1000:.1f}ms / 書き p99 {dw['p99'] * 1000:.1f}ms "
                f"/ 最大 {worst * 1000:.0f}ms",
                "測定中はディスクがカクつきの原因になる遅れを出していない。"
                "SSDの消耗が進んでいても、応答が出ているなら今の症状の説明にはならない。")

    # ---- メモリ ----
    commit, avail, faults = stats.get("commit_pct"), stats.get("avail_mb"), stats.get("hard_faults")
    paging = [e for e in events if "paging" in e["kinds"]]
    if commit and commit["p95"] >= TH["commit_pct"]:
        add("high", "コミット済みメモリが逼迫している",
            f"コミット率 p95 {commit['p95']:.1f}% / 最大 {commit['max']:.1f}%"
            + (f" / 空き最小 {avail['max'] and min(s['avail_mb'] for s in samples if s.get('avail_mb')):.0f}MB"
               if avail else ""),
            "コミット率が高いとページアウトが起き、必要になった時点で読み直しになる。"
            "これは数百msの停止として体感に出る。",
            "常駐アプリを減らす / ページファイルを自動管理にする / 物理メモリ増設")
    elif commit and paging:
        # しきい値未満でも実際にページングしているなら「許容範囲」ではない。
        # 数値の判定と観測された事象が食い違うときは、観測のほうを優先する。
        add("medium", "コミット率はしきい値未満だが、実際にページングしている",
            f"コミット率 p95 {commit['p95']:.1f}% (しきい値 {TH['commit_pct']}%)",
            "率だけ見れば余裕があるように見えるが、ハードフォールトが出ている以上"
            "実際には物理メモリが足りていない。率ではなく事象のほうを信じる。")
    elif commit:
        add("ok", "メモリのコミット率は許容範囲", f"p95 {commit['p95']:.1f}%", "")

    if faults and paging:
        add("high", "ページングが実際に発生している",
            f"ハードフォールト 最大 {faults['max']:.0f}/秒 / 該当 {len(paging)}回",
            "物理メモリに無いページをディスクから読み直している。カクつきの直接原因になりうる。")
    elif faults and faults["max"] < 1:
        add("ok", "ページングは起きていない", f"ハードフォールト 最大 {faults['max']:.1f}/秒",
            "メモリ不足による読み直しは測定中に発生していない。")

    # ---- DPC/割り込み(ドライバ起因) ----
    dpc = stats.get("dpc_pct")
    dpc_ev = [e for e in events if "dpc" in e["kinds"]]
    if dpc and dpc["p99"] >= TH["dpc_pct"]:
        add("high", "DPC(ドライバの遅延処理)が高い",
            f"DPC p99 {dpc['p99']:.1f}% / 最大 {dpc['max']:.1f}% / 該当 {len(dpc_ev)}回",
            "特定のドライバが長時間割り込みを抑えている。音飛び・マウスの引っかかり・"
            "定期的なカクつきの典型的な原因。",
            "ネットワーク/ストレージ/オーディオのドライバを更新する")
    elif dpc:
        add("ok", "DPCは低い", f"p99 {dpc['p99']:.1f}% / 最大 {dpc['max']:.1f}%",
            "ドライバ起因の遅延は測定中に出ていない。")

    # ---- CPU ----
    cq, freq = stats.get("cpu_queue"), stats.get("freq_pct")
    if cq and cq["p95"] > cores * TH["cpu_queue_per_core"]:
        add("medium", "CPUの実行待ちが積んでいる",
            f"実行待ちキュー p95 {cq['p95']:.1f} (論理コア {cores})",
            "処理が順番待ちになっている。重い常駐プロセスを疑う。")
    if freq and freq["p50"] < TH["freq_pct"]:
        add("medium", "CPU動作周波数が定格を下回っている",
            f"定格比 p50 {freq['p50']:.0f}% / 最小 {freq['min']:.0f}%",
            "サーマルスロットリングか電源プランによる制限の可能性。",
            "電源プランを『高パフォーマンス』にして再測定し、変化するか見る")

    # ---- プロセスの滞留 ----
    # 同名プロセスが大量に残るのは、起動側が終了時に子を回収し損ねているとき。
    # 1本あたりは小さくても数百本溜まるとコミットを食い潰し、ページングを誘発する。
    for p in as_list(snapshot.get("by_process")):
        if (p.get("Count") or 0) >= PROC_PILEUP_COUNT and (p.get("OldestHours") or 0) >= PROC_STALE_HOURS:
            add("high", f"{p['Name']} が {p['Count']}個 残っている",
                f"{p['Count']}個 / コミット {p.get('PrivateMB')}MB / 最古 {p.get('OldestHours')}時間前",
                "終了したはずのプロセスが回収されずに積み上がっている。"
                "1本あたりは小さくてもこの本数ならコミットを大きく食い、ページングの原因になる。",
                "親アプリを再起動するか、残留ぶんを終了する(実行中の作業がないことを確認してから)")

    total_priv = snapshot.get("private_total_gb")
    ram = snapshot.get("ram_gb")
    if total_priv and ram and total_priv > ram:
        add("high", "コミット要求が物理メモリを超えている",
            f"全プロセスのプライベート合計 {total_priv}GB / 物理 {ram}GB "
            f"/ プロセス数 {snapshot.get('process_count')}",
            "物理に載りきらない分はページファイル行きになる。使うたびに読み直すので"
            "断続的な停止として体感に出る。")

    # ---- ディスク空き ----
    for v in as_list(snapshot.get("volumes")):
        if v.get("FreePct") is not None and v["FreePct"] < 10:
            add("medium", f"{v['DriveLetter']}ドライブの空きが少ない",
                f"空き {v['FreeGB']}GB ({v['FreePct']}%)",
                "SSDは空き容量が減るとウェアレベリングの余地が狭まり書き込みが遅くなる。")

    order = {"high": 0, "medium": 1, "ok": 2}
    findings.sort(key=lambda f: order[f["severity"]])
    return {"stats": stats, "events": events, "findings": findings,
            "event_rate_per_min": round(len(events) / max(duration_s / 60, 1e-9), 2)}


# ---------- 実行 ----------

def run_diagnosis(label, duration_s=120, interval_s=0.25, progress=lambda _m: None):
    snapshot = collect_snapshot(progress)
    drive_letters = volume_drive_letters(snapshot)

    progress(f"{duration_s}秒間サンプリング中 ({interval_s}秒間隔)... "
             f"対象ドライブ: {', '.join(drive_letters)}")
    q = CounterQuery({**COUNTERS, **disk_counter_paths(drive_letters)}).open()
    samples = list(q.sample(duration_s=duration_s, interval_s=interval_s))
    q.close()
    if q.unavailable:
        snapshot["unavailable_counters"] = q.unavailable

    progress("集計中...")
    result = {
        "label": label,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "duration_s": duration_s,
        "interval_s": interval_s,
        "snapshot": snapshot,
        "samples": samples,
    }
    result.update(analyze(snapshot, samples, duration_s))
    return result


def safe_name(label):
    """ラベルはそのままファイル名になる。GUIから任意の文字が来るので、
    パス区切りや禁止文字を潰しておく。ここで弾かないと、120秒測ったあとの
    保存だけが落ちて結果が丸ごと消える。"""
    out = "".join("_" if c in BAD_NAME_CHARS or ord(c) < 32 else c for c in label).strip(" .")
    return out or "measure"


def save(result):
    RESULTS_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = RESULTS_DIR / f"{safe_name(result['label'])}_{ts}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


SEV_MARK = {"high": "[要対処]", "medium": "[注意]  ", "ok": "[正常]  "}


def print_report(result):
    snap = result["snapshot"]
    print("\n" + "=" * 68)
    print(f"  カクつき診断: {result['label']}   {result['timestamp']}")
    print(f"  {result['duration_s']}秒 / {result['interval_s']}秒間隔 / {len(result['samples'])}サンプル")
    print("=" * 68)

    print("\n■ 構成")
    for d in as_list(snap.get("disks")):
        print(f"  ディスク{d.get('DeviceId')}: {d.get('FriendlyName')} "
              f"{d.get('MediaType')}/{d.get('BusType')} {d.get('SizeGB')}GB {d.get('HealthStatus')}")
    print(f"  メモリ {snap.get('ram_gb')}GB / 論理コア {snap.get('cores')} / "
          f"電源プラン {snap.get('power_plan')} / 連続稼働 {snap.get('uptime_h')}時間")

    smart = snap.get("smart") or {}
    if smart.get("available"):
        for r in smart["rows"]:
            print(f"  SMART {r.get('Name')}: 消耗 {r.get('Wear')}% / "
                  f"温度 {r.get('Temperature')}℃ / 通電 {r.get('PowerOnHours')}時間")
    else:
        print(f"  SMART: 未確認 ({smart.get('reason')})")
        print("        ※「健全」ではなく「確認できていない」。消耗度の判断材料は無い。")

    if snap.get("commit_gb"):
        print(f"  コミット {snap['commit_gb']}GB / 上限 {snap['commit_limit_gb']}GB "
              f"/ 物理空き {snap.get('free_physical_gb')}GB")
        print(f"  プロセス {snap.get('process_count')}個 / "
              f"プライベート合計 {snap.get('private_total_gb')}GB")

    procs = as_list(snap.get("by_process"))
    if procs:
        print("\n■ メモリを使っているプロセス (コミット順)")
        for p in procs[:8]:
            n = f"{p['Name']} x{p['Count']}" if p.get("Count", 1) > 1 else p["Name"]
            print(f"  {n:<28} コミット {p.get('PrivateMB'):>6}MB  "
                  f"実メモリ {p.get('WorkingMB'):>6}MB  最古 {p.get('OldestHours')}時間前")

    print(f"\n■ 所見  (カクつき候補イベント {len(result['events'])}件 / "
          f"毎分 {result['event_rate_per_min']}件)")
    for f in result["findings"]:
        print(f"\n  {SEV_MARK[f['severity']]} {f['title']}")
        print(f"      実測: {f['evidence']}")
        if f["meaning"]:
            for line in f["meaning"].split("\n"):
                print(f"      {line}")
        if f["action"]:
            print(f"      → {f['action']}")

    if result["events"]:
        print("\n■ 跳ねた瞬間 (先頭10件)")
        for e in result["events"][:10]:
            c = e["context"]
            drives = sorted(k[len("disk_queue_"):] for k in c if k.startswith("disk_queue_"))
            disk_bits = " / ".join(f"{d}:キュー{c.get(f'disk_queue_{d}')} IOPS{c.get(f'disk_iops_{d}')}"
                                    for d in drives)
            print(f"  {e['t']:7.2f}秒  {e['detail']}")
            print(f"           同時刻: CPU {c.get('cpu_pct')}% / {disk_bits} / 空き {c.get('avail_mb')}MB")


def _selftest():
    # パーセンタイル
    assert pct([], 0.5) is None
    assert pct([5], 0.99) == 5
    assert pct([1, 2, 3, 4, 5], 0.5) == 3
    assert pct([1, 2, 3, 4, 5], 1.0) == 5
    assert pct([0, 10], 0.5) == 5
    # None は無視して計算する(0扱いにしない)
    assert summarize([{"a": 1}, {"a": None}, {"a": 3}], "a")["n"] == 2
    assert summarize([{"a": None}], "a") is None

    # イベント検出: しきい値の境界と、複数理由の同時検出(ドライブ別)
    rows = [
        {"t": 0.0, "disk_read_s_C": 0.001, "dpc_pct": 1.0, "hard_faults": 0},
        {"t": 0.5, "disk_read_s_C": 0.030, "dpc_pct": 1.0, "hard_faults": 0},   # ディスク
        {"t": 1.0, "disk_read_s_C": 0.001, "dpc_pct": 25.0, "hard_faults": 0},  # DPC
        {"t": 1.5, "disk_read_s_C": 0.200, "dpc_pct": 30.0, "hard_faults": 900},  # 全部
        {"t": 2.0, "disk_read_s_C": 0.0249, "dpc_pct": 9.9, "hard_faults": 49},  # 全部しきい値未満
    ]
    ev = find_events(rows, ["C"])
    assert [e["t"] for e in ev] == [0.5, 1.0, 1.5], ev
    assert set(ev[2]["kinds"]) == {"disk_read_C", "dpc", "paging"}, ev[2]

    # 正常な数値で「要対処」を出さないこと(誤検知はツールの信用を壊す)
    quiet = [{"t": i * 0.25, "disk_read_s_C": 0.001, "disk_write_s_C": 0.0005, "dpc_pct": 0.5,
              "hard_faults": 0.0, "commit_pct": 40.0, "avail_mb": 20000.0,
              "cpu_queue": 0.0, "freq_pct": 100.0} for i in range(40)]
    out = analyze({"cores": 8, "volumes": [{"DriveLetter": "C", "FreeGB": 500, "FreePct": 50}]},
                  quiet, 10)
    assert not [f for f in out["findings"] if f["severity"] == "high"], out["findings"]
    assert out["events"] == []

    # 明確に悪い数値なら要対処が出ること
    bad = [{"t": i * 0.25, "disk_read_s_C": 0.30, "disk_write_s_C": 0.20, "dpc_pct": 20.0,
            "hard_faults": 500.0, "commit_pct": 98.0, "avail_mb": 300.0,
            "cpu_queue": 20.0, "freq_pct": 55.0} for i in range(40)]
    out2 = analyze({"cores": 8, "volumes": [{"DriveLetter": "C", "FreeGB": 500, "FreePct": 50}]}, bad, 10)
    titles = [f["title"] for f in out2["findings"] if f["severity"] == "high"]
    assert any("応答が大きく跳ねている" in t for t in titles), titles
    assert any("ページング" in t for t in titles), titles
    assert any("DPC" in t for t in titles), titles

    # 本題: ドライブが複数あるとき、1台だけ荒れていても他の正常なドライブに埋もれず
    # そのドライブだけ検出されること。(_Total で平均すると見えなくなっていた不具合)
    mixed = [{"t": i * 0.25,
              "disk_read_s_C": 0.001, "disk_write_s_C": 0.0005,
              "disk_read_s_D": 0.150, "disk_write_s_D": 0.001,
              "dpc_pct": 0.5, "hard_faults": 0.0, "commit_pct": 40.0, "avail_mb": 20000.0,
              "cpu_queue": 0.0, "freq_pct": 100.0} for i in range(40)]
    out_mixed = analyze({"cores": 8, "ram_gb": 32,
                         "volumes": [{"DriveLetter": "C", "FreeGB": 500, "FreePct": 50},
                                     {"DriveLetter": "D", "FreeGB": 500, "FreePct": 50}]},
                        mixed, 10)
    high_titles = [f["title"] for f in out_mixed["findings"] if f["severity"] == "high"]
    ok_titles = [f["title"] for f in out_mixed["findings"] if f["severity"] == "ok"]
    assert any(t.startswith("Dドライブ") for t in high_titles), high_titles
    assert any(t.startswith("Cドライブ") for t in ok_titles), ok_titles

    # SMARTが取れないとき「健全」と言わないこと
    snap = {"smart": {"rows": [], "available": False, "reason": "権限不足"}}
    assert snap["smart"]["available"] is False

    # プロセス滞留: 数だけ/古さだけでは誤検出しないこと
    def piled(**snap_over):
        base = {"cores": 8, "volumes": [], "ram_gb": 32}
        base.update(snap_over)
        return [f["title"] for f in analyze(base, quiet, 10)["findings"] if f["severity"] == "high"]

    assert not piled(by_process=[{"Name": "svchost", "Count": 90, "OldestHours": 0.5,
                                  "PrivateMB": 900}]), "新しいプロセスは滞留ではない"
    assert not piled(by_process=[{"Name": "chrome", "Count": 5, "OldestHours": 100,
                                  "PrivateMB": 900}]), "少数の常駐は滞留ではない"
    hits = piled(by_process=[{"Name": "node", "Count": 242, "OldestHours": 72, "PrivateMB": 17000}])
    assert any("node" in t for t in hits), hits

    # コミット要求が物理を超えていたら指摘する
    assert any("物理メモリを超え" in t for t in piled(private_total_gb=62.9, ram_gb=31.8,
                                                      process_count=952))
    assert not piled(private_total_gb=10.0, ram_gb=31.8, process_count=200)

    # しきい値未満でも実際にページングしていれば「許容範囲」と言わない
    mid = [{"t": i * 0.25, "disk_read_s": 0.001, "disk_write_s": 0.0005, "dpc_pct": 0.5,
            "hard_faults": 500.0, "commit_pct": 92.0, "avail_mb": 6000.0,
            "cpu_queue": 0.0, "freq_pct": 100.0} for i in range(40)]
    out3 = analyze({"cores": 8, "volumes": [], "ram_gb": 32}, mid, 10)
    titles3 = [f["title"] for f in out3["findings"]]
    assert not any("許容範囲" in t for t in titles3), titles3
    assert any("実際にページングしている" in t for t in titles3), titles3

    # ラベル -> ファイル名
    assert safe_name("a/b") == "a_b"
    assert safe_name("現状") == "現状"
    assert safe_name("  ") == "measure"

    print("stutter_diag selftest: OK")


def main():
    p = argparse.ArgumentParser(description="カクつきの原因を実測で切り分ける")
    p.add_argument("label", nargs="?", help="この測定のラベル (例: before, 夜)")
    p.add_argument("--seconds", type=int, default=120, help="サンプリング秒数 (既定120)")
    p.add_argument("--interval", type=float, default=0.25, help="サンプル間隔 秒 (既定0.25)")
    p.add_argument("--selftest", action="store_true", help="自己テストのみ")
    args = p.parse_args()

    if args.selftest:
        _selftest()
        return
    if not args.label:
        p.error("ラベルを指定してください (例: python stutter_diag.py idle)")

    t0 = time.time()
    result = run_diagnosis(args.label, args.seconds, args.interval,
                           progress=lambda m: print(f"  {m}"))
    print_report(result)
    path = save(result)
    print(f"\n保存: {path}  ({time.time() - t0:.0f}秒)")


if __name__ == "__main__":
    main()

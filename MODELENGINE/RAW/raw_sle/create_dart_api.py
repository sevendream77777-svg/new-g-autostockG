# -*- coding: utf-8 -*-
"""
run_raw_sle_v49_api_v6_mp.py

목표
- 2015 4Q ~ 2025 3Q, 약 3,700 종목 대량 수집
- "무결성" 최우선: 깨진 CSV 방지 + 재시작/재개 + 일시 오류(TEMP_FAIL)만 재수집
- PASS 1: 8 프로세스 분기 분할 병렬 수집
- PASS 2: PASS 1에서 TEMP_FAIL만 2~3 프로세스로 재수집
- 단일 파일로 실행(한 번 실행으로 PASS1 -> PASS2 자동 진행)

사용 예 (PowerShell)
  python run_raw_sle_v49_api_v6_mp.py
    - 기본: PASS1(8) -> PASS2(3) 순서로 자동 실행

옵션
  python run_raw_sle_v49_api_v6_mp.py --workers_pass1 8 --workers_pass2 3
  python run_raw_sle_v49_api_v6_mp.py --mode pass1
  python run_raw_sle_v49_api_v6_mp.py --mode pass2
"""

import os
import sys
import time
import argparse
import traceback
import threading
import contextlib
import io
import re
from collections import Counter
from pathlib import Path
from datetime import datetime

import pandas as pd
import OpenDartReader

import multiprocessing as mp


# ==============================================================================
# [설정] 입력 파일 및 저장 경로
# ==============================================================================
INPUT_FILE = Path(r"G:\autostockG\MODELENGINE\RAW\krx_dart_intersection.csv")

BASE_DIR = Path(os.path.dirname(os.path.abspath(__file__)))
SAVE_ROOT = BASE_DIR / "raw_sle_date" / "dart_bulk_merged"
SAVE_ROOT.mkdir(parents=True, exist_ok=True)

PROGRESS_EVERY = 50
PROGRESS_REFRESH_SEC = 0.5
CSV_WRITE_RETRIES = 60
CSV_WRITE_RETRY_SLEEP = 1.0

KEY_PATHS = [
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\5se1117gmail_dart.txt"),
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\8sevendrenaver_dart.txt"),
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\6109_kitchennaver_dart.txt"),
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\7109kitchen109naver_dart.txt"),
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\opendart_apikey.txt"),
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\2slkdaum_dart.txt"),
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\3naver_dart.txt"),
    Path(r"C:\공유주방\!개인폴더\!이호정이사\각종key_appkey_decret\4se77777gmail_dart.txt"),
]


# ==============================================================================
# [유틸] 기간 생성
# ==============================================================================
def get_target_periods():
    """15년 4분기 ~ 25년 3분기 생성"""
    periods = []
    periods.append((2015, "11011", "4Q"))  # 2015년 사업보고서만

    for y in range(2016, 2025):
        periods.append((y, "11013", "1Q"))
        periods.append((y, "11012", "2Q"))
        periods.append((y, "11014", "3Q"))
        periods.append((y, "11011", "4Q"))

    for reprt, q_name in [("11013", "1Q"), ("11012", "2Q"), ("11014", "3Q")]:
        periods.append((2025, reprt, q_name))

    return periods


# ==============================================================================
# [Class] 키 매니저 (키 교체 및 관리)
# ==============================================================================
class KeyManager:
    def __init__(self, key_paths, verbose=True):
        self.api_keys = []
        self.invalid_keys = set()
        self.exhausted_keys = set()
        self.verbose = verbose
        self._load_keys(key_paths)
        if not self.api_keys:
            print("[Critical] 사용 가능한 API 키가 하나도 없습니다!")
            sys.exit(1)
        self.current_idx = 0
        self.dart_instance = OpenDartReader(self.api_keys[self.current_idx])

    def _load_keys(self, paths):
        for p in paths:
            if p.exists():
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        raw = f.read()
                        for k in re.split(r"\s+", raw):
                            k = k.strip()
                            if not k or k.startswith("#"):
                                continue
                            if k not in self.api_keys:
                                self.api_keys.append(k)
                except Exception:
                    pass
        if self.verbose:
            print(f"[Keys] Loaded {len(self.api_keys)} keys")

    def _move_key_to_end(self, key: str):
        self.api_keys = [k for k in self.api_keys if k != key] + [key]

    def _next_usable_index(self):
        n = len(self.api_keys)
        for offset in range(1, n + 1):
            idx = (self.current_idx + offset) % n
            key = self.api_keys[idx]
            if key in self.invalid_keys:
                continue
            if key in self.exhausted_keys:
                continue
            return idx
        return None

    def switch_key(self, sleep_sec=1.0):
        """키를 다음 것으로 교체하고 OpenDartReader 객체를 갱신"""
        old_key = self.api_keys[self.current_idx]
        self.current_idx = (self.current_idx + 1) % len(self.api_keys)
        new_key = self.api_keys[self.current_idx]

        if self.verbose:
            print(f"\n[Key Rotation] 키 교체! (Index: {self.current_idx})")
            print(f"Old: ...{old_key[-5:]} -> New: ...{new_key[-5:]}")

        self.dart_instance = OpenDartReader(new_key)
        time.sleep(max(0.0, float(sleep_sec)))
        return self.dart_instance

    def get_dart(self):
        return self.dart_instance

    def rotate_on_issue(self, reason: str, sleep_sec: float = 1.0):
        """키 이슈(020/인증오류) 발생 시 현재 키를 뒤로 보내고 다음 키로 전환"""
        key = self.api_keys[self.current_idx]
        if reason == "KEY_OR_AUTH":
            self.invalid_keys.add(key)
        else:
            self.exhausted_keys.add(key)

        self._move_key_to_end(key)
        idx = self._next_usable_index()
        if idx is None:
            raise RuntimeError("ALL_KEYS_EXHAUSTED")

        self.current_idx = idx
        new_key = self.api_keys[self.current_idx]
        if self.verbose:
            print(f"\n[Key Rotation] 키 교체! (Index: {self.current_idx})")
            print(f"Old: ...{key[-5:]} -> New: ...{new_key[-5:]}")
        self.dart_instance = OpenDartReader(new_key)
        time.sleep(max(0.0, float(sleep_sec)))
        return self.dart_instance


# ==============================================================================
# [Class] 체크포인트 매니저 (STATUS 기반)
# ==============================================================================
class StatusCheckpoint:
    """
    파일 포맷 (TSV)
      YEAR \t REPRT_CODE \t CORP_CODE \t STATUS \t UPDATED_AT \t NOTE
    STATUS: SUCCESS | NO_DATA | TEMP_FAIL | HARD_FAIL
    """

    def __init__(self, filepath: Path, verbose: bool = True):
        self.filepath = filepath
        self.finished = {}  # key -> status
        self.verbose = verbose
        self._load()

    @staticmethod
    def make_key(year, reprt, corp_code):
        return f"{year}|{reprt}|{corp_code}"

    def _load(self):
        if not self.filepath.exists():
            return
        try:
            with open(self.filepath, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    parts = line.split("\t")
                    if len(parts) < 4:
                        continue
                    year, reprt, corp, status = parts[0], parts[1], parts[2], parts[3]
                    k = self.make_key(year, reprt, corp)
                    self.finished[k] = status
            if self.verbose:
                print(f"[Resume] {self.filepath.name}: 기존 기록 {len(self.finished)}건 로드됨.")
        except Exception as e:
            print(f"[Warning] 체크포인트 로드 실패: {self.filepath} / {e}")

    def get_status(self, year, reprt, corp_code):
        k = self.make_key(str(year), str(reprt), str(corp_code))
        return self.finished.get(k)

    def is_final(self, status: str):
        # PASS1/PASS2에서 재수집하지 않을 상태
        return status in ("SUCCESS", "NO_DATA", "HARD_FAIL")

    def should_skip(self, year, reprt, corp_code, pass_mode: str):
        """
        pass_mode:
          - "pass1": SUCCESS/NO_DATA/HARD_FAIL 은 스킵, TEMP_FAIL 은 스킵하지 않음(재수집 가능)
          - "pass2": SUCCESS/NO_DATA/HARD_FAIL 스킵, TEMP_FAIL 만 대상으로 처리
        """
        s = self.get_status(year, reprt, corp_code)
        if s is None:
            return False
        if pass_mode == "pass2":
            return s != "TEMP_FAIL"
        # pass1: 이미 성공/데이터없음/하드실패면 스킵, temp_fail은 다시 시도 가능
        return self.is_final(s)

    def mark(self, year, reprt, corp_code, status: str, note: str = ""):
        year = str(year)
        reprt = str(reprt)
        corp_code = str(corp_code).zfill(8)
        status = str(status)

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = "\t".join([year, reprt, corp_code, status, now, (note or "").replace("\t", " ")])
        try:
            with open(self.filepath, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as e:
            print(f"[Warning] 체크포인트 기록 실패: {e}")
            return

        k = self.make_key(year, reprt, corp_code)
        self.finished[k] = status


# ==============================================================================
# [Core] 수집 로직
# ==============================================================================
@contextlib.contextmanager
def capture_output():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        yield buf


def extract_dart_status(df, output_text: str):
    status = None
    message = None

    if isinstance(df, dict) and df.get("status"):
        status = str(df.get("status"))
        message = str(df.get("message") or "")
        return status, message

    if output_text:
        status_matches = re.findall(r"['\"]status['\"]\s*:\s*['\"]?(\d{3})['\"]?", output_text)
        if status_matches:
            status = status_matches[-1]
        msg_matches = re.findall(r"['\"]message['\"]\s*:\s*['\"]([^'\\\"]+)['\"]", output_text)
        if msg_matches:
            message = msg_matches[-1]

    return status, message


_FINSTATE_SUPPORTS_FS_DIV = True


def call_finstate(dart, corp_code, year, reprt_code, fs_div):
    global _FINSTATE_SUPPORTS_FS_DIV
    if _FINSTATE_SUPPORTS_FS_DIV:
        try:
            return dart.finstate(corp_code, year, reprt_code, fs_div)
        except TypeError as e:
            if "positional" in str(e):
                _FINSTATE_SUPPORTS_FS_DIV = False
            else:
                raise
    return dart.finstate(corp_code, year, reprt_code)


def fetch_hybrid(dart, corp_code, year, reprt_code, quiet: bool = False):
    """강제 수집 로직 (All_CFS -> All_OFS -> Std_CFS -> Std_OFS)"""
    last_exception = None
    try:
        with capture_output() as cap:
            df = dart.finstate_all(corp_code, year, reprt_code, "CFS")
        output_text = cap.getvalue()
        if not quiet and output_text:
            print(output_text, end="")
        status, message = extract_dart_status(df, output_text)
        if status and status != "000":
            if status == "013":
                df = None
            else:
                raise RuntimeError(f"DART_STATUS_{status} {message}")
        if df is not None and not df.empty:
            return df, "All_CFS"
    except Exception as e:
        if "DART_STATUS_" in str(e):
            raise
        last_exception = e

    try:
        with capture_output() as cap:
            df = dart.finstate_all(corp_code, year, reprt_code, "OFS")
        output_text = cap.getvalue()
        if not quiet and output_text:
            print(output_text, end="")
        status, message = extract_dart_status(df, output_text)
        if status and status != "000":
            if status == "013":
                df = None
            else:
                raise RuntimeError(f"DART_STATUS_{status} {message}")
        if df is not None and not df.empty:
            return df, "All_OFS"
    except Exception as e:
        if "DART_STATUS_" in str(e):
            raise
        last_exception = e

    try:
        with capture_output() as cap:
            df = call_finstate(dart, corp_code, year, reprt_code, "CFS")
        output_text = cap.getvalue()
        if not quiet and output_text:
            print(output_text, end="")
        status, message = extract_dart_status(df, output_text)
        if status and status != "000":
            if status == "013":
                df = None
            else:
                raise RuntimeError(f"DART_STATUS_{status} {message}")
        if df is not None and not df.empty:
            return df, "Std_CFS"
    except Exception as e:
        if "DART_STATUS_" in str(e):
            raise
        last_exception = e

    try:
        with capture_output() as cap:
            df = call_finstate(dart, corp_code, year, reprt_code, "OFS")
        output_text = cap.getvalue()
        if not quiet and output_text:
            print(output_text, end="")
        status, message = extract_dart_status(df, output_text)
        if status and status != "000":
            if status == "013":
                df = None
            else:
                raise RuntimeError(f"DART_STATUS_{status} {message}")
        if df is not None and not df.empty:
            return df, "Std_OFS"
    except Exception as e:
        if "DART_STATUS_" in str(e):
            raise
        last_exception = e

    if last_exception is not None:
        raise last_exception

    return None, "Fail"


def classify_error(e: Exception):
    """
    에러 메시지 기반 분류:
      - TEMP_FAIL: 네트워크/타임아웃/429/Limit/JSON decode 등 일시적 가능성 높은 것
      - HARD_FAIL: 그 외
    """
    msg = str(e)
    m = msg.lower()

    temp_signals = [
        "429",
        "limit",
        "일일",
        "초과",
        "too many",
        "temporar",
        "timeout",
        "timed out",
        "connection",
        "connection aborted",
        "connection reset",
        "remote end closed",
        "bad gateway",
        "gateway",
        "service unavailable",
        "502",
        "503",
        "504",
        "jsondecodeerror",
        "json decode",
        "chunkedencodingerror",
        "read timed out",
        "max retries",
    ]
    key_signals = [
        "등록되지 않은",
        "기본정보",
        "apikey",
        "api key",
        "인증",
        "권한",
    ]

    # DART 한도초과(020)는 반드시 TEMP_FAIL로 처리(키교체 트리거)
    if ("dart_status_020" in m) or ("사용한도" in msg) or ("020" in msg and "초과" in msg):
        return "TEMP_FAIL", "TEMPORARY"
    if ("dart_status_010" in m) or ("dart_status_011" in m):
        return "TEMP_FAIL", "KEY_OR_AUTH"
    if any(s in msg for s in key_signals):
        return "TEMP_FAIL", "KEY_OR_AUTH"
    if any(s in m for s in temp_signals) or any(s in msg for s in temp_signals):
        return "TEMP_FAIL", "TEMPORARY"
    return "HARD_FAIL", "UNKNOWN"


def is_key_issue(e: Exception, reason: str) -> bool:
    msg = str(e)
    if reason == "KEY_OR_AUTH":
        return True
    return "dart_status_020" in msg.lower()


def ensure_dirs(worker_dir: Path):
    worker_dir.mkdir(parents=True, exist_ok=True)
    (worker_dir / "logs").mkdir(parents=True, exist_ok=True)
    (worker_dir / "data").mkdir(parents=True, exist_ok=True)


def load_targets(input_file: Path):
    df = pd.read_csv(input_file, dtype=str)
    # 기대 컬럼: code, corp_code, corp_name
    for col in ("code", "corp_code", "corp_name"):
        if col not in df.columns:
            raise RuntimeError(f"입력 파일에 필요한 컬럼이 없습니다: {col}")
    # 정규화
    df["code"] = df["code"].astype(str).str.zfill(6)
    df["corp_code"] = df["corp_code"].astype(str).str.zfill(8)
    df["corp_name"] = df["corp_name"].astype(str)
    return df[["code", "corp_code", "corp_name"]].copy()


def write_log_line(path: Path, line: str):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def emit_progress(
    progress_queue,
    pass_name: str,
    worker_id: int,
    year,
    reprt,
    q_name,
    success: int,
    no_data: int,
    temp_fail: int,
    hard_fail: int,
    key_rotate: int,
):
    if progress_queue is None:
        return
    progress_queue.put(
        {
            "pass": pass_name,
            "worker": int(worker_id),
            "year": str(year),
            "reprt": str(reprt),
            "q_name": str(q_name),
            "success": int(success),
            "no_data": int(no_data),
            "temp_fail": int(temp_fail),
            "hard_fail": int(hard_fail),
            "key_rotate": int(key_rotate),
        }
    )


def _format_progress_line(pass_name: str, states: dict, last_event: dict):
    if not states:
        return f"{pass_name} | waiting..."
    total_success = sum(s.get("success", 0) for s in states.values())
    total_no_data = sum(s.get("no_data", 0) for s in states.values())
    total_temp = sum(s.get("temp_fail", 0) for s in states.values())
    total_hard = sum(s.get("hard_fail", 0) for s in states.values())
    total_key = sum(s.get("key_rotate", 0) for s in states.values())
    if last_event:
        now = f"W{last_event.get('worker', 0):02d} {last_event.get('year', '')} {last_event.get('q_name', '')}"
    else:
        now = "W-- ---- --"
    return (
        f"{pass_name} | NOW {now} | TOTAL "
        f"S:{total_success} ND:{total_no_data} TF:{total_temp} HF:{total_hard} KR:{total_key}"
    )


def progress_monitor(pass_name: str, progress_queue):
    states = {}
    last_event = None
    last_len = 0
    last_print = 0.0
    while True:
        msg = progress_queue.get()
        if msg is None:
            break
        if not isinstance(msg, dict):
            continue
        states[msg.get("worker")] = msg
        last_event = msg
        now = time.time()
        if now - last_print < PROGRESS_REFRESH_SEC:
            continue
        line = _format_progress_line(pass_name, states, last_event)
        if len(line) < last_len:
            line = line + (" " * (last_len - len(line)))
        sys.stdout.write("\r" + line)
        sys.stdout.flush()
        last_len = len(line)
        last_print = now
    if states:
        line = _format_progress_line(pass_name, states, last_event)
        if len(line) < last_len:
            line = line + (" " * (last_len - len(line)))
        sys.stdout.write("\r" + line + "\n")
        sys.stdout.flush()


def worker_pass1(
    worker_id: int,
    periods: list,
    targets_df: pd.DataFrame,
    workers_total: int,
    sleep_between_calls: float,
    progress_queue=None,
):
    """
    PASS1: 분기 목록(periods)을 이 워커가 처리.
    - 분기별 파일은 worker_dir/data/Data_v49_{year}_{q}.csv 로 생성
    - 체크포인트는 worker_dir/checkpoint_status.tsv
    """
    verbose = progress_queue is None
    worker_dir = SAVE_ROOT / f"PASS1_W{worker_id:02d}"
    ensure_dirs(worker_dir)
    ckpt_path = worker_dir / "checkpoint_status.tsv"
    ckpt = StatusCheckpoint(ckpt_path, verbose=verbose)

    log_err = worker_dir / "logs" / "errors.log"
    log_temp = worker_dir / "logs" / "temp_fail.log"
    log_hard = worker_dir / "logs" / "hard_fail.log"

    key_manager = KeyManager(KEY_PATHS, verbose=verbose)
    if verbose:
        print(f"[PASS1][W{worker_id:02d}] 시작. 담당 분기: {len(periods)}개 / 종목: {len(targets_df)}개")

    existing = Counter(ckpt.finished.values())
    success_count = existing.get("SUCCESS", 0)
    no_data_count = existing.get("NO_DATA", 0)
    temp_fail_count = existing.get("TEMP_FAIL", 0)
    hard_fail_count = existing.get("HARD_FAIL", 0)
    key_rotate_count = 0
    progress_tick = 0
    last_year, last_reprt, last_q_name = "", "", ""
    stop_worker = False

    batch_size = 10
    for (year, reprt, q_name) in periods:
        last_year, last_reprt, last_q_name = year, reprt, q_name
        out_file = worker_dir / "data" / f"Data_v49_{year}_{q_name}.csv"
        buffer_dfs = []
        buffer_marks = []  # (year, reprt, corp_code, status, note)

        if verbose:
            print(f"[PASS1][W{worker_id:02d}] ▶ {year} {q_name} (reprt={reprt})")
        emit_progress(
            progress_queue,
            "PASS1",
            worker_id,
            year,
            reprt,
            q_name,
            success_count,
            no_data_count,
            temp_fail_count,
            hard_fail_count,
            key_rotate_count,
        )

        for idx, row in targets_df.iterrows():
            code = row["code"]
            corp_code = row["corp_code"]
            corp_name = row["corp_name"]

            # PASS1: SUCCESS/NO_DATA/HARD_FAIL 은 스킵, TEMP_FAIL은 다시 시도 가능
            if ckpt.should_skip(year, reprt, corp_code, pass_mode="pass1"):
                continue
            if stop_worker:
                break

            # 호출 (PASS1은 1회 시도만 수행)
            try:
                dart = key_manager.get_dart()
                df, method = fetch_hybrid(dart, corp_code, year, reprt, quiet=not verbose)

                if df is not None and not df.empty:
                    df.insert(0, "my_stock_code", code)
                    df.insert(1, "my_corp_name", corp_name)
                    df.insert(2, "collect_method", method)
                    df.insert(3, "target_year", year)
                    df.insert(4, "target_quarter", q_name)

                    buffer_dfs.append(df)
                    buffer_marks.append((year, reprt, corp_code, "SUCCESS", method))
                    success_count += 1
                    if verbose:
                        print(f"[PASS1][W{worker_id:02d}] [{code}] {corp_name[:8]}.. : 성공 ({method})")
                else:
                    # 모두 비면: NO_DATA로 확정 (PASS2 대상 아님)
                    buffer_marks.append((year, reprt, corp_code, "NO_DATA", "No XBRL/Empty"))
                    no_data_count += 1
                    if verbose:
                        print(f"[PASS1][W{worker_id:02d}] [{code}] {corp_name[:8]}.. : 데이터 없음 (NO_DATA)")

            except Exception as e:
                status, reason = classify_error(e)
                if status == "TEMP_FAIL":
                    write_log_line(log_temp, f"{year}\t{reprt}\t{corp_code}\t{code}\t{corp_name}\t{reason}\t{str(e)[:200]}")
                    buffer_marks.append((year, reprt, corp_code, "TEMP_FAIL", reason))
                    temp_fail_count += 1
                    if is_key_issue(e, reason):
                        try:
                            key_manager.rotate_on_issue(reason, sleep_sec=0.2)
                            key_rotate_count += 1
                        except Exception:
                            write_log_line(
                                log_err,
                                f"{year}\t{reprt}\t{corp_code}\t{code}\t{corp_name}\tALL_KEYS_EXHAUSTED\t{str(e)[:200]}",
                            )
                            stop_worker = True
                    if verbose:
                        print(f"[PASS1][W{worker_id:02d}] [{code}] TEMP_FAIL({reason}): {str(e)[:120]}")
                else:
                    write_log_line(log_hard, f"{year}\t{reprt}\t{corp_code}\t{code}\t{corp_name}\t{reason}\t{str(e)[:400]}")
                    buffer_marks.append((year, reprt, corp_code, "HARD_FAIL", reason))
                    hard_fail_count += 1
                    if verbose:
                        print(f"[PASS1][W{worker_id:02d}] [{code}] HARD_FAIL(Skip): {str(e)[:120]}")

            progress_tick += 1
            if progress_queue is not None and (progress_tick % PROGRESS_EVERY == 0):
                emit_progress(
                    progress_queue,
                    "PASS1",
                    worker_id,
                    year,
                    reprt,
                    q_name,
                    success_count,
                    no_data_count,
                    temp_fail_count,
                    hard_fail_count,
                    key_rotate_count,
                )

            # 호출 간 기본 대기(너무 공격적으로 치면 제한+TEMP_FAIL 증가)
            if sleep_between_calls > 0:
                time.sleep(float(sleep_between_calls))

            # 배치 flush
            if len(buffer_marks) >= batch_size:
                flush_batch(out_file, ckpt, buffer_dfs, buffer_marks, verbose=verbose)
                buffer_dfs, buffer_marks = [], []

        # 분기 마지막 flush
        if buffer_marks:
            flush_batch(out_file, ckpt, buffer_dfs, buffer_marks, verbose=verbose)
        if stop_worker:
            break

    emit_progress(
        progress_queue,
        "PASS1",
        worker_id,
        last_year,
        last_reprt,
        last_q_name,
        success_count,
        no_data_count,
        temp_fail_count,
        hard_fail_count,
        key_rotate_count,
    )
    if verbose:
        print(f"[PASS1][W{worker_id:02d}] 종료.")


def flush_batch(out_file: Path, ckpt: StatusCheckpoint, buffer_dfs: list, buffer_marks: list, verbose=True):
    """
    무결성 핵심:
      - SUCCESS는 CSV 저장이 끝난 뒤에만 SUCCESS로 체크포인트 기록
      - NO_DATA/TEMP_FAIL/HARD_FAIL은 CSV와 무관하게 바로 기록 가능하지만,
        "한 번의 flush"에 묶어서 기록해 I/O를 줄임
    """
    # 1) SUCCESS 데이터가 있으면 먼저 파일 저장
    if buffer_dfs:
        merged = pd.concat(buffer_dfs, ignore_index=True)
        mode = "a" if out_file.exists() else "w"
        header = not out_file.exists()
        for attempt in range(1, CSV_WRITE_RETRIES + 1):
            try:
                merged.to_csv(out_file, index=False, encoding="utf-8-sig", mode=mode, header=header)
                break
            except PermissionError:
                if attempt >= CSV_WRITE_RETRIES:
                    raise
                time.sleep(CSV_WRITE_RETRY_SLEEP)

    # 2) 파일 저장 완료 후 체크포인트 기록
    for (year, reprt, corp_code, status, note) in buffer_marks:
        ckpt.mark(year, reprt, corp_code, status, note=note)

    if verbose:
        print(f">>> [Flush] {out_file.name}: marks={len(buffer_marks)}, dfs={len(buffer_dfs)}")


def collect_temp_fail_tasks_from_pass1():
    """
    PASS1 워커들의 checkpoint_status.tsv를 모두 읽어서 TEMP_FAIL만 tasks로 추출
    task: (year, reprt, q_name, code, corp_code, corp_name)
    """
    periods_map = {(y, r): q for (y, r, q) in get_target_periods()}
    tasks = []

    for p in sorted(SAVE_ROOT.glob("PASS1_W*/checkpoint_status.tsv")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    parts = line.split("\t")
                    if len(parts) < 4:
                        continue
                    year, reprt, corp_code, status = parts[0], parts[1], parts[2], parts[3]
                    if status != "TEMP_FAIL":
                        continue
                    q_name = periods_map.get((int(year), str(reprt)))
                    if q_name is None:
                        # reprt->q 매핑 실패 시 스킵
                        continue
                    tasks.append((int(year), str(reprt), q_name, str(corp_code).zfill(8)))
        except Exception:
            continue

    if not tasks:
        return []

    # corp_code -> (code, corp_name) 조인 위해 targets 로드
    tdf = load_targets(INPUT_FILE)
    tmap = {r["corp_code"]: (r["code"], r["corp_name"]) for _, r in tdf.iterrows()}

    full = []
    for (year, reprt, q_name, corp_code) in tasks:
        if corp_code not in tmap:
            continue
        code, name = tmap[corp_code]
        full.append((year, reprt, q_name, code, corp_code, name))

    # 중복 제거 (여러 줄이 남을 수 있으니)
    uniq = {}
    for t in full:
        k = f"{t[0]}|{t[1]}|{t[4]}"
        uniq[k] = t
    return list(uniq.values())


def collect_done_keys_from_pass2():
    """
    PASS2 체크포인트 전체를 훑어 이미 완료된 작업 키를 모음.
    - SUCCESS/NO_DATA/HARD_FAIL만 완료로 간주
    - TEMP_FAIL은 재시도 대상이므로 제외
    """
    done = set()
    for p in sorted(SAVE_ROOT.glob("PASS2_W*/checkpoint_status.tsv")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    parts = line.split("\t")
                    if len(parts) < 4:
                        continue
                    year, reprt, corp_code, status = parts[0], parts[1], parts[2], parts[3]
                    if status == "TEMP_FAIL":
                        continue
                    done.add(f"{year}|{reprt}|{corp_code}")
        except Exception:
            continue
    return done


def worker_pass2(worker_id: int, tasks: list, sleep_between_calls: float, progress_queue=None):
    """
    PASS2: TEMP_FAIL만 재수집
    - PASS2 전용 디렉토리/체크포인트
    - 성공/데이터없음으로 전환하면 PASS2 체크포인트에 기록
    """
    verbose = progress_queue is None
    worker_dir = SAVE_ROOT / f"PASS2_W{worker_id:02d}"
    ensure_dirs(worker_dir)
    ckpt_path = worker_dir / "checkpoint_status.tsv"
    ckpt = StatusCheckpoint(ckpt_path, verbose=verbose)

    log_temp = worker_dir / "logs" / "temp_fail.log"
    log_hard = worker_dir / "logs" / "hard_fail.log"

    key_manager = KeyManager(KEY_PATHS, verbose=verbose)
    if verbose:
        print(f"[PASS2][W{worker_id:02d}] 시작. tasks={len(tasks)}")

    existing = Counter(ckpt.finished.values())
    success_count = existing.get("SUCCESS", 0)
    no_data_count = existing.get("NO_DATA", 0)
    temp_fail_count = existing.get("TEMP_FAIL", 0)
    hard_fail_count = existing.get("HARD_FAIL", 0)
    key_rotate_count = 0
    progress_tick = 0
    last_year, last_reprt, last_q_name = "", "", ""
    stop_worker = False

    batch_size = 10

    # PASS2는 "작업 단위별 파일"이 필요: year,q 별로 분기 파일로 저장
    # buffer를 파일별로 나누지 않고, flush 때마다 해당 out_file로 분기 저장
    buffer_by_file = {}  # out_file -> (dfs[], marks[])

    for (year, reprt, q_name, code, corp_code, corp_name) in tasks:
        last_year, last_reprt, last_q_name = year, reprt, q_name
        # PASS2는 자신 checkpoint 기준으로 TEMP_FAIL만 대상
        if ckpt.should_skip(year, reprt, corp_code, pass_mode="pass2"):
            continue
        if stop_worker:
            break

        out_file = worker_dir / "data" / f"Data_v49_{year}_{q_name}.csv"

        # 호출: PASS2는 재시도 1회만(키교체 한 번 후 마지막 시도)
        attempts = 0
        max_attempts = 2

        while attempts < max_attempts:
            attempts += 1
            try:
                dart = key_manager.get_dart()
                df, method = fetch_hybrid(dart, corp_code, year, reprt, quiet=not verbose)

                if df is not None and not df.empty:
                    df.insert(0, "my_stock_code", code)
                    df.insert(1, "my_corp_name", corp_name)
                    df.insert(2, "collect_method", method)
                    df.insert(3, "target_year", year)
                    df.insert(4, "target_quarter", q_name)

                    add_to_buffer(buffer_by_file, out_file, df, (year, reprt, corp_code, "SUCCESS", method))
                    success_count += 1
                    if verbose:
                        print(f"[PASS2][W{worker_id:02d}] [{code}] {corp_name[:8]}.. : 성공 ({method})")
                else:
                    add_to_buffer(buffer_by_file, out_file, None, (year, reprt, corp_code, "NO_DATA", "No XBRL/Empty"))
                    no_data_count += 1
                    if verbose:
                        print(f"[PASS2][W{worker_id:02d}] [{code}] {corp_name[:8]}.. : 데이터 없음 (NO_DATA)")

                progress_tick += 1
                if progress_queue is not None and (progress_tick % PROGRESS_EVERY == 0):
                    emit_progress(
                        progress_queue,
                        "PASS2",
                        worker_id,
                        year,
                        reprt,
                        q_name,
                        success_count,
                        no_data_count,
                        temp_fail_count,
                        hard_fail_count,
                        key_rotate_count,
                    )
                break

            except Exception as e:
                status, reason = classify_error(e)
                if status == "TEMP_FAIL":
                    temp_fail_count += 1
                    write_log_line(log_temp, f"{year}\t{reprt}\t{corp_code}\t{code}\t{corp_name}\t{reason}\t{str(e)[:200]}")
                    if attempts < max_attempts:
                        if is_key_issue(e, reason):
                            try:
                                key_manager.rotate_on_issue(reason, sleep_sec=1.5)
                                key_rotate_count += 1
                            except Exception:
                                add_to_buffer(buffer_by_file, out_file, None, (year, reprt, corp_code, "TEMP_FAIL", reason))
                                stop_worker = True
                                break
                        emit_progress(
                            progress_queue,
                            "PASS2",
                            worker_id,
                            year,
                            reprt,
                            q_name,
                            success_count,
                            no_data_count,
                            temp_fail_count,
                            hard_fail_count,
                            key_rotate_count,
                        )
                        time.sleep(max(0.0, float(sleep_between_calls)))
                        continue
                    # 마지막 시도에서도 TEMP_FAIL이면 TEMP_FAIL 유지
                    add_to_buffer(buffer_by_file, out_file, None, (year, reprt, corp_code, "TEMP_FAIL", reason))
                    if verbose:
                        print(f"[PASS2][W{worker_id:02d}] [{code}] TEMP_FAIL 유지: {str(e)[:120]}")
                    break
                else:
                    write_log_line(log_hard, f"{year}\t{reprt}\t{corp_code}\t{code}\t{corp_name}\t{reason}\t{str(e)[:400]}")
                    add_to_buffer(buffer_by_file, out_file, None, (year, reprt, corp_code, "HARD_FAIL", reason))
                    hard_fail_count += 1
                    progress_tick += 1
                    if verbose:
                        print(f"[PASS2][W{worker_id:02d}] [{code}] HARD_FAIL: {str(e)[:120]}")
                    if progress_queue is not None and (progress_tick % PROGRESS_EVERY == 0):
                        emit_progress(
                            progress_queue,
                            "PASS2",
                            worker_id,
                            year,
                            reprt,
                            q_name,
                            success_count,
                            no_data_count,
                            temp_fail_count,
                            hard_fail_count,
                            key_rotate_count,
                        )
                    break

        if sleep_between_calls > 0:
            time.sleep(float(sleep_between_calls))

        # flush 조건: 전체 누적 marks가 batch_size 이상이면 flush
        if total_marks(buffer_by_file) >= batch_size:
            flush_buffers_map(buffer_by_file, ckpt, verbose=verbose)
            buffer_by_file.clear()

    # 남은 flush
    if buffer_by_file:
        flush_buffers_map(buffer_by_file, ckpt, verbose=verbose)
        buffer_by_file.clear()

    emit_progress(
        progress_queue,
        "PASS2",
        worker_id,
        last_year,
        last_reprt,
        last_q_name,
        success_count,
        no_data_count,
        temp_fail_count,
        hard_fail_count,
        key_rotate_count,
    )
    if verbose:
        print(f"[PASS2][W{worker_id:02d}] 종료.")


def add_to_buffer(buf_map: dict, out_file: Path, df_or_none, mark_tuple):
    if out_file not in buf_map:
        buf_map[out_file] = ([], [])
    dfs, marks = buf_map[out_file]
    if df_or_none is not None:
        dfs.append(df_or_none)
    marks.append(mark_tuple)


def total_marks(buf_map: dict):
    s = 0
    for _, (_, marks) in buf_map.items():
        s += len(marks)
    return s


def flush_buffers_map(buf_map: dict, ckpt: StatusCheckpoint, verbose=True):
    for out_file, (dfs, marks) in buf_map.items():
        flush_batch(out_file, ckpt, dfs, marks, verbose=verbose)


# ==============================================================================
# [Orchestrator] PASS1 분기 분할 / PASS2 TEMP_FAIL 분할
# ==============================================================================
def split_periods_into_workers(periods: list, n_workers: int):
    """
    분기 개수 기준 라운드로빈 분배(균등)
    """
    buckets = [[] for _ in range(n_workers)]
    for i, p in enumerate(periods):
        buckets[i % n_workers].append(p)
    return buckets


def split_tasks(tasks: list, n_workers: int):
    buckets = [[] for _ in range(n_workers)]
    for i, t in enumerate(tasks):
        buckets[i % n_workers].append(t)
    return buckets


def run_pass1(workers_pass1: int, sleep_between_calls: float, progress_mode: str):
    periods = get_target_periods()
    targets_df = load_targets(INPUT_FILE)

    buckets = split_periods_into_workers(periods, workers_pass1)

    progress_queue = None
    monitor_thread = None
    if progress_mode == "on" and sys.stdout.isatty():
        progress_queue = mp.Queue()
        monitor_thread = threading.Thread(
            target=progress_monitor,
            args=("PASS1", progress_queue),
            daemon=True,
        )
        monitor_thread.start()

    procs = []
    for w in range(workers_pass1):
        p = mp.Process(
            target=worker_pass1,
            args=(w + 1, buckets[w], targets_df, workers_pass1, sleep_between_calls, progress_queue),
            daemon=False,
        )
        p.start()
        procs.append(p)

    for p in procs:
        p.join()

    if progress_queue is not None:
        progress_queue.put(None)
        if monitor_thread is not None:
            monitor_thread.join()

    # PASS1 완료 마커
    with open(SAVE_ROOT / "PASS1_DONE.txt", "w", encoding="utf-8") as f:
        f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n")


def run_pass2(workers_pass2: int, sleep_between_calls: float, progress_mode: str):
    tasks = collect_temp_fail_tasks_from_pass1()
    done_keys = collect_done_keys_from_pass2()
    if done_keys:
        tasks = [t for t in tasks if f"{t[0]}|{t[1]}|{t[4]}" not in done_keys]
        print(f"[PASS2] TEMP_FAIL tasks 총 {len(tasks)}건 (skip_done={len(done_keys)})")
    else:
        print(f"[PASS2] TEMP_FAIL tasks 총 {len(tasks)}건")

    if not tasks:
        with open(SAVE_ROOT / "PASS2_DONE.txt", "w", encoding="utf-8") as f:
            f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n")
        return

    buckets = split_tasks(tasks, workers_pass2)

    progress_queue = None
    monitor_thread = None
    if progress_mode == "on" and sys.stdout.isatty():
        progress_queue = mp.Queue()
        monitor_thread = threading.Thread(
            target=progress_monitor,
            args=("PASS2", progress_queue),
            daemon=True,
        )
        monitor_thread.start()

    procs = []
    for w in range(workers_pass2):
        p = mp.Process(
            target=worker_pass2,
            args=(w + 1, buckets[w], sleep_between_calls, progress_queue),
            daemon=False,
        )
        p.start()
        procs.append(p)

    for p in procs:
        p.join()

    if progress_queue is not None:
        progress_queue.put(None)
        if monitor_thread is not None:
            monitor_thread.join()

    with open(SAVE_ROOT / "PASS2_DONE.txt", "w", encoding="utf-8") as f:
        f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n")


# ==============================================================================
# [Main]
# ==============================================================================
def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["all", "pass1", "pass2"], default="all")
    ap.add_argument("--workers_pass1", type=int, default=8)
    ap.add_argument("--workers_pass2", type=int, default=3)
    ap.add_argument("--sleep_pass1", type=float, default=0.05)  # 너무 낮추면 제한/실패 증가
    ap.add_argument("--sleep_pass2", type=float, default=0.15)  # 복구는 더 보수적으로
    ap.add_argument("--progress", choices=["on", "off"], default="on")
    return ap.parse_args()


def main():
    if not INPUT_FILE.exists():
        print(f"[Error] 입력 파일이 없습니다: {INPUT_FILE}")
        return

    args = parse_args()

    print("=" * 80)
    print("[Run] DART V49 MP Collector")
    print(f"  mode={args.mode}")
    print(f"  workers_pass1={args.workers_pass1}, workers_pass2={args.workers_pass2}")
    print(f"  sleep_pass1={args.sleep_pass1}, sleep_pass2={args.sleep_pass2}")
    print(f"  progress={args.progress}")
    print(f"  SAVE_ROOT={SAVE_ROOT}")
    print("=" * 80)

    # Windows 안정성: spawn
    mp.freeze_support()

    if args.mode in ("all", "pass1"):
        print("\n[PASS1] 시작")
        run_pass1(args.workers_pass1, args.sleep_pass1, args.progress)
        print("[PASS1] 완료")

    if args.mode in ("all", "pass2"):
        # all 모드일 때 PASS1 미실행이면 경고
        if args.mode == "pass2" and not (SAVE_ROOT / "PASS1_DONE.txt").exists():
            print("[Warning] PASS1_DONE.txt가 없습니다. PASS1 결과가 없으면 PASS2는 의미가 없습니다.")
        print("\n[PASS2] 시작")
        run_pass2(args.workers_pass2, args.sleep_pass2, args.progress)
        print("[PASS2] 완료")

    print("\n[Done] 전체 종료")


if __name__ == "__main__":
    main()

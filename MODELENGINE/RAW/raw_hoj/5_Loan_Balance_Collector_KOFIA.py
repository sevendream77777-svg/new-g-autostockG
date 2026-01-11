# 61_Loan_Balance_Collector_KOFIA.py
# 8개 병렬(2년 단위) 수집기
#
# 기본 실행: 8개 워커(2010-2011, 2012-2013, ... , 2024-2025) 동시 실행
#   python 61_Loan_Balance_Collector_KOFIA.py
#
# 단일 워커 실행:
#   python 61_Loan_Balance_Collector_KOFIA.py --chunk 0
#
# 출력:
#   ./5_loan_balance_61KOFIA/YYYYMMDD/loan_STK.xlsx
#   ./5_loan_balance_61KOFIA/YYYYMMDD/loan_KSQ.xlsx

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

import pandas as pd
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError

URL = "https://freesis.kofia.or.kr/stat/FreeSIS.do?parentDivId=MSIS10000000000000&serviceId=STATSCU0100000140"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Whale/4.35.351.13 Safari/537.36"
)

OUT_ROOT_NAME = "5_loan_balance_61KOFIA"
TRADING_DAYS_CSV = "krx_trading_days_20100101_20251231.csv"

# 시장별 저장파일 (요청: loan_STK, loan_KSQ)
MARKETS = [
    ("KOSPI", "유가증권", "loan_STK.xlsx"),
    ("KOSDAQ", "코스닥", "loan_KSQ.xlsx"),
]

# 2년 단위 8개 청크(2010~2025)
CHUNKS_2Y: List[Tuple[int, int]] = [
    (20100101, 20111231),
    (20120101, 20131231),
    (20140101, 20151231),
    (20160101, 20171231),
    (20180101, 20191231),
    (20200101, 20211231),
    (20220101, 20231231),
    (20240101, 20251231),
]

# =========================
# 속도/안정성 파라미터
# =========================
HEADLESS = True

# 조회 후 결과 갱신 확인(너무 줄이면 "동일데이터" 위험)
RESULT_POLL_INTERVAL_SEC = 0.12
RESULT_READY_TIMEOUT_SEC = 12.0

DOWNLOAD_TIMEOUT_SEC = 30.0
PAGE_GOTO_TIMEOUT = 60000
CLICK_TIMEOUT = 8000

# 동시 8개이므로 최소 지터 유지 (너무 공격적으로 0으로 하면 서버/차단/캐시 위험 증가)
JITTER_MIN = 0.04
JITTER_MAX = 0.16

# 워커 시작 랜덤 딜레이(동시 폭주 완화)
WORKER_START_DELAY_SEC = (0.0, 3.0)

# 주기적 휴식(워커별)
REST_EVERY_N_DAYS = 180
REST_SEC_RANGE = (2.0, 5.0)

# 재시도
MAX_RETRY_SET_DATE = 3
MAX_RETRY_PER_MARKET = 3


def script_dir() -> Path:
    return Path(__file__).resolve().parent


def safe_mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def jitter(a: float = JITTER_MIN, b: float = JITTER_MAX) -> None:
    time.sleep(random.uniform(a, b))


def sha1_file(p: Path) -> str:
    h = hashlib.sha1()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def dump_debug(page, out_root: Path, tag: str, worker_tag: str) -> None:
    logs = out_root / "_logs" / worker_tag
    safe_mkdir(logs)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        page.screenshot(path=str(logs / f"debug_{tag}_{ts}.png"), full_page=True)
    except Exception:
        pass
    try:
        (logs / f"debug_{tag}_{ts}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass
    try:
        info = {"url": page.url, "title": page.title()}
        (logs / f"debug_{tag}_{ts}.json").write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def write_status(out_root: Path, status: Dict[str, Any], worker_tag: str) -> None:
    p = out_root / f"_status_{worker_tag}.json"
    p.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")


def load_trading_days(csv_path: Path) -> List[int]:
    df = pd.read_csv(csv_path)
    if "date" not in df.columns:
        raise RuntimeError(f"{csv_path.name}에 'date' 컬럼이 없습니다.")
    days = [int(x) for x in df["date"].tolist()]
    return days


def ensure_naeyeok_once(page) -> None:
    for _ in range(4):
        try:
            page.get_by_text("대차거래내역", exact=False).first.click(timeout=2500)
            time.sleep(0.35)
        except Exception:
            pass
        try:
            if page.get_by_text("종목명", exact=False).is_visible(timeout=1200):
                return
        except Exception:
            pass


def set_amount_unit_to_won(page) -> None:
    # 금액 단위를 '원'으로 최대한 강제
    try:
        page.get_by_role("button", name="원").click(timeout=800)
        return
    except Exception:
        pass
    try:
        loc = page.locator(
            "xpath=//*[contains(normalize-space(),'단위')]/following::*[contains(normalize-space(),'원')][1]"
        )
        if loc.count() > 0:
            loc.first.click(timeout=1000)
            return
    except Exception:
        pass
    try:
        page.get_by_text("원", exact=True).first.click(timeout=800)
    except Exception:
        pass


def force_set_date(page, yyyymmdd: int) -> bool:
    s = str(yyyymmdd)
    date_slash = f"{s[0:4]}/{s[4:6]}/{s[6:8]}"
    payload = {"dateSlash": date_slash, "dateNoSlash": s}

    js = r"""
    (payload) => {
      const dateSlash = payload.dateSlash;
      const dateNoSlash = payload.dateNoSlash;
      const kw = /date|dt|bas|ymd|기준|조회|일자/i;

      const inputs = Array.from(document.querySelectorAll('input'));
      const candidates = inputs.filter(el => {
        const meta = ((el.id||'') + ' ' + (el.name||'') + ' ' + (el.placeholder||'')).toLowerCase();
        const v = (el.value || '').trim();
        if (kw.test(meta)) return true;
        if (/^\d{4}\/\d{2}\/\d{2}$/.test(v)) return true;
        if (/^\d{8}$/.test(v)) return true;
        return false;
      });

      for (const el of candidates) {
        try { el.removeAttribute('readonly'); } catch(e) {}
        const meta = ((el.id||'') + ' ' + (el.name||'') + ' ' + (el.placeholder||'')).toLowerCase();
        const old = (el.value || '').trim();
        const useNoSlash = /^\d{8}$/.test(old) || el.type === 'hidden' || (/ymd|bas|dt|date/.test(meta) && el.type === 'hidden');
        const newVal = useNoSlash ? dateNoSlash : dateSlash;
        try {
          el.value = newVal;
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
          el.dispatchEvent(new Event('blur', { bubbles: true }));
        } catch(e) {}
      }

      let changedVisible = false;
      for (const el of inputs) {
        if (el.type === 'hidden') continue;
        const v = (el.value||'').trim();
        if (v === dateSlash) { changedVisible = true; break; }
      }
      return { changedVisible, dateSlash, candidates: candidates.length };
    }
    """
    res = page.evaluate(js, payload)
    return bool(res.get("changedVisible", False))


def select_market(page, market_text: str) -> None:
    try:
        page.get_by_label(market_text).check(timeout=1200)
        return
    except Exception:
        pass
    page.get_by_text(market_text, exact=False).click(timeout=CLICK_TIMEOUT)


def click_query(page) -> None:
    page.get_by_role("button", name="조회").click(timeout=CLICK_TIMEOUT)


def find_excel_button(page):
    try:
        b = page.get_by_role("button", name=re.compile("엑셀|excel|xls", re.I))
        if b.count() > 0:
            return b.first
    except Exception:
        pass

    for css in [
        "button[title*='엑셀']",
        "a[title*='엑셀']",
        "button:has(img[alt*='엑셀'])",
        "a:has(img[alt*='엑셀'])",
        "img[alt*='엑셀']",
    ]:
        try:
            c = page.locator(css)
            if c.count() > 0:
                node = c.first
                tag = node.evaluate("e => e.tagName")
                if tag and str(tag).lower() == "img":
                    return node.locator("xpath=ancestor::a[1] | ancestor::button[1]").first
                return node
        except Exception:
            pass
    return None


def get_table_signature(page) -> str:
    js = r"""
    () => {
      const empty = Array.from(document.querySelectorAll('*'))
        .some(el => (el && el.innerText && el.innerText.includes('조회된 자료가 없습니다')));

      const rows = Array.from(document.querySelectorAll('table tbody tr'));
      const cnt = rows.length;
      let first = '';
      if (cnt > 0) {
        first = (rows[0].innerText || '').replace(/\s+/g,' ').trim().slice(0, 200);
      }
      return (empty ? 'EMPTY|' : 'DATA|') + 'N=' + cnt + '|' + first;
    }
    """
    return str(page.evaluate(js))


def wait_result_ready(page, prev_sig: str, timeout_sec: float) -> str:
    t0 = time.time()
    last = prev_sig
    while True:
        try:
            sig = get_table_signature(page)
            last = sig
            if sig != prev_sig:
                return sig
        except Exception:
            pass
        if (time.time() - t0) >= timeout_sec:
            return last
        time.sleep(RESULT_POLL_INTERVAL_SEC)


def collect_chunk(chunk_idx: int) -> None:
    if not (0 <= chunk_idx < len(CHUNKS_2Y)):
        raise RuntimeError(f"--chunk는 0~{len(CHUNKS_2Y)-1} 범위여야 합니다.")

    worker_tag = f"chunk{chunk_idx}"
    start_ymd, end_ymd = CHUNKS_2Y[chunk_idx]

    root = script_dir()
    out_root = root / OUT_ROOT_NAME
    safe_mkdir(out_root)

    trading_csv = root / TRADING_DAYS_CSV
    days_all = load_trading_days(trading_csv)
    days = [d for d in days_all if start_ymd <= d <= end_ymd]

    status: Dict[str, Any] = {
        "worker": worker_tag,
        "url": URL,
        "range": {"start": start_ymd, "end": end_ymd},
        "trading_days_file": TRADING_DAYS_CSV,
        "total_days": len(days),
        "done_days": 0,
        "last_ok": None,
        "failures": [],
        "note": "Each YYYYMMDD folder contains loan_STK.xlsx (KOSPI) and loan_KSQ.xlsx (KOSDAQ).",
    }
    write_status(out_root, status, worker_tag)

    # 워커 시작 랜덤 딜레이(폭주 완화)
    time.sleep(random.uniform(*WORKER_START_DELAY_SEC))

    # 동일 해시 반복 감지(캐시/갱신 실패 조기탐지)
    last_hash: Dict[str, Optional[str]] = {m[0]: None for m in MARKETS}
    same_hash_streak: Dict[str, int] = {m[0]: 0 for m in MARKETS}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=HEADLESS,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            accept_downloads=True,
            locale="ko-KR",
            timezone_id="Asia/Seoul",
            user_agent=UA,
            viewport={"width": 1600, "height": 900},
        )
        context.add_init_script(
            """
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.chrome = window.chrome || { runtime: {} };
            """
        )

        page = context.new_page()
        page.on("dialog", lambda d: d.accept())

        page.goto(URL, wait_until="domcontentloaded", timeout=PAGE_GOTO_TIMEOUT)
        time.sleep(1.0)

        ensure_naeyeok_once(page)
        set_amount_unit_to_won(page)
        jitter()

        excel_btn_cached = find_excel_button(page)
        if excel_btn_cached is None:
            dump_debug(page, out_root, "no_excel_button_at_start", worker_tag)
            raise RuntimeError("엑셀 버튼을 시작 화면에서 찾지 못했습니다.")

        done = 0

        for idx, yyyymmdd in enumerate(days, start=1):
            day_folder = out_root / str(yyyymmdd)
            safe_mkdir(day_folder)

            # 이미 2개 있으면 스킵
            if all((day_folder / fname).exists() for _, _, fname in MARKETS):
                done += 1
                status["done_days"] = done
                status["last_ok"] = yyyymmdd
                if done % 50 == 0:
                    write_status(out_root, status, worker_tag)
                continue

            # 날짜 세팅
            date_ok = False
            for _ in range(MAX_RETRY_SET_DATE):
                try:
                    if force_set_date(page, yyyymmdd):
                        date_ok = True
                        break
                except Exception:
                    pass
                jitter(0.08, 0.18)

            if not date_ok:
                dump_debug(page, out_root, f"date_not_changed_{yyyymmdd}", worker_tag)
                status["failures"].append({"date": yyyymmdd, "stage": "set_date", "error": "date_not_changed"})
                write_status(out_root, status, worker_tag)
                continue

            # 단위 원 고정
            set_amount_unit_to_won(page)
            jitter()

            all_ok = True

            for mcode, mtext, fname in MARKETS:
                out_xlsx = day_folder / fname
                if out_xlsx.exists():
                    continue

                ok = False
                last_err = None

                for attempt in range(1, MAX_RETRY_PER_MARKET + 1):
                    try:
                        ensure_naeyeok_once(page)

                        select_market(page, mtext)
                        jitter()

                        prev_sig = get_table_signature(page)
                        click_query(page)

                        # ✅ 결과 갱신 확인 후 다운로드 (동일데이터 반복 방지 핵심)
                        _ = wait_result_ready(page, prev_sig, RESULT_READY_TIMEOUT_SEC)

                        # 버튼 캐시/재탐색
                        if excel_btn_cached is None:
                            excel_btn_cached = find_excel_button(page)
                        btn = excel_btn_cached or find_excel_button(page)
                        if btn is None:
                            excel_btn_cached = None
                            raise RuntimeError("no_excel_button")

                        with page.expect_download(timeout=int(DOWNLOAD_TIMEOUT_SEC * 1000)) as dl_info:
                            btn.click(timeout=CLICK_TIMEOUT)
                        dl = dl_info.value
                        dl.save_as(str(out_xlsx))

                        # 동일 해시 반복 감지(2번 이상이면 경고)
                        h = sha1_file(out_xlsx)
                        if last_hash[mcode] is not None and h == last_hash[mcode]:
                            same_hash_streak[mcode] += 1
                        else:
                            same_hash_streak[mcode] = 0
                        last_hash[mcode] = h

                        if same_hash_streak[mcode] >= 2:
                            status.setdefault("warnings", []).append(
                                {"date": yyyymmdd, "market": mcode, "warn": f"same_file_hash_streak={same_hash_streak[mcode]}"}
                            )
                            write_status(out_root, status, worker_tag)

                        ok = True
                        jitter()
                        break

                    except PWTimeoutError as e:
                        last_err = f"timeout: {e}"
                    except Exception as e:
                        last_err = f"{type(e).__name__}: {e}"

                    jitter(0.35, 0.9)

                    if attempt == 2:
                        # 회복용 리로드
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=PAGE_GOTO_TIMEOUT)
                            time.sleep(1.0)
                            ensure_naeyeok_once(page)
                            set_amount_unit_to_won(page)
                            excel_btn_cached = find_excel_button(page)
                        except Exception:
                            pass

                if not ok:
                    all_ok = False
                    dump_debug(page, out_root, f"fail_{yyyymmdd}_{mcode}", worker_tag)
                    status["failures"].append(
                        {"date": yyyymmdd, "market": mcode, "stage": "download", "error": last_err}
                    )
                    write_status(out_root, status, worker_tag)

            if all_ok:
                done += 1
                status["done_days"] = done
                status["last_ok"] = yyyymmdd
                if done % 20 == 0:
                    write_status(out_root, status, worker_tag)

            if idx % REST_EVERY_N_DAYS == 0:
                time.sleep(random.uniform(*REST_SEC_RANGE))

        write_status(out_root, status, worker_tag)
        context.close()
        browser.close()

    print(f"[{worker_tag}] DONE  days={status['done_days']}/{status['total_days']} last_ok={status['last_ok']} failures={len(status['failures'])}")


def spawn_all_workers() -> int:
    # 현재 스크립트를 8번 서브프로세스로 실행
    this = Path(__file__).resolve()
    py = sys.executable

    procs: List[subprocess.Popen] = []

    for i in range(len(CHUNKS_2Y)):
        args = [py, str(this), "--chunk", str(i)]
        # 같은 콘솔에서 섞여도 되면 그대로. (윈도우에서 새창 원하면 creationflags 조정)
        p = subprocess.Popen(args, cwd=str(script_dir()))
        procs.append(p)

    # 모두 종료 대기
    exit_code = 0
    for p in procs:
        rc = p.wait()
        if rc != 0:
            exit_code = rc if exit_code == 0 else exit_code
    return exit_code


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chunk", type=int, default=None, help="0~7: 2년 단위 워커 인덱스")
    ap.add_argument("--spawn8", action="store_true", help="8개 워커를 동시에 실행")
    return ap.parse_args()


def main():
    args = parse_args()

    if args.chunk is None and not args.spawn8:
        # 기본: spawn8
        rc = spawn_all_workers()
        sys.exit(rc)

    if args.spawn8 and args.chunk is None:
        rc = spawn_all_workers()
        sys.exit(rc)

    if args.chunk is None:
        raise RuntimeError("--chunk 또는 --spawn8 중 하나를 지정해야 합니다.")

    collect_chunk(args.chunk)


if __name__ == "__main__":
    main()

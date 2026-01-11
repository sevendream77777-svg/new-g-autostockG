import json
import os
import time
import socket
import urllib.request
from urllib.parse import urlencode
from datetime import datetime
from pathlib import Path

import pandas as pd
from playwright.sync_api import sync_playwright

# =============================================================================
# KRX 공매도 거래 - [32001] 개별종목 공매도 거래 (MDCSTAT30101)
#   - 목표: 조회일자(trdDd) + 시장구분(mktId: STK/KSQ/KNX)만 바꿔가며 3개 파일 저장
#   - 핵심: UI(탭/iframe)에 의존하지 않고, getJsonData.cmd를 "직접" 호출해 안정화
# =============================================================================

KRX_BASE = "https://data.krx.co.kr"
KRX_MENU_ID_32001 = "MDC02030201"  # 공매도 거래 > 개별종목 공매도 거래
KRX_REFERER_32001 = f"{KRX_BASE}/contents/MDC/MDI/mdiLoader/index.cmd?menuId={KRX_MENU_ID_32001}"

KRX_GETJSON_URL = f"{KRX_BASE}/comm/bldAttendant/getJsonData.cmd"
KRX_BLD_32001 = "dbms/MDC/STAT/srt/MDCSTAT30101"

# 시장코드
MARKETS = {
    "STK": "STK",  # KOSPI
    "KSQ": "KSQ",  # KOSDAQ
    "KNX": "KNX",  # KONEX
}

# 증권구분
SECUGRP_IDS = ["STMFRTSCIFDRFS", "SRSW", "BC"]
INQ_COND = "".join(SECUGRP_IDS)

SHARE_UNIT = "1"
MONEY_UNIT = "1"


def _wait_for_cdp(port: int, timeout_sec: float = 10.0) -> None:
    endpoint = f"http://127.0.0.1:{port}/json/version"
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(endpoint, timeout=2) as resp:
                _ = json.loads(resp.read().decode("utf-8", "replace"))
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"CDP endpoint not ready: {endpoint}")


class KRXShortSelling32001:
    def __init__(self):
        self.play = None
        self.browser = None
        self.context = None
        self.page = None

        port_env = os.environ.get("WHALE_REMOTE_DEBUG_PORT", "9222")
        port = int(port_env)

        print("[Init] 1. Playwright 시작...")
        self.play = sync_playwright().start()

        print(f"[Init] 2. CDP 포트({port}) 연결 대기...")
        try:
            _wait_for_cdp(port, timeout_sec=10.0)
        except RuntimeError:
            print(f"[Init] 포트 {port}에 연결할 수 없습니다. 웨일 브라우저가 디버깅 모드로 켜져 있는지 확인하세요.")
            raise

        print("[Init] 3. 브라우저 인스턴스 연결 중...")
        self.browser = self.play.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        
        print("[Init] 4. 브라우저 컨텍스트 가져오는 중...")
        self.context = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()

        print("[Init] 5. KRX 페이지 찾는 중...")
        self.page = self._find_or_create_krx_page()
        
        print("[Init] 6. 메뉴 진입 확인 및 이동...")
        self._ensure_menu_32001()

        print("[Init] 7. API 준비 완료")
        self.api = self.context.request

    def _find_or_create_krx_page(self):
        # 이미 열려있는 탭 재사용
        for p in self.context.pages:
            try:
                # data.krx.co.kr이 포함된 탭이 있다면 사용
                if "data.krx.co.kr" in (p.url or ""):
                    print(f"  -> 기존 탭 재사용: {p.url}")
                    p.bring_to_front()  # 탭 활성화
                    return p
            except Exception:
                continue

        print("  -> 새 탭 생성")
        p = self.context.new_page()
        return p

    def _ensure_menu_32001(self):
        target = f"{KRX_BASE}/contents/MDC/MDI/mdiLoader/index.cmd?menuId={KRX_MENU_ID_32001}"
        
        try:
            current_url = self.page.url or ""
            # 정확히 해당 메뉴 ID가 없으면 이동
            if KRX_MENU_ID_32001 not in current_url:
                print(f"  -> [이동] {KRX_MENU_ID_32001} 메뉴로 이동합니다.")
                # [핵심 수정] 타임아웃을 10초로 제한하고, wait_until="commit"으로 설정해 로딩이 안 끝나도 진행
                try:
                    self.page.goto(target, timeout=10000, wait_until="commit")
                except Exception as e:
                    print(f"  -> [경고] 페이지 이동 타임아웃(무시하고 진행): {e}")
                
                print("  -> [대기] 페이지 로딩 대기 (3초)...")
                time.sleep(3.0)
            else:
                print("  -> [확인] 이미 대상 메뉴에 있습니다.")
        except Exception as e:
            print(f"  -> [오류] 메뉴 이동 중 예외 발생(계속 시도): {e}")

    def _post_32001(self, trd_dd: str, mkt_id: str) -> dict:
        # [수정] 리스트 튜플 데이터를 urlencode로 문자열 변환 후 data 파라미터로 전송
        form_data = [
            ("bld", KRX_BLD_32001),
            ("searchType", "1"),
            ("mktId", mkt_id),
        ]
        for v in SECUGRP_IDS:
            form_data.append(("secugrpId", v))
        form_data += [
            ("inqCond", INQ_COND),
            ("trdDd", trd_dd),
            ("share", SHARE_UNIT),
            ("money", MONEY_UNIT),
            ("csvxls_isNo", "false"),
        ]

        body_str = urlencode(form_data)

        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": KRX_BASE,
            "Referer": KRX_REFERER_32001,
            "X-Requested-With": "XMLHttpRequest",
        }

        # timeout 10초 추가하여 API 요청이 멈추지 않게 함
        resp = self.api.post(KRX_GETJSON_URL, data=body_str, headers=headers, timeout=10000)
        
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status} {resp.status_text}")

        try:
            return resp.json()
        except Exception:
            return json.loads(resp.text())

    def fetch_short_selling(self, date_yyyymmdd: str, mkt_code: str) -> pd.DataFrame:
        if not (isinstance(date_yyyymmdd, str) and len(date_yyyymmdd) == 8 and date_yyyymmdd.isdigit()):
            raise ValueError(f"date must be YYYYMMDD: got {date_yyyymmdd}")

        # 메뉴 재진입 로직 제거 (속도 향상 및 멈춤 방지)
        # self._ensure_menu_32001() 

        j = self._post_32001(date_yyyymmdd, mkt_code)

        rows = None
        if isinstance(j, dict):
            if "OutBlock_1" in j:
                rows = j.get("OutBlock_1")
            elif "output" in j:
                rows = j.get("output")
            
            # 메시지만 있고 데이터는 없는 경우 처리
            if rows is None and "result" in j:
                pass

        if not rows:
            return pd.DataFrame()

        if isinstance(rows[0], dict):
            return pd.DataFrame(rows)

        # list of list 형태 처리
        cols = None
        if isinstance(j, dict):
            for k in ("fields", "fieldNames", "colNames", "columnNames"):
                if k in j and isinstance(j[k], list):
                    cols = j[k]
                    break

        if cols and len(cols) == len(rows[0]):
            return pd.DataFrame(rows, columns=cols)

        return pd.DataFrame(rows)

    def close(self):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        try:
            if self.play:
                self.play.stop()
        except Exception:
            pass


def main():
    # 저장 경로
    out_dir = Path(r"F:\autostockG\MODELENGINE\RAW\raw_hoj\3_short_selling_MDCSTAT10301")
    out_dir.mkdir(parents=True, exist_ok=True)

    # 거래일 파일 경로
    date_csv_path = Path(r"F:\autostockG\MODELENGINE\RAW\raw_hoj\krx_trading_days_20100101_20251231.csv")
    target_dates: list[str] = []

    if date_csv_path.exists():
        print(f"\n[Setting] 거래일 기준 파일 로드: {date_csv_path}")
        df_dates = pd.read_csv(date_csv_path)
        target_dates = (
            df_dates.iloc[:, 0]
            .astype(str)
            .str.replace("-", "", regex=False)
            .str.replace("/", "", regex=False)
            .str.strip()
            .tolist()
        )
        print(f"  -> 거래일 {len(target_dates)}개")
    else:
        print(f"\n[Setting] 거래일 파일이 없습니다: {date_csv_path}")
        today = datetime.now().strftime("%Y%m%d")
        target_dates = [today]

    scanner = None
    try:
        scanner = KRXShortSelling32001()
        total = len(target_dates)

        for i, date_str in enumerate(target_dates):
            day_dir = out_dir / date_str
            day_dir.mkdir(parents=True, exist_ok=True)

            # 3개 시장 파일 확인
            all_exist = True
            for mkt in MARKETS.keys():
                if not (day_dir / f"short_selling_trade_{mkt}.csv").exists():
                    all_exist = False
                    break
            if all_exist:
                continue

            print(f"[{i+1}/{total}] {date_str} 수집...", end=" ", flush=True)

            ok_count = 0
            for mkt_name, mkt_code in MARKETS.items():
                file_path = day_dir / f"short_selling_trade_{mkt_name}.csv"
                if file_path.exists():
                    ok_count += 1
                    continue

                try:
                    df = scanner.fetch_short_selling(date_str, mkt_code)
                    
                    if not df.empty:
                        df.to_csv(file_path, index=False, encoding="utf-8-sig")
                    else:
                        # 데이터 없음 표시 파일
                        with open(file_path, "w", encoding="utf-8-sig") as f:
                            f.write("No Data")
                    ok_count += 1
                
                except Exception as e:
                    print(f"\n  [Fail] {date_str} {mkt_name}: {e}")
                    time.sleep(1) # 에러 시 잠시 대기
                    continue

                time.sleep(0.3)

            print(f"-> {ok_count}/3 완료")
            # 너무 빠르면 KRX 차단 위험이 있으므로 약간 대기
            time.sleep(0.1)

    except KeyboardInterrupt:
        print("\n[Stop] 사용자 중단")
    except Exception as e:
        print(f"\n[Error] 치명적 오류: {e}")
    finally:
        if scanner:
            scanner.close()
        print("[Done] 종료")


if __name__ == "__main__":
    main()
import json
import os
import time
import urllib.request
from urllib.parse import urlencode
from datetime import datetime
from pathlib import Path

import pandas as pd
from playwright.sync_api import sync_playwright

# =============================================================================
# KRX 외국인 보유량 수집기 - [12003] 개별종목 외국인보유 (MDCSTAT03701)
#   - 메뉴 위치: 주식 > 종목시세 > 개별종목 외국인보유
#   - 목표: 조회일자(trdDd) + 시장구분(mktId)별 데이터 수집
#   - 구조: 3_short_selling 파일의 안정적인 Playwright/CDP 방식 계승
# =============================================================================

KRX_BASE = "https://data.krx.co.kr"
KRX_GETJSON_URL = f"{KRX_BASE}/comm/bldAttendant/getJsonData.cmd"

# --- [설정] 외국인 보유량 ---
KRX_MENU_ID = "MDC0201020303"
KRX_BLD = "dbms/MDC/STAT/standard/MDCSTAT03701"
KRX_REFERER = f"{KRX_BASE}/contents/MDC/MDI/mdiLoader/index.cmd?menuId={KRX_MENU_ID}"

# 시장코드
MARKETS = {
    "STK": "STK",  # KOSPI
    "KSQ": "KSQ",  # KOSDAQ
    "KNX": "KNX",  # KONEX
}

# 증권구분 (보통주, 구주 등 전체 포함)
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


class KRXForeignerCollector:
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

        print("[Init] 5. KRX 페이지 초기화 (세션 확보용)...")
        self.page = self._find_or_create_krx_page()
        
        # 메뉴 진입하여 세션/쿠키 갱신
        self._ensure_menu()

        print("[Init] 6. API 준비 완료")
        self.api = self.context.request

    def _find_or_create_krx_page(self):
        for p in self.context.pages:
            try:
                if "data.krx.co.kr" in (p.url or ""):
                    p.bring_to_front()
                    return p
            except Exception:
                continue
        # 없으면 새 탭
        return self.context.new_page()

    def _ensure_menu(self):
        """해당 메뉴로 이동하여 올바른 세션 쿠키를 확보"""
        target = KRX_REFERER
        try:
            current_url = self.page.url or ""
            if KRX_MENU_ID not in current_url:
                print(f"  -> [이동] 외국인 보유량 메뉴({KRX_MENU_ID})로 이동...")
                try:
                    self.page.goto(target, timeout=10000, wait_until="commit")
                except Exception:
                    pass # 타임아웃 무시 (로딩 덜 되도 API 호출엔 지장 없는 경우가 많음)
                time.sleep(2.0)
            else:
                print("  -> [확인] 이미 대상 메뉴에 있습니다.")
        except Exception:
            pass

    def fetch_foreigner_holding(self, date_str: str, mkt_code: str) -> pd.DataFrame:
        """API 호출하여 데이터프레임 반환"""
        form_data = [
            ("bld", KRX_BLD),
            ("searchType", "1"),  # 전종목 조회
            ("mktId", mkt_code),
            ("trdDd", date_str),
            ("share", SHARE_UNIT),
            ("money", MONEY_UNIT),
            ("csvxls_isNo", "false"),
        ]
        
        # 증권구분(보통주, 우선주 등) 파라미터 추가
        for v in SECUGRP_IDS:
            form_data.append(("secugrpId", v))
        form_data.append(("inqCond", INQ_COND))

        body_str = urlencode(form_data)

        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": KRX_BASE,
            "Referer": KRX_REFERER,
            "X-Requested-With": "XMLHttpRequest",
        }

        # API 요청
        resp = self.api.post(KRX_GETJSON_URL, data=body_str, headers=headers, timeout=10000)
        
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status} {resp.status_text}")

        # JSON 파싱
        try:
            j = resp.json()
        except Exception:
            j = json.loads(resp.text())

        # 데이터 추출
        rows = None
        if isinstance(j, dict):
            if "OutBlock_1" in j:
                rows = j.get("OutBlock_1")
            elif "output" in j:
                rows = j.get("output")
            
        if not rows:
            return pd.DataFrame()

        if isinstance(rows[0], dict):
            return pd.DataFrame(rows)

        return pd.DataFrame(rows)

    def close(self):
        try:
            if self.browser: self.browser.close()
        except: pass
        try:
            if self.play: self.play.stop()
        except: pass


def main():
    # -----------------------------------------------------------
    # [경로 설정]
    # -----------------------------------------------------------
    base_dir = Path(r"F:\autostockG\MODELENGINE\RAW\raw_hoj")
    
    # 저장 경로
    out_dir = base_dir / "4_foreigner_holding_MDCSTAT03701"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 거래일 기준 파일
    date_csv_path = base_dir / "krx_trading_days_20100101_20251231.csv"
    
    target_dates: list[str] = []
    if date_csv_path.exists():
        print(f"\n[Setting] 거래일 파일 로드: {date_csv_path}")
        df_dates = pd.read_csv(date_csv_path)
        all_dates = (
            df_dates.iloc[:, 0]
            .astype(str)
            .str.replace("-", "", regex=False)
            .str.replace("/", "", regex=False)
            .str.strip()
            .tolist()
        )
        # =========================================================
        # [수정됨] 에러 발생 시점인 2023년 10월 5일부터 재수집
        # =========================================================
        target_dates = [d for d in all_dates if d >= "20231005"]
        print(f"  -> 20231005 이후 거래일 {len(target_dates)}개로 재설정됨.")
        
    else:
        print(f"\n[Setting] 거래일 파일 없음. 오늘 날짜로 시도.")
        target_dates = [datetime.now().strftime("%Y%m%d")]

    scanner = None
    try:
        scanner = KRXForeignerCollector()
        total = len(target_dates)

        for i, date_str in enumerate(target_dates):
            # 일자별 폴더 생성
            day_dir = out_dir / date_str
            day_dir.mkdir(parents=True, exist_ok=True)

            # 이미 3개 시장(STK, KSQ, KNX) 데이터가 다 있는지 확인
            all_exist = True
            for mkt in MARKETS.keys():
                if not (day_dir / f"foreigner_holding_{mkt}.csv").exists():
                    all_exist = False
                    break
            
            if all_exist:
                # 이미 존재하면 그냥 패스 (화면 출력 줄임)
                continue

            print(f"[{i+1}/{total}] {date_str} 외국인보유 수집...", end=" ", flush=True)

            ok_count = 0
            for mkt_name, mkt_code in MARKETS.items():
                file_path = day_dir / f"foreigner_holding_{mkt_name}.csv"
                if file_path.exists():
                    ok_count += 1
                    continue

                try:
                    df = scanner.fetch_foreigner_holding(date_str, mkt_code)
                    
                    if not df.empty:
                        df.to_csv(file_path, index=False, encoding="utf-8-sig")
                    else:
                        with open(file_path, "w", encoding="utf-8-sig") as f:
                            f.write("No Data")
                    ok_count += 1
                
                except Exception as e:
                    print(f"\n  [Fail] {mkt_name}: {e}", end=" ")
                    time.sleep(1)
                    continue

                time.sleep(0.3) # API 연속 호출 간격

            print(f"-> {ok_count}/3 완료")
            time.sleep(0.1)

    except KeyboardInterrupt:
        print("\n[Stop] 사용자 중단")
    except Exception as e:
        print(f"\n[Error] 오류 발생: {e}")
    finally:
        if scanner:
            scanner.close()
        print("[Done] 종료")

if __name__ == "__main__":
    main()
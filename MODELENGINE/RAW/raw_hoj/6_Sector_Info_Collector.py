import json
import os
import time
import urllib.request
import pandas as pd
from pathlib import Path
from playwright.sync_api import sync_playwright, Error as PlaywrightError

# =============================================================================
# [6번 파일] KRX 섹터(업종) 정보 및 지수 수집기 (최종_V3)
#
# 수정 사항:
#   1. TargetClosedError (브라우저 꺼짐) 발생 시 안내 메시지 출력
#   2. 지수 수집: MDCSTAT00101 (전체 지수) 사용
#   3. 저장 위치: 6_Sector_Info
# =============================================================================

os.environ["KRX_USE_PAGE_RESPONSE"] = "1"
os.environ["KRX_FAST_MODE"] = "0"

# [20]번 업종 매핑 (종목 -> 업종)
BLD_MAPPING = "dbms/MDC/STAT/standard/MDCSTAT03901"
# [21]번 섹터 지수 (전체지수시세)
BLD_INDEX = "dbms/MDC/STAT/standard/MDCSTAT00101"

MARKETS = {
    "STK": "STK",  # KOSPI
    "KSQ": "KSQ",  # KOSDAQ
}

class KRXSafeScanner:
    def __init__(self):
        self.play = sync_playwright().start()
        
        print("[Init] 9222 포트 크롬에 연결 시도 중...")
        try:
            self.browser = self.play.chromium.connect_over_cdp("http://127.0.0.1:9222")
        except Exception:
            print("\n!!!! [연결 실패] 크롬이 디버깅 모드로 실행되지 않았습니다. !!!!")
            print("cmd에서 다음 명령어로 크롬을 먼저 실행하세요:")
            print(r'"C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="C:/ChromeTemp"')
            raise SystemExit("크롬 실행 후 다시 시도해주세요.")

        # 컨텍스트/페이지 연결
        try:
            if not self.browser.contexts:
                self.context = self.browser.new_context()
            else:
                self.context = self.browser.contexts[0]
                
            if not self.context.pages:
                self.page = self.context.new_page()
            else:
                self.page = self.context.pages[0]

            # 페이지 이동 (여기서 에러나면 브라우저가 죽은 것)
            if "data.krx.co.kr" not in self.page.url:
                self.page.goto("https://data.krx.co.kr/contents/MDC/MAIN/main/index.cmd")
                time.sleep(2)
                
            print("[Init] 브라우저 연결 성공.")
            self.last_check_time = time.time()

        except PlaywrightError as e:
            if "Target page, context or browser has been closed" in str(e):
                print("\n!!!! [오류] 브라우저가 도중에 닫혔습니다. !!!!")
                raise SystemExit("크롬을 다시 실행해주세요.")
            raise e

    def close(self):
        try: self.browser.disconnect()
        except: pass
        try: self.play.stop()
        except: pass

    def check_session_extension(self):
        now = time.time()
        elapsed = now - self.last_check_time
        if elapsed > 1180:
            print(f"\n[Session] 20분 경과. 연장 확인...")
            try:
                found = self.page.evaluate("""() => {
                    const buttons = Array.from(document.querySelectorAll('a, button, span'));
                    for (let btn of buttons) {
                        if (btn.innerText.includes('연장')) {
                            btn.click();
                            return true;
                        }
                    }
                    return false;
                }""")
                if found:
                    print("[Session] '연장' 클릭 성공.")
                    time.sleep(1)
            except: pass
            time.sleep(30)
            self.last_check_time = time.time()

    def _fetch_json(self, bld_code: str, params: dict):
        self.check_session_extension()
        params["bld"] = bld_code
        try:
            with self.page.expect_response(lambda r: "getJsonData.cmd" in r.url, timeout=10000) as response_info:
                js_code = f"""
                (params) => {{
                    $.ajax({{
                        url: '/comm/bldAttendant/getJsonData.cmd',
                        type: 'POST',
                        data: params,
                        success: function(data) {{ console.log('success'); }}
                    }});
                }}
                """
                self.page.evaluate(js_code, params)
            
            response = response_info.value
            if response.status != 200: return pd.DataFrame()
            data = response.json()
            
            if "output" in data: return pd.DataFrame(data["output"])
            elif "block1" in data: return pd.DataFrame(data["block1"])
            else:
                for v in data.values():
                    if isinstance(v, list): return pd.DataFrame(v)
            return pd.DataFrame()

        except Exception as e:
            # 브라우저 닫힘 에러 체크
            if "Target closed" in str(e) or "closed" in str(e):
                print("\n!!!! [오류] 수집 중 브라우저가 종료되었습니다. !!!!")
                raise SystemExit("크롬 재실행 필요")
            print(f"  [API Error] {e}")
            return pd.DataFrame()

    def fetch_sector_mapping(self, date_str: str, mkt_code: str) -> pd.DataFrame:
        params = {
            "mktId": mkt_code,
            "trdDd": date_str,
            "share": "1",
            "money": "1",
            "csvxls_isNo": "false",
        }
        return self._fetch_json(BLD_MAPPING, params)

    def fetch_sector_index(self, date_str: str, mkt_code: str) -> pd.DataFrame:
        # 02: KOSPI, 03: KOSDAQ
        group_code = "02" if mkt_code == "STK" else "03"
        params = {
            "idxIndMidclssCd": group_code, 
            "trdDd": date_str,
            "share": "2",
            "money": "3",
            "csvxls_isNo": "false",
        }
        return self._fetch_json(BLD_INDEX, params)

def main():
    date_file = Path("krx_trading_days_20100101_20251231.csv")
    dst_dir = Path("6_Sector_Info")

    if not date_file.exists():
        print(f"[Error] 날짜 파일 없음: {date_file}")
        return

    try:
        df_days = pd.read_csv(date_file)
        # 첫 컬럼 읽어서 YYYYMMDD 포맷 변환
        date_list = df_days.iloc[:, 0].astype(str).str.replace("-", "").str.replace("/", "").tolist()
        date_list = sorted([d for d in date_list if d and d.isdigit() and len(d) == 8])
    except Exception as e:
        print(f"[Error] 날짜 로드 실패: {e}")
        return
    
    if not date_list:
        print("[Error] 수집할 날짜가 없습니다.")
        return

    if not dst_dir.exists():
        dst_dir.mkdir(parents=True, exist_ok=True)

    # 스캐너 시작 (여기서 크롬 연결 안되면 종료됨)
    scanner = KRXSafeScanner()

    try:
        total = len(date_list)
        print(f"총 {total}일치 섹터 정보 수집 (저장: {dst_dir})")

        for i, date_str in enumerate(date_list):
            print(f"[{i+1}/{total}] {date_str} 섹터...", end=" ", flush=True)
            
            day_dir = dst_dir / date_str
            if not day_dir.exists():
                day_dir.mkdir(parents=True, exist_ok=True)
            
            # 1. Sector Mapping (종목별 업종)
            mapping_success = False
            for mkt in MARKETS:
                file_path = day_dir / f"sector_mapping_{mkt}.csv"
                if not file_path.exists():
                    try:
                        df = scanner.fetch_sector_mapping(date_str, MARKETS[mkt])
                        if not df.empty:
                            df.to_csv(file_path, index=False, encoding="utf-8-sig")
                            mapping_success = True
                        else: 
                            # 데이터가 진짜 없는 날일 수도 있으므로 빈 파일
                            with open(file_path, "w", encoding="utf-8-sig") as f: f.write("No Data")
                        time.sleep(0.3)
                    except: pass
                else:
                    mapping_success = True

            # 2. Sector Index (업종 지수)
            index_success = False
            for mkt in MARKETS:
                file_path = day_dir / f"sector_index_{mkt}.csv"
                if not file_path.exists():
                    try:
                        df = scanner.fetch_sector_index(date_str, MARKETS[mkt])
                        if not df.empty:
                            df.to_csv(file_path, index=False, encoding="utf-8-sig")
                            index_success = True
                        else:
                            with open(file_path, "w", encoding="utf-8-sig") as f: f.write("No Data")
                        time.sleep(0.3)
                    except: pass
                else:
                    index_success = True

            print("-> 완료")
            time.sleep(0.2)

    except KeyboardInterrupt:
        print("\n[Stop] 사용자 중단")
    except Exception as e:
        print(f"\n[Error] {e}")
    finally:
        scanner.close()

if __name__ == "__main__":
    main()
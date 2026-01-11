import json
import os
import time
import urllib.request
import pandas as pd
from pathlib import Path
from playwright.sync_api import sync_playwright, Error as PlaywrightError

# =============================================================================
# [7번 파일] KRX 거래정지 및 지정내역 수집기 (최종 수정)
#
# 수정 사항:
#   1. 저장 위치: '7_Trading_Halt_Info' 폴더에 별도 저장 (날짜별 폴더 생성)
#   2. 브라우저: 기존 실행된 브라우저(포트 9222)에 연결 (안정성 확보)
#   3. 날짜 리스트: 'krx_trading_days...csv' 파일 기준
# =============================================================================

os.environ["KRX_USE_PAGE_RESPONSE"] = "1"
os.environ["KRX_FAST_MODE"] = "0"

# [12009] 전종목 지정내역 (매매거래정지 여부 포함)
BLD_DESIGNATION = "dbms/MDC/STAT/standard/MDCSTAT02001"

class KRXSafeScanner:
    def __init__(self):
        self.play = sync_playwright().start()
        
        print("[Init] 9222 포트 크롬에 연결 시도 중...")
        try:
            # 기존 크롬 연결
            self.browser = self.play.chromium.connect_over_cdp("http://127.0.0.1:9222")
            print("[Init] 브라우저 연결 성공.")
        except Exception:
            print("\n!!!! [연결 실패] 크롬이 디버깅 모드로 실행되지 않았습니다. !!!!")
            print(r'cmd 실행: "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="C:/ChromeTemp"')
            raise SystemExit("크롬 실행 후 다시 시도해주세요.")

        # 컨텍스트 및 페이지 확보
        try:
            if not self.browser.contexts:
                self.context = self.browser.new_context()
            else:
                self.context = self.browser.contexts[0]
                
            if not self.context.pages:
                self.page = self.context.new_page()
            else:
                self.page = self.context.pages[0]
        
            # KRX 메인 접속 확인
            if "data.krx.co.kr" not in self.page.url:
                self.page.goto("https://data.krx.co.kr/contents/MDC/MAIN/main/index.cmd")
                time.sleep(2)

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
            
            print("[Session] 안정성을 위해 30초 대기...")
            time.sleep(30)
            self.last_check_time = time.time()
            print("[Session] 재개.\n")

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
            if response.status != 200:
                return pd.DataFrame()
            
            data = response.json()
            if "output" in data: return pd.DataFrame(data["output"])
            elif "block1" in data: return pd.DataFrame(data["block1"])
            else:
                for v in data.values():
                    if isinstance(v, list): return pd.DataFrame(v)
            return pd.DataFrame()

        except Exception as e:
            if "Target closed" in str(e) or "closed" in str(e):
                print("\n!!!! [오류] 수집 중 브라우저가 종료되었습니다. !!!!")
                raise SystemExit("크롬 재실행 필요")
            print(f"  [API Error] {e}")
            return pd.DataFrame()

    def fetch_designation_status(self, date_str: str) -> pd.DataFrame:
        params = {
            "mktId": "ALL",       # 전체 시장
            "trdDd": date_str,    # 조회 날짜
            "share": "1",
            "money": "1",
            "csvxls_isNo": "false",
        }
        return self._fetch_json(BLD_DESIGNATION, params)

# =============================================================================
# 메인 실행 로직
# =============================================================================
def main():
    # 1. 날짜 리스트 파일 경로
    date_file = Path("krx_trading_days_20100101_20251231.csv")
    
    # 2. 결과물을 저장할 새로운 폴더명 (7번 전용)
    dst_dir = Path("7_Trading_Halt_Info")

    if not date_file.exists():
        print(f"[Error] 날짜 리스트 파일이 없습니다: {date_file}")
        return

    # 날짜 로드
    try:
        df_days = pd.read_csv(date_file)
        date_list = df_days.iloc[:, 0].astype(str).str.replace("-", "").str.replace("/", "").tolist()
        date_list = sorted([d for d in date_list if d and d.isdigit() and len(d) == 8])
    except Exception as e:
        print(f"[Error] 날짜 파일 읽기 실패: {e}")
        return
    
    if not date_list:
        print("[Error] 수집할 날짜가 없습니다.")
        return

    # 저장 폴더 생성
    if not dst_dir.exists():
        dst_dir.mkdir(parents=True, exist_ok=True)

    scanner = KRXSafeScanner()

    try:
        total = len(date_list)
        print(f"총 {total}일치 지정내역(거래정지 등) 수집 시작 (저장위치: {dst_dir})")

        for i, date_str in enumerate(date_list):
            print(f"[{i+1}/{total}] {date_str} 지정내역...", end=" ", flush=True)
            
            # 날짜별 하위 폴더 생성 (예: 7_Trading_Halt_Info/20100104)
            day_dir = dst_dir / date_str
            if not day_dir.exists():
                day_dir.mkdir(parents=True, exist_ok=True)
                
            file_path = day_dir / "trading_halt.csv"

            # 이미 있으면 스킵
            if file_path.exists():
                print("-> 이미 완료됨 (Skip)")
                continue

            try:
                # KRX 요청
                df = scanner.fetch_designation_status(date_str)
                
                if not df.empty:
                    df.to_csv(file_path, index=False, encoding="utf-8-sig")
                else:
                    # 데이터가 없어도 빈 파일 생성 (재수집 방지)
                    with open(file_path, "w", encoding="utf-8-sig") as f:
                        f.write("No Data")
                
                print("-> 저장 완료")
                
            except Exception as e:
                print(f"(Error: {e})", end=" ")

            # 너무 빠르지 않게
            time.sleep(0.3)

    except KeyboardInterrupt:
        print("\n[Stop] 사용자 중단")
    except Exception as e:
        print(f"\n[Error] {e}")
    finally:
        scanner.close()

if __name__ == "__main__":
    main()
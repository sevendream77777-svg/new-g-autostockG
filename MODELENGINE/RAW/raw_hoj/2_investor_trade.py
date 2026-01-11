import json
import os
import time
import socket
import urllib.request
import urllib.parse
from datetime import datetime
from pathlib import Path
import pandas as pd

from playwright.sync_api import sync_playwright

# ------------------------------------------------------------------------------
# [설정] 안전 제일 모드 (속도보다 정확성)
# ------------------------------------------------------------------------------
os.environ["KRX_USE_PAGE_RESPONSE"] = "1"
os.environ["KRX_FAST_MODE"] = "0"  # Fast Mode 끔

def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

def _wait_for_cdp(port: int, timeout_sec: float = 15.0) -> None:
    endpoint = f"http://127.0.0.1:{port}/json/version"
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(endpoint, timeout=2) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
                if data.get("webSocketDebuggerUrl"):
                    return
        except Exception:
            time.sleep(0.2)

# ------------------------------------------------------------------------------
# [핵심] KRX 스캐너 클래스 (안전한 브라우저 조작 방식)
# ------------------------------------------------------------------------------
class KRXSafeScanner:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        
        # 브라우저 연결
        self.play = sync_playwright().start()
        port_env = os.environ.get("WHALE_REMOTE_DEBUG_PORT", "9222")
        port = int(port_env)
        _wait_for_cdp(port, timeout_sec=5.0)
        
        print("[Init] 브라우저 연결 중...")
        try:
            self.browser = self.play.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            self.context = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        except Exception as e:
            print(f"[Init] 브라우저 연결 실패: {e}")
            raise

        self.target_menu_id = "MDC0201020303" # [12010] 투자자별 순매수 상위종목
        self.page = self._find_or_create_krx_page()
        
        # 화면 진입
        self._ensure_correct_screen()

    def _find_or_create_krx_page(self):
        print("[Init] KRX 탭 탐색 중...")
        pages = self.context.pages
        for p in pages:
            try:
                url = p.url
                if "data.krx.co.kr" in url:
                    print(f"[Init] 기존 KRX 탭 발견: {url}")
                    p.bring_to_front()
                    return p
            except:
                continue
        print("[Init] KRX 탭이 없어 새로 생성합니다.")
        return self.context.new_page()

    def _ensure_correct_screen(self):
        target_url_snippet = "menuId=" + self.target_menu_id
        current_url = self.page.url
        
        if target_url_snippet not in current_url:
            print(f"[Move] 투자자별 순매수 상위종목([12010]) 화면으로 이동합니다.")
            move_url = f"https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?menuId={self.target_menu_id}"
            try:
                self.page.goto(move_url, wait_until="domcontentloaded")
                time.sleep(3) 
            except Exception as e:
                print(f"[Error] 페이지 이동 실패: {e}")
        
        # 화면 로딩 대기 (충분히)
        time.sleep(2)

    def extend_session(self):
        """
        로그아웃 방지를 위해 '연장' 버튼을 찾아 클릭합니다.
        """
        print("  [System] 세션 연장 시도 중...")
        try:
            # '연장'이라는 텍스트가 포함된 버튼이나 링크를 찾아 클릭
            self.page.evaluate("""() => {
                const elements = document.querySelectorAll('button, a, span');
                for (let el of elements) {
                    if (el.textContent && el.textContent.includes('연장')) {
                        el.click();
                        return;
                    }
                }
            }""")
            time.sleep(1) # 클릭 후 잠시 대기
            print("  [System] 연장 버튼 클릭 완료")
        except Exception as e:
            print(f"  [System] 연장 버튼 클릭 실패 (새로고침으로 대체 시도): {e}")
            self.page.reload()
            time.sleep(3)

    def fetch_investor_data_safe(self, date_str: str, investor_code: str) -> pd.DataFrame:
        """
        브라우저 UI를 직접 조작해서 조회하고 응답을 가로챕니다.
        """
        # 1. 날짜 및 투자자 설정
        try:
            self.page.evaluate(f"""() => {{
                // 날짜 입력
                const d1 = document.querySelector("input[name='strtDd']");
                const d2 = document.querySelector("input[name='endDd']");
                if(d1) d1.value = '{date_str}';
                if(d2) d2.value = '{date_str}';
                
                // 투자자 선택
                const sel = document.querySelector("select[name='invstTpCd']");
                if(sel) sel.value = '{investor_code}';
                
                // 전체 시장 선택
                const mkt = document.querySelector("select[name='mktId']");
                if(mkt) mkt.value = 'ALL';
            }}""")
        except Exception as e:
            print(f"  [UI Error] 입력 필드 설정 실패: {e}")
            return pd.DataFrame()

        # 2. 네트워크 응답 대기 준비
        try:
            with self.page.expect_response(
                lambda response: "getJsonData.cmd" in response.url and response.status == 200,
                timeout=10000 
            ) as response_info:
                
                # 3. 조회 버튼 클릭
                self.page.evaluate("""() => {
                    const btn = document.querySelector("#jsSearchButton");
                    if(btn) btn.click();
                }""")
                
                # 응답 받기
                response = response_info.value
                json_data = response.json()
                
                # 결과 파싱
                if "output" in json_data:
                    return pd.DataFrame(json_data["output"])
                elif "OutBlock_1" in json_data:
                    return pd.DataFrame(json_data["OutBlock_1"])
                else:
                    return pd.DataFrame()

        except Exception as e:
            # 타임아웃 등 에러 발생 시 빈 데이터프레임 반환
            return pd.DataFrame()

    def close(self):
        try:
            self.context.close()
            self.browser.close()
            self.play.stop()
        except:
            pass

def main():
    # 저장 경로 설정
    out_dir = Path(r"F:\autostockG\MODELENGINE\RAW\raw_hoj\2_investor_trade_MDCSTAT02401")
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. 기간 설정: 2010-01-01 ~ 2025-12-31 (평일만 자동 생성)
    start_date = "20100101"
    end_date = "20251231"
    print(f"\n[Setting] 기간 설정: {start_date} ~ {end_date}")
    
    # 평일(Business Day) 리스트 생성
    date_range = pd.bdate_range(start=start_date, end=end_date)
    target_dates = [d.strftime("%Y%m%d") for d in date_range]
    
    # 투자자 코드 매핑
    investors = {
        "foreigner": "9000",   # 외국인
        "institution": "7050", # 기관합계
        "pension": "6000",     # 연기금등
        "dealer": "1000"       # 금융투자
    }

    scanner = KRXSafeScanner(out_dir)
    
    # 세션 관리용 타이머
    session_start_time = time.time()
    SESSION_LIMIT = 20 * 60  # 20분 (초 단위)

    try:
        total = len(target_dates)
        for i, date_str in enumerate(target_dates):
            
            # --- [세션 관리 로직] ---
            # 20분이 지났는지 체크
            elapsed = time.time() - session_start_time
            if elapsed > SESSION_LIMIT:
                print("\n" + "="*60)
                print(f"[System] 20분 경과. 로그아웃 방지를 위해 휴식 후 연장합니다.")
                print("[System] 30초 대기 중...")
                time.sleep(30) # 30초 휴식
                
                scanner.extend_session() # 연장 버튼 클릭
                
                session_start_time = time.time() # 타이머 초기화
                print("="*60 + "\n")
            # -----------------------

            print(f"[{i+1}/{total}] {date_str} 데이터 수집 시작...", end=" ", flush=True)
            
            day_dir = out_dir / date_str
            day_dir.mkdir(parents=True, exist_ok=True)
            
            # 이미 4개 파일이 다 있으면 건너뛰기 (이어하기 기능)
            existing_files = list(day_dir.glob("investor_*.csv"))
            if len(existing_files) == 4:
                print("-> 이미 수집 완료됨 (Skip)")
                continue

            success_count = 0
            
            # 4가지 투자자 순차 요청
            for name, code in investors.items():
                file_path = day_dir / f"investor_{name}.csv"
                
                # 파일이 이미 있으면 건너뜀
                if file_path.exists():
                    success_count += 1
                    continue
                
                df = scanner.fetch_investor_data_safe(date_str, code)
                
                if not df.empty:
                    df.to_csv(file_path, index=False, encoding="utf-8-sig")
                    success_count += 1
                
                # 너무 빠르지 않게 약간의 텀 (안전 제일)
                time.sleep(0.5)
            
            print(f"-> {success_count}/4 저장 완료")
            
            # 날짜 하나 끝나면 살짝 대기
            time.sleep(0.2)
            
    except KeyboardInterrupt:
        print("\n[Stop] 사용자 중단")
    except Exception as e:
        print(f"\n[Error] 치명적 오류 발생: {e}")
    finally:
        scanner.close()
        print("[Done] 프로그램 종료")

if __name__ == "__main__":
    main()
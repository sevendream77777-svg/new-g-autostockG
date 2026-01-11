import pandas as pd
from pykrx import stock
import OpenDartReader
import time
from datetime import datetime

# ==============================================================================
# 1. 설정
# ==============================================================================
# DART API 키 (기존에 쓰시던 거 하나만 넣으세요 매핑용이라 많이 필요 없음)
DART_API_KEY = "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" 
dart = OpenDartReader(DART_API_KEY)

# 수집 기간 (2015 ~ 현재)
START_YEAR = 2015
END_YEAR = datetime.now().year

# ==============================================================================
# 2. 연도별 상장 종목 싹슬이 (Time Travel)
# ==============================================================================
all_tickers = set() # 중복 제거를 위한 Set

print(f"[{START_YEAR} ~ {END_YEAR}] 전체 상장 종목(상폐 포함) 수집 시작...")

for year in range(START_YEAR, END_YEAR + 1):
    # 각 연도의 12월 20일 기준 (연말 폐장일 근처 안전한 날짜)
    # 2025년 등 미래 날짜면 오늘 날짜로 대체
    date_str = f"{year}1220"
    if year == datetime.now().year:
        date_str = datetime.now().strftime("%Y%m%d")
        
    print(f"checking {date_str}...", end=" ")
    
    try:
        # 코스피 + 코스닥 전체 종목 코드 가져오기
        kospi = stock.get_market_ticker_list(date_str, market="KOSPI")
        kosdaq = stock.get_market_ticker_list(date_str, market="KOSDAQ")
        
        # 합치기
        daily_tickers = set(kospi + kosdaq)
        
        # 전체 집합에 추가 (여기서 상폐 종목도 과거 시점에 있었으면 추가됨)
        all_tickers.update(daily_tickers)
        print(f"Found {len(daily_tickers)} -> Total Unique: {len(all_tickers)}")
        
    except Exception as e:
        print(f"Error: {e}")
    
    time.sleep(0.5)

# ==============================================================================
# 3. 노이즈 제거 (퀀트 분석용 정제)
# ==============================================================================
print("\n[필터링] ETF, SPAC, 우선주 등 제거 중...")

final_ticker_list = []
ticker_list = list(all_tickers)

# 종목 이름 가져오기 (가장 최근 기준 이름)
for i, code in enumerate(ticker_list):
    try:
        name = stock.get_market_ticker_name(code)
        
        # --- [필터링 조건] ---
        # 1. 스팩(SPAC) 제거
        if '스팩' in name: continue
        
        # 2. 우선주 제거 (코드 끝자리가 0이 아니면 우선주인 경우가 많음 예: 005935)
        #    더 정확히는 이름에 '우'가 들어가는지 체크
        if code[-1] != '0': continue 
        if '우B' in name or '우(전환)' in name: continue

        # 3. 리츠/선박/인프라 제거
        if '리츠' in name or '선박' in name or '인프라' in name: continue
        
        # 4. ETF/ETN 등은 pykrx get_market_ticker_list에서 기본적으로 걸러지지만(주식만 줌), 혹시 모르니 확인
        # (티커 리스트 함수 자체가 주식만 반환하므로 안심해도 됨)

        final_ticker_list.append({'code': code, 'name': name})
        
    except:
        pass
    
    if i % 1000 == 0: print(f"{i}/{len(ticker_list)} 확인 중...")

print(f"필터링 완료: {len(all_tickers)}개 -> {len(final_ticker_list)}개")

# ==============================================================================
# 4. DART Corp Code 매핑 (가장 중요)
# ==============================================================================
print("\n[DART 매핑] 종목코드(KRX) -> 고유번호(DART) 연결 중...")

# DART의 전체 기업 목록 로드 (약 10만개, 비상장 포함)
dart_corp_df = dart.corp_codes 

# KRX 리스트를 DataFrame으로 변환
krx_df = pd.DataFrame(final_ticker_list)

# DART 목록과 Merge (stock_code 기준)
# DART에는 stock_code가 없는 비상장도 많음 -> Inner Join하면 '상장사'만 남음
merged_df = pd.merge(krx_df, dart_corp_df, left_on='code', right_on='stock_code', how='inner')

# 필요한 컬럼만 정리
# code: KRX 종목코드 (005930)
# corp_code: DART 고유번호 (00126380) - API 호출용
final_df = merged_df[['code', 'corp_code', 'corp_name']]

# ==============================================================================
# 5. 저장
# ==============================================================================
save_path = "target_ticker_list_v49.csv"
final_df.to_csv(save_path, index=False, encoding='utf-8-sig')

print(f"\n[완료] 최종 수집 대상 종목 저장됨: {save_path}")
print(f"총 대상 종목 수: {len(final_df)}")
print("이 파일을 로드해서 수집기를 돌리시면 됩니다.")
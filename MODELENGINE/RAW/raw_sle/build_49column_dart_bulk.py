#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
extract_dart_v49_financial.py

Read DART batch ZIPs and extract v49 financial columns (22~49).
Performance Optimized Version (Fully Vectorized).
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd
import numpy as np

# =============================================================================
# [USER CONFIGURATION]
# 사용자가 직접 수정 가능한 기본 설정값입니다.
# =============================================================================
DEFAULT_CONFIG = {
    # DART 원본 데이터(ZIP 파일들)가 있는 경로
    "IN_DIR": r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date\sle_raw\dart_bulk\dart_bulk_origin_15_25year",
    
    # 결과를 저장할 상위 폴더 (이 안에 자동으로 하위 폴더가 생성됨)
    "OUT_BASE_DIR": r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date\sle_raw\dart_bulk",
    
    # 생성될 결과 폴더의 기본 이름 (중복 시 _test1, _test2 ... 자동 부착)
    "OUT_FOLDER_NAME": "dart_bulk_create",
    
    # DART 기업 목록 파일 경로
    "CORP_LIST": r"G:\autostockG\MODELENGINE\RAW\raw_sle\dart_corp_list.xml",
    
    # 추출할 연도 범위 (쿼터 옵션이 있으면 그게 우선함)
    "YEARS": "2015:2025",
    
    # 추출할 특정 분기 (콤마로 구분, 비워두면 전체 추출)
    # 단일 분기 테스트
    "QUARTERS": "2016_1Q",
    
    # 특정 종목만 추출하고 싶을 때 사용하는 필터 파일 경로 (전체 추출 시 빈 문자열 "")
    "CODES_FILTER": "", 
    
    # 파생 변수 계산 반복 횟수 (2회면 충분함, 높을수록 느려짐)
    "MAX_ITER": 2
}

# =============================================================================
# [V5] 정규화/로그 설정
# =============================================================================
SIGN_FLIP_COLS = {"bs_total_debt", "cf_capex", "cf_dividends_paid", "is_depreciation"}
DROP_NEGATIVE_COLS = {"is_cost_of_sales", "is_sga"}
EPS_ABS_LIMIT = 100_000
SIGN_FLIP_LOG_PATH: Optional[Path] = None
_SIGN_FLIP_LOG_INIT = False


def setup_sign_flip_log(out_dir: Path) -> None:
    global SIGN_FLIP_LOG_PATH, _SIGN_FLIP_LOG_INIT
    SIGN_FLIP_LOG_PATH = out_dir / "sign_flip_log.csv"
    _SIGN_FLIP_LOG_INIT = False
    if SIGN_FLIP_LOG_PATH.exists():
        try:
            SIGN_FLIP_LOG_PATH.unlink()
        except Exception:
            pass
    try:
        with SIGN_FLIP_LOG_PATH.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["stock_code", "year", "col_id", "original_value", "normalized_value"])
        _SIGN_FLIP_LOG_INIT = True
    except Exception:
        _SIGN_FLIP_LOG_INIT = False


def log_sign_flip_rows(df: pd.DataFrame, year: int) -> None:
    global _SIGN_FLIP_LOG_INIT
    if SIGN_FLIP_LOG_PATH is None or df is None or df.empty:
        return
    try:
        with SIGN_FLIP_LOG_PATH.open("a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            if not _SIGN_FLIP_LOG_INIT:
                writer.writerow(["stock_code", "year", "col_id", "original_value", "normalized_value"])
                _SIGN_FLIP_LOG_INIT = True
            for row in df.itertuples(index=False):
                writer.writerow([row.stock_code, year, row.col_id, row.original_value, row.normalized_value])
    except Exception:
        pass


def _normalize_candidate_df(df: pd.DataFrame, year: int) -> pd.DataFrame:
    if df is None or df.empty:
        return df
    if "value" not in df.columns or "col_id" not in df.columns:
        return df
    df = df.copy()
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df[df["value"].notna()]
    drop_mask = df["col_id"].isin(DROP_NEGATIVE_COLS) & (df["value"] < 0)
    if drop_mask.any():
        df = df.loc[~drop_mask].copy()
    flip_mask = df["col_id"].isin(SIGN_FLIP_COLS) & (df["value"] < 0)
    if flip_mask.any():
        flips = df.loc[flip_mask, ["stock_code", "col_id", "value"]].copy()
        flips = flips.rename(columns={"value": "original_value"})
        flips["normalized_value"] = flips["original_value"].abs()
        df.loc[flip_mask, "value"] = df.loc[flip_mask, "value"].abs()
        log_sign_flip_rows(flips, year)
    return df
# =============================================================================

DETECT_MISSING_ENABLED = True
DETECT_TARGET_QUARTERS = {"2016_1Q"}
DETECT_MAX_HITS = 200000


COL42: List[str] = [
    # BS
    "bs_assets",
    "bs_current_assets",
    "bs_noncurrent_assets",
    "bs_liabilities",
    "bs_current_liabilities",
    "bs_noncurrent_liabilities",
    "bs_equity",
    "bs_equity_parent",
    "bs_equity_noncontrolling",
    "bs_issued_capital",
    "bs_retained_earnings",
    "bs_total_debt",
    # IS
    "is_revenue",
    "is_cost_of_sales",
    "is_gross_profit",
    "is_sga",
    "is_operating_income",
    "is_finance_income",
    "is_finance_costs",
    "is_other_gains",
    "is_other_losses",
    "is_pretax_profit",
    "is_tax_expense",
    "is_cont_op_profit",
    "is_disc_op_profit",
    "is_net_income",
    "is_net_income_parent",
    "is_eps",
    # CF
    "cf_operating",
    "cf_investing",
    "cf_financing",
    "cf_dividends_paid",
    "cf_cash_start",
    "cf_cash_end",
    "cf_fx_effect",
    "cf_net_increase",
    # CIS
    "cis_oci",
    "cis_ci",
    "cis_ci_parent",
    "cis_ci_noncontrolling",
    # Extra
    "is_depreciation",
    "is_amortization",
    "cf_capex",
]

SUM_COLS = {"is_depreciation", "is_amortization", "cf_capex", "bs_total_debt"}

V49_COLS: List[str] = [
    "22_code",
    "23_corp_code",
    "24_bsns_year",
    "25_reprt_code",
    "26_announce_date",
    "27_fs_div",
    "28_rcept_no",
    "29_version",
    "30_revenue",
    "31_cost_of_sales",
    "32_sga_expenses",
    "33_op_income",
    "34_net_income_parent",
    "35_eps_reported",
    "36_total_assets",
    "37_current_assets",
    "38_total_liabilities",
    "39_current_liabilities",
    "40_total_equity",
    "41_equity_parent",
    "42_retained_earnings",
    "43_total_debt",
    "44_cash_flow_op",
    "45_cash_flow_inv",
    "46_cash_flow_fin",
    "47_capex",
    "48_cf_dividends_paid",
    "49_depreciation",
]

# Target groups for column ids
COL_GROUP_PREF: Dict[str, List[str]] = {}
for c in COL42:
    if c.startswith("bs_"):
        COL_GROUP_PREF[c] = ["BS"]
    elif c.startswith("cf_"):
        COL_GROUP_PREF[c] = ["CF"]
    elif c.startswith("cis_"):
        COL_GROUP_PREF[c] = ["CIS"]
    elif c.startswith("is_"):
        COL_GROUP_PREF[c] = ["IS", "CIS"]
    else:
        COL_GROUP_PREF[c] = ["IS"]

COL_GROUP_PREF["is_depreciation"] = ["IS", "CIS", "CF"]
COL_GROUP_PREF["is_amortization"] = ["IS", "CIS", "CF"]

# v49 column 48 can appear in statement of changes in equity (CE/SCE) in DART bulk
COL_GROUP_PREF["cf_dividends_paid"] = ["CF", "SCE"]


FIN_KEYWORDS = ["금융", "은행", "보험", "증권", "금융업", "금융지주"]
FIN_REVENUE_COMPONENT_TAGS = [
    "ifrs_InterestIncome",
    "ifrs-full_InterestIncome",
    "ifrs_FeeAndCommissionIncome",
    "ifrs-full_FeeAndCommissionIncome",
]
FIN_REVENUE_COMPONENT_RE = re.compile("|".join(re.escape(x) for x in FIN_REVENUE_COMPONENT_TAGS))

COLUMN_CODE_MAP: Dict[str, List[str]] = {
    # BS
    "bs_assets": ["ifrs_Assets", "ifrs-full_Assets", "Assets"],
    "bs_current_assets": ["ifrs_CurrentAssets", "ifrs-full_CurrentAssets", "CurrentAssets"],
    "bs_noncurrent_assets": ["ifrs_NoncurrentAssets", "ifrs-full_NoncurrentAssets", "NoncurrentAssets"],
    "bs_liabilities": ["ifrs_Liabilities", "ifrs-full_Liabilities", "Liabilities"],
    "bs_current_liabilities": ["ifrs_CurrentLiabilities", "ifrs-full_CurrentLiabilities", "CurrentLiabilities"],
    "bs_noncurrent_liabilities": ["ifrs_NoncurrentLiabilities", "ifrs-full_NoncurrentLiabilities", "NoncurrentLiabilities"],
    "bs_equity": [
        "ifrs_Equity",
        "ifrs-full_Equity",
        "Equity",
        "ifrs-full_EquityIncludingNoncontrollingInterests",
        "ifrs-full_EquityAttributableToOwnersOfParentAndNoncontrollingInterests",
    ],
    "bs_equity_parent": [
        "ifrs_EquityAttributableToOwnersOfParent",
        "ifrs-full_EquityAttributableToOwnersOfParent",
        "EquityAttributableToOwnersOfParent",
        "dart_EquityAttributableToOwnersOfParent",
        "dart_OwnersEquity",
    ],
    "bs_equity_noncontrolling": [
        "ifrs_NoncontrollingInterests",
        "ifrs-full_NoncontrollingInterests",
        "NoncontrollingInterests",
    ],
    "bs_issued_capital": [
        "ifrs_IssuedCapital",
        "ifrs-full_IssuedCapital",
        "IssuedCapital",
        "dart_ContributedEquity",
        "ContributedEquity",
    ],
    "bs_retained_earnings": ["ifrs_RetainedEarnings", "ifrs-full_RetainedEarnings", "RetainedEarnings"],
    "bs_total_debt": [
        "ifrs_Borrowings",
        "ifrs-full_Borrowings",
        "Borrowings",
        "ifrs_Bonds",
        "ifrs-full_Bonds",
        "Bonds",
        "dart_Bonds",
        "dart_ConvertibleBonds",
        "dart_BondsIssued",
        "dart_ShortTermBorrowings",
        "dart_LongTermBorrowings",
        "dart_LongTermBorrowingsGross",
        "dart_ShortTermFinancialLiabilities",
        "dart_LongTermFinancialLiabilities",
        "dart_CurrentFinancialLiabilities",
        "dart_NoncurrentFinancialLiabilities",
        "ifrs_FinancialLiabilitiesAtFairValueThroughProfitOrLoss",
        "ifrs_ShorttermBorrowings",
        "ifrs-full_ShorttermBorrowings",
        "ShorttermBorrowings",
        "ifrs_LongtermBorrowings",
        "ifrs-full_LongtermBorrowings",
        "LongtermBorrowings",
        "ifrs_CurrentBorrowings",
        "ifrs-full_CurrentBorrowings",
        "CurrentBorrowings",
        "ifrs_NoncurrentBorrowings",
        "ifrs-full_NoncurrentBorrowings",
        "NoncurrentBorrowings",
        "ifrs_CurrentPortionOfLongtermBorrowings",
        "ifrs-full_CurrentPortionOfLongtermBorrowings",
        "CurrentPortionOfLongtermBorrowings",
        "ifrs_CurrentPortionOfNoncurrentBorrowings",
        "ifrs-full_CurrentPortionOfNoncurrentBorrowings",
        "CurrentPortionOfNoncurrentBorrowings",
        "ifrs_CurrentPortionOfBonds",
        "ifrs-full_CurrentPortionOfBonds",
        "CurrentPortionOfBonds",
        "dart_CurrentPortionOfLongTermBorrowings",
        "dart_CurrentPortionOfBonds",
        "ifrs_LeaseLiabilities",
        "ifrs-full_LeaseLiabilities",
        "LeaseLiabilities",
        "dart_LeaseLiabilities",
    ],

    # IS
    "is_revenue": [
        "ifrs_Revenue",
        "ifrs-full_Revenue",
        "ifrs_OperatingRevenue",
        "dart_Revenue",
        "Revenue",
        "dart_OperatingRevenue",
        "ifrs-full_OperatingRevenue",
        "ifrs-full_InterestIncome",
        "ifrs-full_FeeAndCommissionIncome",
        "ifrs_InterestIncome",
        "ifrs_FeeAndCommissionIncome",
        "ifrs_InsuranceRevenue",
        "ifrs-full_InsuranceRevenue",
        "dart_InsuranceRevenue",
    ],
    "is_cost_of_sales": [
        "ifrs_CostOfSales",
        "ifrs-full_CostOfSales",
        "dart_CostOfSales",
        "CostOfSales",
        "ifrs_CostOfSalesAndServices",
        "ifrs_CostOfSalesIncludingFinanceCosts",
    ],
    "is_gross_profit": ["ifrs_GrossProfit", "ifrs-full_GrossProfit", "GrossProfit"],
    "is_sga": [
        "dart_SellingGeneralAndAdministrativeExpenses",
        "ifrs-full_SellingGeneralAndAdministrativeExpenses",
        "SellingGeneralAndAdministrativeExpenses",
        "SellingGeneralAndAdministrativeExpense",
        "dart_TotalSellingGeneralAdministrativeExpenses",
        "TotalSellingGeneralAdministrativeExpenses",
        "dart_GeneralAdministrativeExpenses",
        "GeneralAdministrativeExpenses",
    ],
    "is_operating_income": [
        "dart_OperatingIncomeLoss",
        "ifrs_OperatingIncomeLoss",
        "ifrs-full_OperatingIncomeLoss",
        "OperatingIncomeLoss",
    ],
    "is_finance_income": ["ifrs_FinanceIncome", "ifrs-full_FinanceIncome", "FinanceIncome"],
    "is_finance_costs": ["ifrs_FinanceCosts", "ifrs-full_FinanceCosts", "FinanceCosts"],
    "is_other_gains": ["ifrs_OtherGains", "ifrs-full_OtherGains", "dart_OtherGains", "OtherGains"],
    "is_other_losses": ["ifrs_OtherLosses", "ifrs-full_OtherLosses", "dart_OtherLosses", "OtherLosses"],
    "is_pretax_profit": [
        "ifrs_ProfitLossBeforeTax",
        "ifrs-full_ProfitLossBeforeTax",
        "dart_ProfitLossBeforeTax",
        "ProfitLossBeforeTax",
    ],
    "is_tax_expense": [
        "ifrs_IncomeTaxExpenseContinuingOperations",
        "ifrs-full_IncomeTaxExpenseContinuingOperations",
        "IncomeTaxExpenseContinuingOperations",
        "ifrs_IncomeTaxExpense",
        "ifrs-full_IncomeTaxExpense",
        "IncomeTaxExpense",
    ],
    "is_cont_op_profit": [
        "ifrs_ProfitLossFromContinuingOperations",
        "ifrs-full_ProfitLossFromContinuingOperations",
        "ProfitLossFromContinuingOperations",
    ],
    "is_disc_op_profit": [
        "ifrs_ProfitLossFromDiscontinuedOperations",
        "ifrs-full_ProfitLossFromDiscontinuedOperations",
        "ProfitLossFromDiscontinuedOperations",
    ],
    "is_net_income": ["ifrs_ProfitLoss", "ifrs-full_ProfitLoss", "ProfitLoss"],
    "is_net_income_parent": [
        "ifrs_ProfitLossAttributableToOwnersOfParent",
        "ifrs-full_ProfitLossAttributableToOwnersOfParent",
        "ProfitLossAttributableToOwnersOfParent",
    ],
    "is_eps": [
        "ifrs_BasicEarningsLossPerShare",
        "ifrs-full_BasicEarningsLossPerShare",
        "BasicEarningsLossPerShare",
        "BasicEarningsPerShare",
        "ifrs_BasicEarningsLossPerShareFromContinuingOperations",
        "ifrs-full_BasicEarningsLossPerShareFromContinuingOperations",
        "BasicEarningsLossPerShareFromContinuingOperations",
        "ifrs_DilutedEarningsLossPerShareFromContinuingOperations",
        "ifrs-full_DilutedEarningsLossPerShareFromContinuingOperations",
        "DilutedEarningsLossPerShareFromContinuingOperations",
    ],

    # CF
    "cf_operating": [
        "ifrs_CashFlowsFromUsedInOperatingActivities",
        "ifrs-full_CashFlowsFromUsedInOperatingActivities",
        "CashFlowsFromUsedInOperatingActivities",
    ],
    "cf_investing": [
        "ifrs_CashFlowsFromUsedInInvestingActivities",
        "ifrs-full_CashFlowsFromUsedInInvestingActivities",
        "CashFlowsFromUsedInInvestingActivities",
    ],
    "cf_financing": [
        "ifrs_CashFlowsFromUsedInFinancingActivities",
        "ifrs-full_CashFlowsFromUsedInFinancingActivities",
        "CashFlowsFromUsedInFinancingActivities",
    ],
    "cf_dividends_paid": [
        "ifrs_DividendsPaid",
        "ifrs-full_DividendsPaid",
        "dart_DividendsPaid",
        "DividendsPaid",
        "ifrs_DividendsPaidClassifiedAsFinancingActivities",
        "ifrs-full_DividendsPaidClassifiedAsFinancingActivities",
        "DividendsPaidClassifiedAsFinancingActivities",
        "dart_DividendsPaidClassifiedAsFinancingActivities",
        "ifrs_DividendsPaidClassifiedAsOperatingActivities",
        "ifrs-full_DividendsPaidClassifiedAsOperatingActivities",
        "DividendsPaidClassifiedAsOperatingActivities",
        "ifrs_CashFlowsFromUsedInDividendsPaid",
        "ifrs-full_CashFlowsFromUsedInDividendsPaid",
        "dart_CashFlowsFromUsedInDividendsPaid",
        "dart_AnnualDividendsPaid",
        "dart_DividendToHybridBond",
        "dart_DividendsPaidToHybridBond",
        "dart_InterimDividendsPaid",
        "ifrs-full_DividendsRecognisedAsDistributionsToOwnersOfParent",
        "ifrs-full_DividendsRecognisedAsDistributionsToNoncontrollingInterests",
        "ifrs-full_DividendsPaidToNoncontrollingInterests",
        "ifrs-full_DividendsPaidToNoncontrollingInterestsClassifiedAsFinancingActivities",
    ],
    "cf_cash_start": [
        "ifrs_CashAndCashEquivalentsAtBeginningOfPeriod",
        "ifrs-full_CashAndCashEquivalentsAtBeginningOfPeriod",
        "CashAndCashEquivalentsAtBeginningOfPeriod",
        "CashAndCashEquivalentsAtBeginningOfPeriodCf",
        "ifrs_CashAndCashEquivalentsAtBeginningOfPeriodCf",
        "ifrs-full_CashAndCashEquivalentsAtBeginningOfPeriodCf",
        "dart_CashAndCashEquivalentsAtBeginningOfPeriodCf",
    ],
    "cf_cash_end": [
        "ifrs_CashAndCashEquivalentsAtEndOfPeriod",
        "ifrs-full_CashAndCashEquivalentsAtEndOfPeriod",
        "CashAndCashEquivalentsAtEndOfPeriod",
        "CashAndCashEquivalentsAtEndOfPeriodCf",
        "ifrs_CashAndCashEquivalentsAtEndOfPeriodCf",
        "ifrs-full_CashAndCashEquivalentsAtEndOfPeriodCf",
        "dart_CashAndCashEquivalentsAtEndOfPeriodCf",
        "ifrs_CashAndCashEquivalents",
        "CashAndCashEquivalents",
    ],
    "cf_fx_effect": [
        "ifrs_EffectOfExchangeRateChangesOnCashAndCashEquivalents",
        "ifrs-full_EffectOfExchangeRateChangesOnCashAndCashEquivalents",
        "EffectOfExchangeRateChangesOnCashAndCashEquivalents",
    ],
    "cf_net_increase": [
        "ifrs_IncreaseDecreaseInCashAndCashEquivalents",
        "ifrs-full_IncreaseDecreaseInCashAndCashEquivalents",
        "IncreaseDecreaseInCashAndCashEquivalents",
    ],

    # CIS
    "cis_oci": ["ifrs_OtherComprehensiveIncome", "ifrs-full_OtherComprehensiveIncome", "OtherComprehensiveIncome"],
    "cis_ci": ["ifrs_ComprehensiveIncome", "ifrs-full_ComprehensiveIncome", "ComprehensiveIncome"],
    "cis_ci_parent": [
        "ifrs_ComprehensiveIncomeAttributableToOwnersOfParent",
        "ifrs-full_ComprehensiveIncomeAttributableToOwnersOfParent",
        "ComprehensiveIncomeAttributableToOwnersOfParent",
    ],
    "cis_ci_noncontrolling": [
        "ifrs_ComprehensiveIncomeAttributableToNoncontrollingInterests",
        "ifrs-full_ComprehensiveIncomeAttributableToNoncontrollingInterests",
        "ComprehensiveIncomeAttributableToNoncontrollingInterests",
        "ComprehensiveIncomeAttributableToNonControllingInterests",
    ],

    # Extra
    "is_depreciation": [
        "ifrs-full_DepreciationAndAmortisationExpense",
        "ifrs_DepreciationAndAmortisationExpense",
        "ifrs_DepreciationAndAmortizationExpense",
        "ifrs-full_DepreciationAndAmortizationExpense",
        "DepreciationAndAmortisationExpense",
        "DepreciationAndAmortizationExpense",
        "dart_AdjustmentsForDepreciationExpense",
        "ifrs_AdjustmentsForDepreciationExpense",
        "ifrs-full_AdjustmentsForDepreciationExpense",
        "AdjustmentsForDepreciationExpense",
        "dart_AdjustmentsForDepreciation",
        "AdjustmentsForDepreciation",
        "dart_DepreciationExpense",
        "dart_Depreciation",
        "Depreciation",
        "DepreciationExpense",
        "ifrs_DepreciationExpense",
        "ifrs-full_DepreciationExpense",
        "ifrs_Depreciation",
        "ifrs-full_Depreciation",
        "dart_DepreciationAndAmortisationExpense",
        "dart_DepreciationAndAmortizationExpense",
        "dart_AdjustmentsForDepreciationAndAmortisationExpense",
        "dart_AdjustmentsForDepreciationAndAmortizationExpense",
        "ifrs_AdjustmentsForDepreciationAndAmortisationExpense",
        "ifrs-full_AdjustmentsForDepreciationAndAmortisationExpense",
        "ifrs_AdjustmentsForDepreciationAndAmortizationExpense",
        "ifrs-full_AdjustmentsForDepreciationAndAmortizationExpense",
        "AdjustmentsForDepreciationAndAmortisationExpense",
        "AdjustmentsForDepreciationAndAmortizationExpense",
        "dart_DepreciationExpenseSellingGeneralAdministrativeExpenses",
        "dart_AdjustmentsForDepreciationRightofuseAssets",
        "dart_AdjustmentsForDepreciationInvestmentProperty",
        "ifrs_DepreciationRightofuseAssets",
        "ifrs-full_DepreciationRightofuseAssets",
        "dart_AdjustmentsForDepreciationLeasedAssets",
        "dart_InvestmentPropertyDepreciationExpenseSellingGeneralAdministrativeExpenses",
    ],
    "is_amortization": [
        "dart_AdjustmentsForAmortisationExpense",
        "ifrs_AdjustmentsForAmortisationExpense",
        "ifrs-full_AdjustmentsForAmortisationExpense",
        "AdjustmentsForAmortisationExpense",
        "AdjustmentsForAmortizationExpense",
        "dart_AmortisationExpense",
        "dart_AmortisationExpenseSellingGeneralAdministrativeExpenses",
        "ifrs-full_AmortisationExpense",
        "AmortisationExpense",
        "Amortisation",
        "Amortization",
        "AmortizationExpense",
    ],
    "cf_capex": [
        "ifrs_PurchaseOfPropertyPlantAndEquipment",
        "ifrs-full_PurchaseOfPropertyPlantAndEquipment",
        "PurchaseOfPropertyPlantAndEquipment",
        "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        "ifrs_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        "ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        "dart_PurchaseOfPropertyPlantAndEquipment",
        "dart_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        "dart_AcquisitionOfPropertyPlantAndEquipment",
        "dart_PurchaseOfLand",
        "dart_PurchaseOfBuildings",
        "dart_PurchaseOfMachinery",
        "dart_ConstructionInProgress",
        "ifrs_PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities",
        "ifrs-full_PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities",
        "PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities",
        "ifrs_PurchaseOfIntangibleAssets",
        "ifrs-full_PurchaseOfIntangibleAssets",
        "dart_PurchaseOfIntangibleAssets",
    ],
}

ACCOUNT_NM_FALLBACK: Dict[str, List[str]] = {
    "bs_issued_capital": [r"자본금"],
    "bs_retained_earnings": [r"이익잉여금", r"결손금"],
}

ACCOUNT_NM_MAP_STRICT: Dict[str, List[str]] = {
    # BS
    "bs_assets": [r"^자산총계$"],
    "bs_current_assets": [r"^유동자산$"],
    "bs_noncurrent_assets": [r"^비유동자산$"],
    "bs_liabilities": [r"^부채총계$"],
    "bs_current_liabilities": [r"^유동부채$"],
    "bs_noncurrent_liabilities": [r"^비유동부채$"],
    "bs_equity": [r"^자본총계$"],
    "bs_equity_noncontrolling": [r"^비지배지분$|^비지배주주지분$|^비지배지분\\(순자산\\)$"],
    "bs_issued_capital": [r"^자본금$"],
    "bs_retained_earnings": [r"^이익잉여금$|^결손금$"],
    "bs_total_debt": [r"^총차입금$|^차입금총계$|^차입금$|^단기차입금$|^장기차입금$|^차입부채$|^사채$|^금융부채$"],

    # IS
    "is_revenue": [r"^매출액$|^매출$|^영업수익$|^순매출액$|^매출액\\(순\\)$|^매출총액$"],
    "is_cost_of_sales": [r"^매출원가$|^서비스원가$|^용역원가$|^매출비용$"],
    "is_gross_profit": [r"^매출총이익$"],
    "is_sga": [r"^판매비와관리비$|^판매비및관리비$|^판관비$|^영업비용$|^일반관리비$"],
    "is_operating_income": [r"^영업이익$|^영업손실$|^영업이익\\(손실\\)$"],
    "is_finance_income": [r"^금융수익$"],
    "is_finance_costs": [r"^금융비용$"],
    "is_other_gains": [r"^기타수익$"],
    "is_other_losses": [r"^기타비용$|^기타손실$"],
    "is_pretax_profit": [r"^법인세비용차감전순이익$|^법인세비용차감전이익$|^법인세비용차감전손익$"],
    "is_tax_expense": [r"^법인세비용$|^법인세비용\\(수익\\)$"],
    "is_cont_op_profit": [r"^계속영업이익$|^계속영업손익$"],
    "is_disc_op_profit": [r"^중단영업이익$|^중단영업손익$"],
    "is_net_income": [r"^당기순이익$|^분기순이익$|^반기순이익$|^연결당기순이익$|^당기순이익\\(손실\\)$"],
    "is_net_income_parent": [
        r"^지배기업주주지분순이익$",
        r"^지배주주지분순이익$",
        r"^지배주주순이익$",
        r"^지배기업의소유주에게귀속되는당기순이익$",
        r"^지배기업의소유주에게귀속되는분기순이익$",
        r"^지배기업주주지분당기순이익$",
        r"^지배기업의소유주에게귀속되는순이익$",
        r"^지배기업소유주지분순이익$",
        r"^지배기업소유주에게귀속되는순이익$",
        r"^지배기업의소유주에게귀속되는이익$",
    ],
    "is_eps": [
        r"^기본주당이익$|^기본주당손익$|^기본주당순이익$|^기본주당순이익\\(손실\\)$",
        r"^희석주당이익$|^희석주당손익$|^희석주당순이익$|^희석주당순이익\\(손실\\)$",
        r"^주당손익$|^주당순이익$|^주당순이익\\(손실\\)$",
        r"^기본주당손익및희석주당손익$",
    ],

    # CF
    "cf_operating": [
        r"^영업활동현금흐름$|^영업활동현금흐름.*$",
        r"^영업활동으로인한현금흐름$|^영업활동으로인한현금흐름.*$",
        r"^영업활동으로부터의현금흐름$|^영업활동으로부터의현금흐름.*$",
        r"^[ⅠI1\.\-\s]*영업활동으로인한순현금흐름$|^[ⅠI1\.\-\s]*영업활동으로인한순현금흐름.*$",
        r"^[ⅠI1\.\-\s]*영업활동순현금흐름$|^[ⅠI1\.\-\s]*영업활동순현금흐름.*$",
    ],
    "cf_investing": [
        r"^투자활동현금흐름$|^투자활동현금흐름.*$",
        r"^투자활동으로인한현금흐름$|^투자활동으로인한현금흐름.*$",
        r"^투자활동으로부터의현금흐름$|^투자활동으로부터의현금흐름.*$",
        r"^[ⅠI1\.\-\s]*투자활동으로인한순현금흐름$|^[ⅠI1\.\-\s]*투자활동으로인한순현금흐름.*$",
        r"^[ⅠI1\.\-\s]*투자활동순현금흐름$|^[ⅠI1\.\-\s]*투자활동순현금흐름.*$",
    ],
    "cf_financing": [
        r"^재무활동현금흐름$|^재무활동현금흐름.*$",
        r"^재무활동으로인한현금흐름$|^재무활동으로인한현금흐름.*$",
        r"^재무활동으로부터의현금흐름$|^재무활동으로부터의현금흐름.*$",
        r"^[ⅠI1\.\-\s]*재무활동으로인한순현금흐름$|^[ⅠI1\.\-\s]*재무활동으로인한순현금흐름.*$",
        r"^[ⅠI1\.\-\s]*재무활동순현금흐름$|^[ⅠI1\.\-\s]*재무활동순현금흐름.*$",
    ],
    "cf_dividends_paid": [
        r"^배당금지급$|^배당금지급액$|^배당금의지급$|^배당의지급$",
        r"배당금.*지급",
        r"현금배당.*지급",
        r"분배금.*지급",
    ],
    "cf_cash_start": [r"^기초현금및현금성자산$|^기초현금및현금성자산잔액$"],
    "cf_cash_end": [r"^기말현금및현금성자산$|^기말현금및현금성자산잔액$"],
    "cf_fx_effect": [r"^환율변동효과$|^현금및현금성자산에대한환율변동효과$"],
    "cf_net_increase": [r"^현금및현금성자산의증가\\(감소\\)$|^현금및현금성자산의증가감소$"],
    "cf_capex": [
        r"^유형자산의취득$|^유형자산취득$|^무형자산의취득$|^자산의취득$|^재무활동으로인한유형자산의취득$|^재무활동으로인한무형자산의취득$",
        r"유형자산.*취득",
        r"기계장치.*취득",
        r"시설투자",
        r"건설중인자산.*증가",
        r"토지.*취득",
        r"건물.*취득",
        r"구축물.*취득",
        r"차량운반구.*취득",
        r"공구.*취득",
        r"비품.*취득",
    ],

    # CIS
    "cis_oci": [r"^기타포괄손익$"],
    "cis_ci": [r"^포괄손익$"],
    "cis_ci_parent": [r"^지배기업주주지분포괄손익$|^지배기업소유주지분포괄손익$"],
    "cis_ci_noncontrolling": [r"^비지배지분포괄손익$|^비지배주주지분포괄손익$"],

    # Extra
    "is_depreciation": [
        r"^감가상각비$|^유형자산감가상각비$",
        r"^감가상각비및무형자산상각비$|^감가상각비및무형자산상각$",
        r"^감가상각및무형자산상각비$|^감가상각및무형자산상각$|^감가상각비및상각비$|^감가상각및상각비$|^감가상각비와무형자산상각비$",
        r"^상각비$",
        r"감가상각비",
        r"자산상각",
        r"유형자산.*상각비?",
        r"무형자산.*상각비?",
        r"조정.*감가상각",
        r"감가상각.*조정",
    ],
    "is_amortization": [r"^무형자산상각비$|^무형자산상각$"],
}

ACCOUNT_NM_MAP_LOOSE: Dict[str, List[str]] = {
    "bs_assets": [r"자산총계"],
    "bs_current_assets": [r"유동자산"],
    "bs_noncurrent_assets": [r"비유동자산"],
    "bs_liabilities": [r"부채총계"],
    "bs_current_liabilities": [r"유동부채"],
    "bs_noncurrent_liabilities": [r"비유동부채"],
    "bs_equity": [r"자본총계"],
    "bs_equity_noncontrolling": [r"비지배지분|비지배주주지분"],
    "bs_issued_capital": [r"자본금"],
    "bs_retained_earnings": [r"이익잉여금|결손금"],
    "bs_total_debt": [r"총차입|차입금|단기차입|장기차입|차입부채|사채|회사채|유동성장기부채|유동성장기차입|금융부채"],
    "is_revenue": [r"매출|영업수익|순매출|매출총액"],
    "is_cost_of_sales": [r"매출원가|서비스원가"],
    "is_gross_profit": [r"매출총이익|매출총손실"],
    "is_sga": [r"판매비와관리비|판매비및관리비|판매비|관리비|판관비|영업비용"],
    "is_operating_income": [r"영업이익|영업손실"],
    "is_finance_income": [r"금융수익|이자수익"],
    "is_finance_costs": [r"금융비용|이자비용"],
    "is_other_gains": [r"기타수익"],
    "is_other_losses": [r"기타비용|기타손실"],
    "is_pretax_profit": [r"법인세비용차감전"],
    "is_tax_expense": [r"법인세비용"],
    "is_cont_op_profit": [r"계속영업"],
    "is_disc_op_profit": [r"중단영업"],
    "is_net_income": [r"당기순이익|순이익"],
    "is_net_income_parent": [r"지배기업|소유주|지배주주"],
    "is_eps": [r"주당이익|주당손익|주당순이익|희석주당|기본주당|EarningsPerShare|EPS"],
    "cf_operating": [r"영업활동현금흐름|영업활동으로인한현금흐름|영업활동으로부터의현금흐름"],
    "cf_investing": [r"투자활동현금흐름|투자활동으로인한현금흐름|투자활동으로부터의현금흐름"],
    "cf_financing": [r"재무활동현금흐름|재무활동으로인한현금흐름|재무활동으로부터의현금흐름"],
    "cf_dividends_paid": [
        r"배당금.*지급",
        r"현금배당.*지급",
        r"배당.*지급",
        r"분배금.*지급",
    ],
    "cf_cash_start": [r"기초현금"],
    "cf_cash_end": [r"기말현금"],
    "cf_fx_effect": [r"환율변동효과"],
    "cf_net_increase": [r"현금및현금성자산의증가|현금및현금성자산증가"],
    "cf_capex": [
        r"유형자산.*취득|CAPEX|취득금액|취득현금",
        r"기계장치.*취득",
        r"시설투자",
        r"건설중인자산.*증가",
        r"토지.*취득|건물.*취득|구축물.*취득|차량.*취득|공구.*취득|비품.*취득",
    ],
    "cis_oci": [r"기타포괄손익"],
    "cis_ci": [r"포괄손익"],
    "cis_ci_parent": [r"지배기업.*포괄손익|소유주.*포괄손익"],
    "cis_ci_noncontrolling": [r"비지배.*포괄손익"],
    "is_depreciation": [
        r"감가상각",
        r"감가상각비",
        r"감가상각비및무형자산상각비",
        r"감가상각및무형자산상각|감가상각비및상각비|감가상각비와무형자산상각비",
        r"상각비",
        r"자산상각",
        r"유형자산.*상각비?",
        r"무형자산.*상각비?",
        r"조정.*감가상각",
        r"감가상각.*조정",
    ],
    "is_amortization": [r"상각"],
}

# regex precompile
ACCOUNT_NM_FALLBACK_RE: Dict[str, List[re.Pattern]] = {
    k: [re.compile(p) for p in v] for k, v in ACCOUNT_NM_FALLBACK.items()
}
ACCOUNT_NM_MAP_STRICT_RE: Dict[str, List[re.Pattern]] = {
    k: [re.compile(p) for p in v] for k, v in ACCOUNT_NM_MAP_STRICT.items()
}
ACCOUNT_NM_MAP_LOOSE_RE: Dict[str, List[re.Pattern]] = {
    k: [re.compile(p) for p in v] for k, v in ACCOUNT_NM_MAP_LOOSE.items()
}

_prefilter_patterns: List[str] = []
for _d in (ACCOUNT_NM_FALLBACK, ACCOUNT_NM_MAP_STRICT, ACCOUNT_NM_MAP_LOOSE):
    for _pats in _d.values():
        _prefilter_patterns.extend(_pats)
_prefilter_patterns.append(r"영업수익")
NAME_PREFILTER_RE = re.compile("|".join(f"(?:{p})" for p in sorted(set(_prefilter_patterns))))

TAG_EXACT_GUARD_RE: Dict[str, List[re.Pattern]] = {}
for _src in (ACCOUNT_NM_MAP_STRICT_RE, ACCOUNT_NM_MAP_LOOSE_RE):
    for _col, _pats in _src.items():
        TAG_EXACT_GUARD_RE.setdefault(_col, []).extend(_pats)

TAG_FUZZY_GUARD: Dict[str, List[str]] = {
    "bs_assets": [r"자산총계"],
    "bs_current_assets": [r"유동자산"],
    "bs_noncurrent_assets": [r"비유동자산"],
    "bs_liabilities": [r"부채총계"],
    "bs_current_liabilities": [r"유동부채"],
    "bs_noncurrent_liabilities": [r"비유동부채"],
    "bs_equity": [r"자본총계|자본합계|자본"],
    "bs_total_debt": [r"총차입|차입금총계|차입금|단기차입|장기차입|차입부채|사채|회사채|유동성장기부채|유동성장기차입"],
    "cf_operating": [r"영업활동현금흐름", r"영업활동.*순현금흐름"],
    "cf_investing": [r"투자활동현금흐름", r"투자활동.*순현금흐름"],
    "cf_financing": [r"재무활동현금흐름", r"재무활동.*순현금흐름"],
    "cf_net_increase": [r"현금및현금성자산.*증가|증가감소"],
    "cf_cash_start": [r"기초현금"],
    "cf_cash_end": [r"기말현금"],
    "cf_capex": [r"유형자산.*취득|CAPEX"],
    "cf_fx_effect": [r"환율변동효과"],
    "is_cost_of_sales": [r"매출원가|서비스원가"],
    "is_pretax_profit": [r"법인세비용차감전"],
}

TAG_FUZZY_GUARD_RE: Dict[str, List[re.Pattern]] = {
    k: [re.compile(p) for p in v] for k, v in TAG_FUZZY_GUARD.items()
}

DIVIDENDS_RECEIVE_PAT = r"수취|수익|수령|입금|받은|받기|Received|Income|RevenueFromDividends|DividendIncome"
DIVIDENDS_PAY_PAT = r"지급|배당금의지급|배당금지급|Paid"
CAPEX_EXCLUDE_PAT = r"재고자산|금융자산|금융|Financial|당기손익인식|투자부동산"
CAPEX_BIG_BROTHER_EXCLUDE_PAT = CAPEX_EXCLUDE_PAT
DEPRECIATION_EXCLUDE_PAT = r"환입|상계|제거|처분"

ISSUED_CAPITAL_GUARD = r"자본금|보통주자본금|우선주자본금|납입자본|납입자본금"
RETAINED_EARNINGS_GUARD = r"이익잉여금|결손금|미처분이익잉여금|미처분결손금"

CAPEX_FALLBACK_RE = re.compile("|".join(ACCOUNT_NM_MAP_STRICT["cf_capex"] + ACCOUNT_NM_MAP_LOOSE["cf_capex"]))
DIVIDENDS_FALLBACK_RE = re.compile("|".join(ACCOUNT_NM_MAP_STRICT["cf_dividends_paid"] + ACCOUNT_NM_MAP_LOOSE["cf_dividends_paid"]))
DEBT_FALLBACK_RE = re.compile("|".join(ACCOUNT_NM_MAP_STRICT["bs_total_debt"] + ACCOUNT_NM_MAP_LOOSE["bs_total_debt"]))
VALUE_TYPE_PREFERENCE = ["period", "diff", "cum", "instant"]


BASE_TO_COL: Dict[str, str] = {}
for col_id, codes in COLUMN_CODE_MAP.items():
    for code in codes:
        c = str(code).strip().replace("-", "_").replace(":", "_")
        if c.startswith("ifrs_full_"):
            c = "ifrs_" + c[len("ifrs_full_") :]
        if c.startswith("ifrs-full_"):
            c = "ifrs_" + c[len("ifrs-full_") :]
        if c.startswith("ifrs_") or c.startswith("dart_"):
            base = c.split("_", 1)[1]
        else:
            base = c
        BASE_TO_COL.setdefault(base, col_id)

BASE_KEYS_SORTED = sorted(BASE_TO_COL.keys(), key=len, reverse=True)


BASE_META_COLS = {
    "재무제표종류",
    "종목코드",
    "회사명",
    "시장구분",
    "업종",
    "업종명",
    "결산월",
    "결산기준일",
    "보고서종류",
    "통화",
    "항목코드",
    "항목명",
}

QUARTER_ORDER = {"1Q": 1, "2Q": 2, "3Q": 3, "4Q": 4}
REPRT_CODE_MAP = {"1Q": "11013", "2Q": "11012", "3Q": "11014", "4Q": "11011"}


@dataclass
class LongRow:
    stock_code: str
    industry_name: str
    col_id: str
    stmt_group: str
    scope: str
    format_pri: int
    fs_type: str
    account_code: str
    account_name: str
    col_source: str
    col_source_detail: str
    value_period: Optional[float]
    value_cum: Optional[float]
    amount_col_period: Optional[str]
    amount_col_cum: Optional[str]


def setup_logger(log_path: Path) -> logging.Logger:
    logger = logging.getLogger("dart42final")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    fh = logging.FileHandler(str(log_path), encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


def parse_years(years_str: str) -> List[int]:
    years_str = years_str.strip()
    if ":" in years_str:
        a, b = years_str.split(":", 1)
        y0, y1 = int(a), int(b)
        if y0 > y1:
            y0, y1 = y1, y0
        return list(range(y0, y1 + 1))
    return [int(x.strip()) for x in years_str.split(",") if x.strip()]


def load_corp_code_map(corp_list_path: Path) -> Dict[str, str]:
    if not corp_list_path.exists():
        return {}
    try:
        tree = ET.parse(str(corp_list_path))
    except Exception:
        return {}
    root = tree.getroot()
    out: Dict[str, str] = {}
    for item in root.findall(".//list"):
        corp = item.findtext("corp_code")
        stock = item.findtext("stock_code")
        if corp and stock:
            out[str(stock).zfill(6)] = str(corp).strip()
    return out


def _decode_text(raw: bytes) -> Optional[str]:
    text = None
    for enc in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return None
    return text


def _parse_header_cols(text: str) -> List[str]:
    if not text:
        return []
    line = text.splitlines()[0] if "\n" in text else text
    return line.split("\t")


def _build_usecols(cols: List[str]) -> Optional[List[str]]:
    if not cols:
        return None
    if "항목명" in cols:
        idx = cols.index("항목명") + 1
        amount_cols = cols[idx:]
        needed = [c for c in cols if c in BASE_META_COLS]
        usecols = needed + amount_cols
        return usecols or None
    return None


def _build_usecols_for_quarter(cols: List[str], quarter: str) -> Optional[List[str]]:
    if not cols:
        return None
    amount_cols = get_amount_columns(cols)
    if not amount_cols:
        return _build_usecols(cols)
    bs_col = pick_bs_column(amount_cols)
    flow_period_col, flow_cum_col = pick_flow_columns(amount_cols, quarter)
    prev_flow_period_col, prev_flow_cum_col = (None, None)
    if quarter in {"1Q", "2Q"}:
        prev_flow_period_col, prev_flow_cum_col = pick_flow_prev_columns(amount_cols, quarter)
    amount_keep = [c for c in [bs_col, flow_period_col, flow_cum_col, prev_flow_period_col, prev_flow_cum_col] if c]
    needed = [c for c in cols if c in BASE_META_COLS]
    usecols = []
    for c in needed + amount_keep:
        if c not in usecols:
            usecols.append(c)
    return usecols or None


def read_txt_from_zip(zp: zipfile.ZipFile, member: str, quarter: str) -> Optional[pd.DataFrame]:
    logger = logging.getLogger("dart42final")
    t_enter = time.perf_counter()
    logger.info(f"[read_txt_from_zip] enter member={member} quarter={quarter}")
    text = _decode_text(zp.read(member))
    if text is None:
        return None
    usecols = _build_usecols_for_quarter(_parse_header_cols(text), quarter)
    try:
        t_c = time.perf_counter()
        df = pd.read_csv(
            io.StringIO(text),
            sep="\t",
            dtype=str,
            engine="c",
            quoting=csv.QUOTE_NONE,
            usecols=usecols,
            low_memory=False,
        )
        logger.info(f"[read_txt_from_zip] c_engine_ok elapsed={time.perf_counter()-t_c:.3f}s total={time.perf_counter()-t_enter:.3f}s")
        logger.info(f"[CHECK][READ] file={member} rows={len(df)}")
        return df
    except Exception:
        logger.info(f"[read_txt_from_zip] c_engine_fail elapsed={time.perf_counter()-t_c:.3f}s fallback=python")
        try:
            t_p = time.perf_counter()
            df = pd.read_csv(io.StringIO(text), sep="\t", dtype=str, engine="python", usecols=usecols)
            logger.info(f"[read_txt_from_zip] python_engine_ok elapsed={time.perf_counter()-t_p:.3f}s total={time.perf_counter()-t_enter:.3f}s")
            logger.info(f"[CHECK][READ] file={member} rows={len(df)}")
            return df
        except Exception:
            logger.info(f"[read_txt_from_zip] python_engine_fail elapsed={time.perf_counter()-t_enter:.3f}s")
            return None


def read_txt_from_file(path: Path, quarter: str) -> Optional[pd.DataFrame]:
    logger = logging.getLogger("dart42final")
    t_enter = time.perf_counter()
    logger.info(f"[read_txt_from_file] enter path={path.name} quarter={quarter}")
    try:
        text = _decode_text(path.read_bytes())
    except Exception:
        return None
    if text is None:
        return None
    usecols = _build_usecols_for_quarter(_parse_header_cols(text), quarter)
    try:
        logger.info(f"[read_txt_from_file] c_engine_start path={path.name}")
        t_c = time.perf_counter()
        df = pd.read_csv(
            io.StringIO(text),
            sep="\t",
            dtype=str,
            engine="c",
            quoting=csv.QUOTE_NONE,
            usecols=usecols,
            low_memory=False,
        )
        logger.info(f"[read_txt_from_file] c_engine_ok elapsed={time.perf_counter()-t_c:.3f}s total={time.perf_counter()-t_enter:.3f}s")
        logger.info(f"[CHECK][READ] file={path.name} rows={len(df)}")
        return df
    except Exception:
        logger.info(f"[read_txt_from_file] c_engine_fail elapsed={time.perf_counter()-t_c:.3f}s fallback=python")
        try:
            logger.info(f"[read_txt_from_file] python_engine_start path={path.name}")
            t_p = time.perf_counter()
            df = pd.read_csv(io.StringIO(text), sep="\t", dtype=str, engine="python", usecols=usecols)
            logger.info(f"[read_txt_from_file] python_engine_ok elapsed={time.perf_counter()-t_p:.3f}s total={time.perf_counter()-t_enter:.3f}s")
            logger.info(f"[CHECK][READ] file={path.name} rows={len(df)}")
            return df
        except Exception:
            logger.info(f"[read_txt_from_file] python_engine_fail elapsed={time.perf_counter()-t_enter:.3f}s")
            return None


def get_amount_columns(cols: List[str]) -> List[str]:
    if "항목명" in cols:
        idx = cols.index("항목명") + 1
        return cols[idx:]
    return [c for c in cols if c not in BASE_META_COLS]


def pick_latest_column(cols: List[str]) -> Optional[str]:
    if not cols:
        return None

    def term_no(c: str) -> int:
        m = re.search(r"제\s*(\d+)\s*기", str(c))
        return int(m.group(1)) if m else -1

    def date_val(c: str) -> int:
        m = re.search(r"(\d{4})[./-](\d{2})[./-](\d{2})", str(c))
        if not m:
            return -1
        return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))

    scored: List[Tuple[int, int, str]] = []
    for c in cols:
        scored.append((term_no(c), date_val(c), c))
    scored.sort(reverse=True)
    return scored[0][2] if scored else None


def pick_bs_column(cols: List[str]) -> Optional[str]:
    if not cols:
        return None
    cur = [c for c in cols if ("당기" in str(c)) and ("전기" not in str(c))]
    if cur:
        return pick_latest_column(cur) or cur[0]
    return pick_latest_column(cols)


def pick_flow_columns(cols: List[str], quarter: str) -> Tuple[Optional[str], Optional[str]]:
    if not cols:
        return None, None
    cur = [c for c in cols if ("당기" in str(c)) and ("전기" not in str(c))]
    cur_no_end = [c for c in cur if "말" not in str(c)]
    if cur_no_end:
        cur = cur_no_end
    if not cur:
        col_latest = pick_latest_column(cols)
        return None, col_latest

    def classify(col: str) -> Optional[str]:
        s = str(col).replace(" ", "")
        if "누적" in s:
            return "cum"
        if "3개월" in s:
            return "period"
        if quarter == "1Q":
            if "1분기" in s or "당기" in s:
                return "period"
        if quarter == "2Q":
            if "반기" in s or "2분기" in s:
                return "cum"
        if quarter == "3Q":
            if "3분기" in s:
                return "cum"
        if quarter == "4Q":
            return "cum"
        return None

    period_cols = [c for c in cur if classify(c) == "period"]
    cum_cols = [c for c in cur if classify(c) == "cum"]

    col_period = pick_latest_column(period_cols) if period_cols else None
    col_cum = pick_latest_column(cum_cols) if cum_cols else None

    if col_cum is None:
        col_cum = pick_latest_column(cur)

    return col_period, col_cum


def pick_flow_prev_columns(cols: List[str], quarter: str) -> Tuple[Optional[str], Optional[str]]:
    if not cols:
        return None, None
    prev = [c for c in cols if ("전기" in str(c)) and ("전전기" not in str(c))]
    prev_no_end = [c for c in prev if "말" not in str(c)]
    if prev_no_end:
        prev = prev_no_end
    if not prev:
        return None, None

    def classify(col: str) -> Optional[str]:
        s = str(col).replace(" ", "")
        if "누적" in s:
            return "cum"
        if "3개월" in s:
            return "period"
        if quarter == "1Q":
            if "1분기" in s or "당기" in s:
                return "period"
        if quarter == "2Q":
            if "반기" in s or "2분기" in s:
                return "cum"
        if quarter == "3Q":
            if "3분기" in s:
                return "cum"
        if quarter == "4Q":
            return "cum"
        return None

    period_cols = [c for c in prev if classify(c) == "period"]
    cum_cols = [c for c in prev if classify(c) == "cum"]

    col_period = pick_latest_column(period_cols) if period_cols else None
    col_cum = pick_latest_column(cum_cols) if cum_cols else None

    if col_cum is None:
        col_cum = pick_latest_column(prev)

    return col_period, col_cum


def normalize_code_series(code_series: pd.Series) -> pd.Series:
    s = code_series.astype(str).str.strip()
    s = s.str.replace(":", "_", regex=False).str.replace("-", "_", regex=False)
    s = s.str.replace("ifrs-full_", "ifrs_", regex=False)
    s = s.str.replace("ifrs_full_", "ifrs_", regex=False)
    s = s.str.replace("ifrs-full:", "ifrs_", regex=False)
    s = s.str.replace("ifrs_full:", "ifrs_", regex=False)
    base = s.str.replace(r"^(ifrs_|dart_)", "", regex=True)
    return base


def map_by_code_fuzzy(code: str) -> Optional[str]:
    if not code:
        return None
    s = str(code).strip()
    if not s:
        return None
    s = s.replace(":", "_").replace("-", "_")
    s = s.replace("ifrs-full_", "ifrs_").replace("ifrs_full_", "ifrs_")
    s = s.replace("ifrs-full:", "ifrs_").replace("ifrs_full:", "ifrs_")
    if s.startswith("ifrs_") or s.startswith("dart_"):
        s = s.split("_", 1)[1]
    for key in BASE_KEYS_SORTED:
        if s.endswith(key):
            return BASE_TO_COL.get(key)
    return None


def map_by_account_name_detail(stmt_group: str, scope: str, account_nm: str) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(account_nm, str):
        return None, None
    nm = account_nm.replace(" ", "")
    if scope == "CONSOLIDATED":
        if ("지배" in nm and "주주" in nm and "지분" in nm) or ("지배" in nm and "소유주" in nm and "지분" in nm):
            return "bs_equity_parent", "account_nm_parent"
    for col_id, patterns in ACCOUNT_NM_FALLBACK_RE.items():
        for pat in patterns:
            if pat.search(nm):
                return col_id, "account_nm_fallback"
    for col_id, patterns in ACCOUNT_NM_MAP_STRICT_RE.items():
        if col_id.startswith("bs_") and stmt_group != "BS":
            continue
        if col_id.startswith("cf_") and stmt_group != "CF":
            if not (col_id == "cf_dividends_paid" and stmt_group == "SCE"):
                continue
        if col_id.startswith("cis_") and stmt_group != "CIS":
            continue
        if col_id.startswith("is_") and stmt_group not in {"IS", "CIS"}:
            if not (stmt_group == "CF" and col_id in {"is_depreciation", "is_amortization"}):
                continue
        if col_id == "is_cont_op_profit" and "주당" in nm:
            continue
        for pat in patterns:
            if pat.search(nm):
                return col_id, "account_nm_strict"
    for col_id, patterns in ACCOUNT_NM_MAP_LOOSE_RE.items():
        if col_id.startswith("bs_") and stmt_group != "BS":
            continue
        if col_id.startswith("cf_") and stmt_group != "CF":
            if not (col_id == "cf_dividends_paid" and stmt_group == "SCE"):
                continue
        if col_id.startswith("cis_") and stmt_group != "CIS":
            continue
        if col_id.startswith("is_") and stmt_group not in {"IS", "CIS"}:
            if not (stmt_group == "CF" and col_id in {"is_depreciation", "is_amortization"}):
                continue
        if col_id == "is_cont_op_profit" and "주당" in nm:
            continue
        for pat in patterns:
            if pat.search(nm):
                return col_id, "account_nm_loose"
    return None, None


def map_by_account_name_detect(account_nm: str) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(account_nm, str):
        return None, None
    nm = account_nm.replace(" ", "")
    for col_id, patterns in ACCOUNT_NM_MAP_STRICT_RE.items():
        if col_id == "is_cont_op_profit" and "주당" in nm:
            continue
        for pat in patterns:
            if pat.search(nm):
                return col_id, "detect_strict"
    for col_id, patterns in ACCOUNT_NM_MAP_LOOSE_RE.items():
        if col_id == "is_cont_op_profit" and "주당" in nm:
            continue
        for pat in patterns:
            if pat.search(nm):
                return col_id, "detect_loose"
    return None, None


def collect_detection_hits_from_df(
    df: pd.DataFrame, quarter: str, code_whitelist: Optional[set] = None
) -> List[Dict[str, object]]:
    if df is None or df.empty:
        return []
    if "종목코드" not in df.columns or "항목코드" not in df.columns:
        return []

    df = df[df["종목코드"] != "종목코드"].copy()
    if df.empty:
        return []

    temp_codes = df["종목코드"].astype(str).str.strip()
    if not temp_codes.empty:
        first_val = temp_codes.iloc[0]
        if str(first_val).startswith("[") and str(first_val).endswith("]"):
            df["stock_code"] = temp_codes.str.slice(1, -1)
        else:
            df["stock_code"] = temp_codes.str.replace(r"[^0-9]", "", regex=True)
    else:
        df["stock_code"] = ""

    df["stock_code"] = df["stock_code"].str.zfill(6)
    if code_whitelist is not None:
        df = df[df["stock_code"].isin(code_whitelist)].copy()
        if df.empty:
            return []

    amount_cols = get_amount_columns(list(df.columns))
    if not amount_cols:
        return []

    bs_col = pick_bs_column(amount_cols)
    flow_period_col, flow_cum_col = pick_flow_columns(amount_cols, quarter)
    prev_flow_period_col, prev_flow_cum_col = (None, None)
    if quarter in {"1Q", "2Q"}:
        prev_flow_period_col, prev_flow_cum_col = pick_flow_prev_columns(amount_cols, quarter)

    if "재무제표종류" not in df.columns:
        df["재무제표종류"] = ""

    fs_str = df["재무제표종류"].astype(str)
    conds = [
        fs_str.str.contains("포괄손익"),
        fs_str.str.contains("손익계산서"),
        fs_str.str.contains("재무상태표"),
        fs_str.str.contains("현금흐름표"),
        fs_str.str.contains("자본변동표"),
    ]
    vals = ["CIS", "IS", "BS", "CF", "SCE"]
    df["stmt_group"] = np.select(conds, vals, default=None)
    df = df.dropna(subset=["stmt_group"]).copy()
    if df.empty:
        return []

    df["scope"] = np.where(fs_str.str.contains("연결"), "CONSOLIDATED", "SEPARATE")
    df["format_pri"] = 9
    is_cis = df["stmt_group"].isin(["IS", "CIS"])
    bs = df["stmt_group"] == "BS"
    cf = df["stmt_group"] == "CF"
    mask_is_0 = is_cis & fs_str.str.contains("기능별")
    mask_is_1 = is_cis & fs_str.str.contains("성격별")
    df.loc[mask_is_0, "format_pri"] = 0
    df.loc[mask_is_1, "format_pri"] = 1
    df.loc[is_cis & ~mask_is_0 & ~mask_is_1, "format_pri"] = 2
    mask_bs_0 = bs & fs_str.str.contains("유동/비유동")
    mask_bs_1 = bs & fs_str.str.contains("유동성")
    df.loc[mask_bs_0, "format_pri"] = 0
    df.loc[mask_bs_1, "format_pri"] = 1
    df.loc[bs & ~mask_bs_0 & ~mask_bs_1, "format_pri"] = 2
    mask_cf_0 = cf & fs_str.str.contains("간접법")
    mask_cf_1 = cf & fs_str.str.contains("직접법")
    df.loc[mask_cf_0, "format_pri"] = 0
    df.loc[mask_cf_1, "format_pri"] = 1
    df.loc[cf & ~mask_cf_0 & ~mask_cf_1, "format_pri"] = 2

    df["value_period"] = None
    df["value_cum"] = None
    df["value_period_prev"] = None
    df["value_cum_prev"] = None
    flow_mask = df["stmt_group"].isin(["IS", "CF", "CIS", "SCE"])
    bs_mask = df["stmt_group"] == "BS"

    if flow_period_col and flow_period_col in df.columns:
        df.loc[flow_mask, "value_period"] = df.loc[flow_mask, flow_period_col]
    if flow_cum_col and flow_cum_col in df.columns:
        df.loc[flow_mask, "value_cum"] = df.loc[flow_mask, flow_cum_col]
    if prev_flow_period_col and prev_flow_period_col in df.columns:
        df.loc[flow_mask, "value_period_prev"] = df.loc[flow_mask, prev_flow_period_col]
    if prev_flow_cum_col and prev_flow_cum_col in df.columns:
        df.loc[flow_mask, "value_cum_prev"] = df.loc[flow_mask, prev_flow_cum_col]
    if bs_col and bs_col in df.columns:
        df.loc[bs_mask, "value_cum"] = df.loc[bs_mask, bs_col]

    for col in ["value_period", "value_cum", "value_period_prev", "value_cum_prev"]:
        if df[col].dtype == object:
            df[col] = (
                df[col]
                .astype(str)
                .str.replace(",", "")
                .str.replace(r"\(", "-", regex=True)
                .str.replace(r"\)", "", regex=True)
            )
        df[col] = pd.to_numeric(df[col], errors="coerce")

    if quarter in {"1Q", "2Q"}:
        if flow_period_col and prev_flow_period_col:
            mask_period = flow_mask & df["value_period"].isna() & df["value_period_prev"].notna()
            if mask_period.any():
                df.loc[mask_period, "value_period"] = df.loc[mask_period, "value_period_prev"]
        if flow_cum_col and prev_flow_cum_col:
            mask_cum = flow_mask & df["value_cum"].isna() & df["value_cum_prev"].notna()
            if mask_cum.any():
                df.loc[mask_cum, "value_cum"] = df.loc[mask_cum, "value_cum_prev"]

    base_codes = normalize_code_series(df["항목코드"])
    df["detect_col_id"] = base_codes.map(BASE_TO_COL)
    df["detect_source"] = np.where(df["detect_col_id"].notna(), "tag", None)

    mask = df["detect_col_id"].isna()
    if mask.any():
        df.loc[mask, "detect_col_id"] = df.loc[mask, "항목코드"].map(map_by_code_fuzzy)
        df.loc[mask & df["detect_col_id"].notna(), "detect_source"] = "tag_fuzzy"

    mask = df["detect_col_id"].isna()
    if mask.any() and "항목명" in df.columns:
        mapped = df.loc[mask].apply(lambda r: map_by_account_name_detect(str(r["항목명"])), axis=1)
        df.loc[mask, "detect_col_id"] = mapped.map(lambda x: x[0] if x else None)
        df.loc[mask, "detect_source"] = mapped.map(lambda x: x[1] if x else None)

    df = df[df["detect_col_id"].isin(COL42)].copy()
    if df.empty:
        return []

    df["value"] = np.where(df["stmt_group"] == "BS", df["value_cum"], df["value_period"])
    df["value_type"] = np.where(df["stmt_group"] == "BS", "instant", "period")
    mask_no_period = df["value"].isna()
    if mask_no_period.any():
        df.loc[mask_no_period, "value"] = df.loc[mask_no_period, "value_cum"]
        df.loc[mask_no_period, "value_type"] = np.where(
            df.loc[mask_no_period, "stmt_group"] == "BS", "instant", "cum"
        )

    df = df[df["value"].notna()].copy()
    if df.empty:
        return []

    def _group_ok(row: pd.Series) -> bool:
        col_id = row["detect_col_id"]
        stmt = row["stmt_group"]
        prefs = COL_GROUP_PREF.get(col_id, [])
        return stmt in prefs if prefs else True

    df["group_ok"] = df.apply(_group_ok, axis=1)

    guard_reject = pd.Series(False, index=df.index)
    if "항목명" in df.columns:
        nm = df["항목명"].astype(str)
        mask_div = df["detect_col_id"] == "cf_dividends_paid"
        if mask_div.any():
            guard_reject |= mask_div & nm.str.contains(DIVIDENDS_RECEIVE_PAT, regex=True) & ~nm.str.contains(
                DIVIDENDS_PAY_PAT, regex=True
            )
        mask_capex = df["detect_col_id"] == "cf_capex"
        if mask_capex.any():
            guard_reject |= mask_capex & nm.str.contains(CAPEX_EXCLUDE_PAT, regex=True)
        mask_dep = df["detect_col_id"] == "is_depreciation"
        if mask_dep.any():
            guard_reject |= mask_dep & nm.str.contains(DEPRECIATION_EXCLUDE_PAT, regex=True)
    df["guard_reject"] = guard_reject

    hits = df[
        [
            "stock_code",
            "detect_col_id",
            "detect_source",
            "value",
            "value_type",
            "stmt_group",
            "scope",
            "format_pri",
            "재무제표종류",
            "항목코드",
            "항목명",
            "group_ok",
            "guard_reject",
        ]
    ].rename(
        columns={
            "detect_col_id": "col_id",
            "detect_source": "source",
            "재무제표종류": "fs_type",
            "항목코드": "account_code",
            "항목명": "account_name",
        }
    )

    if len(hits) > DETECT_MAX_HITS:
        hits = hits.sample(n=DETECT_MAX_HITS, random_state=42)

    return hits.to_dict(orient="records")

def filter_required_columns(df: pd.DataFrame) -> pd.DataFrame:
    needed = [c for c in df.columns if c in BASE_META_COLS]
    amount_cols = get_amount_columns(list(df.columns))
    return df[needed + amount_cols].copy()


def extract_rows_from_df(df: pd.DataFrame, quarter: str, code_whitelist: Optional[set] = None) -> List[LongRow]:
    logger = logging.getLogger("dart42final")
    in_rows = len(df) if df is not None else 0

    def _log_extract(out_rows: int) -> None:
        logger.info(f"[CHECK][EXTRACT] quarter={quarter} in_rows={in_rows} out_longrows={out_rows}")

    if df is None or df.empty:
        _log_extract(0)
        return []

    if "종목코드" not in df.columns or "항목코드" not in df.columns:
        _log_extract(0)
        return []

    logger.info(f"[extract_rows_from_df] start quarter={quarter} rows_in={len(df)}")

    # remove header duplicate rows
    df = df[df["종목코드"] != "종목코드"].copy()

    # ==============================================================================
    # [PERFORMANCE FIX 1] Vectorized Filtering (Code Whitelist)
    # ==============================================================================
    # 1. 고속 문자열 처리 (Vectorized Operation)
    temp_codes = df["종목코드"].astype(str).str.strip()
    
    if not temp_codes.empty:
        first_val = temp_codes.iloc[0]
        # DART 데이터 특성상 [123456] 형태가 많음 -> 슬라이싱이 압도적으로 빠름
        if str(first_val).startswith("[") and str(first_val).endswith("]"):
            df["stock_code"] = temp_codes.str.slice(1, -1)
        else:
            # 대괄호가 없는 경우에만 정규식 사용
            df["stock_code"] = temp_codes.str.replace(r"[^0-9]", "", regex=True)
    else:
        df["stock_code"] = ""

    # 2. 6자리 채우기 (zfill)
    df["stock_code"] = df["stock_code"].str.zfill(6)

    # 3. 화이트리스트가 있다면 여기서 필터링
    if code_whitelist is not None:
        df = df[df["stock_code"].isin(code_whitelist)].copy()
        if df.empty:
            _log_extract(0)
            return []

    df = filter_required_columns(df)

    amount_cols = get_amount_columns(list(df.columns))
    bs_col = pick_bs_column(amount_cols)
    flow_period_col, flow_cum_col = pick_flow_columns(amount_cols, quarter)
    prev_flow_period_col, prev_flow_cum_col = (None, None)
    if quarter in {"1Q", "2Q"}:
        prev_flow_period_col, prev_flow_cum_col = pick_flow_prev_columns(amount_cols, quarter)

    if "재무제표종류" not in df.columns:
        df["재무제표종류"] = ""

    # ==============================================================================
    # [PERFORMANCE FIX 2] Vectorized Stmt Group & Scope & Priority
    # apply(axis=1) was the killer bottleneck. Replaced with np.select / vector ops.
    # ==============================================================================
    fs_str = df["재무제표종류"].astype(str)
    
    # 1. Stmt Group
    # Priority: CIS > IS > BS > CF > SCE (implicitly handled by order in select)
    conds = [
        fs_str.str.contains("포괄손익"),
        fs_str.str.contains("손익계산서"),
        fs_str.str.contains("재무상태표"),
        fs_str.str.contains("현금흐름표"),
        fs_str.str.contains("자본변동표")
    ]
    vals = ["CIS", "IS", "BS", "CF", "SCE"]
    df["stmt_group"] = np.select(conds, vals, default=None)
    
    df = df.dropna(subset=["stmt_group"]).copy()
    if df.empty:
        _log_extract(0)
        return []

    # 2. Scope
    df["scope"] = np.where(fs_str.str.contains("연결"), "CONSOLIDATED", "SEPARATE")

    # 3. Format Priority
    # Default 9, Logic:
    # IS/CIS: 기능별(0), 성격별(1), else(2)
    # BS: 유동/비유동(0), 유동성(1), else(2)
    # CF: 간접법(0), 직접법(1), else(2)
    
    df["format_pri"] = 9
    
    # Masks for groups
    is_cis = df["stmt_group"].isin(["IS", "CIS"])
    bs = df["stmt_group"] == "BS"
    cf = df["stmt_group"] == "CF"
    
    # IS/CIS
    mask_is_0 = is_cis & fs_str.str.contains("기능별")
    mask_is_1 = is_cis & fs_str.str.contains("성격별")
    df.loc[mask_is_0, "format_pri"] = 0
    df.loc[mask_is_1, "format_pri"] = 1
    df.loc[is_cis & ~mask_is_0 & ~mask_is_1, "format_pri"] = 2
    
    # BS
    mask_bs_0 = bs & fs_str.str.contains("유동/비유동")
    mask_bs_1 = bs & fs_str.str.contains("유동성")
    df.loc[mask_bs_0, "format_pri"] = 0
    df.loc[mask_bs_1, "format_pri"] = 1
    df.loc[bs & ~mask_bs_0 & ~mask_bs_1, "format_pri"] = 2
    
    # CF
    mask_cf_0 = cf & fs_str.str.contains("간접법")
    mask_cf_1 = cf & fs_str.str.contains("직접법")
    df.loc[mask_cf_0, "format_pri"] = 0
    df.loc[mask_cf_1, "format_pri"] = 1
    df.loc[cf & ~mask_cf_0 & ~mask_cf_1, "format_pri"] = 2
    # ==============================================================================

    # map account id -> target column
    # 항목코드 정규화 속도 개선 (벡터화)
    base_codes = normalize_code_series(df["항목코드"])

    df["col_id"] = base_codes.map(BASE_TO_COL)
    df["col_source"] = np.where(df["col_id"].notna(), "tag", None)
    df["col_source_detail"] = np.where(df["col_id"].notna(), "tag_exact", None)

    # tag match guard (account_nm must match expected patterns)
    if "항목명" in df.columns:
        mask_tag = df["col_source"] == "tag"
        if mask_tag.any():
            def tag_ok(r):
                col = r["col_id"]
                pats = TAG_EXACT_GUARD_RE.get(col)
                if not pats:
                    return True
                nm = str(r["항목명"]).replace(" ", "")
                if col == "is_cost_of_sales" and "영업비용" in nm:
                    industry = str(r.get("업종명", ""))
                    if any(k in industry for k in FIN_KEYWORDS):
                        return False
                    acode = str(r.get("항목코드", "")).lower()
                    if "costofsales" in acode:
                        return True
                    return False
                return any(p.search(nm) for p in pats)
            ok = df.loc[mask_tag].apply(tag_ok, axis=1)
            bad_idx = ok.index[~ok]
            if len(bad_idx) > 0:
                df.loc[bad_idx, "col_id"] = None
                df.loc[bad_idx, "col_source"] = None
                df.loc[bad_idx, "col_source_detail"] = "tag_guard_reject"

    # prefilter rows that can never map
    if "항목명" in df.columns:
        nm = df["항목명"].astype(str).str.replace(" ", "")
        name_hit = nm.str.contains(NAME_PREFILTER_RE, regex=True, na=False)
    else:
        name_hit = pd.Series([False] * len(df), index=df.index)

    fuzzy_hit = base_codes.str.endswith(tuple(BASE_KEYS_SORTED))
    keep_mask = df["col_id"].notna() | fuzzy_hit | name_hit
    df = df[keep_mask].copy()
    if df.empty:
        _log_extract(0)
        return []

    # fallback by account name
    if "항목명" in df.columns:
        mask = df["col_id"].isna()
        if mask.any():
            t_map = time.perf_counter()
            logger.info(f"[extract_rows_from_df] account_name_apply_start rows={int(mask.sum())}")
            mapped = df.loc[mask].apply(
                lambda r: map_by_account_name_detail(r["stmt_group"], r["scope"], str(r["항목명"])), axis=1
            )
            df.loc[mask, "col_id"] = mapped.map(lambda x: x[0] if x else None)
            df.loc[mask, "col_source_detail"] = mapped.map(lambda x: x[1] if x else None)
            df.loc[mask & df["col_id"].notna(), "col_source"] = df.loc[
                mask & df["col_id"].notna(), "col_source_detail"
            ].fillna("account_nm")
            logger.info(f"[extract_rows_from_df] account_name_apply_end rows={int(mask.sum())} elapsed={time.perf_counter()-t_map:.3f}s")

    # fallback by fuzzy account code
    mask_code = df["col_id"].isna()
    if mask_code.any():
        df.loc[mask_code, "col_id"] = df.loc[mask_code, "항목코드"].map(map_by_code_fuzzy)
        df.loc[mask_code & df["col_id"].notna(), "col_source"] = "tag_fuzzy"
        df.loc[mask_code & df["col_id"].notna(), "col_source_detail"] = "tag_fuzzy_suffix"

    # guard tag_fuzzy
    if "항목명" in df.columns:
        mask_fuzzy = df["col_source"] == "tag_fuzzy"
        if mask_fuzzy.any():
            t_fuzzy = time.perf_counter()
            logger.info(f"[extract_rows_from_df] tag_fuzzy_apply_start rows={int(mask_fuzzy.sum())}")
            def fuzzy_ok(r):
                col = r["col_id"]
                pats = TAG_FUZZY_GUARD_RE.get(col)
                if not pats:
                    return True
                nm = str(r["항목명"]).replace(" ", "")
                if col == "is_cost_of_sales" and "영업비용" in nm:
                    industry = str(r.get("업종명", ""))
                    if any(k in industry for k in FIN_KEYWORDS):
                        return False
                    acode = str(r.get("항목코드", "")).lower()
                    if "costofsales" in acode:
                        return True
                    return False
                return any(p.search(nm) for p in pats)
            ok = df.loc[mask_fuzzy].apply(fuzzy_ok, axis=1)
            bad_idx = ok.index[~ok]
            if len(bad_idx) > 0:
                df.loc[bad_idx, "col_id"] = None
                df.loc[bad_idx, "col_source"] = None
                df.loc[bad_idx, "col_source_detail"] = "tag_fuzzy_guard_reject"
            logger.info(f"[extract_rows_from_df] tag_fuzzy_apply_end rows={int(mask_fuzzy.sum())} elapsed={time.perf_counter()-t_fuzzy:.3f}s")

    # dividends guard
    if "항목명" in df.columns:
        mask_div = df["col_id"] == "cf_dividends_paid"
        if mask_div.any():
            nm = df.loc[mask_div, "항목명"].astype(str)
            bad = nm.str.contains(DIVIDENDS_RECEIVE_PAT, regex=True) & ~nm.str.contains(DIVIDENDS_PAY_PAT, regex=True)
            if bad.any():
                df.loc[bad.index[bad], ["col_id", "col_source", "col_source_detail"]] = [None, None, "dividends_receive_reject"]

    # capex guard (exclude non-capex asset classes)
    if "항목명" in df.columns:
        mask_capex = df["col_id"] == "cf_capex"
        if mask_capex.any():
            nm = df.loc[mask_capex, "항목명"].astype(str)
            bad = nm.str.contains(CAPEX_EXCLUDE_PAT, regex=True)
            if bad.any():
                df.loc[bad.index[bad], ["col_id", "col_source", "col_source_detail"]] = [None, None, "capex_exclude_reject"]

    # depreciation guard (exclude reversals/disposals)
    if "항목명" in df.columns:
        mask_dep = df["col_id"] == "is_depreciation"
        if mask_dep.any():
            nm = df.loc[mask_dep, "항목명"].astype(str)
            bad = nm.str.contains(DEPRECIATION_EXCLUDE_PAT, regex=True)
            if bad.any():
                df.loc[bad.index[bad], ["col_id", "col_source", "col_source_detail"]] = [None, None, "depreciation_exclude_reject"]

    # capital guard
    if "항목명" in df.columns:
        mask_cap = df["col_id"] == "bs_issued_capital"
        if mask_cap.any():
            nm = df.loc[mask_cap, "항목명"].astype(str)
            bad = ~nm.str.contains(ISSUED_CAPITAL_GUARD, regex=True)
            if bad.any():
                df.loc[bad.index[bad], ["col_id", "col_source", "col_source_detail"]] = [None, None, "issued_capital_guard_reject"]

    # retained earnings guard
    if "항목명" in df.columns:
        mask_re = df["col_id"] == "bs_retained_earnings"
        if mask_re.any():
            nm = df.loc[mask_re, "항목명"].astype(str)
            bad = ~nm.str.contains(RETAINED_EARNINGS_GUARD, regex=True)
            if bad.any():
                df.loc[bad.index[bad], ["col_id", "col_source", "col_source_detail"]] = [None, None, "retained_earnings_guard_reject"]

    # Gross profit label fix
    extra_rows = []
    if "항목명" in df.columns:
        mask_gp = (df["col_id"] == "is_gross_profit")
        if mask_gp.any():
            # iterrows is slow but restricted to small subset here
            rev_label_pat = re.compile(r"영업수익")
            for _, r in df[mask_gp].iterrows():
                nm = str(r.get("항목명", ""))
                if rev_label_pat.search(nm):
                    new_r = r.copy()
                    new_r["col_id"] = "is_revenue"
                    new_r["col_source"] = "account_nm_strict"
                    new_r["col_source_detail"] = "dup_from_gross_profit_label"
                    extra_rows.append(new_r)

    if extra_rows:
        df = pd.concat([df, pd.DataFrame(extra_rows)], ignore_index=True)

    df = df.dropna(subset=["col_id", "stock_code"])
    if df.empty:
        _log_extract(0)
        return []

    # stmt_group filter
    # apply with lambda is slow, use map lookup if possible or vectorized
    t_stmt = time.perf_counter()
    logger.info(f"[extract_rows_from_df] stmt_group_filter_start rows={len(df)}")
    valid_groups = df.apply(lambda r: r["stmt_group"] in COL_GROUP_PREF.get(r["col_id"], []), axis=1)
    df = df[valid_groups].copy()
    logger.info(f"[extract_rows_from_df] stmt_group_filter_end rows={len(df)} elapsed={time.perf_counter()-t_stmt:.3f}s")

    if df.empty:
        _log_extract(0)
        return []

    df["value_period"] = None
    df["value_cum"] = None
    df["value_period_prev"] = None
    df["value_cum_prev"] = None
    df["amount_col_period"] = None
    df["amount_col_cum"] = None

    flow_mask = df["stmt_group"].isin(["IS", "CF", "CIS", "SCE"])
    bs_mask = df["stmt_group"] == "BS"

    if flow_period_col and flow_period_col in df.columns:
        df.loc[flow_mask, "value_period"] = df.loc[flow_mask, flow_period_col]
        df.loc[flow_mask, "amount_col_period"] = flow_period_col
    if flow_cum_col and flow_cum_col in df.columns:
        df.loc[flow_mask, "value_cum"] = df.loc[flow_mask, flow_cum_col]
        df.loc[flow_mask, "amount_col_cum"] = flow_cum_col
    if prev_flow_period_col and prev_flow_period_col in df.columns:
        df.loc[flow_mask, "value_period_prev"] = df.loc[flow_mask, prev_flow_period_col]
    if prev_flow_cum_col and prev_flow_cum_col in df.columns:
        df.loc[flow_mask, "value_cum_prev"] = df.loc[flow_mask, prev_flow_cum_col]
    if bs_col and bs_col in df.columns:
        df.loc[bs_mask, "value_cum"] = df.loc[bs_mask, bs_col]
        df.loc[bs_mask, "amount_col_cum"] = bs_col

    # to_number Vectorized
    for col in ["value_period", "value_cum", "value_period_prev", "value_cum_prev"]:
        if df[col].dtype == object:
            df[col] = df[col].astype(str).str.replace(",", "").str.replace(r"\(", "-", regex=True).str.replace(r"\)", "", regex=True)
        df[col] = pd.to_numeric(df[col], errors='coerce')

    if quarter in {"1Q", "2Q"}:
        if flow_period_col and prev_flow_period_col:
            mask_period = flow_mask & df["value_period"].isna() & df["value_period_prev"].notna()
            if mask_period.any():
                df.loc[mask_period, "value_period"] = df.loc[mask_period, "value_period_prev"]
                df.loc[mask_period, "amount_col_period"] = prev_flow_period_col
        if flow_cum_col and prev_flow_cum_col:
            mask_cum = flow_mask & df["value_cum"].isna() & df["value_cum_prev"].notna()
            if mask_cum.any():
                df.loc[mask_cum, "value_cum"] = df.loc[mask_cum, "value_cum_prev"]
                df.loc[mask_cum, "amount_col_cum"] = prev_flow_cum_col

    rows: List[LongRow] = []
    dict_records = df.to_dict(orient="records")
    for r in dict_records:
        rows.append(
            LongRow(
                stock_code=str(r["stock_code"]),
                industry_name=str(r.get("업종명", "")),
                col_id=str(r["col_id"]),
                stmt_group=str(r["stmt_group"]),
                scope=str(r["scope"]),
                format_pri=int(r["format_pri"]) if pd.notna(r["format_pri"]) else 9,
                fs_type=str(r.get("재무제표종류", "")),
                account_code=str(r.get("항목코드", "")),
                account_name=str(r.get("항목명", "")),
                col_source=str(r.get("col_source", "tag")),
                col_source_detail=str(r.get("col_source_detail", "tag_exact")),
                value_period=r["value_period"],
                value_cum=r["value_cum"],
                amount_col_period=str(r["amount_col_period"]) if pd.notna(r["amount_col_period"]) else None,
                amount_col_cum=str(r["amount_col_cum"]) if pd.notna(r["amount_col_cum"]) else None,
            )
        )
    _log_extract(len(rows))
    return rows


def pick_latest_zips(in_dir: Path, years: List[int]) -> Dict[str, List[Path]]:
    all_zips = sorted(in_dir.glob("*.zip"))
    all_dirs = [p for p in sorted(in_dir.iterdir()) if p.is_dir()]
    best: Dict[Tuple[int, str, str], Tuple[str, Path]] = {}

    def register(path: Path):
        m = re.match(r"(\d{4})_(\dQ)_([A-Z]{2,3})_(\d{14})\.zip$", path.name)
        if not m:
            m = re.match(r"(\d{4})_(\dQ)_([A-Z]{2,3})_(\d{14})$", path.name)
            if not m:
                return
        y = int(m.group(1))
        q = m.group(2)
        ftype = m.group(3)
        ts = m.group(4)
        if y not in years:
            return
        k = (y, q, ftype)
        if k not in best or ts > best[k][0]:
            best[k] = (ts, path)

    for p in all_zips:
        register(p)
    for d in all_dirs:
        register(d)

    by_q: Dict[str, List[Path]] = {}
    for (y, q, _ftype), (_ts, p) in best.items():
        by_q.setdefault(f"{y}_{q}", []).append(p)

    for qk in by_q:
        by_q[qk] = sorted(by_q[qk], key=lambda x: x.name)
    return by_q


def build_candidates(
    rows: List[LongRow],
    quarter: str,
    year: int,
    prev_cum: Dict[Tuple[str, str, str, str, int], float],
) -> Tuple[List[Dict[str, object]], Dict[Tuple[str, str, str, str, int], float]]:
    logger = logging.getLogger("dart42final")
    logger.info(f"[build_candidates] start rows={len(rows)}")
    if not rows:
        logger.info("[build_candidates] end candidates=0")
        return [], prev_cum

    df = pd.DataFrame([r.__dict__ for r in rows])

    keep_cols = [
        "stock_code",
        "industry_name",
        "col_id",
        "stmt_group",
        "scope",
        "format_pri",
        "fs_type",
        "account_code",
        "account_name",
        "col_source",
        "value",
        "value_type",
        "amount_col",
        "source",
        "source_detail",
    ]

    flow_mask = df["stmt_group"].isin(["IS", "CF", "CIS", "SCE"])
    candidate_frames: List[pd.DataFrame] = []

    # period candidates
    per = df.loc[flow_mask & df["value_period"].notna()].copy()
    if not per.empty:
        per["value"] = pd.to_numeric(per["value_period"], errors="coerce")
        per = per[per["value"].notna()]
        if not per.empty:
            per["value_type"] = "period"
            per["amount_col"] = per["amount_col_period"]
            per["source"] = per["col_source"]
            per["source_detail"] = per["col_source_detail"].astype(str) + "|from_period"
            per = _normalize_candidate_df(per, year)
            if not per.empty:
                candidate_frames.append(per[keep_cols])

    # cumulative candidates
    cum = df.loc[df["value_cum"].notna()].copy()
    if not cum.empty:
        cum["value"] = pd.to_numeric(cum["value_cum"], errors="coerce")
        cum = cum[cum["value"].notna()]
        if not cum.empty:
            cum["value_type"] = np.where(cum["stmt_group"] == "BS", "instant", "cum")
            cum["amount_col"] = cum["amount_col_cum"]
            cum["source"] = cum["col_source"]
            cum["source_detail"] = cum["col_source_detail"].astype(str) + "|from_cum"
            cum = _normalize_candidate_df(cum, year)
            if not cum.empty:
                candidate_frames.append(cum[keep_cols])

    cand_df = pd.concat(candidate_frames, ignore_index=True) if candidate_frames else pd.DataFrame(columns=keep_cols)

    # diff candidates (2Q/3Q/4Q)
    if quarter in {"2Q", "3Q", "4Q"}:
        cum_flow = df.loc[flow_mask & df["value_cum"].notna()].copy()
        if not cum_flow.empty:
            keys = list(
                zip(
                    cum_flow["stock_code"].astype(str),
                    cum_flow["stmt_group"].astype(str),
                    cum_flow["col_id"].astype(str),
                    cum_flow["scope"].astype(str),
                    cum_flow["format_pri"].fillna(9).astype(int),
                )
            )
            prev_vals = [prev_cum.get(k) for k in keys]
            prev_arr = np.array([pv if pv is not None else np.nan for pv in prev_vals], dtype=float)
            mask = ~np.isnan(prev_arr)
            if mask.any():
                diff = cum_flow.loc[mask].copy()
                diff_vals = pd.to_numeric(diff["value_cum"], errors="coerce").to_numpy(dtype=float)
                diff["value"] = diff_vals - prev_arr[mask]
                diff["value_type"] = "diff"
                diff["amount_col"] = diff["amount_col_cum"]
                diff["source"] = diff["col_source"]
                diff["source_detail"] = diff["col_source_detail"].astype(str) + "|diff_from_prev_cum"
                diff = _normalize_candidate_df(diff, year)
                if not diff.empty:
                    cand_df = pd.concat([cand_df, diff[keep_cols]], ignore_index=True)

    # update prev_cum
    flow_cum = df.loc[flow_mask & df["value_cum"].notna()].copy()
    if not flow_cum.empty:
        keys = list(
            zip(
                flow_cum["stock_code"].astype(str),
                flow_cum["stmt_group"].astype(str),
                flow_cum["col_id"].astype(str),
                flow_cum["scope"].astype(str),
                flow_cum["format_pri"].fillna(9).astype(int),
            )
        )
        vals = pd.to_numeric(flow_cum["value_cum"], errors="coerce").tolist()
        prev_cum.update(
            {k: float(v) for k, v in zip(keys, vals) if v is not None and not pd.isna(v)}
        )

    if cand_df.empty:
        logger.info("[build_candidates] end candidates=0")
        return [], prev_cum

    # C' exact duplicates (safe)
    cand_df = cand_df.drop_duplicates()

    total_rows = len(cand_df)
    logger.info(f"[CHECK][CAND] total_rows={total_rows}")
    if total_rows:
        by_col = cand_df["col_id"].value_counts().head(10)
        top10 = " ".join(f"{k}={v}" for k, v in by_col.items())
        logger.info(f"[CHECK][CAND][BY_COL_ID] TOP10 {top10}")
        by_stmt = cand_df["stmt_group"].value_counts()
        stmt_str = " ".join(f"{k}={v}" for k, v in by_stmt.items())
        logger.info(f"[CHECK][CAND][BY_STMT_GROUP] {stmt_str}")
        if "source" in cand_df.columns:
            def _src_bucket(val: object) -> str:
                s = "" if val is None else str(val)
                if s == "account_nm_strict":
                    return "account_nm_strict"
                if s == "account_nm_loose":
                    return "account_nm_loose"
                if s in {"account_nm_fallback", "account_nm_parent", "account_nm"}:
                    return "account_nm_fallback"
                if s == "tag":
                    return "code"
                if s == "tag_fuzzy":
                    return "fuzzy"
                return "other"
            src_counts = cand_df["source"].map(_src_bucket).value_counts()
            src_str = " ".join(f"{k}={v}" for k, v in src_counts.items())
            logger.info(f"[CHECK][CAND][BY_SOURCE] {src_str}")

    logger.info(f"[build_candidates] end candidates={len(cand_df)}")
    return cand_df.to_dict("records"), prev_cum


def add_scope_format_flags(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    pref_scope = df.groupby(["stock_code", "stmt_group"])["scope"].transform(
        lambda s: "CONSOLIDATED" if (s == "CONSOLIDATED").any() else "SEPARATE"
    )
    df["preferred_scope"] = pref_scope
    df["eligible_scope"] = df["scope"] == df["preferred_scope"]
    cf_core = df["col_id"].isin(["cf_cash_start", "cf_cash_end", "cf_net_increase", "cf_fx_effect"])
    if cf_core.any():
        pref_map = (
            df[df["stmt_group"] == "CF"]
            .groupby("stock_code")["scope"]
            .apply(lambda s: "CONSOLIDATED" if (s == "CONSOLIDATED").any() else "SEPARATE")
        )
        df.loc[cf_core, "eligible_scope"] = (
            df.loc[cf_core, "scope"] == df.loc[cf_core, "stock_code"].map(pref_map)
        )
    min_fmt = df.groupby(["stock_code", "stmt_group", "scope"])["format_pri"].transform("min")
    df["preferred_format_pri"] = min_fmt
    df["eligible_format"] = df["format_pri"] == df["preferred_format_pri"]
    df["eligible"] = df["eligible_scope"] & df["eligible_format"]
    return df


def add_scores(df: pd.DataFrame, quarter: str, year: Optional[int] = None) -> pd.DataFrame:
    if df.empty:
        return df
    if "industry_name" in df.columns:
        fin_re = re.compile("|".join(re.escape(x) for x in FIN_KEYWORDS))
        df["is_financial"] = df["industry_name"].fillna("").astype(str).str.contains(fin_re)
    else:
        df["is_financial"] = False

    # financial revenue guard: drop component tags when total line is required
    if "account_code" in df.columns:
        acc = df["account_code"].fillna("").astype(str)
        comp_mask = (
            df["is_financial"]
            & (df["col_id"] == "is_revenue")
            & acc.str.contains(FIN_REVENUE_COMPONENT_RE, regex=True)
        )
        if comp_mask.any():
            df = df.loc[~comp_mask].copy()
    source_score_map = {
        "tag": 5,
        "tag_fuzzy": 3,
        "account_nm_parent": 3,
        "account_nm_fallback": 3,
        "account_nm_strict": 2,
        "account_nm_loose": 1,
        "account_nm": 1,
        "sum_components": 4,
        "derived_fx_adjusted": 4,
        "derived": 1,
        "structural": 1,
    }
    value_score_map = {
        "1Q": {"period": 3, "cum": 2, "diff": 1, "instant": 2},
        "2Q": {"period": 3, "diff": 2, "cum": 1, "instant": 2},
        "3Q": {"period": 3, "diff": 2, "cum": 1, "instant": 2},
        "4Q": {"period": 3, "diff": 2, "cum": 1, "instant": 2},
    }
    fmt_score_map = {0: 2, 1: 1}
    df["source_score"] = df["source"].map(source_score_map).fillna(0)
    df["value_type_score"] = df["value_type"].map(value_score_map.get(quarter, {})).fillna(0)
    df["format_score"] = df["format_pri"].map(fmt_score_map).fillna(0)
    df["scope_score"] = np.where(df["scope"] == "CONSOLIDATED", 2, 0)
    df["taxonomy_score"] = 0
    if year is not None and "account_code" in df.columns:
        acc = df["account_code"].fillna("").astype(str)
        if year <= 2016:
            df["taxonomy_score"] = np.where(acc.str.startswith("ifrs_"), 1, 0)
            df.loc[acc.str.startswith("ifrs-full_"), "taxonomy_score"] = -1
        elif year <= 2018:
            df["taxonomy_score"] = np.where(acc.str.startswith("ifrs_"), 1, 0)
        else:
            df["taxonomy_score"] = np.where(acc.str.startswith("ifrs-full_"), 1, 0)
    df["score"] = (
        df["source_score"]
        + df["value_type_score"]
        + df["format_score"]
        + df["scope_score"]
        + df["taxonomy_score"]
    )
    return df


def reduce_candidates_safe(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df

    dedupe_cols = [c for c in df.columns if c != "candidate_id"]
    df = df.drop_duplicates(subset=dedupe_cols)

    # A' CIS duplicates (identical except stmt_group) -> drop CIS
    mask_a = df["stmt_group"].isin(["IS", "CIS"]) & df["col_id"].astype(str).str.startswith("is_")
    if mask_a.any():
        key_cols_a = [
            "stock_code",
            "col_id",
            "scope",
            "format_pri",
            "value",
            "value_type",
            "amount_col",
            "source",
            "source_detail",
            "account_code",
            "account_name",
            "eligible",
            "score",
            "source_score",
            "value_type_score",
            "fs_type",
        ]
        if "col_source" in df.columns:
            key_cols_a.append("col_source")
        tmp = df.loc[mask_a, key_cols_a + ["stmt_group"]].copy()
        tmp["is_is"] = (tmp["stmt_group"] == "IS").astype(int)
        tmp["is_cis"] = (tmp["stmt_group"] == "CIS").astype(int)
        has_is = tmp.groupby(key_cols_a)["is_is"].transform("max")
        has_cis = tmp.groupby(key_cols_a)["is_cis"].transform("max")
        drop_idx = tmp.index[(has_is == 1) & (has_cis == 1) & (tmp["stmt_group"] == "CIS")]
        if len(drop_idx) > 0:
            df = df.drop(index=drop_idx)

    # B' account_nm_loose/tag_fuzzy duplicates when identical code candidate exists
    key_cols_b = [
        "stock_code",
        "col_id",
        "stmt_group",
        "scope",
        "format_pri",
        "value",
        "value_type",
        "amount_col",
        "account_code",
        "account_name",
        "eligible",
        "value_type_score",
        "fs_type",
    ]
    tmp_b = df[key_cols_b + ["source"]].copy()
    tmp_b["is_code"] = (tmp_b["source"] == "tag").astype(int)
    has_code = tmp_b.groupby(key_cols_b)["is_code"].transform("max")
    drop_mask = (has_code == 1) & tmp_b["source"].isin(["account_nm_loose", "tag_fuzzy"])
    if drop_mask.any():
        df = df.loc[~drop_mask].copy()

    # C' exact duplicates again (safe)
    df = df.drop_duplicates(subset=dedupe_cols)
    return df


def select_best(df: pd.DataFrame, year: Optional[int] = None) -> Tuple[pd.DataFrame, List[int]]:
    if df.empty:
        return pd.DataFrame(columns=["stock_code", "data_source"] + COL42), []
    work = df.copy()
    work["group_has_eligible"] = work.groupby(["stock_code", "col_id"])["eligible"].transform("any")
    pool = work[(work["eligible"]) | (~work["group_has_eligible"])].copy()
    pool["net_increase_priority"] = (
        (pool["col_id"] == "cf_net_increase") & (pool["source"] == "derived_fx_adjusted")
    ).astype(int)

    def _apply_big_brother(pool_df: pd.DataFrame, col_id: str, exclude_pat: Optional[str] = None) -> pd.DataFrame:
        sub = pool_df[pool_df["col_id"] == col_id].copy()
        if sub.empty:
            return pool_df
        if exclude_pat:
            nm = sub["account_name"].fillna("").astype(str)
            sub_ex = sub[~nm.str.contains(exclude_pat, regex=True, na=False)]
            if sub_ex.empty:
                return pool_df[pool_df["col_id"] != col_id]
            sub = sub_ex
        vals = pd.to_numeric(sub["value"], errors="coerce").abs()
        sub = sub[vals.notna()]
        if sub.empty:
            return pool_df[pool_df["col_id"] != col_id]
        max_abs = vals.groupby(sub["stock_code"]).transform("max")
        sub = sub[vals == max_abs]
        pool_df = pool_df[pool_df["col_id"] != col_id]
        pool_df = pd.concat([pool_df, sub], ignore_index=True)
        return pool_df

    # Big Brother Rule: CAPEX/Depreciation take absolute max per stock
    pool = _apply_big_brother(pool, "cf_capex", exclude_pat=CAPEX_BIG_BROTHER_EXCLUDE_PAT)
    pool = _apply_big_brother(pool, "is_depreciation")

    pool = pool.sort_values(
        ["stock_code", "col_id", "net_increase_priority", "score", "source_score", "value_type_score"],
        ascending=[True, True, False, False, False, False],
    )
    selected = pool.drop_duplicates(subset=["stock_code", "col_id"], keep="first")

    scope_map = (
        df[df["stmt_group"] == "BS"]
        .groupby("stock_code")["preferred_scope"]
        .first()
        .map({"CONSOLIDATED": "consolidated", "SEPARATE": "separate"})
    )
    if scope_map.isna().any():
        fallback = df.groupby("stock_code")["preferred_scope"].first().map(
            {"CONSOLIDATED": "consolidated", "SEPARATE": "separate"}
        )
        scope_map = scope_map.fillna(fallback)
    wide = selected.pivot(index="stock_code", columns="col_id", values="value")
    wide = wide.reindex(columns=COL42)
    wide = wide.reset_index()
    wide["stock_code"] = wide["stock_code"].astype(str).str.zfill(6)
    wide["data_source"] = wide["stock_code"].map(scope_map)

    # A=L+E check
    if {"bs_assets", "bs_liabilities", "bs_equity"}.issubset(wide.columns):
        a = wide["bs_assets"]
        l = wide["bs_liabilities"]
        e = wide["bs_equity"]
        resid = a - (l + e)
        tol = (a.abs().combine(l.abs(), max)).combine(e.abs(), max) * 0.01
        tol = tol.fillna(0) + 1_000_000
        bad = resid.abs() > tol
        if bad.any():
            wide.loc[bad, "bs_equity"] = (a - l)[bad]

    # Current liabilities / total liabilities check
    if {"bs_current_liabilities", "bs_liabilities"}.issubset(wide.columns):
        cur = wide["bs_current_liabilities"]
        liab = wide["bs_liabilities"]
        mask = cur.notna() & liab.notna() & (cur > liab)
        if mask.any():
            wide.loc[mask, "bs_current_liabilities"] = np.nan

    # Debt check (drop if violates total liabilities)
    if {"bs_total_debt", "bs_liabilities"}.issubset(wide.columns):
        td = wide["bs_total_debt"]
        liab = wide["bs_liabilities"]
        mask = td.notna() & liab.notna() & (td > liab)
        if mask.any():
            wide.loc[mask, "bs_total_debt"] = np.nan

    # Dividends normalization (V5: keep positive)
    if "cf_dividends_paid" in wide.columns:
        div = pd.to_numeric(wide["cf_dividends_paid"], errors="coerce")
        mask = div.notna() & (div < 0)
        if mask.any():
            wide.loc[mask, "cf_dividends_paid"] = div[mask].abs()
            if year is not None:
                flip_df = pd.DataFrame(
                    {
                        "stock_code": wide.loc[mask, "stock_code"].astype(str),
                        "col_id": "cf_dividends_paid",
                        "original_value": div[mask],
                        "normalized_value": div[mask].abs(),
                    }
                )
                log_sign_flip_rows(flip_df, year)

    # 비용 항목 음수 제거
    for col in ("is_cost_of_sales", "is_sga"):
        if col in wide.columns:
            vals = pd.to_numeric(wide[col], errors="coerce")
            neg_mask = vals.notna() & (vals < 0)
            if neg_mask.any():
                wide.loc[neg_mask, col] = np.nan

    # EPS sanity filter
    if "is_eps" in wide.columns:
        eps = pd.to_numeric(wide["is_eps"], errors="coerce")
        bad = eps.notna() & (eps.abs() > EPS_ABS_LIMIT)
        if bad.any():
            wide.loc[bad, "is_eps"] = np.nan

    # Depreciation sanity filter (extreme values vs revenue)
    if {"is_depreciation", "is_revenue"}.issubset(wide.columns):
        dep = pd.to_numeric(wide["is_depreciation"], errors="coerce")
        rev = pd.to_numeric(wide["is_revenue"], errors="coerce")
        rev_abs = rev.abs()
        dep_abs = dep.abs()
        # keep rows where revenue is zero/missing; only drop extreme outliers
        bad = dep.notna() & rev.notna() & (rev_abs > 0) & (dep_abs > (rev_abs * 200))
        if bad.any():
            wide.loc[bad, "is_depreciation"] = np.nan

    wide = wide[["stock_code", "data_source"] + COL42]
    return wide, selected["candidate_id"].tolist()


def build_sum_candidates(df: pd.DataFrame, quarter: str, year: int) -> List[Dict[str, object]]:
    if df.empty:
        return []
    pool = df[df["col_id"].isin(SUM_COLS)].copy()
    pool = pool[~pool["source"].isin(["derived", "structural"])]
    if pool.empty:
        return []

    has_eligible = pool.groupby(["stock_code", "col_id"])["eligible"].transform("any")
    pool = pool[pool["eligible"] | ~has_eligible].copy()
    if pool.empty:
        return []

    max_vt = pool.groupby(["stock_code", "col_id"])["value_type_score"].transform("max")
    pool = pool[pool["value_type_score"] == max_vt].copy()
    if pool.empty:
        return []

    pool["_orig_idx"] = pool.index
    stmt_order = {"CF": 0, "IS": 1, "CIS": 2}

    # Total line priority for bs_total_debt
    totals_out: List[Dict[str, object]] = []
    solved_stocks: set = set()
    debt_pool = pool[pool["col_id"] == "bs_total_debt"].copy()
    if not debt_pool.empty:
        nm = debt_pool["account_name"].fillna("").astype(str)
        total_mask = nm.str.contains(r"총차입|차입금총계|금융부채총계|사채총계", regex=True)
        if total_mask.any():
            totals = debt_pool[total_mask].copy()
            totals = totals.sort_values(
                ["stock_code", "score", "source_score", "value_type_score", "_orig_idx"],
                ascending=[True, False, False, False, True],
            )
            best_totals = totals.drop_duplicates(subset=["stock_code"])
            solved_stocks = set(best_totals["stock_code"])
            best_totals = best_totals.assign(
                fs_type="SUM",
                account_code="",
                account_name="",
                col_source="sum_components",
                amount_col="SUM",
                source="sum_components",
                source_detail="sum_components:total_line",
            )
            totals_out = best_totals[
                [
                    "stock_code",
                    "col_id",
                    "stmt_group",
                    "scope",
                    "format_pri",
                    "fs_type",
                    "account_code",
                    "account_name",
                    "col_source",
                    "value",
                    "value_type",
                    "amount_col",
                    "source",
                    "source_detail",
                ]
            ].to_dict("records")

    if solved_stocks:
        pool = pool[
            ~((pool["col_id"] == "bs_total_debt") & (pool["stock_code"].isin(solved_stocks)))
        ].copy()

    # Component filtering for remaining bs_total_debt
    debt_pool = pool[pool["col_id"] == "bs_total_debt"].copy()
    if not debt_pool.empty:
        nm = debt_pool["account_name"].fillna("").astype(str)
        comp_mask = nm.str.contains(
            r"차입|borrowings|사채|회사채|전환사채|신주인수권부사채|유동성장기부채|리스부채|금융부채",
            case=False,
            regex=True,
        )
        debt_pool = debt_pool[comp_mask].copy()
    other_pool = pool[pool["col_id"] != "bs_total_debt"].copy()
    pool = pd.concat([other_pool, debt_pool], ignore_index=False)
    if pool.empty:
        return totals_out

    stmt_scores = (
        pool.groupby(["stock_code", "col_id", "stmt_group"])["score"]
        .mean()
        .reset_index()
    )
    stmt_scores["stmt_rank"] = stmt_scores["stmt_group"].map(stmt_order).fillna(9)
    stmt_scores = stmt_scores.sort_values(
        ["stock_code", "col_id", "score", "stmt_rank"], ascending=[True, True, False, True]
    )
    best_stmt = stmt_scores.drop_duplicates(subset=["stock_code", "col_id"])[
        ["stock_code", "col_id", "stmt_group"]
    ]
    pool = pool.merge(best_stmt, on=["stock_code", "col_id", "stmt_group"], how="inner")
    if pool.empty:
        return totals_out

    pool = pool.copy()
    pool["dedupe_key"] = (
        pool["account_code"].fillna("")
        + "|"
        + pool["account_name"].fillna("")
        + "|"
        + pool["amount_col"].fillna("")
        + "|"
        + pool["value"].astype(str)
    )
    pool = pool.drop_duplicates(subset=["stock_code", "col_id", "dedupe_key"])
    if pool.empty:
        return totals_out

    sums = pool.groupby(["stock_code", "col_id"])["value"].sum().reset_index()
    counts = pool.groupby(["stock_code", "col_id"]).size().reset_index(name="count")
    base_idx = pool.groupby(["stock_code", "col_id"])["_orig_idx"].idxmin()
    base = pool.loc[base_idx, ["stock_code", "col_id", "stmt_group", "scope", "format_pri", "value_type"]].copy()

    out_df = base.merge(sums, on=["stock_code", "col_id"]).merge(counts, on=["stock_code", "col_id"])
    out_df["fs_type"] = "SUM"
    out_df["account_code"] = ""
    out_df["account_name"] = ""
    out_df["col_source"] = "sum_components"
    out_df["amount_col"] = "SUM"
    out_df["source"] = "sum_components"
    out_df["source_detail"] = "sum_components:" + out_df["count"].astype(str)
    out_df = out_df.drop(columns=["count"])

    out = totals_out + out_df.to_dict("records")
    if not out:
        return []
    out_df2 = pd.DataFrame(out)
    out_df2 = _normalize_candidate_df(out_df2, year)
    if out_df2 is None or out_df2.empty:
        return []
    return out_df2.to_dict("records")


def build_derived_candidates(
    wide: pd.DataFrame,
    candidate_df: pd.DataFrame,
    year: int,
) -> List[Dict[str, object]]:
    logger = logging.getLogger("dart42final")
    t_func = time.perf_counter()
    logger.info(f"[build_derived_candidates] start wide_rows={len(wide)} cand_rows={len(candidate_df)}")
    if wide.empty:
        logger.info("[build_derived_candidates] count=0")
        return []
    derived: List[Dict[str, object]] = []
    sign_flips: List[Tuple[str, str, float, float]] = []

    t_scope = time.perf_counter()
    pref_scope_map = candidate_df.groupby("stock_code")["preferred_scope"].first().to_dict()
    logger.info(f"[build_derived_candidates] scope_map elapsed={time.perf_counter()-t_scope:.3f}s")
    t_fmt = time.perf_counter()
    pref_fmt_map = (
        candidate_df.groupby(["stock_code", "stmt_group", "scope"])["preferred_format_pri"].first().to_dict()
    )
    logger.info(f"[build_derived_candidates] fmt_map elapsed={time.perf_counter()-t_fmt:.3f}s")

    t_lookup = time.perf_counter()
    capex_map: Dict[str, float] = {}
    capex_cnt: Dict[str, int] = {}
    dividends_map: Dict[str, float] = {}
    dividends_cnt: Dict[str, int] = {}
    debt_map: Dict[str, float] = {}
    debt_cnt: Dict[str, int] = {}

    cand_cf = candidate_df[candidate_df["stmt_group"] == "CF"]
    if not cand_cf.empty:
        nm_cf = cand_cf["account_name"].astype(str).str.replace(" ", "")

        capex_hit = nm_cf.str.contains(CAPEX_FALLBACK_RE, regex=True, na=False)
        if capex_hit.any():
            capex_df = cand_cf.loc[capex_hit, ["stock_code", "value"]].copy()
            capex_vals = pd.to_numeric(capex_df["value"], errors="coerce")
            capex_df = capex_df[capex_vals.notna()]
            capex_vals = capex_vals[capex_vals.notna()]
            if not capex_df.empty:
                capex_cnt = capex_df["stock_code"].value_counts().to_dict()
                capex_sum = capex_vals.groupby(capex_df["stock_code"]).sum()
                capex_map = {k: abs(v) for k, v in capex_sum.items()}

        div_hit = nm_cf.str.contains(DIVIDENDS_FALLBACK_RE, regex=True, na=False)
        if div_hit.any():
            div_df = cand_cf.loc[div_hit, ["stock_code", "value", "account_name"]].copy()
            nm_div = div_df["account_name"].astype(str).str.replace(" ", "")
            div_df = div_df[~nm_div.str.contains(DIVIDENDS_RECEIVE_PAT, regex=True, na=False)]
            if not div_df.empty:
                div_vals = pd.to_numeric(div_df["value"], errors="coerce")
                div_df = div_df[div_vals.notna()]
                div_vals = div_vals[div_vals.notna()]
                if not div_df.empty:
                    dividends_cnt = div_df["stock_code"].value_counts().to_dict()
                    div_sum = div_vals.groupby(div_df["stock_code"]).sum()
                    dividends_map = {k: abs(v) for k, v in div_sum.items()}

    cand_bs = candidate_df[candidate_df["stmt_group"] == "BS"]
    if not cand_bs.empty:
        nm_bs = cand_bs["account_name"].astype(str).str.replace(" ", "")
        debt_hit = nm_bs.str.contains(DEBT_FALLBACK_RE, regex=True, na=False)
        if debt_hit.any():
            debt_df = cand_bs.loc[debt_hit, ["stock_code", "value"]].copy()
            debt_vals = pd.to_numeric(debt_df["value"], errors="coerce")
            debt_df = debt_df[debt_vals.notna()]
            debt_vals = debt_vals[debt_vals.notna()]
            if not debt_df.empty:
                debt_cnt = debt_df["stock_code"].value_counts().to_dict()
                debt_sum = debt_vals.groupby(debt_df["stock_code"]).sum()
                debt_map = {k: (abs(v) if v < 0 else v) for k, v in debt_sum.items()}

    logger.info(f"[build_derived_candidates] lookup_maps elapsed={time.perf_counter()-t_lookup:.3f}s")

    def fmt_for(stock: str, stmt_group: str, scope: str) -> int:
        return int(pref_fmt_map.get((stock, stmt_group, scope), 9))

    t_blocks = {
        "bs_totals": 0.0,
        "bs_current": 0.0,
        "equity_components": 0.0,
        "scope_structural": 0.0,
        "capex_fallback": 0.0,
        "dividends_fallback": 0.0,
        "debt_fallback": 0.0,
        "cf_net": 0.0,
        "cf_cash": 0.0,
        "cf_components": 0.0,
        "tax_net": 0.0,
        "pretax": 0.0,
        "gross_profit": 0.0,
        "revenue": 0.0,
        "op_income_sga": 0.0,
        "cont_disc": 0.0,
        "oci_ci": 0.0,
    }

    t_loop = time.perf_counter()
    for _, r in wide.iterrows():
        stock = str(r["stock_code"])
        scope = pref_scope_map.get(stock, "SEPARATE")

        def add_candidate(col_id: str, value: float, detail: str, source: str = "derived") -> None:
            stmt_group = ""
            if col_id.startswith("bs_"): stmt_group = "BS"
            elif col_id.startswith("cf_"): stmt_group = "CF"
            elif col_id.startswith("cis_"): stmt_group = "CIS"
            else: stmt_group = "IS"

            if value is None or pd.isna(value):
                return
            if col_id in DROP_NEGATIVE_COLS and value < 0:
                return
            if col_id in SIGN_FLIP_COLS and value < 0:
                sign_flips.append((stock, col_id, float(value), float(abs(value))))
                value = abs(value)
            
            derived.append(
                {
                    "stock_code": stock,
                    "col_id": col_id,
                    "stmt_group": stmt_group,
                    "scope": scope,
                    "format_pri": fmt_for(stock, stmt_group, scope),
                    "fs_type": "DERIVED",
                    "account_code": "",
                    "account_name": "",
                    "col_source": source,
                    "value": float(value),
                    "value_type": "derived",
                    "amount_col": "",
                    "source": source,
                    "source_detail": detail,
                }
            )

        # BS totals
        t0 = time.perf_counter()
        if pd.isna(r["bs_assets"]) and pd.notna(r["bs_current_assets"]) and pd.notna(r["bs_noncurrent_assets"]):
            add_candidate("bs_assets", r["bs_current_assets"] + r["bs_noncurrent_assets"], "derived:bs_assets=bs_current_assets+bs_noncurrent_assets")
        if pd.isna(r["bs_liabilities"]) and pd.notna(r["bs_current_liabilities"]) and pd.notna(r["bs_noncurrent_liabilities"]):
            add_candidate("bs_liabilities", r["bs_current_liabilities"] + r["bs_noncurrent_liabilities"], "derived:bs_liabilities=bs_current_liabilities+bs_noncurrent_liabilities")
        if pd.isna(r["bs_equity"]) and pd.notna(r["bs_assets"]) and pd.notna(r["bs_liabilities"]):
            add_candidate("bs_equity", r["bs_assets"] - r["bs_liabilities"], "derived:bs_equity=bs_assets-bs_liabilities")
        if pd.isna(r["bs_equity"]) and pd.notna(r["bs_equity_parent"]) and pd.notna(r["bs_equity_noncontrolling"]):
            add_candidate(
                "bs_equity",
                r["bs_equity_parent"] + r["bs_equity_noncontrolling"],
                "derived:bs_equity=bs_equity_parent+bs_equity_noncontrolling",
            )
        if pd.isna(r["bs_assets"]) and pd.notna(r["bs_liabilities"]) and pd.notna(r["bs_equity"]):
            add_candidate("bs_assets", r["bs_liabilities"] + r["bs_equity"], "derived:bs_assets=bs_liabilities+bs_equity")
        if pd.isna(r["bs_liabilities"]) and pd.notna(r["bs_assets"]) and pd.notna(r["bs_equity"]):
            add_candidate("bs_liabilities", r["bs_assets"] - r["bs_equity"], "derived:bs_liabilities=bs_assets-bs_equity")
        t_blocks["bs_totals"] += time.perf_counter() - t0

        # BS current/noncurrent from totals
        t0 = time.perf_counter()
        if pd.isna(r["bs_current_assets"]) and pd.notna(r["bs_assets"]) and pd.notna(r["bs_noncurrent_assets"]):
            add_candidate("bs_current_assets", r["bs_assets"] - r["bs_noncurrent_assets"], "derived:bs_current_assets=bs_assets-bs_noncurrent_assets")
        if pd.isna(r["bs_noncurrent_assets"]) and pd.notna(r["bs_assets"]) and pd.notna(r["bs_current_assets"]):
            add_candidate("bs_noncurrent_assets", r["bs_assets"] - r["bs_current_assets"], "derived:bs_noncurrent_assets=bs_assets-bs_current_assets")
        if pd.isna(r["bs_current_liabilities"]) and pd.notna(r["bs_liabilities"]) and pd.notna(r["bs_noncurrent_liabilities"]):
            add_candidate("bs_current_liabilities", r["bs_liabilities"] - r["bs_noncurrent_liabilities"], "derived:bs_current_liabilities=bs_liabilities-bs_noncurrent_liabilities")
        if pd.isna(r["bs_noncurrent_liabilities"]) and pd.notna(r["bs_liabilities"]) and pd.notna(r["bs_current_liabilities"]):
            add_candidate("bs_noncurrent_liabilities", r["bs_liabilities"] - r["bs_current_liabilities"], "derived:bs_noncurrent_liabilities=bs_liabilities-bs_current_liabilities")
        t_blocks["bs_current"] += time.perf_counter() - t0

        # Equity components
        t0 = time.perf_counter()
        if pd.isna(r["bs_equity_parent"]) and pd.notna(r["bs_equity"]) and pd.notna(r["bs_equity_noncontrolling"]):
            add_candidate(
                "bs_equity_parent",
                r["bs_equity"] - r["bs_equity_noncontrolling"],
                "derived:bs_equity_parent=bs_equity-bs_equity_noncontrolling",
            )
        if pd.isna(r["bs_equity_noncontrolling"]) and pd.notna(r["bs_equity"]) and pd.notna(r["bs_equity_parent"]):
            add_candidate(
                "bs_equity_noncontrolling",
                r["bs_equity"] - r["bs_equity_parent"],
                "derived:bs_equity_noncontrolling=bs_equity-bs_equity_parent",
            )
        t_blocks["equity_components"] += time.perf_counter() - t0

        # Separate-structure fills
        t0 = time.perf_counter()
        if scope == "SEPARATE":
            if pd.isna(r["bs_equity_parent"]) and pd.notna(r["bs_equity"]):
                add_candidate("bs_equity_parent", r["bs_equity"], "structural:separate_parent_from_total", source="structural")
            if pd.isna(r["bs_equity_noncontrolling"]) and pd.notna(r["bs_equity"]):
                add_candidate("bs_equity_noncontrolling", 0.0, "structural:separate_noncontrolling_zero", source="structural")
            if pd.isna(r["is_net_income_parent"]) and pd.notna(r["is_net_income"]):
                add_candidate("is_net_income_parent", r["is_net_income"], "structural:separate_net_income_parent", source="structural")
            if pd.isna(r["cis_ci_parent"]) and pd.notna(r["cis_ci"]):
                add_candidate("cis_ci_parent", r["cis_ci"], "structural:separate_ci_parent", source="structural")
            if pd.isna(r["cis_ci_noncontrolling"]) and pd.notna(r["cis_ci"]):
                add_candidate("cis_ci_noncontrolling", 0.0, "structural:separate_ci_noncontrolling_zero", source="structural")
        else:
            # Consolidated fallback when noncontrolling is effectively zero/absent
            noncont_eq = r["bs_equity_noncontrolling"]
            if pd.isna(r["bs_equity_parent"]) and pd.notna(r["bs_equity"]) and (pd.isna(noncont_eq) or noncont_eq == 0):
                add_candidate("bs_equity_parent", r["bs_equity"], "fallback:parent_from_total_equity", source="fallback")
            if pd.isna(r["is_net_income_parent"]) and pd.notna(r["is_net_income"]) and (pd.isna(noncont_eq) or noncont_eq == 0):
                add_candidate("is_net_income_parent", r["is_net_income"], "fallback:parent_from_total_net_income", source="fallback")
            
            if pd.isna(r["is_net_income_parent"]) and pd.notna(r["is_net_income"]):
                add_candidate(
                    "is_net_income_parent",
                    r["is_net_income"],
                    "fallback:any_total_net_income",
                    source="fallback_any",
                )
        t_blocks["scope_structural"] += time.perf_counter() - t0

        def _choose_value_type(sub: pd.DataFrame) -> str:
            if sub is None or sub.empty:
                return "derived"
            for vt in VALUE_TYPE_PREFERENCE:
                if (sub["value_type"] == vt).any():
                    return vt
            vt_series = sub["value_type"].dropna()
            return vt_series.iloc[0] if not vt_series.empty else "derived"

        # Fallback: CAPEX from CF keyword rows (precomputed)
        t0 = time.perf_counter()
        if pd.isna(r.get("cf_capex", pd.NA)):
            if stock in capex_map:
                val_sum = capex_map[stock]
                cnt = capex_cnt.get(stock, 0)
                add_candidate("cf_capex", val_sum, f"derived:cf_capex_keyword_sum({cnt})", source="derived")
        t_blocks["capex_fallback"] += time.perf_counter() - t0

        # Fallback: Dividends paid (precomputed)
        t0 = time.perf_counter()
        if pd.isna(r.get("cf_dividends_paid", pd.NA)):
            if stock in dividends_map:
                val_sum = dividends_map[stock]
                cnt = dividends_cnt.get(stock, 0)
                add_candidate("cf_dividends_paid", val_sum, f"derived:dividends_keyword_sum({cnt})", source="derived")
        t_blocks["dividends_fallback"] += time.perf_counter() - t0

        # Fallback: Total debt (precomputed)
        t0 = time.perf_counter()
        if pd.isna(r.get("bs_total_debt", pd.NA)):
            if stock in debt_map:
                val_sum = debt_map[stock]
                cnt = debt_cnt.get(stock, 0)
                add_candidate("bs_total_debt", val_sum, f"derived:debt_keyword_sum({cnt})", source="derived")
        t_blocks["debt_fallback"] += time.perf_counter() - t0

        # CF net increase
        t0 = time.perf_counter()
        if pd.notna(r["cf_cash_start"]) and pd.notna(r["cf_cash_end"]) and pd.notna(r["cf_fx_effect"]):
            add_candidate(
                "cf_net_increase",
                r["cf_cash_end"] - r["cf_cash_start"] - r["cf_fx_effect"],
                "derived:cf_net_increase_ex_fx=cash_end-cash_start-cf_fx_effect",
                source="derived_fx_adjusted",
            )
        if pd.isna(r["cf_net_increase"]) and pd.notna(r["cf_cash_start"]) and pd.notna(r["cf_cash_end"]):
            fx = r["cf_fx_effect"] if pd.notna(r["cf_fx_effect"]) else 0.0
            add_candidate(
                "cf_net_increase",
                r["cf_cash_end"] - r["cf_cash_start"] - fx,
                "derived:cf_net_increase=cf_cash_end-cf_cash_start-cf_fx_effect",
            )
        t_blocks["cf_net"] += time.perf_counter() - t0

        # CF cash start/end
        t0 = time.perf_counter()
        if pd.isna(r["cf_cash_end"]) and pd.notna(r["cf_cash_start"]) and pd.notna(r["cf_net_increase"]):
            fx = r["cf_fx_effect"] if pd.notna(r["cf_fx_effect"]) else 0.0
            add_candidate(
                "cf_cash_end",
                r["cf_cash_start"] + r["cf_net_increase"] + fx,
                "derived:cf_cash_end=cf_cash_start+cf_net_increase+cf_fx_effect",
            )
        if pd.isna(r["cf_cash_start"]) and pd.notna(r["cf_cash_end"]) and pd.notna(r["cf_net_increase"]):
            fx = r["cf_fx_effect"] if pd.notna(r["cf_fx_effect"]) else 0.0
            add_candidate(
                "cf_cash_start",
                r["cf_cash_end"] - r["cf_net_increase"] - fx,
                "derived:cf_cash_start=cf_cash_end-cf_net_increase-cf_fx_effect",
            )
        t_blocks["cf_cash"] += time.perf_counter() - t0

        # CF components
        t0 = time.perf_counter()
        if pd.notna(r["cf_net_increase"]) and pd.notna(r["cf_operating"]) and pd.notna(r["cf_investing"]) and pd.isna(r["cf_financing"]):
            fx = r["cf_fx_effect"] if pd.notna(r["cf_fx_effect"]) else 0.0
            add_candidate(
                "cf_financing",
                r["cf_net_increase"] + fx - r["cf_operating"] - r["cf_investing"],
                "derived:cf_financing=cf_net_increase+cf_fx_effect-cf_operating-cf_investing",
            )
        if pd.notna(r["cf_net_increase"]) and pd.notna(r["cf_operating"]) and pd.notna(r["cf_financing"]) and pd.isna(r["cf_investing"]):
            fx = r["cf_fx_effect"] if pd.notna(r["cf_fx_effect"]) else 0.0
            add_candidate(
                "cf_investing",
                r["cf_net_increase"] + fx - r["cf_operating"] - r["cf_financing"],
                "derived:cf_investing=cf_net_increase+cf_fx_effect-cf_operating-cf_financing",
            )
        if pd.notna(r["cf_net_increase"]) and pd.notna(r["cf_investing"]) and pd.notna(r["cf_financing"]) and pd.isna(r["cf_operating"]):
            fx = r["cf_fx_effect"] if pd.notna(r["cf_fx_effect"]) else 0.0
            add_candidate(
                "cf_operating",
                r["cf_net_increase"] + fx - r["cf_investing"] - r["cf_financing"],
                "derived:cf_operating=cf_net_increase+cf_fx_effect-cf_investing-cf_financing",
            )
        t_blocks["cf_components"] += time.perf_counter() - t0

        # Tax / Net income
        t0 = time.perf_counter()
        if pd.isna(r["is_tax_expense"]) and pd.notna(r["is_pretax_profit"]) and pd.notna(r["is_net_income"]):
            add_candidate(
                "is_tax_expense",
                r["is_pretax_profit"] - r["is_net_income"],
                "derived:is_tax_expense=is_pretax_profit-is_net_income",
            )
        if pd.isna(r["is_net_income"]) and pd.notna(r["is_pretax_profit"]) and pd.notna(r["is_tax_expense"]):
            add_candidate(
                "is_net_income",
                r["is_pretax_profit"] - r["is_tax_expense"],
                "derived:is_net_income=is_pretax_profit-is_tax_expense",
            )
        t_blocks["tax_net"] += time.perf_counter() - t0

        # Pretax
        t0 = time.perf_counter()
        if pd.isna(r["is_pretax_profit"]) and pd.notna(r["is_net_income"]) and pd.notna(r["is_tax_expense"]):
            add_candidate(
                "is_pretax_profit",
                r["is_net_income"] + r["is_tax_expense"],
                "derived:is_pretax_profit=is_net_income+is_tax_expense",
            )
        t_blocks["pretax"] += time.perf_counter() - t0

        # Gross profit
        t0 = time.perf_counter()
        if pd.isna(r["is_gross_profit"]) and pd.notna(r["is_revenue"]) and pd.notna(r["is_cost_of_sales"]):
            add_candidate(
                "is_gross_profit",
                r["is_revenue"] - r["is_cost_of_sales"],
                "derived:is_gross_profit=is_revenue-is_cost_of_sales",
            )
        if pd.isna(r["is_cost_of_sales"]) and pd.notna(r["is_revenue"]) and pd.notna(r["is_gross_profit"]):
            add_candidate(
                "is_cost_of_sales",
                r["is_revenue"] - r["is_gross_profit"],
                "derived:is_cost_of_sales=is_revenue-is_gross_profit",
            )
        t_blocks["gross_profit"] += time.perf_counter() - t0

        # Revenue
        t0 = time.perf_counter()
        if pd.isna(r["is_revenue"]) and pd.notna(r["is_gross_profit"]) and pd.notna(r["is_cost_of_sales"]):
            add_candidate(
                "is_revenue",
                r["is_gross_profit"] + r["is_cost_of_sales"],
                "derived:is_revenue=is_gross_profit+is_cost_of_sales",
            )
        t_blocks["revenue"] += time.perf_counter() - t0

        # Operating income / SGA
        t0 = time.perf_counter()
        if pd.isna(r["is_operating_income"]) and pd.notna(r["is_gross_profit"]) and pd.notna(r["is_sga"]):
            add_candidate(
                "is_operating_income",
                r["is_gross_profit"] - r["is_sga"],
                "derived:is_operating_income=is_gross_profit-is_sga",
            )
        if pd.isna(r["is_sga"]) and pd.notna(r["is_gross_profit"]) and pd.notna(r["is_operating_income"]):
            add_candidate(
                "is_sga",
                r["is_gross_profit"] - r["is_operating_income"],
                "derived:is_sga=is_gross_profit-is_operating_income",
            )
        t_blocks["op_income_sga"] += time.perf_counter() - t0

        # Cont/Disc operations
        t0 = time.perf_counter()
        if pd.isna(r["is_cont_op_profit"]) and pd.notna(r["is_net_income"]) and pd.notna(r["is_disc_op_profit"]):
            add_candidate(
                "is_cont_op_profit",
                r["is_net_income"] - r["is_disc_op_profit"],
                "derived:is_cont_op_profit=is_net_income-is_disc_op_profit",
            )
        if pd.isna(r["is_disc_op_profit"]) and pd.notna(r["is_net_income"]) and pd.notna(r["is_cont_op_profit"]):
            add_candidate(
                "is_disc_op_profit",
                r["is_net_income"] - r["is_cont_op_profit"],
                "derived:is_disc_op_profit=is_net_income-is_cont_op_profit",
            )
        if pd.isna(r["is_net_income"]) and pd.notna(r["is_cont_op_profit"]) and pd.notna(r["is_disc_op_profit"]):
            add_candidate(
                "is_net_income",
                r["is_cont_op_profit"] + r["is_disc_op_profit"],
                "derived:is_net_income=is_cont_op_profit+is_disc_op_profit",
            )
        t_blocks["cont_disc"] += time.perf_counter() - t0

        # OCI/CI
        t0 = time.perf_counter()
        if pd.isna(r["cis_ci"]) and pd.notna(r["is_net_income"]) and pd.notna(r["cis_oci"]):
            add_candidate(
                "cis_ci",
                r["is_net_income"] + r["cis_oci"],
                "derived:cis_ci=is_net_income+cis_oci",
            )
        if pd.isna(r["cis_oci"]) and pd.notna(r["cis_ci"]) and pd.notna(r["is_net_income"]):
            add_candidate(
                "cis_oci",
                r["cis_ci"] - r["is_net_income"],
                "derived:cis_oci=cis_ci-is_net_income",
            )
        if pd.isna(r["cis_ci"]) and pd.notna(r["cis_ci_parent"]) and pd.notna(r["cis_ci_noncontrolling"]):
            add_candidate(
                "cis_ci",
                r["cis_ci_parent"] + r["cis_ci_noncontrolling"],
                "derived:cis_ci=cis_ci_parent+cis_ci_noncontrolling",
            )
        if pd.isna(r["cis_ci_parent"]) and pd.notna(r["cis_ci"]) and pd.notna(r["cis_ci_noncontrolling"]):
            add_candidate(
                "cis_ci_parent",
                r["cis_ci"] - r["cis_ci_noncontrolling"],
                "derived:cis_ci_parent=cis_ci-cis_ci_noncontrolling",
            )
        if pd.isna(r["cis_ci_noncontrolling"]) and pd.notna(r["cis_ci"]) and pd.notna(r["cis_ci_parent"]):
            add_candidate(
                "cis_ci_noncontrolling",
                r["cis_ci"] - r["cis_ci_parent"],
                "derived:cis_ci_noncontrolling=cis_ci-cis_ci_parent",
            )
        t_blocks["oci_ci"] += time.perf_counter() - t0

    logger.info(f"[build_derived_candidates] loop_elapsed={time.perf_counter()-t_loop:.3f}s")
    if sign_flips:
        flip_df = pd.DataFrame(sign_flips, columns=["stock_code", "col_id", "original_value", "normalized_value"])
        log_sign_flip_rows(flip_df, year)
    logger.info(
        "[build_derived_candidates] blocks_s "
        + " ".join(f"{k}={v:.3f}" for k, v in t_blocks.items())
    )
    logger.info(f"[build_derived_candidates] count={len(derived)}")
    logger.info(f"[build_derived_candidates] total_elapsed={time.perf_counter()-t_func:.3f}s")
    return derived


def sanity_check(df: pd.DataFrame, logger: logging.Logger, quarter_key: str) -> None:
    if df.empty:
        logger.info(f"[{quarter_key}] Empty output.")
        return

    tmp = df.copy()
    for c in ["bs_assets", "bs_liabilities", "bs_equity", "bs_equity_parent"]:
        if c in tmp.columns:
            tmp[c] = pd.to_numeric(tmp[c], errors="coerce")

    if all(c in tmp.columns for c in ["bs_assets", "bs_liabilities", "bs_equity"]):
        diff = (tmp["bs_assets"] - (tmp["bs_liabilities"] + tmp["bs_equity"])).abs()
        tol = tmp["bs_assets"].abs() * 0.01
        tol = tol.fillna(0).where(tol > 1e7, 1e7)
        bad = diff.notna() & (diff > tol)
        if bad.any():
            logger.info(f"[{quarter_key}] assets != liabilities+equity (rough): {int(bad.sum())}")


def main() -> int:
    ap = argparse.ArgumentParser()
    # 기본값은 상단 CONFIG에서 가져옴
    ap.add_argument("--in_dir", default=DEFAULT_CONFIG["IN_DIR"])
    ap.add_argument("--out_dir", default=DEFAULT_CONFIG["OUT_BASE_DIR"])
    ap.add_argument("--corp_list", default=DEFAULT_CONFIG["CORP_LIST"])
    ap.add_argument("--years", default=DEFAULT_CONFIG["YEARS"])
    ap.add_argument("--quarters", default=DEFAULT_CONFIG["QUARTERS"])
    ap.add_argument("--codes_filter", default=DEFAULT_CONFIG["CODES_FILTER"])
    ap.add_argument("--save_meta", action="store_true", help="메타 후보 파일 저장")
    args = ap.parse_args()

    in_dir = Path(args.in_dir)
    base_out_root = Path(args.out_dir)
    folder_name = DEFAULT_CONFIG["OUT_FOLDER_NAME"]
    
    # 폴더명 자동 증가 로직 (_test1, _test2 ...)
    out_dir = base_out_root / folder_name
    out_dir.mkdir(parents=True, exist_ok=True)
    setup_sign_flip_log(out_dir)

    years = parse_years(args.years)
    logger = setup_logger(out_dir / "extract_dart_v49_financial.log")
    logger.info(f"Input : {in_dir}")
    logger.info(f"Output: {out_dir}")
    logger.info(f"Years : {years[0]}..{years[-1]} ({len(years)}y)")

    corp_map = load_corp_code_map(Path(args.corp_list))

    code_whitelist = None
    if args.codes_filter:
        try:
            df_codes = pd.read_csv(args.codes_filter, dtype=str)
            col = next((c for c in df_codes.columns if "22_code" in c or "code" == c), df_codes.columns[0])
            code_whitelist = set(df_codes[col].astype(str).str.zfill(6))
            logger.info(f"Code filter loaded: {len(code_whitelist)} codes")
        except Exception as e:
            logger.info(f"Failed to load codes_filter: {e}")

    by_q = pick_latest_zips(in_dir, years=years)
    if not by_q:
        logger.info("No matching ZIP files found.")
        return 2
    if args.quarters:
        allow = {q.strip() for q in args.quarters.split(",") if q.strip()}
        by_q = {k: v for k, v in by_q.items() if k in allow}
        if not by_q:
            logger.info("No matching quarters after filtering.")
            return 2

    def q_sort_key(qk: str) -> Tuple[int, int]:
        y, q = qk.split("_", 1)
        return int(y), QUARTER_ORDER.get(q, 9)

    prev_cum: Dict[Tuple[str, str, str, str, int], float] = {}
    prev_year = None

    for qk in sorted(by_q.keys(), key=q_sort_key):
        year_str, q = qk.split("_", 1)
        year = int(year_str)
        if prev_year is None or year != prev_year:
            prev_cum = {}
            prev_year = year

        zip_paths = by_q[qk]
        logger.info(f"[{qk}] ZIPs/dirs: {len(zip_paths)}")
        logger.info(f"[{qk}] quarter_start")

        collect_missing = DETECT_MISSING_ENABLED and qk in DETECT_TARGET_QUARTERS
        detect_hits: List[Dict[str, object]] = []

        all_rows: List[LongRow] = []
        for zp_path in zip_paths:
            zp_start = time.perf_counter()
            logger.info(f"[{qk}] zip_start path={zp_path.name}")
            try:
                if zp_path.suffix.lower() == ".zip":
                    with zipfile.ZipFile(zp_path, "r") as zp:
                        members = [x for x in zp.namelist() if x.lower().endswith(".txt")]
                        for mem in members:
                            df = read_txt_from_zip(zp, mem, q)
                            if df is None or df.empty:
                                continue
                            if collect_missing:
                                detect_hits.extend(
                                    collect_detection_hits_from_df(df, quarter=q, code_whitelist=code_whitelist)
                                )
                            # [FAST] Vectorized filtering applied here
                            rows = extract_rows_from_df(df, quarter=q, code_whitelist=code_whitelist)
                            if rows:
                                all_rows.extend(rows)
                elif zp_path.is_dir():
                    members = [x for x in zp_path.glob("*.txt")]
                    for mem in members:
                        df = read_txt_from_file(mem, q)
                        if df is None or df.empty:
                            continue
                        if collect_missing:
                            detect_hits.extend(
                                collect_detection_hits_from_df(df, quarter=q, code_whitelist=code_whitelist)
                            )
                        rows = extract_rows_from_df(df, quarter=q, code_whitelist=code_whitelist)
                        if rows:
                            all_rows.extend(rows)
            except Exception as e:
                logger.info(f"Read error: {zp_path} ({e})")
            finally:
                logger.info(f"[{qk}] zip_end path={zp_path.name} elapsed={time.perf_counter()-zp_start:.3f}s")

        if not all_rows:
            logger.info(f"[{qk}] No rows extracted.")
            continue

        candidates, prev_cum = build_candidates(all_rows, quarter=q, year=year, prev_cum=prev_cum)
        if not candidates:
            logger.info(f"[{qk}] No candidates found.")
            continue
            
        cand_df = pd.DataFrame(candidates)
        cand_df["candidate_id"] = range(1, len(cand_df) + 1)
        cand_df = add_scope_format_flags(cand_df)
        cand_df = add_scores(cand_df, quarter=q, year=year)
        cand_df = reduce_candidates_safe(cand_df)

        logger.info(f"[select_best] before rows={len(cand_df)}")
        wide, selected_ids = select_best(cand_df, year=year)
        logger.info(f"[select_best] after wide_rows={len(wide)} selected_ids={len(selected_ids)}")

        # [PERFORMANCE] Reduced max_iter
        max_iter = DEFAULT_CONFIG["MAX_ITER"]
        prev_fill = wide[COL42].notna().sum().sum() if not wide.empty else 0
        next_id = len(cand_df) + 1
        for i in range(max_iter):
            iter_start = time.perf_counter()
            logger.info(f"[CHECK][ITER] iter={i+1} cand_rows={len(cand_df)}")
            logger.info(f"[max_iter] start iter={i+1} cand_rows={len(cand_df)}")
            derived_candidates = build_derived_candidates(wide, cand_df, year=year)
            if not derived_candidates:
                logger.info(f"[max_iter] end iter={i+1} cand_rows={len(cand_df)}")
                logger.info(f"[CHECK][ITER] iter={i+1} elapsed={time.perf_counter()-iter_start:.3f}s")
                break
            ddf = pd.DataFrame(derived_candidates)
            ddf = ddf.drop_duplicates(subset=["stock_code", "col_id", "value", "source_detail"])
            ddf["candidate_id"] = range(next_id, next_id + len(ddf))
            next_id += len(ddf)
            cand_df = pd.concat([cand_df, ddf], ignore_index=True)
            cand_df = add_scope_format_flags(cand_df)
            cand_df = add_scores(cand_df, quarter=q, year=year)
            logger.info(f"[select_best] before rows={len(cand_df)}")
            wide, selected_ids = select_best(cand_df, year=year)
            logger.info(f"[select_best] after wide_rows={len(wide)} selected_ids={len(selected_ids)}")
            logger.info(f"[max_iter] end iter={i+1} cand_rows={len(cand_df)}")
            new_fill = wide[COL42].notna().sum().sum() if not wide.empty else 0
            logger.info(f"[CHECK][ITER] iter={i+1} elapsed={time.perf_counter()-iter_start:.3f}s")
            if new_fill <= prev_fill:
                break
            prev_fill = new_fill

        # sum components
        sum_candidates = build_sum_candidates(cand_df, quarter=q, year=year)
        if sum_candidates:
            sdf = pd.DataFrame(sum_candidates)
            sdf["candidate_id"] = range(next_id, next_id + len(sdf))
            next_id += len(sdf)
            cand_df = pd.concat([cand_df, sdf], ignore_index=True)
            cand_df = add_scope_format_flags(cand_df)
            cand_df = add_scores(cand_df, quarter=q, year=year)
            logger.info(f"[select_best] before rows={len(cand_df)}")
            wide, selected_ids = select_best(cand_df, year=year)
            logger.info(f"[select_best] after wide_rows={len(wide)} selected_ids={len(selected_ids)}")

        if collect_missing and detect_hits:
            det_df = pd.DataFrame(detect_hits)
            if not det_df.empty:
                det_df = det_df.dropna(subset=["stock_code", "col_id", "value"]).copy()
                det_df["stock_code"] = det_df["stock_code"].astype(str).str.zfill(6)

                missing_keys = (
                    wide.set_index("stock_code")[COL42]
                    .isna()
                    .stack()
                    .reset_index()
                    .rename(columns={"level_0": "stock_code", "level_1": "col_id", 0: "is_missing"})
                )
                missing_keys = missing_keys[missing_keys["is_missing"]].copy()

                hit_counts = det_df.groupby(["stock_code", "col_id"]).size().reset_index(name="hit_count")
                miss_with_hits = missing_keys.merge(hit_counts, on=["stock_code", "col_id"], how="left")
                miss_with_hits["hit_count"] = miss_with_hits["hit_count"].fillna(0).astype(int)

                summary = miss_with_hits.groupby("col_id").agg(
                    missing_codes=("stock_code", "nunique"),
                    missing_with_hits=("hit_count", lambda s: int((s > 0).sum())),
                    missing_no_hits=("hit_count", lambda s: int((s == 0).sum())),
                )
                summary_path = out_dir / f"{qk}_missing_summary.csv"
                summary.reset_index().to_csv(summary_path, index=False, encoding="utf-8-sig")

                det_df["source_pri"] = det_df["source"].map(
                    {"tag": 3, "tag_fuzzy": 2, "detect_strict": 1, "detect_loose": 0}
                ).fillna(0)
                det_df["value_pri"] = det_df["value_type"].map(
                    {"period": 2, "cum": 1, "diff": 1, "instant": 1}
                ).fillna(0)
                det_df["format_pri"] = det_df["format_pri"].fillna(9)

                det_fill = det_df[(~det_df["guard_reject"]) & (det_df["group_ok"])].copy()
                det_fill = det_fill.sort_values(
                    ["stock_code", "col_id", "source_pri", "value_pri", "format_pri"],
                    ascending=[True, True, False, False, True],
                )
                det_best = det_fill.drop_duplicates(subset=["stock_code", "col_id"], keep="first")

                if not det_best.empty:
                    det_pivot = det_best.pivot(index="stock_code", columns="col_id", values="value")
                    wide_idx = wide.set_index("stock_code")
                    for col_id in COL42:
                        if col_id in det_pivot.columns:
                            wide_idx[col_id] = wide_idx[col_id].fillna(det_pivot[col_id])
                    scope_map = det_best.groupby("stock_code")["scope"].first().map(
                        {"CONSOLIDATED": "consolidated", "SEPARATE": "separate"}
                    )
                    wide_idx["data_source"] = wide_idx["data_source"].fillna(scope_map)
                    wide = wide_idx.reset_index()

                if not miss_with_hits.empty:
                    det_rank = det_df.sort_values(
                        ["stock_code", "col_id", "source_pri", "value_pri", "format_pri"],
                        ascending=[True, True, False, False, True],
                    )
                    det_rank["rank"] = det_rank.groupby(["stock_code", "col_id"]).cumcount() + 1
                    miss_detail = miss_with_hits.merge(
                        det_rank[det_rank["rank"] <= 3],
                        on=["stock_code", "col_id"],
                        how="left",
                    )
                    detail_path = out_dir / f"{qk}_missing_detail.csv"
                    miss_detail.to_csv(detail_path, index=False, encoding="utf-8-sig")

        # save candidate metadata (top2 per column)
        cand_df["selected"] = cand_df["candidate_id"].isin(selected_ids)
        cand_df = cand_df.sort_values(
            ["stock_code", "col_id", "eligible", "score", "source_score", "value_type_score"],
            ascending=[True, True, False, False, False, False],
        )
        cand_df["rank"] = cand_df.groupby(["stock_code", "col_id"]).cumcount() + 1
        cand_top = cand_df[(cand_df["rank"] <= 2) | (cand_df["col_id"].isin(SUM_COLS))].copy()
        meta_cols = [
            "stock_code",
            "col_id",
            "value",
            "source",
            "source_detail",
            "stmt_group",
            "scope",
            "format_pri",
            "fs_type",
            "account_code",
            "account_name",
            "value_type",
            "amount_col",
            "eligible",
            "score",
            "rank",
            "selected",
        ]
        meta_path = out_dir / f"{qk}_meta.csv"
        cand_top[meta_cols].to_csv(meta_path, index=False, encoding="utf-8-sig")

        # diagnostic summary (missing vs candidate coverage)
        diag_rows = []
        total_codes = wide["stock_code"].nunique()
        for col_id in COL42:
            miss = int(wide[col_id].isna().sum()) if col_id in wide.columns else total_codes
            cand_codes = cand_df.loc[cand_df["col_id"] == col_id, "stock_code"].nunique()
            sel_codes = cand_df.loc[
                (cand_df["col_id"] == col_id) & (cand_df["candidate_id"].isin(selected_ids)),
                "stock_code",
            ].nunique()
            diag_rows.append(
                {
                    "col_id": col_id,
                    "total_codes": total_codes,
                    "missing_codes": miss,
                    "candidate_codes": int(cand_codes),
                    "selected_codes": int(sel_codes),
                }
            )
        diag_df = pd.DataFrame(diag_rows)
        diag_path = out_dir / f"{qk}_diag_summary.csv"
        diag_df.to_csv(diag_path, index=False, encoding="utf-8-sig")

        for c in COL42:
            if c not in wide.columns:
                wide[c] = pd.NA
        wide = wide[["stock_code", "data_source"] + COL42]

        stock_series = wide["stock_code"].astype(str).str.zfill(6)
        corp_series = stock_series.map(corp_map) if corp_map else None
        valid_mask = stock_series.str.fullmatch(r"\d{6}").fillna(False)
        if corp_map:
            valid_mask = valid_mask & corp_series.notna()
        if not valid_mask.all():
            wide = wide.loc[valid_mask].copy()
            stock_series = stock_series.loc[valid_mask]
            if corp_map:
                corp_series = corp_series.loc[valid_mask]

        out_df = pd.DataFrame(index=wide.index)
        out_df["22_code"] = stock_series
        out_df["23_corp_code"] = corp_series if corp_map else pd.NA
        out_df["24_bsns_year"] = str(year)
        out_df["25_reprt_code"] = REPRT_CODE_MAP.get(q, "")
        out_df["26_announce_date"] = pd.NA
        out_df["27_fs_div"] = wide["data_source"].map({"consolidated": "CFS", "separate": "OFS"})
        out_df["28_rcept_no"] = pd.NA
        out_df["29_version"] = pd.NA

        out_df["30_revenue"] = wide["is_revenue"]
        out_df["31_cost_of_sales"] = wide["is_cost_of_sales"]
        out_df["32_sga_expenses"] = wide["is_sga"]
        out_df["33_op_income"] = wide["is_operating_income"]
        out_df["34_net_income_parent"] = wide["is_net_income_parent"]
        out_df["35_eps_reported"] = wide["is_eps"]

        out_df["36_total_assets"] = wide["bs_assets"]
        out_df["37_current_assets"] = wide["bs_current_assets"]
        out_df["38_total_liabilities"] = wide["bs_liabilities"]
        out_df["39_current_liabilities"] = wide["bs_current_liabilities"]
        out_df["40_total_equity"] = wide["bs_equity"]
        out_df["41_equity_parent"] = wide["bs_equity_parent"]
        out_df["42_retained_earnings"] = wide["bs_retained_earnings"]
        out_df["43_total_debt"] = wide["bs_total_debt"]

        out_df["44_cash_flow_op"] = wide["cf_operating"]
        out_df["45_cash_flow_inv"] = wide["cf_investing"]
        out_df["46_cash_flow_fin"] = wide["cf_financing"]
        out_df["47_capex"] = wide["cf_capex"]
        out_df["48_cf_dividends_paid"] = wide["cf_dividends_paid"]
        out_df["49_depreciation"] = wide["is_depreciation"]

        # whitelist fill
        if code_whitelist:
            missing_codes = sorted(set(code_whitelist) - set(stock_series))
            if missing_codes:
                rows_missing = []
                for sc in missing_codes:
                    rows_missing.append({"22_code": sc, "24_bsns_year": str(year), "25_reprt_code": REPRT_CODE_MAP.get(q, "")})
                out_df = pd.concat([out_df, pd.DataFrame(rows_missing)], ignore_index=True)

        # [Final Safety Guard] 비용 항목 음수 강제 0 처리
        cols_to_clip = ["31_cost_of_sales", "32_sga_expenses"]
        for c in cols_to_clip:
            if c in out_df.columns:
                out_df[c] = pd.to_numeric(out_df[c], errors="coerce").clip(lower=0)

        # [Final Safety Guard] EPS 극단치 제거
        if "35_eps_reported" in out_df.columns:
            eps_vals = pd.to_numeric(out_df["35_eps_reported"], errors="coerce")
            bad_eps = eps_vals.notna() & (eps_vals.abs() > EPS_ABS_LIMIT)
            if bad_eps.any():
                out_df.loc[bad_eps, "35_eps_reported"] = pd.NA

        out_df = out_df[V49_COLS]
        out_path = out_dir / f"{qk}.csv"
        out_df.to_csv(out_path, index=False, encoding="utf-8-sig")

        if args.save_meta:
            cand_df["selected"] = cand_df["candidate_id"].isin(selected_ids)
            cand_df = cand_df.sort_values(
                ["stock_code", "col_id", "eligible", "score", "source_score", "value_type_score"],
                ascending=[True, True, False, False, False, False],
            )
            cand_df["rank"] = cand_df.groupby(["stock_code", "col_id"]).cumcount() + 1
            cand_top = cand_df[(cand_df["rank"] <= 2) | (cand_df["col_id"].isin(SUM_COLS))].copy()
            meta_path = out_dir / f"{qk}_meta.csv"
            cand_top.to_csv(meta_path, index=False, encoding="utf-8-sig")

        sanity_check(wide, logger=logger, quarter_key=qk)
        logger.info(f"[{qk}] saved: {out_path.name} (rows={len(wide)})")

    logger.info("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

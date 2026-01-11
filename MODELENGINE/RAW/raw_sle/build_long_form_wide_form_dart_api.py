# -*- coding: utf-8 -*-
"""
Build wide-form v49 dataset (150+ columns) from Data_v49 long-form CSVs.

Input:  DART_DATA_V49_MP/4_MERGED_FINAL_re/data/Data_v49_YYYY_Q.csv (long-form)
Output: per-quarter wide CSV [YYYY]_[Q]_merged_v4.csv with 22~150 columns + rest_accounts_json

Rules (from user spec):
- CFS > OFS (fs_div derived from collect_method)
- Version selection using announce_data list jsons (rcept_dt latest, prefer report_nm with 정정/첨부추가)
- 26_announce_date = rcept_no[:8], fallback to announce_data rcept_dt
- 29_version: v1.0, v2.0 ... based on rcept_dt ordering
- 30~49 mapping via build_49column_dart_bulk.py COLUMN_CODE_MAP + fallback name patterns
- 50~99: fixed 25 concepts + auto top 25 account_id (frequency)
- 100~139: YoY/2YoY for 30~49
- 140~150: ratio features (11)
- Rest account_id:value stored in rest_accounts_json (last column)

NOTE: This script preserves the original long-form data separately and only writes new wide outputs.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
import importlib.util

# -----------------------------
# Helpers
# -----------------------------

FLOW_SJ = {"IS", "CIS", "CF"}
STD_SJ_DIV = {"BS", "IS", "CIS", "CF", "SCE"}
BASE_COLS = [
    "my_stock_code",
    "my_corp_name",
    "collect_method",
    "target_year",
    "target_quarter",
    "rcept_no",
    "reprt_code",
    "bsns_year",
    "corp_code",
    "sj_div",
    "sj_nm",
    "account_id",
    "account_nm",
    "account_detail",
    "thstrm_nm",
    "thstrm_amount",
    "frmtrm_nm",
    "frmtrm_amount",
    "ord",
    "currency",
    "thstrm_add_amount",
    "frmtrm_q_nm",
    "frmtrm_q_amount",
    "frmtrm_add_amount",
]


def read_v49_header(path: Path) -> List[str]:
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.reader(f)
        header = next(reader)
        if header and header[0].startswith("\ufeff"):
            header[0] = header[0].lstrip("\ufeff")
        return header


def is_std_row(row: List[str]) -> bool:
    if len(row) < 25:
        return False
    if not str(row[2]).startswith("Std_"):
        return False
    if not (str(row[9]).isdigit() and len(str(row[9])) == 6):
        return False
    if row[10] not in ("CFS", "OFS"):
        return False
    if row[12] not in STD_SJ_DIV:
        return False
    return True


def normalize_row(
    row: List[str], base_len: int, append_bfefrm: bool, strict: bool, header: Optional[List[str]] = None
) -> List[str]:
    if is_std_row(row):
        base = [""] * base_len
        # map std row to base header positions (std layout is different)
        base[0] = row[0] if len(row) > 0 else ""
        base[1] = row[1] if len(row) > 1 else ""
        collect_method = row[2] if len(row) > 2 else ""
        if str(collect_method).startswith("Std_") and len(row) > 10 and row[10] in ("CFS", "OFS"):
            collect_method = f"Std_{row[10]}"
        base[2] = collect_method
        base[3] = row[3] if len(row) > 3 else ""
        base[4] = row[4] if len(row) > 4 else ""
        base[5] = row[5] if len(row) > 5 else ""
        base[6] = row[6] if len(row) > 6 else ""
        base[7] = row[7] if len(row) > 7 else ""
        base[8] = row[8] if len(row) > 8 else ""
        base[9] = row[12] if len(row) > 12 else ""
        base[10] = row[13] if len(row) > 13 else ""
        base[11] = ""
        base[12] = row[14] if len(row) > 14 else ""
        base[13] = ""
        base[14] = row[15] if len(row) > 15 else ""
        base[15] = row[17] if len(row) > 17 else ""
        base[16] = row[18] if len(row) > 18 else ""
        base[17] = row[20] if len(row) > 20 else ""
        # ord/currency are at the tail for std rows when present
        base[18] = row[24] if len(row) > 24 else ""
        base[19] = row[25] if len(row) > 25 else ""
        base[20] = ""
        base[21] = ""
        base[22] = ""
        base[23] = ""
        bfefrm_nm = row[21] if len(row) > 21 else ""
        bfefrm_amt = row[23] if len(row) > 23 else ""
        return base + ([bfefrm_nm, bfefrm_amt] if append_bfefrm else [])

    header = header or []
    if header:
        row_map = {header[i]: row[i] for i in range(min(len(header), len(row)))}
        base = [row_map.get(col, "") for col in BASE_COLS]
        bfefrm_nm = row_map.get("bfefrmtrm_nm", "")
        bfefrm_amt = row_map.get("bfefrmtrm_amount", "")
        extras = row[len(header):] if len(row) > len(header) else []

        # handle tail meta fields in extras (ignore)
        if extras:
            head = extras[:3]
            if (len(head) >= 3 and str(head[0]).isdigit() and len(str(head[0])) == 6 and head[1] in ("CFS", "OFS") and "재무제표" in str(head[2])) or (
                len(head) >= 2 and head[0] in ("CFS", "OFS") and "재무제표" in str(head[1])
            ):
                extras = []

        # if bfefrm is not part of header, try to map from extras
        if append_bfefrm and "bfefrmtrm_nm" not in row_map and "bfefrmtrm_amount" not in row_map and extras:
            bfefrm_nm = extras[0] if len(extras) > 0 else ""
            bfefrm_amt = extras[1] if len(extras) > 1 else ""
            extras = extras[2:]

        # header-based mapping: ignore any trailing extras (some rows carry duplicate tail fields)

        base, bfefrm_nm, bfefrm_amt = _realign_tail_fields(base, bfefrm_nm, bfefrm_amt)
        return base + ([bfefrm_nm, bfefrm_amt] if append_bfefrm else [])

    base = row[:base_len]
    if len(base) < base_len:
        base = base + [""] * (base_len - len(base))

    extras = row[base_len:]
    bfefrm = ["", ""]
    if append_bfefrm:
        if len(extras) >= 4:
            head = extras[:3]
            if (str(head[0]).isdigit() and len(str(head[0])) == 6 and head[1] in ("CFS", "OFS") and "재무제표" in str(head[2])) or (
                head[0] in ("CFS", "OFS") and "재무제표" in str(head[1])
            ):
                # tail meta fields (fs_div/report/date) -> ignore all extras
                extras = []
            else:
                bfefrm = extras[:2]
                extras = extras[2:]
        elif len(extras) >= 2:
            bfefrm = extras[:2]
            extras = extras[2:]
        elif len(extras) == 1:
            bfefrm = [extras[0], ""]
            extras = []

    if strict and any((x or "").strip() for x in extras):
        raise RuntimeError("[CSV] extra fields with data after normalization")

    return base + (bfefrm if append_bfefrm else [])


def read_v49_csv(path: Path, strict: bool, tmp_dir: Path) -> pd.DataFrame:
    base_len = len(BASE_COLS)
    append_bfefrm = True
    target_header = BASE_COLS + ["bfefrmtrm_nm", "bfefrmtrm_amount"]
    src_header = read_v49_header(path)

    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_dir / f"{path.stem}_clean.csv"

    with path.open("r", encoding="utf-8", errors="replace", newline="") as fin, tmp_path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as fout:
        reader = csv.reader(fin)
        writer = csv.writer(fout)
        next(reader, None)  # skip original header
        writer.writerow(target_header)
        for row in reader:
            norm = normalize_row(row, base_len, append_bfefrm, strict, header=src_header)
            writer.writerow(norm)

    return pd.read_csv(tmp_path, dtype=str, low_memory=False)


def _to_num_series(s: pd.Series) -> pd.Series:
    s = s.astype(str).str.strip()
    # parentheses negative
    neg = s.str.match(r"^\(.*\)$", na=False)
    s = s.str.replace(",", "", regex=False)
    s = s.str.replace(r"\(", "", regex=True).str.replace(r"\)", "", regex=True)
    s = s.replace({"": np.nan, "-": np.nan, "None": np.nan, "nan": np.nan, "NaN": np.nan})
    s = pd.to_numeric(s, errors="coerce")
    s.loc[neg] = -s.loc[neg]
    return s


def _use_add_amount(s: pd.Series) -> pd.Series:
    """Use add-amount only when it is a real, non-zero numeric value."""
    s = s.astype(str).str.strip()
    s = s.where(~s.isin(["", "-", "None", "nan", "NaN"]), "")
    s = s.str.replace(",", "", regex=False)
    v = pd.to_numeric(s, errors="coerce")
    return v.notna() & (v != 0)


def _is_currency(val: str) -> bool:
    s = str(val).strip()
    return bool(re.match(r"^[A-Z]{3}$", s))


def _is_small_int(val: str, max_val: int = 1000) -> bool:
    s = str(val).strip()
    return s.isdigit() and int(s) <= max_val


def _realign_tail_fields(base: List[str], bfefrm_nm: str, bfefrm_amt: str) -> Tuple[List[str], str, str]:
    """Fix misalignment where bfefrm fields hold ord/currency and ord/currency are empty."""
    if len(base) < 20:
        return base, bfefrm_nm, bfefrm_amt
    ord_val = base[18]
    cur_val = base[19]
    if (not str(ord_val).strip()) and (not str(cur_val).strip()):
        if _is_small_int(bfefrm_nm) and _is_currency(bfefrm_amt):
            base[18] = bfefrm_nm
            base[19] = bfefrm_amt
            bfefrm_nm = ""
            bfefrm_amt = ""
    return base, bfefrm_nm, bfefrm_amt


def _augment_fixed_map(fixed_map: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Add known missing account_ids to fixed mappings without changing existing order."""
    extras = {
        "52_interest_expense": [
            "ifrs-full_FinanceCosts",
            "ifrs_FinanceCosts",
            "dart_FinanceCosts",
            "FinanceCosts",
        ],
        "53_interest_income": [
            "ifrs-full_FinanceIncome",
            "ifrs_FinanceIncome",
            "dart_FinanceIncome",
            "FinanceIncome",
        ],
        "67_other_income": [
            "dart_OtherGains",
            "ifrs-full_OtherGains",
            "ifrs_OtherGains",
            "OtherGains",
        ],
        "68_other_expense": [
            "dart_OtherLosses",
            "ifrs-full_OtherLosses",
            "ifrs_OtherLosses",
            "OtherLosses",
        ],
    }
    for key, add_ids in extras.items():
        if key not in fixed_map:
            continue
        cur = list(fixed_map.get(key, []))
        for aid in add_ids:
            if aid not in cur:
                cur.append(aid)
        fixed_map[key] = cur
    return fixed_map


def extract_fs_div(collect_method: str) -> str:
    if not isinstance(collect_method, str):
        return ""
    if "CFS" in collect_method:
        return "CFS"
    if "OFS" in collect_method:
        return "OFS"
    return ""


def parse_report_nm(report_nm: str) -> Tuple[Optional[int], Optional[str]]:
    if not isinstance(report_nm, str) or not report_nm:
        return None, None
    # strict: only financial reports
    if (
        "사업보고서" not in report_nm
        and "반기보고서" not in report_nm
        and "분기보고서" not in report_nm
    ):
        return None, None

    # year/month parse
    m = re.search(r"(20\d{2})\.(\d{2})", report_nm)
    year = None
    month = None
    if m:
        year = int(m.group(1))
        month = int(m.group(2))
    else:
        m2 = re.search(r"(20\d{2})", report_nm)
        if m2:
            year = int(m2.group(1))

    # reprt_code
    if "사업보고서" in report_nm:
        reprt = "11011"
    elif "반기보고서" in report_nm:
        reprt = "11012"
    elif "분기보고서" in report_nm:
        if "3분기" in report_nm:
            reprt = "11014"
        elif "1분기" in report_nm:
            reprt = "11013"
        elif month == 3:
            reprt = "11013"
        elif month == 9:
            reprt = "11014"
        else:
            reprt = None
    else:
        reprt = None

    if year is None or reprt is None:
        return None, None
    return year, reprt


def load_announce_map(announce_root: Path) -> Tuple[Dict[Tuple[str, int, str], str], Dict[Tuple[str, int, str], str], Dict[str, str]]:
    """
    Returns:
    - selected_rcept_no_map[(corp_code, year, reprt_code)] = rcept_no
    - version_map[(corp_code, year, reprt_code)] = version string (v1.0...)
    - rcept_dt_map[rcept_no] = rcept_dt
    """
    selected: Dict[Tuple[str, int, str], str] = {}
    version: Dict[Tuple[str, int, str], str] = {}
    rcept_dt_map: Dict[str, str] = {}

    groups: Dict[Tuple[str, int, str], List[dict]] = defaultdict(list)

    for ydir in sorted(announce_root.glob("20*")):
        if not ydir.is_dir():
            continue
        for jf in sorted(ydir.glob("list_*.json")):
            try:
                data = json.loads(jf.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            items = data.get("list") or []
            for it in items:
                corp = it.get("corp_code")
                rcept_no = it.get("rcept_no")
                rcept_dt = it.get("rcept_dt")
                report_nm = it.get("report_nm") or ""
                if not corp or not rcept_no:
                    continue
                year, reprt = parse_report_nm(report_nm)
                if year is None or reprt is None:
                    continue
                is_rev = ("정정" in report_nm) or ("첨부추가" in report_nm)
                key = (corp.zfill(8), int(year), reprt)
                groups[key].append(
                    {
                        "rcept_no": str(rcept_no),
                        "rcept_dt": str(rcept_dt or ""),
                        "report_nm": report_nm,
                        "is_rev": bool(is_rev),
                    }
                )
                if rcept_no and rcept_dt:
                    rcept_dt_map[str(rcept_no)] = str(rcept_dt)

    for key, lst in groups.items():
        # version index by rcept_dt ascending
        lst_sorted = sorted(lst, key=lambda x: (x.get("rcept_dt") or "", x.get("rcept_no") or ""))
        version_map = {x["rcept_no"]: f"v{idx+1}.0" for idx, x in enumerate(lst_sorted)}

        # selection: prefer revision, then latest rcept_dt
        revs = [x for x in lst if x.get("is_rev")]
        cand = revs if revs else lst
        cand_sorted = sorted(cand, key=lambda x: (x.get("rcept_dt") or "", x.get("rcept_no") or ""), reverse=True)
        best = cand_sorted[0]
        selected[key] = best["rcept_no"]
        version[key] = version_map.get(best["rcept_no"], "v1.0")

    return selected, version, rcept_dt_map


# -----------------------------
# Mapping logic
# -----------------------------

@dataclass
class MapEntry:
    col: str
    account_ids: List[str]
    name_pattern: Optional[re.Pattern] = None
    sj_divs: Optional[set] = None
    source: str = ""
    combine: str = "max"  # "max" or "sum"
    abs_value: bool = False
    prefer_ids: Optional[List[str]] = None


def sanitize_col(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z_]+", "_", name)
    s = re.sub(r"_+", "_", s).strip("_")
    return s


def parse_col_list(text: str) -> set:
    return {c.strip() for c in text.split(",") if c.strip()}


def load_v8_mapping(v8_path: Path) -> Tuple[Dict[str, List[str]], Dict[str, List[str]], set, List[str]]:
    spec = importlib.util.spec_from_file_location("build_49column_dart_bulk", v8_path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)  # type: ignore
    column_code_map = getattr(module, "COLUMN_CODE_MAP")
    col_group_pref = getattr(module, "COL_GROUP_PREF")
    sign_flip_cols = set(getattr(module, "SIGN_FLIP_COLS", set()))
    v49_cols = list(getattr(module, "V49_COLS"))
    return column_code_map, col_group_pref, sign_flip_cols, v49_cols


def build_core_mapping(column_code_map: Dict[str, List[str]], col_group_pref: Dict[str, List[str]]) -> Dict[str, MapEntry]:
    # v8 col_id -> v49 column
    v8_to_v49 = {
        "is_revenue": "30_revenue",
        "is_cost_of_sales": "31_cost_of_sales",
        "is_sga": "32_sga_expenses",
        "is_operating_income": "33_op_income",
        "is_net_income_parent": "34_net_income_parent",
        "is_eps": "35_eps_reported",
        "bs_assets": "36_total_assets",
        "bs_current_assets": "37_current_assets",
        "bs_liabilities": "38_total_liabilities",
        "bs_current_liabilities": "39_current_liabilities",
        "bs_equity": "40_total_equity",
        "bs_equity_parent": "41_equity_parent",
        "bs_retained_earnings": "42_retained_earnings",
        "bs_total_debt": "43_total_debt",
        "cf_operating": "44_cash_flow_op",
        "cf_investing": "45_cash_flow_inv",
        "cf_financing": "46_cash_flow_fin",
        "cf_capex": "47_capex",
        "cf_dividends_paid": "48_cf_dividends_paid",
        "is_depreciation": "49_depreciation",
    }

    # account_nm fallback patterns (from collect_v49_financia_v4l.py)
    patterns = {
        "30_revenue": re.compile(r"매출|영업수익|매출액|매출수익|순매출|매출총액|이자수익|보험수익|수수료수익", re.I),
        "31_cost_of_sales": re.compile(r"매출원가|용역원가|서비스원가|매출비용|영업원가", re.I),
        "32_sga_expenses": re.compile(r"판매비|판관비|판매관리비|영업비용|일반관리비", re.I),
        "33_op_income": re.compile(r"영업이익|OperatingIncome|Operating profit|OperatingIncomeLoss", re.I),
        "34_net_income_parent": re.compile(r"지배|Owners of parent|Profit.*parent|귀속", re.I),
        "35_eps_reported": re.compile(r"주당순이익|기본주당순이익|주당이익|EPS|EarningsPerShare", re.I),
        "36_total_assets": re.compile(r"자산총계|Assets", re.I),
        "37_current_assets": re.compile(r"유동자산|Current assets", re.I),
        "38_total_liabilities": re.compile(r"부채총계|Liabilities", re.I),
        "39_current_liabilities": re.compile(r"유동부채|Current liabilities", re.I),
        "40_total_equity": re.compile(r"자본총계|Equity", re.I),
        "41_equity_parent": re.compile(r"지배|소유주|Owners of parent", re.I),
        "42_retained_earnings": re.compile(r"이익잉여금|Retained earnings", re.I),
        "43_total_debt": re.compile(r"차입|사채|Borrowings|Bonds", re.I),
        "44_cash_flow_op": re.compile(r"영업활동", re.I),
        "45_cash_flow_inv": re.compile(r"투자활동", re.I),
        "46_cash_flow_fin": re.compile(r"재무활동", re.I),
        "47_capex": re.compile(r"유형자산.*취득|Purchase.*Property|무형자산.*취득|Purchase.*Intangible", re.I),
        "48_cf_dividends_paid": re.compile(
            r"(배당.*(지급|분배)|배당(?!.*(수취|수입|수익))|Dividends?Paid)", re.I
        ),
        "49_depreciation": re.compile(r"감가상각|상각", re.I),
    }

    core: Dict[str, MapEntry] = {}
    for v8_id, v49_col in v8_to_v49.items():
        ids = column_code_map.get(v8_id, [])
        sj = set(col_group_pref.get(v8_id, []))
        core[v49_col] = MapEntry(
            col=v49_col,
            account_ids=ids,
            name_pattern=patterns.get(v49_col),
            sj_divs=sj if sj else None,
            source="core",
        )
    # MASTER_SPEC: total_debt prefers total line if present, else sum components
    if "43_total_debt" in core:
        core["43_total_debt"].combine = "sum"
        core["43_total_debt"].abs_value = True
        core["43_total_debt"].prefer_ids = [
            "ifrs-full_Borrowings",
            "ifrs_Borrowings",
            "Borrowings",
            "dart_Borrowings",
        ]
    if "34_net_income_parent" in core:
        core["34_net_income_parent"].prefer_ids = [
            "ifrs_ProfitLossAttributableToOwnersOfParent",
            "ifrs-full_ProfitLossAttributableToOwnersOfParent",
            "ProfitLossAttributableToOwnersOfParent",
        ]
        extra_ids = ["ifrs_ProfitLoss", "ifrs-full_ProfitLoss", "ProfitLoss"]
        core["34_net_income_parent"].account_ids = list(
            dict.fromkeys(core["34_net_income_parent"].account_ids + extra_ids)
        )
        if core["34_net_income_parent"].sj_divs is None:
            core["34_net_income_parent"].sj_divs = set()
        core["34_net_income_parent"].sj_divs = set(core["34_net_income_parent"].sj_divs) | {"SCE"}
    # MASTER_SPEC: capex is sum of PPE + intangible purchases
    if "47_capex" in core:
        core["47_capex"].combine = "sum"
        core["47_capex"].abs_value = True
    return core


def build_fixed_patterns() -> List[Tuple[str, List[str]]]:
    """Return (concept, regex patterns) list for fixed 25 accounts."""
    return [
        ("rd_expense", [r"연구개발", r"R&D", r"Research and Development", r"OrdinaryDevelopment"]),
        ("treasury_stock", [r"자기주식", r"Treasury"]),
        ("interest_expense", [r"이자비용", r"금융원가", r"Interest expense", r"Finance costs"]),
        ("interest_income", [r"이자수익", r"금융수익", r"Interest income", r"Finance income"]),
        ("bad_debt", [r"대손", r"Bad debt", r"Impairment.*Receivables"]),
        ("income_tax", [r"법인세", r"Income tax"]),
        ("goodwill", [r"영업권", r"Goodwill"]),
        ("advertising", [r"광고", r"선전", r"Advertising"]),
        ("rent", [r"임차", r"Lease", r"Rent"]),
        ("fx_gain_loss", [r"외환", r"환율", r"Foreign exchange"]),
        ("inventories", [r"재고자산", r"Inventories"]),
        ("trade_receivables", [r"매출채권", r"Trade.*Receivables", r"Receivables"]),
        ("trade_payables", [r"매입채무", r"Trade.*Payables", r"Payables"]),
        ("intangible_assets", [r"무형자산", r"Intangible"]),
        ("property_plant_equipment", [r"유형자산", r"Property.*Plant"]),
        ("cash_equivalents", [r"현금및현금성", r"Cash.*Equivalents"]),
        ("investment_property", [r"투자부동산", r"Investment property"]),
        ("other_income", [r"기타수익", r"Other income"]),
        ("other_expense", [r"기타비용", r"Other expense"]),
        ("noncurrent_assets", [r"비유동자산", r"Noncurrent assets"]),
        ("noncurrent_liabilities", [r"비유동부채", r"Noncurrent liabilities"]),
        ("current_debt", [r"단기차입", r"ShorttermBorrowings", r"CurrentBorrowings"]),
        ("longterm_debt", [r"장기차입", r"LongtermBorrowings", r"NoncurrentBorrowings"]),
        ("rd_capitalized", [r"개발비", r"Development costs"]),
        ("provision", [r"충당부채", r"Provisions"]),
    ]


def match_account_ids(id_to_name: Dict[str, str], patterns: List[str]) -> List[str]:
    pats = [re.compile(p, re.I) for p in patterns]
    matched = []
    for aid, nm in id_to_name.items():
        for pat in pats:
            if pat.search(aid) or pat.search(nm):
                matched.append(aid)
                break
    return sorted(list(set(matched)))


def build_alpha_mappings(
    id_freq: Counter,
    id_to_name: Dict[str, str],
    core_ids: set,
    fixed_count: int = 25,
    auto_count: int = 25,
) -> Tuple[List[MapEntry], List[str]]:
    fixed_patterns = build_fixed_patterns()
    if fixed_count > len(fixed_patterns):
        raise RuntimeError(f"fixed_count {fixed_count} exceeds available patterns {len(fixed_patterns)}")
    fixed_entries: List[MapEntry] = []
    used_ids = set(core_ids)

    # fixed 25
    for concept, patterns in fixed_patterns[:fixed_count]:
        ids = match_account_ids(id_to_name, patterns)
        used_ids.update(ids)
        fixed_entries.append(
            MapEntry(
                col=concept,
                account_ids=ids,
                name_pattern=re.compile("|".join(patterns), re.I) if patterns else None,
                sj_divs=None,
                source="fixed",
            )
        )

    # auto top 25 by frequency (exclude core/fixed ids)
    # deterministic ordering: count desc, then account_id asc
    auto_sorted = sorted(id_freq.items(), key=lambda x: (-x[1], x[0]))
    auto_ids = [aid for aid, _ in auto_sorted if aid not in used_ids]
    auto_ids = auto_ids[:auto_count]

    auto_entries: List[MapEntry] = []
    for aid in auto_ids:
        col = f"auto_{sanitize_col(aid)}"
        auto_entries.append(MapEntry(col=col, account_ids=[aid], name_pattern=None, sj_divs=None, source="auto"))

    if len(auto_entries) < auto_count:
        # pad with empty placeholders to keep fixed 150 columns
        for i in range(auto_count - len(auto_entries)):
            col = f"auto_pad_{i+1}"
            auto_entries.append(MapEntry(col=col, account_ids=[], name_pattern=None, sj_divs=None, source="auto"))

    return fixed_entries + auto_entries, auto_ids


# -----------------------------
# Main conversion
# -----------------------------

def choose_best_row(df: pd.DataFrame) -> pd.DataFrame:
    """Reduce to one row per account_id using max abs(value)."""
    df = df[df["value"].notna()].copy()
    # keep rows without account_id by falling back to account_nm
    df["account_id_norm"] = df["account_id"].astype(str)
    mask_missing = df["account_id"].isna() | (df["account_id"].astype(str).str.strip() == "")
    df.loc[mask_missing, "account_id_norm"] = "nm::" + df["account_nm"].astype(str)
    df = df[df["account_id_norm"].notna() & (df["account_id_norm"].astype(str).str.strip() != "nm::")].copy()
    if df.empty:
        return df
    df["abs_value"] = df["value"].abs()
    idx = df.groupby(["account_id_norm", "sj_div"], sort=False)["abs_value"].idxmax()
    return df.loc[idx].drop(columns=["abs_value", "account_id_norm"])


def pick_metric(df_best: pd.DataFrame, entry: MapEntry) -> Tuple[Optional[float], Optional[float], Optional[float], set]:
    if df_best is None or df_best.empty:
        return (np.nan, np.nan, np.nan, set())

    cand = df_best
    if entry.sj_divs:
        cand = cand[cand["sj_div"].isin(entry.sj_divs)]
    if cand.empty:
        return (np.nan, np.nan, np.nan, set())

    def select_ids(ids: Optional[List[str]]) -> pd.DataFrame:
        if not ids:
            return cand.iloc[0:0]
        return cand[cand["account_id"].isin(ids)]

    used_prefer = False
    sub = cand.iloc[0:0]
    if entry.prefer_ids:
        sub_pref = select_ids(entry.prefer_ids)
        if not sub_pref.empty:
            sub = sub_pref
            used_prefer = True

    if sub.empty and entry.account_ids:
        sub = select_ids(entry.account_ids)

    if sub.empty and entry.name_pattern is not None:
        cand_nm = cand
        if entry.source == "fixed":
            aid = cand["account_id"].astype(str)
            nm_mask = (
                aid.isna()
                | (aid.str.strip() == "")
                | aid.str.contains("표준계정코드 미사용", na=False)
            )
            cand_nm = cand[nm_mask]
        sub = cand_nm[cand_nm["account_nm"].astype(str).str.contains(entry.name_pattern, na=False)]

    if sub.empty:
        return (np.nan, np.nan, np.nan, set())

    if entry.combine == "sum" and not used_prefer:
        vals = sub["value"]
        prev_vals = sub["frmtrm_value"]
        prev2_vals = sub["bfefrm_value"]
        if entry.abs_value:
            vals = vals.abs()
            prev_vals = prev_vals.abs()
            prev2_vals = prev2_vals.abs()
        value = vals.sum(min_count=1)
        prev = prev_vals.sum(min_count=1)
        prev2 = prev2_vals.sum(min_count=1)
        used_ids = set(sub["account_id"].dropna().astype(str))
        return (value, prev, prev2, used_ids)

    # pick max abs value
    sub = sub.copy()
    sub["abs_value"] = sub["value"].abs()
    row = sub.loc[sub["abs_value"].idxmax()]
    used_ids = set([str(row.get("account_id"))]) if row.get("account_id") else set()
    return (row.get("value"), row.get("frmtrm_value"), row.get("bfefrm_value"), used_ids)


def safe_growth(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if cur is None or prev is None or pd.isna(cur) or pd.isna(prev):
        return np.nan
    if prev == 0:
        return np.nan
    return (cur - prev) / abs(prev)


def safe_div(num: Optional[float], den: Optional[float]) -> Optional[float]:
    if num is None or den is None or pd.isna(num) or pd.isna(den):
        return np.nan
    if den == 0:
        return np.nan
    return num / den


def build_output_columns(alpha_entries: List[MapEntry], v49_cols: List[str]) -> Tuple[List[str], List[str], List[str], List[str]]:
    # base v49 columns (22~49)
    if not v49_cols or len(v49_cols) < 28:
        raise RuntimeError("V49_COLS from v8 is missing or invalid.")

    # alpha columns numbering 50-99
    alpha_cols = []
    num = 50
    for e in alpha_entries:
        alpha_cols.append(f"{num}_{sanitize_col(e.col)}")
        num += 1
    # ensure 50 columns
    if len(alpha_cols) != 50:
        raise RuntimeError(f"alpha columns must be 50, got {len(alpha_cols)}")

    # growth columns for 30~49 (20 cols)
    base_metrics = v49_cols[8:28]
    yoy_cols = []
    num = 100
    for col in base_metrics:
        name = col.split("_", 1)[1]
        yoy_cols.append(f"{num}_yoy_{name}")
        num += 1

    num = 120
    yoy2_cols = []
    for col in base_metrics:
        name = col.split("_", 1)[1]
        yoy2_cols.append(f"{num}_yoy2_{name}")
        num += 1

    # ratio columns 140-150 (11)
    ratio_cols = [
        "140_debt_ratio",  # total_liabilities / total_assets
        "141_current_ratio",  # current_assets / current_liabilities
        "142_equity_ratio",  # total_equity / total_assets
        "143_roe",  # net_income_parent / equity_parent
        "144_roa",  # net_income_parent / total_assets
        "145_op_margin",  # op_income / revenue
        "146_net_margin",  # net_income_parent / revenue
        "147_cf_to_income",  # cash_flow_op / net_income_parent
        "148_debt_to_equity",  # total_liabilities / total_equity
        "149_capex_to_assets",  # capex / total_assets
        "150_cf_op_to_revenue",  # cash_flow_op / revenue
    ]

    out_cols = v49_cols + alpha_cols + yoy_cols + yoy2_cols + ratio_cols
    return out_cols, v49_cols, alpha_cols, ratio_cols


def _col_prefix_num(name: str) -> int:
    m = re.match(r"^(\d+)_", str(name))
    return int(m.group(1)) if m else 9999


def build_output_columns_with_alpha(v49_cols: List[str], alpha_cols: List[str]) -> Tuple[List[str], List[str], List[str], List[str]]:
    if not v49_cols or len(v49_cols) < 28:
        raise RuntimeError("V49_COLS from v8 is missing or invalid.")
    if len(alpha_cols) != 50:
        raise RuntimeError(f"alpha columns must be 50, got {len(alpha_cols)}")

    base_metrics = v49_cols[8:28]
    yoy_cols = []
    num = 100
    for col in base_metrics:
        name = col.split("_", 1)[1]
        yoy_cols.append(f"{num}_yoy_{name}")
        num += 1

    num = 120
    yoy2_cols = []
    for col in base_metrics:
        name = col.split("_", 1)[1]
        yoy2_cols.append(f"{num}_yoy2_{name}")
        num += 1

    ratio_cols = [
        "140_debt_ratio",
        "141_current_ratio",
        "142_equity_ratio",
        "143_roe",
        "144_roa",
        "145_op_margin",
        "146_net_margin",
        "147_cf_to_income",
        "148_debt_to_equity",
        "149_capex_to_assets",
        "150_cf_op_to_revenue",
    ]

    out_cols = v49_cols + alpha_cols + yoy_cols + yoy2_cols + ratio_cols
    return out_cols, v49_cols, alpha_cols, ratio_cols


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date\dart_bulk_merged\4_MERGED_FINAL_re\data")
    ap.add_argument("--output", default=r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date\dart_bulk_merged\WIDE_V49_merged_v4")
    ap.add_argument("--announce", default=r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date\sle_raw\announce")
    ap.add_argument("--v8", default=r"G:\autostockG\MODELENGINE\RAW\raw_sle\build_49column_dart_bulk.py")
    ap.add_argument("--auto_count", type=int, default=25)
    ap.add_argument("--fixed_count", type=int, default=25)
    ap.add_argument("--start", default="", help="Start from quarter name like 2017_1Q")
    ap.add_argument("--only", default="", help="Comma-separated quarter names to process")
    ap.add_argument("--skip_existing", action="store_true", help="Skip output files that already exist and non-empty")
    ap.add_argument(
        "--id_freq_scope",
        choices=["all", "only"],
        default="all",
        help="Scan account_id frequency on all input files or only filtered files.",
    )
    ap.add_argument(
        "--ofs_fallback_cols",
        default="48_cf_dividends_paid,49_depreciation,43_total_debt,47_capex",
        help="Comma-separated v49 columns to fill from OFS when CFS is missing (default: 48/49/43/47).",
    )
    ap.add_argument(
        "--ofs_fallback_log",
        default="",
        help="Optional TSV log path for OFS fallback fills.",
    )
    ap.add_argument(
        "--assume_clean",
        action="store_true",
        help="Skip CSV normalization and read input files directly (faster when already normalized).",
    )
    ap.add_argument(
        "--mapping_json",
        default="",
        help="Use fixed/auto mapping from a saved Master_Mapping_Dict.json to keep alpha columns stable.",
    )
    ap.add_argument(
        "--require_rcept",
        action="store_true",
        help="Drop rows that do not resolve rcept_no from announce map.",
    )
    ap.add_argument(
        "--require_announce_date",
        action="store_true",
        help="Drop groups with missing announce_date after rcept_no resolution.",
    )
    ap.add_argument(
        "--drop_non_krw",
        action="store_true",
        help="Drop groups that contain non-KRW currency values.",
    )
    args = ap.parse_args()

    if args.fixed_count + args.auto_count != 50:
        raise SystemExit("fixed_count + auto_count must equal 50 (alpha 50 columns).")

    input_dir = Path(args.input)
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = output_dir / "_tmp_clean"
    ofs_fallback_cols = parse_col_list(args.ofs_fallback_cols)
    ofs_fallback_log = Path(args.ofs_fallback_log) if args.ofs_fallback_log else None
    ofs_log_f = None
    ofs_writer = None
    if ofs_fallback_log:
        ofs_fallback_log.parent.mkdir(parents=True, exist_ok=True)
        ofs_log_f = ofs_fallback_log.open("w", encoding="utf-8-sig", newline="")
        ofs_writer = csv.writer(ofs_log_f, delimiter="\t")
        ofs_writer.writerow(["corp_code", "bsns_year", "reprt_code", "stock_code", "col", "fs_div", "value", "reason"])

    # Load v8 mapping
    column_code_map, col_group_pref, sign_flip_cols, v49_cols = load_v8_mapping(Path(args.v8))
    col_id_to_v49 = {
        "bs_total_debt": "43_total_debt",
        "cf_capex": "47_capex",
        "cf_dividends_paid": "48_cf_dividends_paid",
        "is_depreciation": "49_depreciation",
    }
    sign_flip_v49 = {col_id_to_v49[c] for c in sign_flip_cols if c in col_id_to_v49}

    # Scan account_id frequency (skip when mapping_json is provided)
    all_files = sorted(input_dir.glob("Data_v49_*.csv"))
    if not all_files:
        print(f"[Error] input files not found in {input_dir}")
        return 1

    files = all_files
    if args.only:
        only_set = {s.strip() for s in args.only.split(",") if s.strip()}
        files = [f for f in files if f.stem.replace("Data_v49_", "") in only_set]
    if args.start:
        files = [f for f in files if f.stem.replace("Data_v49_", "") >= args.start]

    id_freq: Counter = Counter()
    id_to_name: Dict[str, str] = {}
    if not args.mapping_json:
        scan_files = all_files if args.id_freq_scope == "all" else files
        for f in scan_files:
            base_len = len(BASE_COLS)
            append_bfefrm = True
            src_header = read_v49_header(f)
            with f.open("r", encoding="utf-8", errors="replace", newline="") as fin:
                reader = csv.reader(fin)
                next(reader, None)
                for row in reader:
                    norm = normalize_row(row, base_len, append_bfefrm, strict=False, header=src_header)
                    if len(norm) <= 12:
                        continue
                    aid = norm[11]
                    nm = norm[12]
                    if not isinstance(aid, str) or not aid:
                        continue
                    id_freq[aid] += 1
                    if aid not in id_to_name and isinstance(nm, str) and nm:
                        id_to_name[aid] = nm

    # Core mapping
    core_map = build_core_mapping(column_code_map, col_group_pref)
    core_ids = set()
    for m in core_map.values():
        core_ids.update(m.account_ids)

    # Alpha mapping (fixed + auto)
    mapping_log = None
    if args.mapping_json:
        mapping = json.loads(Path(args.mapping_json).read_text(encoding="utf-8"))
        fixed_map = _augment_fixed_map(mapping.get("fixed", {}))
        auto_map = mapping.get("auto", {})

        fixed_patterns = {k: v for k, v in build_fixed_patterns()}
        fixed_pattern_map = {
            k: re.compile("|".join(v), re.I) for k, v in fixed_patterns.items() if v
        }

        alpha_cols = sorted(fixed_map.keys(), key=_col_prefix_num) + sorted(auto_map.keys(), key=_col_prefix_num)
        if len(alpha_cols) != 50:
            raise RuntimeError(f"mapping_json alpha columns must be 50, got {len(alpha_cols)}")

        alpha_entries = []
        for col in alpha_cols:
            if col in fixed_map:
                ids = fixed_map.get(col, [])
                concept = col.split("_", 1)[1] if "_" in col else col
                pat = fixed_pattern_map.get(concept)
                alpha_entries.append(
                    MapEntry(col=col, account_ids=ids, name_pattern=pat, sj_divs=None, source="fixed")
                )
            else:
                ids = auto_map.get(col, [])
                alpha_entries.append(MapEntry(col=col, account_ids=ids, name_pattern=None, sj_divs=None, source="auto"))

        # Build output columns with fixed alpha names
        out_cols, v49_cols, alpha_cols, ratio_cols = build_output_columns_with_alpha(v49_cols, alpha_cols)
        mapping_log = {"core": {k: v.account_ids for k, v in core_map.items()}, "fixed": fixed_map, "auto": auto_map}
    else:
        alpha_entries, auto_ids = build_alpha_mappings(id_freq, id_to_name, core_ids, args.fixed_count, args.auto_count)
        out_cols, v49_cols, alpha_cols, ratio_cols = build_output_columns(alpha_entries, v49_cols)

    # Mapping log (use final output column names)
    if mapping_log is None:
        alpha_map_fixed = {}
        alpha_map_auto = {}
        for idx, entry in enumerate(alpha_entries):
            colname = alpha_cols[idx]
            if entry.source == "fixed":
                alpha_map_fixed[colname] = entry.account_ids
            else:
                alpha_map_auto[colname] = entry.account_ids

        mapping_log = {
            "core": {k: v.account_ids for k, v in core_map.items()},
            "fixed": alpha_map_fixed,
            "auto": alpha_map_auto,
        }
    (output_dir / "Master_Mapping_Dict.json").write_text(
        json.dumps(mapping_log, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "Mapping_Log.json").write_text(
        json.dumps(mapping_log, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    mapping_id_set = set()
    for e in core_map.values():
        mapping_id_set.update(e.account_ids)
    for e in alpha_entries:
        mapping_id_set.update(e.account_ids)

    # Announce map
    sel_rcept_map, version_map, rcept_dt_map = load_announce_map(Path(args.announce))

    # Process each quarter (filtered if requested)

    for f in files:
        qname = f.stem.replace("Data_v49_", "")
        print(f"[Start] {qname}")

        if args.assume_clean:
            df = pd.read_csv(f, dtype=str, engine="python")
        else:
            df = read_v49_csv(f, strict=True, tmp_dir=tmp_dir)
        # ensure required cols
        for col in [
            "collect_method",
            "thstrm_add_amount",
            "frmtrm_amount",
            "bfefrmtrm_amount",
            "account_detail",
            "frmtrm_nm",
            "frmtrm_q_nm",
            "frmtrm_q_amount",
            "frmtrm_add_amount",
            "bfefrmtrm_nm",
            "bfefrmtrm_amount",
            "currency",
        ]:
            if col not in df.columns:
                df[col] = ""

        # derive fs_div
        df["fs_div"] = df["collect_method"].apply(extract_fs_div)

        # numeric values
        flow_mask = df["sj_div"].isin(FLOW_SJ)
        use_add = _use_add_amount(df["thstrm_add_amount"])
        df["value_raw"] = np.where(flow_mask & use_add, df["thstrm_add_amount"], df["thstrm_amount"])
        df["value"] = _to_num_series(df["value_raw"])
        frm_use_add = _use_add_amount(df["frmtrm_add_amount"])
        df["frmtrm_value_raw"] = np.where(flow_mask & frm_use_add, df["frmtrm_add_amount"], df["frmtrm_amount"])
        df["frmtrm_value"] = _to_num_series(df["frmtrm_value_raw"])
        df["bfefrm_value"] = _to_num_series(df["bfefrmtrm_amount"])

        # normalize ids
        df["corp_code"] = df["corp_code"].astype(str).str.zfill(8)
        df["my_stock_code"] = df["my_stock_code"].astype(str).str.zfill(6)

        # key
        df["key"] = df["corp_code"].astype(str) + "|" + df["bsns_year"].astype(str) + "|" + df["reprt_code"].astype(str)

        # rcept_no selection by announce map
        df["rcept_no"] = df["rcept_no"].astype(str).replace({"nan": "", "None": ""})
        sel_series = df["key"].map(sel_rcept_map).fillna("")
        df["rcept_no"] = np.where(sel_series != "", sel_series, df["rcept_no"])
        # keep only selected rcept_no when announce map exists
        sel_mask = sel_series != ""
        df = df[~sel_mask | (df["rcept_no"] == sel_series)]
        if args.require_rcept:
            df = df[df["rcept_no"].astype(str).str.strip().ne("")]

        # fs_div filter (keep both for fallback)
        df = df[df["fs_div"].isin(["CFS", "OFS"])]

        # group processing
        out_path = output_dir / f"{qname}_merged_v4.csv"
        if args.skip_existing and out_path.exists() and out_path.stat().st_size > 0:
            print(f"[Skip] {qname} -> {out_path.name} (exists)")
            continue
        with out_path.open("w", encoding="utf-8-sig", newline="") as out_f:
            writer = csv.writer(out_f)
            writer.writerow(out_cols + ["rest_accounts_json"])

            grouped = df.groupby(["corp_code", "bsns_year", "reprt_code", "my_stock_code"], sort=False)
            for i, (gkey, g) in enumerate(grouped, 1):
                corp_code, bsns_year, reprt_code, stock_code = gkey

                # currency filter (drop non-KRW if requested)
                if args.drop_non_krw:
                    cur = g["currency"].astype(str).str.upper().str.strip()
                    cur_codes = {c for c in cur if re.match(r"^[A-Z]{3}$", c) and c != "NAN"}
                    if cur_codes and (cur_codes - {"KRW"}):
                        continue

                # determine rcept_no
                rcept_no = g["rcept_no"].dropna().astype(str)
                rcept_no = rcept_no.iloc[0] if not rcept_no.empty else ""

                # announce_date
                announce_date = rcept_no[:8] if rcept_no and len(rcept_no) >= 8 else ""
                if not announce_date and rcept_no in rcept_dt_map:
                    announce_date = rcept_dt_map.get(rcept_no, "")
                if not announce_date:
                    # fallback using announce map
                    amap_key = (corp_code, int(bsns_year), str(reprt_code))
                    sel = sel_rcept_map.get(amap_key)
                    if sel and sel in rcept_dt_map:
                        announce_date = rcept_dt_map.get(sel, "")
                if args.require_announce_date and not announce_date:
                    continue

                # version
                version = version_map.get((corp_code, int(bsns_year), str(reprt_code)), "v1.0")

                # fs_div base selection: CFS first, keep OFS for fallback
                g_cfs = g[g["fs_div"] == "CFS"]
                g_ofs = g[g["fs_div"] == "OFS"]
                g_base = g_cfs if not g_cfs.empty else g_ofs
                fs_div = "CFS" if not g_cfs.empty else ("OFS" if not g_ofs.empty else "")

                # collapse to one row per account_id
                g_best = choose_best_row(g_base)
                g_ofs_best = choose_best_row(g_ofs) if (not g_ofs.empty and not g_cfs.empty) else None

                # build row dict
                row = {c: np.nan for c in out_cols}
                row["22_code"] = str(stock_code).zfill(6)
                row["23_corp_code"] = corp_code
                row["24_bsns_year"] = str(bsns_year)
                row["25_reprt_code"] = str(reprt_code)
                row["26_announce_date"] = announce_date
                row["27_fs_div"] = fs_div
                row["28_rcept_no"] = rcept_no
                row["29_version"] = version

                # core values + keep for growth
                used_ids = set()
                base_vals: Dict[str, Tuple[Optional[float], Optional[float], Optional[float]]] = {}
                for col, entry in core_map.items():
                    v, v_prev, v_prev2, used = pick_metric(g_best, entry)
                    used_ids.update(used)
                    if col in sign_flip_v49:
                        v = abs(v) if v is not None and not pd.isna(v) else v
                        v_prev = abs(v_prev) if v_prev is not None and not pd.isna(v_prev) else v_prev
                        v_prev2 = abs(v_prev2) if v_prev2 is not None and not pd.isna(v_prev2) else v_prev2
                    row[col] = v
                    base_vals[col] = (v, v_prev, v_prev2)

                # OFS fallback for selected columns (only when CFS exists)
                if ofs_fallback_cols and g_ofs_best is not None:
                    for col in ofs_fallback_cols:
                        if col not in core_map:
                            continue
                        cur = row.get(col)
                        if cur is not None and not pd.isna(cur):
                            continue
                        entry = core_map[col]
                        v, v_prev, v_prev2, used = pick_metric(g_ofs_best, entry)
                        if v is None or pd.isna(v):
                            continue
                        if col in sign_flip_v49:
                            v = abs(v)
                            v_prev = abs(v_prev) if v_prev is not None and not pd.isna(v_prev) else v_prev
                            v_prev2 = abs(v_prev2) if v_prev2 is not None and not pd.isna(v_prev2) else v_prev2
                        row[col] = v
                        base_vals[col] = (v, v_prev, v_prev2)
                        used_ids.update(used)
                        if ofs_writer is not None:
                            ofs_writer.writerow(
                                [corp_code, bsns_year, reprt_code, stock_code, col, "OFS", v, "cfs_missing_value"]
                            )

                # alpha values (fixed+auto)
                for idx, entry in enumerate(alpha_entries):
                    colname = out_cols[len(v49_cols) + idx]
                    v, _, _, used = pick_metric(g_best, entry)
                    used_ids.update(used)
                    row[colname] = v

                # YoY/2YoY
                base_metrics = v49_cols[8:28]
                # yoy starts at index after v49 + alpha
                start_idx = len(v49_cols) + len(alpha_entries)
                for j, col in enumerate(base_metrics):
                    cur, prev, prev2 = base_vals.get(col, (np.nan, np.nan, np.nan))
                    row[out_cols[start_idx + j]] = safe_growth(cur, prev)
                start_idx += len(base_metrics)
                for j, col in enumerate(base_metrics):
                    cur, prev, prev2 = base_vals.get(col, (np.nan, np.nan, np.nan))
                    row[out_cols[start_idx + j]] = safe_growth(cur, prev2)

                # ratios (140-150)
                def num(c):
                    v = row.get(c)
                    return v if v is not None else np.nan

                row["140_debt_ratio"] = safe_div(num("38_total_liabilities"), num("36_total_assets"))
                row["141_current_ratio"] = safe_div(num("37_current_assets"), num("39_current_liabilities"))
                row["142_equity_ratio"] = safe_div(num("40_total_equity"), num("36_total_assets"))
                row["143_roe"] = safe_div(num("34_net_income_parent"), num("41_equity_parent"))
                row["144_roa"] = safe_div(num("34_net_income_parent"), num("36_total_assets"))
                row["145_op_margin"] = safe_div(num("33_op_income"), num("30_revenue"))
                row["146_net_margin"] = safe_div(num("34_net_income_parent"), num("30_revenue"))
                row["147_cf_to_income"] = safe_div(num("44_cash_flow_op"), num("34_net_income_parent"))
                row["148_debt_to_equity"] = safe_div(num("38_total_liabilities"), num("40_total_equity"))
                row["149_capex_to_assets"] = safe_div(num("47_capex"), num("36_total_assets"))
                row["150_cf_op_to_revenue"] = safe_div(num("44_cash_flow_op"), num("30_revenue"))

                # rest accounts json
                rest = {}
                excluded_ids = mapping_id_set | used_ids
                for _, r in g_best.iterrows():
                    aid = r.get("account_id")
                    if not aid or aid in excluded_ids:
                        continue
                    val = r.get("value")
                    if val is None or pd.isna(val):
                        continue
                    rest[str(aid)] = float(val)

                rest_json = json.dumps(rest, ensure_ascii=False)

                # write row
                out_row = [row.get(c, np.nan) for c in out_cols] + [rest_json]
                writer.writerow(["" if (x is None or pd.isna(x)) else x for x in out_row])

                if i % 500 == 0:
                    print(f"  processed {i} groups...")

        print(f"[Done] {qname} -> {out_path}")

    if ofs_log_f is not None:
        ofs_log_f.close()

    print("All done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

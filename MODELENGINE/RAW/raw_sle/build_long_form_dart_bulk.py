# -*- coding: utf-8 -*-
"""
Build Data_v49-style long-form CSVs from DART bulk origin files.

Target: selected quarters only (test).
Output: Data_v49_YYYY_Q.csv in output directory.
"""
from __future__ import annotations

import argparse
import csv
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Tuple, Optional

import pandas as pd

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
OUT_HEADER = BASE_COLS + ["bfefrmtrm_nm", "bfefrmtrm_amount"]


def load_corp_map(xml_path: Path) -> Tuple[Dict[str, str], Dict[str, str]]:
    stock_to_corp: Dict[str, str] = {}
    stock_to_name: Dict[str, str] = {}
    root = ET.parse(str(xml_path)).getroot()
    for it in root.findall("list"):
        corp_code = (it.findtext("corp_code") or "").strip()
        stock_code = (it.findtext("stock_code") or "").strip()
        corp_name = (it.findtext("corp_name") or "").strip()
        if not stock_code:
            continue
        stock_code = stock_code.zfill(6)
        stock_to_corp[stock_code] = corp_code.zfill(8)
        if corp_name:
            stock_to_name[stock_code] = corp_name
    return stock_to_corp, stock_to_name


def find_dirs(origin_root: Path, year: int, q_name: str, kind: str) -> List[Path]:
    pattern = f"{year}_{q_name}_{kind}_*"
    return sorted(origin_root.glob(pattern))


def infer_sj_div_from_name(name: str) -> Tuple[str, str]:
    if "재무상태표" in name:
        return "BS", "재무상태표"
    if "현금흐름표" in name:
        return "CF", "현금흐름표"
    if "포괄손익계산서" in name:
        return "CIS", "포괄손익계산서"
    if "손익계산서" in name:
        return "IS", "손익계산서"
    if "자본변동표" in name:
        return "SCE", "자본변동표"
    return "", ""


def find_col(cols: List[str], patterns: List[str], exclude: str | None = None) -> str:
    for pat in patterns:
        for c in cols:
            if pat in c and (exclude is None or exclude not in c):
                return c
    return ""


def pick_amount_cols(cols: List[str], q_name: str) -> Tuple[str, str, str]:
    label_map = {"1Q": "1분기", "2Q": "2분기", "3Q": "3분기", "4Q": "4분기"}
    label = label_map.get(q_name, "")

    if q_name == "1Q":
        cur_patterns = [
            f"당기 {label} 3개월",
            f"당기 {label}누적",
            f"당기 {label} 누적",
            f"당기 {label}",
            "당기",
        ]
        prev_patterns = [
            f"전기 {label} 3개월",
            f"전기 {label}누적",
            f"전기 {label} 누적",
            f"전기 {label}",
            "전기",
        ]
    else:
        cur_patterns = [f"당기 {label}", "당기"]
        prev_patterns = [f"전기 {label}", "전기"]

    cur_col = find_col(cols, cur_patterns, exclude="전전기")
    prev_col = find_col(cols, prev_patterns, exclude="전전기")
    prev2_col = find_col(cols, ["전전기"])
    return cur_col, prev_col, prev2_col


def detect_fs_div(file_name: str) -> str:
    return "CFS" if "연결" in file_name else "OFS"


def reprt_code_for_q(q_name: str) -> str:
    return {"1Q": "11013", "2Q": "11012", "3Q": "11014", "4Q": "11011"}.get(q_name, "")


_ID_LIKE = re.compile(r"^(ifrs|ifrs-full|dart|entity)", re.I)
_KOR = re.compile(r"[가-힣]")


def _score_id_row(row: List[str], base_len: int) -> int:
    return sum(1 for v in row[base_len:] if _ID_LIKE.match(str(v).strip()))


def _score_name_row(row: List[str], base_len: int) -> int:
    return sum(1 for v in row[base_len:] if _KOR.search(str(v)))


def _find_total_idx(comp_names: List[str], comp_codes: List[str]) -> Optional[int]:
    if not comp_names and not comp_codes:
        return None
    keys = ("자본 합계", "자본총계", "Total Equity", "total equity", "Equity Total", "equity total")
    for i, nm in enumerate(comp_names):
        if not nm:
            continue
        for k in keys:
            if k in nm:
                return i
    for i, code in enumerate(comp_codes):
        if not code:
            continue
        c = code.replace("_", "").replace(" ", "").lower()
        if "totalequity" in c or "equitytotal" in c:
            return i
    # fallback: last non-empty component (user directive)
    for i in range(len(comp_names) - 1, -1, -1):
        if comp_names[i]:
            return i
    for i in range(len(comp_codes) - 1, -1, -1):
        if comp_codes[i]:
            return i
    if comp_names:
        return len(comp_names) - 1
    if comp_codes:
        return len(comp_codes) - 1
    return None


def _append_rows(out_path: Path, rows: List[List[str]], header_written: bool) -> bool:
    if not rows:
        return header_written
    with out_path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if not header_written:
            writer.writerow(OUT_HEADER)
            header_written = True
        writer.writerows(rows)
    return header_written


def process_ce_file(
    path: Path,
    out_path: Path,
    year: int,
    q_name: str,
    stock_to_corp: Dict[str, str],
    stock_to_name: Dict[str, str],
    header_written: bool,
    detail_dir: Optional[Path],
) -> bool:
    sj_div, sj_nm = "SCE", "자본변동표"
    fs_div = detect_fs_div(path.name)
    collect_method = f"Bulk_{fs_div}"
    reprt_code = reprt_code_for_q(q_name)

    with path.open("r", encoding="cp949", errors="replace", newline="") as f:
        reader = csv.reader(f, delimiter="\t")
        header = next(reader, None)
        if not header:
            return header_written
        base_len = len(header)
        # read first 6 rows for header metadata
        head_rows = [next(reader, []) for _ in range(6)]

        code_row = max(head_rows, key=lambda r: _score_id_row(r, base_len), default=[])
        name_row = max(head_rows, key=lambda r: _score_name_row(r, base_len), default=[])

        comp_codes = [c.strip() for c in code_row[base_len:]] if code_row else []
        comp_names = [c.strip() for c in name_row[base_len:]] if name_row else []

        max_len = max(len(comp_codes), len(comp_names))
        if len(comp_codes) < max_len:
            comp_codes += [""] * (max_len - len(comp_codes))
        if len(comp_names) < max_len:
            comp_names += [""] * (max_len - len(comp_names))

        total_idx = _find_total_idx(comp_names, comp_codes)
        if total_idx is None:
            return header_written

        # detail writer
        detail_path = None
        detail_header_written = False
        if detail_dir is not None:
            detail_dir.mkdir(parents=True, exist_ok=True)
            detail_path = detail_dir / f"{path.stem}_detail.csv"

        buffer: List[List[str]] = []
        buffer_detail: List[List[str]] = []

        def flush_buffers():
            nonlocal header_written, detail_header_written
            header_written = _append_rows(out_path, buffer, header_written)
            buffer.clear()
            if detail_path is not None and buffer_detail:
                detail_header_written = _append_rows(detail_path, buffer_detail, detail_header_written)
                buffer_detail.clear()

        for row in reader:
            if len(row) < base_len:
                continue
            item_code = str(row[10]).strip()
            item_name = str(row[11]).strip()
            if not item_code and not item_name:
                continue

            stock_code = str(row[1]).strip().strip("[]").zfill(6)
            corp_name = str(row[2]).strip()
            corp_code = stock_to_corp.get(stock_code, "")
            if not corp_name:
                corp_name = stock_to_name.get(stock_code, "")

            # pick total component value
            comp_name = ""
            comp_code = ""
            val = ""
            if base_len + total_idx < len(row):
                val = row[base_len + total_idx]
                comp_name = comp_names[total_idx] if total_idx < len(comp_names) else ""
                comp_code = comp_codes[total_idx] if total_idx < len(comp_codes) else ""
            if not val or not str(val).strip():
                # row-level fallback: last non-empty component in this row
                for j in range(len(comp_names) - 1, -1, -1):
                    if base_len + j >= len(row):
                        continue
                    v = row[base_len + j]
                    if v and str(v).strip():
                        val = v
                        comp_name = comp_names[j] if j < len(comp_names) else ""
                        comp_code = comp_codes[j] if j < len(comp_codes) else ""
                        break

            if val and str(val).strip():
                buffer.append(
                    [
                        stock_code,
                        corp_name,
                        collect_method,
                        str(year),
                        q_name,
                        "",
                        reprt_code,
                        str(year),
                        corp_code,
                        sj_div,
                        sj_nm,
                        item_code,
                        item_name,
                        comp_name or comp_code,
                        "",
                        val,
                        "",
                        "",
                        "",
                        "KRW",
                        " ",
                        "",
                        "",
                        " ",
                        "",
                        "",
                    ]
                )

            if detail_path is not None:
                for j, comp in enumerate(comp_codes):
                    if base_len + j >= len(row):
                        continue
                    v = row[base_len + j]
                    if not v or not str(v).strip():
                        continue
                    cname = comp_names[j] if j < len(comp_names) else ""
                    detail_code = comp or f"col_{j}"
                    detail_name = cname or comp
                    buffer_detail.append(
                        [
                            stock_code,
                            corp_name,
                            collect_method,
                            str(year),
                            q_name,
                            "",
                            reprt_code,
                            str(year),
                            corp_code,
                            sj_div,
                            sj_nm,
                            f"{item_code}::{detail_code}",
                            f"{item_name}|{detail_name}",
                            detail_code,
                            "",
                            v,
                            "",
                            "",
                            "",
                            "KRW",
                            " ",
                            "",
                            "",
                            " ",
                            "",
                            "",
                        ]
                    )

            if len(buffer) >= 5000 or len(buffer_detail) >= 5000:
                flush_buffers()

        flush_buffers()

    return header_written


def process_file(
    path: Path,
    out_path: Path,
    year: int,
    q_name: str,
    stock_to_corp: Dict[str, str],
    stock_to_name: Dict[str, str],
    header_written: bool,
) -> bool:
    sj_div, sj_nm = infer_sj_div_from_name(path.name)
    if not sj_div:
        return header_written

    fs_div = detect_fs_div(path.name)
    collect_method = f"Bulk_{fs_div}"
    reprt_code = reprt_code_for_q(q_name)

    try:
        reader = pd.read_csv(
            path,
            sep="\t",
            encoding="cp949",
            dtype=str,
            chunksize=50000,
            engine="python",
        )
    except Exception:
        return header_written

    for chunk in reader:
        chunk.columns = [str(c).strip() for c in chunk.columns]
        if "종목코드" not in chunk.columns or "항목코드" not in chunk.columns:
            continue
        cur_col, prev_col, prev2_col = pick_amount_cols(list(chunk.columns), q_name)

        # minimal filtering
        chunk["종목코드"] = chunk["종목코드"].astype(str)
        stock_code = chunk["종목코드"].str.replace(r"[\[\]]", "", regex=True).str.strip().str.zfill(6)
        account_id = chunk.get("항목코드", "").astype(str).str.strip()
        account_nm = chunk.get("항목명", "").astype(str).str.strip()
        corp_name = chunk.get("회사명", "").astype(str).str.strip()

        df_out = pd.DataFrame(
            {
                "my_stock_code": stock_code,
                "my_corp_name": corp_name,
                "collect_method": collect_method,
                "target_year": str(year),
                "target_quarter": q_name,
                "rcept_no": "",
                "reprt_code": reprt_code,
                "bsns_year": str(year),
                "corp_code": stock_code.map(stock_to_corp).fillna(""),
                "sj_div": sj_div,
                "sj_nm": sj_nm,
                "account_id": account_id,
                "account_nm": account_nm,
                "account_detail": "",
                "thstrm_nm": cur_col,
                "thstrm_amount": chunk.get(cur_col, "") if cur_col else "",
                "frmtrm_nm": prev_col,
                "frmtrm_amount": chunk.get(prev_col, "") if prev_col else "",
                "ord": "",
                "currency": chunk.get("통화", ""),
                "thstrm_add_amount": " ",
                "frmtrm_q_nm": "",
                "frmtrm_q_amount": "",
                "frmtrm_add_amount": " ",
                "bfefrmtrm_nm": prev2_col,
                "bfefrmtrm_amount": chunk.get(prev2_col, "") if prev2_col else "",
            }
        )

        # fill missing corp_name from corp list
        missing_name = df_out["my_corp_name"].astype(str).str.strip().eq("")
        if missing_name.any():
            df_out.loc[missing_name, "my_corp_name"] = df_out.loc[missing_name, "my_stock_code"].map(stock_to_name).fillna("")

        # drop rows without account_id
        df_out = df_out[df_out["account_id"].astype(str).str.strip().ne("")]

        if df_out.empty:
            continue

        df_out = df_out[OUT_HEADER]

        df_out.to_csv(
            out_path,
            mode="a",
            header=not header_written,
            index=False,
            encoding="utf-8-sig",
        )
        header_written = True

    return header_written


def process_quarter(origin_root: Path, out_dir: Path, year: int, q_name: str, stock_to_corp, stock_to_name, include_ce: bool, ce_detail_dir: Optional[Path]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"Data_v49_{year}_{q_name}.csv"
    if out_path.exists():
        out_path.unlink()

    header_written = False
    kinds = ["BS", "PL", "CF"]
    if include_ce:
        kinds.append("CE")

    for kind in kinds:
        for d in find_dirs(origin_root, year, q_name, kind):
            for p in sorted(d.glob("*.txt")):
                if kind == "CE" and include_ce:
                    header_written = process_ce_file(
                        p,
                        out_path,
                        year,
                        q_name,
                        stock_to_corp,
                        stock_to_name,
                        header_written,
                        ce_detail_dir,
                    )
                else:
                    header_written = process_file(
                        p,
                        out_path,
                        year,
                        q_name,
                        stock_to_corp,
                        stock_to_name,
                        header_written,
                    )

    if not header_written:
        # write empty header
        with out_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(OUT_HEADER)


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--origin", default=r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date\sle_raw\dart_bulk\dart_bulk_origin_15_25year")
    ap.add_argument("--out_dir", default=r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date\long_form_dart_bulk")
    ap.add_argument("--corp_xml", default=r"G:\autostockG\MODELENGINE\RAW\raw_sle\dart_corp_list.xml")
    ap.add_argument("--quarters", default="2016_1Q,2024_4Q")
    ap.add_argument("--include_ce", action="store_true")
    ap.add_argument("--ce_detail_dir", default="", help="Optional CE detail output dir")
    return ap.parse_args()


def main():
    args = parse_args()
    origin_root = Path(args.origin)
    out_dir = Path(args.out_dir)
    corp_xml = Path(args.corp_xml)

    stock_to_corp, stock_to_name = load_corp_map(corp_xml)
    quarters = [q.strip() for q in args.quarters.split(",") if q.strip()]
    ce_detail_dir = Path(args.ce_detail_dir) if args.ce_detail_dir else None
    for q in quarters:
        if "_" not in q:
            continue
        year_s, q_name = q.split("_", 1)
        try:
            year = int(year_s)
        except ValueError:
            continue
        process_quarter(origin_root, out_dir, year, q_name, stock_to_corp, stock_to_name, args.include_ce, ce_detail_dir)
        print(f"[Done] {year}_{q_name} -> {out_dir}")


if __name__ == "__main__":
    main()

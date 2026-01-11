from pathlib import Path
import json
import re
import pandas as pd

# Paths
BASE_DIR = Path(r"G:\autostockG\MODELENGINE\RAW\raw_sle\raw_sle_date")
ANN_DIR = BASE_DIR / "sle_raw" / "announce"
BULK_DIR = BASE_DIR / "sle_raw" / "dart_bulk" / "dart_bulk_create"

# Output files go alongside bulk CSVs
OUT_SUFFIX = "_merge"

# Target quarters to merge announce into
TARGETS = {
    (2016, "1Q"): [2016],
    (2020, "4Q"): [2021],
    (2024, "1Q"): [2024],
}

REPRT_CODE_MAP = {"1Q": "11013", "2Q": "11012", "3Q": "11014", "4Q": "11011"}

# Report name parsing (same intent as merge_announce_v49_pit.py)
PERIOD_RE = re.compile(r"(\d{4})\s*[./-]\s*(\d{1,2})")
QUARTER_RE = re.compile(r"(1|2|3|4)\s*분기|([1-4])\s*Q", re.IGNORECASE)


def clean_report_nm(nm: str) -> str:
    nm = (nm or "").strip()
    nm = re.sub(r"^\[[^\]]+\]", "", nm).strip()
    return nm


def derive_bsns_and_rc(report_nm: str, rcept_dt: str):
    nm = clean_report_nm(report_nm)
    if not nm:
        return None, None
    year = None
    month = None
    m = PERIOD_RE.search(nm)
    if m:
        year = int(m.group(1))
        month = int(m.group(2))

    q = None
    qm = QUARTER_RE.search(nm)
    if qm:
        q = int(qm.group(1) or qm.group(2))

    if "사업보고서" in nm:
        if year is None:
            try:
                year = int((rcept_dt or "")[:4]) - 1
            except Exception:
                year = None
        if year is not None and month == 12:
            return year, "11011"
    if "반기보고서" in nm:
        if year is None:
            try:
                year = int((rcept_dt or "")[:4])
            except Exception:
                year = None
        if year is not None and month == 6:
            return year, "11012"
    if "분기보고서" in nm:
        if q == 1:
            return year, "11013"
        if q == 3:
            return year, "11014"
        if month == 3:
            return year, "11013"
        if month == 9:
            return year, "11014"
        if month == 6:
            return year, "11012"

    # Fallback by calendar-quarter
    if year is not None and month:
        if 1 <= month <= 3:
            return year, "11013"
        if 4 <= month <= 6:
            return year, "11012"
        if 7 <= month <= 9:
            return year, "11014"
        if 10 <= month <= 12:
            return year, "11011"
    return None, None


def load_announce_rows(scan_years):
    rows = []
    for sy in scan_years:
        ydir = ANN_DIR / str(sy)
        if not ydir.exists():
            continue
        for p in sorted(ydir.glob("list_*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            for it in data.get("list") or []:
                report_nm = (it.get("report_nm") or "").strip()
                if not report_nm:
                    continue
                if not any(k in report_nm for k in ("사업보고서", "반기보고서", "분기보고서")):
                    continue
                rcept_no = (it.get("rcept_no") or "").strip()
                rcept_dt = (it.get("rcept_dt") or "").strip()
                corp_code = (it.get("corp_code") or "").strip().zfill(8)
                stock_code = (it.get("stock_code") or "").strip()
                stock_code = stock_code.zfill(6) if stock_code.isdigit() else ""
                if not corp_code or not rcept_no:
                    continue
                bsns_year, reprt_code = derive_bsns_and_rc(report_nm, rcept_dt)
                if bsns_year is None or reprt_code is None:
                    continue
                announce_date = rcept_no[:8] if len(rcept_no) >= 8 else rcept_dt
                rows.append(
                    {
                        "corp_code": corp_code,
                        "stock_code": stock_code,
                        "bsns_year": str(bsns_year),
                        "reprt_code": str(reprt_code),
                        "announce_date": announce_date,
                        "rcept_no": rcept_no,
                    }
                )
    if not rows:
        return pd.DataFrame(
            columns=["corp_code", "stock_code", "bsns_year", "reprt_code", "announce_date", "rcept_no"]
        )
    return pd.DataFrame(rows)


def build_announce_map():
    announce_map = {}
    for (year, q), scan_years in TARGETS.items():
        df = load_announce_rows(scan_years)
        reprt_code = REPRT_CODE_MAP.get(q)
        if df.empty or not reprt_code:
            announce_map[(year, q)] = {"corp": pd.DataFrame(), "stock": pd.DataFrame()}
            continue
        df = df[(df["bsns_year"] == str(year)) & (df["reprt_code"] == reprt_code)].copy()
        if df.empty:
            announce_map[(year, q)] = {"corp": pd.DataFrame(), "stock": pd.DataFrame()}
            continue
        df = df.sort_values(["corp_code", "bsns_year", "reprt_code", "announce_date", "rcept_no"])
        df["version_num"] = df.groupby(["corp_code", "bsns_year", "reprt_code"]).cumcount() + 1
        df["29_version"] = "v" + df["version_num"].astype(str) + ".0"

        latest_corp = (
            df.sort_values(["corp_code", "bsns_year", "reprt_code", "version_num"], ascending=True)
            .groupby(["corp_code", "bsns_year", "reprt_code"], as_index=False)
            .tail(1)
        )
        latest_stock = (
            df[df["stock_code"] != ""]
            .sort_values(["stock_code", "bsns_year", "reprt_code", "announce_date", "rcept_no"], ascending=True)
            .groupby(["stock_code", "bsns_year", "reprt_code"], as_index=False)
            .tail(1)
        )
        announce_map[(year, q)] = {"corp": latest_corp, "stock": latest_stock}
    return announce_map


def zfill_if_digits(series: pd.Series, width: int) -> pd.Series:
    s = series.astype(str)
    is_num = s.str.fullmatch(r"\d+")
    s = s.where(~is_num, s.str.zfill(width))
    return s


def merge_one(qname: str, announce_map):
    year_str, qlabel = qname.split("_")
    key = (int(year_str), qlabel)
    if key not in announce_map:
        print(f"{qname}: no announce map")
        return

    in_path = BULK_DIR / f"{qname}.csv"
    if not in_path.exists():
        print(f"{qname}: missing input {in_path}")
        return

    df = pd.read_csv(in_path, dtype=str)
    df["22_code"] = zfill_if_digits(df["22_code"], 6)
    df["23_corp_code"] = zfill_if_digits(df["23_corp_code"], 8)
    df["24_bsns_year"] = zfill_if_digits(df["24_bsns_year"], 4)
    df["25_reprt_code"] = zfill_if_digits(df["25_reprt_code"], 5)

    pick = announce_map[key]
    corp_df = pick.get("corp", pd.DataFrame())
    stock_df = pick.get("stock", pd.DataFrame())
    if corp_df.empty:
        print(f"{qname}: announce map empty")
        return

    corp_merge = corp_df.rename(
        columns={
            "corp_code": "23_corp_code",
            "bsns_year": "24_bsns_year",
            "reprt_code": "25_reprt_code",
            "announce_date": "26_announce_date",
            "rcept_no": "28_rcept_no",
            "29_version": "29_version",
        }
    )
    merged = df.merge(
        corp_merge[["23_corp_code", "24_bsns_year", "25_reprt_code", "26_announce_date", "28_rcept_no", "29_version"]],
        on=["23_corp_code", "24_bsns_year", "25_reprt_code"],
        how="left",
        suffixes=("", "_ann"),
    )

    for col in ["26_announce_date", "28_rcept_no", "29_version"]:
        ann_col = f"{col}_ann"
        if ann_col in merged.columns:
            merged[col] = merged[col].fillna(merged[ann_col]).replace({"": None})
            merged = merged.drop(columns=[ann_col])

    if not stock_df.empty:
        fallback = stock_df.rename(
            columns={
                "stock_code": "22_code",
                "bsns_year": "24_bsns_year",
                "reprt_code": "25_reprt_code",
                "corp_code": "23_corp_code_ann",
                "announce_date": "26_announce_date_ann",
                "rcept_no": "28_rcept_no_ann",
                "29_version": "29_version_ann",
            }
        )
        merged = merged.merge(
            fallback[
                [
                    "22_code",
                    "24_bsns_year",
                    "25_reprt_code",
                    "23_corp_code_ann",
                    "26_announce_date_ann",
                    "28_rcept_no_ann",
                    "29_version_ann",
                ]
            ],
            on=["22_code", "24_bsns_year", "25_reprt_code"],
            how="left",
        )
        need = merged["26_announce_date"].isna()
        if need.any():
            merged.loc[need, "26_announce_date"] = merged.loc[need, "26_announce_date_ann"]
            merged.loc[need, "28_rcept_no"] = merged.loc[need, "28_rcept_no_ann"]
            merged.loc[need, "29_version"] = merged.loc[need, "29_version_ann"]
            merged.loc[need & merged["23_corp_code_ann"].notna(), "23_corp_code"] = merged.loc[
                need, "23_corp_code_ann"
            ]
        merged = merged.drop(columns=[c for c in merged.columns if c.endswith("_ann")])

    # enforce announce_date from rcept_no
    mask_rn = merged["28_rcept_no"].notna()
    merged.loc[mask_rn, "26_announce_date"] = merged.loc[mask_rn, "28_rcept_no"].astype(str).str[:8]

    merged["22_code"] = zfill_if_digits(merged["22_code"], 6)
    merged["23_corp_code"] = zfill_if_digits(merged["23_corp_code"], 8)
    merged["24_bsns_year"] = zfill_if_digits(merged["24_bsns_year"], 4)
    merged["25_reprt_code"] = zfill_if_digits(merged["25_reprt_code"], 5)
    merged["26_announce_date"] = zfill_if_digits(merged["26_announce_date"], 8)
    merged["28_rcept_no"] = zfill_if_digits(merged["28_rcept_no"], 14)
    merged["29_version"] = merged["29_version"].fillna("").astype(str)

    out_path = BULK_DIR / f"{qname}{OUT_SUFFIX}.csv"
    merged.to_csv(out_path, index=False, encoding="utf-8-sig")

    filled = merged["26_announce_date"].notna().sum() if "26_announce_date" in merged.columns else 0
    total = len(merged)
    print(f"{qname}: saved {out_path.name} (announce_filled={filled}/{total})")


def main():
    announce_map = build_announce_map()
    for year, q in TARGETS.keys():
        merge_one(f"{year}_{q}", announce_map)


if __name__ == "__main__":
    main()

import argparse
import csv
from pathlib import Path
import xml.etree.ElementTree as ET


def load_krx_codes(path: Path) -> set[str]:
    codes: set[str] = set()
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            code = line.strip()
            if not code:
                continue
            if code.isdigit():
                codes.add(code.zfill(6))
                continue
            digits = "".join(ch for ch in code if ch.isdigit())
            if digits:
                codes.add(digits.zfill(6))
    return codes


def iter_dart_corp_list(xml_path: Path):
    context = ET.iterparse(xml_path, events=("end",))
    for event, elem in context:
        if elem.tag != "list":
            continue
        corp_code = (elem.findtext("corp_code") or "").strip()
        corp_name = (elem.findtext("corp_name") or "").strip()
        stock_code = (elem.findtext("stock_code") or "").strip()
        modify_date = (elem.findtext("modify_date") or "").strip()
        yield corp_code, corp_name, stock_code, modify_date
        elem.clear()


def build_intersection(all_codes_txt: Path, dart_xml: Path) -> list[dict[str, str]]:
    krx_codes = load_krx_codes(all_codes_txt)

    best_by_stock: dict[str, tuple[str, str, str]] = {}
    for corp_code, corp_name, stock_code, modify_date in iter_dart_corp_list(dart_xml):
        stock_code = stock_code.strip()
        if not stock_code:
            continue
        if stock_code.isdigit():
            stock_code = stock_code.zfill(6)
        else:
            digits = "".join(ch for ch in stock_code if ch.isdigit())
            if not digits:
                continue
            stock_code = digits.zfill(6)

        if stock_code not in krx_codes:
            continue

        prev = best_by_stock.get(stock_code)
        if prev is None:
            best_by_stock[stock_code] = (corp_code, corp_name, modify_date)
            continue

        prev_corp_code, prev_corp_name, prev_modify_date = prev
        if modify_date and (not prev_modify_date or modify_date > prev_modify_date):
            best_by_stock[stock_code] = (corp_code, corp_name, modify_date)
        else:
            best_by_stock[stock_code] = (prev_corp_code, prev_corp_name, prev_modify_date)

    rows: list[dict[str, str]] = []
    for stock_code in sorted(best_by_stock.keys()):
        corp_code, corp_name, _modify_date = best_by_stock[stock_code]
        rows.append(
            {
                "종목코드(KRX)": stock_code,
                "DART고유번호": corp_code,
                "종목명": corp_name,
            }
        )
    return rows


def write_csv(rows: list[dict[str, str]], output_csv: Path) -> None:
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    with output_csv.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=["종목코드(KRX)", "DART고유번호", "종목명"])
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--all-codes",
        default=str(Path(__file__).resolve().parent / "all_codes.txt"),
    )
    parser.add_argument(
        "--dart-xml",
        default=str(Path(__file__).resolve().parent / "raw_sle" / "dart_corp_list.xml"),
    )
    parser.add_argument(
        "--output",
        default=str(Path(__file__).resolve().parent / "krx_dart_intersection.csv"),
    )
    args = parser.parse_args()

    rows = build_intersection(Path(args.all_codes), Path(args.dart_xml))
    write_csv(rows, Path(args.output))


if __name__ == "__main__":
    main()

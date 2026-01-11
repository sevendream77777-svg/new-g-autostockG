import argparse
from pathlib import Path

import exchange_calendars as xc
import pandas as pd


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate KRX trading day list")
    p.add_argument("--start-date", type=str, required=True, help="YYYYMMDD")
    p.add_argument("--end-date", type=str, required=True, help="YYYYMMDD")
    p.add_argument("--out-path", type=str, required=True)
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cal = xc.get_calendar("XKRX")
    start = pd.Timestamp(args.start_date)
    end = pd.Timestamp(args.end_date)
    sessions = cal.sessions_in_range(start, end)
    out_path = Path(args.out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as handle:
        handle.write("date\n")
        for dt in sessions:
            handle.write(dt.strftime("%Y%m%d"))
            handle.write("\n")
    print(f"[done] trading_days={len(sessions)} -> {out_path}")


if __name__ == "__main__":
    main()

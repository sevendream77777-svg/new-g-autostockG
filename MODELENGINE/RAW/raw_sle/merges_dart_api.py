import csv
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parent / "raw_sle_date" / "dart_bulk_merged"
PASS1_DIRS = sorted((ROOT / "1_PASS1").glob("PASS1_W*"))
PASS2_DIRS = sorted((ROOT / "2_PASS2").glob("PASS2_W*"))

PASS2_RE = ROOT / "3_PASS2_MERGED_re"
MERGED_RE = ROOT / "4_MERGED_FINAL_re"
FINAL_RE = ROOT / "5_MERGED_FINAL_RECOVER_re"

MISSING_LISTS = ROOT / "missing_lists"
RECOVER_DIR = ROOT / "RECOVER_MISSING"

REPRT_TO_Q = {"11013": "1Q", "11012": "2Q", "11014": "3Q", "11011": "4Q"}


def ensure_clean_dir(path: Path):
    if path.exists():
        for child in path.iterdir():
            if child.is_file():
                child.unlink()
            else:
                shutil.rmtree(child)
    path.mkdir(parents=True, exist_ok=True)


def read_header(path: Path):
    with path.open("r", encoding="utf-8-sig", errors="ignore") as f:
        reader = csv.reader(f)
        return next(reader, None) or []


def write_rows(
    in_path: Path,
    out_writer,
    out_header,
    written_codes: set,
    allowed_codes: set = None,
    stats: dict = None,
):
    with in_path.open("r", encoding="utf-8-sig", errors="ignore") as f:
        reader = csv.reader(f)
        in_header = next(reader, None)
        if not in_header:
            return
        try:
            idx_corp = in_header.index("corp_code")
        except ValueError:
            return

        col_map = None
        if in_header != out_header:
            col_map = {c: i for i, c in enumerate(in_header)}

        allowed_in_file = set()
        for row in reader:
            if idx_corp >= len(row):
                continue
            corp = row[idx_corp]
            if not corp:
                continue

            if allowed_codes is not None and corp not in allowed_codes:
                continue

            if corp in allowed_in_file:
                pass
            elif corp in written_codes:
                if stats is not None:
                    stats["overlap"] += 1
                continue
            else:
                written_codes.add(corp)
                allowed_in_file.add(corp)
                if stats is not None:
                    stats["added_codes"] += 1

            if col_map is None:
                out_writer.writerow(row)
            else:
                out_row = [""] * len(out_header)
                for i, col in enumerate(out_header):
                    src_idx = col_map.get(col)
                    if src_idx is not None and src_idx < len(row):
                        out_row[i] = row[src_idx]
                out_writer.writerow(out_row)
            if stats is not None:
                stats["rows"] += 1


def build_quarters():
    quarters = []
    for tsv in sorted(MISSING_LISTS.glob("missing_*.tsv")):
        name = tsv.stem.replace("missing_", "")
        if name == "summary":
            continue
        quarters.append(name)
    return quarters


def build_pass2_success_sets():
    pass2 = {}
    for ckpt in sorted(ROOT.glob("PASS2_W*/checkpoint_status.tsv")):
        with ckpt.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip("\n")
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) < 4:
                    continue
                year, reprt, corp_code, status = parts[0], parts[1], parts[2], parts[3]
                if status != "SUCCESS":
                    continue
                q = REPRT_TO_Q.get(reprt)
                if not q:
                    continue
                key = f"{year}_{q}"
                pass2.setdefault(key, set()).add(corp_code)
    return pass2


def build_pass1_success_sets():
    pass1 = {}
    for ckpt in sorted(ROOT.glob("PASS1_W*/checkpoint_status.tsv")):
        with ckpt.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip("\n")
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) < 4:
                    continue
                year, reprt, corp_code, status = parts[0], parts[1], parts[2], parts[3]
                if status != "SUCCESS":
                    continue
                q = REPRT_TO_Q.get(reprt)
                if not q:
                    continue
                key = f"{year}_{q}"
                pass1.setdefault(key, set()).add(corp_code)
    return pass1


def rebuild_pass2_merged(quarters, pass2_success):
    data_dir = PASS2_RE / "data"
    logs_dir = PASS2_RE / "logs"
    ensure_clean_dir(data_dir)
    ensure_clean_dir(logs_dir)

    log_path = logs_dir / "merge_log.txt"
    with log_path.open("w", encoding="utf-8") as log:
        log.write("quarter\tsuccess_target\twritten_codes\toverlaps\trows\n")
        for q in quarters:
            success_set = pass2_success.get(q, set())
            if not success_set:
                continue

            out_file = data_dir / f"Data_v49_{q}.csv"
            out_header = None

            # choose header from first available file
            for p2 in PASS2_DIRS:
                in_file = p2 / "data" / f"Data_v49_{q}.csv"
                if in_file.exists():
                    out_header = read_header(in_file)
                    break
            if not out_header:
                continue

            written_codes = set()
            stats = {"added_codes": 0, "overlap": 0, "rows": 0}

            with out_file.open("w", encoding="utf-8-sig", newline="") as out_f:
                writer = csv.writer(out_f)
                writer.writerow(out_header)
                for p2 in PASS2_DIRS:
                    in_file = p2 / "data" / f"Data_v49_{q}.csv"
                    if not in_file.exists():
                        continue
                    write_rows(
                        in_file,
                        writer,
                        out_header,
                        written_codes,
                        allowed_codes=success_set,
                        stats=stats,
                    )

            log.write(
                f"{q}\t{len(success_set)}\t{len(written_codes)}\t{stats['overlap']}\t{stats['rows']}\n"
            )


def rebuild_merged_final(quarters):
    data_dir = MERGED_RE / "data"
    logs_dir = MERGED_RE / "logs"
    ensure_clean_dir(data_dir)
    ensure_clean_dir(logs_dir)

    log_path = logs_dir / "merge_log.txt"
    with log_path.open("w", encoding="utf-8") as log:
        log.write("quarter\tpass1\tpass2_added\tpass2_overlap\trows\n")
        for q in quarters:
            out_file = data_dir / f"Data_v49_{q}.csv"

            # choose output header: PASS1 first, then PASS2, then RECOVER
            out_header = None
            for p1 in PASS1_DIRS:
                p1_file = p1 / "data" / f"Data_v49_{q}.csv"
                if p1_file.exists():
                    out_header = read_header(p1_file)
                    break
            if not out_header:
                p2_file = PASS2_RE / "data" / f"Data_v49_{q}.csv"
                if p2_file.exists():
                    out_header = read_header(p2_file)
            if not out_header:
                rec_file = RECOVER_DIR / f"RECOVER_{q}" / f"Data_v49_{q}.csv"
                if rec_file.exists():
                    out_header = read_header(rec_file)
            if not out_header:
                continue

            written_codes = set()
            stats_p1 = {"added_codes": 0, "overlap": 0, "rows": 0}
            stats_p2 = {"added_codes": 0, "overlap": 0, "rows": 0}

            with out_file.open("w", encoding="utf-8-sig", newline="") as out_f:
                writer = csv.writer(out_f)
                writer.writerow(out_header)

                # PASS1 first
                for p1 in PASS1_DIRS:
                    in_file = p1 / "data" / f"Data_v49_{q}.csv"
                    if not in_file.exists():
                        continue
                    write_rows(in_file, writer, out_header, written_codes, stats=stats_p1)

                # PASS2_MERGED_re next
                p2_file = PASS2_RE / "data" / f"Data_v49_{q}.csv"
                if p2_file.exists():
                    write_rows(p2_file, writer, out_header, written_codes, stats=stats_p2)

            log.write(
                f"{q}\t{stats_p1['added_codes']}\t{stats_p2['added_codes']}\t{stats_p2['overlap']}\t"
                f"{stats_p1['rows'] + stats_p2['rows']}\n"
            )


def rebuild_merged_final_with_recover(quarters):
    data_dir = FINAL_RE / "data"
    logs_dir = FINAL_RE / "logs"
    ensure_clean_dir(data_dir)
    ensure_clean_dir(logs_dir)

    log_path = logs_dir / "merge_log.txt"
    with log_path.open("w", encoding="utf-8") as log:
        log.write("quarter\tpass1\tpass2_added\trecover_added\trecover_overlap\trows\n")
        for q in quarters:
            out_file = data_dir / f"Data_v49_{q}.csv"

            # header preference: MERGED_RE if exists
            out_header = None
            m_file = MERGED_RE / "data" / f"Data_v49_{q}.csv"
            if m_file.exists():
                out_header = read_header(m_file)
            if not out_header:
                rec_file = RECOVER_DIR / f"RECOVER_{q}" / f"Data_v49_{q}.csv"
                if rec_file.exists():
                    out_header = read_header(rec_file)
            if not out_header:
                continue

            written_codes = set()
            stats_p1 = {"added_codes": 0, "overlap": 0, "rows": 0}
            stats_p2 = {"added_codes": 0, "overlap": 0, "rows": 0}
            stats_rec = {"added_codes": 0, "overlap": 0, "rows": 0}

            with out_file.open("w", encoding="utf-8-sig", newline="") as out_f:
                writer = csv.writer(out_f)
                writer.writerow(out_header)

                # PASS1
                for p1 in PASS1_DIRS:
                    in_file = p1 / "data" / f"Data_v49_{q}.csv"
                    if not in_file.exists():
                        continue
                    write_rows(in_file, writer, out_header, written_codes, stats=stats_p1)

                # PASS2_MERGED_re
                p2_file = PASS2_RE / "data" / f"Data_v49_{q}.csv"
                if p2_file.exists():
                    write_rows(p2_file, writer, out_header, written_codes, stats=stats_p2)

                # RECOVER
                rec_file = RECOVER_DIR / f"RECOVER_{q}" / f"Data_v49_{q}.csv"
                if rec_file.exists():
                    write_rows(rec_file, writer, out_header, written_codes, stats=stats_rec)

            log.write(
                f"{q}\t{stats_p1['added_codes']}\t{stats_p2['added_codes']}\t"
                f"{stats_rec['added_codes']}\t{stats_rec['overlap']}\t"
                f"{stats_p1['rows'] + stats_p2['rows'] + stats_rec['rows']}\n"
            )


def verify_outputs(quarters, pass1_success, pass2_success):
    out = ROOT / "verify_summary_re.tsv"

    def count_codes_from_file(path: Path):
        codes = set()
        if not path.exists():
            return codes
        with path.open("r", encoding="utf-8-sig", errors="ignore") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if not header:
                return codes
            try:
                idx = header.index("corp_code")
            except ValueError:
                return codes
            for row in reader:
                if idx < len(row):
                    c = row[idx]
                    if c:
                        codes.add(c)
        return codes

    with out.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(
            [
                "quarter",
                "pass1_success",
                "pass2_success",
                "pass2_merged_re",
                "recover_success",
                "merged_final_re",
                "final_recover_re",
            ]
        )
        for q in quarters:
            p1 = pass1_success.get(q, set())
            p2 = pass2_success.get(q, set())
            p2_re = count_codes_from_file(PASS2_RE / "data" / f"Data_v49_{q}.csv")
            rec = count_codes_from_file(RECOVER_DIR / f"RECOVER_{q}" / f"Data_v49_{q}.csv")
            merged = count_codes_from_file(MERGED_RE / "data" / f"Data_v49_{q}.csv")
            final = count_codes_from_file(FINAL_RE / "data" / f"Data_v49_{q}.csv")
            w.writerow([q, len(p1), len(p2), len(p2_re), len(rec), len(merged), len(final)])
    return out


def main():
    quarters = build_quarters()
    pass2_success = build_pass2_success_sets()
    pass1_success = build_pass1_success_sets()

    rebuild_pass2_merged(quarters, pass2_success)
    rebuild_merged_final(quarters)
    rebuild_merged_final_with_recover(quarters)

    out = verify_outputs(quarters, pass1_success, pass2_success)
    print("done")
    print("verify:", out)
    print("pass2_merged_re:", PASS2_RE)
    print("merged_final_re:", MERGED_RE)
    print("final_recover_re:", FINAL_RE)


if __name__ == "__main__":
    main()

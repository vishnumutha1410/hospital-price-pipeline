"""hpp command line.

  hpp hospitals   CMS hospital list for the region
  hpp discover    read each system's cms-hpt.txt and list the price files
  hpp coverage    which CMS hospitals have a price file
  hpp profile     peek at each file's layout (JSON, CSV tall/wide, version)
  hpp parse       turn price files into one price table (Parquet), from the hospital's URL
  hpp curate      same, but raw files in S3 -> curated Parquet in S3 (what the cloud runs)
  hpp report      combine the quality reports and list duplicate files
  hpp ingest      stream the price files to S3 (--sample-mb / --limit for testing)
  hpp payers      clean payer names: extract, map (rules + LLM), eval
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

from hpp import cms_hospitals
from hpp.config import ROOT, load_settings, load_systems
from hpp.discover import discover

DATA = ROOT / "data"


def cmd_hospitals(args, settings, cfg) -> int:
    rows = cms_hospitals.fetch_state(cfg["state"])
    region = cms_hospitals.in_region(rows, cfg["counties"])
    out = DATA / "reference" / f"cms_hospitals_{cfg['region']}.csv"
    cms_hospitals.write_csv(region, out)
    print(f"{len(rows)} hospitals in {cfg['state']}, {len(region)} in {cfg['region']}")
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


def run_discovery(cfg, only: str | None = None):
    results = [discover(s) for s in cfg["systems"] if not only or s["id"] == only]
    print(f"{'system':<30}{'status':<9}{'listed':>7}{'kept':>6}{'files':>7}  note")
    for r in results:
        print(f"{r.system_id:<30}{r.status:<9}{r.locations_listed:>7}{r.locations_kept:>6}"
              f"{len(r.files):>7}  {r.error or ''}")
    return results


def cmd_discover(args, settings, cfg) -> int:
    results = run_discovery(cfg, args.system)
    out = DATA / "discovery.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([{
        "system_id": r.system_id, "status": r.status, "http_status": r.http_status, "error": r.error,
        "locations_listed": r.locations_listed, "locations_kept": r.locations_kept,
        "files": [{"file_name": f.file_name, "file_key": f.file_key, "locations": f.locations}
                  for f in r.files],
    } for r in results], indent=2))
    total = sum(len(r.files) for r in results)
    print(f"\n{total} unique price files. Details in {out.relative_to(ROOT)}")
    return 0


def cmd_coverage(args, settings, cfg) -> int:
    import csv

    from hpp import coverage

    ref = DATA / "reference" / f"cms_hospitals_{cfg['region']}.csv"
    disc = DATA / "discovery.json"
    for path, cmd in ((ref, "hpp hospitals"), (disc, "hpp discover")):
        if not path.exists():
            print(f"{path.relative_to(ROOT)} not found. Run `{cmd}` first.", file=sys.stderr)
            return 2
    with ref.open(encoding="utf-8") as f:
        hospitals = list(csv.DictReader(f))
    rows = coverage.build(hospitals, cfg["systems"], json.loads(disc.read_text()))
    rows.sort(key=lambda r: (r.status != "covered", r.system_id, r.facility_name))
    print(f"{'hospital':<48}{'city':<14}{'system':<30}{'status':<11}reason")
    for r in rows:
        print(f"{r.facility_name[:47]:<48}{r.city[:13]:<14}{r.system_id[:29]:<30}{r.status:<11}{r.reason}")
    out = DATA / "coverage.csv"
    coverage.write_csv(rows, out)
    covered = sum(r.status == "covered" for r in rows)
    print(f"\n{covered} of {len(rows)} hospitals covered ({covered / max(len(rows), 1):.0%}). "
          f"Details in {out.relative_to(ROOT)}")
    return 0 if all(r.status in ("covered", "missing") for r in rows) else 1


def cmd_profile(args, settings, cfg) -> int:
    from hpp import profile

    files = [f for r in run_discovery(cfg, args.system) for f in r.files]
    print(f"\n{'system':<30}{'layout':<10}{'version':<9}{'payers':>7}  file")
    results = []
    for pf in files:
        p = profile.profile_file(pf)
        results.append(p)
        layout = p.layout or "error"
        print(f"{p.system_id:<30}{layout:<10}{(p.version or '-')[:8]:<9}{p.payer_columns:>7}  "
              f"{p.file_name[:55]}  {p.error or ''}")
    out = DATA / "profile.json"
    out.write_text(profile.dumps(results))
    counts = {}
    for p in results:
        counts[p.layout or "error"] = counts.get(p.layout or "error", 0) + 1
    print(f"\n{counts}. Details in {out.relative_to(ROOT)}")
    return 0


def cmd_parse(args, settings, cfg) -> int:
    from hpp import parquet_out, quality
    from hpp.http import TIMEOUT, session
    from hpp.parse import parse_chunks
    from hpp.stream_to_s3 import slug

    files = [f for r in run_discovery(cfg, args.system) for f in r.files]
    if args.limit:
        files = files[: args.limit]
    note = f" (first {args.max_rows:,} rows each)" if args.max_rows else ""
    print(f"\nparsing {len(files)} files{note}")
    total, failed, report = 0, 0, {}
    for i, pf in enumerate(files, 1):
        out = DATA / "parsed" / pf.system_id / f"{slug(pf.file_name)}.parquet"
        start, tally = time.time(), quality.Tally()
        try:
            with session().get(pf.mrf_url, stream=True, timeout=TIMEOUT,
                               headers={"Accept-Encoding": "identity"}) as r:
                r.raise_for_status()
                rows = (tally.add(quality.check(row)) for row in parse_chunks(r.iter_content(1024 * 1024)))
                n = parquet_out.write(rows, out, pf.system_id, pf.file_name, args.max_rows)
            secs = time.time() - start
            total += n
            report[pf.file_name] = {"system_id": pf.system_id, "seconds": round(secs, 1), **tally.to_dict()}
            print(f"[{i}/{len(files)}] {n:>12,} rows  {tally.usable_share():6.1%} usable  {secs:7.1f}s  "
                  f"{pf.file_name[:55]}")
        except Exception as exc:
            failed += 1
            print(f"[{i}/{len(files)}] error  {pf.file_name[:55]}  {type(exc).__name__}: {str(exc)[:120]}")
    (DATA / "quality.json").write_text(json.dumps(report, indent=2))
    where = (DATA / "parsed").relative_to(ROOT)
    print(f"\n{total:,} rows from {len(files) - failed}/{len(files)} files. Output in {where}, "
          f"quality report in data/quality.json")
    return 0 if not failed else 1


def cmd_curate(args, settings, cfg) -> int:
    import boto3

    from hpp import curate

    if not settings.bucket:
        print("S3_BUCKET is not set (see .env.example).", file=sys.stderr)
        return 2
    s3 = boto3.client("s3", region_name=settings.region)
    files = curate.stored_files(s3, settings.bucket, args.system)
    print(f"curating {len(files)} stored files" + (f" for {args.system}" if args.system else ""))
    results, failed = [], 0
    for i, rec in enumerate(files, 1):
        try:
            res = curate.curate_file(s3, settings.bucket, rec, args.max_rows)
            results.append(res)
            print(f"[{i}/{len(files)}] {res['rows']:>12,} rows  {res['usable_share']:6.1%} usable  "
                  f"{res['seconds']:7.1f}s  {res['parquet_mb']:7.1f} MB  {rec['file_name'][:50]}")
        except Exception as exc:
            failed += 1
            results.append({"system_id": rec["system_id"], "file_name": rec["file_name"],
                            "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            print(f"[{i}/{len(files)}] error  {rec['file_name'][:50]}  {results[-1]['error'][:120]}")
    for sid in sorted({r["system_id"] for r in results}):
        curate.write_report(s3, settings.bucket, sid, [r for r in results if r["system_id"] == sid])
    total = sum(r.get("rows", 0) for r in results)
    print(f"\n{total:,} rows from {len(files) - failed}/{len(files)} files")
    return 0 if not failed else 1


def cmd_report(args, settings, cfg) -> int:
    import boto3

    from hpp import curate

    s3 = boto3.client("s3", region_name=settings.region)
    reports = curate.read_reports(s3, settings.bucket)
    print(f"{'system':<30}{'files':>6}{'rows':>14}{'usable':>9}  top status")
    by_system: dict[str, list[dict]] = {}
    for r in reports:
        by_system.setdefault(r["system_id"], []).append(r)
    grand, grand_ok = 0, 0
    for sid, rs in sorted(by_system.items()):
        rows = sum(r.get("rows", 0) for r in rs)
        status: dict[str, int] = {}
        for r in rs:
            for k, v in r.get("status", {}).items():
                status[k] = status.get(k, 0) + v
        usable = status.get("ok", 0) + status.get("derived", 0)
        grand, grand_ok = grand + rows, grand_ok + usable
        biggest = sorted(status.items(), key=lambda x: -x[1])[:3]
        top = ", ".join(f"{k} {v / max(rows, 1):.0%}" for k, v in biggest)
        errors = sum(1 for r in rs if "error" in r)
        print(f"{sid:<30}{len(rs):>6}{rows:>14,}{usable / max(rows, 1):>9.1%}  {top}"
              + (f"  ({errors} failed)" if errors else ""))
    print(f"\n{grand:,} price rows, {grand_ok / max(grand, 1):.1%} usable for price comparison")
    dups = curate.duplicate_files(s3, settings.bucket)
    if dups:
        print(f"\n{len(dups)} groups of files with identical content (same sha256):")
        for g in dups:
            print("  " + "  ==  ".join(g))
    out = DATA / "report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"files": reports, "duplicates": dups}, indent=2))
    return 0


def cmd_payers(args, settings, cfg) -> int:
    from hpp import payers

    names_csv = DATA / "payer_names.csv"
    map_csv = ROOT / "config" / "payer_map.csv"
    model = os.environ.get("PAYER_MODEL", payers.DEFAULT_MODEL)

    if args.step == "extract":
        import csv

        import boto3
        s3 = boto3.client("s3", region_name=settings.region)
        names = payers.extract_names(s3, settings.bucket)
        names_csv.parent.mkdir(parents=True, exist_ok=True)
        with names_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["payer_name", "plan_name", "rows"])
            w.writeheader()
            w.writerows(names)
        s3.upload_file(str(names_csv), settings.bucket, "reference/payers/names.csv")
        print(f"{len(names):,} distinct payer/plan pairs, wrote {names_csv.relative_to(ROOT)}")
        return 0

    if args.step == "map":
        brands_csv = ROOT / "config" / "payer_brands.csv"
        remote = {names_csv: "reference/payers/names.csv", map_csv: "reference/payers/payer_map.csv",
                  brands_csv: "reference/payers/payer_brands.csv"}
        s3 = None
        if settings.bucket:                          # a fresh cloud runner: fetch what earlier runs left
            import boto3
            s3 = boto3.client("s3", region_name=settings.region)
            for local, key in remote.items():
                if not local.exists():
                    local.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        s3.download_file(settings.bucket, key, str(local))
                        print(f"fetched {key}")
                    except Exception:
                        pass
        names = payers.read_csv(names_csv)
        m, brands = payers.load_map(map_csv), payers.load_brands(brands_csv)
        if args.fresh:                               # start over, but never lose manual fixes
            m = {k: v for k, v in m.items() if v.get("source") == "manual"}
            brands = {k: v for k, v in brands.items() if v.get("source") == "manual"}
        overrides_csv = ROOT / "config" / "payer_overrides.csv"
        overrides = payers.read_csv(overrides_csv) if overrides_csv.exists() else []
        stats = payers.label_all(names, m, payers.make_client(), model, args.llm_limit,
                                 brands=brands, overrides=overrides)
        payers.save_map(m, map_csv)
        payers.save_brands(brands, brands_csv)
        rows = sum(int(n["rows"]) for n in names)
        covered = sum(int(n["rows"]) for n in names if payers.key(n["payer_name"], n["plan_name"]) in m)
        print(f"\n{dict(stats)}")
        print(f"map has {len(m):,} pairs, covering {covered / max(rows, 1):.1%} of price rows")
        print(f"{len({r['payer'] for r in m.values()}):,} distinct clean payers, "
              f"{len(payers.inconsistent_names(m))} payer names with more than one clean name")
        by_type: dict[str, int] = {}
        for r in m.values():
            by_type[r["type"]] = by_type.get(r["type"], 0) + int(r.get("rows") or 0)
        for t, n in sorted(by_type.items(), key=lambda x: -x[1]):
            print(f"  {t:<20}{n:>15,}")
        if s3:
            s3.upload_file(str(map_csv), settings.bucket, remote[map_csv])
            s3.upload_file(str(brands_csv), settings.bucket, remote[brands_csv])
        return 0

    # eval: send the hand-labeled test set to the model and score it
    client = payers.make_client()
    if client is None:
        print("ANTHROPIC_API_KEY is not set", file=sys.stderr)
        return 2
    for name in ["payer_test_set.csv", "payer_holdout_set.csv"]:
        path = ROOT / "config" / name
        if not path.exists():
            continue
        test = payers.read_csv(path)
        pairs = [(t["payer_name"], t["plan_name"]) for t in test]
        runs = []
        for _ in range(args.runs):                   # same two steps as the pipeline: names, then types
            first = {a: b for a, b in reversed(pairs)}
            got = payers.llm_brand(list(first.items()), client, model)
            company = {a: g["payer"] for a, g in zip(first, got, strict=True)}
            runs.append(payers.llm_label(pairs, client, model, [company[a] for a, _ in pairs]))
        print(f"\n{name}  ({model}, {args.runs} runs)")
        for i, labels in enumerate(runs, 1):
            # the pipeline answer: a rule when one fits, else this run's LLM answer
            piped = [payers.rule_label(a, b) or lab for (a, b), lab in zip(pairs, labels, strict=True)]
            r, p = payers.evaluate(test, labels), payers.evaluate(test, piped)
            print(f"  run {i}: LLM only {r['type_match']}/{r['total']}, "
                  f"'sure' rows {r['sure_match']}/{r['sure_total']}, "
                  f"right when confident {r['confident_right']}/{r['confident_total']}  |  "
                  f"pipeline {p['type_match']}/{p['total']}")
        for j, (a, b) in enumerate(pairs):
            answers = [run[j]["type"] for run in runs]
            flag = "  CHANGES BETWEEN RUNS" if len(set(answers)) > 1 else ""
            if flag or answers[0] != test[j]["type"]:
                print(f"  {a} | {b}: expected {test[j]['type']}, got {answers}{flag}")
    return 0


def cmd_ingest(args, settings, cfg) -> int:
    import boto3

    from hpp import manifest
    from hpp.stream_to_s3 import ingest_file, to_dict

    if not settings.bucket:
        print("S3_BUCKET is not set (see .env.example).", file=sys.stderr)
        return 2
    s3 = boto3.client("s3", region_name=settings.region)
    latest = manifest.read_latest(s3, settings.bucket)
    files = [f for r in run_discovery(cfg, args.system) for f in r.files]
    if args.limit:
        files = files[: args.limit]
    max_bytes = int(args.sample_mb * 1024 * 1024) if args.sample_mb else None
    now = datetime.now(timezone.utc)
    run_ts, ingest_date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y-%m-%d")

    records = []
    print(f"\ningesting {len(files)} files into s3://{settings.bucket}"
          + (f" (sample: first {args.sample_mb} MB each)" if max_bytes else ""))
    for i, pf in enumerate(files, 1):
        rec = ingest_file(s3, settings.bucket, pf, ingest_date, latest.get(pf.file_key), max_bytes)
        records.append(to_dict(rec))
        mb, gz = rec.raw_bytes / 1e6, rec.gzip_bytes / 1e6
        how = f"{rec.detected_format} as-is" if rec.detected_format in ("zip", "gzip") else "gz"
        print(f"[{i}/{len(files)}] {rec.status:<9} {pf.file_name[:60]:<60} "
              f"{mb:9.1f} MB -> {gz:7.1f} MB {how:<10} {rec.seconds:6.1f}s  {rec.error or ''}")
        if i < len(files):
            time.sleep(args.sleep)  # be polite to hospital servers

    key = manifest.write_run(s3, settings.bucket, run_ts, records, latest)
    ok = sum(r["status"] in ("ok", "sample", "unchanged") for r in records)
    raw = sum(r["raw_bytes"] for r in records) / 1e9
    gz = sum(r["gzip_bytes"] for r in records) / 1e9
    print(f"\n{ok}/{len(records)} succeeded, {raw:.2f} GB read, {gz:.2f} GB stored. Manifest: {key}")
    return 0 if ok == len(records) else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="hpp", description="Hospital price transparency pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hospitals", help="download the CMS hospital list for the region")
    d = sub.add_parser("discover", help="read cms-hpt.txt files and list unique price files")
    d.add_argument("--system", help="only this system id from config/systems.yaml")
    sub.add_parser("coverage", help="match the CMS hospital list against discovered price files")
    pr = sub.add_parser("profile", help="peek at the first MB of each price file")
    pr.add_argument("--system")
    pa_ = sub.add_parser("parse", help="turn price files into one Parquet price table")
    pa_.add_argument("--system")
    pa_.add_argument("--limit", type=int, help="only the first N files")
    pa_.add_argument("--max-rows", type=int, help="stop after this many rows per file (testing)")
    py = sub.add_parser("payers", help="clean payer names: extract, map, eval")
    py.add_argument("step", choices=["extract", "map", "eval"])
    py.add_argument("--llm-limit", type=int, default=2000, help="most names sent to the LLM in one run")
    py.add_argument("--fresh", action="store_true", help="map: relabel everything except manual rows")
    py.add_argument("--runs", type=int, default=3, help="eval: times to ask, to see if answers change")
    cu = sub.add_parser("curate", help="raw files in S3 -> curated Parquet in S3")
    cu.add_argument("--system")
    cu.add_argument("--max-rows", type=int, help="stop after this many rows per file (testing)")
    sub.add_parser("report", help="combine quality reports from S3 and list duplicate files")
    i = sub.add_parser("ingest", help="stream price files into S3")
    i.add_argument("--system")
    i.add_argument("--limit", type=int, help="only the first N files")
    i.add_argument("--sample-mb", type=float, help="stop after this many MB per file (testing)")
    i.add_argument("--sleep", type=float, default=2.0, help="seconds between files")
    args = p.parse_args(argv)

    settings = load_settings()
    cfg = load_systems(settings.systems_file)
    commands = {"hospitals": cmd_hospitals, "discover": cmd_discover, "coverage": cmd_coverage,
                "profile": cmd_profile, "parse": cmd_parse, "curate": cmd_curate,
                "report": cmd_report, "payers": cmd_payers, "ingest": cmd_ingest}
    return commands[args.cmd](
        args, settings, cfg)


if __name__ == "__main__":
    sys.exit(main())

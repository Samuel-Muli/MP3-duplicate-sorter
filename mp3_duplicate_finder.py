import os
import csv
import json
import shutil
import argparse
import datetime
import acoustid
from tqdm import tqdm
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

# mutagen for bitrate / metadata reading
from mutagen import File as MutagenFile

SUPPORTED_EXTENSIONS = (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg")
DEFAULT_WORKERS = 4

# Format quality ranking — lower index = higher preference
# Lossless formats (flac, wav) are always preferred over lossy
FORMAT_PRIORITY = {
    ".flac": 0,
    ".wav":  1,
    ".m4a":  2,   # AAC in container — usually higher quality than naked .aac
    ".aac":  3,
    ".ogg":  4,
    ".mp3":  5,
}


# ---------------------------------------------------------------------------
# Audio metadata
# ---------------------------------------------------------------------------

def get_file_meta(path):
    """
    Return a dict with: size_bytes, bitrate_kbps, format_rank, ext.
    Gracefully falls back if mutagen can't read a file.
    """
    ext = os.path.splitext(path)[1].lower()
    size = os.path.getsize(path)
    bitrate = 0

    try:
        audio = MutagenFile(path)
        if audio is not None and audio.info is not None:
            # mutagen exposes bitrate in bits/sec on most formats
            raw_bitrate = getattr(audio.info, "bitrate", 0)
            bitrate = raw_bitrate // 1000  # → kbps
    except Exception:
        pass

    return {
        "size_bytes":    size,
        "size_mb":       round(size / (1024 * 1024), 2),
        "bitrate_kbps":  bitrate,
        "format_rank":   FORMAT_PRIORITY.get(ext, 99),
        "ext":           ext,
    }


# ---------------------------------------------------------------------------
# Scanning & fingerprinting
# ---------------------------------------------------------------------------

def scan_audio_files(folder):
    audio_files = []
    for root, _, files in os.walk(folder):
        for f in files:
            if f.lower().endswith(SUPPORTED_EXTENSIONS):
                audio_files.append(os.path.join(root, f))
    return audio_files


def fingerprint_file(path):
    """
    Returns (duration, fingerprint_string).
    acoustid returns fp as bytes — decode to str for JSON-safe usage.
    """
    duration, fp = acoustid.fingerprint_file(path)
    if isinstance(fp, bytes):
        fp = fp.decode("utf-8", errors="replace")
    return duration, fp


def group_by_fingerprint(files, workers=DEFAULT_WORKERS):
    """
    Fingerprint all files in parallel.
    Returns (groups dict, list of (path, error) for failures).
    Each group entry now includes full metadata.
    """
    groups = defaultdict(list)
    errors = []

    def _process(path):
        duration, fp = fingerprint_file(path)
        meta = get_file_meta(path)
        return path, duration, fp, meta

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_process, f): f for f in files}

        with tqdm(total=len(files), desc="Fingerprinting files", unit="file") as pbar:
            for future in as_completed(futures):
                path = futures[future]
                try:
                    _, duration, fp, meta = future.result()
                    groups[fp].append({
                        "file":         path,
                        "duration":     round(duration, 2),
                        **meta,
                    })
                except Exception as e:
                    errors.append((path, str(e)))
                    tqdm.write(f"[SKIP] {os.path.basename(path)}: {e}")
                finally:
                    pbar.update(1)

    return groups, errors


def filter_duplicates(groups):
    """Keep only groups with more than 1 file."""
    return {fp: items for fp, items in groups.items() if len(items) > 1}


# ---------------------------------------------------------------------------
# Smarter keep logic
# ---------------------------------------------------------------------------

def choose_best_file(files, prefer_folder=None):
    """
    Rank candidates and return (best, [rest_as_duplicates]).

    Priority order (highest wins):
      1. Preferred folder match (if --prefer-folder supplied)
      2. Format quality  (FLAC > WAV > M4A > AAC > OGG > MP3)
      3. Bitrate         (higher is better; 0 = unknown)
      4. File size       (larger wins as final tiebreaker)

    The chosen winner is the file that wins on the first criterion
    where candidates are not tied.
    """
    def rank_key(f):
        folder_match = 0
        if prefer_folder:
            # Lower = better, so negate: 0 if matches, 1 if not
            folder_match = 0 if prefer_folder.lower() in f["file"].lower() else 1
        return (
            folder_match,
            f["format_rank"],       # lower = better format
            -f["bitrate_kbps"],     # negate so higher bitrate sorts first
            -f["size_bytes"],       # negate so larger file sorts first
        )

    sorted_files = sorted(files, key=rank_key)
    best = sorted_files[0]
    best["keep_reason"] = _keep_reason(best, sorted_files[1], prefer_folder)
    return best, sorted_files[1:]


def _keep_reason(winner, runner_up, prefer_folder):
    """Return a human-readable string explaining why this file was kept."""
    if prefer_folder and prefer_folder.lower() in winner["file"].lower():
        return f"preferred folder match ({prefer_folder})"
    if winner["format_rank"] < runner_up["format_rank"]:
        return f"better format ({winner['ext']} over {runner_up['ext']})"
    if winner["bitrate_kbps"] > runner_up["bitrate_kbps"] > 0:
        return f"higher bitrate ({winner['bitrate_kbps']} kbps vs {runner_up['bitrate_kbps']} kbps)"
    return f"largest file ({winner['size_mb']} MB)"


# ---------------------------------------------------------------------------
# File operations
# ---------------------------------------------------------------------------

def move_duplicates(dupes, destination_folder):
    os.makedirs(destination_folder, exist_ok=True)
    moved, failed = 0, 0

    for d in tqdm(dupes, desc="Moving duplicates", unit="file"):
        src = d["file"]
        filename = os.path.basename(src)
        dst = os.path.join(destination_folder, filename)

        base, ext = os.path.splitext(filename)
        counter = 1
        while os.path.exists(dst):
            dst = os.path.join(destination_folder, f"{base}_{counter}{ext}")
            counter += 1

        try:
            shutil.move(src, dst)
            d["moved_to"] = dst
            moved += 1
        except Exception as e:
            d["move_error"] = str(e)
            tqdm.write(f"[ERROR] Could not move {filename}: {e}")
            failed += 1

    print(f"  Moved: {moved}  Failed: {failed}")


def delete_duplicates(dupes):
    deleted, failed = 0, 0

    for d in tqdm(dupes, desc="Deleting duplicates", unit="file"):
        try:
            os.remove(d["file"])
            d["deleted"] = True
            deleted += 1
        except Exception as e:
            d["deleted"] = False
            d["error"] = str(e)
            tqdm.write(f"[ERROR] Could not delete {d['file']}: {e}")
            failed += 1

    print(f"  Deleted: {deleted}  Failed: {failed}")


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def save_json(report, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=4, default=str)
    print(f"  JSON  → {path}")


def save_csv(report, path):
    rows = []
    for g in report["groups"]:
        keep = g["keep"]
        rows.append({
            "group":        g["group_id"],
            "role":         "KEEP",
            "file":         keep["file"],
            "format":       keep["ext"],
            "bitrate_kbps": keep["bitrate_kbps"],
            "size_mb":      keep["size_mb"],
            "duration_s":   keep["duration"],
            "keep_reason":  keep.get("keep_reason", ""),
            "moved_to":     "",
            "deleted":      "",
        })
        for d in g["duplicates"]:
            rows.append({
                "group":        g["group_id"],
                "role":         "DUPLICATE",
                "file":         d["file"],
                "format":       d["ext"],
                "bitrate_kbps": d["bitrate_kbps"],
                "size_mb":      d["size_mb"],
                "duration_s":   d["duration"],
                "keep_reason":  "",
                "moved_to":     d.get("moved_to", ""),
                "deleted":      d.get("deleted", ""),
            })

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys() if rows else [])
        writer.writeheader()
        writer.writerows(rows)
    print(f"  CSV   → {path}")


def save_html(report, path):
    now = report["generated_at"]
    total  = report["total_files_found"]
    n_dup  = report["duplicate_groups_found"]
    n_skip = len(report["fingerprint_errors"])
    wasted = sum(
        d["size_mb"]
        for g in report["groups"]
        for d in g["duplicates"]
    )

    # Build group rows
    group_html = ""
    for g in report["groups"]:
        keep = g["keep"]
        keep_name = os.path.basename(keep["file"])
        reason = keep.get("keep_reason", "")

        dup_rows = ""
        for d in g["duplicates"]:
            moved_note = f'<span class="moved">→ {d.get("moved_to","")}</span>' if d.get("moved_to") else ""
            del_note   = '<span class="deleted">deleted</span>' if d.get("deleted") else ""
            dup_rows += f"""
            <tr class="dup-row">
              <td class="role dup">DUP</td>
              <td>{os.path.basename(d['file'])}<br><small class="path">{d['file']}</small></td>
              <td>{d['ext']}</td>
              <td>{d['bitrate_kbps'] or '—'}</td>
              <td>{d['size_mb']}</td>
              <td>{d['duration']}</td>
              <td>{moved_note}{del_note}</td>
            </tr>"""

        group_html += f"""
        <div class="group">
          <div class="group-header">Group {g['group_id']} &nbsp;·&nbsp; {len(g['duplicates'])} duplicate(s)</div>
          <table>
            <thead>
              <tr>
                <th>Role</th><th>File</th><th>Format</th>
                <th>Bitrate (kbps)</th><th>Size (MB)</th><th>Duration (s)</th><th>Action</th>
              </tr>
            </thead>
            <tbody>
              <tr class="keep-row">
                <td class="role keep">KEEP</td>
                <td>{keep_name}<br><small class="path">{keep['file']}</small></td>
                <td>{keep['ext']}</td>
                <td>{keep['bitrate_kbps'] or '—'}</td>
                <td>{keep['size_mb']}</td>
                <td>{keep['duration']}</td>
                <td><span class="reason">{reason}</span></td>
              </tr>
              {dup_rows}
            </tbody>
          </table>
        </div>"""

    error_html = ""
    if report["fingerprint_errors"]:
        rows = "".join(
            f"<tr><td>{e['file']}</td><td>{e['error']}</td></tr>"
            for e in report["fingerprint_errors"]
        )
        error_html = f"""
        <h2>Fingerprint Errors ({n_skip})</h2>
        <table>
          <thead><tr><th>File</th><th>Error</th></tr></thead>
          <tbody>{rows}</tbody>
        </table>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Duplicate Report</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: system-ui, sans-serif; background: #f4f6f9; color: #222; padding: 2rem; }}
  h1 {{ font-size: 1.6rem; margin-bottom: 0.25rem; }}
  .meta {{ color: #666; font-size: 0.85rem; margin-bottom: 2rem; }}
  .stats {{ display: flex; gap: 1rem; flex-wrap: wrap; margin-bottom: 2rem; }}
  .stat {{ background: #fff; border-radius: 8px; padding: 1rem 1.5rem;
           box-shadow: 0 1px 4px rgba(0,0,0,.08); min-width: 140px; }}
  .stat .val {{ font-size: 2rem; font-weight: 700; line-height: 1; }}
  .stat .lbl {{ font-size: 0.75rem; color: #888; margin-top: 0.25rem; }}
  .stat.warn .val {{ color: #e07a00; }}
  .stat.ok   .val {{ color: #2a9d55; }}
  .group {{ background: #fff; border-radius: 8px; padding: 1.25rem;
            box-shadow: 0 1px 4px rgba(0,0,0,.08); margin-bottom: 1.5rem; }}
  .group-header {{ font-weight: 600; font-size: 0.95rem; margin-bottom: 0.75rem;
                   padding-bottom: 0.5rem; border-bottom: 1px solid #eee; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
  th {{ background: #f0f2f5; text-align: left; padding: 0.4rem 0.6rem; font-weight: 600; }}
  td {{ padding: 0.4rem 0.6rem; border-bottom: 1px solid #f0f0f0; vertical-align: top; }}
  .keep-row td {{ background: #f0faf4; }}
  .dup-row  td {{ background: #fff8f0; }}
  .role {{ font-weight: 700; font-size: 0.75rem; width: 60px; }}
  .role.keep {{ color: #2a9d55; }}
  .role.dup  {{ color: #c0392b; }}
  .path {{ color: #999; font-size: 0.78rem; word-break: break-all; }}
  .reason {{ font-size: 0.78rem; color: #555; font-style: italic; }}
  .moved  {{ font-size: 0.78rem; color: #2475b0; display: block; }}
  .deleted {{ font-size: 0.78rem; color: #c0392b; }}
  h2 {{ font-size: 1.1rem; margin: 2rem 0 0.75rem; }}
</style>
</head>
<body>
<h1>🎵 Duplicate Audio Report</h1>
<p class="meta">Scanned: <strong>{report['scanned_folder']}</strong> &nbsp;·&nbsp; Generated: {now}</p>

<div class="stats">
  <div class="stat"><div class="val">{total}</div><div class="lbl">Files scanned</div></div>
  <div class="stat warn"><div class="val">{n_dup}</div><div class="lbl">Duplicate groups</div></div>
  <div class="stat warn"><div class="val">{sum(len(g['duplicates']) for g in report['groups'])}</div><div class="lbl">Duplicate files</div></div>
  <div class="stat warn"><div class="val">{wasted:.1f} MB</div><div class="lbl">Space recoverable</div></div>
  <div class="stat ok"><div class="val">{total - n_skip}</div><div class="lbl">Successfully fingerprinted</div></div>
  <div class="stat"><div class="val">{n_skip}</div><div class="lbl">Errors / skipped</div></div>
</div>

<h2>Duplicate Groups</h2>
{group_html if group_html else "<p>No duplicates found.</p>"}
{error_html}
</body>
</html>"""

    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  HTML  → {path}")


# ---------------------------------------------------------------------------
# Console summary
# ---------------------------------------------------------------------------

def print_summary(report, errors, all_dupes):
    wasted = sum(d["size_mb"] for d in all_dupes)

    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"  Folder scanned    : {report['scanned_folder']}")
    print(f"  Files found       : {report['total_files_found']}")
    print(f"  Fingerprinted     : {report['total_files_found'] - len(errors)}")
    print(f"  Skipped/errors    : {len(errors)}")
    print(f"  Duplicate groups  : {report['duplicate_groups_found']}")
    print(f"  Duplicate files   : {len(all_dupes)}")
    print(f"  Space recoverable : {wasted:.1f} MB")

    if report["duplicate_groups_found"] > 0:
        print("\nDuplicate groups:")
        for g in report["groups"]:
            keep = g["keep"]
            keep_name = os.path.basename(keep["file"])
            reason    = keep.get("keep_reason", "")
            print(f"  [Group {g['group_id']}] Keep: {keep_name}  ({keep['ext']}, "
                  f"{keep['bitrate_kbps'] or '?'} kbps, {keep['size_mb']} MB)")
            print(f"           Reason : {reason}")
            for d in g["duplicates"]:
                print(f"           - {os.path.basename(d['file'])}  "
                      f"({d['ext']}, {d['bitrate_kbps'] or '?'} kbps, {d['size_mb']} MB)")

    print("=" * 60)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Audio Duplicate Finder (Fingerprint-based)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python mp3_duplicate_finder.py ~/Music
  python mp3_duplicate_finder.py ~/Music --move ~/Music/DUPLICATES
  python mp3_duplicate_finder.py ~/Music --delete
  python mp3_duplicate_finder.py ~/Music --prefer-folder ~/Music/FLAC
  python mp3_duplicate_finder.py ~/Music --workers 8 --csv --html
        """
    )
    parser.add_argument("folder", help="Folder to scan recursively")
    parser.add_argument(
        "--output", default="duplicate_report.json",
        help="JSON report filename (default: duplicate_report.json)"
    )
    parser.add_argument("--csv",  action="store_true", help="Also export a CSV report")
    parser.add_argument("--html", action="store_true", help="Also export an HTML report")
    parser.add_argument(
        "--move", metavar="DEST_FOLDER",
        help="Move duplicates into this folder"
    )
    parser.add_argument(
        "--delete", action="store_true",
        help="Delete duplicates permanently (use --move first to be safe!)"
    )
    parser.add_argument(
        "--prefer-folder", metavar="PATH",
        help="Prefer keeping files whose path contains this string (e.g. your FLAC library folder)"
    )
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS,
        help=f"Parallel fingerprinting threads (default: {DEFAULT_WORKERS})"
    )
    args = parser.parse_args()

    if not os.path.isdir(args.folder):
        print(f"[ERROR] Folder not found: {args.folder}")
        return

    if args.delete and args.move:
        print("[ERROR] Use either --move or --delete, not both.")
        return

    print(f"\nScanning: {os.path.abspath(args.folder)}")
    if args.prefer_folder:
        print(f"Prefer folder: {args.prefer_folder}")
    files = scan_audio_files(args.folder)
    print(f"Found {len(files)} audio files.\n")

    if not files:
        print("No audio files found. Exiting.")
        return

    groups, errors = group_by_fingerprint(files, workers=args.workers)
    duplicates = filter_duplicates(groups)

    report = {
        "generated_at":          datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "scanned_folder":        os.path.abspath(args.folder),
        "total_files_found":     len(files),
        "duplicate_groups_found": len(duplicates),
        "fingerprint_errors":    [{"file": p, "error": e} for p, e in errors],
        "groups":                [],
    }

    all_dupes_flat = []

    for idx, (fp, items) in enumerate(duplicates.items(), 1):
        keep, dupes = choose_best_file(items, prefer_folder=args.prefer_folder)
        group_data = {
            "group_id":   idx,
            "fingerprint": fp[:80] + ("..." if len(fp) > 80 else ""),
            "keep":       keep,
            "duplicates": dupes,
        }
        report["groups"].append(group_data)
        all_dupes_flat.extend(dupes)

    # --- Actions ---
    if args.move:
        print(f"\nMoving duplicates to: {args.move}")
        move_duplicates(all_dupes_flat, args.move)
    elif args.delete:
        print("\n⚠️  WARNING: Deleting duplicates permanently!")
        confirm = input("Type YES to confirm: ").strip()
        if confirm == "YES":
            delete_duplicates(all_dupes_flat)
        else:
            print("Aborted.")

    # --- Reports ---
    print("\nSaving reports...")
    base = os.path.splitext(args.output)[0]
    save_json(report, args.output)
    if args.csv:
        save_csv(report, base + ".csv")
    if args.html:
        save_html(report, base + ".html")

    print_summary(report, errors, all_dupes_flat)


if __name__ == "__main__":
    main()
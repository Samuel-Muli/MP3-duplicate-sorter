import os
import json
import shutil
import argparse
import acoustid
from tqdm import tqdm
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

SUPPORTED_EXTENSIONS = (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg")

# Tune this based on your CPU; fingerprinting is CPU+IO bound
DEFAULT_WORKERS = 4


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
    Fingerprint all files in parallel using a thread pool.
    Returns (groups dict, list of (path, error) for failures).
    """
    groups = defaultdict(list)
    errors = []

    def _fingerprint(path):
        duration, fp = fingerprint_file(path)
        return path, duration, fp

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_fingerprint, f): f for f in files}

        with tqdm(total=len(files), desc="Fingerprinting files", unit="file") as pbar:
            for future in as_completed(futures):
                path = futures[future]
                try:
                    _, duration, fp = future.result()
                    groups[fp].append({"file": path, "duration": duration})
                except Exception as e:
                    errors.append((path, str(e)))
                    tqdm.write(f"[SKIP] {os.path.basename(path)}: {e}")
                finally:
                    pbar.update(1)

    return groups, errors


def filter_duplicates(groups):
    """Keep only groups with more than 1 file."""
    return {fp: items for fp, items in groups.items() if len(items) > 1}


def choose_best_file(files):
    """
    Keep the biggest file (usually highest quality),
    mark the others as duplicates.
    """
    sorted_files = sorted(
        files,
        key=lambda x: os.path.getsize(x["file"]),
        reverse=True
    )
    return sorted_files[0], sorted_files[1:]


def move_duplicates(dupes, destination_folder):
    os.makedirs(destination_folder, exist_ok=True)
    moved, failed = 0, 0

    for d in tqdm(dupes, desc="Moving duplicates", unit="file"):
        src = d["file"]
        filename = os.path.basename(src)
        dst = os.path.join(destination_folder, filename)

        # Avoid overwrite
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


def print_summary(report, errors, all_dupes):
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"  Folder scanned : {report['scanned_folder']}")
    print(f"  Files found    : {report['total_files_found']}")
    print(f"  Fingerprinted  : {report['total_files_found'] - len(errors)}")
    print(f"  Skipped/errors : {len(errors)}")
    print(f"  Duplicate groups: {report['duplicate_groups_found']}")
    print(f"  Duplicate files : {len(all_dupes)}")

    if report["duplicate_groups_found"] > 0:
        print("\nDuplicate groups:")
        for i, g in enumerate(report["groups"], 1):
            keep_name = os.path.basename(g["keep"]["file"])
            print(f"  [{i}] Keep: {keep_name}  ({len(g['duplicates'])} duplicate(s))")
            for d in g["duplicates"]:
                print(f"       - {os.path.basename(d['file'])}")

    print("=" * 60)


def main():
    parser = argparse.ArgumentParser(
        description="Audio Duplicate Finder (Fingerprint-based)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python mp3_duplicate_finder.py ~/Music
  python mp3_duplicate_finder.py ~/Music --move ~/Music/DUPLICATES
  python mp3_duplicate_finder.py ~/Music --delete
  python mp3_duplicate_finder.py ~/Music --workers 8
        """
    )
    parser.add_argument("folder", help="Folder to scan recursively")
    parser.add_argument("--output", default="duplicate_report.json",
                        help="Output JSON report filename (default: duplicate_report.json)")
    parser.add_argument("--move", metavar="DEST_FOLDER",
                        help="Move duplicates into this folder")
    parser.add_argument("--delete", action="store_true",
                        help="Delete duplicates permanently (use --move first to be safe!)")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"Parallel fingerprinting threads (default: {DEFAULT_WORKERS})")
    args = parser.parse_args()

    if not os.path.isdir(args.folder):
        print(f"[ERROR] Folder not found: {args.folder}")
        return

    if args.delete and args.move:
        print("[ERROR] Use either --move or --delete, not both.")
        return

    print(f"\nScanning: {os.path.abspath(args.folder)}")
    files = scan_audio_files(args.folder)
    print(f"Found {len(files)} audio files.\n")

    if not files:
        print("No audio files found. Exiting.")
        return

    groups, errors = group_by_fingerprint(files, workers=args.workers)
    duplicates = filter_duplicates(groups)

    report = {
        "scanned_folder": os.path.abspath(args.folder),
        "total_files_found": len(files),
        "duplicate_groups_found": len(duplicates),
        "fingerprint_errors": [{"file": p, "error": e} for p, e in errors],
        "groups": []
    }

    all_dupes_flat = []

    for fp, items in duplicates.items():
        keep, dupes = choose_best_file(items)
        group_data = {
            "fingerprint": fp[:80] + ("..." if len(fp) > 80 else ""),  # fp is now always str
            "keep": keep,
            "duplicates": dupes
        }
        report["groups"].append(group_data)
        all_dupes_flat.extend(dupes)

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

    # Save report
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=4, default=str)

    print(f"\nReport saved to: {args.output}")

    print_summary(report, errors, all_dupes_flat)


if __name__ == "__main__":
    main()
import os
import json
import shutil
import argparse
import numpy as np
import librosa
import soundfile as sf
from pydub import AudioSegment
from tqdm import tqdm
from concurrent.futures import ThreadPoolExecutor, as_completed

SUPPORTED_EXTENSIONS = (".mp3",)
DEFAULT_THRESHOLD = 0.85
DEFAULT_WORKERS = 4
SAMPLE_DURATION = 30      # seconds of audio to sample from each half
HALF_OFFSET = 1.0         # seconds to skip at the start of the second half (avoids join silence)
SAMPLE_RATE = 22050       # low SR for fast processing
MIN_DURATION = SAMPLE_DURATION * 2 + 10  # file must be long enough to have two halves worth sampling


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------

def get_duration(filepath):
    """Return duration in seconds using pydub (fast metadata read)."""
    info = AudioSegment.from_file(filepath)
    return len(info) / 1000.0


def extract_chroma(filepath, start_sec, duration_sec=SAMPLE_DURATION, sr=SAMPLE_RATE):
    """
    Load a segment of audio and return a flattened chroma feature vector.
    Uses chroma_cqt for better pitch-class accuracy.
    """
    y, _ = librosa.load(filepath, sr=sr, offset=start_sec, duration=duration_sec, mono=True)
    if len(y) == 0:
        raise ValueError(f"Empty audio segment at offset {start_sec}s")
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
    return chroma.flatten().astype(np.float32)


def compute_similarity(vec1, vec2):
    """
    Normalised cross-correlation between two 1D vectors.
    Returns a value in [0, 1] — higher means more similar.
    """
    # Trim to the same length in case of minor size mismatch
    min_len = min(len(vec1), len(vec2))
    v1 = vec1[:min_len]
    v2 = vec2[:min_len]

    norm = np.linalg.norm(v1) * np.linalg.norm(v2)
    if norm == 0:
        return 0.0

    corr = np.correlate(v1, v2, mode="valid")
    return float(np.max(corr) / norm)


# ---------------------------------------------------------------------------
# Core detection
# ---------------------------------------------------------------------------

def is_duplicate(filepath, threshold=DEFAULT_THRESHOLD):
    """
    Returns (is_dup: bool, similarity: float, duration: float).
    Raises on unrecoverable errors.
    """
    duration = get_duration(filepath)

    if duration < MIN_DURATION:
        return False, 0.0, duration

    half = duration / 2.0

    feat1 = extract_chroma(filepath, start_sec=0.0)
    feat2 = extract_chroma(filepath, start_sec=half + HALF_OFFSET)

    similarity = compute_similarity(feat1, feat2)
    return similarity >= threshold, similarity, duration


# ---------------------------------------------------------------------------
# File operations
# ---------------------------------------------------------------------------

def make_backup(filepath):
    """Rename file to filename.mp3.backup. Returns backup path."""
    backup_path = filepath + ".backup"
    counter = 1
    while os.path.exists(backup_path):
        backup_path = f"{filepath}.backup{counter}"
        counter += 1
    shutil.copy2(filepath, backup_path)
    return backup_path


def split_file(filepath, duration, no_backup=False):
    """
    Split the file exactly in half and overwrite the original with the first half.
    Returns backup path (or None if no_backup=True).
    """
    backup_path = None
    if not no_backup:
        backup_path = make_backup(filepath)

    audio = AudioSegment.from_file(filepath)
    half_ms = len(audio) // 2
    first_half = audio[:half_ms]

    ext = os.path.splitext(filepath)[1].lower().lstrip(".")
    fmt = "mp3" if ext == "mp3" else ext

    # Export back to the original path
    first_half.export(filepath, format=fmt)
    return backup_path


# ---------------------------------------------------------------------------
# Directory scan
# ---------------------------------------------------------------------------

def find_audio_files(root_dir):
    matches = []
    for dirpath, _, filenames in os.walk(root_dir):
        for f in filenames:
            if f.lower().endswith(SUPPORTED_EXTENSIONS):
                matches.append(os.path.join(dirpath, f))
    return matches


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------

def process_file(filepath, threshold, dry_run, no_backup):
    """
    Analyse one file. Returns a result dict.
    """
    result = {
        "file": filepath,
        "duration_seconds": None,
        "similarity_score": None,
        "action": "skipped",
        "backup": None,
        "error": None,
    }

    try:
        dup, similarity, duration = is_duplicate(filepath, threshold)
        result["duration_seconds"] = round(duration, 2)
        result["similarity_score"] = round(similarity, 4)

        if dup:
            if dry_run:
                result["action"] = "would_split"
            else:
                backup = split_file(filepath, duration, no_backup=no_backup)
                result["action"] = "split"
                result["backup"] = backup

    except Exception as e:
        result["action"] = "error"
        result["error"] = str(e)

    return result


def run(root_dir, threshold, dry_run, no_backup, workers, output):
    files = find_audio_files(root_dir)
    print(f"\nFound {len(files)} audio file(s) in: {os.path.abspath(root_dir)}\n")

    if not files:
        print("Nothing to do.")
        return

    results = []
    errors = []

    def _process(fp):
        return process_file(fp, threshold, dry_run, no_backup)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_process, f): f for f in files}

        with tqdm(total=len(files), desc="Analysing files", unit="file") as pbar:
            for future in as_completed(futures):
                res = future.result()
                results.append(res)

                action = res["action"]
                name = os.path.basename(res["file"])
                score = res["similarity_score"]

                if action in ("split", "would_split"):
                    label = "SPLIT" if action == "split" else "DRY-RUN split"
                    tqdm.write(f"  [{label}] {name}  (similarity={score:.3f})")
                elif action == "error":
                    tqdm.write(f"  [ERROR] {name}: {res['error']}")
                    errors.append(res)

                pbar.update(1)

    # Build report
    split_results = [r for r in results if r["action"] in ("split", "would_split")]
    skipped = [r for r in results if r["action"] == "skipped"]

    report = {
        "scanned_folder": os.path.abspath(root_dir),
        "total_files_scanned": len(files),
        "duplicates_found": len(split_results),
        "skipped": len(skipped),
        "errors": len(errors),
        "threshold_used": threshold,
        "dry_run": dry_run,
        "results": sorted(results, key=lambda r: r["action"]),
    }

    with open(output, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=4, default=str)

    _print_summary(report, output)


def _print_summary(report, output_path):
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"  Folder scanned   : {report['scanned_folder']}")
    print(f"  Files scanned    : {report['total_files_scanned']}")
    if report["dry_run"]:
        print(f"  Would split      : {report['duplicates_found']}  (dry run — no files modified)")
    else:
        print(f"  Duplicates split : {report['duplicates_found']}")
    print(f"  Skipped          : {report['skipped']}")
    print(f"  Errors           : {report['errors']}")
    print(f"  Threshold used   : {report['threshold_used']}")
    print(f"  Report saved to  : {output_path}")
    print("=" * 60)

    if report["duplicates_found"] > 0:
        label = "Would split" if report["dry_run"] else "Split"
        print(f"\n{label}:")
        for r in report["results"]:
            if r["action"] in ("split", "would_split"):
                name = os.path.basename(r["file"])
                score = r["similarity_score"]
                dur = r["duration_seconds"]
                backup_note = f"  backup → {r['backup']}" if r.get("backup") else ""
                print(f"  {name}  ({dur}s, similarity={score:.3f}){backup_note}")

    if report["errors"] > 0:
        print("\nErrors:")
        for r in report["results"]:
            if r["action"] == "error":
                print(f"  {os.path.basename(r['file'])}: {r['error']}")

    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Duplicate Song Splitter — detects and splits back-to-back duplicate audio files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python dedupe.py /music/library --dry-run
  python dedupe.py /music/library
  python dedupe.py /music/library --threshold 0.80
  python dedupe.py /music/library --no-backup --workers 8
        """
    )
    parser.add_argument("folder", help="Root folder to scan recursively")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print findings only — do not modify any files"
    )
    parser.add_argument(
        "--threshold", type=float, default=DEFAULT_THRESHOLD,
        help=f"Similarity threshold (default: {DEFAULT_THRESHOLD}, range: 0–1)"
    )
    parser.add_argument(
        "--no-backup", action="store_true",
        help="Overwrite originals without creating .backup files (use with caution)"
    )
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS,
        help=f"Parallel processing threads (default: {DEFAULT_WORKERS})"
    )
    parser.add_argument(
        "--output", default="split_report.json",
        help="JSON report filename (default: split_report.json)"
    )
    args = parser.parse_args()

    if not os.path.isdir(args.folder):
        print(f"[ERROR] Folder not found: {args.folder}")
        return

    if args.threshold < 0 or args.threshold > 1:
        print("[ERROR] --threshold must be between 0 and 1.")
        return

    if args.no_backup and not args.dry_run:
        confirm = input(
            "⚠️  --no-backup will overwrite files permanently with no recovery option.\n"
            "Type YES to continue: "
        ).strip()
        if confirm != "YES":
            print("Aborted.")
            return

    run(
        root_dir=args.folder,
        threshold=args.threshold,
        dry_run=args.dry_run,
        no_backup=args.no_backup,
        workers=args.workers,
        output=args.output,
    )


if __name__ == "__main__":
    main()
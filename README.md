# MP3 Duplicate Finder (Fingerprint-Based)

A Python tool that scans a folder **recursively** and finds **duplicate audio files** (even if renamed) using **Chromaprint audio fingerprinting** (`fpcalc`).

you have songs with different names but the same song 

then here is your cure


It can:

- Scan folders recursively
- Detect duplicate audio files using acoustic fingerprints (content-based, not filename-based)
- Fingerprint files in **parallel** for fast scanning
- Group duplicates automatically and keep the highest-quality version
- Output a detailed JSON report (including any fingerprinting errors)
- Optionally move duplicates to a separate folder
- Optionally delete duplicates (with confirmation prompt)

---

## How it Works

This tool generates an **audio fingerprint** for each file using **Chromaprint** (`fpcalc`).  
Fingerprints are based on the sound content, not the filename, meaning:

✅ Renamed files are still detected  
✅ Re-encoded files (different bitrate) are often detected  
❌ Heavily edited songs (trimmed/pitched/sped up) may not match

---

## Requirements

### 1. Python
Python **3.8+** recommended.

```bash
python --version
```

---

### 2. Install Python Dependencies

```bash
pip install pyacoustid tqdm
```

---

### 3. Install Chromaprint (`fpcalc`)

The script depends on the `fpcalc` command-line tool:

- `fpcalc.exe` (Windows)
- `fpcalc` (Linux/macOS)

---

## Installing fpcalc (Windows)

**Step 1:** Download Chromaprint for Windows from the official Chromaprint releases page. Extract the archive and locate `fpcalc.exe`, for example:

```
C:\chromaprint\fpcalc.exe
```

**Step 2:** Add Chromaprint to your PATH:

1. Press **Win + R**, type `sysdm.cpl`, press Enter
2. Go to **Advanced → Environment Variables**
3. Under **System Variables**, select **Path → Edit → New**
4. Add your Chromaprint folder (e.g. `C:\chromaprint\`)
5. Click OK and restart your terminal

**Step 3:** Verify installation:

```bash
fpcalc -version
```

---

## Installing fpcalc (Linux / Ubuntu)

```bash
sudo apt install chromaprint-fpcalc
fpcalc -version
```

---

## Installing fpcalc (macOS)

```bash
brew install chromaprint
fpcalc -version
```

---

# Usage

## 1. Basic Scan (JSON Report Only)

```bash
python mp3_duplicate_finder.py "C:\Users\YourName\Music"
```

Generates `duplicate_report.json` in the current directory.

---

## 2. Scan and Move Duplicates

Moves duplicate files to another folder while keeping the best version in place.

```bash
python mp3_duplicate_finder.py "C:\Users\YourName\Music" --move "C:\Users\YourName\Music\DUPLICATES"
```

---

## 3. Scan and Delete Duplicates ⚠️

Deletes duplicates permanently. You will be prompted to type `YES` to confirm before anything is deleted.

```bash
python mp3_duplicate_finder.py "C:\Users\YourName\Music" --delete
```

> ⚠️ Recommended: always use `--move` first to review duplicates before deleting.

---

## 4. Faster Scanning with More Threads

Use `--workers` to run fingerprinting in parallel (default is 4). Increase this on machines with more CPU cores for significantly faster scans.

```bash
python mp3_duplicate_finder.py "C:\Users\YourName\Music" --workers 8
```

---

## 5. Custom Output Filename

```bash
python mp3_duplicate_finder.py "C:\Users\YourName\Music" --output results.json
```

---

## All Options

```
positional arguments:
  folder                Folder to scan recursively

options:
  --output FILE         Output JSON report filename (default: duplicate_report.json)
  --move DEST_FOLDER    Move duplicates into this folder
  --delete              Delete duplicates permanently (requires YES confirmation)
  --workers N           Parallel fingerprinting threads (default: 4)
```

> `--move` and `--delete` cannot be used together.

---

# Output Report Format

```json
{
  "scanned_folder": "C:/Music",
  "total_files_found": 120,
  "duplicate_groups_found": 5,
  "fingerprint_errors": [
    { "file": "C:/Music/broken.mp3", "error": "fpcalc failed" }
  ],
  "groups": [
    {
      "fingerprint": "12345abcde...",
      "keep": {
        "file": "C:/Music/song.mp3",
        "duration": 211
      },
      "duplicates": [
        {
          "file": "C:/Music/old/song_copy.mp3",
          "duration": 211,
          "moved_to": "C:/Music/DUPLICATES/song_copy.mp3"
        }
      ]
    }
  ]
}
```

The `fingerprint_errors` array lists any files that could not be fingerprinted (corrupted, unsupported codec, DRM, too short, etc.) — they are skipped and the scan continues.

---

# Console Summary

After each run, a summary is printed:

```
============================================================
SUMMARY
============================================================
  Folder scanned : C:/Music
  Files found    : 2231
  Fingerprinted  : 2229
  Skipped/errors : 2
  Duplicate groups: 4
  Duplicate files : 6

Duplicate groups:
  [1] Keep: song.mp3  (1 duplicate(s))
       - song_copy.mp3
  [2] Keep: track01.flac  (2 duplicate(s))
       - track01.mp3
       - track01_old.mp3
============================================================
```

---

# Duplicate Selection Rule

For each duplicate group, the script keeps the **largest file** (assumed to be highest quality) and marks the rest as duplicates.

Example:

- ✅ Keep: `song.flac` — 28 MB
- ❌ Duplicate: `song.mp3` — 8 MB
- ❌ Duplicate: `song_128k.mp3` — 3 MB

---

# Supported Audio Formats

- `.mp3`
- `.wav`
- `.flac`
- `.m4a`
- `.aac`
- `.ogg`

---

# Common Issues

### fpcalc not found

```
(fpcalc not found)
```

Chromaprint is not installed or not in your PATH. Install it and verify with:

```bash
fpcalc -version
```

### Some files fail fingerprinting

Files may be skipped if they are corrupted, use an unsupported codec, have DRM, or are too short. Skipped files are listed in the console and recorded in `fingerprint_errors` in the JSON report. The scan continues normally.

### Scan is slow

Try increasing `--workers` to match your CPU core count:

```bash
python mp3_duplicate_finder.py ~/Music --workers 8
```

---

# Safety Tips

- Always run with `--move` first to review what would be removed.
- Only use `--delete` when you are certain — it requires typing `YES` to confirm.
- Keep a backup of your music folder before running any destructive operation.

---

# License

MIT License — freely modify and use this script.
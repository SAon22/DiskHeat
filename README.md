<img src="disklens/assets/disklens.png" width="72" align="right" alt="DiskLens icon">

# DiskLens

A lightweight, read-only disk space analyzer for Windows, in the spirit of WizTree and WinDirStat.
It shows where your storage goes as a stock-market-style treemap, alongside a sortable directory tree,
the largest files, and a breakdown by file type.

- **No admin rights needed.** It only reads metadata through standard Windows APIs.
- **Read-only.** It never writes, moves or deletes your files and makes no network requests.
- **No dependencies.** It is pure Python standard library (Tkinter), and also ships as a single `DiskLens.exe`.

---

## Contents

- [Features](#features)
- [Getting started](#getting-started)
- [Using DiskLens](#using-disklens)
- [Logical vs. allocated size](#logical-vs-allocated-size)
- [Building the executable](#building-the-executable)
- [Development](#development)
- [How it works](#how-it-works)
- [Performance](#performance)
- [Safety and privacy](#safety-and-privacy)
- [Known limitations](#known-limitations)

## Features

**Scanning**
- Scan any drive or folder: pick from the drive list, use Browse, or type a path.
- Live progress shows total and allocated size, file and folder counts, scan time, files/s, errors and skipped links.
  For a whole drive, the progress bar compares the scanned space with the drive's used space.
- **Cancel** at any time. Partial results are kept and labelled as partial.
- Multi-threaded traversal that handles permission errors, files or folders that disappear mid-scan,
  symbolic links, junctions, and paths longer than 260 characters.

**Treemap (Finviz / TradingView heatmap style)**
- Squarified layout. Tile area is proportional to size.
- **Depth 1 or 2.** At depth 2, large folders become "sectors": a header strip with their name and size, and their own
  contents drawn inside.
- Labels are centered and their font size adapts to the tile. They are hidden when they don't fit and never overlap.
- Entries too small to read are grouped into an **Others** tile, so the areas always add up to the folder's size.
- A muted color palette by file category (video, audio, images, documents, archives, disk images, apps & system,
  code, data & logs). A folder takes the color of its largest category, and a legend shows the categories on screen.
- Hover gives a subtle highlight and a tooltip with path, size, allocated size, share and file count.
- Click to select an item in the tree. Double-click to open a folder. Navigate with the breadcrumb or ↑.
- Switch between **Allocated** and **Logical** size.

**Lists and tools**
- **Directory tree** with Size, Allocated, % of parent, Files and Folders. Click a heading to sort.
- **Largest files** (top 1,000), **Extensions** (category, count, size, share) and **Errors** (unreadable paths and why).
- **Duplicate finder**: matches by size, then by a hash of the first 64 KiB, then by a full BLAKE2 hash.
  It reads files only and skips OneDrive online-only files.
- **CSV export** of every folder and file with logical and allocated sizes.
- **Open containing folder in Explorer** from a right-click menu or by double-clicking. **Copy path** is in the same menu.
- **Dark theme** by default, with a light theme available.

## Getting started

### Option 1: Executable (no Python needed)

Run `dist\DiskLens.exe`, or use the **DiskLens** shortcut on your Desktop.
The executable is not stored in the repository; see [Building the executable](#building-the-executable).

### Option 2: From source

Requirements: Windows 10/11 and Python 3.10+ (developed and tested on 3.12) with Tkinter, which the standard python.org installer includes.

```powershell
git clone <repository-url> DiskLens
cd DiskLens
python -m disklens            # open the app
python -m disklens D:\        # open and immediately scan D:\
```

## Using DiskLens

1. Choose a drive or folder in the location box, then press **Scan**. Press **Cancel** to stop early.
2. The summary strip shows total size, allocated size, files, folders and scan time.
3. Explore:
   - **Treemap**: hover for details, double-click a folder to drill down, and use the breadcrumb or ↑ to go back.
     **Depth** switches between one and two levels. **Size** switches between allocated and logical size.
   - **Directory tree**: expand folders and sort by any column. Selecting an item outlines it in the treemap.
   - **Largest files**, **Extensions**, **Duplicates** and **Errors** tabs.
4. Right-click any item to open its folder in Explorer or copy its path.
5. **Export CSV** saves a full report. **Light theme / Dark theme** switches the look.

## Logical vs. allocated size

| Term | Meaning |
|---|---|
| **Size (logical)** | The file's length in bytes, as Explorer's "Size" shows it. |
| **Allocated** | Space actually used on disk. It is rounded up to the volume's cluster size. For NTFS-compressed, sparse and cloud-placeholder (OneDrive "online-only") files, the real figure is read with `GetCompressedFileSizeW`. That reads metadata only and never triggers a download. |

## Building the executable

`build.ps1` produces a single-file, console-less `dist\DiskLens.exe` with PyInstaller and creates a
**DiskLens** shortcut on the Desktop.

```powershell
.\build.ps1                  # run tests, build, create Desktop shortcut
.\build.ps1 -SkipTests       # faster rebuild
.\build.ps1 -RegenerateIcon  # redraw the icon first (packaging\make_icon.py)
.\build.ps1 -NoShortcut      # don't touch the Desktop
```

If PowerShell blocks the script, run it with
`powershell -ExecutionPolicy Bypass -File .\build.ps1`.

Everything stays inside the project folder, and your global Python installation is not modified:

| Folder | Contents |
|---|---|
| `.build-venv\` | Private Python environment with PyInstaller and Pillow. It is created on the first build. |
| `build\` | PyInstaller work files and the generated `.spec`. |
| `dist\` | `DiskLens.exe` |

Build-tool versions are pinned in `packaging/requirements-build.txt`.

## Development

Run the tests:

```powershell
python -m unittest discover -s tests -v     # or: python -m pytest tests
```

The tests cover:
- size aggregation, allocated size and cancellation
- permission errors and disappearing folders
- junction loops, and junctions that point outside the scanned folder
- symlinks (skipped unless Developer Mode allows creating them)
- long paths, largest files, extension stats, duplicates and CSV export
- that a scan leaves every file untouched
- treemap layout, categories and Others grouping

Headless benchmark of the scanning engine:

```powershell
python -m disklens.scanner C:\ [--mem]     # --mem also reports peak memory (slower)
```

### Project structure

```
DiskLens/
├── disklens/
│   ├── __main__.py       # python -m disklens
│   ├── app.py            # Tkinter GUI: toolbar, summary, tree, treemap, tabs, themes
│   ├── scanner.py        # scanning, aggregation, largest files, extensions, duplicates, CSV (no GUI)
│   ├── treemap.py        # squarified layout, file categories, "Others" grouping (no GUI)
│   └── assets/           # disklens.ico (app icon) and disklens.png (preview)
├── packaging/
│   ├── launch.py         # PyInstaller entry point
│   ├── make_icon.py      # draws the treemap icon at every size
│   └── requirements-build.txt
├── tests/
│   └── test_scanner.py
├── build.ps1             # build dist\DiskLens.exe + Desktop shortcut
└── README.md
```

## How it works

- **Traversal.** `os.scandir` on Windows returns size and attributes straight from `FindNextFileW`, so there is
  no extra system call per file. Several worker threads list directories at once, because directory I/O releases the GIL.
  This gave a 1.5× to 5× speedup on cold caches in testing. Cancel is checked for every entry, so it stops within a fraction of a second.
- **Memory.** There is one small `DirNode` (with `__slots__`) per folder. Files are stored as compact parallel arrays:
  a list of names and two `array('q')`, not one object per file.
- **Aggregation.** Folder totals are computed in one bottom-up pass with no recursion. A second pass records each
  folder's dominant file category for treemap colors.
- **GUI.** Heavy work runs in background threads, and the window checks on them every 100 ms. The tree loads
  folders lazily, with each folder's 300 largest files listed. The treemap picks only the largest entries per folder
  (`heapq.nlargest`) and caches them, so folders with millions of files still draw quickly.

## Performance

Measured on the development machine (Windows 11, SSD):

| Scan | Files | Time | Notes |
|---|---|---|---|
| `D:\` full drive | 834k | 11.7 s | ~71k files/s; about 176 MB RAM |
| `C:\` full drive | 1.64M | 70–100 s | many compressed system files need an extra API call each |
| Treemap redraw | — | 25–40 ms | about 100 tiles at depth 2 |
| Folder with 2M files | — | 146 ms first draw, 2 ms after | synthetic test |

## Safety and privacy

- **Read-only.** The app never writes, moves or deletes scanned files.
  Only the duplicate finder opens files, read-only, and it skips cloud placeholders so nothing gets downloaded.
- **Never follows links.** Symbolic links, junctions and mount points (reparse points with the "name surrogate" bit)
  are not followed, so a scan can't loop or leave the selected folder.
- **Offline.** It makes no network requests, and no file information leaves your computer.
- **No admin rights.** Folders you can't read are listed in the **Errors** tab.

## Known limitations

- Hard links are counted once per link, because detecting them would require opening every file.
- Very small files stored inside the NTFS file table are shown as using one cluster (WizTree shows 0).
- Alternate data streams and NTFS metadata files are not counted. Reading them requires direct access to the
  drive's file table, which needs admin rights.
- Slower than WizTree, which reads the drive's file table directly. Speed is comparable to WinDirStat.
- Memory use is roughly 200–230 bytes per file, so about 0.2 GB per million files.
- Inside a depth-2 sector, the header strip takes a little space. Inner tiles are proportional to each other but
  together fill slightly less than the sector's outer rectangle (Finviz works the same way).
- The executable is unsigned, so Windows SmartScreen may warn on first launch ("More info → Run anyway").

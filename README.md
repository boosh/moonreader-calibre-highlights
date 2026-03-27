# Moon+ Reader → Calibre Highlight Importer

Import highlights from [Moon+ Reader](https://www.moondownload.com/) into Calibre's native annotation system. Supports both per-book `.mrexpt` exports and full `.mrstd` backups. Highlights appear inline in the Calibre e-book viewer with correct positioning, chapter labels, and colours.

## Requirements

- [Calibre](https://calibre-ebook.com/) (must be run via `calibre-debug`)
- EPUB books already added to your Calibre library
- `.mrexpt` highlight export files **or** a `.mrstd` full backup from Moon+ Reader

## Usage

> **Note:** On a Mac try passing the full path to `calibre-debug`, e.g. `/Applications/calibre.app/Contents/MacOS/calibre-debug`

### Full backup (`.mrstd` — imports all books at once)

```bash
calibre-debug -e import_moonreader.py -- \
  --mrstd backup.mrstd \
  --library ~/Calibre\ Library
```

The script extracts all highlights from the backup's internal database, groups them by book, and imports each book that exists in your Calibre library. Books not found are listed at the end.

### Single book (`.mrexpt`)

```bash
calibre-debug -e import_moonreader.py -- \
  --mrexpt "Alice in Wonderland_1225.mrexpt" \
  --library ~/Calibre\ Library \
  --title "Alice in Wonderland"
```

### Batch import (directory of `.mrexpt` files)

```bash
calibre-debug -e import_moonreader.py -- \
  --mrexpt-dir ./exports \
  --library ~/Calibre\ Library
```

### Dry run

Preview what would be imported without modifying the library:

```bash
calibre-debug -e import_moonreader.py -- \
  --mrstd backup.mrstd \
  --library ~/Calibre\ Library \
  --dry-run
```

### Verbose output

See per-highlight match/unmatch details:

```bash
calibre-debug -e import_moonreader.py -- \
  --mrstd backup.mrstd \
  --library ~/Calibre\ Library -v
```

## Options

| Flag | Description |
|---|---|
| `--mrstd FILE` | Path to a `.mrstd` full backup file (imports all books) |
| `--mrexpt FILE` | Path to a single `.mrexpt` file |
| `--mrexpt-dir DIR` | Directory containing `.mrexpt` files (batch mode) |
| `--library DIR` | Path to Calibre library |
| `--title TITLE` | Override book title for library matching (single `.mrexpt` mode) |
| `--dry-run` | Preview without writing to library |
| `-v`, `--verbose` | Detailed per-highlight logging |

Only one of `--mrstd`, `--mrexpt`, or `--mrexpt-dir` can be used at a time.

## How it works

1. Parses the input file to extract highlights (text, colour, position, notes)
   - `.mrexpt`: text-based per-book export format
   - `.mrstd`: zip archive containing Moon+ Reader's SQLite database (`mrbooks.db`)
2. Finds matching books in the Calibre library by title
3. Searches each highlight's text in the EPUB content using flexible regex matching
4. Generates EPUB CFI positions that match Calibre's viewer format
5. Injects annotations via Calibre's `set_annotations_for_book` API

## Colour mapping

| Moon+ Reader | Calibre |
|---|---|
| Yellow | Yellow (builtin) |
| Orange | Orange (custom `#FF9200`) |
| Red | Pink (builtin) |
| Green | Green (builtin) |
| Blue | Blue (builtin) |
| Purple | Purple (builtin) |

## Notes

- The script must be run via `calibre-debug` to access Calibre's internal libraries
- Book matching is case-insensitive substring search; use `--title` if the Moon+ Reader title differs from Calibre's
- Bookmarks (zero-length highlights) are skipped
- Chapter grouping in the viewer sidebar uses the EPUB's NCX table of contents

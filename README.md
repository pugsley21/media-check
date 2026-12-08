# Media Check

A small Docker app that scans a media library for video and JPEG files that are empty, cut short or won't open, and lists them on a web page. It's built for the files you end up with when a drive fills up mid-download or a copy gets interrupted: 0-byte files, half-written MKVs, MP4s with no index and artwork that stops halfway down.

![Media Check screenshot](docs/screenshot.png)

## Features

- Finds 0-byte video and JPEG files
- Finds truncated MP4, MKV and AVI files by reading the header and decoding the start and the end of each file
- Finds truncated or corrupt JPEGs, and files named `.jpg` that are actually HEIC, PNG and so on
- Optional deep scan that decodes every video in full to catch damage in the middle of a file
- Only re-checks new or changed files after the first scan, so daily scans are quick
- Automatic scans on a schedule
- Web page with Bad / Warning / OK counts, filters, search, CSV export and a recheck button per file
- Read-only access to your media
- Also runs as a standalone command-line script, no Docker needed

## Installation

### Docker Compose

1. Copy `docker-compose.yml` from this repo into a new folder on your Docker host.
2. Change `/path/to/tv` to your library folder. Add more folders if you want, and list each one in `MEDIA_PATHS`.
3. Set `user:` to the UID:GID that owns the folder (run `id` on the host). The results database is written to `./data` as that user.
4. Start it:

```bash
mkdir -p data && docker compose up -d
```

5. Open `http://your-host:7700` and click **Scan new/changed**.

The image is published for `linux/amd64` and `linux/arm64`.

### Build it yourself

```bash
git clone https://github.com/pugsley21/media-check.git
cd media-check
docker build -t media-check:latest .
```

Then use `image: media-check:latest` in the compose file, or swap the `image:` line for `build: .`.

### Standalone script

`checker.py` runs without the web app. It needs Python 3.9+, `ffmpeg` and `ffprobe` on the PATH, and Pillow for full JPEG checks (`pip install pillow`).

```bash
python3 checker.py /path/to/tv /path/to/movies -j 4 --problems-only -o report.csv
```

Add `--deep` to fully decode every video. On Windows, point it at ffmpeg with `--ffmpeg-dir C:\ffmpeg\bin` if it's not on the PATH.

## Usage

- **Scan new/changed** checks files that are new, or have changed size or date since the last scan. The first run checks everything.
- **Rescan all** re-checks every file.
- **Deep scan** fully decodes every video. This is slow because it reads and decodes every byte of every video, so a large library can take days. Use it on purpose, not on a schedule.
- Click a count to filter by status, use the dropdown to show only videos or only images, and type in the search box to filter by path or issue.
- **Recheck** re-tests a single file, for example after you've replaced it. If the file is gone, it's removed from the list.
- **Export CSV** downloads whatever the current filter shows.

Paths on the page are the paths inside the container, so `/tv/...` means whatever you mounted at `/tv`.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `MEDIA_PATHS` | `/media` | Comma-separated folders to scan, as mounted inside the container |
| `JOBS` | `4` | Files checked in parallel. Keep it at 4 or lower for network shares and USB drives |
| `SCAN_INTERVAL_HOURS` | `0` | Run a new/changed scan every N hours. `0` turns it off |
| `SCAN_ON_START` | `false` | Run a new/changed scan when the container starts |
| `EXCLUDE_DIRS` | see below | Comma-separated folder names to skip anywhere in the tree |
| `DB_PATH` | `/data/media_check.db` | Where results are stored |
| `TZ` | | Your time zone, eg `Europe/London` |

By default it skips `@eaDir`, `#recycle`, `$RECYCLE.BIN`, `System Volume Information`, `.Trash-1000` and `.AppleDouble`, plus any macOS `._` files. Setting `EXCLUDE_DIRS` replaces that list.

## What it checks

| Check | Result |
|---|---|
| File is 0 bytes | Bad |
| Video can't be opened, or has no video stream | Bad |
| MP4 or AVI header says the file should be bigger than it is | Bad |
| Video header promises more frames than the file holds | Bad |
| Nothing decodes at the start, or in the last 15 seconds | Bad |
| Decoder reports the file ended early | Bad |
| Other decode errors near the end | Warning |
| No duration in the header | Warning |
| File ends in a block of null bytes | Warning |
| JPEG is truncated or won't decode | Bad |
| `.jpg` file that isn't an image at all | Bad |
| `.jpg` file that's actually another image type (HEIC, PNG, WebP...) | Warning |

Video extensions: `.mp4 .m4v .mkv .avi .mov .wmv .ts .webm .mpg .mpeg`. Image extensions: `.jpg .jpeg`.

## Notes

- There's no login. Keep it on your local network or behind a reverse proxy with authentication.
- A normal scan reads only a small part of each video, so damage in the middle of a file won't show up until you run a deep scan.
- If your library is on a network share mounted on the host, and the share is remounted while the container is running, restart the container so it sees the share again.
- Plenty of players handle a HEIC file named `.jpg` fine, which is why that's only a warning.

## License

MIT

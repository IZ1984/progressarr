# Progressarr

**See how far your Radarr and Sonarr imports have got.**

Radarr and Sonarr tell you an import has *started*. They do not tell you how much of
the file has been moved, how fast it is going or when it will finish. With big files
moving between drives that can mean an hour of staring at a spinner.

Progressarr is a small page that shows it live:

- a **percentage wheel** for every film or episode being moved right now, with the
  size moved, the speed and the time left
- a **Waiting** list of downloads that have not started importing, with the reason it was not imported and the drive and folder it was going to (the reason is read from the app's log)
  the app gives (for example "Not enough free space"). The moment one starts
  moving, it becomes a wheel
- a **Finished** list, with how long each import took, and a **Clear finished**
  button to empty it
- a **log file** with a line a minute for each import

It works out the percentage by comparing the size of the file arriving in your
library folder with the size of the file in your download folder.

## What it does and does not do

- It **only reads**. Every request it sends to Radarr and Sonarr is a read. It
  cannot start, stop, change or delete anything.
- **Clear finished** empties Progressarr's own list and nothing else. Radarr,
  Sonarr and your files are not touched, and the log file keeps its lines.
- The **Settings** page changes Progressarr's own settings and nothing else:
  where Radarr and Sonarr are, and how often to ask them.
- It needs **no access to your media or download folders**. It asks Radarr and
  Sonarr for the file sizes.
- It has no login of its own. Keep it on your home network and do not open its
  port to the internet.

## Due in

The **Due in** page lists everything downloading, waiting, stuck or held, and for each drive how
much is coming, how much is free, and how much old files being replaced will give back. Where
the same film or episode is queued twice, one copy is counted. It is a list only.

## Moves

The **Moves** page is a kept record of every film and show that Radarr or Sonarr has moved from
one drive (library folder) to another: from where, to where, when, how long it took and how big it
is. The apps have no history of this, only a log they empty after a few days, so Progressarr reads
the move lines from that log and saves them in `moves.json` in its settings folder. That also picks
up moves made while Progressarr was off, and those still in the log from before you installed it.
Renames within one folder are left out, and so are files you move yourself outside the apps.

## Leftovers

The **Leftovers** page lists files and folders still sitting in the download folder that
Radarr and Sonarr have finished with, with their sizes. It is a list only: nothing is moved
or deleted. Anything still in a queue, held or set aside, or changed in the last two hours is
not counted. SABnzbd is not asked, so check anything you downloaded by hand.

## Run it with Docker

```yaml
services:
  progressarr:
    image: ghcr.io/iz1984/progressarr:latest
    container_name: progressarr
    environment:
      - TZ=Etc/UTC
      - RADARR_URL=http://radarr:7878
      - RADARR_API_KEY=your-radarr-key
      - SONARR_URL=http://sonarr:8989
      - SONARR_API_KEY=your-sonarr-key
    volumes:
      - /path/to/progressarr/config:/config
    ports:
      - 9797:9797
    restart: unless-stopped
```

Then open `http://your-server:9797`.

The API key of each app is under **Settings > General > API Key**. You can use
only Radarr or only Sonarr: leave the other one out.

You can also leave all four lines out, start it, and fill them in on the
**Settings** page instead.

### The Settings page

**Settings**, in the top bar, has the same things on screen:

- the address and API key of Radarr and of Sonarr, each with a **Test** button
- how often it asks the apps
- the theme
- a button to go back to the settings the container was started with

Press **Save** and it reconnects at once: no restart. What you save is written to
`settings.json` in the config folder, so it survives a restart, and it wins over
the lines in the compose file from then on.

API keys are never shown again once saved, and never sent to the page. A saved
key belongs to the address it was saved for: point the address at another machine
and the key is dropped, so it cannot be sent somewhere it was not meant for.

The page has no login. If you would rather it could not be changed from a
browser, set `PROGRESSARR_LOCK_SETTINGS=true`: the page then only shows the
settings.

### What else it shows

- **Drive space**: a bar for each drive Radarr and Sonarr keep files on, red when
  it drops below the limit you set (50 GB to start with).
- **Moving to another drive**: when you move a movie or series to another folder
  in Radarr or Sonarr, it gets a wheel too, with from and to, speed and time left.
- **What it is waiting for**: before a file starts arriving it says why, for
  example that the old file is being moved to the recycle bin.
- **Not enough free space**: which drive, and how much to clear.
- **Phone messages** (off until you type an address): a plain-text POST when an
  import finishes, fails or gets stuck. Made for [ntfy](https://ntfy.sh) topics.
  The message holds the film or episode name, so it leaves your network if you use
  a public server.

### Settings at start-up

| Setting | Default | What it is |
|---|---|---|
| `RADARR_URL` | none | Address of Radarr as this container reaches it |
| `RADARR_API_KEY` | none | Radarr's API key |
| `SONARR_URL` | none | Address of Sonarr as this container reaches it |
| `SONARR_API_KEY` | none | Sonarr's API key |
| `NOTIFY_URL` | none | Where phone messages are sent; empty means off |
| `LOW_SPACE_GB` | `50` | A drive with less free than this shows red |
| `PROGRESSARR_PORT` | `9797` | Port of the page |
| `POLL_SECONDS` | `15` | How often it reads the apps (5 or more) |
| `PROGRESSARR_CONFIG` | `/config` | Folder for the log, the finished list and saved settings |
| `PROGRESSARR_LOCK_SETTINGS` | off | `true` makes the Settings page read-only |
| `TZ` | UTC | Time zone for the times in the log |

If an API key is left empty, Progressarr asks the app for it the same way the
app's own web page does. That only works when the app does not ask for a login
from Progressarr's address, so setting the key is the dependable way.

### Building the image yourself

```sh
docker build -t progressarr .
```

## Run it without Docker

It needs Python 3.9 or newer and nothing else.

```sh
RADARR_URL=http://localhost:7878 RADARR_API_KEY=... python -m progressarr
```

## The log

`config/logs/progressarr.log`, also shown at the bottom of the page:

```
2026-01-01 21:45:29 | Radarr | STARTED | Some Film (2001) | 54.41 GB
2026-01-01 21:46:29 | Radarr | Some Film (2001) |  72.1% | 39.20 GB of 54.41 GB | 22.1 MB/s | about 11 min left
2026-01-01 21:58:02 | Radarr | FINISHED | Some Film (2001) | 54.41 GB in 2 h 25 min
```

## Good to know

- A move **within one drive** is instant, so it goes straight to Finished without
  a wheel.
- If the apps are set to **copy or hardlink** instead of move (usual for
  torrents), a multi-file season pack shows the progress of the file being copied
  rather than of the whole pack.
- "Quiet" on a wheel means the file size has not changed for a minute and a half.
  The app may be checking the file, or the disk may be busy.
- Tested with Radarr 7 and Sonarr 4.

## Themes

Sixteen themes, picked from the menu at the top right. The choice is remembered
in your browser.

## Tests

```sh
python -m unittest discover tests
```

## Licence

MIT. See [LICENSE](LICENSE).

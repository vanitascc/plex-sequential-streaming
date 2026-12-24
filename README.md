# Plex Sequential Streaming

Watch movies and episodes **while qBittorrent is still downloading them**. Sonarr and Radarr keep working as usual: when the download finishes they import it, and it shows up in Plex.

```
Plex Watchlist → Seerr → Sonarr/Radarr → qBittorrent ──► Plex Sequential Streaming (watch now, :8282)
                                                    └──► finished → import → Plex
```

## What it does
- Shows every in-progress torrent that has video files, with posters and titles from the Sonarr/Radarr queue.
- When you pick a file, it switches that torrent to **sequential download, first and last pieces first**, and gives that file top priority. Your other downloads keep normal behaviour.
- **Blocking byte server** (`/raw/...`): serves the partial file with HTTP Range support. When a player asks for bytes that aren't downloaded yet, it waits for qBittorrent to finish those pieces (checked against qBittorrent's piece map) instead of failing.
- **Browser player**: ffmpeg turns the stream into HLS on the fly.
  - H.264 8-bit video is copied as-is. HEVC, 10-bit, AV1 and similar are converted to H.264 with **VAAPI** (Intel iGPU), falling back to libx264. Anything above 1080p is scaled down.
  - Audio is converted to stereo AAC. You can choose the audio track (e.g. Japanese or English on dual-audio releases).
  - Subtitles: embedded text subtitles (SRT/ASS) and subtitle files shipped in the torrent are shown as WebVTT. Image-based subtitles (PGS/VobSub) need VLC.
  - The timeline shows what's **downloaded**, what's **ready to play**, and how far you've **watched**. Jumping past the downloaded part waits for those pieces.
  - It remembers where you stopped watching, per file.
- **Open in VLC**: a signed stream link (plus a `.m3u` file) that plays every codec and subtitle format with no conversion, using the same waiting behaviour.
- A playable-time estimate compares download speed with the video's bitrate and says whether it's safe to start now.

## Install
Requirements: Linux with systemd, Python 3.10+ (with `python3-venv`), `ffmpeg`/`ffprobe`, and qBittorrent with the Web UI enabled. Sonarr/Radarr and Plex are optional but recommended (titles/posters and Plex sign-in). For hardware transcoding, an Intel/AMD GPU with VAAPI drivers.

```
git clone https://github.com/vanitascc/plex-sequential-streaming.git
cd plex-sequential-streaming
sudo ./install.sh
sudo nano /var/lib/plex-sequential-streaming/config.env   # fill in qBittorrent / Sonarr / Radarr
sudo systemctl restart plex-sequential-streaming
```
The service runs as the user who ran `sudo`. Override with `sudo PSS_USER=someuser PSS_GROUP=somegroup ./install.sh`. To update, `git pull` and run `sudo ./install.sh` again (your config is kept).

## Limits
- qBittorrent's API can only make downloads sequential. It can't prioritize specific pieces, so jumping far ahead waits for the download to get there, and one slow peer can briefly hold back the next piece.
- Nothing is cached between sessions. Each Play or jump starts a new ffmpeg conversion from that point.

## Layout (same as Sonarr/Radarr)
| | |
|---|---|
| App | `/opt/plex-sequential-streaming` (Python venv + aiohttp, static UI, vendored hls.js 1.7.5) |
| Config | `/var/lib/plex-sequential-streaming/config.env` (mode 600, see `config.env.example`) |
| Temp HLS | `/var/lib/plex-sequential-streaming/transcode/` (deleted when a session goes idle for 2 minutes, and on restart) |
| Service | `plex-sequential-streaming.service`, runs as the installing user (group `media` if it exists), port **8282** |

Logs: `journalctl -u plex-sequential-streaming -f`

## Config notes
- qBittorrent runs in Docker, so `PSS_PATH_MAP` translates its paths (e.g. `/downloads`) to host paths (e.g. `/mnt/storage/torrents`). Format: `container=host`. Leave empty if qBittorrent runs on the host.
- The qBittorrent credentials are the same ones Sonarr/Radarr use for their download client.
- **Sign-in** (`PSS_AUTH=plex`, the default): "Sign in with Plex" uses the official plex.tv PIN flow, so your Plex password never touches this app. After sign-in, it checks with plex.tv that the account can access *your* Plex server (matched by the server's `machineIdentifier`). `PSS_PLEX_ALLOW=shared` lets in you and anyone you share the server with. `owner` lets in only you. The Plex token isn't stored. A signed, HttpOnly session cookie lasts 30 days.
- `PSS_PASSWORD`, if set, is offered on the login page as a backup for when plex.tv is down. Remove it to allow Plex sign-in only. `PSS_AUTH=password` turns off Plex sign-in.
- `/raw` and `/m3u` links carry an HMAC token so VLC can open them without signing in. `/hls/<session>` URLs use random 128-bit session IDs.

## Updating hls.js
```
cd /tmp && npm pack hls.js@1 && tar xzf hls.js-*.tgz && cp package/dist/hls.min.js /opt/plex-sequential-streaming/static/
```

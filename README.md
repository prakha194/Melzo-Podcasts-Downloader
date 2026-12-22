<p align="center">
  <img src="icon.png" alt="Spotify Podcast Downloader (RSS)" width="140">
</p>

<h1 align="center">Spotify Podcast Downloader (RSS)</h1>

<p align="center">
  <b>Podcast episodes for Melzo, from the podcast's own feed.</b><br>
  No Spotify login, no DRM: the episode is matched to the show's public RSS feed and that
  feed's audio file is what gets downloaded.
</p>

---

## Install

1. Melzo → **Settings → Extensions → Store**, install from
   `https://github.com/prakha194/Melzo-Podcasts-Downloader`
2. Play a podcast episode and use **Download**.

## How it works

1. **Title** — the episode title Melzo already passes in (`track.title`). The Spotify embed
   page is tried first as a bonus, but Melzo refuses every `spotify.com` host, so that call is
   wrapped and simply skipped when it cannot answer.
2. **Feed** — the title is looked up in Apple's podcast index
   (`itunes.apple.com/search?media=podcast&entity=podcastEpisode`), which returns the show's
   `feedUrl`.
3. **Enclosure** — the feed is parsed for the item whose title matches, and its `<enclosure>`
   is returned as the download: `m4a` when the file is `.m4a` or `audio/mp4`, `mp3` otherwise.
   Video enclosures are skipped.

Melzo then downloads that file itself, checks it and keeps it offline.

## Permissions

| Action | Why |
|---|---|
| Provide downloads (**critical**) | Finds the public RSS audio file for a Spotify podcast episode |
| Use the internet | Asks Apple's podcast index and the feed host for the episode's audio |

Hosts: `itunes.apple.com` and any host — a podcast feed can live anywhere, so `*` is needed.

## Limits worth knowing

- **Spotify's own pages cannot be read.** Melzo refuses `spotify.com` and its subdomains
  whatever the manifest asks, so the extension works from the feed, not from Spotify.
- **Matching is by title.** An episode whose feed title differs from the one Melzo shows falls
  back to the first audio enclosure of the matched feed.
- **Episodes only.** A `spotify:track:` uri returns nothing, by design.
- **The show's feed must be in Apple's index.** A private or unlisted feed is not found.

## Backend

`backend/` is the podcast server: FastAPI, yt-dlp with the bgutil POT provider, and JioSaavn.

```
backend/
├── main.py           /health, /api/analyze, /api/spotify/episode, /api/jiosaavn/search,
│                     /api/proxy (signed), /api/merge (ffmpeg)
├── innertube.py      not used by main.py 1.2.0
├── requirements.txt
├── Dockerfile        Node 22 + bgutil, POT server on 127.0.0.1:4416, then uvicorn
└── render.yaml       Docker build, health check /health
```

Run it locally:

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

Deploy: Render → New → Web Service → this repo, **Root Directory** `backend`, **Dockerfile Path**
`Dockerfile`. Environment: `TOKEN_SECRET` (generated), `PORT`, `YTDL_COOKIES_CONTENT` (cookie text).

## Files

```
manifest.json   id, name, version, actions, hosts
main.js         the download-source hook
icon.png        256 × 256
backend/        the server above
```

## Licence

The code is the author's own. No third-party code is included.

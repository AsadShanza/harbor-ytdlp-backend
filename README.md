# Harbor Work — Separate YouTube `yt-dlp` Backend

Standalone Dockerized FastAPI service for downloading YouTube videos (`1080p`/`720p`/etc. merged via `ffmpeg`) and `mp3` audio, with built-in **PO Token (`bgutil-ytdlp-pot-provider`)** and **Node.js JS runtime** support.

Harbor Work's existing Cobalt integration handles Instagram and TikTok separately.

---

## Verified Free Hosting Platform (No Credit Card / No Subscription)

Platform check before deployment:
- **Render (`render.com`) Free Web Service:** Supports custom **Docker** (`Language: Docker` using this `Dockerfile`) on the **Free** instance plan **without entering a credit card or subscription** (`750` free instance hours/month, `512 MB RAM`, `0.1 vCPU`, ephemeral disk, suspends instead of billing if free limits are exceeded).
- **Platforms excluded by no-card / no-subscription rule:**
  - *Hugging Face Spaces (Docker SDK):* Requires a paid `PRO` subscription (`$20/mo`) to run Docker Spaces.
  - *Koyeb:* Requires a credit/debit card (`$29` verification hold) at signup.
  - *Northflank / Fly.io / Railway / Google Cloud Run:* Require a payment method, trial credits, or billing account.

### Important Render Free-Tier Trade-offs
1. **Cold Starts:** Free services spin down after 15 minutes of inactivity and take ~30–60 seconds to wake on the next request.
2. **512 MB RAM Limit:** `MAX_CONCURRENT_DOWNLOADS=1` and `concurrent_fragment_downloads=1` are set by default so `ffmpeg` + Node.js + `bgutil-pot` + Python stay within 512 MB RAM. Keep `MAX_FILESIZE_MB=350` (or lower) for free-tier stability.
3. **YouTube Datacenter IP Bot Checks:** Even with `bgutil-ytdlp-pot-provider` running automatically inside the container, shared cloud IPs can occasionally trigger YouTube's `"Sign in to confirm you're not a bot"` check. If that happens, set optional `YT_COOKIES_B64` in Render environment variables using a throwaway account's cookies.

---

## Deploy to Render (Free, No Card)

1. Push the `ytdlp-backend/` directory to its own GitHub repository (or keep it as a root directory `ytdlp-backend` in a repo).
2. In Render Dashboard: **New + → Web Service** → connect your repository.
3. Configure:
   - **Language / Runtime:** `Docker`
   - **Root Directory:** `ytdlp-backend` (if in a monorepo, otherwise blank)
   - **Instance Type:** `Free ($0/month)`
   - **Health Check Path:** `/health`
4. Add **Environment Variables** in Render:
   - `YTDLP_API_KEY`: a long random secret (generate with `openssl rand -hex 32`)
   - `MAX_CONCURRENT_DOWNLOADS`: `1`
   - `MAX_FILESIZE_MB`: `350`
   - *(Cookieless datacenter IP fix)* `YT_PROXY`: optional residential/ISP proxy URL (`http://user:pass@host:port` or `socks5://...`) so YouTube traffic exits through a clean non-datacenter IP without exporting Google account cookies.
   - *(Alternative)* `YT_COOKIES_B64`: base64-encoded Netscape `cookies.txt` from a **secondary/burner** Google account (`base64 -w0 cookies.txt` on Linux, or `base64 -i cookies.txt | tr -d '\n'` on macOS). Stored strictly in Render env vars, written only to an ephemeral `0600` temp file during the request, and deleted immediately afterward.
   - *(Optional)* `YT_PLAYER_CLIENTS`: comma-separated client override (e.g. `mweb,tv,web_safari`)
5. Deploy and note your permanent Render URL (e.g. `https://your-service.onrender.com`).

---

## Local Docker Test

```bash
cd ytdlp-backend
docker build -t harbor-ytdlp .
docker run --rm -p 8080:8080 \
  -e PORT=8080 \
  -e YTDLP_API_KEY="test-secret" \
  harbor-ytdlp
```

Verify health & download:

```bash
curl -s http://127.0.0.1:8080/health

curl -X POST http://127.0.0.1:8080/download \
  -H "Authorization: Bearer test-secret" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://www.youtube.com/watch?v=dQw4w9WgXcQ","mode":"video","quality":"720"}' \
  --output test.mp4
```

---

## API Endpoints

- `GET /health` — Health check (`yt-dlp` version and PO Token config status).
- `POST /info` — Requires `Authorization: Bearer <YTDLP_API_KEY>`. Body: `{"url": "..."}`. Returns video metadata.
- `POST /download` — Requires `Authorization: Bearer <YTDLP_API_KEY>`. Body: `{"url": "...", "mode": "video" | "audio", "quality": "best" | "1080" | "720" | "480" | "360"}`. Streams `.mp4` or `.mp3` bytes with `Content-Disposition: attachment`.

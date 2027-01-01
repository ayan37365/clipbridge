# ClipBridge

Minimal, local-first Android-to-macOS link and clipboard bridge. Sends a URL or short text snippet from Android to macOS without a chat app.

## Files

- `server.py` — FastAPI backend (`POST /clip`, `GET /clips?since=<id>`, `GET /health`), SQLite retention (last N clips + TTL), `X-Clip-Token` auth, per-IP rate limiting, explicit local CORS.
- `receiver.py` — Stdlib-only macOS receiver that polls `GET /clips`, deduplicates by clip ID, prints/notifies incoming items, and copies/opens only on explicit action (or `--auto-copy` opt-in). Never auto-opens URLs.
- `test_app.py` — Pytest suite for auth, validation, retention, TTL, polling, rate limiting, CORS, and receiver behavior.
- `.env.example` — Environment variable template.

## 1. Setup & Run Server (macOS)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Generate a strong token and paste it into CLIP_TOKEN in .env:
python3 -c "import secrets; print(secrets.token_urlsafe(32))"

python3 server.py
```

By default the server binds to `0.0.0.0:8000` (configurable via `HOST` and `PORT` in `.env`).

Quick check:

```bash
curl http://127.0.0.1:8000/health
```

## 2. Run macOS Receiver

In a second terminal (uses Python stdlib only — no venv required):

```bash
python3 receiver.py --from-now
```

- Default behavior: prints incoming clips and shows a macOS notification banner. Does **not** overwrite your clipboard and **never** auto-opens URLs.
- Interactive commands:
  - `c` / `c <id>` — copy latest (or specific) clip to macOS clipboard (`pbcopy` / `NSPasteboard`)
  - `o` / `o <id>` — open latest (or specific) `http://` or `https://` URL in your default browser
  - `l` — list recent clips
  - `q` — quit
- Explicit opt-in flags:
  - `--auto-copy` — automatically copy every new incoming clip to clipboard
  - `--no-notify` — disable macOS notification banners
  - `--url http://<server-ip>:8000` — override server URL
  - `--once` — poll once and exit

## 3. Android Sender: HTTP Shortcuts (Zero-Build Path)

1. Install **HTTP Shortcuts** from Google Play or F-Droid.
2. Create a **New Variable**:
   - Name: `shared_text`
   - Type: **Constant**
   - Enable **"Allow Share"** (or check **"Receive from Share Sheet"**) so Android routes shared text/URLs into it.
3. Create a **New Shortcut** (e.g., `Send to Mac`):
   - **Method:** `POST`
   - **URL:** `http://<YOUR_MAC_LAN_IP>:8000/clip`
   - **Request Headers:**
     - `Content-Type`: `application/json`
     - `X-Clip-Token`: `<your CLIP_TOKEN from .env>`
   - **Request Body Type:** Custom Text (`application/json`)
   - **Request Body:**
     ```json
     {"text": "{{shared_text}}", "source": "android"}
     ```
     *(Use HTTP Shortcuts' variable picker `{}` to insert `shared_text` so it properly references the variable; enable JSON-escaping on the variable if available, or use HTTP Shortcuts' built-in JSON body editor.)*
4. Enable **"Share Text"** / **"Receive from Share Sheet"** in the shortcut's Trigger / Sharing settings.
5. Usage: Share any link or selected text from Chrome/any app -> **HTTP Shortcuts** -> **Send to Mac**.

## 4. LAN IP Discovery & DHCP Caveats

Find your Mac's current LAN IP:

```bash
ipconfig getifaddr en0
```

*(Try `en1` if using Ethernet/a USB adapter.)*

**DHCP caveats:**
- Routers assign LAN IPs dynamically, so your Mac's IP can change after reboot or lease renewal and break a hardcoded URL in HTTP Shortcuts.
- **Fix on home Wi-Fi:** Assign a DHCP reservation (static lease) for your Mac in your router settings.
- **Alternative:** Use your Mac's mDNS hostname (e.g., `http://my-mac.local:8000`, found via `scutil --get LocalHostName`). Note: some Android setups or guest/campus networks block mDNS.
- Check macOS Firewall allows incoming connections to Python if prompted.

## 5. Security: Why Plain HTTP Is Only for Trusted Home LANs

Do **not** use plain HTTP with `X-Clip-Token` on public, coffee-shop, office, or campus Wi-Fi:
- Plain HTTP sends both your `X-Clip-Token` and every shared link/snippet in cleartext to anyone able to sniff or ARP-spoof the local network.
- Campus/public Wi-Fi often enforces client isolation (breaking direct LAN IP reachability anyway) and exposes you to untrusted peers on the same subnet.

**On untrusted or campus Wi-Fi, use one of:**
1. **Tailscale (recommended):** Install Tailscale on both your Mac and Android, bind `HOST=<your-tailscale-ip>`, and point HTTP Shortcuts to your Mac's Tailscale IP or MagicDNS name. Traffic is end-to-end encrypted with WireGuard and works across networks without opening router ports.
2. **HTTPS with `mkcert` (trusted local LAN):** Generate a local CA and server cert (`mkcert <mac-lan-ip> my-mac.local`), install the `mkcert` root CA on Android, and run uvicorn with `--ssl-keyfile` / `--ssl-certfile` (keep `*.pem` / `*.key` out of git — already in `.gitignore`).

## 6. Run Tests

```bash
pip install -r requirements-dev.txt
pytest -v
```

## Non-Goals

No user accounts, cloud relay, billing, Electron app, background Android clipboard scraping, social feed, or automatic opening of arbitrary URLs.

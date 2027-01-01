# Tealeaf

A quiet pomodoro garden for studying, alone or together.

- **Focus:** each task has its own number of sessions, session length and break length (default 25 / 5).
  New tasks are created in a popup window.
- **Accounts:** sign up with e-mail (confirmation link), or with Google or Discord. Every account has its own
  history, documents, chat and rooms.
- **Profiles:** add a display name, picture and bio. Signed-in people who share a room with you can open your profile;
  your e-mail is never shown.
- **Rooms:** open a room, send the invite link, then chat, talk, use the camera, share your screen and watch a
  YouTube video in sync.
- **Documents:** upload PDF, Word, PowerPoint, Excel, HTML, Markdown, text, code, CSV. Click a file to read it in a
  window (with search). The chatbot can answer general questions, offer supportive conversation, or answer from
  relevant passages in your files, explaining those in its own words and in the language of your question.
  File-based answers cite their sources.
- **Scenery:** pick a background or upload your own picture (Settings).

Stack: Flask, PostgreSQL, ChromaDB, Ollama, Socket.IO and WebRTC, run with Docker Compose.

## 1. Run it on your PC

1. Create the settings file. Copy `.env.example` to `.env` (or add its new lines to your existing `.env`) and set a
   real `POSTGRES_PASSWORD` and `SECRET_KEY` (any long random text). If you leave `SECRET_KEY` out, the app makes a private one and keeps it in the data volume.
   Keep the same `POSTGRES_*` values as before if you want to keep your old data.
2. Install Ollama and pull the model (needed for the chatbot only):
   ```
   ollama pull qwen3.5:4b
   ```
   If the web container cannot reach Ollama on Windows: run `setx OLLAMA_HOST 0.0.0.0` once, then restart Ollama.
3. Start everything:
   ```
   docker compose up -d --build
   ```
   The first build is large (PyTorch). The first document upload downloads an embedding model (about 470 MB), kept
   in the `hfcache` volume.
4. Open http://localhost:5000 and sign up (passwords need at least 8 characters).

After a reboot: start Docker Desktop, then `docker compose up -d`. Your data lives in Docker volumes and survives
`docker compose down` (but not `docker compose down -v`).

## 2. The e-mail confirmation link

Without an e-mail service nothing can be delivered, so the link is only written to the server log:

```
docker compose logs web
```

Look for the line `/verify/...` and open it in your browser. For testing on your own PC you can also set
`DEV_SHOW_VERIFY_LINK=1` in `.env`: the link is then shown on the page (never use this on a public site).

To send real e-mails put an SMTP account in `.env`. Example with Gmail (turn on 2-step verification, then create an
"App password"):

```
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USER=you@gmail.com
SMTP_PASSWORD=your-16-letter-app-password
SMTP_FROM=you@gmail.com
```

## 3. Sign in with Google and Discord

The buttons only appear when the keys are in `.env`. You create the keys yourself (free):

**Google**
1. https://console.cloud.google.com > create a project > APIs & Services > OAuth consent screen (External; add
   yourself as a test user while testing).
2. Credentials > Create credentials > OAuth client ID > Web application.
3. Authorized redirect URI: `http://localhost:5000/auth/google/callback`
   (add `https://YOUR-PUBLIC-ADDRESS/auth/google/callback` too if you use a tunnel or domain).
4. Copy the ID and secret into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.

**Discord**
1. https://discord.com/developers/applications > New Application > OAuth2.
2. Redirects: `http://localhost:5000/auth/discord/callback` (plus your public address if you use one).
3. Copy the Client ID and Client Secret into `DISCORD_CLIENT_ID` and `DISCORD_CLIENT_SECRET`.

Then `docker compose up -d` again. Only accounts whose e-mail the provider has verified can sign in this way.
An existing account with the same verified e-mail is linked, not duplicated.

## 4. Rooms with friends

- On your own PC, **http://localhost:5000** works for you, and the camera, microphone and screen share work there.
- A friend on the internet (or another computer) cannot open `localhost`. Browsers also only allow camera,
  microphone and screen share on **HTTPS** (or localhost), so a plain `http://192.168...` address will chat but
  will not let people use the camera or share a screen.
- The easy way is a free tunnel that gives you an HTTPS address. For example with Cloudflare:
  ```
  cloudflared tunnel --url http://localhost:5000
  ```
  It prints an address like `https://something.trycloudflare.com`. Put it in `.env`:
  ```
  PUBLIC_URL=https://something.trycloudflare.com
  BEHIND_PROXY=1
  ```
  then `docker compose up -d`, and send friends the invite link from the room page. Quick tunnels get a new
  address each time, so Google/Discord sign-in needs the matching redirect address (log in by e-mail for friends
  in that case, or use a tunnel with a fixed name).
- Your PC must stay on, and anyone with the site address can reach the sign-up page. Keep `SECRET_KEY` private.
- **Behind a tunnel, `BEHIND_PROXY=1` is required.** Without it the app sees every visitor as the tunnel's address,
  so the sign-up and login limits would count all your friends together.
- By default the app only listens on your own PC (`127.0.0.1:5000` in `docker-compose.yml`), so other people on your
  Wi-Fi cannot reach it. The tunnel still works, because it runs on your PC. To allow the local network too, change
  that line to `"5000:5000"`.
- A room's owner can remove people (room page > Members > Remove) and should then press **New link**, otherwise the
  old invite link lets them back in.
- Voice and video travel directly between browsers (WebRTC). About 6 people per room is the limit (`ROOM_MAX_PEOPLE`).
  On strict school or company networks a direct connection can fail; then add a TURN server in `ICE_SERVERS`
  (JSON list, for example `[{"urls":"stun:stun.l.google.com:19302"},{"urls":"turn:host:3478","username":"u","credential":"p"}]`).
- Anyone who has the invite link can join. In the room, **New link** replaces it (the old one stops working).
- Run one web worker only (the Dockerfile does): live rooms are kept in memory.

## 5. The font

The page is set up for **The Whimsical 2** (Creative Fabrica, paid license) but the font file is not included.
Put it in `static/fonts/` named `TheWhimsical2.woff2`, `.otf` or `.ttf` (see `static/fonts/README.txt`), rebuild,
and refresh with Ctrl+F5. Until then a free look-alike (Fondamento, Google Fonts) is used.

## 6. Backgrounds

Settings > Scenery: five built-in backgrounds, and you can upload your own (PNG, JPG, WebP, GIF, up to 6 MB, six
pictures). Save wallpapers you like from Pinterest or anywhere else and upload them there. Pictures are private to
your account. Only use pictures you are allowed to use.

## Notes

- Upgrading from the earlier version: the database is migrated automatically. Old accounts (username + password)
  keep working with their username. The old single-user `tasks` table is untouched.
- Document text is read once at upload and kept so it can be shown in the viewer; old documents are read again the
  first time you open them.
- The assistant is general-purpose by default. Check "Search my uploaded documents for this message" to opt into
  private document retrieval; relevant answers cite their files and pages. Retrieval uses multilingual MiniLM
  embeddings and Chroma, with each user's passages filtered by `user_id`.
- `tests/smoke_test.py` runs integration checks against PostgreSQL (stand-in embedder and LLM).
- Socket.IO client: MIT license (`static/vendor/socket.io.LICENSE.txt`). Built-in scenery uses CSS gradients rather than raster images.
- Decorative leaf and mushroom graphics: Twemoji (`https://github.com/jdecked/twemoji`), licensed CC BY 4.0
  (`https://github.com/jdecked/twemoji/blob/master/LICENSE-GRAPHICS`).

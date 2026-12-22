# Kyoka Lavalink AutoSync

Drop `autosync.js` into a music bot folder on the same server as `kyoka-lavalink`.

Set `LAVALINK_PASSWORD` in the process environment before starting the watcher. The password is intentionally not stored in this repository or in the script.

## Option 1: Standalone watcher

```bash
node autosync.js
```

Every 10 seconds it checks `../kyoka-lavalink/public_url.txt` and updates this bot's `.env` with:
- `LAVALINK_HOST`
- `LAVALINK_PORT`
- `LAVALINK_PASSWORD`
- `LAVALINK_SECURE`
- `LAVALINK_URL`

Optional environment variables:
- `LAVALINK_PUBLIC_URL_FILE`: override the path to `public_url.txt`.
- `LAVALINK_SYNC_URL`: fetch a URL or JSON config from a remote endpoint instead.
- `AUTOSYNC_INTERVAL_MS`: polling interval in milliseconds (default: 10000).

## Option 2: Import inside your bot

```js
const { syncNow } = require("./autosync");
syncNow(); // updates .env before connecting
```

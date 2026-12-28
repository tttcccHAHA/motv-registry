# MoTv Auto-Updating Registry (GitHub Actions)

Zero-dependency Python 3 updater that runs automatically on GitHub's free cloud servers every 12 hours, searches GitHub for freshly updated public catalogs/playlists, verifies streams, skips unsafe `.jar` (`type: 3`) spiders, and publishes one clean **`registry.json`** for MoTv TV.

## 4-Step Setup

1. **Create a new GitHub repository** (public repos get unlimited free Actions minutes, and raw URLs need no token).
2. **Upload or push the contents of this `registry-updater/` folder** into the **root** of that repo (including the hidden `.github/workflows/update-registry.yml` file).
3. **Run it once manually:** Open the repo on GitHub → **Actions** tab → **Update MoTv Registry** → **Run workflow**.
4. **Add the single URL to MoTv:** In MoTv on your TV/emulator, go to **Sources → Add URL → Registry** and paste:
   ```text
   https://raw.githubusercontent.com/<your-username>/<your-repo>/main/registry.json
   ```

After that, MoTv downloads that 1 small, pre-verified `registry.json` in under a second whenever you open the app or tap **Check & Discover Now**.

## Customize `config.json`

- `searchQueries`: Keywords passed to GitHub's public repository search (combined with `pushed:>YYYY-MM-DD` automatically).
- `seedUrls`: Optional direct URLs (raw JSON, M3U, TXT, or Multi-Repo configs) that should always be re-checked.
- `maxAgeDays`: Ignore repos not updated within this many days (default `30`).
- `maxReposPerQuery` / `maxFilesPerRepo` / `maxTotalSources`: Control how broad the cloud scan is.

## Test Locally on Mac (no `pip install` needed)

```bash
cd registry-updater
python3 update_registry.py --dry-run
```

## Notes

- Uses only Python 3 standard library (`GITHUB_TOKEN` is supplied automatically by GitHub Actions for 1,000 API requests/hour).
- GitHub Actions runs on US cloud runners, so region-locked streams that block US IPs may be excluded automatically.
- Check `scan_report.md` in your repo after any run to see which sources passed and why others were discarded.

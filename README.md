# cf-analytics

Private static dashboard of website analytics for whatceosbuy.com (more domains can be added in `scripts/refresh.py` → `DOMAINS`).

- `index.html` reads `data/analytics.json`.
- Refresh from the box: `bash /workspace/cf-analytics/scripts/refresh.sh` (pulls data, commits, pushes). Use `--no-git` to only rewrite the JSON.
- The Cloudflare token is read from environment variables on the box only. It is never stored in this repo.
- Pages are marked `noindex,nofollow` and `robots.txt` disallows crawling because this is a private dashboard.

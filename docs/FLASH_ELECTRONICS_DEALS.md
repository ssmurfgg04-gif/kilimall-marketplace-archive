# Kilimall Flash Electronics Deals Scanner

`scripts/kilimall_flash_electronics_deals.py` scans **approved public** Kilimall flash-sale endpoints and produces reviewable deal exports. It is a review queue generator, not a buy list.

## Approved endpoints only

- `https://mall-api.kilimall.com/fs-sessions/today`
- `https://mall-api.kilimall.com/fs-session/{id}/skus?skip=&limit=`
- Public `kilimall.co.ke` search/listing pages for normal-price verification
- **Never** `kilimall.co.ke/api/*` (disallowed by robots)

## What it does

- Fetches today’s active/upcoming flash sessions (or `--sessions`).
- Computes effective flash price as `min(activityPrice, salePrice)` when positive.
- Filters electronics/crazy-deal candidates.
- Optionally verifies against normal listing pages and local archive DB.
- Applies confidence/review gating; dedupes real deals and separates `*_needs_review` exports.
- Exports `.json`, `.csv`, `.md` for manual review.

## Usage

```bash
# Scan all active/upcoming electronics flash deals, no live verification
python3 scripts/kilimall_flash_electronics_deals.py \
  --electronics-only --no-verify --max-items 200 \
  --export ~/Downloads/kilimall_flash_electronics_v2

# Verify normal prices (polite rate limit, bounded concurrency)
python3 scripts/kilimall_flash_electronics_deals.py \
  --electronics-only --verify-limit 60 --concurrency 4 --rate 0.25 \
  --min-save-pct 15 --min-save-kes 100 --min-confidence 0.72 \
  --export ~/Downloads/kilimall_flash_electronics_v2

# Specific sessions
python3 scripts/kilimall_flash_electronics_deals.py \
  --sessions 154805,154806,154807,154808,154809 \
  --electronics-only --export ~/Downloads/kilimall_flash_targeted

# JSON payload to stdout
python3 scripts/kilimall_flash_electronics_deals.py --electronics-only --no-verify --json
```

## Key flags

| Flag | Default | Purpose |
|---|---:|---|
| `--sessions` | today active+upcoming | Comma-separated session IDs |
| `--max-items` | 1000 | Max SKUs per session |
| `--electronics-only` | off | Only electronics matches |
| `--no-verify` | off | Skip normal-page/archive verification |
| `--verify-limit` | 60 | Max items verified per run |
| `--min-save-pct` | 15.0 | Real-deal minimum save % |
| `--min-save-kes` | 100.0 | Real-deal minimum save KES |
| `--min-confidence` | 0.72 | Real-deal minimum confidence |
| `--real-only` | off | Only real-deal rows in output |
| `--include-needs-review` | off | Include needs-review in `--real-only` |
| `--export` | none | Base path; writes `.json/.csv/.md` + `*_needs_review.*` |
| `--archive-db` | `~/kilimall-marketplace-archive/data/kilimall.db` | Local archive for price sanity checks |
| `--concurrency` | 4 | Verification workers |
| `--rate` | 0.25 | Global min seconds between HTTP requests |

## Outputs

- `*.json` - export rows (list). With `--json`, stdout payload is `{"sessions", "real_deals_deduped", "needs_review_deduped", "exports"}`.
- `*.csv` - reviewable spreadsheet with save/confidence/verification fields.
- `*.md` - human summary.
- `*_needs_review.*` - candidates needing manual review; **do not treat as real deals**.

## Safety / quality rules

- Treat exports as **review queues**, not buy lists. Manually inspect CSV before acting.
- Real-deal defaults are conservative: 15% / KES 100 / confidence 0.72.
- Suspect normal prices, archive mismatch, low token overlap, and missing SKU match can push items to needs-review.
- Keep request rates polite (`--rate`, `--concurrency`); do not hammer endpoints.
- Archive DB at `~/kilimall-marketplace-archive/data/kilimall.db` may be stale; GitHub release `live-latest` is canonical for archive freshness.

## Known limitations

- Normal-price verification depends on public search/listing page parsing and can be noisy.
- Flash SKU and listing SKU may differ; SKU mismatch is handled as review signal, not always hard fail.
- `numpy` is not used; workload is I/O-bound. End-to-end speed is dominated by network/verification.

## Maintenance

- Edit in place; do not rewrite from scratch.
- When changing thresholds/fields, update this doc and re-run a smoke export.
- Keep endpoint use limited to approved public endpoints above.

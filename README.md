# Keqing Deals

Keqing Deals announces Steam discounts and Epic Games Store free-to-keep giveaways in your Discord test server. Offers are selected for India, with verified Indian and US prices shown together. Steam and Epic can use different channels and can be paused independently.

Discord slash commands run on a Cloudflare Worker. Cloudflare D1 stores configuration and announcement history. A single GitHub Actions job checks the two storefronts every 30 minutes. The bot uses Discord HTTP APIs, so it can appear offline while its commands still work. The project uses no always-on process or package dependencies.

## Upgrade the existing bot

Run these commands from the repository root with Node.js 24 and Python 3.10 or newer. Sign in with `npx wrangler login` if Wrangler needs a Cloudflare session. Keep the existing Worker name, D1 binding and ID, and test guild ID in `wrangler.toml`.

```sh
npx wrangler d1 migrations list keqing-deal --remote
npx wrangler d1 migrations apply keqing-deal --remote
npx wrangler deploy
node --env-file=.env scripts/register.mjs
```

The migrations adopt the original Steam tables, add Epic and announcement records, and add the Steam review setting. Existing Steam settings and history stay in D1. The review migration defaults existing installations to Positive and above. Run migrations through Wrangler so it tracks which have applied. Epic starts paused. The original `schema.sql` remains available as a legacy baseline.

Registration uses the existing `DISCORD_APP_ID`, `DISCORD_BOT_TOKEN`, and `GUILD_ID` from the ignored `.env` file. It replaces the application's command list in that guild, including the existing `/deals` commands. The Discord Developer Portal interactions endpoint stays at the Worker origin plus `/interactions`. The Discord app's display name can be set to **Keqing Deals** in the Developer Portal.

After deploying and registering, commit and push the code to the default branch so GitHub uses the updated workflow.

```sh
git status --short
git add -- .env.example .gitignore .github/workflows/deals.yml README.md migrations scripts src tests
git diff --cached --check
git commit -m "Add Epic Games giveaways and harden Keqing Deals scans"
git push origin main
```

## Configuration

The upgrade uses the existing credentials.

| Where | Names |
|---|---|
| Worker secrets | `DISCORD_PUBLIC_KEY`, `DISCORD_BOT_TOKEN`, `SCAN_SECRET` |
| Worker variable and binding | `GUILD_ID`, `DB` |
| GitHub Actions repository secrets | `WORKER_URL`, `SCAN_SECRET`, `DISCORD_BOT_TOKEN` |
| Local command registration | `DISCORD_APP_ID`, `DISCORD_BOT_TOKEN`, `GUILD_ID` |

Set `WORKER_URL` to the final HTTPS origin, such as `https://keqing-deal.example.workers.dev`. A trailing slash is allowed. The scanner adds `/internal/config` and the other internal paths. The Worker and GitHub Actions use the same existing `SCAN_SECRET`. Keep credentials in Worker secrets, GitHub secrets, or ignored local files.

For a new installation, create a test-guild Discord application named **Keqing Deals** and install it with the `bot` and `applications.commands` scopes and the View Channel, Send Messages, and Embed Links permissions. Create the database with `npx wrangler d1 create keqing-deal` and set its ID and the test guild ID in `wrangler.toml`. Apply the migrations and deploy using the commands above, add the Worker secrets via `npx wrangler secret put <NAME>`, then save the Worker’s `/interactions` URL in the Developer Portal. Put the application ID, bot token, and test guild ID into a local `.env` based on `.env.example` before registering the commands.

## Slash commands

Manage Server or Administrator permission is required. The Worker checks both that permission and the configured guild. Channel options accept text and announcement channels.

| Command | Purpose |
|---|---|
| `/deals channel target:#steam-deals` | Set the Steam channel |
| `/deals discount percent:80` | Set Steam’s minimum discount from 1% to 100% |
| `/deals rating minimum:Positive` | Set the minimum overall Steam rating. Choices are Any, Mostly Positive, Positive, Very Positive, and Overwhelmingly Positive. |
| `/deals limit count:5` | Set Steam’s maximum posts per scan from 1 to 10 |
| `/deals toggle enabled:true` or `enabled:false` | Enable or pause Steam |
| `/deals status` | Show Steam settings |
| `/deals test` | Send a labelled Steam sample |
| `/epic channel target:#epic-free-games` | Set the Epic Games channel |
| `/epic toggle enabled:true` or `enabled:false` | Enable or pause Epic Games |
| `/epic status` | Show Epic settings |
| `/epic test` | Send a labelled Epic Games sample |

## Test both stores in Discord

1. Configure both channels with `/deals channel` and `/epic channel`. Check that the bot can view each channel, send messages, and embed links.
2. Run `/deals test` and `/epic test`. Confirm that each labelled sample arrives in its own channel with wide artwork. The Steam test shows side-by-side example prices. The Epic test shows a single **FREE** price. Both samples have a sample expiry label. Check `/deals status` and `/epic status` for the configured settings. Test commands work while scans are paused.
3. In GitHub, open **Actions → Keqing Deals → Run workflow**. Leave **dry_run** checked. The job checks both public feeds against the configured filters and saved history, even while either platform is paused. It sends zero messages and makes zero announcement writes.
4. Set `/deals limit count:1` for the first live test. If the dry run found no Steam matches, adjust `/deals discount` and check again. Enable the stores you want to test with `/deals toggle enabled:true` and `/epic toggle enabled:true`.
5. Run the workflow with **dry_run** unchecked. Verify any new qualifying Steam deal and Epic giveaway in their respective channels. An Epic scan can finish successfully with zero posts when there is no new claimable game.
6. Run a second live scan. Existing announcements should stay suppressed. A new eligible Steam deal may appear if the previous run hit its one-post test limit. Adjust the limit and enable or pause each platform when finished.

The schedule runs at minutes 17 and 47 UTC. GitHub can delay scheduled jobs. Manual and scheduled jobs share a concurrency group, and each store is attempted independently. Public repositories can use free standard runners. Private repositories share their plan’s Actions allowance. Check GitHub’s billing and schedule policies for current limits.

## Diagnose the Worker connection

To check the authenticated configuration endpoint without fetching store offers, provide the existing `WORKER_URL` and `SCAN_SECRET` as environment variables and run:

```sh
python scripts/scan.py --check-worker
```

If you keep those values in your ignored `.env`, Node can pass them through without printing them:

```sh
node --env-file=.env -e "const r = require('node:child_process').spawnSync('python', ['scripts/scan.py', '--check-worker'], {stdio: 'inherit'}); process.exit(r.status ?? 1)"
```

Use `python3` on systems where that is the Python command. A successful check reports whether the endpoint serves legacy Steam settings or the updated configuration.

| Diagnostic | What to check |
|---|---|
| Invalid `WORKER_URL` or redirect | Compare the secret with the final Worker origin from Cloudflare. Confirm it serves the internal routes directly. |
| Cloudflare Access login redirect or challenge | Check the Access or challenge policy for the scanner’s route. The Worker uses bearer authentication and expects a direct API response. |
| HTTP 403 with the Worker’s JSON error | Confirm the existing scan secret is set to the same value in Worker secrets and GitHub’s repository secrets. |
| HTTP 404 or 405 | Check where the Worker is routed, whether the updated Worker is deployed, and whether the scanner URL is the origin. |
| HTTP 500 or 503 | Inspect the Worker’s logs for the request and confirm the `DB` binding and migration state. |
| HTTP 200 with HTML, empty, or malformed content | Trace the response from the GitHub runner to the Worker. Inspect routing, proxy or login pages, and Worker logs. |

The scanner reports status, media type, and the response category. It omits response bodies, credentials, authorization headers, and redirect destinations from its logs.

For a public-store check that needs no secrets:

```sh
python scripts/scan.py --dry-run --discount 50
```

Add `--use-worker` to a dry run to apply the guild’s settings and read-only history. Standalone dry runs use Positive and above. Both modes log the review classification, positive percentage, and review count when Steam supplies them. The `--discount` override applies only to that dry run. Supply the Worker origin and scan secret explicitly in the process environment when using `--use-worker`.

## Automated checks

```sh
node --test tests/worker.test.mjs
python -m unittest discover -s tests -v
python -m py_compile scripts/scan.py
npx wrangler d1 migrations apply keqing-deal --local
npx wrangler deploy --dry-run --outdir .wrangler/build
```

The unit tests use in-memory SQLite and mocked HTTP and run without credentials. The Wrangler checks target a local D1 database and a local bundle.

## Store and delivery behavior

- Steam scans up to five pages of 50 game search results to bound API calls and job duration. It verifies the current Indian purchase price and sale expiry in Steam’s store data, skips unavailable or unverified prices, and applies the server’s configured threshold. Observed extensions stay attached to the current sale. A later dated sale can post again, including at the same price. Recent matching legacy records are associated with the first dated sale observed during rollout.
- Steam includes its overall review summary in the same batched request as sale details. Both the discount and review thresholds apply before the per-scan post limit. The rating filter uses Steam’s own overall classification and excludes unclassified games. Choose **Any** to include games regardless of review rating or availability. Steam embeds show the overall review details the store supplies.
- Epic checks the India-filtered featured feed and the paginated Epic store catalog for zero-price base-game sales. Catalog offers require a positive list price, a current zero checkout price, and an active full-discount pricing rule with an expiry. Revealed featured mystery offers can post once the feed has a usable product link. The scanner merges the sources, and D1 suppresses overlapping windows for the same offer while allowing a later, non-overlapping giveaway.
- Steam looks up US prices in batches for eligible new announcements after applying the Indian filters and checking history. It compares the same purchase package across regions. Epic checks US availability and pricing for selected offers and includes the verified regional data in dry-run logs. The Epic embed shows a single price with the verified Indian list price struck through before **FREE**, or **FREE** when that price is unavailable.
- Both stores show a clickable title, an offer label, the official deadline and live countdown, a store link, and landscape artwork when available. Steam also shows side-by-side prices and its review summary. The deadline comes from the Indian offer, and a separate US deadline appears when the verified US offer expires at a different time.
- Store feeds are subject to change. Steam coverage is bounded by the page budget and availability of dated regional purchase data. A sale extension that first appears after its previously reported expiry can look like a new sale. Providers’ timestamps determine giveaway expiry, and Discord displays them in the reader’s local time zone.
- The scanner reserves an offer in D1 before sending, and Discord also receives a message nonce. A definite Discord rejection releases the reservation. A timeout, cancellation, or ambiguous response can leave the current offer reserved to avoid a duplicate. Changes to settings take effect on the next scan or before a fetched batch sends, depending on when they arrive.
- The current deployment uses one guild and one D1 database. A future guild should have its own configuration and history.

## References

- [Cloudflare Wrangler and D1 commands](https://developers.cloudflare.com/d1/cli-commands/)
- [Discord HTTP interactions](https://docs.discord.com/developers/interactions/overview)
- [Discord API rate limits](https://docs.discord.com/developers/topics/rate-limits)
- [GitHub Actions schedules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
- [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)

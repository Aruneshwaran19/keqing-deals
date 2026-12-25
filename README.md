# ViperHub Steam Deals

A Discord application with configurable Steam deal alerts, Indian prices and
no promotional links or footers. No always-on computer or paid VM is required.

## How it works
- Cloudflare Worker receives signed Discord slash commands over HTTPS.
- Cloudflare D1 persists the settings and already-posted offers.
- GitHub Actions scans up to 250 Steam game search results every 30 minutes and
  posts eligible new deals with the bot's identity. The bot is intentionally
  not connected to the Discord Gateway, so it may appear offline; slash
  commands still respond.
- The first version uses one configured Discord guild. It starts paused.
- The default threshold is 80%, but commands change it at any time.

## Prerequisites
Node.js 22+, Python 3.10+, GitHub account, free Cloudflare account, and Manage Server
permission in your Discord test server. No npm project dependencies are needed.
Wrangler is invoked through npx and requires internet access to install.

## 1. Create a dedicated Discord application

1. Go to https://discord.com/developers/applications and create a new
   application named ViperHub Steam Deals (or your preferred test name).
2. In General Information, copy the Application ID and Public Key.
3. In Bot, obtain the bot token. Do not share or commit it. Optionally upload
   your own ViperHub avatar.
4. In Installation, enable Guild Install. Configure the bot and
   applications.commands scopes and permissions View Channels, Send Messages,
   Embed Links. Do not grant Administrator. Use the provided installation link
   to invite the app only to your test server. If Installation settings are
   unavailable, use OAuth2's URL generator with those scopes and permissions.
5. Enable Discord Developer Mode (User Settings > Advanced), right-click your
   test server and choose Copy Server ID.

## 2. Deploy the command endpoint (Cloudflare Free)

From the unzipped project folder in PowerShell or a terminal:

    npx wrangler login
    npx wrangler d1 create viperhub-deals

Open wrangler.toml. Replace both placeholders:
- GUILD_ID = your test server ID
- database_id = ID printed by the D1 creation command

Keep the binding name DB and database name viperhub-deals.

    npx wrangler d1 execute viperhub-deals --remote --file=schema.sql
    npx wrangler deploy

Copy the HTTPS Worker URL printed at deployment. Add these Worker secrets:

    npx wrangler secret put DISCORD_PUBLIC_KEY
    npx wrangler secret put DISCORD_BOT_TOKEN
    npx wrangler secret put SCAN_SECRET

Enter the Discord public key and bot token when prompted, and generate a
separate strong random scan secret, e.g. with:

    node -e "console.log(require('node:crypto').randomBytes(32).toString('hex'))"

Store the scan secret safely; you will use the same value in GitHub later.
Never paste the bot token or scan secret into chat, source files or GitHub commits.

In the Discord Developer Portal's General Information, set the Interactions
Endpoint URL to your Worker URL plus /interactions, for example:

    https://viperhub-steam-deals.example.workers.dev/interactions

Save changes. Discord verifies the endpoint with a signed PING. If verification
fails, confirm the URL and public key and inspect the Worker logs in Cloudflare.

## 3. Register the test-server slash commands

Copy .env.example to .env (it is ignored by Git) and set DISCORD_APP_ID,
DISCORD_BOT_TOKEN, and GUILD_ID. Then run:

    node --env-file=.env scripts/register.mjs

This bulk-registers commands only in your test guild. It replaces any existing
guild commands for this application, so use a dedicated application.

In Discord, type /deals and choose the desired subcommand:

| Command | Purpose |
|---|---|
| /deals channel target:#steam-deals | Select the destination |
| /deals discount percent:80 | Post games with at least 80% off |
| /deals discount percent:50 | Lower the threshold immediately |
| /deals limit count:5 | At most five new posts per scan |
| /deals status | View settings |
| /deals test | Send a clearly labelled mock alert |
| /deals toggle enabled:true | Enable real automated posts |
| /deals toggle enabled:false | Pause real posts |

These commands require Manage Server or Administrator. The bot needs access to
the selected channel, including permission to send messages and embed links.
If the test fails, first check channel-specific permissions.

## 4. Test the Steam feed without posting

    python scripts/scan.py --dry-run --discount 50

On Linux/macOS use python3 if needed. This prints current candidate offers
without Discord tokens or Cloudflare. It is a live network test, not a mock.
If parsing returns zero, the Steam HTML or regional response may have changed.

## 5. Set up scheduled scans (GitHub Free)

1. Create a new GitHub repository and upload the project, including the hidden
   .github directory. For free standard runners without private-minute quotas,
   use a public repository. No secret belongs in source files. A private
   repository is also possible but has a monthly Actions allowance.
2. Open Settings > Secrets and variables > Actions > New repository secret.
   Create these three secrets:
   - WORKER_URL: the Worker base HTTPS URL, without /interactions
   - SCAN_SECRET: same secret stored in the Worker
   - DISCORD_BOT_TOKEN: the bot token
3. Under Actions, enable workflows if prompted. Select Steam deals, click
   Run workflow to test a scan (you may first leave automatic alerts paused).
4. After the sample alert and dry run succeed, enable announcements with
   /deals toggle enabled:true and manually run the workflow again. For a first
   live test, use /deals limit count:1 to avoid flooding your test channel.
5. The default schedule runs at minute 17 and 47 of each hour. GitHub scheduling
   can be delayed. The schedule is in .github/workflows/deals.yml. Public
   scheduled workflows can be disabled after 60 days of repository inactivity;
   re-enable them if that happens. If using a private repo, monitor the free
   allowance and change to hourly or slower if necessary.

## Local automated checks

    node --test tests/worker.test.mjs
    python -m unittest discover -s tests -v

These use synthetic fixtures and mocked D1; they do not install the app or make
live Discord or Steam calls. The first real network tests are steps 3–5.

## Limitations and design choices

- Steam's store search JSON/HTML endpoint is unofficial and can change. The
  scanner samples the first five pages, not every game in the entire catalog.
  It deliberately rejects non-INR prices rather than inventing conversions.
- The 30-day deduplication key is app ID + discount percentage + sale price.
  A changed price can post again. A repeat of the identical offer is suppressed
  for 30 days, even if a new sale starts inside that window. At 30 days an
  unchanged long-running sale may reappear.
- Announcements are off by default. A change takes effect on the next scan;
  a scan that is already sending a post cannot be cancelled instantly.
- Very rarely, a post accepted by Discord followed by a failed state write can
  cause a duplicate on a subsequent scan. We do not retry ambiguous
  Discord network failures.
- The project targets free tiers, but caps, pricing and policies can change.
  Free Workers have a small CPU budget; commands are lightweight and longer
  scanning is handled by GitHub Actions.
- No Discord login/Gateway/presence is required. Commands are sent via HTTP.
- For production migration, update GUILD_ID, re-deploy, and register commands in
  the new guild. Use a separate D1 database or clear configuration explicitly
  before enabling it; do not reuse the test channel or dedupe history.

## Reference links
- https://discord.com/developers/docs/interactions/receiving-and-responding
- https://developers.cloudflare.com/d1/get-started/
- https://developers.cloudflare.com/workers/configuration/secrets/
- https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule
- https://docs.github.com/en/billing/concepts/product-billing/github-actions

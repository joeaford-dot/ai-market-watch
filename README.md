# AI Market Watch

Runs 24/7 in the cloud (free) and sends alerts to your phone when:

- **AI news breaks** that's likely to move your stocks (earnings, guidance, export controls, antitrust, Fed, big deals). Each headline is tagged with the tickers it affects and gets a bullish/bearish read and an impact score from 1 to 10.
- **A buy or sell signal fires.** Only rules that were right more than 50% of the time over 5 trading days were kept. They were tested on 5 years of data for this watchlist: chosen on the older 60% and confirmed on the recent 40%.

  | Signal | What it means | Right, older / recent data |
  |---|---|---|
  | **Dip buy** | Uptrend stock, short-term oversold (2-day RSI < 20), after a down week for the S&P | 64% / 64% |
  | **Pullback to 20-day MA** | Uptrend stock touches its rising 20-day MA while the S&P and Nasdaq are above their 50-day | 58% / 59% |
  | **Sell the bounce** | Stock up 5%+ in 5 days but still below its 20-day MA (or overbought) while the S&P is below its 20-day | 61% / 74% |
  | **Sell on breakdown** | Closes below support while chip stocks (SMH) are below their 50-day | 55% / 59% |

  Overall, buy calls were right 60% of the time and sell calls 60%. "Buy zone" only shows when a tested buy signal is active.
- **Context only:** golden and death crosses, plain breakouts, support breakdowns in a healthy market, 50-day pullbacks and overbought readings. Each tested at about 50% or lower on its own, so they're shown on the dashboard as context but aren't counted as buy or sell calls.

It also shows the **general market trend** (S&P 500, Nasdaq 100 and semiconductors against their 20/50-day MAs). A buy alert includes a warning when the broad market is bearish.

**News is part of the buy rating.** Each stock's headlines from the last 48 hours raise or lower its 0–10 rating by up to 3 points. Newer and higher-impact headlines count for more. A fresh high-impact bearish headline stops a stock from showing "Buy zone", and buy alerts say whether the news supports the setup.

**Pre-market, after-hours and overnight moves count too:**
- **Pre-market (4:00–9:30 ET) and after-hours (16:00–20:00 ET):** each stock's price is compared with the last close. A gap-down lowers the rating by up to 2.5 points. A gap-up raises it by at most 1 point, because it also means paying more. Moves of 3% or more are pushed to your phone, and again at 6% and 9%. You're also warned if a stock is trading below support before the open.
- **Overnight (20:00–4:00 ET):** individual stocks have no price data then, so S&P 500 and Nasdaq futures are used. A move of 1% or more is pushed to your phone.

**Short-term sell / trim alerts, driven by news.** A sell call always needs a news trigger. Price action then decides how strong the call is.
- **News triggers:** serious bad news about the stock (guidance cut, earnings miss, accounting or short-seller report, a regulator or legal probe, export restrictions, a leadership exit, a downgrade, lost orders). "Sell the news" also counts: a stock up 10%+ in 5 days and overbought just as good news lands.
- **Price confirmation:** the stock is falling today or pre-market, breaks support, or drops below its 20-day average. Index futures dropping sharply adds to it.
- **Levels:** depending on how much lines up, the stock is marked **✂️ Consider trimming** or **🔻 Sell / reduce**. A sell call also stops it showing as a buy.
- **Only news mainly about that stock counts.** A headline that just lists it alongside others won't trigger a sell.

**The app reviews its own calls and improves itself (Record tab).**
- **Every call is logged:** each buy, sell, trim or warning is saved with its price, then graded 1, 3, 5 and 10 trading days later against the stock's real move and the S&P 500.
- **It tunes itself once a day:** each signal type's weight in the rating goes up if it's been right and down if it's been wrong. A signal that's very unreliable has its alerts muted, but it keeps being tracked and unmutes if it recovers. News sentiment is graded and re-weighted the same way. You get a "🧠 App adjusted itself" push whenever it changes something.
- **It tells you what to change:** the Record tab and a weekly push (Saturdays) list what's working, what isn't, and suggested setting changes.
- **It starts with a year of history:** on its first run it replays the chart rules over the past year, so the record isn't empty. News can't be replayed, so news-based calls are graded from the day they're made.

You get two things on your phone:
1. **Push notifications** through the free **ntfy** app.
2. **A dashboard app** on your home screen with setups, ranked AI news and every stock's 20/50-day MAs, support and resistance.

---

## Setup (about 10 minutes, one time)

### 1. Get notifications on your phone
1. Install **ntfy** from the App Store or Google Play. It's free and needs no account.
2. Open it, tap **+**, and subscribe to a topic name that nobody could guess, for example `aiwatch-7f3k92xq`. Anyone who knows the name can read the alerts, so make it random.

### 2. Put the code on GitHub (this is what keeps it running 24/7)
1. Create a free account at github.com if you don't have one.
2. Create a **new public repository** named `ai-market-watch`. Free GitHub Pages needs a public repo.
3. Upload every file in this folder, including the hidden `.github` folder. In Terminal:
   ```bash
   cd path/to/this/folder
   ```
   ```bash
   git init && git add . && git commit -m "AI Market Watch" && git branch -M main
   ```
   ```bash
   git remote add origin https://github.com/YOUR-USERNAME/ai-market-watch.git && git push -u origin main
   ```

### 3. Connect it to your phone
1. In the repo, go to **Settings → Secrets and variables → Actions → New repository secret**. Name: `NTFY_TOPIC`. Value: your topic from step 1.
2. Go to **Settings → Pages**, set the source to **Deploy from a branch**, choose `main` and the `/docs` folder, then **Save**.
3. Go to the **Actions** tab, click **AI Market Watch**, then **Run workflow**. Within a minute you should get the push "AI Market Watch is live ✅".

### 4. Add the dashboard to your home screen
Open `https://YOUR-USERNAME.github.io/ai-market-watch/` on your phone.
- **iPhone (Safari):** Share → **Add to Home Screen**
- **Android (Chrome):** ⋮ → **Add to Home screen**

Tapping a push notification also opens the dashboard, or for news, the article.

---

## How often it runs
- **Every 15 minutes, 24/7**, including nights and weekends (news + price signals)
- GitHub sometimes starts scheduled runs a few minutes late. That's normal.

## Customize
Edit `config.yaml` on GitHub (open the file and click the pencil icon):
- `watchlist`: your stocks
- `aliases`: company names, so headlines that say "Nvidia" get tagged NVDA
- `news_queries`: extra news topics to search
- `news_min_impact`: raise it for fewer news pushes, lower it for more
- `quiet_signal_types`: mute alert types you don't want, e.g. `[NEAR_RESISTANCE]`

## The rating on each stock
A 0–10 score that combines trend (20 vs 50-day MA, slope of the 50-day), active signals, RSI, and how close the price is to support or resistance:
**Buy zone** (8+), **Watch** (6+), **Wait** (4+), **Avoid** (below 4).

## Run it on your computer instead (optional)
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```
```bash
NTFY_TOPIC=your-topic .venv/bin/python monitor.py
```

---
*These are mechanical technical signals, not financial advice. Prices come from Yahoo Finance (free, can be delayed about 15 minutes); news comes from Yahoo Finance and Google News.*

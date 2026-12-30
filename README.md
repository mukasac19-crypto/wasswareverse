# PocketOption impulse bot (Python)

A Python port of the trading logic in "PocketOption Autobot V2". It watches a
fast price feed (MetaTrader 5). When a pair jumps by enough points within a
fraction of a second, it places a short option on PocketOption in the direction
of the jump, on the idea that PocketOption's price follows a moment later.

## How it decides

1. **Impulse.** Keep the feed's prices from the last `tymeToImpulse` ms (300).
   Impulse = highest minus lowest, in points. If the newest price is the highest,
   that is a CALL; if it is the lowest, a PUT.
2. **Required size.** Average the high-low range of the last three 30-second
   bars. Look that up in `SettingsSymbols`: `"7-9=8"` means "when the average
   range is 7 to 9 points, require an impulse of 8". Calm market, small jumps
   count; wild market, only big jumps count; above the last row, no trading.
3. **Order rules.** Balance below `takeProfit`, pair enabled, payout at least
   `minPayOut`, one shared `pause` between orders, and a cap of `maxOrders`.
   Optional safety stops (`stopLoss`, `dailyLossCap`, `maxStake`) default to off.
4. **Lot.** `"1%"` of balance rounded to whole units, never below 1 or `minLot`.

## Differences from the original

* The original reads volatility from IQ Option; this reads it from MT5, so the
  required size can differ slightly. It also means a warm-up of about two
  minutes after start before pairs can trade.
* The original connects straight to a broker's MT5 server; this uses the MT5
  terminal on your PC. A different or slower feed changes results.
* Left out: OTC mode (random trades), click mode, proxy, the named-pipe
  trigger, the trial date check, and the unused email/captcha login.
* Added: dry run, simulation, tests, and a two-step guard on real money.

## Try it in two minutes (no account, no internet)

    python -m unittest discover -s tests
    python run.py --simulate

The simulation invents prices, and its fake PocketOption sees them 0.4 seconds
late, so jumping on impulses wins by construction. It proves the code runs,
not that the strategy makes money.

## Reading order

| Step | File | What you learn |
|------|------|----------------|
| 1 | `settings.example.json` | Every knob the bot has |
| 2 | `pobot/config.py` | Reading JSON into a dataclass; parsing `"0-5=6"` rules |
| 3 | `pobot/strategy.py` | The impulse signal, the volatility table, the order rules |
| 4 | `tests/test_strategy.py` | One small test per rule; change a number and watch one fail |
| 5 | `pobot/feeds.py` | Two classes with the same methods: real MT5 and a random walk |
| 6 | `pobot/po_client.py` | A websocket client with asyncio; the offline `FakeClient` |
| 7 | `pobot/bot.py` | Two async tasks running together and sharing state |
| 8 | `run.py` | Command-line flags and the safety checks before trading |

## Exercises

1. In `run.py`, change `FakeClient(cfg)` to `FakeClient(cfg, lag=0.0)` and rerun
   the simulation. What happens to the win rate, and why?
2. Set `tymeToImpulse` to 50 in `settings.example.json`. Why are there fewer signals?
3. Replace the table for one pair with a single row, `["0-0=10"]`. What changes
   at start-up?
4. `stopLoss` is now a real setting. Read `tests/test_filters.py` and change the
   number to watch the test fail.

## Research: recorder and replay

The real account holds every order for about 0.45 s, which removes the speed
edge. These two tools test new ideas against that handicap without trading.

    python record.py --hours 72          # saves MT5 ticks + PocketOption prices to data/
    python replay.py --strategy baseline --delay 0.016   # should look like demo (~70%)
    python replay.py --strategy baseline --delay 0.45    # should look like real (~50%)
    python replay.py --strategy baseline --sweep-delays  # 0, 100, 250, 450 and 700 ms
    python replay.py --strategy fade --delay 0.45
    python replay.py --strategy trend --trend-minutes 20 --expiry 180
    python replay.py --strategy trend --sweep-expiry --delay 0.45
    python replay.py --strategy baseline --delay 0.45 --by-session
    python replay.py --data C:\trading-data --try-all
    python replay.py --strategy fade  --grid --train DAY1 DAY2 --test DAY3
    python replay.py --strategy cross --grid --train DAY1 DAY2 --test DAY3
    python replay.py --walk-forward --train-span 2 --test-span 1
    python replay.py --compare-feeds --delay 0.45
    python replay.py --data C:\trading-data --compare-feeds --delay 0.45 --sweep-delays
    python replay.py --data C:\trading-data --compare-feeds --pairs EURGBP,EURUSD --delay 0.45
    python replay.py --data C:\trading-data --compare-feeds --volatility iqoption --delay 0.45
    python peek.py                       # lag of every recorded feed vs PocketOption
    python peek.py --data C:\trading-data --compare --pairs EURGBP,EURUSD
    python summary.py                    # trades.csv and recordings

* `fade`: the same impulse as baseline, traded the other way, 60 s expiry by default.
* `trend`: the same impulse, kept only when the signal feed moved the same way over `--trend-minutes` (default 20). `--sweep-expiry` scores 60, 180 and 300 s.
* `--by-session` splits any strategy by UTC hour: Asia 00-07, London 07-12, overlap 12-16, New York 16-21, late 21-24.
* `--try-all` runs baseline, fade and those three trend expiries on every recorded feed and pair at 0.45 s, and prints one short table per strategy.
* `--sweep-delays` prints trades and win rate at 0, 100, 250, 450 and 700 ms.
* A pair whose PocketOption prices do not overlap the signal feed is left out of scoring. Future recordings resolve each pair against PocketOption's live asset list before subscribing.
* `cross` (idea B): build e.g. EURCAD from EURUSD and USDCAD on MT5, and trade
  when PocketOption's EURCAD has not caught up yet.
* Replay uses `payout.csv.gz` when it was recorded; otherwise `--payout`.
* Only the `--test` or walk-forward result counts. The bar: 300+ trades with
  the 95% low end of the win rate above break-even.

`record.py` saves every feed that is configured, on one clock:

* MT5 ticks (`mt5.csv.gz`, plus `mt5_NAME.csv.gz` for extra terminals)
* IQ Option live ticks (`iq_ticks.csv.gz`) and 1-second candles (`iq.csv.gz`), if `IQOption.ssid` is set
* Exnova live ticks (`exnova_ticks.csv.gz`) and 1-second candles (`exnova.csv.gz`), if `Exnova.ssid` is set
* Olymp Trade live quotes (`olymp.csv.gz`), if `OlympTrade.accessToken` is set
* PocketOption quotes and payouts

OTC symbols are skipped. Replay `--feed mt5_NAME`, `--feed iq`, `--feed exnova`, or `--feed olymp` to choose the signal feed.
`--compare-feeds` replays every configured pair on every recorded feed and prints trades, win rate, Wilson 95% range, and profit at 0.45 s. `--sweep-delays` prints trades and win rate at 0, 100, 250, 450 and 700 ms. A row is marked only when the win rate is above 58% and the 95% low end is above 50%. The best of many pair and feed rows can be chance, so confirm it on unseen data, for example a later day. `--pairs` limits the pairs. `--volatility iqoption` or `--volatility mt5` overrides the volatility source for that replay. `python peek.py --compare` prints the lag table for the configured pairs, or for `--pairs`. Both also say whether IQ Option and Exnova look like the same feed.

## How to copy each session value

Do this in your own browser, on your own account. Paste the value only into local `settings.json`. Never commit that file, never paste the value into chat, and never put it in a screenshot.

* **PocketOption:** log in, open DevTools, Application or Storage, Cookies, and copy the demo session or `ci_session` value. Also copy your numeric `uid`.
* **IQ Option:** log in, open DevTools, Application, Cookies, `iqoption.com`, and copy the `ssid` cookie.
* **Exnova:** log in at the Exnova site, open DevTools, Application, Cookies, and copy the `ssid` cookie. Exnova uses the same kind of websocket session as IQ Option, on `ws.trade.exnova.com`.
* **Olymp Trade:** log in at `https://olymptrade.com` on your own account. Press F12, open **Network**, click the **WS** filter, then reload the page. Click the websocket whose URL starts with `wss://ws.olymptrade.com/otp`. Under **Headers**, find **Request Headers** and the `Cookie` line. Copy only the value after `access_token=` and before the next `;`. Do not copy the words `access_token=`, the rest of the cookie line, or a different cookie such as `session`. Paste that value into `OlympTrade.accessToken` in local `settings.json`. The cookie is often hidden from the Application tab, so use the websocket request. Tokens expire, often within a day or two.

If Olymp Trade saves 0 rows, run:

    python record.py --hours 0.02 --debug-olymp

That summarises the outgoing subscribe, then prints the first 40 incoming frames, cut to about 400 characters, with token, cookie, session, and auth values replaced by `<redacted>`. At 30 seconds it also prints how many frames arrived for each event number. Paste those `olymp` lines if you want them inspected. Do not paste `settings.json` or the token.

The default subscribe matches the public clients: events 12 and 280 with `{"pair":"EURUSD"}`. Frames are sent one at a time, `OlympTrade.subscribeGapMs` apart (default 200). Olymp Trade accepted only two pairs on one websocket in the live test, so the recorder opens one connection per `OlympTrade.pairsPerConnection` pairs (default 2) and staggers those opens by `connectionStaggerMs` (default 500). A rejected pair is retried up to 3 times. If it is still rejected on its own connection, it is logged as not available on this account. To test one pair alone:

    python record.py --olymp-probe AUDCAD --debug-olymp If the incoming replies show that shape was rejected, try one other value in `OlympTrade.subscribeVariant`: `pairs`, `pair-source`, or `pair-size`. `sessionInit: true` sends the event-98 startup list used by one public client. Leave `url` empty to use the default `wss://ws.olymptrade.com/otp?...` address. Public clients send the token as the `access_token` cookie, not as a websocket frame. Event 283 values are saved in `olymp_extra.csv.gz`.

These sessions expire. If recording stops with an auth error, copy a fresh value. Each feed stays off while its field is empty.

## Recording folder and damaged files

Do not leave the `data` folder inside OneDrive, or any other sync folder, while `record.py` is running. Sync can copy a half-written gzip and later `peek.py` fails with a decompress error. Use a local folder instead:

    python record.py --hours 24 --data C:\trading-data

Stop a recording with Ctrl+C once and wait until it prints `recording stopped`. The recorder finishes the open gzip files on that stop.

If a file was cut off anyway, `peek.py`, `replay.py`, and `summary.py` keep every complete line they can read and print one warning. To rewrite the damaged files, with a `.bak` backup of each original:

    python repair_data.py --data C:\trading-data
    python peek.py --data C:\trading-data --compare

## How to test a strategy safely

1. Record prices only: `python record.py --hours 72`. No orders.
2. Replay with the real-account hold: `python replay.py --delay 0.45 --sweep-delays`.
3. Keep a held-out day or walk-forward window that was not used to tune.
4. Require 300+ out-of-sample trades whose Wilson 95% lower bound is above
   break-even at the recorded payout.
5. Only then try a $1 live test on demo, still with the safety stops on.

The built-in simulation invents a lag, so it cannot pass this bar.

## Optional switches (all off by default)

In `settings.example.json`:

* `Feeds.volatility`: `mt5` (default) or `iqoption` (needs `IQOption.ssid`)
* `Feeds.signal`: `mt5` (default), `iq` for IQ Option live ticks, or a `Feeds.mt5` name
* `Limits.minImpulse`, `minGap`, `maxQuoteAgeMs`
* `Feeds.pairAllow`, `Feeds.tradingHours` (UTC, e.g. `"8-16"`)
* `Limits.usdConfirm`: trade EURUSD/USDCHF only when both agree on the USD move
* `Limits.maxCorrelated`: cap combined stake of open same-direction USD bets
* `MoneyManagment.stopLoss`, `dailyLossCap`, `maxStake`

Leave them at 0 / empty / false to keep the original behaviour.

## Running against real services

Live MT5 trading and MT5 recording need **Windows**, a logged-in MetaTrader 5
terminal, and `pip install -r requirements.txt`. The MetaTrader5 package is
Windows-only. IQ Option ticks can be recorded on any OS once `IQOption.ssid`
is set. Simulation and tests run on any OS.

    pip install -r requirements.txt

Copy `settings.example.json` to `settings.json` and fill in **your own** `uid`,
session value and MT5 details. Never share that file: the session value gives
full control of the account. `settings.json` is gitignored.

    python run.py                   # connects, logs signals, sends no orders
    python run.py --live            # places orders on the demo account
    python run.py --live --real     # real money; also needs "account": 0

Add `--log-frames` to see the raw messages, and `--seconds 300` to stop by itself.

Things to know first:

* PocketOption has no public API. Automating the account this way is likely
  against its terms and can get an account closed.
* Nothing here shows the strategy is profitable. Use demo.

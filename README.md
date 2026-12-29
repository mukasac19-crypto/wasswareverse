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
4. Add a `stopLoss` setting that stops the bot when the balance falls to it.
   Write the test first.

## Research: recorder and replay

The real account holds every order for about 0.45 s, which removes the speed
edge. These two tools test new ideas against that handicap without trading.

    python record.py --hours 72          # saves MT5 ticks + PocketOption prices to data/
    python replay.py --strategy baseline --delay 0.016   # should look like demo (~70%)
    python replay.py --strategy baseline --delay 0.45    # should look like real (~50%)
    python replay.py --strategy fade  --grid --train DAY1 DAY2 --test DAY3
    python replay.py --strategy cross --grid --train DAY1 DAY2 --test DAY3

* `fade` (idea A): after an unusually large jump, bet it partly reverses.
* `cross` (idea B): build e.g. EURCAD from EURUSD and USDCAD on MT5, and trade
  when PocketOption's EURCAD has not caught up yet.
* Every simulated trade enters at PocketOption's price 0.45 s after the signal
  and pays 0.75 per $1 win (break-even 57.1%).
* Only the `--test` result counts. The bar: 300+ trades with the 95% low end of
  the win rate above break-even.

## Running against real services

    pip install -r requirements.txt

Copy `settings.example.json` to `settings.json` and fill in **your own** `uid`,
session value and MT5 details. Never share that file: the session value gives
full control of the account.

    python run.py                   # connects, logs signals, sends no orders
    python run.py --live            # places orders on the demo account
    python run.py --live --real     # real money; also needs "account": 0

Add `--log-frames` to see the raw messages, and `--seconds 300` to stop by itself.

Things to know first:

* PocketOption has no public API. Automating the account this way is likely
  against its terms and can get an account closed.
* Nothing here shows the strategy is profitable. Use demo.

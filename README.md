# RIT Algorithmic Trading Bots

Python trading bots for the **Rotman Interactive Trader (RIT)** cases from my university coursework. Each bot connects to the RIT client's REST API, reads the order book and news, and trades on its own for the length of the case.

| Folder | Case | Strategy |
|---|---|---|
| [`pd3_etf_case/`](pd3_etf_case/) | **PD3 – ETF Arbitrage Pricing** (group project) | Market making, then news-driven mean reversion |
| [`algo1_arbitrage/`](algo1_arbitrage/) | **ALGO1 – Algorithmic Arbitrage** | Cross-exchange arbitrage |
| [`algo2_market_making/`](algo2_market_making/) | **ALGO2 – Algorithmic Market Making** | Spread capture with inventory control |

---

## PD3 – ETF Arbitrage Pricing

**The case:**
- Three securities trade for 300 seconds:
  - two stocks, **UB** (true value somewhere in $40–60) and **GEM** ($20–30)
  - an **ETF** worth UB + GEM
- News releases give analyst estimates of each stock's true value. Estimates get more accurate as the case goes on: the error band is about ±(300 − t)/50 dollars.
- Every position settles at the true value at the end.
- Every share traded costs $0.02 in commission, and each order is limited to 10,000 shares.
- Around 45 traders from about 15 teams trade in the same market.

### Strategy: two phases
**Phase 1, market making (0–250 s)**
- Quote $0.01 inside the best bid and ask on all three securities.
- Quote only when the spread is wider than $0.06, so a round trip still makes money after two commissions.
- Quote larger early (10,000 shares per side before 100 s, then 5,000), when the news is least informative and order flow is most random.

**The switch (250 s):** cancel every order and close every position, so phase 2 starts flat and has the full position limit to use.

**Phase 2, mean reversion (250–300 s)**
- Each news item turns into a price range (estimate ± its error band).
- The ranges are combined by keeping only their **overlap**. The ETF's range is UB's range plus GEM's.
- Once per second, the bot finds the security priced furthest from its range: it buys when the price is at or below the range and sells when it's at or above.
- Positions are held to settlement, which pays the true value.

**Why not trade the ETF against UB + GEM (arbitrage)?** We tested it:

| Version tested | P&L |
|---|---|
| Arbitrage only | $35,627 |
| Market making only | $84,627 |
| Both combined | $34,872 |

- Arbitrage edges were thin after commission on three legs.
- Arbitrage used up position capacity that market making and mean reversion needed.
- The windows closed before all the legs could fill.

### Results (in-class simulation)
- **First place in 85.7%** of class simulation runs.
- Best single run: about **$1.4 million** P&L.
- About 83% of profit came from mean reversion and 17% from market making.

### V15 and V16
- [`bot_v15.py`](pd3_etf_case/bot_v15.py): the version our team traded in class (group work).
- [`bot_v16.py`](pd3_etf_case/bot_v16.py): an upgrade I worked on after the course. It changes only the market-making phase; the switch and mean reversion stay the same. Changes:
  - one quote per side per security (V15 let orders pile up)
  - inventory skew, inventory cap and a gross-limit check, so orders are never rejected
  - fixes to how news is read
  - quote sizes **lean toward the news fair value**
  - quotes **pulled for a few seconds when a price moves fast**, which is when informed traders pick off market makers

I tested V16 on a market simulator I set up (10 simulated markets, same markets for every version):

| V16 version | Total P&L, 10 markets | Market-making commission |
|---|---|---|
| Upgraded quoting only | −$1,433k | ~$540k |
| + fair-value lean | −$1,148k | ~$335k |
| **+ lean + fast-move pause** | **−$789k** | **~$150k** |

This simulator is deliberately much harsher than the real class market: every version loses money in it, and so did V15, which won in class. So it's only good for **ranking versions**, not for predicting real profit. Each change was kept only if it helped across most of the markets, not just on the total.

---

## ALGO1 – Algorithmic Arbitrage
- The same stock (CRZY) trades on two exchanges.
- When one exchange's bid is above the other's ask, the bot buys on the cheaper exchange and sells on the dearer one at the same moment.
- It reads several levels of the order book, so each trade is as large as possible while still profitable.
- It stays within the 25,000-share position limit and brings the position back to flat if only one side fills.

## ALGO2 – Algorithmic Market Making
- The bot keeps one bid and one ask $0.01 inside the spread on the stock ALGO.
- It earns the spread plus limit-order rebates.
- **Inventory control:**
  - stops adding to the heavy side above 15,000 shares
  - after tick 285, quotes only the side that reduces the position
- So it never breaks the 25,000-share limit, which carries a fine.

---

## How to run
1. Run the RIT client (Windows) and log in to the case.
2. Install the one dependency:
   ```
   pip install -r requirements.txt
   ```
3. Set your RIT API key, shown in the RIT client under the API section:
   ```
   set RIT_API_KEY=your_key    (Windows)
   ```
4. Start a bot, e.g.:
   ```
   python pd3_etf_case/bot_v15.py
   ```

The bots talk to the RIT REST API at `http://localhost:9999/v1`.

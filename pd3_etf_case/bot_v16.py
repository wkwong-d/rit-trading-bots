"""
PD3 V16 - V15 with upgraded market making (strategy unchanged: MM until 250, then clear + mean reversion)

Written after the course as an extension of V15; tested on a home-built market simulator only.

Changes vs V15 (market-making phase and the 250 switch only; mean reversion is untouched):
  - one quote per side per ticker, cancelled/replaced only when its price must change
  - quotes priced off the real market (our own orders removed from the book)
  - news-range guard, inventory skew, soft inventory cap, gross/net limit guard
  - news-shock pause, faster loop, passive unwind from tick 235, faster clear at 250
  - news range uses each news item's own tick; ticker detection fixed ("PUBLIC" is not UB)
  - quote sizes lean toward the news-range midpoint (fair value)
  - quotes pulled for a few seconds while a price is moving fast
"""

import os
import requests
import time
import csv
import re
from typing import Dict

# RIT API key: set the RIT_API_KEY environment variable
API_KEY = {'X-API-key': os.environ.get("RIT_API_KEY", "YOUR_API_KEY")}


class CombinedTrader:

    def __init__(self):

        self.api_key = API_KEY
        self.base_url = 'http://localhost:9999/v1'

        # Market Making Parameters for ALL securities
        self.min_spread = 0.06      # Our quoted spread must be wider than this (covers 2 x $0.02 commission)
        self.quote_offset = 0.01    # $0.01 inside the market
        self.trade_size = 5000      # Base trade size for market making
        self.early_size = 10000     # Per-side size before tick 100 (PD3 max order size)
        self.position_limit = 100000

        # ---- V16 market-making controls ----
        self.commission = 0.02      # PD3: 2 cents per share on every fill
        self.max_order = 10000      # PD3: max shares per order
        self.skew_step = 10000      # shift quotes 1 cent against inventory per this many shares
        self.mm_max_inv = 30000     # soft cap on |position| per ticker during MM
        self.unwind_start = 235     # from here, MM only quotes the side that reduces inventory
        self.news_pause = 2.0       # seconds without quotes after new news (stale quotes get picked off)
        self.mm_loop_sleep = 0.2    # main loop speed (V15: 1 second)
        self.keep_aligned = False   # True: keep MM inventory that the news range favours at 250
        self.gross_use = 0.9        # use at most 90% of the RIT gross/net limits
        self.gross_limit = 100000   # fallback if /limits is unavailable
        self.net_limit = 100000
        self.fv_lean = True         # lean MM quote sizes toward the news-range midpoint
        self.lean_min_gap = 0.10    # $ gap between market mid and fair value before leaning
        self.lean_rel_gap = 0.5     # ...and at least this fraction of the range half-width
        self.lean_against = 0.25    # size fraction still quoted on the side against fair value
        self.flat_size = 0.5        # size fraction when there's no clear direction
        self.move_pause_on = True   # pause a ticker's quotes while its price moves fast
        self.move_window = 3.0      # seconds over which the price move is measured
        self.move_threshold = 0.10  # $ move of the mid within move_window that counts as fast
        self.move_pause = 3.0       # seconds without quotes after a fast move
        self.mid_hist = {'ETF': [], 'UB': [], 'GEM': []}   # recent (time, mid) per ticker
        self.paused_until = {'ETF': 0.0, 'UB': 0.0, 'GEM': 0.0}
        self.open_qty = {}          # {ticker: {'BUY': qty, 'SELL': qty}} resting MM quantity
        self.last_limits_tick = None
        self.last_mr_tick = None
        self.last_print_tick = None

        # Mean Reversion Parameters for ALL securities
        self.ub_news_history = []   # Store UB news events
        self.gem_news_history = []  # Store GEM news events

        # Initial ranges based on case description
        self.ub_range = {'lower': 40.0, 'upper': 60.0}   # UB: [40, 60]
        self.gem_range = {'lower': 20.0, 'upper': 30.0}  # GEM: [20, 30]
        self.etf_range = {'lower': 60.0, 'upper': 90.0}  # ETF = UB + GEM

        self.strong_threshold = 0.3   # $0.30 outside range = STRONG signal
        self.weak_threshold = 0.15    # $0.15 from edge   = WEAK signal
        self.strong_trade_size = 5000
        self.weak_trade_size = 5000

        # Strategy control
        self.switch_time = 250  # Switch from Market Making to Mean Reversion at 250 seconds
        self.current_strategy = "MARKET_MAKING_ALL"
        self.cleared_positions_after_switch = False

        # ---- ETF–UB–GEM basket arbitrage parameters (from onlyarb.py) ----
        self.etf_arb_fee_buffer = 0.06         # Commission / slippage buffer
        self.etf_arb_thresh_early = 0.12       # Edge threshold before 240s
        self.etf_arb_thresh_late = 0.08        # Edge threshold after 240s
        self.etf_arb_max_pos = 60000           # Max |ETF| position for arb legs
        self.etf_arb_min_trade = 2000          # Do not trade smaller than this
        self.etf_arb_size_1 = 4000             # Base size tiers
        self.etf_arb_size_2 = 4500
        self.etf_arb_size_3 = 5500

        # ---- CSV logging for Excel analysis ----
        self.log_filename = "pd3_trades_log.csv"
        with open(self.log_filename, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "timestamp", "case_tick", "ticker",
                "action", "order_type", "quantity", "price",
                "strategy"
            ])

    # ----------------- BASIC HELPERS -----------------

    def get_case_info(self, session: requests.Session) -> Dict:
        """Get current case time and status"""
        resp = session.get(f'{self.base_url}/case')
        if resp.ok:
            return resp.json()
        return None

    def get_news(self, session: requests.Session):
        """Get latest news about UB and GEM"""
        resp = session.get(f'{self.base_url}/news')
        if resp.ok:
            return resp.json()
        return []

    def get_security_info(self, session: requests.Session, ticker: str):
        """Get current top-of-book info for specified security"""
        resp = session.get(f'{self.base_url}/securities', params={'ticker': ticker})
        if resp.ok:
            data = resp.json()
            if data:
                return data[0]
        return None

    def get_order_book(self, session: requests.Session, ticker: str):
        """Get best bid/ask from full order book (for ETF–UB–GEM arbitrage)."""
        try:
            resp = session.get(f"{self.base_url}/securities/book", params={'ticker': ticker})
            if not resp.ok:
                return None
            book = resp.json()
            if not book.get('bids') or not book.get('asks'):
                return None
            return {
                'bid': book['bids'][0]['price'],
                'ask': book['asks'][0]['price']
            }
        except Exception as e:
            print(f"❌ Order book error for {ticker}: {e}")
            return None

    def get_book_excluding(self, session: requests.Session, ticker: str, my_ids):
        """Best bid/ask from the full book, ignoring our own orders (None if a side is empty)."""
        resp = session.get(f"{self.base_url}/securities/book", params={'ticker': ticker})
        if not resp.ok:
            return None, None
        book = resp.json()
        best = lambda side: next((o['price'] for o in side
                                  if o['order_id'] not in my_ids and o['quantity'] > o['quantity_filled']), None)
        return best(book.get('bids', [])), best(book.get('asks', []))

    def get_positions(self, session: requests.Session) -> Dict[str, int]:
        """Get our current positions"""
        resp = session.get(f'{self.base_url}/securities')
        if resp.ok:
            securities = resp.json()
            positions = {}
            for sec in securities:
                positions[sec['ticker']] = sec.get('position', 0)
            return positions
        return {}

    def get_outstanding_orders(self, session: requests.Session):
        """Get all outstanding orders"""
        resp = session.get(f'{self.base_url}/orders')
        if resp.ok:
            return resp.json()
        return []

    def refresh_limits(self, session: requests.Session):
        """Read the live RIT gross/net trading limits (keeps the fallback if unavailable)."""
        try:
            resp = session.get(f'{self.base_url}/limits')
            if resp.ok and resp.json():
                lim = resp.json()[0]
                if lim.get('gross_limit', 0) > 0:
                    self.gross_limit = lim['gross_limit']
                if lim.get('net_limit', 0) > 0:
                    self.net_limit = lim['net_limit']
        except (requests.RequestException, ValueError, KeyError, IndexError):
            pass

    def cancel_all_orders(self, session: requests.Session) -> bool:
        """Cancel all outstanding orders"""
        orders = self.get_outstanding_orders(session)
        if orders:
            print(f"🔄 Cancelling {len(orders)} outstanding orders...")
            for order in orders:
                order_id = order['order_id']
                resp = session.delete(f'{self.base_url}/orders/{order_id}')
                if resp.ok:
                    print(f"✅ Cancelled order {order_id} for {order['ticker']}")
                else:
                    print(f"❌ Failed to cancel order {order_id}")
        else:
            print("📊 No outstanding orders to cancel")
        self.open_qty = {}
        return True

    # ----------------- CSV LOGGING -----------------

    def log_order(self, ticker, action, quantity, order_type, price, case_tick, strategy):
        """Append one order record to CSV log."""
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(self.log_filename, "a", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                now,
                case_tick,
                ticker,
                action,
                order_type,
                abs(quantity),
                round(price, 4) if price is not None else "",
                strategy
            ])

    # ----------------- ORDER SUBMISSION -----------------

    def submit_order(
        self,
        session: requests.Session,
        ticker: str,
        quantity: int,
        action: str,
        order_type: str = "LIMIT",
        price: float = None,
        strategy_tag: str = "UNKNOWN",
        tick: int = None
    ):
        """Submit an order, and log it to CSV if successful."""
        if quantity == 0:
            return None

        params = {
            'ticker': ticker,
            'type': order_type,
            'quantity': abs(quantity),
            'action': action
        }
        if order_type == "LIMIT" and price is not None:
            params['price'] = round(price, 2)

        resp = session.post(f'{self.base_url}/orders', params=params)
        if resp.ok:
            order_data = resp.json()

            # current tick for logging (passed in by MM to save an API call)
            if tick is None:
                case_info = self.get_case_info(session)
                tick = case_info['tick'] if case_info else None

            # log to CSV
            self.log_order(
                ticker=ticker,
                action=action,
                quantity=quantity,
                order_type=order_type,
                price=params.get('price'),
                case_tick=tick,
                strategy=strategy_tag
            )

            if order_type == "LIMIT":
                print(f"✅ {ticker} {action} {abs(quantity)} @ {params['price']:.2f} [{strategy_tag}]")
            else:
                print(f"✅ {ticker} {action} {abs(quantity)} @ MARKET [{strategy_tag}]")
            return order_data
        elif resp.status_code == 429:
            # rate limited: wait what RIT asks (capped) and skip this order
            try:
                wait = float(resp.json().get('wait', 0.1))
            except ValueError:
                wait = 0.1
            time.sleep(min(wait, 0.5))
            return None
        else:
            print(f"❌ {ticker} order failed: {resp.text}")
            return None

    # ----------------- POSITION CLEARING -----------------

    def clear_position(self, session: requests.Session, ticker: str) -> bool:
        """Clear position for specified security using multiple market orders"""
        positions = self.get_positions(session)
        position = positions.get(ticker, 0)

        if position == 0:
            print(f"📊 {ticker} position already zero")
            return True

        print(f"🔄 CLEARING {ticker} POSITION: {position} shares")
        remaining = abs(position)

        while remaining > 0:
            size = min(remaining, self.max_order)
            if position > 0:
                print(f"🔻 Selling {size} {ticker} (remaining: {remaining})")
                self.submit_order(session, ticker, size, 'SELL', 'MARKET', strategy_tag="CLEAR")
            else:
                print(f"🔺 Buying {size} {ticker} to cover (remaining: {remaining})")
                self.submit_order(session, ticker, size, 'BUY', 'MARKET', strategy_tag="CLEAR")
            remaining -= size

        time.sleep(0.5)
        final_positions = self.get_positions(session)
        final_position = final_positions.get(ticker, 0)
        if final_position == 0:
            print(f"✅ {ticker} position cleared successfully")
            return True
        else:
            print(f"❌ {ticker} position not fully cleared, remaining: {final_position}")
            return False

    def clear_all_positions(self, session: requests.Session):
        """Clear all positions (with keep_aligned, keep inventory the news range favours)"""
        positions = self.get_positions(session)
        for ticker, pos in positions.items():
            if pos == 0:
                continue
            if self.keep_aligned and self.is_aligned(session, ticker, pos):
                print(f"📌 Keeping {ticker} position {pos} (favoured by news range)")
                continue
            print(f"🚨 Clearing {ticker} position: {pos}")
            self.clear_position(session, ticker)

    def is_aligned(self, session: requests.Session, ticker: str, pos: int) -> bool:
        """True if the position points towards the news-range midpoint (expected to settle in profit)."""
        book = self.get_order_book(session, ticker)
        if not book:
            return False
        mid = (book['bid'] + book['ask']) / 2.0
        fair = self.get_range_midpoint(ticker)
        return (pos > 0 and mid < fair) or (pos < 0 and mid > fair)

    # ----------------- MARKET MAKING -----------------

    def get_range(self, ticker: str):
        if ticker == 'ETF':
            return self.etf_range
        if ticker == 'UB':
            return self.ub_range
        return self.gem_range

    def mm_targets(self, ticker: str, best_bid: float, best_ask: float, position: int, current_tick: int):
        """Decide our quotes: {'BUY': (price, qty) or None, 'SELL': (price, qty) or None}"""
        none = {'BUY': None, 'SELL': None}
        if time.time() < self.paused_until.get(ticker, 0.0):
            return none                                         # news just arrived: stay out

        # one tick inside the market, then skew against inventory
        skew = int(position / self.skew_step) * 0.01            # long -> both quotes lower
        bid = round(best_bid + self.quote_offset - skew, 2)
        ask = round(best_ask - self.quote_offset - skew, 2)
        bid = min(bid, round(best_ask - 0.01, 2))               # never cross the market
        ask = max(ask, round(best_bid + 0.01, 2))

        # news-range guard: never buy above the max value or sell below the min value
        r = self.get_range(ticker)
        bid = min(bid, round(r['upper'] - self.commission, 2))
        ask = max(ask, round(r['lower'] + self.commission, 2))
        if ask - bid <= self.min_spread + 1e-9:
            return none                                         # spread too thin after 2 x commission

        size = self.early_size if current_tick < 100 else self.trade_size
        buy_qty = min(size, self.mm_max_inv - position)
        sell_qty = min(size, self.mm_max_inv + position)

        mid = (best_bid + best_ask) / 2.0
        if self.fv_lean:                                        # lean sizes toward the news fair value
            gap = (r['lower'] + r['upper']) / 2.0 - mid
            half = (r['upper'] - r['lower']) / 2.0
            if abs(gap) >= max(self.lean_min_gap, self.lean_rel_gap * half):
                if gap > 0:                                     # price below fair: mostly buy
                    sell_qty = int(sell_qty * self.lean_against) // 100 * 100
                else:                                           # price above fair: mostly sell
                    buy_qty = int(buy_qty * self.lean_against) // 100 * 100
            else:                                               # no clear direction: smaller both sides
                buy_qty = int(buy_qty * self.flat_size) // 100 * 100
                sell_qty = int(sell_qty * self.flat_size) // 100 * 100
        if mid > r['upper']:
            buy_qty = 0                                         # market above max value: only sell
        if mid < r['lower']:
            sell_qty = 0                                        # market below min value: only buy

        if current_tick >= self.unwind_start:                   # before the 250 switch: only reduce
            buy_qty = min(buy_qty, max(-position, 0))
            sell_qty = min(sell_qty, max(position, 0))

        return {'BUY': (bid, buy_qty) if buy_qty > 0 else None,
                'SELL': (ask, sell_qty) if sell_qty > 0 else None}

    def worst_case(self, positions: Dict[str, int]):
        """Worst-case gross and net if every resting MM order filled."""
        gross, net_long, net_short = 0, 0, 0
        for t in ('ETF', 'UB', 'GEM'):
            p = positions.get(t, 0)
            b = self.open_qty.get(t, {}).get('BUY', 0)
            s = self.open_qty.get(t, {}).get('SELL', 0)
            gross += max(abs(p + b), abs(p - s))
            net_long += p + b
            net_short += p - s
        return gross, net_long, net_short

    def allowed_qty(self, positions: Dict[str, int], ticker: str, action: str, qty: int) -> int:
        """Largest qty (in 100s, up to qty) keeping worst-case gross/net within gross_use of the RIT limits."""
        side = self.open_qty.setdefault(ticker, {'BUY': 0, 'SELL': 0})

        def fits(q):
            side[action] += q
            gross, net_long, net_short = self.worst_case(positions)
            side[action] -= q
            return (gross <= self.gross_use * self.gross_limit
                    and net_long <= self.gross_use * self.net_limit
                    and net_short >= -self.gross_use * self.net_limit)

        lo, hi = 0, qty // 100          # worst case grows with q, so binary search the largest fit
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits(mid * 100):
                lo = mid
            else:
                hi = mid - 1
        return lo * 100

    def requote(self, session, ticker, action, my_orders, target, positions, current_tick):
        """Keep one order at the target price; cancel the rest; post if needed."""
        side = self.open_qty.setdefault(ticker, {'BUY': 0, 'SELL': 0})
        keep = None
        for o in my_orders:
            if keep is None and target and round(o['price'], 2) == target[0]:
                keep = o            # right price already: keep our queue place
                continue
            if session.delete(f"{self.base_url}/orders/{o['order_id']}").ok:
                side[action] -= o['quantity'] - o['quantity_filled']
            else:
                return              # still live or already filled: try again next loop
        if keep or not target:
            return
        qty = self.allowed_qty(positions, ticker, action, min(target[1], self.max_order))
        if qty > 0 and self.submit_order(session, ticker, qty, action, 'LIMIT', target[0],
                                         strategy_tag="MM", tick=current_tick):
            side[action] += qty

    def check_fast_move(self, ticker: str, mid: float):
        """Pause quotes in a ticker while its mid moves more than move_threshold within move_window."""
        now = time.time()
        hist = self.mid_hist[ticker]
        hist.append((now, mid))
        while hist and now - hist[0][0] > self.move_window:
            hist.pop(0)
        if self.move_pause_on and max(m for _, m in hist) - min(m for _, m in hist) >= self.move_threshold:
            self.paused_until[ticker] = max(self.paused_until[ticker], now + self.move_pause)

    def execute_market_making(self, session: requests.Session, current_tick: int):
        """Market making on ETF, UB, GEM: one quote per side per ticker, refreshed every loop"""
        if self.last_limits_tick != current_tick:
            self.refresh_limits(session)
            self.last_limits_tick = current_tick

        positions = self.get_positions(session)
        mine = {t: {'BUY': [], 'SELL': []} for t in ('ETF', 'UB', 'GEM')}
        for o in self.get_outstanding_orders(session):
            if o.get('status', 'OPEN') == 'OPEN' and o['ticker'] in mine:
                mine[o['ticker']][o['action']].append(o)
        self.open_qty = {t: {a: sum(o['quantity'] - o['quantity_filled'] for o in mine[t][a])
                             for a in ('BUY', 'SELL')} for t in mine}
        my_ids = {o['order_id'] for t in mine for a in mine[t] for o in mine[t][a]}

        for ticker in ('ETF', 'UB', 'GEM'):
            best_bid, best_ask = self.get_book_excluding(session, ticker, my_ids)
            pos = positions.get(ticker, 0)
            if best_bid is None or best_ask is None:
                targets = {'BUY': None, 'SELL': None}
            else:
                self.check_fast_move(ticker, (best_bid + best_ask) / 2.0)
                targets = self.mm_targets(ticker, best_bid, best_ask, pos, current_tick)
            for action in ('BUY', 'SELL'):
                self.requote(session, ticker, action, mine[ticker][action], targets[action],
                             positions, current_tick)

    # ----------------- NEWS → RANGES -----------------

    def calculate_news_range(self, news_item, case_time: int, security_type: str):
        """Calculate price range from a news item for UB or GEM"""
        body = news_item.get('body', '')
        headline = news_item.get('headline', '')

        price_val = None

        if '$' in body:
            part = body.split('$')[-1].split()[0]
            try:
                price_val = float(part)
            except ValueError:
                pass

        if price_val is None and '$' in headline:
            part = headline.split('$')[-1].split()[0]
            try:
                price_val = float(part)
            except ValueError:
                pass

        if price_val is None:
            if security_type == 'UB':
                r = self.ub_range
            else:
                r = self.gem_range
            price_val = (r['lower'] + r['upper']) / 2.0

        news_tick = news_item.get('tick', case_time)   # error band from when the news was released
        time_remaining = 300 - news_tick
        error = max(time_remaining / 50.0, 1.0)
        lower = price_val - error
        upper = price_val + error

        if security_type == 'UB':
            lower = max(lower, 40.0)
            upper = min(upper, 60.0)
        else:
            lower = max(lower, 20.0)
            upper = min(upper, 30.0)

        return lower, upper

    def update_etf_range_from_components(self):
        """Update ETF price range based on UB and GEM ranges"""
        etf_lower = self.ub_range['lower'] + self.gem_range['lower']
        etf_upper = self.ub_range['upper'] + self.gem_range['upper']
        self.etf_range['lower'] = etf_lower
        self.etf_range['upper'] = etf_upper

        print("📊 ETF range updated from components:")
        print(f"  UB:  [{self.ub_range['lower']:.2f}, {self.ub_range['upper']:.2f}]")
        print(f"  GEM: [{self.gem_range['lower']:.2f}, {self.gem_range['upper']:.2f}]")
        print(f"  ETF: [{self.etf_range['lower']:.2f}, {self.etf_range['upper']:.2f}]")

    def process_component_news(self, session: requests.Session, current_time: int = None):
        """Process news for UB and GEM and update ETF range; returns tickers with new news"""
        if current_time is None:
            case_info = self.get_case_info(session)
            if not case_info:
                return []
            current_time = case_info['tick']

        new_tickers = []
        news_items = self.get_news(session)
        for news in news_items:
            text_u = (news.get('headline', '') + ' ' + news.get('body', '')).upper()

            if 'ULTIMATE BEDROCK' in text_u or ('GEMS EXPLORATION' not in text_u and re.search(r'\bUB\b', text_u)):
                sec_type = 'UB'
                history = self.ub_news_history
            elif 'GEMS EXPLORATION' in text_u or re.search(r'\bGEM\b', text_u):
                sec_type = 'GEM'
                history = self.gem_news_history
            else:
                continue

            if news in history:
                continue

            history.append(news)
            new_tickers.append(sec_type)
            lower, upper = self.calculate_news_range(news, current_time, sec_type)

            if sec_type == 'UB':
                new_lower = max(self.ub_range['lower'], lower)
                new_upper = min(self.ub_range['upper'], upper)
                if new_lower <= new_upper:
                    self.ub_range['lower'] = new_lower
                    self.ub_range['upper'] = new_upper
                    print(f"📰 New UB news: {news['headline']}")
                    print(f"  UB range -> [{new_lower:.2f}, {new_upper:.2f}]")
            else:
                new_lower = max(self.gem_range['lower'], lower)
                new_upper = min(self.gem_range['upper'], upper)
                if new_lower <= new_upper:
                    self.gem_range['lower'] = new_lower
                    self.gem_range['upper'] = new_upper
                    print(f"📰 New GEM news: {news['headline']}")
                    print(f"  GEM range -> [{new_lower:.2f}, {new_upper:.2f}]")

        if new_tickers:
            self.update_etf_range_from_components()
        return new_tickers

    # ----------------- SIGNALS & MEAN REVERSION -----------------

    def get_range_midpoint(self, ticker: str) -> float:
        if ticker == 'ETF':
            r = self.etf_range
        elif ticker == 'UB':
            r = self.ub_range
        else:
            r = self.gem_range
        return (r['lower'] + r['upper']) / 2.0

    def calculate_signal_strength(self, ticker: str, price: float) -> str:
        if ticker == 'ETF':
            r = self.etf_range
        elif ticker == 'UB':
            r = self.ub_range
        else:
            r = self.gem_range

        lower = r['lower']
        upper = r['upper']

        if price < lower - self.strong_threshold:
            return 'STRONG_BUY'
        elif price > upper + self.strong_threshold:
            return 'STRONG_SELL'
        elif price <= lower + self.weak_threshold:
            return 'WEAK_BUY'
        elif price >= upper - self.weak_threshold:
            return 'WEAK_SELL'
        else:
            return 'HOLD'

    def calculate_profit_potential(self, ticker: str, price: float) -> float:
        mid = self.get_range_midpoint(ticker)
        return abs(price - mid)

    def find_best_trading_opportunity(self, session: requests.Session):
        securities = ['ETF', 'UB', 'GEM']
        opportunities = []

        for ticker in securities:
            info = self.get_security_info(session, ticker)
            if not info:
                continue

            bid = info['bid']
            ask = info['ask']
            mid = (bid + ask) / 2.0

            signal = self.calculate_signal_strength(ticker, mid)
            potential = self.calculate_profit_potential(ticker, mid)

            opportunities.append({
                'ticker': ticker,
                'signal': signal,
                'profit_potential': potential,
                'mid_price': mid
            })

            print(f"📊 {ticker}: Mid={mid:.2f}, Signal={signal}, Pot=${potential:.2f}")

        tradeable = [o for o in opportunities if o['signal'] != 'HOLD']
        if not tradeable:
            print("🎯 All in HOLD, no mean reversion trade")
            return None

        best = max(tradeable, key=lambda x: x['profit_potential'])
        print(f"🏆 Best mean-reversion: {best['ticker']} ({best['signal']}, pot=${best['profit_potential']:.2f})")
        return best

    def execute_mean_reversion(self, session: requests.Session, opportunity: Dict):
        ticker = opportunity['ticker']
        signal = opportunity['signal']

        info = self.get_security_info(session, ticker)
        if not info:
            print(f"❌ No market data for {ticker}")
            return

        bid = info['bid']
        ask = info['ask']
        mid = (bid + ask) / 2.0

        positions = self.get_positions(session)
        position = positions.get(ticker, 0)

        if ticker == 'ETF':
            r = self.etf_range
        elif ticker == 'UB':
            r = self.ub_range
        else:
            r = self.gem_range

        print(f"📊 {ticker} mean reversion: mid={mid:.2f}, range=[{r['lower']:.2f}, {r['upper']:.2f}], "
              f"signal={signal}, pos={position}")

        if signal == 'STRONG_BUY' and position < self.position_limit:
            qty = min(self.strong_trade_size, self.position_limit - position)
            price = min(ask + 0.01, r['lower'])
            self.submit_order(session, ticker, qty, 'BUY', 'LIMIT', price, strategy_tag="MR")

        elif signal == 'STRONG_SELL' and position > -self.position_limit:
            qty = min(self.strong_trade_size, self.position_limit + position)
            price = max(bid - 0.01, r['upper'])
            self.submit_order(session, ticker, qty, 'SELL', 'LIMIT', price, strategy_tag="MR")

        elif signal == 'WEAK_BUY' and position < self.position_limit:
            qty = min(self.weak_trade_size, self.position_limit - position)
            self.submit_order(session, ticker, qty, 'BUY', 'LIMIT', bid, strategy_tag="MR")

        elif signal == 'WEAK_SELL' and position > -self.position_limit:
            qty = min(self.weak_trade_size, self.position_limit + position)
            self.submit_order(session, ticker, qty, 'SELL', 'LIMIT', ask, strategy_tag="MR")

    # ----------------- STRATEGY SWITCHING -----------------

    def execute_trading_logic(self, session: requests.Session, current_tick: int):
        """Main trading logic that switches between strategies"""
        if current_tick < self.switch_time and self.current_strategy != "MARKET_MAKING_ALL":
            print(f"🔄 Switching to Market Making (Tick={current_tick})")
            self.current_strategy = "MARKET_MAKING_ALL"
            self.cleared_positions_after_switch = False

        elif current_tick >= self.switch_time and self.current_strategy != "DYNAMIC_MEAN_REVERSION":
            print(f"🔄 Switching to Dynamic Mean Reversion  (Tick={current_tick})")
            self.current_strategy = "DYNAMIC_MEAN_REVERSION"
            print("🚫 Cancelling ALL outstanding orders...")
            self.cancel_all_orders(session)
            print("🧹 Clearing ALL positions...")
            self.clear_all_positions(session)
            self.cleared_positions_after_switch = True

        if self.current_strategy == "MARKET_MAKING_ALL":
            if self.last_print_tick != current_tick:
                print(f"⏰ Time={current_tick}s - Phase 1: Market Making (ETF, UB, GEM)")
                self.last_print_tick = current_tick

            # new news: pull quotes in that stock and the ETF for a moment
            for t in self.process_component_news(session, current_tick):
                self.paused_until[t] = time.time() + self.news_pause
                self.paused_until['ETF'] = time.time() + self.news_pause

            self.execute_market_making(session, current_tick)

        else:
            if self.last_mr_tick == current_tick:
                return              # mean reversion runs once per tick, as in V15
            self.last_mr_tick = current_tick

            print(f"⏰ Time={current_tick}s - Phase 2: Mean Reversion + ETF Arb")
            self.process_component_news(session, current_tick)

            best = self.find_best_trading_opportunity(session)
            if best:
                print(f"🎯 Mean reversion trade in {best['ticker']} ({best['signal']})")
                self.execute_mean_reversion(session, best)
            else:
                print("⏸️ No mean reversion trade this tick")

            print("-" * 50)

    # ----------------- MAIN RUN LOOP -----------------

    def run_combined_strategy(self):
        """Run the combined trading strategy"""
        with requests.Session() as s:
            s.headers.update(self.api_key)

            case_info = self.get_case_info(s)
            if not case_info:
                print("❌ Cannot connect to RIT Client")
                return

            print(f"✅ Connected! Case status={case_info['status']}, tick={case_info['tick']}")
            print("🤖 Starting Combined Strategy (V16)")
            print("📊 Phase 1 (0–250s): Market Making (ETF, UB, GEM)")
            print("📊 Phase 2 (250–300s): Dynamic Mean Reversion")
            print("=" * 50)

            while case_info and case_info['status'] == 'ACTIVE':
                try:
                    current_tick = case_info['tick']
                    self.execute_trading_logic(s, current_tick)
                    time.sleep(self.mm_loop_sleep)
                    case_info = self.get_case_info(s)
                except Exception as e:
                    print(f"⚠️ Error in main loop: {e}")
                    time.sleep(2)

            print("📈 Case ended - combined strategy completed")


def main():
    trader = CombinedTrader()
    trader.run_combined_strategy()


if __name__ == '__main__':
    main()

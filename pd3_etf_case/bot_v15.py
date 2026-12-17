import os
import requests
import time
import csv
from typing import Dict

# RIT API key: set the RIT_API_KEY environment variable
API_KEY = {'X-API-key': os.environ.get("RIT_API_KEY", "YOUR_API_KEY")}


class CombinedTrader:

    def __init__(self):

        self.api_key = API_KEY
        self.base_url = 'http://localhost:9999/v1'

        # Market Making Parameters for ALL securities
        self.min_spread = 0.06      # Minimum spread to trigger market making
        self.quote_offset = 0.01    # $0.01 inside the market
        self.trade_size = 5000      # Base trade size for market making
        self.position_limit = 100000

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
        strategy_tag: str = "UNKNOWN"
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

            # get current tick for logging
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
        max_order_size = 5000
        remaining = abs(position)

        while remaining > 0:
            size = min(remaining, max_order_size)
            if position > 0:
                print(f"🔻 Selling {size} {ticker} (remaining: {remaining})")
                self.submit_order(session, ticker, size, 'SELL', 'MARKET', strategy_tag="CLEAR")
            else:
                print(f"🔺 Buying {size} {ticker} to cover (remaining: {remaining})")
                self.submit_order(session, ticker, size, 'BUY', 'MARKET', strategy_tag="CLEAR")

            remaining -= size
            if remaining > 0:
                time.sleep(1)

        print(f"⏳ Waiting for {ticker} orders to fill...")
        time.sleep(3)

        final_positions = self.get_positions(session)
        final_position = final_positions.get(ticker, 0)
        if final_position == 0:
            print(f"✅ {ticker} position cleared successfully")
            return True
        else:
            print(f"❌ {ticker} position not fully cleared, remaining: {final_position}")
            return False

    def clear_all_positions(self, session: requests.Session):
        """Clear all positions"""
        positions = self.get_positions(session)
        for ticker, pos in positions.items():
            if pos != 0:
                print(f"🚨 Clearing {ticker} position: {pos}")
                self.clear_position(session, ticker)

    # ----------------- MARKET MAKING -----------------

    def execute_market_making(self, session: requests.Session, ticker: str, current_tick: int):
        """Execute market making for specified security with time-based sizing"""
        info = self.get_security_info(session, ticker)
        if not info:
            print(f"❌ Could not get {ticker} market data")
            return

        bid = info['bid']
        ask = info['ask']
        positions = self.get_positions(session)
        position = positions.get(ticker, 0)

        market_spread = ask - bid
        print(f"🏢 {ticker} Market Making:")
        print(f"  Bid={bid:.2f}, Ask={ask:.2f}, Spread={market_spread:.4f}, Pos={position}")

        if market_spread <= self.min_spread:
            print(f"⏸️ {ticker} spread too narrow, no MM orders")
            return

        our_bid = round(bid + self.quote_offset, 2)
        our_ask = round(ask - self.quote_offset, 2)
        print(f"  Our quotes: Bid={our_bid:.2f}, Ask={our_ask:.2f}")

        if our_bid >= our_ask:
            print("🚫 Inverted/locked quote, skipping")
            return

        our_spread = our_ask - our_bid
        print(f"  Our spread={our_spread:.4f} (min={self.min_spread:.2f})")
        if our_spread <= self.min_spread:
            print("🚫 Our spread not profitable, no orders")
            return

        if current_tick < 100:
            print(f"🚀 EARLY GAME: 10,000 per side for {ticker}")
            if position < self.position_limit - 10000:
                self.submit_order(session, ticker, 5000, 'BUY',  'LIMIT', our_bid, strategy_tag="MM")
                self.submit_order(session, ticker, 5000, 'BUY',  'LIMIT', our_bid, strategy_tag="MM")
            elif position < self.position_limit - 5000:
                self.submit_order(session, ticker, 5000, 'BUY',  'LIMIT', our_bid, strategy_tag="MM")
            else:
                print("⚠️ BUY limit reached")
            if position > -self.position_limit + 10000:
                self.submit_order(session, ticker, 5000, 'SELL', 'LIMIT', our_ask, strategy_tag="MM")
                self.submit_order(session, ticker, 5000, 'SELL', 'LIMIT', our_ask, strategy_tag="MM")
            elif position > -self.position_limit + 5000:
                self.submit_order(session, ticker, 5000, 'SELL', 'LIMIT', our_ask, strategy_tag="MM")
            else:
                print("⚠️ SELL limit reached")
        else:
            print(f"📊 NORMAL: 5,000 per side for {ticker}")
            if position < self.position_limit:
                self.submit_order(session, ticker, self.trade_size, 'BUY',  'LIMIT', our_bid, strategy_tag="MM")
            else:
                print("⚠️ BUY limit reached")
            if position > -self.position_limit:
                self.submit_order(session, ticker, self.trade_size, 'SELL', 'LIMIT', our_ask, strategy_tag="MM")
            else:
                print("⚠️ SELL limit reached")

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

        time_remaining = 300 - case_time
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

    def process_component_news(self, session: requests.Session):
        """Process news for UB and GEM and update ETF range"""
        case_info = self.get_case_info(session)
        if not case_info:
            return
        current_time = case_info['tick']

        news_items = self.get_news(session)
        for news in news_items:
            headline_u = news.get('headline', '').upper()
            body_u = news.get('body', '').upper()

            if 'UB' in headline_u or 'ULTIMATE BEDROCK' in headline_u or 'UB' in body_u:
                sec_type = 'UB'
                history = self.ub_news_history
            elif 'GEM' in headline_u or 'GEMS EXPLORATION' in headline_u or 'GEM' in body_u:
                sec_type = 'GEM'
                history = self.gem_news_history
            else:
                continue

            if news in history:
                continue

            history.append(news)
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

        self.update_etf_range_from_components()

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
            print(f"⏰ Time={current_tick}s - Phase 1: Market Making (ETF, UB, GEM)")
            self.process_component_news(session)

            if current_tick < 100:
                print("🚀 EARLY GAME BOOST: 10,000 shares per security")
            else:
                print("📊 NORMAL GAME: 5,000 shares per security")

            self.execute_market_making(session, 'ETF', current_tick)
            self.execute_market_making(session, 'UB', current_tick)
            self.execute_market_making(session, 'GEM', current_tick)

        else:
            print(f"⏰ Time={current_tick}s - Phase 2: Mean Reversion + ETF Arb")
            self.process_component_news(session)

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
            print("🤖 Starting Combined Strategy")
            print("📊 Phase 1 (0–250s): Market Making (ETF, UB, GEM)")
            print("📊 Phase 2 (250–300s): Dynamic Mean Reversion + ETF–UB–GEM Arb")
            print("=" * 50)

            while case_info and case_info['status'] == 'ACTIVE':
                try:
                    current_tick = case_info['tick']
                    self.execute_trading_logic(s, current_tick)
                    time.sleep(1)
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

# ALGO2 market-making bot (REST API), built on example code
# Keeps one bid and one ask one tick inside the spread, earns spread + limit-order rebates,
# and controls inventory so the 25,000 position limit (and its fine) is never hit

import os
import signal
import requests
from time import sleep

# this class definition allows us to print error messages and stop the program when needed
class ApiException(Exception):
    pass

# this signal handler allows for a graceful shutdown when CTRL+C is pressed
def signal_handler(signum, frame):
    global shutdown
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    shutdown = True

API_KEY = {'X-API-Key': os.environ.get("RIT_API_KEY", "YOUR_API_KEY")}
BASE = 'http://localhost:9999/v1'
shutdown = False

TICKER = 'ALGO'
TICK = 0.01               # minimum price increment
ORDER_SIZE = 5000         # max shares per order (case rule)
POS_LIMIT = 25000         # max position; 10 cents/share fine above it (case rule)
INV_LIMIT = 15000         # stop adding to the heavy side beyond this
WIND_DOWN = 285           # after this tick, only quote the side that reduces inventory
MIN_SPREAD = 0.01         # min width of our own quotes (raise to 0.02+ if limit fills are charged, not rebated)
MAX_WAIT = 0.5            # cap on rate-limit sleep (check the units of 'wait' in practice)

# sleeps for the time RIT asks for when we hit the rate limit
def rate_wait(resp):
    try:
        wait = float(resp.json().get('wait', 0.1))
    except ValueError:
        wait = 0.1
    sleep(min(wait, MAX_WAIT))

# GET helper: stops on a wrong API key (401, as in the example code), retries anything else
def api_get(s, path, **params):
    for _ in range(20):
        resp = s.get(BASE + path, params=params)
        if resp.ok:
            return resp.json()
        if resp.status_code == 401:
            raise ApiException('The API key provided in this Python code must match that in the RIT client (please refer to the API hyperlink in the client toolbar and/or the RIT – User Guide – REST API Documentation.pdf)')
        if resp.status_code == 429:
            rate_wait(resp)
        else:
            sleep(0.1)    # temporary error: retry instead of crashing mid-case
    raise ApiException(f'GET {path} kept failing: {resp.status_code} {resp.text}')

# this helper method returns the current 'tick' of the running case
def get_tick(s):
    return api_get(s, '/case')['tick']

# returns our current ALGO position
def get_position(s):
    return next(int(sec['position']) for sec in api_get(s, '/securities', ticker=TICKER)
                if sec['ticker'] == TICKER)

# returns our open ALGO orders split by side, and our position
def get_state(s):
    orders = {'BUY': [], 'SELL': []}
    for o in api_get(s, '/orders', status='OPEN'):
        if o['ticker'] == TICKER:
            orders[o['action']].append(o)
    return orders, get_position(s)

# best bid and ask in the book, ignoring our own orders (None if a side is empty)
def best_prices(s, my_ids):
    book = api_get(s, '/securities/book', ticker=TICKER)
    best = lambda side: next((o['price'] for o in side
                              if o['order_id'] not in my_ids and o['quantity'] > o['quantity_filled']), None)
    return best(book['bids']), best(book['asks'])

# decides our bid and ask as {'BUY': (price, qty) or None, 'SELL': (price, qty) or None}
def target_quotes(best_bid, best_ask, pos, tick):
    spread = round(best_ask - best_bid, 2)
    if spread - 2 * TICK >= MIN_SPREAD - 1e-9:      # wide spread: one tick inside to be first in the queue
        bid, ask = round(best_bid + TICK, 2), round(best_ask - TICK, 2)
    elif spread >= MIN_SPREAD - 1e-9:               # tight spread: join, so our quotes never cross each other
        bid, ask = best_bid, best_ask
    else:
        return {'BUY': None, 'SELL': None}

    buy_qty = min(ORDER_SIZE, POS_LIMIT - pos)      # a full fill can never go over the limit
    sell_qty = min(ORDER_SIZE, POS_LIMIT + pos)
    if tick >= WIND_DOWN:                           # end of case: only work back towards flat
        buy_qty = min(buy_qty, max(-pos, 0))
        sell_qty = min(sell_qty, max(pos, 0))
    if pos >= INV_LIMIT:                            # too long: stop buying
        buy_qty = 0
    if pos <= -INV_LIMIT:                           # too short: stop selling
        sell_qty = 0
    return {'BUY': (bid, buy_qty) if buy_qty > 0 else None,
            'SELL': (ask, sell_qty) if sell_qty > 0 else None}

# sends a LIMIT order, retrying once if rate limited
def order(s, action, qty, price):
    params = {'ticker': TICKER, 'type': 'LIMIT', 'quantity': qty, 'price': price, 'action': action}
    for _ in range(2):
        resp = s.post(BASE + '/orders', params=params)
        if resp.status_code != 429:
            break
        rate_wait(resp)
    if not resp.ok:
        print('order rejected:', action, qty, price, resp.text)
    return resp.ok

# makes one side of our quote match the target: keep a matching order, cancel the rest, post if needed
def sync_side(s, action, orders, target):
    keep = None
    for o in orders:
        if keep is None and target and round(o['price'], 2) == target[0]:
            keep = o    # already at the right price: keep our place in the queue
            continue
        if not s.delete(f"{BASE}/orders/{o['order_id']}").ok:
            return      # still live or already filled: don't add more, try again next loop
    if keep or not target:
        return
    pos = get_position(s)    # fresh: the old order may have filled while we cancelled it
    room = POS_LIMIT - pos if action == 'BUY' else POS_LIMIT + pos
    qty = min(target[1], room)
    if qty > 0 and order(s, action, qty, target[0]):
        print(f'{action} {qty} @ {target[0]}  (pos {pos})')

def main():
    with requests.Session() as s:
        s.headers.update(API_KEY)
        tick = get_tick(s)
        while tick == 0 and not shutdown:    # wait for the case to start
            sleep(0.2)
            tick = get_tick(s)

        while 0 < tick < 299 and not shutdown:
            orders, pos = get_state(s)
            my_ids = {o['order_id'] for side in orders.values() for o in side}
            best_bid, best_ask = best_prices(s, my_ids)
            if best_bid is not None and best_ask is not None:
                targets = target_quotes(best_bid, best_ask, pos, tick)
                sync_side(s, 'BUY', orders['BUY'], targets['BUY'])
                sync_side(s, 'SELL', orders['SELL'], targets['SELL'])

            # refresh the case time. THIS IS IMPORTANT FOR THE WHILE LOOP
            tick = get_tick(s)

        # leave nothing resting after the case
        s.post(BASE + '/commands/cancel', params={'all': 1})

if __name__ == '__main__':
    # register the custom signal handler for graceful shutdowns
    signal.signal(signal.SIGINT, signal_handler)
    main()

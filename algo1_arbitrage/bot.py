# ALGO1 arbitrage bot (REST API), built on example code
# Buys CRZY on the cheaper exchange and sells on the more expensive one whenever the markets cross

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

TICKERS = ('CRZY_M', 'CRZY_A')
MAX_ORDER = 10000         # max shares per order (case rule)
POS_LIMIT = 25000         # max gross/net position (case rule)
SHARED_POSITION = False   # True if RIT counts CRZY_M + CRZY_A as one position (check in client)
MIN_EDGE = 0.01           # min profit per share to trade (raise if trading costs are added)
BOOK_DEPTH = 10           # order book levels to read per side
MAX_WAIT = 0.5            # cap on rate-limit sleep (check the units of 'wait' in practice)

# sleeps for the time RIT asks for when we hit the rate limit
def rate_wait(resp):
    try:
        wait = float(resp.json().get('wait', 0.1))
    except ValueError:
        wait = 0.1
    sleep(min(wait, MAX_WAIT))

# GET helper: stops on a wrong API key (401), retries anything else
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

# returns the bids and asks of a ticker as lists of (price, available quantity)
def get_book(s, ticker):
    book = api_get(s, '/securities/book', ticker=ticker, limit=BOOK_DEPTH)
    side = lambda levels: [(o['price'], o['quantity'] - o['quantity_filled'])
                           for o in levels if o['quantity'] > o['quantity_filled']]
    return side(book['bids']), side(book['asks'])

# returns {ticker: position} for CRZY_M and CRZY_A
def get_positions(s):
    return {sec['ticker']: int(sec['position']) for sec in api_get(s, '/securities')
            if sec['ticker'] in TICKERS}

# walks the cheap asks against the rich bids and returns (profitable qty, buy limit price, sell limit price)
def arb_size(asks, bids):
    asks, bids = [list(a) for a in asks], [list(b) for b in bids]
    qty, i, j, buy_px, sell_px = 0, 0, 0, None, None
    while (i < len(asks) and j < len(bids) and qty < MAX_ORDER
           and bids[j][0] - asks[i][0] >= MIN_EDGE - 1e-9):
        q = min(asks[i][1], bids[j][1], MAX_ORDER - qty)
        qty, buy_px, sell_px = qty + q, asks[i][0], bids[j][0]
        asks[i][1] -= q
        bids[j][1] -= q
        if asks[i][1] == 0:
            i += 1
        if bids[j][1] == 0:
            j += 1
    return qty, buy_px, sell_px

# largest qty <= wanted that keeps gross position within POS_LIMIT after both sides fill
def headroom(pos, buy_tkr, sell_tkr, wanted):
    if SHARED_POSITION:
        return wanted    # an arb leaves the combined CRZY position unchanged
    gross = lambda q: abs(pos[buy_tkr] + q) + abs(pos[sell_tkr] - q)
    lo, hi = 0, wanted
    while lo < hi:       # gross(q) is convex, so binary search for the biggest q that fits
        mid = (lo + hi + 1) // 2
        if gross(mid) <= POS_LIMIT:
            lo = mid
        else:
            hi = mid - 1
    return lo

# sends a LIMIT order (or MARKET if no price), retrying once if rate limited
def order(s, ticker, action, qty, price=None):
    params = {'ticker': ticker, 'type': 'MARKET' if price is None else 'LIMIT',
              'quantity': qty, 'action': action}
    if price is not None:
        params['price'] = price
    for _ in range(2):
        resp = s.post(BASE + '/orders', params=params)
        if resp.status_code != 429:
            break
        rate_wait(resp)
    if not resp.ok:
        print('order rejected:', action, qty, ticker, resp.text)
    return resp.ok

# brings net position back to 0 by trading out of the over-filled side (always reduces gross too)
def flatten(s, pos):
    net = sum(pos.values())
    while net != 0 and not shutdown:
        action = 'SELL' if net > 0 else 'BUY'
        ticker = max(pos, key=lambda t: pos[t] if net > 0 else -pos[t])
        qty = min(abs(net), abs(pos[ticker]), MAX_ORDER)
        if not order(s, ticker, action, qty):
            break
        pos[ticker] += -qty if net > 0 else qty
        net = sum(pos.values())

def main():
    with requests.Session() as s:
        s.headers.update(API_KEY)
        tick = get_tick(s)
        while tick == 0 and not shutdown:    # wait for the case to start
            sleep(0.2)
            tick = get_tick(s)

        while 0 < tick < 298 and not shutdown:
            m_bids, m_asks = get_book(s, 'CRZY_M')
            a_bids, a_asks = get_book(s, 'CRZY_A')
            pos = get_positions(s)

            for buy_tkr, asks, sell_tkr, bids in (('CRZY_A', a_asks, 'CRZY_M', m_bids),
                                                  ('CRZY_M', m_asks, 'CRZY_A', a_bids)):
                qty, buy_px, sell_px = arb_size(asks, bids)
                qty = headroom(pos, buy_tkr, sell_tkr, qty)
                if qty > 0:
                    order(s, buy_tkr, 'BUY', qty, buy_px)       # both sides back to back, no sleep
                    order(s, sell_tkr, 'SELL', qty, sell_px)
                    s.post(BASE + '/commands/cancel', params={'all': 1})   # remove unfilled leftovers
                    flatten(s, get_positions(s))
                    print(f'tick {tick}: BUY {qty} {buy_tkr} @ {buy_px} / SELL {sell_tkr} @ {sell_px}')
                    break    # both directions can't be crossed at once

            # IMPORTANT to update the tick at the end of the loop to check that the algorithm should still run or not
            tick = get_tick(s)

        # finish flat
        s.post(BASE + '/commands/cancel', params={'all': 1})
        flatten(s, get_positions(s))

if __name__ == '__main__':
    # register the custom signal handler for graceful shutdowns
    signal.signal(signal.SIGINT, signal_handler)
    main()

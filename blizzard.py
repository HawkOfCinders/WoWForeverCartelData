"""Hourly auction snapshots of WoW Forever from Blizzard's Game Data API, saved into the viewer's price history.

The in-game bulk scan can only be asked for about once every 15 minutes (and the server sometimes ignores it); Blizzard publishes a snapshot of every
auction house about once an hour for anyone with a free API client, whether or not the game is running. This module fetches those snapshots, boils each
item down to the same figures a bulk scan keeps (mean of the five cheapest unit buyouts, the cheapest, how many listings, units) and hands them to
history.Store.add_api_snapshot.

The Forever API is not documented by Blizzard; what is known comes from community posts (see Viewer/README.md, "Blizzard API"). Nothing here has been
checked against a live response by the author, so the parsing is deliberately tolerant and an unexpected answer is reported with what it looked like
instead of being guessed at.

Needs a client ID and secret from https://develop.battle.net (free, own account). They are kept only in Viewer/data/blizzard_api.json on this computer,
sent only to Blizzard (oauth.battle.net and the regional api.blizzard.com host), and never written to the log or the status line.
"""
import base64
import hashlib
import heapq
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime

REGIONS = ('us', 'eu', 'kr', 'tw')
RULESETS = {1: 'PvP', 2: 'Normal', 3: 'Roleplay', 15: 'Roleplay PvP'}
# Auction house IDs as the community has worked them out (an answer on Blizzard's forum, not documented): which faction and ruleset a house is.
# Blackwater is the neutral house. Houses 112, 115 and 118 are reported empty. The viewer can check a guess against your own scans (Compare).
HOUSES = {
    110: ('Alliance', 'PvP'), 111: ('Alliance', 'Normal'), 112: ('Alliance', 'Hardcore'),
    113: ('Horde', 'PvP'), 114: ('Horde', 'Normal'), 115: ('Horde', 'Hardcore'),
    116: ('Blackwater', 'PvP'), 117: ('Blackwater', 'Normal'), 118: ('Blackwater', 'Hardcore'),
    119: ('Alliance', 'Roleplay'), 120: ('Horde', 'Roleplay'), 121: ('Blackwater', 'Roleplay'),
    123: ('Alliance', 'Roleplay PvP'), 124: ('Horde', 'Roleplay PvP'), 125: ('Blackwater', 'Roleplay PvP'),
}
TOKEN_URL = 'https://oauth.battle.net/token'
MAX_BYTES = 200_000_000     # a house is about 9 MB; refuse anything absurd
TIMEOUT = 90
MIN_MINUTES = 50            # snapshots are hourly: asking again sooner than this finds nothing new
CONFIG_NAME = 'blizzard_api.json'

DEFAULT_CONFIG = dict(client_id='', client_secret='', region='eu', ruleset=2, houses={}, important_only=True, auto=False, server_url='')


class ApiError(Exception):
    """A failure the user can read: no secrets, no raw tokens. `status` is the HTTP status when there was one; `fatal` says that trying the next
    house would fail the same way (bad credentials)."""
    def __init__(self, message, status=None, fatal=False):
        super().__init__(message)
        self.status = status
        self.fatal = fatal


# ---- settings ----------------------------------------------------------------------------------------------------------
def load_config(path):
    """The saved settings merged over the defaults; a missing or broken file gives the defaults. BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET
    in the environment fill in a blank ID or secret."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict):
        for key in ('client_id', 'client_secret'):
            if isinstance(data.get(key), str):
                cfg[key] = data[key].strip()
        if data.get('region') in REGIONS:
            cfg['region'] = data['region']
        if isinstance(data.get('ruleset'), int) and not isinstance(data.get('ruleset'), bool):
            cfg['ruleset'] = data['ruleset']
        if isinstance(data.get('server_url'), str):
            cfg['server_url'] = data['server_url'].strip()[:300]
        for key in ('important_only', 'auto'):
            if isinstance(data.get(key), bool):
                cfg[key] = data[key]
        if isinstance(data.get('houses'), dict):
            for key, value in data['houses'].items():
                if str(key).isdigit() and isinstance(value, dict):
                    cfg['houses'][str(int(key))] = dict(name=str(value.get('name') or '')[:80], target=str(value.get('target') or '')[:200])
    cfg['client_id'] = cfg['client_id'] or os.environ.get('BLIZZARD_CLIENT_ID', '').strip()
    cfg['client_secret'] = cfg['client_secret'] or os.environ.get('BLIZZARD_CLIENT_SECRET', '').strip()
    return cfg


def save_config(path, cfg):
    """Writes the settings (replacing the file in one step, so a crash never leaves half of it)."""
    tmp = str(path) + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump({k: cfg[k] for k in DEFAULT_CONFIG}, handle, indent=2)
    os.replace(tmp, path)


def configured(cfg):
    """True when the viewer can fetch from Blizzard itself: client ID, secret and at least one house."""
    return bool(cfg.get('client_id') and cfg.get('client_secret') and cfg.get('houses'))


def server_configured(cfg):
    """True when snapshots can be taken from a collector's data (serversync.py): its web address and at least one house."""
    return bool(cfg.get('server_url') and cfg.get('houses'))


def snapshot_time(modified, now):
    """The time a snapshot is dated: Blizzard's Last-Modified when it is believable (not older than two days, not in the future), else the time of the fetch."""
    stamp = modified if modified and now - 2 * 86400 < modified <= now + 300 else now
    return float(int(stamp))


# ---- naming ------------------------------------------------------------------------------------------------------------
def house_label(house, name=None):
    """'Horde · PvP' for a house the community has identified, else its name from the API."""
    known = HOUSES.get(int(house))
    return f'{known[0]} · {known[1]}' if known else (name or f'House {house}')


def market_for(region, house, name=None):
    """The market the snapshots of a house are saved under (realm / faction / place, like a scan's market): 'Forever API EU PvP / Horde / house 113'."""
    region = region.upper()
    known = HOUSES.get(int(house))
    if known:
        return f'Forever API {region} {known[1]} / {known[0]} / house {house}'
    return f'Forever API {region} / {name or "Auction House"} / house {house}'


# ---- the web client ------------------------------------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the token must only ever go to the host it was made for."""
    def redirect_request(self, *args, **kwargs):
        return None


def _default_open(request, timeout):
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def parse_http_date(text):
    """Unix time of an HTTP date header (Last-Modified), or None."""
    try:
        return parsedate_to_datetime(text).timestamp() if text else None
    except (TypeError, ValueError):
        return None


class Client:
    """Talks to Blizzard. `opener(request, timeout)` is urllib's by default; tests give a fake one. `clock` is time.time by default."""
    def __init__(self, client_id, client_secret, region='eu', opener=None, clock=time.time):
        if region not in REGIONS:
            raise ApiError('Unknown region ' + str(region))
        self.id, self.secret, self.region = client_id, client_secret, region
        self.opener, self.clock = opener or _default_open, clock
        self._token = None
        self._expires = 0

    # one HTTP call: (status, headers with lower-case names, body bytes)
    def _call(self, request):
        try:
            response = self.opener(request, TIMEOUT)
        except urllib.error.HTTPError as ex:
            response = ex
        except (urllib.error.URLError, OSError) as ex:
            raise ApiError('Could not reach Blizzard (' + str(getattr(ex, 'reason', ex))[:100] + ')')
        try:
            status = getattr(response, 'status', None) or getattr(response, 'code', 200)
            headers = {k.lower(): v for k, v in response.headers.items()}
            body = response.read(MAX_BYTES + 1)
        except OSError as ex:
            raise ApiError('The connection to Blizzard broke (' + str(ex)[:100] + ')')
        finally:
            try:
                response.close()
            except Exception:
                pass
        if len(body) > MAX_BYTES:
            raise ApiError('Blizzard sent an unexpectedly large answer; ignored')
        return status, headers, body

    def token(self):
        """An OAuth access token (client credentials), kept until a minute before it runs out."""
        if self._token and self.clock() < self._expires:
            return self._token
        auth = base64.b64encode(f'{self.id}:{self.secret}'.encode()).decode()
        request = urllib.request.Request(TOKEN_URL, data=b'grant_type=client_credentials', method='POST', headers={
            'Authorization': 'Basic ' + auth, 'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': 'CartelViewer'})
        status, _headers, body = self._call(request)
        if status in (400, 401):
            raise ApiError('Battle.net rejected the client ID or secret', status, fatal=True)
        if status != 200:
            raise ApiError(f'Battle.net gave HTTP {status} for the token', status)
        try:
            data = json.loads(body)
            self._token = data['access_token']
            self._expires = self.clock() + max(60, int(data.get('expires_in', 3600)) - 60)
        except (ValueError, KeyError, TypeError):
            raise ApiError('Battle.net sent a token answer that could not be read')
        return self._token

    def get(self, path, since=None):
        """GET a Game Data path in the Forever namespace: (status, headers, parsed JSON or None for 304, raw bytes)."""
        query = urllib.parse.urlencode({'namespace': 'dynamic-forever-' + self.region, 'locale': 'en_US'})
        url = f'https://{self.region}.api.blizzard.com{path}?{query}'
        for attempt in (0, 1):
            headers = {'Authorization': 'Bearer ' + self.token(), 'User-Agent': 'CartelViewer', 'Accept': 'application/json'}
            if since:
                headers['If-Modified-Since'] = since
            status, answer, body = self._call(urllib.request.Request(url, headers=headers))
            if status == 401 and attempt == 0:
                self._token = None          # an expired token: get a new one once
                continue
            break
        if status == 304:
            return status, answer, None, b''
        if status != 200:
            detail = ''
            try:
                detail = str(json.loads(body).get('detail') or json.loads(body).get('error') or '')[:120]
            except (ValueError, AttributeError):
                pass
            reasons = {401: 'Blizzard did not accept the token', 403: 'Blizzard refused this client (403)', 404: 'Blizzard has no such page (404)',
                       429: 'Blizzard says too many requests (429); try again later'}
            raise ApiError(reasons.get(status, f'Blizzard answered HTTP {status}') + (': ' + detail if detail and status not in reasons else ''),
                           status, fatal=status in (401, 403))
        try:
            return status, answer, json.loads(body), body
        except ValueError:
            raise ApiError('Blizzard sent an answer that is not JSON')

    # ---- the Forever endpoints ----
    def rulesets(self):
        """[(id, name)] of the rulesets the API lists (it has no realms)."""
        _s, _h, data, _b = self.get('/data/wow/ruleset/index')
        out = []
        for entry in (data or {}).get('rulesets') or []:
            if isinstance(entry, dict) and isinstance(entry.get('id'), int):
                out.append((entry['id'], str(entry.get('name') or RULESETS.get(entry['id'], entry['id']))))
        return out

    def houses(self, ruleset):
        """[(id, name)] of the auction houses of a ruleset (the path needs its trailing slash)."""
        _s, _h, data, _b = self.get(f'/data/wow/ruleset/{int(ruleset)}/auctions/')
        out = []
        for entry in (data or {}).get('auctions') or []:
            if isinstance(entry, dict) and isinstance(entry.get('id'), int):
                out.append((entry['id'], str(entry.get('name') or '')))
        return out

    def house(self, ruleset, house, since=None):
        """One auction house: dict(unchanged=True) when Blizzard says nothing is new since `since` (the Last-Modified text of the last answer), else
        dict(listings=[(item, quantity, unit buyout or None)], modified=Unix time or None, modified_text, digest, shape). `shape` describes the answer for error
        messages."""
        base = f'/data/wow/ruleset/{int(ruleset)}/auctions/{int(house)}'
        status, headers, data, raw = self.get(base, since)
        if status == 304:
            return dict(unchanged=True)
        if not isinstance(data, dict):
            raise ApiError('The auction answer was not what was expected: ' + describe(data))
        lists = [data.get('auctions')]
        extra = b''
        if isinstance(data.get('commodities'), list):
            lists.append(data['commodities'])
        else:
            try:
                _s, _h, more, extra = self.get(base + '/commodities')
                if isinstance(more, dict):
                    lists.append(more.get('auctions'))
            except ApiError as ex:
                if ex.status != 404:
                    raise                   # a house without commodities is fine; any other trouble is not
        if not any(isinstance(item, list) for item in lists):
            raise ApiError('The auction answer had no list of auctions: ' + describe(data))
        listings = parse_listings(*[item for item in lists if isinstance(item, list)])
        modified_text = headers.get('last-modified')
        return dict(listings=listings, modified=parse_http_date(modified_text), modified_text=modified_text,
                    digest=hashlib.sha256(raw + extra).hexdigest(), shape=describe(data))


def describe(data):
    """A short, safe description of an answer's shape for an error message (key names and sizes, never values)."""
    if isinstance(data, dict):
        parts = []
        for key in list(data)[:12]:
            value = data[key]
            parts.append(f'{str(key)[:30]}[{len(value)}]' if isinstance(value, (list, dict)) else str(key)[:30])
        first = next((v[0] for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)), None)
        return '{' + ', '.join(parts) + '}' + (' first entry has {' + ', '.join(str(k)[:30] for k in list(first)[:12]) + '}' if first else '')
    return type(data).__name__


def parse_listings(*lists):
    """(item id, quantity, unit buyout in copper or None) of every auction in the given lists. Handles both kinds of entry: an item auction (buyout and
    quantity, the unit price is buyout / quantity; no buyout means bid only) and a commodity (unit_price, quantity). Entries that make no sense are skipped."""
    out = []
    for entries in lists:
        for a in entries:
            if not isinstance(a, dict):
                continue
            item = a.get('item')
            item = item.get('id') if isinstance(item, dict) else item
            qty = a.get('quantity', 1)
            if not isinstance(item, int) or isinstance(item, bool) or item <= 0 or not isinstance(qty, (int, float)) or isinstance(qty, bool) or qty <= 0:
                continue
            unit = None
            if isinstance(a.get('unit_price'), (int, float)) and not isinstance(a.get('unit_price'), bool) and a['unit_price'] > 0:
                unit = float(a['unit_price'])
            elif isinstance(a.get('buyout'), (int, float)) and not isinstance(a.get('buyout'), bool) and a['buyout'] > 0:
                unit = a['buyout'] / qty
            out.append((item, int(qty), unit))
    return out


def summarize(listings, only=None):
    """{item: (price, minprice, samples, units, listings)}: what a bulk scan keeps for an item. price is the mean of the five cheapest unit buyouts,
    minprice the cheapest, samples how many went into the mean (price is None when nothing has a buyout, only a bid). `only` is a set of item IDs to keep."""
    units, count, prices = {}, {}, {}
    for item, qty, unit in listings:
        if only is not None and item not in only:
            continue
        units[item] = units.get(item, 0) + qty
        count[item] = count.get(item, 0) + 1
        if unit is not None:
            prices.setdefault(item, []).append(unit)
    out = {}
    for item in units:
        cheapest = heapq.nsmallest(5, prices.get(item, ()))
        out[item] = (sum(cheapest) / len(cheapest) if cheapest else None, cheapest[0] if cheapest else None, len(cheapest), units[item], count[item])
    return out


# ---- fetch and save ----------------------------------------------------------------------------------------------------
def fetch(store, client, cfg, important_ids=None, now=None, force=False, progress=None):
    """Fetches the chosen auction houses and saves each new snapshot. Returns one dict per house: house, market, status, message and, when saved,
    items, listings and when. Statuses: 'stored', 'unchanged' (nothing new yet), 'too soon' (asked less than MIN_MINUTES ago), 'empty', 'error'.
    A failure of one house never stops the others, except bad credentials, which would fail the same way for all."""
    now = now if now is not None else time.time()
    only = set(important_ids) if cfg.get('important_only') and important_ids else None
    results = []
    for key, option in cfg['houses'].items():
        house = int(key)
        market = option.get('target') or market_for(client.region, house, option.get('name'))
        result = dict(house=house, market=market, status='error', message='')
        results.append(result)
        if progress:
            progress(f'Fetching {house_label(house, option.get("name"))}…')
        state_key = f'{client.region}:{house}'
        try:
            state = store.api_state(state_key)
            if state and not force and now - (state['fetched'] or 0) < MIN_MINUTES * 60:
                result.update(status='too soon', message=f'asked {int((now - state["fetched"]) / 60)} min ago; snapshots come hourly')
                continue
            got = client.house(cfg['ruleset'], house, since=None if force or not state else state['modified'])
            if got.get('unchanged') or (state and state['hash'] == got.get('digest')):
                store.api_mark(state_key, state['hash'] if state else None, now, state['modified'] if state else None, state['snapshot'] if state else None)
                result.update(status='unchanged', message='no new snapshot yet')
                continue
            if not got['listings']:
                store.api_mark(state_key, got['digest'], now, got['modified_text'], state['snapshot'] if state else None)
                result.update(status='empty', message='the house holds no auctions (' + got['shape'] + ')')
                continue
            stamp = snapshot_time(got['modified'], now)
            summary = summarize(got['listings'], only)
            saved = store.add_api_snapshot(market, stamp, summary, now)
            store.api_mark(state_key, got['digest'], now, got['modified_text'], stamp)
            if not saved:
                result.update(status='unchanged', message='that snapshot is already saved')
                continue
            result.update(status='stored', items=saved, listings=len(got['listings']), when=stamp,
                          message=f'{saved:,} items from {len(got["listings"]):,} auctions')
        except ApiError as ex:
            result.update(status='error', message=str(ex))
            if ex.fatal:
                break
    return results


def check_agreement(store, region, houses, game_markets):
    """Lines that say how alike each API house's saved prices are to each game market's (the newest prices of both, items they share): the way to
    see which house is your market before merging. [(house, market, items in common, median ratio, share within 25%)]."""
    out = []
    for house in houses:
        api_market = market_for(region, house)
        for game in game_markets:
            if game == api_market:
                continue
            n, ratio, near = store.price_agreement(api_market, game)
            if n:
                out.append((house, game, n, ratio, near))
    return sorted(out, key=lambda r: (r[0], -(r[4] or 0)))

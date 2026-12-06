"""Hourly collector for the Cartel viewer: fetches the Blizzard auction snapshot of WoW Forever and keeps a small file per snapshot.

Runs on a schedule in GitHub Actions (see .github/workflows/collect.yml), so the price history has points while your own computer is off. The viewer
(Viewer/serversync.py) downloads the files it is missing when it opens. Only the standard library and blizzard.py (copied next to this file by
Collector/prepare.py) are used.

Files written (all inside the repository folder):
  data/<region>-<house>/<YYYYMMDDTHHMMSSZ>.json.gz   one snapshot: {"format":"cartel-api-snapshot","version":1,"region","house","ruleset","time",
                                                     "rows":[[item, price, minprice, samples, units, listings], ...]}
  index.json                                          the snapshots the viewer can fetch: {"format":"cartel-api-index","version":1,"updated",
                                                     "houses":{"eu-113":{"region","house","snapshots":[{"time","file"},...]}}}
  state.json                                          what the last fetch of each house returned (Last-Modified and a digest), so an unchanged snapshot is skipped

Settings (config.json): {"region":"eu","ruleset":2,"houses":[113],"all_items":false}. The Blizzard client ID and secret come from the environment
(BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET; in GitHub they are repository secrets) and are never written to a file.
"""
import gzip
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import blizzard

KEEP_DAYS = 45          # snapshot files older than this are deleted (they stay in git's history)
MAX_SNAPSHOTS = 1300    # per house in the index (about 54 days of hourly snapshots)
FORMAT = 'cartel-api-snapshot'
INDEX_FORMAT = 'cartel-api-index'


def read_json(path, default):
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json(path, data):
    """Writes a JSON file in one step (a crash never leaves half of it)."""
    tmp = str(path) + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, separators=(',', ':'), sort_keys=True)
        handle.write('\n')
    os.replace(tmp, path)


def file_name(region, house, stamp):
    when = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return f'data/{region}-{house}/{when}.json.gz'


def write_snapshot(root, region, house, ruleset, stamp, summary):
    """Writes one snapshot file; returns its path relative to the repository folder."""
    rel = file_name(region, house, stamp)
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [[item, None if price is None else round(price, 2), None if minprice is None else round(minprice, 2), samples, units, listings]
            for item, (price, minprice, samples, units, listings) in sorted(summary.items())]
    body = json.dumps({'format': FORMAT, 'version': 1, 'region': region, 'house': house, 'ruleset': ruleset, 'time': int(stamp), 'rows': rows},
                      separators=(',', ':')).encode()
    tmp = str(path) + '.tmp'
    with open(tmp, 'wb') as handle:
        # mtime=0 so the same snapshot always gives the same bytes
        with gzip.GzipFile(fileobj=handle, mode='wb', compresslevel=9, mtime=0) as gz:
            gz.write(body)
    os.replace(tmp, path)
    return rel


def run(root, client, now=None, log=print):
    """One collection pass over the houses in config.json. Returns the number of new snapshots written. Raises blizzard.ApiError for bad credentials
    (so the workflow fails and you see it); any other trouble with a house is logged and the other houses go on."""
    root = Path(root)
    now = now if now is not None else time.time()
    cfg = read_json(root / 'config.json', {})
    region = cfg.get('region') if cfg.get('region') in blizzard.REGIONS else client.region
    ruleset = cfg.get('ruleset') if isinstance(cfg.get('ruleset'), int) else 2
    houses = [h for h in cfg.get('houses', []) if isinstance(h, int)]
    ids = None
    if not cfg.get('all_items'):
        ids = {i for i in read_json(root / 'important_ids.json', []) if isinstance(i, int)}
        if not ids:
            raise blizzard.ApiError('important_ids.json is missing or empty (run Collector/prepare.py again, or set "all_items": true in config.json)')
    state = read_json(root / 'state.json', {})
    index = read_json(root / 'index.json', {})
    index_houses = index.get('houses') if isinstance(index.get('houses'), dict) else {}
    written = 0
    for house in houses:
        key = f'{region}-{house}'
        entry = index_houses.setdefault(key, {'region': region, 'house': house, 'snapshots': []})
        snapshots = [s for s in entry.get('snapshots', []) if isinstance(s, dict) and isinstance(s.get('time'), int) and isinstance(s.get('file'), str)]
        known = state.get(key, {}) if isinstance(state.get(key), dict) else {}
        try:
            got = client.house(ruleset, house, since=known.get('modified'))
            if got.get('unchanged') or known.get('hash') == got.get('digest'):
                log(f'{key}: nothing new')
                continue
            if not got['listings']:
                state[key] = dict(known, hash=got['digest'], modified=got['modified_text'])
                log(f'{key}: the house holds no auctions')
                continue
            stamp = blizzard.snapshot_time(got['modified'], now)
            state[key] = dict(hash=got['digest'], modified=got['modified_text'], snapshot=int(stamp))
            if any(s['time'] == int(stamp) for s in snapshots):
                log(f'{key}: snapshot {int(stamp)} is already saved')
                continue
            summary = blizzard.summarize(got['listings'], ids)
            rel = write_snapshot(root, region, house, ruleset, stamp, summary)
            snapshots.append({'time': int(stamp), 'file': rel})
            written += 1
            log(f'{key}: saved {len(summary):,} items from {len(got["listings"]):,} auctions as {rel}')
        except blizzard.ApiError as ex:
            if ex.fatal:
                raise
            log(f'{key}: {ex}')
        finally:
            # newest last, bounded, and the files of dropped or old snapshots deleted
            snapshots.sort(key=lambda s: s['time'])
            keep = [s for s in snapshots if s['time'] > now - KEEP_DAYS * 86400][-MAX_SNAPSHOTS:]
            for old in snapshots:
                if old not in keep and re.fullmatch(r'data/[a-z]{2}-\d+/\d{8}T\d{6}Z\.json\.gz', old['file']):
                    try:
                        (root / old['file']).unlink()
                    except OSError:
                        pass
            entry['snapshots'] = keep
    index = {'format': INDEX_FORMAT, 'version': 1, 'updated': int(now), 'houses': index_houses}
    if written or not (root / 'index.json').exists():
        write_json(root / 'index.json', index)
    else:                                   # nothing new: leave index.json alone, so there is nothing to commit
        previous = read_json(root / 'index.json', {})
        if previous.get('houses') != index_houses:
            write_json(root / 'index.json', index)
    write_json(root / 'state.json', state)
    return written


def main(argv=None):
    root = Path(argv[1]) if argv and len(argv) > 1 else Path(__file__).resolve().parent
    client_id = os.environ.get('BLIZZARD_CLIENT_ID', '').strip()
    secret = os.environ.get('BLIZZARD_CLIENT_SECRET', '').strip()
    if not client_id or not secret:
        print('Set BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET (in GitHub: Settings > Secrets and variables > Actions).')
        return 2
    region = read_json(root / 'config.json', {}).get('region', 'eu')
    try:
        run(root, blizzard.Client(client_id, secret, region if region in blizzard.REGIONS else 'eu'))
    except blizzard.ApiError as ex:
        print('Collector stopped:', ex)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))

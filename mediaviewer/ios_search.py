"""Build incremental, reusable date ranges for QR searches in Apple Photos."""

import datetime as dt
from bisect import bisect_left
from collections import defaultdict
from pathlib import Path

from . import media

SEARCH_RADII = (60, 3600, 2 * 3600)
MAX_SEARCH_RADIUS = 4 * 3600


def _iso(seconds):
    return dt.datetime.fromtimestamp(seconds, dt.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def add_native_date_bounds(manifest):
    """Send a UTC midnight and numeric offsets for precise Shortcuts dates."""
    ranges = [*manifest.get('windows', [])]
    ranges.extend(query for group in manifest.get('search', []) for stage in group['stages']
                  for query in stage['queries'])
    for window in ranges:
        if window.get('from') and window.get('to'):
            start = dt.datetime.fromisoformat(window['from'])
            end = dt.datetime.fromisoformat(window['to'])
            if start.tzinfo is None or end.tzinfo is None or start >= end:
                raise ValueError('Некорректный диапазон времени в списке iPhone')
            midnight = start.astimezone(dt.UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            window['utcDay'] = _iso(midnight.timestamp())
            window['fromDaySecond'] = (start - midnight).total_seconds()
            # Find Photos uses inclusive bounds. Stay below the next interval
            # to avoid returning an asset twice at a shared boundary.
            window['throughDaySecond'] = (end - midnight).total_seconds() - 0.000001


def add_day_catalogs(manifest):
    """Use calendar-day lookups and map each candidate minute to its search range."""
    for group in manifest['search']:
        ranges = {query['id']: (dt.datetime.fromisoformat(query['from']).timestamp(),
                                dt.datetime.fromisoformat(query['to']).timestamp())
                  for stage in group['stages'] for query in stage['queries']}
        # Older saved lists contain ranges shorter than a minute. Their original
        # search must keep those boundaries instead of rounding them outwards.
        if any(start % 60 or end % 60 for start, end in ranges.values()):
            continue
        days = {}
        query_days = {}
        for range_id, (lower, upper) in ranges.items():
            start, end = int(lower), int(upper)
            day = dt.datetime.fromtimestamp(start).date()
            day_keys = []
            while True:
                day_start = int(dt.datetime.combine(day, dt.time()).timestamp())
                if day_start >= end:
                    break
                next_day = day + dt.timedelta(days=1)
                day_end = int(dt.datetime.combine(next_day, dt.time()).timestamp())
                day_key = day.isoformat()
                local_start = dt.datetime.fromtimestamp(day_start).astimezone()
                catalog = days.setdefault(day_key, {
                    'from': _iso(day_start), 'to': _iso(day_end), 'minutes': {},
                    'localStart': local_start.strftime('%Y%m%d%H%M%z'), 'localMinutes': {},
                })
                for second in range(max(start, day_start), min(end, day_end), 60):
                    catalog['minutes'][str((second - day_start) // 60)] = range_id
                    local = dt.datetime.fromtimestamp(second).astimezone()
                    catalog['localMinutes'][local.strftime('%Y%m%d%H%M%z')] = range_id
                day_keys.append(day_key)
                day = next_day
            query_days[range_id] = day_keys
        for stage in group['stages']:
            for query in stage['queries']:
                query['days'] = query_days[query['id']]
        group['catalog'] = days


def ios_basket_manifest(dated_captures, taken_utc):
    """Build the basket manifest with separate date limits for each capture.

    Each stage names the still-pending hashes that can require a range. The
    search uses disjoint ranges per media type so Shortcuts can reuse hits.
    """
    windows = {}
    by_kind = defaultdict(list)
    for capture, day in dated_captures:
        kind = media.media_kind(Path(capture['filenames'][0]).suffix.lower()) or ''
        window = windows.setdefault((day, kind), {'from': '', 'to': '', 'kind': kind, 'captures': []})
        window['captures'].append(capture)
        if day is None:
            continue
        instant = taken_utc.get(capture['sha1'][0])
        if instant is None:
            center = int(dt.datetime.combine(day, dt.time(12)).timestamp())
            bands = [None] * len(SEARCH_RADII)
        else:
            # Captures in the same minute share query boundaries. Aligning the
            # edges also prevents neighboring captures from creating tiny ranges.
            center = int(instant // 60) * 60
            bands = [(center - radius, center + radius) for radius in SEARCH_RADII]
        start, end = center - MAX_SEARCH_RADIUS, center + MAX_SEARCH_RADIUS
        by_kind[kind].append((capture, [*bands, (start, end)]))

        # The receipt reuses one lookup per date and media type. Its window
        # covers the search ranges of all captures in that group.
        start_iso, end_iso = _iso(start), _iso(end)
        window['from'] = min(window['from'] or start_iso, start_iso)
        window['to'] = max(window['to'], end_iso)

    search = []
    for kind, captures in by_kind.items():
        edges = sorted({bound for _, bands in captures for band in bands if band for bound in band})
        stages = []
        for stage in range(len(SEARCH_RADII) + 1):
            needed = defaultdict(list)
            targets = []
            for capture, bands in captures:
                band = bands[stage]
                if band is None:
                    continue
                lower, upper = band
                indices = range(bisect_left(edges, lower), bisect_left(edges, upper))
                digest = capture['sha1'][0]
                for index in indices:
                    needed[index].append(digest)
                targets.append({'sha1': digest, 'name': capture['filenames'][0],
                                'ranges': '|'.join(str(index) for index in indices)})
            if targets:
                queries = [{'id': str(index), 'from': _iso(edges[index]), 'to': _iso(edges[index + 1]),
                            'needed': '|'.join(digests)} for index, digests in sorted(needed.items())]
                stages.append({'queries': queries, 'targets': targets,
                               'pass': 'final' if stage == len(SEARCH_RADII) else 'narrow'})
        search.append({'kind': kind, 'digests': '|'.join(capture['sha1'][0] for capture, _ in captures),
                       'stages': stages})
    return {'format': 'mediaviewer-ios-basket-v2', 'windows': list(windows.values()), 'search': search}


def compact_basket_manifest(dated_captures, taken_utc, sizes):
    """Coalesce nearby captures and search disjoint slices as the window grows."""
    windows = [{'captures': [capture for capture, _ in dated_captures]}]
    by_kind = defaultdict(list)
    undated = []
    for capture, day in dated_captures:
        digest, = capture['sha1']
        if day is None:
            undated.append(capture['filenames'][0])
            continue
        kind = media.media_kind(Path(capture['filenames'][0]).suffix.lower()) or ''
        instant = taken_utc.get(digest)
        center = int(instant // 60) * 60 if instant is not None else int(
            dt.datetime.combine(day, dt.time(12)).timestamp())
        by_kind[kind].append((center, digest, instant is not None))

    def time_slice(lower, upper):
        # Find Photos uses inclusive bounds. Use millisecond precision for the last instant.
        return {'from': _iso(lower), 'to': dt.datetime.fromtimestamp(upper - .001, dt.UTC)
                .isoformat(timespec='milliseconds').replace('+00:00', 'Z')}

    groups = []
    for kind, entries in by_kind.items():
        clusters = []
        for entry in sorted(entries):
            if not clusters or entry[0] - clusters[-1][-1][0] >= 2 * MAX_SEARCH_RADIUS:
                clusters.append([])
            clusters[-1].append(entry)
        for cluster in clusters:
            low, high = cluster[0][0], cluster[-1][0]
            stages = []
            previous = None
            radii = (SEARCH_RADII[0], SEARCH_RADII[1], MAX_SEARCH_RADIUS) if all(e[2] for e in cluster) else (MAX_SEARCH_RADIUS,)
            for radius in radii:
                start, end = low - radius, high + radius
                slices = [time_slice(start, end)] if previous is None else [
                    time_slice(start, previous[0]), time_slice(previous[1], end)]
                stages.append({'slices': slices})
                previous = start, end
            targets = {digest: sizes[digest] for _, digest, _ in cluster}
            day_start = dt.datetime.fromtimestamp(previous[0]).replace(hour=0, minute=0, second=0, microsecond=0)
            day_end = dt.datetime.fromtimestamp(previous[1] - 1).replace(hour=0, minute=0, second=0, microsecond=0)
            fallback = {'slices': [{'from': _iso(day_start.timestamp()),
                                    'to': _iso((day_end + dt.timedelta(days=1)).timestamp())}]}
            groups.append({'id': str(len(groups)), 'kind': kind, 'stages': [*stages, fallback],
                           'fallback': str(len(stages) + 1), 'targets': targets,
                           'sizes': size_keys(targets.values())})
    return {'format': 'mediaviewer-ios-basket-v3', 'windows': windows, 'groups': groups, 'undated': undated}


def size_keys(sizes):
    keys = sorted(set(sizes))
    return '|' + ''.join(f'{size}|' for size in keys)

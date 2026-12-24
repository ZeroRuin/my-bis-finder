"""Import published Wiki DPS JSON; never queries the Wiki or changes mechanics."""
import argparse
import collections
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import time
import urllib.error
import urllib.request

UPSTREAM = 'weirdgloop/osrs-dps-calc'
FILES = ('equipment', 'monsters', 'spells')
UA = 'MyBiSFinder-data-updater/1.0 (+https://github.com/ZeroRuin/my-bis-finder)'


def fetch(url):
    headers = {'User-Agent': UA, 'Accept': 'application/vnd.github+json'}
    token = os.environ.get('GH_TOKEN')
    if token and url.startswith('https://api.github.com/'):
        headers['Authorization'] = 'Bearer ' + token
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=45) as response:
                data = response.read(12_000_001)
                if len(data) > 12_000_000:
                    raise ValueError('Download exceeds 12 MB limit')
                return data
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == 3:
                raise
            delay = error.headers.get('Retry-After', '')
            time.sleep(min(int(delay), 60) if delay.isdigit() else 2 ** (attempt + 1))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate(kind, rows, previous):
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'{kind}: empty or non-list dataset')
    if previous and not .8 <= len(rows) / len(previous) <= 1.2:
        raise ValueError(f'{kind}: record count changed by more than 20%; inspect manually')
    nested = {
        'equipment': {'bonuses': ('str', 'ranged_str', 'magic_str', 'prayer'),
                      'offensive': ('stab', 'slash', 'crush', 'magic', 'ranged'),
                      'defensive': ('stab', 'slash', 'crush', 'magic', 'ranged')},
        'monsters': {'skills': ('atk', 'def', 'str', 'hp', 'ranged', 'magic'),
                     'defensive': ('stab', 'slash', 'crush', 'magic', 'light', 'standard', 'heavy', 'flat_armour')},
        'spells': {}}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str) or not row['name']:
            raise ValueError(f'{kind}: invalid record/name')
        if kind != 'spells' and (type(row.get('id')) is not int or row['id'] < 0):
            raise ValueError(f'{kind}: invalid ID')
        for group, fields in nested[kind].items():
            if not isinstance(row.get(group), dict) or any(not number(row[group].get(k)) for k in fields):
                raise ValueError(f'{kind}: invalid numeric {group} for {row["name"]}')
        if kind == 'equipment' and (not isinstance(row.get('slot'), str) or not number(row.get('speed'))):
            raise ValueError('equipment: invalid slot/speed')
        if kind == 'monsters' and (not isinstance(row.get('attributes'), list) or not isinstance(row.get('immunities'), dict)):
            raise ValueError('monsters: invalid attributes/immunities')
        if kind == 'spells' and (not number(row.get('max_hit')) or not isinstance(row.get('spellbook'), str)):
            raise ValueError('spells: invalid damage/spellbook')


def equivalent(left, right):
    # Reordering or formatting alone should not open an update PR; preserve duplicate records.
    return collections.Counter(map(canonical, left)) == collections.Counter(map(canonical, right))


def record_key(kind, row):
    if kind == 'spells':
        return row['name'], row['spellbook']
    return row['id'], row.get('version', '')


def incremental_json(kind, previous, incoming):
    """Keep unchanged records verbatim and in order; append genuinely new records.

    Match exact records before identities so duplicate IDs/versions cannot consume
    a different, unchanged profile. Genuine stat changes/removals remain visible.
    Decode bytes directly: Path.read_text() would normalize CRLF before we can
    preserve it. No semantic changes are made to the incoming dataset.
    """
    source = previous.decode('utf-8')
    decoder = json.JSONDecoder()
    old, spans = [], []
    pos = source.index('[') + 1
    while True:
        while pos < len(source) and source[pos].isspace():
            pos += 1
        if source[pos] == ']':
            break
        start = pos
        row, pos = decoder.raw_decode(source, pos)
        old.append(row)
        spans.append((start, pos))
        while pos < len(source) and source[pos].isspace():
            pos += 1
        if source[pos] == ',':
            pos += 1
        elif source[pos] != ']':
            raise ValueError('Invalid JSON array separator')
    if not old:
        raise ValueError('Cannot preserve an empty baseline')

    exact = collections.defaultdict(collections.deque)
    for index, row in enumerate(incoming):
        exact[canonical(row)].append(index)
    matched, used = {}, set()
    for index, row in enumerate(old):
        candidates = exact[canonical(row)]
        if candidates:
            target = candidates.popleft()
            matched[index] = target
            used.add(target)
    changed = collections.defaultdict(collections.deque)
    for index, row in enumerate(incoming):
        if index not in used:
            changed[record_key(kind, row)].append(index)
    for index, row in enumerate(old):
        if index not in matched and changed[record_key(kind, row)]:
            target = changed[record_key(kind, row)].popleft()
            matched[index] = target
            used.add(target)

    newline = '\r\n' if '\r\n' in source else '\n'
    prefix, suffix = source[:spans[0][0]], source[spans[-1][1]:]
    indent = prefix.rsplit('\n', 1)[-1] if '\n' in prefix else ''
    separator = (source[spans[0][1]:spans[1][0]] if len(spans) > 1
                 else ',' + newline + indent if '\n' in prefix else ', ')
    multiline = '\n' in source[spans[0][0]:spans[0][1]]

    def encode(row):
        if not multiline:
            return json.dumps(row, ensure_ascii=False)
        return json.dumps(row, ensure_ascii=False, indent=2).replace('\n', newline + indent)

    records = []
    for index, row in enumerate(old):
        if index in matched:
            replacement = incoming[matched[index]]
            records.append(source[spans[index][0]:spans[index][1]]
                           if canonical(row) == canonical(replacement) else encode(replacement))
    records.extend(encode(row) for index, row in enumerate(incoming) if index not in used)
    result = (prefix + separator.join(records) + suffix).encode('utf-8')
    if not equivalent(json.loads(result), incoming):
        raise ValueError('Incremental JSON output differs from incoming data')
    return result


def apply_overrides(filename, rows, manifest, lines):
    """Keep hand-entered values from a game update until the published data matches.

    Each override names one record (id, name, version), one dotted field, the
    value the published data still had when it was entered (`upstream`) and the
    value to keep (`value`). Published data equal to `value` retires the override;
    any other published value stops the import for review. Returns True when the
    manifest's override list changed.
    """
    entry = manifest.get('localOverrides', {}).get(filename)
    if not entry:
        return False
    kept = []
    for override in entry['records']:
        matches = [row for row in rows if row.get('id') == override['id']
                   and row.get('name') == override['name']
                   and row.get('version', '') == override.get('version', '')]
        label = f"{override['name']} {override['field']}"
        if len(matches) != 1:
            raise ValueError(f'{filename}: local override for {label} matches {len(matches)} records; review it')
        *parents, leaf = override['field'].split('.')
        target = matches[0]
        for key in parents:
            target = target[key]
        if target[leaf] == override['value']:
            lines.append(f"- {filename}: published data now has {label} {override['value']}; local override retired.")
        elif target[leaf] == override['upstream']:
            target[leaf] = override['value']
            kept.append(override)
        else:
            raise ValueError(f"{filename}: published {label} changed to {target[leaf]} "
                             f"(local override keeps {override['value']}); review it")
    if kept:
        lines.append(f'- {filename}: {len(kept)} local override(s) kept until the published data matches.')
    if len(kept) == len(entry['records']):
        return False
    if kept:
        entry['records'] = kept
    else:
        del manifest['localOverrides'][filename]
        if not manifest['localOverrides']:
            del manifest['localOverrides']
    return True


def refresh_slayer(directory, previous, updated):
    # A reviewed picker entry can represent several NPC IDs. Compare the
    # entire named family (including order), as well as the referenced IDs.
    old, new = json.loads(previous), json.loads(updated)
    old_hash = hashlib.sha256(previous).hexdigest()
    new_hash = hashlib.sha256(updated).hexdigest()
    refreshed = {}
    for filename in ('reviewed-locations.json', 'restricted-location-matches.json'):
        pack = json.loads((directory / filename).read_bytes())
        if pack['combatSourceSha256'] != old_hash:
            raise ValueError(f'{filename}: baseline needs Slayer review before importing monsters')
        names = {row['name'].strip().lower() for row in pack['rows']}
        ids = {row['id'] for row in pack['rows'] if 'id' in row}
        for row in pack['rows']:
            ids.update(row.get('catalogueIds', []))
            ids.update(row.get('evidenceNpcIds', []))

        def profiles(records):
            result = collections.defaultdict(list)
            for row in records:
                name = row['name'].strip().lower()
                if name in names or row['id'] in ids:
                    result[name].append(canonical({k: v for k, v in row.items() if k != 'image'}))
            return result

        before, after = profiles(old), profiles(new)
        affected = sorted(name for name in before.keys() | after.keys()
                          if before.get(name) != after.get(name))
        if affected:
            raise ValueError(f'{filename}: review changed Slayer profiles before importing: '
                             + ', '.join(affected))
        pack['combatSourceSha256'] = new_hash
        refreshed[filename] = pack
    from compile_konar_targets import compile_pack
    refreshed['konar-targets.json'] = compile_pack(
        (directory / 'konar-target-rules.json').read_bytes(), updated)
    return refreshed


def run(root):
    directory = root / 'src/main/resources/wiki-data'
    manifest = json.loads((directory / 'manifest.json').read_text())
    head = json.loads(fetch(f'https://api.github.com/repos/{UPSTREAM}/commits/main'))['sha']
    if len(head) != 40 or any(c not in '0123456789abcdef' for c in head):
        raise ValueError('Invalid upstream commit SHA')
    staged, lines = {}, [f'Upstream: https://github.com/{UPSTREAM}/commit/{head}', '']
    overrides_changed = False
    for kind in FILES:
        filename = kind + '.json'
        previous = (directory / filename).read_bytes()
        old = json.loads(previous)
        new = json.loads(fetch(f'https://raw.githubusercontent.com/{UPSTREAM}/{head}/cdn/json/{filename}'))
        validate(kind, new, old)
        overrides_changed |= apply_overrides(filename, new, manifest, lines)
        if equivalent(old, new):
            lines.append(f'- {filename}: unchanged.')
            continue
        commits = json.loads(fetch(f'https://api.github.com/repos/{UPSTREAM}/commits?sha={head}&path=cdn/json/{filename}&per_page=1'))
        changed_at = commits[0]['commit']['committer']['date'][:10]
        previous_date = manifest.get('upstreamFiles', {}).get(filename, {}).get('changedAt', manifest.get('importBaselineDates', {}).get(filename, manifest['dataSnapshotDate']))
        if changed_at < previous_date:
            lines.append(f'- {filename}: skipped older upstream snapshot ({changed_at}; local {previous_date}).')
            continue
        encoded = incremental_json(kind, previous, new)
        staged[filename] = encoded
        before, after = collections.Counter(map(canonical, old)), collections.Counter(map(canonical, new))
        lines.append(f'- {filename}: {len(old)} → {len(new)} records; {sum((after-before).values())} new/changed rows, {sum((before-after).values())} removed/replaced rows.')
        manifest['counts'][kind] = len(new)
        manifest['sha256'][filename] = hashlib.sha256(encoded).hexdigest()
        manifest.setdefault('upstreamFiles', {})[filename] = {'commit': head, 'changedAt': changed_at}
    slayer_dir = directory.parent / 'slayer-data'
    slayer = {}
    if 'monsters.json' in staged:
        slayer = refresh_slayer(slayer_dir, (directory / 'monsters.json').read_bytes(),
                                staged['monsters.json'])
        lines.append('- Slayer: reviewed and spawn mappings validated; automatic Konar targets rebuilt.')
    # Nothing is written until all downloads and validation succeed.
    if overrides_changed and not staged:
        (directory / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    if staged:
        manifest.setdefault('importBaselineDates', {kind + '.json': manifest['dataSnapshotDate'] for kind in FILES})
        manifest['dataSnapshotDate'] = dt.datetime.now(dt.timezone.utc).date().isoformat()
        manifest['source'] = 'OSRS Wiki DPS Calculator published JSON; see upstreamFiles for per-file provenance'
        for filename, encoded in staged.items():
            (directory / filename).write_bytes(encoded)
        (directory / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        for filename, pack in slayer.items():
            (slayer_dir / filename).write_text(json.dumps(pack, indent=2) + '\n', encoding='utf-8')
        notes = root / 'WIKI-DATA-NOTES.txt'
        notes.write_text('My BiS Finder offline Wiki data pack\n\nPublished OSRS Wiki DPS Calculator JSON datasets.\nSource: https://github.com/' + UPSTREAM + '\nNo live Wiki requests occur at plugin runtime.\n\nLast local import: ' + manifest['dataSnapshotDate'] + '\n\n' + '\n'.join(f'{k}: {v}' for k, v in manifest['counts'].items()) + '\n\nSee src/main/resources/wiki-data/manifest.json for hashes and per-file upstream commits/dates. Mechanics and special-case code require separate review.\n')
    report = '\n'.join(lines) + '\n\nValidation: JSON/schema/count checks passed. Mechanics self-test must pass before the workflow creates or updates its PR.\n'
    Path(os.environ.get('WIKI_UPDATE_REPORT', '/tmp/wiki-update-report.md')).write_text(report)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
            out.write(report)
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            out.write('changed=' + str(bool(staged) or overrides_changed).lower() + '\n')
    print(report)
    return bool(staged) or overrides_changed


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    run(parser.parse_args().root)

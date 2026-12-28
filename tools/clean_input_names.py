#!/usr/bin/env python3
"""Remove the leading space from input and feed names on a local Emoncms.

    clean_input_names.py                 show what would change, change nothing
    clean_input_names.py --apply         make the changes (stop airatoemoncms first)
    clean_input_names.py --undo FILE     put the old input names back from a backup

Older versions of airatoemoncms created inputs such as " heatpump_flowT". Inputs and
feeds are renamed in place, so IDs, process lists and history are kept. Inputs that
already have the clean name are deleted first, but only if they feed nothing.

emoncms.org is never touched.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

import yaml

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
SETTLE_SECONDS = 25  # more than two scan intervals


class Problem(Exception):
    pass


class Emoncms:
    def __init__(self, base, api_key):
        self.base, self._key = base, api_key

    def call(self, path, **params):
        url = f'{self.base}/{path}.json?{urllib.parse.urlencode(params)}'
        request = urllib.request.Request(url, headers={'Authorization': f'Bearer {self._key}'})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read())
        except (OSError, ValueError) as e:
            raise Problem(f'{path} failed: {e}')

    def listing(self, path):
        result = self.call(path)
        if not isinstance(result, list) or not result:
            raise Problem(f'{path} did not return a list')
        return result

    def change(self, path, **params):
        result = self.call(path, **params)
        if not isinstance(result, dict) or result.get('success') is not True:
            raise Problem(f'{path} {params} was refused: {result}')


def find_local(config):
    found = [d for d in config['destination']
             if not (urllib.parse.urlsplit(d['url']).hostname or '').endswith('emoncms.org')]
    if len(found) != 1:
        raise Problem(f'Expected one local Emoncms in the config, found {len(found)}')
    base, separator, _ = found[0]['url'].partition('/input/post')
    if not separator:
        raise Problem('The local url does not contain /input/post')
    return Emoncms(base, found[0]['api_key']), found[0]['group']


def spaced(items):
    return [i for i in items if i['name'] != i['name'].strip()]


def make_plan(server, group):
    inputs = [i for i in server.listing('input/list') if i['nodeid'] == group]
    feeds = [f for f in server.listing('feed/list') if f['tag'] == group]
    for kind, items in (('input', inputs), ('feed', feeds)):
        targets = [i['name'].strip() for i in spaced(items)]
        if len(targets) != len(set(targets)):
            raise Problem(f'Two {kind}s would get the same name')
    targets = {i['name'].strip() for i in spaced(inputs)}
    strays = [i for i in inputs if i['name'] in targets]
    for stray in strays:
        if stray.get('processList'):
            raise Problem(f"Input {stray['id']} {stray['name']!r} is in use, so it cannot be replaced")
    feed_names = {f['name'] for f in feeds}
    for feed in spaced(feeds):
        if feed['name'].strip() in feed_names:
            raise Problem(f"A feed called {feed['name'].strip()!r} already exists")
    return inputs, feeds, strays


def save_backup(directory, inputs, feeds):
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, f"emoncms-names-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}.json")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
        json.dump({'inputs': inputs, 'feeds': feeds}, f, indent=1)
    return path


def rename_input(server, item, name):
    server.change('input/set', inputid=item['id'], fields=json.dumps({'name': name}))


def check(server, group, before, removed):
    """Everything except the names must be as it was."""
    now = {i['id']: i for i in server.listing('input/list') if i['nodeid'] == group}
    expected = {i['id']: i for i in before if i['id'] not in removed}
    if set(now) != set(expected):
        raise Problem(f'Unexpected set of inputs: {sorted(set(now) ^ set(expected))}')
    for key, item in expected.items():
        if (now[key].get('processList') or '') != (item.get('processList') or ''):
            raise Problem(f'The process list of input {key} changed')
    return now


def apply(server, group, backup_dir):
    inputs, feeds, strays = make_plan(server, group)
    todo = spaced(inputs)
    if not todo and not spaced(feeds):
        print('Nothing to do: all names are already clean.')
        return

    print(f'Checking that nothing is uploading ({SETTLE_SECONDS} seconds)...')
    time.sleep(SETTLE_SECONDS)
    latest = {i['id']: i.get('time') for i in server.listing('input/list')}
    if any(latest.get(i['id']) != i.get('time') for i in inputs):
        raise Problem('Inputs are still being updated. Stop airatoemoncms first.')

    print('Backup:', save_backup(backup_dir, inputs, feeds))
    removed = set()
    by_name = {s['name']: s for s in strays}

    def clean(item):
        name = item['name'].strip()
        stray = by_name.get(name)
        if stray:
            server.change('input/delete', inputid=stray['id'])
            removed.add(stray['id'])
        rename_input(server, item, name)

    if todo:
        # Try one that feeds nothing before touching the rest
        todo.sort(key=lambda i: bool(i.get('processList')))
        clean(todo[0])
        if check(server, group, inputs, removed)[todo[0]['id']]['name'] != todo[0]['name'].strip():
            raise Problem('The first rename did not work')
        for item in todo[1:]:
            clean(item)
    for feed in spaced(feeds):
        server.change('feed/set', id=feed['id'], fields=json.dumps({'name': feed['name'].strip()}))

    left = spaced(check(server, group, inputs, removed).values())
    feeds_now = {f['id']: f for f in server.listing('feed/list') if f['tag'] == group}
    if left or spaced(feeds_now.values()):
        raise Problem('Some names still have spaces')
    if set(feeds_now) != {f['id'] for f in feeds}:
        raise Problem('Unexpected set of feeds')
    print(f'Done: {len(todo)} inputs and {len(spaced(feeds))} feeds renamed, {len(removed)} unused inputs deleted.')
    print('IDs and process lists are unchanged.')


def undo(server, group, path):
    with open(path) as f:
        old = {i['id']: i['name'] for i in json.load(f)['inputs'] if i['name'] != i['name'].strip()}
    count = 0
    for item in server.listing('input/list'):
        if item['nodeid'] == group and item['id'] in old and item['name'] == old[item['id']].strip():
            rename_input(server, item, old[item['id']])
            count += 1
    print(f'{count} inputs have their old names back. Feed names are left clean: nothing depends on them.')


def show(server, group):
    inputs, feeds, strays = make_plan(server, group)
    print(f'Server {server.base}, group {group}')
    print(f'{len(strays)} unused inputs would be deleted:', ', '.join(s['id'] for s in strays) or '-')
    for kind, items in (('inputs', spaced(inputs)), ('feeds', spaced(feeds))):
        print(f'{len(items)} {kind} would be renamed:')
        for item in items:
            print(f"  {item['id']:>4} {item['name']!r} -> {item['name'].strip()!r}")
    print('Dry run: nothing was changed.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', default=os.path.join(ROOT, 'config', 'airatoemoncms.yml'))
    parser.add_argument('--backup-dir', default=os.path.expanduser('~/airatoemoncms-backup'))
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--apply', action='store_true')
    action.add_argument('--undo', metavar='FILE')
    args = parser.parse_args(argv)
    try:
        with open(args.config) as f:
            server, group = find_local(yaml.safe_load(f))
        if args.apply:
            apply(server, group, args.backup_dir)
        elif args.undo:
            undo(server, group, args.undo)
        else:
            show(server, group)
    except Problem as e:
        print(f'STOPPED: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

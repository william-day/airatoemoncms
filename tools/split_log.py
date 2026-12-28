#!/usr/bin/env python3
"""Split one large airatoemoncms log into monthly files.

    python3 tools/split_log.py logs/airatoemoncms-old.log OUTPUT_DIR

The original is only read, never changed. Existing output files are never
overwritten. Lines without a date (tracebacks) stay with the line before them.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
from monthly_log import KEEP_PLAIN_MONTHS, compress_file, month_of, month_path, months_between

DATED_LINE = re.compile(rb'(\d{4}-(?:0[1-9]|1[0-2]))-\d{2} \d{2}:\d{2}:\d{2} ')


def split_log(source, output_dir, current_month):
    outputs, counts = {}, {}
    month = None
    pending = []  # undated lines before the first dated one
    try:
        with open(source, 'rb') as src:
            for line in src:
                match = DATED_LINE.match(line)
                if match:
                    month = match.group(1).decode()
                if month is None:
                    pending.append(line)
                    continue
                if month not in outputs:
                    path = month_path(os.path.join(output_dir, 'airatoemoncms.log'), month)
                    if os.path.exists(path) or os.path.exists(path + '.gz'):
                        raise FileExistsError(f'{path} (or its .gz) already exists')
                    outputs[month] = open(path, 'xb')
                    counts[month] = 0
                for item in pending + [line]:
                    outputs[month].write(item)
                    counts[month] += len(item)
                pending = []
    finally:
        for output in outputs.values():
            output.close()
    if pending:
        raise ValueError('No dated lines found - nothing was split')
    if sum(counts.values()) != os.path.getsize(source):
        raise RuntimeError('Sizes do not match - keep the original')
    for month, output in outputs.items():
        if months_between(month, current_month) > KEEP_PLAIN_MONTHS:
            compress_file(output.name)
    return counts


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    import time
    result = split_log(sys.argv[1], sys.argv[2], month_of(time.time()))
    for name, size in sorted(result.items()):
        print(f'{name}: {size} bytes')
    print('Every byte accounted for.')

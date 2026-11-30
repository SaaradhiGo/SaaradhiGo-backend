"""Fail when a change only touches line endings (30 Nov 2026).

Two PRs once restaged hundreds of files CRLF<->LF with no real change (backend #321, web #258).
This compares each changed file's line counts with and without --ignore-cr-at-eol: any
difference means line endings changed, and the check fails naming the files.

    python scripts/check_line_endings.py <base ref> <head ref>
"""
import subprocess
import sys


def numstat(base, head, *extra):
    out = subprocess.check_output(['git', 'diff', '--numstat', '-z', '--no-renames', *extra, base, head])
    rows = {}
    for item in out.decode('utf-8', 'replace').split('\0'):
        if item.count('\t') >= 2:
            added, deleted, path = item.split('\t', 2)
            rows[path] = (added, deleted)
    return rows


def main(base, head):
    base = subprocess.check_output(['git', 'merge-base', base, head], text=True).strip()
    plain = numstat(base, head)
    ignoring_cr = numstat(base, head, '--ignore-cr-at-eol')
    bad = sorted(p for p, v in plain.items() if v != ('-', '-') and ignoring_cr.get(p, ('0', '0')) != v)
    if bad:
        print(f'{len(bad)} file(s) change line endings (CRLF/LF). Restage them without the line-ending change:')
        for p in bad[:50]:
            print('  ', p)
        if len(bad) > 50:
            print(f'   ... and {len(bad) - 50} more')
        return 1
    print(f'Line endings unchanged in {len(plain)} changed file(s).')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2]))

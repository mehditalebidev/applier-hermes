"""Rebase a copied tracker database. The old prefix is text, never an I/O target."""
from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from app import config


def relocate(conn: sqlite3.Connection, data: Path, old_data: str, *, apply: bool) -> tuple[int, int]:
    root = data.resolve(strict=True)
    old = Path(old_data)
    if not old.is_absolute() or old == root or old == Path('/'):
        raise ValueError('Specify the old absolute data-directory prefix, not this directory or /.')
    located = missing = 0
    # Only these internal artifact columns refer to generated files.
    with conn:
        for table, field, folder in (('document', 'pdf_path', 'docs'), ('document', 'tex_path', 'docs'),
                                     ('applyrun', 'screenshot', 'apply')):
            for rowid, value in conn.execute(f'SELECT id,{field} FROM {table} WHERE {field} IS NOT NULL').fetchall():
                path = Path(value)
                if not path.is_relative_to(old):
                    continue
                rel = path.relative_to(old)
                # Refuse traversal and symlinks before touching a candidate file.
                if not rel.parts or rel.parts[0] != folder or '..' in rel.parts:
                    raise ValueError(f'Unexpected artifact path in {table} #{rowid}')
                target = root
                for part in rel.parts:
                    target /= part
                    if target.is_symlink():
                        raise ValueError(f'Symlink in {table} #{rowid} artifact')
                exists = target.is_file()
                located += int(exists)
                missing += int(not exists)
                if apply:
                    conn.execute(f'UPDATE {table} SET {field}=? WHERE id=?', (str(target) if exists else None, rowid))
    return located, missing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--old-data', required=True)
    parser.add_argument('--apply', action='store_true', help='Commit changes; otherwise preview. Back up first.')
    args = parser.parse_args()
    mode = 'rw' if args.apply else 'ro'
    with closing(sqlite3.connect(f'{config.DB_PATH.resolve().as_uri()}?mode={mode}', uri=True)) as conn:
        found, missing = relocate(conn, config.DATA_DIR, args.old_data, apply=args.apply)
    print(f'{"Applied" if args.apply else "Preview"}: {found} locally present references; {missing} missing references to clear.')


if __name__ == '__main__':
    main()

import sqlite3
from contextlib import closing
from pathlib import Path

from core.config import DATABASE_PATH
from tools.payment_tools import initialize_payment_tables

INVENTORY_SEED = [('WidgetA', 15), ('WidgetB', 10), ('GadgetX', 5), ('FakeItem', 0)]


def initialize_database(db_path: str | Path = DATABASE_PATH) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS inventory (
            item TEXT PRIMARY KEY,
            stock INTEGER NOT NULL CHECK (stock >= 0)
        )''')
        conn.executemany('INSERT OR IGNORE INTO inventory (item, stock) VALUES (?, ?)', INVENTORY_SEED)
        initialize_payment_tables(conn)


def display_inventory(db_path: str | Path = DATABASE_PATH) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute('SELECT item, stock FROM inventory ORDER BY item').fetchall()
    print('Current inventory:')
    for item, stock in rows:
        print(f'{item}: {stock}')


if __name__ == '__main__':
    initialize_database()
    display_inventory()
    print('Payment transaction and event tables ready.')
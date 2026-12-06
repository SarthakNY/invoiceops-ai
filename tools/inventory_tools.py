
import sqlite3
from contextlib import closing
from pathlib import Path

from pydantic import Field

from core.config import DATABASE_PATH
from core.llm import Tool
from core.schemas import Schema


class InventoryInput(Schema):
    item: str = Field(
        min_length=1,
        max_length=200,
    )


def get_inventory_item(
    item: str,
    db_path: str | Path = DATABASE_PATH,
) -> dict:
    path = Path(db_path).resolve()
    uri = path.as_uri() + "?mode=ro"

    with closing(
        sqlite3.connect(uri, uri=True)
    ) as conn:
        row = conn.execute(
            """
            SELECT item, stock
            FROM inventory
            WHERE item = ?
            """,
            (item,),
        ).fetchone()

    return {
        "item": item,
        "found": row is not None,
        "stock": row[1] if row else None,
    }


def make_inventory_tool(
    db_path: str | Path,
    allowed_items: set[str],
    cache: dict[str, dict],
) -> Tool:
    def lookup(item: str) -> dict:
        if item not in allowed_items:
            raise ValueError(
                "Product is not part of the current invoice."
            )

        if item not in cache:
            cache[item] = get_inventory_item(
                item,
                db_path,
            )

        return cache[item]

    return Tool(
        name="get_inventory_item",
        description=(
            "Retrieve the available stock for a product "
            "listed in the current invoice."
        ),
        input_schema=InventoryInput,
        handler=lookup,
    )
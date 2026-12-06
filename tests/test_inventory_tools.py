
import sqlite3

import pytest

from database.setup_db import initialize_database
from tools.inventory_tools import (
    get_inventory_item,
    make_inventory_tool,
)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "inventory.db"
    initialize_database(path)

    return path


def test_known_product(db_path):
    result = get_inventory_item(
        "WidgetA",
        db_path,
    )

    assert result["found"] is True
    assert result["stock"] == 15


def test_zero_stock(db_path):
    result = get_inventory_item(
        "FakeItem",
        db_path,
    )

    assert result["found"] is True
    assert result["stock"] == 0


def test_unknown_product(db_path):
    result = get_inventory_item(
        "WidgetC",
        db_path,
    )

    assert result["found"] is False
    assert result["stock"] is None


def test_parameterized_query(db_path):
    result = get_inventory_item(
        "' OR 1=1 --",
        db_path,
    )

    assert result["found"] is False

    assert get_inventory_item(
        "WidgetA",
        db_path,
    )["stock"] == 15


def test_missing_database(tmp_path):
    path = tmp_path / "missing.db"

    with pytest.raises(sqlite3.Error):
        get_inventory_item(
            "WidgetA",
            path,
        )

    assert not path.exists()


def test_inventory_tool_cache(
    db_path,
    monkeypatch,
):
    calls = []

    def lookup(item, path):
        calls.append(item)

        return {
            "item": item,
            "found": True,
            "stock": 5,
        }

    monkeypatch.setattr(
        "tools.inventory_tools.get_inventory_item",
        lookup,
    )

    cache = {}

    tool = make_inventory_tool(
        db_path,
        {"GadgetX"},
        cache,
    )

    tool.execute('{"item":"GadgetX"}')
    tool.execute('{"item":"GadgetX"}')

    assert calls == ["GadgetX"]
    assert cache["GadgetX"]["stock"] == 5

    with pytest.raises(ValueError):
        tool.execute('{"item":"WidgetA"}')
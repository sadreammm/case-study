from pathlib import Path

import pytest

from cars.inventory import import_inventory

WORKBOOK = Path(__file__).resolve().parents[1] / "Copy_of_sample_cars_dataset.xlsx"


@pytest.fixture
def inventory_db(tmp_path):
    path = tmp_path / "test.sqlite3"
    version = import_inventory(WORKBOOK, path, frozenset({4, 12, 80}))
    return path, version

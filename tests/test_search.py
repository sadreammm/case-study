import numpy as np

from cars.search import Filters, Search


class FakeEmbedder:
    version = "test"

    def __call__(self, texts, *, query=False):
        return np.tile(np.array([[1.0, 0.0]]), (len(texts), 1))


def test_eligibility_and_strict_budget(inventory_db):
    search = Search(*inventory_db)
    assert search.run(Filters(make="mazda", max_price=40_000))["listings"][0]["id"] == 12
    assert search.run(Filters(make="mazda", max_price=35_000))["total"] == 1
    assert search.run(Filters(make="mazda", max_price=35_000, max_price_exclusive=True))["total"] == 0
    assert all(row["asking_price_aed"] <= 30_000 for row in search.run(Filters(max_price=30_000))["listings"])


def test_sql_parameters_and_explicit_sort(inventory_db):
    search = Search(*inventory_db)
    assert search.run(Filters(make="' OR 1=1 --"))["total"] == 0
    results = search.run(Filters(sort="newest"), limit=5)["listings"]
    assert [row["year"] for row in results] == sorted((row["year"] for row in results), reverse=True)


def test_cache_never_reuses_different_budget(inventory_db):
    search = Search(*inventory_db, FakeEmbedder())
    first = Filters(max_price=40_000, preference="parking sensors and camera")
    equivalent = first.model_copy(update={"preference": "camera and parking sensors"})
    cheaper = first.model_copy(update={"max_price": 30_000})
    assert search.run(first)["cache"] == "miss"
    assert search.run(first)["cache"] == "exact"
    assert search.run(equivalent)["cache"] == "semantic"
    assert search.run(cheaper)["cache"] != "semantic"
    assert Search(*inventory_db, FakeEmbedder()).vectors.keys() == search.vectors.keys()

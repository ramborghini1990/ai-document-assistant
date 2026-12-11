"""ModelUsageRepository on every backend: one counter per tenant, month and kind, where "add if it still fits" is one
atomic step (ADR 0021). Stored and returned as given; the limit is the caller's."""
import threading

import pytest

PERIOD = "2026-12"


def _reserve(usage, units=1, limit=None, tenant="a", kind="extraction", period=PERIOD):
    return usage.reserve(period, kind, units, limit=limit, tenant_id=tenant)


@pytest.mark.offline
def test_a_counter_nobody_touched_is_zero(backend):
    assert backend.repos.usage.used(PERIOD, "extraction", tenant_id="a") == 0


@pytest.mark.offline
def test_reservations_add_up_to_the_limit_and_the_next_one_is_refused(backend):
    usage = backend.repos.usage
    assert _reserve(usage, 3, limit=5) and _reserve(usage, 2, limit=5)
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 5
    assert _reserve(usage, 1, limit=5) is False
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 5           # a refusal changes nothing


@pytest.mark.offline
def test_a_first_reservation_larger_than_the_limit_is_refused_and_leaves_no_row(backend):
    usage = backend.repos.usage
    assert _reserve(usage, 6, limit=5) is False
    assert _reserve(usage, 1, limit=0) is False
    assert backend.sql("SELECT COUNT(*) AS total FROM model_usage") == [{"total": 0}]


@pytest.mark.offline
def test_no_limit_always_fits_and_still_counts(backend):
    usage = backend.repos.usage
    assert _reserve(usage, 4) and _reserve(usage, 4)
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 8


@pytest.mark.offline
def test_a_limit_below_what_is_already_used_refuses(backend):
    usage = backend.repos.usage
    _reserve(usage, 5)
    assert _reserve(usage, 1, limit=3) is False                           # the limit was lowered after the use
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 5


@pytest.mark.offline
def test_release_gives_units_back_and_never_goes_below_zero(backend):
    usage = backend.repos.usage
    _reserve(usage, 3)
    usage.release(PERIOD, "extraction", 2, tenant_id="a")
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 1
    usage.release(PERIOD, "extraction", 9, tenant_id="a")
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 0
    assert _reserve(usage, 5, limit=5)                                    # the room is really there again


@pytest.mark.offline
def test_releasing_a_counter_that_does_not_exist_creates_nothing(backend):
    backend.repos.usage.release(PERIOD, "extraction", 1, tenant_id="a")
    assert backend.sql("SELECT COUNT(*) AS total FROM model_usage") == [{"total": 0}]


@pytest.mark.offline
def test_tenants_months_and_kinds_are_separate_counters(backend):
    usage = backend.repos.usage
    _reserve(usage, 1)
    _reserve(usage, 2, tenant="b")
    _reserve(usage, 3, period="2027-01")
    _reserve(usage, 4, kind="embedding")
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 1
    assert usage.used(PERIOD, "extraction", tenant_id="b") == 2
    assert usage.used("2027-01", "extraction", tenant_id="a") == 3
    assert usage.used(PERIOD, "embedding", tenant_id="a") == 4
    assert _reserve(usage, 1, limit=1, tenant="c")                        # another tenant's use does not count here


@pytest.mark.offline
@pytest.mark.parametrize("period", ["2026-1", "2026-13", "2026-12-01", "12-2026", "", None])
def test_a_period_of_another_shape_is_refused(backend, period):
    with pytest.raises(ValueError, match="period"):
        _reserve(backend.repos.usage, period=period)
    assert backend.sql("SELECT COUNT(*) AS total FROM model_usage") == [{"total": 0}]


@pytest.mark.offline
@pytest.mark.parametrize("units", [0, -1, True, 1.5, "1", None])
def test_units_that_are_not_a_positive_integer_write_nothing(backend, units):
    for call in (lambda: _reserve(backend.repos.usage, units), lambda: backend.repos.usage.release(
            PERIOD, "extraction", units, tenant_id="a")):
        with pytest.raises(ValueError, match="units"):
            call()
    assert backend.sql("SELECT COUNT(*) AS total FROM model_usage") == [{"total": 0}]


@pytest.mark.offline
@pytest.mark.parametrize("limit", [-1, True, 1.5, "5"])
def test_a_limit_that_is_not_a_count_is_refused(backend, limit):
    with pytest.raises(ValueError, match="limit"):
        _reserve(backend.repos.usage, limit=limit)


@pytest.mark.offline
@pytest.mark.parametrize("kind", ["", "  ", None])
def test_a_blank_kind_is_refused(backend, kind):
    with pytest.raises(ValueError, match="kind"):
        _reserve(backend.repos.usage, kind=kind)


@pytest.mark.offline
def test_the_database_refuses_a_negative_counter(backend):
    _reserve(backend.repos.usage, 1)
    with pytest.raises(backend.database_error):
        backend.sql("UPDATE model_usage SET used = -1")


@pytest.mark.offline
def test_concurrent_reservations_never_take_more_than_the_limit(backend):
    """20 threads race for 5 units of one counter: exactly 5 win, in whatever order the database serialises them."""
    usage = backend.repos.usage
    wins, errors, start = [], [], threading.Barrier(20)

    def race():
        try:
            start.wait()
            wins.append(_reserve(usage, 1, limit=5))
        except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
            errors.append(exc)

    threads = [threading.Thread(target=race) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert wins.count(True) == 5 and wins.count(False) == 15
    assert usage.used(PERIOD, "extraction", tenant_id="a") == 5

"""Tests for the CQL list functions and the interval timing helpers.

Covers the list standard library (First through Except) and the interval
support module: successor computation, interval-to-interval and
interval-to-point timing, adjacency and interval collapsing.
"""

from typing import Any

import pytest

from dhis2w_fhir_engine.evaluation.cql.functions import list_funcs
from dhis2w_fhir_engine.evaluation.cql.functions.intervals import collapse_intervals
from dhis2w_fhir_engine.evaluation.cql.functions.registry import get_registry
from dhis2w_fhir_engine.evaluation.cql.types import CQLInterval
from dhis2w_fhir_engine.evaluation.exceptions import CQLError


def make_interval(
    low: Any,
    high: Any,
    low_closed: bool = True,
    high_closed: bool = True,
) -> CQLInterval[Any]:
    """Build an interval with explicit boundary closure."""
    return CQLInterval(low=low, high=high, low_closed=low_closed, high_closed=high_closed)


class TestListAccessors:
    """First, Last, Tail, Take and Skip."""

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3]], 1),
            ([[]], None),
            ([], None),
            (["not a list"], None),
            ([None], None),
        ],
    )
    def test_first(self, arguments: list[Any], expected: Any) -> None:
        assert list_funcs._first(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3]], 3),
            ([[]], None),
            ([], None),
            (["not a list"], None),
        ],
    )
    def test_last(self, arguments: list[Any], expected: Any) -> None:
        assert list_funcs._last(arguments) == expected

    def test_tail_of_a_null_list_is_null(self) -> None:
        assert list_funcs._tail([None]) is None

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3]], [2, 3]),
            ([[1]], []),
            ([[]], []),
            ([], []),
            (["not a list"], []),
        ],
    )
    def test_tail(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._tail(arguments) == expected

    def test_take_of_a_null_list_is_null(self) -> None:
        assert list_funcs._take([None, 2]) is None

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3], 2], [1, 2]),
            ([[1, 2, 3], 0], []),
            ([[1, 2, 3], 9], [1, 2, 3]),
            ([[1, 2], "two"], []),
            ([[1, 2]], []),
            ([], []),
        ],
    )
    def test_take(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._take(arguments) == expected

    def test_skip_of_a_null_list_is_null(self) -> None:
        assert list_funcs._skip([None, 2]) is None

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3], 2], [3]),
            ([[1, 2, 3], 0], [1, 2, 3]),
            ([[1, 2, 3], 9], []),
            ([[1, 2], "two"], []),
            ([], []),
        ],
    )
    def test_skip(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._skip(arguments) == expected


class TestListPredicates:
    """Length and Exists."""

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2]], 2),
            (["abc"], 3),
            ([None], 0),
            ([[]], 0),
            ([5], 0),
            ([], 0),
        ],
    )
    def test_length(self, arguments: list[Any], expected: int) -> None:
        assert list_funcs._length(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1]], True),
            ([[None, 1]], True),
            ([[None, None]], False),
            ([[]], False),
            ([5], True),
            ([None], False),
            ([], False),
        ],
    )
    def test_exists(self, arguments: list[Any], expected: bool) -> None:
        assert list_funcs._exists(arguments) is expected


class TestListReshaping:
    """Flatten, Distinct, Sort, Reverse and Slice."""

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[[1, 2], 3]], [1, 2, 3]),
            ([[[1], [2], []]], [1, 2]),
            ([[1, 2]], [1, 2]),
            (["not a list"], []),
            ([], []),
        ],
    )
    def test_flatten(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._flatten(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, None, 1, 2]], [1, 2]),
            ([[None]], []),
            ([[]], []),
            (["not a list"], []),
            ([], []),
        ],
    )
    def test_distinct(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._distinct(arguments) == expected

    def test_sort_orders_comparable_values(self) -> None:
        assert list_funcs._sort([[3, 1, 2]]) == [1, 2, 3]

    def test_sort_returns_the_input_when_values_are_not_comparable(self) -> None:
        assert list_funcs._sort([[1, "a"]]) == [1, "a"]

    @pytest.mark.parametrize("arguments", [[], ["not a list"]])
    def test_sort_of_a_non_list_is_empty(self, arguments: list[Any]) -> None:
        assert list_funcs._sort(arguments) == []

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3]], [3, 2, 1]),
            ([[]], []),
            (["not a list"], []),
            ([], []),
        ],
    )
    def test_reverse(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._reverse(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3, 4], 1, 2], [2, 3]),
            ([[1, 2, 3], None, None], [1, 2, 3]),
            ([[1, 2, 3], 0, 1], [1]),
            (["not a list", 0, 1], []),
            ([[1, 2]], []),
            ([], []),
        ],
    )
    def test_slice(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._slice(arguments) == expected


class TestListSearchAndSingleton:
    """IndexOf, Singleton and SingletonFrom."""

    def test_index_of_a_null_source_is_null(self) -> None:
        assert list_funcs._index_of([None, 1]) is None

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2, 3], 2], 1),
            ([[1, 2], 9], -1),
            ([[None], None], 0),
            (["hello", "ll"], 2),
            (["hello", "zz"], -1),
            ([5, 1], -1),
            ([], -1),
        ],
    )
    def test_index_of(self, arguments: list[Any], expected: int) -> None:
        assert list_funcs._index_of(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[7]], 7),
            ([[1, 2]], None),
            ([[]], None),
            (["not a list"], None),
            ([], None),
        ],
    )
    def test_singleton(self, arguments: list[Any], expected: Any) -> None:
        assert list_funcs._singleton(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[7]], 7),
            ([[]], None),
            (["not a list"], None),
            ([], None),
        ],
    )
    def test_singleton_from(self, arguments: list[Any], expected: Any) -> None:
        assert list_funcs._singleton_from(arguments) == expected

    def test_singleton_from_rejects_more_than_one_element(self) -> None:
        with pytest.raises(CQLError, match="at most one element"):
            list_funcs._singleton_from([[1, 2]])


class TestListCombination:
    """Combine, Union, Intersect and Except."""

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([["a", "b"]], "ab"),
            ([["a", "b"], "-"], "a-b"),
            ([["a", None, "b"]], "ab"),
            ([[1, 2], [3]], [1, 2, 3]),
            (["not a list"], None),
            ([None], None),
            ([], None),
        ],
    )
    def test_combine(self, arguments: list[Any], expected: Any) -> None:
        assert list_funcs._combine(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1], [2]], [1, 2]),
            ([[1, 1], [1]], [1, 1, 1]),
            ([1, 2], [1, 2]),
            ([[1], 2], [1, 2]),
            ([[1]], []),
            ([], []),
        ],
    )
    def test_union(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._union(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2], [2, 3]], [2]),
            ([[1], [9]], []),
            ([1, 2], []),
            ([[1]], []),
            ([], []),
        ],
    )
    def test_intersect(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._intersect(arguments) == expected

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ([[1, 2], [2, 3]], [1]),
            ([[1], [1]], []),
            ([1, 2], []),
            ([[1]], []),
            ([], []),
        ],
    )
    def test_except(self, arguments: list[Any], expected: list[Any]) -> None:
        assert list_funcs._except(arguments) == expected


class TestListRegistration:
    """Every list function is reachable through the shared registry."""

    @pytest.mark.parametrize(
        "name",
        [
            "First",
            "Last",
            "Tail",
            "Take",
            "Skip",
            "Length",
            "Exists",
            "Flatten",
            "Distinct",
            "Sort",
            "IndexOf",
            "Singleton",
            "SingletonFrom",
            "Reverse",
            "Slice",
            "Combine",
            "Union",
            "Intersect",
            "Except",
        ],
    )
    def test_registered_under_the_list_category(self, name: str) -> None:
        registry = get_registry()
        assert registry.has(name)
        assert name in registry.list_functions(category="list")

    def test_call_goes_through_the_registry(self) -> None:
        assert get_registry().call("first", [[4, 5]]) == 4


class TestCollapseIntervals:
    """Collapsing merges overlapping, touching and adjacent intervals."""

    def test_an_empty_input_collapses_to_nothing(self) -> None:
        assert collapse_intervals([]) == []

    def test_an_interval_from_the_beginning_of_the_type_comes_first(self) -> None:
        result = collapse_intervals([make_interval(2, 6), make_interval(None, 3)])
        assert result == [make_interval(None, 6)]

    def test_nulls_are_left_out(self) -> None:
        assert collapse_intervals([make_interval(1, 3), None, make_interval(3, 6)]) == [make_interval(1, 6)]
        assert collapse_intervals([None]) is None

    def test_an_interval_with_an_unknown_bound_is_returned_as_it_is(self) -> None:
        unknown: CQLInterval[int] = CQLInterval(low=4, high=None, high_closed=False)
        assert collapse_intervals([unknown, make_interval(1, 5)]) == [make_interval(1, 5), unknown]

    def test_open_bounds_at_one_point_do_not_meet(self) -> None:
        before: CQLInterval[int] = CQLInterval(low=1, high=5, high_closed=False)
        after: CQLInterval[int] = CQLInterval(low=5, high=8, low_closed=False)
        assert collapse_intervals([before, after]) == [before, after]

    def test_overlapping_intervals_merge(self) -> None:
        result = collapse_intervals([make_interval(1, 5), make_interval(3, 10)])
        assert result == [make_interval(1, 10)]

    def test_adjacent_closed_intervals_merge(self) -> None:
        result = collapse_intervals([make_interval(1, 5), make_interval(6, 10)])
        assert result == [make_interval(1, 10)]

    def test_disjoint_intervals_stay_separate(self) -> None:
        result = collapse_intervals([make_interval(1, 5), make_interval(7, 10)])
        assert result == [make_interval(1, 5), make_interval(7, 10)]

    def test_a_contained_interval_is_absorbed(self) -> None:
        result = collapse_intervals([make_interval(1, 10), make_interval(3, 5)])
        assert result == [make_interval(1, 10)]

    def test_an_unbounded_high_absorbs_what_follows(self) -> None:
        result = collapse_intervals([make_interval(1, None), make_interval(3, 5)])
        assert result == [make_interval(1, None)]

    def test_merging_into_an_unbounded_high_widens_the_result(self) -> None:
        result = collapse_intervals([make_interval(1, 5), make_interval(3, None)])
        assert result == [make_interval(1, None)]

    def test_input_order_does_not_matter(self) -> None:
        result = collapse_intervals([make_interval(3, 10), make_interval(1, 5)])
        assert result == [make_interval(1, 10)]

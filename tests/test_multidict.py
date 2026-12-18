from __future__ import annotations

import contextlib
import gc
import operator
import platform
import subprocess
import sys
import threading
import time
import weakref
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, KeysView, Mapping, Set
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Any, TypeVar, cast
from unittest.mock import ANY, Mock

import pytest

import multidict
from multidict import (
    CIMultiDict,
    MultiDict,
    MultiDictProxy,
    MultiMapping,
    MutableMultiMapping,
    istr,
)

_T = TypeVar("_T")
IS_PYPY = platform.python_implementation() == "PyPy"
_C_MODULE = "multidict._multidict"


def chained_callable(
    module: ModuleType,
    callables: Iterable[str],
) -> Callable[..., MultiMapping[int | str] | MutableMultiMapping[int | str]]:
    """
    Return callable that will get and call all given objects in module in
    exact order.
    """

    def chained_call(
        *args: object,
        **kwargs: object,
    ) -> MultiMapping[int | str] | MutableMultiMapping[int | str]:
        callable_chain = (getattr(module, name) for name in callables)
        first_callable = next(callable_chain)

        value = first_callable(*args, **kwargs)
        for element in callable_chain:
            value = element(value)

        return cast(
            MultiMapping[int | str] | MutableMultiMapping[int | str],
            value,
        )

    return chained_call


@pytest.fixture
def cls(
    request: pytest.FixtureRequest,
    multidict_module: ModuleType,
) -> Callable[..., MultiMapping[int | str] | MutableMultiMapping[int | str]]:
    """Make a callable from multidict module, requested by name."""
    return chained_callable(multidict_module, request.param)


def test_exposed_names(any_multidict_class_name: str) -> None:
    assert any_multidict_class_name in multidict.__all__


@pytest.mark.parametrize(
    ("cls", "key_cls"),
    (
        (("MultiDict",), str),
        (
            ("MultiDict", "MultiDictProxy"),
            str,
        ),
    ),
    indirect=["cls"],
)
def test__iter__types(
    cls: type[MultiDict[str | int]],
    key_cls: type[str],
) -> None:
    d = cls([("key", "one"), ("key2", "two"), ("key", 3)])
    for i in d:
        assert type(i) is key_cls, (type(i), key_cls)


def test_proxy_copy(
    any_multidict_class: type[MultiDict[str]],
    any_multidict_proxy_class: type[MultiDictProxy[str]],
) -> None:
    d1 = any_multidict_class(key="value", a="b")
    p1 = any_multidict_proxy_class(d1)

    d2 = p1.copy()
    assert d1 == d2
    assert d1 is not d2


def test_multidict_subclassing(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    class DummyMultidict(any_multidict_class):  # type: ignore[valid-type,misc]
        pass


def test_multidict_proxy_subclassing(
    any_multidict_proxy_class: type[MultiDictProxy[str]],
) -> None:
    class DummyMultidictProxy(
        any_multidict_proxy_class,  # type: ignore[valid-type,misc]
    ):
        pass


def test_multidict_subclass_new_and_init_are_called(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    calls = []

    class DummyMultidict(any_multidict_class):  # type: ignore[valid-type,misc]
        def __new__(cls, *args: object, **kwargs: object) -> DummyMultidict:
            calls.append("new")
            return cast(DummyMultidict, super().__new__(cls))

        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append("init")
            super().__init__(*args, **kwargs)

    d = DummyMultidict([("key", "value")], extra="1")

    assert calls == ["new", "init"]
    assert d == {"key": "value", "extra": "1"}


def test_multidict_proxy_subclass_init_is_called(
    any_multidict_class: type[MultiDict[str]],
    any_multidict_proxy_class: type[MultiDictProxy[str]],
) -> None:
    calls = []

    class DummyMultidictProxy(
        any_multidict_proxy_class,  # type: ignore[valid-type,misc]
    ):
        def __init__(self, arg: object) -> None:
            calls.append("init")
            super().__init__(arg)

    md = any_multidict_class(key="value")
    p = DummyMultidictProxy(md)

    assert calls == ["init"]
    assert p == md


class KeysOnlyMapping:
    """The mapping protocol as dict() reads it: keys() and __getitem__()."""

    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def keys(self) -> list[str]:
        return list(self._data)

    def __getitem__(self, key: str) -> str:
        return self._data[key]


class IterableKeysOnlyMapping(KeysOnlyMapping):
    def __iter__(self) -> Iterator[str]:
        return iter(self._data)


class BaseMultiDictTest:
    def test_instantiate__empty(self, cls: type[MutableMultiMapping[str]]) -> None:
        d = cls()
        empty: Mapping[str, str] = {}
        assert d == empty
        assert len(d) == 0
        assert list(d.keys()) == []
        assert list(d.values()) == []
        assert list(d.items()) == []

        assert cls() != list()  # type: ignore[comparison-overlap]
        with pytest.raises(TypeError, match=r"3 were given"):
            cls(("key1", "value1"), ("key2", "value2"))  # type: ignore[call-arg]  # noqa: E501

    @pytest.mark.parametrize("arg0", ([("key", "value1")], {"key": "value1"}))
    def test_instantiate__from_arg0(
        self,
        cls: type[MultiDict[str]],
        arg0: list[tuple[str, str]] | dict[str, str],
    ) -> None:
        d = cls(arg0)

        assert d == {"key": "value1"}
        assert len(d) == 1
        assert list(d.keys()) == ["key"]
        assert list(d.values()) == ["value1"]
        assert list(d.items()) == [("key", "value1")]

    @pytest.mark.parametrize("mapping_cls", (KeysOnlyMapping, IterableKeysOnlyMapping))
    def test_instantiate__from_mapping_without_items(
        self,
        cls: type[MultiDict[str]],
        mapping_cls: type[KeysOnlyMapping],
    ) -> None:
        d = cls(mapping_cls({"ab": "AB", "cd": "CD"}))

        assert list(d.items()) == [("ab", "AB"), ("cd", "CD")]

    def test_instantiate__from_mapping_keys_tuple(
        self,
        cls: type[MultiDict[str]],
    ) -> None:
        class KeysTupleMapping(KeysOnlyMapping):
            def keys(self) -> tuple[str, ...]:  # type: ignore[override]
                return tuple(self._data)

        d = cls(KeysTupleMapping({"a": "A", "b": "B"}))

        assert list(d.items()) == [("a", "A"), ("b", "B")]

    def test_instantiate__from_mapping_items_tuple(
        self,
        cls: type[MultiDict[str]],
    ) -> None:
        class ItemsTupleMapping(KeysOnlyMapping):
            def items(self) -> tuple[tuple[str, str], ...]:
                return tuple(self._data.items())

        d = cls(ItemsTupleMapping({"a": "A", "b": "B"}))

        assert list(d.items()) == [("a", "A"), ("b", "B")]

    @pytest.mark.parametrize("exc", (KeyError, TypeError, AttributeError))
    def test_instantiate__from_mapping_getitem_raises(
        self,
        cls: type[MultiDict[str]],
        exc: type[Exception],
    ) -> None:
        class RaisingMapping(IterableKeysOnlyMapping):
            def __getitem__(self, key: str) -> str:
                raise exc(key)

        arg = RaisingMapping({"ab": "AB", "cd": "CD"})
        assert list(arg) == ["ab", "cd"]

        with pytest.raises(exc, match="ab"):
            cls(arg)

    def test_instantiate__with_kwargs(
        self,
        cls: type[MultiDict[str]],
    ) -> None:
        d = cls([("key", "value1")], key2="value2")

        assert d == {"key": "value1", "key2": "value2"}
        assert len(d) == 2
        assert sorted(d.keys()) == ["key", "key2"]
        assert sorted(d.values()) == ["value1", "value2"]
        assert sorted(d.items()) == [("key", "value1"), ("key2", "value2")]

    def test_instantiate__from_generator(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]]
    ) -> None:
        d = cls((str(i), i) for i in range(2))

        assert d == {"0": 0, "1": 1}
        assert len(d) == 2
        assert sorted(d.keys()) == ["0", "1"]
        assert sorted(d.values()) == [0, 1]
        assert sorted(d.items()) == [("0", 0), ("1", 1)]

    def test_instantiate__from_list_of_lists(
        self,
        cls: type[MutableMultiMapping[str]],
    ) -> None:
        # Should work at runtime, but won't type check.
        d = cls([["key", "value1"]])  # type: ignore[call-arg]
        assert d == {"key": "value1"}

    def test_instantiate__from_list_of_custom_pairs(
        self,
        cls: type[MultiDict[str]],
    ) -> None:
        class Pair:
            def __len__(self) -> int:
                return 2

            def __getitem__(self, pos: int) -> str:
                return ("key", "value1")[pos]

        # Works at runtime, but won't type check.
        d = cls([Pair()])  # type: ignore[list-item]
        assert d == {"key": "value1"}

    def test_getone(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")], key="value2")

        assert d.getone("key") == "value1"
        assert d.get("key") == "value1"
        assert d["key"] == "value1"

        with pytest.raises(KeyError, match="key2"):
            d["key2"]
        with pytest.raises(KeyError, match="key2"):
            d.getone("key2")

        assert d.getone("key2", "default") == "default"

    def test_call_with_kwargs(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("present", "value")])
        assert d.getall(default="missing", key="notfound") == "missing"

    def test__iter__(
        self,
        cls: type[MultiDict[str | int]] | type[CIMultiDict[str | int]],
    ) -> None:
        d = cls([("key", "one"), ("key2", "two"), ("key", 3)])
        assert list(d) == ["key", "key2"]

    def test__contains(
        self,
        cls: type[MultiDict[str | int]] | type[CIMultiDict[str | int]],
    ) -> None:
        d = cls([("key", "one"), ("key2", "two"), ("key", 3)])

        assert list(d) == ["key", "key2"]

        assert "key" in d
        assert "key2" in d

        assert "foo" not in d
        assert 42 not in d  # type: ignore[comparison-overlap]

    def test_keys__contains(
        self,
        cls: type[MultiDict[str | int]] | type[CIMultiDict[str | int]],
    ) -> None:
        d = cls([("key", "one"), ("key2", "two"), ("key", 3)])

        assert list(d.keys()) == ["key", "key2"]

        assert "key" in d.keys()
        assert "key2" in d.keys()

        assert "foo" not in d.keys()
        assert 42 not in d.keys()  # type: ignore[comparison-overlap]

    def test_values__contains(
        self,
        cls: type[MultiDict[str | int]] | type[CIMultiDict[str | int]],
    ) -> None:
        d = cls([("key", "one"), ("key", "two"), ("key", 3)])

        assert list(d.values()) == ["one", "two", 3]

        assert "one" in d.values()
        assert "two" in d.values()
        assert 3 in d.values()

        assert "foo" not in d.values()

    def test_items__contains(
        self,
        cls: type[MultiDict[str | int]] | type[CIMultiDict[str | int]],
    ) -> None:
        d = cls([("key", "one"), ("key", "two"), ("key", 3)])

        assert list(d.items()) == [("key", "one"), ("key", "two"), ("key", 3)]

        assert ("key", "one") in d.items()
        assert ("key", "two") in d.items()
        assert ("key", 3) in d.items()

        assert ("foo", "bar") not in d.items()
        assert (42, 3) not in d.items()  # type: ignore[comparison-overlap]
        assert 42 not in d.items()  # type: ignore[operator]

    def test_cannot_create_from_unaccepted(
        self,
        cls: type[MutableMultiMapping[str]],
    ) -> None:
        with pytest.raises(
            ValueError,
            match=r"^multidict update sequence element #0 has length 3; 2 is required$",
        ):
            cls([(1, 2, 3)])  # type: ignore[call-arg]

    def test_cannot_create_from_item_with_failing_getitem(
        self,
        cls: type[MutableMultiMapping[str]],
    ) -> None:
        class BadItem:
            def __len__(self) -> int:
                return 2

            def __getitem__(self, i: int) -> object:
                raise RuntimeError("intentional getitem failure")

        with pytest.raises(
            ValueError,
            match=r"^multidict update sequence element #0's key could not be fetched$",
        ):
            cls([BadItem()])  # type: ignore[call-arg]

    def test_cannot_create_from_item_with_failing_getitem_value(
        self,
        cls: type[MutableMultiMapping[str]],
    ) -> None:
        class BadValueItem:
            def __len__(self) -> int:
                return 2

            def __getitem__(self, i: int) -> object:
                if i == 0:
                    return "key"
                raise RuntimeError("intentional getitem failure")

        with pytest.raises(
            ValueError,
            match=r"^multidict update sequence element #0's value could not be fetched$",
        ):
            cls([BadValueItem()])  # type: ignore[call-arg]

    def test_keys_is_set_less(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert d.keys() < {"key", "key2"}

    @pytest.mark.parametrize(
        ("contents", "expected"),
        (
            ([("key", "value1")], True),
            ([("key", "value1"), ("key2", "value2")], True),
            ([("key", "value1"), ("key2", "value2"), ("key3", "value3")], False),
            ([("key", "value1"), ("key3", "value3")], False),
        ),
    )
    def test_keys_is_set_less_equal(
        self,
        cls: type[MultiDict[str]],
        contents: list[tuple[str, str]],
        expected: bool,
    ) -> None:
        d = cls(contents)

        result = d.keys() <= {"key", "key2"}
        assert result is expected

    def test_keys_is_set_equal(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert d.keys() == {"key"}

    def test_items_is_set_equal(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert d.items() == {("key", "value1")}

    def test_keys_is_set_greater(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        assert d.keys() > {"key"}

    @pytest.mark.parametrize(
        ("set_", "expected"),
        (
            ({"key"}, True),
            ({"key", "key2"}, True),
            ({"key", "key2", "key3"}, False),
            ({"key3"}, False),
        ),
    )
    def test_keys_is_set_greater_equal(
        self, cls: type[MultiDict[str]], set_: set[str], expected: bool
    ) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        result = d.keys() >= set_
        assert result is expected

    def test_keys_less_than_not_implemented(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        sentinel_operation_result = object()

        class RightOperand:
            def __gt__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert (d.keys() < RightOperand()) is sentinel_operation_result

    def test_keys_less_than_or_equal_not_implemented(
        self, cls: type[MultiDict[str]]
    ) -> None:
        d = cls([("key", "value1")])

        sentinel_operation_result = object()

        class RightOperand:
            def __ge__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert (d.keys() <= RightOperand()) is sentinel_operation_result

    def test_keys_greater_than_not_implemented(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        sentinel_operation_result = object()

        class RightOperand:
            def __lt__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert (d.keys() > RightOperand()) is sentinel_operation_result

    def test_keys_greater_than_or_equal_not_implemented(
        self, cls: type[MultiDict[str]]
    ) -> None:
        d = cls([("key", "value1")])

        sentinel_operation_result = object()

        class RightOperand:
            def __le__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert (d.keys() >= RightOperand()) is sentinel_operation_result

    def test_keys_is_set_not_equal(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert d.keys() != {"key2"}

    def test_keys_not_equal_unrelated_type(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert d.keys() != "other"  # type: ignore[comparison-overlap]

    @pytest.mark.parametrize(
        "other",
        (["key"], ("key",), {"key": "value1"}),
        ids=("list", "tuple", "dict"),
    )
    def test_keys_not_equal_to_non_set(
        self, cls: type[MultiDict[str]], other: object
    ) -> None:
        d = cls([("key", "value1")])

        assert not d.keys() == other
        assert d.keys() != other

    @pytest.mark.parametrize(
        "other",
        ([("key", "value1")], (("key", "value1"),)),
        ids=("list", "tuple"),
    )
    def test_items_not_equal_to_non_set(
        self, cls: type[MultiDict[str]], other: object
    ) -> None:
        d = cls([("key", "value1")])

        assert not d.items() == other
        assert d.items() != other

    @pytest.mark.parametrize(
        "op",
        (operator.lt, operator.le, operator.gt, operator.ge),
        ids=("lt", "le", "gt", "ge"),
    )
    def test_view_order_with_non_set(
        self, cls: type[MultiDict[str]], op: Callable[[object, object], object]
    ) -> None:
        d = cls([("key", "value1")])

        with pytest.raises(TypeError):
            op(d.keys(), ["key"])
        with pytest.raises(TypeError):
            op(["key"], d.keys())
        with pytest.raises(TypeError):
            op(d.items(), [("key", "value1")])

    def test_eq(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert {"key": "value1"} == d

    def test_eq2(self, cls: type[MultiDict[str]]) -> None:
        d1 = cls([("key", "value1")])
        d2 = cls([("key2", "value1")])

        assert d1 != d2

    def test_eq3(self, cls: type[MultiDict[str]]) -> None:
        d1 = cls([("key", "value1")])
        d2 = cls()

        assert d1 != d2

    def test_eq_other_mapping_contains_more_keys(
        self,
        cls: type[MultiDict[str]],
    ) -> None:
        d1 = cls(foo="bar")
        d2 = dict(foo="bar", bar="baz")

        assert d1 != d2

    def test_eq_bad_mapping_len(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]]
    ) -> None:
        class BadMapping(Mapping[str, int]):
            def __getitem__(self, key: str) -> int:
                return 1  # pragma: no cover  # `len()` fails earlier

            def __iter__(self) -> Iterator[str]:
                yield "a"  # pragma: no cover  # `len()` fails earlier

            def __len__(self) -> int:
                return 1 // 0

        d1 = cls(a=1)
        d2 = BadMapping()
        with pytest.raises(ZeroDivisionError):
            d1 == d2

    def test_eq_bad_mapping_getitem(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        class BadMapping(Mapping[str, int]):
            def __getitem__(self, key: str) -> int:
                return 1 // 0

            def __iter__(self) -> Iterator[str]:
                yield "a"  # pragma: no cover  # foreign objects no iterated

            def __len__(self) -> int:
                return 1

        d1 = cls(a=1)
        d2 = BadMapping()
        with pytest.raises(ZeroDivisionError):
            d1 == d2

    @pytest.mark.parametrize(
        "other",
        [
            pytest.param(Mock(), id="mock"),
            pytest.param(SimpleNamespace(keys=[]), id="keys-attribute"),
            pytest.param(SimpleNamespace(keys=lambda: ["a"]), id="keys-method"),
            pytest.param([("a", 1)], id="list"),
        ],
    )
    def test_eq_not_a_mapping(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]], other: object
    ) -> None:
        d = cls(a=1)

        assert d != other
        assert other != d
        assert not d == other

    def test_eq_unregistered_duck_mapping(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]]
    ) -> None:
        class Duck:
            def keys(self) -> list[str]:
                return ["a"]

            def __getitem__(self, key: str) -> int:
                return 1

            def __len__(self) -> int:
                return 1

        duck = Duck()
        assert (duck.keys(), duck["a"], len(duck)) == (["a"], 1, 1)

        d = cls(a=1)
        assert d != duck
        assert not d == duck

    def test_eq_reflected(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]]
    ) -> None:
        d = cls(a=1)

        assert d == ANY
        assert ANY == d
        assert not d != ANY

    def test_eq_mapping_uses_get(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]]
    ) -> None:
        class GetMapping(Mapping[str, int]):
            def __getitem__(self, key: str) -> int:
                return 2

            def __iter__(self) -> Iterator[str]:
                yield "a"

            def __len__(self) -> int:
                return 1

            def get(  # type: ignore[override]
                self, key: str, default: object = None
            ) -> object:
                return {"a": 1}.get(key, default)

        other = GetMapping()
        assert (other["a"], list(other)) == (2, ["a"])

        assert cls(a=1) == other
        assert cls(b=1) != other

    def test_eq_defaultdict_not_mutated(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]]
    ) -> None:
        other = defaultdict(int, b=0)

        assert cls(a=0) != other
        assert other == {"b": 0}

    def test_eq_mapping_check_error(
        self, cls: type[MultiDict[int]] | type[CIMultiDict[int]]
    ) -> None:
        class BadClass:
            @property  # type: ignore[misc]
            def __class__(self) -> type:
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            cls(a=1) == BadClass()

    def test_ne(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert d != {"key": "another_value"}

    def test_and(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert {"key"} == d.keys() & {"key", "key2"}

    def test_and2(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert {"key"} == {"key", "key2"} & d.keys()

    def test_items_rand_answers_with_other_items(
        self, cls: type[MultiDict[int]]
    ) -> None:
        d = cls([("key", 1)])
        pair = ("key", True)

        (item,) = [pair] & d.items()
        assert item is pair

    def test_items_rand_stops_at_the_first_equal_value(
        self, cls: type[MultiDict[int]]
    ) -> None:
        calls = 0

        class CountingEq(int):
            __hash__ = int.__hash__

            def __eq__(self, other: object) -> bool:
                nonlocal calls
                calls += 1
                return int(self) == other

        d = cls([("key", 1), ("key", 1)])
        pair = ("key", CountingEq(1))

        assert [pair] & d.items() == {pair}
        assert calls == 1

    def test_bitwise_and_not_implemented(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        sentinel_operation_result = object()

        class RightOperand:
            def __rand__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert d.keys() & RightOperand() is sentinel_operation_result

    def test_bitwise_and_iterable_not_set(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert {"key"} == d.keys() & ["key", "key2"]

    def test_or(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert {"key", "key2"} == d.keys() | {"key2"}

    def test_or2(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert {"key", "key2"} == {"key2"} | d.keys()

    def test_bitwise_or_not_implemented(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        sentinel_operation_result = object()

        class RightOperand:
            def __ror__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert d.keys() | RightOperand() is sentinel_operation_result

    def test_bitwise_or_iterable_not_set(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")])

        assert {"key", "key2"} == d.keys() | ["key2"]

    def test_sub(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        assert {"key"} == d.keys() - {"key2"}

    def test_sub2(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        assert {"key3"} == {"key", "key2", "key3"} - d.keys()

    def test_sub_not_implemented(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        sentinel_operation_result = object()

        class RightOperand:
            def __rsub__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert d.keys() - RightOperand() is sentinel_operation_result

    def test_sub_iterable_not_set(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        assert {"key"} == d.keys() - ["key2"]

    def test_xor(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        assert {"key", "key3"} == d.keys() ^ {"key2", "key3"}

    def test_xor2(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        assert {"key", "key3"} == {"key2", "key3"} ^ d.keys()

    def test_xor_not_implemented(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        sentinel_operation_result = object()

        class RightOperand:
            def __rxor__(self, other: KeysView[str]) -> object:
                assert isinstance(other, KeysView)
                return sentinel_operation_result

        assert d.keys() ^ RightOperand() is sentinel_operation_result

    def test_xor_iterable_not_set(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1"), ("key2", "value2")])

        assert {"key", "key3"} == d.keys() ^ ["key2", "key3"]

    @pytest.mark.parametrize(
        ("key", "value", "expected"),
        (("key2", "v", True), ("key", "value1", False)),
    )
    def test_isdisjoint(
        self, cls: type[MultiDict[str]], key: str, value: str, expected: bool
    ) -> None:
        d = cls([("key", "value1")])
        assert d.items().isdisjoint({(key, value)}) is expected
        assert d.keys().isdisjoint({key}) is expected

    def test_repr_aiohttp_issue_410(self, cls: type[MutableMultiMapping[str]]) -> None:
        d = cls()

        try:
            raise Exception
            pytest.fail("Should never happen")  # pragma: no cover
        except Exception as e:
            repr(d)

            assert sys.exc_info()[1] == e  # noqa: PT017

    def test__repr__quotes_keys(self, cls: type[MultiDict[str]]) -> None:
        # Keys containing quotes must be repr'd as parseable Python literals,
        # not naively wrapped in single quotes.
        d = cls([("a'b", "v")])
        _cls = type(d)

        # repr("a'b") == '"a\'b"' (Python uses double quotes when the string
        # contains a single quote and no double quote).
        assert str(d) == f"<{_cls.__name__}(\"a'b\": 'v')>"

    def test_items__repr__quotes_keys(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("a'b", "v")])
        assert repr(d.items()) == "<_ItemsView(\"a'b\": 'v')>"

    def test_keys__repr__quotes_keys(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("a'b", "v")])
        assert repr(d.keys()) == '<_KeysView("a\'b")>'

    @pytest.mark.parametrize(
        "op",
        (operator.or_, operator.and_, operator.sub, operator.xor),
    )
    @pytest.mark.parametrize("other", ({"other"},))
    def test_op_issue_aiohttp_issue_410(
        self,
        cls: type[MultiDict[str]],
        op: Callable[[object, object], object],
        other: set[str],
    ) -> None:
        d = cls([("key", "value")])

        try:
            raise Exception
            pytest.fail("Should never happen")  # pragma: no cover
        except Exception as e:
            op(d.keys(), other)

            assert sys.exc_info()[1] == e  # noqa: PT017

    def test_weakref(self, cls: type[MutableMultiMapping[str]]) -> None:
        called = False

        def cb(wr: object) -> None:
            nonlocal called
            called = True

        d = cls()
        wr = weakref.ref(d, cb)
        del d
        gc.collect()
        assert called
        del wr

    def test_iter_length_hint_keys(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        md = cls(a=1, b=2)
        it = iter(md.keys())
        assert it.__length_hint__() == 2  # type: ignore[attr-defined]

    def test_iter_length_hint_items(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        md = cls(a=1, b=2)
        it = iter(md.items())
        assert it.__length_hint__() == 2  # type: ignore[attr-defined]

    def test_iter_length_hint_values(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        md = cls(a=1, b=2)
        it = iter(md.values())
        assert it.__length_hint__() == 2

    def test_reversed_keys(
        self,
        cls: type[MultiDict[int | str]] | type[CIMultiDict[int | str]],
    ) -> None:
        d = cls([("key", "one"), ("key2", "two"), ("key", 3)])
        assert list(reversed(d.keys())) == ["key2", "key"]  # type: ignore[call-overload]

    def test_reversed_values(
        self,
        cls: type[MultiDict[int | str]] | type[CIMultiDict[int | str]],
    ) -> None:
        d = cls([("key", "one"), ("key2", "two"), ("key", 3)])
        assert list(reversed(d.values())) == [3, "two", "one"]

    def test_reversed_items(
        self,
        cls: type[MultiDict[int | str]] | type[CIMultiDict[int | str]],
    ) -> None:
        d = cls([("key", "one"), ("key2", "two"), ("key", 3)])
        assert list(reversed(d.items())) == [  # type: ignore[call-overload]
            ("key", 3),
            ("key2", "two"),
            ("key", "one"),
        ]

    def test_reversed_empty(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        d = cls()
        assert list(reversed(d.keys())) == []  # type: ignore[call-overload]
        assert list(reversed(d.values())) == []
        assert list(reversed(d.items())) == []  # type: ignore[call-overload]

    def test_reversed_length_hint(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        md = cls(a=1, b=2)
        keys_it = reversed(md.keys())  # type: ignore[call-overload]
        items_it = reversed(md.items())  # type: ignore[call-overload]
        values_it = reversed(md.values())
        assert keys_it.__length_hint__() == 2
        assert items_it.__length_hint__() == 2
        assert values_it.__length_hint__() == 2

    def test_ctor_list_arg_and_kwds(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        arg = [("a", 1)]
        obj = cls(arg, b=2)
        assert list(obj.items()) == [("a", 1), ("b", 2)]
        assert arg == [("a", 1)]

    def test_ctor_tuple_arg_and_kwds(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        arg = (("a", 1),)
        obj = cls(arg, b=2)
        assert list(obj.items()) == [("a", 1), ("b", 2)]
        assert arg == (("a", 1),)

    def test_ctor_deque_arg_and_kwds(
        self,
        cls: type[MultiDict[int]] | type[CIMultiDict[int]],
    ) -> None:
        arg = deque([("a", 1)])
        obj = cls(arg, b=2)
        assert list(obj.items()) == [("a", 1), ("b", 2)]
        assert arg == deque([("a", 1)])

    def test_ucs2_ucs4_comparison(self, cls: type[MultiDict[str]]) -> None:
        expected = [
            ("k\u00e9y", "1"),  # UCS-1
            ("k\u4f60y", "2"),  # UCS-2
            ("k\U0001f600y", "3"),  # UCS-4
            ("k\U0001f600y1", "4"),  # UCS-4
            ("k\U0001f600y2", "5"),  # UCS-4
        ]
        obj = cls(expected)
        for k, v in expected:
            assert obj[k] == v


class TestMultiDict(BaseMultiDictTest):
    @pytest.fixture(
        params=[
            ("MultiDict",),
            ("MultiDict", "MultiDictProxy"),
        ],
    )
    def cls(
        self,
        request: pytest.FixtureRequest,
        multidict_module: ModuleType,
    ) -> Callable[..., MultiMapping[int | str] | MutableMultiMapping[int | str]]:
        """Make a case-sensitive multidict class/proxy constructor."""
        return chained_callable(multidict_module, request.param)

    def test__repr__(self, cls: type[MultiDict[str]]) -> None:
        d = cls()
        _cls = type(d)

        assert str(d) == f"<{_cls.__name__}()>"

        d = cls([("key", "one"), ("key", "two")])

        assert str(d) == f"<{_cls.__name__}('key': 'one', 'key': 'two')>"

    def test__repr___recursive(
        self, any_multidict_class: type[MultiDict[object]]
    ) -> None:
        d = any_multidict_class()
        _cls = type(d)

        d = any_multidict_class()
        d["key"] = d

        assert str(d) == f"<{_cls.__name__}('key': ...)>"

    def test_proxy__repr___recursive(
        self,
        any_multidict_class: type[MultiDict[object]],
        any_multidict_proxy_class: type[MultiDictProxy[object]],
    ) -> None:
        d = any_multidict_class()
        d["key"] = any_multidict_proxy_class(d)
        proxy = any_multidict_proxy_class(d)
        _cls = type(proxy)

        expected = f"<{_cls.__name__}('key': <{_cls.__name__}('key': ...)>)>"
        assert str(proxy) == expected

    def test_getall(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")], key="value2")

        assert d != {"key": "value1"}
        assert len(d) == 2

        assert d.getall("key") == ["value1", "value2"]

        with pytest.raises(KeyError, match="some_key"):
            d.getall("some_key")

        default = object()
        assert d.getall("some_key", default) is default

    def test_preserve_stable_ordering(
        self,
        cls: type[MultiDict[str | int]],
    ) -> None:
        d = cls([("a", 1), ("b", "2"), ("a", 3)])
        s = "&".join(f"{k}={v}" for k, v in d.items())

        assert s == "a=1&b=2&a=3"

    def test_get(self, cls: type[MultiDict[int]]) -> None:
        d = cls([("a", 1), ("a", 2)])
        assert d["a"] == 1

    def test_items__repr__(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")], key="value2")
        expected = "<_ItemsView('key': 'value1', 'key': 'value2')>"
        assert repr(d.items()) == expected

    def test_items__repr__recursive(
        self, any_multidict_class: type[MultiDict[object]]
    ) -> None:
        d = any_multidict_class()
        d["key"] = d.items()
        expected = "<_ItemsView('key': <_ItemsView('key': ...)>)>"
        assert repr(d.items()) == expected

    def test_keys__repr__(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")], key="value2")
        assert repr(d.keys()) == "<_KeysView('key')>"

    def test_keys__repr__recursive(
        self, case_sensitive_multidict_class: type[MultiDict[object]]
    ) -> None:
        d = case_sensitive_multidict_class()
        kv = d.keys()

        class Key(str):
            def __repr__(self) -> str:
                return repr(kv)

        # a quote forces md_repr() to call repr() on the key instead of
        # writing its characters directly, so the custom __repr__() above
        # is exercised and can recurse back into the keys view.
        d[Key("a'b")] = "value"

        assert repr(kv) == "<_KeysView(...)>"

    def test_values__repr__(self, cls: type[MultiDict[str]]) -> None:
        d = cls([("key", "value1")], key="value2")
        assert repr(d.values()) == "<_ValuesView('value1', 'value2')>"

    def test_values__repr__recursive(
        self, any_multidict_class: type[MultiDict[object]]
    ) -> None:
        d = any_multidict_class()
        d["key"] = d.values()
        assert repr(d.values()) == "<_ValuesView(<_ValuesView(...)>)>"

    def test_istr_key_is_not_case_folded(
        self,
        case_sensitive_multidict_class: type[MultiDict[str]],
        case_insensitive_str_class: type[istr],
    ) -> None:
        key = case_insensitive_str_class("Key")
        d = case_sensitive_multidict_class([(key, "value")])

        assert "Key" in d
        assert d["Key"] == "value"
        assert "key" not in d
        assert d.getall("key", None) is None

    def test_istr_lookup_is_not_case_folded(
        self,
        case_sensitive_multidict_class: type[MultiDict[str]],
        case_insensitive_str_class: type[istr],
    ) -> None:
        d = case_sensitive_multidict_class([("key", "value")])

        assert case_insensitive_str_class("Key") not in d
        assert d.get(case_insensitive_str_class("Key")) is None
        assert case_insensitive_str_class("key") in d


class TestCIMultiDict(BaseMultiDictTest):
    @pytest.fixture(
        params=[
            ("CIMultiDict",),
            ("CIMultiDict", "CIMultiDictProxy"),
        ],
    )
    def cls(
        self,
        request: pytest.FixtureRequest,
        multidict_module: ModuleType,
    ) -> Callable[..., MultiMapping[int | str] | MutableMultiMapping[int | str]]:
        """Make a case-insensitive multidict class/proxy constructor."""
        return chained_callable(multidict_module, request.param)

    def test_basics(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], KEY="value2")

        assert d.getone("key") == "value1"
        assert d.get("key") == "value1"
        assert d.get("key2", "val") == "val"
        assert d["key"] == "value1"
        assert "key" in d

        with pytest.raises(KeyError, match="key2"):
            d["key2"]
        with pytest.raises(KeyError, match="key2"):
            d.getone("key2")

    def test_from_md_and_kwds(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")])
        d2 = cls(d, KEY="value2")

        assert list(d2.items()) == [("KEY", "value1"), ("KEY", "value2")]

    def test_getall(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], KEY="value2")

        assert not d == {"KEY": "value1"}
        assert len(d) == 2

        assert d.getall("key") == ["value1", "value2"]

        with pytest.raises(KeyError, match="some_key"):
            d.getall("some_key")

    def test_get(self, cls: type[CIMultiDict[int]]) -> None:
        d = cls([("A", 1), ("a", 2)])
        assert 1 == d["a"]

    def test__repr__(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], key="value2")
        _cls = type(d)

        expected = f"<{_cls.__name__}('KEY': 'value1', 'key': 'value2')>"
        assert str(d) == expected

    def test_items__repr__(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], key="value2")
        expected = "<_ItemsView('KEY': 'value1', 'key': 'value2')>"
        assert repr(d.items()) == expected

    def test_keys__repr__(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], key="value2")
        assert repr(d.keys()) == "<_KeysView('KEY')>"

    def test_values__repr__(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], key="value2")
        assert repr(d.values()) == "<_ValuesView('value1', 'value2')>"

    def test_items_iter_of_iter(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], key="value2")
        it = iter(d.items())
        assert iter(it) is it

    def test_keys_iter_of_iter(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], key="value2")
        it = iter(d.keys())
        assert iter(it) is it

    def test_values_iter_of_iter(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "value1")], key="value2")
        it = iter(d.values())
        assert iter(it) is it

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param({"key"}, {"KEY"}, id="ok"),
            pytest.param({"key", 123}, {"KEY"}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_and(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one")])
        assert d.keys() & arg == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(["key"], {"key"}, id="ok"),
            pytest.param(["key", 123], {"key"}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_rand(
        self, cls: type[CIMultiDict[str]], arg: list[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one")])
        assert type(arg) is list
        assert arg & d.keys() == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param({"key", "other"}, {"KEY", "other"}, id="ok"),
            pytest.param({"key", "other", 123}, {"KEY", "other", 123}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_or(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one")])

        assert d.keys() | arg == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(["key", "other"], {"key", "other"}, id="ok"),
            pytest.param(["key", "other", 123], {"key", "other", 123}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_ror(
        self, cls: type[CIMultiDict[str]], arg: list[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one")])
        assert type(arg) is list

        assert arg | d.keys() == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param({"key", "other"}, {"KEY2"}, id="ok"),
            pytest.param({"key", "other", 123}, {"KEY2"}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_sub(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        assert d.keys() - arg == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(["key", "other"], {"other"}, id="ok"),
            pytest.param(["key", "other", 123], {"other", 123}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_rsub(
        self, cls: type[CIMultiDict[str]], arg: list[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])
        assert type(arg) is list

        assert arg - d.keys() == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(["key", "other"], {"KEY2", "other"}, id="ok"),
            pytest.param(["key", "other", 123], {"KEY2", "other", 123}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_xor(
        self, cls: type[CIMultiDict[str]], arg: list[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        assert d.keys() ^ arg == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(["key", "other"], {"KEY2", "other"}, id="ok"),
            pytest.param(["key", "other", 123], {"KEY2", "other", 123}, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_rxor(
        self, cls: type[CIMultiDict[str]], arg: list[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        assert arg ^ d.keys() == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param({"key"}, False, id="ok"),
            pytest.param({123}, True, id="non-str"),
        ),
    )
    def test_keys_case_insensitive_isdisjoint(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: bool
    ) -> None:
        d = cls([("KEY", "one")])
        assert d.keys().isdisjoint(arg) == expected

    def test_keys_case_insensitive_not_iterable(
        self, cls: type[CIMultiDict[str]]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        with pytest.raises(TypeError):
            123 & d.keys()  # type: ignore[operator]

        with pytest.raises(TypeError):
            d.keys() & 123  # type: ignore[operator]

        with pytest.raises(TypeError):
            123 | d.keys()  # type: ignore[operator]

        with pytest.raises(TypeError):
            d.keys() | 123  # type: ignore[operator]

        with pytest.raises(TypeError):
            123 ^ d.keys()  # type: ignore[operator]

        with pytest.raises(TypeError):
            d.keys() ^ 123  # type: ignore[operator]

        with pytest.raises(TypeError):
            d.keys() - 123  # type: ignore[operator]

        with pytest.raises(TypeError):
            123 - d.keys()  # type: ignore[operator]

    @pytest.mark.parametrize(
        "param",
        (
            pytest.param("non-tuple", id="not-tuple"),
            pytest.param(("key2", "two", "three"), id="not-2-elems"),
            pytest.param((123, "two"), id="not-str"),
        ),
    )
    def test_items_case_insensitive_parse_item(
        self, cls: type[CIMultiDict[str]], param: _T
    ) -> None:
        d = cls([("KEY", "one")])
        assert d.items() | {param} == {("KEY", "one"), param}

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param({("key", "one")}, {("KEY", "one")}, id="ok"),
            pytest.param(
                {("key", "one"), (123, "two")},
                {("KEY", "one")},
                id="non-str",
            ),
            pytest.param(
                {("key", "one"), ("key", "two")},
                {("KEY", "one")},
                id="nonequal-value",
            ),
        ),
    )
    def test_items_case_insensitive_and(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one")])
        assert d.items() & arg == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param([("key", "one")], {("key", "one")}, id="ok"),
            pytest.param(
                [("key", "one"), (123, "two")],
                {("key", "one")},
                id="non-str",
            ),
            pytest.param(
                [("key", "one"), ("key", "two")],
                {("key", "one")},
                id="nonequal-value",
            ),
        ),
    )
    def test_items_case_insensitive_rand(
        self, cls: type[CIMultiDict[str]], arg: list[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one")])
        assert type(arg) is list
        assert arg & d.items() == expected

    def test_items_case_insensitive_or(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("K", "v"), ("KEY", "one")])

        assert d.items() | {("key", "one"), ("other", "two")} == {
            ("K", "v"),
            ("KEY", "one"),
            ("other", "two"),
        }

    def test_items_case_insensitive_ror(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("K", "v"), ("KEY", "one"), ("KEY2", "three")])

        assert [("key", "one"), ("other", "two")] | d.items() == {
            ("K", "v"),
            ("key", "one"),
            ("other", "two"),
            ("KEY2", "three"),
        }

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(
                {("key", "one"), ("other", "three")}, {("KEY2", "two")}, id="ok"
            ),
            pytest.param(
                {("key", "one"), (123, "three")}, {("KEY2", "two")}, id="non-str"
            ),
        ),
    )
    def test_items_case_insensitive_sub(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        assert d.items() - arg == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(
                [("key", "one"), ("other", "three")], {("other", "three")}, id="ok"
            ),
            pytest.param(
                [("key", "one"), (123, "three")], {(123, "three")}, id="non-str"
            ),
        ),
    )
    def test_items_case_insensitive_rsub(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        assert arg - d.items() == expected

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param(
                {("key", "one"), ("other", "three")},
                {("KEY2", "two"), ("other", "three")},
                id="ok",
            ),
            pytest.param(
                {("key", "one"), (123, "three")},
                {("KEY2", "two"), (123, "three")},
                id="non-str",
            ),
        ),
    )
    def test_items_case_insensitive_xor(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: set[_T]
    ) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        assert d.items() ^ arg == expected

    def test_items_case_insensitive_rxor(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("KEY", "one"), ("KEY2", "two")])

        assert [("key", "one"), ("other", "three")] ^ d.items() == {
            ("KEY2", "two"),
            ("other", "three"),
        }

    def test_items_case_insensitive_non_iterable(
        self, cls: type[CIMultiDict[str]]
    ) -> None:
        d = cls([("KEY", "one")])

        with pytest.raises(TypeError):
            d.items() & None  # type: ignore[operator]

        with pytest.raises(TypeError):
            None & d.items()  # type: ignore[operator]

        with pytest.raises(TypeError):
            d.items() | None  # type: ignore[operator]

        with pytest.raises(TypeError):
            None | d.items()  # type: ignore[operator]

        with pytest.raises(TypeError):
            d.items() ^ None  # type: ignore[operator]

        with pytest.raises(TypeError):
            None ^ d.items()  # type: ignore[operator]

        with pytest.raises(TypeError):
            d.items() - None  # type: ignore[operator]

        with pytest.raises(TypeError):
            None - d.items()  # type: ignore[operator]

    @pytest.mark.parametrize(
        ("arg", "expected"),
        (
            pytest.param({("key", "one")}, False, id="ok"),
            pytest.param({(123, "one")}, True, id="non-str"),
        ),
    )
    def test_items_case_insensitive_isdisjoint(
        self, cls: type[CIMultiDict[str]], arg: set[_T], expected: bool
    ) -> None:
        d = cls([("KEY", "one")])
        assert d.items().isdisjoint(arg) == expected

    def test_ascii_identity_matches_str_lower(
        self, cls: type[CIMultiDict[str]]
    ) -> None:
        """Every ASCII code point must fold exactly the way ``str.lower()``
        folds it, including the ones that are not letters.  The paddings
        span the shapes the C extension's scan distinguishes: shorter than
        one eight-byte step, exactly one step, and lengths that leave a
        remainder, with the code point before, on and after each boundary
        so that the overlapping final word is covered from both sides."""
        paddings = (
            (0, 0),  # 1, below one step
            (3, 3),  # 7, below one step
            (0, 7),  # 8, exactly one step
            (0, 11),  # 12, remainder, first byte
            (7, 4),  # 12, remainder, last byte of the first word
            (8, 3),  # 12, remainder, first byte only the last word covers
            (11, 0),  # 12, remainder, last byte
            (0, 18),  # 19, two steps plus a remainder
            (9, 9),  # 19, inside the second word
            (18, 0),  # 19, last byte
        )
        keys = [
            "x" * before + chr(code) + "y" * after
            for code in range(128)
            for before, after in paddings
        ]
        d = cls([(k, k) for k in keys])

        grouped: dict[str, list[str]] = {}
        for k in keys:
            grouped.setdefault(k.lower(), []).append(k)

        for identity, matches in grouped.items():
            assert d.getall(identity) == matches
            assert d.getall(identity.upper()) == matches

    def test_lower_case_ascii_key(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("content-type", "text/html")])

        assert d["content-type"] == "text/html"
        assert d["Content-Type"] == "text/html"
        assert d["CONTENT-TYPE"] == "text/html"

    def test_mixed_case_ascii_key_keeps_its_spelling(
        self,
        cls: type[CIMultiDict[str]],
        case_insensitive_str_class: type[istr],
    ) -> None:
        d = cls([("Content-Type", "text/html")])

        assert d["content-type"] == "text/html"
        (key,) = d.keys()
        assert str(key) == "Content-Type"
        assert type(key) is case_insensitive_str_class

    def test_empty_str_key(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("", "value")])

        assert d[""] == "value"
        assert list(d.keys()) == [""]

    def test_non_ascii_key(self, cls: type[CIMultiDict[str]]) -> None:
        d = cls([("Ä", "1"), ("X-Ärger", "2")])

        assert d["ä"] == "1"
        assert d["x-ärger"] == "2"

    def test_folding_that_does_not_preserve_length_or_plane(
        self, cls: type[CIMultiDict[str]]
    ) -> None:
        """``İ`` lowers to two code points and the Adlam capital is non-BMP,
        so neither key may be folded as if it were a byte string."""
        d = cls([("İ", "1"), ("\U0001e921", "2")])

        assert d["i\u0307"] == "1"
        assert d["\U0001e943"] == "2"

    def test_str_subclass_lower_override_is_ignored(
        self, cls: type[CIMultiDict[str]]
    ) -> None:
        class UpperLower(str):
            lower = str.upper

        d = cls([(UpperLower("A"), "1"), (UpperLower("b"), "2")])

        assert d["a"] == "1"
        assert d["B"] == "2"

    def test_key_outlives_the_multidict(self, cls: type[CIMultiDict[str]]) -> None:
        key = "content-type"
        d = cls([(key, "value")])

        keys = list(d.keys())
        del d
        gc.collect()

        assert keys == [key]


class _ReentrantEq:
    """A value whose __eq__() calls back into `md` mid-comparison.

    items() set algebra walks the hash chain for a key while comparing
    stored values against a caller-supplied one; if that comparison can
    run arbitrary code (a custom __eq__) before the walk finishes, the
    reentrant call must still see a fully consistent multidict, not
    entries the in-progress walk has temporarily hidden.
    """

    def __init__(self, md: MultiDict[str], key: str, matches: str) -> None:
        self.md = md
        self.key = key
        self.matches = matches
        self.observed: list[str] | None = None

    def __eq__(self, other: object) -> bool:
        self.observed = self.md.getall(self.key)
        return other == self.matches

    def __hash__(self) -> int:
        return hash(self.matches)


def test_items_and_reentrant_equality(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("key", "first"), ("key", "second")])
    needle = _ReentrantEq(md, "key", "second")

    assert md.items() & {("key", needle)} == {("key", "second")}
    assert needle.observed == ["first", "second"]


def test_items_rand_reentrant_equality(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("key", "first"), ("key", "second")])
    needle = _ReentrantEq(md, "key", "second")
    other: list[tuple[str, object]] = [("key", needle)]

    assert other & md.items() == {("key", "second")}
    assert needle.observed == ["first", "second"]


def test_keys_rsub_one_shot_iterator(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("key", "a"), ("c", "b")])

    assert iter(["key", "c", "z", 1]) - md.keys() == {"z", 1}


def test_items_ror_one_shot_iterator(
    case_insensitive_multidict_class: type[CIMultiDict[str]],
) -> None:
    md = case_insensitive_multidict_class([("b", "x")])

    assert iter([("B", "x")]) | md.items() == {("B", "x")}


def test_items_or_reentrant_equality(any_multidict_class: type[MultiDict[str]]) -> None:
    md = any_multidict_class([("key", "first"), ("key", "second")])
    needle = _ReentrantEq(md, "key", "second")

    assert md.items() | {("key", needle)} == {("key", "first"), ("key", "second")}
    assert needle.observed == ["first", "second"]


def test_items_rsub_reentrant_equality(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("key", "first"), ("key", "second")])
    needle = _ReentrantEq(md, "key", "second")

    assert [("key", needle)] - md.items() == set()
    assert needle.observed == ["first", "second"]


def test_items_contains_reentrant_equality(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("key", "first"), ("key", "second")])
    needle = _ReentrantEq(md, "key", "second")
    pair: tuple[str, object] = ("key", needle)

    assert pair in md.items()
    assert needle.observed == ["first", "second"]


def test_items_isdisjoint_reentrant_equality(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("key", "first"), ("key", "second")])
    needle = _ReentrantEq(md, "key", "second")

    assert md.items().isdisjoint([("key", needle)]) is False
    assert needle.observed == ["first", "second"]


def test_items_identical_value(any_multidict_class: type[MultiDict[float]]) -> None:
    nan = float("nan")
    md = any_multidict_class([("key", nan)])
    pair = ("key", nan)

    assert pair in md.items()
    assert not md.items().isdisjoint([pair])
    assert md.items() & [pair] == {pair}
    assert [pair] & md.items() == {pair}
    assert md.items() | [pair] == {pair}
    assert [pair] - md.items() == set()
    assert nan in md.values()
    assert md == any_multidict_class([("key", nan)])
    assert md == {"key": nan}


class _Recorded:
    """Equal to everything or to nothing; logs whose __eq__() ran."""

    def __init__(self, log: list[str], name: str, same_hash: bool) -> None:
        self.log = log
        self.name = name
        self.same_hash = same_hash

    def __eq__(self, other: object) -> bool:
        self.log.append(self.name)
        return self.name == "probe"

    def __hash__(self) -> int:
        return 1 if self.same_hash else id(self)


_ITEMS_OPS: dict[str, Callable[[Any, list[tuple[str, _Recorded]]], object]] = {
    "contains": lambda view, other: other[0] in view,
    "isdisjoint": lambda view, other: view.isdisjoint(other),
    "and": lambda view, other: view & other,
    "rand": lambda view, other: other & view,
    "or": lambda view, other: view | other,
    "ror": lambda view, other: other | view,
    "sub": lambda view, other: view - other,
    "rsub": lambda view, other: other - view,
    "xor": lambda view, other: view ^ other,
    "rxor": lambda view, other: other ^ view,
}


# CPython's dict.items() answers, with whose __eq__() ran first; PyPy's
# dict views answer some of these differently.
@pytest.mark.parametrize(
    ("op", "same_hash", "first", "expected"),
    (
        ("contains", True, "stored", False),
        ("isdisjoint", True, "stored", True),
        ("and", True, "stored", []),
        ("rand", True, "stored", []),
        ("or", True, "stored", ["probe", "stored"]),
        ("ror", True, "probe", ["probe"]),
        ("sub", True, "stored", ["stored"]),
        ("rsub", True, "probe", []),
        ("xor", True, "stored", ["probe", "stored"]),
        ("rxor", True, "probe", []),
        ("contains", False, "stored", False),
        ("isdisjoint", False, "stored", True),
        ("and", False, "stored", []),
        ("rand", False, "stored", []),
        ("or", False, None, ["probe", "stored"]),
        ("ror", False, None, ["probe", "stored"]),
        ("sub", False, None, ["stored"]),
        ("rsub", False, None, ["probe"]),
        ("xor", False, None, ["probe", "stored"]),
        ("rxor", False, None, ["probe", "stored"]),
    ),
)
def test_items_compare_like_dict(
    any_multidict_class: type[MultiDict[_Recorded]],
    op: str,
    same_hash: bool,
    first: str | None,
    expected: object,
) -> None:
    log: list[str] = []
    stored = _Recorded(log, "stored", same_hash)
    probe = _Recorded(log, "probe", same_hash)
    ret = _ITEMS_OPS[op](any_multidict_class(key=stored).items(), [("key", probe)])
    if isinstance(ret, set):
        ret = sorted(value.name for _, value in ret)

    assert ret == expected
    assert log[:1] == ([first] if first else [])


def test_items_set_ops_with_one_lookup_for_two_pairs(
    case_insensitive_multidict_class: type[CIMultiDict[int]],
) -> None:
    md = case_insensitive_multidict_class([("K", 1), ("k", 1)])
    both = {("K", 1), ("k", 1)}

    assert md.items() - [] == both
    assert md.items() - [("k", 1)] == set()
    assert md.items() ^ [("k", 1)] == set()
    assert [("K", 1), ("k", 1)] - md.items() == set()
    assert [("K", 1), ("k", 1)] | md.items() == both
    assert [("k", 1)] ^ md.items() == set()
    assert md.items() ^ md.items() == set()


class _UnequalToB:
    """Equal to anything but `b`'s comparisons, all with one hash."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __eq__(self, other: object) -> bool:
        return self.name != "b"

    def __hash__(self) -> int:
        return 1


def test_items_sub_drops_every_pair_under_a_matched_lookup(
    any_multidict_class: type[MultiDict[_UnequalToB]],
) -> None:
    a, b, p = _UnequalToB("a"), _UnequalToB("b"), _UnequalToB("p")
    md = any_multidict_class([("k", a), ("k", b)])

    assert md.items() - [("k", p)] == set()


class _KeyErrorEq:
    def __eq__(self, other: object) -> bool:
        raise KeyError("from __eq__")

    def __hash__(self) -> int:
        return 1


@pytest.mark.parametrize("reflected", (False, True), ids=("view", "other"))
@pytest.mark.parametrize(
    "op", (operator.or_, operator.sub, operator.xor), ids=("or", "sub", "xor")
)
def test_items_set_ops_raise_a_key_error_from_eq(
    any_multidict_class: type[MultiDict[_KeyErrorEq]],
    op: Callable[[object, object], object],
    reflected: bool,
) -> None:
    view = any_multidict_class([("k", _KeyErrorEq())]).items()
    other = [("k", _KeyErrorEq())]

    with pytest.raises(KeyError, match="from __eq__"):
        op(other, view) if reflected else op(view, other)


class _NoHashStr(str):
    __hash__ = None  # type: ignore[assignment]


def test_items_set_ops_with_an_unhashable_key(
    case_insensitive_multidict_class: type[CIMultiDict[int]],
) -> None:
    md = case_insensitive_multidict_class([(_NoHashStr("a"), 1)])

    assert md.items() | [] == {("a", 1)}
    assert md.items() - [] == {("a", 1)}
    assert [] | md.items() == {("a", 1)}


class _GrowingHash:
    """Adds a pair to the multidict the first time it is hashed."""

    def __init__(self, md: MultiDict[object]) -> None:
        self.md = md

    def __hash__(self) -> int:
        self.md.add("grown", "value")
        return 1


@pytest.mark.parametrize("reflected", (False, True), ids=("or", "ror"))
def test_items_set_ops_with_a_hash_that_mutates(
    any_multidict_class: type[MultiDict[object]], reflected: bool
) -> None:
    md = any_multidict_class()
    md.add("key", _GrowingHash(md))
    operands: list[object] = [md.items(), []]

    with pytest.raises(RuntimeError):
        operator.or_(*(operands[::-1] if reflected else operands))


class _NonTransitiveEq:
    """`a == b` and `c == b`, but no other pair is equal."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __eq__(self, other: object) -> bool:
        assert isinstance(other, _NonTransitiveEq)
        return (self.name, other.name) in {("a", "b"), ("c", "b")}

    def __hash__(self) -> int:
        return 1


def test_items_union_keeps_the_left_operand_order(
    case_insensitive_multidict_class: type[CIMultiDict[_NonTransitiveEq]],
) -> None:
    left = [(k, _NonTransitiveEq(v)) for k, v in (("K", "a"), ("k", "b"), ("k", "c"))]
    assert len(set(left)) == 3

    assert len(left | case_insensitive_multidict_class().items()) == 3
    assert len(case_insensitive_multidict_class(left).items() | []) == 3


class _MutatingEq:
    """Grows the multidict's table, then drops the key, on the first comparison.

    A chain walk still suspended at that point resumes on an index table
    whose entries were reindexed and removed.
    """

    def __init__(self, md: MultiDict[str], match: str | None) -> None:
        self.md = md
        self.match = match
        self.observed: list[object] = []

    def __eq__(self, other: object) -> bool:
        if not self.observed:
            for _ in range(64):
                self.md.add("key", "pad")
            del self.md["key"]
        self.observed.append(other)
        return other == self.match

    def __hash__(self) -> int:
        return 0


@pytest.mark.parametrize(
    ("op", "missed", "matched"),
    (
        (lambda md, n: ("key", n) in md.items(), False, True),
        (lambda md, n: md.items().isdisjoint([("key", n)]), True, False),
        (lambda md, n: md.items() & {("key", n)}, set(), {("key", "second")}),
        (lambda md, n: len([("key", n)] & md.items()), 0, 1),
    ),
    ids=("contains", "isdisjoint", "and", "rand"),
)
@pytest.mark.parametrize("match", (None, "second"))
def test_items_compare_with_a_mutating_equality(
    any_multidict_class: type[MultiDict[str]],
    op: Callable[[MultiDict[str], _MutatingEq], object],
    missed: object,
    matched: object,
    match: str | None,
) -> None:
    md = any_multidict_class([("key", "first"), ("key", "second")])
    needle = _MutatingEq(md, match)

    assert op(md, needle) == (missed if match is None else matched)
    assert needle.observed == ["first", "second"]
    assert "key" not in md


def test_create_multidict_from_existing_multidict_new_pairs() -> None:
    """Test creating a MultiDict from an existing one does not mutate the original."""
    original = MultiDict([("h1", "header1"), ("h2", "header2"), ("h3", "header3")])
    new = MultiDict(original, h4="header4")
    assert "h4" in new
    assert "h4" not in original


def test_convert_multidict_to_cimultidict_and_back(
    case_sensitive_multidict_class: type[MultiDict[str]],
    case_insensitive_multidict_class: type[CIMultiDict[str]],
    case_insensitive_str_class: type[istr],
) -> None:
    """Test conversion from MultiDict to CIMultiDict."""
    start_as_md = case_sensitive_multidict_class(
        [("KEY", "value1"), ("key2", "value2")]
    )
    assert start_as_md.get("KEY") == "value1"
    assert start_as_md["KEY"] == "value1"
    assert start_as_md.get("key2") == "value2"
    assert start_as_md["key2"] == "value2"
    start_as_cimd = case_insensitive_multidict_class(
        [("KEY", "value1"), ("key2", "value2")]
    )
    assert start_as_cimd.get("key") == "value1"
    assert start_as_cimd["key"] == "value1"
    assert start_as_cimd.get("key2") == "value2"
    assert start_as_cimd["key2"] == "value2"
    converted_to_ci = case_insensitive_multidict_class(start_as_md)
    assert converted_to_ci.get("key") == "value1"
    assert converted_to_ci["key"] == "value1"
    assert converted_to_ci.get("key2") == "value2"
    assert converted_to_ci["key2"] == "value2"
    converted_to_md = case_sensitive_multidict_class(converted_to_ci)
    assert all(type(k) is case_insensitive_str_class for k in converted_to_ci.keys())
    assert converted_to_md.get("KEY") == "value1"
    assert converted_to_md["KEY"] == "value1"
    assert converted_to_md.get("key2") == "value2"
    assert converted_to_md["key2"] == "value2"


def test_base_class_lookups_on_cimultidict(
    case_sensitive_multidict_class: type[MultiDict[str]],
    case_insensitive_multidict_class: type[CIMultiDict[str]],
    case_sensitive_multidict_proxy_class: type[MultiDictProxy[str]],
) -> None:
    """MultiDict's own lookups stay case-insensitive on a CIMultiDict."""
    cls = case_sensitive_multidict_class
    d = case_insensitive_multidict_class([("Key", "value")])
    proxy = case_sensitive_multidict_proxy_class(d)

    assert cls.__getitem__(d, "KEY") == "value"
    assert cls.__contains__(d, "KEY")
    assert cls.get(d, "KEY") == "value"
    assert cls.getone(d, "KEY") == "value"
    assert proxy["KEY"] == "value"
    assert "KEY" in proxy
    assert proxy.get("KEY") == "value"
    assert proxy.getone("KEY") == "value"


def test_convert_multidict_to_cimultidict_eq(
    case_sensitive_multidict_class: type[MultiDict[str]],
    case_insensitive_multidict_class: type[CIMultiDict[str]],
) -> None:
    """Test compare after conversion from MultiDict to CIMultiDict."""
    original = case_sensitive_multidict_class(
        [("h1", "header1"), ("h2", "header2"), ("h3", "header3")]
    )
    assert case_insensitive_multidict_class(
        original
    ) == case_insensitive_multidict_class(
        [("H1", "header1"), ("H2", "header2"), ("H3", "header3")]
    )


def test_reinitialize_releases_previous_values(
    any_multidict_class: type[MultiDict[object]],
) -> None:
    class Value:
        pass

    value = Value()
    value_ref = weakref.ref(value)
    d = any_multidict_class([("old", value)])
    del value

    d.__init__([("new", "value")])  # type: ignore[misc]

    gc.collect()
    assert value_ref() is None
    assert list(d.items()) == [("new", "value")]

    source = any_multidict_class([("source", "value")])
    d.__init__(source)  # type: ignore[misc]

    assert list(d.items()) == [("source", "value")]

    d.__init__(d)  # type: ignore[misc]

    assert list(d.items()) == [("source", "value")]


@pytest.mark.parametrize("use_proxy", (False, True), ids=("self", "proxy"))
def test_reinitialize_from_itself_with_kwargs(
    any_multidict_class: type[MultiDict[str]],
    any_multidict_proxy_class: type[MultiDictProxy[str]],
    use_proxy: bool,
) -> None:
    d = any_multidict_class([("a", "1"), ("b", "2"), ("a", "3")])
    del d["b"]
    source = any_multidict_proxy_class(d) if use_proxy else d

    d.__init__(source, extra="4")  # type: ignore[misc]

    assert list(d.items()) == [("a", "1"), ("a", "3"), ("extra", "4")]
    assert d.getall("a") == ["1", "3"]


@pytest.mark.skipif(IS_PYPY, reason="getrefcount is not supported on PyPy")
def test_extend_does_not_alter_refcount(
    case_sensitive_multidict_class: type[MultiDict[str]],
) -> None:
    """Test that extending a MultiDict with a MultiDict does not alter the refcount of the original."""
    original = case_sensitive_multidict_class([("h1", "header1")])
    new = case_sensitive_multidict_class([("h2", "header2")])
    original_refcount = sys.getrefcount(original)
    new.extend(original)
    assert sys.getrefcount(original) == original_refcount


@pytest.mark.parametrize("use_proxy", (False, True), ids=("self", "proxy"))
@pytest.mark.parametrize("deleted", (False, True), ids=("full", "deleted"))
def test_extend_with_itself(
    any_multidict_class: type[MultiDict[int]],
    any_multidict_proxy_class: type[MultiDictProxy[int]],
    use_proxy: bool,
    deleted: bool,
) -> None:
    md = any_multidict_class((str(index), index) for index in range(6))
    if deleted:
        del md["0"]
    source = any_multidict_proxy_class(md) if use_proxy else md

    md.extend(source)

    expected = [(str(index), index) for index in range(1 if deleted else 0, 6)]
    assert list(md.items()) == expected * 2


@pytest.mark.parametrize("use_proxy", (False, True), ids=("self", "proxy"))
@pytest.mark.parametrize("method", ("update", "merge"))
def test_update_and_merge_with_itself(
    any_multidict_class: type[MultiDict[int]],
    any_multidict_proxy_class: type[MultiDictProxy[int]],
    use_proxy: bool,
    method: str,
) -> None:
    expected = [("key", 1), ("key", 2)]
    md = any_multidict_class(expected)
    source = any_multidict_proxy_class(md) if use_proxy else md

    getattr(md, method)(source)

    assert list(md.items()) == expected


@pytest.mark.skipif(IS_PYPY, reason="getrefcount is not supported on PyPy")
def test_update_does_not_alter_refcount(
    case_sensitive_multidict_class: type[MultiDict[str]],
) -> None:
    """Test that updating a MultiDict with a MultiDict does not alter the refcount of the original."""
    original = case_sensitive_multidict_class([("h1", "header1")])
    new = case_sensitive_multidict_class([("h2", "header2")])
    original_refcount = sys.getrefcount(original)
    new.update(original)
    assert sys.getrefcount(original) == original_refcount


@pytest.mark.skipif(IS_PYPY, reason="getrefcount is not supported on PyPy")
def test_init_does_not_alter_refcount(
    case_sensitive_multidict_class: type[MultiDict[str]],
) -> None:
    """Test that initializing a MultiDict with a MultiDict does not alter the refcount of the original."""
    original = case_sensitive_multidict_class([("h1", "header1")])
    original_refcount = sys.getrefcount(original)
    case_sensitive_multidict_class(original)
    assert sys.getrefcount(original) == original_refcount


@pytest.mark.c_extension
@pytest.mark.skipif(
    IS_PYPY or "free-threading" in sys.version, reason="getrefcount is not supported"
)
def test_items_contains_does_not_leak_key_on_error() -> None:
    """`x in md.items()` must not leak the first element when reading the
    second one raises.  The C items-view `__contains__` fetched element 0,
    then returned on an element-1 failure without releasing element 0.  This
    is a C-extension-only concern (the pure-Python version relies on the GC)."""
    md = multidict.MultiDict([("a", "1")])

    key = object()

    class BadSeq:
        def __len__(self) -> int:
            return 2

        def __getitem__(self, index: int) -> object:
            if index == 0:
                return key
            raise ValueError("boom")

    baseline = sys.getrefcount(key)
    items = md.items()
    for _ in range(1000):
        with pytest.raises(ValueError):
            items.__contains__(BadSeq())  # type:ignore[operator]
    assert sys.getrefcount(key) == baseline


@pytest.mark.skipif(sys.maxsize < 2**32, reason="needs a 64-bit Py_ssize_t")
def test_items_contains_length_not_truncated(
    case_sensitive_multidict_class: type[MultiDict[str]],
) -> None:
    """The C items-view stored the length in an int, so 2**32 + 2 read as 2."""
    md = case_sensitive_multidict_class([("a", "1")])

    class HugeLen:
        def __len__(self) -> int:
            return 2**32 + 2

    assert HugeLen() not in md.items()  # type: ignore[operator]


def test_items_contains_any_two_item_sequence(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("a", "b")])

    assert "ab" in md.items()  # type: ignore[operator]
    assert "ba" not in md.items()  # type: ignore[operator]
    assert "abc" not in md.items()  # type: ignore[operator]


class _DictSubclass(dict[int, str]):
    pass


def test_items_contains_reads_other_objects_by_subscript(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    md = any_multidict_class([("a", "b")])
    pair = {0: "a", 1: "b"}

    assert pair not in md.items()  # type: ignore[operator]
    assert _DictSubclass(pair) not in md.items()  # type: ignore[operator]
    assert MappingProxyType(pair) in md.items()  # type: ignore[operator]
    with pytest.raises(TypeError, match="not subscriptable"):
        {"a", "b"} in md.items()  # type: ignore[operator]


def test_repr_raises_when_mutated_during_iteration() -> None:
    """`repr()` of a MultiDict whose value mutates it mid-iteration raises
    RuntimeError (and, in the C extension, must not leak the writer)."""
    md: MultiDict[object] = MultiDict()

    class Evil:
        def __repr__(self) -> str:
            md.add("x", 1)  # bump the version mid-repr
            return "e"

    md.add("k", Evil())
    md.add("k2", Evil())
    with pytest.raises(RuntimeError, match="changed during iteration"):
        repr(md)


@pytest.mark.parametrize("view", ("items", "values"))
def test_view_repr_raises_when_a_value_mutates(
    any_multidict_class: type[MultiDict[object]], view: str
) -> None:
    """A view's `repr()` reports a value's own `__repr__()` mutating the
    multidict, instead of listing pairs it no longer holds."""
    md: MultiDict[object] = any_multidict_class()

    class Evil:
        def __repr__(self) -> str:
            md.add("x", 1)
            return "e"

    md.add("k", Evil())
    md.add("k2", Evil())
    views: dict[str, Callable[[], object]] = {"items": md.items, "values": md.values}
    with pytest.raises(RuntimeError, match="changed during iteration"):
        repr(views[view]())


def test_keys_view_repr_raises_when_a_key_mutates(
    case_sensitive_multidict_class: type[MultiDict[int]],
) -> None:
    """The keys view's `repr()` reports a key's own `__repr__()` mutating
    the multidict. Case-sensitive only: a `CIMultiDict` reprs the `istr`
    it builds from the key, not the key."""
    md: MultiDict[int] = case_sensitive_multidict_class()

    class EvilKey(str):
        def __repr__(self) -> str:
            md.add("x", 1)
            return str.__repr__(self)

    # the quote keeps the C repr off the fast path that skips repr()
    md.add(EvilKey("k'"), 1)
    md.add(EvilKey("k2'"), 2)
    with pytest.raises(RuntimeError, match="changed during iteration"):
        repr(md.keys())


@pytest.mark.parametrize("matches", (False, True))
def test_values_view_contains_when_a_comparison_mutates(
    any_multidict_class: type[MultiDict[object]], matches: bool
) -> None:
    """`value in md.values()` reports the compared value's `__eq__()`
    mutating the multidict, instead of answering from the old table. A
    match is still answered, since the scan stops at it before it could
    notice, as the C fallback iteration does."""
    md: MultiDict[object] = any_multidict_class()

    class Evil:
        def __eq__(self, other: object) -> bool:
            md.add("x", 1)
            return matches

    md.add("k", Evil())
    md.add("k2", Evil())
    if matches:
        assert Evil() in md.values()
    else:
        with pytest.raises(RuntimeError, match="changed during iteration"):
            Evil() in md.values()


def test_keys_view_ror_raises_when_a_key_mutates(
    case_sensitive_multidict_class: type[MultiDict[int]],
) -> None:
    """`other | md.keys()` reports a key's own `__hash__()` mutating the
    multidict. Case-sensitive only, as the keys view's `repr()` is."""
    md: MultiDict[int] = case_sensitive_multidict_class()

    class EvilKey(str):
        def __hash__(self) -> int:
            md.add("x", 1)
            return str.__hash__(self)

    md.add(EvilKey("k"), 1)
    md.add(EvilKey("k2"), 2)
    with pytest.raises(RuntimeError, match="changed during iteration"):
        set() | md.keys()


@pytest.mark.c_extension
def test_repr_raises_when_resized_during_iteration() -> None:
    """A failed extend() grows the table but adds nothing; on GIL builds
    that resize kept the version, and repr() read the freed entries."""
    md: MultiDict[object] = MultiDict()

    class Failing:
        def __len__(self) -> int:
            return 100

        def __iter__(self) -> Iterator[tuple[str, int]]:
            raise ValueError

    class Evil:
        def __repr__(self) -> str:
            with pytest.raises(ValueError):
                md.extend(Failing())
            return "e"

    md.add("k", Evil())
    md.add("k2", Evil())
    with pytest.raises(RuntimeError, match="changed during iteration"):
        repr(md)


@pytest.mark.c_extension
@pytest.mark.parametrize("op", ("eq", "items_sub", "items_ror", "keys_ror"))
@pytest.mark.parametrize("position", (0, 1), ids=("first", "last"))
def test_scan_raises_when_resized_by_an_entry(op: str, position: int) -> None:
    """A resize made by any entry's own Python code, the last one included,
    must stop the scan before it reads the freed table again."""
    md: MultiDict[object] = MultiDict()
    armed: list[int] = []  # the entry whose next hash or compare resizes md

    class Failing:
        def __len__(self) -> int:
            return 100

        def __iter__(self) -> Iterator[tuple[str, int]]:
            raise ValueError

    def resize(entry: int) -> None:
        if armed == [entry]:
            armed.clear()
            with pytest.raises(ValueError):
                md.extend(Failing())

    # A MultiDict keeps a str subclass key as is, so the keys scan hashes it.
    class EvilKey(str):
        entry = 0

        def __hash__(self) -> int:
            resize(self.entry)
            return str.__hash__(self)

    class Evil:
        def __init__(self, entry: int) -> None:
            self.entry = entry

        def __eq__(self, other: object) -> bool:
            resize(self.entry)
            return True

        def __hash__(self) -> int:
            resize(self.entry)
            return 0

    for entry, name in enumerate(("k", "k2")):
        key = EvilKey(name)
        key.entry = entry
        md.add(key, Evil(entry))
    armed.append(position)
    ops: dict[str, Callable[[], object]] = {
        "eq": lambda: md == {"k": 1, "k2": 1},
        "items_sub": lambda: md.items() - set(),
        "items_ror": lambda: set() | md.items(),
        "keys_ror": lambda: set() | md.keys(),
    }
    with pytest.raises(RuntimeError, match="changed during iteration"):
        ops[op]()


def test_update_extend_merge_thread_safety() -> None:
    """Concurrent update()/extend()/merge() must not crash or corrupt state.

    Regression test for a segfault on the free-threaded build: the C
    extension used to release self's lock between processing the
    positional argument and running the soft-delete cleanup in
    update()/merge(), so a concurrent reader of the same multidict (used
    as the argument to another thread's extend()/update()/merge() call)
    could observe entries mid-cleanup (identity set, key/value NULL).

    The pure-Python implementation has its own, unrelated version of this
    race: plain Python bytecode is not atomic even under the GIL, so two
    threads calling update()/extend()/merge() on the same multidict (or
    reading one as the argument to another thread's call) can interleave
    mid hash-table insert and corrupt the shared index/entries arrays,
    hanging in an infinite probe loop or raising AttributeError. This is
    reproducible on a normal, GIL-enabled interpreter given enough
    contention (the coverage tracing this suite runs under is enough to
    widen the window reliably), no free-threaded build required. Both
    implementations now hold a lock for the duration of the read-and-write."""
    d1 = MultiDict((str(i), i) for i in range(100))
    d2 = MultiDict((str(i), i) for i in range(100, 200))

    def worker(n: int) -> None:
        for _ in range(200):
            if n % 3 == 0:
                d1.update(d2)
            elif n % 3 == 1:
                d2.merge(d1)
            else:
                tmp: MultiDict[int] = MultiDict()
                tmp.extend(d1)
                tmp.extend(d2)

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d1) == 200
    assert len(d2) == 200


@pytest.mark.threaded
def test_clear_thread_safety() -> None:
    """Concurrent clear() alongside extend() must not crash or corrupt state.

    Regression test for the same class of free-threaded-build segfault as
    test_update_extend_merge_thread_safety(): clear() used to walk and free
    self's entries without holding self's lock, so a concurrent extend() on
    the same multidict could run in the middle of the walk.

    The pure-Python implementation shares the same exposure for the same
    reason given there: its bytecode isn't atomic under the GIL either, so
    an unlocked clear() interleaved with an unlocked extend() could observe
    or leave a half-built hash table. Both implementations now hold a lock
    around clear() and extend().

    The exact final size isn't asserted: clear() and extend() from
    different threads interleave with no ordering guarantee between them,
    so how many (possibly duplicate) entries are left behind depends on
    scheduling, not just on correctness. What must hold regardless of
    scheduling is that the multidict stays internally consistent."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(200))

    def clearer(_n: int) -> None:
        for _ in range(200):
            d.clear()
            d.extend((str(i), i) for i in range(200))

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(clearer, range(8)))

    assert len(d) == len(list(d.items()))


def test_popitem_thread_safety() -> None:
    """Concurrent popitem() alongside update() must not crash or corrupt
    state.

    The pure-Python implementation used to pop an entry off the end of
    the entries list before clearing the matching indices slot, leaving a
    window where an unlocked reader could see an indices slot pointing
    past the end of the (now shorter) entries list. Combined with the
    same lack of locking as update()/extend()/merge()/clear(), running
    popitem() concurrently with update() on the same multidict (drained
    faster than it refills) could corrupt the hash table. Both
    implementations now hold a lock around popitem()."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(200))

    def worker(n: int) -> None:
        for i in range(200):
            if n % 2 == 0:
                with contextlib.suppress(KeyError):
                    d.popitem()
            else:
                d.update({f"u{n}-{i}": i})

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))


@pytest.mark.c_extension
@pytest.mark.threaded
def test_clear_finalizer_thread_safety() -> None:
    """Concurrent clear() alongside update() must not crash or corrupt state.

    Regression test for a free-threaded-build finding flagged in review:
    clear() used to release each entry's key/value/identity references
    while the old, partially-cleared hash table was still published.
    Releasing a value can run arbitrary Python code (a __del__), which
    can suspend the held critical section; a concurrent, properly-locked
    caller could then observe the multidict mid-clear (some entries
    already released, others not), a state nothing else in the codebase
    expects. clear() now swaps in the empty table before releasing any
    entry's references, so a suspended thread only ever exposes the
    fully populated table or the fully empty one. This is a
    C-extension-only concern: the pure-Python implementation has no
    locking of its own to regress."""

    class Evil:
        def __del__(self) -> None:
            time.sleep(0)

    def trial(_n: int) -> None:
        d: MultiDict[Evil] = MultiDict()
        for i in range(50):
            d.add(str(i), Evil())

        def clearer() -> None:
            d.clear()

        def updater() -> None:
            d.update({})

        with ThreadPoolExecutor(max_workers=2) as executor:
            f1 = executor.submit(clearer)
            f2 = executor.submit(updater)
            f1.result()
            f2.result()

        assert len(d) == 0

    with ThreadPoolExecutor(max_workers=16) as executor:
        list(executor.map(trial, range(500)))


@pytest.mark.c_extension
def test_reinit_thread_safety() -> None:
    """Concurrent __init__() alongside other methods must not crash.

    Regression test for a free-threaded-build crash flagged in review:
    __init__() used to reset self's storage (md_init(), which frees the
    old hash table and replaces it) before acquiring self's lock. That's
    harmless for the usual case where self is still private to the
    constructor call, but __init__() can also be invoked explicitly on
    an already-published, potentially shared multidict
    (``d.__init__(other)``), at which point a concurrent caller of
    another locked method could observe self mid-reset. This is a
    C-extension-only concern: the pure-Python implementation has no
    locking of its own to regress."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(200))
    other: MultiDict[int] = MultiDict((f"o{i}", i) for i in range(200))

    def worker(n: int) -> None:
        for _ in range(200):
            if n % 2 == 0:
                d.__init__(other)  # type: ignore[misc]
            else:
                len(d)
                d.update({"extra": 1})

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))


@pytest.mark.c_extension
def test_update_from_dict_arg_thread_safety() -> None:
    """Concurrent update() from a plain dict alongside mutation of that
    same dict must not crash.

    Regression test for a free-threaded-build crash flagged in review:
    the dict-argument path used to iterate a plain dict `arg` with
    PyDict_Next() while holding only self's lock, not arg's. PyDict_Next()
    is not thread-safe against concurrent mutation of the dict it is
    iterating, so a shared dict being read by update()/extend()/merge()
    on one thread while another thread mutates it (even through dict's
    own, individually-locked methods) was unsafe. This is a
    C-extension-only concern: the pure-Python implementation has no
    locking of its own to regress."""
    shared = {str(i): i for i in range(300)}

    def mutator(n: int) -> None:
        for _ in range(200):
            shared[f"x{n}"] = n
            shared.pop(f"x{n}", None)

    def updater(_n: int) -> None:
        for _ in range(200):
            d: MultiDict[int] = MultiDict()
            d.update(shared)
            len(d)

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = [executor.submit(mutator, i) for i in range(8)]
        futures += [executor.submit(updater, i) for i in range(8)]
        for f in futures:
            f.result()


@pytest.mark.c_extension
def test_single_item_ops_thread_safety() -> None:
    """Concurrent add()/__setitem__/__delitem__/pop()/popitem()/setdefault()
    alongside __getitem__/__contains__/len()/iteration must not crash.

    Regression test for the free-threaded build: unlike update()/extend()/
    merge()/clear()/repr() (protected earlier), the single-item operations
    -- add(), __setitem__/__delitem__, get()/getone()/__getitem__,
    __contains__, setdefault(), pop()/popone()/popall()/popitem(), and
    iteration -- used to run without holding self's lock at all. A resize
    triggered by one thread's mutation could free the hash table a
    concurrent reader on another thread was still walking (a
    use-after-free), or a concurrent mutator could observe/interleave with
    a half-applied insert or deletion. This is a C-extension-only concern:
    the pure-Python implementation has no locking of its own to regress.
    __eq__ is exercised against both another MultiDict (the two-object
    CRITICAL_SECTION2 path) and a plain dict (the single-object,
    generic-mapping path)."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(200))
    d2: MultiDict[int] = MultiDict((str(i), i) for i in range(200))
    other_mapping = {str(i): i for i in range(200)}

    def worker(n: int) -> None:
        for i in range(300):
            key = str(i % 200)
            if n % 2 == 0:
                target = d if n % 4 == 0 else d2
                op = i % 9
                if op == 0:
                    target.add(key, i)
                elif op == 1:
                    target[key] = i
                elif op == 2:
                    target.setdefault(f"sd{n}-{i}", i)
                elif op == 3:
                    with contextlib.suppress(KeyError):
                        del target[key]
                elif op == 4:
                    target.pop(key, None)
                elif op == 5:
                    target.getall(key, [])
                elif op == 6:
                    target.popone(key, None)
                elif op == 7:
                    target.popall(key, None)
                else:
                    with contextlib.suppress(KeyError):
                        target.popitem()
            else:
                key in d
                d.get(key)
                d.getone(key, None)
                with contextlib.suppress(KeyError):
                    d[key]
                len(d)
                d == d2
                d == other_mapping
                # A concurrent mutation from another worker can legitimately
                # be detected mid-iteration (same as dict's own "changed
                # size during iteration" check); that is not a bug here.
                with contextlib.suppress(RuntimeError):
                    list(d.items())
                    list(d.keys())
                    list(d.values())

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))
    assert len(d2) == len(list(d2.items()))


@pytest.mark.c_extension
@pytest.mark.threaded
def test_view_set_ops_thread_safety() -> None:
    """Concurrent items()/keys() set-algebra (&, |, -, ^, in, isdisjoint())
    alongside mutation must not crash.

    Regression test for the free-threaded build: itemsview's and keysview's
    &/|/-/^/in/isdisjoint() implementations used to walk self's hash table
    directly (md_calc_identity()/md_init_finder()/md_contains() and a linear scan)
    without holding self's lock, so a concurrent resize triggered by
    mutation on another thread could free the table mid-walk. This is a
    C-extension-only concern: the pure-Python implementation has no
    locking of its own to regress."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(200))
    other = {str(i): i for i in range(100, 300)}

    def worker(n: int) -> None:
        for i in range(150):
            if n % 2 == 0:
                key = str(i % 200)
                if i % 2 == 0:
                    d.add(key, i)
                else:
                    d.pop(key, None)
            else:
                # A concurrent mutation from another worker can
                # legitimately be detected mid-walk (same as dict's own
                # "changed size during iteration" check); that is not a
                # bug here.
                with contextlib.suppress(RuntimeError):
                    d.items() & other.items()
                    d.items() | other.items()
                    d.items() - other.items()
                    d.items() ^ other.items()
                    d.items().isdisjoint(other.items())
                    d.keys() & other.keys()
                    d.keys() | other.keys()
                    d.keys() - other.keys()
                    d.keys() ^ other.keys()
                    d.keys().isdisjoint(other.keys())
                    "100" in d.keys()
                    ("100", 100) in d.items()

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))


@pytest.mark.c_extension
def test_contains_lock_free_thread_safety() -> None:
    """Concurrent __contains__ alongside heavy add()/pop() churn must not
    crash.

    Regression test for the free-threaded build: __contains__ (via
    md_contains() with pret == NULL) is now genuinely lock-free -- it
    does not take self's critical section at all, unlike every other
    single-item operation, which still does. Its safety instead comes
    from _md_reader_enter()/_md_reader_exit() (a coarse active_readers
    gate) plus per-table retirement: a resize/shrink/clear no longer
    frees the old hash table immediately, only once no lock-free reader
    could still be walking it. This drives many resizes concurrently
    with many __contains__ calls specifically to exercise that
    retire/drain path, not just the (always safe) case where
    active_readers happens to be 0 at retirement time. This is a
    C-extension-only concern: the pure-Python implementation has no
    locking of its own to regress."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(500))

    def mutator(n: int) -> None:
        for i in range(3000):
            key = f"m{n}-{i}"
            d.add(key, i)
            d.pop(key, None)

    def reader(_n: int) -> None:
        for i in range(3000):
            str(i % 500) in d

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = [executor.submit(mutator, i) for i in range(8)]
        futures += [executor.submit(reader, i) for i in range(8)]
        for f in futures:
            f.result()

    assert len(d) == 500


@pytest.mark.c_extension
def test_get_lock_free_thread_safety() -> None:
    """Concurrent get()/getone()/__getitem__ alongside heavy add()/pop()
    churn must not crash.

    Regression test for the free-threaded build:
    get()/getone()/__getitem__ (md_get_one() with pret == NULL) are now
    genuinely lock-free, falling back to a critical section only when a
    candidate entry's identity or value can't be safely referenced
    (PyUnstable_TryIncRef() fails, or the field changed mid-read). It
    drives many entry inserts/deletes concurrently with many get() calls
    to exercise both the lock-free fast path and the locked fallback.
    Deliberately uses only add()/pop() on the mutating side, not
    __setitem__: __setitem__'s replace path has a separate,
    pre-existing, unrelated race that this test is not about and should
    not trip. This is a C-extension-only concern: the pure-Python
    implementation has no locking of its own to regress."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(500))

    def mutator(n: int) -> None:
        for i in range(3000):
            key = f"m{n}-{i}"
            d.add(key, i)
            d.pop(key, None)

    def reader(_n: int) -> None:
        for i in range(3000):
            key = str(i % 500)
            d.get(key)
            d.getone(key, None)
            with contextlib.suppress(KeyError):
                d[key]

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = [executor.submit(mutator, i) for i in range(8)]
        futures += [executor.submit(reader, i) for i in range(8)]
        for f in futures:
            f.result()

    assert len(d) == 500


@pytest.mark.c_extension
def test_popall_lock_free_get_thread_safety() -> None:
    """Concurrent popall() alongside lock-free get() must not crash.

    Regression test for the free-threaded build: popall() (like
    popone()/__delitem__) rewrites the removed entry's hash table index
    slot to DKIX_DUMMY via HTKEYS_SET_INDEX(), while a lock-free
    get()/getone()/__getitem__ walks that same index array via
    HTKEYSITER_NEXT()/HTKEYS_GET_INDEX() and holds no lock at all.
    ThreadSanitizer flagged a genuine data race here between
    multidict_popall() and multidict_get(): both HTKEYS_GET_INDEX() and
    HTKEYS_SET_INDEX() used to be plain, non-atomic array accesses; they
    now go through relaxed atomics under Py_GIL_DISABLED. Deliberately
    uses popall() rather than pop()/popone() to target that call site
    specifically. This is a C-extension-only concern: the pure-Python
    implementation has no locking of its own to regress."""
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(500))

    def mutator(n: int) -> None:
        for i in range(3000):
            key = f"m{n}-{i}"
            d.add(key, i)
            d.popall(key, None)

    def reader(_n: int) -> None:
        for i in range(3000):
            key = str(i % 500)
            d.get(key)
            d.getone(key, None)
            with contextlib.suppress(KeyError):
                d[key]

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = [executor.submit(mutator, i) for i in range(8)]
        futures += [executor.submit(reader, i) for i in range(8)]
        for f in futures:
            f.result()

    assert len(d) == 500


@pytest.mark.c_extension
def test_getall_update_vs_lock_free_reads_thread_safety() -> None:
    """Concurrent getall()/update() alongside lock-free contains()/get()
    on the same, never-deleted keys must not crash and must never observe
    a present key as absent.

    Regression test for the free-threaded build: getall() and popall()
    (via md_find_next()/md_finder_cleanup()) and update()/extend()/merge()
    (via md_post_update()) temporarily mark/unmark the matching entry's
    hash while holding self's critical section. That critical section
    excludes other mutators but not a lock-free reader: __contains__ and
    get()/getone()/__getitem__ (with no default requested) load the same
    field via an atomic op with no lock at all. Before the fix, the
    mark/unmark writes were plain, non-atomic stores racing that atomic
    load; this drives getall() and update() against contains()/get() on
    keys that are never removed, so a lock-free reader observing one of
    them as missing would be a real regression, not a benign race."""
    keys = [str(i) for i in range(500)]
    d: MultiDict[int] = MultiDict((key, i) for i, key in enumerate(keys))

    def getall_worker(_n: int) -> None:
        for i in range(3000):
            assert d.getall(keys[i % 500]) != []

    def update_worker(n: int) -> None:
        for i in range(3000):
            d.update({keys[i % 500]: n * 10000 + i})

    def reader_worker(_n: int) -> None:
        for i in range(3000):
            key = keys[i % 500]
            assert key in d
            assert d.get(key) is not None

    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(getall_worker, i) for i in range(4)]
        futures += [executor.submit(update_worker, i) for i in range(4)]
        futures += [executor.submit(reader_worker, i) for i in range(4)]
        for f in futures:
            f.result()

    assert len(d) == 500


@pytest.mark.c_extension
def test_getall_lock_free_vs_duplicates_thread_safety(
    any_multidict_class_name: str,
) -> None:
    """getall() reads a table without duplicate keys lock-free; a writer
    adding and dropping a second value must never make it miss either."""
    cls: type[MultiDict[int]] = getattr(multidict, any_multidict_class_name)
    d = cls((str(i), i) for i in range(100))
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            for i in range(100):
                assert d.getall(str(i)) in ([i], [i, -1])
            assert d.getall("gone", None) is None

    with ThreadPoolExecutor(4) as pool:
        readers = [pool.submit(reader) for _ in range(4)]
        try:
            for n in range(2000):
                key = str(n % 100)
                d.add(key, -1)
                d[key] = n % 100
                d.add(f"fresh-{n}", n)
                del d[f"fresh-{n}"]
        finally:
            stop.set()
        for f in readers:
            f.result(timeout=60)
    assert list(d.items()) == [(str(i), i) for i in range(100)]


@pytest.mark.c_extension
def test_update_vs_update_same_key_thread_safety() -> None:
    """Regression for #1483/#1489: concurrent update()/__setitem__/merge()
    on the same key must not lose it, duplicate it, or crash (GIL build:
    Py_BEGIN_CRITICAL_SECTION is a no-op, so a __del__-triggered GIL
    release is the only suspension point). Evil's slow __del__ widens the
    race window enough to hit it reliably."""

    class Evil:
        def __init__(self, n: int) -> None:
            self.n = n

        def __del__(self) -> None:
            time.sleep(0.002)

    d: MultiDict[Evil] = MultiDict(k=Evil(-1))

    def update_worker(n: int) -> None:
        for i in range(40):
            d.update({"k": Evil(n * 1000 + i)})

    def setitem_worker(n: int) -> None:
        for i in range(40):
            d["k"] = Evil(n * 1000 + i)

    def merge_worker(n: int) -> None:
        for i in range(40):
            d.merge({"k": Evil(n * 1000 + i)})

    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(update_worker, i) for i in range(4)]
        futures += [executor.submit(setitem_worker, i) for i in range(4)]
        futures += [executor.submit(merge_worker, i) for i in range(4)]
        for f in futures:
            f.result()

    assert len(d) == 1  # winner is racy; presence/uniqueness isn't
    assert len(d.getall("k")) == 1


@pytest.mark.c_extension
def test_setdefault_vs_update_same_key_thread_safety() -> None:
    """Same family as #1483/#1489: setdefault() racing update() on the
    same key must not insert a duplicate. setdefault()'s masked-comparison
    fix (not deferred-decref) closes this; both builds covered."""

    class Evil:
        def __init__(self, n: int) -> None:
            self.n = n

        def __del__(self) -> None:
            time.sleep(0.002)

    d: MultiDict[Evil] = MultiDict(k=Evil(-1))

    def setdefault_worker(n: int) -> None:
        for i in range(40):
            d.setdefault("k", Evil(n * 1000 + i))

    def update_worker(n: int) -> None:
        for i in range(40):
            d.update({"k": Evil(n * 1000 + i)})

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(setdefault_worker, i) for i in range(4)]
        futures += [executor.submit(update_worker, i) for i in range(4)]
        for f in futures:
            f.result()

    assert len(d) == 1
    assert len(d.getall("k")) == 1


@pytest.mark.parametrize("op", ["setitem", "update"])
def test_replace_many_duplicates_releases_all(
    case_sensitive_multidict_class: type[MultiDict[object]], op: str
) -> None:
    """Enough replaced duplicates to overflow the free-threaded build's
    deferred-decref buffer into several heap blocks; every old value
    must still be released."""

    class Tracked:
        pass

    values = [Tracked() for _ in range(3000)]
    refs = [weakref.ref(v) for v in values]
    d = case_sensitive_multidict_class([("k", v) for v in values])
    del values

    if op == "setitem":
        d["k"] = "v"
    else:
        d.update(k="v")

    assert list(d.items()) == [("k", "v")]
    gc.collect()
    assert all(r() is None for r in refs)


@pytest.mark.skipif(IS_PYPY, reason="gc thresholds are not supported on PyPy")
@pytest.mark.parametrize("method", ["getall", "popall"])
def test_getall_popall_gc_finalizer_mutates(
    any_multidict_class: type[MultiDict[int]], method: str
) -> None:
    """Building the result list can run a GC (synchronously before 3.12),
    and a finalizer there that grows the table used to make getall() raise
    RuntimeError and popall() walk a freed table."""
    d = any_multidict_class([("k", 0), ("k", 1), ("k", 2), ("x", 0)])

    class Evil:
        def __del__(self) -> None:
            for i in range(100):
                d.add(f"n{i}", i)

    meth = getattr(d, method)
    keep: list[list[int]] = [[] for _ in range(200)]  # drain list freelist
    old = gc.get_threshold()
    gc.disable()
    e = Evil()
    e.self = e  # type: ignore[attr-defined]
    del e
    gc.set_threshold(1)
    gc.enable()
    try:
        assert meth("k") == [0, 1, 2]
    finally:
        gc.set_threshold(*old)
    gc.collect()
    assert len(d) == (4 if method == "getall" else 1) + 100
    del keep


@pytest.mark.parametrize("method", ["getall", "popall"])
def test_getall_popall_many_values_keep_order(
    any_multidict_class: type[MultiDict[int]], method: str
) -> None:
    """Enough values to spill the C impl's collector into several heap
    blocks, which are chained newest first; the result must still come
    back in insertion order."""
    d = any_multidict_class([("k", i) for i in range(1500)])
    assert getattr(d, method)("k") == list(range(1500))


@pytest.mark.c_extension
def test_del_pop_vs_update_same_key_thread_safety() -> None:
    """Regression for #1489 and #1492 (__delitem__/pop()/popall()): a
    __del__ run mid-walk used to let a concurrent resize free the table
    md_del() was still iterating. Each worker re-sets the key after
    removing it, so it's always present at join regardless of
    interleaving."""

    class Evil:
        def __init__(self, n: int) -> None:
            self.n = n

        def __del__(self) -> None:
            time.sleep(0.002)

    d: MultiDict[Evil] = MultiDict(k=Evil(-1))

    def update_worker(n: int) -> None:
        for i in range(30):
            d.update({"k": Evil(n * 1000 + i)})

    def setitem_worker(n: int) -> None:
        for i in range(30):
            d["k"] = Evil(n * 1000 + i)

    def merge_worker(n: int) -> None:
        for i in range(30):
            d.merge({"k": Evil(n * 1000 + i)})

    def delitem_worker(n: int) -> None:
        for i in range(30):
            with contextlib.suppress(KeyError):
                del d["k"]
            d["k"] = Evil(n * 4000 + i)

    def pop_worker(n: int) -> None:
        for i in range(30):
            d.pop("k", None)
            d["k"] = Evil(n * 5000 + i)

    def popall_worker(n: int) -> None:
        for i in range(30):
            d.popall("k", None)
            d["k"] = Evil(n * 6000 + i)

    with ThreadPoolExecutor(max_workers=18) as executor:
        futures = [executor.submit(update_worker, i) for i in range(3)]
        futures += [executor.submit(setitem_worker, i) for i in range(3)]
        futures += [executor.submit(merge_worker, i) for i in range(3)]
        futures += [executor.submit(delitem_worker, i) for i in range(3)]
        futures += [executor.submit(pop_worker, i) for i in range(3)]
        futures += [executor.submit(popall_worker, i) for i in range(3)]
        for f in futures:
            f.result()

    assert len(d) == 1
    assert len(d.getall("k")) == 1


@pytest.mark.c_extension
@pytest.mark.threaded
def test_to_dict_vs_lock_free_reads_thread_safety() -> None:
    """Concurrent to_dict() alongside lock-free contains()/get() on the
    same, never-deleted keys must not crash and must never observe a
    present key as absent.

    Regression test for the free-threaded build: to_dict() (via
    md_to_dict()) marks every entry's hash while it walks the table, then
    clears every mark in one pass via _md_restore_all_hashes(), all while
    holding self's critical section. That critical section excludes other
    mutators but not a lock-free reader: __contains__ and
    get()/getone()/__getitem__ (with no default requested) load the same
    field via an atomic op with no lock at all. Before the fix,
    _md_restore_all_hashes() unmarked entries with a plain, non-atomic
    store racing that atomic load; this drives to_dict() against
    contains()/get() on keys that are never removed, so a lock-free reader
    observing one of them as missing would be a real regression, not a
    benign race."""
    keys = [str(i) for i in range(500)]
    d: MultiDict[int] = MultiDict((key, i) for i, key in enumerate(keys))

    def to_dict_worker(_n: int) -> None:
        for _ in range(1000):
            assert len(d.to_dict()) == 500

    def reader_worker(_n: int) -> None:
        for i in range(3000):
            key = keys[i % 500]
            assert key in d
            assert d.get(key) is not None

    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(to_dict_worker, i) for i in range(4)]
        futures += [executor.submit(reader_worker, i) for i in range(8)]
        for f in futures:
            f.result()

    assert len(d) == 500


@pytest.mark.c_extension
def test_version_thread_safety() -> None:
    """Concurrently mutating independent multidicts must never hand out
    the same version number twice.

    Regression test for a version-counter race: every mutation derives
    its instance's version from ``global_version``, a counter shared by
    every ``MultiDict``/``CIMultiDict`` instance in the process (not the
    object), so unrelated multidicts can be compared and always
    disagree. On free-threaded builds each thread now reserves a batch
    of versions from it, and batches must not overlap. Bumping that shared
    counter used to be a plain ``++`` with no synchronization of its own,
    relying entirely on each instance's own critical section; under a
    free-threaded build, two threads mutating two *different* instances
    could bump it at the same time and step on each other's update,
    handing out one version number to two objects. Only a duplicate
    signals that race: with per-thread batches a later mutation may get a
    smaller version than an earlier one on another thread. This is a
    C-extension-only concern: the pure-Python implementation has the
    same shared-counter shape but no locking of its own to regress.
    """
    n_threads = 16
    n_iters = 3000
    all_versions: list[list[int]] = []
    lock = threading.Lock()

    def worker(_n: int) -> None:
        m: MultiDict[object] = MultiDict()
        versions = []
        for i in range(n_iters):
            m["key"] = i
            versions.append(multidict.getversion(m))
        with lock:
            all_versions.append(versions)

    with ThreadPoolExecutor(max_workers=n_threads) as executor:
        list(executor.map(worker, range(n_threads)))

    flat_versions = [v for versions in all_versions for v in versions]
    assert len(set(flat_versions)) == len(flat_versions)


@pytest.mark.c_extension
@pytest.mark.threaded
def test_reader_exit_drains_retired_thread_safety() -> None:
    """A retired hash table must eventually be freed by reader traffic
    alone, with no further mutation. Regression test for
    aio-libs/multidict#1443.

    md->retired only used to be drained inside _md_retire(), i.e. as a
    side effect of some *later* resize/clear checking whether the
    active-readers gate had reached 0. _md_reader_exit() never triggered
    a drain itself, so under read traffic frequent enough that the gate
    rarely lands on exactly 0 at the moment some other resize/clear
    happens to check it, a table already on md->retired could sit there
    for the rest of the object's life. This drives many reader threads
    continuously across a single clear() (so the active-readers gate is
    essentially always nonzero at the instant clear() checks it, forcing
    the table onto md->retired instead of freeing it immediately) and
    then relies solely on later reader exits, with no further mutation,
    to reclaim it. Before the fix this leaves the weakrefs alive forever;
    after it, some reader's own exit drains the table once the gate
    happens to fall to 0. Each reader signals readiness only after a
    warm-up batch of reads, then keeps going straight into its main
    loop with no further blocking; clear() waits for every signal
    before running, so it cannot land before a reader has actually
    started (a plain submit() only queues the call, it says nothing
    about whether the thread has run yet). This is a C-extension-only
    concern: the pure-Python implementation has no retirement scheme to
    regress."""

    class Marker:
        pass

    d: MultiDict[Marker] = MultiDict()
    markers = [Marker() for _ in range(200)]
    refs = [weakref.ref(m) for m in markers]
    for i, m in enumerate(markers):
        d.add(str(i), m)
    # A for loop's variables outlive the loop in their enclosing scope, so
    # `i`/`m` would otherwise keep the last marker alive right through the
    # `assert` below regardless of what multidict does.
    del markers, i, m

    ready_events = [threading.Event() for _ in range(16)]

    def reader(_n: int, ready: threading.Event) -> None:
        for i in range(200):
            str(i % 200) in d
        ready.set()
        for i in range(20_000):
            str(i % 200) in d

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = [executor.submit(reader, i, ready_events[i]) for i in range(16)]
        for ready in ready_events:
            ready.wait()
        d.clear()
        for f in futures:
            f.result()

    gc.collect()
    assert all(r() is None for r in refs)


@pytest.mark.c_extension
def test_dealloc_after_clear_drains_retired_thread_safety() -> None:
    """A multidict dropped right after a clear() that raced reader traffic
    must still release what the cleared table held. Regression test for
    aio-libs/multidict#1555.

    md_clear() returned early once md->keys was &empty_htkeys, so a clear()
    that left its table on md->retired (which the drain does whenever it
    sees the active-readers gate go nonzero while it holds the list) and
    was the object's last operation reached deallocation with that table,
    and the entry references it still owned, never freed: dealloc calls
    md_clear(), and the reader exits that would otherwise have drained it
    have all happened by then. Forcing the interleaving needs an
    artificially widened drain window (see the PR description), so this does
    not fail on an unfixed build: the last reader's own exit ordinarily
    drains the table before deallocation. What it does run, many times over,
    is the shape, so that the drain added at teardown is exercised against a
    table a reader may still be walking rather than only against an empty
    list. This is a C-extension-only concern: the pure-Python implementation
    has no retirement scheme to regress."""

    class Marker:
        pass

    refs: list[weakref.ReferenceType[Marker]] = []

    def cycle() -> None:
        d: MultiDict[Marker] = MultiDict()
        markers = [Marker() for _ in range(50)]
        refs.extend(weakref.ref(m) for m in markers)
        for i, m in enumerate(markers):
            d.add(str(i), m)
        del markers, i, m

        ready = threading.Event()
        stop = threading.Event()

        def reader() -> None:
            for i in range(200):
                str(i % 50) in d
            ready.set()
            while not stop.is_set():
                for i in range(50):
                    str(i) in d

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(reader)
            try:
                # clear() must not land before the reader has actually
                # started, so that the gate is nonzero when the drain checks
                # it; bounded so a reader that died instead fails the test
                # here rather than blocking the run.
                assert ready.wait(60)
                d.clear()
            finally:
                # Whatever clear() did, the reader has to be let go, or
                # leaving the executor's block waits for it forever.
                stop.set()
            future.result()

    # Every local of cycle(), the multidict included, dies on return, so
    # nothing is left to drain md->retired afterwards.
    for _ in range(50):
        cycle()

    gc.collect()
    assert all(r() is None for r in refs)


@pytest.mark.c_extension
def test_drain_retired_retries_after_pushing_back_thread_safety() -> None:
    """A clear() racing reader traffic must release what its table held
    without waiting for another operation on the multidict.

    Regression test for the free-threaded build. A drain that reads the
    active-readers gate as nonzero pushes the tables it holds back onto
    md->retired and leaves them to the reader it saw, but that reader can
    have run its own drain already, between the exchange and the push-back,
    and found the list empty. Nothing was then scheduled to free those
    tables, so they sat there until the multidict was next used, and if it
    was dropped instead, its references were never released.  Rereading the
    gate after the push-back and retrying is what frees them. Forcing that
    interleaving needs an artificially widened drain window (see the PR
    description), so this does not fail on an unfixed build; what it drives,
    many times over, is the shape, a clear() against continuous lock-free
    reads followed by teardown with no further operation. This is a
    C-extension-only concern: the pure-Python implementation has no
    retirement scheme to regress."""

    class Marker:
        pass

    refs: list[weakref.ReferenceType[Marker]] = []

    def cycle() -> None:
        d: MultiDict[Marker] = MultiDict()
        markers = [Marker() for _ in range(50)]
        refs.extend(weakref.ref(m) for m in markers)
        for i, m in enumerate(markers):
            d.add(str(i), m)
        del markers, i, m

        ready = threading.Event()
        stop = threading.Event()

        def reader() -> None:
            for i in range(200):
                str(i % 50) in d
            ready.set()
            while not stop.is_set():
                for i in range(50):
                    str(i) in d

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(reader)
            try:
                # clear() must not land before the reader has started, so
                # that the gate is nonzero when the drain checks it; bounded
                # so a reader that died instead fails the test here rather
                # than blocking the run.
                assert ready.wait(60)
                d.clear()
            finally:
                # Whatever clear() did, the reader has to be let go, or
                # leaving the executor's block waits for it forever.
                stop.set()
            future.result()

    # Every local of cycle(), the multidict included, dies on return, so
    # nothing is left to drain md->retired afterwards.
    for _ in range(50):
        cycle()

    gc.collect()
    assert all(r() is None for r in refs)


@pytest.mark.c_extension
def test_get_referents_reports_each_entry_once() -> None:
    """The collector must be told about every key and value exactly once.

    multidict_tp_traverse() reports the entries of the tables waiting on md->retired
    as well as those of md->keys, which is only sound because the two never
    hold the same entry: _md_rebuild() zeroes the old table's nentries when
    it hands ownership to the new one, so only md_clear() retires a table
    with entries left in it. Reporting a reference twice would make the
    collector believe an object has fewer references than it does, and free
    it while the multidict still holds it, so this pins the count. Enough
    entries to have forced several resizes, each with a value of its own."""
    values = [object() for _ in range(200)]
    d: MultiDict[object] = MultiDict()
    for i, value in enumerate(values):
        d.add(str(i), value)

    counts = Counter(id(referent) for referent in gc.get_referents(d))

    assert [counts[id(value)] for value in values] == [1] * len(values)
    assert [counts[id(key)] for key in d] == [1] * len(values)


@pytest.mark.c_extension
def test_collect_cycle_through_retired_entries_thread_safety() -> None:
    """A reference cycle running through a multidict cleared under reader
    traffic must still be collectable.

    A table the drain leaves on md->retired keeps its entries' references,
    and multidict_tp_traverse() used to report the entries of md->keys only, so the
    collector could not see a cycle that ran through one of them: it read
    the values as reachable from outside and kept the whole cycle alive.
    This does not fail on an unfixed build, as review pointed out: the last
    reader's own exit drains the table and releases its entries before the
    collection runs, so the walk this adds usually has an empty list to go
    over. Catching a table there instead needs an artificially widened drain
    window (see the PR description); measured against an ordinary build it
    happens in roughly 1% of clears, which is too rare to assert on and too
    machine-dependent to gate CI with. What this drives, many times over, is
    the shape, a cycle through a multidict cleared against continuous
    lock-free reads and then dropped, so the walk runs against a table a
    reader may still be holding. The deterministic half of the pair is
    test_get_referents_reports_each_entry_once() above, which fails if an
    entry is ever reported twice. This is a C-extension-only concern: the
    pure-Python implementation has no retirement scheme, and its containers
    are traversed by the interpreter itself."""

    class Node:
        value: object

    refs: list[weakref.ReferenceType[Node]] = []

    def cycle() -> None:
        node = Node()
        d: MultiDict[object] = MultiDict()
        for i in range(50):
            d.add(str(i), node)
        node.value = d  # the cycle: node -> d -> entries -> node
        refs.append(weakref.ref(node))
        del node

        ready = threading.Event()
        stop = threading.Event()

        def reader() -> None:
            for i in range(200):
                str(i % 50) in d
            ready.set()
            while not stop.is_set():
                for i in range(50):
                    str(i) in d

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(reader)
            try:
                # clear() must not land before the reader has started, so
                # that the gate is nonzero when the drain checks it; bounded
                # so a reader that died instead fails the test here rather
                # than blocking the run.
                assert ready.wait(60)
                d.clear()
            finally:
                # Whatever clear() did, the reader has to be let go, or
                # leaving the executor's block waits for it forever.
                stop.set()
            future.result()

    for _ in range(50):
        cycle()

    gc.collect()
    assert all(r() is None for r in refs)


@pytest.mark.c_extension
def test_setitem_update_thread_safety() -> None:
    """Concurrent __setitem__()/update() on colliding keys, alongside
    concurrent add()/pop() churn that drives frequent resizes, must not
    corrupt state or crash.

    Regression test for several related, pre-existing free-threaded-build
    races in the replace path (__setitem__()/update()/extend()/merge()),
    found while stress-testing with an artificially widened suspension
    window (see the PR description for how). The replace path finds a
    key's entry, temporarily marks its hash (the sign bit) to track
    progress across a scan that can span more than one match, mutates the
    entry, then restores the mark once done -- and every step of that can
    transiently suspend the critical section, exactly like the read-path
    and _md_rebuild() races fixed earlier. A concurrent resize triggered by
    an entirely different thread's add()/pop() could then observe or
    mishandle that temporarily-marked state, corrupting the table (wrong
    bucket placement, a different key's mark overwritten, a stale
    entries-array pointer used after the table it pointed into was freed).
    This is a C-extension-only concern: the pure-Python implementation has
    no locking of its own to regress.

    Also the regression test (via reader_worker()'s get()/__getitem__()/
    __contains__() calls, all lock-free reads) for a used-after-free in
    _md_drain_retired(): its coarse "no reader in flight" gate reading
    zero did not reliably mean every such reader had also finished
    walking its own table, so a table whose own reader count was still
    nonzero could be freed while a lock-free reader on another thread was
    still walking it. Only reproduces intermittently and needs heavy
    thread oversubscription (a handful of CPUs, far more threads); it is
    what the ThreadSanitizer CI job caught."""
    nkeys = 30
    d: MultiDict[object] = MultiDict((str(i), i) for i in range(nkeys))

    def setitem_worker(n: int) -> None:
        for i in range(1500):
            d[str(i % nkeys)] = (n, i)

    def dup_worker(n: int) -> None:
        # Exercises the duplicate-collapsing path in __setitem__: add a
        # genuine duplicate, then replace it, which must delete the dup.
        for i in range(800):
            key = str(i % nkeys)
            d.add(key, ("dup", n, i))
            d[key] = ("collapsed", n, i)

    def update_worker(n: int) -> None:
        for i in range(800):
            d.update({str(i % nkeys): (n, i), str((i + 1) % nkeys): (n, i)})

    def churn_worker(n: int) -> None:
        for i in range(1200):
            key = f"churn-{n}-{i}"
            d.add(key, i)
            d.pop(key, None)

    def reader_worker(_n: int) -> None:
        for i in range(1200):
            key = str(i % nkeys)
            d.get(key)
            with contextlib.suppress(KeyError):
                d[key]
            key in d

    with ThreadPoolExecutor(max_workers=28) as executor:
        futures = [executor.submit(setitem_worker, i) for i in range(6)]
        futures += [executor.submit(dup_worker, i) for i in range(4)]
        futures += [executor.submit(update_worker, i) for i in range(4)]
        futures += [executor.submit(churn_worker, i) for i in range(8)]
        futures += [executor.submit(reader_worker, i) for i in range(6)]
        for f in futures:
            f.result()

    assert len(d) == nkeys
    assert len(d) == len(list(d.items()))


@pytest.mark.c_extension
def test_drain_retired_defers_busy_table_thread_safety() -> None:
    """Concurrent get()/__getitem__()/__contains__() against a table
    resized on nearly every insert must not crash.

    Regression test for the free-threaded build: _md_drain_retired()'s
    coarse "no lock-free reader in flight" gate can read zero for the
    whole object while one specific retired table's own reader count is
    still nonzero (a reader caught between incrementing that count and
    decrementing it, not between A and B where the coarse gate actually
    protects). Isolates that scenario from test_setitem_update_thread_
    safety() above: only churn (to force frequent resizes, hence frequent
    retirements) and lock-free reads, at heavy thread oversubscription to
    make a reader getting caught mid-walk likely. This is a
    C-extension-only concern: the pure-Python implementation has no
    locking of its own to regress."""
    nkeys = 30
    d: MultiDict[int] = MultiDict((str(i), i) for i in range(nkeys))

    def churn_worker(n: int) -> None:
        for i in range(2000):
            key = f"churn-{n}-{i}"
            d.add(key, i)
            d.pop(key, None)

    def reader_worker(_n: int) -> None:
        for i in range(2000):
            key = str(i % nkeys)
            d.get(key)
            with contextlib.suppress(KeyError):
                d[key]
            key in d

    with ThreadPoolExecutor(max_workers=28) as executor:
        futures = [executor.submit(churn_worker, i) for i in range(14)]
        futures += [executor.submit(reader_worker, i) for i in range(14)]
        for f in futures:
            f.result()

    assert len(d) == nkeys


# Pure-Python thread-safety tests. Import the pure-Python implementation
# directly (`multidict._multidict_py` is always importable, regardless of
# whether the C extension is built), rather than going through `multidict`'s
# own backend selection, so these run against pure Python on every leg of
# the test matrix, including one where the C extension is the active
# default backend.
import multidict._multidict_py as _pure  # noqa: E402


def _pop_all_items(md: _pure.MultiDict[str]) -> None:
    while md:
        md.popitem()


@pytest.mark.parametrize(
    ("op", "expected"),
    (
        (lambda md, p: p in md.items(), True),
        (lambda md, p: md.items().isdisjoint([p]), False),
        (lambda md, p: [p] & md.items(), {("key", "value")}),
    ),
    ids=("contains", "isdisjoint", "rand"),
)
@pytest.mark.parametrize(
    "drop",
    (lambda md: md.popall("key", None), _pop_all_items),
    ids=("popall", "popitem"),
)
@pytest.mark.parametrize("cls", (_pure.MultiDict, _pure.CIMultiDict))
def test_pure_python_items_walk_a_table_mutated_under_it(
    cls: type[_pure.MultiDict[str]],
    drop: Callable[[_pure.MultiDict[str]], object],
    op: Callable[[_pure.MultiDict[str], tuple[str, str]], object],
    expected: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A __del__() run by a garbage collection mid-walk can do what this does.

    Growing the table makes a new one, and the drop then clears or truncates
    its entries; the walk answers from the old table, which stays as it was.
    """
    md = cls([("key", "value")])
    values = _pure._HtKeys.values

    def mutated_first(keys: _pure._HtKeys[str], hash_: int, identity: str) -> list[str]:
        for i in range(64):
            md.add(f"pad{i}", "pad")
        assert md._keys is not keys
        drop(md)
        return values(keys, hash_, identity)

    monkeypatch.setattr(_pure._HtKeys, "values", mutated_first)

    assert op(md, ("key", "value")) == expected
    assert "key" not in md


@pytest.mark.parametrize("cls", (_pure.MultiDict, _pure.CIMultiDict))
def test_pure_python_items_and_with_the_table_replaced_mid_walk(
    cls: type[_pure.MultiDict[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk goes on over the table it started on, so it reads that one's flag."""
    md = cls([("key", "first"), ("key", "second")])
    iter_hash = _pure._HtKeys.iter_hash

    def replacing(
        keys: _pure._HtKeys[str], hash_: int
    ) -> Iterator[tuple[int, int, _pure._Entry[str]]]:
        for found in iter_hash(keys, hash_):
            md.clear()
            md.add("key", "second")
            yield found

    monkeypatch.setattr(_pure._HtKeys, "iter_hash", replacing)

    assert md.items() & {("key", "second")} == {("key", "second")}


# Pure Python bytecode is not atomic even under the GIL (the GIL can be
# released between any two bytecodes), so several multidict operations have
# a pre-existing, unlocked race that predates this file's free-threading
# locking: add(), __setitem__()/__delitem__(), setdefault(),
# popone()/popall(), __init__() re-init, and the items()/keys() set-algebra
# operations are still unlocked on a GIL-enabled build (out of scope here),
# so a test driving several real threads through shared pure-Python
# multidict state via those operations is only reliable where the
# free-threading locking this file added actually applies.
# update()/extend()/merge()/clear()/popitem() no longer need this skip:
# their instance of the same race is reachable on a plain GIL build too
# (CI's shared runners' coverage tracing widens the window enough to hit
# it reliably), so they're now locked unconditionally -- see
# `_pure._locked_always`/`_pure._locked_pair_always`.
_gil_build_race_skip = pytest.mark.skipif(
    not _pure._FREE_THREADED,
    reason=(
        "shares a pre-existing, unlocked GIL-build race with other pure-"
        "Python multidict operations (out of scope here: GIL builds "
        "intentionally get no locking from this change); only reliable "
        "where the locking this change adds actually applies"
    ),
)


@_gil_build_race_skip
def test_pure_python_single_item_ops_thread_safety() -> None:
    """Concurrent add()/__setitem__/__delitem__/pop()/popitem()/setdefault()
    alongside __getitem__/__contains__/len()/iteration must not crash."""
    d: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(200))
    d2: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(200))
    other_mapping = {str(i): i for i in range(200)}

    def worker(n: int) -> None:
        for i in range(300):
            key = str(i % 200)
            if n % 2 == 0:
                target = d if n % 4 == 0 else d2
                op = i % 9
                if op == 0:
                    target.add(key, i)
                elif op == 1:
                    target[key] = i
                elif op == 2:
                    target.setdefault(f"sd{n}-{i}", i)
                elif op == 3:
                    with contextlib.suppress(KeyError):
                        del target[key]
                elif op == 4:
                    target.pop(key, None)
                elif op == 5:
                    target.getall(key, [])
                elif op == 6:
                    target.popone(key, None)
                elif op == 7:
                    target.popall(key, None)
                else:
                    with contextlib.suppress(KeyError):
                        target.popitem()
            else:
                key in d
                d.get(key)
                d.getone(key, None)
                with contextlib.suppress(KeyError):
                    d[key]
                len(d)
                d == d2
                d == other_mapping
                with contextlib.suppress(RuntimeError):
                    list(d.items())
                    list(d.keys())
                    list(d.values())

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))
    assert len(d2) == len(list(d2.items()))


def test_pure_python_update_extend_merge_thread_safety() -> None:
    """Concurrent update()/extend()/merge() must not crash or corrupt
    state, on a free-threaded build and on a plain GIL-enabled one alike:
    see `_pure._locked_pair_always`."""
    d1: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(30))
    d2: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(30, 60))

    def worker(n: int) -> None:
        for _ in range(20):
            if n % 3 == 0:
                d1.update(d2)
            elif n % 3 == 1:
                d2.merge(d1)
            else:
                tmp: _pure.MultiDict[int] = _pure.MultiDict()
                tmp.extend(d1)
                tmp.extend(d2)

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d1) == 60
    assert len(d2) == 60


def test_pure_python_clear_thread_safety() -> None:
    """Concurrent clear() alongside extend() must not crash or corrupt
    state, on a free-threaded build and on a plain GIL-enabled one alike:
    see `_pure._locked_always`."""
    d: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(50))

    def clearer(_n: int) -> None:
        for _ in range(30):
            d.clear()
            d.extend((str(i), i) for i in range(50))

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(clearer, range(8)))

    assert len(d) == len(list(d.items()))


def test_pure_python_popitem_thread_safety() -> None:
    """Concurrent popitem() alongside update() must not crash or corrupt
    state, on a free-threaded build and on a plain GIL-enabled one alike:
    see `_pure._locked_always`."""
    d: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(100))

    def worker(n: int) -> None:
        for i in range(60):
            if n % 2 == 0:
                with contextlib.suppress(KeyError):
                    d.popitem()
            else:
                d.update({f"u{n}-{i}": i})

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))


@_gil_build_race_skip
def test_pure_python_reinit_thread_safety() -> None:
    """Concurrent __init__() alongside other methods must not crash, and
    must keep using the same lock across a re-init on a published, shared
    instance (see `_pure.MultiDict.__new__`)."""
    d: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(200))
    other: _pure.MultiDict[int] = _pure.MultiDict((f"o{i}", i) for i in range(200))

    def worker(n: int) -> None:
        for _ in range(200):
            if n % 2 == 0:
                d.__init__(other)  # type: ignore[misc]
            else:
                len(d)
                d.update({"extra": 1})

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))


@_gil_build_race_skip
def test_pure_python_view_set_ops_thread_safety() -> None:
    """Concurrent items()/keys() set-algebra (&, |, -, ^, in, isdisjoint())
    alongside mutation must not crash."""
    d: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(200))
    other = {str(i): i for i in range(100, 300)}

    def worker(n: int) -> None:
        for i in range(150):
            if n % 2 == 0:
                key = str(i % 200)
                if i % 2 == 0:
                    d.add(key, i)
                else:
                    d.pop(key, None)
            else:
                with contextlib.suppress(RuntimeError):
                    d.items() & other.items()
                    d.items() | other.items()
                    d.items() - other.items()
                    d.items() ^ other.items()
                    d.items().isdisjoint(other.items())
                    d.keys() & other.keys()
                    d.keys() | other.keys()
                    d.keys() - other.keys()
                    d.keys() ^ other.keys()
                    d.keys().isdisjoint(other.keys())
                    "100" in d.keys()
                    ("100", 100) in d.items()

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(worker, range(8)))

    assert len(d) == len(list(d.items()))


def _join_while_progressing(
    threads: list[threading.Thread], progress: list[int], stall: float = 20.0
) -> None:
    """Join `threads`, failing once a live one has not advanced its own
    `progress` slot for `stall` seconds.

    A fixed timeout also fails a build that is only slow, such as a TSan
    one under coverage, where these workers need well over 20 s. Each
    worker is timed on its own, so another's progress cannot hide it.
    """
    seen = list(progress)
    moved = [time.monotonic()] * len(threads)
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(timeout=0.5)
        now = time.monotonic()
        for i, t in enumerate(threads):
            moved[i] = now if progress[i] != seen[i] else moved[i]
            seen[i] = progress[i]
            assert not t.is_alive() or now - moved[i] < stall, (
                f"worker {i} made no progress for {stall} s: deadlock"
            )


def test_pure_python_reciprocal_view_ops_no_deadlock() -> None:
    """`a.items() & b.items()` racing `b.items() & a.items()` (and the
    same for the other set-algebra ops) must not deadlock.

    Regression test: a view's set-algebra methods used to hold only
    their own multidict's lock while iterating an `other` argument that
    can itself be a view over a *different* multidict -- each step of
    that iteration takes the other multidict's own lock too (see
    `_Iter.__next__`). Two threads doing the reciprocal operation could
    each hold one lock while blocked waiting for the other: a classic
    AB-BA deadlock. Fixed by pairing both locks up front, in a fixed
    order (`_locked_md_pair`), the same way cross-multidict operations
    like `update()` already do.
    """
    if not _pure._FREE_THREADED:
        pytest.skip("the two-lock pairing this test exercises is a no-op without it")

    a: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(50))
    b: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(50, 100))

    progress = [0, 0]

    def worker1() -> None:
        for _ in range(500):
            a.items() & b.items()
            a.keys() | b.keys()
            a.keys() - b.items()
            a.keys().isdisjoint(b.keys())
            progress[0] += 1

    def worker2() -> None:
        for _ in range(500):
            b.items() & a.items()
            b.keys() | a.keys()
            b.keys() - a.items()
            b.keys().isdisjoint(a.keys())
            progress[1] += 1

    threads = [
        threading.Thread(target=worker1, daemon=True),
        threading.Thread(target=worker2, daemon=True),
    ]
    for t in threads:
        t.start()
    _join_while_progressing(threads, progress)


def test_pure_python_reciprocal_raw_iterator_ops_no_deadlock() -> None:
    """Same as `test_pure_python_reciprocal_view_ops_no_deadlock`, but with
    the `other` argument passed as a bare `iter(view)` rather than the view
    itself.

    Regression test: `_other_lock()` recognized `_ItemsView`/`_KeysView`/
    `_ValuesView` but not the `_Iter` `iter()` returns, so `a.items() &
    iter(b.items())` racing `b.items() & iter(a.items())` could still
    deadlock the same way. Also covers `update()`/`extend()`/`merge()`
    called with a bare iterator over another multidict's view.
    """
    if not _pure._FREE_THREADED:
        pytest.skip("the two-lock pairing this test exercises is a no-op without it")

    a: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(50))
    b: _pure.MultiDict[int] = _pure.MultiDict((str(i), i) for i in range(50, 100))

    progress = [0, 0]

    def worker1() -> None:
        for _ in range(500):
            a.items() & iter(b.items())
            _pure.MultiDict[int]().update(iter(b.items()))
            progress[0] += 1

    def worker2() -> None:
        for _ in range(500):
            b.items() & iter(a.items())
            _pure.MultiDict[int]().update(iter(a.items()))
            progress[1] += 1

    threads = [
        threading.Thread(target=worker1, daemon=True),
        threading.Thread(target=worker2, daemon=True),
    ]
    for t in threads:
        t.start()
    _join_while_progressing(threads, progress)


def test_pure_python_version_thread_safety() -> None:
    """Concurrently mutating independent multidicts must never hand out the
    same version number twice: the version counter is shared by every
    instance in the process (see `_pure.MultiDict._incr_version`)."""
    n_threads = 16
    n_iters = 500
    all_versions: list[list[int]] = []
    lock = threading.Lock()

    def worker(_n: int) -> None:
        mm: _pure.MultiDict[object] = _pure.MultiDict()
        versions = []
        for i in range(n_iters):
            mm["key"] = i
            versions.append(_pure.getversion(mm))
        with lock:
            all_versions.append(versions)

    # Only PyPy switches threads inside the increment; CPython's GIL builds
    # switch only at calls and backward jumps, so they never hit this race.
    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-4)
    try:
        with ThreadPoolExecutor(max_workers=n_threads) as executor:
            list(executor.map(worker, range(n_threads)))
    finally:
        sys.setswitchinterval(old_interval)

    flat_versions = [v for versions in all_versions for v in versions]
    assert len(set(flat_versions)) == len(flat_versions)


def test_pure_python_repr_reentrant_thread_safety() -> None:
    """`repr()` calling back into the same, already-locked multidict must
    not deadlock: the per-instance lock is an RLock precisely so a
    callback like this (a value's own `__repr__` mutating the multidict
    it's part of) can still acquire it from the same thread. The add()
    goes through, and repr() then reports the mutation it made."""
    md: _pure.MultiDict[object] = _pure.MultiDict()

    class Evil:
        def __repr__(self) -> str:
            md.add("x", 1)
            return "e"

    md.add("k", Evil())
    md.add("k2", Evil())
    with pytest.raises(RuntimeError, match="changed during iteration"):
        repr(md)
    assert len(md) > 2


def test_pure_python_extend_reentrant_no_deadlock() -> None:
    """extend()/update()/merge() reading an argument that calls back into
    the same, already-locked multidict must not deadlock.

    A `SupportsKeys` argument's `keys()` (or a plain sequence's iteration)
    runs arbitrary Python code while `_locked_pair_always` already holds
    `self._lock`; since that lock is an RLock, the same thread can still
    acquire it again from such a callback, on every build."""
    d: _pure.MultiDict[int] = _pure.MultiDict({"a": 1})

    class ReentrantMapping(dict[str, int]):
        def keys(self) -> Any:
            d.add("reentrant", 1)
            return super().keys()

    d.extend(ReentrantMapping(b=2))
    assert d["a"] == 1
    assert d["b"] == 2
    assert d["reentrant"] == 1


def test_pure_python_locking_is_free_threaded_only() -> None:
    """Methods whose only race is free-threading-specific must be the
    exact same function objects as their unlocked implementations on a
    GIL-enabled interpreter -- no wrapper, no lock, no overhead beyond
    what the module had before it gained any locking. On a free-threaded
    interpreter, they must be wrapped (the lock actually applies).

    getall()/getone()/__contains__() are read-only and still fall in this
    category. add()/__setitem__() are not: they share the GIL-reachable
    race update()/extend()/merge()/clear()/popitem() have (see
    `_locked_always`), so they're wrapped on every build."""
    if _pure._FREE_THREADED:
        assert hasattr(_pure.MultiDict.getall, "__wrapped__")
        assert hasattr(_pure.MultiDict.getone, "__wrapped__")
        assert hasattr(_pure.MultiDict.__contains__, "__wrapped__")
    else:
        assert not hasattr(_pure.MultiDict.getall, "__wrapped__")
        assert not hasattr(_pure.MultiDict.getone, "__wrapped__")
        assert not hasattr(_pure.MultiDict.__contains__, "__wrapped__")

    assert hasattr(_pure.MultiDict.add, "__wrapped__")
    assert hasattr(_pure.MultiDict.__setitem__, "__wrapped__")
    assert hasattr(_pure.MultiDict.update, "__wrapped__")


def test_subclassed_multidict(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    """Test that subclassed MultiDicts work as expected."""

    class SubclassedMultiDict(any_multidict_class):  # type: ignore[valid-type, misc]
        """Subclassed MultiDict."""

    d1 = SubclassedMultiDict([("key", "value1")])
    d2 = SubclassedMultiDict([("key", "value2")])
    d3 = SubclassedMultiDict([("key", "value1")])
    assert d1 != d2
    assert d1 == d3
    assert d1 == SubclassedMultiDict([("key", "value1")])
    assert d1 != SubclassedMultiDict([("key", "value2")])


@pytest.mark.c_extension
def test_view_direct_instantiation_segfault() -> None:
    """Test that view objects cannot be instantiated directly (issue: segfault).

    This test only applies to the C extension implementation.
    """
    # Test that _ItemsView cannot be instantiated directly
    with pytest.raises(TypeError, match="cannot create '.*_ItemsView' instances"):
        multidict._ItemsView()  # type: ignore[attr-defined]

    # Test that _KeysView cannot be instantiated directly
    with pytest.raises(TypeError, match="cannot create '.*_KeysView' instances"):
        multidict._KeysView()  # type: ignore[attr-defined]

    # Test that _ValuesView cannot be instantiated directly
    with pytest.raises(TypeError, match="cannot create '.*_ValuesView' instances"):
        multidict._ValuesView()  # type: ignore[attr-defined]


@pytest.mark.c_extension
def test_extend_update_merge_self_reference() -> None:
    """Updating a multidict from itself must not crash.  The C extension
    cached a raw pointer into the source table and then inserted into the
    destination; when they are the same object a resize freed the table being
    iterated (use-after-free).  ``extend(self)`` doubles the contents;
    ``update(self)``/``merge(self)`` leave it unchanged."""
    d = multidict.MultiDict([(f"k{i}", i) for i in range(64)])
    d.extend(d)
    assert len(d) == 128
    assert d.getall("k0") == [0, 0]

    d2 = multidict.MultiDict([("a", 1), ("a", 2), ("b", 3)])
    d2.update(d2)
    assert sorted(d2.items()) == [("a", 1), ("a", 2), ("b", 3)]

    d3 = multidict.CIMultiDict([("A", 1), ("b", 2)])
    d3.merge(d3)
    assert sorted(d3.items()) == [("A", 1), ("b", 2)]
    d3.extend(d3)
    assert len(d3) == 4


@pytest.mark.c_extension
def test_update_from_list_mutated_by_key_lookup() -> None:
    """An item whose ``__getitem__()`` shrinks the source list must not read
    past the end.  The C list fast-path cached the size once and then indexed
    with a stale value after the callback mutated the list."""
    seq: list[object] = []

    class EvilPair:
        def __init__(self, key: str, value: int) -> None:
            self.pair = (key, value)

        def __len__(self) -> int:
            return 2

        def __getitem__(self, i: int) -> object:
            del seq[1:]  # shrink the list while it is being consumed
            return self.pair[i]

    for i in range(32):
        seq.append(EvilPair(f"K{i}", i))
    # Must not segfault; the exact result is unspecified, only memory safety.
    multidict.CIMultiDict(seq)  # type: ignore[arg-type]


@pytest.mark.c_extension
def test_ascii_identity_refcounts_are_balanced() -> None:
    """An already-lowercase ASCII key is stored as both the entry's key and
    its identity, so it picks up two references and must give both back."""
    key = "".join(("content", "-type"))
    before = sys.getrefcount(key)

    d: multidict.CIMultiDict[str] = multidict.CIMultiDict()
    d[key] = "value"
    assert sys.getrefcount(key) - before == 2

    del d[key]
    assert sys.getrefcount(key) == before


@pytest.mark.c_extension
@pytest.mark.parametrize("cls_name", ("MultiDict", "CIMultiDict"))
def test_new_without_init_is_valid_empty(cls_name: str) -> None:
    """A container built with ``__new__`` but no ``__init__`` (or a subclass
    that skips ``super().__init__()``) must be a usable empty mapping, not a
    segfault.  ``tp_new`` initialises the internal state to empty."""
    cls = getattr(multidict, cls_name)

    d = cls.__new__(cls)
    assert len(d) == 0
    assert d.get("k") is None
    with pytest.raises(KeyError):
        d["k"]
    d["a"] = "1"
    assert d["a"] == "1"

    # case-insensitivity is preserved for CIMultiDict built this way
    if cls_name == "CIMultiDict":
        e = cls.__new__(cls)
        e["A"] = "1"
        assert e["a"] == "1"

    # __init__() on such an object reads the module state that __new__()
    # stored, rather than looking it up again
    f = cls.__new__(cls)
    f.__init__([("b", "2")])
    assert f["b"] == "2"

    # a subclass that forgets to call super().__init__() is also safe
    class Sub(cls):  # type: ignore[valid-type, misc]
        def __init__(self) -> None:
            pass

    s = Sub()
    assert len(s) == 0
    assert s.get("missing") is None


@pytest.mark.c_extension
def test_iter_direct_instantiation_segfault() -> None:
    """Iterator objects cannot be instantiated directly (issue: segfault).

    Companion to ``test_view_direct_instantiation_segfault``: the iterator
    types share the same hole -- ``type(iter(md.keys())).__new__(t)`` used to
    build an uninitialised iterator whose ``next()`` dereferenced a NULL
    ``md`` pointer and segfaulted.  This test only applies to the C extension.
    """
    md = multidict.MultiDict([("a", "1")])
    for view_name, iter_name in (
        ("keys", "_keysiter"),
        ("items", "_itemsiter"),
        ("values", "_valuesiter"),
    ):
        iter_type = type(iter(getattr(md, view_name)()))
        with pytest.raises(TypeError, match=f"cannot create '.*{iter_name}' instances"):
            iter_type()
        # object.__new__'s safety check refuses this instead
        with pytest.raises(TypeError, match=iter_name):
            iter_type.__new__(iter_type)  # type: ignore[call-overload]


@pytest.mark.c_extension
@pytest.mark.parametrize("view_name", ["keys", "items", "values"])
@pytest.mark.parametrize("iterate", [False, True], ids=["view", "iter"])
def test_view_and_iter_types_are_final(view_name: str, iterate: bool) -> None:
    obj = getattr(multidict.MultiDict(), view_name)()
    if iterate:
        obj = iter(obj)
    with pytest.raises(TypeError, match="is not an acceptable base type"):
        type("Sub", (type(obj),), {})


@pytest.mark.c_extension
def test_non_typeerror_exceptions_are_not_swallowed() -> None:
    """Feature-detection fallbacks (probing ``__len__``/``keys``/``items``)
    must clear only the expected TypeError/AttributeError, not swallow every
    exception -- a ``MemoryError`` or ``KeyboardInterrupt`` raised by the
    probed object has to propagate."""
    md = multidict.MultiDict([("a", "1")])

    class BadLen:
        def __len__(self) -> int:
            raise MemoryError("boom")

    # view richcompare probes len(other) when other is a set
    Set.register(BadLen)
    with pytest.raises(MemoryError):
        md.keys() <= BadLen()  # type: ignore[operator]  # noqa: B015

    # items-view __contains__ probes len(candidate)
    with pytest.raises(MemoryError):
        md.items().__contains__(BadLen())  # type: ignore[operator]

    # extend()/constructor probes arg.items()
    class BadItems:
        def keys(self) -> list[str]:
            return ["x"]  # pragma: no cover

        def items(self) -> object:
            raise MemoryError("boom")

        def __getitem__(self, key: str) -> int:
            return 1  # pragma: no cover

    with pytest.raises(MemoryError):
        multidict.MultiDict(BadItems())

    # __eq__ against a non-mapping still works (AttributeError is cleared)
    assert md != [("a", "1")]


@pytest.mark.parametrize("method", ("extend", "update", "merge"))
def test_sizing_argument_does_not_swallow_exceptions(
    any_multidict_class: type[MutableMultiMapping[str]], method: str
) -> None:
    """Estimating the size of the positional argument must not discard a
    ``MemoryError`` or ``KeyboardInterrupt`` raised by its ``__len__``."""

    class BadLen:
        def __len__(self) -> int:
            raise MemoryError("boom")

    md = any_multidict_class()
    with pytest.raises(MemoryError):
        getattr(md, method)(BadLen())


def test_subclass_construction_does_not_swallow_exceptions(
    any_multidict_class: type[MutableMultiMapping[str]],
) -> None:
    """A subclass runs through ``tp_init()`` rather than the constructor
    vectorcall, so it sizes its argument and must not discard the error."""

    class BadLen:
        def __len__(self) -> int:
            raise MemoryError("boom")

    subclass = type("Sub", (any_multidict_class,), {})
    with pytest.raises(MemoryError):
        subclass(BadLen())


@pytest.mark.parametrize("method", ("extend", "update", "merge"))
def test_unusable_length_hint_is_ignored(
    any_multidict_class: type[MutableMultiMapping[str]], method: str
) -> None:
    """A ``__length_hint__`` that is not an integer costs only the
    preallocation estimate; the argument is still consumed."""

    class BadHint:
        def __iter__(self) -> Iterator[tuple[str, str]]:
            return iter([("a", "1")])

        def __length_hint__(self) -> str:
            return "not an int"

    md = any_multidict_class()
    getattr(md, method)(BadHint())
    assert list(md.items()) == [("a", "1")]


class _HugeHint:
    def __init__(self, hint: int) -> None:
        self.hint = hint

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter([("a", "1")])

    def __length_hint__(self) -> int:
        return self.hint


@pytest.mark.parametrize("method", ("extend", "update", "merge"))
def test_overflowing_length_hint_is_ignored(
    any_multidict_class: type[MultiDict[str]], method: str
) -> None:
    """A ``__length_hint__`` too large to reserve for without overflowing
    the size arithmetic does not break the update."""
    md = any_multidict_class([("z", "0")])
    getattr(md, method)(_HugeHint(sys.maxsize))
    assert list(md.items()) == [("z", "0"), ("a", "1")]


@pytest.mark.c_extension
@pytest.mark.parametrize("method", ("extend", "update", "merge"))
def test_overflowing_length_hint_plus_kwargs_is_ignored(method: str) -> None:
    """The keyword count is added to the hint without wrapping around.

    C extension only: the pure-Python backend hands the argument to
    ``list()``, which raises :exc:`MemoryError` for such a hint itself."""
    md: MultiDict[str] = multidict.MultiDict()
    getattr(md, method)(_HugeHint(sys.maxsize), b="2")
    assert list(md.items()) == [("a", "1"), ("b", "2")]


@pytest.mark.c_extension
@pytest.mark.parametrize("method", ("extend", "update", "merge"))
@pytest.mark.parametrize(
    "hint",
    (sys.maxsize // 3 - 1, sys.maxsize // 8, min(2**40, sys.maxsize)),
    ids=("largest", "eighth", "unallocatable"),
)
def test_huge_length_hint_is_capped(method: str, hint: int) -> None:
    """A hint reserves no more than the largest table the constructor
    presizes, 2**17 slots, so a wild one costs neither a
    :exc:`MemoryError` nor a giant table."""
    capped = multidict.MultiDict(z="0")
    getattr(capped, method)(_HugeHint((2**17 * 2) // 3))
    md = multidict.MultiDict(z="0")
    getattr(md, method)(_HugeHint(hint))
    assert list(md.items()) == [("z", "0"), ("a", "1")]
    assert sys.getsizeof(md) == sys.getsizeof(capped)


@pytest.mark.c_extension
@pytest.mark.parametrize("method", ("extend", "update", "merge"))
def test_capped_length_hint_still_takes_every_item(method: str) -> None:
    """The cap limits only the reservation: items past it grow the table
    as any add does."""
    count = 100_000  # past the 87381 entries a capped hint reserves

    class Many:
        def __iter__(self) -> Iterator[tuple[str, int]]:
            return ((f"k{i}", i) for i in range(count))

        def __length_hint__(self) -> int:
            return sys.maxsize // 8

    md: MultiDict[int] = multidict.MultiDict(z=-1)
    getattr(md, method)(Many())
    assert len(md) == count + 1
    assert md["z"] == -1
    assert md["k0"] == 0
    assert md[f"k{count - 1}"] == count - 1


@pytest.mark.parametrize(
    "probe",
    ([], ["key"], ["key", "one", "extra"], ["nope", "one"], ["key", "nope"]),
    ids=("empty", "one-item", "three-items", "wrong-key", "wrong-value"),
)
def test_items_contains_list_that_is_not_a_present_pair(
    any_multidict_class: type[MultiDict[str]], probe: list[str]
) -> None:
    d = any_multidict_class([("key", "one")])
    assert probe not in d.items()  # type: ignore[operator]
    assert ["key", "one"] in d.items()  # type: ignore[operator]


@pytest.mark.c_extension
def test_update_from_list_shrunk_by_another_thread() -> None:
    """A source list that shrinks while it is consumed must not be read past
    its end; the constructor either completes or reports the change."""
    shared = [(f"k{i}", i) for i in range(32)]
    stop = threading.Event()

    def build() -> None:
        for _ in range(3000):
            try:
                multidict.MultiDict(shared)
            except RuntimeError as exc:
                assert str(exc) == "list changed size during iteration"

    def shrink() -> None:
        i = 0
        while not stop.is_set():
            del shared[1:]
            shared.extend((f"k{j}", i + j) for j in range(1, 32))
            i += 1

    builders = [threading.Thread(target=build) for _ in range(8)]
    mutators = [threading.Thread(target=shrink) for _ in range(4)]
    for t in builders + mutators:
        t.start()
    for t in builders:
        t.join()
    stop.set()
    for t in mutators:
        t.join()


@pytest.mark.c_extension
@pytest.mark.threaded
def test_update_from_pair_list_shrunk_by_another_thread() -> None:
    """A ``[key, value]`` item that shrinks between its length check and the
    reads must not be indexed past its end; the update either succeeds,
    reports the bad length, or reports the change."""
    probe: list[object] = ["k1", 1]
    stop = threading.Event()

    def build() -> None:
        for _ in range(30000):
            try:
                multidict.MultiDict([probe])  # type: ignore[arg-type]
            except ValueError:
                pass  # seen mid-mutation with the wrong length
            except RuntimeError as exc:
                assert str(exc) == "list changed size during iteration"

    def shrink() -> None:
        i = 0
        while not stop.is_set():
            del probe[1:]
            probe.append(i)
            i += 1

    builders = [threading.Thread(target=build) for _ in range(8)]
    mutators = [threading.Thread(target=shrink) for _ in range(4)]
    for t in builders + mutators:
        t.start()
    for t in builders:
        t.join()
    stop.set()
    for t in mutators:
        t.join()


@pytest.mark.c_extension
@pytest.mark.threaded
def test_items_contains_list_shrunk_by_another_thread() -> None:
    """A probe list that shrinks between the length check and the reads must
    not be indexed past its end; the check either answers or reports the
    change."""
    probe: list[object] = ["k1", 1]
    stop = threading.Event()

    def check() -> None:
        # One multidict per thread: the shared object under test is the list.
        items = multidict.MultiDict([(f"k{i}", i) for i in range(8)]).items()
        for _ in range(30000):
            try:
                items.__contains__(probe)  # type: ignore[operator]
            except RuntimeError as exc:
                assert str(exc) == "list changed size during iteration"

    def shrink() -> None:
        i = 0
        while not stop.is_set():
            del probe[1:]
            probe.append(i)
            i += 1

    checkers = [threading.Thread(target=check) for _ in range(8)]
    mutators = [threading.Thread(target=shrink) for _ in range(4)]
    for t in checkers + mutators:
        t.start()
    for t in checkers:
        t.join()
    stop.set()
    for t in mutators:
        t.join()


def test_items_iter_key_finalizer_mutates(
    case_insensitive_multidict_class: type[CIMultiDict[str]],
) -> None:
    """A str subclass key whose __del__ mutates the multidict; the C iterator
    used to release it when caching the istr, then read the freed entry."""

    class Key(str):
        def __del__(self) -> None:
            d.clear()

    d = case_insensitive_multidict_class()
    d[Key("a")] = "v"
    d["b"] = "w"
    it = iter(d.items())
    assert next(it) == ("a", "v")
    with contextlib.suppress(RuntimeError):
        next(it)
    d.clear()
    assert not d


@pytest.mark.parametrize(
    "read",
    [
        lambda d: next(iter(d)),
        lambda d: next(iter(d.keys())),
        lambda d: next(iter(d.items()))[0],
        lambda d: next(iter(d.to_dict())),
        lambda d: d.popitem()[0],
    ],
    ids=["iter", "keys", "items", "to_dict", "popitem"],
)
def test_ci_key_ignores_str_subclass_dunder_str(
    case_insensitive_multidict_class: type[CIMultiDict[int]],
    case_insensitive_str_class: type[str],
    read: Callable[[CIMultiDict[int]], str],
) -> None:
    """The istr a str subclass key reads back as spells the key's own string,
    not what the subclass's __str__ returns."""

    class Token(str):
        def __str__(self) -> str:
            return "spoof"

    token = Token("Token")
    assert str(token) == "spoof"
    d = case_insensitive_multidict_class([(token, 1)])
    key = read(d)
    assert type(key) is case_insensitive_str_class
    assert key == "Token"


@pytest.mark.skipif(
    sys.implementation.name == "pypy",
    reason="__del__ does not run promptly on PyPy",
)
def test_ci_read_keeps_str_subclass_key(
    case_insensitive_multidict_class: type[CIMultiDict[int]],
) -> None:
    """Reading a str subclass key never releases it, so its __del__ cannot
    run inside the read."""
    released: list[bool] = []

    class Key(str):
        def __del__(self) -> None:
            released.append(True)

    d = case_insensitive_multidict_class([(Key("a"), 1)])
    assert list(d) == ["a"]
    assert list(d.items()) == [("a", 1)]
    assert d.to_dict() == {"a": [1]}
    assert not released
    d.clear()
    assert released == [True]


@pytest.mark.c_extension
def test_multidict_refers_to_its_module() -> None:
    """Every multidict holds a strong reference to ``multidict._multidict``.

    A multidict caches the module state, which is freed with the module
    object, and `type_clear()` drops the type's own reference to the module.
    """
    md: MultiDict[int] = MultiDict()
    assert any(ref is md for ref in gc.get_referrers(sys.modules[_C_MODULE]))


@pytest.mark.c_extension
def test_multidict_torn_down_with_its_module() -> None:
    """The final collection can reach the module and the multidicts at once.

    `md_clear()` reads the module state, so a module freed first left it
    reading freed memory; that crashed the interpreter on exit rather than
    raising.
    """
    script = """
import gc
import sys

import multidict
from multidict import MultiDict

md = MultiDict((f"k{i}", i) for i in range(64))
cycle = [md, md.items(), iter(md)]
cycle.append(cycle)
for name in [n for n in sys.modules if n.startswith("multidict")]:
    del sys.modules[name]
del multidict, MultiDict, md, cycle
gc.collect()
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=60)


def test_items_iter_kept_tuples_stay_distinct(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    # The C items iterator recycles its tuple once the caller has dropped
    # it; a tuple the caller still holds must keep its pair.
    md = any_multidict_class([("a", "1"), ("b", "2"), ("c", "3")])
    it = iter(md.items())
    first = next(it)
    second = next(it)
    third = next(it)
    assert first is not second and second is not third
    assert (first, second, third) == (("a", "1"), ("b", "2"), ("c", "3"))
    with pytest.raises(StopIteration):
        next(it)
    assert list(md.items()) == [("a", "1"), ("b", "2"), ("c", "3")]


def test_items_iter_recycled_tuple_hash(
    any_multidict_class: type[MultiDict[str]],
) -> None:
    # A recycled tuple must not keep the hash cached for its old pair.
    md = any_multidict_class([("a", "1"), ("b", "2")])
    it = iter(md.items())
    first = next(it)
    assert first in {("a", "1")}
    del first
    second = next(it)
    assert hash(second) == hash(("b", "2"))
    assert second in {("b", "2")}


class _CustomStr(str):
    """Custom str subclass to verify exactness invariant."""


def test_str_subclass_overriding_str_dunder_lookup(
    any_multidict_class: type[MultiDict[int]],
) -> None:
    # A key whose __str__() returns a spoofed value must still be looked
    # up under its underlying unicode string value on both backends.
    class Token(str):
        def __str__(self) -> str:
            return "spoof"

    md = any_multidict_class()
    token = Token("Token")
    assert str(token) == "spoof"
    md[token] = 1
    assert md["Token"] == 1
    assert md[token] == 1
    with pytest.raises(KeyError):
        _ = md["spoof"]


def test_plain_str_subclass_lower_is_ignored(
    case_insensitive_multidict_class: type[CIMultiDict[object]],
) -> None:
    class SubclassLower(str):
        lower = str.upper

    key = SubclassLower("AbC_Key")
    md = case_insensitive_multidict_class()

    md[key] = "val1"
    assert md[key] == "val1"
    assert md["abc_key"] == "val1"
    assert md["ABC_KEY"] == "val1"

    md.add(key, "val2")
    assert md.getall("abc_key") == ["val1", "val2"]

    res = md.setdefault(key, "val3")
    assert res == "val1"

    assert key in md
    assert md.getall(key) == ["val1", "val2"]

    del md[key]
    assert "abc_key" not in md


def test_pure_python_identity_exactness() -> None:
    # Verify that pure-Python _identity() always returns exact str,
    # even when keys are str subclasses that override lower().
    class SubclassLower(str):
        lower = str.upper

    class Token(str):
        def __str__(self) -> str:
            return "spoof"

    cs: _pure.MultiDict[object] = _pure.MultiDict()
    ci: _pure.CIMultiDict[object] = _pure.CIMultiDict()

    token = Token("Token")
    assert str(token) == "spoof"
    assert type(cs._identity(token)) is str
    assert cs._identity(token) == "Token"

    custom = _CustomStr("Key")
    assert type(cs._identity(custom)) is str
    assert cs._identity(custom) == "Key"

    sub_lower = SubclassLower("AbC")
    assert type(ci._identity(sub_lower)) is str
    assert ci._identity(sub_lower) == "abc"


class _RetargetOnAcquire:
    """A multidict's lock that points a proxy at another target whenever
    it is acquired, as a concurrent proxy.__init__() could."""

    def __init__(self, proxy: _pure.MultiDictProxy[int], target: object) -> None:
        self._lock = threading.RLock()
        self._proxy = proxy
        self._target = target
        self.acquired = 0

    def acquire(self) -> bool:
        self._lock.acquire()
        self.acquired += 1
        self._proxy.__init__(self._target)  # type: ignore[misc]
        return True

    def release(self, *exc: object) -> None:
        self._lock.release()

    __enter__ = acquire
    __exit__ = release


def _init(d: _pure.MultiDict[int], p: _pure.MultiDictProxy[int]) -> object:
    d.__init__(p)  # type: ignore[misc]
    return list(d.items())


def _update(d: _pure.MultiDict[int], p: _pure.MultiDictProxy[int]) -> object:
    d.update(p)
    return list(d.items())


def _extend(d: _pure.MultiDict[int], p: _pure.MultiDictProxy[int]) -> object:
    d.extend(p)
    return list(d.items())


def _merge(d: _pure.MultiDict[int], p: _pure.MultiDictProxy[int]) -> object:
    d.merge(p)
    return list(d.items())


@pytest.mark.parametrize(
    ("op", "start", "expected", "always_locked"),
    [
        (_init, {}, [("a", 1)], True),
        (lambda d, p: list(type(d)(p).items()), {}, [("a", 1)], True),
        (_update, {}, [("a", 1)], True),
        (_extend, {}, [("a", 1)], True),
        (_merge, {}, [("a", 1)], True),
        (operator.eq, {"a": 1}, True, False),
        (lambda d, p: d.keys() & p, {"a": 1, "b": 2}, {"a"}, False),
        (lambda d, p: d.keys().isdisjoint(p), {"c": 3}, True, False),
    ],
    ids=["init", "ctor", "update", "extend", "merge", "eq", "keys_and", "isdisjoint"],
)
@pytest.mark.parametrize("ci", [False, True], ids=["cs", "ci"])
def test_pure_python_proxy_arg_read_once(
    monkeypatch: pytest.MonkeyPatch,
    op: Callable[[_pure.MultiDict[int], _pure.MultiDictProxy[int]], object],
    start: dict[str, int],
    expected: object,
    always_locked: bool,
    ci: bool,
) -> None:
    """A proxy argument's target is read once, before locking it, so a
    concurrent proxy.__init__() can neither make the body read a multidict
    whose lock it does not hold nor make it take that lock out of order."""
    cls = _pure.CIMultiDict if ci else _pure.MultiDict
    proxy_cls = _pure.CIMultiDictProxy if ci else _pure.MultiDictProxy
    x = cls(a=1)
    y = cls(c=3)
    proxy = proxy_cls(x)
    lock = _RetargetOnAcquire(proxy, y)
    monkeypatch.setattr(x, "_lock", lock)
    y_lock = _RetargetOnAcquire(proxy, y)
    monkeypatch.setattr(y, "_lock", y_lock)

    assert op(cls(start), proxy) == expected
    assert bool(lock.acquired) is (always_locked or _pure._FREE_THREADED)
    assert not y_lock.acquired


@pytest.mark.parametrize(
    "op",
    [operator.and_, operator.or_, operator.sub, operator.xor, KeysView.isdisjoint],
    ids=["and", "or", "sub", "xor", "isdisjoint"],
)
def test_keys_view_op_with_proxy_iterates_like_the_proxy(
    any_multidict_class: type[MultiDict[int]],
    any_multidict_proxy_class: type[MultiDictProxy[int]],
    op: Callable[[KeysView[str], Iterable[str]], object],
) -> None:
    class HiddenIter(any_multidict_class):  # type: ignore[valid-type,misc]
        def __iter__(self) -> Iterator[str]:
            return iter(())

    target = HiddenIter(a=1)
    proxy = any_multidict_proxy_class(target)
    keys = any_multidict_class(a=1, b=2).keys()
    assert list(target) == []
    assert list(proxy) == ["a"]
    assert op(keys, proxy) == op(keys, ["a"])


def test_pure_python_eq_proxy_dispatches_to_target() -> None:
    class AlwaysEqual(_pure.MultiDict[int]):
        def __eq__(self, other: object) -> bool:
            return True

    assert _pure.MultiDict(a=1) == _pure.MultiDictProxy(AlwaysEqual(b=2))


def test_pure_python_keys_view_op_holds_proxy_target_lock() -> None:
    held = []

    class CustomKeys(_pure.MultiDict[int]):
        def keys(self) -> Iterator[str]:  # type: ignore[override]
            keys = super().keys()
            held.append(self._lock._is_owned())  # type: ignore[attr-defined]
            yield from keys

    proxy = _pure.MultiDictProxy(CustomKeys(a=1))
    assert _pure.MultiDict(a=1, b=2).keys() & proxy == {"a"}
    assert held == [_pure._FREE_THREADED]

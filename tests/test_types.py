import functools
import gc
import operator
import sys
import sysconfig
import types
import weakref
from collections.abc import Callable

import pytest

import multidict
from multidict import MultiDict, MultiDictProxy

FREETHREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


def test_proxies(multidict_module: types.ModuleType) -> None:
    assert issubclass(
        multidict_module.CIMultiDictProxy,
        multidict_module.MultiDictProxy,
    )


def test_dicts(multidict_module: types.ModuleType) -> None:
    assert issubclass(multidict_module.CIMultiDict, multidict_module.MultiDict)


def test_proxy_not_inherited_from_dict(multidict_module: types.ModuleType) -> None:
    assert not issubclass(multidict_module.MultiDictProxy, multidict_module.MultiDict)


def test_dict_not_inherited_from_proxy(multidict_module: types.ModuleType) -> None:
    assert not issubclass(multidict_module.MultiDict, multidict_module.MultiDictProxy)


def test_multidict_proxy_copy_type(multidict_module: types.ModuleType) -> None:
    d = multidict_module.MultiDict(key="val")
    p = multidict_module.MultiDictProxy(d)
    assert isinstance(p.copy(), multidict_module.MultiDict)


def test_cimultidict_proxy_copy_type(multidict_module: types.ModuleType) -> None:
    d = multidict_module.CIMultiDict(key="val")
    p = multidict_module.CIMultiDictProxy(d)
    assert isinstance(p.copy(), multidict_module.CIMultiDict)


def test_multidict_proxy_copy_keeps_case_insensitivity(
    multidict_module: types.ModuleType,
) -> None:
    d = multidict_module.CIMultiDict(key="val")
    copied = multidict_module.MultiDictProxy(d).copy()
    assert type(copied) is multidict_module.CIMultiDict
    assert copied["KEY"] == "val"


@pytest.mark.parametrize("name", ("MultiDict", "CIMultiDict"))
def test_proxy_copy_keeps_subclass(
    multidict_module: types.ModuleType, name: str
) -> None:
    cls = type("Sub", (getattr(multidict_module, name),), {})
    proxy = getattr(multidict_module, f"{name}Proxy")(cls(key="val"))
    copied = proxy.copy()
    assert type(copied) is cls
    assert copied == {"key": "val"}


@pytest.mark.parametrize("name", ("MultiDict", "CIMultiDict"))
def test_copy_does_not_call_subclass_init(
    multidict_module: types.ModuleType, name: str
) -> None:
    base = getattr(multidict_module, name)

    class Sub(base):  # type: ignore[misc,valid-type]
        def __init__(self) -> None:
            super().__init__()

    d = Sub()
    d.add("key", "val")
    for copied in (d.copy(), getattr(multidict_module, f"{name}Proxy")(d).copy()):
        assert type(copied) is Sub
        assert copied == {"key": "val"}


@pytest.mark.parametrize("name", ("MultiDict", "CIMultiDict"))
def test_copy_does_not_call_subclass_new(
    multidict_module: types.ModuleType, name: str
) -> None:
    base = getattr(multidict_module, name)

    class Sub(base):  # type: ignore[misc,valid-type]
        def __new__(cls, items: dict[str, str]) -> "Sub":
            return super().__new__(cls)  # type: ignore[no-any-return]

    d = Sub({"key": "val"})
    for copied in (d.copy(), getattr(multidict_module, f"{name}Proxy")(d).copy()):
        assert type(copied) is Sub
        assert copied == {"key": "val"}


def test_create_multidict_proxy_from_nonmultidict(
    multidict_module: types.ModuleType,
) -> None:
    with pytest.raises(TypeError):
        multidict_module.MultiDictProxy({})


def test_create_multidict_proxy_from_cimultidict(
    multidict_module: types.ModuleType,
) -> None:
    d = multidict_module.CIMultiDict(key="val")
    p = multidict_module.MultiDictProxy(d)
    assert p == d


def test_create_multidict_proxy_from_multidict_proxy_from_mdict(
    multidict_module: types.ModuleType,
) -> None:
    d = multidict_module.MultiDict(key="val")
    p = multidict_module.MultiDictProxy(d)
    assert p == d
    p2 = multidict_module.MultiDictProxy(p)
    assert p2 == p


def test_create_cimultidict_proxy_from_cimultidict_proxy_from_ci(
    multidict_module: types.ModuleType,
) -> None:
    d = multidict_module.CIMultiDict(key="val")
    p = multidict_module.CIMultiDictProxy(d)
    assert p == d
    p2 = multidict_module.CIMultiDictProxy(p)
    assert p2 == p


@pytest.mark.skipif(
    FREETHREADED,
    reason="getrefcount is not meaningful under the free-threaded build",
)
@pytest.mark.c_extension
@pytest.mark.parametrize(
    ("dict_class_name", "proxy_class_name"),
    (("MultiDict", "MultiDictProxy"), ("CIMultiDict", "CIMultiDictProxy")),
)
def test_proxy_reinitialization_releases_old_target(
    multidict_module: types.ModuleType,
    dict_class_name: str,
    proxy_class_name: str,
) -> None:
    dict_class = getattr(multidict_module, dict_class_name)
    proxy_class = getattr(multidict_module, proxy_class_name)
    original = dict_class()
    replacement = dict_class()
    proxy = proxy_class(original)
    original_refcount = sys.getrefcount(original)

    proxy.__init__(replacement)

    assert sys.getrefcount(original) == original_refcount - 1


@pytest.mark.parametrize(
    "operation",
    (
        lambda proxy, other: proxy == other,
        lambda proxy, other: other == proxy,
        lambda proxy, other: proxy == dict(other),
        lambda proxy, other: repr(proxy),
    ),
    ids=("proxy-eq", "reflected-eq", "eq-mapping", "repr"),
)
def test_proxy_reinitialized_by_value_keeps_old_target_alive(
    multidict_module: types.ModuleType,
    operation: Callable[[object, object], object],
) -> None:
    class Target(multidict_module.MultiDict):  # type: ignore[name-defined,misc]
        pass

    alive: list[bool] = []

    class Value:
        __hash__ = None  # type: ignore[assignment]

        def __eq__(self, other: object) -> bool:
            proxy.__init__(multidict_module.MultiDict())
            alive.append(ref() is not None)
            return True

        def __repr__(self) -> str:
            proxy.__init__(multidict_module.MultiDict())
            alive.append(ref() is not None)
            return "value"

    target = Target(a=Value(), b=1)
    ref = weakref.ref(target)
    proxy = multidict_module.MultiDictProxy(target)
    del target

    operation(proxy, multidict_module.MultiDict(a=0, b=1))

    assert alive == [True]
    gc.collect()
    assert ref() is None


def test_proxy_reinitialized_by_key_hash_keeps_old_target_alive(
    multidict_module: types.ModuleType,
) -> None:
    alive: list[bool] = []

    class Key(str):
        def __hash__(self) -> int:
            proxy.__init__(multidict_module.MultiDict())
            alive.append(ref() is not None)
            return str.__hash__(self)

    target = multidict_module.MultiDict([(Key("a"), 1)])
    ref = weakref.ref(target)
    proxy = multidict_module.MultiDictProxy(target)
    del target

    result = proxy.to_dict()
    # PyPy can hash the key more than once while storing it, and again in
    # the comparison below, when the old target may already be collected.
    assert alive
    assert all(alive)
    assert result == {"a": [1]}
    gc.collect()
    assert ref() is None


class _Key(str):
    pass


@pytest.mark.c_extension
@pytest.mark.parametrize(
    ("name", "args", "expected", "returns_holder"),
    (
        ("keys", (), ["a", "b"], True),
        ("items", (), [("a", 1), ("b", 2)], True),
        ("values", (), [1, 2], True),
        ("__iter__", (), ["a", "b"], True),
        ("copy", (), ["a", "b"], False),
        # A str subclass makes getall() release a new identity afterwards.
        ("getall", (_Key("a"),), [1], False),
    ),
)
def test_proxy_reinitialized_by_gc_finalizer_keeps_old_target_alive(
    name: str, args: tuple[object, ...], expected: list[object], returns_holder: bool
) -> None:
    # The pure-Python proxy collects before it reads its target at all.
    multidict_module = pytest.importorskip("multidict._multidict")

    class Target(multidict_module.MultiDict):  # type: ignore[name-defined,misc]
        pass

    alive: list[bool] = []

    class Trigger:
        def __init__(self) -> None:
            self.cycle = self

        def __del__(self) -> None:
            proxy.__init__(multidict_module.MultiDict())
            alive.append(ref() is not None)

    target = Target(a=1, b=2)
    ref = weakref.ref(target)
    proxy = multidict_module.MultiDictProxy(target)
    del target
    method = getattr(multidict_module.MultiDictProxy, name)
    # Keep the object pools empty so that the call itself allocates.
    other = multidict_module.MultiDictProxy(multidict_module.MultiDict(a=0))
    hold = [method(other, *args) for _ in range(300)]
    # Both steps run from C: a traced call from Python would allocate, a
    # bound method or a coverage record, and collect too early.
    steps = (
        functools.partial(gc.set_threshold, 1),
        functools.partial(method, proxy, *args),
    )

    threshold = gc.get_threshold()
    gc.collect()
    Trigger()
    try:
        _, result = map(operator.call, steps)
    finally:
        gc.set_threshold(*threshold)
    gc.collect()

    assert list(result) == expected
    # Only 3.11 collects inside an allocation; later versions run the
    # finalizer after the call, when only a view or iterator holds the target.
    assert alive == [returns_holder or sys.version_info < (3, 12)]
    del hold


def test_create_cimultidict_proxy_from_nonmultidict(
    multidict_module: types.ModuleType,
) -> None:
    with pytest.raises(
        TypeError,
        match=(
            "ctor requires CIMultiDict or CIMultiDictProxy instance, not <class 'dict'>"
        ),
    ):
        multidict_module.CIMultiDictProxy({})


def test_create_ci_multidict_proxy_from_multidict(
    multidict_module: types.ModuleType,
) -> None:
    d = multidict_module.MultiDict(key="val")
    with pytest.raises(
        TypeError,
        match=(
            "ctor requires CIMultiDict or CIMultiDictProxy instance, "
            "not <class 'multidict._multidict.*.MultiDict'>"
        ),
    ):
        multidict_module.CIMultiDictProxy(d)


@pytest.mark.parametrize(
    ("dict_class_name", "proxy_class_name"),
    (("MultiDict", "MultiDictProxy"), ("CIMultiDict", "CIMultiDictProxy")),
)
def test_reinit_multidict_proxy_missing_arg(
    multidict_module: types.ModuleType,
    dict_class_name: str,
    proxy_class_name: str,
) -> None:
    d = getattr(multidict_module, dict_class_name)(key="val")
    proxy = getattr(multidict_module, proxy_class_name)(d)
    with pytest.raises(
        TypeError, match=r"missing 1 required positional argument: 'arg'$"
    ):
        proxy.__init__()
    assert proxy == d


@pytest.mark.parametrize("proxy_class_name", ("MultiDictProxy", "CIMultiDictProxy"))
def test_create_multidict_proxy_missing_arg(
    multidict_module: types.ModuleType,
    proxy_class_name: str,
) -> None:
    proxy_class = getattr(multidict_module, proxy_class_name)
    with pytest.raises(TypeError, match="missing 1 required positional argument"):
        proxy_class()


@pytest.mark.parametrize("proxy_class_name", ("MultiDictProxy", "CIMultiDictProxy"))
def test_create_multidict_proxy_too_many_args(
    multidict_module: types.ModuleType,
    proxy_class_name: str,
) -> None:
    proxy_class = getattr(multidict_module, proxy_class_name)
    dict_class_name = proxy_class_name.replace("Proxy", "")
    d = getattr(multidict_module, dict_class_name)(key="val")
    with pytest.raises(TypeError, match="positional argument"):
        proxy_class(d, d)


@pytest.mark.parametrize("proxy_class_name", ("MultiDictProxy", "CIMultiDictProxy"))
def test_new_multidict_proxy_requires_target(
    multidict_module: types.ModuleType,
    proxy_class_name: str,
) -> None:
    """``__new__()`` without ``__init__()`` must not leave a proxy with
    nothing to forward to."""
    proxy_class = getattr(multidict_module, proxy_class_name)
    with pytest.raises(TypeError, match="missing 1 required positional argument"):
        proxy_class.__new__(proxy_class)
    with pytest.raises(TypeError, match="ctor requires"):
        proxy_class.__new__(proxy_class, {})


def test_new_cimultidict_proxy_rejects_multidict(
    multidict_module: types.ModuleType,
) -> None:
    proxy_class = multidict_module.CIMultiDictProxy
    with pytest.raises(TypeError, match="ctor requires CIMultiDict"):
        proxy_class.__new__(proxy_class, multidict_module.MultiDict())


@pytest.mark.parametrize(
    ("dict_class_name", "proxy_class_name"),
    (("MultiDict", "MultiDictProxy"), ("CIMultiDict", "CIMultiDictProxy")),
)
def test_new_multidict_proxy_without_init(
    multidict_module: types.ModuleType,
    dict_class_name: str,
    proxy_class_name: str,
) -> None:
    d = getattr(multidict_module, dict_class_name)([("k", "1"), ("k", "2")])
    proxy_class = getattr(multidict_module, proxy_class_name)

    class Sub(proxy_class):  # type: ignore[valid-type, misc]
        def __init__(self, arg: object) -> None:
            pass

    for proxy in (
        proxy_class.__new__(proxy_class, d),
        proxy_class.__new__(proxy_class, proxy_class(d)),
        Sub(d),
    ):
        assert len(proxy) == 2
        assert proxy.get("k") == "1"
        assert proxy.getone("k") == "1"
        assert proxy["k"] == "1"
        assert list(proxy) == list(d)
        assert list(proxy.items()) == [("k", "1"), ("k", "2")]
        assert "k" in proxy
        assert "missing" not in proxy


@pytest.mark.parametrize(
    "override_init",
    (
        pytest.param(False, id="inherited-init"),
        pytest.param(True, id="noop-init"),
    ),
)
def test_multidict_proxy_subclass_empty_kwargs(
    any_multidict_class: type[MultiDict[str]],
    any_multidict_proxy_class: type[MultiDictProxy[str]],
    override_init: bool,
) -> None:
    class Sub(any_multidict_proxy_class):  # type: ignore[valid-type, misc]
        if override_init:

            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

    d = any_multidict_class([("k", "1"), ("k", "2")])
    proxy = Sub(d, **{})
    assert list(proxy.items()) == [("k", "1"), ("k", "2")]


def test_multidict_proxy_subclass_converts_arg_in_init(
    any_multidict_class: type[MultiDict[str]],
    any_multidict_proxy_class: type[MultiDictProxy[str]],
) -> None:
    class Sub(any_multidict_proxy_class):  # type: ignore[valid-type, misc]
        def __init__(self, items: list[tuple[str, str]]) -> None:
            super().__init__(any_multidict_class(items))

    proxy = Sub([("k", "1"), ("k", "2")])
    assert list(proxy.items()) == [("k", "1"), ("k", "2")]
    assert type(proxy.copy()) is any_multidict_class


@pytest.mark.parametrize(
    ("args", "kwargs"),
    (
        pytest.param((), {}, id="no-args"),
        pytest.param(({},), {}, id="not-a-multidict"),
        pytest.param((), {"arg": None}, id="kwarg"),
    ),
)
def test_multidict_proxy_subclass_skips_super_init(
    any_multidict_class: type[MultiDict[str]],
    any_multidict_proxy_class: type[MultiDictProxy[str]],
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> None:
    """A subclass whose __init__() never sets a target gets an empty one."""

    class Sub(any_multidict_proxy_class):  # type: ignore[valid-type, misc]
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

    proxy = Sub(*args, **kwargs)
    assert len(proxy) == 0
    assert "k" not in proxy
    assert proxy.get("k") is None
    assert type(proxy.copy()) is any_multidict_class


@pytest.mark.c_extension
@pytest.mark.parametrize("proxy_class_name", ("MultiDictProxy", "CIMultiDictProxy"))
def test_create_multidict_proxy_rejects_kwargs(proxy_class_name: str) -> None:
    # Unlike the pure-Python implementation, the C extension's
    # constructor does not accept its single argument by keyword.
    proxy_class = getattr(multidict, proxy_class_name)
    dict_class_name = proxy_class_name.replace("Proxy", "")
    d = getattr(multidict, dict_class_name)(key="val")
    with pytest.raises(TypeError, match="keyword arguments"):
        proxy_class(arg=d)


def test_generic_alias(multidict_module: types.ModuleType) -> None:
    assert multidict_module.MultiDict[int] == types.GenericAlias(
        multidict_module.MultiDict, (int,)
    )
    assert multidict_module.MultiDictProxy[int] == types.GenericAlias(
        multidict_module.MultiDictProxy, (int,)
    )
    assert multidict_module.CIMultiDict[int] == types.GenericAlias(
        multidict_module.CIMultiDict, (int,)
    )
    assert multidict_module.CIMultiDictProxy[int] == types.GenericAlias(
        multidict_module.CIMultiDictProxy, (int,)
    )


@pytest.mark.c_extension
@pytest.mark.parametrize(
    ("base", "derived"),
    [("MultiDict", "CIMultiDict"), ("MultiDictProxy", "CIMultiDictProxy")],
)
def test_ci_methods_bound_to_own_type(base: str, derived: str) -> None:
    # CPython specializes a method call on descr.__objclass__ being the
    # exact type of self; an inherited descriptor deopts every call.
    c_ext = pytest.importorskip("multidict._multidict")
    base_cls = getattr(c_ext, base)
    derived_cls = getattr(c_ext, derived)
    methods = [
        name
        for name, member in vars(base_cls).items()
        if isinstance(member, types.MethodDescriptorType)
    ]
    assert methods
    for name in methods:
        assert vars(derived_cls)[name].__objclass__ is derived_cls

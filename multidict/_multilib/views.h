#ifndef _MULTIDICT_VIEWS_H
#define _MULTIDICT_VIEWS_H

#ifdef __cplusplus
extern "C" {
#endif

#include "debug.h"
#include "dict.h"
#include "hashtable.h"
#include "repr.h"
#include "state.h"
#include "unpack.h"

typedef struct {
    PyObject_HEAD
    MultiDictObject* md;
} _Multidict_ViewObject;

/********** Base **********/

/* A pooled shell keeps the GC preheader it was allocated with, which
   PyObject_GC_UnTrack() left in the untracked state, so only the object
   header has to be put back the way PyObject_GC_New() leaves it. */
static _Multidict_ViewObject*
_multidict_view_alloc(MultiDictObject* md, PyTypeObject* tp)
{
    _Multidict_ViewObject* mv = pool_pop(&md->state->view_pool);
    if (mv == NULL) {
        return PyObject_GC_New(_Multidict_ViewObject, tp);
    }
    /* PyObject_Init() rather than setting the two fields by hand: it
       also does the refcount-total bookkeeping a debug interpreter
       expects of a newly live object. */
    PyObject_Init((PyObject*)mv, tp);
    return mv;
}

/* Out of line: GCC otherwise copies it into all seven view getters. */
NOINLINE static PyObject*
_multidict_view_new(MultiDictObject* md, PyTypeObject* tp)
{
    _Multidict_ViewObject* mv = _multidict_view_alloc(md, tp);
    if (UNLIKELY(mv == NULL)) {
        return NULL;
    }
    mv->md = (MultiDictObject*)Py_NewRef(md);
    PyObject_GC_Track(mv);
    return (PyObject*)mv;
}

static void
multidict_view_tp_dealloc(_Multidict_ViewObject* self)
{
    PyTypeObject* tp = Py_TYPE(self);
    PyObject_GC_UnTrack(self);
    /* The pool is reached through md, so a view the GC already cleared
       cannot be pooled; that only happens to one caught in a cycle. */
    MultiDictObject* md = self->md;
    bool pooled = md != NULL && pool_push(&md->state->view_pool, self);
    Py_XDECREF(md);
    if (!pooled) {
        tp->tp_free(self);
    }
    Py_DECREF(tp);
}

static int
multidict_view_tp_traverse(_Multidict_ViewObject* self, visitproc visit,
                           void* arg)
{
    Py_VISIT(Py_TYPE(self));
    Py_VISIT(self->md);
    return 0;
}

static int
multidict_view_tp_clear(_Multidict_ViewObject* self)
{
    Py_CLEAR(self->md);
    return 0;
}

static Py_ssize_t
multidict_view_sq_length(_Multidict_ViewObject* self)
{
    return md_len(self->md);
}

/* Whether every item of `items` is in `container`: a bool, or NULL. */
static PyObject*
_view_all_in(PyObject* items, PyObject* container)
{
    PyObject* iter = PyObject_GetIter(items);
    if (UNLIKELY(iter == NULL)) {
        return NULL;
    }
    PyObject* item = NULL;
    int st;
    while ((st = PyIter_NextItem(iter, &item)) > 0) {
        int tmp = PySequence_Contains(container, item);
        Py_DECREF(item);
        if (tmp <= 0) {
            Py_DECREF(iter);
            if (UNLIKELY(tmp < 0)) {
                return NULL;
            }
            Py_RETURN_FALSE;
        }
    }
    Py_DECREF(iter);
    if (UNLIKELY(st < 0)) {
        return NULL;
    }
    Py_RETURN_TRUE;
}

static PyObject*
multidict_view_richcompare(_Multidict_ViewObject* self, PyObject* other,
                           int op)
{
    // Like collections.abc.Set, which the pure-Python views inherit from,
    // only compare with a set: a list or a tuple holding the same keys is
    // not equal to the view. Sets and views skip the isinstance() check.
    mod_state* state = self->md->state;
    if (!PyAnySet_Check(other) && !PyDictViewSet_Check(other) &&
        !Py_IS_TYPE(other, state->KeysViewType) &&
        !Py_IS_TYPE(other, state->ItemsViewType)) {
        int is_set = PyObject_IsInstance(other, state->set_abc);
        if (UNLIKELY(is_set < 0)) {
            return NULL;
        }
        if (!is_set) {
            Py_RETURN_NOTIMPLEMENTED;
        }
    }
    // a keys view is shorter than its multidict when keys repeat
    Py_ssize_t self_size = PyObject_Length((PyObject*)self);
    if (UNLIKELY(self_size < 0)) {
        return NULL;
    }
    Py_ssize_t size = PyObject_Length(other);
    if (UNLIKELY(size < 0)) {
        if (!PyErr_ExceptionMatches(PyExc_TypeError)) {
            return NULL;  // propagate MemoryError / KeyboardInterrupt / etc.
        }
        PyErr_Clear();
        Py_RETURN_NOTIMPLEMENTED;
    }
    // The sizes rule most answers out; the rest is a subset test.
    bool sizes_fit;
    PyObject* subset = (PyObject*)self;
    PyObject* superset = other;
    switch (op) {
        case Py_LT:
            sizes_fit = self_size < size;
            break;
        case Py_LE:
            sizes_fit = self_size <= size;
            break;
        case Py_EQ:
        case Py_NE:
            sizes_fit = self_size == size;
            break;
        case Py_GT:
            sizes_fit = self_size > size;
            subset = other;
            superset = (PyObject*)self;
            break;
        case Py_GE:
            sizes_fit = self_size >= size;
            subset = other;
            superset = (PyObject*)self;
            break;
        default:
            Py_UNREACHABLE();
    }
    if (!sizes_fit) {
        return PyBool_FromLong(op == Py_NE);
    }
    PyObject* ret = _view_all_in(subset, superset);
    if (ret != NULL && op == Py_NE) {
        bool equal = Py_IsTrue(ret);
        Py_DECREF(ret);
        return PyBool_FromLong(!equal);
    }
    return ret;
}

/* The answer of a set operator to an operand it cannot iterate over. */
static int
_view_is_iterable(PyObject* other)
{
    PyTypeObject* tp = Py_TYPE(other);
    return tp->tp_iter != NULL
           || (tp->tp_as_sequence != NULL
               && tp->tp_as_sequence->sq_item != NULL);
}

static PyObject*
_type_error_to_notimplemented(void)
{
    if (PyErr_ExceptionMatches(PyExc_TypeError)) {
        PyErr_Clear();
        Py_RETURN_NOTIMPLEMENTED;
    }
    return NULL;
}

/* The set operators below are COLD on purpose. Compiled for size, they
   leave GCC's inlining budget to the lookups and iterators: as plain
   functions they cost FT builds 3% on `del d[key]` and on items iteration
   (#1669). */

/* `reflected` tells the view is the right operand. */
typedef PyObject* (*view_binop)(_Multidict_ViewObject* self, PyObject* other,
                                bool reflected);

/* Runs `op` for whichever operand is an items view (`items`) or a keys
   view, under its multidict's critical section if `lock`. */
COLD static PyObject*
_view_binop(PyObject* lft, PyObject* rht, bool items, bool lock, view_binop op)
{
    mod_state* state;
    int tmp = get_mod_state_by_def_checked(lft, &state);
    if (UNLIKELY(tmp < 0)) {
        return NULL;
    } else if (tmp == 0) {
        tmp = get_mod_state_by_def_checked(rht, &state);
        if (UNLIKELY(tmp < 0)) {
            return NULL;
        } else if (tmp == 0) {
            Py_RETURN_NOTIMPLEMENTED;
        }
    }
    assert(state != NULL);
    PyTypeObject* tp = items ? state->ItemsViewType : state->KeysViewType;
    _Multidict_ViewObject* self;
    PyObject* other;
    bool reflected;
    if (Py_IS_TYPE(lft, tp)) {
        self = (_Multidict_ViewObject*)lft;
        other = rht;
        reflected = false;
    } else if (Py_IS_TYPE(rht, tp)) {
        self = (_Multidict_ViewObject*)rht;
        other = lft;
        reflected = true;
    } else {
        Py_RETURN_NOTIMPLEMENTED;
    }
    if (!lock) {
        return op(self, other, reflected);
    }
    PyObject* ret;
    Py_BEGIN_CRITICAL_SECTION(self->md);
    ret = op(self, other, reflected);
    Py_END_CRITICAL_SECTION();
    return ret;
}

// Not locked: the operators it is built from take the lock themselves.
COLD static PyObject*
_view_xor(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    (void)reflected;  // symmetric
    PyObject* ret = NULL;
    PyObject* tmp1 = NULL;
    PyObject* tmp2 = NULL;
    if (!_view_is_iterable(other)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject* rht = PySet_New(other);
    if (UNLIKELY(rht == NULL)) {
        return NULL;
    }
    tmp1 = PyNumber_Subtract((PyObject*)self, rht);
    if (UNLIKELY(tmp1 == NULL)) {
        goto done;
    }
    tmp2 = PyNumber_Subtract(rht, (PyObject*)self);
    if (UNLIKELY(tmp2 == NULL)) {
        goto done;
    }
    ret = PyNumber_InPlaceOr(tmp1, tmp2);
done:
    Py_XDECREF(tmp1);
    Py_XDECREF(tmp2);
    Py_DECREF(rht);
    return ret;
}

/********** Items **********/

static PyObject*
multidict_itemsview_new(MultiDictObject* md)
{
    return _multidict_view_new(md, md->state->ItemsViewType);
}

static PyObject*
multidict_itemsview_tp_iter(_Multidict_ViewObject* self)
{
    return multidict_items_iter_new(self->md, 0);
}

static PyObject*
multidict_itemsview_tp_repr(_Multidict_ViewObject* self)
{
    return md_repr(self->md, (PyObject*)self, true, true);
}

static int
_multidict_itemsview_parse_item(_Multidict_ViewObject* self, PyObject* arg,
                                PyObject** pidentity, PyObject** pkey,
                                PyObject** pvalue)
{
    assert(pidentity != NULL);
    if (!PyTuple_Check(arg)) {
        return 0;
    }

    Py_ssize_t size = PyTuple_Size(arg);
    if (size != 2) {
        return 0;
    }

    PyObject* key = Py_NewRef(PyTuple_GET_ITEM(arg, 0));

    if (pkey != NULL) {
        *pkey = Py_NewRef(key);
    }
    if (pvalue != NULL) {
        *pvalue = Py_NewRef(PyTuple_GET_ITEM(arg, 1));
    }

    *pidentity = md_calc_identity(self->md, key);
    Py_DECREF(key);
    if (UNLIKELY(*pidentity == NULL)) {
        if (pkey != NULL) {
            Py_CLEAR(*pkey);
        }
        if (pvalue != NULL) {
            Py_CLEAR(*pvalue);
        }
        if (PyErr_ExceptionMatches(PyExc_TypeError)) {
            PyErr_Clear();
            return 0;
        } else {
            return -1;
        }
    }
    return 1;
}

static int
_set_add(PyObject* set, PyObject* key, PyObject* value)
{
    PyObject* tpl = PyTuple_Pack(2, key, value);
    if (UNLIKELY(tpl == NULL)) {
        return -1;
    }
    int tmp = PySet_Add(set, tpl);
    Py_DECREF(tpl);
    return tmp;
}

static int
_multidict_collect_visit(void* user_data, PyObject* identity, Py_hash_t hash,
                         PyObject* key, PyObject* value)
{
    (void)identity;
    (void)hash;
    PyObject* item;
    if (key != NULL) {
        item = PyTuple_Pack(2, key, value);
        if (UNLIKELY(item == NULL)) {
            return -1;
        }
    } else {
        item = Py_NewRef(value);
    }
    int tmp = PyList_Append((PyObject*)user_data, item);
    Py_DECREF(item);
    return tmp < 0 ? -1 : 1;
}

/* Collect every (key, value) pair matching `identity` into a fresh list,
   so that callers can run a custom __eq__ against it after the walk.

   `with_keys` selects values (false) or (key, value) tuples (true). */
static PyObject*
_multidict_collect_matches(MultiDictObject* md, PyObject* identity,
                           bool with_keys)
{
    PyObject* ret = PyList_New(0);
    if (UNLIKELY(ret == NULL)) {
        return NULL;
    }
    if (UNLIKELY(
            md_walk(md, identity, with_keys, _multidict_collect_visit, ret) <
            0)) {
        Py_DECREF(ret);
        return NULL;
    }
    return ret;
}

/* Whether md has `value` under `identity`: 1, 0, or -1 on error.

   The matches are materialized before PyObject_RichCompareBool() runs: a
   custom __eq__ on `value` could re-enter and mutate md mid-walk. */
COLD static int
_itemsview_has(MultiDictObject* md, PyObject* identity, PyObject* value)
{
    PyObject* matches = _multidict_collect_matches(md, identity, false);
    if (UNLIKELY(matches == NULL)) {
        return -1;
    }
    int ret = 0;
    Py_ssize_t n = PyList_GET_SIZE(matches);
    for (Py_ssize_t i = 0; i < n && ret == 0; i++) {
        ret = PyObject_RichCompareBool(
            PyList_GET_ITEM(matches, i), value, Py_EQ);
    }
    Py_DECREF(matches);
    return ret;
}

/* `view & other` answers with the view's pairs, `other & view` with
   other's items, as dict views do. */
COLD static PyObject*
_itemsview_and(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    PyObject* identity = NULL;
    PyObject* value = NULL;
    PyObject* arg = NULL;
    PyObject* ret = NULL;
    PyObject* matches = NULL;
    int st;

    if (!_view_is_iterable(other)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject* iter = PyObject_GetIter(other);
    if (UNLIKELY(iter == NULL)) {
        return NULL;
    }
    ret = PySet_New(NULL);
    if (UNLIKELY(ret == NULL)) {
        goto fail;
    }
    while ((st = PyIter_NextItem(iter, &arg)) > 0) {
        int tmp = _multidict_itemsview_parse_item(
            self, arg, &identity, NULL, &value);
        if (UNLIKELY(tmp < 0)) {
            goto fail;
        } else if (tmp == 0) {
            Py_DECREF(arg);
            continue;
        }

        // See _itemsview_has() on why the matches are materialized.
        matches = _multidict_collect_matches(self->md, identity, !reflected);
        if (UNLIKELY(matches == NULL)) {
            goto fail;
        }

        Py_ssize_t n = PyList_GET_SIZE(matches);
        for (Py_ssize_t i = 0; i < n; i++) {
            PyObject* match = PyList_GET_ITEM(matches, i);  // borrowed
            PyObject* value2 = reflected ? match : PyTuple_GET_ITEM(match, 1);
            tmp = PyObject_RichCompareBool(value2, value, Py_EQ);
            if (UNLIKELY(tmp < 0)) {
                goto fail;
            }
            if (tmp == 0) {
                continue;
            }
            if (reflected) {
                if (UNLIKELY(PySet_Add(ret, arg) < 0)) {
                    goto fail;
                }
                break;
            }
            PyObject* key2 = PyTuple_GET_ITEM(match, 0);
            if (UNLIKELY(_set_add(ret, key2, value2) < 0)) {
                goto fail;
            }
        }
        Py_CLEAR(matches);
        Py_DECREF(arg);
        Py_CLEAR(identity);
        Py_CLEAR(value);
    }
    if (UNLIKELY(st < 0)) {
        goto fail;
    }
    Py_DECREF(iter);
    return ret;
fail:
    Py_CLEAR(matches);
    Py_CLEAR(arg);
    Py_CLEAR(identity);
    Py_CLEAR(value);
    Py_CLEAR(iter);
    Py_CLEAR(ret);
    return NULL;
}

static PyObject*
multidict_itemsview_nb_and(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, true, true, _itemsview_and);
}

/* `|`, `-` and `^` compare as dict views do: the left operand's items go
   into an index, so their __eq__() runs first, and the right operand's are
   looked up in it, by hash. The result gets the left operand's items before
   the right operand's, as a set built from the left operand does. */
typedef struct _itemsview_setop {
    PyObject* index;  // (identity, value) -> the left operand's item
    PyObject* extra;  // the first item's address -> more under its lookup
    PyObject* ret;
    PyObject* matched;    // for `^`, which takes the right operand as a set
    PyObject* unmatched;  // for `^`: what joins ret after the index's rest
    bool pop;             // a found item leaves the index: `-` and `^`
    bool add_unmatched;   // an item not found joins ret: `|` and `^`
} itemsview_setop_t;

static int
_itemsview_index_add(itemsview_setop_t* st, PyObject* identity,
                     PyObject* value, PyObject* item)
{
    PyObject* lookup = PyTuple_Pack(2, identity, value);
    if (UNLIKELY(lookup == NULL)) {
        return -1;
    }
    PyObject* first;
    int tmp = PyDict_SetDefaultRef(st->index, lookup, item, &first);
    Py_DECREF(lookup);
    if (tmp > 0 && first != item && st->pop) {
        if (st->extra == NULL) {
            st->extra = PyDict_New();
        }
        PyObject* addr = PyLong_FromVoidPtr(first);
        PyObject* items = NULL;
        if (UNLIKELY(st->extra == NULL || addr == NULL) ||
            UNLIKELY(PyDict_SetDefaultRef(st->extra, addr, Py_None, &items) <
                     0)) {
            tmp = -1;
        } else if (items == Py_None) {
            Py_DECREF(items);
            items = PyList_New(0);
            if (UNLIKELY(items == NULL) ||
                UNLIKELY(PyDict_SetItem(st->extra, addr, items) < 0)) {
                tmp = -1;
            }
        }
        if (tmp >= 0) {
            tmp = PyList_Append(items, item);
        }
        Py_XDECREF(items);
        Py_XDECREF(addr);
    }
    Py_XDECREF(first);
    if (tmp >= 0 && !st->pop) {
        tmp = PySet_Add(st->ret, item);  // nothing leaves the index of `|`
    }
    return tmp < 0 ? -1 : 0;
}

static int
_itemsview_add_unmatched(itemsview_setop_t* st, PyObject* item)
{
    if (st->unmatched != NULL) {
        return PyList_Append(st->unmatched, item);
    }
    return PySet_Add(st->ret, item);
}

/* PyDict_Pop() of pythoncapi_compat clears a KeyError raised by __eq__(). */
static int
_itemsview_pop(PyObject* dict, PyObject* key, PyObject** result)
{
#if PY_VERSION_HEX >= 0x030d0000
    return PyDict_Pop(dict, key, result);
#else
    PyObject* value = _PyDict_Pop(dict, key, dict);  // never its own value
    *result = value == dict ? NULL : value;
    if (value == dict) {
        Py_DECREF(value);
        return 0;
    }
    return value == NULL ? -1 : 1;
#endif
}

/* Looks one item of the right operand up; `item` NULL builds the pair from
   `key` and `value` if it has to join the result. */
static int
_itemsview_lookup(itemsview_setop_t* st, PyObject* identity, PyObject* key,
                  PyObject* value, PyObject* item)
{
    PyObject* lookup = PyTuple_Pack(2, identity, value);
    if (UNLIKELY(lookup == NULL)) {
        return -1;
    }
    int found;
    if (st->pop) {
        PyObject* first;
        found = _itemsview_pop(st->index, lookup, &first);
        if (found > 0 && st->extra != NULL) {
            PyObject* addr = PyLong_FromVoidPtr(first);
            if (UNLIKELY(addr == NULL) ||
                UNLIKELY(PyDict_Pop(st->extra, addr, NULL) < 0)) {
                found = -1;
            }
            Py_XDECREF(addr);
        }
        Py_XDECREF(first);
        if (st->unmatched != NULL) {
            if (found > 0) {
                found = PySet_Add(st->matched, lookup) < 0 ? -1 : 1;
            } else if (found == 0) {
                found = PySet_Contains(st->matched, lookup);
            }
        }
    } else {
        found = PyDict_Contains(st->index, lookup);
    }
    Py_DECREF(lookup);
    if (found != 0 || !st->add_unmatched) {
        return found < 0 ? -1 : 0;
    }
    if (item != NULL) {
        return _itemsview_add_unmatched(st, item);
    }
    PyObject* pair = PyTuple_Pack(2, key, value);
    if (UNLIKELY(pair == NULL)) {
        return -1;
    }
    int ret = _itemsview_add_unmatched(st, pair);
    Py_DECREF(pair);
    return ret;
}

static int
_itemsview_index_visit(void* user_data, PyObject* identity, Py_hash_t hash,
                       PyObject* key, PyObject* value)
{
    (void)hash;
    PyObject* pair = PyTuple_Pack(2, key, value);
    if (UNLIKELY(pair == NULL)) {
        return -1;
    }
    int tmp = _itemsview_index_add(
        (itemsview_setop_t*)user_data, identity, value, pair);
    Py_DECREF(pair);
    return tmp < 0 ? -1 : 1;
}

static int
_itemsview_lookup_visit(void* user_data, PyObject* identity, Py_hash_t hash,
                        PyObject* key, PyObject* value)
{
    (void)hash;
    itemsview_setop_t* st = (itemsview_setop_t*)user_data;
    return _itemsview_lookup(st, identity, key, value, NULL) < 0 ? -1 : 1;
}

/* Indexes other's items if `reflected`, else looks them up. An item that is
   not a pair matches nothing. */
static int
_itemsview_setop_other(_Multidict_ViewObject* self, PyObject* iter,
                       itemsview_setop_t* st, bool reflected)
{
    PyObject* identity = NULL;
    PyObject* value = NULL;
    PyObject* arg = NULL;
    int ret;

    while ((ret = PyIter_NextItem(iter, &arg)) > 0) {
        int tmp = _multidict_itemsview_parse_item(
            self, arg, &identity, NULL, &value);
        if (tmp == 0) {
            if (reflected) {
                tmp = PySet_Add(st->ret, arg);
            } else if (st->add_unmatched) {
                tmp = _itemsview_add_unmatched(st, arg);
            }
        } else if (tmp > 0) {
            tmp = reflected
                      ? _itemsview_index_add(st, identity, value, arg)
                      : _itemsview_lookup(st, identity, NULL, value, arg);
            Py_CLEAR(identity);
            Py_CLEAR(value);
        }
        Py_CLEAR(arg);
        if (UNLIKELY(tmp < 0)) {
            return -1;
        }
    }
    return ret;
}

static int
_itemsview_setop_rest(itemsview_setop_t* st)
{
    PyObject* item;
    Py_ssize_t pos = 0;
    while (PyDict_Next(st->index, &pos, NULL, &item)) {
        if (UNLIKELY(PySet_Add(st->ret, item) < 0)) {
            return -1;
        }
    }
    if (st->extra == NULL) {
        return 0;
    }
    pos = 0;
    while (PyDict_Next(st->extra, &pos, NULL, &item)) {
        Py_ssize_t n = PyList_GET_SIZE(item);
        for (Py_ssize_t i = 0; i < n; i++) {
            if (UNLIKELY(PySet_Add(st->ret, PyList_GET_ITEM(item, i)) < 0)) {
                return -1;
            }
        }
    }
    return 0;
}

/* With `reflected`, other is the left operand and the view the right. */
COLD static PyObject*
_itemsview_setop(_Multidict_ViewObject* self, PyObject* other, bool reflected,
                 bool pop, bool add_unmatched)
{
    if (!_view_is_iterable(other)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject* iter = PyObject_GetIter(other);
    if (UNLIKELY(iter == NULL)) {
        return NULL;
    }
    bool xor = pop && add_unmatched;
    itemsview_setop_t st = {PyDict_New(),
                            NULL,
                            PySet_New(NULL),
                            xor? PySet_New(NULL) : NULL,
                            xor? PyList_New(0) : NULL,
                            pop,
                            add_unmatched};
    if (UNLIKELY(st.index == NULL || st.ret == NULL) ||
        UNLIKELY(xor&&(st.matched == NULL || st.unmatched == NULL))) {
        goto fail;
    }
    if (reflected) {
        if (UNLIKELY(_itemsview_setop_other(self, iter, &st, true) < 0)) {
            goto fail;
        }
    } else if (UNLIKELY(
                   md_walk_all(self->md, true, _itemsview_index_visit, &st) <
                   0)) {
        goto fail;
    }
    if (reflected) {
        if (UNLIKELY(md_walk_all(
                         self->md, true, _itemsview_lookup_visit, &st) < 0)) {
            goto fail;
        }
    } else if (UNLIKELY(_itemsview_setop_other(self, iter, &st, false) < 0)) {
        goto fail;
    }
    if (pop && UNLIKELY(_itemsview_setop_rest(&st) < 0)) {
        goto fail;
    }
    if (st.unmatched != NULL) {
        Py_ssize_t n = PyList_GET_SIZE(st.unmatched);
        for (Py_ssize_t i = 0; i < n; i++) {
            if (UNLIKELY(PySet_Add(st.ret, PyList_GET_ITEM(st.unmatched, i)) <
                         0)) {
                goto fail;
            }
        }
    }
    Py_DECREF(iter);
    Py_DECREF(st.index);
    Py_XDECREF(st.extra);
    Py_XDECREF(st.matched);
    Py_XDECREF(st.unmatched);
    return st.ret;
fail:
    Py_DECREF(iter);
    Py_XDECREF(st.index);
    Py_XDECREF(st.extra);
    Py_XDECREF(st.matched);
    Py_XDECREF(st.unmatched);
    Py_XDECREF(st.ret);
    return NULL;
}

static PyObject*
_itemsview_or(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    return _itemsview_setop(self, other, reflected, false, true);
}

static PyObject*
multidict_itemsview_nb_or(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, true, true, _itemsview_or);
}

static PyObject*
_itemsview_sub(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    return _itemsview_setop(self, other, reflected, true, false);
}

static PyObject*
multidict_itemsview_nb_subtract(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, true, true, _itemsview_sub);
}

/* As dict views do, other's items are deduplicated first. */
static PyObject*
_itemsview_xor(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    if (!_view_is_iterable(other)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject* rht = PySet_New(other);
    if (UNLIKELY(rht == NULL)) {
        return NULL;
    }
    PyObject* ret = _itemsview_setop(self, rht, reflected, true, true);
    Py_DECREF(rht);
    return ret;
}

static PyObject*
multidict_itemsview_xor(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, true, true, _itemsview_xor);
}

/* obj[i], read as Python's subscript reads it. */
static PyObject*
_itemsview_item_at(PyObject* obj, long i)
{
    PyObject* index = PyLong_FromLong(i);
    if (UNLIKELY(index == NULL)) {
        return NULL;
    }
    PyObject* ret = PyObject_GetItem(obj, index);
    Py_DECREF(index);
    return ret;
}

COLD static int
_multidict_itemsview_contains_impl(_Multidict_ViewObject* self, PyObject* obj)
{
    PyObject* identity = NULL;
    PyObject* key = NULL;
    PyObject* value = NULL;
    Py_ssize_t len;
    int ret = 0;

    switch (unpack_pair(obj, &key, &value, &len)) {
        case UNPACK_OK:
            break;
        case UNPACK_LENGTH:
            return 0;
        case UNPACK_ERROR:
            return -1;
        case UNPACK_OTHER:
            if (PyDict_Check(obj)) {
                return 0;  // a dict is no pair, as for dict views
            }
            len = PyObject_Length(obj);
            if (UNLIKELY(len < 0)) {
                if (!PyErr_ExceptionMatches(PyExc_TypeError)) {
                    // propagate MemoryError / KeyboardInterrupt / etc.
                    return -1;
                }
                PyErr_Clear();
                return 0;
            }
            if (len != 2) {
                return 0;
            }
            key = _itemsview_item_at(obj, 0);
            if (UNLIKELY(key == NULL)) {
                return -1;
            }
            value = _itemsview_item_at(obj, 1);
            if (UNLIKELY(value == NULL)) {
                Py_DECREF(key);  // key is owned here; do not leak it
                return -1;
            }
            break;
    }

    identity = md_calc_identity(self->md, key);
    if (UNLIKELY(identity == NULL)) {
        if (!PyErr_ExceptionMatches(PyExc_TypeError)) {
            ret = -1;  // propagate MemoryError / KeyboardInterrupt / etc.
        } else {
            PyErr_Clear();
        }
    } else {
        ret = _itemsview_has(self->md, identity, value);
        Py_DECREF(identity);
    }
    Py_DECREF(key);
    Py_DECREF(value);
    ASSERT_CONSISTENT(self->md);
    return ret;
}

static int
multidict_itemsview_sq_contains(_Multidict_ViewObject* self, PyObject* obj)
{
    int ret;
    Py_BEGIN_CRITICAL_SECTION(self->md);
    ret = _multidict_itemsview_contains_impl(self, obj);
    Py_END_CRITICAL_SECTION();
    return ret;
}

static PyObject*
_multidict_itemsview_isdisjoint_impl(_Multidict_ViewObject* self,
                                     PyObject* other)
{
    PyObject* iter = PyObject_GetIter(other);
    if (UNLIKELY(iter == NULL)) {
        return NULL;
    }
    PyObject* arg = NULL;
    PyObject* identity = NULL;
    PyObject* value = NULL;
    int st;
    int found = 0;

    while (found == 0 && (st = PyIter_NextItem(iter, &arg)) > 0) {
        found = _multidict_itemsview_parse_item(
            self, arg, &identity, NULL, &value);
        if (found > 0) {
            found = _itemsview_has(self->md, identity, value);
            Py_CLEAR(identity);
            Py_CLEAR(value);
        }
        Py_DECREF(arg);
    }
    Py_DECREF(iter);
    ASSERT_CONSISTENT(self->md);
    if (UNLIKELY(found < 0 || st < 0)) {
        return NULL;
    }
    return PyBool_FromLong(found == 0);
}

COLD static PyObject*
multidict_itemsview_isdisjoint(_Multidict_ViewObject* self, PyObject* other)
{
    PyObject* ret;
    Py_BEGIN_CRITICAL_SECTION(self->md);
    ret = _multidict_itemsview_isdisjoint_impl(self, other);
    Py_END_CRITICAL_SECTION();
    return ret;
}

PyDoc_STRVAR(itemsview_isdisjoint_doc,
             "Return True if two sets have a null intersection.");

static PyObject*
multidict_itemsview_reversed(_Multidict_ViewObject* self,
                             PyObject* Py_UNUSED(ignored))
{
    return multidict_items_iter_new(self->md, 1);
}

PyDoc_STRVAR(view_reversed_doc, "Return a reverse iterator over the view.");

static PyMethodDef multidict_itemsview_methods[] = {
    {"isdisjoint",
     (PyCFunction)multidict_itemsview_isdisjoint,
     METH_O,
     itemsview_isdisjoint_doc},
    {"__reversed__",
     (PyCFunction)multidict_itemsview_reversed,
     METH_NOARGS,
     view_reversed_doc},
    {NULL, NULL} /* sentinel */
};

static PyType_Slot multidict_itemsview_slots[] = {
    {Py_tp_dealloc, multidict_view_tp_dealloc},
    {Py_tp_repr, multidict_itemsview_tp_repr},

    {Py_nb_subtract, multidict_itemsview_nb_subtract},
    {Py_nb_and, multidict_itemsview_nb_and},
    {Py_nb_xor, multidict_itemsview_xor},
    {Py_nb_or, multidict_itemsview_nb_or},
    {Py_sq_length, multidict_view_sq_length},
    {Py_sq_contains, multidict_itemsview_sq_contains},
    {Py_tp_getattro, PyObject_GenericGetAttr},
    {Py_tp_traverse, multidict_view_tp_traverse},
    {Py_tp_clear, multidict_view_tp_clear},
    {Py_tp_richcompare, multidict_view_richcompare},
    {Py_tp_iter, multidict_itemsview_tp_iter},
    {Py_tp_methods, multidict_itemsview_methods},
    {0, NULL},
};

static PyType_Spec multidict_itemsview_spec = {
    .name = "multidict._multidict._ItemsView",
    .basicsize = sizeof(_Multidict_ViewObject),
    .flags = (Py_TPFLAGS_DEFAULT | Py_TPFLAGS_IMMUTABLETYPE |
              Py_TPFLAGS_DISALLOW_INSTANTIATION | Py_TPFLAGS_HAVE_GC),
    .slots = multidict_itemsview_slots,
};

/********** Keys **********/

static PyObject*
multidict_keysview_new(MultiDictObject* md)
{
    return _multidict_view_new(md, md->state->KeysViewType);
}

static Py_ssize_t
multidict_keysview_sq_length(_Multidict_ViewObject* self)
{
    return md_keys_len(self->md);
}

static PyObject*
multidict_keysview_tp_iter(_Multidict_ViewObject* self)
{
    return multidict_keys_iter_new(self->md, 0);
}

static PyObject*
multidict_keysview_tp_repr(_Multidict_ViewObject* self)
{
    return md_repr(self->md, (PyObject*)self, true, false);
}

static int
_keysview_has(MultiDictObject* md, PyObject* key)
{
    return md_contains(md, key);
}

/* `&`, or `view - other` if `subtract`. `view & other` and `view - other`
   go by the view's own keys, `other & view` by other's. */
COLD static PyObject*
_keysview_filter(_Multidict_ViewObject* self, PyObject* other, bool reflected,
                 bool subtract)
{
    PyObject* key = NULL;
    PyObject* own = NULL;
    PyObject* ret = NULL;
    int st;
    if (!_view_is_iterable(other)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject* iter = PyObject_GetIter(other);
    if (UNLIKELY(iter == NULL)) {
        return NULL;
    }
    ret = PySet_New(subtract ? (PyObject*)self : NULL);
    if (UNLIKELY(ret == NULL)) {
        goto fail;
    }
    while ((st = PyIter_NextItem(iter, &key)) > 0) {
        if (!PyUnicode_Check(key)) {
            Py_DECREF(key);
            continue;
        }
        int found = reflected ? _keysview_has(self->md, key)
                              : md_find_key(self->md, key, &own);
        if (UNLIKELY(found < 0)) {
            goto fail;
        }
        if (found > 0) {
            PyObject* hit = reflected ? key : own;
            int tmp = subtract ? PySet_Discard(ret, hit) : PySet_Add(ret, hit);
            if (UNLIKELY(tmp < 0)) {
                goto fail;
            }
        }
        Py_DECREF(key);
        Py_CLEAR(own);
    }
    if (UNLIKELY(st < 0)) {
        goto fail;
    }
    Py_DECREF(iter);
    return ret;
fail:
    Py_CLEAR(key);
    Py_CLEAR(own);
    Py_CLEAR(iter);
    Py_CLEAR(ret);
    return NULL;
}

static PyObject*
_keysview_and(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    return _keysview_filter(self, other, reflected, false);
}

static PyObject*
multidict_keysview_nb_and(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, false, true, _keysview_and);
}

/* The keys of `other` the view lacks, added to the view's own if
   `with_self`: `view | other`, or `other - view`. */
COLD static PyObject*
_keysview_missing(_Multidict_ViewObject* self, PyObject* other, bool with_self)
{
    PyObject* key = NULL;
    PyObject* ret = NULL;
    int st;
    if (!_view_is_iterable(other)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject* iter = PyObject_GetIter(other);
    if (UNLIKELY(iter == NULL)) {
        return NULL;
    }
    ret = PySet_New(with_self ? (PyObject*)self : NULL);
    if (UNLIKELY(ret == NULL)) {
        goto fail;
    }
    while ((st = PyIter_NextItem(iter, &key)) > 0) {
        // _keysview_has() answers 0 for a key that is not a str
        int tmp = _keysview_has(self->md, key);
        if (UNLIKELY(tmp < 0)) {
            goto fail;
        }
        if (tmp == 0) {
            if (UNLIKELY(PySet_Add(ret, key) < 0)) {
                goto fail;
            }
        }
        Py_DECREF(key);
    }
    if (UNLIKELY(st < 0)) {
        goto fail;
    }
    Py_DECREF(iter);
    return ret;
fail:
    Py_CLEAR(key);
    Py_CLEAR(iter);
    Py_CLEAR(ret);
    return NULL;
}

typedef struct _view_unmatched {
    PyObject* seen;  // other's keys, by identity
    PyObject* ret;
} view_unmatched_t;

static int
_keysview_or_rht_visit(void* user_data, PyObject* identity, Py_hash_t hash,
                       PyObject* key, PyObject* value)
{
    (void)hash;
    (void)value;
    view_unmatched_t* state = (view_unmatched_t*)user_data;
    int tmp = PySet_Contains(state->seen, identity);
    if (tmp == 0) {
        tmp = PySet_Add(state->ret, key);
    }
    if (tmp == 0) {
        tmp = PySet_Add(state->seen, identity);  // a later spelling skips
    }
    return tmp < 0 ? -1 : 1;
}

// other | view
COLD static PyObject*
_keysview_or_rht(_Multidict_ViewObject* self, PyObject* other)
{
    PyObject* iter = NULL;
    PyObject* identity = NULL;
    PyObject* key = NULL;
    PyObject* tmp_set = NULL;
    int st;
    if (!_view_is_iterable(other)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject* ret = PySet_New(other);
    if (UNLIKELY(ret == NULL)) {
        goto fail;
    }
    iter = PyObject_GetIter(ret);
    if (UNLIKELY(iter == NULL)) {
        goto fail;
    }
    tmp_set = PySet_New(NULL);
    if (UNLIKELY(tmp_set == NULL)) {
        goto fail;
    }
    while ((st = PyIter_NextItem(iter, &key)) > 0) {
        if (!PyUnicode_Check(key)) {
            Py_DECREF(key);
            continue;
        }
        identity = md_calc_identity(self->md, key);
        if (UNLIKELY(identity == NULL)) {
            goto fail;
        }
        if (UNLIKELY(PySet_Add(tmp_set, identity) < 0)) {
            goto fail;
        }
        Py_CLEAR(identity);
        Py_DECREF(key);
    }
    if (UNLIKELY(st < 0)) {
        goto fail;
    }
    Py_CLEAR(iter);

    view_unmatched_t state = {tmp_set, ret};
    if (UNLIKELY(md_walk_all(self->md, true, _keysview_or_rht_visit, &state) <
                 0)) {
        goto fail;
    }
    Py_DECREF(tmp_set);
    return ret;
fail:
    Py_CLEAR(identity);
    Py_CLEAR(key);
    Py_CLEAR(iter);
    Py_CLEAR(ret);
    Py_CLEAR(tmp_set);
    return NULL;
}

static PyObject*
_keysview_or(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    if (reflected) {
        return _keysview_or_rht(self, other);
    }
    return _keysview_missing(self, other, true);
}

static PyObject*
multidict_keysview_nb_or(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, false, true, _keysview_or);
}

static PyObject*
_keysview_sub(_Multidict_ViewObject* self, PyObject* other, bool reflected)
{
    if (reflected) {
        return _keysview_missing(self, other, false);
    }
    return _keysview_filter(self, other, false, true);
}

static PyObject*
multidict_keysview_nb_subtract(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, false, true, _keysview_sub);
}

static PyObject*
multidict_keysview_xor(PyObject* lft, PyObject* rht)
{
    return _view_binop(lft, rht, false, false, _view_xor);
}

static int
multidict_keysview_sq_contains(_Multidict_ViewObject* self, PyObject* key)
{
    return md_contains(self->md, key);
}

COLD static PyObject*
_multidict_keysview_isdisjoint_impl(_Multidict_ViewObject* self,
                                    PyObject* other)
{
    PyObject* iter = PyObject_GetIter(other);
    if (UNLIKELY(iter == NULL)) {
        return NULL;
    }
    PyObject* key = NULL;
    int st;
    while ((st = PyIter_NextItem(iter, &key)) > 0) {
        int tmp = md_contains(self->md, key);
        Py_DECREF(key);
        if (UNLIKELY(tmp < 0)) {
            Py_CLEAR(iter);
            return NULL;
        }
        if (tmp > 0) {
            Py_DECREF(iter);
            Py_RETURN_FALSE;
        }
    }
    Py_DECREF(iter);
    if (UNLIKELY(st < 0)) {
        return NULL;
    }
    Py_RETURN_TRUE;
}

static PyObject*
multidict_keysview_isdisjoint(_Multidict_ViewObject* self, PyObject* other)
{
    PyObject* ret;
    Py_BEGIN_CRITICAL_SECTION(self->md);
    ret = _multidict_keysview_isdisjoint_impl(self, other);
    Py_END_CRITICAL_SECTION();
    return ret;
}

PyDoc_STRVAR(keysview_isdisjoint_doc,
             "Return True if two sets have a null intersection.");

static PyObject*
multidict_keysview_reversed(_Multidict_ViewObject* self,
                            PyObject* Py_UNUSED(ignored))
{
    return multidict_keys_iter_new(self->md, 1);
}

static PyMethodDef multidict_keysview_methods[] = {
    {"isdisjoint",
     (PyCFunction)multidict_keysview_isdisjoint,
     METH_O,
     keysview_isdisjoint_doc},
    {"__reversed__",
     (PyCFunction)multidict_keysview_reversed,
     METH_NOARGS,
     view_reversed_doc},
    {NULL, NULL} /* sentinel */
};

static PyType_Slot multidict_keysview_slots[] = {
    {Py_tp_dealloc, multidict_view_tp_dealloc},
    {Py_tp_repr, multidict_keysview_tp_repr},

    {Py_nb_subtract, multidict_keysview_nb_subtract},
    {Py_nb_and, multidict_keysview_nb_and},
    {Py_nb_xor, multidict_keysview_xor},
    {Py_nb_or, multidict_keysview_nb_or},
    {Py_sq_length, multidict_keysview_sq_length},
    {Py_sq_contains, multidict_keysview_sq_contains},
    {Py_tp_getattro, PyObject_GenericGetAttr},
    {Py_tp_traverse, multidict_view_tp_traverse},
    {Py_tp_clear, multidict_view_tp_clear},
    {Py_tp_richcompare, multidict_view_richcompare},
    {Py_tp_iter, multidict_keysview_tp_iter},
    {Py_tp_methods, multidict_keysview_methods},
    {0, NULL},
};

static PyType_Spec multidict_keysview_spec = {
    .name = "multidict._multidict._KeysView",
    .basicsize = sizeof(_Multidict_ViewObject),
    .flags = (Py_TPFLAGS_DEFAULT | Py_TPFLAGS_IMMUTABLETYPE |
              Py_TPFLAGS_DISALLOW_INSTANTIATION | Py_TPFLAGS_HAVE_GC),
    .slots = multidict_keysview_slots,
};

/********** Values **********/

static PyObject*
multidict_valuesview_new(MultiDictObject* md)
{
    return _multidict_view_new(md, md->state->ValuesViewType);
}

static PyObject*
multidict_valuesview_tp_iter(_Multidict_ViewObject* self)
{
    return multidict_values_iter_new(self->md, 0);
}

static PyObject*
multidict_valuesview_tp_repr(_Multidict_ViewObject* self)
{
    return md_repr(self->md, (PyObject*)self, false, true);
}

static PyObject*
multidict_valuesview_reversed(_Multidict_ViewObject* self,
                              PyObject* Py_UNUSED(ignored))
{
    return multidict_values_iter_new(self->md, 1);
}

static PyMethodDef multidict_valuesview_methods[] = {
    {"__reversed__",
     (PyCFunction)multidict_valuesview_reversed,
     METH_NOARGS,
     view_reversed_doc},
    {NULL, NULL} /* sentinel */
};

static PyType_Slot multidict_valuesview_slots[] = {
    {Py_tp_dealloc, multidict_view_tp_dealloc},
    {Py_tp_repr, multidict_valuesview_tp_repr},

    {Py_sq_length, multidict_view_sq_length},
    {Py_tp_getattro, PyObject_GenericGetAttr},
    {Py_tp_traverse, multidict_view_tp_traverse},
    {Py_tp_clear, multidict_view_tp_clear},
    {Py_tp_iter, multidict_valuesview_tp_iter},
    {Py_tp_methods, multidict_valuesview_methods},
    {0, NULL},
};

static PyType_Spec multidict_valuesview_spec = {
    .name = "multidict._multidict._ValuesView",
    .basicsize = sizeof(_Multidict_ViewObject),
    .flags = (Py_TPFLAGS_DEFAULT | Py_TPFLAGS_IMMUTABLETYPE |
              Py_TPFLAGS_DISALLOW_INSTANTIATION | Py_TPFLAGS_HAVE_GC),
    .slots = multidict_valuesview_slots,
};

static int
multidict_views_init(PyObject* module, mod_state* state)
{
    PyObject* tmp;
    tmp = PyType_FromModuleAndSpec(module, &multidict_itemsview_spec, NULL);
    if (UNLIKELY(tmp == NULL)) {
        return -1;
    }
    state->ItemsViewType = (PyTypeObject*)tmp;

    tmp = PyType_FromModuleAndSpec(module, &multidict_valuesview_spec, NULL);
    if (UNLIKELY(tmp == NULL)) {
        return -1;
    }
    state->ValuesViewType = (PyTypeObject*)tmp;

    tmp = PyType_FromModuleAndSpec(module, &multidict_keysview_spec, NULL);
    if (UNLIKELY(tmp == NULL)) {
        return -1;
    }
    state->KeysViewType = (PyTypeObject*)tmp;

    return 0;
}

#ifdef __cplusplus
}
#endif
#endif

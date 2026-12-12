#include <Python.h>
#include <structmember.h>

#include "_multilib/bulk_update.h"
#include "_multilib/capsule.h"
#include "_multilib/debug.h"
#include "_multilib/dict.h"
#include "_multilib/eq.h"
#include "_multilib/hashtable.h"
#include "_multilib/istr.h"
#include "_multilib/iter.h"
#include "_multilib/parser.h"
#include "_multilib/pythoncapi_compat.h"
#include "_multilib/repr.h"
#include "_multilib/state.h"
#include "_multilib/to_dict.h"
#include "_multilib/views.h"
#include "_multilib/watch.h"

/******************** Internal Methods ********************/

static Py_ssize_t
_multidict_extend_parse_args(mod_state* state, PyObject* args, PyObject* kwds,
                             const char* name, PyObject** parg)
{
    Py_ssize_t size = 0;
    Py_ssize_t s = 0;
    if (args) {
        s = PyTuple_GET_SIZE(args);
        if (s > 1) {
            PyErr_Format(
                PyExc_TypeError,
                "%s takes from 1 to 2 positional arguments but %zd were given",
                name,
                s + 1);
            *parg = NULL;
            return -1;
        }
    }

    if (s == 1) {
        *parg = Py_NewRef(PyTuple_GET_ITEM(args, 0));
        if (PyTuple_CheckExact(*parg)) {
            size += PyTuple_GET_SIZE(*parg);
        } else if (PyList_CheckExact(*parg)) {
            size += PyList_GET_SIZE(*parg);
        } else if (PyDict_CheckExact(*parg)) {
            size += PyDict_GET_SIZE(*parg);
        } else if (MultiDict_CheckExact(state, *parg) ||
                   CIMultiDict_CheckExact(state, *parg)) {
            MultiDictObject* md = (MultiDictObject*)*parg;
            size += md_len(md);
        } else if (MultiDictProxy_CheckExact(state, *parg) ||
                   CIMultiDictProxy_CheckExact(state, *parg)) {
            MultiDictObject* md =
                get_proxy_target((MultiDictProxyObject*)*parg);
            size += md_len(md);
            Py_DECREF(md);
        } else {
            s = PyObject_LengthHint(*parg, 0);
            if (s < 0) {
                if (!PyErr_ExceptionMatches(PyExc_TypeError)) {
                    // propagate MemoryError / KeyboardInterrupt / etc.
                    // *parg is cleared by the caller's fail label
                    return -1;
                }
                // a __length_hint__ that is not an integer costs only the
                // preallocation estimate, so fall back to no hint
                PyErr_Clear();
            } else {
                /* An estimate, perhaps wild: reserve no more for it than
                   md_init() would. */
                size += Py_MIN(
                    s, USABLE_FRACTION((Py_ssize_t)1 << HT_LOG_MAX_PRESIZE));
            }
        }
    } else {
        *parg = NULL;
    }

    if (kwds != NULL) {
        assert((PyDict_CheckExact(kwds)));
        s = PyDict_GET_SIZE(kwds);
        size += s;
    }

    return size;
}

static int
_multidict_clone_fast(mod_state* state, MultiDictObject* self, bool is_ci,
                      PyObject* arg, PyObject* kwds)
{
    int ret = 0;
    MultiDictObject* hold = NULL;
    if (arg != NULL && kwds == NULL) {
        MultiDictObject* other = resolve_any_multidict(state, arg, &hold);
        if (other != NULL && other->is_ci == is_ci) {
            int clone_ret;
            bool flush;
            if (other != self) {
                Py_BEGIN_CRITICAL_SECTION2(self, other);
                clone_ret = md_clone_from_ht(self, other);
                flush = MD_WATCH_PENDING(self);
                Py_END_CRITICAL_SECTION2();
            } else {
                Py_BEGIN_CRITICAL_SECTION(self);
                clone_ret = md_clone_from_ht(self, other);
                flush = MD_WATCH_PENDING(self);
                Py_END_CRITICAL_SECTION();
            }
            MD_WATCH_FLUSH_IF(self, flush);
            if (clone_ret < 0) {
                ret = -1;
                goto done;
            }
            ret = 1;
            goto done;
        }
    }
done:
    Py_XDECREF(hold);
    return ret;
}

static PyObject*
_dict_first_key(PyObject* arg)
{
    Py_ssize_t pos = 0;
    PyObject* key = NULL;
    PyObject* value;
    PyDict_Next(arg, &pos, &key, &value);
    return key;
}

/* The first item's key of a list or tuple of pairs, or NULL. */
static PyObject*
_seq_first_key(PyObject* first)
{
    if (PyTuple_CheckExact(first)) {
        return PyTuple_GET_SIZE(first) == 2 ? PyTuple_GET_ITEM(first, 0)
                                            : NULL;
    }
    if (PyList_CheckExact(first)) {
        return PyList_GET_SIZE(first) == 2 ? PyList_GET_ITEM(first, 0) : NULL;
    }
    return NULL;
}

/* The kind a table pre-sized for `arg` and `nkwargs` keyword arguments
   starts with: from the first key it will get, borrowed without running
   any code. */
static uint8_t
_multidict_init_kind(mod_state* state, bool is_ci, PyObject* arg,
                     MultiDictObject* other, Py_ssize_t nkwargs)
{
    if (!is_ci) {
        return KIND_COMPACT;
    }
    if (nkwargs > 0) {
        return KIND_ANYSTR;  // keyword names are str
    }
    PyObject* key = NULL;
    if (other != NULL) {
        htkeys_t* keys = other->keys;
        if (kind_is_compact(keys->kind)) {
            entry_t* entries = HTKEYS_COMPACT_ENTRIES(keys);
            for (Py_ssize_t i = 0; key == NULL && i < keys->nentries; i++) {
                key = entries[i].key;
            }
        } else {
            anystr_entry_t* entries = HTKEYS_ANYSTR_ENTRIES(keys);
            for (Py_ssize_t i = 0; key == NULL && i < keys->nentries; i++) {
                key = entries[i].base.key;
            }
        }
    } else if (arg == NULL) {
        return KIND_COMPACT;
    } else if (PyList_CheckExact(arg)) {
        if (PyList_GET_SIZE(arg) > 0) {
            key = _seq_first_key(PyList_GET_ITEM(arg, 0));
        }
    } else if (PyTuple_CheckExact(arg)) {
        if (PyTuple_GET_SIZE(arg) > 0) {
            key = _seq_first_key(PyTuple_GET_ITEM(arg, 0));
        }
    } else if (PyDict_CheckExact(arg)) {
        key = _dict_first_key(arg);
    }
    return md_ci_kind_for_first_key(state, key);
}

static int
_multidict_vectorcall_impl(mod_state* state, MultiDictObject* self, bool is_ci,
                           PyObject* arg, PyObject* const* args,
                           Py_ssize_t nargs, PyObject* kwnames)
{
    int ret;
    Py_ssize_t nkwargs = kwnames == NULL ? 0 : PyTuple_GET_SIZE(kwnames);

    if (arg != NULL) {
        MultiDictObject* hold;
        MultiDictObject* other = resolve_any_multidict(state, arg, &hold);
        if (other != NULL) {
            if (other->is_ci == is_ci) {
                Py_BEGIN_CRITICAL_SECTION(other);
                ret = md_clone_from_ht(self, other);
                ASSERT_CONSISTENT(self);
                Py_END_CRITICAL_SECTION();
            } else {
                Py_BEGIN_CRITICAL_SECTION(other);
                ret = md_init(
                    self,
                    is_ci,
                    md_len(other) + nkwargs,
                    _multidict_init_kind(state, is_ci, arg, other, nkwargs));
                if (ret == 0) {
                    ret = md_extend_from_ht(self, other);
                    ASSERT_CONSISTENT(self);
                }
                Py_END_CRITICAL_SECTION();
            }
            Py_XDECREF(hold);
        } else if (PyDict_CheckExact(arg)) {
            Py_BEGIN_CRITICAL_SECTION(arg);
            ret = md_init(
                self,
                is_ci,
                PyDict_GET_SIZE(arg) + nkwargs,
                _multidict_init_kind(state, is_ci, arg, NULL, nkwargs));
            if (ret == 0) {
                ret = md_extend_from_dict(self, arg);
                ASSERT_CONSISTENT(self);
            }
            Py_END_CRITICAL_SECTION();
        } else {
            Py_ssize_t extra;
            if (PyTuple_CheckExact(arg)) {
                extra = PyTuple_GET_SIZE(arg);
            } else if (PyList_CheckExact(arg)) {
                extra = PyList_GET_SIZE(arg);
            } else {
                extra = 0;
            }

            ret = md_init(
                self,
                is_ci,
                nkwargs + extra,
                _multidict_init_kind(state, is_ci, arg, NULL, nkwargs));
            if (ret == 0) {
                ret = md_extend_from_seq(self, arg);
                ASSERT_CONSISTENT(self);
            }
        }
    } else {
        // Keyword names are str: only those keep a CIMultiDict compact.
        ret = md_init(self,
                      is_ci,
                      nkwargs,
                      is_ci && nkwargs > 0 ? KIND_ANYSTR : KIND_COMPACT);
    }

    if (ret == 0) {
        if (nkwargs > 0) {
            ret = md_extend_from_kwnames(self, args, nargs, kwnames);
        }
    }
    return ret;
}

/* tp_vectorcall is never inherited: `type` is MultiDict or CIMultiDict. */
static PyObject*
multidict_tp_vectorcall(PyObject* type, PyObject* const* args, size_t nargsf,
                        PyObject* kwnames)
{
    PyTypeObject* tp = (PyTypeObject*)type;
    Py_ssize_t nargs = PyVectorcall_NARGS(nargsf);

    PyObject* mod = PyType_GetModuleByDef(tp, &multidict_module);
    if (mod == NULL) {
        return NULL;
    }
    mod_state* state = get_mod_state(mod);
    bool is_ci = tp == state->CIMultiDictType;

    if (nargs > 1) {
        PyErr_Format(
            PyExc_TypeError,
            "%s takes from 1 to 2 positional arguments but %zd were given",
            is_ci ? "CIMultiDict" : "MultiDict",
            nargs + 1);
        return NULL;
    }

    PyObject* arg = nargs == 1 ? args[0] : NULL;

    MultiDictObject* self = md_shell_new(state, tp);
    if (self == NULL) {
        return NULL;
    }

    int ret = _multidict_vectorcall_impl(
        state, self, is_ci, arg, args, nargs, kwnames);
    if (ret < 0) {
        Py_DECREF(self);
        return NULL;
    }
    return (PyObject*)self;
}

static PyObject*
multidict_copy(MultiDictObject* self)
{
    MultiDictObject* new_md = md_shell_new(self->state, Py_TYPE(self));
    if (new_md == NULL) {
        return NULL;
    }
    int clone_ret;
    Py_BEGIN_CRITICAL_SECTION(self);
    clone_ret = md_clone_from_ht(new_md, self);
    Py_END_CRITICAL_SECTION();
    if (clone_ret < 0) {
        Py_DECREF(new_md);
        return NULL;
    }
    return (PyObject*)new_md;
}

PyDoc_STRVAR(multidict_to_dict_doc,
             "Return a dict with lists of all values for each key.");

static PyObject*
multidict_to_dict(MultiDictObject* self)
{
    PyObject* result = NULL;
    if (md_to_dict(self, &result) < 0) {
        return NULL;
    }
    return result;
}

/******************** Base Methods ********************/

/* Binds the (key, default=<missing>) arguments of getall(), getone(),
   get(), setdefault(), popone(), pop() and popall(). */
static inline int
_multidict_parse_key_default(MultiDictObject* self, const char* fname,
                             PyObject* const* args, Py_ssize_t nargs,
                             PyObject* kwnames, PyObject** key,
                             PyObject** _default)
{
    return parse2(fname,
                  args,
                  nargs,
                  kwnames,
                  1,
                  self->state->str_key,
                  key,
                  self->state->str_default,
                  _default);
}

// The missing-key result of getall(), getone(), popone(), pop() and popall().
static PyObject*
_multidict_default_or_raise(PyObject* key, PyObject* _default)
{
    if (_default != NULL) {
        return Py_NewRef(_default);
    }
    PyErr_SetObject(PyExc_KeyError, key);
    return NULL;
}

static PyObject*
multidict_getall(MultiDictObject* self, PyObject* const* args,
                 Py_ssize_t nargs, PyObject* kwnames)
{
    PyObject *key = NULL, *_default = NULL;
    if (_multidict_parse_key_default(
            self, "getall", args, nargs, kwnames, &key, &_default) < 0) {
        return NULL;
    }
    PyObject* list = NULL;
    if (md_get_all(self, key, &list) < 0) {
        return NULL;
    }

    if (list == NULL) {
        return _multidict_default_or_raise(key, _default);
    }
    return list;
}

static PyObject*
multidict_getone(MultiDictObject* self, PyObject* const* args,
                 Py_ssize_t nargs, PyObject* kwnames)
{
    PyObject *key = NULL, *_default = NULL;
    if (_multidict_parse_key_default(
            self, "getone", args, nargs, kwnames, &key, &_default) < 0) {
        return NULL;
    }
    lookup_t found = md_get_one(self, key);
    if (found.result < 0) {
        return NULL;
    }
    PyObject* val = found.value;
    if (val == NULL) {
        return _multidict_default_or_raise(key, _default);
    }
    return val;
}

static PyObject*
multidict_get(MultiDictObject* self, PyObject* const* args, Py_ssize_t nargs,
              PyObject* kwnames)
{
    PyObject *key = NULL, *_default = NULL;
    if (_multidict_parse_key_default(
            self, "get", args, nargs, kwnames, &key, &_default) < 0) {
        return NULL;
    }
    lookup_t found = md_get_one(self, key);
    if (found.result < 0) {
        return NULL;
    }
    PyObject* val = found.value;
    if (val != NULL) {
        return val;
    }
    if (_default != NULL) {
        return Py_NewRef(_default);
    }
    // None is only needed when the key is missing.
    return Py_GetConstant(Py_CONSTANT_NONE);
}

static PyObject*
multidict_keys(MultiDictObject* self)
{
    return multidict_keysview_new(self);
}

static PyObject*
multidict_items(MultiDictObject* self)
{
    return multidict_itemsview_new(self);
}

static PyObject*
multidict_values(MultiDictObject* self)
{
    return multidict_valuesview_new(self);
}

COLD static PyObject*
multidict_reduce(MultiDictObject* self)
{
    PyObject *items = NULL, *items_list = NULL, *args = NULL, *result = NULL;

    items = multidict_itemsview_new(self);
    if (items == NULL) {
        goto ret;
    }

    items_list = PySequence_List(items);
    if (items_list == NULL) {
        goto ret;
    }

    args = PyTuple_Pack(1, items_list);
    if (args == NULL) {
        goto ret;
    }

    result = PyTuple_Pack(2, Py_TYPE(self), args);
ret:
    Py_XDECREF(args);
    Py_XDECREF(items_list);
    Py_XDECREF(items);

    return result;
}

static PyObject*
multidict_tp_repr(MultiDictObject* self)
{
    return md_repr(self, (PyObject*)self, true, true);
}

static Py_ssize_t
multidict_mp_length(MultiDictObject* self)
{
    return md_len(self);
}

static PyObject*
multidict_mp_subscript(MultiDictObject* self, PyObject* key)
{
    lookup_t found = md_get_one(self, key);
    if (found.result < 0) {
        return NULL;
    }
    PyObject* val = found.value;
    if (val == NULL) {
        PyErr_SetObject(PyExc_KeyError, key);
    }
    return val;
}

static int
multidict_mp_ass_subscript(MultiDictObject* self, PyObject* key, PyObject* val)
{
    if (val == NULL) {
        return md_del(self, key);
    }
    return md_replace(self, key, val);
}

static int
multidict_sq_contains(MultiDictObject* self, PyObject* key)
{
    return md_contains(self, key);
}

static PyObject*
multidict_tp_iter(MultiDictObject* self)
{
    return multidict_keys_iter_new(self, 0);
}

/* Tail-called by the MultiDictProxy copy. */
COLD static PyObject*
multidict_tp_richcompare(MultiDictObject* self, PyObject* other, int op)
{
    int cmp;

    if (op != Py_EQ && op != Py_NE) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    if ((PyObject*)self == other) {
        cmp = 1;
        if (op == Py_NE) {
            cmp = !cmp;
        }
        return PyBool_FromLong(cmp);
    }

    mod_state* state = self->state;
    MultiDictObject* other_md = multidict_proxy_target(state, other, false);
    if (other_md != NULL) {
        Py_BEGIN_CRITICAL_SECTION2(self, other_md);
        cmp = md_eq(self, other_md);
        Py_END_CRITICAL_SECTION2();
        Py_DECREF(other_md);
    } else if (PyDict_Check(other)) {
        cmp = md_eq_to_mapping(self, other);
    } else {
        int is_mapping = PyObject_IsInstance(other, state->mapping_abc);
        if (is_mapping < 0) {
            return NULL;
        }
        if (!is_mapping) {
            Py_RETURN_NOTIMPLEMENTED;
        }
        cmp = md_eq_to_mapping(self, other);
    }
    if (cmp < 0) {
        return NULL;
    }
    if (op == Py_NE) {
        cmp = !cmp;
    }
    return PyBool_FromLong(cmp);
}

static void
multidict_tp_dealloc(MultiDictObject* self)
{
    PyTypeObject* tp = Py_TYPE(self);
    PyObject_GC_UnTrack(self);
    /* Before the trashcan, which can defer this object and have dealloc
       called on it again later: md_watch_on_dealloc() detaches the record
       first, so the second call finds nothing and the event fires once. */
    if (UNLIKELY(self->watch != NULL)) {
        md_watch_on_dealloc(self);
    }
    Py_TRASHCAN_BEGIN(self, multidict_tp_dealloc)
        PyObject_ClearWeakRefs((PyObject*)self);
    md_clear(self);
    /* Released last: md_clear() and md_shell_recycle() both read
       self->state, which this reference is what keeps addressable. */
    PyObject* mod = self->state->mod;
    if (!md_shell_recycle(self->state, (PyObject*)self)) {
        tp->tp_free((PyObject*)self);
    }
    Py_DECREF(mod);
    Py_DECREF(tp);
    Py_TRASHCAN_END  // there should be no code after this
}

PyDoc_STRVAR(multidict_getall_doc,
             "Return a list of all values matching the key.");

PyDoc_STRVAR(multidict_getone_doc, "Get first value matching the key.");

PyDoc_STRVAR(
    multidict_get_doc,
    "Get first value matching the key.\n\nThe method is alias for .getone().");

PyDoc_STRVAR(multidict_keys_doc,
             "Return a new view of the dictionary's keys.");

PyDoc_STRVAR(
    multidict_items_doc,
    "Return a new view of the dictionary's items *(key, value) pairs).");

PyDoc_STRVAR(multidict_values_doc,
             "Return a new view of the dictionary's values.");

/******************** MultiDict ********************/

typedef enum {
    BULK_FROM_HT,    // another multidict, locked together with self
    BULK_FROM_DICT,  // an exact dict, locked together with self
    BULK_FROM_SEQ,   // anything else, self itself included
} bulk_source;

/* The locked part of _multidict_bulk(): update() or merge() with `st`,
   extend() or __init__() without. */
static int
_multidict_bulk_locked(MultiDictObject* self, bool reinit, bulk_source source,
                       PyObject* arg, MultiDictObject* other, PyObject* kwds,
                       Py_ssize_t size, bool is_ci, md_update_state_t* st)
{
    int ret;
    bool from_self = source == BULK_FROM_SEQ && other != NULL;
    if (st != NULL) {
        ret = md_reserve_batch(self, size, kwds != NULL, true);
        update_marks_init(&st->marks, self, size);
        MD_WATCH_RECORD_SIMPLE(self, MultiDict_EVENT_BATCH_BEGIN);
    } else {
        MD_WATCH_RECORD_SIMPLE(self, MultiDict_EVENT_BATCH_BEGIN);
        if (!reinit) {
            ret = md_reserve_batch(self, size, kwds != NULL, false);
        } else if (from_self) {
            // re-init from itself: md_init() would drop the source
            assert(kwds != NULL);
            ret = md_reserve_batch(self, PyDict_GET_SIZE(kwds), true, false);
        } else {
            ret = md_init(
                self,
                is_ci,
                size,
                _multidict_init_kind(self->state,
                                     is_ci,
                                     arg,
                                     source == BULK_FROM_HT ? other : NULL,
                                     kwds == NULL ? 0 : 1));
        }
    }
    if (ret == 0) {
        switch (source) {
            case BULK_FROM_HT:
                ret = st == NULL ? md_extend_from_ht(self, other)
                                 : md_update_from_ht(st, other);
                break;
            case BULK_FROM_DICT:
                ret = st == NULL ? md_extend_from_dict(self, arg)
                                 : md_update_from_dict(st, arg);
                break;
            case BULK_FROM_SEQ:
                if (from_self) {
                    /* Only extend() adds anything: update() and merge()
                       find every pair there, and __init__() keeps them. */
                    if (st == NULL && !reinit) {
                        ret = md_extend_self(self);
                    }
                } else if (arg != NULL) {
                    ret = st == NULL ? md_extend_from_seq(self, arg)
                                     : md_update_from_seq(st, arg);
                }
                break;
        }
        if (ret == 0 && kwds != NULL) {
            ret = st == NULL ? md_extend_from_dict(self, kwds)
                             : md_update_from_dict(st, kwds);
        }
        ASSERT_CONSISTENT(self);
    }
    if (st != NULL) {
        if (md_post_update(st) < 0 && ret == 0) {
            ret = -1;
        }
    } else {
        MD_WATCH_RECORD_SIMPLE(self, MultiDict_EVENT_BATCH_END);
    }
    return ret;
}

/* __init__() when `reinit`, else extend(), update() or merge() by `op`. */
static int
_multidict_bulk(MultiDictObject* self, PyObject* args, PyObject* kwds,
                const char* name, UpdateOp op, bool reinit)
{
    mod_state* state = self->state;
    /* The instance's own mode, not the class whose __init__() was called:
       MultiDict.__init__() on a CIMultiDict must not make it
       case-sensitive. */
    bool is_ci = self->is_ci;
    if (reinit) {
        name = is_ci ? "CIMultiDict" : "MultiDict";
    }
    PyObject* arg = NULL;
    Py_ssize_t size =
        _multidict_extend_parse_args(state, args, kwds, name, &arg);
    if (size < 0) {
        goto fail;
    }
    if (kwds && !PyArg_ValidateKeywordArguments(kwds)) {
        goto fail;
    }
    if (reinit) {
        int tmp = _multidict_clone_fast(state, self, is_ci, arg, kwds);
        if (tmp < 0) {
            goto fail;
        } else if (tmp == 1) {
            goto done;
        }
    }
    MultiDictObject* hold = NULL;
    MultiDictObject* other =
        arg != NULL ? resolve_any_multidict(state, arg, &hold) : NULL;
    bool arg_is_dict = arg != NULL && PyDict_CheckExact(arg);
    int ret;
    bool flush;
    md_update_state_t st_buf;
    md_update_state_t* st = NULL;
    if (op != Extend) {
        md_update_state_init(&st_buf, self, op);
        st = &st_buf;
    }
    if (other != NULL && other != self) {
        Py_BEGIN_CRITICAL_SECTION2(self, other);
        ret = _multidict_bulk_locked(
            self, reinit, BULK_FROM_HT, arg, other, kwds, size, is_ci, st);
        flush = MD_WATCH_PENDING(self);
        Py_END_CRITICAL_SECTION2();
    } else if (arg_is_dict) {
        Py_BEGIN_CRITICAL_SECTION2(self, arg);
        ret = _multidict_bulk_locked(
            self, reinit, BULK_FROM_DICT, arg, NULL, kwds, size, is_ci, st);
        flush = MD_WATCH_PENDING(self);
        Py_END_CRITICAL_SECTION2();
    } else {
        Py_BEGIN_CRITICAL_SECTION(self);
        ret = _multidict_bulk_locked(
            self, reinit, BULK_FROM_SEQ, arg, other, kwds, size, is_ci, st);
        flush = MD_WATCH_PENDING(self);
        Py_END_CRITICAL_SECTION();
    }
    if (st != NULL) {
        md_update_state_release(st);
    }
    Py_XDECREF(hold);
    MD_WATCH_FLUSH_IF(self, flush);
    if (ret < 0) {
        goto fail;
    }
done:
    Py_XDECREF(arg);
    return 0;
fail:
    Py_CLEAR(arg);
    return -1;
}

static int
multidict_tp_init(MultiDictObject* self, PyObject* args, PyObject* kwds)
{
    return _multidict_bulk(self, args, kwds, NULL, Extend, true);
}

static PyObject*
multidict_tp_new(PyTypeObject* type, PyObject* args, PyObject* kwds)
{
    /* Initialize the object to a valid empty container.
       Otherwise ``MultiDict.__new__(MultiDict)`` (or a subclass that
       skips ``super().__init__()``) without subsequent ``md.__init__()``
       call leaves the object in incorrect state,
       any its usage leads to segfault. */
    PyObject* mod = PyType_GetModuleByDef(type, &multidict_module);
    if (mod == NULL) {
        return NULL;
    }
    mod_state* state = get_mod_state(mod);
    MultiDictObject* self = md_shell_new(state, type);
    if (self == NULL) {
        return NULL;
    }
    if (md_init(self, false, 0, KIND_COMPACT) < 0) {
        Py_DECREF(self);
        return NULL;
    }
    return (PyObject*)self;
}

static PyObject*
multidict_add(MultiDictObject* self, PyObject* const* args, Py_ssize_t nargs,
              PyObject* kwnames)
{
    PyObject *key = NULL, *val = NULL;
    if (parse2("add",
               args,
               nargs,
               kwnames,
               2,
               self->state->str_key,
               &key,
               self->state->str_value,
               &val) < 0) {
        return NULL;
    }
    if (md_add(self, key, val) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
multidict_extend(MultiDictObject* self, PyObject* args, PyObject* kwds)
{
    if (_multidict_bulk(self, args, kwds, "extend", Extend, false) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
multidict_clear(MultiDictObject* self)
{
    int ret;
    bool flush;
    Py_BEGIN_CRITICAL_SECTION(self);
    if (md_len(self) != 0) {
        MD_WATCH_RECORD_SIMPLE(self, MultiDict_EVENT_CLEARED);
    }
    ret = md_clear(self);
    flush = MD_WATCH_PENDING(self);
    Py_END_CRITICAL_SECTION();
    MD_WATCH_FLUSH_IF(self, flush);
    if (ret < 0) {
        return NULL;
    }

    Py_RETURN_NONE;
}

static PyObject*
multidict_setdefault(MultiDictObject* self, PyObject* const* args,
                     Py_ssize_t nargs, PyObject* kwnames)
{
    PyObject *key = NULL, *_default = NULL;
    if (_multidict_parse_key_default(
            self, "setdefault", args, nargs, kwnames, &key, &_default) < 0) {
        return NULL;
    }
    PyObject* ret = NULL;
    // md_set_default() reads a NULL default as None.
    if (md_set_default(self, key, _default, &ret) < 0) {
        assert(ret == NULL);
    }
    return ret;
}

/* Tail-called by pop() and popone(). */
static PyObject*
_multidict_pop(MultiDictObject* self, PyObject* key, PyObject* _default)
{
    PyObject* ret_val = NULL;
    if (md_pop_one(self, key, &ret_val) < 0) {
        return NULL;
    }

    if (ret_val == NULL) {
        return _multidict_default_or_raise(key, _default);
    }
    return ret_val;
}

static PyObject*
multidict_popone(MultiDictObject* self, PyObject* const* args,
                 Py_ssize_t nargs, PyObject* kwnames)
{
    PyObject *key = NULL, *_default = NULL;
    if (_multidict_parse_key_default(
            self, "popone", args, nargs, kwnames, &key, &_default) < 0) {
        return NULL;
    }
    return _multidict_pop(self, key, _default);
}

static PyObject*
multidict_pop(MultiDictObject* self, PyObject* const* args, Py_ssize_t nargs,
              PyObject* kwnames)
{
    PyObject *key = NULL, *_default = NULL;
    if (_multidict_parse_key_default(
            self, "pop", args, nargs, kwnames, &key, &_default) < 0) {
        return NULL;
    }
    return _multidict_pop(self, key, _default);
}

static PyObject*
multidict_popall(MultiDictObject* self, PyObject* const* args,
                 Py_ssize_t nargs, PyObject* kwnames)
{
    PyObject *key = NULL, *_default = NULL, *ret_val = NULL;

    if (_multidict_parse_key_default(
            self, "popall", args, nargs, kwnames, &key, &_default) < 0) {
        return NULL;
    }
    if (md_pop_all(self, key, &ret_val) < 0) {
        return NULL;
    }

    if (ret_val == NULL) {
        return _multidict_default_or_raise(key, _default);
    }
    return ret_val;
}

static PyObject*
multidict_popitem(MultiDictObject* self)
{
    return md_pop_item(self);
}

static PyObject*
multidict_update(MultiDictObject* self, PyObject* args, PyObject* kwds)
{
    if (_multidict_bulk(self, args, kwds, "update", Update, false) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
multidict_merge(MultiDictObject* self, PyObject* args, PyObject* kwds)
{
    if (_multidict_bulk(self, args, kwds, "merge", Merge, false) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

PyDoc_STRVAR(multidict_add_doc,
             "Add the key and value, not overwriting any previous value.");

PyDoc_STRVAR(multidict_copy_doc, "Return a copy of itself.");

PyDoc_STRVAR(multidict_extend_doc,
             "Extend current MultiDict with more values.\n\
This method must be used instead of update.");

PyDoc_STRVAR(multidict_clear_doc, "Remove all items from MultiDict");

PyDoc_STRVAR(
    multidict_setdefault_doc,
    "Return value for key, set value to default if key is not present.");

PyDoc_STRVAR(
    multidict_popone_doc,
    "Remove the first occurrence of key and return the corresponding value.\n\n\
If key is not found, default is returned if given, otherwise KeyError is \
raised.\n");

PyDoc_STRVAR(
    multidict_pop_doc,
    "Remove the first occurrence of key and return the corresponding value.\n\n\
If key is not found, default is returned if given, otherwise KeyError is \
raised.\n");

PyDoc_STRVAR(
    multidict_popall_doc,
    "Remove all occurrences of key and return the list of corresponding values.\n\n\
If key is not found, default is returned if given, otherwise KeyError is \
raised.\n");

PyDoc_STRVAR(multidict_popitem_doc,
             "Remove and return an arbitrary (key, value) pair.");

PyDoc_STRVAR(multidict_update_doc,
             "Update the dictionary, overwriting existing keys.");

PyDoc_STRVAR(multidict_merge_doc,
             "Merge into the dictionary, adding non-existing keys.");

PyDoc_STRVAR(sizeof__doc__, "D.__sizeof__() -> size of D in memory, in bytes");

COLD static PyObject*
multidict_sizeof(MultiDictObject* self)
{
    Py_ssize_t size = sizeof(MultiDictObject);
    Py_BEGIN_CRITICAL_SECTION(self);
    htkeys_t* keys = self->keys;
    if (keys != &empty_htkeys) {
        size += htkeys_sizeof(keys);
        if (keys->resume_slots != NULL) {
            size += (Py_ssize_t)htkeys_resume_slots_bytes(keys->log2_size);
        }
    }
    Py_END_CRITICAL_SECTION();
    return PyLong_FromSsize_t(size);
}

static PyMethodDef multidict_methods[] = {
    {"getall",
     (PyCFunction)multidict_getall,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_getall_doc},
    {"getone",
     (PyCFunction)multidict_getone,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_getone_doc},
    {"get",
     (PyCFunction)multidict_get,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_get_doc},
    {"keys", (PyCFunction)multidict_keys, METH_NOARGS, multidict_keys_doc},
    {"items", (PyCFunction)multidict_items, METH_NOARGS, multidict_items_doc},
    {"values",
     (PyCFunction)multidict_values,
     METH_NOARGS,
     multidict_values_doc},
    {"add",
     (PyCFunction)multidict_add,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_add_doc},
    {"copy", (PyCFunction)multidict_copy, METH_NOARGS, multidict_copy_doc},
    {"to_dict",
     (PyCFunction)multidict_to_dict,
     METH_NOARGS,
     multidict_to_dict_doc},
    {"extend",
     (PyCFunction)multidict_extend,
     METH_VARARGS | METH_KEYWORDS,
     multidict_extend_doc},
    {"clear", (PyCFunction)multidict_clear, METH_NOARGS, multidict_clear_doc},
    {"setdefault",
     (PyCFunction)multidict_setdefault,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_setdefault_doc},
    {"popone",
     (PyCFunction)multidict_popone,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_popone_doc},
    {"pop",
     (PyCFunction)multidict_pop,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_pop_doc},
    {"popall",
     (PyCFunction)multidict_popall,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_popall_doc},
    {"popitem",
     (PyCFunction)multidict_popitem,
     METH_NOARGS,
     multidict_popitem_doc},
    {"update",
     (PyCFunction)multidict_update,
     METH_VARARGS | METH_KEYWORDS,
     multidict_update_doc},
    {"merge",
     (PyCFunction)multidict_merge,
     METH_VARARGS | METH_KEYWORDS,
     multidict_merge_doc},
    {
        "__reduce__",
        (PyCFunction)multidict_reduce,
        METH_NOARGS,
        NULL,
    },
    {"__class_getitem__",
     (PyCFunction)Py_GenericAlias,
     METH_O | METH_CLASS,
     NULL},
    {
        "__sizeof__",
        (PyCFunction)multidict_sizeof,
        METH_NOARGS,
        sizeof__doc__,
    },
    {NULL, NULL} /* sentinel */
};

PyDoc_STRVAR(multidict_doc, "Dictionary with the support for duplicate keys.");

#ifndef MANAGED_WEAKREFS
static PyMemberDef multidict_members[] = {
    {"__weaklistoffset__",
     Py_T_PYSSIZET,
     offsetof(MultiDictObject, weaklist),
     Py_READONLY},
    {NULL} /* Sentinel */
};
#endif

static PyType_Slot multidict_slots[] = {
    {Py_tp_dealloc, multidict_tp_dealloc},
    {Py_tp_repr, multidict_tp_repr},
    {Py_tp_doc, (void*)multidict_doc},

    {Py_sq_contains, multidict_sq_contains},
    {Py_mp_length, multidict_mp_length},
    {Py_mp_subscript, multidict_mp_subscript},
    {Py_mp_ass_subscript, multidict_mp_ass_subscript},

    {Py_tp_traverse, multidict_tp_traverse},
    {Py_tp_clear, md_clear},
    {Py_tp_richcompare, multidict_tp_richcompare},
    {Py_tp_iter, multidict_tp_iter},
    {Py_tp_methods, multidict_methods},
    {Py_tp_init, multidict_tp_init},
    {Py_tp_alloc, PyType_GenericAlloc},
    {Py_tp_new, multidict_tp_new},
    {Py_tp_free, PyObject_GC_Del},

#if PY_VERSION_HEX >= 0x030e00f0
    {Py_tp_vectorcall, multidict_tp_vectorcall},
#endif
#ifndef MANAGED_WEAKREFS
    {Py_tp_members, multidict_members},
#endif
    {0, NULL},
};

static PyType_Spec multidict_spec = {
    .name = "multidict._multidict.MultiDict",
    .basicsize = sizeof(MultiDictObject),
    .flags =
        (Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE | Py_TPFLAGS_IMMUTABLETYPE
#ifdef MANAGED_WEAKREFS
         | Py_TPFLAGS_MANAGED_WEAKREF
#endif
         | Py_TPFLAGS_HAVE_GC),
    .slots = multidict_slots,
};

/******************** CIMultiDict ********************/

static PyObject*
cimultidict_tp_new(PyTypeObject* type, PyObject* args, PyObject* kwds)
{
    MultiDictObject* self =
        (MultiDictObject*)multidict_tp_new(type, args, kwds);
    if (self == NULL) {
        return NULL;
    }
    self->is_ci = true;
    return (PyObject*)self;
}

PyDoc_STRVAR(
    cimultidict_doc,
    "Dictionary with the support for duplicate case-insensitive keys.");

static PyType_Slot cimultidict_slots[] = {
    {Py_tp_doc, (void*)cimultidict_doc},
    /* The same table as MultiDict, listed again so the descriptors are
       bound to CIMultiDict: CPython's CALL_METHOD_DESCRIPTOR_* guards
       on Py_IS_TYPE(self, descr->d_type) and deopts every call whose
       descriptor was inherited from a base type. */
    {Py_tp_methods, multidict_methods},
    {Py_tp_new, cimultidict_tp_new},
#if PY_VERSION_HEX >= 0x030e00f0
    {Py_tp_vectorcall, multidict_tp_vectorcall},
#endif
    {0, NULL},
};

static PyType_Spec cimultidict_spec = {
    .name = "multidict._multidict.CIMultiDict",
    .basicsize = sizeof(MultiDictObject),
    .flags =
        (Py_TPFLAGS_DEFAULT | Py_TPFLAGS_IMMUTABLETYPE | Py_TPFLAGS_BASETYPE),
    .slots = cimultidict_slots,
};

/******************** MultiDictProxy ********************/

COLD static int
_err_proxy_target(bool is_ci, PyObject* arg)
{
    PyErr_Format(PyExc_TypeError,
                 "ctor requires %s or %s instance, not <class '%s'>",
                 is_ci ? "CIMultiDict" : "MultiDict",
                 is_ci ? "CIMultiDictProxy" : "MultiDictProxy",
                 Py_TYPE(arg)->tp_name);
    return -1;
}

static int
_multidict_proxy_set_target(mod_state* state, MultiDictProxyObject* self,
                            bool is_ci, PyObject* arg)
{
    MultiDictObject* md = multidict_proxy_target(state, arg, is_ci);
    if (md == NULL) {
        return _err_proxy_target(is_ci, arg);
    }
    Py_XDECREF(swap_proxy_target(self, md));
    return 0;
}

COLD static int
_err_proxy_init_args(bool missing_arg)
{
    if (missing_arg) {
        PyErr_Format(
            PyExc_TypeError,
            "__init__() missing 1 required positional argument: 'arg'");
    } else {
        PyErr_Format(PyExc_TypeError,
                     "__init__() doesn't accept keyword arguments");
    }
    return -1;
}

/* Tail-called by both proxy classes' __init__(). */
static int
_multidict_proxy_init(MultiDictProxyObject* self, PyObject* args,
                      PyObject* kwds, const char* name, bool is_ci)
{
    mod_state* state = get_mod_state_by_def((PyObject*)self);
    PyObject* arg = NULL;

    if (!PyArg_UnpackTuple(args, name, 0, 1, &arg)) {
        return -1;
    }
    if (arg == NULL || (kwds != NULL && PyDict_GET_SIZE(kwds) != 0)) {
        return _err_proxy_init_args(arg == NULL);
    }
    return _multidict_proxy_set_target(state, self, is_ci, arg);
}

static int
multidict_proxy_tp_init(MultiDictProxyObject* self, PyObject* args,
                        PyObject* kwds)
{
    return _multidict_proxy_init(
        self, args, kwds, "multidict._multidict.MultiDictProxy", false);
}

/* Takes the target too, so that a proxy built by __new__() alone, without
   __init__(), never forwards to a NULL multidict.  A subclass that overrides
   __init__() may convert its arguments there, so it gets an empty multidict
   instead of an error until its __init__() sets the target.  Cold: the
   proxy types themselves are constructed through tp_vectorcall. */
COLD static PyObject*
_multidict_proxy_new(PyTypeObject* type, PyObject* args, PyObject* kwds,
                     initproc init, bool is_ci)
{
    PyObject* self = type->tp_alloc(type, 0);
    if (self == NULL) {
        return NULL;
    }
    if (type->tp_init == init) {
        if (init(self, args, kwds) < 0) {
            goto fail;
        }
        return self;
    }
    mod_state* state = get_mod_state_by_def(self);
    PyObject* md = NULL;
    if (PyTuple_GET_SIZE(args) == 1 &&
        (kwds == NULL || PyDict_GET_SIZE(kwds) == 0)) {
        md = (PyObject*)multidict_proxy_target(
            state, PyTuple_GET_ITEM(args, 0), is_ci);
    }
    if (md == NULL) {
        md = PyObject_CallNoArgs((PyObject*)(is_ci ? state->CIMultiDictType
                                                   : state->MultiDictType));
        if (md == NULL) {
            goto fail;
        }
    }
    init_proxy_target((MultiDictProxyObject*)self, (MultiDictObject*)md);
    return self;
fail:
    Py_DECREF(self);
    return NULL;
}

static PyObject*
multidict_proxy_tp_new(PyTypeObject* type, PyObject* args, PyObject* kwds)
{
    return _multidict_proxy_new(
        type, args, kwds, (initproc)multidict_proxy_tp_init, false);
}

/* tp_vectorcall is never inherited: `type` is MultiDictProxy or
   CIMultiDictProxy. */
static PyObject*
multidict_proxy_tp_vectorcall(PyObject* type, PyObject* const* args,
                              size_t nargsf, PyObject* kwnames)
{
    PyTypeObject* tp = (PyTypeObject*)type;
    Py_ssize_t nargs = PyVectorcall_NARGS(nargsf);

    if (kwnames != NULL && PyTuple_GET_SIZE(kwnames) > 0) {
        PyErr_Format(PyExc_TypeError,
                     "%s() doesn't accept keyword arguments",
                     tp->tp_name);
        return NULL;
    }
    if (nargs == 0) {
        PyErr_Format(PyExc_TypeError,
                     "%s() missing 1 required positional argument: 'arg'",
                     tp->tp_name);
        return NULL;
    }
    if (nargs > 1) {
        PyErr_Format(PyExc_TypeError,
                     "%s() takes 1 positional argument but %zd were given",
                     tp->tp_name,
                     nargs);
        return NULL;
    }

    PyObject* mod = PyType_GetModuleByDef(tp, &multidict_module);
    if (mod == NULL) {
        return NULL;
    }
    mod_state* state = get_mod_state(mod);
    bool is_ci = tp == state->CIMultiDictProxyType;

    MultiDictProxyObject* self =
        (MultiDictProxyObject*)md_shell_alloc(state, tp);
    if (self == NULL) {
        return NULL;
    }
    MultiDictObject* md = multidict_proxy_target(state, args[0], is_ci);
    if (md == NULL) {
        Py_DECREF(self);
        _err_proxy_target(is_ci, args[0]);
        return NULL;
    }
    init_proxy_target(self, md);
    return (PyObject*)self;
}

static PyObject*
multidict_proxy_getall(MultiDictProxyObject* self, PyObject* const* args,
                       Py_ssize_t nargs, PyObject* kwnames)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_getall(md, args, nargs, kwnames);
    Py_DECREF(md);
    return ret;
}

static PyObject*
multidict_proxy_getone(MultiDictProxyObject* self, PyObject* const* args,
                       Py_ssize_t nargs, PyObject* kwnames)
{
    MultiDictObject* md = acquire_proxy_target(self);
    PyObject* ret = multidict_getone(md, args, nargs, kwnames);
    release_proxy_target(md);
    return ret;
}

static PyObject*
multidict_proxy_get(MultiDictProxyObject* self, PyObject* const* args,
                    Py_ssize_t nargs, PyObject* kwnames)
{
    MultiDictObject* md = acquire_proxy_target(self);
    PyObject* ret = multidict_get(md, args, nargs, kwnames);
    release_proxy_target(md);
    return ret;
}

static PyObject*
multidict_proxy_keys(MultiDictProxyObject* self)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_keysview_new(md);
    Py_DECREF(md);
    return ret;
}

static PyObject*
multidict_proxy_items(MultiDictProxyObject* self)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_itemsview_new(md);
    Py_DECREF(md);
    return ret;
}

static PyObject*
multidict_proxy_values(MultiDictProxyObject* self)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_valuesview_new(md);
    Py_DECREF(md);
    return ret;
}

static PyObject*
multidict_proxy_copy(MultiDictProxyObject* self)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_copy(md);
    Py_DECREF(md);
    return ret;
}

static PyObject*
multidict_proxy_reduce(MultiDictProxyObject* self)
{
    PyErr_Format(
        PyExc_TypeError, "can't pickle %s objects", Py_TYPE(self)->tp_name);

    return NULL;
}

static PyObject*
multidict_proxy_to_dict(MultiDictProxyObject* self)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_to_dict(md);
    Py_DECREF(md);
    return ret;
}

static Py_ssize_t
multidict_proxy_mp_length(MultiDictProxyObject* self)
{
    MultiDictObject* md = acquire_proxy_target(self);
    Py_ssize_t ret = md_len(md);
    release_proxy_target(md);
    return ret;
}

static PyObject*
multidict_proxy_mp_subscript(MultiDictProxyObject* self, PyObject* key)
{
    MultiDictObject* md = acquire_proxy_target(self);
    PyObject* ret = multidict_mp_subscript(md, key);
    release_proxy_target(md);
    return ret;
}

static int
multidict_proxy_sq_contains(MultiDictProxyObject* self, PyObject* key)
{
    MultiDictObject* md = acquire_proxy_target(self);
    int ret = multidict_sq_contains(md, key);
    release_proxy_target(md);
    return ret;
}

static PyObject*
multidict_proxy_tp_iter(MultiDictProxyObject* self)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_keys_iter_new(md, 0);
    Py_DECREF(md);
    return ret;
}

static PyObject*
multidict_proxy_tp_richcompare(MultiDictProxyObject* self, PyObject* other,
                               int op)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = multidict_tp_richcompare(md, other, op);
    Py_DECREF(md);
    return ret;
}

static void
multidict_proxy_tp_dealloc(MultiDictProxyObject* self)
{
    PyTypeObject* tp = Py_TYPE(self);
    PyObject_GC_UnTrack(self);
    PyObject_ClearWeakRefs((PyObject*)self);
    /* The pool is reached through the proxied multidict, so a proxy the
       GC already cleared is freed rather than pooled. */
    MultiDictObject* md = self->md;
    bool pooled = md != NULL && md_shell_recycle(md->state, (PyObject*)self);
    Py_XDECREF(md);
    if (!pooled) {
        tp->tp_free((PyObject*)self);
    }
    Py_DECREF(tp);
}

static int
multidict_proxy_tp_traverse(MultiDictProxyObject* self, visitproc visit,
                            void* arg)
{
    Py_VISIT(Py_TYPE(self));
    Py_VISIT(self->md);
    return 0;
}

static int
multidict_proxy_tp_clear(MultiDictProxyObject* self)
{
    Py_CLEAR(self->md);
    return 0;
}

static PyObject*
multidict_proxy_tp_repr(MultiDictProxyObject* self)
{
    MultiDictObject* md = get_proxy_target(self);
    PyObject* ret = md_repr(md, (PyObject*)self, true, true);
    Py_DECREF(md);
    return ret;
}

static PyMethodDef multidict_proxy_methods[] = {
    {"getall",
     (PyCFunction)multidict_proxy_getall,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_getall_doc},
    {"getone",
     (PyCFunction)multidict_proxy_getone,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_getone_doc},
    {"get",
     (PyCFunction)multidict_proxy_get,
     METH_FASTCALL | METH_KEYWORDS,
     multidict_get_doc},
    {"keys",
     (PyCFunction)multidict_proxy_keys,
     METH_NOARGS,
     multidict_keys_doc},
    {"items",
     (PyCFunction)multidict_proxy_items,
     METH_NOARGS,
     multidict_items_doc},
    {"values",
     (PyCFunction)multidict_proxy_values,
     METH_NOARGS,
     multidict_values_doc},
    {"copy",
     (PyCFunction)multidict_proxy_copy,
     METH_NOARGS,
     multidict_copy_doc},
    {"__reduce__", (PyCFunction)multidict_proxy_reduce, METH_NOARGS, NULL},
    {"__class_getitem__",
     (PyCFunction)Py_GenericAlias,
     METH_O | METH_CLASS,
     NULL},
    {"to_dict",
     (PyCFunction)multidict_proxy_to_dict,
     METH_NOARGS,
     multidict_to_dict_doc},
    {NULL, NULL} /* sentinel */
};

PyDoc_STRVAR(multidict_proxy_doc, "Read-only proxy for MultiDict instance.");

#ifndef MANAGED_WEAKREFS
static PyMemberDef multidict_proxy_members[] = {
    {"__weaklistoffset__",
     Py_T_PYSSIZET,
     offsetof(MultiDictProxyObject, weaklist),
     Py_READONLY},
    {NULL} /* Sentinel */
};
#endif

static PyType_Slot multidict_proxy_slots[] = {
    {Py_tp_dealloc, multidict_proxy_tp_dealloc},
    {Py_tp_repr, multidict_proxy_tp_repr},
    {Py_tp_doc, (void*)multidict_proxy_doc},

    {Py_sq_contains, multidict_proxy_sq_contains},
    {Py_mp_length, multidict_proxy_mp_length},
    {Py_mp_subscript, multidict_proxy_mp_subscript},

    {Py_tp_traverse, multidict_proxy_tp_traverse},
    {Py_tp_clear, multidict_proxy_tp_clear},
    {Py_tp_richcompare, multidict_proxy_tp_richcompare},
    {Py_tp_iter, multidict_proxy_tp_iter},
    {Py_tp_methods, multidict_proxy_methods},
    {Py_tp_init, multidict_proxy_tp_init},
    {Py_tp_alloc, PyType_GenericAlloc},
    {Py_tp_new, multidict_proxy_tp_new},
    {Py_tp_free, PyObject_GC_Del},

#if PY_VERSION_HEX >= 0x030e00f0
    {Py_tp_vectorcall, multidict_proxy_tp_vectorcall},
#endif
#ifndef MANAGED_WEAKREFS
    {Py_tp_members, multidict_proxy_members},
#endif
    {0, NULL},
};

static PyType_Spec multidict_proxy_spec = {
    .name = "multidict._multidict.MultiDictProxy",
    .basicsize = sizeof(MultiDictProxyObject),
    .flags =
        (Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE | Py_TPFLAGS_IMMUTABLETYPE
#ifdef MANAGED_WEAKREFS
         | Py_TPFLAGS_MANAGED_WEAKREF
#endif
         | Py_TPFLAGS_HAVE_GC),
    .slots = multidict_proxy_slots,
};

/******************** CIMultiDictProxy ********************/

static int
cimultidict_proxy_tp_init(MultiDictProxyObject* self, PyObject* args,
                          PyObject* kwds)
{
    return _multidict_proxy_init(
        self, args, kwds, "multidict._multidict.CIMultiDictProxy", true);
}

static PyObject*
cimultidict_proxy_tp_new(PyTypeObject* type, PyObject* args, PyObject* kwds)
{
    return _multidict_proxy_new(
        type, args, kwds, (initproc)cimultidict_proxy_tp_init, true);
}

PyDoc_STRVAR(cimultidict_proxy_doc,
             "Read-only proxy for CIMultiDict instance.");

static PyType_Slot cimultidict_proxy_slots[] = {
    {Py_tp_doc, (void*)cimultidict_proxy_doc},
    {Py_tp_methods, multidict_proxy_methods},  // see cimultidict_slots
    {Py_tp_new, cimultidict_proxy_tp_new},
    {Py_tp_init, cimultidict_proxy_tp_init},
#if PY_VERSION_HEX >= 0x030e00f0
    {Py_tp_vectorcall, multidict_proxy_tp_vectorcall},
#endif
    {0, NULL},
};

static PyType_Spec cimultidict_proxy_spec = {
    .name = "multidict._multidict.CIMultiDictProxy",
    .basicsize = sizeof(MultiDictProxyObject),
    .flags =
        (Py_TPFLAGS_DEFAULT | Py_TPFLAGS_IMMUTABLETYPE | Py_TPFLAGS_BASETYPE),
    .slots = cimultidict_proxy_slots,
};

/******************** Other functions ********************/

static PyObject*
getversion(PyObject* self, PyObject* arg)
{
    mod_state* state = get_mod_state(self);
    MultiDictObject* hold;
    MultiDictObject* md = resolve_any_multidict(state, arg, &hold);
    if (md == NULL) {
        PyErr_Format(PyExc_TypeError, "unexpected type");
        return NULL;
    }
    uint64_t version = load_version(md);
    Py_XDECREF(hold);
    return PyLong_FromUnsignedLongLong(version);
}

/******************** Module ********************/

static int
module_traverse(PyObject* mod, visitproc visit, void* arg)
{
    mod_state* state = get_mod_state(mod);

    Py_VISIT(state->IStrType);

    Py_VISIT(state->MultiDictType);
    Py_VISIT(state->CIMultiDictType);
    Py_VISIT(state->MultiDictProxyType);
    Py_VISIT(state->CIMultiDictProxyType);

    Py_VISIT(state->KeysViewType);
    Py_VISIT(state->ItemsViewType);
    Py_VISIT(state->ValuesViewType);

    Py_VISIT(state->KeysIterType);
    Py_VISIT(state->ItemsIterType);
    Py_VISIT(state->ValuesIterType);

    Py_VISIT(state->str_canonical);
    Py_VISIT(state->str_lower);
    Py_VISIT(state->str_name);
    Py_VISIT(state->str_key);
    Py_VISIT(state->str_default);
    Py_VISIT(state->str_value);
    Py_VISIT(state->str_items);
    Py_VISIT(state->str_keys);
    Py_VISIT(state->none);
    Py_VISIT(state->str_get);
    Py_VISIT(state->sentinel);
    Py_VISIT(state->mapping_abc);
    Py_VISIT(state->set_abc);

    return 0;
}

static void
drain_pools(mod_state* state)
{
    htkeys_pools_clear(state->htkeys_pools);
    /* Callers must drain before releasing the types: PyObject_GC_Del()
       reads a shell's type to find the start of its allocation. */
    pool_clear(&state->view_pool, PyObject_GC_Del);
    pool_clear(&state->iter_pool, PyObject_GC_Del);
    pool_clear(&state->md_pool, PyObject_GC_Del);
    pool_clear(&state->proxy_pool, PyObject_GC_Del);
}

/* Capacity 0 turns every push into a miss, so nothing is parked after
   the types are released: a shell parked then would outlive the type
   the drain needs to free it, and objects still being torn down would
   have their tables parked in a pool nothing drains again. */
static void
close_pools(mod_state* state)
{
    for (int i = 0; i < HTKEYS_POOLS; i++) {
        pool_init(state->htkeys_pools + i, 0);
    }
    pool_init(&state->view_pool, 0);
    pool_init(&state->iter_pool, 0);
    pool_init(&state->md_pool, 0);
    pool_init(&state->proxy_pool, 0);
}

/* A warm pool lets an operation run without calling the allocator at
   all, which hides it from a test that injects an allocation failure to
   check the recovery path. Draining first puts that path back in reach.
   For tests only, like getversion(). */
COLD static PyObject*
freelist_clear(PyObject* mod, PyObject* Py_UNUSED(ignored))
{
    drain_pools(get_mod_state(mod));
    Py_RETURN_NONE;
}

/* Lets a test put a version above 2**32 without 2**32 mutations. For
   tests only, like getversion(). */
static PyObject*
setversion(PyObject* mod, PyObject* args)
{
    PyObject* arg;
    unsigned long long version;
    if (!PyArg_ParseTuple(args, "OK", &arg, &version)) {
        return NULL;
    }
    if (!AnyMultiDict_Check(get_mod_state(mod), arg)) {
        PyErr_Format(PyExc_TypeError, "unexpected type");
        return NULL;
    }
    MultiDictObject* md = (MultiDictObject*)arg;
    Py_BEGIN_CRITICAL_SECTION(md);
    store_version(md, (uint64_t)version);
    Py_END_CRITICAL_SECTION();
    Py_RETURN_NONE;
}

static int
module_clear(PyObject* mod)
{
    mod_state* state = get_mod_state(mod);

    drain_pools(state);
    close_pools(state);

    Py_CLEAR(state->IStrType);

    Py_CLEAR(state->MultiDictType);
    Py_CLEAR(state->CIMultiDictType);
    Py_CLEAR(state->MultiDictProxyType);
    Py_CLEAR(state->CIMultiDictProxyType);

    Py_CLEAR(state->KeysViewType);
    Py_CLEAR(state->ItemsViewType);
    Py_CLEAR(state->ValuesViewType);

    Py_CLEAR(state->KeysIterType);
    Py_CLEAR(state->ItemsIterType);
    Py_CLEAR(state->ValuesIterType);

    Py_CLEAR(state->str_canonical);
    Py_CLEAR(state->str_lower);
    Py_CLEAR(state->str_name);
    Py_CLEAR(state->str_key);
    Py_CLEAR(state->str_default);
    Py_CLEAR(state->str_value);
    Py_CLEAR(state->str_items);
    Py_CLEAR(state->str_keys);
    Py_CLEAR(state->none);
    Py_CLEAR(state->str_get);
    Py_CLEAR(state->sentinel);
    Py_CLEAR(state->mapping_abc);
    Py_CLEAR(state->set_abc);

    /* Plain function and context pointers, so a memset rather than a
       decref loop. No live multidict can reach a freed slot table anyway:
       each heap type holds a reference to the module and each instance
       one to its type, so the state outlives them all. */
    memset(state->watchers, 0, sizeof(state->watchers));
    memset(state->watcher_data, 0, sizeof(state->watcher_data));
    memset(state->watcher_generation, 0, sizeof(state->watcher_generation));

    return 0;
}

COLD static void
module_free(void* mod)
{
    (void)module_clear((PyObject*)mod);
}

static PyMethodDef module_methods[] = {
    {"getversion", (PyCFunction)getversion, METH_O},
    {"_freelist_clear", (PyCFunction)freelist_clear, METH_NOARGS},
    {"_setversion", (PyCFunction)setversion, METH_VARARGS},
    {NULL, NULL} /* sentinel */
};

/* One of the four mapping types, a subclass of `base` if there is one. */
static PyTypeObject*
_multidict_new_type(PyObject* mod, PyType_Spec* spec, PyTypeObject* base,
                    vectorcallfunc vectorcall)
{
    PyTypeObject* tp =
        (PyTypeObject*)PyType_FromModuleAndSpec(mod, spec, (PyObject*)base);
#if PY_VERSION_HEX < 0x030e00f0
    /* 3.14+ sets this via the Py_tp_vectorcall slot instead: MultiDict(...)
       construction behaves like tp_new + tp_init, but reads its arguments
       directly off the vectorcall stack instead of requiring type_call()
       to first pack them into an args tuple and a kwargs dict. */
    if (tp != NULL) {
        tp->tp_vectorcall = vectorcall;
    }
#else
    (void)vectorcall;
#endif
    return tp;
}

static int
module_exec(PyObject* mod)
{
    mod_state* state = get_mod_state(mod);
    state->mod = mod;

    htkeys_pools_init(state->htkeys_pools);
    pool_init(&state->view_pool, POOL_MAX_DEPTH);
    pool_init(&state->iter_pool, POOL_MAX_DEPTH);
    pool_init(&state->md_pool, POOL_MAX_DEPTH);
    pool_init(&state->proxy_pool, POOL_MAX_DEPTH);

    static const struct {
        size_t offset;
        const char* text;
    } interned[] = {
        {offsetof(mod_state, str_lower), "lower"},
        {offsetof(mod_state, str_canonical), "_canonical"},
        {offsetof(mod_state, str_name), "__name__"},
        {offsetof(mod_state, str_key), "key"},
        {offsetof(mod_state, str_default), "default"},
        {offsetof(mod_state, str_value), "value"},
        {offsetof(mod_state, str_items), "items"},
        {offsetof(mod_state, str_keys), "keys"},
        {offsetof(mod_state, str_get), "get"},
    };
    for (size_t i = 0; i < Py_ARRAY_LENGTH(interned); i++) {
        PyObject* str = PyUnicode_InternFromString(interned[i].text);
        if (str == NULL) {
            return -1;
        }
        *(PyObject**)((char*)state + interned[i].offset) = str;
    }
    state->none = Py_GetConstant(Py_CONSTANT_NONE);
    if (state->none == NULL) {
        return -1;
    }
    state->sentinel = PyObject_CallNoArgs((PyObject*)&PyBaseObject_Type);
    if (state->sentinel == NULL) {
        return -1;
    }
    PyObject* abc = PyImport_ImportModule("collections.abc");
    if (abc == NULL) {
        return -1;
    }
    state->mapping_abc = PyObject_GetAttrString(abc, "Mapping");
    if (state->mapping_abc == NULL) {
        Py_DECREF(abc);
        return -1;
    }
    state->set_abc = PyObject_GetAttrString(abc, "Set");
    Py_DECREF(abc);
    if (state->set_abc == NULL) {
        return -1;
    }

    if (multidict_views_init(mod, state) < 0) {
        return -1;
    }

    if (multidict_iter_init(mod, state) < 0) {
        return -1;
    }

    if (istr_init(mod, state) < 0) {
        return -1;
    }

    state->MultiDictType = _multidict_new_type(
        mod, &multidict_spec, NULL, multidict_tp_vectorcall);
    if (state->MultiDictType == NULL) {
        return -1;
    }
    state->CIMultiDictType = _multidict_new_type(
        mod, &cimultidict_spec, state->MultiDictType, multidict_tp_vectorcall);
    if (state->CIMultiDictType == NULL) {
        return -1;
    }
    state->MultiDictProxyType = _multidict_new_type(
        mod, &multidict_proxy_spec, NULL, multidict_proxy_tp_vectorcall);
    if (state->MultiDictProxyType == NULL) {
        return -1;
    }
    state->CIMultiDictProxyType =
        _multidict_new_type(mod,
                            &cimultidict_proxy_spec,
                            state->MultiDictProxyType,
                            multidict_proxy_tp_vectorcall);
    if (state->CIMultiDictProxyType == NULL) {
        return -1;
    }

    PyTypeObject* const exported[] = {
        state->IStrType,
        state->MultiDictType,
        state->CIMultiDictType,
        state->MultiDictProxyType,
        state->CIMultiDictProxyType,
        state->ItemsViewType,
        state->KeysViewType,
        state->ValuesViewType,
    };
    for (size_t i = 0; i < Py_ARRAY_LENGTH(exported); i++) {
        if (PyModule_AddType(mod, exported[i]) < 0) {
            return -1;
        }
    }

    PyObject* capsule = new_capsule(state);
    if (capsule == NULL) {
        return -1;
    }
    if (PyModule_Add(mod, MultiDict_CAPI_NAME, capsule) < 0) {
        return -1;
    }

    return 0;
}

static struct PyModuleDef_Slot module_slots[] = {
    {Py_mod_exec, module_exec},
#if PY_VERSION_HEX >= 0x030c00f0
    {Py_mod_multiple_interpreters, Py_MOD_PER_INTERPRETER_GIL_SUPPORTED},
#endif
#if PY_VERSION_HEX >= 0x030d00f0
    {Py_mod_gil, Py_MOD_GIL_NOT_USED},
#endif
    {0, NULL},
};

static PyModuleDef multidict_module = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "_multidict",
    .m_size = sizeof(mod_state),
    .m_methods = module_methods,
    .m_slots = module_slots,
    .m_traverse = module_traverse,
    .m_clear = module_clear,
    .m_free = (freefunc)module_free,
};

PyMODINIT_FUNC
PyInit__multidict(void)
{
    return PyModuleDef_Init(&multidict_module);
}

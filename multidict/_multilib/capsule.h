#ifndef _MULTIDICT_CAPSULE_H
#define _MULTIDICT_CAPSULE_H

#ifdef __cplusplus
extern "C" {
#endif

#include "../multidict_capi_struct.h"
#include "dict.h"
#include "hashtable.h"
#include "state.h"
#include "watch.h"

#define __MULTIDICT_VALIDATION_CHECK(SELF, STATE, ON_FAIL)           \
    if (!MultiDict_Check(((mod_state*)STATE), (SELF))) {             \
        PyErr_Format(PyExc_TypeError,                                \
                     #SELF " should be a MultiDict instance not %s", \
                     Py_TYPE(SELF)->tp_name);                        \
        return ON_FAIL;                                              \
    }

// Read-only entry points accept a MultiDict, CIMultiDict, MultiDictProxy or
// CIMultiDictProxy alike, unlike __MULTIDICT_VALIDATION_CHECK above (used by
// the mutators, which reject proxies since there is nothing to mutate
// through a read-only view). A proxy's target comes with a reference in
// HOLD, which the caller drops.
#define __MULTIDICT_RESOLVE_ANY(SELF, STATE, MD, HOLD, ON_FAIL)            \
    (MD) = resolve_any_multidict(((mod_state*)STATE), (SELF), &(HOLD));    \
    if (UNLIKELY((MD) == NULL)) {                                          \
        PyErr_Format(PyExc_TypeError,                                      \
                     #SELF                                                 \
                     " should be a MultiDict, CIMultiDict, "               \
                     "MultiDictProxy or CIMultiDictProxy instance not %s", \
                     Py_TYPE(SELF)->tp_name);                              \
        return ON_FAIL;                                                    \
    }

/* ================= istr ================= */

static PyTypeObject*
IStr_GetType(void* state_)
{
    mod_state* state = (mod_state*)state_;
    return (PyTypeObject*)Py_NewRef(state->IStrType);
}

static PyObject*
IStr_FromUnicode(void* state_, PyObject* str)
{
    mod_state* state = (mod_state*)state_;
    if (UNLIKELY(!PyUnicode_Check(str))) {
        PyErr_Format(PyExc_TypeError,
                     "str argument should be a str instance not %s",
                     Py_TYPE(str)->tp_name);
        return NULL;
    }
    // Matches istr(existing_istr): return the same object, not a copy.
    if (IStr_CheckExact(state, str)) {
        return Py_NewRef(str);
    }
    PyObject* canonical = PyObject_CallMethodOneArg(
        (PyObject*)&PyUnicode_Type, state->str_lower, str);
    if (UNLIKELY(canonical == NULL)) {
        return NULL;
    }
    PyObject* ret = IStr_New(state, str, canonical);
    Py_DECREF(canonical);
    return ret;
}

/* ================= Version counter ================= */

static uint64_t
MultiDict_GetVersion(void* state_, PyObject* self)
{
    MultiDictObject *md, *hold;
    __MULTIDICT_RESOLVE_ANY(self, state_, md, hold, 0);
    uint64_t version = load_version(md);
    Py_XDECREF(hold);
    return version;
}

/* ==== MultiDict / CIMultiDict / proxy type objects ==== */

static PyTypeObject*
MultiDict_GetType(void* state_)
{
    mod_state* state = (mod_state*)state_;
    return (PyTypeObject*)Py_NewRef(state->MultiDictType);
}

static PyTypeObject*
CIMultiDict_GetType(void* state_)
{
    mod_state* state = (mod_state*)state_;
    return (PyTypeObject*)Py_NewRef(state->CIMultiDictType);
}

static PyTypeObject*
MultiDictProxy_GetType(void* state_)
{
    mod_state* state = (mod_state*)state_;
    return (PyTypeObject*)Py_NewRef(state->MultiDictProxyType);
}

static PyTypeObject*
CIMultiDictProxy_GetType(void* state_)
{
    mod_state* state = (mod_state*)state_;
    return (PyTypeObject*)Py_NewRef(state->CIMultiDictProxyType);
}

/* ================= Constructors ================= */

static PyObject*
_md_new(mod_state* state, PyTypeObject* tp, bool is_ci,
        Py_ssize_t prealloc_size)
{
    MultiDictObject* md = md_shell_new(state, tp);
    if (UNLIKELY(md == NULL)) {
        return NULL;
    }
    if (UNLIKELY(md_init(md, is_ci, prealloc_size, KIND_COMPACT) < 0)) {
        Py_DECREF(md);
        return NULL;
    }
    return (PyObject*)md;
}

static PyObject*
MultiDict_New(void* state_, Py_ssize_t prealloc_size)
{
    mod_state* state = (mod_state*)state_;
    return _md_new(state, state->MultiDictType, false, prealloc_size);
}

static PyObject*
CIMultiDict_New(void* state_, Py_ssize_t prealloc_size)
{
    mod_state* state = (mod_state*)state_;
    return _md_new(state, state->CIMultiDictType, true, prealloc_size);
}

static PyObject*
_proxy_new(mod_state* state, PyObject* arg, bool is_ci)
{
    MultiDictObject* md = multidict_proxy_target(state, arg, is_ci);
    if (UNLIKELY(md == NULL)) {
        const char* name = is_ci ? "CIMultiDict" : "MultiDict";
        PyErr_Format(PyExc_TypeError,
                     "%sProxy requires a %s or %sProxy instance, not %s",
                     name,
                     name,
                     name,
                     Py_TYPE(arg)->tp_name);
        return NULL;
    }
    MultiDictProxyObject* self = (MultiDictProxyObject*)md_shell_alloc(
        state,
        is_ci ? state->CIMultiDictProxyType : state->MultiDictProxyType);
    if (UNLIKELY(self == NULL)) {
        Py_DECREF(md);
        return NULL;
    }
    init_proxy_target(self, md);
    return (PyObject*)self;
}

static PyObject*
MultiDictProxy_New(void* state_, PyObject* arg)
{
    return _proxy_new((mod_state*)state_, arg, false);
}

static PyObject*
CIMultiDictProxy_New(void* state_, PyObject* arg)
{
    return _proxy_new((mod_state*)state_, arg, true);
}

/* ================= Getters ================= */

static Py_ssize_t
MultiDict_Size(void* state_, PyObject* self)
{
    MultiDictObject *md, *hold;
    __MULTIDICT_RESOLVE_ANY(self, state_, md, hold, -1);
    Py_ssize_t ret = md_len(md);
    Py_XDECREF(hold);
    return ret;
}

static int
MultiDict_Contains(void* state_, PyObject* self, PyObject* key)
{
    MultiDictObject *md, *hold;
    __MULTIDICT_RESOLVE_ANY(self, state_, md, hold, -1);
    int ret = md_contains(md, key);
    Py_XDECREF(hold);
    return ret;
}

static int
MultiDict_GetItem(void* state_, PyObject* self, PyObject* key,
                  PyObject** result)
{
    *result = NULL;
    MultiDictObject *md, *hold;
    __MULTIDICT_RESOLVE_ANY(self, state_, md, hold, -1);
    lookup_t found = md_get_one(md, key);
    Py_XDECREF(hold);
    *result = found.value;
    return found.result;
}

/* ================= Setters ================= */

// `MultiDict_Check` also accepts `CIMultiDict` (it is a subclass), so all six
// of these work against either type -- there is no separate CIMultiDict_Add,
// CIMultiDict_Clear, and so on. Unlike the getters above, none of these
// accept a MultiDictProxy/CIMultiDictProxy: proxies expose no mutating
// methods at the Python level either, so there is nothing to mutate through.

static int
MultiDict_Add(void* state_, PyObject* self, PyObject* key, PyObject* value)
{
    __MULTIDICT_VALIDATION_CHECK(self, state_, -1);
    return md_add((MultiDictObject*)self, key, value);
}

static int
MultiDict_Clear(void* state_, PyObject* self)
{
    __MULTIDICT_VALIDATION_CHECK(self, state_, -1);
    int ret;
    bool flush;
    Py_BEGIN_CRITICAL_SECTION(self);
    if (md_len((MultiDictObject*)self) != 0) {
        MD_WATCH_RECORD_SIMPLE((MultiDictObject*)self,
                               MultiDict_EVENT_CLEARED);
    }
    ret = md_clear((MultiDictObject*)self);
    flush = MD_WATCH_PENDING((MultiDictObject*)self);
    Py_END_CRITICAL_SECTION();
    MD_WATCH_FLUSH_IF((MultiDictObject*)self, flush);
    return ret;
}

static int
MultiDict_DelItem(void* state_, PyObject* self, PyObject* key)
{
    __MULTIDICT_VALIDATION_CHECK(self, state_, -1);
    return md_del((MultiDictObject*)self, key);
}

static int
MultiDict_Pop(void* state_, PyObject* self, PyObject* key, PyObject** result)
{
    *result = NULL;
    __MULTIDICT_VALIDATION_CHECK(self, state_, -1);
    return md_pop_one((MultiDictObject*)self, key, result);
}

static int
MultiDict_SetDefault(void* state_, PyObject* self, PyObject* key,
                     PyObject* default_value, PyObject** result)
{
    *result = NULL;
    __MULTIDICT_VALIDATION_CHECK(self, state_, -1);
    return md_set_default((MultiDictObject*)self, key, default_value, result);
}

static int
MultiDict_SetItem(void* state_, PyObject* self, PyObject* key, PyObject* value)
{
    __MULTIDICT_VALIDATION_CHECK(self, state_, -1);
    return md_replace((MultiDictObject*)self, key, value);
}

/* ================= Iteration ================= */

// `visitor` receives borrowed references: the walk holds a reference to each
// of `identity`/`key`/`value` for the duration of the visitor call and
// releases it right after, so none can be freed out from under the visitor
// even under Py_GIL_DISABLED -- the critical section held for the whole walk
// also blocks any other thread from mutating `md` in the meantime. `hash` is
// the identity's hash, the one the table stores for the entry. The
// foreach-key form passes the identity computed from `key`, and its hash,
// which compare equal to every visited entry's own.
//
// `visitor` must not call back into any method on the multidict
// being walked: both walks compare a version stamped at
// walk start against `md->version` on every step and raise
// "MultiDict is changed during iteration" the moment they diverge, so a
// reentrant mutation aborts the walk with a clear error instead of
// silently corrupting or hiding results.

static Py_ssize_t
_md_foreach_all(MultiDictObject* md, MultiDict_ItemVisitor visitor,
                void* user_data)
{
    Py_ssize_t count;
    Py_BEGIN_CRITICAL_SECTION(md);
    count = md_walk_all(md, true, visitor, user_data);
    ASSERT_CONSISTENT(md);
    Py_END_CRITICAL_SECTION();
    return count;
}

COLD static Py_ssize_t
_md_foreach_key(MultiDictObject* md, PyObject* key,
                MultiDict_ItemVisitor visitor, void* user_data)
{
    identity_hash_t ih = md_calc_identity_hash(md, key);
    PyObject* identity = ih.identity;
    Py_hash_t hash = ih.hash;
    if (UNLIKELY(identity == NULL)) {
        return -1;
    }
    Py_ssize_t count;
    Py_BEGIN_CRITICAL_SECTION(md);
    count = md_walk_with_hash(md, identity, hash, true, visitor, user_data);
    ASSERT_CONSISTENT(md);
    Py_END_CRITICAL_SECTION();
    Py_DECREF(identity);
    return count;
}

static Py_ssize_t
MultiDict_ForEach(void* state_, PyObject* self, PyObject* key,
                  MultiDict_ItemVisitor visitor, void* user_data)
{
    MultiDictObject *md, *hold;
    __MULTIDICT_RESOLVE_ANY(self, state_, md, hold, -1);
    Py_ssize_t ret = key == NULL
                         ? _md_foreach_all(md, visitor, user_data)
                         : _md_foreach_key(md, key, visitor, user_data);
    Py_XDECREF(hold);
    return ret;
}

/* ================= Watchers ================= */

/* AddWatcher() and ClearWatcher() serialize on watcher_mutex, and delivery
 * reads the slot table lock-free through freethreading.h, like CPython's
 * PyDict_AddWatcher(). MultiDict_Watch() and MultiDict_Unwatch() touch
 * only the target multidict under its critical section. So all four are
 * safe from any thread.
 */

#ifdef Py_GIL_DISABLED
#define _WATCHERS_LOCK(state) PyMutex_Lock(&(state)->watcher_mutex)
#define _WATCHERS_UNLOCK(state) PyMutex_Unlock(&(state)->watcher_mutex)
#else
#define _WATCHERS_LOCK(state) ((void)(state))
#define _WATCHERS_UNLOCK(state) ((void)(state))
#endif

static int
MultiDict_AddWatcher(void* state_, MultiDict_WatchCallback callback,
                     void* watcher_data)
{
    mod_state* state = (mod_state*)state_;
    if (UNLIKELY(callback == NULL)) {
        PyErr_SetString(PyExc_ValueError, "callback must not be NULL");
        return -1;
    }
    int ret = -1;
    _WATCHERS_LOCK(state);
    for (int watcher_id = 0; watcher_id < MULTIDICT_MAX_WATCHERS;
         watcher_id++) {
        if (load_watcher(state, watcher_id) == NULL) {
            publish_watcher(state, watcher_id, callback, watcher_data);
            ret = watcher_id;
            break;
        }
    }
    _WATCHERS_UNLOCK(state);
    if (UNLIKELY(ret < 0)) {
        PyErr_SetString(PyExc_RuntimeError,
                        "no more multidict watcher IDs available");
    }
    return ret;
}

// callers hold watcher_mutex
static bool
_watcher_registered(mod_state* state, int watcher_id)
{
    return watcher_id >= 0 && watcher_id < MULTIDICT_MAX_WATCHERS &&
           load_watcher(state, watcher_id) != NULL;
}

/* The generation is read under the same lock as the callback check, so a
   watch never pairs one registration's ID with another's generation. */
static int
_multidict_check_watcher_id(mod_state* state, int watcher_id,
                            uint64_t* generation)
{
    int ret = 0;
    _WATCHERS_LOCK(state);
    if (UNLIKELY(!_watcher_registered(state, watcher_id))) {
        ret = -1;
    } else if (generation != NULL) {
        *generation = load_watcher_generation(state, watcher_id);
    }
    _WATCHERS_UNLOCK(state);
    if (UNLIKELY(ret < 0)) {
        PyErr_Format(PyExc_ValueError, "invalid watcher ID %d", watcher_id);
    }
    return ret;
}

static int
MultiDict_ClearWatcher(void* state_, int watcher_id)
{
    mod_state* state = (mod_state*)state_;
    int ret = 0;
    _WATCHERS_LOCK(state);
    if (UNLIKELY(!_watcher_registered(state, watcher_id))) {
        ret = -1;
    } else {
        /* Multidicts still carrying the bit keep it: nothing enumerates
           them. The generation bump retires the bit instead, so it stays
           silent even once AddWatcher() hands this ID out again. */
        retire_watcher(state, watcher_id);
    }
    _WATCHERS_UNLOCK(state);
    if (UNLIKELY(ret < 0)) {
        PyErr_Format(PyExc_ValueError, "invalid watcher ID %d", watcher_id);
    }
    return ret;
}

static int
MultiDict_Watch(void* state_, int watcher_id, PyObject* self, void* user_data)
{
    MultiDictObject *md, *hold;
    __MULTIDICT_RESOLVE_ANY(self, state_, md, hold, -1);
    uint64_t generation;
    int ret = -1;
    if (UNLIKELY(_multidict_check_watcher_id(
                     (mod_state*)state_, watcher_id, &generation) < 0)) {
        goto done;
    }
    Py_BEGIN_CRITICAL_SECTION(md);
    /* Checked again under md's lock: a clear and re-registration of this
       ID can land after the check above, together with the new owner's
       own watch of md, which this one must not overwrite with a retired
       generation. Rejected as if it had come after the clear. */
    if (load_watcher_generation((mod_state*)state_, watcher_id) !=
        generation) {
        PyErr_Format(PyExc_ValueError, "invalid watcher ID %d", watcher_id);
        ret = -1;
    } else {
        ret = md_watch_attach(md, watcher_id, user_data, generation);
    }
    Py_END_CRITICAL_SECTION();
done:
    Py_XDECREF(hold);
    return ret;
}

static int
MultiDict_Unwatch(void* state_, int watcher_id, PyObject* self)
{
    MultiDictObject *md, *hold;
    __MULTIDICT_RESOLVE_ANY(self, state_, md, hold, -1);
    int ret = -1;
    if (UNLIKELY(_multidict_check_watcher_id(
                     (mod_state*)state_, watcher_id, NULL) < 0)) {
        goto done;
    }
    Py_BEGIN_CRITICAL_SECTION(md);
    md_watch_detach(md, watcher_id);
    Py_END_CRITICAL_SECTION();
    ret = 0;
done:
    Py_XDECREF(hold);
    return ret;
}

/* =================== Capsule ==================== */

static void
_capsule_free(MultiDict_CAPI* capi)
{
    PyMem_Free(capi);
}

static void
_capsule_destructor(PyObject* o)
{
    MultiDict_CAPI* capi =
        (MultiDict_CAPI*)PyCapsule_GetPointer(o, MultiDict_CAPSULE_NAME);
    _capsule_free(capi);
}

static PyObject*
new_capsule(mod_state* state)
{
    MultiDict_CAPI* capi =
        (MultiDict_CAPI*)PyMem_Malloc(sizeof(MultiDict_CAPI));
    if (UNLIKELY(capi == NULL)) {
        PyErr_NoMemory();
        return NULL;
    }
    capi->api_version = MultiDict_CAPI_VERSION;
    capi->state = state;

    capi->IStr_GetType = IStr_GetType;
    capi->IStr_FromUnicode = IStr_FromUnicode;

    capi->MultiDict_GetVersion = MultiDict_GetVersion;

    capi->MultiDict_GetType = MultiDict_GetType;
    capi->CIMultiDict_GetType = CIMultiDict_GetType;
    capi->MultiDictProxy_GetType = MultiDictProxy_GetType;
    capi->CIMultiDictProxy_GetType = CIMultiDictProxy_GetType;

    capi->MultiDict_New = MultiDict_New;
    capi->CIMultiDict_New = CIMultiDict_New;
    capi->MultiDictProxy_New = MultiDictProxy_New;
    capi->CIMultiDictProxy_New = CIMultiDictProxy_New;

    capi->MultiDict_Size = MultiDict_Size;
    capi->MultiDict_Contains = MultiDict_Contains;
    capi->MultiDict_GetItem = MultiDict_GetItem;

    capi->MultiDict_Add = MultiDict_Add;
    capi->MultiDict_Clear = MultiDict_Clear;
    capi->MultiDict_DelItem = MultiDict_DelItem;
    capi->MultiDict_Pop = MultiDict_Pop;
    capi->MultiDict_SetDefault = MultiDict_SetDefault;
    capi->MultiDict_SetItem = MultiDict_SetItem;

    capi->MultiDict_ForEach = MultiDict_ForEach;

    capi->MultiDict_AddWatcher = MultiDict_AddWatcher;
    capi->MultiDict_ClearWatcher = MultiDict_ClearWatcher;
    capi->MultiDict_Watch = MultiDict_Watch;
    capi->MultiDict_Unwatch = MultiDict_Unwatch;

    PyObject* ret =
        PyCapsule_New(capi, MultiDict_CAPSULE_NAME, _capsule_destructor);
    if (UNLIKELY(ret == NULL)) {
        _capsule_free(capi);
    }
    return ret;
}

#ifdef __cplusplus
}
#endif

#endif

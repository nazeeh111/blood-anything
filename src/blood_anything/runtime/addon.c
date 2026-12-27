// Node-API template. Resolve symbols in the exact bundle selected by bridge.mjs.
#define _GNU_SOURCE 1
#include <node_api.h>
#include <dlfcn.h>
#include <limits.h>
#include <stdlib.h>
#include <sys/stat.h>
#include "port.h"

#define FAIL(message) do { napi_throw_error(env, NULL, message); return NULL; } while (0)
#define CHECK(call) do { if ((call) != napi_ok) FAIL("Node-API operation failed"); } while (0)

struct ba_library {
    void *handle;
    __typeof__(&blood_last_trap_code) trap;
    __typeof__(&blood_last_trap_msg) message;
    /* signatures */
};

/* callbacks */

static void ba_release(void *opaque) {
    struct ba_library *lib = opaque;
    dlclose(lib->handle);
    free(lib);
}

// Refuse an interposed symbol or an unintended library before the first call.
static int ba_same_image(void *symbol, const struct stat *file) {
    Dl_info info;
    struct stat actual;
    return symbol && dladdr(symbol, &info) && stat(info.dli_fname, &actual) == 0 &&
           file->st_dev == actual.st_dev && file->st_ino == actual.st_ino;
}

#define BIND(field, name) do { \
    void *symbol = dlsym(lib->handle, name); \
    if (!ba_same_image(symbol, &file)) FAIL("unexpected Blood symbol: " name); \
    lib->field = (__typeof__(lib->field))symbol; \
} while (0)

static napi_value ba_open(napi_env env, napi_callback_info info) {
    size_t count = 1, len;
    napi_value path_value, result, f;
    char path[PATH_MAX];
    struct stat file;
    CHECK(napi_get_cb_info(env, info, &count, &path_value, NULL, NULL));
    if (count != 1) FAIL("expected the verified library path");
    CHECK(napi_get_value_string_utf8(env, path_value, NULL, 0, &len));
    if (len >= sizeof(path)) FAIL("library path too long");
    CHECK(napi_get_value_string_utf8(env, path_value, path, sizeof(path), &len));
    if (path[0] != '/' || stat(path, &file)) FAIL("library unavailable");

    struct ba_library *lib = calloc(1, sizeof(*lib));
    if (!lib) FAIL("cannot allocate function table");
    int flags = RTLD_NOW | RTLD_LOCAL;
#ifdef RTLD_NODELETE
    // Foreign threads can still have Blood thread-local destructors at exit.
    flags |= RTLD_NODELETE;
#endif
    lib->handle = dlopen(path, flags);
    if (!lib->handle) { free(lib); FAIL(dlerror()); }
    if (napi_add_env_cleanup_hook(env, ba_release, lib) != napi_ok) {
        ba_release(lib);
        FAIL("cannot retain the library");
    }

    BIND(trap, "blood_last_trap_code");
    BIND(message, "blood_last_trap_msg");
    CHECK(napi_create_object(env, &result));
    /* exports */
    return result;
}

NAPI_MODULE_INIT() {
    napi_value load;
    CHECK(napi_create_function(env, "load", NAPI_AUTO_LENGTH, ba_open, NULL, &load));
    return load;
}

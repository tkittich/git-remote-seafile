#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/time.h>
#include <time.h>

/* A clock that can step: the offset in seconds is read from /tmp/ft_offset at every call (no libfaketime in the image). */
static long off(void) {
    FILE *f = fopen("/tmp/ft_offset", "r");
    long v = 0;
    if (f) { if (fscanf(f, "%ld", &v) != 1) v = 0; fclose(f); }
    return v;
}
time_t time(time_t *t) {
    static time_t (*real)(time_t *) = 0;
    if (!real) real = dlsym(RTLD_NEXT, "time");
    time_t r = real(0) + off();
    if (t) *t = r;
    return r;
}
int gettimeofday(struct timeval *tv, void *tz) {
    static int (*real)(struct timeval *, void *) = 0;
    if (!real) real = dlsym(RTLD_NEXT, "gettimeofday");
    int r = real(tv, tz);
    if (tv) tv->tv_sec += off();
    return r;
}
int clock_gettime(clockid_t c, struct timespec *ts) {
    static int (*real)(clockid_t, struct timespec *) = 0;
    if (!real) real = dlsym(RTLD_NEXT, "clock_gettime");
    int r = real(c, ts);
    if (ts && (c == CLOCK_REALTIME || c == CLOCK_REALTIME_COARSE)) ts->tv_sec += off();
    return r;
}

/*
 * midpoint_sieve_core.c
 * Dynamic-thread 64-bit Montgomery midpoint sieve for N(k) = (k * mult) * 2^n
 * Compiles cleanly with GCC (-std=c11 -Wall -Wextra -Werror -Wpedantic), Clang, or MSVC x64.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdio.h>

#ifdef _WIN32
  #define WIN32_LEAN_AND_MEAN
  #include <windows.h>
  #include <process.h>
  #ifdef _MSC_VER
    #include <intrin.h>
  #endif
  #define EXPORT_API __declspec(dllexport)
#else
  #include <pthread.h>
  #define EXPORT_API __attribute__((visibility("default")))
#endif

static inline uint64_t atomic_fetch_add_u64(volatile uint64_t *ptr, uint64_t val) {
#if defined(_MSC_VER)
    return (uint64_t)InterlockedExchangeAdd64((volatile LONG64 *)ptr, (LONG64)val);
#else
    return __sync_fetch_and_add(ptr, val);
#endif
}

static inline void atomic_store_u64(volatile uint64_t *ptr, uint64_t val) {
#if defined(_MSC_VER)
    InterlockedExchange64((volatile LONG64 *)ptr, (LONG64)val);
#else
    __atomic_store_n(ptr, val, __ATOMIC_SEQ_CST);
#endif
}

static inline uint64_t atomic_load_u64(volatile uint64_t *ptr) {
#if defined(_MSC_VER)
    return (uint64_t)InterlockedCompareExchange64((volatile LONG64 *)ptr, 0, 0);
#else
    return __atomic_load_n(ptr, __ATOMIC_SEQ_CST);
#endif
}

static inline void mul64x64(uint64_t a, uint64_t b, uint64_t *hi, uint64_t *lo) {
#if defined(_MSC_VER) && defined(_M_X64)
    *lo = _umul128(a, b, hi);
#else
    __extension__ unsigned __int128 prod =
        (__extension__ (unsigned __int128)a) * (__extension__ (unsigned __int128)b);
    *lo = (uint64_t)prod;
    *hi = (uint64_t)(prod >> 64);
#endif
}

static inline uint64_t mont_nprime(uint64_t p) {
    uint64_t inv = p;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    return 0ULL - inv;
}

static inline uint64_t mont_mul(uint64_t a, uint64_t b, uint64_t p, uint64_t np0) {
    uint64_t hi, lo, m_hi, m_lo_unused;
    mul64x64(a, b, &hi, &lo);
    uint64_t m = lo * np0;
    mul64x64(m, p, &m_hi, &m_lo_unused);
    uint64_t t = hi + m_hi + (lo != 0ULL ? 1ULL : 0ULL);
    return (t >= p) ? (t - p) : t;
}

static inline uint64_t mod_inv_u64(uint64_t a, uint64_t p) {
    int64_t t = 0, newt = 1;
    uint64_t r = p, newr = a;
    while (newr != 0ULL) {
        uint64_t q = r / newr;
        int64_t tmp_t = t - (int64_t)q * newt;
        t = newt;
        newt = tmp_t;
        uint64_t tmp_r = r - q * newr;
        r = newr;
        newr = tmp_r;
    }
    if (t < 0) t += (int64_t)p;
    return (uint64_t)t;
}

static inline uint64_t inv_mult_2_pow_n_mod_p(uint64_t n, uint64_t mult, uint64_t p) {
    uint64_t acc = (mult == 1ULL) ? 1ULL : mod_inv_u64(mult % p, p);
    uint64_t e = n % (p - 1ULL);
    if (e == 0ULL) return acc;

    uint64_t np0 = mont_nprime(p);
    uint64_t r1 = (0ULL - p) % p;
    uint64_t base_m = (r1 & 1ULL) ? ((r1 + p) >> 1) : (r1 >> 1);

    while (e > 0ULL) {
        if (e & 1ULL) acc = mont_mul(acc, base_m, p, np0);
        e >>= 1;
        if (e > 0ULL) base_m = mont_mul(base_m, base_m, p, np0);
    }
    return acc;
}

static inline int is_self_divisor(uint64_t k, uint64_t mult, uint64_t n, uint64_t p, int sign) {
    if (n >= 64ULL) return 0;
    uint64_t target = (sign < 0) ? (p + 1ULL) : (p - 1ULL);
    uint64_t mask = (1ULL << n) - 1ULL;
    if ((target & mask) != 0ULL) return 0;
    uint64_t q = target >> n;
    if (q % mult != 0ULL) return 0;
    return (q / mult) == k;
}

static uint64_t ipow_sat(uint64_t base, uint32_t exp) {
    uint64_t res = 1ULL;
    for (uint32_t i = 0; i < exp; ++i) {
        if (base != 0ULL && res > UINT64_MAX / base) return UINT64_MAX;
        res *= base;
    }
    return res;
}

static uint64_t isqrt64(uint64_t x) {
    uint64_t r = (uint64_t)sqrt((double)x);
    while ((r + 1ULL) <= UINT64_MAX / (r + 1ULL) && (r + 1ULL) * (r + 1ULL) <= x) r++;
    while (r > 0ULL && (r > UINT64_MAX / r || r * r > x)) r--;
    return r;
}

static int is_exact_dth_power(uint64_t K, uint32_t d, uint64_t *root_out) {
    if (d < 2U) return 0;
    if (d == 2U) {
        uint64_t r = isqrt64(K);
        if (r * r == K) { *root_out = r; return 1; }
        return 0;
    }
    double approx = pow((double)K, 1.0 / (double)d);
    uint64_t r = (approx > 1.0) ? (uint64_t)(approx + 0.5) : 1ULL;
    uint64_t lo = (r > 2ULL) ? (r - 2ULL) : 1ULL;
    uint64_t hi = r + 2ULL;
    for (uint64_t cand = lo; cand <= hi; ++cand) {
        uint64_t pwr = ipow_sat(cand, d);
        if (pwr == K) { *root_out = cand; return 1; }
        if (pwr > K) break;
    }
    return 0;
}

static int factor_distinct_primes_u64(uint64_t n, uint32_t *out, int max_out) {
    int count = 0;
    uint64_t tmp = n;
    if ((tmp & 1ULL) == 0ULL) {
        if (count < max_out) out[count++] = 2U;
        while ((tmp & 1ULL) == 0ULL) tmp >>= 1;
    }
    for (uint64_t d = 3ULL; d * d <= tmp; d += 2ULL) {
        if (tmp % d == 0ULL) {
            if (count < max_out && d <= UINT32_MAX) out[count++] = (uint32_t)d;
            while (tmp % d == 0ULL) tmp /= d;
        }
    }
    if (tmp > 1ULL && tmp <= UINT32_MAX && count < max_out) {
        out[count++] = (uint32_t)tmp;
    }
    return count;
}

static uint32_t *generate_small_primes(uint32_t limit, size_t *count_out) {
    if (limit < 2U) { *count_out = 0; return NULL; }
    uint8_t *is_comp = (uint8_t *)calloc((size_t)limit + 1U, 1U);
    if (!is_comp) { *count_out = 0; return NULL; }
    uint64_t sq = isqrt64(limit);
    for (uint64_t p = 2ULL; p <= sq; ++p) {
        if (!is_comp[p]) {
            for (uint64_t m = p * p; m <= (uint64_t)limit; m += p) {
                is_comp[m] = 1U;
            }
        }
    }
    size_t cnt = 0;
    for (uint64_t i = 2ULL; i <= (uint64_t)limit; ++i) if (!is_comp[i]) cnt++;
    uint32_t *primes = (uint32_t *)malloc(cnt * sizeof(uint32_t));
    if (!primes) { free(is_comp); *count_out = 0; return NULL; }
    size_t idx = 0;
    for (uint64_t i = 2ULL; i <= (uint64_t)limit; ++i) if (!is_comp[i]) primes[idx++] = (uint32_t)i;
    free(is_comp);
    *count_out = cnt;
    return primes;
}

#define SEG_ODDS (1ULL << 18)
#define SEG_SPAN (SEG_ODDS << 1)
#define MAX_SIEVE_WORKERS 128

enum SievePhase { PREPARING = 1, SCANNING, MERGING, FILTERING, FINISHED };
enum WorkerPhase { WORKER_QUEUED, WORKER_SCANNING, WORKER_FINISHED, WORKER_ERROR };

/* Caller-owned. Read this during the run only through sieve_read_progress_v1. */
typedef struct {
    volatile uint64_t phase;
    volatile uint64_t completed_segments;
    volatile uint64_t total_segments;
} SieveProgress;

typedef struct {
    volatile uint64_t state;
    volatile uint64_t segment_low;
    volatile uint64_t completed_segments;
    volatile uint64_t primes_tested;
} SieveWorkerProgress;

/* v2 has the same summary as v1, followed by the worker count and rows. */
typedef struct {
    SieveProgress summary;
    volatile uint64_t worker_count;
    SieveWorkerProgress workers[MAX_SIEVE_WORKERS];
} SieveProgressV2;

static void set_sieve_phase(SieveProgress *progress, enum SievePhase phase) {
    if (progress) atomic_store_u64(&progress->phase, (uint64_t)phase);
}

typedef struct {
    uint64_t k_min;
    uint64_t num_odd;
    uint64_t mult;
    uint64_t exponent_n;
    uint64_t p_hi;
    const uint32_t *base_primes;
    size_t num_base_primes;
    int audit_mode;
    volatile uint64_t next_low;
    SieveProgress *progress;
} SharedSieveCtx;

typedef struct {
    SharedSieveCtx *ctx;
    SieveWorkerProgress *progress;
    uint8_t *local_bits;
    uint64_t *local_witness;
    uint64_t primes_tested;
    int status;
} WorkerState;

static void set_worker_phase(WorkerState *worker, enum WorkerPhase phase) {
    if (worker->progress) atomic_store_u64(&worker->progress->state, (uint64_t)phase);
}

static inline void mark_composite(WorkerState *w, uint64_t idx, uint64_t p, int sign) {
    w->local_bits[idx >> 3] |= (uint8_t)(1U << (idx & 7ULL));
    if (w->ctx->audit_mode && w->local_witness) {
        uint64_t code = (p << 1) | (sign > 0 ? 1ULL : 0ULL);
        if (w->local_witness[idx] == 0ULL || code < w->local_witness[idx]) {
            w->local_witness[idx] = code;
        }
    }
}

static inline void process_prime(WorkerState *w, uint64_t p) {
    const SharedSieveCtx *c = w->ctx;
    if (c->mult > 1ULL && (c->mult % p == 0ULL)) return;

    uint64_t r = inv_mult_2_pow_n_mod_p(c->exponent_n, c->mult, p);
    uint64_t kmin_mod = c->k_min % p;
    uint64_t num_odd = c->num_odd;

    uint64_t roots[2] = { r, p - r };
    int signs[2] = { -1, +1 };

    for (int s = 0; s < 2; ++s) {
        uint64_t root = roots[s];
        int sign = signs[s];
        uint64_t d = (root >= kmin_mod) ? (root - kmin_mod) : (p - kmin_mod + root);
        uint64_t i0 = (d & 1ULL) ? ((d + p) >> 1) : (d >> 1);
        if (i0 >= num_odd) continue;

        if (p >= num_odd) {
            if (c->exponent_n < 64ULL) {
                uint64_t k_val = c->k_min + (i0 << 1);
                if (is_self_divisor(k_val, c->mult, c->exponent_n, p, sign)) continue;
            }
            mark_composite(w, i0, p, sign);
        } else {
            for (uint64_t idx = i0; idx < num_odd; idx += p) {
                if (c->exponent_n < 64ULL) {
                    uint64_t k_val = c->k_min + (idx << 1);
                    if (is_self_divisor(k_val, c->mult, c->exponent_n, p, sign)) continue;
                }
                mark_composite(w, idx, p, sign);
            }
        }
    }
    w->primes_tested++;
}

static void run_worker_body(WorkerState *w) {
    SharedSieveCtx *c = w->ctx;
    size_t byte_len = (size_t)((c->num_odd + 7ULL) >> 3);
    w->local_bits = (uint8_t *)calloc(byte_len, 1U);
    if (!w->local_bits) { w->status = -1; set_worker_phase(w, WORKER_ERROR); return; }
    if (c->audit_mode) {
        w->local_witness = (uint64_t *)calloc((size_t)c->num_odd, sizeof(uint64_t));
        if (!w->local_witness) {
            free(w->local_bits);
            w->local_bits = NULL;
            w->status = -1;
            set_worker_phase(w, WORKER_ERROR);
            return;
        }
    }

    uint8_t *seg = (uint8_t *)malloc((size_t)SEG_ODDS);
    if (!seg) { w->status = -1; set_worker_phase(w, WORKER_ERROR); return; }

    uint64_t completed_segments = 0ULL;
    for (;;) {
        uint64_t low = atomic_fetch_add_u64(&c->next_low, SEG_SPAN);
        if (low > c->p_hi) break;
        if (w->progress) {
            atomic_store_u64(&w->progress->segment_low, low);
            if (completed_segments == 0ULL) set_worker_phase(w, WORKER_SCANNING);
        }
        uint64_t high = low + SEG_SPAN - 2ULL;
        if (high > c->p_hi || high < low) high = c->p_hi;

        uint64_t seg_count = ((high - low) >> 1) + 1ULL;
        memset(seg, 0, (size_t)seg_count);

        for (size_t bi = 0; bi < c->num_base_primes; ++bi) {
            uint64_t bp = c->base_primes[bi];
            if (bp == 2ULL) continue;
            uint64_t bp2 = bp * bp;
            if (bp2 > high) break;

            uint64_t start = (low > bp2) ? low : bp2;
            uint64_t rem = start % bp;
            if (rem != 0ULL) start += (bp - rem);
            if ((start & 1ULL) == 0ULL) start += bp;

            for (uint64_t m = start; m <= high; m += (bp << 1)) {
                seg[(m - low) >> 1] = 1U;
            }
        }

        for (uint64_t i = 0; i < seg_count; ++i) {
            if (!seg[i]) process_prime(w, low + (i << 1));
        }
        if (w->progress) {
            atomic_store_u64(&w->progress->primes_tested, w->primes_tested);
            atomic_store_u64(&w->progress->completed_segments, ++completed_segments);
        } else if (c->progress) {
            atomic_fetch_add_u64(&c->progress->completed_segments, 1ULL);
        }
    }

    free(seg);
    w->status = 0;
    set_worker_phase(w, WORKER_FINISHED);
}

#ifdef _WIN32
static unsigned __stdcall worker_trampoline(void *arg) {
    run_worker_body((WorkerState *)arg);
    return 0;
}
#else
static void *worker_trampoline(void *arg) {
    run_worker_body((WorkerState *)arg);
    return NULL;
}
#endif

static int64_t sieve_midpoints_impl(
    uint64_t k_min,
    uint64_t num_odd,
    uint64_t mult,
    uint64_t exponent_n,
    uint64_t p_min,
    uint64_t p_max,
    int num_threads,
    int audit_mode,
    int reset_flags,
    uint8_t *out_alive_flags,
    uint64_t *out_witnesses,
    uint64_t *out_primes_used,
    SieveProgress *progress,
    SieveProgressV2 *worker_progress
) {
    if (!out_alive_flags || num_odd == 0ULL || exponent_n < 2ULL || mult == 0ULL || (mult & 1ULL) == 0ULL) {
        return -1;
    }
    if (p_max >= (1ULL << 62)) return -5;
    if ((k_min & 1ULL) == 0ULL) {
        if (k_min == UINT64_MAX) return -1;
        k_min += 1ULL;
    }
    if (num_odd > 1ULL && ((num_odd - 1ULL) > (UINT64_MAX - k_min) / 2ULL)) {
        return -1;
    }
    if (p_min < 3ULL) p_min = 3ULL;
    if ((p_min & 1ULL) == 0ULL) p_min += 1ULL;
    if (num_threads < 1) num_threads = 1;
    if (num_threads > MAX_SIEVE_WORKERS) num_threads = MAX_SIEVE_WORKERS;
    /* A short range needs only one worker. Report the same number we launch. */
    if (p_max >= p_min && p_max - p_min + 1ULL < SEG_SPAN) num_threads = 1;
    if (worker_progress) {
        atomic_store_u64(&worker_progress->worker_count, 0ULL);
        if (p_max >= p_min) {
            for (int t = 0; t < num_threads; ++t) {
                SieveWorkerProgress *row = &worker_progress->workers[t];
                atomic_store_u64(&row->state, WORKER_QUEUED);
                atomic_store_u64(&row->segment_low, 0ULL);
                atomic_store_u64(&row->completed_segments, 0ULL);
                atomic_store_u64(&row->primes_tested, 0ULL);
            }
            atomic_store_u64(&worker_progress->worker_count, (uint64_t)num_threads);
        }
    }
    if (progress) {
        atomic_store_u64(&progress->completed_segments, 0ULL);
        atomic_store_u64(&progress->total_segments, p_max >= p_min ? 1ULL + (p_max - p_min) / SEG_SPAN : 0ULL);
        set_sieve_phase(progress, PREPARING);
    }

    if (reset_flags) {
        memset(out_alive_flags, 1, (size_t)num_odd);
        if (audit_mode && out_witnesses) {
            memset(out_witnesses, 0, (size_t)num_odd * sizeof(uint64_t));
        }
    }

    uint64_t total_primes = 0ULL;

    if (p_max >= p_min) {
        uint32_t sqrt_pmax = (uint32_t)isqrt64(p_max) + 1U;
        size_t num_base = 0;
        uint32_t *base_primes = generate_small_primes(sqrt_pmax, &num_base);
        if (!base_primes && sqrt_pmax >= 2U) return -2;

        SharedSieveCtx ctx;
        ctx.k_min = k_min;
        ctx.num_odd = num_odd;
        ctx.mult = mult;
        ctx.exponent_n = exponent_n;
        ctx.p_hi = p_max;
        ctx.base_primes = base_primes;
        ctx.num_base_primes = num_base;
        ctx.audit_mode = audit_mode;
        ctx.next_low = p_min;
        ctx.progress = progress;

        WorkerState *workers = (WorkerState *)calloc((size_t)num_threads, sizeof(WorkerState));
        if (!workers) { free(base_primes); return -3; }
        for (int t = 0; t < num_threads; ++t) {
            workers[t].ctx = &ctx;
            workers[t].status = -1;
            if (worker_progress) workers[t].progress = &worker_progress->workers[t];
        }

        set_sieve_phase(progress, SCANNING);
        if (num_threads == 1) {
            run_worker_body(&workers[0]);
        } else {
#ifdef _WIN32
            HANDLE *handles = (HANDLE *)calloc((size_t)num_threads, sizeof(HANDLE));
            if (!handles) { free(workers); free(base_primes); return -3; }
            for (int t = 0; t < num_threads; ++t) {
                handles[t] = (HANDLE)_beginthreadex(NULL, 0, worker_trampoline, &workers[t], 0, NULL);
                if (!handles[t]) run_worker_body(&workers[t]);
            }
            for (int t = 0; t < num_threads; ++t) {
                if (handles[t]) {
                    WaitForSingleObject(handles[t], INFINITE);
                    CloseHandle(handles[t]);
                }
            }
            free(handles);
#else
            pthread_t *tids = (pthread_t *)calloc((size_t)num_threads, sizeof(pthread_t));
            int *created = (int *)calloc((size_t)num_threads, sizeof(int));
            if (!tids || !created) { free(tids); free(created); free(workers); free(base_primes); return -3; }
            for (int t = 0; t < num_threads; ++t) {
                if (pthread_create(&tids[t], NULL, worker_trampoline, &workers[t]) == 0) {
                    created[t] = 1;
                } else {
                    run_worker_body(&workers[t]);
                }
            }
            for (int t = 0; t < num_threads; ++t) {
                if (created[t]) pthread_join(tids[t], NULL);
            }
            free(tids);
            free(created);
#endif
        }

        set_sieve_phase(progress, MERGING);
        int any_fail = 0;
        for (int t = 0; t < num_threads; ++t) {
            if (workers[t].status != 0) any_fail = 1;
            total_primes += workers[t].primes_tested;
        }

        if (!any_fail) {
            size_t byte_len = (size_t)((num_odd + 7ULL) >> 3);
            uint8_t *merged = (uint8_t *)calloc(byte_len, 1U);
            if (!merged) {
                any_fail = 1;
            } else {
                for (int t = 0; t < num_threads; ++t) {
                    const uint8_t *lb = workers[t].local_bits;
                    for (size_t b = 0; b < byte_len; ++b) merged[b] |= lb[b];
                }
                for (uint64_t i = 0; i < num_odd; ++i) {
                    if (merged[i >> 3] & (uint8_t)(1U << (i & 7ULL))) {
                        out_alive_flags[i] = 0U;
                    }
                }
                if (audit_mode && out_witnesses) {
                    for (int t = 0; t < num_threads; ++t) {
                        const uint64_t *lw = workers[t].local_witness;
                        for (uint64_t i = 0; i < num_odd; ++i) {
                            if (lw[i] != 0ULL && (out_witnesses[i] == 0ULL || lw[i] < out_witnesses[i])) {
                                out_witnesses[i] = lw[i];
                            }
                        }
                    }
                }
                free(merged);
            }
        }

        for (int t = 0; t < num_threads; ++t) {
            free(workers[t].local_bits);
            free(workers[t].local_witness);
        }
        free(workers);
        free(base_primes);
        if (any_fail) return -4;
    }

    set_sieve_phase(progress, FILTERING);
    uint32_t exp_primes[32];
    int n_exp_primes = factor_distinct_primes_u64(exponent_n, exp_primes, 32);

    int64_t survivors = 0;
    for (uint64_t i = 0; i < num_odd; ++i) {
        if (!out_alive_flags[i]) continue;
        uint64_t k_val = k_min + (i << 1);
        if (k_val <= UINT64_MAX / mult) {
            uint64_t K = k_val * mult;
            int alg_hit = 0;
            for (int j = 0; j < n_exp_primes; ++j) {
                uint32_t d = exp_primes[j];
                uint64_t root = 0ULL;
                if (is_exact_dth_power(K, d, &root)) {
                    if (root > 1ULL || (exponent_n / d) >= 2ULL) {
                        alg_hit = 1;
                        break;
                    }
                }
            }
            if (alg_hit) {
                out_alive_flags[i] = 0U;
                if (audit_mode && out_witnesses && out_witnesses[i] == 0ULL) {
                    out_witnesses[i] = 1ULL;
                }
                continue;
            }
        }
        survivors++;
    }

    if (out_primes_used) *out_primes_used = total_primes;
    set_sieve_phase(progress, FINISHED);
    return survivors;
}

EXPORT_API int64_t sieve_midpoints(
    uint64_t k_min, uint64_t num_odd, uint64_t mult, uint64_t exponent_n,
    uint64_t p_min, uint64_t p_max, int num_threads, int audit_mode, int reset_flags,
    uint8_t *out_alive_flags, uint64_t *out_witnesses, uint64_t *out_primes_used
) {
    return sieve_midpoints_impl(k_min, num_odd, mult, exponent_n, p_min, p_max, num_threads,
                                audit_mode, reset_flags, out_alive_flags, out_witnesses, out_primes_used, NULL, NULL);
}

EXPORT_API int64_t sieve_midpoints_with_progress_v1(
    uint64_t k_min, uint64_t num_odd, uint64_t mult, uint64_t exponent_n,
    uint64_t p_min, uint64_t p_max, int num_threads, int audit_mode, int reset_flags,
    uint8_t *out_alive_flags, uint64_t *out_witnesses, uint64_t *out_primes_used, SieveProgress *progress
) {
    return sieve_midpoints_impl(k_min, num_odd, mult, exponent_n, p_min, p_max, num_threads,
                                audit_mode, reset_flags, out_alive_flags, out_witnesses, out_primes_used, progress, NULL);
}

EXPORT_API void sieve_read_progress_v1(SieveProgress *progress, uint64_t *snapshot) {
    snapshot[0] = atomic_load_u64(&progress->phase);
    snapshot[1] = atomic_load_u64(&progress->completed_segments);
    snapshot[2] = atomic_load_u64(&progress->total_segments);
}

EXPORT_API int64_t sieve_midpoints_with_progress_v2(
    uint64_t k_min, uint64_t num_odd, uint64_t mult, uint64_t exponent_n,
    uint64_t p_min, uint64_t p_max, int num_threads, int audit_mode, int reset_flags,
    uint8_t *out_alive_flags, uint64_t *out_witnesses, uint64_t *out_primes_used, SieveProgressV2 *progress
) {
    return sieve_midpoints_impl(k_min, num_odd, mult, exponent_n, p_min, p_max, num_threads,
                                audit_mode, reset_flags, out_alive_flags, out_witnesses, out_primes_used,
                                progress ? &progress->summary : NULL, progress);
}

EXPORT_API void sieve_read_progress_v2(SieveProgressV2 *progress, uint64_t *snapshot) {
    sieve_read_progress_v1(&progress->summary, snapshot);
    uint64_t count = atomic_load_u64(&progress->worker_count);
    snapshot[3] = count;
    for (uint64_t i = 0; i < count; ++i) {
        SieveWorkerProgress *worker = &progress->workers[i];
        uint64_t *row = snapshot + 4ULL + i * 4ULL;
        row[0] = atomic_load_u64(&worker->state);
        row[1] = atomic_load_u64(&worker->segment_low);
        row[2] = atomic_load_u64(&worker->completed_segments);
        row[3] = atomic_load_u64(&worker->primes_tested);
        snapshot[1] += row[2];
    }
}

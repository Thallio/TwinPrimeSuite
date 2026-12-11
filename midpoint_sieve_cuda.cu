/*
 * midpoint_sieve_cuda.cu
 * EXPERIMENTAL Optional NVIDIA CUDA GPU Sieve Plugin (requires NVIDIA GPU + nvcc) (identical ABI to midpoint_sieve_core.c)
 * Build: nvcc -O3 --shared -Xcompiler "/MD" midpoint_sieve_cuda.cu -o midpoint_sieve_cuda.dll
 */
#include <cuda_runtime.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>

#ifdef _WIN32
  #define EXPORT_API extern "C" __declspec(dllexport)
#else
  #define EXPORT_API extern "C" __attribute__((visibility("default")))
#endif

__device__ __forceinline__ uint64_t mont_nprime_dev(uint64_t p) {
    uint64_t inv = p;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    inv *= 2ULL - p * inv;
    return 0ULL - inv;
}

__device__ __forceinline__ uint64_t mont_mul_dev(uint64_t a, uint64_t b, uint64_t p, uint64_t np0) {
    uint64_t lo = a * b;
    uint64_t hi = __umul64hi(a, b);
    uint64_t m  = lo * np0;
    uint64_t m_hi = __umul64hi(m, p);
    uint64_t t = hi + m_hi + (lo != 0ULL ? 1ULL : 0ULL);
    return (t >= p) ? (t - p) : t;
}

__device__ __forceinline__ uint64_t mod_inv_dev(uint64_t a, uint64_t p) {
    int64_t t = 0, newt = 1;
    uint64_t r = p, newr = a;
    while (newr != 0ULL) {
        uint64_t q = r / newr;
        int64_t tmp_t = t - (int64_t)q * newt;
        t = newt; newt = tmp_t;
        uint64_t tmp_r = r - q * newr;
        r = newr; newr = tmp_r;
    }
    if (t < 0) t += (int64_t)p;
    return (uint64_t)t;
}

__device__ __forceinline__ int is_self_divisor_dev(uint64_t k, uint64_t mult, uint64_t n, uint64_t p, int sign) {
    if (n >= 64ULL) return 0;
    uint64_t target = (sign < 0) ? (p + 1ULL) : (p - 1ULL);
    uint64_t mask = (1ULL << n) - 1ULL;
    if ((target & mask) != 0ULL) return 0;
    uint64_t q = target >> n;
    if (q % mult != 0ULL) return 0;
    return (q / mult) == k;
}

__global__ void kernel_sieve_primes(
    const uint64_t * __restrict__ primes,
    uint32_t num_primes,
    uint64_t k_min,
    uint64_t num_odd,
    uint64_t mult,
    uint64_t exponent_n,
    int audit_mode,
    uint8_t * __restrict__ d_alive,
    unsigned long long * __restrict__ d_witness
) {
    uint32_t tid = blockIdx.x * blockDim.x + threadIdx.x;
    if (tid >= num_primes) return;

    uint64_t p = primes[tid];
    if (mult > 1ULL && (mult % p == 0ULL)) return;

    uint64_t acc = (mult == 1ULL) ? 1ULL : mod_inv_dev(mult % p, p);
    uint64_t e = exponent_n % (p - 1ULL);
    if (e > 0ULL) {
        uint64_t np0 = mont_nprime_dev(p);
        uint64_t r1 = (0ULL - p) % p;
        uint64_t base_m = (r1 & 1ULL) ? ((r1 + p) >> 1) : (r1 >> 1);
        while (e > 0ULL) {
            if (e & 1ULL) acc = mont_mul_dev(acc, base_m, p, np0);
            e >>= 1;
            if (e > 0ULL) base_m = mont_mul_dev(base_m, base_m, p, np0);
        }
    }

    uint64_t kmin_mod = k_min % p;
    uint64_t roots[2] = { acc, p - acc };
    int signs[2] = { -1, +1 };

    for (int s = 0; s < 2; ++s) {
        uint64_t root = roots[s];
        int sign = signs[s];
        uint64_t d = (root >= kmin_mod) ? (root - kmin_mod) : (p - kmin_mod + root);
        uint64_t i0 = (d & 1ULL) ? ((d + p) >> 1) : (d >> 1);
        if (i0 >= num_odd) continue;

        uint64_t code = (p << 1) | (sign > 0 ? 1ULL : 0ULL);
        for (uint64_t idx = i0; idx < num_odd; idx += p) {
            if (exponent_n < 64ULL) {
                uint64_t k_val = k_min + (idx << 1);
                if (is_self_divisor_dev(k_val, mult, exponent_n, p, sign)) continue;
            }
            d_alive[idx] = 0U;
            if (audit_mode && d_witness) {
                atomicMin(&d_witness[idx], (unsigned long long)code);
            }
            if (p >= num_odd) break;
        }
    }
}

static uint64_t isqrt64_h(uint64_t x) {
    uint64_t r = (uint64_t)sqrt((double)x);
    while ((r + 1ULL) <= UINT64_MAX / (r + 1ULL) && (r + 1ULL) * (r + 1ULL) <= x) r++;
    while (r > 0ULL && (r > UINT64_MAX / r || r * r > x)) r--;
    return r;
}

static uint64_t ipow_sat_h(uint64_t base, uint32_t exp) {
    uint64_t res = 1ULL;
    for (uint32_t i = 0; i < exp; ++i) {
        if (base != 0ULL && res > UINT64_MAX / base) return UINT64_MAX;
        res *= base;
    }
    return res;
}

static int is_exact_dth_power_h(uint64_t K, uint32_t d, uint64_t *root_out) {
    if (d < 2U) return 0;
    if (d == 2U) {
        uint64_t r = isqrt64_h(K);
        if (r * r == K) { *root_out = r; return 1; }
        return 0;
    }
    double approx = pow((double)K, 1.0 / (double)d);
    uint64_t r = (approx > 1.0) ? (uint64_t)(approx + 0.5) : 1ULL;
    uint64_t lo = (r > 2ULL) ? (r - 2ULL) : 1ULL;
    uint64_t hi = r + 2ULL;
    for (uint64_t cand = lo; cand <= hi; ++cand) {
        uint64_t pwr = ipow_sat_h(cand, d);
        if (pwr == K) { *root_out = cand; return 1; }
        if (pwr > K) break;
    }
    return 0;
}

static int factor_distinct_primes_h(uint64_t n, uint32_t *out, int max_out) {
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
    if (tmp > 1ULL && tmp <= UINT32_MAX && count < max_out) out[count++] = (uint32_t)tmp;
    return count;
}

static uint32_t *generate_small_primes_h(uint32_t limit, size_t *count_out) {
    if (limit < 2U) { *count_out = 0; return NULL; }
    uint8_t *is_comp = (uint8_t *)calloc((size_t)limit + 1U, 1U);
    if (!is_comp) { *count_out = 0; return NULL; }
    uint64_t sq = isqrt64_h(limit);
    for (uint64_t p = 2ULL; p <= sq; ++p) {
        if (!is_comp[p]) {
            for (uint64_t m = p * p; m <= (uint64_t)limit; m += p) is_comp[m] = 1U;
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

EXPORT_API int64_t sieve_midpoints(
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
    uint64_t *out_primes_used
) {
    (void)num_threads;
    if (!out_alive_flags || num_odd == 0ULL || exponent_n < 2ULL || mult == 0ULL || (mult & 1ULL) == 0ULL) return -1;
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

    int dev_count = 0;
    if (cudaGetDeviceCount(&dev_count) != cudaSuccess || dev_count <= 0) return -10;

    if (reset_flags) {
        memset(out_alive_flags, 1, (size_t)num_odd);
        if (audit_mode && out_witnesses) memset(out_witnesses, 0, (size_t)num_odd * sizeof(uint64_t));
    }

    uint64_t total_primes = 0ULL;

    if (p_max >= p_min) {
        const uint32_t BATCH_PRIMES = 2097152U;
        const uint64_t SEG_ODDS = 1ULL << 20;
        const uint64_t SEG_SPAN = SEG_ODDS << 1;

        uint32_t sqrt_pmax = (uint32_t)isqrt64_h(p_max) + 1U;
        size_t num_base = 0;
        uint32_t *base_primes = generate_small_primes_h(sqrt_pmax, &num_base);
        if (!base_primes && sqrt_pmax >= 2U) return -2;

        uint8_t *d_alive = NULL;
        unsigned long long *d_witness = NULL;
        uint64_t *d_primes = NULL;
        uint64_t *h_primes = (uint64_t *)malloc((size_t)BATCH_PRIMES * sizeof(uint64_t));
        uint8_t *seg = (uint8_t *)malloc((size_t)SEG_ODDS);
        unsigned long long *h_wit_tmp = NULL;
        int err = 0;

        if (!h_primes || !seg) err = -3;
        if (!err && cudaMalloc((void **)&d_alive, (size_t)num_odd) != cudaSuccess) err = -11;
        if (!err && cudaMalloc((void **)&d_primes, (size_t)BATCH_PRIMES * sizeof(uint64_t)) != cudaSuccess) err = -11;
        if (!err && cudaMemcpy(d_alive, out_alive_flags, (size_t)num_odd, cudaMemcpyHostToDevice) != cudaSuccess) err = -12;

        if (!err && audit_mode && out_witnesses) {
            h_wit_tmp = (unsigned long long *)malloc((size_t)num_odd * sizeof(unsigned long long));
            if (!h_wit_tmp) err = -3;
            if (!err && cudaMalloc((void **)&d_witness, (size_t)num_odd * sizeof(unsigned long long)) != cudaSuccess) err = -11;
            if (!err) {
                for (uint64_t i = 0; i < num_odd; ++i) {
                    h_wit_tmp[i] = (out_witnesses[i] == 0ULL) ? ~0ULL : (unsigned long long)out_witnesses[i];
                }
                if (cudaMemcpy(d_witness, h_wit_tmp, (size_t)num_odd * sizeof(unsigned long long), cudaMemcpyHostToDevice) != cudaSuccess) err = -12;
            }
        }

        uint32_t batch_fill = 0;
        uint64_t low = p_min;

        while (!err && low <= p_max) {
            uint64_t high = low + SEG_SPAN - 2ULL;
            if (high > p_max || high < low) high = p_max;
            uint64_t seg_count = ((high - low) >> 1) + 1ULL;
            memset(seg, 0, (size_t)seg_count);

            for (size_t bi = 0; bi < num_base; ++bi) {
                uint64_t bp = base_primes[bi];
                if (bp == 2ULL) continue;
                uint64_t bp2 = bp * bp;
                if (bp2 > high) break;
                uint64_t start = (low > bp2) ? low : bp2;
                uint64_t rem = start % bp;
                if (rem != 0ULL) start += (bp - rem);
                if ((start & 1ULL) == 0ULL) start += bp;
                for (uint64_t m = start; m <= high; m += (bp << 1)) seg[(m - low) >> 1] = 1U;
            }

            for (uint64_t i = 0; i < seg_count; ++i) {
                if (!seg[i]) {
                    h_primes[batch_fill++] = low + (i << 1);
                    if (batch_fill == BATCH_PRIMES) {
                        if (cudaMemcpy(d_primes, h_primes, (size_t)batch_fill * sizeof(uint64_t), cudaMemcpyHostToDevice) != cudaSuccess) { err = -12; break; }
                        uint32_t blocks = (batch_fill + 255U) / 256U;
                        kernel_sieve_primes<<<blocks, 256>>>(d_primes, batch_fill, k_min, num_odd, mult, exponent_n, audit_mode, d_alive, d_witness);
                        if (cudaGetLastError() != cudaSuccess || cudaDeviceSynchronize() != cudaSuccess) { err = -13; break; }
                        total_primes += batch_fill;
                        batch_fill = 0;
                    }
                }
            }
            if (high >= UINT64_MAX - 2ULL) break;
            low = high + 2ULL;
        }

        if (!err && batch_fill > 0) {
            if (cudaMemcpy(d_primes, h_primes, (size_t)batch_fill * sizeof(uint64_t), cudaMemcpyHostToDevice) != cudaSuccess) err = -12;
            if (!err) {
                uint32_t blocks = (batch_fill + 255U) / 256U;
                kernel_sieve_primes<<<blocks, 256>>>(d_primes, batch_fill, k_min, num_odd, mult, exponent_n, audit_mode, d_alive, d_witness);
                if (cudaGetLastError() != cudaSuccess || cudaDeviceSynchronize() != cudaSuccess) err = -13;
                else total_primes += batch_fill;
            }
        }

        if (!err) {
            if (cudaMemcpy(out_alive_flags, d_alive, (size_t)num_odd, cudaMemcpyDeviceToHost) != cudaSuccess) err = -12;
            if (!err && audit_mode && out_witnesses && d_witness) {
                if (cudaMemcpy(h_wit_tmp, d_witness, (size_t)num_odd * sizeof(unsigned long long), cudaMemcpyDeviceToHost) != cudaSuccess) err = -12;
                else {
                    for (uint64_t i = 0; i < num_odd; ++i) {
                        out_witnesses[i] = (h_wit_tmp[i] == ~0ULL) ? 0ULL : (uint64_t)h_wit_tmp[i];
                    }
                }
            }
        }

        if (d_alive) cudaFree(d_alive);
        if (d_witness) cudaFree(d_witness);
        if (d_primes) cudaFree(d_primes);
        free(h_wit_tmp);
        free(h_primes);
        free(seg);
        free(base_primes);
        if (err) return err;
    }

    uint32_t exp_primes[32];
    int n_exp_primes = factor_distinct_primes_h(exponent_n, exp_primes, 32);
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
                if (is_exact_dth_power_h(K, d, &root) && (root > 1ULL || (exponent_n / d) >= 2ULL)) {
                    alg_hit = 1; break;
                }
            }
            if (alg_hit) {
                out_alive_flags[i] = 0U;
                if (audit_mode && out_witnesses && out_witnesses[i] == 0ULL) out_witnesses[i] = 1ULL;
                continue;
            }
        }
        survivors++;
    }

    if (out_primes_used) *out_primes_used = total_primes;
    return survivors;
}

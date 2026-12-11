# Security Policy & Scientific Guardrails

## 1. Security Architecture & Local Attack Surface

TwinPrimeSuite is designed as a **local-only computational toolkit**:

* **Loopback-only HTTP server:** `twin_prime_lab_web.py` binds strictly to `127.0.0.1` (never `0.0.0.0`) and never exposes a listener to the LAN or internet.
* **Zero runtime external CDN calls in Releases:** Release ZIP packages bundle KaTeX (including `.woff2` fonts) and Plotly.js locally under `assets/vendor/` and enforce `Content-Security-Policy: default-src 'self'`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.
* **Input sanitization & XSS/traversal protection:** All dynamic UI text is HTML-escaped (`escHtml`), numeric API inputs are finite-checked and clamped, JSON outputs disallow `NaN`/`Infinity`, and `/static/vendor/` enforces strict `Path.is_relative_to()` traversal blocking.
* **No bundled third-party executables:** `PRST.exe` is never embedded or redistributed. The optional `scripts/fetch_prst.py` helper requires explicit user consent and strictly verifies the official GitHub Release SHA-256 digest before extraction.
* **Transparent CI/CD & automated scanning:** Prebuilt Windows DLLs and portable Release ZIPs are built directly from public source on GitHub Actions runners with `SHA256SUMS.txt` and GitHub build provenance attestations (`actions/attest`). CodeQL (`v4`) scans both Python and C/C++ on every push and pull request.

## 2. Reporting a Vulnerability

If you discover a security bug (such as command injection, path traversal, or memory safety flaw in `midpoint_sieve_core.c`):

1. **Do not** open a public issue with exploit details.
2. Use GitHub's **Private Vulnerability Reporting** (**Security** tab -> **Report a vulnerability**).
3. Include reproduction steps and affected file/line numbers.

## 3. Scientific Guardrails

* **Finite candidate search only:** This toolkit searches finite ranges of the form $N \pm 1 = (k \cdot M) \cdot 2^n \pm 1$ and analyzes empirical prime-gap statistics.
* **Does NOT claim to prove the Twin Prime Conjecture:** Finding any finite number of large twin-prime pairs cannot prove infinitely many twin primes exist.
* **Sieve survival does NOT prove primality:** Every sieve survivor still requires full primality verification (e.g., deterministic LLR/Proth testing via external `PRST.exe`).
* **No non-modular heuristics:** Prior empirical audits up to $10^9$ confirmed Gallagher's Poisson gap law and ~99.7% Lempel–Ziv incompressibility outside modular congruences; non-modular ranking heuristics are intentionally excluded.

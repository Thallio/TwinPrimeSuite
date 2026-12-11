# TwinPrimeSuite v0.9.0

TwinPrimeSuite searches finite candidate ranges of the form `(k × M) × 2^n ± 1` and provides a local Web Lab for analysis and campaign monitoring. Sieve survivors need further testing. The campaign runner reports probable twin-prime pairs separately from pairs for which PRST reports both sides prime. Results saved by earlier versions may need rechecking. A finite search cannot prove the Twin Prime Conjecture.

## Why I built TwinPrimeSuite

I’m a curious amateur, and this project makes no claim of a new mathematical result. After hearing the announcement of an AI-assisted proof of the Riemann Hypothesis, I wanted to see how AI could help me explore a mathematical question. [Clay Mathematics Institute update](https://www.claymath.org/news/millennium-prize-problems-update/)

AI helped me build tools to explore twin primes and compare what relevant formulas and ideas predict with what I could compute. That made the difficulty of the Twin Prime Conjecture much clearer to me. I’m sharing a refined version of the tools I built along the way.

For primes in arithmetic progressions, the Bombieri–Vinogradov theorem gives the classical level of distribution up to $\theta = 1/2$, the same exponent supplied by the Generalized Riemann Hypothesis, and going beyond that benchmark can strengthen sieve results while leaving the parity barrier to a twin-prime proof in place. [Level of distribution](https://www.numdam.org/item/AFST_2014_6_23_5_933_0.pdf#page=7) · [The sieve parity barrier](https://link.springer.com/article/10.1186/s40687-014-0012-7)

## Start TwinPrimeSuite

Install Python 3.10 or later with Tkinter. On Windows, double-click `Launch_TwinPrimeSuite.bat`. You can also run `python twin_prime_suite.py` from the project folder.

1. **Configure hardware.** Review the detected CPU, cores, and GPU. Choose your worker settings and save the hardware profile.
2. **Install required downloads.** Download PRST or browse to an existing copy, then install the offline KaTeX and Plotly.js libraries. The launcher recognizes downloads already installed.
3. **Open the Web Lab** for plots and campaign monitoring, or **Open the Orchestrator** to sieve, test with PRST, or resume a batch. Both tools unlock when the first two steps are complete.

Download the Windows x64 portable ZIP from this repository’s GitHub **Releases** page. It includes the prebuilt CPU sieve DLL and offline Web Lab assets. With 64-bit Python installed, normal CPU use requires no compiler. The release workflow tests the extracted ZIP with compilation disabled before publishing.

A source checkout can build the CPU sieve with GCC, Clang, or x64 MSVC Build Tools. CPU is the default. Experimental CUDA is an optional choice in hardware setup and requires a compatible NVIDIA GPU, driver, and the CUDA Toolkit with `nvcc` on `PATH`. The CPU C64 backend was verified. CUDA hardware has not been tested. PRST runs on the CPU.

**Show live progress** in the Orchestrator and **Live Campaign Monitor** in the Web Lab show each CPU sieve worker’s current segment and completed work. The overall percentage measures the prime range scanned, and the estimated scan time uses the measured rate. During primality testing, each PRST worker shows its current candidate, elapsed time, and the percentage reported by PRST when available. Paused campaigns retain their last progress and hide the ETA. In the desktop Orchestrator, **Pause & Save** checkpoints a running PRST campaign, including one started from the Web Lab. **Resume Paused Batch** opens that campaign directly. Use **Browse Saved Batches…** to choose another file. In the Web Lab monitor, choose a preset and click **Run**, or choose a saved batch and click **Resume**. **Pause PRST** saves the current tests for resuming. **Stop Sieve** cancels the unfinished scan, which can be started again with **Run**. The optional experimental CUDA backend and older CPU DLLs report the current stage. Older CPU DLLs that support aggregate progress also report segment totals.

**Pause & Save** waits for active PRST workers to checkpoint and exit. This was verified with real PRST workers. The time to pause varies with the running tests. Force-exiting can lose uncheckpointed progress. Resume uses the suite's saved batch JSON and PRST checkpoint files.

Choose **Custom / World Record (M=1)** in either campaign window to set the exponent, starting odd coefficient, coefficient span, and sieve bound. The digit preview uses the starting coefficient. The span covers consecutive integers from the starting coefficient and the suite tests the odd coefficients within it. The current engine sieves that entire odd-coefficient range. The earlier wheel-2310 selector and legacy v8.4 checkpoint format are specific to the older runner.

The Lab defaults to primorial cutoff **1 (M=1)** on a fresh profile. The other choices are odd-prime cutoffs. The Lab's runtime estimates are provisional. They include the effect of primes packed into the primorial multiplier and report the best cutoff sampled in the selected range. Exporting settings makes that primorial cutoff available to the Record preset. Re-export older estimates before using them to start a Record campaign.

## PRST setup

PRST is an external tool by Pavel Atnashev and uses George Woltman's GWnum library. Open **Install required downloads** to download and verify the upstream archive, or browse to an existing `PRST.exe`. The helper verifies SHA-256 and can extract with 7-Zip. Keep the upstream companion DLL beside the executable. See [Windows setup](SETUP.md) and the [official PRST v14.0 release](https://github.com/patnashev/prst/releases/tag/v14.0).

## Command line

```powershell
python twin_prime_suite.py --lab
python twin_prime_suite.py --orchestrator --preset pilot --sieve-only
python twin_prime_suite.py --orchestrator --help
python run_strict_debug_test.py --skip-prst
```

## License

TwinPrimeSuite uses the [MIT License](LICENSE). See [third-party notices](THIRD_PARTY_LICENSES.md) for the licenses of the bundled assets.

"""Strict automated debug & verification suite (supports local PRST.exe and CI --skip-prst)."""
from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import math
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

WORKSPACE = Path(__file__).resolve().parent
PRST_EXE = WORKSPACE / "prst-14.0-win64" / "PRST.exe"

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = ""):
    global passed, failed
    if cond:
        passed += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        failed += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def load_module(name: str, path: Path):
    if str(WORKSPACE) not in sys.path:
        sys.path.insert(0, str(WORKSPACE))
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def is_prime_exact(n: int) -> bool:
    if n < 2:
        return False
    if n % 2 == 0:
        return n == 2
    for d in range(3, math.isqrt(n) + 1, 2):
        if n % d == 0:
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description="Strict debug test suite for TwinPrimeSuite v0.9.0")
    parser.add_argument("--skip-prst", action="store_true", help="Skip real PRST.exe checks (for GitHub Actions CI)")
    args = parser.parse_args()

    print(f"=== Strict Debug Suite for {WORKSPACE} ===\n")

    required = [
        WORKSPACE / "app_paths.py",
        WORKSPACE / "windows_prst.py",
        WORKSPACE / "twin_prime_suite.py",
        WORKSPACE / "twin_prime_hw_ui.py",
        WORKSPACE / "twin_prime_lab_web.py",
        WORKSPACE / "midpoint_sieve_core.c",
        WORKSPACE / "twin_prime_orchestrator.py",
        WORKSPACE / "scripts" / "fetch_prst.py",
        WORKSPACE / "scripts" / "fetch_web_assets.py",
    ]
    if not args.skip_prst:
        required.append(PRST_EXE)

    for f in required:
        check(f"File exists: {f.relative_to(WORKSPACE)}", f.exists(), str(f))
    if failed:
        print("\nMissing required files. Fix before re-running.")
        sys.exit(1)

    ap = load_module("app_paths", WORKSPACE / "app_paths.py")
    check("app_paths.get_workspace_dir() resolves cleanly", ap.get_workspace_dir() == WORKSPACE)

    hw_mod = load_module("hw_ui", WORKSPACE / "twin_prime_hw_ui.py")
    p_cores = hw_mod.detect_physical_cores()
    check("Hardware core detection", isinstance(p_cores, int) and p_cores >= 1, f"{p_cores} physical cores")
    all_unique = True
    for phys, logi in [(1, 1), (4, 8), (8, 16), (14, 20), (16, 32)]:
        for w in (1, max(1, phys - 1), phys, min(logi, phys + 2)):
            masks = hw_mod.build_core_affinity_masks(w, phys, logi)
            if len(set(masks)) != w:
                all_unique = False
    check("Affinity mask uniqueness (incl. > physical cores)", all_unique)

    fp_mod = load_module("fetch_prst", WORKSPACE / "scripts" / "fetch_prst.py")
    sample_rel = {
        "tag_name": "v14.0",
        "assets": [
            {
                "name": "prst-14.0-win64.7z",
                "browser_download_url": "https://github.com/patnashev/prst/releases/download/v14.0/prst-14.0-win64.7z",
                "size": 1500000,
                "digest": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
            }
        ],
    }
    parsed_asset = fp_mod.parse_release_asset(sample_rel, "prst-14.0-win64.7z")
    check(
        "fetch_prst.py GitHub release asset & digest parser (v14.0)",
        parsed_asset["tag"] == "v14.0" and len(parsed_asset["sha256"]) == 64,
    )

    orch = load_module("orch", WORKSPACE / "twin_prime_orchestrator.py")
    lib, backend = orch.load_sieve_library("cpu_c64")
    check("C64 DLL build & load", lib is not None and backend == "cpu_c64")
    try:
        orch.validate_sieve_input((1 << 64) + 3, 1, 1, 64, 3)
    except ValueError:
        rejected_oversized = True
    else:
        rejected_oversized = False
    check("Python rejects unsigned coefficient wraparound", rejected_oversized)
    record_profile = {"campaign_params": {"primorial_P_m": 11}}
    check("Record uses the saved primorial and honors an explicit zero override",
          orch.campaign_parameters("record", record_profile)[4] == 1155
          and orch.campaign_parameters("record", record_profile, primorial_cap=0)[4] == 1)
    custom = {"n": "1290000", "k_min": "2996863034907", "span": "1500000", "b_max": "1000000000000"}
    custom_args = orch.custom_campaign_arguments(custom, record_profile)
    try:
        orch.custom_campaign_arguments({**custom, "k_min": "2996863034908"}, record_profile)
    except ValueError:
        rejects_even_k = True
    else:
        rejects_even_k = False
    check("Custom UI inputs form an exhaustive campaign with the correct digit count",
          custom_args == ["--preset", "custom", "--n", "1290000", "--k-min", "2996863034907",
                          "--num-odd", "750000", "--b-max", "1000000000000"]
          and orch.campaign_parameters("custom", record_profile)[4] == 1
          and orch.custom_campaign_digits(1290000, 2996863034907) == 388342 and rejects_even_k)
    with tempfile.TemporaryDirectory() as lock_tmp:
        guard = Path(lock_tmp) / "campaign.guard"
        with ap.try_file_lock(guard):
            second = ap.try_file_lock(guard)
            check("The campaign guard rejects a second owner", second is None)
            if second is not None:
                second.close()
    with patch.object(orch, "try_ensure_cuda_dll", return_value=None):
        _, fallback_backend = orch.load_sieve_library("cuda_sieve")
    check("Unavailable experimental CUDA falls back to CPU", fallback_backend == "cpu_c64")

    check(
        "PRST 14.0 verdict parser unit checks",
        orch.parse_prst_verdict("3*2^20-1 is not prime. Time: 0.0 s.", "", 0) == "composite"
        and orch.parse_prst_verdict("", "", 0) == "unknown"
        and orch.parse_prst_verdict("447*2^20-1 is prime! Time: 0.0 s.", "", 2) == "prime"
        and orch.parse_prst_verdict("447*2^20-1 is a probable prime.", "", 2) == "probable_prime"
        and orch.parse_prst_verdict("447*2^20-1 is not a probable prime.", "", 0) == "composite"
        and orch.parse_prst_verdict("", "", 2) == "unknown"
        and orch.parse_prst_verdict("Aborted", "", 1) == "interrupted",
    )

    dummy = (ctypes.c_uint8 * 16)()
    rc_zero = lib.sieve_midpoints(3, 0, 1, 10, 3, 100, 1, 0, 1, dummy, None, None)
    rc_even_m = lib.sieve_midpoints(3, 10, 2, 10, 3, 100, 1, 0, 1, dummy, None, None)
    rc_ov = lib.sieve_midpoints((1 << 64) - 5, 10, 1, 1000, 3, 100, 1, 0, 1, dummy, None, None)
    check(
        "C64 invalid-arg & uint64 overflow guards",
        rc_zero == -1 and rc_even_m == -1 and rc_ov == -1,
        f"rcs=({rc_zero}, {rc_even_m}, {rc_ov})",
    )

    proth_guard_ok = False
    try:
        orch.run_sieve_batch(lib, backend, 1, 120, 15, 6, 3, 500, 2, False)
    except ValueError:
        proth_guard_ok = True
    check("Orchestrator Proth/LLR K*mult < 2^n safety guard", proth_guard_ok)

    num_odd, mult, exp_n = 120, 15, 12
    max_N = (1 + 2 * (num_odd - 1)) * mult * (1 << exp_n)
    p_max = math.isqrt(max_N + 1) + 1
    surv, stats = orch.run_sieve_batch(lib, backend, 1, num_odd, mult, exp_n, 3, p_max, 4, True)
    exact = [
        1 + 2 * i
        for i in range(num_odd)
        if is_prime_exact((1 + 2 * i) * mult * (1 << exp_n) - 1)
        and is_prime_exact((1 + 2 * i) * mult * (1 << exp_n) + 1)
    ]
    check(
        "C64 exact primality + witness audit (n=12, M=15)",
        surv == exact,
        f"{len(surv)} exact twins matched, {stats['witness_verified']} witnesses verified",
    )

    wr_k = 2_996_863_034_895
    k0 = wr_k - 1000
    a1, a4, ainc = (ctypes.c_uint8 * 1001)(), (ctypes.c_uint8 * 1001)(), (ctypes.c_uint8 * 1001)()
    s1 = lib.sieve_midpoints(k0, 1001, 1, 1_290_000, 3, 1_000_000, 1, 0, 1, a1, None, None)
    s4 = lib.sieve_midpoints(k0, 1001, 1, 1_290_000, 3, 1_000_000, 4, 0, 1, a4, None, None)
    live_snapshots = []
    with patch.object(orch, "publish_campaign_status", side_effect=live_snapshots.append):
        progress = orch.SieveProgress("Sieve", k0, 1001, 1_290_000, 1, 1_000_000)
        live_survivors, _ = orch.run_sieve_batch(lib, backend, k0, 1001, 1, 1_290_000,
                                                 3, 1_000_000, 4, False, progress)
    last_live = live_snapshots[-1]["sieve_progress"]
    check("Native progress counts completed segments without changing the survivors",
          last_live["total_segments"] == last_live["completed_segments"] == 2
          and live_survivors == [k0 + 2 * i for i, alive in enumerate(a4) if alive])
    rows = live_snapshots[-1].get("workers", [])
    check("Native worker rows account for the completed prime-range segments",
          len(rows) == 4 and all(row["state"] == "Finished" for row in rows)
          and sum(row["segments"] for row in rows) == last_live["completed_segments"]
          and sum(row["primes"] for row in rows) > 0)
    check("PRST progress tracks the current attempt's latest reported percentage",
          orch.parse_prst_progress(b"restarting at 1.2%\n0.5% stage / 1.5% total\n2.0% done, time per op") == 2
          and orch.parse_prst_progress(b"3.5% stage / 21.8% total") == 21.8
          and orch.parse_prst_progress(b"invalid 101% done") is None)
    lib.sieve_midpoints(k0, 1001, 1, 1_290_000, 3, 300_000, 4, 0, 1, ainc, None, None)
    sinc = lib.sieve_midpoints(k0, 1001, 1, 1_290_000, 300_001, 1_000_000, 4, 0, 0, ainc, None, None)
    check(
        "World-record preserved + 1T==4T==Incremental",
        s1 == s4 == sinc and list(a1) == list(a4) == list(ainc) and a4[500] == 1,
        f"survivors={s4}, WR alive={a4[500] == 1}",
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="tp2_dbg_"))
    try:
        saved_batch = tmp_dir / "batch.json"
        real_replace = Path.replace
        blocked = True

        def replace_after_monitor_reader(source, target):
            nonlocal blocked
            if blocked:
                blocked = False
                raise PermissionError("Simulated Windows monitor reader")
            return real_replace(source, target)

        with patch.object(Path, "replace", replace_after_monitor_reader):
            orch.save_batch(saved_batch, {"candidates": {"447": "pending"}})
        check("Batch save retries a monitor read that temporarily blocks replacement",
              not blocked and orch.load_batch(saved_batch)["candidates"] == {"447": "pending"})

        if not args.skip_prst:
            r_ver = subprocess.run([str(PRST_EXE), "-v"], cwd=str(tmp_dir), capture_output=True, text=True, timeout=15)
            check("Real PRST.exe -v execution", r_ver.returncode == 0, (r_ver.stdout or r_ver.stderr).splitlines()[0][:80])

            r_comp = subprocess.run([str(PRST_EXE), "3*2^20-1", "-t", "1", "-log", "info"], cwd=str(tmp_dir), capture_output=True, text=True, timeout=30)
            v_comp = orch.parse_prst_verdict(r_comp.stdout, r_comp.stderr, r_comp.returncode)
            check("Real PRST.exe composite verdict (3*2^20-1)", v_comp == "composite" and r_comp.returncode == 0, f"verdict={v_comp}, rc={r_comp.returncode}")

            r_pm = subprocess.run([str(PRST_EXE), "447*2^20-1", "-t", "1", "-log", "info"], cwd=str(tmp_dir), capture_output=True, text=True, timeout=30)
            r_pp = subprocess.run([str(PRST_EXE), "447*2^20+1", "-t", "1", "-log", "info"], cwd=str(tmp_dir), capture_output=True, text=True, timeout=30)
            v_pm = orch.parse_prst_verdict(r_pm.stdout, r_pm.stderr, r_pm.returncode)
            v_pp = orch.parse_prst_verdict(r_pp.stdout, r_pp.stderr, r_pp.returncode)
            check(
                "Real PRST.exe twin-prime verdict (447*2^20 +- 1)",
                v_pm == "prime" and v_pp == "prime" and r_pm.returncode == 2 and r_pp.returncode == 2,
                f"minus={v_pm}(rc={r_pm.returncode}), plus={v_pp}(rc={r_pp.returncode})",
            )
        else:
            print("[SKIP] Real PRST.exe tests skipped (--skip-prst CI mode).")

        web = load_module("lab_web", WORKSPACE / "twin_prime_lab_web.py")
        check("Hardy–Littlewood integral matches independent quadrature at two million",
              math.isclose(web.eval_formula_point("counting", "hl_li2", 2_000_000, {}),
                           14_798.11647106, abs_tol=0.01))
        reversed_order = web.evaluate_request({
            "family": "counting", "selected_formulas": ["wheel_null", "hl_li2", "empirical_pi2"],
            "x_cfg": {"start": 2, "end": 20, "steps": 5, "log": True},
        })
        check("Empirical counting reference wins regardless of trace order",
              reversed_order["reference"]["fid"] == "empirical_pi2"
              and all(r["label"].endswith("− empirical_pi2") for r in reversed_order["residuals"]))
        check("Primorial packing changes the provisional cost estimate",
              web.eval_formula_point("sieve", "prst_only", 1e12, {"primorial_pm": 11})
              > web.eval_formula_point("sieve", "prst_only", 1e12, {"primorial_pm": 0}))
        check("The sieve cost model is continuous at the former 1T cliff",
              math.isclose(web.eval_formula_point("sieve", "sieve_only", 1e12, {}),
                           web.eval_formula_point("sieve", "sieve_only", 1e12 + 1, {}), rel_tol=1e-9))
        sweeps = (("counting", "hl_li2", "C2", 0.5, 0.75),
                  ("gaps", "gallagher_poisson", "lam", 0.8, 1.15),
                  ("sieve", "sieve_only", "S", 500_000, 2_000_000))
        for family, formula, parameter, low, high in sweeps:
            median_ok = True
            for steps in (5, 6):
                data = web.evaluate_request({"family": family, "selected_formulas": [formula],
                    "var_configs": {formula: {parameter: {"mode": "sweep_b", "start": low,
                                                         "end": high, "steps": steps}}}})
                for value, column in zip(data["traces"][0]["y"], zip(*data["heatmap"]["z"])):
                    ranked = sorted(column)
                    expected = (ranked[(steps - 1) // 2] + ranked[steps // 2]) / 2
                    median_ok = median_ok and math.isclose(value, expected)
            check(f"Mode B uses the true median for odd and even sweeps in {family}", median_ok)
        web.WORKSPACE_DIR = tmp_dir
        web.ASSETS_VENDOR_DIR = tmp_dir / "assets" / "vendor"
        web.CONFIG_PATH = tmp_dir / "config" / "hardware_profile.json"
        web.CAMPAIGN_CSV_PATH = tmp_dir / "config" / "campaign_params.csv"
        web.EXPORTS_DIR = tmp_dir / "exports"
        web.LOGS_DIR = tmp_dir / "logs"
        web.BATCHES_DIR = tmp_dir / "batches"
        web.STATUS_PATH = tmp_dir / "logs" / "campaign_status.json"
        web.FOUND_CSV_PATH = tmp_dir / "logs" / "found_twins.csv"
        web.LOCK_PATH = tmp_dir / "logs" / "orchestrator.lock"

        (web.ASSETS_VENDOR_DIR / "katex").mkdir(parents=True, exist_ok=True)
        (web.ASSETS_VENDOR_DIR / "plotly").mkdir(parents=True, exist_ok=True)
        (web.ASSETS_VENDOR_DIR / "katex" / "katex.min.css").write_text("/* katex css */", encoding="utf-8")
        (web.ASSETS_VENDOR_DIR / "katex" / "katex.min.js").write_text("/* katex js */", encoding="utf-8")
        (web.ASSETS_VENDOR_DIR / "plotly" / "plotly.min.js").write_text("/* plotly js */", encoding="utf-8")

        srv, port = web.bind_available_server("127.0.0.1", 18800, 20)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(base + "/", timeout=5) as resp:
                html_body = resp.read().decode("utf-8")
                csp_hdr = resp.headers.get("Content-Security-Policy", "")
                nosniff = resp.headers.get("X-Content-Type-Options", "")
            check(
                "Web Lab offline-first HTML + strict localhost CSP (zero CDN)",
                "/static/vendor/katex/katex.min.js" in html_body
                and "cdn.jsdelivr.net" not in html_body
                and "default-src 'self'" in csp_hdr
                and nosniff == "nosniff",
            )

            js_served = urllib.request.urlopen(base + "/static/vendor/plotly/plotly.min.js", timeout=5).read().decode("utf-8")
            check("Web Lab serves offline /static/vendor/plotly/plotly.min.js", "plotly js" in js_served)

            traversal_blocked = False
            try:
                urllib.request.urlopen(base + "/static/vendor/../../config/hardware_profile.json", timeout=5)
            except urllib.error.HTTPError as he:
                traversal_blocked = he.code == 404
            check("Web Lab blocks /static/ path traversal (404)", traversal_blocked)

            cat = json.loads(urllib.request.urlopen(base + "/api/catalog", timeout=5).read().decode("utf-8"))
            check("Web Lab /api/catalog reports offline_assets=True", cat.get("offline_assets") is True)
            check("Primorial selectors default to M=1 and preserve effective old cutoffs",
                  cat["hardware"]["primorial_P_m"] == 1 and cat["primorial_choices"][-1] == 47
                  and web.primorial_choice(0) == 1 and web.primorial_choice(30) == 29)

            # 1) Bad-input resilience + Mode b heatmap
            bad_req = urllib.request.Request(
                base + "/api/evaluate",
                data=json.dumps({
                    "family": "sieve",
                    "selected_formulas": ["sieve_only"],
                    "x_cfg": {"start": "", "end": -10, "steps": 25, "log": True},
                    "var_configs": {"sieve_only": {"S": {"mode": "sweep_b", "start": 500000, "end": 2000000, "steps": 4}}},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            ev_bad = json.loads(urllib.request.urlopen(bad_req, timeout=10).read().decode("utf-8"))
            check("Web Lab bad-input resilience + Mode b heatmap", "error" not in ev_bad and ev_bad.get("heatmap") is not None)

            # 2) B_opt minimizes total_runtime across full [1e8, 1e14] even when total_runtime is unchecked
            bopt_req = urllib.request.Request(
                base + "/api/evaluate",
                data=json.dumps({
                    "family": "sieve",
                    "selected_formulas": ["sieve_only"],
                    "x_cfg": {"start": 1e8, "end": 1e14, "steps": 60, "log": True},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            ev_bopt = json.loads(urllib.request.urlopen(bopt_req, timeout=10).read().decode("utf-8"))
            check(
                "Web Lab B_opt minimizes total_runtime even if unchecked",
                ev_bopt.get("b_opt_info") is not None and ev_bopt["b_opt_info"]["B_opt"] > 1e11,
                f"B_opt={ev_bopt['b_opt_info']['B_opt']:.2e}" if ev_bopt.get("b_opt_info") else "None",
            )
            check("Family 3 shows excess hours with zero at B_opt",
                  ev_bopt["reference"]["kind"] == "optimum"
                  and min(ev_bopt["residuals"][0]["y"]) == 0)

            csv_req = urllib.request.Request(
                base + "/api/export_csv",
                data=json.dumps({"family": "sieve", **ev_bopt}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            csv_res = json.loads(urllib.request.urlopen(csv_req, timeout=5).read().decode("utf-8"))
            check("Web Lab CSV export created", csv_res.get("ok") and Path(csv_res["file"]).exists())
            heatmap_csv = Path(web.export_evaluation_csv({"family": "sieve", **ev_bad}))
            check("Mode B export carries reference metadata and every heatmap value series",
                  heatmap_csv.read_text(encoding="utf-8").splitlines()[0].count("Heatmap:") == 4
                  and "Reference" in heatmap_csv.read_text(encoding="utf-8").splitlines()[0])

            rounded_csv = Path(web.export_evaluation_csv({
                **ev_bad, "heatmap": {**ev_bad["heatmap"], "v": [0.6000000000000001, 0.9400000000000001, 1, 2]}
            }))
            rounded_headers = rounded_csv.read_text(encoding="utf-8").splitlines()[0]
            check("Mode B CSV headers round parameter labels without changing the series",
                  "[S=0.6]" in rounded_headers and "[S=0.94]" in rounded_headers
                  and "00000000001" not in rounded_headers)

            web.STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
            web.STATUS_PATH.write_text(json.dumps({"counts": {"pending": 1, "twin_prime": 1, "twin_probable_prime": 1}}),
                                       encoding="utf-8")
            web.BATCHES_DIR.mkdir(parents=True, exist_ok=True)
            (web.BATCHES_DIR / "batch_test.json").write_text(
                json.dumps({"candidates": {"3": "twin_prime", "5": "twin_probable_prime", "7": "pending"}}),
                encoding="utf-8",
            )
            mon = json.loads(urllib.request.urlopen(base + "/api/campaign_monitor", timeout=5).read().decode("utf-8"))
            check("Campaign monitor separates confirmed and probable pairs",
                  mon["derived"]["completed_candidates"] == 2
                  and mon["batches"][0]["twins"] == 1 and mon["batches"][0]["probable_twins"] == 1)

            unauthorized = urllib.request.Request(base + "/api/campaign_control", data=b'{"action":"run"}',
                                                  headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:9"},
                                                  method="POST")
            try:
                with urllib.request.urlopen(unauthorized, timeout=5):
                    control_rejected = False
            except urllib.error.HTTPError as exc:
                control_rejected = exc.code == 403
            check("Web Lab campaign controls reject a different origin", control_rejected)

            stop_req = urllib.request.Request(base + "/api/shutdown", data=b"{}", headers={"Content-Type": "application/json", "Origin": base}, method="POST")
            urllib.request.urlopen(stop_req, timeout=5).read()
            t.join(timeout=3.0)
            check("Web Lab clean /api/shutdown thread exit", not t.is_alive())
        finally:
            srv.server_close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print(f"\n=== RESULT: {passed} PASSED, {failed} FAILED ===")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()

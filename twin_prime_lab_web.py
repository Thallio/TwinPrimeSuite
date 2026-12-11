import argparse
import bisect
import csv
import json
import math
import os
import re
import signal
import socketserver
import subprocess
import sys
import threading
import uuid
import time
import webbrowser
from datetime import datetime
from functools import cache
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from statistics import median
from urllib.parse import unquote

from app_paths import edit_hardware_profile, find_running_lab, get_assets_dir, get_workspace_dir, is_compiled_binary, lab_instance_path, try_file_lock
from scripts.fetch_web_assets import offline_assets_installed
from twin_prime_hw_ui import hardware_profile_ready, installed_prst, read_profile
from twin_prime_orchestrator import (
    PRIMORIAL_CHOICES, build_odd_primorial, campaign_lock_details, campaign_lock_owner,
    campaign_parameters, custom_campaign_arguments, custom_campaign_defaults, load_hardware_profile,
    prst_search_paths, read_campaign_status,
)

WORKSPACE_DIR = get_workspace_dir()
ASSETS_VENDOR_DIR = get_assets_dir()
CONFIG_PATH = WORKSPACE_DIR / "config" / "hardware_profile.json"
CAMPAIGN_CSV_PATH = WORKSPACE_DIR / "config" / "campaign_params.csv"
EXPORTS_DIR = WORKSPACE_DIR / "exports"
LOGS_DIR = WORKSPACE_DIR / "logs"
BATCHES_DIR = WORKSPACE_DIR / "batches"
STATUS_PATH = LOGS_DIR / "campaign_status.json"
FOUND_CSV_PATH = LOGS_DIR / "found_twins.csv"
LOCK_PATH = LOGS_DIR / "orchestrator.lock"

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PORT_SEARCH_SPAN = 20

C2 = 0.6601618158468696
CAMPAIGN_CSV_FIELDS = [
    "timestamp",
    "B_opt",
    "min_hours",
    "exponent_n",
    "span_S",
    "prst_workers",
    "primorial_P_m",
    "primorial_boost",
    "model",
]


def _safe_float(val, default: float, min_val: float | None = None, max_val: float | None = None) -> float:
    try:
        num = float(val)
        if not math.isfinite(num):
            num = default
    except (TypeError, ValueError):
        num = default
    if min_val is not None and num < min_val:
        num = min_val
    if max_val is not None and num > max_val:
        num = max_val
    return num


def _safe_int(val, default: int, min_val: int | None = None, max_val: int | None = None) -> int:
    try:
        num = int(round(float(val)))
    except (TypeError, ValueError, OverflowError):
        num = default
    if min_val is not None and num < min_val:
        num = min_val
    if max_val is not None and num > max_val:
        num = max_val
    return num


def _sanitize_number(val: float) -> float:
    if not isinstance(val, (int, float)) or not math.isfinite(val):
        return 0.0
    return float(val)


def build_empirical_cache(limit: int = 2_000_000) -> dict:
    t0 = time.perf_counter()
    sieve = bytearray(b"\x01") * (limit + 1)
    sieve[0:2] = b"\x00\x00"
    for p in range(2, int(math.isqrt(limit)) + 1):
        if sieve[p]:
            sieve[p * p : limit + 1 : p] = b"\x00" * (((limit - p * p) // p) + 1)

    twin_lowers = []
    pi2_at_x = [0] * (limit + 1)
    count = 0
    for n in range(3, limit - 1):
        if sieve[n] and sieve[n + 2]:
            count += 1
            twin_lowers.append(n)
        pi2_at_x[n + 2] = count

    norm_gaps = []
    for i in range(1, len(twin_lowers) - 1):
        p_curr = twin_lowers[i]
        p_next = twin_lowers[i + 1]
        local_mean = (math.log(p_curr) ** 2) / (2.0 * C2)
        norm_gaps.append((p_next - p_curr) / local_mean)

    mertens_cap = 100_000
    surv = 1.0
    mertens_surv = [1.0] * (mertens_cap + 1)
    for p in range(2, mertens_cap + 1):
        if p >= 7 and sieve[p]:
            surv *= 1.0 - (2.0 / p)
        mertens_surv[p] = surv

    elapsed = time.perf_counter() - t0
    return {
        "limit": limit,
        "pi2_at_x": pi2_at_x,
        "norm_gaps": norm_gaps,
        "total_pairs": len(twin_lowers),
        "mertens_cap": mertens_cap,
        "mertens_surv": mertens_surv,
        "build_sec": round(elapsed, 3),
    }


@cache
def empirical_cache() -> dict:
    return build_empirical_cache(2_000_000)


def load_hardware_defaults() -> dict:
    defaults = {
        "prst_workers": 3,
        "sieve_backend": "cpu_c64",
        "physical_cores": 4,
        "exponent_n": 1_290_000,
        "span_S": 1_500_000,
        "optimal_sieve_bound_B": 1e12,
        "primorial_P_m": 1,
    }
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults["prst_workers"] = _safe_int(data.get("prst_workers"), 3, 1, 256)
                defaults["sieve_backend"] = str(data.get("sieve_backend", "cpu_c64"))
                hw = data.get("detected_hardware", {})
                if isinstance(hw, dict):
                    defaults["physical_cores"] = _safe_int(hw.get("physical_cores"), 4, 1, 256)
                camp = data.get("campaign_params", {})
                if isinstance(camp, dict):
                    for k in ("exponent_n", "span_S", "optimal_sieve_bound_B", "primorial_P_m"):
                        if k in camp:
                            defaults[k] = camp[k]
                    if "B_opt" in camp:
                        defaults["optimal_sieve_bound_B"] = camp["B_opt"]
        except Exception:
            pass
    try:
        defaults["primorial_P_m"] = primorial_choice(defaults["primorial_P_m"])
    except ValueError:
        defaults["primorial_P_m"] = 1
    return defaults


def primorial_choice(value) -> int:
    # Preserve effective multipliers from older profiles that saved 0 or a composite cutoff.
    cap = _safe_int(value, 1)
    build_odd_primorial(cap)
    return max(p for p in PRIMORIAL_CHOICES if p <= max(1, cap))


def save_campaign_params(params: dict) -> dict:
    with edit_hardware_profile(CONFIG_PATH):
        return _save_campaign_params(params)


def _save_campaign_params(params: dict) -> dict:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if CONFIG_PATH.exists():
        try:
            parsed = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except Exception:
            existing = {}

    clean_params = {
        "B_opt": _safe_float(params.get("B_opt"), 1e12, 1e6, 1e18),
        "min_hours": _safe_float(params.get("min_hours"), 0.0, 0.0, 1e9),
        "exponent_n": _safe_int(params.get("exponent_n"), 1_290_000, 1000, 100_000_000),
        "span_S": _safe_int(params.get("span_S"), 1_500_000, 1, 10_000_000_000),
        "prst_workers": _safe_int(params.get("prst_workers"), 3, 1, 256),
        "primorial_P_m": primorial_choice(params.get("primorial_P_m")),
        "primorial_boost": _safe_float(params.get("primorial_boost"), 1.0, 1.0, 1000.0),
        "model": "uncalibrated-v1",
    }

    existing["campaign_params"] = clean_params
    tmp_json = CONFIG_PATH.with_suffix(".json.tmp")
    tmp_json.write_text(json.dumps(existing, indent=2, allow_nan=False), encoding="utf-8")
    tmp_json.replace(CONFIG_PATH)

    row = {"timestamp": datetime.now().isoformat(timespec="seconds"), **clean_params}
    write_header = not CAMPAIGN_CSV_PATH.exists() or CAMPAIGN_CSV_PATH.stat().st_size == 0
    with CAMPAIGN_CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CAMPAIGN_CSV_FIELDS, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        writer.writerow(row)

    return {
        "json_path": str(CONFIG_PATH),
        "csv_path": str(CAMPAIGN_CSV_PATH),
        "campaign_params": clean_params,
    }


def export_evaluation_csv(payload: dict) -> str:
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    raw_family = str(payload.get("family", "lab"))
    family = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_family).strip("_") or "lab"

    traces = payload.get("traces", [])
    residuals = payload.get("residuals", [])
    if not isinstance(traces, list) or not traces:
        raise ValueError("No evaluated traces available to export.")

    x_vals = traces[0].get("x", [])
    n_rows = len(x_vals)
    if n_rows == 0:
        raise ValueError("Evaluated X-grid is empty.")

    reference = payload.get("reference")
    reference_label = str(reference.get("label", "")) if isinstance(reference, dict) else ""
    headers = ["x"]
    columns = [x_vals]

    for tr in traces:
        lbl = str(tr.get("label", "series"))
        if tr.get("is_sweep_b"):
            y_min = tr.get("y_min", [])
            y_med = tr.get("y", [])
            y_max = tr.get("y_max", [])
            if len(y_min) == n_rows and len(y_med) == n_rows and len(y_max) == n_rows:
                headers.extend([f"{lbl} [min]", f"{lbl} [median]", f"{lbl} [max]"])
                columns.extend([y_min, y_med, y_max])
        else:
            y_vals = tr.get("y", [])
            if len(y_vals) == n_rows:
                headers.append(lbl)
                columns.append(y_vals)

    for res in residuals if isinstance(residuals, list) else []:
        y_vals = res.get("y", [])
        if len(y_vals) == n_rows:
            headers.append(f"Residual: {res.get('label', 'diff')}")
            columns.append(y_vals)

    heatmap = payload.get("heatmap")
    if isinstance(heatmap, dict) and heatmap.get("x") == x_vals:
        for parameter, values in zip(heatmap.get("v", []), heatmap.get("z", [])):
            if isinstance(values, list) and len(values) == n_rows:
                label = f"{parameter:.12g}" if isinstance(parameter, (int, float)) else str(parameter)
                headers.append(f"Heatmap: {heatmap.get('fid')} [{heatmap.get('vname')}={label}]")
                columns.append(values)
    headers.append("Reference")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    out_path = EXPORTS_DIR / f"{family}_export_{stamp}.csv"
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for i in range(n_rows):
            values = (_safe_float(col[i], math.nan) for col in columns)
            x = next(values)
            writer.writerow([x if math.isfinite(x) else "",
                             *(val if math.isfinite(val) else "" for val in values), reference_label])

    return str(out_path)


def load_campaign_monitor_data() -> dict:
    status = read_campaign_status(STATUS_PATH) or None

    found_twins = []
    if FOUND_CSV_PATH.exists():
        try:
            with FOUND_CSV_PATH.open("r", newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    found_twins.append(dict(row))
            found_twins.reverse()
        except Exception:
            found_twins = []

    lock_pid = campaign_lock_owner(LOCK_PATH)
    lock_info = {"locked": lock_pid is not None, "pid": lock_pid}
    if (status and status.get("pid") is not None and status["pid"] != lock_pid
            and status.get("status") in ("running", "stopping")):
        status["status"] = "stopped"

    batches = []
    if BATCHES_DIR.exists():
        try:
            files = sorted(BATCHES_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:15]
            active_batch = (status or {}).get("batch_file")
            if isinstance(active_batch, str):
                active = Path(active_batch).resolve()
                if active.parent == BATCHES_DIR.resolve() and active.suffix.lower() == ".json" and active.is_file() and active not in files:
                    files.insert(0, active)
            for bp in files:
                info = {
                    "name": bp.name,
                    "modified": datetime.fromtimestamp(bp.stat().st_mtime).isoformat(timespec="seconds"),
                    "preset": "-",
                    "exponent_n": None,
                    "mult": None,
                    "b_max": None,
                    "pending": None,
                    "errors": None,
                    "total": None,
                    "twins": None,
                    "probable_twins": None,
                }
                try:
                    bdata = json.loads(bp.read_text(encoding="utf-8"))
                    info["preset"] = bdata.get("preset", "-")
                    info["exponent_n"] = bdata.get("exponent_n")
                    info["mult"] = bdata.get("mult", 1)
                    info["b_max"] = bdata.get("b_max")
                    cands = bdata.get("candidates", {})
                    if isinstance(cands, dict):
                        info["total"] = len(cands)
                        info["pending"] = sum(1 for v in cands.values() if v == "pending")
                        info["errors"] = sum(1 for v in cands.values() if v == "error")
                        info["twins"] = sum(1 for v in cands.values() if v == "twin_prime")
                        info["probable_twins"] = sum(1 for v in cands.values() if v == "twin_probable_prime")
                except Exception:
                    pass
                batches.append(info)
        except Exception:
            batches = []

    hw_cfg = None
    if CONFIG_PATH.exists():
        try:
            parsed = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                hw_cfg = parsed
        except Exception:
            hw_cfg = None

    derived = {
        "total_candidates": 0,
        "completed_candidates": 0,
        "pending_candidates": 0,
        "progress_pct": 0.0,
        "tests_per_hour": 0.0,
        "eta_hours": None,
        "eta_seconds": None,
    }
    if status and isinstance(status.get("counts"), dict):
        c = status["counts"]
        pending = _safe_int(c.get("pending"), 0, 0)
        errors = _safe_int(c.get("error"), 0, 0)
        comp_m = _safe_int(c.get("composite_minus"), 0, 0)
        comp_p = _safe_int(c.get("composite_plus"), 0, 0)
        twins = _safe_int(c.get("twin_prime"), 0, 0)
        probable_twins = _safe_int(c.get("twin_probable_prime"), 0, 0)
        pruned = _safe_int(c.get("pruned_resieve"), 0, 0)
        completed = comp_m + comp_p + twins + probable_twins + pruned
        total = pending + completed + errors
        pct = (100.0 * completed / total) if total > 0 else 0.0
        elapsed_sec = _safe_float(status.get("elapsed_sec"), 0.0, 0.0)
        session_tested = _safe_int(status.get("session_tested"), 0, 0)
        tph = (session_tested / (elapsed_sec / 3600.0)) if (elapsed_sec > 1.0 and session_tested > 0) else 0.0
        eta_hr = pending / tph if status.get("status") == "running" and tph > 0 and pending else None
        derived = {
            "total_candidates": total,
            "completed_candidates": completed,
            "pending_candidates": pending,
            "errors": errors,
            "progress_pct": round(_sanitize_number(pct), 2),
            "tests_per_hour": round(_sanitize_number(tph), 2),
            "eta_hours": round(_sanitize_number(eta_hr), 2) if eta_hr is not None else None,
            "eta_seconds": eta_hr * 3600 if eta_hr is not None else None,
        }

    return {
        "workspace_dir": str(WORKSPACE_DIR),
        "server_time": datetime.now().isoformat(timespec="seconds"),
        "status": status,
        "derived": derived,
        "lock": lock_info,
        "found_twins": found_twins[:200],
        "found_twins_total": len(found_twins),
        "batches": batches,
        "hardware_profile": hw_cfg,
    }


def _li2_integral(x: float, alpha: float) -> float:
    if x <= 2.0:
        return 0.0
    # Use t = exp(u) to resolve the rapidly changing integrand near t = 2.
    a, b = math.log(2.0), math.log(x)
    steps = max(32, 2 * math.ceil((b - a) * 64))
    h = (b - a) / steps
    total = math.exp(a - b) / a**alpha + 1.0 / b**alpha
    for i in range(1, steps):
        u = a + i * h
        total += (4.0 if i % 2 else 2.0) * math.exp(u - b) / u**alpha
    return _sanitize_number(x * ((h / 3.0) * total))


def _primorial_boost_factor(cap: int, bound: float) -> float:
    _, primes = build_odd_primorial(cap)
    return math.prod(p / (p - 2.0) for p in primes if p <= bound)


def _mertens_two_class_survival(B: float) -> float:
    if B < 7.0:
        return 1.0
    cap = empirical_cache()["mertens_cap"]
    if B <= cap:
        return empirical_cache()["mertens_surv"][int(B)]
    return empirical_cache()["mertens_surv"][cap] * ((math.log(cap) / math.log(B)) ** 2)


def get_catalog() -> dict:
    hw = load_hardware_defaults()
    return {
        "hardware": hw,
        "primorial_choices": PRIMORIAL_CHOICES,
        "custom_campaign": custom_campaign_defaults(load_hardware_profile()),
        "offline_assets": has_offline_web_assets(),
        "empirical_limit": empirical_cache()["limit"],
        "empirical_pairs": empirical_cache()["total_pairs"],
        "families": {
            "counting": {
                "title": "1. Counting & Parity Residuals",
                "x_label": "Upper Bound x",
                "y_label": "Twin-Prime Pair Count / Residual",
                "x_default": {"start": 10000, "end": 2000000, "steps": 80, "log": False},
                "formulas": {
                    "empirical_pi2": {
                        "name": "Empirical Twin Count π₂(x)",
                        "badge": "Proven Empirical Data",
                        "badge_type": "proven",
                        "latex": r"\pi_2(x) = \#\{p \le x : p \in \mathbb{P} \land p+2 \in \mathbb{P}\}",
                        "fallback": "π₂(x) = #{p ≤ x : p and p+2 prime}",
                        "vars": {},
                    },
                    "hl_li2": {
                        "name": "Hardy–Littlewood Integral Li₂(x)",
                        "badge": "Conjecture / Heuristic",
                        "badge_type": "conjecture",
                        "latex": r"\text{Li}_2(x) = 2\,\htmlData{var=C2}{\htmlClass{var-token}{C_2}} \int_2^x \frac{dt}{(\ln t)^{\htmlData{var=alpha}{\htmlClass{var-token}{\alpha}}}}",
                        "fallback": "Li₂(x) = 2·[C₂] · ∫₂ˣ dt / (ln t)^[α]",
                        "vars": {
                            "C2": {"label": "C₂ (Twin Constant)", "val": C2, "min": 0.40, "max": 0.90, "step": 0.005},
                            "alpha": {"label": "α (Log Exponent)", "val": 2.0, "min": 1.5, "max": 2.5, "step": 0.05},
                        },
                    },
                    "hl_asymp": {
                        "name": "Hardy–Littlewood Leading Term",
                        "badge": "Conjecture / Heuristic",
                        "badge_type": "conjecture",
                        "latex": r"\tilde{\pi}_2(x) = 2\,\htmlData{var=C2}{\htmlClass{var-token}{C_2}} \frac{x}{(\ln x)^{\htmlData{var=alpha}{\htmlClass{var-token}{\alpha}}}}",
                        "fallback": "π̃₂(x) = 2·[C₂] · x / (ln x)^[α]",
                        "vars": {
                            "C2": {"label": "C₂ (Twin Constant)", "val": C2, "min": 0.40, "max": 0.90, "step": 0.005},
                            "alpha": {"label": "α (Log Exponent)", "val": 2.0, "min": 1.5, "max": 2.5, "step": 0.05},
                        },
                    },
                    "mv_centered": {
                        "name": "Murty–Vatwani Distribution Model S₁(x, θ)",
                        "badge": "Experimental Residual",
                        "badge_type": "experimental",
                        "latex": r"S_1(x,\theta) = \text{Li}_2(x)\Big(1 - \htmlData{var=kappa}{\htmlClass{var-token}{\kappa}}\,x^{\htmlData{var=theta}{\htmlClass{var-token}{\theta}} - 0.5}\Big)",
                        "fallback": "S₁(x, θ) = Li₂(x) · (1 − [κ] · x^([θ] − 0.5))",
                        "vars": {
                            "theta": {"label": "θ (Level of Dist.)", "val": 0.49, "min": 0.30, "max": 0.55, "step": 0.01},
                            "kappa": {"label": "κ (Error Scale)", "val": 0.05, "min": -0.25, "max": 0.25, "step": 0.01},
                        },
                    },
                    "wheel_null": {
                        "name": "Primorial Wheel Null Baseline (Mod W)",
                        "badge": "Proven Combinatorial Baseline",
                        "badge_type": "proven",
                        "latex": r"N_{\text{wheel}}(x,W)=\frac{\text{Li}_2(x)}{C_2}\prod_{\substack{p\mid\htmlData{var=W}{\htmlClass{var-token}{W}}\\p>2}}\frac{(p-2)/p}{(1-1/p)^2}",
                        "fallback": "N_wheel(x, [W]) — Modular wheel survival baseline",
                        "vars": {
                            "W": {"label": "W (Primorial wheel)", "val": 210, "choices": [30, 210, 2310]},
                        },
                    },
                },
            },
            "gaps": {
                "title": "2. Inter-Pair Gaps & Correlations",
                "x_label": "Normalized Gap s = Δ / μ",
                "y_label": "Probability Density P(s)",
                "x_default": {"start": 0.1, "end": 5.0, "steps": 50, "log": False},
                "formulas": {
                    "empirical_gaps": {
                        "name": "Empirical Normalized Twin-Gap Density",
                        "badge": "Proven Empirical Data",
                        "badge_type": "proven",
                        "latex": r"P_{\text{emp}}(s) \quad \text{with } s_n = \frac{a_{n+1} - a_n}{(\ln a_n)^2 / (2C_2)}",
                        "fallback": "P_emp(s) — Histogram density of normalized gaps s_n",
                        "vars": {},
                    },
                    "gallagher_poisson": {
                        "name": "Gallagher Poisson Exponential Law",
                        "badge": "Conjecture / Heuristic",
                        "badge_type": "conjecture",
                        "latex": r"P(s) = \htmlData{var=lam}{\htmlClass{var-token}{\lambda}}\,e^{-\htmlData{var=lam}{\htmlClass{var-token}{\lambda}}\,s}",
                        "fallback": "P(s) = [λ] · exp(−[λ] · s)",
                        "vars": {
                            "lam": {"label": "λ (Poisson Rate)", "val": 1.0, "min": 0.5, "max": 1.6, "step": 0.05},
                        },
                    },
                    "consec_ie_model": {
                        "name": "Consecutive Inclusion–Exclusion Hazard",
                        "badge": "Experimental Residual",
                        "badge_type": "experimental",
                        "latex": r"G(s)=\frac{\htmlData{var=lam}{\htmlClass{var-token}{\lambda}}e^{-\lambda s}(1-\htmlData{var=repel}{\htmlClass{var-token}{\gamma}}e^{-3s})}{1-\gamma\lambda/(\lambda+3)}",
                        "fallback": "G(s) = [λ]·exp(−[λ]s)·(1 − [γ]·exp(−3s)) / (1 − [γ][λ]/([λ]+3))",
                        "vars": {
                            "lam": {"label": "λ (Base Rate)", "val": 1.0, "min": 0.6, "max": 1.5, "step": 0.05},
                            "repel": {"label": "γ (Short-Gap Repulsion)", "val": 0.28, "min": 0.0, "max": 0.8, "step": 0.04},
                        },
                    },
                },
            },
            "sieve": {
                "title": "3. Sieve Survival & B_opt Cost Balance",
                "x_label": "Sieve Prime Bound B",
                "y_label": "Wall-Clock Runtime (Hours)",
                "x_default": {"start": 1e8, "end": 1e14, "steps": 60, "log": True},
                "formulas": {
                    "total_runtime": {
                        "name": "Total Campaign Wall Time T_total(B)",
                        "badge": "Operational Cost Model",
                        "badge_type": "operational",
                        "latex": r"T_{\text{total}}(B) = T_{\text{sieve}}(B, \htmlData{var=S}{\htmlClass{var-token}{S}}, \htmlData{var=csieve}{\htmlClass{var-token}{c_s}}) + \frac{N_{\text{surv}}(B,\htmlData{var=S}{\htmlClass{var-token}{S}})\,t_{\text{PRST}}(\htmlData{var=n}{\htmlClass{var-token}{n}})}{\htmlData{var=Wprst}{\htmlClass{var-token}{W_{\text{PRST}}}}}",
                        "fallback": "T_total(B) = T_sieve(B, [S], [c_s]) + N_surv(B,[S])·t_PRST([n]) / [W_PRST]",
                        "vars": {
                            "n": {"label": "n (Exponent in k·2^n)", "val": hw["exponent_n"], "min": 100000, "max": 2000000, "step": 100000},
                            "S": {"label": "S (Raw Coefficient Span)", "val": hw["span_S"], "min": 100000, "max": 10000000, "step": 250000},
                            "Wprst": {"label": "W_PRST (CPU Workers)", "val": hw["prst_workers"], "min": 1, "max": 16, "step": 1},
                            "csieve": {"label": "c_s (Sieve Speed Mult.)", "val": 1.0, "min": 0.25, "max": 10.0, "step": 0.25},
                        },
                    },
                    "sieve_only": {
                        "name": "Modular Sieve Time T_sieve(B)",
                        "badge": "Operational Cost Model",
                        "badge_type": "operational",
                        "latex": r"T_{\text{sieve}}(B) \propto \frac{B\,\htmlData{var=S}{\htmlClass{var-token}{S}}}{\ln B\,\htmlData{var=csieve}{\htmlClass{var-token}{c_s}}}",
                        "fallback": "T_sieve(B, [S], [c_s]) ∝ B·[S]/(ln(B)·[c_s])",
                        "vars": {
                            "S": {"label": "S (Raw Coefficient Span)", "val": hw["span_S"], "min": 100000, "max": 10000000, "step": 250000},
                            "csieve": {"label": "c_s (Sieve Speed Mult.)", "val": 1.0, "min": 0.25, "max": 10.0, "step": 0.25},
                        },
                    },
                    "prst_only": {
                        "name": "PRST Verification Time T_PRST(B)",
                        "badge": "Operational Cost Model",
                        "badge_type": "operational",
                        "latex": r"T_{\text{PRST}}(B) \approx \frac{0.1\,\htmlData{var=S}{\htmlClass{var-token}{S}}\,R(B,M)\,\prod_{7\le p\le B}(1-2/p)\,t_{\text{PRST}}(\htmlData{var=n}{\htmlClass{var-token}{n}})}{\htmlData{var=Wprst}{\htmlClass{var-token}{W_{\text{PRST}}}}}",
                        "fallback": "T_PRST(B, [n], [S], [W_PRST]); R(B,M) corrects for primes packed into M",
                        "vars": {
                            "n": {"label": "n (Exponent in k·2^n)", "val": hw["exponent_n"], "min": 100000, "max": 2000000, "step": 100000},
                            "S": {"label": "S (Raw Coefficient Span)", "val": hw["span_S"], "min": 100000, "max": 10000000, "step": 250000},
                            "Wprst": {"label": "W_PRST (CPU Workers)", "val": hw["prst_workers"], "min": 1, "max": 16, "step": 1},
                        },
                    },
                },
            },
        },
    }


def build_x_grid(x_cfg: dict, family: str) -> list[float]:
    defaults = {
        "counting": (10_000.0, 2_000_000.0, 80),
        "gaps": (0.1, 5.0, 50),
        "sieve": (1e8, 1e14, 60),
    }
    def_start, def_end, def_steps = defaults.get(family, (1.0, 100.0, 50))
    use_log = bool(x_cfg.get("log", False))

    min_allowed = 4.0 if family == "counting" else (7.0 if family == "sieve" else 0.01)
    start = _safe_float(x_cfg.get("start"), def_start, min_val=min_allowed)
    end = _safe_float(x_cfg.get("end"), def_end, min_val=min_allowed)
    steps = _safe_int(x_cfg.get("steps"), def_steps, 5, 300)

    if end <= start:
        end = start * 10.0 if use_log else start + max(1.0, abs(start) * 0.1)

    if use_log:
        la = math.log10(max(1e-12, start))
        lb = math.log10(max(1e-12, end))
        return [10.0 ** (la + (lb - la) * i / (steps - 1)) for i in range(steps)]
    return [start + (end - start) * i / (steps - 1) for i in range(steps)]


def eval_formula_point(family: str, fid: str, x: float, v: dict, emp_hist: dict | None = None) -> float:
    if family == "counting":
        x_safe = max(4.0, x)
        xi = min(empirical_cache()["limit"], int(round(x_safe)))
        if fid == "empirical_pi2":
            return float(empirical_cache()["pi2_at_x"][xi])
        if fid == "hl_li2":
            c2 = _safe_float(v.get("C2"), C2, 0.01, 10.0)
            alpha = _safe_float(v.get("alpha"), 2.0, 0.5, 5.0)
            return _sanitize_number(2.0 * c2 * _li2_integral(x_safe, alpha))
        if fid == "hl_asymp":
            c2 = _safe_float(v.get("C2"), C2, 0.01, 10.0)
            alpha = _safe_float(v.get("alpha"), 2.0, 0.5, 5.0)
            return _sanitize_number(2.0 * c2 * x_safe / (math.log(x_safe) ** alpha))
        if fid == "mv_centered":
            li2 = 2.0 * C2 * _li2_integral(x_safe, 2.0)
            theta = _safe_float(v.get("theta"), 0.49, 0.05, 0.95)
            kappa = _safe_float(v.get("kappa"), 0.05, -2.0, 2.0)
            return _sanitize_number(li2 * (1.0 - kappa * (x_safe ** (theta - 0.5))))
        if fid == "wheel_null":
            W = _safe_int(v.get("W"), 210, 6, 30030)
            if W not in (30, 210, 2310):
                raise ValueError("Choose a primorial wheel of 30, 210, or 2310.")
            odd_correction = math.prod(p * (p - 2) / (p - 1)**2 for p in (3, 5, 7, 11) if W % p == 0)
            return _sanitize_number(2.0 * _li2_integral(x_safe, 2.0) * odd_correction)

    elif family == "gaps":
        x_safe = max(0.0, x)
        if fid == "empirical_gaps" and emp_hist is not None:
            return _sanitize_number(emp_hist.get(round(x, 6), 0.0))
        if fid == "gallagher_poisson":
            lam = _safe_float(v.get("lam"), 1.0, 0.05, 10.0)
            exponent = max(-700.0, min(700.0, -lam * x_safe))
            return _sanitize_number(lam * math.exp(exponent))
        if fid == "consec_ie_model":
            lam = _safe_float(v.get("lam"), 1.0, 0.05, 10.0)
            repel = _safe_float(v.get("repel"), 0.28, 0.0, 1.0)
            exp1 = max(-700.0, min(700.0, -lam * x_safe))
            exp2 = max(-700.0, min(700.0, -3.0 * x_safe))
            normalization = 1.0 - repel * lam / (lam + 3.0)
            return _sanitize_number(lam * math.exp(exp1) * (1.0 - repel * math.exp(exp2)) / normalization)

    elif family == "sieve":
        x_safe = max(7.0, x)
        n = _safe_float(v.get("n"), 1_290_000.0, 1000.0, 1e8)
        S = _safe_float(v.get("S"), 1_500_000.0, 1.0, 1e11)
        W_prst = _safe_float(v.get("Wprst"), 3.0, 1.0, 256.0)
        c_sieve = _safe_float(v.get("csieve"), 1.0, 0.05, 1000.0)

        t_one_prst_hr = 0.579 * ((n / 1_290_000.0) ** 1.15)
        cap = primorial_choice(v.get("primorial_pm"))
        surv_frac = _mertens_two_class_survival(x_safe) * _primorial_boost_factor(cap, x_safe)
        n_surv = 0.1 * S * surv_frac
        t_prst_hr = (n_surv * t_one_prst_hr) / W_prst

        pi_B = x_safe / max(2.0, math.log(x_safe))
        pi_ref = 1e12 / math.log(1e12)
        t_sieve_hr = (0.35 * (pi_B / pi_ref) * (S / 1_500_000.0)) / c_sieve

        if fid == "sieve_only":
            return _sanitize_number(t_sieve_hr)
        if fid == "prst_only":
            return _sanitize_number(t_prst_hr)
        if fid == "total_runtime":
            return _sanitize_number(t_sieve_hr + t_prst_hr)

    return 0.0


def build_empirical_gap_histogram(x_grid: list[float]) -> dict:
    if len(x_grid) < 2:
        return {}
    edges = [max(0.0, x_grid[0] - (x_grid[1] - x_grid[0]) / 2)]
    edges.extend((left + right) / 2 for left, right in zip(x_grid, x_grid[1:]))
    edges.append(x_grid[-1] + (x_grid[-1] - x_grid[-2]) / 2)
    counts = [0] * len(x_grid)
    gaps = empirical_cache()["norm_gaps"]
    for g in gaps:
        idx = bisect.bisect_right(edges, g) - 1
        if 0 <= idx < len(x_grid):
            counts[idx] += 1
    return {round(x, 6): count / ((edges[i + 1] - edges[i]) * len(gaps))
            for i, (x, count) in enumerate(zip(x_grid, counts)) if edges[i + 1] > edges[i]}


def evaluate_request(payload: dict) -> dict:
    family = str(payload.get("family", "counting"))
    selected = payload.get("selected_formulas", [])
    if not isinstance(selected, list) or not selected:
        selected = ["empirical_pi2"] if family == "counting" else (["empirical_gaps"] if family == "gaps" else ["total_runtime"])

    x_cfg = payload.get("x_cfg", {}) if isinstance(payload.get("x_cfg"), dict) else {}
    var_configs = payload.get("var_configs", {}) if isinstance(payload.get("var_configs"), dict) else {}
    primorial_pm = primorial_choice(payload.get("primorial_pm"))

    x_grid = build_x_grid(x_cfg, family)
    emp_hist = build_empirical_gap_histogram(x_grid) if family == "gaps" else None

    traces = []
    heatmap = None
    summary_rows = []
    b_opt_info = None
    reference = None

    active_sweep = None
    for fid in selected:
        fvars = var_configs.get(fid, {})
        if not isinstance(fvars, dict):
            continue
        for vname, vcfg in fvars.items():
            if isinstance(vcfg, dict) and vcfg.get("mode") in ("sweep_a", "sweep_b"):
                active_sweep = (fid, vname, vcfg)
                break
        if active_sweep:
            break

    for fid in selected:
        fvars = var_configs.get(fid, {}) if isinstance(var_configs.get(fid), dict) else {}
        base_v = {k: _safe_float(cfg.get("val"), 0.0) for k, cfg in fvars.items() if isinstance(cfg, dict)}
        if family == "sieve":
            base_v["primorial_pm"] = primorial_pm

        if active_sweep and active_sweep[0] == fid:
            _, vname, vcfg = active_sweep
            mode = vcfg["mode"]
            v_start = _safe_float(vcfg.get("start"), base_v.get(vname, 1.0))
            v_end = _safe_float(vcfg.get("end"), v_start + 1.0)
            v_steps = _safe_int(vcfg.get("steps"), 6, 2, 25)
            v_grid = [v_start + (v_end - v_start) * i / (v_steps - 1) for i in range(v_steps)]

            if mode == "sweep_a":
                for i, vv in enumerate(v_grid):
                    cur_v = dict(base_v)
                    cur_v[vname] = vv
                    ys = [eval_formula_point(family, fid, x, cur_v, emp_hist) for x in x_grid]
                    traces.append({
                        "fid": fid,
                        "label": f"{fid} [{vname}={vv:.4g}]",
                        "x": x_grid,
                        "y": ys,
                        "is_sweep_a": True,
                        "sweep_idx": i,
                        "sweep_total": len(v_grid),
                    })
                    summary_rows.append({
                        "series": f"{fid} ({vname}={vv:.4g})",
                        "min_y": min(ys),
                        "max_y": max(ys),
                        "end_y": ys[-1],
                        "rmse_vs_ref": None,
                    })

            elif mode == "sweep_b":
                z_matrix = []
                for vv in v_grid:
                    cur_v = dict(base_v)
                    cur_v[vname] = vv
                    z_matrix.append([eval_formula_point(family, fid, x, cur_v, emp_hist) for x in x_grid])

                y_min, y_med, y_max = [], [], []
                for j in range(len(x_grid)):
                    col = [row[j] for row in z_matrix]
                    y_min.append(min(col))
                    y_max.append(max(col))
                    y_med.append(median(col))

                traces.append({
                    "fid": fid,
                    "label": f"{fid} [Mode b Median: {vname}∈[{v_start:.3g},{v_end:.3g}]]",
                    "x": x_grid,
                    "y": y_med,
                    "y_min": y_min,
                    "y_max": y_max,
                    "is_sweep_b": True,
                })
                heatmap = {
                    "fid": fid,
                    "vname": vname,
                    "x": x_grid,
                    "v": v_grid,
                    "z": z_matrix,
                }
                summary_rows.append({
                    "series": f"{fid} Mode-b Median ({vname})",
                    "min_y": min(y_med),
                    "max_y": max(y_med),
                    "end_y": y_med[-1],
                    "rmse_vs_ref": None,
                })
        else:
            ys = [eval_formula_point(family, fid, x, base_v, emp_hist) for x in x_grid]
            traces.append({"fid": fid, "label": fid, "x": x_grid, "y": ys})
            summary_rows.append({
                "series": fid,
                "min_y": min(ys),
                "max_y": max(ys),
                "end_y": ys[-1],
                "rmse_vs_ref": None,
            })

    residuals = []
    if traces and family != "sieve":
        preferred = {"counting": "empirical_pi2", "gaps": "empirical_gaps"}.get(family)
        ref_index = next((i for i, trace in enumerate(traces) if trace["fid"] == preferred), 0)
        ref_trace = traces[ref_index]
        reference = {"kind": "series", "fid": ref_trace["fid"], "label": ref_trace["label"]}
        ref_y = ref_trace["y"]
        summary_rows[ref_index]["is_reference"] = True
        for idx, trace in enumerate(traces):
            if idx == ref_index:
                continue
            cand_y = trace["y"]
            diff = [cand_y[j] - ref_y[j] for j in range(len(x_grid))]
            rmse = _sanitize_number(math.sqrt(sum(d * d for d in diff) / max(1, len(diff))))
            residuals.append({
                "label": f"{trace['label']} − {ref_trace['label']}",
                "x": x_grid,
                "y": diff,
                "rmse": rmse,
            })
            if idx < len(summary_rows):
                summary_rows[idx]["rmse_vs_ref"] = rmse

    # Always minimize total_runtime for B_opt (even if user unchecked total_runtime in plot)
    if family == "sieve":
        tot_vars = var_configs.get("total_runtime", {}) if isinstance(var_configs.get("total_runtime"), dict) else {}
        base_tot = {k: _safe_float(cfg.get("val"), 0.0) for k, cfg in tot_vars.items() if isinstance(cfg, dict)}
        base_tot["primorial_pm"] = primorial_pm
        tot_ys = [eval_formula_point("sieve", "total_runtime", x, base_tot, None) for x in x_grid]
        min_idx = min(range(len(tot_ys)), key=lambda i: tot_ys[i])
        b_opt_info = {
            "B_opt": x_grid[min_idx],
            "min_hours": tot_ys[min_idx],
            "exponent_n": _safe_int(base_tot.get("n"), 1_290_000, 1000, 100_000_000),
            "span_S": _safe_int(base_tot.get("S"), 1_500_000, 1, 10_000_000_000),
            "prst_workers": _safe_int(base_tot.get("Wprst"), 3, 1, 256),
            "primorial_P_m": primorial_pm,
            "primorial_boost": _primorial_boost_factor(primorial_pm, x_grid[min_idx]),
            "model": "uncalibrated-v1",
        }
        reference = {"kind": "optimum", "label": "Estimated total time at the best sampled B"}
        residuals.append({"label": "Hours above the estimated optimum", "x": x_grid,
                          "y": [cost - tot_ys[min_idx] for cost in tot_ys], "rmse": None})

    return {
        "traces": traces,
        "residuals": residuals,
        "heatmap": heatmap,
        "summary_rows": summary_rows,
        "b_opt_info": b_opt_info,
        "reference": reference,
    }



STATIC_MIME_TYPES = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
}

OFFLINE_ONLY_MODE = False


def has_offline_web_assets() -> bool:
    """Return True if bundled KaTeX and Plotly vendor files exist locally."""
    return (
        (ASSETS_VENDOR_DIR / "katex" / "katex.min.css").is_file()
        and (ASSETS_VENDOR_DIR / "katex" / "katex.min.js").is_file()
        and (ASSETS_VENDOR_DIR / "plotly" / "plotly.min.js").is_file()
    )


def render_html_page() -> str:
    """Inject either local offline /static/vendor tags (zero CDN) or dev CDN fallback."""
    if has_offline_web_assets():
        head_tags = (
            '<link rel="stylesheet" href="/static/vendor/katex/katex.min.css" />\n'
            '<script defer src="/static/vendor/katex/katex.min.js"></script>\n'
            '<script defer src="/static/vendor/plotly/plotly.min.js"></script>'
        )
    elif OFFLINE_ONLY_MODE:
        head_tags = "<!-- Offline-only mode active; vendor assets not found in assets/vendor -->"
    else:
        head_tags = (
            '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css" />\n'
            '<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>\n'
            '<script defer src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>'
        )
    return HTML_PAGE.replace("<!--__ASSET_TAGS__-->", head_tags)


def resolve_safe_static_file(url_path: str) -> Path | None:
    """Resolve /static/vendor/<relpath> safely inside ASSETS_VENDOR_DIR (blocks traversal)."""
    prefix = "/static/vendor/"
    if not url_path.startswith(prefix):
        return None
    rel_raw = unquote(url_path[len(prefix):].split("?", 1)[0])
    if not rel_raw or "\\" in rel_raw or "\x00" in rel_raw:
        return None
    try:
        base = ASSETS_VENDOR_DIR.resolve()
        candidate = (base / rel_raw).resolve()
        if not candidate.is_relative_to(base):
            return None
        if not candidate.is_file():
            return None
        if candidate.suffix.lower() not in STATIC_MIME_TYPES:
            return None
        return candidate
    except Exception:
        return None


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>TwinPrimeSuite — Theory Lab &amp; Live Campaign Monitor</title>
<!--__ASSET_TAGS__-->
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-alt: #162033;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-dim: rgba(56, 189, 248, 0.15);
    --green: #22c55e;
    --amber: #f59e0b;
    --danger: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }
  header {
    background: var(--panel-alt);
    border-bottom: 1px solid var(--border);
    padding: 10px 18px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
  }
  header h1 { margin: 0; font-size: 15px; font-weight: 600; }
  header .sub { font-size: 12px; color: var(--muted); }
  .nav-tabs {
    display: flex; gap: 6px; background: var(--bg); padding: 4px;
    border-radius: 7px; border: 1px solid var(--border);
  }
  .nav-tab {
    background: transparent; border: none; color: var(--muted);
    padding: 6px 14px; border-radius: 5px; font-size: 12.5px; font-weight: 600; cursor: pointer;
  }
  .nav-tab.active { background: var(--accent); color: #0f172a; }
  .view-panel { flex: 1; overflow: hidden; display: none; }
  .view-panel.active { display: flex; }
  .layout { display: grid; grid-template-columns: 375px 1fr; width: 100%; height: 100%; overflow: hidden; }
  .sidebar {
    background: var(--panel); border-right: 1px solid var(--border);
    padding: 14px; overflow-y: auto; display: flex; flex-direction: column; gap: 14px;
  }
  .main {
    padding: 14px; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; width: 100%;
  }
  .card { background: var(--panel-alt); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }
  .card-title { font-size: 11px; text-transform: uppercase; letter-spacing: 0.7px; color: var(--muted); margin-bottom: 8px; font-weight: 700; }
  select, input[type="number"] {
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 5px; padding: 6px 8px; font-size: 12.5px; width: 100%;
  }
  .formula-item { border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; margin-bottom: 8px; background: rgba(15, 23, 42, 0.55); }
  .formula-item.active { border-color: var(--accent); background: rgba(56, 189, 248, 0.07); }
  .formula-header { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .formula-header label { display: flex; align-items: center; gap: 7px; font-size: 13px; font-weight: 600; cursor: pointer; }
  .badge { font-size: 10px; padding: 2px 7px; border-radius: 999px; font-weight: 600; white-space: nowrap; }
  .badge-proven { background: rgba(34, 197, 94, 0.18); color: #4ade80; border: 1px solid rgba(34, 197, 94, 0.4); }
  .badge-conjecture { background: rgba(245, 158, 11, 0.18); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.4); }
  .badge-operational { background: rgba(56, 189, 248, 0.18); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.4); }
  .badge-experimental { background: rgba(168, 85, 247, 0.18); color: #c084fc; border: 1px solid rgba(168, 85, 247, 0.4); }
  .badge-idle { background: rgba(148, 163, 184, 0.18); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.35); }
  .eq-box { margin-top: 8px; padding: 8px 10px; background: var(--bg); border-radius: 5px; font-size: 14px; overflow-x: auto; border: 1px solid #263349; }
  .var-token { cursor: pointer; color: var(--accent) !important; border-bottom: 1.5px dashed var(--accent); padding: 0 3px; border-radius: 3px; font-weight: 700; }
  .var-token:hover { background: var(--accent-dim); }
  .pill-row { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }
  .var-pill { font-size: 11px; background: var(--panel); border: 1px solid var(--border); color: var(--accent); padding: 3px 8px; border-radius: 999px; cursor: pointer; }
  .var-pill.selected { background: var(--accent); color: #0f172a; font-weight: 700; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 6px; }
  .grid-4 { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
  .field label { display: block; font-size: 11px; color: var(--muted); margin-bottom: 3px; }
  .mode-tabs { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 4px; margin: 8px 0; }
  .mode-btn { background: var(--bg); border: 1px solid var(--border); color: var(--muted); padding: 5px; border-radius: 5px; font-size: 11px; cursor: pointer; font-weight: 600; }
  .mode-btn.active { background: var(--accent-dim); border-color: var(--accent); color: var(--accent); }
  .btn-primary { background: var(--accent); color: #0f172a; border: none; border-radius: 6px; padding: 7px 12px; font-weight: 700; font-size: 12px; cursor: pointer; }
  .btn-secondary { background: var(--panel); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 6px 12px; font-weight: 600; font-size: 12px; cursor: pointer; }
  .btn-danger { background: rgba(239, 68, 68, 0.16); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.45); border-radius: 6px; padding: 6px 12px; font-weight: 700; font-size: 12px; cursor: pointer; }
  .btn-primary:hover, .btn-secondary:hover, .btn-danger:hover { filter: brightness(1.1); }
  .campaign-controls { display: flex; align-items: end; flex-wrap: wrap; gap: 8px 16px; }
  .campaign-action { display: flex; align-items: end; flex-wrap: wrap; gap: 6px; }
  .campaign-action select { max-width: min(390px, 68vw); }
  .campaign-controls fieldset { flex-basis: 100%; min-width: 0; margin: 0; border: 1px solid var(--border); }
  .campaign-controls fieldset input { max-width: 100%; }
  .batches-scroll { max-height: 220px; overflow: auto; }
  .batches-scroll thead th { position: sticky; top: 0; z-index: 1; background: var(--panel-alt); box-shadow: 0 1px var(--border); }
  button:disabled { opacity: 0.45; cursor: default; filter: none; }
  #monActionMessage { flex-basis: 100%; }
  #monActionMessage:empty { display: none; }
  .chart-stack { display: flex; flex-direction: column; gap: 10px; }
  .plot-box { background: var(--panel-alt); border: 1px solid var(--border); border-radius: 8px; padding: 8px; min-height: 330px; }
  .plot-box.small { min-height: 195px; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
  .banner { background: rgba(56, 189, 248, 0.1); border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 6px; padding: 8px 12px; font-size: 12.5px; display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .kpi-card { background: var(--panel-alt); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }
  .kpi-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.5px; }
  .kpi-val { font-size: 20px; font-weight: 700; margin-top: 4px; color: var(--text); }
  .kpi-sub { font-size: 11px; color: var(--muted); margin-top: 3px; }
  .progress-wrap { width: 100%; height: 12px; background: var(--bg); border-radius: 999px; overflow: hidden; border: 1px solid var(--border); margin-top: 8px; }
  .progress-fill { height: 100%; background: linear-gradient(90deg, #38bdf8, #22c55e); width: 0%; transition: width 0.3s ease; }
  .hint { font-size: 11px; color: var(--muted); line-height: 1.4; }
  .err-toast { display: none; background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.5); color: #fecaca; padding: 8px 12px; border-radius: 6px; font-size: 12px; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  #shutdownOverlay { display: none; position: fixed; inset: 0; background: rgba(15, 23, 42, 0.94); z-index: 9999; align-items: center; justify-content: center; flex-direction: column; gap: 10px; text-align: center; }
</style>
</head>
<body>
<div id="shutdownOverlay">
  <h2 style="margin:0; color:#4ade80;">Server Stopped Cleanly</h2>
  <p style="margin:0; color:#94a3b8; font-size:13px;">Port and background threads have been released. You may close this browser tab.</p>
</div>

<header>
  <div>
    <h1>TwinPrimeSuite — Theory Lab &amp; Campaign Monitor</h1>
    <div class="sub" id="hwBanner">Loading hardware profile &amp; exact twin-prime cache...</div>
  </div>
  <div class="nav-tabs">
    <button class="nav-tab active" id="tabBtnLab" onclick="switchTopTab('lab')">Formula &amp; Sieve Lab</button>
    <button class="nav-tab" id="tabBtnMonitor" onclick="switchTopTab('monitor')">Live Campaign Monitor</button>
  </div>
  <div>
    <button class="btn-danger" onclick="stopServer()">Stop Server</button>
  </div>
</header>

<div id="viewLab" class="view-panel active">
  <div class="layout">
    <aside class="sidebar">
      <div class="card">
        <div class="card-title">1. Compatible Formula Family</div>
        <select id="familySelect"></select>
        <div class="hint" style="margin-top:6px;">
          Formulas in a family share the same X-axis domain and Y-units so overlays and residual differences are valid.
        </div>
      </div>

      <div class="card">
        <div class="card-title">2. Select 1 or More Formulas</div>
        <div id="formulaList"></div>
      </div>

      <div class="card">
        <div class="card-title">3. Variable Tuner &amp; Sweep Mode</div>
        <div id="varEditorBody" class="hint">Click a highlighted variable in any active formula above.</div>
      </div>

      <div class="card">
        <div class="card-title">4. Primary X-Axis Range</div>
        <div class="grid-3">
          <div class="field"><label>Start</label><input type="number" id="xStart" step="any" /></div>
          <div class="field"><label>End</label><input type="number" id="xEnd" step="any" /></div>
          <div class="field"><label>Steps</label><input type="number" id="xSteps" min="5" max="300" /></div>
        </div>
        <div style="margin-top:8px; display:flex; align-items:center; justify-content:space-between;">
          <label style="font-size:12px; color:var(--muted); cursor:pointer;">
            <input type="checkbox" id="xLog" /> Logarithmic X-axis
          </label>
          <button class="btn-primary" onclick="runEvaluation()">Update Plot</button>
        </div>
      </div>
    </aside>

    <main class="main">
      <div id="errToast" class="err-toast"></div>

      <div id="sieveExportBanner" class="banner" style="display:none;">
        <div id="bOptSummary"></div>
        <div style="display:flex; align-items:center; gap:8px;">
          <label style="font-size:11.5px; color:var(--muted);">Primorial cutoff P_m:
            <select id="primorialInput" onchange="runEvaluation()"></select>
          </label>
          <button class="btn-primary" id="exportConfig" style="white-space:nowrap;" onclick="exportToConfig()" disabled>
            Export B_opt (JSON + CSV)
          </button>
        </div>
      </div>

      <div class="chart-stack">
        <div class="plot-box" id="mainPlot"></div>
        <div class="plot-box small" id="residualPlot"></div>
        <div class="plot-box" id="heatmapPlot" style="display:none;"></div>
      </div>

      <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
          <div class="card-title" style="margin:0;">Numerical Audit Summary</div>
          <button class="btn-primary" id="exportCsv" onclick="exportDataCsv()" disabled>Export Plot &amp; Residuals (CSV)</button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Series</th>
              <th>Min Y</th>
              <th>Max Y</th>
              <th>End Y</th>
              <th>RMSE vs Reference</th>
            </tr>
          </thead>
          <tbody id="summaryBody"></tbody>
        </table>
      </div>
    </main>
  </div>
</div>

<div id="viewMonitor" class="view-panel">
  <main class="main" style="max-width:1400px; margin:0 auto;">
    <div class="banner">
      <div style="display:flex; align-items:center; gap:10px;">
        <span id="monStatusBadge" class="badge badge-idle">IDLE</span>
        <span id="monStatusLine" class="mono" style="font-size:12px;">Waiting for logs\campaign_status.json...</span>
      </div>
      <div style="display:flex; align-items:center; gap:10px;">
        <label style="font-size:12px; color:var(--muted); cursor:pointer;">
          <input type="checkbox" id="monAutoRefresh" checked onchange="toggleMonitorPolling()" /> Auto-refresh (3s)
        </label>
        <button class="btn-secondary" onclick="refreshMonitor()">Refresh Now</button>
      </div>
    </div>

    <div class="card campaign-controls">
      <div class="campaign-action">
        <div class="field">
          <label for="monPreset">Campaign preset</label>
          <select id="monPreset" onchange="updateCustomCampaign()">
            <option value="pilot">Pilot</option>
            <option value="discovery50k">Discovery / Production</option>
            <option value="record">World-Record Profile</option>
            <option value="custom">Custom / World Record (M=1)</option>
          </select>
        </div>
        <label class="btn-secondary"><input type="checkbox" id="monSieveOnly"> Sieve only</label>
        <button class="btn-primary" id="monRun" onclick="campaignAction('run')" disabled>Run</button>
      </div>
      <div class="campaign-action">
        <div class="field">
          <label for="monBatch">Saved batch</label>
          <select id="monBatch"></select>
        </div>
        <button class="btn-secondary" id="monResume" onclick="campaignAction('resume')" disabled>Resume</button>
      </div>
      <button class="btn-danger" id="monStop" onclick="campaignAction('stop')" disabled>Pause / Stop</button>
      <fieldset id="monCustom" hidden>
        <legend>Exhaustive search (M=1)</legend>
        <div class="campaign-action">
          <label class="field">Exponent n <input id="monCustomN" inputmode="numeric" size="11" oninput="updateCustomCampaign()"></label>
          <label class="field">Starting odd k <input id="monCustomK" inputmode="numeric" size="16" oninput="updateCustomCampaign()"></label>
          <label class="field">Coefficient span <input id="monCustomSpan" inputmode="numeric" size="11"></label>
          <label class="field">Sieve bound B <input id="monCustomB" inputmode="numeric" size="16"></label>
        </div>
        <div class="hint" id="monCustomDigits" aria-live="polite"></div>
      </fieldset>
      <div class="hint" id="monActionMessage" role="status"></div>
    </div>

    <div class="grid-4">
      <div class="kpi-card">
        <div class="kpi-label" id="kpiProgressLabel">Batch Progress</div>
        <div class="kpi-val" id="kpiProgress">0.0%</div>
        <div class="kpi-sub" id="kpiProgressSub">0 / 0 survivors</div>
        <div class="progress-wrap"><div class="progress-fill" id="monProgressBar"></div></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label" id="kpiRateLabel">PRST Throughput &amp; ETA</div>
        <div class="kpi-val" id="kpiRate">0.0 / hr</div>
        <div class="kpi-sub" id="kpiEta">ETA: --</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Confirmed Twin Primes</div>
        <div class="kpi-val" style="color:#4ade80;" id="kpiTwins">0</div>
        <div class="kpi-sub" id="kpiSessionTwins">Session found: 0</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Active Search Target</div>
        <div class="kpi-val" style="font-size:16px;" id="kpiTarget">--</div>
        <div class="kpi-sub" id="kpiWorkers">Workers: -- | B: --</div>
      </div>
    </div>

    <div class="card" id="monWorkerCard" hidden>
      <div class="card-title" id="monWorkerTitle"></div>
      <div style="max-height:240px; overflow:auto;">
        <table aria-labelledby="monWorkerTitle">
          <thead><tr id="monWorkerHeader"></tr></thead>
          <tbody id="monWorkerBody"></tbody>
        </table>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-title">Candidate Outcome Breakdown</div>
        <div id="monBreakdownPlot" style="height:240px;"></div>
      </div>
      <div class="card">
        <div class="card-title">Active Hardware Profile (Read-Only)</div>
        <div id="monHwDetails" class="hint mono" style="white-space:pre-wrap; font-size:12px; line-height:1.6;">No hardware_profile.json loaded yet.</div>
      </div>
    </div>

    <div class="card">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
        <div class="card-title" style="margin:0;">Confirmed Twin-Prime Discoveries (logs\found_twins.csv)</div>
        <span class="hint" id="monTwinsCountHint">0 total rows</span>
      </div>
      <div style="max-height:240px; overflow-y:auto;">
        <table>
          <thead>
            <tr>
              <th>Timestamp</th>
              <th>Expression</th>
              <th>Digits</th>
              <th>k</th>
              <th>Mult</th>
              <th>PRST (-1 / +1)</th>
            </tr>
          </thead>
          <tbody id="monTwinsBody">
            <tr><td colspan="6" class="hint">No confirmed twin primes logged yet.</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-title" id="monBatchesTitle">Recent Batches</div>
      <div class="batches-scroll">
        <table>
          <thead>
            <tr>
              <th>Batch File</th>
              <th>Preset</th>
              <th>Exponent n</th>
              <th>Mult</th>
              <th>Sieve B_max</th>
              <th>Pending / Total</th>
              <th>Confirmed Twins</th>
              <th>Probable Twins</th>
              <th>Modified</th>
            </tr>
          </thead>
          <tbody id="monBatchesBody">
            <tr><td colspan="9" class="hint">No batch JSON files found yet.</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </main>
</div>

<script>
let CATALOG = null;
let CURRENT_FAMILY = "counting";
let SELECTED_FORMULAS = new Set(["empirical_pi2", "hl_li2"]);
let VAR_CONFIGS = {};
let ACTIVE_VAR = null;
let EVAL_SEQ = 0;
let ACTIVE_TAB = "lab";
let MONITOR_TIMER = null;
let SERVER_STOPPED = false;
let CAMPAIGN_CONTROL = {};
let CAMPAIGN_ACTION_PENDING = false;
let CAMPAIGN_ACTION_ERROR = "";
let MONITOR_BATCH_OPTIONS = "";
let MONITOR_BATCH_TARGET = "";
let MONITOR_REQUEST = 0;

function escHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => (
    {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]
  ));
}

function showError(msg) {
  const el = document.getElementById("errToast");
  el.textContent = msg;
  el.style.display = msg ? "block" : "none";
  document.getElementById("exportCsv").disabled = !!msg || !window.LATEST_EVAL;
  document.getElementById("exportConfig").disabled = !!msg || !window.LATEST_B_OPT;
}

function safeNum(val, fallback) {
  const n = Number(val);
  return Number.isFinite(n) ? n : fallback;
}

function switchTopTab(tab) {
  ACTIVE_TAB = tab;
  document.getElementById("viewLab").classList.toggle("active", tab === "lab");
  document.getElementById("viewMonitor").classList.toggle("active", tab === "monitor");
  document.getElementById("tabBtnLab").classList.toggle("active", tab === "lab");
  document.getElementById("tabBtnMonitor").classList.toggle("active", tab === "monitor");

  if (tab === "monitor") {
    refreshMonitor();
    toggleMonitorPolling();
  } else {
    stopMonitorPolling();
    if (window.Plotly) {
      ["mainPlot", "residualPlot", "heatmapPlot"].forEach((id) => {
        const el = document.getElementById(id);
        if (el && el.style.display !== "none" && el.data) window.Plotly.Plots.resize(el);
      });
    }
  }
}

function stopMonitorPolling() {
  if (MONITOR_TIMER !== null) {
    clearInterval(MONITOR_TIMER);
    MONITOR_TIMER = null;
  }
}

function toggleMonitorPolling() {
  stopMonitorPolling();
  if (SERVER_STOPPED || ACTIVE_TAB !== "monitor") return;
  if (document.getElementById("monAutoRefresh").checked) {
    MONITOR_TIMER = setInterval(refreshMonitor, 3000);
  }
}

async function init() {
  try {
    const res = await fetch("/api/catalog");
    CATALOG = await res.json();
  } catch (e) {
    showError("Failed to connect to local server: " + e.message);
    return;
  }

  const hw = CATALOG.hardware;
  document.getElementById("hwBanner").textContent =
    `Exact cache: ${CATALOG.empirical_pairs.toLocaleString()} twin pairs | Hardware: ${hw.physical_cores}P (${hw.prst_workers} PRST, ${hw.sieve_backend}) | Assets: ${CATALOG.offline_assets ? "100% Offline" : "CDN Dev Fallback"}`;
  const primorial = document.getElementById("primorialInput");
  primorial.replaceChildren(...CATALOG.primorial_choices.map(p => new Option(p === 1 ? "1 (M=1)" : String(p), p)));
  primorial.value = hw.primorial_P_m ?? 1;
  for (const [key, id] of Object.entries(CUSTOM_FIELDS)) {
    document.getElementById(id).value = CATALOG.custom_campaign[key];
  }
  updateCustomCampaign();

  for (const [famKey, fam] of Object.entries(CATALOG.families)) {
    VAR_CONFIGS[famKey] = {};
    for (const [fid, fdef] of Object.entries(fam.formulas)) {
      VAR_CONFIGS[famKey][fid] = {};
      for (const [vname, vdef] of Object.entries(fdef.vars)) {
        VAR_CONFIGS[famKey][fid][vname] = {
          mode: "single",
          val: vdef.val,
          start: vdef.min,
          end: vdef.max,
          steps: 6
        };
      }
    }
  }

  const famSel = document.getElementById("familySelect");
  for (const [famKey, fam] of Object.entries(CATALOG.families)) {
    const opt = document.createElement("option");
    opt.value = famKey;
    opt.textContent = fam.title;
    famSel.appendChild(opt);
  }
  famSel.addEventListener("change", () => switchFamily(famSel.value));
  switchFamily("counting");
}

function switchFamily(famKey) {
  CURRENT_FAMILY = famKey;
  const fam = CATALOG.families[famKey];
  const fids = Object.keys(fam.formulas);
  SELECTED_FORMULAS = new Set(fids.slice(0, Math.min(2, fids.length)));

  document.getElementById("xStart").value = fam.x_default.start;
  document.getElementById("xEnd").value = fam.x_default.end;
  document.getElementById("xSteps").value = fam.x_default.steps;
  document.getElementById("xLog").checked = !!fam.x_default.log;

  ACTIVE_VAR = null;
  for (const fid of SELECTED_FORMULAS) {
    const vnames = Object.keys(fam.formulas[fid].vars);
    if (vnames.length > 0) {
      ACTIVE_VAR = { fid, vname: vnames[0] };
      break;
    }
  }

  renderFormulaCards();
  renderVarEditor();
  runEvaluation();
}

function renderFormulaCards() {
  const fam = CATALOG.families[CURRENT_FAMILY];
  const container = document.getElementById("formulaList");
  container.innerHTML = "";

  for (const [fid, fdef] of Object.entries(fam.formulas)) {
    const isChecked = SELECTED_FORMULAS.has(fid);
    const card = document.createElement("div");
    card.className = "formula-item" + (isChecked ? " active" : "");

    const badgeClass = "badge badge-" + escHtml(fdef.badge_type);
    card.innerHTML = `
      <div class="formula-header">
        <label>
          <input type="checkbox" ${isChecked ? "checked" : ""} data-fid="${escHtml(fid)}" />
          <span>${escHtml(fdef.name)}</span>
        </label>
        <span class="${badgeClass}">${escHtml(fdef.badge)}</span>
      </div>
      <div class="eq-box" id="eq_${escHtml(fid)}"></div>
      <div class="pill-row" id="pills_${escHtml(fid)}"></div>
    `;

    card.querySelector("input[type=checkbox]").addEventListener("change", (e) => {
      if (e.target.checked) {
        SELECTED_FORMULAS.add(fid);
      } else if (SELECTED_FORMULAS.size > 1) {
        SELECTED_FORMULAS.delete(fid);
      } else {
        e.target.checked = true;
        return;
      }
      renderFormulaCards();
      runEvaluation();
    });

    container.appendChild(card);

    const eqEl = document.getElementById(`eq_${fid}`);
    if (window.katex) {
      window.katex.render(fdef.latex, eqEl, { trust: true, throwOnError: false });
    } else {
      eqEl.textContent = fdef.fallback;
    }

    eqEl.querySelectorAll("[data-var]").forEach((el) => {
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (!SELECTED_FORMULAS.has(fid)) SELECTED_FORMULAS.add(fid);
        ACTIVE_VAR = { fid, vname: el.getAttribute("data-var") };
        renderFormulaCards();
        renderVarEditor();
      });
    });

    const pillRow = document.getElementById(`pills_${fid}`);
    for (const [vname] of Object.entries(fdef.vars)) {
      const cfg = VAR_CONFIGS[CURRENT_FAMILY][fid][vname];
      const pill = document.createElement("button");
      pill.type = "button";
      const isSel = ACTIVE_VAR && ACTIVE_VAR.fid === fid && ACTIVE_VAR.vname === vname;
      pill.className = "var-pill" + (isSel ? " selected" : "");
      pill.textContent = cfg.mode === "single"
        ? `${vname} = ${cfg.val}`
        : `${vname}: [${cfg.start}..${cfg.end}] (${cfg.mode === "sweep_a" ? "Mode a" : "Mode b"})`;
      pill.addEventListener("click", () => {
        if (!SELECTED_FORMULAS.has(fid)) SELECTED_FORMULAS.add(fid);
        ACTIVE_VAR = { fid, vname };
        renderFormulaCards();
        renderVarEditor();
      });
      pillRow.appendChild(pill);
    }
  }
}

function clearOtherSweeps(keepFid, keepVname) {
  for (const [fid, fvars] of Object.entries(VAR_CONFIGS[CURRENT_FAMILY])) {
    for (const [vname, cfg] of Object.entries(fvars)) {
      if (!(fid === keepFid && vname === keepVname) && cfg.mode !== "single") {
        cfg.mode = "single";
      }
    }
  }
}

function renderVarEditor() {
  const body = document.getElementById("varEditorBody");
  if (!ACTIVE_VAR) {
    body.innerHTML = `<div class="hint">This formula has no free parameters. Click a variable in another formula to tune it.</div>`;
    return;
  }
  const { fid, vname } = ACTIVE_VAR;
  const fdef = CATALOG.families[CURRENT_FAMILY].formulas[fid];
  const vdef = fdef.vars[vname];
  const cfg = VAR_CONFIGS[CURRENT_FAMILY][fid][vname];
  if (vdef.choices) {
    const label = document.createElement("label");
    label.textContent = vdef.label;
    const select = document.createElement("select");
    for (const choice of vdef.choices) select.add(new Option(String(choice), String(choice)));
    select.value = String(cfg.val);
    select.onchange = () => {
      cfg.val = Number(select.value);
      renderFormulaCards();
      runEvaluation();
    };
    label.appendChild(select);
    body.replaceChildren(label);
    return;
  }

  body.innerHTML = `
    <div style="font-size:12.5px; font-weight:600; margin-bottom:4px;">
      ${escHtml(fdef.name)} &rarr; <span style="color:var(--accent);">${escHtml(vdef.label)}</span>
    </div>
    <div class="mode-tabs">
      <button type="button" class="mode-btn ${cfg.mode === "single" ? "active" : ""}" data-m="single">Single Value</button>
      <button type="button" class="mode-btn ${cfg.mode === "sweep_a" ? "active" : ""}" data-m="sweep_a">Mode 'a' Sweep</button>
      <button type="button" class="mode-btn ${cfg.mode === "sweep_b" ? "active" : ""}" data-m="sweep_b">Mode 'b' Sweep</button>
    </div>
    <div id="varModeFields"></div>
  `;

  body.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const m = btn.getAttribute("data-m");
      if (m !== "single") clearOtherSweeps(fid, vname);
      cfg.mode = m;
      renderVarEditor();
      renderFormulaCards();
      runEvaluation();
    });
  });

  const fields = document.getElementById("varModeFields");
  if (cfg.mode === "single") {
    fields.innerHTML = `
      <div class="field">
        <label>Value (${escHtml(vdef.min)} to ${escHtml(vdef.max)})</label>
        <input type="range" id="varSlider" min="${escHtml(vdef.min)}" max="${escHtml(vdef.max)}" step="${escHtml(vdef.step)}" value="${escHtml(cfg.val)}" style="width:100%;" />
        <input type="number" id="varNum" step="any" value="${escHtml(cfg.val)}" style="margin-top:6px;" />
      </div>
    `;
    const slider = document.getElementById("varSlider");
    const num = document.getElementById("varNum");
    slider.addEventListener("input", () => {
      cfg.val = safeNum(slider.value, vdef.val);
      num.value = cfg.val;
      renderFormulaCards();
      runEvaluation();
    });
    num.addEventListener("change", () => {
      cfg.val = safeNum(num.value, vdef.val);
      slider.value = cfg.val;
      renderFormulaCards();
      runEvaluation();
    });
  } else {
    const desc = cfg.mode === "sweep_a"
      ? "Mode 'a': Varies this parameter step-by-step; for each value, evaluates the full X-range (overlaid curves)."
      : "Mode 'b': Evaluates each X-step while sweeping this parameter from Start to End (envelope + 2D heatmap).";
    fields.innerHTML = `
      <div class="hint" style="margin-bottom:6px;">${escHtml(desc)}</div>
      <div class="grid-3">
        <div class="field"><label>Start</label><input type="number" id="swStart" step="any" value="${escHtml(cfg.start)}" /></div>
        <div class="field"><label>End</label><input type="number" id="swEnd" step="any" value="${escHtml(cfg.end)}" /></div>
        <div class="field"><label>Steps (2-25)</label><input type="number" id="swSteps" min="2" max="25" value="${escHtml(cfg.steps)}" /></div>
      </div>
    `;
    ["swStart", "swEnd", "swSteps"].forEach((id) => {
      document.getElementById(id).addEventListener("change", () => {
        cfg.start = safeNum(document.getElementById("swStart").value, vdef.min);
        cfg.end = safeNum(document.getElementById("swEnd").value, vdef.max);
        cfg.steps = Math.max(2, Math.min(25, Math.round(safeNum(document.getElementById("swSteps").value, 6))));
        renderFormulaCards();
        runEvaluation();
      });
    });
  }
}

async function runEvaluation() {
  if (SERVER_STOPPED) return;
  const seq = ++EVAL_SEQ;
  window.LATEST_EVAL = window.LATEST_B_OPT = null;
  showError("");
  const fam = CATALOG.families[CURRENT_FAMILY];
  const payload = {
    family: CURRENT_FAMILY,
    selected_formulas: Array.from(SELECTED_FORMULAS),
    x_cfg: {
      start: safeNum(document.getElementById("xStart").value, fam.x_default.start),
      end: safeNum(document.getElementById("xEnd").value, fam.x_default.end),
      steps: Math.round(safeNum(document.getElementById("xSteps").value, fam.x_default.steps)),
      log: document.getElementById("xLog").checked,
    },
    var_configs: VAR_CONFIGS[CURRENT_FAMILY],
    primorial_pm: Number(document.getElementById("primorialInput").value),
  };

  try {
    const res = await fetch("/api/evaluate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (seq !== EVAL_SEQ) return;
    if (!res.ok || data.error) { showError("Evaluation error: " + (data.error || res.status)); return; }
    renderCharts(data);
    renderSummary(data);
    window.LATEST_EVAL = { family: CURRENT_FAMILY, ...data };
    showError("");
  } catch (e) {
    if (seq === EVAL_SEQ && !SERVER_STOPPED) showError("Request failed: " + e.message);
  }
}

function renderCharts(data) {
  const fam = CATALOG.families[CURRENT_FAMILY];
  const isLogX = document.getElementById("xLog").checked;
  const palette = ["#38bdf8", "#22c55e", "#f59e0b", "#c084fc", "#f43f5e", "#2dd4bf", "#fb923c"];

  const plotTraces = [];
  data.traces.forEach((tr, idx) => {
    const color = palette[idx % palette.length];
    if (tr.is_sweep_b) {
      plotTraces.push({ x: tr.x, y: tr.y_max, type: "scatter", mode: "lines", line: { width: 0 }, showlegend: false, hoverinfo: "skip" });
      plotTraces.push({ x: tr.x, y: tr.y_min, type: "scatter", mode: "lines", fill: "tonexty", fillcolor: "rgba(56, 189, 248, 0.18)", line: { width: 0 }, name: "Mode b Min–Max Envelope" });
      plotTraces.push({ x: tr.x, y: tr.y, type: "scatter", mode: "lines", line: { color: "#38bdf8", width: 2.5 }, name: tr.label });
    } else {
      plotTraces.push({ x: tr.x, y: tr.y, type: "scatter", mode: "lines", line: { color, width: 2.2 }, name: tr.label });
    }
  });

  const baseLayout = {
    paper_bgcolor: "rgba(0,0,0,0)",
    plot_bgcolor: "#0f172a",
    font: { color: "#f1f5f9", size: 12 },
    margin: { l: 64, r: 24, t: 56, b: 54 },
    xaxis: { title: fam.x_label, type: isLogX ? "log" : "linear", gridcolor: "#1e293b" },
    yaxis: { title: fam.y_label, gridcolor: "#1e293b" },
    legend: { orientation: "h", y: -0.27, yanchor: "top" },
  };

  if (window.Plotly) {
    window.Plotly.newPlot("mainPlot", plotTraces, { ...baseLayout, title: fam.title }, { responsive: true });

    const resBox = document.getElementById("residualPlot");
    if (data.residuals && data.residuals.length > 0) {
      resBox.style.display = "block";
      const resTraces = data.residuals.map((r, i) => ({
        x: r.x, y: r.y, type: "scatter", mode: "lines",
        line: { color: palette[(i + 1) % palette.length], width: 1.8 },
        name: r.rmse === null ? r.label : `${r.label} (RMSE=${r.rmse.toExponential(2)})`
      }));
      window.Plotly.newPlot("residualPlot", resTraces, {
        ...baseLayout,
        title: data.reference?.kind === "optimum" ? "Cost Above Estimated Optimum" : "Model − " + (data.reference?.label || "Reference"),
        yaxis: { title: data.reference?.kind === "optimum" ? "Excess hours" : "Residual ΔY", gridcolor: "#1e293b", zerolinecolor: "#64748b" },
      }, { responsive: true });
    } else {
      resBox.style.display = "none";
    }

    const hmBox = document.getElementById("heatmapPlot");
    if (data.heatmap) {
      hmBox.style.display = "block";
      window.Plotly.newPlot("heatmapPlot", [{
        x: data.heatmap.x, y: data.heatmap.v, z: data.heatmap.z,
        type: "heatmap", colorscale: "Viridis"
      }], {
        ...baseLayout,
        title: `Mode 'b' Cross-Section Surface: ${data.heatmap.fid} across (X, ${data.heatmap.vname})`,
        yaxis: { title: data.heatmap.vname, gridcolor: "#1e293b" },
      }, { responsive: true });
    } else {
      hmBox.style.display = "none";
    }
  }
}

function renderSummary(data) {
  const tbody = document.getElementById("summaryBody");
  tbody.innerHTML = "";
  for (const row of data.summary_rows) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${escHtml(row.series)}</td>
      <td>${escHtml(Number(row.min_y).toPrecision(5))}</td>
      <td>${escHtml(Number(row.max_y).toPrecision(5))}</td>
      <td>${escHtml(Number(row.end_y).toPrecision(5))}</td>
      <td>${row.rmse_vs_ref !== null ? escHtml(Number(row.rmse_vs_ref).toExponential(3)) : (row.is_reference ? "Reference (0)" : "—")}</td>
    `;
    tbody.appendChild(tr);
  }

  const banner = document.getElementById("sieveExportBanner");
  if (data.b_opt_info) {
    banner.style.display = "flex";
    const info = data.b_opt_info;
    window.LATEST_B_OPT = info;
    document.getElementById("bOptSummary").innerHTML =
      `<strong>Best sampled cutoff B_opt ≈ ${escHtml(info.B_opt.toExponential(2))}</strong> &rarr; Uncalibrated estimate ${escHtml(info.min_hours.toFixed(2))} hrs/span | Primorial P_m=${escHtml(info.primorial_P_m)} boost: <strong>${escHtml(info.primorial_boost.toFixed(2))}×</strong>`;
  } else {
    banner.style.display = "none";
    window.LATEST_B_OPT = null;
  }
}

function renderCampaignControls(data) {
  const control = CAMPAIGN_CONTROL = data.control || {};
  const current = data.status?.pid === control.pid ? data.status : null;
  const select = document.getElementById("monBatch");
  const eligible = (data.batches || []).filter(b => b.pending > 0 || b.errors > 0);
  const key = JSON.stringify(eligible.map(b => [b.name, b.pending, b.errors]));
  if (key !== MONITOR_BATCH_OPTIONS) {
    const selected = select.value;
    select.replaceChildren(...eligible.map(b => new Option(b.name + " · " + (b.pending + b.errors) + " remaining", b.name)));
    if (eligible.some(b => b.name === selected)) select.value = selected;
    MONITOR_BATCH_OPTIONS = key;
  }
  const target = (data.status?.batch_file || "").split(/[/\\]/).pop();
  if (target && target !== MONITOR_BATCH_TARGET && eligible.some(b => b.name === target)) {
    select.value = target;
    MONITOR_BATCH_TARGET = target;
  }
  if (!select.options.length) select.append(new Option("No batches to resume", ""));
  const busy = SERVER_STOPPED || CAMPAIGN_ACTION_PENDING;
  document.getElementById("monRun").disabled = busy || !!control.pid;
  document.getElementById("monResume").disabled = busy || !!control.pid || !select.value;
  const stop = document.getElementById("monStop");
  stop.disabled = busy || !control.can_stop || control.stop_requested;
  stop.textContent = current?.phase === "sieve" ? "Stop Sieve" : current?.phase === "prst" ? "Pause PRST" : "Pause / Stop";
  document.getElementById("monActionMessage").textContent = CAMPAIGN_ACTION_ERROR || (control.stop_requested
    ? "Stop requested. Waiting for the sieve to stop or PRST to checkpoint."
    : control.pid && !current ? "Starting campaign." : control.error || "");
}

const CUSTOM_FIELDS = {n: "monCustomN", k_min: "monCustomK", span: "monCustomSpan", b_max: "monCustomB"};

function customCampaignFields() {
  return Object.fromEntries(Object.entries(CUSTOM_FIELDS).map(([key, id]) => [key, document.getElementById(id).value.trim()]));
}

function updateCustomCampaign() {
  const custom = document.getElementById("monPreset").value === "custom";
  document.getElementById("monCustom").hidden = !custom;
  if (!custom) return;
  const {n, k_min} = customCampaignFields();
  const exponent = Number(n);
  const coefficient = Number(k_min);
  const valid = /^[0-9]{1,20}$/.test(n) && /^[0-9]{1,20}$/.test(k_min) &&
    Number.isSafeInteger(exponent) && exponent >= 2 && coefficient > 0;
  const preview = valid ? Math.floor(exponent * Math.log10(2) + Math.log10(coefficient)) + 1 : null;
  document.getElementById("monCustomDigits").textContent = preview === null
    ? "Enter n and starting k to preview the digit count."
    : "About " + preview.toLocaleString() + " decimal digits at starting k";
}

async function campaignAction(action) {
  const preset = document.getElementById("monPreset");
  if (action === "run" && preset.value !== "pilot" &&
      !window.confirm("Start " + preset.selectedOptions[0].text + "? This campaign may take a long time.")) return;
  if (CAMPAIGN_ACTION_PENDING || SERVER_STOPPED) return;
  CAMPAIGN_ACTION_PENDING = true;
  CAMPAIGN_ACTION_ERROR = "";
  for (const id of ["monRun", "monResume", "monStop"]) document.getElementById(id).disabled = true;
  try {
    const response = await fetch("/api/campaign_control", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        action, preset: preset.value, sieve_only: document.getElementById("monSieveOnly").checked,
        ...(action === "run" && preset.value === "custom" ? {fields: customCampaignFields()} : {}),
        batch: document.getElementById("monBatch").value, pid: CAMPAIGN_CONTROL.pid
      })
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Campaign request failed.");
  } catch (error) {
    CAMPAIGN_ACTION_ERROR = error.message;
    document.getElementById("monActionMessage").textContent = CAMPAIGN_ACTION_ERROR;
  } finally {
    CAMPAIGN_ACTION_PENDING = false;
    await refreshMonitor();
  }
}

async function refreshMonitor() {
  if (SERVER_STOPPED) return;
  const request = ++MONITOR_REQUEST;
  try {
    const res = await fetch("/api/campaign_monitor");
    const d = await res.json();
    if (request === MONITOR_REQUEST) renderMonitor(d);
  } catch (_) {}
}

function monitorDuration(seconds) {
  const whole = Math.max(0, Math.ceil(seconds));
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor(whole / 60) % 60;
  if (hours) return hours + "h " + minutes + "m";
  if (minutes) return minutes + "m " + whole % 60 + "s";
  return whole + "s";
}

function monitorPercent(percent) {
  if (percent == null) return "—";
  if (percent > 0 && percent < 0.01) return "<0.01%";
  return percent.toFixed(2) + "%";
}

function renderMonitorWorkers(st, isSieve) {
  const workers = st?.workers;
  const card = document.getElementById("monWorkerCard");
  card.hidden = !workers?.length;
  if (card.hidden) return;

  document.getElementById("monWorkerTitle").textContent = isSieve ? "CPU sieve workers" : "PRST workers";
  const header = document.getElementById("monWorkerHeader");
  const body = document.getElementById("monWorkerBody");
  const headings = isSieve ? ["Worker", "State", "Current prime segment", "Segments scanned", "Prime filters"]
    : ["Worker", "State", "Current candidate", "Elapsed", "PRST test", "Tested", "Errors", "Last result"];
  function cells(tr, tag, values) {
    for (const value of values) {
      const cell = document.createElement(tag);
      cell.textContent = value;
      tr.appendChild(cell);
    }
  }
  header.replaceChildren();
  body.replaceChildren();
  cells(header, "th", headings);
  for (const worker of workers) {
    const tr = document.createElement("tr");
    const state = ["stopped", "error"].includes(st.status) && !["Finished", "Error"].includes(worker.state)
      ? "Stopped" : worker.state;
    const elapsed = st.status === "running" && worker.started_at
      ? Date.now() / 1000 - worker.started_at : worker.elapsed_sec;
    const details = isSieve
      ? [worker.segment_low ? (state === "Scanning" ? "p ≥ " : "Last: p ≥ ") + worker.segment_low.toLocaleString() : "—",
        worker.segments.toLocaleString(), worker.primes.toLocaleString()]
      : [worker.expression || "—", elapsed == null ? "—" : monitorDuration(elapsed),
        monitorPercent(worker.test_pct), worker.tested ?? 0, worker.errors ?? 0, worker.last_result || "—"];
    cells(tr, "td", [worker.id, state, ...details]);
    body.appendChild(tr);
  }
}

function renderMonitor(d) {
  renderCampaignControls(d);
  const st = d.status;
  const drv = d.derived || {};
  const sieve = st?.phase === "sieve" ? st.sieve_progress : null;
  const active = st?.status === "running";
  const badge = document.getElementById("monStatusBadge");
  const line = document.getElementById("monStatusLine");

  if (!st) {
    badge.className = "badge badge-idle";
    badge.textContent = "NO ACTIVE CAMPAIGN";
    line.textContent = `Checked at ${d.server_time} — Start a search from the TwinPrimeSuite launcher.`;
  } else {
    const state = String(st.status || "idle").toLowerCase();
    badge.textContent = state.toUpperCase();
    badge.className = "badge " + (state === "running" ? "badge-proven" : (state === "paused" ? "badge-conjecture" : "badge-operational"));
    const lockTxt = d.lock && d.lock.locked ? ` | Lock PID ${d.lock.pid}` : "";
    line.textContent = `Updated ${st.updated_at || "--"}${lockTxt} | Batch: ${st.batch_file || "--"}`;
  }

  document.getElementById("kpiProgressLabel").textContent = sieve ? "Prime-range scan" : "Batch progress";
  document.getElementById("kpiRateLabel").textContent = sieve ? "Sieve scan rate" : "PRST throughput";
  document.getElementById("kpiProgress").textContent = monitorPercent(drv.progress_pct || 0);
  document.getElementById("kpiProgressSub").textContent = `${(drv.completed_candidates || 0).toLocaleString()} / ${(drv.total_candidates || 0).toLocaleString()} survivors completed`;
  document.getElementById("monProgressBar").style.width = `${Math.min(100, drv.progress_pct || 0)}%`;

  document.getElementById("kpiRate").textContent = active && drv.tests_per_hour
    ? drv.tests_per_hour.toLocaleString() + " / hr" : "—";
  const pending = (drv.pending_candidates || 0).toLocaleString() + " pending";
  let timing = st ? badge.textContent + " · " + pending : "Waiting for a campaign";
  if (active) timing = drv.eta_seconds == null ? "Measuring rate · " + pending
    : "Estimated time left " + monitorDuration(drv.eta_seconds) + " · " + pending;
  if (drv.errors > 0 && !drv.pending_candidates) timing = drv.errors + " errors · Resume the batch to retry";
  if (st?.status === "completed" && !drv.errors) timing = "Batch complete";
  document.getElementById("kpiEta").textContent = timing;

  document.getElementById("kpiTwins").textContent = String(d.found_twins_total || 0);
  document.getElementById("kpiSessionTwins").textContent = `Current session found: ${st ? (st.session_found || 0) : 0}`;

  if (st) {
    document.getElementById("kpiTarget").textContent = `M=${st.mult || 1}, n=${Number(st.exponent_n || 0).toLocaleString()}`;
    document.getElementById("kpiWorkers").textContent = `PRST workers: ${st.prst_workers || "--"} | B=${Number(st.b_max || 0).toExponential(2)}`;
  } else {
    document.getElementById("kpiTarget").textContent = "--";
    document.getElementById("kpiWorkers").textContent = "Workers: -- | B: --";
  }

  if (sieve) {
    const total = sieve.total_segments || 0;
    const completed = sieve.completed_segments || 0;
    const pct = total ? Math.min(100, completed * 100 / total) : (st.status === "completed" ? 100 : null);
    document.getElementById("kpiProgress").textContent = monitorPercent(pct);
    document.getElementById("kpiProgressSub").textContent = total
      ? completed.toLocaleString() + " / " + total.toLocaleString() + " prime-range segments"
      : (st.candidate_count || 0).toLocaleString() + " odd coefficients";
    document.getElementById("monProgressBar").style.width = (pct ?? 0) + "%";
    document.getElementById("kpiRate").textContent = active && sieve.segments_per_sec
      ? sieve.segments_per_sec.toLocaleString() + " segments/s" : monitorDuration(st.elapsed_sec || 0) + " elapsed";
    document.getElementById("kpiEta").textContent = active && sieve.eta_sec != null
      ? "Estimated scan time left " + monitorDuration(sieve.eta_sec) : sieve.stage || "";
    const workers = st.workers?.length;
    document.getElementById("kpiWorkers").textContent = (workers ? "CPU workers: " + workers : "Sieve: " + (sieve.backend || "preparing")) +
      " | B=" + Number(st.b_max || 0).toExponential(2);
  }
  renderMonitorWorkers(st, !!sieve);
  if (window.Plotly) {
    const c = (st && st.counts) || {};
    window.Plotly.newPlot("monBreakdownPlot", [{
      x: ["Pending", "Comp (-1)", "Comp (+1)", "Twin Primes", "Probable Twins", "Re-Sieved", "Errors"],
      y: [c.pending || 0, c.composite_minus || 0, c.composite_plus || 0, c.twin_prime || 0, c.twin_probable_prime || 0, c.pruned_resieve || 0, c.error || 0],
      type: "bar",
      marker: { color: ["#38bdf8", "#64748b", "#f59e0b", "#22c55e", "#eab308", "#a855f7", "#ef4444"] }
    }], {
      paper_bgcolor: "rgba(0,0,0,0)",
      plot_bgcolor: "#0f172a",
      font: { color: "#f1f5f9", size: 11.5 },
      margin: { l: 48, r: 16, t: 14, b: 36 },
      yaxis: { gridcolor: "#1e293b", rangemode: "nonnegative" }
    }, { responsive: true, displayModeBar: false });
  }

  const hwEl = document.getElementById("monHwDetails");
  if (d.hardware_profile) {
    const hp = d.hardware_profile;
    const det = hp.detected_hardware || {};
    const cp = hp.campaign_params || {};
    hwEl.textContent =
      `CPU Cores:      ${det.physical_cores || "--"} physical / ${det.logical_threads || "--"} logical\n` +
      `CUDA GPU:       ${det.cuda_available ? (det.gpu_name + " (" + det.gpu_vram_mb + " MB)") : "Not detected"}\n` +
      `Sieve Backend:  ${hp.sieve_backend || "cpu_c64"}\n` +
      `PRST Workers:   ${hp.prst_workers || "--"} (preset: ${hp.preset || "--"})\n` +
      `PRST Path:      ${hp.prst_exe || "--"}\n` +
      `Saved B_opt:    ${cp.B_opt ? Number(cp.B_opt).toExponential(2) : "--"} | n=${cp.exponent_n || "--"} | P_m=${cp.primorial_P_m ?? "--"}`;
  } else {
    const ws = d.workspace_dir || "workspace";
    hwEl.textContent = `${ws}\\config\\hardware_profile.json not found yet.\nOpen Configure hardware in the TwinPrimeSuite launcher.`;
  }

  document.getElementById("monTwinsCountHint").textContent = `${d.found_twins_total || 0} total confirmed pairs`;
  const tBody = document.getElementById("monTwinsBody");
  tBody.innerHTML = "";
  if (!d.found_twins || d.found_twins.length === 0) {
    tBody.innerHTML = `<tr><td colspan="6" class="hint">No confirmed twin primes logged in found_twins.csv yet.</td></tr>`;
  } else {
    for (const row of d.found_twins) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td class="mono">${escHtml(row.timestamp)}</td>
        <td class="mono" style="color:#4ade80; font-weight:700;">${escHtml(row.expression)}</td>
        <td>${escHtml(Number(row.digits || 0).toLocaleString())}</td>
        <td class="mono">${escHtml(row.k)}</td>
        <td>${escHtml(row.mult || "1")}</td>
        <td>${escHtml(row.sec_minus || "-")}s / ${escHtml(row.sec_plus || "-")}s</td>
      `;
      tBody.appendChild(tr);
    }
  }

  const wsDir = d.workspace_dir || "workspace";
  const btTitle = document.getElementById("monBatchesTitle");
  if (btTitle) btTitle.textContent = `Recent Batches in ${wsDir}\\batches`;
  const bBody = document.getElementById("monBatchesBody");
  bBody.innerHTML = "";
  if (!d.batches || d.batches.length === 0) {
    bBody.innerHTML = `<tr><td colspan="9" class="hint">No batch JSON files found in ${escHtml(wsDir)}\\batches.</td></tr>`;
  } else {
    for (const b of d.batches) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td class="mono">${escHtml(b.name)}</td>
        <td>${escHtml(b.preset)}</td>
        <td>${b.exponent_n !== null ? escHtml(Number(b.exponent_n).toLocaleString()) : "-"}</td>
        <td>${escHtml(b.mult || 1)}</td>
        <td>${b.b_max !== null ? escHtml(Number(b.b_max).toExponential(2)) : "-"}</td>
        <td>${b.pending !== null ? escHtml(b.pending.toLocaleString()) : "-"} / ${b.total !== null ? escHtml(b.total.toLocaleString()) : "-"}</td>
        <td style="color:#4ade80; font-weight:700;">${b.twins !== null ? escHtml(b.twins) : "-"}</td>
        <td>${b.probable_twins !== null ? escHtml(b.probable_twins) : "-"}</td>
        <td class="mono">${escHtml(b.modified)}</td>
      `;
      bBody.appendChild(tr);
    }
  }
}

async function exportToConfig() {
  if (document.getElementById("exportConfig").disabled) return;
  try {
    const res = await fetch("/api/export_config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(window.LATEST_B_OPT),
    });
    const out = await res.json();
    if (out.error) throw new Error(out.error);
    alert("Saved campaign parameters to:\n• JSON: " + out.json_path + "\n• CSV:  " + out.csv_path);
  } catch (e) {
    showError("Config export failed: " + e.message);
  }
}

async function exportDataCsv() {
  if (document.getElementById("exportCsv").disabled) return;
  try {
    const res = await fetch("/api/export_csv", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(window.LATEST_EVAL),
    });
    const out = await res.json();
    if (out.error) throw new Error(out.error);
    alert("Exported plot & residuals CSV to:\n" + out.file);
  } catch (e) {
    showError("CSV export failed: " + e.message);
  }
}

async function stopServer() {
  SERVER_STOPPED = true;
  stopMonitorPolling();
  try {
    await fetch("/api/shutdown", { method: "POST" });
  } catch (_) {}
  document.getElementById("shutdownOverlay").style.display = "flex";
}

window.addEventListener("DOMContentLoaded", init);
</script>
</body>
</html>
"""


class CleanThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


class CampaignControls:
    PRESETS = ("pilot", "discovery50k", "record", "custom")

    def __init__(self):
        self.mutex = threading.Lock()
        self.process = None
        self.stop_file = None
        self.log_file = LOGS_DIR / "web_campaign.log"
        self.closing = False

    def snapshot(self) -> dict:
        with self.mutex:
            pid, shared_stop = campaign_lock_details(LOCK_PATH)
            code = self.process.poll() if self.process is not None else None
            owned_pid = self.process.pid if self.process is not None and code is None else None
            owned_stop = self.stop_file if owned_pid is not None and pid in (None, owned_pid) else None
            stop_file = shared_stop or owned_stop
            error = ""
            if code not in (None, 0, 3):
                try:
                    with self.log_file.open("rb") as log:
                        end = log.seek(0, os.SEEK_END)
                        log.seek(max(0, end - 2048))
                        lines = log.read().decode("utf-8", errors="replace").strip().splitlines()
                    error = lines[-1] if lines else f"Campaign exited with code {code}."
                except OSError:
                    error = f"Campaign exited with code {code}."
            return {"pid": pid or owned_pid, "can_stop": stop_file is not None,
                    "stop_requested": stop_file is not None and stop_file.is_file(), "error": error}

    def act(self, payload: dict) -> str:
        action = payload.get("action")
        with self.mutex:
            if self.closing:
                raise RuntimeError("The Web Lab is shutting down.")
            pid, shared_stop = campaign_lock_details(LOCK_PATH)
            owned = self.process if self.process is not None and self.process.poll() is None else None
            if action == "stop":
                if (pid or (owned.pid if owned else None)) != payload.get("pid"):
                    raise RuntimeError("The campaign changed. Refresh the monitor and try again.")
                stop_file = shared_stop or (self.stop_file if owned and pid in (None, owned.pid) else None)
                if stop_file is None:
                    raise RuntimeError("Open the Orchestrator that started this campaign to stop it.")
                stop_file.touch()
                return "Stop requested. Waiting for the sieve to stop or PRST to checkpoint."

            if action not in ("run", "resume"):
                raise ValueError("Choose Run or Resume.")
            if pid is not None or owned:
                raise RuntimeError("A campaign is already running in this workspace.")

            profile = read_profile()
            if not hardware_profile_ready(profile):
                raise ValueError("Save a hardware profile in the TwinPrimeSuite launcher.")
            if not installed_prst(profile):
                paths = " or ".join(str(path) for path in prst_search_paths(profile))
                raise ValueError(f"PRST is missing. Expected PRST at {paths}. Complete Install required downloads.")
            if not offline_assets_installed(ASSETS_VENDOR_DIR):
                raise ValueError("Complete Install required downloads in the TwinPrimeSuite launcher.")

            if action == "resume":
                name = payload.get("batch")
                if not isinstance(name, str) or not re.fullmatch(r"[^\\/:]+\.json", name, re.IGNORECASE):
                    raise ValueError("Choose a batch from the workspace batches folder.")
                batch = (BATCHES_DIR / name).resolve()
                if batch.parent != BATCHES_DIR.resolve() or not batch.is_file():
                    raise ValueError("The selected batch is unavailable in the workspace batches folder.")
                args = ["--resume", str(batch)]
            else:
                preset = payload.get("preset")
                sieve_only = payload.get("sieve_only", False)
                if preset not in self.PRESETS or type(sieve_only) is not bool:
                    raise ValueError("Choose a valid campaign preset and run mode.")
                if preset == "custom":
                    fields = payload.get("fields")
                    if not isinstance(fields, dict):
                        raise ValueError("Enter the custom campaign parameters.")
                    args = custom_campaign_arguments(fields, load_hardware_profile())
                else:
                    campaign_parameters(preset, load_hardware_profile())
                    args = ["--preset", preset]
                if sieve_only:
                    args.append("--sieve-only")

            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            with self.log_file.open("w", encoding="utf-8") as log:
                stop_file = LOGS_DIR / f"web-campaign-{uuid.uuid4().hex}.stop"
                command = [sys.executable]
                if not is_compiled_binary():
                    command += ["-u", str(WORKSPACE_DIR / "twin_prime_suite.py")]
                if self.stop_file is not None:
                    self.stop_file.unlink(missing_ok=True)
                self.process = subprocess.Popen(
                    [*command, "--orchestrator", *args, "--stop-file", str(stop_file)], cwd=WORKSPACE_DIR,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                self.stop_file = stop_file
            return "Starting campaign."

    def close(self):
        with self.mutex:
            self.closing = True
            if self.process is not None and self.process.poll() is None:
                self.stop_file.touch()
                self.process.wait()
            if self.stop_file is not None:
                self.stop_file.unlink(missing_ok=True)


class LabHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_bytes(self, raw: bytes, content_type: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if has_offline_web_assets() or OFFLINE_ONLY_MODE:
            csp = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; connect-src 'self';"
        else:
            csp = "default-src 'self' https://cdn.jsdelivr.net https://cdn.plot.ly; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdn.plot.ly; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob:; connect-src 'self';"
        self.send_header("Content-Security-Policy", csp)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True

    def _send_json(self, obj: dict, status: int = 200):
        raw = json.dumps(obj, allow_nan=False).encode("utf-8")
        self._send_bytes(raw, "application/json; charset=utf-8", status=status)

    def do_GET(self):
        try:
            if self.path == "/" or self.path.startswith("/?"):
                self._send_bytes(render_html_page().encode("utf-8"), "text/html; charset=utf-8", 200)
            elif self.path.startswith("/static/vendor/"):
                target = resolve_safe_static_file(self.path)
                if target is None:
                    self._send_json({"error": "Asset not found"}, 404)
                else:
                    mime = STATIC_MIME_TYPES[target.suffix.lower()]
                    self._send_bytes(target.read_bytes(), mime, 200)
            elif self.path == "/api/instance":
                self._send_json({"service": "TwinPrimeSuite Web Lab", "workspace": str(WORKSPACE_DIR)})
            elif self.path == "/api/catalog":
                self._send_json(get_catalog())
            elif self.path == "/api/campaign_monitor":
                data = load_campaign_monitor_data()
                data["control"] = self.server.campaign_controls.snapshot()
                self._send_json(data)
            else:
                self._send_json({"error": "Not found"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)

    def _same_lab_origin(self) -> bool:
        host, port = self.server.server_address
        authority = f"{host}:{port}"
        return self.headers.get("Host") == authority and self.headers.get("Origin") == f"http://{authority}"

    def do_POST(self):
        if self.path in ("/api/campaign_control", "/api/shutdown") and not self._same_lab_origin():
            self._send_json({"error": "Open this control from the local Web Lab."}, 403)
            return
        if self.path == "/api/campaign_control":
            self._post_campaign_control()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            payload = json.loads(body) if body.strip() else {}

            if self.path == "/api/evaluate":
                self._send_json(evaluate_request(payload))
            elif self.path == "/api/export_config":
                saved = save_campaign_params(payload)
                self._send_json({"ok": True, **saved})
            elif self.path == "/api/export_csv":
                csv_file = export_evaluation_csv(payload)
                self._send_json({"ok": True, "file": csv_file})
            elif self.path == "/api/shutdown":
                self._send_json({"ok": True, "message": "Shutting down cleanly."})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._send_json({"error": "Not found"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)


    def _post_campaign_control(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if self.headers.get_content_type() != "application/json" or not 0 < length <= 4096:
                raise ValueError("Invalid campaign control request.")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Invalid campaign control request.")
            message = self.server.campaign_controls.act(payload)
        except (ValueError, UnicodeError) as exc:
            self._send_json({"error": str(exc)}, 400)
        except RuntimeError as exc:
            self._send_json({"error": str(exc)}, 409)
        except OSError as exc:
            self._send_json({"error": str(exc)}, 500)
        else:
            self._send_json({"message": message})


def bind_available_server(host: str, start_port: int, span: int) -> tuple[CleanThreadingTCPServer, int]:
    last_err = None
    for port in range(start_port, start_port + span):
        try:
            srv = CleanThreadingTCPServer((host, port), LabHandler)
            srv.campaign_controls = CampaignControls()
            return srv, port
        except OSError as exc:
            last_err = exc
    raise RuntimeError(f"Could not bind any port in {start_port}..{start_port + span - 1}: {last_err}")


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="TwinPrimeSuite — Interactive Theory Lab & Campaign Monitor")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Preferred localhost port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the web browser on launch")
    parser.add_argument("--offline-only", action="store_true", help="Disable external CDN fallback if local assets/vendor are missing")
    parser.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    instance = lab_instance_path(WORKSPACE_DIR)
    lock = try_file_lock(instance.with_suffix(".guard"))
    if lock is None:
        for _ in range(20):
            url = find_running_lab(WORKSPACE_DIR, args.port)
            if url:
                print(f"[TwinPrimeSuite] Reusing the running Web Lab at {url}")
                if not args.no_browser:
                    webbrowser.open(url)
                return
            time.sleep(0.1)
        parser.exit(1, "A Web Lab is already starting in this workspace. Try again shortly.\n")
    with lock:
        serve_lab(args, instance)


def serve_lab(args: argparse.Namespace, instance: Path):
    global OFFLINE_ONLY_MODE
    OFFLINE_ONLY_MODE = bool(args.offline_only)
    server, port = bind_available_server(HOST, args.port, PORT_SEARCH_SPAN)
    url = f"http://{HOST}:{server.server_address[1]}"

    shutdown_started = threading.Event()
    stopped = threading.Event()

    def request_shutdown(*_args):
        if not shutdown_started.is_set():
            shutdown_started.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    def watch_stop_file():
        while not stopped.wait(0.1):
            if args.stop_file.is_file():
                request_shutdown()
                return

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, request_shutdown)
            except Exception:
                pass

    print(f"[TwinPrimeSuite] Exact cache ready ({empirical_cache()['total_pairs']:,} pairs in {empirical_cache()['build_sec']}s)")
    print(f"[TwinPrimeSuite] Serving Theory Lab & Campaign Monitor at {url}", flush=True)

    browser_timer = None
    if not args.no_browser:
        browser_timer = threading.Timer(0.4, lambda: webbrowser.open(url))
        browser_timer.daemon = True
        browser_timer.start()

    try:
        instance.write_text(json.dumps({"pid": os.getpid(), "port": server.server_address[1]}), encoding="utf-8")
        if args.stop_file is not None:
            threading.Thread(target=watch_stop_file, daemon=True).start()
        server.serve_forever(poll_interval=0.25)
    finally:
        stopped.set()
        if browser_timer is not None:
            browser_timer.cancel()
        server.server_close()
        try:
            server.campaign_controls.close()
        finally:
            instance.unlink(missing_ok=True)
        print(f"[TwinPrimeSuite] Server stopped and port {port} released.")


if __name__ == "__main__":
    main()

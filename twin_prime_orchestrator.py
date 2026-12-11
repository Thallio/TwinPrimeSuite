import argparse
import ctypes
from decimal import Decimal, localcontext
import csv
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from app_paths import get_workspace_dir, try_file_lock

WORKSPACE_DIR = get_workspace_dir()
CONFIG_PATH = WORKSPACE_DIR / "config" / "hardware_profile.json"
BATCHES_DIR = WORKSPACE_DIR / "batches"
LOGS_DIR = WORKSPACE_DIR / "logs"
PRST_WORK_DIR = WORKSPACE_DIR / "prst_work"
STATUS_PATH = LOGS_DIR / "campaign_status.json"
FOUND_CSV_PATH = LOGS_DIR / "found_twins.csv"
FOUND_TXT_PATH = LOGS_DIR / "found_twins.txt"
LOCK_PATH = LOGS_DIR / "orchestrator.lock"

CPU_C_SRC = WORKSPACE_DIR / "midpoint_sieve_core.c"
CPU_DLL = WORKSPACE_DIR / ("midpoint_sieve_core.dll" if os.name == "nt" else "libmidpoint_sieve_core.so")
CUDA_CU_SRC = WORKSPACE_DIR / "midpoint_sieve_cuda.cu"
CUDA_DLL = WORKSPACE_DIR / ("midpoint_sieve_cuda.dll" if os.name == "nt" else "libmidpoint_sieve_cuda.so")
DEFAULT_PRST_EXE = WORKSPACE_DIR / "prst-14.0-win64" / "PRST.exe"
UINT64_MAX = (1 << 64) - 1
MAX_SIEVE_BOUND = (1 << 62) - 1
PRIMORIAL_CHOICES = (1, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47)
CUSTOM_CAMPAIGN_FIELDS = (
    ("n", "Exponent n", "--n"),
    ("k_min", "Starting odd k", "--k-min"),
    ("span", "Coefficient span", "--num-odd"),
    ("b_max", "Sieve bound B", "--b-max"),
)
MAX_PRIMORIAL_CAP = 58  # Including prime 59 would overflow the odd 64-bit multiplier.
_campaign_lock = None


def load_hardware_profile() -> dict:
    phys_guess = max(1, (os.cpu_count() or 2) // 2)
    workers_guess = max(1, phys_guess - 1)
    fallback = {
        "detected_hardware": {"physical_cores": phys_guess, "cuda_available": False},
        "prst_workers": workers_guess,
        "prst_affinity_masks": [1 << (i * 2) for i in range(workers_guess)],
        "sieve_backend": "cpu_c64",
        "prst_exe": str(DEFAULT_PRST_EXE),
        "campaign_params": {
            "B_opt": 1_000_000_000_000,
            "exponent_n": 1_290_000,
            "span_S": 1_500_000,
            "primorial_P_m": 1,
        },
    }
    if not CONFIG_PATH.exists():
        return fallback
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            fallback.update(data)
    except Exception as exc:
        print(f"[WARN] Could not parse {CONFIG_PATH}: {exc}. Using defaults.")
    return fallback


def find_vs_vcvars64() -> Path | None:
    vswhere = Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe")
    if not vswhere.exists():
        return None
    try:
        inst = subprocess.check_output(
            [str(vswhere), "-latest", "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        if inst:
            vc = Path(inst) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
            if vc.exists():
                return vc
    except Exception:
        pass
    return None


def prst_search_paths(profile: dict) -> tuple[Path, ...]:
    configured = profile.get("prst_exe")
    if isinstance(configured, str) and configured:
        path = Path(configured).expanduser().absolute()
        if path != DEFAULT_PRST_EXE:
            return path, DEFAULT_PRST_EXE
    return (DEFAULT_PRST_EXE,)


def find_prst_executable(profile: dict) -> Path | None:
    return next((path.resolve() for path in prst_search_paths(profile) if path.is_file()), None)


def ensure_cpu_dll(force_rebuild: bool = False) -> Path:
    if CPU_DLL.exists() and not force_rebuild:
        return CPU_DLL
    if not CPU_C_SRC.exists():
        raise FileNotFoundError(f"Missing C sieve source: {CPU_C_SRC} (and prebuilt {CPU_DLL.name} not found)")

    print(f"[BUILD] Compiling {CPU_C_SRC.name} -> {CPU_DLL.name} ...")
    for compiler in ("gcc", "clang"):
        exe = shutil.which(compiler)
        if exe:
            cmd = [exe, "-O3", "-march=native", "-shared", str(CPU_C_SRC), "-lm", "-o", str(CPU_DLL)]
            if os.name != "nt":
                cmd.insert(3, "-fPIC")
                cmd.append("-pthread")
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0:
                print(f"[BUILD] Built {CPU_DLL.name} using {compiler}.")
                return CPU_DLL
            print(f"[BUILD] {compiler} failed: {res.stderr.strip()}")

    if os.name == "nt":
        vcvars = find_vs_vcvars64()
        if vcvars:
            command = f'call "{vcvars}" && cl /nologo /O2 /LD "{CPU_C_SRC.name}" /Fe:"{CPU_DLL.name}"'
            res = subprocess.run(f'cmd.exe /d /s /c "{command}"', capture_output=True, text=True, cwd=WORKSPACE_DIR)
            if res.returncode == 0 and CPU_DLL.exists():
                print(f"[BUILD] Built {CPU_DLL.name} using MSVC.")
                return CPU_DLL
            print(f"[BUILD] MSVC failed: {res.stdout}\n{res.stderr}")

    raise RuntimeError("No working C compiler (gcc, clang, or MSVC) found to build midpoint_sieve_core.dll.")


def try_ensure_cuda_dll(force_rebuild: bool = False) -> Path | None:
    if CUDA_DLL.exists() and not force_rebuild:
        return CUDA_DLL
    if not CUDA_CU_SRC.exists():
        return None
    nvcc = shutil.which("nvcc")
    if not nvcc:
        print("[GPU] nvcc not found in PATH; falling back to C64 CPU sieve.")
        return None
    print(f"[BUILD] Compiling CUDA plugin {CUDA_CU_SRC.name} -> {CUDA_DLL.name} ...")
    cmd = [nvcc, "-O3", "--shared", str(CUDA_CU_SRC), "-o", str(CUDA_DLL)]
    if os.name == "nt":
        cmd.extend(["-Xcompiler", "/MD"])
    else:
        cmd.extend(["-Xcompiler", "-fPIC"])
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0 and CUDA_DLL.exists():
        print(f"[BUILD] Built {CUDA_DLL.name} using nvcc.")
        return CUDA_DLL
    print(f"[GPU] CUDA build failed ({res.stderr.strip()[:200]}); falling back to C64 CPU sieve.")
    return None


def load_sieve_library(backend: str, force_rebuild: bool = False) -> tuple[ctypes.CDLL, str]:
    lib = None
    active_backend = "cpu_c64"
    if backend == "cuda_sieve":
        cuda_path = try_ensure_cuda_dll(force_rebuild=force_rebuild)
        if cuda_path:
            try:
                lib = ctypes.CDLL(str(cuda_path))
                active_backend = "cuda_sieve"
            except Exception as exc:
                print(f"[GPU] Could not load {cuda_path.name}: {exc}. Falling back to CPU.")
                lib = None

    if lib is None:
        dll_path = ensure_cpu_dll(force_rebuild=force_rebuild)
        lib = ctypes.CDLL(str(dll_path))
        active_backend = "cpu_c64"

    lib.sieve_midpoints.argtypes = [
        ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64,
        ctypes.c_uint64, ctypes.c_uint64, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64),
    ]
    lib.sieve_midpoints.restype = ctypes.c_int64
    return lib, active_backend


def build_odd_primorial(p_cap: int) -> tuple[int, list[int]]:
    if not 0 <= p_cap <= MAX_PRIMORIAL_CAP:
        raise ValueError(f"Primorial cutoff must be between 0 and {MAX_PRIMORIAL_CAP}.")
    if p_cap < 3:
        return 1, []
    sieve = bytearray(b"\x01") * (p_cap + 1)
    primes = []
    prod = 1
    for p in range(2, p_cap + 1):
        if sieve[p]:
            if p * p <= p_cap:
                sieve[p * p : p_cap + 1 : p] = b"\x00" * (((p_cap - p * p) // p) + 1)
            if p >= 3:
                if prod * p >= (1 << 63):
                    raise ValueError(f"Odd primorial up to {p} exceeds 63-bit multiplier limit.")
                prod *= p
                primes.append(p)
    return prod, primes


def validate_sieve_input(k_min: int, num_odd: int, mult: int, exponent_n: int, p_max: int) -> int:
    if not 1 <= k_min <= UINT64_MAX or not 1 <= num_odd <= sys.maxsize:
        raise ValueError("The starting coefficient and candidate count must be positive and fit the sieve range.")
    k_min |= 1
    k_max = k_min + 2 * (num_odd - 1)
    if k_max > UINT64_MAX:
        raise ValueError("The full odd coefficient span must fit in an unsigned 64-bit integer.")
    if not 1 <= mult <= UINT64_MAX or not mult % 2:
        raise ValueError("The sieve multiplier must be a positive odd unsigned 64-bit integer.")
    if not 2 <= exponent_n <= UINT64_MAX:
        raise ValueError("The exponent must be at least 2 and fit in an unsigned 64-bit integer.")
    if not 0 <= p_max <= MAX_SIEVE_BOUND:
        raise ValueError(f"The sieve bound must be between 0 and {MAX_SIEVE_BOUND}.")
    if (k_max * mult).bit_length() > exponent_n:
        raise ValueError(f"K_max * mult ({k_max * mult}) >= 2^{exponent_n}; Proth/LLR requires K < 2^n.")
    return k_min


def campaign_parameters(preset: str, profile: dict, *, k_min=None, num_odd=None,
                        n=None, b_max=None, primorial_cap=None) -> tuple:
    defaults = {
        "exact-check": (3, 500, 20, 0),
        "pilot": (3, 15_000, 10_000, 100_000_000),
        "discovery50k": (3, 150_000, 166_000, 50_000_000_000),
    }
    cap = 0
    if preset in ("record", "custom"):
        campaign = profile.get("campaign_params", {})
        base_k = 2_996_863_034_907
        base_count = (int(campaign.get("span_S", 1_500_000)) + 1) // 2
        base_n = int(campaign.get("exponent_n", 1_290_000))
        base_b = int(campaign.get("B_opt", 1_000_000_000_000))
        if preset == "record":
            cap = int(campaign.get("primorial_P_m", 0))
    else:
        base_k, base_count, base_n, base_b = defaults[preset]
    k = base_k if k_min is None else k_min
    count = base_count if num_odd is None else num_odd
    exponent = base_n if n is None else n
    bound = base_b if b_max is None else b_max
    mult, primes = build_odd_primorial(cap if primorial_cap is None else primorial_cap)
    k = validate_sieve_input(k, count, mult, exponent, bound)
    if bound == 0:
        if exponent >= 124:
            raise ValueError("A full trial bound would exceed the sieve range. Supply --b-max.")
        largest = (k + 2 * (count - 1)) * mult * (1 << exponent) + 1
        bound = math.isqrt(largest)
        validate_sieve_input(k, count, mult, exponent, bound)
    return k, count, exponent, bound, mult, primes


def custom_campaign_defaults(profile: dict) -> dict:
    campaign = profile.get("campaign_params", {})
    if not isinstance(campaign, dict):
        campaign = {}
    defaults = {"k_min": "2996863034907"}
    for field, saved_key, fallback in (("n", "exponent_n", 1_290_000), ("span", "span_S", 1_500_000),
                                       ("b_max", "B_opt", 1_000_000_000_000)):
        try:
            defaults[field] = str(int(campaign.get(saved_key, fallback)))
        except (TypeError, ValueError, OverflowError):
            defaults[field] = str(fallback)
    return defaults


def custom_campaign_integer(text: str, label: str) -> int:
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,20}", text.strip()):
        raise ValueError(f"{label} must be a whole number entered in decimal.")
    return int(text)


def custom_campaign_digits(n: int, k_min: int) -> int:
    if not 2 <= n <= UINT64_MAX or not 1 <= k_min <= UINT64_MAX:
        raise ValueError("Enter an exponent and starting coefficient in range.")
    with localcontext() as ctx:
        ctx.prec = 44
        return int(Decimal(n) * Decimal(2).log10() + Decimal(k_min).log10()) + 1


def custom_campaign_arguments(fields: dict, profile: dict) -> list[str]:
    values = {name: custom_campaign_integer(fields.get(name), label)
              for name, label, _ in CUSTOM_CAMPAIGN_FIELDS}
    n, k_min, span, bound = (values[name] for name, _, _ in CUSTOM_CAMPAIGN_FIELDS)
    if k_min % 2 == 0:
        raise ValueError("Starting k must be odd.")
    if span < 1 or k_min + span - 1 > UINT64_MAX:
        raise ValueError("The full coefficient span must fit in an unsigned 64-bit integer.")
    if bound < 3:
        raise ValueError("Sieve bound B must be at least 3.")
    campaign_parameters("custom", profile, k_min=k_min, num_odd=(span + 1) // 2, n=n, b_max=bound)
    values["span"] = (span + 1) // 2
    return ["--preset", "custom", *(arg for name, _, flag in CUSTOM_CAMPAIGN_FIELDS for arg in (flag, str(values[name])))]


def compute_batch_sha256(batch: dict) -> str:
    payload = {k: v for k, v in batch.items() if k != "sha256"}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def atomic_write_json(path: Path, data: dict, *, replace_attempts: int = 1):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for attempt in range(replace_attempts):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt + 1 == replace_attempts:
                raise
            # A Windows monitor reading the old batch can briefly block replacement.
            time.sleep(0.025)


def read_campaign_status(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def campaign_lock_details(path: Path) -> tuple[int | None, Path | None]:
    try:
        fields = path.read_text(encoding="utf-8").split()
        pid = int(fields[0])
        probe = try_file_lock(path.with_suffix(".guard"))
        if probe is not None:
            probe.close()
            return None, None
        token = fields[1] if len(fields) == 2 else ""
        stop = path.with_name(f"campaign-{token}.stop") if re.fullmatch(r"[0-9a-f]{32}", token) else None
        return pid, stop
    except (OSError, ValueError, IndexError):
        return None, None


def campaign_lock_owner(path: Path) -> int | None:
    return campaign_lock_details(path)[0]


class CampaignStop:
    def __init__(self, shared: Path, launcher: Path | None):
        self.shared = shared
        self.launcher = launcher

    def is_file(self) -> bool:
        return self.shared.is_file() or (self.launcher is not None and self.launcher.is_file())


def publish_campaign_status(telemetry: dict):
    snapshot = {"pid": os.getpid(), "updated_at": datetime.now().isoformat(timespec="seconds"), **telemetry}
    attempts = 3 if telemetry.get("status") in ("running", "stopping") else 10
    for attempt in range(attempts):
        try:
            atomic_write_json(STATUS_PATH, snapshot)
            return
        except PermissionError:
            # On Windows a reader may briefly hold the file open against replacement.
            if attempt + 1 < attempts:
                time.sleep(0.015)
        except OSError:
            return


class SieveProgress:
    PHASES = {
        0: "Starting native sieve", 1: "Preparing base primes", 2: "Scanning prime-range segments",
        3: "Merging worker results", 4: "Removing algebraic powers", 5: "Collecting survivors",
    }
    WORKER_STATES = ("Queued", "Scanning", "Finished", "Error")
    WORKER_PROGRESS_WORDS = 4 + 128 * 4  # v2 summary, worker count, and four words per worker.

    def __init__(self, operation: str, k_min: int, count: int, exponent: int, mult: int, bound: int,
                 stop: CampaignStop | None = None):
        self.details = {
            "phase": "sieve", "operation": operation, "k_min": k_min, "candidate_count": count,
            "exponent_n": exponent, "mult": mult, "b_max": bound,
        }
        self.started = time.monotonic()
        self.sieve = {"stage": "Preparing sieve", "completed_segments": 0, "total_segments": 0}
        self.workers = []
        self.stop = stop
        self.publish("Preparing sieve")

    def publish(self, stage: str, *, status="running", **extra):
        self.sieve["stage"] = stage
        if status != "running" or stage != self.PHASES[2]:
            self.sieve.pop("segments_per_sec", None)
            self.sieve.pop("eta_sec", None)
        publish_campaign_status({
            **self.details, "status": status, "elapsed_sec": round(time.monotonic() - self.started, 1),
            "sieve_progress": self.sieve.copy(), "workers": self.workers, **extra,
        })

    def call(self, lib: ctypes.CDLL, backend: str, *args):
        self.sieve["backend"] = backend
        progress_fn = getattr(lib, "sieve_midpoints_with_progress_v2", None)
        read_fn = getattr(lib, "sieve_read_progress_v2", None)
        has_worker_progress = progress_fn is not None and read_fn is not None
        if not has_worker_progress:
            progress_fn = getattr(lib, "sieve_midpoints_with_progress_v1", None)
            read_fn = getattr(lib, "sieve_read_progress_v1", None)
        if progress_fn is None or read_fn is None:
            self.publish("Scanning with CUDA" if backend == "cuda_sieve" else "Scanning with an earlier CPU DLL")
            return self._call_while_reporting(lambda: lib.sieve_midpoints(*args))

        word_ptr = ctypes.POINTER(ctypes.c_uint64)
        progress_fn.argtypes = [*lib.sieve_midpoints.argtypes, word_ptr]
        progress_fn.restype = ctypes.c_int64
        read_fn.argtypes = [word_ptr, word_ptr]
        read_fn.restype = None
        length = self.WORKER_PROGRESS_WORDS if has_worker_progress else 3
        words = (ctypes.c_uint64 * length)()
        snapshot = (ctypes.c_uint64 * length)()
        scan_start = None

        def report():
            nonlocal scan_start
            read_fn(words, snapshot)
            phase, completed, total = snapshot[:3]
            self.sieve.update(completed_segments=completed, total_segments=total)
            if has_worker_progress:
                self.workers = []
                for i in range(snapshot[3]):
                    state, low, segments, primes = snapshot[4 + i * 4:8 + i * 4]
                    self.workers.append({
                        "id": i + 1, "state": self.WORKER_STATES[state],
                        "segment_low": low, "segments": segments, "primes": primes,
                    })
            if phase == 2:
                now = time.monotonic()
                if scan_start is None:
                    scan_start = (now, completed)
                seconds = now - scan_start[0]
                advanced = completed - scan_start[1]
                if seconds >= 0.75 and advanced > 0:
                    rate = advanced / seconds
                    self.sieve.update(segments_per_sec=rate, eta_sec=max(0, total - completed) / rate)
            self.publish(self.PHASES.get(phase, "Working in the sieve"))

        self.publish(self.PHASES[0])
        result = self._call_while_reporting(lambda: progress_fn(*args, words), report)
        report()
        return result

    def _call_while_reporting(self, call, report=None):
        done = threading.Event()

        def poll():
            while not done.wait(0.25):
                if report is not None:
                    report()
                if self.stop is not None and self.stop.is_file() and not done.is_set():
                    # The native call only changes in-memory arrays. Joining this watcher
                    # before saving ensures cancellation cannot interrupt a batch write.
                    self.publish("Sieve stopped", status="stopped")
                    release_lock(self.stop.shared)
                    print("[STOP] Sieve cancelled. Run the sieve again to restart it.", flush=True)
                    os._exit(0)

        if report is None and self.stop is None:
            return call()
        reporter = threading.Thread(target=poll, daemon=True)
        reporter.start()
        try:
            return call()
        finally:
            done.set()
            reporter.join()


def save_batch(path: Path, batch: dict):
    batch["updated_at"] = datetime.now().isoformat(timespec="seconds")
    batch["sha256"] = compute_batch_sha256(batch)
    atomic_write_json(path, batch, replace_attempts=12)


def load_batch(path: Path) -> dict:
    batch = json.loads(path.read_text(encoding="utf-8"))
    expected = batch.get("sha256")
    if expected:
        actual = compute_batch_sha256(batch)
        if actual != expected:
            raise ValueError(f"SHA-256 integrity mismatch in {path.name}! Expected {expected[:12]}, got {actual[:12]}.")
    return batch


def run_sieve_batch(
    lib: ctypes.CDLL,
    backend_name: str,
    k_min: int,
    num_odd: int,
    mult: int,
    exponent_n: int,
    p_min: int,
    p_max: int,
    num_threads: int,
    audit_mode: bool,
    progress: SieveProgress | None = None,
) -> tuple[list[int], dict]:
    k_min = validate_sieve_input(k_min, num_odd, mult, exponent_n, p_max)
    if not 0 <= p_min <= MAX_SIEVE_BOUND:
        raise ValueError("The lower sieve bound is outside the supported range.")

    alive = (ctypes.c_uint8 * num_odd)()
    witness = (ctypes.c_uint64 * num_odd)() if audit_mode else None
    primes_used = ctypes.c_uint64(0)

    t0 = time.perf_counter()
    args = (
        k_min, num_odd, mult, exponent_n, p_min, p_max,
        num_threads, 1 if audit_mode else 0, 1,
        alive, witness, ctypes.byref(primes_used),
    )
    surv_count = progress.call(lib, backend_name, *args) if progress else lib.sieve_midpoints(*args)
    elapsed = time.perf_counter() - t0
    if surv_count < 0:
        raise RuntimeError(f"Sieve kernel ({backend_name}) returned error code {surv_count}")

    witness_verified = 0
    alg_rejected = 0
    if audit_mode and witness is not None:
        if progress:
            progress.publish("Auditing witnesses")
        for i in range(num_odd):
            if alive[i] == 0:
                code = int(witness[i])
                if code == 1:
                    alg_rejected += 1
                elif code > 1:
                    wp = code >> 1
                    wsign = 1 if (code & 1) else -1
                    k_val = k_min + 2 * i
                    if ((k_val * mult) * pow(2, exponent_n, wp) + wsign) % wp != 0:
                        raise ArithmeticError(f"Witness audit FAILED at k={k_val}, p={wp}, sign={wsign}")
                    witness_verified += 1
                else:
                    raise ArithmeticError(f"Missing witness for rejected candidate index {i}")

    survivors = [k_min + 2 * i for i in range(num_odd) if alive[i] == 1]
    stats = {
        "backend": backend_name,
        "elapsed_sec": round(elapsed, 3),
        "primes_tested": int(primes_used.value),
        "survivors": len(survivors),
        "audit_mode": audit_mode,
        "witness_verified": witness_verified,
        "algebraic_rejected": alg_rejected,
    }
    return survivors, stats


def resieve_existing_batch(batch_path: Path, new_b_max: int, profile: dict, num_threads: int,
                           stop_file: Path | CampaignStop | None = None, *, live=False) -> dict:
    batch = load_batch(batch_path)
    old_b = int(batch["b_max"])
    if not 0 <= new_b_max <= MAX_SIEVE_BOUND:
        raise ValueError("The requested sieve bound is outside the supported range.")
    if new_b_max <= old_b:
        print(f"[RESIEVE] New B_max ({new_b_max}) <= current B_max ({old_b}). Nothing to do.")
        if live:
            publish_campaign_status({"phase": "sieve", "status": "completed", "operation": "Re-sieve",
                                     "sieve_progress": {"stage": "No deeper prime range requested"},
                                     "batch_file": str(batch_path)})
        return batch

    pending_ks = [int(k) for k, st in batch["candidates"].items() if st in ("pending", "error")]
    if not pending_ks:
        print("[RESIEVE] No pending candidates remaining in this batch.")
        if live:
            publish_campaign_status({"phase": "sieve", "status": "completed", "operation": "Re-sieve",
                                     "sieve_progress": {"stage": "No pending candidates"},
                                     "batch_file": str(batch_path)})
        return batch

    k_min = int(batch["k_min"])
    num_odd = int(batch["num_odd"])
    mult = int(batch["mult"])
    exponent_n = int(batch["exponent_n"])
    k_min = validate_sieve_input(k_min, num_odd, mult, exponent_n, new_b_max)
    if not 0 <= old_b <= MAX_SIEVE_BOUND:
        raise ValueError("The saved sieve bound is outside the supported range.")
    stop = stop_file if isinstance(stop_file, CampaignStop) else None
    progress = SieveProgress("Re-sieve", k_min, num_odd, exponent_n, mult, new_b_max, stop) if live else None
    lib, backend = load_sieve_library(profile.get("sieve_backend", "cpu_c64"))

    alive = (ctypes.c_uint8 * num_odd)()
    for k in pending_ks:
        idx = (k - k_min) // 2
        if not 0 <= idx < num_odd or (k - k_min) % 2:
            raise ValueError(f"Saved candidate {k} is outside the batch's odd coefficient span.")
        alive[idx] = 1

    primes_used = ctypes.c_uint64(0)
    t0 = time.perf_counter()
    if stop_file and stop_file.is_file():
        print("[STOP] Re-sieve cancelled before filtering.")
        if progress:
            progress.publish("Re-sieve stopped", status="stopped", batch_file=str(batch_path))
        return batch
    sieve_args = (
        k_min, num_odd, mult, exponent_n, old_b + 1, new_b_max,
        num_threads, 0, 0, alive, None, ctypes.byref(primes_used),
    )
    surv_after = progress.call(lib, backend, *sieve_args) if progress else lib.sieve_midpoints(*sieve_args)
    elapsed = time.perf_counter() - t0
    if surv_after < 0:
        raise RuntimeError(f"Re-sieve failed with error code {surv_after}")

    pruned = 0
    in_prog = batch.get("in_progress_by_worker", {})
    for k in pending_ks:
        idx = (k - k_min) // 2
        if alive[idx] == 0:
            batch["candidates"][str(k)] = "pruned_resieve"
            batch.get("errors_by_candidate", {}).pop(str(k), None)
            for wid_key in [wk for wk, kv in in_prog.items() if kv == k]:
                in_prog.pop(wid_key, None)
            pruned += 1

    batch["b_max"] = new_b_max
    batch.setdefault("resieve_history", []).append({
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "from_b": old_b,
        "to_b": new_b_max,
        "backend": backend,
        "pruned_pending": pruned,
        "remaining_pending": len(pending_ks) - pruned,
        "elapsed_sec": round(elapsed, 3),
    })
    save_batch(batch_path, batch)
    if progress:
        progress.publish("Re-sieve complete", status="completed", survivors=len(pending_ks) - pruned,
                         primes_tested=primes_used.value, batch_file=str(batch_path))
    print(f"[RESIEVE] Pruned {pruned}/{len(pending_ks)} pending candidates in {elapsed:.2f}s ({backend}). New B={new_b_max:,}.")
    return batch


def pin_process_affinity_win32(pid: int, mask: int):
    if os.name != "nt" or mask <= 0:
        return
    try:
        PROCESS_SET_INFORMATION = 0x0200
        PROCESS_QUERY_INFORMATION = 0x0400
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_INFORMATION, False, int(pid))
        if handle:
            try:
                kernel32.SetProcessAffinityMask(handle, ctypes.c_size_t(mask))
            finally:
                kernel32.CloseHandle(handle)
    except Exception:
        pass


def parse_prst_verdict(stdout_text: str, stderr_text: str, returncode: int) -> str:
    """Use PRST's reported verdict to distinguish proofs from probable-prime tests."""
    if returncode not in (0, 2):
        return "interrupted"
    combined = (stdout_text + "\n" + stderr_text).lower()
    composite_markers = (
        "is not prime",
        "is not a probable prime",
        "is composite",
        "has factor",
        "divisible by",
        "is not prp",
    )
    for m in composite_markers:
        if m in combined:
            return "composite"
    if "is a probable prime" in combined or "is prp" in combined:
        return "probable_prime"
    if "is prime" in combined:
        return "prime"
    return "unknown"


_PRST_PROGRESS = re.compile(rb"(?<![\d.])(\d+(?:\.\d+)?)%\s+(?:done|total)\b|restarting at (\d+(?:\.\d+)?)%",
                            re.IGNORECASE)


def parse_prst_progress(output: bytes) -> float | None:
    latest = None
    for match in _PRST_PROGRESS.finditer(output):
        value = float(match[1] or match[2])
        if 0 <= value <= 100:
            latest = value
    return latest


class PRSTCampaignRunner:
    def __init__(self, batch_path: Path, profile: dict, stop_file: Path | CampaignStop | None = None):
        self.batch_path = batch_path
        self.profile = profile
        self.batch = load_batch(batch_path)
        first = validate_sieve_input(self.batch["k_min"], self.batch["num_odd"], self.batch["mult"],
                                     self.batch["exponent_n"], self.batch["b_max"])
        end = first + 2 * (self.batch["num_odd"] - 1)
        if any(not first <= int(k) <= end or int(k) % 2 == 0 for k in self.batch["candidates"]):
            raise ValueError("A saved candidate is outside the batch's odd coefficient span.")
        self.prst_exe = find_prst_executable(profile)
        if self.prst_exe is None:
            raise FileNotFoundError("Install or select PRST in the launcher's required downloads before testing candidates.")

        self.num_workers = max(1, int(profile.get("prst_workers", 1)))
        raw_masks = profile.get("prst_affinity_masks", [])
        self.affinity_masks = [
            int(raw_masks[i]) if i < len(raw_masks) else (1 << (i * 2))
            for i in range(self.num_workers)
        ]

        self.stop_file = stop_file
        self.stop_event = threading.Event()
        self.finished = threading.Event()
        self.worker_job = None
        self.state_lock = threading.Lock()
        self.active_procs_lock = threading.Lock()
        self.active_procs: dict[int, subprocess.Popen] = {}
        self.active_logs: dict[int, tuple[Path, int, float]] = {}
        self.started_at = time.time()
        self.session_tested = 0
        self.session_found = 0
        self.counts = Counter(self.batch["candidates"].values())
        self.workers = [
            {"id": worker + 1, "state": "Waiting", "expression": "", "tested": 0, "errors": 0,
             "started_at": None, "elapsed_sec": None, "test_pct": None, "last_result": ""}
            for worker in range(self.num_workers)
        ]

    def _set_candidate_state(self, k_val: int, status: str):
        candidates = self.batch["candidates"]
        key = str(k_val)
        self.counts[candidates[key]] -= 1
        candidates[key] = status
        self.counts[status] += 1

    def _worker_result(self, worker_id: int, result: str, *, error=False):
        worker = self.workers[worker_id]
        worker["errors" if error else "tested"] += 1
        started = worker["started_at"]
        worker.update(state="Waiting", expression="", started_at=None, last_result=result, test_pct=None,
                      elapsed_sec=max(0.0, time.time() - started) if started is not None else None)

    def _pause_worker(self, worker_id: int):
        with self.state_lock:
            worker = self.workers[worker_id]
            started = worker["started_at"]
            worker.update(state="Paused", started_at=None,
                          elapsed_sec=max(0.0, time.time() - started) if started is not None else None)
            self._write_telemetry("stopping")

    def request_graceful_stop(self, *_args):
        self.stop_event.set()

    def _watch_for_stop(self):
        next_report = time.monotonic() + 1.0
        while not self.finished.wait(0.1):
            if self.stop_file and self.stop_file.is_file():
                self.request_graceful_stop()
            if self.stop_event.is_set():
                self._report_worker_progress()
                self._interrupt_workers()
                return
            if time.monotonic() >= next_report:
                self._report_worker_progress()
                next_report = time.monotonic() + 1.0

    def _report_worker_progress(self):
        with self.active_procs_lock:
            active = list(self.active_logs.items())
        if not active:
            return
        reports = []
        for wid, (path, start, started_at) in active:
            try:
                with path.open("rb") as log:
                    end = log.seek(0, os.SEEK_END)
                    log.seek(max(start, end - 4096))
                    pct = parse_prst_progress(log.read(end - log.tell()))
            except OSError:
                continue
            if pct is not None:
                reports.append((wid, started_at, pct))
        with self.state_lock:
            for wid, started_at, pct in reports:
                worker = self.workers[wid]
                if worker["started_at"] == started_at:
                    worker["test_pct"] = pct
            self._write_telemetry("stopping" if self.stop_event.is_set() else "running")

    def _interrupt_workers(self):
        print("\n[SHUTDOWN] Asking active PRST workers to checkpoint and exit.")
        with self.state_lock:
            for worker in self.workers:
                if worker["state"] == "Testing":
                    worker["state"] = "Checkpoint requested"
            self._write_telemetry("stopping")
        with self.active_procs_lock:
            workers = list(self.active_procs.items())
        for worker_id, proc in workers:
            if proc.poll() is not None:
                continue
            try:
                if os.name == "nt":
                    from windows_prst import request_ctrl_c

                    request_ctrl_c(proc.pid)
                else:
                    proc.send_signal(signal.SIGINT)
            except (OSError, subprocess.SubprocessError) as exc:
                if proc.poll() is None:
                    print(f"[W{worker_id}] Could not deliver a checkpoint request: {exc}")

    def _run_prst_single(self, worker_id: int, expr: str) -> tuple[str, float, str]:
        work_dir = PRST_WORK_DIR / f"worker_{worker_id}"
        work_dir.mkdir(parents=True, exist_ok=True)
        cmd = [str(self.prst_exe), expr, "-t", "1", "-log", "info", "-time", "progress", "2"]
        options = {}
        if os.name == "nt":
            from windows_prst import private_console_options

            options = private_console_options()
        t0 = time.perf_counter()
        started_at = time.time()
        with self.state_lock:
            if self.stop_event.is_set():
                return "interrupted", 0.0, "Stop requested"
            self.workers[worker_id].update(state="Testing", expression=expr, started_at=started_at,
                                           elapsed_sec=None, test_pct=None)
            self._write_telemetry("running")
        try:
            log_path = work_dir / "prst_console.log"
            with log_path.open("a+b") as log:
                log.seek(0, os.SEEK_END)
                log.write(f"\n=== {expr} ===\n".encode("utf-8"))
                log.flush()
                start = log.tell()
                with self.active_procs_lock:
                    if self.stop_event.is_set():
                        return "interrupted", 0.0, "Stop requested"
                    proc = subprocess.Popen(cmd, cwd=work_dir, stdin=subprocess.DEVNULL, stdout=log,
                                            stderr=subprocess.STDOUT, **options)
                    try:
                        if self.worker_job is not None:
                            self.worker_job.add(proc.pid)
                    except OSError:
                        if proc.poll() is None:
                            proc.terminate()
                            proc.wait()
                            raise
                    self.active_procs[worker_id] = proc
                    self.active_logs[worker_id] = (log_path, start, started_at)
                try:
                    pin_process_affinity_win32(proc.pid, self.affinity_masks[worker_id])
                    proc.wait()
                finally:
                    with self.active_procs_lock:
                        self.active_procs.pop(worker_id, None)
                        self.active_logs.pop(worker_id, None)
                end = log.seek(0, os.SEEK_END)
                log.seek(max(start, end - 65_536))
                raw_output = log.read()
                output = raw_output.decode("utf-8", errors="replace")
                pct = parse_prst_progress(raw_output)
                if pct is not None:
                    with self.state_lock:
                        self.workers[worker_id]["test_pct"] = pct
        except OSError as exc:
            return "error", time.perf_counter() - t0, str(exc)

        elapsed = time.perf_counter() - t0
        verdict = parse_prst_verdict(output, "", proc.returncode)
        snippet = output.strip().splitlines()
        last_line = snippet[-1][:160] if snippet else f"PRST exited with code {proc.returncode}"
        return verdict, elapsed, last_line

    def _record_error(self, worker_id: int, k_val: int, expr: str, detail: str):
        with self.state_lock:
            self._set_candidate_state(k_val, "error")
            self._worker_result(worker_id, "Error", error=True)
            self.batch.setdefault("errors_by_candidate", {})[str(k_val)] = {"expression": expr, "detail": detail}
            self.batch.setdefault("in_progress_by_worker", {}).pop(str(worker_id), None)
            save_batch(self.batch_path, self.batch)
            self._write_telemetry("running")
        print(f"[W{worker_id}] PRST error for {expr}: {detail}. Resume the batch to retry.")

    def _record_twin_found(self, k_val: int, k_eff: int, exponent_n: int, t_minus: float, t_plus: float):
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().isoformat(timespec="seconds")
        digits = int(math.floor(math.log10(k_eff) + exponent_n * math.log10(2))) + 1
        pair_expr = f"{k_eff}*2^{exponent_n} +- 1"

        write_header = not FOUND_CSV_PATH.exists() or FOUND_CSV_PATH.stat().st_size == 0
        with FOUND_CSV_PATH.open("a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow(["timestamp", "k", "mult", "K_eff", "exponent_n", "digits", "expression", "sec_minus", "sec_plus"])
            writer.writerow([ts, k_val, self.batch["mult"], k_eff, exponent_n, digits, pair_expr, round(t_minus, 2), round(t_plus, 2)])

        with FOUND_TXT_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] TWIN PRIME FOUND: {pair_expr} (~{digits:,} digits)\n")

    def _write_telemetry(self, status_label: str):
        counts = {"pending": 0, "composite_minus": 0, "composite_plus": 0, "twin_prime": 0,
                  "twin_probable_prime": 0, "pruned_resieve": 0, "error": 0}
        counts.update(self.counts)
        telemetry = {
            "phase": "prst",
            "status": status_label,
            "batch_file": str(self.batch_path),
            "exponent_n": self.batch["exponent_n"],
            "mult": self.batch["mult"],
            "b_max": self.batch["b_max"],
            "prst_workers": self.num_workers,
            "workers": self.workers,
            "counts": counts,
            "session_tested": self.session_tested,
            "session_found": self.session_found,
            "elapsed_sec": round(time.time() - self.started_at, 1),
        }
        publish_campaign_status(telemetry)

    def _worker_loop(self, worker_id: int, assigned_first: dict[int, int], queue_list: list[int], queue_idx: list[int]):
        mult = int(self.batch["mult"])
        exp_n = int(self.batch["exponent_n"])
        first_k = assigned_first.get(worker_id)

        while not self.stop_event.is_set():
            with self.state_lock:
                if first_k is not None:
                    k_val = first_k
                    first_k = None
                else:
                    if queue_idx[0] >= len(queue_list):
                        return
                    k_val = queue_list[queue_idx[0]]
                    queue_idx[0] += 1
                self.batch.setdefault("in_progress_by_worker", {})[str(worker_id)] = k_val
                self._set_candidate_state(k_val, "pending")
                self.batch.get("errors_by_candidate", {}).pop(str(k_val), None)
                save_batch(self.batch_path, self.batch)

            k_eff = k_val * mult
            expr_minus = f"{k_eff}*2^{exp_n}-1"
            verdict_m, t_m, line_m = self._run_prst_single(worker_id, expr_minus)

            if self.stop_event.is_set():
                self._pause_worker(worker_id)
                print(f"[W{worker_id}] Interrupted on {expr_minus}; pinned to worker_{worker_id} for checkpoint resume.")
                return
            if verdict_m in ("interrupted", "unknown", "error"):
                self._record_error(worker_id, k_val, expr_minus, line_m)
                continue

            if verdict_m == "composite":
                with self.state_lock:
                    self._set_candidate_state(k_val, "composite_minus")
                    self._worker_result(worker_id, "Composite −1")
                    self.batch.setdefault("in_progress_by_worker", {}).pop(str(worker_id), None)
                    self.session_tested += 1
                    save_batch(self.batch_path, self.batch)
                    self._write_telemetry("running")
                print(f"[W{worker_id}] {expr_minus} -> composite ({t_m:.1f}s)")
                continue

            print(f"[W{worker_id}] {expr_minus} -> {verdict_m.replace('_', ' ')} ({t_m:.1f}s). Testing +1...")
            expr_plus = f"{k_eff}*2^{exp_n}+1"
            verdict_p, t_p, line_p = self._run_prst_single(worker_id, expr_plus)

            if self.stop_event.is_set():
                self._pause_worker(worker_id)
                print(f"[W{worker_id}] Interrupted on {expr_plus}; pinned to worker_{worker_id} for checkpoint resume.")
                return
            if verdict_p in ("interrupted", "unknown", "error"):
                self._record_error(worker_id, k_val, expr_plus, line_p)
                continue

            with self.state_lock:
                if verdict_m == verdict_p == "prime":
                    self._set_candidate_state(k_val, "twin_prime")
                    self._worker_result(worker_id, "Confirmed pair")
                    self.session_found += 1
                    self._record_twin_found(k_val, k_eff, exp_n, t_m, t_p)
                    print(f"[W{worker_id}] !!! TWIN PRIME CONFIRMED: {k_eff}*2^{exp_n} +- 1 ({t_m:.1f}s / {t_p:.1f}s) !!!")
                elif verdict_p == "composite":
                    self._set_candidate_state(k_val, "composite_plus")
                    self._worker_result(worker_id, "Composite +1")
                    print(f"[W{worker_id}] {expr_plus} -> composite ({t_p:.1f}s) | {line_p}")
                else:
                    self._set_candidate_state(k_val, "twin_probable_prime")
                    self._worker_result(worker_id, "Probable pair")
                    print(f"[W{worker_id}] PROBABLE TWIN PRIME PAIR: {k_eff}*2^{exp_n} +- 1")
                self.batch.setdefault("in_progress_by_worker", {}).pop(str(worker_id), None)
                self.session_tested += 1
                save_batch(self.batch_path, self.batch)
                self._write_telemetry("running")

    def run(self):
        pending_ks = [int(k) for k, st in self.batch["candidates"].items() if st in ("pending", "error")]
        if not pending_ks:
            print("[PRST] All candidates in this batch are already completed.")
            for worker in self.workers:
                worker["state"] = "Finished"
            self._write_telemetry("completed")
            return "completed"

        # Re-assign any previously paused candidate back to its exact worker_id for PRST checkpoint reuse
        prev_map = self.batch.get("in_progress_by_worker", {})
        pending_set = set(pending_ks)
        assigned_first: dict[int, int] = {}
        claimed: set[int] = set()
        if isinstance(prev_map, dict):
            for wid in range(self.num_workers):
                pk = prev_map.get(str(wid))
                if isinstance(pk, int) and pk in pending_set and pk not in claimed:
                    assigned_first[wid] = pk
                    claimed.add(pk)
        remaining_queue = [k for k in pending_ks if k not in claimed]

        print(f"[PRST] Starting {self.num_workers} pinned worker(s) on {len(pending_ks)} pending survivor(s)...")
        if assigned_first:
            print(f"[PRST] Resuming paused checkpoints on original workers: {assigned_first}")
        print(f"[PRST] Executable: {self.prst_exe} | Affinity masks: {[hex(m) for m in self.affinity_masks]}")

        old_handlers = {}
        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    old_handlers[sig] = signal.signal(sig, self.request_graceful_stop)
                except ValueError:
                    pass

        watcher = threading.Thread(target=self._watch_for_stop, daemon=True)
        try:
            if os.name == "nt":
                from windows_prst import WorkerJob

                self.worker_job = WorkerJob()
            if self.stop_file and self.stop_file.is_file():
                self.request_graceful_stop()
            self._write_telemetry("running")
            watcher.start()
            queue_idx = [0]
            with ThreadPoolExecutor(max_workers=self.num_workers) as pool:
                futs = [
                    pool.submit(self._worker_loop, wid, assigned_first, remaining_queue, queue_idx)
                    for wid in range(self.num_workers)
                ]
                for fut in futs:
                    fut.result()
        finally:
            self.finished.set()
            if watcher.is_alive():
                watcher.join()
            if self.worker_job is not None:
                self.worker_job.close()
            for sig, handler in old_handlers.items():
                signal.signal(sig, handler)

        states = self.batch["candidates"].values()
        final_status = "paused" if "pending" in states else ("needs attention" if "error" in states else "completed")
        for worker in self.workers:
            if worker["state"] == "Waiting":
                worker["state"] = "Idle" if final_status == "paused" else "Finished"
        self._write_telemetry(final_status)
        print(f"[PRST] Session finished ({final_status}). Tested: {self.session_tested} | Twins found: {self.session_found}")
        return final_status


def acquire_lock(token: str | None = None) -> bool:
    global _campaign_lock
    if _campaign_lock is not None:
        return False
    lock = try_file_lock(LOCK_PATH.with_suffix(".guard"))
    if lock is None:
        return False
    try:
        LOCK_PATH.write_text(f"{os.getpid()} {token or uuid.uuid4().hex}", encoding="utf-8")
    except OSError:
        lock.close()
        raise
    _campaign_lock = lock
    return True


def release_lock(stop_request: Path | None = None):
    global _campaign_lock
    if _campaign_lock is None:
        return
    try:
        if stop_request is not None:
            stop_request.unlink(missing_ok=True)
        LOCK_PATH.unlink(missing_ok=True)
    finally:
        _campaign_lock.close()
        _campaign_lock = None


def start_prst_campaign(batch_path: Path, profile: dict, stop_file: Path | CampaignStop | None):
    if PRSTCampaignRunner(batch_path, profile, stop_file).run() == "needs attention":
        raise SystemExit(3)


def main():
    parser = argparse.ArgumentParser(description="TwinPrimeSuite — Dynamic Sieve & Pinned PRST Orchestrator")
    parser.add_argument("--preset", choices=["exact-check", "pilot", "discovery50k", "record", "custom"], help="Built-in search preset")
    parser.add_argument("--k-min", type=int, help="Starting odd coefficient k")
    parser.add_argument("--num-odd", type=int, help="Number of odd k coefficients to sieve")
    parser.add_argument("--n", type=int, help="Exponent n in (k*mult)*2^n +- 1")
    parser.add_argument("--b-max", type=int, help="Sieve prime bound B")
    parser.add_argument("--primorial-cap", type=int,
                        help="Force odd primes <= cap into midpoint (Record defaults to the saved Lab setting)")
    parser.add_argument("--audit", action="store_true", help="Enable smallest-(p, sign) witness logging & Python cross-verification")
    parser.add_argument("--sieve-only", action="store_true", help="Run sieve and save batch JSON without launching PRST")
    parser.add_argument("--resume", type=str, help="Resume PRST on an existing batch JSON file")
    parser.add_argument("--resieve", type=str, help="Deepen B on pending candidates in an existing batch JSON")
    parser.add_argument("--rebuild", action="store_true", help="Force recompile native sieve DLL from C/CUDA source")
    parser.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.resume and args.sieve_only:
        parser.error("--resume starts PRST tests and cannot be used with --sieve-only.")
    profile = load_hardware_profile()
    if not args.sieve_only and find_prst_executable(profile) is None:
        parser.exit(1, "PRST is required for this campaign. Open Install Required Downloads "
                    "(python twin_prime_suite.py --setup), or run with --sieve-only.\n")

    for d in (BATCHES_DIR, LOGS_DIR, PRST_WORK_DIR):
        d.mkdir(parents=True, exist_ok=True)

    token = uuid.uuid4().hex
    if not acquire_lock(token):
        print(f"[ERROR] Another orchestrator instance is already running (lock: {LOCK_PATH}).")
        sys.exit(1)

    stop = CampaignStop(LOCK_PATH.with_name(f"campaign-{token}.stop"), args.stop_file)
    try:
        phys_cores = int(profile.get("detected_hardware", {}).get("physical_cores", 4))
        sieve_threads = max(1, phys_cores - 1) if phys_cores > 1 else 1
        camp = profile.get("campaign_params", {})

        if args.resieve:
            bpath = Path(args.resieve)
            new_b = args.b_max if args.b_max is not None else int(camp.get("B_opt", 1_000_000_000_000))
            resieve_existing_batch(bpath, new_b, profile, sieve_threads, stop, live=True)
            if not args.sieve_only:
                start_prst_campaign(bpath, profile, stop)
            return

        if args.resume:
            start_prst_campaign(Path(args.resume), profile, stop)
            return

        preset = args.preset or "pilot"
        audit = args.audit or preset == "exact-check"
        k_min, num_odd, exp_n, b_max, mult, primorial_primes = campaign_parameters(
            preset, profile, k_min=args.k_min, num_odd=args.num_odd, n=args.n, b_max=args.b_max,
            primorial_cap=args.primorial_cap,
        )
        print(f"[SIEVE] Preset={preset} | k_min={k_min:,} | odd_count={num_odd:,} | mult={mult} {primorial_primes} | n={exp_n:,} | B={b_max:,}")
        progress = SieveProgress("Sieve", k_min, num_odd, exp_n, mult, b_max, stop)
        if stop.is_file():
            print("[STOP] Campaign cancelled before filtering.")
            progress.publish("Sieve stopped", status="stopped")
            return
        lib, active_backend = load_sieve_library(profile.get("sieve_backend", "cpu_c64"), force_rebuild=args.rebuild)
        survivors, stats = run_sieve_batch(
            lib, active_backend, k_min, num_odd, mult, exp_n, 3, b_max, sieve_threads, audit, progress
        )
        print(f"[SIEVE] Completed in {stats['elapsed_sec']}s via {active_backend} ({sieve_threads} CPU threads): {stats['survivors']:,}/{num_odd:,} survivors ({stats['primes_tested']:,} primes).")
        if audit:
            print(f"[AUDIT] Independently verified {stats['witness_verified']:,} prime witnesses + {stats['algebraic_rejected']:,} algebraic powers.")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_path = BATCHES_DIR / f"batch_{preset}_n{exp_n}_M{mult}_{stamp}_{uuid.uuid4().hex[:8]}.json"
        batch = {
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "preset": preset,
            "k_min": k_min,
            "num_odd": num_odd,
            "mult": mult,
            "primorial_primes": primorial_primes,
            "exponent_n": exp_n,
            "b_max": b_max,
            "sieve_stats": stats,
            "in_progress_by_worker": {},
            "candidates": {str(k): "pending" for k in survivors},
        }
        save_batch(batch_path, batch)
        print(f"[BATCH] Saved {batch_path}")
        progress.publish("Sieve complete", status="completed", survivors=stats["survivors"],
                         primes_tested=stats["primes_tested"], batch_file=str(batch_path))

        if not args.sieve_only:
            start_prst_campaign(batch_path, profile, stop)

    except (OSError, ValueError, RuntimeError, ArithmeticError) as exc:
        telemetry = read_campaign_status(STATUS_PATH)
        if telemetry.get("pid") == os.getpid():
            telemetry.pop("updated_at", None)
            telemetry.update(status="error", error_message=str(exc))
            publish_campaign_status(telemetry)
        parser.exit(1, f"[ERROR] {exc}\n")
    finally:
        release_lock(stop.shared)


if __name__ == "__main__":
    main()

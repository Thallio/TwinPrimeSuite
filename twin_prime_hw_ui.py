import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    _TK_BASE = tk.Tk
except ImportError:
    tk = None  # type: ignore
    filedialog = messagebox = ttk = None  # type: ignore
    _TK_BASE = object

from app_paths import edit_hardware_profile, get_assets_dir, get_workspace_dir
from scripts.fetch_prst import PRST_RELEASES_PAGE
from scripts.fetch_web_assets import offline_assets_installed
from twin_prime_orchestrator import atomic_write_json, find_prst_executable, prst_search_paths

WORKSPACE_DIR = get_workspace_dir()
CONFIG_PATH = WORKSPACE_DIR / "config" / "hardware_profile.json"
DEFAULT_PRST_EXE = str(WORKSPACE_DIR / "prst-14.0-win64" / "PRST.exe")


def detect_physical_cores() -> int:
    """Detect physical CPU cores on Windows without requiring psutil."""
    try:
        import psutil  # type: ignore

        cores = psutil.cpu_count(logical=False)
        if cores and cores > 0:
            return int(cores)
    except Exception:
        pass

    try:
        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            "(Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum",
        ]
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
        if out.isdigit() and int(out) > 0:
            return int(out)
    except Exception:
        pass

    logical = os.cpu_count() or 2
    return max(1, logical // 2)


def detect_cuda_gpu() -> dict:
    """Detect NVIDIA CUDA GPU availability, name, and VRAM."""
    info = {"available": False, "name": "None detected", "vram_mb": 0}

    try:
        cmd = [
            "nvidia-smi",
            "--query-gpu=name,memory.total",
            "--format=csv,noheader,nounits",
        ]
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
        if out:
            first_line = out.splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 2:
                info["available"] = True
                info["name"] = parts[0]
                info["vram_mb"] = int(float(parts[1]))
                return info
    except Exception:
        pass

    try:
        ctypes.WinDLL("nvcuda.dll")
        info["available"] = True
        info["name"] = "NVIDIA CUDA Device (nvcuda.dll present)"
    except Exception:
        pass

    return info


def build_core_affinity_masks(num_workers: int, physical_cores: int, logical_threads: int) -> list[int]:
    """Assign primary physical cores first, then remaining SMT siblings with zero collisions."""
    logical_threads = max(1, int(logical_threads))
    physical_cores = max(1, min(int(physical_cores), logical_threads))
    if logical_threads >= physical_cores * 2:
        order = [i * 2 for i in range(physical_cores)] + [i * 2 + 1 for i in range(physical_cores)]
        order.extend(range(physical_cores * 2, logical_threads))
    else:
        order = list(range(logical_threads))
    return [1 << order[i % len(order)] for i in range(max(1, int(num_workers)))]


class TwinPrimeHardwareUI(_TK_BASE):
    def __init__(self):
        if tk is None:
            raise RuntimeError('Tkinter is not available in this Python environment.')
        super().__init__()
        self.title("TwinPrimeSuite — 1. Configure Hardware")
        self.minsize(535, 0)

        for sub in ("config", "batches", "logs", "exports"):
            (WORKSPACE_DIR / sub).mkdir(parents=True, exist_ok=True)

        self.physical_cores = detect_physical_cores()
        self.logical_threads = os.cpu_count() or self.physical_cores
        self.gpu_info = detect_cuda_gpu()

        self.preset_var = tk.StringVar(value="dedicated")
        self.custom_workers_var = tk.IntVar(value=max(1, self.physical_cores - 1))
        self.sieve_backend_var = tk.StringVar(value="cpu_c64")

        self._build_ui()
        self._load_existing_profile()
        self._sync_worker_state()

    def _build_ui(self):
        pad = {"padx": 12, "pady": 6}

        hw_frame = ttk.LabelFrame(self, text="Detected Hardware", padding=10)
        hw_frame.pack(fill="x", **pad)

        ttk.Label(
            hw_frame,
            text=f"CPU: {self.physical_cores} physical cores / {self.logical_threads} logical threads",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w")

        gpu_text = (
            f"GPU (CUDA): {self.gpu_info['name']} ({self.gpu_info['vram_mb']} MB VRAM)"
            if self.gpu_info["available"]
            else "GPU (CUDA): Not detected (CPU C64 sieve mode active)"
        )
        ttk.Label(hw_frame, text=gpu_text).pack(anchor="w", pady=(2, 0))
        ttk.Label(hw_frame, text=f"Workspace: {WORKSPACE_DIR}", foreground="#555555").pack(anchor="w", pady=(2, 0))

        cpu_frame = ttk.LabelFrame(self, text="PRST Primality Workers (CPU-Only / Physical Core Pinned)", padding=10)
        cpu_frame.pack(fill="x", **pad)

        ded_w = max(1, self.physical_cores - 1)
        bg_w = max(1, self.physical_cores - 2)

        ttk.Radiobutton(
            cpu_frame,
            text=f"Dedicated Mode: Physical - 1 ({ded_w} worker{'s' if ded_w != 1 else ''}) — Recommended",
            variable=self.preset_var,
            value="dedicated",
            command=self._sync_worker_state,
        ).pack(anchor="w")

        ttk.Radiobutton(
            cpu_frame,
            text=f"Background Mode: Physical - 2 ({bg_w} worker{'s' if bg_w != 1 else ''}) — Snappier desktop",
            variable=self.preset_var,
            value="background",
            command=self._sync_worker_state,
        ).pack(anchor="w", pady=(2, 0))

        custom_row = ttk.Frame(cpu_frame)
        custom_row.pack(fill="x", pady=(4, 0))
        ttk.Radiobutton(
            custom_row,
            text="Custom Workers:",
            variable=self.preset_var,
            value="custom",
            command=self._sync_worker_state,
        ).pack(side="left")

        self.custom_spin = ttk.Spinbox(
            custom_row,
            from_=1,
            to=self.logical_threads,
            textvariable=self.custom_workers_var,
            width=6,
            command=self._sync_worker_state,
        )
        self.custom_spin.pack(side="left", padx=8)
        self.worker_warn_lbl = ttk.Label(custom_row, text="", foreground="#b35900")
        self.worker_warn_lbl.pack(side="left", padx=4)

        sieve_frame = ttk.LabelFrame(self, text="Modular Sieve Backend", padding=10)
        sieve_frame.pack(fill="x", **pad)

        ttk.Radiobutton(
            sieve_frame,
            text="CPU 64-bit Montgomery C Kernel (midpoint_sieve_core)",
            variable=self.sieve_backend_var,
            value="cpu_c64",
        ).pack(anchor="w")

        self.cuda_rb = ttk.Radiobutton(
            sieve_frame,
            text="CUDA GPU Sieve [Experimental] (offloads modular filtering; PRST remains CPU-only)",
            variable=self.sieve_backend_var,
            value="cuda_sieve",
            state="normal" if self.gpu_info["available"] else "disabled",
        )
        self.cuda_rb.pack(anchor="w", pady=(2, 0))

        btn_row = ttk.Frame(self)
        btn_row.pack(fill="x", padx=12, pady=12)

        ttk.Button(btn_row, text="Save Hardware Profile", command=self._save_profile).pack(
            side="left"
        )
        ttk.Button(btn_row, text="Close", command=self.request_close).pack(side="right")

        self.status_lbl = ttk.Label(self, text=f"Config target: {CONFIG_PATH}", foreground="#333333")
        self.status_lbl.pack(anchor="w", padx=12, pady=(0, 8))

    def request_close(self):
        self.destroy()

    def _get_selected_workers(self) -> int:
        preset = self.preset_var.get()
        if preset == "dedicated":
            return max(1, self.physical_cores - 1)
        if preset == "background":
            return max(1, self.physical_cores - 2)
        try:
            return max(1, int(self.custom_workers_var.get()))
        except Exception:
            return max(1, self.physical_cores - 1)

    def _sync_worker_state(self):
        is_custom = self.preset_var.get() == "custom"
        self.custom_spin.configure(state="normal" if is_custom else "disabled")
        workers = self._get_selected_workers()
        if workers > self.physical_cores:
            self.worker_warn_lbl.config(
                text=f"Warning: > {self.physical_cores} physical cores causes AVX2 contention."
            )
        elif workers == self.physical_cores:
            self.worker_warn_lbl.config(text="Note: 0 free cores left for OS.")
        else:
            self.worker_warn_lbl.config(text="")

    def _load_existing_profile(self):
        data = read_profile()
        if data.get("preset") in ("dedicated", "background", "custom"):
            self.preset_var.set(data["preset"])
        if type(data.get("prst_workers")) is int:
            self.custom_workers_var.set(data["prst_workers"])
        if data.get("sieve_backend") == "cuda_sieve" and self.gpu_info["available"]:
            self.sieve_backend_var.set("cuda_sieve")
        if hardware_profile_ready(data):
            self.status_lbl.config(text="A saved hardware profile is already available.")

    def _save_profile(self):
        workers = min(self._get_selected_workers(), self.logical_threads)
        profile = {
            "workspace": str(WORKSPACE_DIR),
            "detected_hardware": {
                "physical_cores": self.physical_cores,
                "logical_threads": self.logical_threads,
                "cuda_available": self.gpu_info["available"],
                "gpu_name": self.gpu_info["name"],
                "gpu_vram_mb": self.gpu_info["vram_mb"],
            },
            "preset": self.preset_var.get(),
            "prst_workers": workers,
            "prst_affinity_masks": build_core_affinity_masks(workers, self.physical_cores, self.logical_threads),
            "prst_note": "PRST uses CPU-only gwnum FFT; pinned 1-to-1 to physical cores.",
            "sieve_backend": self.sieve_backend_var.get(),
        }
        try:
            update_profile(profile)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Profile Save Failed", str(exc), parent=self)
            return
        self.destroy()


def read_profile() -> dict:
    try:
        profile = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return profile if isinstance(profile, dict) else {}
    except (OSError, ValueError):
        return {}


def hardware_profile_ready(profile: dict) -> bool:
    hardware = profile.get("detected_hardware")
    if not isinstance(hardware, dict):
        return False
    physical = hardware.get("physical_cores")
    logical = hardware.get("logical_threads")
    workers = profile.get("prst_workers")
    masks = profile.get("prst_affinity_masks")
    return (all(type(value) is int and value > 0 for value in (physical, logical, workers))
            and physical <= logical and workers <= logical
            and isinstance(masks, list) and len(masks) >= workers
            and all(type(mask) is int and mask > 0 for mask in masks[:workers])
            and profile.get("sieve_backend") in ("cpu_c64", "cuda_sieve"))


def installed_prst(profile: dict) -> Path | None:
    if not isinstance(profile.get("prst_exe"), str):
        profile = {}
    path = find_prst_executable(profile)
    default = Path(DEFAULT_PRST_EXE)
    if path == default and not (default.parent / "libgmp-gw1.dll").is_file():
        return None
    return path


def update_profile(changes: dict):
    with edit_hardware_profile(CONFIG_PATH):
        try:
            profile = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            profile = {}
        if not isinstance(profile, dict):
            raise ValueError("The saved hardware profile must be a JSON object.")
        profile.update(changes)
        atomic_write_json(CONFIG_PATH, profile)


class TwinPrimeDownloadsUI(_TK_BASE):
    def __init__(self):
        if tk is None:
            raise RuntimeError("Tkinter is not available in this Python environment.")
        super().__init__()
        self.title("TwinPrimeSuite — 2. Install Required Downloads")
        self.minsize(535, 0)
        self._active = False
        self._closing = False
        self._results = queue.SimpleQueue()
        self.protocol("WM_DELETE_WINDOW", self.request_close)

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Both downloads are required to unlock the Lab and Orchestrator.",
                  wraplength=490).pack(anchor="w", pady=(0, 10))

        prst = ttk.LabelFrame(frame, text="PRST primality testing", padding=10)
        prst.pack(fill="x", pady=(0, 8))
        self._prst_status = ttk.Label(prst, wraplength=475)
        self._prst_status.pack(anchor="w", pady=(0, 5))
        buttons = ttk.Frame(prst)
        buttons.pack(fill="x")
        self._prst_button = ttk.Button(buttons, text="Download PRST 14.0", command=self._download_prst)
        self._prst_button.pack(side="left")
        self._browse_button = ttk.Button(buttons, text="Browse for PRST.exe", command=self._browse_prst)
        self._browse_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="Official release", command=lambda: webbrowser.open(PRST_RELEASES_PAGE)).pack(side="left")

        library = ttk.LabelFrame(frame, text="Offline Web Lab libraries", padding=10)
        library.pack(fill="x", pady=(0, 8))
        self._web_status = ttk.Label(library)
        self._web_status.pack(anchor="w", pady=(0, 5))
        self._web_button = ttk.Button(library, text="Download KaTeX and Plotly.js", command=self._download_web)
        self._web_button.pack(anchor="w")

        self._status = ttk.Label(frame, wraplength=490)
        self._status.pack(anchor="w", pady=(0, 5))
        ttk.Button(frame, text="Close", command=self.request_close).pack(anchor="e")
        self._refresh()

    def _refresh(self):
        profile = read_profile()
        prst = installed_prst(profile)
        web_ready = offline_assets_installed(get_assets_dir())
        paths = "\n".join(str(path) for path in prst_search_paths(profile))
        self._prst_status.config(text=f"Ready: {prst}" if prst else
                                 f"PRST is missing or incomplete. Expected PRST at:\n{paths}\nDownload PRST or select an existing copy.")
        self._web_status.config(text="KaTeX and Plotly.js are ready." if web_ready else
                                "KaTeX and Plotly.js still need to be downloaded.")
        self._prst_button.config(state="disabled" if self._active or prst else "normal")
        self._web_button.config(state="disabled" if self._active or web_ready else "normal")
        self._browse_button.config(state="disabled" if self._active else "normal")
        if prst and web_ready:
            self._status.config(text="Setup is complete. You can now open the Lab or Orchestrator.")

    def _browse_prst(self):
        chosen = filedialog.askopenfilename(parent=self, title="Select PRST.exe",
                                            filetypes=[("PRST", "PRST.exe"), ("Executable", "*.exe")])
        if not chosen:
            return
        try:
            update_profile({"prst_exe": str(Path(chosen).resolve())})
        except (OSError, ValueError) as exc:
            messagebox.showerror("Could Not Save PRST Path", str(exc), parent=self)
            return
        self._status.config(text="")
        self._refresh()

    def _download_prst(self):
        if messagebox.askyesno(
            "Download PRST",
            "Download PRST 14.0 from Pavel Atnashev's official GitHub release? PRST uses George Woltman's GWnum library.\n\n"
            "TwinPrimeSuite verifies the archive's SHA-256 before extraction.",
            parent=self,
        ):
            self._download("PRST", "fetch_prst.py", "--yes")

    def _download_web(self):
        self._download("KaTeX and Plotly.js", "fetch_web_assets.py")

    def _download(self, label: str, script: str, *args: str):
        if self._active or self._closing:
            return
        try:
            process = subprocess.Popen(
                [sys.executable, str(WORKSPACE_DIR / "scripts" / script), *args],
                cwd=WORKSPACE_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as exc:
            messagebox.showerror("Could Not Start Download", str(exc), parent=self)
            return
        self._active = True
        self._status.config(text=f"Downloading and verifying {label}…")
        self._refresh()

        def collect():
            output, _ = process.communicate()
            self._results.put((process.returncode, output))

        threading.Thread(target=collect, daemon=True).start()
        self.after(120, self._finish_download, label)

    def _finish_download(self, label: str):
        try:
            result, output = self._results.get_nowait()
        except queue.Empty:
            self.after(120, self._finish_download, label)
            return
        self._active = False
        if self._closing:
            self.destroy()
            return
        if result:
            self._status.config(text=f"{label} download failed. Try again.")
            messagebox.showerror("Download Failed", "\n".join(output.splitlines()[-7:]), parent=self)
        elif label == "PRST" and not installed_prst(read_profile()):
            self._status.config(text="Archive verified. Extract it, then browse for PRST.exe.")
            messagebox.showinfo("Extract PRST", "\n".join(output.splitlines()[-4:]), parent=self)
        else:
            self._status.config(text=f"{label} is ready.")
        self._refresh()

    def request_close(self):
        self._closing = True
        if self._active:
            self._status.config(text="Waiting for the current download to finish.")
        else:
            self.destroy()


if __name__ == "__main__":
    app = TwinPrimeHardwareUI()
    app.mainloop()

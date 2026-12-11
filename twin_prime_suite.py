"""Unified single-file entry point for TwinPrimeSuite v0.9.0."""
from __future__ import annotations

import argparse
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

from app_paths import find_running_lab, get_assets_dir, get_workspace_dir, is_compiled_binary

VERSION = "0.9.0"


def _launch_setup_window(argv: list[str], *, downloads=False):
    from twin_prime_hw_ui import TwinPrimeDownloadsUI, TwinPrimeHardwareUI

    parser = argparse.ArgumentParser(description="TwinPrimeSuite required downloads" if downloads else
                                     "TwinPrimeSuite hardware setup")
    parser.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    app = TwinPrimeDownloadsUI() if downloads else TwinPrimeHardwareUI()

    def watch_launcher_stop():
        if args.stop_file.is_file():
            app.request_close()
        else:
            app.after(150, watch_launcher_stop)

    if args.stop_file is not None:
        app.after(150, watch_launcher_stop)
    app.mainloop()


def _launch_lab_web(argv: list[str]):
    import twin_prime_lab_web

    twin_prime_lab_web.main(argv)


def _launch_orchestrator(argv: list[str]):
    import twin_prime_orchestrator

    saved_argv = sys.argv
    try:
        sys.argv = ["twin_prime_orchestrator.py", *argv]
        twin_prime_orchestrator.main()
    finally:
        sys.argv = saved_argv


def _launch_launcher_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    from scripts.fetch_web_assets import offline_assets_installed
    from twin_prime_hw_ui import hardware_profile_ready, installed_prst, read_profile
    from twin_prime_orchestrator import (
        CUSTOM_CAMPAIGN_FIELDS, LOCK_PATH, STATUS_PATH, campaign_lock_details, campaign_parameters,
        custom_campaign_arguments, custom_campaign_defaults, custom_campaign_digits, custom_campaign_integer,
        load_hardware_profile, prst_search_paths, read_campaign_status,
    )

    ws = get_workspace_dir()
    root = tk.Tk()
    root.title(f"TwinPrimeSuite v{VERSION} — Launcher")
    root.minsize(460, 0)
    control = tempfile.TemporaryDirectory(prefix="twinprimesuite-launcher-")
    jobs = {}
    events = queue.SimpleQueue()
    closing = False
    setup_timer = None
    campaign_snapshot = {}
    campaign_pid = None
    shared_stop = None
    paused_batch = None
    windows_job = None
    if os.name == "nt":
        from windows_prst import WorkerJob

        try:
            windows_job = WorkerJob()
        except OSError:
            # Cooperative stop is still available if the host disallows nested jobs.
            pass

    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)

    ttk.Label(frame, text=f"TwinPrimeSuite v{VERSION}", font=("Segoe UI", 12, "bold")).pack(anchor="w")
    ttk.Label(frame, text="Complete setup once, then choose either tool.").pack(anchor="w", pady=(2, 12))
    status = tk.StringVar()
    names = {"lab": "Web Lab", "campaign": "Campaign", "hardware": "Hardware setup", "downloads": "Required downloads"}

    campaign_window = tk.Toplevel(root)
    campaign_window.title("TwinPrimeSuite — Orchestrator")
    campaign_window.geometry("720x570")
    campaign_window.minsize(565, 470)
    campaign_window.withdraw()
    campaign_window.protocol("WM_DELETE_WINDOW", campaign_window.withdraw)
    campaign_frame = ttk.Frame(campaign_window, padding=16)
    campaign_frame.pack(fill="both", expand=True)
    activity_status = tk.StringVar(value="Ready")

    def current_setup():
        profile = read_profile()
        return (hardware_profile_ready(profile), bool(installed_prst(profile)), offline_assets_installed(get_assets_dir()))

    setup = current_setup()

    def pump_output(name, process):
        with process.stdout:
            for line in process.stdout:
                events.put((name, line.rstrip()))
        events.put((name, process.wait()))

    def start_job(name, args):
        if closing or name in jobs:
            return
        stop_file = Path(control.name) / f"{name}.stop"
        stop_file.unlink(missing_ok=True)
        args = [*args, "--stop-file", str(stop_file)]
        if is_compiled_binary():
            command = [sys.executable, *args]
        else:
            command = [sys.executable, "-u", str(Path(__file__).resolve()), *args]
        try:
            process = subprocess.Popen(
                command, cwd=ws, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if windows_job is not None:
                try:
                    windows_job.add(process.pid)
                except OSError:
                    if process.poll() is None:
                        process.terminate()
                        process.communicate()
                        raise
        except OSError as exc:
            messagebox.showerror("Launch Error", str(exc), parent=root)
            return
        jobs[name] = process, stop_file
        if name == "campaign":
            log.config(state="normal")
            log.delete("1.0", "end")
            log.config(state="disabled")
        activity_status.set(f"{names[name]} started.")
        threading.Thread(target=pump_output, args=(name, process), daemon=True).start()
        sync_controls()

    def launch_lab():
        if not verify_setup():
            return
        url = find_running_lab(ws)
        if url:
            webbrowser.open(url)
        else:
            start_job("lab", ["--lab", "--offline-only"])

    def verify_setup():
        refresh_setup()
        if all(setup):
            return True
        messagebox.showinfo("Setup Required", setup_prompt(), parent=root)
        return False

    def open_orchestrator():
        if verify_setup():
            campaign_window.deiconify()
            campaign_window.lift()
            refresh_campaign()

    def launch_downloads():
        refresh_setup()
        if not setup[0]:
            messagebox.showinfo("Hardware Setup Required", setup_prompt(), parent=root)
            return
        start_job("downloads", ["--setup"])

    step_rows = ttk.Frame(frame)
    step_rows.pack(fill="x")
    step_rows.columnconfigure(0, weight=1)

    def add_step(row, label, command):
        button = ttk.Button(step_rows, text=label, command=command)
        button.grid(row=row, column=0, sticky="ew", pady=4)
        return button

    hardware_button = add_step(0, "1. Configure hardware", lambda: start_job("hardware", ["--hw"]))
    downloads_button = add_step(1, "2. Install required downloads", launch_downloads)
    lab_button = add_step(2, "3. Open the Web Lab", launch_lab)
    orchestrator_button = add_step(3, "4. Open the Orchestrator", open_orchestrator)
    hardware_marker, downloads_marker = ttk.Label(step_rows, width=10), ttk.Label(step_rows, width=10)
    hardware_marker.grid(row=0, column=1, sticky="w", padx=(8, 0))
    downloads_marker.grid(row=1, column=1, sticky="w", padx=(8, 0))
    ttk.Label(frame, textvariable=status, wraplength=410).pack(anchor="w", pady=(10, 8))

    footer = ttk.Frame(frame)
    footer.pack(fill="x")

    def show_help():
        messagebox.showinfo(
            "How to use TwinPrimeSuite",
            "1. Configure hardware. Review the detected CPU, cores and GPU, then save the profile.\n\n"
            "2. Install required downloads. Download PRST or select an existing copy, and install KaTeX and Plotly.js.\n\n"
            "3. Open the Web Lab for plots and campaign monitoring, or\n"
            "4. Open the Orchestrator to sieve candidates, test them with PRST, or resume a saved batch.",
            parent=root,
        )

    ttk.Button(footer, text="How to use", command=show_help).pack(side="left")

    presets = {
        "Pilot": "pilot", "Discovery / Production": "discovery50k", "World-Record Profile": "record",
        "Custom / World Record (M=1)": "custom",
    }
    selected = tk.StringVar(value="Pilot")
    chooser = ttk.Combobox(campaign_frame, values=list(presets), textvariable=selected, state="readonly")
    ttk.Label(campaign_frame, text="Campaign preset").pack(anchor="w", pady=(0, 4))
    chooser.pack(fill="x", pady=(0, 3))

    custom_frame = ttk.LabelFrame(campaign_frame, text="Exhaustive search (M=1)", padding=6)
    custom_values = {name: tk.StringVar(value=value) for name, value in
                     custom_campaign_defaults(load_hardware_profile()).items()}
    custom_inputs = []
    for col, (name, label, _) in enumerate(CUSTOM_CAMPAIGN_FIELDS):
        custom_frame.columnconfigure(col, weight=1)
        ttk.Label(custom_frame, text=label).grid(row=0, column=col, sticky="w", padx=3)
        entry = ttk.Entry(custom_frame, textvariable=custom_values[name], width=12)
        entry.grid(row=1, column=col, sticky="ew", padx=3)
        custom_inputs.append(entry)
    digits = tk.StringVar()
    ttk.Label(custom_frame, textvariable=digits).grid(row=2, column=0, columnspan=4, sticky="w", padx=3, pady=(4, 0))

    def update_digit_preview(*_args):
        try:
            n = custom_campaign_integer(custom_values["n"].get(), "Exponent n")
            k = custom_campaign_integer(custom_values["k_min"].get(), "Starting k")
            count = custom_campaign_digits(n, k)
        except ValueError:
            digits.set("Enter n and starting k to preview the digit count.")
        else:
            digits.set(f"{count:,} decimal digits at starting k")

    def show_campaign_fields(_event):
        if presets[selected.get()] == "custom":
            custom_frame.pack(fill="x", before=sieve_button, pady=3)
        else:
            custom_frame.pack_forget()

    for name in ("n", "k_min"):
        custom_values[name].trace_add("write", update_digit_preview)
    update_digit_preview()
    chooser.bind("<<ComboboxSelected>>", show_campaign_fields)

    def start_campaign(sieve_only=False, *, resume=False, use_paused=False):
        if not verify_setup():
            return
        refresh_campaign()
        if campaign_pid is not None or "campaign" in jobs:
            activity_status.set("A campaign is already running.")
            return
        if use_paused:
            if paused_batch is None:
                activity_status.set("The paused batch is unavailable. Browse saved batches to select a file.")
                return
            args = ["--resume", str(paused_batch)]
        elif resume:
            batch = filedialog.askopenfilename(parent=campaign_window, title="Resume Saved Batch",
                                               initialdir=ws / "batches", filetypes=[("Campaign batch", "*.json")])
            if not batch:
                return
            args = ["--resume", batch]
        elif presets[selected.get()] == "custom":
            fields = {name: var.get() for name, var in custom_values.items()}
            try:
                args = custom_campaign_arguments(fields, load_hardware_profile())
            except ValueError as exc:
                messagebox.showerror("Campaign Parameters", str(exc), parent=campaign_window)
                return
            summary = "\n".join(f"{label}: {int(fields[name]):,}" for name, label, _ in CUSTOM_CAMPAIGN_FIELDS)
            if not messagebox.askokcancel("Confirm Campaign", f"{summary}\n\nThis run may take a long time.",
                                         parent=campaign_window):
                return
            if sieve_only:
                args.append("--sieve-only")
        else:
            profile = load_hardware_profile()
            preset = presets[selected.get()]
            try:
                k, count, exponent, bound, mult, _ = campaign_parameters(preset, profile)
            except ValueError as exc:
                messagebox.showerror("Campaign Parameters", str(exc), parent=campaign_window)
                return
            if preset != "pilot" and not messagebox.askokcancel(
                "Confirm Campaign", f"k starts at {k:,}\nOdd candidates: {count:,}\nExponent: {exponent:,}\n"
                f"Sieve bound: {bound:,}\nPrimorial multiplier: {mult:,}\n\nThis run may take a long time.",
                parent=campaign_window,
            ):
                return
            args = ["--preset", preset]
            if sieve_only:
                args.append("--sieve-only")
        start_job("campaign", ["--orchestrator", *args])

    sieve_button = ttk.Button(campaign_frame, text="Run Sieve Only", command=lambda: start_campaign(True))
    campaign_button = ttk.Button(campaign_frame, text="Run Sieve + Primality Tests", command=start_campaign)
    resume_paused_button = ttk.Button(campaign_frame, text="Resume Paused Batch",
                                      command=lambda: start_campaign(use_paused=True))
    resume_button = ttk.Button(campaign_frame, text="Browse Saved Batches…", command=lambda: start_campaign(resume=True))
    for button in (sieve_button, campaign_button, resume_paused_button, resume_button):
        button.pack(fill="x", pady=2)

    controls = ttk.Frame(campaign_frame)
    controls.pack(fill="x", pady=(6, 3))
    log = tk.Text(campaign_frame, wrap="word", height=7, state="disabled")
    log.pack(fill="both", expand=True, pady=(3, 0))
    ttk.Label(campaign_frame, textvariable=activity_status, wraplength=525).pack(anchor="w", pady=(7, 0))

    live_enabled = tk.BooleanVar(value=True)
    live_panel = ttk.LabelFrame(campaign_frame, text="Live progress", padding=8)
    live_panel.pack(fill="x", before=log, pady=(3, 5))
    live_stage = tk.StringVar(value="Start a campaign to see progress.")
    live_detail = tk.StringVar()
    ttk.Label(live_panel, textvariable=live_stage).pack(anchor="w")
    live_bar = ttk.Progressbar(live_panel, maximum=100)
    live_bar.pack(fill="x", pady=4)
    ttk.Label(live_panel, textvariable=live_detail, wraplength=630).pack(anchor="w")
    worker_frame = ttk.Frame(live_panel)
    workers_view = ttk.Treeview(worker_frame, columns=("id", "state", "work", "elapsed", "done", "metric", "result"),
                                show="headings", height=4, selectmode="none")
    for column, label, width in (
        ("id", "Worker", 50), ("state", "State", 110), ("work", "Current work", 164),
        ("elapsed", "Elapsed", 58), ("done", "Tested / err", 72), ("metric", "PRST test", 59),
        ("result", "Last result", 91),
    ):
        workers_view.heading(column, text=label)
        workers_view.column(column, width=width, minwidth=36, stretch=column in ("work", "result"))
    worker_scroll = ttk.Scrollbar(worker_frame, orient="vertical", command=workers_view.yview)
    workers_view.configure(yscrollcommand=worker_scroll.set)
    workers_view.pack(side="left", fill="both", expand=True)
    worker_scroll.pack(side="right", fill="y")
    live_animating = False
    next_live_poll = 0.0

    def set_live_bar(value=None, *, active=False):
        nonlocal live_animating
        if value is None and active:
            if not live_animating:
                live_bar.configure(mode="indeterminate")
                live_bar.start(45)
                live_animating = True
        else:
            if live_animating:
                live_bar.stop()
                live_animating = False
            live_bar.configure(mode="determinate", value=0 if value is None else value)

    def duration(seconds):
        if seconds is None:
            return "—"
        seconds = max(0, round(seconds))
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}h {minutes:02d}m"
        return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"

    def percent_label(percent):
        return "<0.01%" if 0 < percent < 0.01 else f"{percent:.2f}%"

    def update_worker_rows(workers, phase="", status=""):
        if not workers:
            worker_frame.pack_forget()
            return
        if not worker_frame.winfo_manager():
            worker_frame.pack(fill="x", pady=(5, 0))
        is_sieve = phase == "sieve"
        columns = ("id", "state", "work", "done", "metric") if is_sieve else (
            "id", "state", "work", "elapsed", "metric", "done", "result",
        )
        workers_view.config(displaycolumns=columns)
        workers_view.heading("work", text="Current prime segment" if is_sieve else "Current candidate")
        workers_view.heading("done", text="Segments" if is_sieve else "Tested / err")
        workers_view.heading("metric", text="Prime filters" if is_sieve else "PRST test")
        current = set(workers_view.get_children())
        for worker in workers:
            key = str(worker["id"])
            state = worker["state"]
            if status in ("stopped", "error") and state not in ("Finished", "Error"):
                state = "Stopped"
            if is_sieve:
                low = worker["segment_low"]
                work = ("p ≥ " if state == "Scanning" else "Last: p ≥ ") + f"{low:,}" if low else "—"
                values = (worker["id"], state, work, "—", f"{worker['segments']:,}", f"{worker['primes']:,}", "")
            else:
                started = worker.get("started_at")
                elapsed = (time.time() - started if started is not None and status in ("running", "stopping")
                           else worker.get("elapsed_sec"))
                test_pct = worker.get("test_pct")
                values = (worker["id"], state, worker["expression"] or "—", duration(elapsed),
                          f"{worker['tested']:,} / {worker['errors']:,}",
                          f"{test_pct:.1f}%" if test_pct is not None else "—", worker["last_result"] or "—")
            if key in current:
                workers_view.item(key, values=values)
                current.remove(key)
            else:
                workers_view.insert("", "end", iid=key, values=values)
        if current:
            workers_view.delete(*current)

    def update_live_progress():
        if not live_enabled.get() or campaign_window.state() == "withdrawn":
            set_live_bar()
            return
        snapshot = campaign_snapshot
        own_job = jobs.get("campaign")
        if own_job and snapshot.get("pid") != own_job[0].pid:
            live_stage.set("Starting campaign…")
            live_detail.set("")
            update_worker_rows([])
            set_live_bar(active=True)
            return
        phase = snapshot.get("phase")
        current_status = snapshot.get("status", "")
        active = current_status in ("running", "stopping")
        if active and not own_job and snapshot.get("pid") != campaign_pid:
            current_status = "stopped"
            active = False
        if phase == "sieve":
            sieve = snapshot.get("sieve_progress", {})
            stage = sieve.get("stage", "")
            operation = snapshot.get("operation", "Sieve")
            live_stage.set(f"{operation} — {current_status.title()}" if current_status in ("stopped", "error")
                           else f"{operation} — {stage}")
            total = sieve.get("total_segments", 0)
            completed = sieve.get("completed_segments", 0)
            detail = f"{snapshot.get('candidate_count', 0):,} odd candidates | B = {snapshot.get('b_max', 0):,}"
            pct = 100 * completed / total if total else (100 if current_status == "completed" else None)
            if total:
                detail += f"\n{percent_label(pct)} scanned · {completed:,}/{total:,} segments"
            detail += f" · {duration(snapshot.get('elapsed_sec'))} elapsed"
            if current_status == "running" and sieve.get("eta_sec") is not None:
                detail += f" · estimated scan time left {duration(sieve['eta_sec'])}"
            if "survivors" in snapshot:
                detail += f" | {snapshot['survivors']:,} survivors"
            live_detail.set(snapshot.get("error_message") or detail)
            set_live_bar(pct, active=active)
            update_worker_rows(snapshot.get("workers", []), phase, current_status)
        elif phase == "prst":
            counts = snapshot.get("counts", {})
            pending, errors = counts.get("pending", 0), counts.get("error", 0)
            total = sum(counts.values())
            completed = total - pending - errors
            pct = 100 * completed / total if total else (100 if current_status == "completed" else 0)
            live_stage.set(f"PRST testing — {current_status.title()}")
            live_detail.set(f"{percent_label(pct)} · {completed:,}/{total:,} candidates completed · {pending:,} pending"
                            f" · {errors:,} errors · {counts.get('twin_prime', 0):,} confirmed pairs")
            set_live_bar(pct)
            update_worker_rows(snapshot.get("workers", []), phase, current_status)
        else:
            live_stage.set("Start a campaign to see progress.")
            live_detail.set("")
            set_live_bar()
            update_worker_rows([])

    def toggle_live():
        if live_enabled.get():
            live_panel.pack(fill="x", before=log, pady=(3, 5))
        else:
            live_panel.pack_forget()
        update_live_progress()

    ttk.Checkbutton(controls, text="Show live progress", variable=live_enabled, command=toggle_live).pack(side="left", padx=8)

    def request_stop(name):
        if name in jobs and jobs[name][1] is not None:
            jobs[name][1].touch()

    def stop_campaign():
        job = jobs.get("campaign")
        pid, stop = campaign_lock_details(LOCK_PATH)
        if job and pid in (None, job[0].pid) and job[0].poll() is None:
            stop = job[1]
        elif pid != campaign_pid:
            refresh_campaign()
            return
        if stop is None:
            refresh_campaign()
            return
        try:
            stop.touch()
        except OSError as exc:
            activity_status.set(f"Could not request a pause or stop. {exc}")
            return
        activity_status.set("Pause requested. Waiting for PRST to save checkpoints."
                            if campaign_snapshot.get("phase") == "prst" else "Stop requested.")
        refresh_campaign()

    def close_launcher():
        nonlocal closing
        if closing:
            if windows_job is not None and messagebox.askyesno(
                "Force Exit", "Force remaining tasks to exit? Unsaved PRST progress may be lost.", parent=root,
            ):
                windows_job.close()
            return
        if jobs and not messagebox.askyesno(
            "Exit Launcher", "Close tools started by this launcher and ask the campaign to stop?", parent=root,
        ):
            return
        closing = True
        request_stop("campaign")
        request_stop("lab")
        request_stop("hardware")
        status.set("Closing tools and waiting for active work to finish.")
        sync_controls()

    stop_button = ttk.Button(controls, text="Pause & Save", command=stop_campaign)
    stop_button.pack(side="left")
    ttk.Button(controls, text="Back to Launcher", command=campaign_window.withdraw).pack(side="right")
    exit_button = ttk.Button(footer, text="Exit Launcher", command=close_launcher)
    exit_button.pack(side="right")

    def sync_controls(*_args):
        own_job = jobs.get("campaign")
        busy = closing or own_job is not None or campaign_pid is not None or not all(setup)
        chooser.config(state="disabled" if busy else "readonly")
        for entry in custom_inputs:
            entry.config(state="disabled" if busy else "normal")
        for button in (sieve_button, campaign_button, resume_button):
            button.config(state="disabled" if busy else "normal")
        resume_paused_button.config(state="normal" if not busy and paused_batch is not None else "disabled")

        private_stop = own_job[1] if own_job and campaign_pid in (None, own_job[0].pid) else None
        stop_files = [path for path in (shared_stop, private_stop) if path is not None]
        stopping = any(path.is_file() for path in stop_files) or (
            campaign_snapshot.get("pid") == campaign_pid and campaign_snapshot.get("status") == "stopping"
        )
        phase = campaign_snapshot.get("phase") if campaign_snapshot.get("pid") == campaign_pid else None
        label = "Stop Sieve" if phase == "sieve" else "Pause & Save"
        if campaign_pid is None and own_job:
            label = "Stop Campaign"
        stop_button.config(text=label, state="normal" if stop_files and not stopping and not closing else "disabled")
        hardware_button.config(state="disabled" if closing or "hardware" in jobs or "campaign" in jobs else "normal")
        downloads_button.config(state="disabled" if closing or not setup[0] or "downloads" in jobs or
                                "campaign" in jobs else "normal")
        lab_button.config(state="disabled" if closing or not all(setup) else "normal")
        orchestrator_button.config(state="disabled" if closing or not all(setup) else "normal")
        hardware_marker.config(text="Saved" if setup[0] else "Required")
        downloads_marker.config(text="Ready" if setup[1] and setup[2] else "Required")
        exit_button.config(text="Force Exit…" if closing and windows_job is not None else "Exit Launcher")

    def refresh_campaign():
        nonlocal campaign_snapshot, campaign_pid, shared_stop, paused_batch
        previous = campaign_snapshot
        campaign_snapshot = read_campaign_status(STATUS_PATH)
        campaign_pid, shared_stop = campaign_lock_details(LOCK_PATH)
        paused_batch = None
        if campaign_pid is None and campaign_snapshot.get("status") == "paused":
            path = campaign_snapshot.get("batch_file")
            if isinstance(path, str) and path and Path(path).is_file():
                paused_batch = Path(path)
        if campaign_snapshot.get("status") != previous.get("status"):
            if paused_batch is not None:
                activity_status.set(f"Paused and saved. Resume {paused_batch.name}.")
            elif campaign_snapshot.get("status") == "stopped":
                activity_status.set("Sieve stopped. Run the preset again to restart the scan.")
        sync_controls()
        update_live_progress()

    def setup_prompt():
        if not setup[0]:
            return "Start with step 1 and save your hardware profile."
        if not setup[1]:
            paths = "\n".join(str(path) for path in prst_search_paths(read_profile()))
            return f"PRST is missing. Complete step 2. Expected PRST at:\n{paths}"
        if not setup[2]:
            return "Complete step 2 to unlock the Lab and Orchestrator."
        return "Setup complete. Open the Lab or Orchestrator."

    def refresh_setup():
        nonlocal setup
        previous, setup = setup, current_setup()
        if not closing and (setup != previous or not status.get()):
            status.set(setup_prompt())
        sync_controls()

    def poll_setup():
        nonlocal setup_timer
        setup_timer = None
        refresh_setup()
        if not closing:
            setup_timer = root.after(500, poll_setup)

    def poll_jobs():
        nonlocal next_live_poll
        while not events.empty():
            name, item = events.get_nowait()
            if isinstance(item, str):
                log.config(state="normal")
                log.insert("end", f"[{names[name]}] {item}\n")
                if int(log.index("end-1c").split(".")[0]) > 250:
                    log.delete("1.0", "101.0")
                log.see("end")
                log.config(state="disabled")
            else:
                job = jobs.pop(name, None)
                if name in ("hardware", "downloads"):
                    refresh_setup()
                final = read_campaign_status(STATUS_PATH) if name == "campaign" else {}
                result = final.get("status") if job and final.get("pid") == job[0].pid else None
                if name == "campaign" and item == 3:
                    activity_status.set("Campaign has PRST errors. Resume the batch to retry.")
                elif item == 0 and result == "paused":
                    activity_status.set("Campaign paused and saved. Use Resume Paused Batch.")
                elif item == 0 and result == "stopped":
                    activity_status.set("Sieve stopped. Run the preset again to restart the scan.")
                elif item == 0 and name == "campaign" and job and job[1].is_file() and result is None:
                    activity_status.set("Campaign stopped.")
                else:
                    activity_status.set(f"{names[name]} " + ("finished." if item == 0 else
                                        f"exited with code {item}. See the activity log."))
                    if item != 0 and name != "campaign" and not closing:
                        status.set(f"{names[name]} could not open. Exit code {item}.")
        if closing and not jobs:
            if setup_timer is not None:
                root.after_cancel(setup_timer)
            root.destroy()
            return
        if time.monotonic() >= next_live_poll:
            refresh_campaign()
            next_live_poll = time.monotonic() + 0.35
        else:
            sync_controls()
        root.after(100, poll_jobs)

    root.protocol("WM_DELETE_WINDOW", close_launcher)
    poll_setup()
    root.after(100, poll_jobs)
    try:
        root.mainloop()
    finally:
        if windows_job is not None:
            windows_job.close()
        control.cleanup()


def main(argv: list[str] | None = None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        _launch_launcher_gui()
        return

    cmd = args[0].lower()
    rest = args[1:]
    if cmd in ("--hw", "hw", "profiler"):
        _launch_setup_window(rest)
    elif cmd == "--setup":
        _launch_setup_window(rest, downloads=True)
    elif cmd in ("--lab", "lab", "web"):
        _launch_lab_web(rest)
    elif cmd in ("--orchestrator", "orchestrator", "run"):
        _launch_orchestrator(rest)
    elif cmd in ("--exact-check", "exact-check"):
        _launch_orchestrator(["--preset", "exact-check"])
    elif cmd in ("--version", "-v"):
        mode = "compiled" if is_compiled_binary() else "Python source"
        print(f"TwinPrimeSuite v{VERSION} ({mode}) | Workspace: {get_workspace_dir()}")
    else:
        print(
            "Usage: python twin_prime_suite.py [--hw | --setup | --lab [args] | --orchestrator [args] | --exact-check | --version]",
            file=sys.stderr,
        )
        sys.exit(2)


if __name__ == "__main__":
    main()

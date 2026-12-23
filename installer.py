from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
import tkinter as tk
from tkinter import ttk, messagebox

import requests


# ============================================================
# CONFIGURATION
# ============================================================

APP_NAME = "Rayan Linux USB Installer"

GITHUB_OWNER = "windows10do"
GITHUB_REPO = "rayan-linux"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
USER_AGENT = "RayanLinuxUSB/1.0"

APP_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "RayanLinuxUSB"
IMAGE_DIR = APP_DATA / "images"
IMAGE_DIR.mkdir(parents=True, exist_ok=True)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def resource_path(relative: str) -> Path:
    """Resolve a file bundled by PyInstaller or stored beside this source."""
    if getattr(sys, "frozen", False):
        base = Path(sys._MEIPASS)
    else:
        base = Path(__file__).resolve().parent
    return base / relative


FLINT_EXE = resource_path("vendor/flint.exe")
ICON_FILE = resource_path("icon.ico")


# ============================================================
# GENERAL HELPERS
# ============================================================

def format_size(value: int | float) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} PB"


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", value)


def github_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    })
    return session


def github_get_all(endpoint: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    page = 1

    with github_session() as session:
        while True:
            response = session.get(
                f"{GITHUB_API}/{endpoint}",
                params={"per_page": 100, "page": page},
                timeout=(15, 60),
            )
            response.raise_for_status()
            data = response.json()

            if not isinstance(data, list):
                raise RuntimeError(f"Unexpected GitHub response for {endpoint}.")

            results.extend(data)
            if len(data) < 100:
                break
            page += 1

    return results


def discover_releases() -> list[dict[str, Any]]:
    tags = github_get_all("tags")
    releases = github_get_all("releases")
    entries: dict[str, dict[str, Any]] = {}

    for tag in tags:
        name = tag.get("name")
        if name:
            entries[name] = {
                "tag": name,
                "release": None,
                "asset": None,
                "date": "",
            }

    for release in releases:
        tag_name = release.get("tag_name")
        if not tag_name:
            continue

        entry = entries.setdefault(tag_name, {
            "tag": tag_name,
            "release": None,
            "asset": None,
            "date": "",
        })
        entry["release"] = release
        entry["date"] = release.get("published_at") or ""

        for asset in release.get("assets", []):
            if asset.get("name") == "rayan-linux.img":
                entry["asset"] = asset
                break

    return sorted(
        entries.values(),
        key=lambda item: (item["date"], item["tag"]),
        reverse=True,
    )


def download_image(
    asset: dict[str, Any],
    destination: Path,
    report_progress,
) -> str:
    url = asset.get("browser_download_url")
    if not url:
        raise RuntimeError("GitHub did not provide a download URL.")

    temporary = destination.with_name(destination.name + ".part")
    digest = hashlib.sha256()
    received = 0

    with requests.get(
        url,
        stream=True,
        timeout=(20, 120),
        headers={"User-Agent": USER_AGENT},
    ) as response:
        response.raise_for_status()
        total = int(response.headers.get("Content-Length", 0))

        try:
            with temporary.open("wb") as output:
                for chunk in response.iter_content(chunk_size=4 * 1024 * 1024):
                    if not chunk:
                        continue
                    output.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
                    percentage = received * 100 / total if total else 0
                    report_progress(percentage, received, total)

            actual_hash = digest.hexdigest()
            expected = asset.get("digest")

            if expected and expected.startswith("sha256:"):
                expected = expected.split(":", 1)[1]
                if actual_hash.lower() != expected.lower():
                    raise RuntimeError(
                        "The downloaded image failed GitHub SHA-256 verification."
                    )

            os.replace(temporary, destination)
            return actual_hash

        except Exception:
            temporary.unlink(missing_ok=True)
            raise


# ============================================================
# FLINT CLI
# ============================================================

def flint_command(
    arguments: list[str],
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    if not FLINT_EXE.is_file():
        raise FileNotFoundError(f"Flint executable not found:\n{FLINT_EXE}")

    return subprocess.run(
        [str(FLINT_EXE), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def discover_drives() -> list[dict[str, Any]]:
    result = flint_command(["list", "--json"])
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip()
            or result.stdout.strip()
            or f"Flint list failed: {result.returncode}"
        )

    records: list[dict[str, Any]] = []

    # Flint's --json output is NDJSON. The drive-list record contains
    # {"type":"drives","drives":[...]}.
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("type") == "drives":
            records = item.get("drives", [])
            break

    drives = []
    for item in records:
        serial = str(item.get("serial") or "").strip()
        path = str(item.get("path") or "").strip()
        if not serial or not path:
            continue

        drives.append({
            "name": str(item.get("name") or "Unknown USB drive"),
            "serial": serial,
            "path": path,
            "size_bytes": int(item.get("size_bytes") or 0),
            "letters": item.get("letters") or [],
            "index": item.get("index"),
        })

    return drives


# ============================================================
# APPLICATION
# ============================================================

class RayanInstaller:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_NAME)
        self.root.geometry("850x730")
        self.root.minsize(720, 620)

        # The same icon.ico is also passed to PyInstaller with --icon.
        if ICON_FILE.is_file():
            try:
                self.root.iconbitmap(default=str(ICON_FILE))
            except tk.TclError as error:
                print(f"Could not set window icon: {error}", file=sys.stderr)

        self.events: queue.Queue = queue.Queue()
        self.releases: list[dict[str, Any]] = []
        self.selected_release: dict[str, Any] | None = None
        self.image_path: Path | None = None
        self.image_hash: str | None = None
        self.drives: list[dict[str, Any]] = []
        self.selected_drive: dict[str, Any] | None = None

        self.busy = False
        self.flash_running = False

        self.create_style()
        self.create_ui()

        self.root.after(100, self.process_events)
        self.root.after(250, self.refresh_releases)
        self.root.after(500, self.refresh_drives)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    # --------------------------------------------------------
    # STYLE AND UI
    # --------------------------------------------------------

    def create_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            style.theme_use("clam")

        style.configure("MainTitle.TLabel", font=("Segoe UI", 22, "bold"))
        style.configure("Install.TButton", font=("Segoe UI", 12, "bold"), padding=12)
        style.configure("TButton", padding=7)

    def create_ui(self) -> None:
        main = ttk.Frame(self.root, padding=16)
        main.pack(fill="both", expand=True)

        ttk.Label(main, text="Rayan Linux", style="MainTitle.TLabel").pack(anchor="w")
        ttk.Label(main, text="USB Installation Utility").pack(anchor="w", pady=(0, 10))
        ttk.Separator(main).pack(fill="x", pady=6)

        # GitHub releases and tags
        release_frame = ttk.LabelFrame(main, text="GitHub Releases", padding=9)
        release_frame.pack(fill="both", expand=True, pady=6)

        self.release_tree = ttk.Treeview(
            release_frame,
            columns=("version", "image", "size", "date"),
            show="headings",
            height=8,
            selectmode="browse",
        )

        for column, heading, width in (
            ("version", "Version / Tag", 170),
            ("image", "Asset", 190),
            ("size", "Size", 100),
            ("date", "Published", 130),
        ):
            self.release_tree.heading(column, text=heading)
            self.release_tree.column(column, width=width)

        self.release_tree.pack(fill="both", expand=True)
        self.release_tree.bind("<<TreeviewSelect>>", self.release_selected)

        release_buttons = ttk.Frame(release_frame)
        release_buttons.pack(fill="x", pady=(8, 0))

        self.releases_button = ttk.Button(
            release_buttons, text="Releases", command=self.refresh_releases
        )
        self.releases_button.pack(side="left")

        self.download_button = ttk.Button(
            release_buttons,
            text="Download selected image",
            command=self.download_selected,
            state="disabled",
        )
        self.download_button.pack(side="right")

        self.version_label = ttk.Label(
            main,
            text="Install RayanLinux to USB: No image selected",
            font=("Segoe UI", 11, "bold"),
        )
        self.version_label.pack(anchor="w", pady=8)

        # USB target list
        drive_frame = ttk.LabelFrame(main, text="USB hard disks", padding=9)
        drive_frame.pack(fill="x", pady=6)

        self.drive_tree = ttk.Treeview(
            drive_frame,
            columns=("name", "capacity", "serial", "volumes"),
            show="headings",
            height=4,
            selectmode="browse",
        )

        for column, heading, width in (
            ("name", "Device", 200),
            ("capacity", "Capacity", 100),
            ("serial", "Serial", 210),
            ("volumes", "Volumes", 100),
        ):
            self.drive_tree.heading(column, text=heading)
            self.drive_tree.column(column, width=width)

        self.drive_tree.pack(fill="x")
        self.drive_tree.bind("<<TreeviewSelect>>", self.drive_selected)

        self.refresh_drive_button = ttk.Button(
            drive_frame,
            text="Refresh USB devices",
            command=self.refresh_drives,
        )
        self.refresh_drive_button.pack(anchor="w", pady=(8, 0))

        # Raw image mode deliberately preserves the image's own layout.
        config = ttk.LabelFrame(main, text="Writing configuration", padding=9)
        config.pack(fill="x", pady=6)

        ttk.Label(config, text="Write mode: RAW / DD").pack(anchor="w")
        ttk.Label(config, text="Partition table: Preserved from image").pack(anchor="w")
        ttk.Label(config, text="Filesystem: Preserved from image").pack(anchor="w")
        ttk.Label(config, text="Read-back verification: Enabled").pack(anchor="w")

        self.install_button = ttk.Button(
            main,
            text="Install RayanLinux to USB",
            style="Install.TButton",
            command=self.install_to_usb,
            state="disabled",
        )
        self.install_button.pack(fill="x", pady=(10, 7))

        self.progress = ttk.Progressbar(main, maximum=100, mode="determinate")
        self.progress.pack(fill="x", pady=4)

        self.status_label = ttk.Label(main, text="Ready")
        self.status_label.pack(anchor="w")

        log_frame = ttk.LabelFrame(main, text="Installation log", padding=6)
        log_frame.pack(fill="both", expand=True, pady=6)

        self.log = tk.Text(
            log_frame,
            height=6,
            wrap="word",
            font=("Consolas", 9),
            state="disabled",
        )
        scrollbar = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    # --------------------------------------------------------
    # EVENT QUEUE AND UI HELPERS
    # --------------------------------------------------------

    def post(self, name: str, *args: Any) -> None:
        self.events.put((name, args))

    def process_events(self) -> None:
        try:
            while True:
                name, args = self.events.get_nowait()
                handler = getattr(self, "on_" + name, None)
                if handler:
                    handler(*args)
        except queue.Empty:
            pass

        if self.root.winfo_exists():
            self.root.after(100, self.process_events)

    def log_message(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"[{timestamp}] {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_status(self, message: str) -> None:
        self.status_label.configure(text=message)

    def set_busy(self, value: bool) -> None:
        self.busy = value
        state = "disabled" if value else "normal"
        self.releases_button.configure(state=state)
        self.refresh_drive_button.configure(state=state)
        self.update_install_button()

    def update_install_button(self) -> None:
        ready = (
            not self.busy
            and not self.flash_running
            and self.image_path is not None
            and self.image_path.is_file()
            and self.selected_drive is not None
        )
        self.install_button.configure(state="normal" if ready else "disabled")

    # --------------------------------------------------------
    # RELEASE DISCOVERY
    # --------------------------------------------------------

    def refresh_releases(self) -> None:
        if self.busy:
            return

        self.set_busy(True)
        self.release_tree.delete(*self.release_tree.get_children())
        self.set_status("Checking GitHub tags and releases...")
        self.log_message(f"Checking {GITHUB_OWNER}/{GITHUB_REPO}")

        def worker() -> None:
            try:
                self.post("releases_loaded", discover_releases())
            except Exception as error:
                self.post("releases_failed", str(error))

        threading.Thread(target=worker, daemon=True).start()

    def on_releases_loaded(self, releases: list[dict[str, Any]]) -> None:
        self.releases = releases
        self.release_tree.delete(*self.release_tree.get_children())

        for index, entry in enumerate(releases):
            asset = entry.get("asset")
            asset_name = "rayan-linux.img" if asset else "No image asset"
            size = format_size(asset.get("size", 0)) if asset else "-"
            date = (entry.get("date") or "")[:10] or "-"

            self.release_tree.insert(
                "",
                "end",
                iid=str(index),
                values=(entry["tag"], asset_name, size, date),
            )

        self.set_busy(False)
        self.set_status(f"Found {len(releases)} tags/releases.")
        self.log_message(f"Release scan finished: {len(releases)} entries.")

    def on_releases_failed(self, error: str) -> None:
        self.set_busy(False)
        self.set_status("GitHub request failed.")
        self.log_message(error)
        messagebox.showerror("GitHub error", error, parent=self.root)

    def release_selected(self, _event=None) -> None:
        selection = self.release_tree.selection()
        self.selected_release = None
        self.image_path = None
        self.image_hash = None

        if not selection:
            self.download_button.configure(state="disabled")
            self.version_label.configure(
                text="Install RayanLinux to USB: No image selected"
            )
            self.update_install_button()
            return

        entry = self.releases[int(selection[0])]
        self.selected_release = entry

        if entry.get("asset"):
            self.download_button.configure(state="normal")
            self.version_label.configure(
                text=f"Install RayanLinux to USB: {entry['tag']}"
            )
            self.log_message(f"Selected version: {entry['tag']}")
        else:
            self.download_button.configure(state="disabled")
            self.version_label.configure(
                text=f"{entry['tag']} — no rayan-linux.img asset"
            )

        self.update_install_button()

    # --------------------------------------------------------
    # IMAGE DOWNLOAD
    # --------------------------------------------------------

    def download_selected(self) -> None:
        if self.busy or not self.selected_release:
            return

        entry = self.selected_release
        asset = entry.get("asset")
        if not asset:
            return

        tag = entry["tag"]
        folder = IMAGE_DIR / safe_name(tag)
        folder.mkdir(parents=True, exist_ok=True)
        destination = folder / "rayan-linux.img"

        self.set_busy(True)
        self.progress.configure(value=0)
        self.set_status(f"Downloading {tag}...")
        self.log_message(f"Downloading {tag}/rayan-linux.img")

        def worker() -> None:
            try:
                def report(pct, received, total):
                    self.post("download_progress", pct, received, total)

                digest = download_image(asset, destination, report)
                self.post("download_completed", destination, digest, tag)
            except Exception as error:
                self.post("download_failed", str(error))

        threading.Thread(target=worker, daemon=True).start()

    def on_download_progress(self, percentage, received, total) -> None:
        self.progress.configure(value=max(0, min(100, percentage)))
        if total:
            self.set_status(
                f"Downloading: {percentage:.1f}% "
                f"({format_size(received)} / {format_size(total)})"
            )
        else:
            self.set_status(f"Downloaded {format_size(received)}")

    def on_download_completed(self, path: Path, digest: str, tag: str) -> None:
        self.image_path = path
        self.image_hash = digest
        self.progress.configure(value=100)
        self.set_busy(False)
        self.version_label.configure(text=f"Install RayanLinux to USB: {tag}")
        self.set_status("Image downloaded successfully.")
        self.log_message(f"Saved image: {path}")
        self.log_message(f"SHA-256: {digest}")
        self.update_install_button()
        messagebox.showinfo(
            "Download complete",
            f"Rayan Linux {tag} is ready.",
            parent=self.root,
        )

    def on_download_failed(self, error: str) -> None:
        self.set_busy(False)
        self.set_status("Download failed.")
        self.log_message(error)
        messagebox.showerror("Download failed", error, parent=self.root)

    # --------------------------------------------------------
    # USB DRIVE DISCOVERY
    # --------------------------------------------------------

    def refresh_drives(self) -> None:
        self.selected_drive = None
        self.drive_tree.delete(*self.drive_tree.get_children())
        self.update_install_button()
        self.set_status("Detecting USB devices...")

        def worker() -> None:
            try:
                self.post("drives_loaded", discover_drives())
            except Exception as error:
                self.post("drives_failed", str(error))

        threading.Thread(target=worker, daemon=True).start()

    def on_drives_loaded(self, drives: list[dict[str, Any]]) -> None:
        self.drives = drives
        self.drive_tree.delete(*self.drive_tree.get_children())

        for index, drive in enumerate(drives):
            self.drive_tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    drive["name"],
                    format_size(drive["size_bytes"]),
                    drive["serial"],
                    ", ".join(drive["letters"]) or "-",
                ),
            )

        self.set_status(f"Detected {len(drives)} drive(s).")
        self.log_message(f"Drive scan finished: {len(drives)} detected.")
        self.update_install_button()

    def on_drives_failed(self, error: str) -> None:
        self.set_status("Drive detection failed.")
        self.log_message(error)
        messagebox.showerror("Flint drive detection error", error, parent=self.root)

    def drive_selected(self, _event=None) -> None:
        selection = self.drive_tree.selection()
        self.selected_drive = (
            self.drives[int(selection[0])] if selection else None
        )

        if self.selected_drive:
            self.log_message(
                "Selected drive: " + self.selected_drive["serial"]
            )

        self.update_install_button()

    # --------------------------------------------------------
    # RAW IMAGE INSTALLATION
    # --------------------------------------------------------

    def install_to_usb(self) -> None:
        if self.busy or self.flash_running:
            return

        if not self.image_path or not self.image_path.is_file():
            messagebox.showwarning(
                "Image missing",
                "Download a Rayan Linux image first.",
                parent=self.root,
            )
            return

        if not self.selected_drive:
            messagebox.showwarning(
                "No USB selected",
                "Select a USB drive first.",
                parent=self.root,
            )
            return

        drive = dict(self.selected_drive)
        image = self.image_path
        image_size = image.stat().st_size

        if drive["size_bytes"] <= 0:
            messagebox.showerror(
                "Unknown drive capacity",
                "Flint did not report a valid drive capacity.",
                parent=self.root,
            )
            return

        if image_size > drive["size_bytes"]:
            messagebox.showerror(
                "USB too small",
                "The selected drive is smaller than the image.",
                parent=self.root,
            )
            return

        confirmation = messagebox.askyesno(
            "Confirm USB erase",
            (
                "RAW imaging permanently erases the selected drive.\n\n"
                f"Device: {drive['name']}\n"
                f"Physical path: {drive['path']}\n"
                f"Capacity: {format_size(drive['size_bytes'])}\n"
                f"Serial: {drive['serial']}\n\n"
                "The image's own MBR, partition table, filesystems and "
                "boot files will be written as-is.\n\n"
                "This cannot be undone. Continue?"
            ),
            icon="warning",
            parent=self.root,
        )

        if not confirmation:
            return

        self.flash_running = True
        self.set_busy(True)
        self.progress.configure(value=0)
        self.set_status("Rechecking selected drive...")
        self.log_message("Preparing raw image installation.")

        image_path = str(image)

        def worker() -> None:
            process = None
            try:
                # Re-read the live device list immediately before writing.
                current_drives = discover_drives()
                current = next(
                    (
                        item for item in current_drives
                        if item["serial"] == drive["serial"]
                        and item["path"] == drive["path"]
                    ),
                    None,
                )

                if current is None:
                    raise RuntimeError(
                        "The selected drive is no longer detected with "
                        "the same serial and physical path."
                    )

                if current["size_bytes"] < image_size:
                    raise RuntimeError("The selected drive is now too small.")

                self.post("flash_started", drive["serial"])

                # Flint accepts a serial, drive letter, or physical path.
                # --confirm must be the exact serial from `flint list`.
                # --yes permits non-interactive CLI operation.
                arguments = [
                    "flash",
                    "--image", image_path,
                    "--drive", drive["path"],
                    "--confirm", drive["serial"],
                    "--yes",
                    "--verify",
                    "--json",
                ]

                process = subprocess.Popen(
                    [str(FLINT_EXE), *arguments],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=CREATE_NO_WINDOW,
                )

                def read_stdout() -> None:
                    assert process is not None and process.stdout is not None
                    for line in process.stdout:
                        self.post("flint_stdout", line.rstrip())

                def read_stderr() -> None:
                    assert process is not None and process.stderr is not None
                    for line in process.stderr:
                        self.post("flint_stderr", line.rstrip())

                stdout_thread = threading.Thread(target=read_stdout, daemon=True)
                stderr_thread = threading.Thread(target=read_stderr, daemon=True)
                stdout_thread.start()
                stderr_thread.start()

                return_code = process.wait()
                stdout_thread.join()
                stderr_thread.join()
                self.post("flash_completed", return_code)

            except Exception as error:
                if process is not None and process.poll() is None:
                    process.terminate()
                self.post("flash_failed", str(error))

        threading.Thread(target=worker, daemon=True).start()

    def on_flash_started(self, serial: str) -> None:
        self.set_status("Writing and verifying image...")
        self.log_message(f"Flint started for serial {serial}.")

    def on_flint_stdout(self, line: str) -> None:
        if not line:
            return

        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self.log_message(line)
            return

        if event.get("type") == "progress":
            percentage = float(event.get("pct", 0))
            self.progress.configure(value=max(0, min(100, percentage)))
            self.set_status(f"Flint: {percentage:.1f}%")
        elif event.get("type") == "result":
            self.log_message(
                "Flint result: "
                + str(event.get("status"))
                + " — "
                + str(event.get("message"))
            )
        else:
            self.log_message(json.dumps(event, ensure_ascii=False))

    def on_flint_stderr(self, line: str) -> None:
        if not line:
            return

        match = re.search(r"FLINT\s+([\d.]+)", line)
        if match:
            percentage = float(match.group(1))
            self.progress.configure(value=max(0, min(100, percentage)))
            self.set_status(f"Writing / verifying: {percentage:.1f}%")

        self.log_message(line)

    def on_flash_completed(self, return_code: int) -> None:
        self.flash_running = False
        self.set_busy(False)

        if return_code == 0:
            self.progress.configure(value=100)
            self.set_status("Rayan Linux installed and verified.")
            self.log_message("Flint completed successfully.")
            messagebox.showinfo(
                "Installation complete",
                "Rayan Linux was written and verified.",
                parent=self.root,
            )
        else:
            self.set_status(f"Installation failed: exit code {return_code}")
            self.log_message(f"Flint exit code: {return_code}")
            messagebox.showerror(
                "Installation failed",
                f"Flint returned exit code {return_code}.\n\n"
                "Check the installation log for details.",
                parent=self.root,
            )

        self.refresh_drives()

    def on_flash_failed(self, error: str) -> None:
        self.flash_running = False
        self.set_busy(False)
        self.set_status("Installation failed.")
        self.log_message(error)
        messagebox.showerror("Installation error", error, parent=self.root)
        self.refresh_drives()

    # --------------------------------------------------------
    # WINDOW CLOSE
    # --------------------------------------------------------

    def close(self) -> None:
        if self.flash_running:
            messagebox.showwarning(
                "Installation in progress",
                "Wait for the disk-writing operation to finish before closing.",
                parent=self.root,
            )
            return
        self.root.destroy()


# ============================================================
# ENTRY POINT
# ============================================================

def main() -> None:
    if not FLINT_EXE.is_file():
        root = tk.Tk()
        if ICON_FILE.is_file():
            try:
                root.iconbitmap(default=str(ICON_FILE))
            except tk.TclError:
                pass
        root.withdraw()
        messagebox.showerror(
            "Flint missing",
            "Flint executable was not found:\n\n"
            f"{FLINT_EXE}\n\n"
            "Place flint.exe inside the vendor directory.",
        )
        root.destroy()
        return

    root = tk.Tk()
    RayanInstaller(root)
    root.mainloop()


if __name__ == "__main__":
    main()

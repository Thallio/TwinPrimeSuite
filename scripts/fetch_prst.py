"""Optional helper to download and SHA-256 verify official PRST releases from patnashev/prst.

PRST is external third-party software (by Pavel Atnashev, using George Woltman's GWnum) and is
NOT bundled with this repository. This script asks for explicit user consent before contacting
GitHub or downloading any binary, and enforces SHA-256 verification before extraction.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

PRST_RELEASES_API = "https://api.github.com/repos/patnashev/prst/releases"
PRST_RELEASES_PAGE = "https://github.com/patnashev/prst/releases/tag/v14.0"
DEFAULT_ASSET = "prst-14.0-win64.7z"
DEFAULT_SHA256 = "efe94279667e3b10c2c4b55b65b2233f23b688a7debf301253d65cddc30d33a6"
USER_AGENT = "TwinPrimeSuite-PRST-Helper/0.9.0"


def repo_root() -> Path:
    here = Path(__file__).resolve().parent
    return here.parent if here.name == "scripts" else here


def parse_release_asset(release_json: dict, asset_name: str) -> dict:
    """Extract download URL, size, and official SHA-256 digest from GitHub release metadata."""
    tag = str(release_json.get("tag_name", "unknown"))
    assets = release_json.get("assets", [])
    if not isinstance(assets, list):
        raise ValueError("Invalid GitHub release payload: missing assets list.")

    for asset in assets:
        if asset.get("name") == asset_name:
            digest_raw = str(asset.get("digest") or "").strip()
            sha256_hex = ""
            if digest_raw.lower().startswith("sha256:"):
                sha256_hex = digest_raw.split(":", 1)[1].strip().lower()
            return {
                "tag": tag,
                "name": asset_name,
                "url": str(asset.get("browser_download_url", "")),
                "size": int(asset.get("size", 0)),
                "sha256": sha256_hex,
            }

    available = [str(a.get("name", "")) for a in assets]
    raise ValueError(f"Asset '{asset_name}' not found in release {tag}. Available: {available}")


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def verify_sha256(file_path: Path, expected_sha256: str) -> tuple[bool, str]:
    actual = compute_sha256(file_path)
    return actual == expected_sha256.strip().lower(), actual


def find_7z_executable() -> str | None:
    for name in ("7z", "7za", "7zz"):
        found = shutil.which(name)
        if found:
            return found
    for win_path in (
        Path(r"C:\Program Files\7-Zip\7z.exe"),
        Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
    ):
        if win_path.exists():
            return str(win_path)
    return None


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="Download & SHA-256 verify official PRST release (with consent).")
    parser.add_argument("--tag", default="v14.0", help="Official patnashev/prst release tag (default: v14.0)")
    parser.add_argument("--asset", default=DEFAULT_ASSET, help=f"Release archive name (default: {DEFAULT_ASSET})")
    parser.add_argument("--expected-sha256", default="", help="Optional manual SHA-256 override to verify against")
    parser.add_argument("--dest", default="", help="Extraction directory (default: <workspace>/prst-14.0-win64)")
    parser.add_argument("--yes", action="store_true", help="Non-interactive consent confirmation")
    args = parser.parse_args(argv)
    if Path(args.asset).name != args.asset or not args.asset.endswith(".7z"):
        parser.error("--asset must be a .7z file name.")

    root = repo_root()
    dest_dir = Path(args.dest) if args.dest else (root / Path(args.asset).stem)

    print("=================================================================")
    print(" Official PRST Download & SHA-256 Verification Helper")
    print("=================================================================")
    print(f"Official source: {PRST_RELEASES_PAGE}")
    print(f"Requested tag:   {args.tag}")
    print(f"Requested file:  {args.asset}")
    print(f"Target folder:   {dest_dir}")
    print("\nPRST is by Pavel Atnashev and uses George Woltman's GWnum library.")
    print("This script only downloads directly from official GitHub Releases.\n")

    if not args.yes:
        ans = input("Contact GitHub Releases API to inspect metadata and checksum? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            print("Aborted by user.")
            sys.exit(0)

    api_url = f"{PRST_RELEASES_API}/tags/{args.tag}" if args.tag != "latest" else f"{PRST_RELEASES_API}/latest"
    req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        rel_json = json.loads(resp.read().decode("utf-8"))

    info = parse_release_asset(rel_json, args.asset)
    expected_sha = args.expected_sha256.strip().lower() or (
        DEFAULT_SHA256 if info["tag"] == "v14.0" and args.asset == DEFAULT_ASSET else info["sha256"]
    )
    url = urllib.parse.urlsplit(info["url"])
    if url.scheme != "https" or url.netloc != "github.com" or not url.path.startswith(
        "/patnashev/prst/releases/download/"
    ):
        parser.exit(1, "The release did not provide an official PRST download URL.\n")

    print(f"\nRelease tag:     {info['tag']}")
    print(f"Download URL:    {info['url']}")
    print(f"Archive size:    {info['size']:,} bytes")
    print(f"Official SHA256: {expected_sha or '(not provided by API — supply --expected-sha256)'}")

    if len(expected_sha) != 64 or any(c not in "0123456789abcdef" for c in expected_sha):
        print(
            "\n[ERROR] No SHA-256 checksum available to verify this download.\n"
            f"Check {PRST_RELEASES_PAGE} and pass --expected-sha256 <hex>.",
            file=sys.stderr,
        )
        sys.exit(1)

    if not args.yes:
        ans = input("\nProceed with download and SHA-256 verification? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            print("Aborted by user.")
            sys.exit(0)

    dl_dir = root / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    archive_path = dl_dir / info["name"]

    print(f"\nDownloading {info['name']} ...")
    dl_req = urllib.request.Request(info["url"], headers={"User-Agent": USER_AGENT})
    with tempfile.TemporaryDirectory(dir=dl_dir) as temporary:
        pending_archive = Path(temporary) / info["name"]
        with urllib.request.urlopen(dl_req, timeout=120) as resp, pending_archive.open("wb") as out:
            shutil.copyfileobj(resp, out)
        ok, actual_sha = verify_sha256(pending_archive, expected_sha)
        print(f"Computed SHA256: {actual_sha}")
        if not ok:
            parser.exit(1, "[FAIL] SHA-256 mismatch. The download was discarded.\n")
        pending_archive.replace(archive_path)

    print("[PASS] SHA-256 verified successfully!")

    seven_zip = find_7z_executable()
    if seven_zip and not dest_dir.exists():
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        print(f"Extracting via {seven_zip} -> {dest_dir} ...")
        with tempfile.TemporaryDirectory(dir=dest_dir.parent) as temporary:
            extracted = Path(temporary) / "prst"
            res = subprocess.run([seven_zip, "x", "-y", f"-o{extracted}", str(archive_path)],
                                 capture_output=True, text=True)
            if res.returncode:
                parser.exit(1, f"7-Zip extraction failed. Verified archive: {archive_path}\n{res.stderr}\n")
            if args.asset == DEFAULT_ASSET:
                nested = list(extracted.iterdir())
                if len(nested) == 1 and nested[0].is_dir():
                    extracted = nested[0]
                if not all((extracted / name).is_file() for name in ("PRST.exe", "libgmp-gw1.dll")):
                    parser.exit(1, f"Unexpected PRST archive layout. Verified archive: {archive_path}\n")
            # Rename on the same drive. An existing Windows directory is never overwritten.
            extracted.rename(dest_dir)
        print(f"[DONE] Extracted to {dest_dir}.")
    else:
        print(
            "\n[INFO] Automatic extraction needs 7-Zip and a new destination folder.\n"
            f"Verified archive is saved at: {archive_path}\n"
            f"Extract it manually into: {dest_dir}\n"
            f"Then select PRST.exe in twin_prime_hw_ui.py."
        )


if __name__ == "__main__":
    main()

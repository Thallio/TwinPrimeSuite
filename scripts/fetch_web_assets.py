"""Download pinned KaTeX (+ fonts + MIT LICENSE) and Plotly.js (+ MIT LICENSE) for 100% offline Web Lab."""
from __future__ import annotations

import io
import json
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

KATEX_VERSION = "0.16.11"
PLOTLY_VERSION = "2.35.2"
USER_AGENT = "TwinPrimeSuite-AssetFetcher/0.9.0"
KATEX_TGZ_URL = f"https://registry.npmjs.org/katex/-/katex-{KATEX_VERSION}.tgz"
PLOTLY_JS_URL = f"https://cdn.plot.ly/plotly-{PLOTLY_VERSION}.min.js"
ASSET_MANIFEST = {
    "katex": {"version": KATEX_VERSION, "license": "MIT", "fonts_license": "OFL-1.1", "source": KATEX_TGZ_URL},
    "plotly": {"version": PLOTLY_VERSION, "license": "MIT", "source": PLOTLY_JS_URL},
}



def repo_root() -> Path:
    here = Path(__file__).resolve().parent
    return here.parent if here.name == "scripts" else here


def _download_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def fetch_katex(dest_katex: Path):
    dest_katex.mkdir(parents=True, exist_ok=True)
    fonts_dir = dest_katex / "fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)

    print(f"[ASSETS] Downloading KaTeX v{KATEX_VERSION} package (MIT) ...")
    tgz_bytes = _download_bytes(KATEX_TGZ_URL)

    extracted = 0
    with tarfile.open(fileobj=io.BytesIO(tgz_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name
            if name == "package/dist/katex.min.js":
                (dest_katex / "katex.min.js").write_bytes(tf.extractfile(member).read())
                extracted += 1
            elif name == "package/dist/katex.min.css":
                (dest_katex / "katex.min.css").write_bytes(tf.extractfile(member).read())
                extracted += 1
            elif name == "package/LICENSE":
                (dest_katex / "LICENSE.txt").write_bytes(tf.extractfile(member).read())
                extracted += 1
            elif name.startswith("package/dist/fonts/") and name.endswith(".woff2"):
                fname = Path(name).name
                (fonts_dir / fname).write_bytes(tf.extractfile(member).read())
                extracted += 1

    for req_file in ("katex.min.js", "katex.min.css", "LICENSE.txt"):
        if not (dest_katex / req_file).is_file():
            raise RuntimeError(f"Failed to extract {req_file} from KaTeX archive.")
    if not list(fonts_dir.glob("*.woff2")):
        raise RuntimeError("The KaTeX archive did not contain any WOFF2 fonts.")
    shutil.copyfile(repo_root() / "licenses" / "OFL-1.1.txt", fonts_dir / "OFL-1.1.txt")
    print(f"[ASSETS] Installed KaTeX v{KATEX_VERSION} ({extracted} files including WOFF2 fonts).")


def fetch_plotly(dest_plotly: Path):
    dest_plotly.mkdir(parents=True, exist_ok=True)
    print(f"[ASSETS] Downloading Plotly.js v{PLOTLY_VERSION} (MIT) ...")
    js_bytes = _download_bytes(PLOTLY_JS_URL)
    if len(js_bytes) < 500_000:
        raise RuntimeError("Downloaded Plotly bundle appears truncated.")
    (dest_plotly / "plotly.min.js").write_bytes(js_bytes)

    shutil.copyfile(repo_root() / "licenses" / f"Plotly.js-{PLOTLY_VERSION}-LICENSE.txt", dest_plotly / "LICENSE.txt")
    print(f"[ASSETS] Installed Plotly.js v{PLOTLY_VERSION} ({len(js_bytes):,} bytes + MIT LICENSE).")


def main():
    root = repo_root()
    sys.path.insert(0, str(root))
    from app_paths import try_file_lock

    lock = try_file_lock(root / "logs" / "web_assets.guard")
    if lock is None:
        print("[ASSETS] A download is already running in this workspace.")
        return
    with lock:
        install_assets(root / "assets" / "vendor")


def offline_assets_installed(vendor_dir: Path) -> bool:
    required = {
        "plotly/plotly.min.js": 500_000, "plotly/LICENSE.txt": 1,
        "katex/katex.min.js": 1, "katex/katex.min.css": 1,
        "katex/LICENSE.txt": 1, "katex/fonts/OFL-1.1.txt": 1,
    }
    try:
        current = json.loads((vendor_dir / "manifest.json").read_text(encoding="utf-8"))
        fonts = list((vendor_dir / "katex" / "fonts").glob("*.woff2"))
        return (current == ASSET_MANIFEST
                and all(path.is_file() and path.stat().st_size >= size
                        for name, size in required.items() for path in (vendor_dir / name,))
                and len(fonts) == 20 and all(font.is_file() and font.stat().st_size > 0 for font in fonts))
    except (OSError, ValueError):
        return False


def install_assets(vendor_dir: Path):
    if offline_assets_installed(vendor_dir):
        print(f"[ASSETS] The pinned offline vendor bundle is already installed at {vendor_dir}.")
        return

    vendor_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".fetch-", dir=vendor_dir.parent) as temporary:
        stage = Path(temporary)
        fetch_katex(stage / "katex")
        fetch_plotly(stage / "plotly")
        for file in stage.rglob("*"):
            if file.is_file():
                target = vendor_dir / file.relative_to(stage)
                target.parent.mkdir(parents=True, exist_ok=True)
                file.replace(target)
        pending_manifest = stage / "manifest.json"
        pending_manifest.write_text(json.dumps(ASSET_MANIFEST, indent=2), encoding="utf-8")
        pending_manifest.replace(vendor_dir / "manifest.json")
    print(f"[ASSETS] Offline vendor bundle ready at {vendor_dir}")


if __name__ == "__main__":
    main()

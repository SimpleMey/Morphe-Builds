#!/usr/bin/env python3
"""Upload assets to an existing release without ever losing the published copy.

`gh release upload --clobber` deletes an existing asset before uploading its
replacement. When GitHub's upload endpoint times out mid-way (HTTP 408), the old
file is already gone and the new one never arrives, so the manifest (and VMPro)
point at a file that no longer exists. That happened on 2026-12-22 to the YT Music
Morphe, Reddit, X and RVX App APKs.

Here every file is uploaded under a temporary name first, with retries. Only once
that upload has fully succeeded is the old asset deleted and the new one renamed
into place, so the published file is missing for about a second at most. APKs go
first; the remaining files (manifest.json) are uploaded only when every APK made
it, so the manifest never points at an APK that failed to upload.

Usage: upload_assets.py <tag> <file>...   (needs gh, GH_TOKEN, GITHUB_REPOSITORY)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TMP_PREFIX = "uploading-"  # keeps the .apk extension, so the content type stays right
ATTEMPTS = 4


def gh(*args, check=True):
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=check)


def release_assets(repo: str, tag: str) -> dict:
    out = gh("api", f"repos/{repo}/releases/tags/{tag}").stdout
    return {a["name"]: a for a in (json.loads(out).get("assets") or [])}


def delete_asset(repo: str, asset_id) -> None:
    gh("api", "-X", "DELETE", f"repos/{repo}/releases/assets/{asset_id}", check=False)


def rename_asset(repo: str, asset_id, name: str) -> bool:
    for attempt in range(1, ATTEMPTS + 1):
        r = gh("api", "-X", "PATCH", f"repos/{repo}/releases/assets/{asset_id}",
               "-f", f"name={name}", check=False)
        if r.returncode == 0:
            return True
        print(f"  rename attempt {attempt} for {name} failed: {r.stderr.strip()[:300]}")
        time.sleep(5 * attempt)
    return False


def upload_one(repo: str, tag: str, path: Path, workdir: Path) -> bool:
    name = path.name
    staged = workdir / f"{TMP_PREFIX}{name}"
    shutil.copyfile(path, staged)
    try:
        uploaded = False
        for attempt in range(1, ATTEMPTS + 1):
            # A failed attempt can leave a half-created asset that blocks a re-upload.
            stale = release_assets(repo, tag).get(staged.name)
            if stale:
                delete_asset(repo, stale["id"])
            r = gh("release", "upload", tag, str(staged), check=False)
            if r.returncode == 0:
                uploaded = True
                break
            print(f"  upload attempt {attempt}/{ATTEMPTS} for {name} failed: "
                  f"{r.stderr.strip()[:300]}")
            time.sleep(15 * attempt)
        if not uploaded:
            return False

        current = release_assets(repo, tag)
        new = current.get(staged.name)
        if not new or new.get("state") != "uploaded":
            print(f"  {name}: upload reported success but the asset is not complete")
            return False
        old = current.get(name)
        if old:
            delete_asset(repo, old["id"])
        if not rename_asset(repo, new["id"], name):
            print(f"::error::{name} is uploaded as {staged.name} but could not be renamed")
            return False
        print(f"  ✅ {name}")
        return True
    finally:
        staged.unlink(missing_ok=True)


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    repo = os.environ["GITHUB_REPOSITORY"]
    tag = sys.argv[1]
    files = [Path(p) for p in sys.argv[2:]]

    # Temporary assets left by a cancelled run, and half-finished uploads ("starter" state:
    # listed for signed-in callers but a 404 for downloads, and they block a re-upload of
    # the same name). Only this job uploads to the release, so nothing is in flight here.
    for name, asset in release_assets(repo, tag).items():
        if name.startswith(TMP_PREFIX) or asset.get("state") != "uploaded":
            print(f"  removing stale {name} (state {asset.get('state')})")
            delete_asset(repo, asset["id"])

    apks = [f for f in files if f.suffix.lower() == ".apk"]
    others = [f for f in files if f.suffix.lower() != ".apk"]
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        failed = [f.name for f in apks if not upload_one(repo, tag, f, workdir)]
        if failed:
            print(f"::error::Could not upload {failed}. Not publishing {[f.name for f in others]} "
                  f"so the manifest keeps pointing at files that exist; the next run retries.")
            return 1
        for f in others:
            if not upload_one(repo, tag, f, workdir):
                print(f"::error::Could not upload {f.name}")
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

import json
import logging
import re
import os
import shutil
from sys import exit
from pathlib import Path
from os import getenv
import subprocess
from src import (
    r2,
    utils,
    release,
    downloader
)

def _should_retry_with_older_version(output: str | None) -> bool:
    """Detect common patterns that indicate the chosen app version is not
    actually compatible with the selected patches (fingerprint mismatch, etc.)."""
    if not output:
        return False
    t = output.lower()
    return (
        "failed to match the fingerprint" in t
        or "patch.patchexception" in t
        or ("fingerprint" in t and "failed" in t)
        or "patching aborted" in t
    )

# --- Reseam (git.reseam.app) ------------------------------------------------
# Reseam is a separate patching ecosystem: a native `reseam` CLI applies a signed
# `.reseam` bundle, with its own command, trust model and (pk8/der) signing. Kept
# fully self-contained so it never touches the morphe/revanced code path.

# Official bundle signers, pinned so we only ever apply bundles actually signed by the project.
RESEAM_SIGNER = "556c1b22f4e03398212ba10fe6a31db252df49f599b938d24a9f2b6baec41a1d"  # reseam.app
RVX_SIGNER = "db2e5a51daef4effaae1e8bf487aa7483e56f706f2428f123174f0dea663241e"    # anddea RVX

# Stock package each app's bundle patches.
_RESEAM_PACKAGE = {
    "youtube": "com.google.android.youtube",
    "youtube-music": "com.google.android.apps.youtube.music",
}

# Reseam-family sources: a signed .reseam bundle applied by the reseam CLI. "reseam" is the
# reseam.app project's own bundle (served from its registry). "revanced-anddea" (RVX) migrated
# its Morphe patches to a reseam bundle (engine 1.x, the same line reseam's own engine moved to)
# published directly on its GitHub release. Both re-sign the output with the RVX keystore so
# existing users update in place.
_RESEAM_FAMILY = {
    "reseam": {
        "signer": RESEAM_SIGNER,
        # Bundle resolved from reseam's own registry (api.reseam.app); see _reseam_download.
        "bundle_url": None,
        "names": {"youtube": "yt-reseam", "youtube-music": "ytmusic-reseam"},
        # GmsCore support renames the package (installs alongside the stock app) and signs in
        # through the app.revanced GmsCore the manager already ships.
        "options": {
            "youtube": [
                "--option", "GmsCore support.gmsCoreVendorGroupId=app.revanced",
                "--option", "GmsCore support.packageName=app.reseam.android.youtube",
            ],
        },
    },
    "revanced-anddea": {
        "signer": RVX_SIGNER,
        "bundle_url": "https://github.com/anddea/revanced-patches/releases/latest/download/rvx-patches.reseam",
        "names": {"youtube": "rvx-app-anddea", "youtube-music": "rvx-music-anddea"},
        # GmsCore support is enabled_by_default (packages default to anddea.youtube /
        # anddea.youtube.music, vendor app.revanced), so no GmsCore overrides are needed. These
        # options reproduce the RVX branding the old .mpp build set (launcher name + Revancify Red
        # icon + in-app settings label); the branding/settings patches are enabled_by_default, so
        # the options just customise them.
        "options": {
            "youtube": [
                "--option", "Custom branding for YouTube.customName=RVX App",
                "--option", "Custom branding for YouTube.appIcon=revancify_red",
                "--option", "Settings for YouTube.rvxSettingsLabel=RVX App",
            ],
            "youtube-music": [
                "--option", "Custom branding for YouTube Music.customName=RVX Music",
                "--option", "Custom branding for YouTube Music.appIcon=revancify_red",
                "--option", "Settings for YouTube Music.rvxSettingsLabel=RVX App",
            ],
        },
    },
}


def _reseam_find_cli(files: "list[Path]"):
    for f in files:
        if f.name == "reseam-linux-x64" or (f.name.lower().startswith("reseam") and f.suffix == ""):
            return f
    return None


def _reseam_version_key(v: str) -> tuple:
    import re
    return tuple(int(x) for x in re.findall(r"\d+", v)) or (0,)


def _reseam_supported_versions(cli: "Path", bundle: "Path", package: str) -> "list[str]":
    """Versions the bundle supports for `package`, newest first (reseam bundle list --json).

    Tolerant of the JSON shape across engine versions: a patch's compatible apps have appeared
    under `compatibility.packages`, `apps`, and `packages`, each item being a dict carrying a
    package id (`package`/`name`/`id`) and a `versions` list. When nothing is found, a sample of
    the raw output is logged so the exact current shape is visible in the build log."""
    import json
    try:
        out = subprocess.run(
            [str(cli), "bundle", "list", str(bundle), "--json"],
            capture_output=True, text=True, check=True,
        ).stdout
        data = json.loads(out)
    except Exception as e:
        logging.warning(f"reseam bundle list failed: {e}")
        return []

    versions = set()

    def collect(apps):
        for a in apps or []:
            if not isinstance(a, dict):
                continue
            pkg = a.get("package") or a.get("name") or a.get("id")
            if pkg == package:
                for v in (a.get("versions") or []):
                    if v:
                        versions.add(str(v))

    for patch in (data.get("patches") or []):
        collect((patch.get("compatibility") or {}).get("packages"))
        collect(patch.get("apps"))
        collect(patch.get("packages"))

    if not versions:
        logging.warning(
            f"reseam: parsed no supported versions for {package}; "
            f"bundle list --json sample: {out[:800]}"
        )
    return sorted(versions, key=_reseam_version_key, reverse=True)


def _reseam_prepare_p12() -> "dict":
    """Convert the RVX BKS keystore to a PKCS12 that apksigner can read.

    Reseam's own (ring-based) signer rejects the ReVanced RSA key ("WrongAlgorithm"),
    so instead of signing inside reseam we let reseam self-sign, then re-sign the
    output with the RVX key via apksigner (exactly like the anddea RVX builds). This
    is mandatory with no fallback: every YT Reseam build must carry the one fixed RVX
    signature so users update in place, so if the key is missing or unconvertible we
    raise and the build fails rather than shipping a differently-signed APK."""
    ks = getenv("RVX_KEYSTORE_PATH")
    if not ks or not Path(ks).exists():
        raise RuntimeError(
            "reseam signing: RVX keystore not available (set RVX_KEYSTORE_BASE64 / "
            "RVX_KEYSTORE_PATH). Refusing to build without the fixed signing key."
        )
    pwd = getenv("RVX_KEYSTORE_PASSWORD", "")
    alias = getenv("RVX_KEY_ALIAS", "")
    keypass = getenv("RVX_KEY_PASSWORD", "") or pwd

    bcprov = Path("bcprov.jar")
    if not bcprov.exists():
        downloader.download_resource(
            "https://repo1.maven.org/maven2/org/bouncycastle/bcprov-jdk18on/1.78.1/bcprov-jdk18on-1.78.1.jar",
            "bcprov.jar",
        )
    p12 = Path("rvx.p12")
    p12.unlink(missing_ok=True)
    # BKS -> PKCS12 (keytool needs the BouncyCastle provider to read BKS; apksigner reads
    # PKCS12 natively). No try/except: any failure propagates and fails the build.
    subprocess.run([
        "keytool", "-importkeystore", "-noprompt",
        "-srckeystore", ks, "-srcstoretype", "BKS",
        "-srcstorepass", pwd, "-srcalias", alias, "-srckeypass", keypass,
        "-destkeystore", str(p12), "-deststoretype", "PKCS12",
        "-deststorepass", pwd, "-destkeypass", pwd,
        "-provider", "org.bouncycastle.jce.provider.BouncyCastleProvider",
        "-providerpath", str(bcprov),
    ], check=True, capture_output=True, text=True)
    if not p12.exists():
        raise RuntimeError("reseam signing: BKS->PKCS12 conversion produced no keystore.")
    logging.info("Converted RVX BKS keystore to PKCS12 for reseam signing.")
    return {"ks": str(p12), "storepass": pwd, "alias": alias, "keypass": pwd}


def _reseam_download(source: str) -> "list[Path]":
    """Download the reseam CLI plus the signed .reseam bundle for `source`.

    The CLI (engine) comes from reseam.app for every reseam-family source: its version is pinned
    as the app.reseam.workspace plugin version in reseam/patches settings.gradle.kts, and the
    matching build is served from cdn.reseam.app. reseam's own bundle is resolved from its
    registry (api.reseam.app/patches.json); a source with a fixed `bundle_url` (e.g. anddea RVX)
    is a reseam bundle published directly as a GitHub release asset. reseam's engine is now on the
    1.x line, the same line anddea's bundle (engine 1.2.x) targets, so one CLI applies both.
    Returns [cli_path, bundle_path] for _build_reseam()."""
    # Engine version -> matching reseam CLI build.
    settings_path = downloader.download_resource(
        "https://git.reseam.app/reseam/patches/raw/branch/main/settings.gradle.kts",
        "reseam-settings.gradle.kts",
    )
    m = re.search(
        r'id\("app\.reseam\.workspace"\)\s+version\s+"([^"]+)"', settings_path.read_text()
    )
    if not m:
        raise RuntimeError("reseam: could not read engine version from settings.gradle.kts")
    engine = m.group(1)
    cli_path = downloader.download_resource(
        f"https://cdn.reseam.app/engine/v{engine}/reseam-linux-x64", "reseam-linux-x64",
    )

    bundle_url = _RESEAM_FAMILY[source].get("bundle_url")
    if bundle_url:
        # A reseam bundle published directly as a GitHub release asset (e.g. anddea RVX).
        bundle_path = downloader.download_resource(bundle_url, f"{source}-patches.reseam")
        logging.info(f"reseam: engine v{engine}, bundle {bundle_path.name} ({source})")
    else:
        # reseam's own registry: newest stable release in GET /patches.json.
        index = utils.fetch_json("https://api.reseam.app/patches.json")
        releases = index.get("releases") or []
        rel = next((r for r in releases if not r.get("prerelease")), None) or (
            releases[0] if releases else None
        )
        if not rel or not rel.get("download_url"):
            raise RuntimeError("reseam: patches.json has no downloadable release")
        bundle_path = downloader.download_resource(rel["download_url"], "reseam-patches.reseam")
        logging.info(
            f"reseam: engine v{engine}, patches {rel.get('version')} -> {bundle_path.name}"
        )
    return [cli_path, bundle_path]


def _apk_badging(apk: "Path") -> "tuple":
    """(package, versionName) read with aapt2 dump badging, or (None, None) if unreadable."""
    aapt2 = utils.find_aapt2()
    if not aapt2:
        logging.warning("aapt2 not found; cannot verify APK package/version")
        return None, None
    try:
        out = subprocess.run(
            [aapt2, "dump", "badging", str(apk)],
            capture_output=True, text=True, check=True,
        ).stdout
    except Exception as e:
        logging.warning(f"aapt2 badging failed for {apk.name}: {e}")
        return None, None
    pkg = re.search(r"package: name='([^']+)'", out)
    ver = re.search(r"versionName='([^']+)'", out)
    return (pkg.group(1) if pkg else None, ver.group(1) if ver else None)


def _reseam_single_apk(apk: "Path") -> "Path":
    """Merge a split bundle (.xapk/.apkm/.apks, e.g. Uptodown's variant files) into one APK so
    aapt2 can read its version and reseam can patch it. A plain .apk is returned unchanged."""
    import zipfile
    try:
        if not zipfile.is_zipfile(apk):
            return apk
        with zipfile.ZipFile(apk, "r") as z:
            is_bundle = any(n.endswith(".apk") for n in z.namelist())
    except Exception as e:
        logging.debug(f"Zip inspection failed for {apk}: {e}")
        return apk
    if not is_bundle:
        if apk.suffix.lower() != ".apk":
            target = apk.with_suffix(".apk")
            target.unlink(missing_ok=True)
            os.replace(apk, target)
            return target
        return apk
    logging.info(f"reseam: {apk.name} is a split bundle, merging with APKEditor")
    apk_editor = downloader.download_apkeditor()
    merged = apk.with_name(f"{apk.stem}-merged.apk")
    merged.unlink(missing_ok=True)
    utils.run_process([
        "java", "-jar", str(apk_editor), "m", "-f", "-i", str(apk), "-o", str(merged),
    ], silent=True, check=True)
    apk.unlink(missing_ok=True)
    return merged


def _build_reseam(app_name: str, source: str, arch: str, download_files: "list[Path]",
                  pin_version: "str | None" = None, min_version: "str | None" = None):
    profile = _RESEAM_FAMILY[source]
    cli = _reseam_find_cli(download_files)
    bundle = utils.find_file(download_files, suffix=".reseam")
    if not cli or not bundle:
        raise RuntimeError(f"reseam: CLI or bundle missing after download "
                           f"(files: {[f.name for f in download_files]})")
    # Use an ABSOLUTE path to exec the CLI: a bare relative name ("reseam-linux-x64")
    # is looked up on PATH, not the cwd, so it would not be found when run.
    cli = cli.resolve()
    try:
        cli.chmod(0o755)
    except Exception:
        pass

    package = _RESEAM_PACKAGE.get(app_name)
    if not package:
        logging.error(f"❌ reseam: no package mapping for app '{app_name}'")
        return None

    # Prepare the one fixed signing keystore up front so we fail before the big APK
    # download if it is unavailable (mandatory, no fallback -> users always update in place).
    ks_info = _reseam_prepare_p12()

    versions = _reseam_supported_versions(cli, bundle, package)
    if not versions:
        raise RuntimeError(f"reseam: bundle lists no supported versions for {package} "
                           f"(reseam CLI/bundle engine mismatch, or bundle list parse failed)")
    logging.info(f"🔖 reseam supports {package}: {versions}")
    if pin_version:
        if pin_version not in versions:
            raise RuntimeError(f"reseam: pinned version {pin_version} is not supported {versions}")
        versions = [pin_version]
    if min_version:
        versions = [v for v in versions if not _older_than(v, min_version)]
        if not versions:
            raise RuntimeError(f"reseam: the published {app_name} {min_version} is newer than every "
                               f"version these patches support; keeping it")

    # Download the base APK at the newest supported version, falling back down the list. Providers
    # sometimes return a MISLABELED / different version; reseam then silently SKIPS version-gated
    # patches (the GmsCore package rename, branding), producing an unusable stock-package APK. So
    # verify the downloaded base really is the version asked for before patching. Accepting any
    # other supported version here would let a mirror's "nearest" APK (aptoide) win over a newer
    # supported version that another mirror has, e.g. 20.26.46 picked while 21.37.42 is available.
    input_apk = None
    version = None
    for v in versions:
        cand, got_ver, _ = downloader.download_best(app_name, "", "", arch, override_version=v)
        if not cand:
            continue
        try:
            cand = _reseam_single_apk(cand)
        except Exception as e:
            logging.warning(f"reseam: could not merge {cand.name} into one APK ({e}); trying next")
            cand.unlink(missing_ok=True)
            continue
        _, actual = _apk_badging(cand)
        if actual and actual != v:
            logging.warning(f"reseam: asked for {app_name} {v} but the APK is {actual}; "
                            f"discarding, trying the next supported version")
            cand.unlink(missing_ok=True)
            continue
        input_apk = cand
        version = actual or got_ver or v
        break
    if not input_apk or not version:
        raise RuntimeError(f"reseam: could not download a supported base APK for {app_name} "
                           f"(tried versions {versions} across all providers)")

    stem = profile["names"].get(app_name, f"{app_name}-{source}")
    # RVX Music (and any per-arch base) needs the arch in the filename; universal builds omit it,
    # matching the existing scheme (rvx-app-anddea-vX.apk, rvx-music-anddea-<arch>-vX.apk).
    arch_suffix = "" if arch in ("", "universal") else f"-{arch}"
    output_apk = Path(f"{stem}{arch_suffix}-v{version}.apk")
    output_apk.unlink(missing_ok=True)

    cmd = [
        str(cli), "patch", str(input_apk),
        "--bundle", str(bundle),
        "--trust", profile["signer"],
        # The 1.x engine has no "--preset recommended"; the default selection is the
        # on-by-default patches, which is what "recommended" used to mean.
        *profile["options"].get(app_name, []),
        "--output", str(output_apk),
    ]
    logging.info("🔧 Using Reseam patching system...")
    utils.run_process(cmd, capture=True, stream=True)
    input_apk.unlink(missing_ok=True)

    if not output_apk.exists() or output_apk.stat().st_size == 0:
        raise RuntimeError("reseam: patch command produced no output APK")

    # Reseam self-signed with its own key; re-sign with the fixed RVX key via apksigner
    # (strips reseam's signature and applies ours) so every build shares one signature.
    apksigner = utils.find_apksigner()
    if not apksigner:
        raise RuntimeError("reseam signing: apksigner not found")
    utils.run_process([
        str(apksigner), "sign", "--verbose",
        "--ks", ks_info["ks"], "--ks-type", "PKCS12",
        "--ks-pass", f"pass:{ks_info['storepass']}",
        "--ks-key-alias", ks_info["alias"],
        "--key-pass", f"pass:{ks_info['keypass']}",
        str(output_apk),
    ], capture=True, stream=True)

    # Safety net: the output MUST carry the GmsCore-renamed package, not the stock one. If it is
    # still the stock package, GmsCore (and the other version-gated patches) did not apply, so the
    # APK is unusable (it collides with the real app's signature on install). Refuse to publish it;
    # the best-effort caller then skips and keeps the previous build.
    out_pkg, _ = _apk_badging(output_apk)
    if out_pkg and out_pkg == package:
        raise RuntimeError(
            f"reseam: output still has the stock package {out_pkg} for {app_name} — version-gated "
            f"patches (GmsCore rename, branding) did not apply. Refusing to publish."
        )

    logging.info(f"✅ Built {output_apk.name} (signed with RVX key)")
    return str(output_apk)


def _older_than(version: str, floor: str) -> bool:
    return utils.normalize_version(version or "") < utils.normalize_version(floor or "")


_published_entries = None


def _published_version(app_name: str, source: str, arch: str) -> "str | None":
    """Version currently published for (app, source, arch), from the release's manifest.json.

    This is the build's version floor: on a day a mirror cannot serve the newest supported
    version, the build used to fall back to an older one and replace the newer published APK
    (RVX App 21.45.90 -> 21.39.525, RVX Music 9.45.51 -> 9.40.51). Skipping keeps the newer
    build and the next run tries again. No manifest (first build, local run) means no floor."""
    global _published_entries
    if _published_entries is None:
        _published_entries = {}
        repo = getenv("GITHUB_REPOSITORY")
        if repo:
            try:
                from src import session
                url = f"https://github.com/{repo}/releases/download/latest/manifest.json"
                res = session.get(url, timeout=30)
                if res.status_code == 200:
                    _published_entries = (res.json() or {}).get("entries") or {}
            except Exception as e:
                logging.warning(f"Could not read the published manifest ({e}); no version floor")
    entry = _published_entries.get(f"{app_name}|{source}|{arch}") or {}
    return (entry.get("built_version") or "").strip() or None


def run_build(app_name: str, source: str, arch: str = "universal",
              pin_version: "str | None" = None) -> str:
    """Build APK for specific architecture (only at `pin_version` when given).

    Never builds below the version already published for this app/source/arch."""
    floor = _published_version(app_name, source, arch)
    if floor:
        logging.info(f"📌 Published {app_name} {arch}: {floor} (will not build an older version)")
        if pin_version and _older_than(pin_version, floor):
            logging.warning(f"⚠️ Not building {app_name} {arch} at {pin_version}: "
                            f"{floor} is already published")
            return None
    # Reseam-family sources apply a signed .reseam bundle with the reseam CLI (its own toolchain,
    # hosted on reseam.app). This covers reseam's own patches and anddea RVX, which migrated to a
    # reseam bundle. Upstream shifts formats often, so treat the whole path as best-effort: on ANY
    # failure, log and skip it (return None) so every other app still builds and the release still
    # publishes, and the carried-over build stays in place.
    if source in _RESEAM_FAMILY:
        try:
            reseam_files = _reseam_download(source)
            logging.info(f"📦 Downloaded {len(reseam_files)} files for {source}:")
            for file in reseam_files:
                logging.info(f"  - {file.name} ({file.stat().st_size} bytes)")
            return _build_reseam(app_name, source, arch, reseam_files, pin_version, floor)
        except Exception as e:
            logging.warning(f"⚠️ Skipping {source} build for {app_name}: {e}")
            return None

    download_files, name = downloader.download_required(source)

    # Log downloaded files for debugging
    logging.info(f"📦 Downloaded {len(download_files)} files for {source}:")
    for file in download_files:
        logging.info(f"  - {file.name} ({file.stat().st_size} bytes)")

    # DETECT SOURCE TYPE BASED ON DOWNLOADED FILES
    is_morphe = False
    is_revanced = False

    # Check file contents to determine source type
    for file in download_files:
        if "morphe-cli" in file.name.lower():
            is_morphe = True
            break
        elif "revanced-cli" in file.name.lower():
            is_revanced = True
            break

    # If not detected by CLI name, check patch file extension
    if not is_morphe and not is_revanced:
        for file in download_files:
            if file.suffix == ".mpp":
                is_morphe = True
                break
            elif file.suffix in [".rvp", ".jar"] and "patches" in file.name.lower():
                is_revanced = True
                break

    # If still not detected, fallback to source name
    if not is_morphe and not is_revanced:
        is_morphe = "morphe" in source.lower() or "custom" in source.lower()
        is_revanced = not is_morphe  # Default to ReVanced if not Morphe

    logging.info(f"🔍 Detected: {'Morphe' if is_morphe else 'ReVanced'} source type")

    # FIND FILES BASED ON DETECTED TYPE
    if is_morphe:
        # Find Morphe files - prefer non-dev version
        cli = utils.find_file(download_files, contains="morphe-cli", suffix=".jar", exclude=["dev"])
        if not cli:
            # Fallback to any Morphe CLI
            cli = utils.find_file(download_files, contains="morphe", suffix=".jar")
        
        if not cli:
            cli = utils.find_file(download_files, suffix=".jar")
        patches = utils.find_file(download_files, contains="patches", suffix=".mpp")
        if not patches:
            # Fallback to any .mpp file
            patches = utils.find_file(download_files, suffix=".mpp")
    else:
        # Find ReVanced files
        cli = utils.find_file(download_files, contains="revanced-cli", suffix=".jar")
        patches = utils.find_file(download_files, contains="patches", suffix=".rvp")
        
        if not patches:
            # Try .jar extension for patches
            patches = utils.find_file(download_files, contains="patches", suffix=".jar")

    # Validate tools
    if not cli:
        logging.error(f"❌ CLI not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        return None
    if not patches:
        logging.error(f"❌ Patches not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        return None

    logging.info(f"✅ Using CLI: {cli.name}")
    logging.info(f"✅ Using patches: {patches.name}")

    # Download the APK, preferring the newest supported version across ALL mirrors
    # before downgrading. A mirror missing the newest version must not silently
    # drop the build to an older one (see downloader.download_best).
    input_apk, version, candidates = downloader.download_best(
        app_name, str(cli), str(patches), arch, override_version=pin_version, min_version=floor
    )

    if input_apk is None or not version:
        logging.error(f"❌ Failed to download APK for {app_name}")
        logging.error("All download sources failed. Skipping this app.")
        return None

    # Try the downloaded version first, then (if available) older compatible
    # versions from the patch set. This prevents a single bad/overstated
    # compatibility entry from breaking the whole build.
    versions_to_try: list[str] = [version]
    if candidates and version in candidates:
        versions_to_try += [v for v in candidates
                            if v != version and not (floor and _older_than(v, floor))]

    # morphe-cli grammar: options (-O) are bound to the patch enabled right after them,
    # i.e. "-O key=value ... -e <PatchName>". So we collect each "+ PatchName" together
    # with its following "@key=value" options, emitting the options before the -e.
    disable_args = []
    enable_args = []
    _enable_name = None
    _enable_opts = []

    patches_path = Path("patches") / f"{app_name}-{source}.txt"
    if patches_path.exists():
        with patches_path.open('r') as patches_file:
            for line in patches_file:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('+'):
                    if _enable_name is not None:
                        enable_args.extend(_enable_opts)
                        enable_args.extend(["-e", _enable_name])
                    _enable_name = line[1:].strip()
                    _enable_opts = []
                elif line.startswith('@'):
                    _enable_opts.extend(["-O", line[1:].strip()])
                elif line.startswith('-'):
                    disable_args.extend(["-d", line[1:].strip()])
            if _enable_name is not None:
                enable_args.extend(_enable_opts)
                enable_args.extend(["-e", _enable_name])

    # RVX (anddea) apps can be signed with the user's own keystore (from repo secrets) so that
    # existing RVX users get seamless in-place updates. ReVanced-based managers export BKS
    # keystores, which apksigner cannot read but morphe-cli (BouncyCastle) can, so for RVX we
    # sign via morphe-cli and skip the apksigner re-sign.
    rvx_custom_ks = bool(name == "anddea" and getenv("RVX_KEYSTORE_PATH"))
    rvx_ks_path = getenv("RVX_KEYSTORE_PATH", "")
    rvx_ks_pass = getenv("RVX_KEYSTORE_PASSWORD", "")
    rvx_ks_alias = getenv("RVX_KEY_ALIAS", "")
    rvx_key_pass = getenv("RVX_KEY_PASSWORD", "") or rvx_ks_pass

    for attempt_idx, ver in enumerate(versions_to_try):
        if attempt_idx > 0:
            logging.warning(
                f"Retrying {app_name}/{source}/{arch} with older version {ver} due to patch failure..."
            )
            # Cleanup any previous attempt artifacts.
            try:
                input_apk.unlink(missing_ok=True)
            except Exception:
                pass

            input_apk, version, _ = downloader.download_best(app_name, str(cli), str(patches), arch, override_version=ver)
            if input_apk is None:
                continue
            version = ver

        # --- Normalize/merge input into .apk when needed ---
        if input_apk.suffix != ".apk":
            # Check if it is a split bundle (contains multiple .apk files or is .apkm/.xapk/.apks)
            is_bundle = False
            try:
                import zipfile
                if zipfile.is_zipfile(input_apk):
                    with zipfile.ZipFile(input_apk, "r") as z:
                        namelist = z.namelist()
                        has_split_apks = any(n.endswith(".apk") for n in namelist)
                        is_bundle = has_split_apks or input_apk.suffix.lower() in [".apkm", ".xapk", ".apks", ".zip"]
            except Exception as e:
                logging.debug(f"Zip inspection failed for {input_apk}: {e}")

            target_apk = input_apk.with_name(f"{input_apk.stem}.apk" if not input_apk.name.endswith(".apk") else input_apk.name)

            if is_bundle:
                logging.info(f"Input file is a bundle ({input_apk.name}), using APKEditor to merge")
                apk_editor = downloader.download_apkeditor()
                merged_apk = input_apk.with_suffix(".apk")
                merged_apk.unlink(missing_ok=True)

                try:
                    utils.run_process([
                        "java", "-jar", str(apk_editor), "m",
                        "-f",
                        "-i", str(input_apk),
                        "-o", str(merged_apk)
                    ], silent=True, check=True)
                    input_apk.unlink(missing_ok=True)
                    input_apk = merged_apk
                except Exception as e:
                    logging.warning(f"APKEditor merge failed ({e}); checking if file can be used as standalone APK")
                    if input_apk.exists():
                        target_apk.unlink(missing_ok=True)
                        os.replace(input_apk, target_apk)
                        input_apk = target_apk
            else:
                logging.info(f"Normalizing standalone APK filename to {target_apk.name}")
                if input_apk != target_apk:
                    target_apk.unlink(missing_ok=True)
                    os.replace(input_apk, target_apk)
                    input_apk = target_apk

            if not input_apk.exists():
                logging.error("Processed APK file not found")
                raise RuntimeError("Processed APK file not found")

            # Clean up filename: remove build number like (1575420) and -1575420.
            # Only strip 6+ digit build-number tokens so legitimate short version
            # segments (e.g. "app-2_0") are not mangled.
            clean_name = re.sub(r'\(\d+\)', '', input_apk.name)  # Remove (1575420)
            clean_name = re.sub(r'-\d{6,}_', '_', clean_name)  # Remove -1575420_ -> _
            if clean_name != input_apk.name:
                clean_apk = input_apk.with_name(clean_name)
                clean_apk.unlink(missing_ok=True)
                os.replace(input_apk, clean_apk)
                input_apk = clean_apk

            logging.info(f"Normalized APK file: {input_apk}")

        # --- ARCHITECTURE-SPECIFIC PROCESSING ---
        if arch != "universal":
            logging.info(f"Processing APK for {arch} architecture...")
            if arch == "arm64-v8a":
                utils.strip_zip_entries(input_apk, ["lib/x86/*", "lib/x86_64/*", "lib/armeabi-v7a/*"])
            elif arch == "armeabi-v7a":
                utils.strip_zip_entries(input_apk, ["lib/x86/*", "lib/x86_64/*", "lib/arm64-v8a/*"])
        else:
            utils.strip_zip_entries(input_apk, ["lib/x86/*", "lib/x86_64/*"])

        # Validate APK integrity
        logging.info("Checking APK integrity...")
        if not utils.check_apk_integrity(input_apk):
            logging.warning("APK integrity check failed; attempting repair with zip -FF if available")
            if shutil.which("zip"):
                fixed_apk = Path(f"{app_name}-fixed-v{version}.apk")
                subprocess.run([
                    "zip", "-FF", str(input_apk), "--out", str(fixed_apk)
                ], check=False, capture_output=True)

                if fixed_apk.exists() and fixed_apk.stat().st_size > 0:
                    input_apk.unlink(missing_ok=True)
                    fixed_apk.rename(input_apk)
                    logging.info("APK fixed successfully")
                else:
                    logging.warning("Repair produced no usable file; keeping original APK")
            else:
                logging.warning("zip command not available for repair; proceeding with current APK")
        else:
            logging.info("APK integrity OK; no repair needed")

        # Include architecture in output filename
        output_apk = Path(f"{app_name}-{arch}-patch-v{version}.apk")

        try:
            # USE DIFFERENT COMMANDS BASED ON SOURCE TYPE
            if is_morphe:
                logging.info("🔧 Using Morphe patching system...")
                morphe_cmd = [
                    "java", "-jar", str(cli),
                    "patch", "--patches", str(patches),
                    "--out", str(output_apk), str(input_apk),
                    *enable_args, *disable_args
                ]
                if rvx_custom_ks:
                    # Sign with the user's keystore (morphe-cli reads BKS natively).
                    morphe_cmd += [
                        "--keystore", rvx_ks_path,
                        "--keystore-password", rvx_ks_pass,
                        "--keystore-entry-alias", rvx_ks_alias,
                        "--keystore-entry-password", rvx_key_pass,
                    ]
                utils.run_process(morphe_cmd, capture=True, stream=True)
            else:
                logging.info("🔧 Using ReVanced patching system...")
                cli_name = Path(cli).name.lower()
                is_revanced_v6_or_newer = (
                    'revanced-cli-6' in cli_name or 'revanced-cli-7' in cli_name or 'revanced-cli-8' in cli_name
                )

                if is_revanced_v6_or_newer:
                    utils.run_process([
                        "java", "-jar", str(cli),
                        "patch", "-p", str(patches), "-b",
                        "--out", str(output_apk), str(input_apk),
                        *enable_args, *disable_args
                    ], capture=True, stream=True)
                else:
                    utils.run_process([
                        "java", "-jar", str(cli),
                        "patch", "--patches", str(patches),
                        "--out", str(output_apk), str(input_apk),
                        *enable_args, *disable_args
                    ], capture=True, stream=True)

        except subprocess.CalledProcessError as e:
            # Remove temp input apk; we'll re-download if retrying.
            input_apk.unlink(missing_ok=True)
            output_apk.unlink(missing_ok=True)

            if attempt_idx < len(versions_to_try) - 1 and _should_retry_with_older_version(getattr(e, "output", None)):
                continue
            raise

        # Patch succeeded -> cleanup input and sign.
        input_apk.unlink(missing_ok=True)

        if name == "anddea":
            # RVX builds get their own filenames, e.g. rvx-app-anddea-v<ver>.apk and
            # rvx-music-anddea-arm64-v8a-v<ver>.apk (universal arch is omitted).
            rvx_name = {"youtube": "rvx-app", "youtube-music": "rvx-music"}.get(app_name, app_name)
            arch_suffix = "" if arch == "universal" else f"-{arch}"
            signed_apk = Path(f"{rvx_name}-{name}{arch_suffix}-v{version}.apk")
        else:
            signed_apk = Path(f"{app_name}-{arch}-{name}-v{version}.apk")

        if rvx_custom_ks:
            # morphe-cli already aligned and signed the APK with the user's keystore, so just
            # rename it to the final name (apksigner cannot load the BKS keystore).
            logging.info("RVX build signed by morphe-cli with the custom keystore.")
            output_apk.rename(signed_apk)
        else:
            apksigner = utils.find_apksigner()
            if not apksigner:
                raise RuntimeError("apksigner not found")
            try:
                utils.run_process([
                    str(apksigner), "sign", "--verbose",
                    "--ks", "keystore/public.jks",
                    "--ks-pass", "pass:public",
                    "--key-pass", "pass:public",
                    "--ks-key-alias", "public",
                    "--in", str(output_apk), "--out", str(signed_apk)
                ], capture=True, stream=True)
            except Exception as e:
                logging.warning(f"Standard signing failed: {e}")
                logging.info("Trying alternative signing method...")

                utils.run_process([
                    str(apksigner), "sign", "--verbose",
                    "--min-sdk-version", "21",
                    "--ks", "keystore/public.jks",
                    "--ks-pass", "pass:public",
                    "--key-pass", "pass:public",
                    "--ks-key-alias", "public",
                    "--in", str(output_apk), "--out", str(signed_apk)
                ], capture=True, stream=True)

        output_apk.unlink(missing_ok=True)
        print(f"✅ APK built: {signed_apk.name}")
        return str(signed_apk)

    # If we got here, every candidate version failed.
    return None

def _built_version(apk_path: str) -> "str | None":
    """Version from a built APK filename (every naming scheme ends in -v<version>.apk).
    Greedy prefix so the LAST "-v" wins: arch names contain "-v8a"/"-v7a"."""
    m = re.search(r".*-v([^/\\]+)\.apk$", Path(apk_path).name)
    return m.group(1) if m else None


def _safe_build(app_name: str, source: str, arch: str, pin_version: "str | None" = None):
    """run_build, but one arch failing must not abort the others (an uncaught error used to
    fail the whole job, so even the arches that did build were never uploaded)."""
    try:
        return run_build(app_name, source, arch, pin_version=pin_version)
    except Exception as e:
        logging.error(f"❌ {app_name} {arch} build failed: {e}")
        return None


def _sync_arch_versions(app_name: str, source: str, arches: list, built: dict) -> None:
    """Keep every arch of one app at the same version.

    Each arch picks its version on its own, so a mirror that has the newest version for one ABI
    but not the other leaves them out of sync (e.g. YT Music arm64 9.30.53 vs armv7 9.35.54).
    The lowest version is the newest one every arch could get, so the newer arches go back to it.
    An arch that did not build this run counts at its published version. A newer build whose
    arch already has the target published is dropped (the published APK stays); otherwise it is
    rebuilt at the target, and if that fails the original build is kept.
    """
    versions = {}
    for arch in arches:
        versions[arch] = (_built_version(built[arch]) if arch in built
                          else _published_version(app_name, source, arch))
    known = [v for v in versions.values() if v]
    if len(set(known)) <= 1:
        return
    target = min(known, key=utils.normalize_version)
    logging.warning(f"🔁 {app_name}/{source} arches at different versions {versions}; "
                    f"aligning all to {target}")
    for arch, v in versions.items():
        if arch not in built or not v or v == target:
            continue
        old_path = built[arch]
        if _published_version(app_name, source, arch) == target:
            Path(old_path).unlink(missing_ok=True)
            del built[arch]
            logging.warning(f"⚠️ Dropped {app_name} {arch} {v}: keeping the published {target} "
                            f"until every arch can get {v}")
            continue
        new_path = _safe_build(app_name, source, arch, pin_version=target)
        if new_path and _built_version(new_path) == target:
            if Path(new_path).resolve() != Path(old_path).resolve():
                Path(old_path).unlink(missing_ok=True)
            built[arch] = new_path
            print(f"✅ Rebuilt {arch} at {target}: {Path(new_path).name}")
        else:
            logging.warning(f"⚠️ Could not rebuild {app_name} {arch} at {target}; keeping {v}")


def _remove_stray_apks(keep: list) -> None:
    """Delete every *.apk in the working dir that is not a finished build.

    The workflow uploads and records every *.apk here, so a downloaded base APK left behind by
    a failed build (e.g. YouTube_v21.39.525_apkfab.com-merged.apk, youtube-music-9-45-51.apk)
    was published to the release as if it were a patched app."""
    keep_set = {Path(p).resolve() for p in keep}
    for apk in Path(".").glob("*.apk"):
        if apk.resolve() not in keep_set:
            logging.info(f"🧹 Removing leftover {apk.name} (not a finished build)")
            apk.unlink(missing_ok=True)


def main():
    app_name = getenv("APP_NAME")
    source = getenv("SOURCE")

    if not app_name or not source:
        logging.error("APP_NAME and SOURCE environment variables must be set")
        exit(1)

    # Read arch-config.json
    arch_config_path = Path("arch-config.json")
    if arch_config_path.exists():
        with open(arch_config_path) as f:
            arch_config = json.load(f)
        
        # Find arches for this app
        arches = [(getenv("ARCH") or "universal").strip()]
        for config in arch_config:
            if not getenv("ARCH") and config["app_name"] == app_name and config["source"] == source:
                arches = config["arches"]
                break
        
        # Build for each architecture
        built = {}
        for arch in arches:
            logging.info(f"🔨 Building {app_name} for {arch} architecture...")
            apk_path = _safe_build(app_name, source, arch)
            if apk_path:
                built[arch] = apk_path
                print(f"✅ Built {arch} version: {Path(apk_path).name}")
        _sync_arch_versions(app_name, source, arches, built)
        built_apks = list(built.values())
        _remove_stray_apks(built_apks)

        # Summary
        print(f"\n🎯 Built {len(built_apks)} APK(s) for {app_name}:")
        for apk in built_apks:
            print(f"  📱 {Path(apk).name}")
        
    else:
        # Fallback to single universal build
        logging.warning("arch-config.json not found, building universal only")
        apk_path = _safe_build(app_name, source, "universal")
        _remove_stray_apks([apk_path] if apk_path else [])
        if apk_path:
            print(f"🎯 Final APK path: {apk_path}")

if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Verify bundled guoapp JS modules: schema, live Go runtime E2E, and Go core tests."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
BUNDLED_MODULES_DIR = ROOT / "bundled-modules"
NATIVE_DIR = ROOT / "native"
NATIVE_BUNDLED_DIR = NATIVE_DIR / "core" / "bundled"
MODULETOOL_BIN = Path.home() / ".cache" / "guoapp" / "moduletool"

MODULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
GOOGLE_AGENT_UA = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)

OFFICIAL_MODULE_IDS = frozenset({
    "beabox",
    "chaoliu",
    "dsd",
    "guipian",
    "hanime1",
    "hanxiaoquan",
    "heitao",
    "hongguo",
    "huangdou",
    "huangguo-old",
    "huangguo-video",
    "huangguoai",
    "huangju",
    "ikanbot",
    "jinguoduanju",
    "missav",
    "sorani",
    "yeguo",
})

KNOWN_CAPABILITIES = frozenset({
    "search",
    "account",
    "suggestions",
    "recommendations",
    "danmaku",
    "devices",
    "rankings",
    "seasons",
    "cover",
    "metadata",
    "catalogState",
    "mediaAuth",
})


def find_go_binary() -> str:
    preferred = Path("/home/spark/tools/go/bin/go")
    if preferred.is_file() and os.access(preferred, os.X_OK):
        return str(preferred)
    found = shutil.which("go")
    if found:
        return found
    raise SystemExit("Go binary not found (expected /home/spark/tools/go/bin/go or go in PATH).")


def list_module_dirs() -> list[Path]:
    if not BUNDLED_MODULES_DIR.is_dir():
        return []
    return sorted(
        p for p in BUNDLED_MODULES_DIR.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def check_manifests(min_count: int) -> list[tuple[Path, dict]]:
    dirs = list_module_dirs()
    errors: list[str] = []
    seen_names: dict[str, str] = {}
    valid_modules: list[tuple[Path, dict]] = []

    for mod_dir in dirs:
        manifest_path = mod_dir / "manifest.json"
        main_js_path = mod_dir / "main.js"
        if not manifest_path.is_file():
            errors.append(f"{mod_dir.name}: missing manifest.json")
            continue
        if not main_js_path.is_file():
            errors.append(f"{mod_dir.name}: missing main.js")
            continue
        js_size = main_js_path.stat().st_size
        if js_size == 0 or js_size > (4 << 20):
            errors.append(f"{mod_dir.name}: invalid main.js size ({js_size} bytes)")
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{mod_dir.name}: invalid manifest.json ({exc})")
            continue

        mod_id = manifest.get("id")
        if not isinstance(mod_id, str) or not MODULE_ID_RE.match(mod_id):
            errors.append(f"{mod_dir.name}: invalid id {mod_id!r}")
            continue
        if mod_id != mod_dir.name:
            errors.append(f"{mod_dir.name}: directory name does not match manifest id {mod_id!r}")
        if not isinstance(manifest.get("name"), str) or not manifest["name"].strip():
            errors.append(f"{mod_dir.name}: missing name")
        version = manifest.get("version")
        if not isinstance(version, str) or not SEMVER_RE.match(version):
            errors.append(f"{mod_dir.name}: invalid semver version {version!r}")
        if manifest.get("runtime") != "js":
            errors.append(f"{mod_dir.name}: runtime must be 'js'")
        if manifest.get("api") != 1:
            errors.append(f"{mod_dir.name}: api must be 1")
        if manifest.get("adult") is not False:
            errors.append(f"{mod_dir.name}: adult must be false")
        hosts = manifest.get("hosts")
        if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h.strip() for h in hosts):
            errors.append(f"{mod_dir.name}: hosts must be a non-empty list of hostnames")
        caps = manifest.get("capabilities", [])
        if not isinstance(caps, list) or not all(c in KNOWN_CAPABILITIES for c in caps):
            errors.append(f"{mod_dir.name}: invalid capabilities {caps!r}")

        aliases = manifest.get("aliases") or []
        if not isinstance(aliases, list):
            errors.append(f"{mod_dir.name}: aliases must be a list")
            aliases = []

        for key in [mod_id, *aliases]:
            is_official = key in OFFICIAL_MODULE_IDS
            # 官方模块（如 hongguo）由 CI/本地直接放在 bundled-modules/ 下是允许的，
            # 只有“别名冒用其他官方模块 ID”才视为冲突。
            if is_official and key != mod_id:
                errors.append(f"{mod_dir.name}: alias {key!r} collides with official module")
                continue
            if key in seen_names:
                errors.append(f"{mod_dir.name}: id/alias {key!r} duplicates {seen_names[key]!r}")
            else:
                seen_names[key] = mod_dir.name

        valid_modules.append((mod_dir, manifest))

    if len(dirs) < min_count:
        errors.append(f"Module count {len(dirs)} is below required minimum {min_count}")

    if errors:
        for err in errors:
            print(f"[FAIL] {err}", file=sys.stderr)
        raise SystemExit(1)

    print(f"[OK] Verified {len(valid_modules)} bundled modules (>= {min_count}), zero schema or ID conflicts.")
    return valid_modules


def build_moduletool() -> Path:
    MODULETOOL_BIN.parent.mkdir(parents=True, exist_ok=True)
    go_bin = find_go_binary()
    env = os.environ.copy()
    env.setdefault("GOPROXY", "https://goproxy.cn,direct")
    env.setdefault("GOSUMDB", "off")
    subprocess.run(
        [go_bin, "build", "-o", str(MODULETOOL_BIN), "./cmd/moduletool"],
        cwd=NATIVE_DIR,
        env=env,
        check=True,
    )
    return MODULETOOL_BIN


def run_moduletool(tool_bin: Path, mod_dir: Path, requests: list[dict], timeout: int = 45) -> list[dict]:
    args = [str(tool_bin), str(mod_dir)] + [json.dumps(r, ensure_ascii=False) for r in requests]
    proc = subprocess.run(
        args,
        cwd=NATIVE_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"moduletool exited {proc.returncode}: {proc.stderr.strip()[:200]}")
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    expected = len(requests) + 1
    if len(lines) < expected:
        raise RuntimeError(f"moduletool returned {len(lines)} lines, expected {expected}: {proc.stderr.strip()[:200]}")
    parsed = [json.loads(line) for line in lines[:expected]]
    if not parsed[0].get("ok"):
        raise RuntimeError(f"initialize failed: {parsed[0].get('error')}")
    return parsed[1:]


def pick_search_query(title: str) -> str:
    chinese = re.findall(r"[\u4e00-\u9fff]", title or "")
    if len(chinese) >= 2:
        return "".join(chinese[:2])
    if chinese:
        return chinese[0]
    words = re.findall(r"[A-Za-z0-9]+", title or "")
    if words:
        return words[0][:8]
    return "爱"


def verify_stream_reachable(video_url: str, timeout: int = 12) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(video_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False, f"invalid stream URL: {video_url}"
    ctx = ssl.create_default_context()
    is_m3u8 = parsed.path.lower().endswith(".m3u8")
    headers = {"User-Agent": GOOGLE_AGENT_UA}
    if not is_m3u8:
        headers["Range"] = "bytes=0-4095"
    req = urllib.request.Request(video_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return False, f"HTTP {status}"
            chunk = resp.read(4096)
            if not chunk:
                return False, "empty stream response body"
            if parsed.path.lower().endswith(".m3u8"):
                text = chunk.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
                if not text.startswith("#EXTM3U"):
                    return False, "m3u8 response does not start with #EXTM3U"
            return True, f"HTTP {status}"
    except Exception as exc:
        return False, str(exc)[:120]


def verify_single_module_live(tool_bin: Path, mod_dir: Path, manifest: dict) -> tuple[str, bool, str]:
    mod_id = manifest["id"]
    name = manifest["name"]
    try:
        # Step 1 & 2: categories + catalog page 1
        res_cat, res_list = run_moduletool(
            tool_bin,
            mod_dir,
            [
                {"action": "categories", "source": mod_id, "force": True},
                {"action": "catalog", "source": mod_id, "page": 1, "force": True},
            ],
            timeout=45,
        )
        if not res_cat.get("ok"):
            return mod_id, False, f"categories failed: {res_cat.get('error')}"
        cat_items = (res_cat.get("data") or {}).get("items") or []
        if len(cat_items) < 1:
            return mod_id, False, "categories returned 0 items"

        # Step 1b: verify first non-empty category tab returns >= 1 drama (catches unpruned MacCMS parent containers)
        first_cat = next((c for c in cat_items if str(c.get("id") or "").strip()), None)
        if first_cat is not None:
            cat_id = str(first_cat["id"]).strip()
            res_cat_list = run_moduletool(
                tool_bin,
                mod_dir,
                [{"action": "catalog", "source": mod_id, "category": cat_id, "page": 1, "force": True}],
                timeout=45,
            )[0]
            if not res_cat_list.get("ok"):
                return mod_id, False, f"category({cat_id}) catalog failed: {res_cat_list.get('error')}"
            cat_dramas = (res_cat_list.get("data") or {}).get("items") or []
            if len(cat_dramas) < 1:
                return mod_id, False, f"category({cat_id}) catalog returned 0 items"

        if not res_list.get("ok"):
            return mod_id, False, f"catalog failed: {res_list.get('error')}"
        dramas = (res_list.get("data") or {}).get("items") or []
        if len(dramas) < 1:
            return mod_id, False, "catalog page 1 returned 0 items"

        # Step 3: search (must succeed without error, using remote provider search)
        first_drama = dramas[0]
        query = pick_search_query(first_drama.get("title", ""))
        res_search = run_moduletool(
            tool_bin,
            mod_dir,
            [{"action": "catalog", "source": mod_id, "page": 1, "query": query}],
            timeout=45,
        )[0]
        if not res_search.get("ok"):
            return mod_id, False, f"search({query!r}) failed: {res_search.get('error')}"
        has_remote_search = "search" in (manifest.get("capabilities") or [])
        if has_remote_search and (res_search.get("data") or {}).get("localSearch"):
            return mod_id, False, "search fell back to localSearch instead of provider search"

        # Step 4, 5, 6: detail + resolve + direct HTTP reachability (try up to first 2 dramas)
        last_err = "no playable drama found"
        for candidate in dramas[:2]:
            res_detail = run_moduletool(
                tool_bin,
                mod_dir,
                [{"action": "detail", "drama": candidate}],
                timeout=45,
            )[0]
            if not res_detail.get("ok"):
                last_err = f"detail failed: {res_detail.get('error')}"
                continue
            chapters = (res_detail.get("data") or {}).get("chapters") or []
            if not chapters:
                last_err = "detail returned 0 chapters"
                continue
            chapter = chapters[0]
            video_url = chapter.get("videoUrl", "")
            if not isinstance(video_url, str) or not video_url.startswith(("http://", "https://")):
                last_err = f"invalid chapter videoUrl: {video_url!r}"
                continue

            res_media = run_moduletool(
                tool_bin,
                mod_dir,
                [{
                    "action": "resolve",
                    "drama": candidate,
                    "chapter": chapter,
                    "index": 0,
                    "sequence": 1,
                }],
                timeout=45,
            )[0]
            if not res_media.get("ok"):
                last_err = f"resolve failed: {res_media.get('error')}"
                continue
            plan_url = (res_media.get("data") or {}).get("url", "")
            if not isinstance(plan_url, str) or not plan_url.startswith(("http://", "https://")):
                last_err = f"resolve returned invalid plan url: {plan_url!r}"
                continue

            reachable, reach_info = verify_stream_reachable(video_url)
            if not reachable:
                last_err = f"stream unreachable ({reach_info}): {video_url}"
                continue

            search_count = len((res_search.get("data") or {}).get("items") or [])
            return (
                mod_id,
                True,
                f"{name} | cats={len(cat_items)} list={len(dramas)} search({query})={search_count} "
                f"eps={len(chapters)} stream={reach_info}",
            )

        return mod_id, False, last_err
    except Exception as exc:
        return mod_id, False, str(exc)[:180]


def verify_live(workers: int, prune: bool) -> None:
    modules = check_manifests(min_count=1)
    tool_bin = build_moduletool()
    results: list[tuple[str, bool, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {
            executor.submit(verify_single_module_live, tool_bin, mod_dir, manifest): mod_dir
            for mod_dir, manifest in modules
        }
        for fut in as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda item: item[0])
    passed = [r for r in results if r[1]]
    failed = [r for r in results if not r[1]]

    for mod_id, ok, msg in passed:
        print(f"[PASS] {mod_id:14s} | {msg}")
    for mod_id, ok, msg in failed:
        print(f"[FAIL] {mod_id:14s} | {msg}", file=sys.stderr)

    print(f"\nLive E2E summary: {len(passed)} passed, {len(failed)} failed out of {len(results)} modules.")

    if prune and failed:
        for mod_id, _, _ in failed:
            target = BUNDLED_MODULES_DIR / mod_id
            if target.is_dir():
                shutil.rmtree(target)
                print(f"[PRUNED] Removed failing module {mod_id}")
        return

    if failed:
        raise SystemExit(1)


def clean_native_bundled_dir() -> None:
    if not NATIVE_BUNDLED_DIR.is_dir():
        return
    for child in NATIVE_BUNDLED_DIR.iterdir():
        if child.name == ".gitkeep":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def test_go_with_bundled() -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    import app_build

    dirs = list_module_dirs()
    if not dirs:
        raise SystemExit("No bundled modules found in bundled-modules/")

    go_bin = find_go_binary()
    env = os.environ.copy()
    env.setdefault("GOPROXY", "https://goproxy.cn,direct")
    env.setdefault("GOSUMDB", "off")
    gotmp = Path.home() / ".cache" / "guoapp" / "gotmp"
    gotmp.mkdir(parents=True, exist_ok=True)
    env["GOTMPDIR"] = str(gotmp)
    env["PATH"] = f"{Path(go_bin).parent}{os.pathsep}{env.get('PATH', '')}"

    try:
        rel_dirs = [str(p.relative_to(ROOT)) for p in dirs]
        app_build.prepare_bundled_modules(extra=rel_dirs)
        print(f"Running `{go_bin} test -race ./...` in {NATIVE_DIR} with {len(dirs)} bundled modules...", flush=True)
        subprocess.run([go_bin, "test", "-race", "./..."], cwd=NATIVE_DIR, env=env, check=True)
        print("[OK] Go core test suite passed with all bundled modules embedded.")
    finally:
        clean_native_bundled_dir()
        remaining = [p.name for p in NATIVE_BUNDLED_DIR.iterdir()]
        if remaining != [".gitkeep"]:
            print(f"[WARN] Unexpected files in native/core/bundled: {remaining}", file=sys.stderr)
        else:
            print("[OK] Cleaned native/core/bundled/ back to .gitkeep only.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify bundled guoapp modules.")
    parser.add_argument("--check-count", type=int, help="Validate schemas and require at least N modules.")
    parser.add_argument("--live", action="store_true", help="Run real Go runtime E2E live verification for every module.")
    parser.add_argument("--prune", action="store_true", help="With --live, remove failing modules instead of exiting non-zero.")
    parser.add_argument("--workers", type=int, default=6, help="Concurrency for --live verification (default: 6).")
    parser.add_argument("--test-go", action="store_true", help="Embed all bundled modules and run `go test -race ./...`, then clean up.")
    args = parser.parse_args()

    if not any([args.check_count is not None, args.live, args.test_go]):
        parser.error("Specify at least one of --check-count, --live, or --test-go.")

    if args.check_count is not None:
        check_manifests(args.check_count)
    if args.live:
        verify_live(workers=args.workers, prune=args.prune)
    if args.test_go:
        test_go_with_bundled()


if __name__ == "__main__":
    main()

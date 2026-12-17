import importlib.machinery
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch


SCRIPT = Path(__file__).resolve().parents[1] / "ci-build-cache"
loader = importlib.machinery.SourceFileLoader("ci_build_cache", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
cache = importlib.util.module_from_spec(spec)
loader.exec_module(cache)


class BuildCacheTests(unittest.TestCase):
    def test_missing_cache_is_initialized_by_cargo(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(cache.subprocess, "run") as run:
                cache.clean_workspace(Path(temporary) / "missing")
            run.assert_called_once()

    def test_cleanup_is_locked_workspace_only_and_failure_is_fatal(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary)
            with patch.dict(os.environ, {"CARGO": "fixture-cargo"}):
                with patch.object(cache.subprocess, "run") as run:
                    cache.clean_workspace(target, "wasm32-wasip2")
                    run.assert_called_once_with([
                        "fixture-cargo", "clean", "--locked", "--workspace",
                        "--profile", "dev", "--target-dir", str(target),
                        "--target", "wasm32-wasip2",
                    ], check=True)
                with patch.object(cache.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "cargo")):
                    with self.assertRaises(subprocess.CalledProcessError):
                        cache.clean_workspace(target)

    def test_extension_cleanup_includes_host_and_wasi_artifacts(self):
        with patch.object(sys, "argv", [str(SCRIPT), "--target-dir", "cache", "--include-test-extension"]):
            with patch.object(cache, "clean_workspace") as clean, patch.object(cache.Path, "is_file", return_value=True):
                cache.main()
        extension = Path("extensions/test-extension/target")
        self.assertEqual(clean.call_args_list, [
            call(Path("cache"), None),
            call(Path("cache"), None, manifest=Path("vendor/gpui/Cargo.toml")),
            call(extension, None),
            call(extension, None, manifest=Path("vendor/gpui/Cargo.toml")),
            call(extension, "wasm32-wasip2"),
            call(extension, "wasm32-wasip2", manifest=Path("vendor/gpui/Cargo.toml")),
        ])

    def test_workflow_invalidates_after_restore_before_compilation(self):
        workflow = (SCRIPT.parents[1] / ".github/workflows/fork_ci.yml").read_text()
        linux, macos = workflow.split("  linux:\n", 1)[1].split("  macos:\n", 1)
        for section, restore, compile_step in (
            (linux, "Restore Linux build cache", "Build test extension"),
            (macos, "Restore macOS build cache", "Check macOS Zed application"),
        ):
            guard = section.index("name: Invalidate restored workspace artifacts")
            self.assertLess(section.index(f"name: {restore}"), guard)
            self.assertLess(guard, section.index(f"name: {compile_step}"))
            guard_step = section[guard:].split("\n      - ", 1)[0]
            self.assertNotIn("continue-on-error", guard_step)
            self.assertNotIn("if:", guard_step)

    def test_cache_format_preserves_cargo_markers_and_excludes_markerless_legacy_keys(self):
        workflow = (SCRIPT.parents[1] / ".github/workflows/fork_ci.yml").read_text()
        self.assertNotIn("fork-ci-build-v2-", workflow)
        self.assertNotIn("fork-ci-build-v3-", workflow)
        self.assertIn("fork-ci-build-v4-", workflow)
        self.assertEqual(workflow.count("            target/CACHEDIR.TAG\n"), 4)
        self.assertEqual(workflow.count("            extensions/test-extension/target/CACHEDIR.TAG\n"), 2)

    def test_workflow_prunes_workspace_outputs_before_eligible_cache_saves(self):
        workflow = (SCRIPT.parents[1] / ".github/workflows/fork_ci.yml").read_text()
        linux, macos = workflow.split("  linux:\n", 1)[1].split("  macos:\n", 1)
        for section, last_check, save, extension in (
            (linux, "Build Zed", "Save Linux build cache", " --include-test-extension"),
            (macos, "Test managed Kotlin runtime and process cleanup", "Save macOS build cache", ""),
        ):
            prune = section.index("name: Remove workspace artifacts before caching")
            save_position = section.index(f"name: {save}")
            self.assertLess(section.index(f"name: {last_check}"), prune)
            self.assertLess(prune, save_position)
            prune_step = section[prune:save_position]
            self.assertIn("github.event_name != 'pull_request'", prune_step)
            self.assertIn("steps.build-cache.outputs.cache-hit != 'true'", prune_step)
            self.assertIn("!cancelled()", prune_step)
            self.assertIn(f"run: python3 script/ci-build-cache --target-dir target{extension}\n", prune_step)
            save_step = section[save_position:]
            self.assertIn("steps.prune-build-cache.outcome == 'success'", save_step)

    def test_real_cargo_rebuilds_stale_local_api_and_preserves_external_artifacts(self):
        cargo = subprocess.check_output(["rustup", "which", "cargo"], text=True).strip()
        rustc = subprocess.check_output(["rustup", "which", "rustc"], text=True).strip()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dependency, workspace = root / "dependency", root / "workspace"
            (dependency / "src").mkdir(parents=True)
            (dependency / "Cargo.toml").write_text('[package]\nname="ci_cached_dependency"\nversion="0.1.0"\nedition="2021"\n')
            (dependency / "src/lib.rs").write_text("pub fn value() -> u32 { 7 }")

            def git(*arguments):
                return subprocess.check_output(["git", "-C", str(dependency), *arguments], stderr=subprocess.DEVNULL, text=True).strip()

            git("init", "-q")
            git("add", ".")
            git("-c", "user.name=CI cache test", "-c", "user.email=cache@example.invalid", "commit", "-qm", "fixture")
            revision = git("rev-parse", "HEAD")
            workspace.mkdir()
            (workspace / "Cargo.toml").write_text('[workspace]\nmembers=["api","app"]\nexclude=["vendor/gpui"]\nresolver="2"\n')
            for name in ("api", "app"):
                package = workspace / name
                (package / "src").mkdir(parents=True)
                (package / "Cargo.toml").write_text(f'[package]\nname="ci_cache_{name}"\nversion="0.1.0"\nedition="2021"\n')
            with (workspace / "api/Cargo.toml").open("a") as manifest:
                manifest.write(f'\n[dependencies]\nci_cached_dependency={{git="{dependency.as_uri()}",rev="{revision}"}}\n')
            with (workspace / "app/Cargo.toml").open("a") as manifest:
                manifest.write('\n[dependencies]\nci_cache_api={path="../api"}\n')
            vendor = workspace / "vendor/gpui"
            (vendor / "api/src").mkdir(parents=True)
            (vendor / "Cargo.toml").write_text('[workspace]\nmembers=["api"]\nresolver="2"\n')
            (vendor / "api/Cargo.toml").write_text('[package]\nname="ci_vendored_api"\nversion="0.1.0"\nedition="2021"\n')
            vendor_source = vendor / "api/src/lib.rs"
            vendor_source.write_text("pub fn old_value() -> u32 { 11 }")
            vendor_mtime = vendor_source.stat().st_mtime_ns
            with (workspace / "api/Cargo.toml").open("a") as manifest:
                manifest.write('ci_vendored_api={path="../vendor/gpui/api"}\n')
            api_source = workspace / "api/src/lib.rs"
            app_source = workspace / "app/src/main.rs"
            api_source.write_text("pub fn old_api() -> u32 { ci_cached_dependency::value() + ci_vendored_api::old_value() }")
            app_source.write_text('fn main() { println!("{}", ci_cache_api::old_api()); }')
            original_mtime = api_source.stat().st_mtime_ns
            target = workspace / "target"
            extension_target = workspace / "extensions/test-extension/target"
            env = {**os.environ, "CARGO": cargo, "RUSTC": rustc,
                   "CARGO_HOME": str(root / "cargo"), "CARGO_TARGET_DIR": str(target),
                   "CARGO_NET_OFFLINE": "false"}

            def run(*arguments, check=True):
                result = subprocess.run([cargo, *arguments], cwd=workspace, env=env, check=False, capture_output=True, text=True)
                if check:
                    self.assertEqual(result.returncode, 0, result.stderr)
                return result

            run("generate-lockfile")
            run("generate-lockfile", "--manifest-path", str(vendor / "Cargo.toml"))
            env["CARGO_NET_OFFLINE"] = "true"
            self.assertFalse(target.exists())
            self.assertFalse(extension_target.exists())
            subprocess.run([sys.executable, str(SCRIPT), "--target-dir", str(target), "--include-test-extension"],
                           cwd=workspace, env=env, check=True, capture_output=True, text=True)
            for directory in (target, extension_target):
                self.assertTrue((directory / "CACHEDIR.TAG").is_file())
            sdk_version = target / "wasi-sdk/VERSION"
            sdk_version.parent.mkdir()
            sdk_version.write_text("34.0\n")
            run("build", "--offline", "--locked", "-p", "ci_cache_app")
            run("build", "--offline", "--locked", "-p", "ci_cache_api", "--target-dir", str(extension_target))
            run("build", "--offline", "--locked", "-p", "ci_cache_api", "--target-dir", str(extension_target), "--target", "wasm32-wasip2")
            application_artifacts = [path for path in target.rglob("ci_cache_app*")
                                     if path.is_file() and path.parent.name in ("deps", "out")
                                     and path.suffix in ("", ".exe")]
            self.assertEqual(len(application_artifacts), 1)
            local_artifacts = list(target.rglob("libci_cache_api-*.rlib"))
            local_artifacts += list(extension_target.rglob("libci_cache_api-*.rlib"))
            self.assertEqual(len(local_artifacts), 3)
            vendor_artifacts = list(target.rglob("libci_vendored_api-*.rlib"))
            vendor_artifacts += list(extension_target.rglob("libci_vendored_api-*.rlib"))
            self.assertEqual(len(vendor_artifacts), 3)
            external_artifacts = list(target.rglob("libci_cached_dependency-*.rlib"))
            external_artifacts += list(extension_target.rglob("libci_cached_dependency-*.rlib"))
            self.assertEqual(len(external_artifacts), 3)
            external_mtimes = {path: path.stat().st_mtime_ns for path in external_artifacts}

            for directory in (target, extension_target):
                snapshot = root / "saved-cache" / directory.relative_to(workspace)
                snapshot.mkdir(parents=True)
                shutil.copy2(directory / "CACHEDIR.TAG", snapshot / "CACHEDIR.TAG")
                for profile in (Path("debug"), Path("wasm32-wasip2/debug")):
                    for name in (".fingerprint", "build"):
                        source = directory / profile / name
                        if source.exists():
                            shutil.copytree(source, snapshot / profile / name)
                    dependencies = directory / profile / "deps"
                    if dependencies.exists():
                        destination = snapshot / profile / "deps"
                        destination.mkdir(parents=True, exist_ok=True)
                        for artifact in dependencies.iterdir():
                            if artifact.is_file() and artifact.suffix in (".rlib", ".rmeta", ".so", ".dylib", ".a", ".d"):
                                shutil.copy2(artifact, destination / artifact.name)
                shutil.rmtree(directory)
                shutil.copytree(snapshot, directory)
            sdk_version.parent.mkdir()
            sdk_version.write_text("34.0\n")

            vendor_source.write_text("pub fn new_value() -> u32 { 11 }")
            os.utime(vendor_source, ns=(vendor_mtime, vendor_mtime))
            api_source.write_text("pub fn new_api() -> u32 { ci_cached_dependency::value() + ci_vendored_api::new_value() }")
            os.utime(api_source, ns=(original_mtime, original_mtime))
            app_source.write_text('fn main() { println!("{}", ci_cache_api::new_api()); }')
            stale = run("build", "--offline", "--locked", "-p", "ci_cache_app", check=False)
            self.assertNotEqual(stale.returncode, 0)
            self.assertIn("cannot find function `new_api`", stale.stderr)

            marker = target / "CACHEDIR.TAG"
            cached_marker = marker.read_bytes()
            marker.unlink()
            refused = subprocess.run([sys.executable, str(SCRIPT), "--target-dir", str(target)],
                                     cwd=workspace, env=env, capture_output=True, text=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("CACHEDIR.TAG", refused.stderr)
            self.assertFalse(marker.exists())
            self.assertTrue(all(path.exists() for path in local_artifacts))
            marker.write_bytes(cached_marker)

            run("clean", "--locked", "--workspace", "--profile", "dev", "--target-dir", str(target))
            vendor_stale = run("build", "--offline", "--locked", "-p", "ci_cache_app", check=False)
            self.assertNotEqual(vendor_stale.returncode, 0)
            self.assertIn("cannot find function `new_value`", vendor_stale.stderr)
            self.assertTrue(all(path.exists() for path in vendor_artifacts))

            subprocess.run([sys.executable, str(SCRIPT), "--target-dir", str(target), "--include-test-extension"],
                           cwd=workspace, env=env, check=True, capture_output=True, text=True)
            self.assertTrue(all(not path.exists() for path in local_artifacts + vendor_artifacts))
            self.assertTrue(all(not path.exists() for path in application_artifacts))
            self.assertEqual(sdk_version.read_text(), "34.0\n")
            run("build", "--offline", "--locked", "-p", "ci_cache_app")
            self.assertEqual(subprocess.check_output([str(target / "debug/ci_cache_app")], text=True).strip(), "18")
            for path, mtime in external_mtimes.items():
                self.assertEqual(path.stat().st_mtime_ns, mtime)


if __name__ == "__main__":
    unittest.main()

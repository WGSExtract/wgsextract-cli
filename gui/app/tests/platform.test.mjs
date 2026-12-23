import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import nodePath from "node:path";
import test from "node:test";
import { localizationLabels, mergeTables, parseTomlStrings } from "../dist/shared/localization.js";

const { effectiveWebUIFont, isAppleOperatingSystem, isTauriRuntime, shouldRenderInPageBundleLoader } = await import("../dist/web/src/client/platform.js");

test("detects Apple operating systems for WebUI font selection", () => {
  assert.equal(isAppleOperatingSystem({ platform: "MacIntel", userAgent: "Mozilla/5.0" }), true);
  assert.equal(isAppleOperatingSystem({ platform: "iPhone", userAgent: "Mozilla/5.0" }), true);
  assert.equal(isAppleOperatingSystem({ platform: "Linux x86_64", userAgent: "Mozilla/5.0" }), false);
});

test("uses SF Pro automatically on Apple operating systems", () => {
  assert.equal(effectiveWebUIFont("system", { platform: "MacIntel" }), "sf-pro");
  assert.equal(effectiveWebUIFont("system", { platform: "iPad" }), "sf-pro");
  assert.equal(effectiveWebUIFont("system", { platform: "Linux x86_64" }), "system");
  assert.equal(effectiveWebUIFont("sfPro", { platform: "Linux x86_64" }), "sf-pro");
});

test("detects Tauri runtime globals for native desktop UI affordances", () => {
  assert.equal(isTauriRuntime({}), false);
  assert.equal(isTauriRuntime({ __WGSEXTRACT_GUI_TAURI__: true }), true);
  assert.equal(isTauriRuntime({ __TAURI_INTERNALS__: {} }), true);
  assert.equal(isTauriRuntime({ __TAURI__: {} }), true);
  assert.equal(shouldRenderInPageBundleLoader(undefined, {}), true);
  assert.equal(shouldRenderInPageBundleLoader(true, {}), false);
  assert.equal(shouldRenderInPageBundleLoader(undefined, { __WGSEXTRACT_GUI_TAURI__: true }), false);
  assert.equal(shouldRenderInPageBundleLoader(undefined, { __TAURI_INTERNALS__: {} }), false);
  assert.equal(shouldRenderInPageBundleLoader(undefined, { __TAURI__: {} }), false);
});

test("loads bundle distribution metadata", async () => {
  const directory = await mkdtemp(joinedPath(tmpdir(), "wgsextract-gui-bundle-metadata-"));
  try {
    await writeFile(joinedPath(directory, "manifest.json"), JSON.stringify({
      id: "metadata-bundle",
      displayName: "Metadata Bundle",
      version: "3.2.1",
    }));
    const { loadBundleMetadata, packageFileStem } = await import("../scripts/bundle-metadata.mjs");

    assert.deepEqual(await loadBundleMetadata(directory), {
      id: "metadata-bundle",
      displayName: "Metadata Bundle",
      version: "3.2.1",
    });
    assert.equal(packageFileStem("WGS Extract 0.3"), "WGS-Extract-0.3");
  } finally {
    await rm(directory, { force: true, recursive: true });
  }
});

test("Tauri distribution defaults include Linux distro packages", async () => {
  const {
    distributionBuildPlans,
    distributionPlanEnv,
    parseBundleList,
    platformBundles,
  } = await import("../scripts/tauri-build-dist.mjs");

  assert.deepEqual(platformBundles("darwin"), ["app", "dmg"]);
  assert.deepEqual(platformBundles("linux"), ["deb", "rpm", "appimage"]);
  assert.deepEqual(platformBundles("win32"), ["nsis"]);
  assert.deepEqual(parseBundleList(" deb, rpm,appimage "), ["deb", "rpm", "appimage"]);
  assert.deepEqual(distributionBuildPlans(["deb", "rpm"], "linux"), [
    { bundles: ["deb"], env: {} },
    { bundles: ["rpm"], env: {} },
  ]);
  assert.deepEqual(distributionBuildPlans(["app", "dmg"], "darwin"), [
    { bundles: ["app", "dmg"], env: {} },
  ]);
  assert.deepEqual(distributionBuildPlans(["nsis"], "win32"), [
    { bundles: ["nsis"], env: {} },
  ]);
  assert.deepEqual(
    distributionPlanEnv(
      { TAURI_PRODUCT_SUFFIX: "Custom WebUI", TAURI_CLEAN_RELEASE_BUNDLE: "0", EXAMPLE: "caller" },
      { bundles: ["deb"], env: {} },
      0,
    ),
    { TAURI_PRODUCT_SUFFIX: "Custom WebUI", TAURI_CLEAN_RELEASE_BUNDLE: "1", EXAMPLE: "caller" },
  );
  assert.deepEqual(
    distributionPlanEnv(
      { TAURI_PRODUCT_SUFFIX: "Custom WebUI", EXAMPLE: "caller" },
      { bundles: ["app"], env: {} },
      0,
    ),
    { TAURI_PRODUCT_SUFFIX: "Custom WebUI", TAURI_CLEAN_RELEASE_BUNDLE: "1", EXAMPLE: "caller" },
  );
  assert.deepEqual(
    distributionPlanEnv(
      { TAURI_CLEAN_RELEASE_BUNDLE: "1" },
      { bundles: ["rpm"], env: {} },
      1,
    ),
    { TAURI_CLEAN_RELEASE_BUNDLE: "0" },
  );
});

test("Tauri product name keeps public apps on base name", async () => {
  const { tauriProductName } = await import("../scripts/run-tauri.mjs");

  assert.equal(tauriProductName("WGSExtract"), "WGSExtract");
  assert.equal(tauriProductName("WGSExtract macOS WebUI"), "WGSExtract");
  assert.equal(tauriProductName("WGSExtract", "Ubuntu WebUI"), "WGSExtract Ubuntu WebUI");
  assert.equal(tauriProductName(" WGSExtract ", " Ubuntu WebUI "), "WGSExtract Ubuntu WebUI");
  assert.equal(tauriProductName("WGSExtract", "none"), "WGSExtract");
  assert.equal(tauriProductName("WGSExtract", "NONE"), "WGSExtract");
  assert.equal(tauriProductName("WGSExtract", "None"), "WGSExtract");
  assert.equal(tauriProductName("WGSExtract Windows WebUI", "none"), "WGSExtract");
  assert.equal(tauriProductName("WGSExtract Windows WebUI", "   "), "WGSExtract");
  assert.equal(tauriProductName(null), null);
  assert.equal(tauriProductName("   "), null);
});

test("debug Tauri builds get the development identifier, as the shell gives them the development data folder (#1548)", async () => {
  const { devAppIdentifier, isDevelopmentBuild } = await import("../scripts/run-tauri.mjs");
  const identifier = (argv) => devAppIdentifier("dev.wgsextract-gui", isDevelopmentBuild(argv));

  for (const argv of [["dev"], ["build", "--debug", "--no-bundle"], ["build", "-d"]]) {
    assert.equal(identifier(argv), "dev.wgsextract-gui.dev", argv.join(" "));
  }
  // Release builds share the installed app's identifier and data folder; arguments after -- are Cargo's.
  for (const argv of [["dev", "--release"], ["build"], ["build", "--", "-d"]]) {
    assert.equal(identifier(argv), "dev.wgsextract-gui", argv.join(" "));
  }
});

test("About dialog renders bundle and tool versions with clickable GitHub link", async () => {
  const previousWindow = globalThis.window;
  const previousLocalStorage = globalThis.localStorage;
  const localStorage = memoryStorage();
  globalThis.window = { WGSEXTRACT_GUI_APPLICATION_NAME: "WGS Extract GUI", WGSEXTRACT_GUI_APPLICATION_VERSION: "9.8.7" };
  globalThis.localStorage = localStorage;
  try {
    const { state } = await import("../dist/web/src/client/state.js");
    const { aboutVersionRows, githubURL, renderAboutDialog } = await import(`../dist/web/src/client/view/about.js?about=${Date.now()}`);
    const [english, french] = await Promise.all(["en", "fr"].map(async (locale) =>
      parseTomlStrings(await readFile(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url), "utf8"))));
    const catalog = mergeTables(english, french);
    state.labels = localizationLabels(catalog);
    state.manifest = {
      version: "0.3.5",
      setup: { steps: [{ toolName: "WGS Extract CLI", toolVersion: "v0.3.5" }] },
      uninstall: { steps: [] },
    };

    assert.deepEqual(aboutVersionRows({ wgsextractGuiVersion: state.applicationVersion, manifest: state.manifest }), [
      { label: catalog["app.desktop.about.appVersion"], value: "9.8.7" },
      { label: catalog["app.desktop.about.bundleVersion"], value: "0.3.5" },
      { label: catalog["app.desktop.about.toolVersion"], value: "WGS Extract CLI v0.3.5" },
    ]);
    const html = renderAboutDialog();
    assert.ok(html.includes(catalog["app.desktop.about.license"]));
    assert.ok(html.includes(catalog["app.desktop.menu.about"].replace("%{name}", "WGS Extract GUI")));
    assert.doesNotMatch(html, /MIT License/);
    assert.match(html, /WGS Extract CLI v0\.3\.5/);
    assert.match(html, new RegExp(`href="${githubURL}"[^>]+data-about-github`));
  } finally {
    if (previousWindow === undefined) {
      delete globalThis.window;
    } else {
      globalThis.window = previousWindow;
    }
    if (previousLocalStorage === undefined) {
      delete globalThis.localStorage;
    } else {
      globalThis.localStorage = previousLocalStorage;
    }
  }
});

test("Tauri updater config remains valid when updates are not configured", async () => {
  const { tauriUpdaterPluginConfig } = await import("../scripts/run-tauri.mjs");

  assert.deepEqual(tauriUpdaterPluginConfig({}), { pubkey: "", endpoints: [] });
  assert.deepEqual(
    tauriUpdaterPluginConfig({
      TAURI_UPDATER_PUBKEY: "public-key",
      TAURI_UPDATER_ENDPOINTS: "https://example.test/latest.json,https://example.test/beta.json",
      TAURI_UPDATER_WINDOWS_INSTALL_MODE: "quiet",
    }),
    {
      pubkey: "public-key",
      endpoints: ["https://example.test/latest.json", "https://example.test/beta.json"],
      windows: { installMode: "quiet" },
    },
  );
});

test("Tauri grants IPC only to the exact backend origin and only the commands the page uses", async () => {
  const main = await readFile(new URL("../web/packagers/tauri/src/main.rs", import.meta.url), "utf8");
  const buildScript = await readFile(new URL("../web/packagers/tauri/build.rs", import.meta.url), "utf8");
  const config = JSON.parse(await readFile(new URL("../web/packagers/tauri/tauri.conf.json", import.meta.url), "utf8"));
  const capability = main.slice(main.indexOf('CapabilityBuilder::new("backend-webui")'), main.indexOf(")?;", main.indexOf('CapabilityBuilder::new("backend-webui")')));

  assert.ok(capability, "the backend capability is built at runtime once the port is known");
  assert.match(main, /let origin = format!\("http:\/\/127\.0\.0\.1:\{port\}"\);/);
  assert.match(capability, /\.remote\(origin\.clone\(\)\)/);
  assert.deepEqual([...capability.matchAll(/\.permission\("([^"]+)"\)/g)].map((match) => match[1]), [
    "core:event:allow-listen",
    "core:event:allow-unlisten",
    "allow-gfc-report-rendered",
    "allow-gfc-set-native-strings",
    "allow-gfc-update-check",
    "allow-gfc-update-check-from-menu",
    "allow-gfc-update-download",
    "allow-gfc-update-install",
  ]);
  assert.doesNotMatch(main, /updater:default/);
  await assert.rejects(readFile(new URL("../web/packagers/tauri/capabilities/main.json", import.meta.url)), { code: "ENOENT" });
  assert.equal(config.app.security.capabilities, undefined);
  for (const command of ["gfc_report_rendered", "gfc_set_native_strings", "gfc_update_check", "gfc_update_check_from_menu", "gfc_update_download", "gfc_update_install"]) {
    assert.match(buildScript, new RegExp(`"${command}"`));
  }
});

test("Tauri hands the API token to Node and its own page without argv", async () => {
  const backend = await readFile(new URL("../web/packagers/tauri/src/backend.rs", import.meta.url), "utf8");
  const main = await readFile(new URL("../web/packagers/tauri/src/main.rs", import.meta.url), "utf8");

  assert.match(backend, /\.env\("GFC_API_TOKEN", launch\.api_token\)/);
  assert.match(backend, /\.args\(\["--port", "0", "--host", "127\.0\.0\.1", "--bundle"\]\)/);
  assert.doesNotMatch(backend, /\.arg\([^)]*token/i);
  assert.match(main, /if \(location\.origin !== \{js_origin\}\) \{\{\s*return;/);
  assert.match(main, /js_origin = serde_json::to_string\(&origin\)/);
});

test("Tauri hands test harnesses the token only next to the port file they asked for", async () => {
  const main = await readFile(new URL("../web/packagers/tauri/src/main.rs", import.meta.url), "utf8");
  const lifecycle = await readFile(new URL("../../scripts/validate-windows-tauri-lifecycle.ps1", import.meta.url), "utf8");
  const harness = main.slice(main.indexOf("fn write_test_harness_files"), main.indexOf("fn write_private_file"));

  assert.match(harness, /let Some\(path\) = env::var_os\(PORT_FILE_ENV\)[^;]*else \{\s*return Ok\(\(\)\);/);
  assert.ok(harness.indexOf('push(".token")') < harness.indexOf("fs::write(path"), "token file is written before the port file");
  assert.match(main, /OpenOptionsExt::mode\(&mut options, 0o600\)/);
  assert.match(lifecycle, /\$TokenFile = "\$PortFile\.token"/);
  assert.match(lifecycle, /TryAddWithoutValidation\("x-gfc-token",\s*\$Token\)/);
});

test("issue #3008: a failed Tauri launch saves its reason and stops the backend before the app ends", async () => {
  const source = (name) => readFile(new URL(`../web/packagers/tauri/src/${name}`, import.meta.url), "utf8").catch(() => "");
  const main = await source("main.rs");
  const failure = await source("startup_failure.rs");
  const wrapper = failure.slice(failure.indexOf("fn recording"), failure.indexOf("fn save"));

  // All of setup is covered, window creation included: nothing it does with `?` escapes the wrapper.
  assert.match(main, /\.setup\(startup_failure::recording\(/);
  assert.equal([...main.matchAll(/\.setup\(/g)].length, 1);
  assert.match(failure, /app\.path\(\)\.app_log_dir\(\)/);
  assert.ok(
    wrapper.indexOf("save(app") > 0 && wrapper.indexOf("save(app") < wrapper.indexOf("backend.terminate()"),
    "the reason is saved before the wait for the backend to stop",
  );
  // Left to Tauri's panic, a launch that fails before it has a window never ends on Windows.
  assert.match(failure, /const EXIT_CODE: i32 = 101;/);
  assert.match(wrapper, /backend\.terminate\(\);\s*\}\s*exit\(EXIT_CODE\);/);
  assert.match(main, /let exit = \|code\| std::process::exit\(code\);/);
});

test("Tauri updater menu follows platform menu conventions", async () => {
  const menuRs = await readFile(new URL("../web/packagers/tauri/src/menu.rs", import.meta.url), "utf8");
  const mainRs = await readFile(new URL("../web/packagers/tauri/src/main.rs", import.meta.url), "utf8");

  assert.doesNotMatch(menuRs, /Submenu::with_items\(app, "Updates"/);
  assert.match(menuRs, /#\[cfg\(target_os = "macos"\)\]\s+let application =\s*mac_application_menu/);
  assert.match(menuRs, /Submenu::with_items\(\s*app,\s*name,\s*true,\s*&\[\s*&about,\s*check_for_updates/);
  assert.match(menuRs, /#\[cfg\(not\(target_os = "macos"\)\)\]\s+file_items\.push\(&check_for_updates\)/);
  // Neither the Trash nor a Linux package manager removes what setup put in the home folder; the File
  // menu has the app's Uninstall everywhere but Windows, whose NSIS uninstaller does it.
  assert.match(menuRs, /#\[cfg\(not\(windows\)\)\]\s+file_items\.push\(&uninstall\)/);
  assert.match(mainRs, /cfg!\(not\(windows\)\) && env_flag\(app_uninstall::AUTO_RUN_UNINSTALL_ENV\)/);
  assert.match(mainRs, /mod menu;/);
  assert.match(mainRs, /app_uninstall::UNINSTALL_MENU_ID => app_uninstall::request_uninstall\(app\)/);
});

test("Tauri child env keeps macOS signing identity aligned", async () => {
  const { effectiveMacOSSigningIdentity, tauriChildEnv } = await import("../scripts/run-tauri.mjs");
  const env = {
    APPLE_SIGNING_IDENTITY: "",
    TAURI_MACOS_SIGNING_IDENTITY: "-",
  };

  assert.equal(effectiveMacOSSigningIdentity(env, {}), "-");
  assert.deepEqual(tauriChildEnv(env, "darwin", {}), {
    APPLE_SIGNING_IDENTITY: "-",
    TAURI_MACOS_SIGNING_IDENTITY: "-",
  });
  assert.deepEqual(tauriChildEnv(env, "linux", {}), env);

  const appleOnlyEnv = { APPLE_SIGNING_IDENTITY: "Developer ID Application: Example" };
  assert.equal(effectiveMacOSSigningIdentity(appleOnlyEnv, {}), "Developer ID Application: Example");
  assert.deepEqual(tauriChildEnv(appleOnlyEnv, "darwin", {}), {
    APPLE_SIGNING_IDENTITY: "Developer ID Application: Example",
    TAURI_MACOS_SIGNING_IDENTITY: "Developer ID Application: Example",
  });

  assert.equal(effectiveMacOSSigningIdentity({}, {}), "");
  assert.deepEqual(tauriChildEnv({}, "darwin", {}), {});

  const devConfig = { apple: { signing: { signing_identity: "Developer ID Application: Local" } } };
  assert.equal(effectiveMacOSSigningIdentity({}, devConfig), "Developer ID Application: Local");
  assert.equal(effectiveMacOSSigningIdentity(appleOnlyEnv, devConfig), "Developer ID Application: Example");
});

test("render scroll state restores only matching containers", async () => {
  const { captureScrollState, restoreScrollState } = await import("../dist/web/src/client/scroll-state.js");
  const original = { scrollLeft: 13, scrollTop: 377 };
  const replacement = { scrollLeft: 0, scrollTop: 0 };
  const other = { scrollLeft: 0, scrollTop: 0 };
  const snapshot = captureScrollState(original, "settings");

  assert.deepEqual(snapshot, { key: "settings", left: 13, top: 377 });
  assert.equal(restoreScrollState(other, snapshot, "fastq"), false);
  assert.deepEqual(other, { scrollLeft: 0, scrollTop: 0 });
  assert.equal(restoreScrollState(replacement, snapshot, "settings"), true);
  assert.deepEqual(replacement, { scrollLeft: 13, scrollTop: 377 });
});

test("Tauri NSIS uninstall leaves deleting the app's data folder to the uninstall steps, which keep a workspace in it", async () => {
  const config = JSON.parse(await readFile(new URL("../web/packagers/tauri/tauri.conf.json", import.meta.url), "utf8"));
  const hooks = await readFile(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url), "utf8");
  const preUninstall = hooks.slice(hooks.indexOf("!macro NSIS_HOOK_PREUNINSTALL"), hooks.indexOf("!macro NSIS_HOOK_POSTUNINSTALL"));
  const appDataBlock = preUninstall.slice(preUninstall.indexOf("${If} $DeleteAppDataCheckboxState = 1"));

  assert.equal(config.bundle.windows.nsis.installerHooks, "nsis-hooks.nsh");
  assert.match(appDataBlock, /StrCpy \$3 "--remove-app-data"/);
  // The app's data folder (WGSExtract-gui) isn't named for the identifier, so the folders Tauri's template
  // deletes after this hook (the webview's and the logs') never hold a workspace: it may delete them.
  assert.notEqual(config.identifier, "WGSExtract-gui");
  assert.doesNotMatch(appDataBlock, /StrCpy \$DeleteAppDataCheckboxState 0/);
  assert.doesNotMatch(preUninstall, /--app-data-name|\$\{BUNDLEID\}/);
  assert.doesNotMatch(hooks, /RmDir \/r "\$(LOCAL)?APPDATA\\\$\{BUNDLEID\}"/);
});

test("Tauri NSIS install removes an app up to 0.8.6 left in another folder, under its old identifier's key", async () => {
  const hooks = await readFile(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url), "utf8");
  const preInstall = hooks.slice(hooks.indexOf("!macro NSIS_HOOK_PREINSTALL"), hooks.indexOf("!macro NSIS_HOOK_PREUNINSTALL"));

  assert.match(preInstall, /ReadRegStr \$R9 SHCTX "Software\\guiforcli\\\$\{PRODUCTNAME\}" ""/);
  // As an update: the old uninstaller then leaves what setup installed, which the new app moves itself.
  assert.match(preInstall, /ExecWait '"\$R9\\uninstall\.exe" \/S \/UPDATE _\?=\$R9'/);
  assert.match(preInstall, /DeleteRegKey SHCTX "Software\\guiforcli\\\$\{PRODUCTNAME\}"/);
});

test("Tauri NSIS installs for every user or for one, and an install for every user replaces one for this user", async () => {
  const config = JSON.parse(await readFile(new URL("../web/packagers/tauri/tauri.conf.json", import.meta.url), "utf8"));
  const hooks = await readFile(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url), "utf8");
  const preInstall = hooks.slice(hooks.indexOf("!macro NSIS_HOOK_PREINSTALL"), hooks.indexOf("!macro NSIS_HOOK_POSTINSTALL"));
  const migration = preInstall.slice(preInstall.indexOf('${If} $MultiUser.InstallMode == "AllUsers"'));

  assert.equal(config.bundle.windows.nsis.installMode, "both");
  assert.match(migration, /ReadRegStr \$R8 HKCU "\$\{MANUPRODUCTKEY\}" ""/);
  // As an update: the per-user copy's tools and the user's data stay for the app to keep using.
  assert.match(migration, /ExecWait '"\$R8\\uninstall\.exe" \/S \/UPDATE _\?=\$R8'/);
  assert.match(migration, /DeleteRegKey HKCU "\$\{UNINSTKEY\}"/);
  assert.match(migration, /SetShellVarContext current[\s\S]*Delete "\$SMPROGRAMS\\\$\{PRODUCTNAME\}\.lnk"[\s\S]*SetShellVarContext all/);
});

test("Windows installer lifecycle runs installed for every user, for the current user, and over a per-user copy", async () => {
  const lifecycle = await readFile(new URL("../../scripts/validate-windows-tauri-lifecycle.ps1", import.meta.url), "utf8");
  const workflow = await readFile(new URL("../../../.github/workflows/gui-tauri-installer.yml", import.meta.url), "utf8");

  // installMode "both": the installer takes MultiUser.nsh's scope flags, and its folder depends on the scope.
  // The AllUsers runs pass none, so an elevated administrator's default must be an install for every user,
  // over a 0.14 copy too.
  assert.match(lifecycle, /\$arguments = if \(\$DefaultScope\) \{ "\/S" \} else \{ "\/S \/\$Scope" \}/);
  assert.match(lifecycle, /\$InstallWithDefaultScope = \$InstallScope -eq "AllUsers"\r?\n/);
  // The upgrade starts from the last published 0.14 installer, and keeps the user's app data and runtime.
  assert.match(lifecycle, /\$LegacyReleaseLine = "0\.14"/);
  assert.match(lifecycle, /& gh release download \$tags\[0\]/);
  // The 0.14 copy's setup runs first, so its uninstall would remove the runtime if the upgrade didn't pass /UPDATE.
  assert.match(lifecycle, /Invoke-Stage -Name "install-legacy-release"[\s\S]*Invoke-Stage -Name "legacy-setup"[\s\S]*Invoke-Stage -Name "write-user-data-markers"[\s\S]*Invoke-Stage -Name "install"[\s\S]*Invoke-Stage -Name "current-user-copy-replaced"/);
  assert.match(lifecycle, /function Assert-CurrentUserCopyReplaced \{[\s\S]*Assert-RuntimeInstalled[\s\S]*\n\}/);
  assert.match(lifecycle, /\(Join-Path \$AppDataDirectory "lifecycle-marker\.txt"\),\s*\(Join-Path \$Runtime "lifecycle-marker\.txt"\)/);
  assert.match(lifecycle, /Install-App -Scope \$InstallScope -Directory \$InstallDirectory -DefaultScope:\$InstallWithDefaultScope/);
  // Run in place of the self-copying uninstaller, so the lifecycle waits for the uninstall to finish.
  assert.match(lifecycle, /-ArgumentString "\/S \/\$Scope _\?=\$Directory"/);
  assert.match(lifecycle, /\$AllUsersInstallDirectory = Join-Path \$env:ProgramFiles \$ProductName/);
  assert.match(lifecycle, /\$CurrentUserInstallDirectory = Join-Path \$env:LOCALAPPDATA "Programs\\\$ProductName"/);
  const runs = [...workflow.matchAll(/validate-windows-tauri-lifecycle\.ps1 (.*)/g)].map((match) => match[1]);
  // An administrator's default first, as the release preflight's runner is one.
  assert.match(runs[0], /-InstallScope AllUsers(?! -ReplaceCurrentUserInstall)/);
  assert.ok(runs.some((args) => /-InstallScope CurrentUser/.test(args)));
  assert.ok(runs.some((args) => /-InstallScope AllUsers -ReplaceCurrentUserInstall/.test(args)));
});

test("Tauri NSIS asks before turning on long paths, only on a new install for every user", async () => {
  const hooks = await readFile(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url), "utf8");
  const postInstall = hooks.slice(hooks.indexOf("!macro NSIS_HOOK_POSTINSTALL"), hooks.indexOf("!macro NSIS_HOOK_PREUNINSTALL"));

  assert.match(postInstall, /\$\{If\} \$UpdateMode <> 1\s+\$\{AndIf\} \$MultiUser\.InstallMode == "AllUsers"/);
  // A silent install never changes the computer's settings.
  assert.match(postInstall, /MessageBox MB_ICONQUESTION\|MB_YESNO "Turn on Windows long paths\?[^`]*\/SD IDNO IDYES/);
  assert.match(postInstall, /WriteRegDWORD HKLM "SYSTEM\\CurrentControlSet\\Control\\FileSystem" "LongPathsEnabled" 1/);
});

test("Tauri NSIS uninstall always removes the install dir and per-user productName leftover", async () => {
  const hooks = await readFile(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url), "utf8");

  assert.match(hooks, /Delete \/REBOOTOK "\$INSTDIR\\uninstall\.exe"/);
  assert.match(hooks, /RmDir \/REBOOTOK "\$INSTDIR"/);
  assert.match(hooks, /RmDir \/REBOOTOK "\$LOCALAPPDATA\\\$\{PRODUCTNAME\}"/);
  assert.match(hooks, /RmDir \/REBOOTOK "\$LOCALAPPDATA\\Programs\\\$\{PRODUCTNAME\}"/);

  const postUninstall = hooks.slice(hooks.indexOf("!macro NSIS_HOOK_POSTUNINSTALL"));
  const updateGuardIndex = postUninstall.indexOf("$UpdateMode <> 1");
  const uninstallExeIndex = postUninstall.indexOf("Delete /REBOOTOK \"$INSTDIR\\uninstall.exe\"");
  assert.ok(updateGuardIndex >= 0 && uninstallExeIndex > updateGuardIndex,
    "install-dir cleanup must be guarded by $UpdateMode but not by $DeleteAppDataCheckboxState");
  assert.ok(!postUninstall.includes("$DeleteAppDataCheckboxState"),
    "install-dir cleanup must not depend on the $DeleteAppDataCheckboxState branch");
});

test("issue #2999: Tauri NSIS uninstall removes earlier versions' listed files and the install record, without following links", async () => {
  const hooks = await readFile(new URL("../web/packagers/tauri/nsis-hooks.nsh", import.meta.url), "utf8");
  const lifecycle = await readFile(new URL("../../scripts/validate-windows-tauri-lifecycle.ps1", import.meta.url), "utf8");
  const preUninstall = hooks.slice(hooks.indexOf("!macro NSIS_HOOK_PREUNINSTALL"), hooks.indexOf("!macro NSIS_HOOK_POSTUNINSTALL"));
  const postUninstall = hooks.slice(hooks.indexOf("!macro NSIS_HOOK_POSTUNINSTALL"));

  // No file is the app's because of the folder it is in: a user can keep even their workspace there.
  assert.doesNotMatch(hooks, /^\s*(RmDir \/r\s|FindFirst|Function un\.)/im);
  assert.match(preUninstall, /nsExec::ExecToLog '"\$INSTDIR\\wgsextractd\.exe" remove-package-files "\$INSTDIR\\\."'/);
  // Links go in every mode, before Tauri deletes anything through them.
  assert.match(preUninstall, /\n {2}\$\{EndIf\}\n\n {2}!include "\$\{PACKAGEFOLDERS\}"\n/);
  assert.match(hooks, /!macro UnlinkFolder folder[\s\S]*?RmDir "\$INSTDIR\\\$\{folder\}"[\s\S]*?SetErrorLevel 2\s+Abort/);
  // Only this install's record, and before the hook switches to the current user's keys.
  assert.match(postUninstall, /ReadRegStr \$0 SHCTX "\$\{MANUPRODUCTKEY\}" ""\s+\$\{If\} \$0 == \$INSTDIR\s+DeleteRegKey SHCTX "\$\{MANUPRODUCTKEY\}"[\s\S]*SetShellVarContext current/);
  // The installed run fails on what the uninstaller leaves instead of clearing it first.
  const uninstallApp = lifecycle.slice(lifecycle.indexOf("function Uninstall-App {"), lifecycle.indexOf("function Get-ExistingInstalls"));
  assert.match(uninstallApp, /The uninstaller left \$InstallDirectory/);
  assert.match(uninstallApp, /Assert-NotExists[\s\S]*\$Runtime,[\s\S]*\$InstallLocationKeyPath[\s\S]*Assert-Exists -Paths \$UserFiles/);
  assert.doesNotMatch(uninstallApp, /Remove-Tree/);
});

function joinedPath(...parts) {
  return parts.join(process.platform === "win32" ? "\\" : "/");
}

function memoryStorage() {
  const values = new Map();
  return {
    getItem(key) {
      return values.has(key) ? values.get(key) : null;
    },
    setItem(key, value) {
      values.set(key, String(value));
    },
    removeItem(key) {
      values.delete(key);
    },
  };
}

async function assertDevReloadWatchesNestedDirectory(options = {}) {
  const tempRoot = await mkdtemp(nodePath.join(tmpdir(), "wgsextract-gui-dev-reload-"));
  let closeWatcher = () => {};
  try {
    const distRoot = nodePath.join(tempRoot, "dist");
    const webRoot = nodePath.join(tempRoot, "web");
    const nestedClientRoot = nodePath.join(distRoot, "web", "src", "client", "view");
    await mkdir(nestedClientRoot, { recursive: true });
    await mkdir(nodePath.join(distRoot, "shared"), { recursive: true });
    await mkdir(webRoot, { recursive: true });

    const response = new MockSseResponse();
    const devReload = createDevReload({ enabled: true, distRoot, webRoot, ...options });
    const readyEvent = response.nextWriteContaining("event: ready");
    devReload.addClient(response);
    assert.ok(devReload.instanceId);
    assert.equal(await readyEvent, `event: ready\ndata: ${devReload.instanceId}\n\n`);
    let watcherRegistered = false;
    devReload.watcherReady.then(() => {
      watcherRegistered = true;
    });
    await Promise.resolve();
    assert.equal(watcherRegistered, false);

    closeWatcher = devReload.installWatcher();
    await devReload.watcherReady;
    assert.equal(watcherRegistered, true);

    const reloadEvent = await triggerReloadUntilReceived(
      response,
      nodePath.join(nestedClientRoot, "actions.js"),
      { timeoutMs: 10_000, retryIntervalMs: 150 },
    );

    assert.match(reloadEvent, /data: changed/);
  } finally {
    closeWatcher();
    await rm(tempRoot, { recursive: true, force: true, maxRetries: 3 });
  }
}

async function triggerReloadUntilReceived(response, targetPath, { timeoutMs = 10_000, retryIntervalMs = 150 } = {}) {
  const controller = new AbortController();
  let settled = false;
  let wakeLoop = () => {};
  const reloadEvent = response.nextWriteContaining("event: reload", timeoutMs, controller.signal);
  const onSettled = () => {
    settled = true;
    wakeLoop();
  };
  reloadEvent.then(onSettled, onSettled);

  let attempt = 0;
  try {
    while (!settled) {
      attempt += 1;
      // Vary length on every write so both fs.watch and mtime/size polling detect a change.
      try {
        await writeFile(targetPath, `changed-${attempt}-${"x".repeat(attempt)}\n`);
      } catch (error) {
        if (!isTransientWindowsWriteError(error)) {
          throw error;
        }
      }
      if (settled) {
        break;
      }
      await new Promise((resolve) => {
        const timer = setTimeout(() => {
          wakeLoop = () => {};
          resolve();
        }, retryIntervalMs);
        wakeLoop = () => {
          clearTimeout(timer);
          wakeLoop = () => {};
          resolve();
        };
      });
    }
    return await reloadEvent;
  } finally {
    controller.abort();
  }
}

function isTransientWindowsWriteError(error) {
  const code = error && typeof error === "object" && "code" in error ? error.code : undefined;
  return code === "EBUSY" || code === "EPERM" || code === "EACCES";
}

class MockSseResponse extends EventEmitter {
  writeHead() {}

  write(chunk) {
    this.emit("write", String(chunk));
    return true;
  }

  nextWriteContaining(fragment, timeoutMs = 1_000, signal = undefined) {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(signal.reason ?? new Error(`Aborted waiting for ${fragment}`));
        return;
      }
      const cleanup = () => {
        clearTimeout(timer);
        this.off("write", onWrite);
        signal?.removeEventListener("abort", onAbort);
      };
      const onAbort = () => {
        cleanup();
        reject(signal?.reason ?? new Error(`Aborted waiting for ${fragment}`));
      };
      const timer = setTimeout(() => {
        cleanup();
        reject(new Error(`Timed out waiting for ${fragment} after ${timeoutMs}ms`));
      }, timeoutMs);
      const onWrite = (chunk) => {
        if (!chunk.includes(fragment)) {
          return;
        }
        cleanup();
        resolve(chunk);
      };
      this.on("write", onWrite);
      signal?.addEventListener("abort", onAbort, { once: true });
    });
  }
}

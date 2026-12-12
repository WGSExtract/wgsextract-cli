#![cfg_attr(
    all(not(debug_assertions), not(feature = "bench-console")),
    windows_subsystem = "windows"
)]

use std::{
    env, fs,
    net::TcpListener,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Instant,
};

use app_update::native_dialog::gfc_update_check_from_menu;
use app_update::{
    env_duration_seconds, env_flag, env_flag_or, gfc_update_check, gfc_update_download,
    gfc_update_install, AUTO_ACCEPT_UPDATE_ENV, AUTO_UPDATE_ACTION_DELAY_SECONDS_ENV,
    AUTO_UPDATE_DELAY_SECONDS_ENV, AUTO_UPDATE_ENV, E2E_STEP_DELAY_SECONDS_ENV,
};
use backend::{
    resolve_bundled_daemon_path, resolve_explicit_daemon_path, resolve_users_workspace_dir,
    BackendLaunch, BackendProcess,
};
use tauri::{ipc::CapabilityBuilder, Manager, WebviewUrl, WebviewWindowBuilder};

#[cfg(any(target_os = "macos", all(test, unix)))]
mod app_trash;
mod app_uninstall;
mod app_update;
mod backend;
mod menu;
mod native_picker;
mod native_strings;
#[cfg(target_os = "macos")]
mod network_cost;
mod update_e2e_overlay;

use menu::{
    app_menu, app_name, request_about, request_check_for_updates, request_load_bundle,
    ABOUT_MENU_ID, CHECK_FOR_UPDATES_MENU_ID, LOAD_BUNDLE_MENU_ID,
};
use native_picker::start_native_picker_listener;
use native_strings::{gfc_set_native_strings, NativeLocale, NativeStrings};

const PORT_FILE_ENV: &str = "GFC_PORT_FILE";

struct StartupClock {
    started_at: Instant,
    rendered: AtomicBool,
}

/// Reported once by the page's initialization script when the app has rendered (startup benchmarks).
#[tauri::command]
fn gfc_report_rendered(clock: tauri::State<'_, StartupClock>, page_ms: f64) {
    if clock.rendered.swap(true, Ordering::SeqCst) {
        return;
    }
    println!("metric webAppRenderedInPage_ms={page_ms:.1}");
    print_metric(clock.started_at, "webAppRendered");
}

#[derive(Debug, Default, PartialEq, Eq)]
struct LaunchOptions {
    ui_override: Option<&'static str>,
    daemon: Option<DaemonSelection>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum DaemonSelection {
    Bundled,
    Explicit(PathBuf),
}

fn parse_launch_options(
    mut args: impl Iterator<Item = std::ffi::OsString>,
) -> Result<LaunchOptions, &'static str> {
    let mut options = LaunchOptions::default();
    while let Some(argument) = args.next() {
        if argument == "--" {
            break;
        }
        if argument == "--ui" {
            if options.ui_override.is_some() {
                return Err("Specify --ui at most once.");
            }
            options.ui_override = Some(
                match args.next().as_deref().and_then(std::ffi::OsStr::to_str) {
                    Some("classic") => "classic",
                    Some("next") => "next",
                    _ => return Err("--ui must be followed by 'classic' or 'next'."),
                },
            );
        } else if argument == "--daemon" {
            if options.daemon.is_some() {
                return Err("Specify --daemon or --daemon-path at most once.");
            }
            options.daemon = Some(DaemonSelection::Bundled);
        } else if argument == "--daemon-path" {
            if options.daemon.is_some() {
                return Err("Specify --daemon or --daemon-path at most once.");
            }
            let Some(path) = args.next() else {
                return Err("--daemon-path must be followed by a path to wgsextractd.");
            };
            if path.is_empty() {
                return Err("--daemon-path must not be empty.");
            }
            options.daemon = Some(DaemonSelection::Explicit(PathBuf::from(path)));
        } else if let Some(raw) = argument.to_str().and_then(|s| s.strip_prefix("--daemon=")) {
            if options.daemon.is_some() {
                return Err("Specify --daemon or --daemon-path at most once.");
            }
            if raw.is_empty() {
                return Err("--daemon= must specify a path to wgsextractd.");
            }
            options.daemon = Some(DaemonSelection::Explicit(PathBuf::from(raw)));
        }
    }
    Ok(options)
}

fn main() {
    #[cfg(target_os = "macos")]
    if env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("--network-cost")) {
        network_cost::print_snapshot();
        return;
    }
    let launch_options = match parse_launch_options(env::args_os().skip(1)) {
        Ok(options) => options,
        Err(error) => {
            eprintln!("{error}");
            std::process::exit(2);
        }
    };
    let ui_override = launch_options.ui_override;
    let daemon_selection = launch_options.daemon;

    // signal-hook only wakes a listener in the signal handler; Tauri and the
    // backend are touched from normal threads, never from signal context.
    #[cfg(unix)]
    let mut signals = signal_hook::iterator::Signals::new([libc::SIGINT, libc::SIGTERM])
        .expect("could not register shutdown signals");

    let started_at = Instant::now();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![
            gfc_report_rendered,
            gfc_set_native_strings,
            gfc_update_check,
            gfc_update_download,
            gfc_update_install,
            gfc_update_check_from_menu
        ])
        .menu(|app| app_menu(app, &NativeStrings::default(), false))
        .on_menu_event(|app, event| {
            match event.id().as_ref() {
                ABOUT_MENU_ID => request_about(app),
                CHECK_FOR_UPDATES_MENU_ID => request_check_for_updates(app),
                LOAD_BUNDLE_MENU_ID => request_load_bundle(app),
                #[cfg(target_os = "macos")]
                menu::QUIT_MENU_ID => app.exit(0),
                app_uninstall::UNINSTALL_MENU_ID => app_uninstall::request_uninstall(app),
                _ => {}
            }
        })
        .manage(BackendProcess::new())
        .manage(NativeLocale::default())
        .manage(StartupClock {
            started_at,
            rendered: AtomicBool::new(false),
        })
        .setup(move |app| {
            print_metric(started_at, "appSetupStarted");
            let paths = AppPaths::resolve(app, daemon_selection.as_ref())?;
            let settings_file =
                app_update::UpdateNetworkSettingsFile::resolve(app.handle(), &paths)?;
            let home_dir = app.path().home_dir().ok();
            let workspace_dir = resolve_users_workspace_dir(
                &paths.bundle_root,
                &settings_file.0,
                &paths.app_data_name,
                home_dir.as_deref(),
            );
            let app_settings_path = settings_file.0.clone();
            app.manage(settings_file);
            app.manage(paths.clone());
            let application_name = app_name(app);
            let application_version = app_version(app);
            let api_token = random_token(32)?;
            let picker_listener = TcpListener::bind(("127.0.0.1", 0))?;
            let picker_port = picker_listener.local_addr()?.port();
            start_native_picker_listener(picker_listener, app.handle().clone(), api_token.clone());
            let (node_pid, port) = app.state::<BackendProcess>().launch(BackendLaunch {
                paths: &paths,
                picker_port,
                application_name: &application_name,
                application_version: &application_version,
                api_token: &api_token,
                ui_override,
                daemon_path: paths.daemon_path.as_deref(),
                app_settings_file: Some(&app_settings_path),
                workspace_dir: Some(&workspace_dir),
            })?;
            println!("node_pid={node_pid}");
            print_metric(started_at, "nodeProcessStarted");
            print_metric(started_at, "serverRootReady");
            write_test_harness_files(port, &api_token)?;

            let origin = format!("http://127.0.0.1:{port}");
            // IPC is granted to the exact backend origin only, and only what the page uses.
            app.add_capability(
                CapabilityBuilder::new("backend-webui")
                    .remote(origin.clone())
                    .window("main")
                    .permission("core:event:allow-listen")
                    .permission("core:event:allow-unlisten")
                    .permission("allow-gfc-report-rendered")
                    .permission("allow-gfc-set-native-strings")
                    .permission("allow-gfc-update-check")
                    .permission("allow-gfc-update-check-from-menu")
                    .permission("allow-gfc-update-download")
                    .permission("allow-gfc-update-install"),
            )?;
            let overlay_script = update_e2e_overlay::script(&application_name, &application_version);
            // The page applies network consent, the launch setting and Privacy mode. By default
            // only release builds support checks at startup; this override is for testing.
            let auto_update = env_flag_or(AUTO_UPDATE_ENV, !cfg!(debug_assertions));
            let auto_accept_update = env_flag(AUTO_ACCEPT_UPDATE_ENV);
            let auto_update_delay_seconds =
                env_duration_seconds(AUTO_UPDATE_DELAY_SECONDS_ENV).as_secs();
            let auto_update_action_delay_seconds =
                if env::var_os(AUTO_UPDATE_ACTION_DELAY_SECONDS_ENV).is_some() {
                    env_duration_seconds(AUTO_UPDATE_ACTION_DELAY_SECONDS_ENV)
                } else {
                    env_duration_seconds(E2E_STEP_DELAY_SECONDS_ENV)
                }
                .as_secs();
            let init_script = format!(
                r##"
                (() => {{
                  if (location.origin !== {js_origin}) {{
                    return;
                  }}
                  window.__WGSEXTRACT_GUI_TAURI__ = true;
                  Object.defineProperty(window, "__GFC_API_TOKEN__", {{ value: {js_api_token}, writable: false, configurable: false }});
                  window.WGSEXTRACT_GUI_APPLICATION_NAME = {js_application_name};
                  window.WGSEXTRACT_GUI_APPLICATION_VERSION = {js_application_version};
                  window.WGSEXTRACT_GUI_AUTO_UPDATE = {auto_update};
                  window.WGSEXTRACT_GUI_AUTO_ACCEPT_UPDATE = {auto_accept_update};
                  window.WGSEXTRACT_GUI_AUTO_UPDATE_DELAY_SECONDS = {auto_update_delay_seconds};
                  window.WGSEXTRACT_GUI_AUTO_UPDATE_ACTION_DELAY_SECONDS = {auto_update_action_delay_seconds};
                  const started = performance.now();
                  let reported = false;
                  const notify = () => {{
                    if (reported) {{
                      return;
                    }}
                    const app = document.querySelector("#app");
                    if (app && app.dataset.state === "ready" && document.title) {{
                      reported = true;
                      observer.disconnect();
                      window.__TAURI_INTERNALS__.invoke("gfc_report_rendered", {{ pageMs: performance.now() - started }}).catch(() => {{}});
                    }}
                  }};
                  const observer = new MutationObserver(notify);
                  // `document`, not `document.documentElement`: WebView2 runs this
                  // script before the root element exists, and observing null throws.
                  observer.observe(document, {{
                    attributes: true,
                    childList: true,
                    subtree: true,
                    attributeFilter: ["data-state"]
                  }});
                  window.addEventListener("wgsextract-gui-rendered", notify);
                  document.addEventListener("DOMContentLoaded", notify);
                  window.addEventListener("load", notify);
                  {overlay_script}
                }})();
                "##,
                js_origin = serde_json::to_string(&origin)?,
                js_api_token = serde_json::to_string(&api_token)?,
                js_application_name = serde_json::to_string(&application_name)?,
                js_application_version = serde_json::to_string(&application_version)?,
            );
            let url = tauri::Url::parse(&origin)?;
            let allowed_origin = url.origin();
            let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
                .title(window_title(&application_name, &application_version))
                .inner_size(1200.0, 800.0)
                // Below this the Web UI's narrow layout no longer fits its controls.
                .min_inner_size(640.0, 480.0)
                .initialization_script(&init_script)
                .on_navigation(move |url| url.scheme() == "http" && url.origin() == allowed_origin)
                .on_document_title_changed(|window, title| {
                    let _ = window.set_title(&title);
                })
                .on_page_load(move |_window, _payload| {
                    print_metric(started_at, "webNavigationDidFinish");
                })
                .build()?;
            window.show()?;
            if std::env::var("GFC_BENCHMARK_PRESERVE_FOCUS").as_deref() != Ok("1") {
                window.set_focus()?;
            }
            print_metric(started_at, "windowShown");
            if cfg!(not(windows)) && env_flag(app_uninstall::AUTO_RUN_UNINSTALL_ENV) {
                app_uninstall::auto_run_uninstall(app.handle());
            }
            update_e2e_overlay::update(
                app.handle(),
                "App launched",
                &format!("Installed version: {application_version}"),
            );
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build WGS Extract GUI Tauri app");
    #[cfg(unix)]
    {
        let app = app.handle().clone();
        std::thread::spawn(move || {
            if signals.forever().next().is_some() {
                app.exit(0);
                // Keep handling signals until graceful shutdown finishes.
                for _ in signals.forever() {}
            }
        });
    }

    let shutdown_complete = Arc::new(AtomicBool::new(false));
    let mut shutting_down = false;
    app.run(move |app, event| {
        #[cfg(unix)]
        if matches!(event, tauri::RunEvent::Exit) {
            // External OS shutdown can bypass ExitRequested. Never wait here.
            app.state::<BackendProcess>().signal_group_on_exit();
        }
        if let tauri::RunEvent::ExitRequested { api, code, .. } = event {
            // Tauri cannot defer a restart; the updater stops the backend before requesting it.
            if code == Some(tauri::RESTART_EXIT_CODE) || shutdown_complete.load(Ordering::Acquire) {
                return;
            }
            api.prevent_exit();
            if !shutting_down {
                shutting_down = true;
                let app = app.clone();
                let shutdown_complete = Arc::clone(&shutdown_complete);
                tauri::async_runtime::spawn_blocking(move || {
                    app.state::<BackendProcess>().terminate();
                    shutdown_complete.store(true, Ordering::Release);
                    app.exit(code.unwrap_or(0));
                });
            }
        }
    });
}

/// Test harnesses (the Windows lifecycle/update scripts) set GFC_PORT_FILE to learn the backend port.
/// They also need the per-launch API token, so it is written next to it as `<port file>.token`,
/// readable only by the current user, and only when the harness asked for the port file. The token
/// file is written first, so a port file's presence means both are ready.
fn write_test_harness_files(port: u16, api_token: &str) -> Result<(), Box<dyn std::error::Error>> {
    let Some(path) = env::var_os(PORT_FILE_ENV).map(PathBuf::from) else {
        return Ok(());
    };
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let mut token_path = path.clone().into_os_string();
    token_path.push(".token");
    write_private_file(Path::new(&token_path), api_token)?;
    fs::write(path, format!("{port}\n"))?;
    Ok(())
}

fn write_private_file(path: &Path, contents: &str) -> std::io::Result<()> {
    use std::io::Write;
    let _ = fs::remove_file(path);
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    // On Windows the file inherits the harness-chosen directory's ACL (a per-user log directory).
    options.open(path)?.write_all(contents.as_bytes())
}

#[derive(Clone)]
pub(crate) struct AppPaths {
    pub(crate) repo_root: PathBuf,
    pub(crate) node_path: String,
    pub(crate) server_script: PathBuf,
    pub(crate) bundle_root: PathBuf,
    /// The backend's data folder (settings.json and the CLI runtime setup installs), apart from the
    /// webview's and the logs' folders, which are named for the identifier.
    pub(crate) app_data_name: String,
    /// The backend's output, so a failure that ends it can be diagnosed (in the app's log folder).
    pub(crate) backend_log: Option<PathBuf>,
    /// Optional `wgsextractd` binary when opted in via `--daemon` / `--daemon-path`.
    pub(crate) daemon_path: Option<PathBuf>,
}

/// The backend's data folder name: the installed app's (paths.ts's defaultAppDataName), or for a
/// debug build (`make tauri`, `tauri dev`) a development run's (devAppDataName), so running a
/// checkout never touches the installed app's runtime or its copy of the bundle.
const APP_DATA_NAME: &str = if cfg!(debug_assertions) {
    "WGSExtract-gui-dev"
} else {
    "WGSExtract-gui"
};

impl AppPaths {
    fn resolve(
        app: &tauri::App,
        daemon_selection: Option<&DaemonSelection>,
    ) -> Result<Self, Box<dyn std::error::Error>> {
        let resource_root = app.path().resource_dir()?;
        let repo_root = repo_root(resource_root)?;
        let daemon_path = match daemon_selection {
            None => None,
            Some(DaemonSelection::Bundled) => {
                let exe = env::current_exe().ok();
                Some(
                    resolve_bundled_daemon_path(&repo_root, exe.as_deref()).ok_or_else(|| {
                        format!(
                            "Bundled wgsextractd binary not found under {} (pass --daemon-path PATH or omit --daemon to use Node)",
                            repo_root.display()
                        )
                    })?,
                )
            }
            Some(DaemonSelection::Explicit(path)) => {
                let launch_cwd = env::current_dir()?;
                Some(resolve_explicit_daemon_path(path, &launch_cwd)?)
            }
        };
        let node_path = if daemon_path.is_some() {
            node_path(&repo_root).unwrap_or_default()
        } else {
            node_path(&repo_root)?
        };
        let server_script = repo_root.join("app/dist/web/src/server/main.js");
        let bundle_root = bundle_root(&repo_root);
        let app_data_name = std::env::var("WGSEXTRACT_GUI_APP_DATA_NAME")
            .ok()
            .filter(|name| !name.trim().is_empty())
            .unwrap_or_else(|| APP_DATA_NAME.to_string());
        let backend_log = app
            .path()
            .app_log_dir()
            .ok()
            .map(|dir| dir.join("backend.log"));

        if daemon_path.is_none() && !server_script.exists() {
            return Err(
                format!("WebUI server script not found: {}", server_script.display()).into(),
            );
        }
        if !bundle_root.exists() {
            return Err(format!("Bundle root not found: {}", bundle_root.display()).into());
        }

        Ok(Self {
            repo_root,
            node_path,
            server_script,
            bundle_root,
            app_data_name,
            backend_log,
            daemon_path,
        })
    }
}

fn repo_root(resource_root: PathBuf) -> Result<PathBuf, Box<dyn std::error::Error>> {
    if cfg!(debug_assertions) {
        if let Some(path) = env::var_os("WGSEXTRACT_GUI_REPO_ROOT").map(PathBuf::from) {
            return Ok(path);
        }
        return Ok(Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .and_then(Path::parent)
            .and_then(Path::parent)
            .ok_or("Could not resolve source repository root")?
            .to_path_buf());
    }
    Ok(resource_root)
}

fn node_path(repo_root: &Path) -> Result<String, Box<dyn std::error::Error>> {
    let bundled = repo_root.join(if cfg!(windows) {
        "node/node.exe"
    } else {
        "node/bin/node"
    });
    if bundled.exists() {
        return Ok(child_process_path(&bundled));
    }
    if !cfg!(debug_assertions) {
        return Err(format!("Bundled Node runtime not found: {}", bundled.display()).into());
    }
    if let Ok(path) = env::var("WGSEXTRACT_GUI_NODE_PATH") {
        return Ok(path);
    }
    if cfg!(unix) {
        for path in [
            "/opt/homebrew/bin/node",
            "/usr/local/bin/node",
            "/usr/bin/node",
        ] {
            if Path::new(path).exists() {
                return Ok(path.to_string());
            }
        }
    }
    Ok("node".to_string())
}

fn bundle_root(repo_root: &Path) -> PathBuf {
    if cfg!(debug_assertions) {
        if let Some(path) = env::var_os("WGSEXTRACT_GUI_BUNDLE").map(PathBuf::from) {
            return path;
        }
    }
    let embedded_bundle = repo_root.join("examples/EmbeddedBundle");
    if embedded_bundle.exists() {
        return embedded_bundle;
    }
    repo_root.join("examples/WGSExtract")
}

fn app_version(app: &tauri::App) -> String {
    app.package_info().version.to_string()
}

fn window_title(application_name: &str, application_version: &str) -> String {
    format!("{application_name} {application_version}")
}

pub(crate) fn child_process_path(path: &Path) -> String {
    let value = path.to_string_lossy();
    if cfg!(windows) {
        value.strip_prefix(r"\\?\").unwrap_or(&value).to_string()
    } else {
        value.into_owned()
    }
}

/// A hex-encoded secret from the OS CSPRNG.
pub(crate) fn random_token(bytes: usize) -> Result<String, getrandom::Error> {
    let mut buffer = vec![0u8; bytes];
    getrandom::fill(&mut buffer)?;
    Ok(buffer.iter().map(|byte| format!("{byte:02x}")).collect())
}

fn print_metric(started_at: Instant, name: &str) {
    println!(
        "metric {name}_ms={:.1}",
        started_at.elapsed().as_secs_f64() * 1_000.0
    );
}

#[cfg(test)]
mod launch_options_tests {
    use super::*;
    use std::ffi::OsString;

    fn parse(args: &[&str]) -> Result<LaunchOptions, &'static str> {
        parse_launch_options(args.iter().map(OsString::from))
    }

    #[test]
    fn defaults_to_node_and_no_ui_override() {
        assert_eq!(parse(&[]), Ok(LaunchOptions::default()));
    }

    #[test]
    fn parses_ui_and_bundled_daemon_flags() {
        assert_eq!(
            parse(&["--ui", "next", "--daemon"]),
            Ok(LaunchOptions {
                ui_override: Some("next"),
                daemon: Some(DaemonSelection::Bundled),
            })
        );
    }

    #[test]
    fn parses_explicit_daemon_path_forms() {
        assert_eq!(
            parse(&["--daemon-path", "/opt/bin/wgsextractd"]),
            Ok(LaunchOptions {
                ui_override: None,
                daemon: Some(DaemonSelection::Explicit(PathBuf::from(
                    "/opt/bin/wgsextractd"
                ))),
            })
        );
        assert_eq!(
            parse(&["--daemon=/opt/bin/wgsextractd", "--ui", "classic"]),
            Ok(LaunchOptions {
                ui_override: Some("classic"),
                daemon: Some(DaemonSelection::Explicit(PathBuf::from(
                    "/opt/bin/wgsextractd"
                ))),
            })
        );
    }

    #[test]
    fn rejects_duplicate_or_empty_daemon_flags_and_stops_at_double_dash() {
        assert!(parse(&["--daemon", "--daemon"]).is_err());
        assert!(parse(&["--daemon", "--daemon-path", "/x"]).is_err());
        assert!(parse(&["--daemon-path"]).is_err());
        assert!(parse(&["--daemon="]).is_err());
        assert_eq!(
            parse(&["--", "--daemon", "--ui", "next"]),
            Ok(LaunchOptions::default())
        );
    }
}

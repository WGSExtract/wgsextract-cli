use std::{
    env, fs,
    io::Write,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Duration,
};

use serde::Serialize;
use tauri::{Emitter, Manager, ResourceId, Webview};
use tauri_plugin_updater::UpdaterExt;

use crate::{update_e2e_overlay, BackendProcess};

mod cache;
mod install_rights;
pub(super) mod native_dialog;
mod network;
use cache::DownloadedUpdate;
pub(crate) use install_rights::{update_rights, UpdateRights};
use network::require_update_network;
pub(crate) use network::UpdateNetworkSettingsFile;

pub(crate) const AUTO_UPDATE_ENV: &str = "GFC_TAURI_AUTO_UPDATE";
pub(crate) const AUTO_ACCEPT_UPDATE_ENV: &str = "GFC_TAURI_AUTO_ACCEPT_UPDATE";
pub(crate) const AUTO_UPDATE_DELAY_SECONDS_ENV: &str = "GFC_TAURI_AUTO_UPDATE_DELAY_SECONDS";
pub(crate) const AUTO_UPDATE_ACTION_DELAY_SECONDS_ENV: &str =
    "GFC_TAURI_AUTO_UPDATE_ACTION_DELAY_SECONDS";
pub(crate) const E2E_STEP_DELAY_SECONDS_ENV: &str = "GFC_TAURI_E2E_STEP_DELAY_SECONDS";
const UPDATE_STATUS_FILE_ENV: &str = "GFC_TAURI_UPDATE_STATUS_FILE";

/// Serializes native menu update workflows and interactive download/install commands so
/// repeated clicks cannot open duplicate dialogs or race two installers.
#[derive(Default)]
pub(crate) struct UpdateInFlight(Arc<AtomicBool>);

pub(crate) struct UpdateInFlightGuard(Arc<AtomicBool>);

impl Drop for UpdateInFlightGuard {
    fn drop(&mut self) {
        self.0.store(false, Ordering::SeqCst);
    }
}

impl UpdateInFlight {
    pub(crate) fn try_acquire(&self) -> Option<UpdateInFlightGuard> {
        self.0
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .ok()
            .map(|_| UpdateInFlightGuard(Arc::clone(&self.0)))
    }

    #[cfg(test)]
    pub(crate) fn is_active(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct UpdateCheckResponse {
    current_version: String,
    available_version: Option<String>,
    update_rid: Option<ResourceId>,
    body: Option<String>,
    update_rights: UpdateRights,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct UpdateDownloadResponse {
    bytes_rid: ResourceId,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct UpdateProgressEvent {
    event: String,
    version: String,
    downloaded_bytes: u64,
    content_length: Option<u64>,
    percent: Option<f64>,
}

#[derive(Serialize)]
pub(crate) struct UpdateCheckError {
    code: &'static str,
    detail: String,
}

#[tauri::command]
pub(crate) async fn gfc_update_check<R: tauri::Runtime>(
    webview: Webview<R>,
    prior_update_rid: Option<ResourceId>,
    prior_bytes_rid: Option<ResourceId>,
) -> Result<UpdateCheckResponse, UpdateCheckError> {
    let app = webview.app_handle().clone();
    require_update_network(&app).map_err(|detail| UpdateCheckError {
        code: "network-not-allowed",
        detail: detail.into(),
    })?;
    let current_version = app.package_info().version.to_string();
    write_update_status("checking");
    update_e2e_overlay::update(
        &app,
        "Checking for updates",
        &format!("Installed version: {current_version}"),
    );

    let updater = webview
        .updater_builder()
        .on_before_exit(update_before_exit_hook(&app))
        .build()
        .map_err(|error| {
            write_update_status(&format!("not-configured:{error}"));
            UpdateCheckError {
                code: "not-configured",
                detail: error.to_string(),
            }
        })?;
    let update = updater.check().await.map_err(|error| {
        write_update_status(&format!("check-failed:{error}"));
        UpdateCheckError {
            code: "check-failed",
            detail: error.to_string(),
        }
    })?;

    close_prior_update_resources(&webview, prior_update_rid, prior_bytes_rid);

    let Some(update) = update else {
        write_update_status("none");
        update_e2e_overlay::update(
            &app,
            "No update available",
            &format!("Installed version: {current_version}"),
        );
        return Ok(UpdateCheckResponse {
            current_version,
            available_version: None,
            update_rid: None,
            body: None,
            update_rights: UpdateRights::Allowed,
        });
    };

    write_update_status(&format!("available:{}", update.version));
    update_e2e_overlay::update(
        &app,
        "Update available",
        &format!(
            "Installed {current_version} -> available {}",
            update.version
        ),
    );
    let available_version = update.version.clone();
    let body = update.body.clone();
    let update_rid = webview.resources_table().add(update);
    Ok(UpdateCheckResponse {
        current_version,
        available_version: Some(available_version),
        update_rid: Some(update_rid),
        body,
        update_rights: update_rights(),
    })
}

fn close_prior_update_resources<R: tauri::Runtime>(
    webview: &Webview<R>,
    prior_update_rid: Option<ResourceId>,
    prior_bytes_rid: Option<ResourceId>,
) {
    // Close any previously returned resources after the replacement check
    // succeeds so a failed check does not invalidate a retryable install.
    if let Some(rid) = prior_update_rid {
        let _ = webview.resources_table().close(rid);
    }
    if let Some(rid) = prior_bytes_rid {
        let _ = webview.resources_table().close(rid);
    }
}

#[tauri::command]
pub(crate) async fn gfc_update_download<R: tauri::Runtime>(
    webview: Webview<R>,
    update_rid: ResourceId,
    accepted_by: Option<String>,
) -> Result<UpdateDownloadResponse, String> {
    let app = webview.app_handle().clone();
    require_update_network(&app)?;
    let _in_flight = app
        .state::<UpdateInFlight>()
        .try_acquire()
        .ok_or_else(|| "An update is already in progress.".to_string())?;
    let update = webview
        .resources_table()
        .get::<tauri_plugin_updater::Update>(update_rid)
        .map_err(|error| error.to_string())?;
    let update = (*update).clone();
    let version = update.version.clone();
    let accepted_by = accepted_by.unwrap_or_else(|| "user".to_string());
    blocking(move || {
        write_update_status(&format!("accepted:{accepted_by}"));
        write_update_status("downloading");
        update_e2e_overlay::pause_for_review();
        Ok(())
    })
    .await?;
    require_update_network(&app)?;
    update_e2e_overlay::update(
        &app,
        "Downloading update",
        &format!("Downloading version {version}"),
    );

    let progress_app = app.clone();
    let progress_version = version.clone();
    let mut downloaded_bytes = 0_u64;
    let bytes = update
        .download(
            move |chunk_length, content_length| {
                downloaded_bytes = downloaded_bytes.saturating_add(chunk_length as u64);
                let percent = content_length.filter(|length| *length > 0).map(|length| {
                    ((downloaded_bytes as f64 / length as f64) * 100.0).clamp(0.0, 100.0)
                });
                emit_update_progress(
                    &progress_app,
                    UpdateProgressEvent {
                        event: "progress".into(),
                        version: progress_version.clone(),
                        downloaded_bytes,
                        content_length,
                        percent,
                    },
                );
                update_e2e_overlay::update_with_progress(
                    &progress_app,
                    "Downloading update",
                    &format!("Downloading version {progress_version}"),
                    percent,
                );
            },
            || {},
        )
        .await
        .map_err(|error| {
            write_update_status(&format!("download-failed:{error}"));
            error.to_string()
        })?;

    let downloaded_update = blocking(move || {
        let downloaded_update = app
            .path()
            .app_cache_dir()
            .map_err(|error| error.to_string())
            .and_then(|directory| {
                DownloadedUpdate::write(&directory, &bytes).map_err(|error| error.to_string())
            })
            .inspect_err(|error| write_update_status(&format!("download-failed:{error}")))?;
        write_update_status("downloaded");
        emit_update_progress(
            &app,
            UpdateProgressEvent {
                event: "finished".into(),
                version: version.clone(),
                downloaded_bytes: 0,
                content_length: None,
                percent: Some(100.0),
            },
        );
        update_e2e_overlay::update(
            &app,
            "Download complete",
            &format!("Ready to install version {version}"),
        );
        update_e2e_overlay::pause_for_review();
        Ok(downloaded_update)
    })
    .await?;

    Ok(UpdateDownloadResponse {
        bytes_rid: webview.resources_table().add(downloaded_update),
    })
}

#[tauri::command]
pub(crate) async fn gfc_update_install<R: tauri::Runtime>(
    webview: Webview<R>,
    update_rid: ResourceId,
    bytes_rid: ResourceId,
) -> Result<(), String> {
    let app = webview.app_handle().clone();
    let _in_flight = app
        .state::<UpdateInFlight>()
        .try_acquire()
        .ok_or_else(|| "An update is already in progress.".to_string())?;
    let update = webview
        .resources_table()
        .get::<tauri_plugin_updater::Update>(update_rid)
        .map_err(|error| error.to_string())?;
    let downloaded_update = webview
        .resources_table()
        .get::<DownloadedUpdate>(bytes_rid)
        .map_err(|error| error.to_string())?;
    let install_app = app.clone();
    blocking(move || {
        let bytes = downloaded_update
            .read_verified()
            .map_err(|error| error.to_string())
            .inspect_err(|error| write_update_status(&format!("install-failed:{error}")))?;
        write_update_status("installing");
        update_e2e_overlay::update(
            &install_app,
            "Starting installer",
            &format!("Installing version {}", update.version),
        );
        update_e2e_overlay::pause_for_review();
        install_and_stop_backend(&install_app, &update, &bytes)
            .inspect_err(|error| write_update_status(&format!("install-failed:{error}")))
    })
    .await?;
    let _ = webview.resources_table().close(update_rid);
    let _ = webview.resources_table().close(bytes_rid);
    app.request_restart();
    Ok(())
}

async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> Result<T, String> + Send + 'static,
) -> Result<T, String> {
    tauri::async_runtime::spawn_blocking(work)
        .await
        .map_err(|error| error.to_string())?
}

fn install_and_stop_backend<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
    update: &tauri_plugin_updater::Update,
    bytes: &[u8],
) -> Result<(), String> {
    // A standard user's installer would install a second, per-user copy instead of this one.
    if !update_rights().can_install() {
        return Err("Only an administrator can install updates to this copy of the app.".into());
    }
    // The pinned updater verifies the release signature against these exact
    // bytes before touching the installation. Windows exits via the hook.
    update.install(bytes).map_err(|error| error.to_string())?;
    app.state::<BackendProcess>().terminate();
    write_update_status("installed:requesting-restart");
    Ok(())
}

fn update_before_exit_hook<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
) -> impl Fn() + Send + Sync + 'static {
    let app = app.clone();
    move || {
        write_update_status("installer-launched:exiting");
        update_e2e_overlay::update(
            &app,
            "Installer launched",
            "The old app is quitting so Windows can replace it.",
        );
        app.state::<BackendProcess>().terminate();
        app.cleanup_before_exit();
    }
}

fn emit_update_progress<R: tauri::Runtime>(app: &tauri::AppHandle<R>, event: UpdateProgressEvent) {
    if let Err(error) = app.emit("gfc-update-progress", event) {
        eprintln!("Could not emit update progress event: {error}");
    }
}

pub(crate) fn env_flag(name: &str) -> bool {
    env_flag_or(name, false)
}

/// Reads a yes/no variable, or `default` when it is unset or says neither.
pub(crate) fn env_flag_or(name: &str, default: bool) -> bool {
    parse_flag(&env::var(name).unwrap_or_default()).unwrap_or(default)
}

fn parse_flag(value: &str) -> Option<bool> {
    match value.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Some(true),
        "0" | "false" | "no" | "off" => Some(false),
        _ => None,
    }
}

pub(crate) fn env_duration_seconds(name: &str) -> Duration {
    env::var(name)
        .ok()
        .and_then(|value| value.trim().parse::<u64>().ok())
        .map(Duration::from_secs)
        .unwrap_or(Duration::ZERO)
}

fn write_update_status(event: &str) {
    let Some(path) = env::var_os(UPDATE_STATUS_FILE_ENV).map(PathBuf::from) else {
        return;
    };
    if let Some(parent) = path.parent() {
        if let Err(error) = fs::create_dir_all(parent) {
            eprintln!("Could not create update status directory: {error}");
            return;
        }
    }
    match fs::OpenOptions::new().create(true).append(true).open(&path) {
        Ok(mut file) => {
            if let Err(error) = writeln!(file, "{event}") {
                eprintln!(
                    "Could not write update status to {}: {error}",
                    path.display()
                );
            }
        }
        Err(error) => eprintln!(
            "Could not open update status file {}: {error}",
            path.display()
        ),
    }
}

#[cfg(test)]
mod tests {
    use tauri::Manager;

    use super::{
        gfc_update_check, gfc_update_download, gfc_update_install,
        native_dialog::gfc_update_check_from_menu, parse_flag, UpdateInFlight,
        UpdateNetworkSettingsFile,
    };

    #[test]
    fn issue_1905_native_updaters_refuse_without_network_consent() {
        let directory = tempfile::tempdir().unwrap();
        let settings_path = directory.path().join("settings.json");
        let app = tauri::test::mock_builder()
            .manage(UpdateNetworkSettingsFile(settings_path.clone()))
            .manage(UpdateInFlight::default())
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();
        let window = tauri::WebviewWindowBuilder::new(&app, "main", Default::default())
            .build()
            .unwrap();
        let webview = AsRef::<tauri::Webview<_>>::as_ref(&window);

        for saved in [
            None,
            Some("{"),
            Some(r#"{"networkMode":"full"}"#),
            Some(r#"{"networkConsent":"accepted","networkMode":"off"}"#),
        ] {
            if let Some(saved) = saved {
                std::fs::write(&settings_path, saved).unwrap();
            }
            let result =
                tauri::async_runtime::block_on(gfc_update_check(webview.clone(), None, None));
            assert!(
                matches!(result, Err(error) if error.code == "network-not-allowed"),
                "{saved:?}"
            );
            let download =
                tauri::async_runtime::block_on(gfc_update_download(webview.clone(), 0, None));
            let menu = gfc_update_check_from_menu(app.handle().clone());
            assert!(
                matches!(download, Err(detail) if menu.as_ref().err() == Some(&detail)),
                "{saved:?}"
            );
        }

        // An explicit download may proceed after "Not now"; reaching the missing resource
        // checks that the guard re-reads the saved choice without contacting an update server.
        std::fs::write(
            &settings_path,
            r#"{"networkConsent":"deferred","networkMode":"low","checkForUpdatesAtLaunch":false}"#,
        )
        .unwrap();
        let download =
            tauri::async_runtime::block_on(gfc_update_download(webview.clone(), 0, None));
        assert!(matches!(download, Err(detail) if detail.contains("resource")));
    }

    #[test]
    fn startup_update_check_flag_turns_off_only_when_said_so() {
        // GFC_TAURI_AUTO_UPDATE unset or unreadable keeps the default (on); tests pass 0 to stay offline.
        assert_eq!(parse_flag(""), None);
        assert_eq!(parse_flag("maybe"), None);
        for off in ["0", "false", " No ", "OFF"] {
            assert_eq!(parse_flag(off), Some(false), "{off}");
        }
        for on in ["1", "true", "Yes", "on"] {
            assert_eq!(parse_flag(on), Some(true), "{on}");
        }
    }

    #[test]
    fn issue_2648_update_in_flight_guard_blocks_concurrent_commands_and_resets_on_drop_and_panic() {
        let flag = UpdateInFlight::default();
        assert!(!flag.is_active());
        {
            let guard = flag.try_acquire().expect("first acquire succeeds");
            assert!(flag.is_active());
            assert!(flag.try_acquire().is_none());
            drop(guard);
        }
        assert!(!flag.is_active());

        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = flag.try_acquire().expect("acquire before panic");
            assert!(flag.is_active());
            panic!("simulated panic while holding update guard");
        }));
        assert!(panicked.is_err());
        assert!(!flag.is_active(), "Drop must reset guard even on panic");

        let directory = tempfile::tempdir().unwrap();
        let settings_path = directory.path().join("settings.json");
        std::fs::write(
            &settings_path,
            r#"{"networkConsent":"accepted","networkMode":"full"}"#,
        )
        .unwrap();
        let app = tauri::test::mock_builder()
            .manage(UpdateNetworkSettingsFile(settings_path))
            .manage(UpdateInFlight::default())
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();
        let window = tauri::WebviewWindowBuilder::new(&app, "main", Default::default())
            .build()
            .unwrap();
        let webview = AsRef::<tauri::Webview<_>>::as_ref(&window);

        let held = app
            .state::<UpdateInFlight>()
            .try_acquire()
            .expect("hold update guard");
        assert!(gfc_update_check_from_menu(app.handle().clone()).is_ok());
        assert!(app.state::<UpdateInFlight>().is_active());

        let download =
            tauri::async_runtime::block_on(gfc_update_download(webview.clone(), 0, None));
        assert!(matches!(download, Err(detail) if detail.contains("already in progress")));

        let install = tauri::async_runtime::block_on(gfc_update_install(webview.clone(), 0, 1));
        assert!(matches!(install, Err(detail) if detail.contains("already in progress")));

        drop(held);
        assert!(!app.state::<UpdateInFlight>().is_active());

        // Early error returns must drop the guard cleanly so subsequent invocations are not wedged.
        let download_after =
            tauri::async_runtime::block_on(gfc_update_download(webview.clone(), 0, None));
        assert!(matches!(download_after, Err(detail) if detail.contains("resource")));
        assert!(!app.state::<UpdateInFlight>().is_active());

        let install_after =
            tauri::async_runtime::block_on(gfc_update_install(webview.clone(), 0, 1));
        assert!(matches!(install_after, Err(detail) if detail.contains("resource")));
        assert!(!app.state::<UpdateInFlight>().is_active());
    }
}

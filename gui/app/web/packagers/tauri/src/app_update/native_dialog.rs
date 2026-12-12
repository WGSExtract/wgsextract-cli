use tauri::{Emitter, Manager};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_updater::UpdaterExt;

use crate::{native_strings::NativeStrings, update_e2e_overlay};

use super::{
    blocking, env_flag, install_and_stop_backend, require_update_network, update_before_exit_hook,
    update_rights, write_update_status, UpdateInFlight, UpdateInFlightGuard, UpdateRights,
    AUTO_ACCEPT_UPDATE_ENV,
};

/// Tells the web UI what File > Check for Updates found, so the app version turns red (or back) without a second check.
fn emit_menu_check_result<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
    current_version: &str,
    available_version: &str,
) {
    let payload = serde_json::json!({
        "currentVersion": current_version,
        "availableVersion": available_version,
    });
    if let Err(error) = app.emit("gfc-update-menu-check", payload) {
        eprintln!("Could not report the update check result: {error}");
    }
}

#[tauri::command]
pub(crate) fn gfc_update_check_from_menu<R: tauri::Runtime>(
    app: tauri::AppHandle<R>,
) -> Result<(), String> {
    require_update_network(&app)?;
    let Some(in_flight) = app.state::<UpdateInFlight>().try_acquire() else {
        return Ok(());
    };
    tauri::async_runtime::spawn(async move {
        let strings = NativeStrings::for_app(&app);
        let current_version = app.package_info().version.to_string();
        write_update_status("checking");
        update_e2e_overlay::update(
            &app,
            "Checking for updates",
            &format!("Installed version: {current_version}"),
        );
        let updater = match app
            .updater_builder()
            .on_before_exit(update_before_exit_hook(&app))
            .build()
        {
            Ok(updater) => updater,
            Err(error) => {
                write_update_status(&format!("not-configured:{error}"));
                show_update_message(
                    &app,
                    &strings,
                    "app.update.notConfiguredTitle",
                    &strings.format("app.update.notConfigured", &[("error", &error.to_string())]),
                    MessageDialogKind::Warning,
                    in_flight,
                );
                return;
            }
        };
        if let Err(error) = require_update_network(&app) {
            eprintln!("{error}");
            return;
        }
        let update = match updater.check().await {
            Ok(update) => update,
            Err(error) => {
                write_update_status(&format!("check-failed:{error}"));
                show_update_message(
                    &app,
                    &strings,
                    "app.update.checkFailed",
                    &strings.format("app.update.checkError", &[("error", &error.to_string())]),
                    MessageDialogKind::Error,
                    in_flight,
                );
                return;
            }
        };

        let Some(update) = update else {
            write_update_status("none");
            emit_menu_check_result(&app, &current_version, "");
            update_e2e_overlay::update(
                &app,
                "No update available",
                &format!("Installed version: {current_version}"),
            );
            show_update_message(
                &app,
                &strings,
                "app.update.noneTitle",
                strings.text("app.update.noneMessage"),
                MessageDialogKind::Info,
                in_flight,
            );
            return;
        };

        write_update_status(&format!("available:{}", update.version));
        emit_menu_check_result(&app, &current_version, &update.version);
        update_e2e_overlay::update(
            &app,
            "Update available",
            &format!(
                "Installed {current_version} -> available {}",
                update.version
            ),
        );
        let rights = update_rights();
        if rights == UpdateRights::NeedsAdministrator {
            write_update_status("needs-administrator");
            show_update_message(
                &app,
                &strings,
                "app.update.needsAdministratorTitle",
                &strings.format("app.update.needsAdministrator", &[("version", &update.version)]),
                MessageDialogKind::Info,
                in_flight,
            );
            return;
        }
        let mut prompt = strings.format(
            "app.update.nativePrompt",
            &[
                ("current", &current_version),
                ("available", &update.version),
            ],
        );
        if rights == UpdateRights::NeedsElevation {
            prompt = format!("{prompt}

{}", strings.text("app.update.needsElevation"));
        }
        let accepted = if env_flag(AUTO_ACCEPT_UPDATE_ENV) {
            write_update_status("accepted:auto");
            update_e2e_overlay::update(
                &app,
                "Update accepted",
                &format!("Downloading version {}", update.version),
            );
            true
        } else {
            let prompt_app = app.clone();
            let prompt_title = strings.text("app.update.availableTitle").to_owned();
            let Some(buttons) =
                strings.confirmation_buttons("app.update.installRestart", "app.update.notNow")
            else {
                return;
            };
            match tauri::async_runtime::spawn_blocking(move || {
                prompt_app
                    .dialog()
                    .message(prompt)
                    .title(prompt_title)
                    .kind(MessageDialogKind::Info)
                    .buttons(buttons)
                    .blocking_show()
            })
            .await
            {
                Ok(accepted) => {
                    write_update_status(if accepted {
                        "accepted:user"
                    } else {
                        "declined:user"
                    });
                    let overlay_detail = if accepted {
                        format!("Downloading version {}", update.version)
                    } else {
                        format!("Installed version: {current_version}")
                    };
                    update_e2e_overlay::update(
                        &app,
                        if accepted {
                            "Update accepted"
                        } else {
                            "Update declined"
                        },
                        &overlay_detail,
                    );
                    accepted
                }
                Err(error) => {
                    write_update_status(&format!("prompt-failed:{error}"));
                    show_update_message(
                        &app,
                        &strings,
                        "app.update.checkFailed",
                        &strings.format("app.update.promptError", &[("error", &error.to_string())]),
                        MessageDialogKind::Error,
                        in_flight,
                    );
                    return;
                }
            }
        };
        if !accepted {
            return;
        }

        let _ = blocking(|| {
            update_e2e_overlay::pause_for_review();
            Ok(())
        })
        .await;
        if let Err(error) = require_update_network(&app) {
            eprintln!("{error}");
            return;
        }
        write_update_status("downloading");
        update_e2e_overlay::update(
            &app,
            "Downloading update",
            &format!("Downloading version {}", update.version),
        );
        let progress_app = app.clone();
        let progress_version = update.version.clone();
        let mut downloaded_bytes = 0_usize;
        let downloaded = update
            .download(
                move |chunk_length, content_length| {
                    downloaded_bytes = downloaded_bytes.saturating_add(chunk_length);
                    let total = content_length
                        .map(|length| format!(" of {}", human_bytes(length)))
                        .unwrap_or_default();
                    let progress_percent =
                        content_length.filter(|length| *length > 0).map(|length| {
                            ((downloaded_bytes as f64 / length as f64) * 100.0).clamp(0.0, 100.0)
                        });
                    update_e2e_overlay::update_with_progress(
                        &progress_app,
                        "Downloading update",
                        &format!(
                            "Downloading version {progress_version}: {}{total}",
                            human_bytes(downloaded_bytes as u64)
                        ),
                        progress_percent,
                    );
                },
                || {},
            )
            .await;
        let install_app = app.clone();
        let outcome = match downloaded {
            Ok(bytes) => {
                blocking(move || {
                    write_update_status("downloaded");
                    update_e2e_overlay::update(
                        &install_app,
                        "Download complete",
                        &format!(
                            "Starting installer for version {}; the old app will quit.",
                            update.version
                        ),
                    );
                    update_e2e_overlay::pause_for_review();
                    install_and_stop_backend(&install_app, &update, &bytes)
                })
                .await
            }
            Err(error) => {
                write_update_status(&format!("download-failed:{error}"));
                show_update_message(
                    &app,
                    &strings,
                    "app.update.downloadFailed.title",
                    &strings.format("app.update.downloadError", &[("error", &error.to_string())]),
                    MessageDialogKind::Error,
                    in_flight,
                );
                return;
            }
        };
        match outcome {
            Ok(()) => {
                drop(in_flight);
                app.request_restart();
            }
            Err(error) => {
                write_update_status(&format!("install-failed:{error}"));
                show_update_message(
                    &app,
                    &strings,
                    "app.update.installFailed",
                    &strings.format("app.update.installError", &[("error", &error)]),
                    MessageDialogKind::Error,
                    in_flight,
                );
            }
        }
    });
    Ok(())
}

fn dismiss_with_guard(in_flight: UpdateInFlightGuard) -> impl FnOnce(bool) + Send + 'static {
    move |_| {
        drop(in_flight);
    }
}

fn show_update_message<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
    strings: &NativeStrings,
    title_key: &str,
    message: &str,
    kind: MessageDialogKind,
    in_flight: UpdateInFlightGuard,
) {
    app.dialog()
        .message(message)
        .title(strings.text(title_key))
        .kind(kind)
        .buttons(MessageDialogButtons::OkCustom(
            strings.text("app.desktop.ok").into(),
        ))
        .show(dismiss_with_guard(in_flight));
}

fn human_bytes(bytes: u64) -> String {
    const MIB: u64 = 1024 * 1024;
    const KIB: u64 = 1024;
    if bytes >= MIB {
        format!("{:.1} MiB", bytes as f64 / MIB as f64)
    } else if bytes >= KIB {
        format!("{:.1} KiB", bytes as f64 / KIB as f64)
    } else {
        format!("{bytes} B")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn issue_2648_update_message_dismissal_holds_guard_until_dialog_closes() {
        let state = UpdateInFlight::default();

        // While the dialog callback is alive, a second update check cannot acquire the guard.
        let guard = state.try_acquire().expect("first acquire succeeds");
        let on_dismiss = dismiss_with_guard(guard);
        assert!(state.is_active());
        assert!(state.try_acquire().is_none());

        // Dismissing the dialog invokes the callback and releases the guard.
        on_dismiss(true);
        assert!(!state.is_active());

        // Dropping the callback without invocation also releases the guard.
        let second_guard = state.try_acquire().expect("re-acquire after dismissal");
        let unused_callback = dismiss_with_guard(second_guard);
        assert!(state.is_active());
        drop(unused_callback);
        assert!(!state.is_active());
    }
}

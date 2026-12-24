//! The app's own Uninstall, on macOS and Linux. Dragging the app to the Trash or removing its
//! package never removes what the app's setup put in the user's home (the bundle's runtime, its
//! Pixi environments, a reference library), so the app removes those itself: the bundle's
//! uninstall steps (`wgsextractd uninstall-bundle`, the Windows uninstaller's too), then the app's data.
//! On macOS the app first moves itself to the Trash; on Linux the package manager removes the
//! package. Windows does all of this in its NSIS uninstaller.

use std::{
    fs,
    path::Path,
    process::Command,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread,
};

use tauri::{AppHandle, Manager, Runtime};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};

use crate::{
    backend::BackendProcess, child_process_path, menu::app_name, native_strings::NativeStrings,
    AppPaths,
};

pub(crate) const UNINSTALL_MENU_ID: &str = "uninstall-app";
/// Runs the uninstall at launch without asking, then quits (for automated lifecycle tests).
pub(crate) const AUTO_RUN_UNINSTALL_ENV: &str = "WGSEXTRACT_GUI_AUTO_RUN_UNINSTALL";

/// Serializes uninstall menu commands so repeated clicks cannot open duplicate dialogs
/// or race app trashing and bundle cleanup.
#[derive(Default)]
pub(crate) struct UninstallInFlight(Arc<AtomicBool>);

pub(crate) struct UninstallInFlightGuard(Arc<AtomicBool>);

impl Drop for UninstallInFlightGuard {
    fn drop(&mut self) {
        self.0.store(false, Ordering::SeqCst);
    }
}

impl UninstallInFlight {
    pub(crate) fn try_acquire(&self) -> Option<UninstallInFlightGuard> {
        self.0
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .ok()
            .map(|_| UninstallInFlightGuard(Arc::clone(&self.0)))
    }

    #[cfg(test)]
    pub(crate) fn is_active(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

pub(crate) fn request_uninstall<R: Runtime>(app: &AppHandle<R>) {
    let Some(in_flight) = app.state::<UninstallInFlight>().try_acquire() else {
        return;
    };
    let app = app.clone();
    thread::spawn(move || {
        let _in_flight = in_flight;
        let name = app_name(&app);
        let strings = NativeStrings::for_app(&app);
        let Some(buttons) =
            strings.confirmation_buttons("app.desktop.uninstall.action", "app.desktop.cancel")
        else {
            return;
        };
        let note = strings.format(platform_removal_key(false), &[("name", &name)]);
        let confirmed = app
            .dialog()
            .message(strings.format(
                "app.desktop.uninstall.prompt",
                &[("name", &name), ("note", &note)],
            ))
            .title(strings.format("app.desktop.uninstall.title", &[("name", &name)]))
            .kind(MessageDialogKind::Warning)
            .buttons(buttons)
            .blocking_show();
        if confirmed {
            let remove_workspace = ask_to_remove_workspace(&app, &name, &strings);
            run_uninstall(&app, Some(&strings), remove_workspace);
        }
    });
}

pub(crate) fn auto_run_uninstall<R: Runtime>(app: &AppHandle<R>) {
    let Some(in_flight) = app.state::<UninstallInFlight>().try_acquire() else {
        return;
    };
    let app = app.clone();
    thread::spawn(move || {
        let _in_flight = in_flight;
        run_uninstall(&app, None, true);
    });
}

/// The users workspace holds the user's settings, libraries and outputs, wherever they moved it, so it goes only if they say so.
fn ask_to_remove_workspace<R: Runtime>(
    app: &AppHandle<R>,
    name: &str,
    strings: &NativeStrings,
) -> bool {
    let paths = app.state::<AppPaths>();
    let workspace = Command::new(child_process_path(&paths.daemon_path))
        .args([
            "uninstall-bundle",
            "--app-data-name",
            &paths.app_data_name,
            "--print-workspace",
        ])
        .arg(child_process_path(&paths.bundle_root))
        .output()
        .map(|output| String::from_utf8_lossy(&output.stdout).trim().to_string())
        .unwrap_or_default();
    if workspace.is_empty() {
        return false;
    }
    let Some(buttons) = strings.confirmation_buttons(
        "app.desktop.uninstall.deleteFolder",
        "app.desktop.uninstall.keepFolder",
    ) else {
        return false;
    };
    app.dialog()
        .message(strings.format(
            "app.desktop.uninstall.workspace",
            &[("name", name), ("workspace", &workspace)],
        ))
        .title(strings.format("app.desktop.uninstall.title", &[("name", name)]))
        .kind(MessageDialogKind::Warning)
        .buttons(buttons)
        .blocking_show()
}

#[derive(Debug, PartialEq)]
enum UninstallOutcome {
    Removed,
    Partial(String),
}

fn run_uninstall<R: Runtime>(
    app: &AppHandle<R>,
    strings: Option<&NativeStrings>,
    remove_workspace: bool,
) {
    // Nothing of the bundle may run while its runtime is removed.
    app.state::<BackendProcess>().terminate();
    let outcome = remove_setup_and_data(app, remove_workspace);
    if let Some(strings) = strings {
        let name = app_name(app);
        let (kind, message) = match &outcome {
            Ok(UninstallOutcome::Removed) => (
                MessageDialogKind::Info,
                strings.format(
                    "app.desktop.uninstall.removed",
                    &[
                        ("name", &name),
                        (
                            "note",
                            &strings.format(platform_removal_key(true), &[("name", &name)]),
                        ),
                    ],
                ),
            ),
            Ok(UninstallOutcome::Partial(details)) => (
                MessageDialogKind::Warning,
                strings.format(
                    "app.desktop.uninstall.partial",
                    &[("name", &name), ("details", details)],
                ),
            ),
            Err(error) => (
                MessageDialogKind::Error,
                strings.format(
                    "app.desktop.uninstall.error",
                    &[("name", &name), ("error", error)],
                ),
            ),
        };
        app.dialog()
            .message(message)
            .title(strings.format("app.desktop.uninstall.title", &[("name", &name)]))
            .kind(kind)
            .buttons(MessageDialogButtons::OkCustom(
                strings.text("app.desktop.ok").into(),
            ))
            .blocking_show();
    }
    app.exit(match outcome {
        Ok(UninstallOutcome::Removed) => 0,
        Ok(UninstallOutcome::Partial(details)) => {
            eprintln!("Partial uninstall: {details}");
            2
        }
        Err(error) => {
            eprintln!("Uninstall failed: {error}");
            1
        }
    });
}

fn remove_setup_and_data<R: Runtime>(
    app: &AppHandle<R>,
    remove_workspace: bool,
) -> Result<UninstallOutcome, String> {
    let paths = app.state::<AppPaths>();
    let daemon = paths.daemon_path.clone();
    let bundle = paths.bundle_root.clone();
    #[cfg(target_os = "macos")]
    let (daemon, bundle, trashed) = {
        let trashed = crate::app_trash::move_running_app_to_trash()?;
        (
            trashed.relocate(&daemon),
            trashed.relocate(&bundle),
            trashed,
        )
    };
    let mut command = Command::new(child_process_path(&daemon));
    command.args([
        "uninstall-bundle",
        "--app-data-name",
        &paths.app_data_name,
        "--remove-app-data",
    ]);
    if remove_workspace {
        command.arg("--remove-workspace");
    }
    let output = command
        .arg(child_process_path(&bundle))
        .output()
        .map_err(|error| format!("could not run the uninstall steps: {error}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout);
    print!("{stdout}");
    eprint!("{}", String::from_utf8_lossy(&output.stderr));
    let outcome = finish_uninstall(output.status.code(), &stdout, || remove_app_data(app))?;
    #[cfg(target_os = "macos")]
    if let UninstallOutcome::Partial(details) = &outcome {
        if let Err(error) = trashed.restore_for_retry() {
            return Ok(UninstallOutcome::Partial(format!("{details}\n{error}")));
        }
    }
    Ok(outcome)
}

fn finish_uninstall(
    code: Option<i32>,
    stdout: &str,
    cleanup: impl FnOnce() -> Result<(), String>,
) -> Result<UninstallOutcome, String> {
    match code {
        Some(0) => Ok(match cleanup() {
            Ok(()) => UninstallOutcome::Removed,
            Err(reason) => UninstallOutcome::Partial(reason),
        }),
        Some(2) => Ok(UninstallOutcome::Partial(
            stdout
                .lines()
                .filter(|line| line.starts_with("Kept "))
                .collect::<Vec<_>>()
                .join("\n"),
        )),
        Some(code) => Err(format!("the uninstall steps failed (exit code {code})")),
        None => Err("the uninstall steps were interrupted".into()),
    }
}

fn remove_app_data<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    // The webview's data and caches and the backend log, outside the data folder the steps removed.
    for dir in [
        app.path().app_data_dir(),
        app.path().app_local_data_dir(),
        app.path().app_cache_dir(),
        app.path().app_log_dir(),
    ]
    .into_iter()
    .flatten()
    {
        remove_dir_if_present(&dir)?;
    }
    #[cfg(target_os = "macos")]
    {
        let library_data = crate::app_trash::library_data_dirs(&app.config().identifier);
        for dir in &library_data {
            remove_dir_if_present(dir)?;
        }
        // The open webview can write its storage again before the app exits; sweep it once more after.
        crate::app_trash::remove_after_exit(&library_data)?;
    }
    Ok(())
}

pub(crate) fn remove_dir_if_present(path: &Path) -> Result<(), String> {
    match fs::remove_dir_all(path) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(format!("could not remove {}: {error}", path.display())),
    }
}

fn platform_removal_key(removed: bool) -> &'static str {
    match (cfg!(target_os = "macos"), removed) {
        (true, false) => "app.desktop.uninstall.macBefore",
        (true, true) => "app.desktop.uninstall.macAfter",
        (false, false) => "app.desktop.uninstall.linuxBefore",
        (false, true) => "app.desktop.uninstall.linuxAfter",
    }
}

#[cfg(test)]
mod tests {
    use tauri::Manager;

    use super::{
        auto_run_uninstall, finish_uninstall, request_uninstall, UninstallInFlight,
        UninstallOutcome,
    };

    #[test]
    fn partial_uninstall_reports_kept_paths_without_running_final_cleanup() {
        let outcome = finish_uninstall(Some(2), "Removed files\nKept shared data\n", || {
            panic!("deleted data needed for retry")
        })
        .unwrap();
        assert_eq!(
            outcome,
            UninstallOutcome::Partial("Kept shared data".into())
        );
        assert_eq!(
            finish_uninstall(Some(0), "", || Err("locked".into())).unwrap(),
            UninstallOutcome::Partial("locked".into())
        );
        assert!(finish_uninstall(Some(1), "", || panic!("removed retry data")).is_err());
    }

    #[test]
    fn issue_2648_uninstall_in_flight_guard_blocks_concurrent_requests_and_resets_on_drop_and_panic(
    ) {
        let flag = UninstallInFlight::default();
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
            panic!("simulated panic while holding uninstall guard");
        }));
        assert!(panicked.is_err());
        assert!(!flag.is_active(), "Drop must reset guard even on panic");

        let app = tauri::test::mock_builder()
            .manage(UninstallInFlight::default())
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();

        let held = app
            .state::<UninstallInFlight>()
            .try_acquire()
            .expect("hold uninstall guard");
        // While held, concurrent menu/auto uninstall triggers are immediate no-ops.
        request_uninstall(app.handle());
        auto_run_uninstall(app.handle());
        assert!(app.state::<UninstallInFlight>().is_active());

        drop(held);
        assert!(!app.state::<UninstallInFlight>().is_active());
        assert!(app.state::<UninstallInFlight>().try_acquire().is_some());
    }
}

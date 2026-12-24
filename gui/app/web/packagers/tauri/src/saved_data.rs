//! The backend won't start on saved data that a newer release updated, or whose version it can't
//! read. The app then says so in a window of its own instead of quitting, because Uninstall and
//! Check for Updates, which don't need the backend, are in its menu.

use std::{error::Error, fmt, fs, path::Path};

use tauri::{http::Response, App, AppHandle, Manager, Runtime, WebviewUrl, WebviewWindowBuilder};

use crate::{
    app_uninstall, app_update::env_flag, menu::app_name, native_strings::NativeStrings, AppPaths,
};

pub(crate) const SCHEME: &str = "wgsextract-saved-data";
const WINDOW: &str = "saved-data";

/// Why the backend refused, from its exit code (serveExitCode in daemon/cmd/wgsextractd/main.go).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SavedDataRefused {
    Newer,
    Unreadable,
}

impl SavedDataRefused {
    pub(crate) fn from_exit_code(code: i32) -> Option<Self> {
        match code {
            3 => Some(Self::Newer),
            4 => Some(Self::Unreadable),
            _ => None,
        }
    }

    fn message_key(self) -> &'static str {
        match self {
            Self::Newer => "app.desktop.savedData.newer",
            Self::Unreadable => "app.desktop.savedData.unreadable",
        }
    }
}

impl fmt::Display for SavedDataRefused {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::Newer => "The saved data was written by a newer version",
            Self::Unreadable => "The saved data's version could not be read",
        })
    }
}

impl Error for SavedDataRefused {}

/// Runs a requested automatic uninstall, or opens a window with the reason and the app's menu.
pub(crate) fn show_refusal<R: Runtime>(
    app: &App<R>,
    refused: SavedDataRefused,
) -> Result<(), Box<dyn Error>> {
    eprintln!("{refused}");
    app.manage(refused);
    if cfg!(not(windows)) && env_flag(app_uninstall::AUTO_RUN_UNINSTALL_ENV) {
        app_uninstall::auto_run_uninstall(app.handle());
        return Ok(());
    }
    let window = WebviewWindowBuilder::new(
        app,
        WINDOW,
        WebviewUrl::CustomProtocol(format!("{SCHEME}://localhost/").parse()?),
    )
    .title(app_name(app))
    .inner_size(640.0, 420.0)
    .on_navigation(|url| {
        url.scheme() == SCHEME
            || url
                .host_str()
                .is_some_and(|host| host == format!("{SCHEME}.localhost"))
    })
    .build()?;
    window.show()?;
    window.set_focus()?;
    Ok(())
}

pub(crate) fn page<R: Runtime>(app: &AppHandle<R>) -> Response<Vec<u8>> {
    let refused = app
        .try_state::<SavedDataRefused>()
        .map_or(SavedDataRefused::Unreadable, |refused| *refused);
    let log = app
        .try_state::<AppPaths>()
        .and_then(|paths| paths.backend_log.clone());
    let html = render(
        &NativeStrings::for_app(app),
        &app_name(app),
        refused,
        log.as_deref().and_then(backend_reason).as_deref(),
    );
    Response::builder()
        .header("Content-Type", "text/html; charset=utf-8")
        .header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'",
        )
        .body(html.into_bytes())
        .expect("valid response")
}

/// The backend's own message, which names the folder or file.
fn backend_reason(log: &Path) -> Option<String> {
    let text = fs::read_to_string(log).ok()?;
    let line = text.lines().rev().find(|line| !line.trim().is_empty())?;
    Some(line.trim_start_matches("wgsextractd: ").trim().to_string())
}

fn render(
    strings: &NativeStrings,
    name: &str,
    refused: SavedDataRefused,
    reason: Option<&str>,
) -> String {
    let text = |key| escape(&strings.format(key, &[("name", name)]));
    let uninstall = if cfg!(windows) {
        // Windows settings uninstall the app there; it has no menu item.
        String::new()
    } else {
        format!("<p>{}</p>", text("app.desktop.savedData.uninstall"))
    };
    let reason = reason.map_or(String::new(), |reason| {
        format!("<p class=\"reason\">{}</p>", escape(reason))
    });
    format!(
        "<!doctype html><html><head><meta charset=\"utf-8\"><title>{title}</title><style>\
         :root{{color-scheme:light dark}}\
         body{{font:15px/1.5 system-ui,sans-serif;margin:2rem;overflow-wrap:anywhere}}\
         h1{{font-size:1.3rem}}.reason{{font-size:.85rem;opacity:.75}}\
         </style></head><body><main><h1>{title}</h1><p>{message}</p>{uninstall}{reason}</main></body></html>",
        title = text("app.desktop.savedData.title"),
        message = text(refused.message_key()),
    )
}

fn escape(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn page_explains_the_refusal_and_names_the_uninstall_menu() {
        let page = render(
            &NativeStrings::default(),
            "WGS <Extract>",
            SavedDataRefused::Newer,
            Some("this data was written by a newer WGS Extract: /home/<jo>"),
        );
        assert!(page.contains("newer version of WGS &lt;Extract&gt;"));
        assert!(page.contains("/home/&lt;jo&gt;"));
        assert_eq!(
            page.contains("Uninstall WGS &lt;Extract&gt;"),
            cfg!(not(windows))
        );
        let damaged = render(
            &NativeStrings::default(),
            "App",
            SavedDataRefused::Unreadable,
            None,
        );
        assert!(!damaged.contains("newer version of App"));
        assert!(!damaged.contains("class=\"reason\""));
    }

    #[test]
    fn backend_reason_is_the_last_line_it_wrote() {
        let directory = tempfile::tempdir().unwrap();
        let log = directory.path().join("backend.log");
        assert_eq!(backend_reason(&log), None);
        fs::write(&log, "starting\nwgsextractd: too new: /data\n\n").unwrap();
        assert_eq!(backend_reason(&log).as_deref(), Some("too new: /data"));
    }

    #[cfg(unix)]
    mod launched {
        use super::*;
        use crate::{
            app_uninstall::{UninstallInFlight, UNINSTALL_MENU_ID},
            backend::{BackendLaunch, BackendProcess},
            native_strings::NativeLocale,
        };
        use std::os::unix::fs::PermissionsExt;
        use tauri::test::{mock_builder, mock_context, noop_assets};

        /// A daemon that refuses to serve and records any other command it is given.
        fn paths_with_daemon(directory: &Path, exit_code: i32) -> AppPaths {
            let daemon = directory.join("wgsextractd");
            fs::write(
                &daemon,
                format!(
                    "#!/bin/sh\nif [ \"$1\" = uninstall-bundle ]; then echo \"$@\" >> \"$0.calls\"; exit 0; fi\n\
                     echo 'wgsextractd: refused' >&2\nexit {exit_code}\n"
                ),
            )
            .unwrap();
            fs::set_permissions(&daemon, fs::Permissions::from_mode(0o755)).unwrap();
            AppPaths {
                repo_root: directory.to_path_buf(),
                bundle_root: directory.join("bundle"),
                app_data_name: "WGSExtract-gui-test".into(),
                backend_log: Some(directory.join("backend.log")),
                daemon_path: daemon,
            }
        }

        fn launch(paths: &AppPaths) -> Box<dyn Error> {
            BackendProcess::new()
                .launch(BackendLaunch {
                    paths,
                    picker_port: 1,
                    application_name: "App",
                    application_version: "1",
                    api_token: "token",
                    ui_override: None,
                    app_settings_file: None,
                    workspace_dir: None,
                })
                .unwrap_err()
        }

        #[test]
        fn backend_exit_codes_tell_a_refusal_from_a_crash() {
            for (code, expected) in [
                (3, Some(SavedDataRefused::Newer)),
                (4, Some(SavedDataRefused::Unreadable)),
                (1, None),
            ] {
                let directory = tempfile::tempdir().unwrap();
                let error = launch(&paths_with_daemon(directory.path(), code));
                assert_eq!(error.downcast_ref::<SavedDataRefused>().copied(), expected);
            }
        }

        #[test]
        fn refused_backend_still_leaves_a_window_with_the_uninstall_menu() {
            let directory = tempfile::tempdir().unwrap();
            let paths = paths_with_daemon(directory.path(), 3);
            let refused = *launch(&paths).downcast::<SavedDataRefused>().unwrap();
            let app = mock_builder()
                .menu(|app| crate::app_menu(app, &NativeStrings::default(), false))
                .manage(BackendProcess::new())
                .manage(NativeLocale::default())
                .manage(UninstallInFlight::default())
                .manage(paths)
                .build(mock_context(noop_assets()))
                .unwrap();

            show_refusal(&app, refused).unwrap();

            assert!(app.get_webview_window(WINDOW).is_some());
            let file_menu = app.menu().unwrap().items().unwrap();
            assert!(file_menu.iter().any(|menu| menu
                .as_submenu()
                .is_some_and(|menu| menu.get(UNINSTALL_MENU_ID).is_some())));
            let body = String::from_utf8(page(app.handle()).into_body()).unwrap();
            assert!(body.contains("newer version of") && body.contains("refused"));
        }
    }
}
